import os
import shutil
import stat
from git import Repo
from loguru import logger
from typing import Optional

import tempfile

from urllib.parse import urlparse

class RepositoryService:
    def __init__(self, base_temp_dir: Optional[str] = None):
        if not base_temp_dir:
            base_temp_dir = os.environ.get("TEMP_WORKSPACES_DIR") or os.path.join(tempfile.gettempdir(), "auto_deploy_workspaces")
        self.base_temp_dir = os.path.abspath(base_temp_dir)
        if not os.path.exists(self.base_temp_dir):
            os.makedirs(self.base_temp_dir, exist_ok=True)
            logger.info(f"Created base temporary directory: {self.base_temp_dir}")

    @staticmethod
    def _safe_repo_url_for_log(repo_url: str) -> str:
        try:
            parsed = urlparse(repo_url)
            host = parsed.hostname or ""
            if not host:
                return "<repository URL>"
            if ":" in host and not host.startswith("["):
                host = f"[{host}]"
            if parsed.port:
                host = f"{host}:{parsed.port}"
            return parsed._replace(netloc=host, query="", fragment="").geturl()
        except ValueError:
            return "<repository URL>"

    def _resolve_host(self, host: str) -> Optional[str]:
        """
        Resolves hostname using Public DNS (8.8.8.8, 1.1.1.1) to avoid local ISP DNS failures.
        """
        try:
            import dns.resolver
            res = dns.resolver.Resolver()
            res.nameservers = ['8.8.8.8', '1.1.1.1']
            res.timeout = 2.0
            res.lifetime = 2.0
            answers = res.resolve(host, 'A')
            if answers:
                return str(answers[0])
        except Exception as e:
            logger.debug(f"Custom DNS resolve failed for {host}: {e}")
        try:
            import socket
            return socket.gethostbyname(host)
        except Exception as e:
            logger.debug(f"System DNS resolve failed for {host}: {e}")

        # Fallback for github.com if local DNS is completely unavailable
        if host.lower() == "github.com":
            return "20.207.73.82"
        return None

    def _dns_override(self, host: str) -> Optional[str]:
        """
        Returns an IP to pin via curloptResolve only when the system resolver
        cannot resolve the host. On a healthy network no override is needed, and
        forcing one breaks git builds whose curl backend rejects the option.
        """
        import socket
        try:
            socket.gethostbyname(host)
            return None
        except Exception:
            return self._resolve_host(host)

    def _rmtree(self, path: str, retries: int = 5):
        """
        Internal helper to handle read-only files on Windows during deletion.
        """
        import time
        import gc
        def on_rm_error(func, path, exc_info):
            os.chmod(path, stat.S_IWRITE)
            try:
                func(path)
            except Exception as e:
                logger.debug(f"on_rm_error failed for {path}: {e}")

        if os.path.exists(path):
            # Force garbage collection to release any dangling file handles
            gc.collect()
            
            for i in range(retries):
                try:
                    # onerror is for compatibility, onexc is 3.12+
                    shutil.rmtree(path, onerror=on_rm_error)
                    return
                except Exception as e:
                    if i < retries - 1:
                        # On Windows, sometimes handles are released slowly
                        logger.warning(f"Retry {i+1} deleting {path} due to error: {e}")
                        time.sleep(0.5 * (i + 1)) # Increasing backoff
                        gc.collect()
                    else:
                        logger.error(f"Failed to delete {path} after {retries} attempts: {e}")

    def clone_repository(self, repo_url: str, branch: str = "main", token: Optional[str] = None) -> Optional[str]:
        """
        Clones a GitHub repository to a temporary workspace with DNS fallback.
        """
        repo_name = repo_url.split("/")[-1].replace(".git", "")
        target_dir = os.path.join(self.base_temp_dir, repo_name)

        if os.path.exists(target_dir):
            logger.info(f"Directory {target_dir} already exists. Cleaning up...")
            self._rmtree(target_dir)

        try:
            # Inject token if provided
            clone_url = repo_url
            if token:
                if "https://" in repo_url:
                    clone_url = repo_url.replace("https://", f"https://{token}@")
                logger.info(
                    "Cloning {} with authentication.",
                    self._safe_repo_url_for_log(repo_url),
                )
            else:
                logger.info(
                    "Cloning {} (branch: {}) into workspace.",
                    self._safe_repo_url_for_log(repo_url),
                    branch,
                )

            # Extract host for DNS fallback resolution
            parsed = urlparse(repo_url)
            host = parsed.hostname or "github.com"
            resolved_ip = self._dns_override(host)

            clone_kwargs = {"branch": branch}
            if resolved_ip:
                clone_kwargs["c"] = f"http.curloptResolve={host}:443:{resolved_ip}"
                clone_kwargs["allow_unsafe_options"] = True
                logger.info(f"Configured git clone with curloptResolve={host}:443:{resolved_ip}")

            try:
                repo = Repo.clone_from(clone_url, target_dir, **clone_kwargs)
            except Exception as branch_err:
                # The requested branch may not exist (e.g. repo uses `master`);
                # retry on the remote's default branch before giving up.
                logger.warning(
                    "Clone of branch {} failed ({}); retrying on default branch.",
                    branch,
                    type(branch_err).__name__,
                )
                clone_kwargs.pop("branch", None)
                self._rmtree(target_dir)
                repo = Repo.clone_from(clone_url, target_dir, **clone_kwargs)

            # Persist curloptResolve in local repo config for subsequent operations
            if resolved_ip:
                try:
                    with repo.config_writer() as cw:
                        cw.set_value("http", "curloptResolve", f"{host}:443:{resolved_ip}")
                except Exception as cw_err:
                    logger.debug(
                        "Could not persist the DNS override in local Git configuration ({}).",
                        type(cw_err).__name__,
                    )

            repo.close()  # Close the handle immediately after cloning
            logger.info(
                "Successfully cloned {}.",
                self._safe_repo_url_for_log(repo_url),
            )
            return target_dir
        except Exception as e:
            logger.error(
                "Failed to clone repository {} ({}).",
                self._safe_repo_url_for_log(repo_url),
                type(e).__name__,
            )
            return None

    def push_changes(self, workspace_path: str, commit_message: str = "Add generated deployment files"):
        """
        Commits and pushes changes in the workspace back to the remote.
        Returns the pushed commit SHA (the current HEAD when there was nothing
        new to commit), or None if the push failed.
        """
        repo = None
        try:
            repo = Repo(workspace_path)
            # Add all new/modified files
            repo.git.add(A=True)
            
            # Check if there are changes to commit
            if not repo.index.diff("HEAD"):
                logger.info("No changes to push.")
                return repo.head.commit.hexsha

            repo.index.commit(commit_message)
            origin = repo.remote(name='origin')

            # Ensure curloptResolve is configured on repo if needed
            try:
                origin_url = origin.url
                host = urlparse(origin_url).hostname or "github.com"
                resolved_ip = self._dns_override(host)
                if resolved_ip:
                    with repo.config_writer() as cw:
                        cw.set_value("http", "curloptResolve", f"{host}:443:{resolved_ip}")
            except Exception as res_err:
                logger.debug(
                    "Could not update the DNS override before push ({}).",
                    type(res_err).__name__,
                )

            logger.info(f"Pushing changes to remote...")
            push_results = origin.push()
            for info in push_results:
                if info.flags & (info.ERROR | info.REJECTED):
                    raise RuntimeError(f"push rejected: {info.summary.strip()}")
            logger.info("Successfully pushed changes to GitHub.")
            return repo.head.commit.hexsha
        except Exception as e:
            logger.error("Failed to push changes ({}).", type(e).__name__)
            return None
        finally:
            if repo:
                repo.close()

    def cleanup_workspace(self, workspace_path: str):
        """
        Deletes the temporary workspace.
        """
        logger.info(f"Cleaning up workspace: {workspace_path}")
        self._rmtree(workspace_path)

repo_service = RepositoryService()
