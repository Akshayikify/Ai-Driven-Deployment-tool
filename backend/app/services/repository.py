import base64
import csv
import os
import shutil
import stat
import subprocess
import tempfile
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Optional

from urllib.parse import unquote, urlparse, urlsplit, urlunsplit

from git import Repo
from loguru import logger

GIT_OPERATION_TIMEOUT_SECONDS = 300
_GIT_TRACE_ENVIRONMENT = {
    "GIT_TRACE",
    "GIT_TRACE_CURL",
    "GIT_CURL_VERBOSE",
    "GIT_TRACE_PACKET",
    "GIT_TRACE2",
    "GIT_TRACE2_EVENT",
    "GIT_TRACE2_PERF",
    "GIT_TRACE_SETUP",
    "GIT_TRACE_REDACT",
}
_WORKSPACE_NAME_PREFIX = "workspace-"
_WORKSPACE_OWNER_FILE = "auto-deploy-workspace-owner"
_OWNER_ID_CHARACTERS = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789-_"
)

class RepositoryService:
    def __init__(self, base_temp_dir: Optional[str] = None):
        if not base_temp_dir:
            base_temp_dir = os.environ.get("TEMP_WORKSPACES_DIR") or os.path.join(tempfile.gettempdir(), "auto_deploy_workspaces")
        os.makedirs(base_temp_dir, exist_ok=True)
        self.base_temp_dir = os.path.realpath(os.path.abspath(base_temp_dir))
        self._workspace_locks = {}
        self._workspace_locks_guard = threading.Lock()

    @contextmanager
    def _workspace_operation(self, workspace_path: str):
        key = os.path.normcase(os.path.abspath(workspace_path))
        with self._workspace_locks_guard:
            entry = self._workspace_locks.get(key)
            lock = entry[0] if entry else threading.RLock()
            self._workspace_locks[key] = (lock, (entry[1] if entry else 0) + 1)

        lock.acquire()
        try:
            yield
        finally:
            lock.release()
            with self._workspace_locks_guard:
                entry = self._workspace_locks.get(key)
                if entry and entry[0] is lock:
                    if entry[1] == 1:
                        self._workspace_locks.pop(key)
                    else:
                        self._workspace_locks[key] = (lock, entry[1] - 1)

    @staticmethod
    def _validate_owner_id(owner_id: str) -> str:
        if (
            not isinstance(owner_id, str)
            or not owner_id
            or len(owner_id) > 128
            or any(character not in _OWNER_ID_CHARACTERS for character in owner_id)
        ):
            raise ValueError("Invalid repository workspace owner.")
        return owner_id

    def _validate_workspace_path(self, workspace_path: str) -> Path:
        if not isinstance(workspace_path, (str, os.PathLike)):
            raise ValueError("Invalid repository workspace path.")
        configured_root = Path(self.base_temp_dir)
        root = configured_root.resolve(strict=True)
        if root != configured_root:
            raise ValueError("Configured repository workspace root changed unexpectedly.")
        candidate = Path(os.path.abspath(os.fspath(workspace_path)))
        if (
            candidate.parent.resolve(strict=True) != root
            or not candidate.name.startswith(_WORKSPACE_NAME_PREFIX)
            or len(candidate.name) != len(_WORKSPACE_NAME_PREFIX) + 32
            or any(
                character not in "0123456789abcdef"
                for character in candidate.name[len(_WORKSPACE_NAME_PREFIX):]
            )
        ):
            raise ValueError("Repository workspace is outside the configured workspace root.")
        if candidate.is_symlink():
            raise ValueError("Repository workspace cannot be a symbolic link.")
        try:
            resolved = candidate.resolve(strict=False)
        except (OSError, RuntimeError):
            raise ValueError("Invalid repository workspace path.") from None
        if resolved != candidate:
            raise ValueError("Repository workspace resolves outside the configured workspace root.")
        return candidate

    def _read_workspace_owner(self, workspace_path: Path) -> Optional[str]:
        git_dir = workspace_path / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            return None
        owner_file = git_dir / _WORKSPACE_OWNER_FILE
        if owner_file.is_symlink() or not owner_file.is_file():
            return None
        try:
            return owner_file.read_text(encoding="utf-8")
        except OSError:
            return None

    def _validate_workspace_owner(
        self,
        workspace_path: str,
        owner_id: str,
    ) -> Path:
        owner_id = self._validate_owner_id(owner_id)
        path = self._validate_workspace_path(workspace_path)
        if (
            not path.is_dir()
            or self._read_workspace_owner(path) != owner_id + "\n"
        ):
            raise PermissionError("Repository workspace ownership could not be verified.")
        return path

    def find_workspace_for_owner(self, owner_id: str) -> Optional[str]:
        owner_id = self._validate_owner_id(owner_id)
        matches = []
        for candidate in Path(self.base_temp_dir).iterdir():
            if not candidate.name.startswith(_WORKSPACE_NAME_PREFIX):
                continue
            try:
                self._validate_workspace_owner(str(candidate), owner_id)
            except (OSError, PermissionError, ValueError):
                continue
            matches.append(candidate)
            if len(matches) > 1:
                return None
        return str(matches[0]) if matches else None

    def workspace_id_for_owner(self, workspace_path: str, owner_id: str) -> str:
        path = self._validate_workspace_owner(workspace_path, owner_id)
        return path.name[len(_WORKSPACE_NAME_PREFIX):]

    def resolve_workspace_for_owner(
        self,
        owner_id: str,
        workspace_id: Optional[str] = None,
    ) -> Optional[str]:
        owner_id = self._validate_owner_id(owner_id)
        if workspace_id is not None:
            if (
                not isinstance(workspace_id, str)
                or len(workspace_id) != 32
                or any(character not in "0123456789abcdef" for character in workspace_id)
            ):
                raise ValueError("Invalid repository workspace ID.")
            candidate = Path(
                self.base_temp_dir,
                _WORKSPACE_NAME_PREFIX + workspace_id,
            )
            if not os.path.lexists(candidate):
                return None
            return str(self._validate_workspace_owner(str(candidate), owner_id))

        matches = []
        for candidate in Path(self.base_temp_dir).iterdir():
            if not candidate.name.startswith(_WORKSPACE_NAME_PREFIX):
                continue
            try:
                self._validate_workspace_owner(str(candidate), owner_id)
            except (OSError, PermissionError, ValueError):
                continue
            matches.append(candidate)
            if len(matches) > 1:
                raise RuntimeError("Repository workspace ownership is ambiguous.")
        return str(matches[0]) if matches else None

    def _write_workspace_owner(self, workspace_path: str, owner_id: str):
        owner_id = self._validate_owner_id(owner_id)
        path = self._validate_workspace_path(workspace_path)
        git_dir = path / ".git"
        if git_dir.is_symlink() or not git_dir.is_dir():
            raise RuntimeError("Cloned repository metadata is invalid.")
        owner_file = git_dir / _WORKSPACE_OWNER_FILE
        descriptor = os.open(
            owner_file,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
        with os.fdopen(descriptor, "w", encoding="utf-8") as file:
            file.write(owner_id + "\n")
        os.chmod(owner_file, stat.S_IRUSR | stat.S_IWUSR)

    def _remove_workspace_directory(self, workspace_path: str):
        path = self._validate_workspace_path(workspace_path)
        if path.is_symlink():
            raise ValueError("Repository workspace cannot be a symbolic link.")
        if path.exists():
            self._rmtree(str(path))
        if os.path.lexists(path):
            raise RuntimeError("Repository workspace cleanup could not be verified.")

    def _allocate_workspace_directory(self) -> str:
        for _ in range(5):
            candidate = os.path.join(
                self.base_temp_dir,
                _WORKSPACE_NAME_PREFIX + uuid.uuid4().hex,
            )
            try:
                os.mkdir(candidate, 0o700)
            except FileExistsError:
                continue
            try:
                self._restrict_auth_directory(candidate)
            except BaseException:
                self._remove_workspace_directory(candidate)
                raise
            return candidate
        raise RuntimeError("Unable to allocate a unique repository workspace.")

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

    @staticmethod
    def _credential_free_url(
        repo_url: str,
        token: Optional[str] = None,
    ) -> tuple[str, Optional[str], Optional[tuple[str, str]]]:
        parsed = urlsplit(repo_url)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return repo_url, None, None

        scheme = parsed.scheme.lower()
        hostname = parsed.hostname.lower()
        port = parsed.port
        credentials = None

        if parsed.username is not None or parsed.password is not None:
            if scheme != "https":
                raise ValueError("Repository URL credentials require HTTPS.")
            credentials = (
                unquote(parsed.username or ""),
                unquote(parsed.password or ""),
            )

        if token and hostname == "github.com":
            if scheme != "https":
                raise ValueError("GitHub OAuth authentication requires HTTPS.")
            credentials = (token, "")

        host_for_url = f"[{hostname}]" if ":" in hostname else hostname
        authority = f"{host_for_url}:{port}" if port is not None else host_for_url
        clean_url = urlunsplit((scheme, authority, parsed.path, "", ""))
        auth_host = authority if credentials is not None else None
        return clean_url, auth_host, credentials

    @staticmethod
    def _git_auth_environment(
        auth_host: Optional[str],
        credentials: Optional[tuple[str, str]],
    ) -> tuple[Optional[dict[str, str]], Optional[str]]:
        if not auth_host or credentials is None:
            return None, None

        environment = os.environ.copy()
        configured_global = environment.get("GIT_CONFIG_GLOBAL")
        for key in list(environment):
            if (
                key.startswith("GIT_CONFIG_")
                or key in _GIT_TRACE_ENVIRONMENT
                or key in {"GIT_ASKPASS", "SSH_ASKPASS", "SSH_ASKPASS_REQUIRE"}
            ):
                environment.pop(key, None)

        auth_directory = tempfile.mkdtemp(prefix="auto-deploy-git-auth-")
        try:
            RepositoryService._restrict_auth_directory(auth_directory)
            username, password = credentials
            encoded_credentials = base64.b64encode(
                f"{username}:{password}".encode("utf-8")
            ).decode("ascii")

            config_lines = []
            if configured_global:
                global_configs = [configured_global]
            else:
                xdg_config = os.environ.get(
                    "XDG_CONFIG_HOME",
                    os.path.join(os.path.expanduser("~"), ".config"),
                )
                global_configs = [
                    os.path.join(xdg_config, "git", "config"),
                    os.path.join(os.path.expanduser("~"), ".gitconfig"),
                ]

            for global_config in global_configs:
                if os.path.isfile(global_config):
                    escaped_path = global_config.replace("\\", "\\\\").replace('"', '\\"')
                    config_lines.extend([
                        "[include]",
                        f'\tpath = "{escaped_path}"',
                    ])

            config_lines.extend([
                f'[http "https://{auth_host}/"]',
                "\textraHeader =",
                f"\textraHeader = Authorization: Basic {encoded_credentials}",
                "[credential]",
                "\thelper =",
            ])
            config_path = os.path.join(auth_directory, "gitconfig")
            descriptor = os.open(
                config_path,
                os.O_CREAT | os.O_EXCL | os.O_WRONLY,
                0o600,
            )
            with os.fdopen(descriptor, "w", encoding="utf-8") as config_file:
                config_file.write("\n".join(config_lines) + "\n")
            os.chmod(config_path, stat.S_IRUSR | stat.S_IWUSR)
            environment.update({
                "GIT_CONFIG_GLOBAL": config_path,
                "GIT_TERMINAL_PROMPT": "0",
            })
            return environment, auth_directory
        except BaseException:
            RepositoryService._remove_auth_directory(auth_directory)
            raise

    @staticmethod
    def _restrict_auth_directory(path: str):
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR | stat.S_IXUSR)
        if os.name != "nt":
            return

        identity = subprocess.run(
            ["whoami", "/user", "/fo", "csv", "/nh"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=10,
            check=True,
        )
        fields = next(csv.reader(identity.stdout.splitlines()), [])
        user_sid = next(
            (field for field in fields if field.startswith("S-1-")),
            None,
        )
        if not user_sid:
            raise RuntimeError("Unable to determine the current Windows user SID.")
        subprocess.run(
            [
                "icacls",
                path,
                "/inheritance:r",
                "/grant:r",
                f"*{user_sid}:(OI)(CI)F",
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=True,
        )

    @staticmethod
    def _remove_auth_directory(path: str):
        def on_remove_error(function, failed_path, _exc_info):
            try:
                os.chmod(failed_path, stat.S_IWRITE)
                function(failed_path)
            except OSError:
                raise

        for attempt in range(5):
            try:
                if os.path.lexists(path):
                    shutil.rmtree(path, onerror=on_remove_error)
                if not os.path.lexists(path):
                    return
            except FileNotFoundError:
                if not os.path.lexists(path):
                    return
            except Exception:
                if attempt < 4:
                    time.sleep(0.1 * (attempt + 1))

        if os.path.lexists(path):
            logger.critical("Temporary Git authentication cleanup could not be verified.")
            raise RuntimeError(
                "Unable to clean temporary Git authentication material."
            ) from None

    def _rmtree(self, path: str, retries: int = 5):
        """
        Internal helper to handle read-only files on Windows during deletion.
        """
        import gc

        def on_rm_error(func, path, _exc_info):
            try:
                os.chmod(path, stat.S_IWRITE)
            except OSError:
                pass
            func(path)

        if not os.path.lexists(path):
            return

        gc.collect()
        for attempt in range(retries):
            try:
                shutil.rmtree(path, onerror=on_rm_error)
                if not os.path.lexists(path):
                    return
            except FileNotFoundError:
                return
            except Exception as error:
                if attempt < retries - 1:
                    logger.warning(
                        "Retry {} removing repository workspace ({}, attempt {}/{}).",
                        attempt + 1,
                        type(error).__name__,
                        attempt + 1,
                        retries,
                    )
                    time.sleep(0.5 * (attempt + 1))
                    gc.collect()

        if os.path.lexists(path):
            logger.error("Repository workspace removal failed after retries.")
            raise RuntimeError("Unable to clean the repository workspace.") from None

    def clone_repository(
        self,
        repo_url: str,
        branch: str = "main",
        token: Optional[str] = None,
        *,
        owner_id: str,
    ) -> Optional[str]:
        """
        Clones into a unique workspace owned by the requesting task.
        """
        target_dir = None
        git_environment = None
        auth_directory = None
        workspace_owner = self._validate_owner_id(owner_id)
        try:
            clone_url, auth_host, credentials = self._credential_free_url(
                repo_url,
                token,
            )
            target_dir = self._allocate_workspace_directory()

            git_environment, auth_directory = self._git_auth_environment(
                auth_host,
                credentials,
            )
            if credentials is not None:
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

            git_config_options = []
            if resolved_ip:
                git_config_options.append(
                    f"http.curloptResolve={host}:443:{resolved_ip}"
                )
                logger.info(f"Configured git clone with curloptResolve={host}:443:{resolved_ip}")

            deadline = time.monotonic() + GIT_OPERATION_TIMEOUT_SECONDS

            def clone_with_remaining_timeout(clone_branch: Optional[str]):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError("Repository clone exceeded its time limit.")
                command = ["git"]
                for option in git_config_options:
                    command.extend(["-c", option])
                command.append("clone")
                if clone_branch:
                    command.extend(["--branch", clone_branch])
                command.extend(["--", clone_url, target_dir])
                subprocess.run(
                    command,
                    env=git_environment,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=remaining,
                    check=True,
                )

            try:
                clone_with_remaining_timeout(branch)
            except Exception as clone_error:
                # The requested branch may not exist (e.g. repo uses `master`);
                # retry on the remote's default branch before giving up.
                logger.warning(
                    "Clone of branch {} failed ({}); retrying on default branch.",
                    branch,
                    type(clone_error).__name__,
                )
                self._remove_workspace_directory(target_dir)
                target_dir = self._allocate_workspace_directory()
                clone_with_remaining_timeout(None)

            subprocess.run(
                ["git", "-C", target_dir, "remote", "set-url", "origin", clone_url],
                env=git_environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=max(1, deadline - time.monotonic()),
                check=True,
            )

            # Persist curloptResolve in local repo config for subsequent operations
            if resolved_ip:
                try:
                    subprocess.run(
                        [
                            "git",
                            "-C",
                            target_dir,
                            "config",
                            "--local",
                            "http.curloptResolve",
                            f"{host}:443:{resolved_ip}",
                        ],
                        env=git_environment,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        timeout=max(1, deadline - time.monotonic()),
                        check=True,
                    )
                except Exception as cw_err:
                    logger.debug(
                        "Could not persist the DNS override in local Git configuration ({}).",
                        type(cw_err).__name__,
                    )

            self._write_workspace_owner(target_dir, workspace_owner)

            if git_environment is not None:
                git_environment.clear()
                git_environment = None
            if auth_directory is not None:
                self._remove_auth_directory(auth_directory)
                auth_directory = None

            logger.info(
                "Successfully cloned {}.",
                self._safe_repo_url_for_log(repo_url),
            )
            return target_dir
        except Exception as e:
            cleanup_failed = False
            if target_dir and os.path.lexists(target_dir):
                try:
                    self._remove_workspace_directory(target_dir)
                except Exception:
                    cleanup_failed = True
            logger.error(
                "Failed to clone repository {} ({}).",
                self._safe_repo_url_for_log(repo_url),
                type(e).__name__,
            )
            if cleanup_failed:
                logger.critical("Incomplete repository workspace may remain after clone failure.")
                raise RuntimeError(
                    "Repository clone failed and workspace cleanup could not be verified."
                ) from None
            return None
        finally:
            if git_environment is not None:
                git_environment.clear()
            if auth_directory is not None:
                self._remove_auth_directory(auth_directory)

    def push_changes(
        self,
        workspace_path: str,
        commit_message: str = "Add generated deployment files",
        token: Optional[str] = None,
        owner_id: Optional[str] = None,
    ):
        with self._workspace_operation(workspace_path):
            candidate = Path(os.path.abspath(workspace_path))
            if owner_id is not None or candidate.parent == Path(self.base_temp_dir):
                if owner_id is None:
                    raise PermissionError(
                        "Repository workspace ownership could not be verified."
                    )
                self._validate_workspace_owner(workspace_path, owner_id)
            return self._push_changes_locked(
                workspace_path,
                commit_message=commit_message,
                token=token,
            )

    def _push_changes_locked(
        self,
        workspace_path: str,
        commit_message: str,
        token: Optional[str],
    ):
        """
        Commits and pushes changes without persisting authentication in Git config.
        Returns the pushed commit SHA (the current HEAD when there was nothing
        new to commit), or None if the push failed.
        """
        repo = None
        git_environment = None
        auth_directory = None
        try:
            repo = Repo(workspace_path)
            origin = repo.remote(name="origin")
            origin_url = origin.url
            clean_url, auth_host, credentials = self._credential_free_url(
                origin_url,
                token,
            )
            if clean_url != origin_url:
                origin.set_url(clean_url)
                origin = repo.remote(name="origin")
            git_environment, auth_directory = self._git_auth_environment(
                auth_host,
                credentials,
            )

            # Add all new/modified files
            repo.git.add(A=True)
            
            # Check if there are changes to commit
            if not repo.index.diff("HEAD"):
                logger.info("No changes to push.")
                return repo.head.commit.hexsha

            repo.index.commit(commit_message)

            try:
                host = urlparse(clean_url).hostname or "github.com"
                resolved_ip = self._dns_override(host)
                if resolved_ip:
                    with repo.config_writer() as cw:
                        cw.set_value("http", "curloptResolve", f"{host}:443:{resolved_ip}")
            except Exception as res_err:
                logger.debug(
                    "Could not update the DNS override before push ({}).",
                    type(res_err).__name__,
                )

            logger.info("Pushing changes to remote.")
            subprocess.run(
                ["git", "push", "origin"],
                cwd=workspace_path,
                env=git_environment,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=GIT_OPERATION_TIMEOUT_SECONDS,
                check=True,
            )
            logger.info("Successfully pushed changes to GitHub.")
            return repo.head.commit.hexsha
        except Exception as e:
            logger.error("Failed to push changes ({}).", type(e).__name__)
            return None
        finally:
            try:
                if repo:
                    repo.close()
            finally:
                if git_environment is not None:
                    git_environment.clear()
                if auth_directory is not None:
                    self._remove_auth_directory(auth_directory)

    def cleanup_workspace(
        self,
        workspace_path: str,
        owner_id: str,
    ):
        """
        Deletes only a workspace owned by the current task.
        """
        with self._workspace_operation(workspace_path):
            path = self._validate_workspace_path(workspace_path)
            if not os.path.lexists(path):
                return
            self._validate_workspace_owner(str(path), owner_id)
            logger.info("Cleaning up repository workspace.")
            self._remove_workspace_directory(str(path))

repo_service = RepositoryService()
