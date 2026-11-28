import asyncio
import httpx
from loguru import logger
from typing import Optional

class GitHubActionsService:
    def __init__(self):
        self.api_base = "https://api.github.com"

    async def _get_latest_workflow_run(self, owner: str, repo: str, token: str, head_sha: Optional[str] = None) -> Optional[dict]:
        """Fetches the latest workflow run for a repository (for one commit when head_sha is given)."""
        url = f"{self.api_base}/repos/{owner}/{repo}/actions/runs"
        if head_sha:
            # Only runs triggered by the commit we pushed; otherwise a stale
            # run from an earlier commit could be mistaken for this deployment.
            url += f"?head_sha={head_sha}"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                data = response.json()
                runs = data.get("workflow_runs", [])
                if runs:
                    return runs[0]  # Get the most recent run
            except Exception as e:
                logger.error(
                    "Failed to fetch workflow runs for {}/{} ({}).",
                    owner,
                    repo,
                    type(e).__name__,
                )
        return None

    async def _get_job_steps(self, jobs_url: str, token: str) -> list:
        """Fetches all jobs and their steps for a specific workflow run."""
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.get(jobs_url, headers=headers)
                response.raise_for_status()
                data = response.json()
                return data.get("jobs", [])
            except Exception as e:
                logger.error(
                    "Failed to fetch workflow jobs ({}).",
                    type(e).__name__,
                )
        return []

    async def _get_job_logs(self, owner: str, repo: str, job_id: int, token: str) -> Optional[str]:
        """Downloads the raw logs for a specific job."""
        url = f"{self.api_base}/repos/{owner}/{repo}/actions/jobs/{job_id}/logs"
        headers = {
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                # GitHub redirects the log download, so we need follow_redirects=True
                response = await client.get(url, headers=headers, follow_redirects=True)
                response.raise_for_status()
                return response.text
            except Exception as e:
                logger.error(
                    "Failed to download workflow logs for job {} ({}).",
                    job_id,
                    type(e).__name__,
                )
        return None

    async def _get_raw_github_file(self, owner: str, repo: str, path: str, token: str) -> Optional[str]:
        """Fetches the raw file content from GitHub using the OAuth token."""
        url = f"{self.api_base}/repos/{owner}/{repo}/contents/{path}"
        headers = {
            "Accept": "application/vnd.github.raw",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        async with httpx.AsyncClient(timeout=30.0) as client:
            try:
                response = await client.get(url, headers=headers)
                if response.status_code == 200:
                    return response.text
            except Exception as e:
                logger.error(
                    "Failed to fetch repository file {} ({}).",
                    path,
                    type(e).__name__,
                )
        return None

    async def apply_auto_fix(self, owner: str, repo: str, token: str, actions: list) -> bool:
        """Applies an auto-fix payload to the repository using the GitHub API."""
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        
        async with httpx.AsyncClient(timeout=30.0) as client:
            for action_item in actions:
                path = action_item.get("path")
                content = action_item.get("content")
                
                if not path or not content:
                    continue
                    
                import base64
                encoded_content = base64.b64encode(content.encode("utf-8")).decode("utf-8")
                
                # Check if file exists to get its SHA (required for updating files)
                file_url = f"{self.api_base}/repos/{owner}/{repo}/contents/{path}"
                file_sha = None
                
                try:
                    resp = await client.get(file_url, headers=headers)
                    if resp.status_code == 200:
                        file_sha = resp.json().get("sha")
                except Exception:
                    pass # File might not exist, which is fine for create
                
                payload = {
                    "message": f"Auto-Fix applied by AI Agent: {path}",
                    "content": encoded_content,
                }
                
                if file_sha:
                    payload["sha"] = file_sha
                    
                try:
                    put_resp = await client.put(file_url, headers=headers, json=payload)
                    put_resp.raise_for_status()
                    logger.info(f"[AI Agent] Successfully pushed fix for {path}")
                except Exception as e:
                    logger.error(
                        "[AI Agent] Failed to push a fix for {} ({}).",
                        path,
                        type(e).__name__,
                    )
                    return False
        return True

    async def monitor_workflow(
        self,
        repo_url: str,
        token: str,
        task_id: Optional[str] = None,
        is_retry: bool = False,       # FIX-7: prevents infinite auto-fix → re-monitor loops
        head_sha: Optional[str] = None,   # commit pushed by this task; scopes run discovery to it
        app_id: Optional[str] = None,
        owner_id: Optional[str] = None,
    ):
        """
        Monitors a newly triggered GitHub Actions workflow and logs the progress natively.
        Also updates the TaskManager if task_id is provided.
        """
        from app.services.task_manager import task_manager

        if task_id:
            task = task_manager.get_task(task_id)
            stored_app_id = task.get("app_id") if task else None
            stored_owner_id = task.get("user_id") if task else None
            if (
                not isinstance(stored_app_id, str)
                or not stored_app_id.strip()
                or not isinstance(stored_owner_id, str)
                or not stored_owner_id.strip()
                or (app_id is not None and app_id != stored_app_id)
                or (owner_id is not None and owner_id != stored_owner_id)
            ):
                logger.error(
                    "Refusing workflow monitoring because task identity is missing or inconsistent."
                )
                return
            app_id = stored_app_id
            owner_id = stored_owner_id
        
        # 1. Parse Owner and Repo from URL
        clean_url = repo_url.replace(".git", "")
        parts = clean_url.split("/")
        if len(parts) < 2:
            logger.error("Could not parse repository owner and name from the supplied URL.")
            if task_id:
                task_manager.update_task(task_id, "failed", message="Invalid repository URL")
            return
            
        owner = parts[-2]
        repo = parts[-1]

        logger.info(f"Initializing GitHub Actions Monitor for {owner}/{repo}...")
        if task_id:
            task_manager.update_task(task_id, "building", message="Initializing GitHub Actions monitor...")
        
        # FIX-1: Retry for up to 60 s — GitHub can take 5–30 s to register a new workflow
        # run after a push. The old code waited only 5 s then gave up immediately.
        run = None
        for attempt in range(12):          # 12 × 5 s = 60 s max
            await asyncio.sleep(5)
            run = await self._get_latest_workflow_run(owner, repo, token, head_sha)
            if run:
                break
            logger.info(
                f"[Monitor] No workflow run visible yet (attempt {attempt + 1}/12), "
                f"retrying in 5 s..."
            )

        if not run:
            logger.warning("Could not find a recent GitHub Actions workflow run after 60 s.")
            if task_id:
                task_manager.update_task(
                    task_id, "failed",
                    message="Could not find a recent GitHub Actions workflow run."
                )
            return
            
        run_id = run["id"]
        run_name = run.get("name", "CI/CD Pipeline")
        jobs_url = run["jobs_url"]
        commit_sha = run.get("head_sha", "N/A")[:7]
        
        logger.info(f"[GitHub Actions] ⏳ Pipeline Discovered: {run_name} (ID: {run_id})")
        if task_id:
            task_manager.update_task(task_id, "building", message=f"Pipeline Discovered: {run_name}", commit=commit_sha)
        
        # Track seen steps to avoid duplicate logging
        seen_steps = set()
        
        misses = 0
        while True:
            run_status = await self._get_latest_workflow_run(owner, repo, token, head_sha)
            if not run_status:
                # A timed-out or failed poll is transient; give up only after
                # several in a row, and say so instead of leaving the task hanging.
                misses += 1
                if misses >= 6:
                    logger.error("[Monitor] Lost contact with the GitHub API while waiting for the run.")
                    if task_id:
                        task_manager.update_task(task_id, "failed", message="Lost contact with GitHub while waiting for the pipeline to finish.")
                    return
                await asyncio.sleep(5)
                continue
            misses = 0
            if run_status["id"] != run_id:
                # A newer run appeared (e.g. a re-run); follow it.
                run = run_status
                run_id = run["id"]
                jobs_url = run["jobs_url"]
                seen_steps.clear()

            status = run_status.get("status")
            conclusion = run_status.get("conclusion")

            # Fetch live jobs and steps
            jobs = await self._get_job_steps(jobs_url, token)
            
            for job in jobs:
                job_name = job.get("name")
                for step in job.get("steps", []):
                    step_name = step.get("name").lower()
                    step_status = step.get("status")
                    step_conclusion = step.get("conclusion")
                    
                    # Create a unique ID for the step state
                    step_id_key = f"{job_name}-{step_name}-{step_status}-{step_conclusion}"
                    
                    if step_id_key not in seen_steps:
                        seen_steps.add(step_id_key)
                        
                        if step_status == "in_progress":
                            logger.info(f"[GitHub Actions] 🔄 Running: {step_name}")
                            if task_id:
                                # Try to distinguish between build and deploy
                                if any(word in step_name for word in ["deploy", "push", "publish"]):
                                    task_manager.update_task(task_id, "deploying", message=f"GitHub Actions: {step_name}")
                                else:
                                    task_manager.update_task(task_id, "building", message=f"GitHub Actions: {step_name}")
                        elif step_status == "completed":
                            if step_conclusion == "success":
                                logger.info(f"[GitHub Actions] ✅ Success: {step_name}")
                            elif step_conclusion in ["failure", "cancelled"]:
                                logger.error(f"[GitHub Actions] ❌ Failed: {step_name}")
                            elif step_conclusion == "skipped":
                                logger.warning(f"[GitHub Actions] ⏭️ Skipped: {step_name}")

            # If the entire workflow is done, report and exit
            if status == "completed":
                if conclusion == "success":
                    logger.info(f"🎉 Pipeline Complete! Your application is officially deployed and stored in GHCR!")
                    if task_id:
                        task = task_manager.get_task(task_id)
                        if (
                            not task
                            or task.get("user_id") != owner_id
                            or task.get("app_id") != app_id
                        ):
                            logger.error(
                                "Refusing deployment because the pipeline task identity changed."
                            )
                            return
                        if not isinstance(owner_id, str) or not owner_id.strip():
                            logger.error("Refusing deployment because the pipeline task has no verified owner.")
                            task_manager.update_task(
                                task_id,
                                "failed",
                                message="Deployment requires a verified application owner.",
                            )
                            return
                        if not isinstance(app_id, str) or not app_id.strip():
                            logger.error("Refusing deployment because the pipeline task has no server-generated application ID.")
                            task_manager.update_task(
                                task_id,
                                "failed",
                                message="Deployment requires a server-generated application ID.",
                            )
                            return
                        ghcr_image = f"ghcr.io/{owner.lower()}/{repo.lower()}:latest"
                        from app.services.deployment_factory import get_deployment_manager
                        manager = get_deployment_manager()
                        asyncio.create_task(
                            manager.deploy(
                                task_id,
                                repo,
                                ghcr_image,
                                token,
                                app_id=app_id.strip(),
                                owner_id=owner_id.strip(),
                            )
                        )
                else:
                    logger.error(f"🚨 Pipeline terminated with conclusion: {conclusion}. Please check your GitHub Actions tab.")
                    if task_id:
                        task_manager.update_task(task_id, "failed", message=f"Pipeline failed with conclusion: {conclusion}")
                    
                    # AI Auto-Fixing Trigger
                    logger.info(f"[AI Agent] 🧠 Downloading crash logs for analysis...")
                    
                    failed_job = None
                    for job in jobs:
                        if job.get("conclusion") in ["failure", "timed_out", "cancelled"]:
                            failed_job = job
                            break
                    
                    if failed_job:
                        job_id = failed_job.get("id")
                        raw_logs = await self._get_job_logs(owner, repo, job_id, token)
                        if raw_logs:
                            # Gather original configurations for LLM context
                            files_to_check = {"Dockerfile"}
                            workflow_path = run.get("path")
                            if workflow_path:
                                files_to_check.add(workflow_path.lstrip("/"))
                            
                            # Scan logs for references to dependency descriptors/scripts
                            for common_file in ["pom.xml", "package.json", "requirements.txt", "go.mod", "mvnw", "gradlew", "build.gradle"]:
                                if common_file in raw_logs:
                                    files_to_check.add(common_file)
                            
                            file_contexts = {}
                            for file_path in files_to_check:
                                content = await self._get_raw_github_file(owner, repo, file_path, token)
                                if content:
                                    file_contexts[file_path] = content
                                    logger.info(f"Retrieved original content for {file_path} from GitHub.")
                            
                            from app.services.ai_service import ai_service
                            diagnosis_json = await ai_service.analyze_build_failure(
                                raw_logs,
                                repo_url,
                                workflow_path,
                                file_contexts=file_contexts
                            )
                            if diagnosis_json:
                                logger.info("[AI Agent] Build-failure diagnosis received.")
                                try:
                                    import json as _json
                                    auto_fix_data = _json.loads(diagnosis_json)
                                    fix_actions = auto_fix_data.get("actions", [])

                                    # FIX-7: Automatically apply the AI auto-fix on first failure
                                    # (is_retry guard prevents an infinite loop).
                                    if fix_actions and token and not is_retry:
                                        logger.info(
                                            "[AI Agent] Automatically applying auto-fix patch "
                                            f"({len(fix_actions)} file(s)) to {owner}/{repo}..."
                                        )
                                        applied = await self.apply_auto_fix(
                                            owner, repo, token, fix_actions
                                        )
                                        if applied:
                                            logger.info(
                                                "[AI Agent] Auto-fix applied successfully. "
                                                "Re-triggering pipeline monitor..."
                                            )
                                            if task_id:
                                                task_manager.update_task(
                                                    task_id, "building",
                                                    message="AI auto-fix applied. Waiting for new pipeline run..."
                                                )
                                            # Wait for GitHub to register the commit, then re-monitor
                                            await asyncio.sleep(15)
                                            asyncio.create_task(
                                                self.monitor_workflow(
                                                    repo_url, token,
                                                    task_id=task_id,
                                                    is_retry=True,  # prevent further auto-fix loops
                                                    app_id=app_id,
                                                    owner_id=owner_id,
                                                )
                                            )
                                            return  # this invocation ends; retry takes over
                                        else:
                                            logger.warning(
                                                "[AI Agent] Auto-fix patch failed to apply. "
                                                "Marking task as failed with suggestion."
                                            )

                                    # Store auto-fix data on task for manual frontend trigger
                                    if task_id and task_id in task_manager.tasks:
                                        task_manager.set_generated_auto_fix(
                                            task_id,
                                            auto_fix_data,
                                        )
                                        task_manager.update_task(
                                            task_id,
                                            "failed",
                                            message=f"Pipeline failed with conclusion: {conclusion}. Auto-fix suggestion is ready.",
                                        )
                                except Exception as json_err:
                                    logger.error(
                                        "Failed to parse or store auto-fix payload ({}).",
                                        type(json_err).__name__,
                                    )
                
                if conclusion == "success":
                    logger.info(f"🔗 View Full Logs: https://github.com/{owner}/{repo}/actions/runs/{run_id}")
                break
                
            await asyncio.sleep(4)

github_actions_service = GitHubActionsService()
