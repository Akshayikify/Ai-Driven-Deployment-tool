from fastapi import APIRouter, BackgroundTasks, HTTPException, Depends, status
from pydantic import BaseModel, HttpUrl
from typing import Optional, Dict, Any
from urllib.parse import urlsplit, urlunsplit
from app.services.repository import repo_service
from app.services.analysis import analysis_engine
from app.services.generator import file_generator
from app.services.security_scanner import security_scanner
from app.core.config import settings
from app.core.security import get_current_user_id, get_optional_user_id, is_trusted_admin
from loguru import logger
import os
import uuid
import asyncio
import httpx

from app.services.task_manager import task_manager

from app.services.ai_service import ai_service

router = APIRouter()

class AnalyzeRequest(BaseModel):
    repo_url: str
    branch: str = "main"
    user_id: Optional[str] = None

_USER_GITHUB_TOKEN_CACHE: Dict[str, str] = {}
_PUBLIC_REQUIRED_STRING_FIELDS = frozenset({"id", "status"})
_PUBLIC_OPTIONAL_STRING_FIELDS = frozenset({
    "environment",
    "commit",
    "duration",
    "created_at",
    "updated_at",
    "current_message",
    "language",
    "estimated_duration",
    "failure_category",
    "deployment_url",
    "pod_name",
    "ghcr_image",
    "repo_name",
})
_PUBLIC_SEVERITIES = frozenset({"CRITICAL", "HIGH", "MEDIUM", "LOW"})
_PUBLIC_SECURITY_FINDING_FIELDS = frozenset({
    "severity",
    "rule_id",
    "description",
    "file_path",
    "line_number",
    "redacted_snippet",
    "recommendation",
})
_PUBLIC_SECURITY_REPORT_FIELDS = frozenset({
    "scanned_files",
    "scan_duration_ms",
    "findings",
    "severity_counts",
    "is_clean",
    "blocked",
    "summary",
})
_PUBLIC_AUTO_FIX_ACTIONS = frozenset({"create_file", "modify_file"})


def _serialize_task_step(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None

    fields = {
        "id": str,
        "title": str,
        "description": str,
        "status": str,
    }
    result = {}
    for key, expected_type in fields.items():
        if key in value:
            if not isinstance(value[key], expected_type):
                return None
            result[key] = value[key]

    if "timestamp" in value:
        timestamp = value["timestamp"]
        if timestamp is not None and not isinstance(timestamp, str):
            return None
        result["timestamp"] = timestamp
    return result or None


def _serialize_security_finding(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None

    required_string_fields = _PUBLIC_SECURITY_FINDING_FIELDS - {
        "severity",
        "line_number",
    }
    if any(
        not isinstance(value.get(field), str)
        for field in required_string_fields
    ):
        return None
    severity = value.get("severity")
    if not isinstance(severity, str) or severity not in _PUBLIC_SEVERITIES:
        return None
    line_number = value.get("line_number")
    if type(line_number) is not int or line_number < 0:
        return None

    return {
        field: value[field]
        for field in _PUBLIC_SECURITY_FINDING_FIELDS
    }


def _serialize_security_report(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None

    if not _PUBLIC_SECURITY_REPORT_FIELDS.issubset(value):
        return None

    scanned_files = value.get("scanned_files")
    scan_duration_ms = value.get("scan_duration_ms")
    if (
        type(scanned_files) is not int
        or scanned_files < 0
        or type(scan_duration_ms) is not int
        or scan_duration_ms < 0
        or type(value.get("is_clean")) is not bool
        or type(value.get("blocked")) is not bool
        or not isinstance(value.get("summary"), str)
        or not isinstance(value.get("findings"), list)
        or not isinstance(value.get("severity_counts"), dict)
    ):
        return None

    findings = []
    for finding in value["findings"]:
        serialized_finding = _serialize_security_finding(finding)
        if serialized_finding is None:
            return None
        findings.append(serialized_finding)

    severity_counts = {}
    for severity in _PUBLIC_SEVERITIES:
        if severity not in value["severity_counts"]:
            continue
        count = value["severity_counts"][severity]
        if type(count) is not int or count < 0:
            return None
        severity_counts[severity] = count

    return {
        "scanned_files": scanned_files,
        "scan_duration_ms": scan_duration_ms,
        "findings": findings,
        "severity_counts": severity_counts,
        "is_clean": value["is_clean"],
        "blocked": value["blocked"],
        "summary": value["summary"],
    }


def _serialize_auto_fix(value: Any) -> Optional[dict]:
    if not isinstance(value, dict):
        return None
    diagnosis = value.get("diagnosis")
    actions = value.get("actions")
    if not isinstance(diagnosis, str) or not isinstance(actions, list):
        return None
    from app.services.security_scanner import redact_sensitive_content

    serialized_actions = []
    for action in actions:
        if not isinstance(action, dict):
            return None
        action_type = action.get("action")
        path = action.get("path")
        content = action.get("content")
        if (
            not isinstance(action_type, str)
            or action_type not in _PUBLIC_AUTO_FIX_ACTIONS
            or not isinstance(path, str)
            or not isinstance(content, str)
        ):
            return None
        serialized_actions.append({
            "action": action_type,
            "path": path,
            "content": redact_sensitive_content(content),
        })

    return {
        "diagnosis": redact_sensitive_content(diagnosis),
        "actions": serialized_actions,
    }


def _sanitize_public_repo_url(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    try:
        parsed = urlsplit(value)
        hostname = parsed.hostname or ""
        if not hostname:
            return ""
        if ":" in hostname and not hostname.startswith("["):
            hostname = f"[{hostname}]"
        if parsed.port:
            hostname = f"{hostname}:{parsed.port}"
        return urlunsplit((parsed.scheme, hostname, parsed.path, "", ""))
    except ValueError:
        return ""


def serialize_public_task(task: dict) -> dict:
    """Return established public task fields using explicit nested schemas."""
    if not isinstance(task, dict):
        return {}

    result = {}
    for key in _PUBLIC_REQUIRED_STRING_FIELDS:
        value = task.get(key)
        if isinstance(value, str):
            result[key] = value

    for key in _PUBLIC_OPTIONAL_STRING_FIELDS:
        value = task.get(key)
        if value is None or isinstance(value, str):
            if key in task:
                result[key] = value

    if isinstance(task.get("repo_url"), str):
        result["repo_url"] = _sanitize_public_repo_url(task["repo_url"])

    if type(task.get("security_warning")) is bool:
        result["security_warning"] = task["security_warning"]

    steps = task.get("steps")
    if isinstance(steps, list):
        result["steps"] = [
            serialized_step
            for step in steps
            if (serialized_step := _serialize_task_step(step)) is not None
        ]

    if "security_report" in task:
        report = _serialize_security_report(task["security_report"])
        if report is not None:
            result["security_report"] = report

    if "auto_fix" in task:
        auto_fix = _serialize_auto_fix(task["auto_fix"])
        if auto_fix is not None:
            result["auto_fix"] = auto_fix

    return result


def _serialize_queued_analysis_response(
    status_value: Any,
    task_id: Any,
    message: Any,
) -> dict:
    """Serialize the small, public response returned when analysis is queued."""
    if (
        status_value != "queued"
        or not isinstance(task_id, str)
        or not isinstance(message, str)
    ):
        return {}
    return {"status": status_value, "task_id": task_id, "message": message}


def _require_task_owner(task: dict, current_user: str, is_admin: bool, action: str) -> None:
    task_owner = task.get("user_id")
    if not isinstance(task_owner, str) or not task_owner.strip():
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Forbidden: This task has no verified owner and cannot be {action}.",
        )
    if task_owner != current_user and not is_admin:
        logger.warning(f"Unauthorized {action} attempt for a task owned by another user.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"Forbidden: You do not have permission to {action} this task.",
        )


def _require_task_identity(
    task: dict,
    expected_app_id: Optional[str] = None,
    expected_owner_id: Optional[str] = None,
) -> tuple[str, str]:
    app_id = task.get("app_id")
    owner_id = task.get("user_id")
    if not isinstance(app_id, str) or not app_id.strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task identity is missing or inconsistent.",
        )
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task identity is missing or inconsistent.",
        )
    if (
        (expected_app_id is not None and app_id != expected_app_id)
        or (expected_owner_id is not None and owner_id != expected_owner_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Task identity is missing or inconsistent.",
        )
    return app_id, owner_id
async def fetch_github_token(user_id: str) -> Optional[str]:
    """Fetches the GitHub OAuth token for a user from Clerk with caching and retries."""
    if not settings.CLERK_SECRET_KEY:
        logger.warning("CLERK_SECRET_KEY is not set. Cannot fetch token.")
        return _USER_GITHUB_TOKEN_CACHE.get(user_id)
        
    url = f"https://api.clerk.com/v1/users/{user_id}/oauth_access_tokens/oauth_github"
    headers = {
        "Authorization": f"Bearer {settings.CLERK_SECRET_KEY}",
        "Content-Type": "application/json"
    }
    
    for attempt in range(3):
        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(url, headers=headers)
                response.raise_for_status()
                tokens = response.json()
                if tokens and len(tokens) > 0:
                    token = tokens[0].get("token")
                    if token:
                        _USER_GITHUB_TOKEN_CACHE[user_id] = token
                        return token
        except Exception as e:
            if attempt < 2:
                await asyncio.sleep(0.5 * (attempt + 1))
            else:
                logger.error(
                    "Failed to fetch GitHub token from Clerk for user {} (attempt {}/3, {}).",
                    user_id,
                    attempt + 1,
                    type(e).__name__,
                )

    # Fallback to cached token if previously fetched for this session
    cached = _USER_GITHUB_TOKEN_CACHE.get(user_id)
    if cached:
        logger.info(f"Using cached GitHub token for {user_id}")
        return cached

    return None

async def analyze_repo_task(
    task_id: str,
    repo_url: str,
    branch: str,
    user_id: Optional[str],
    app_id: str,
):
    """
    Background task to clone, analyze, and generate files for a repo.
    """
    task = task_manager.get_task(task_id)
    if (
        not task
        or not isinstance(app_id, str)
        or not app_id.strip()
        or task.get("app_id") != app_id
        or task.get("user_id") != user_id
    ):
        logger.error("Analysis task refused because its server identity is missing or inconsistent.")
        return

    logger.info(f"Starting analysis task {task_id}.")
    
    github_token = None
    if user_id:
        task_manager.update_task(task_id, "authenticating", message="Fetching GitHub token securely...")
        github_token = await fetch_github_token(user_id)
        if not github_token:
            logger.warning(f"Task {task_id}: Could not fetch GitHub token for user {user_id}. Proceeding without auth.")
    
    import time
    
    try:
        # 1. Clone
        task_manager.update_task(task_id, "cloning")
        t0 = time.time()
        workspace = repo_service.clone_repository(
            repo_url,
            branch,
            token=github_token,
            owner_id=task_id,
        )
        t_clone = time.time() - t0
        
        if not workspace:
            logger.error(f"Task {task_id}: Cloning failed.")
            # FIX-9: Diagnose the clone failure reason so we can reclassify
            # invalid/private-repo errors as 'user_error' rather than 'failed'.
            # This prevents user input mistakes from dragging down the success rate.
            clone_error_msg = "Cloning failed."
            url_lower = repo_url.lower()
            is_likely_user_error = False

            # Check for obviously invalid URLs (no github.com domain)
            if "github.com" not in url_lower and "gitlab.com" not in url_lower and "bitbucket.org" not in url_lower:
                clone_error_msg = (
                    f"Cloning failed: '{_sanitize_public_repo_url(repo_url)}' does not appear to be a valid Git host URL. "
                    "Please check the repository URL and try again."
                )
                is_likely_user_error = True
            elif not github_token and not user_id:
                # Anonymous request + clone failed → likely private repo
                clone_error_msg = (
                    "Cloning failed: the repository may be private or the URL is incorrect. "
                    "Connect your GitHub account to deploy private repositories."
                )
                is_likely_user_error = True

            if is_likely_user_error:
                # Mark as user_error (stored separately from failed so it doesn't
                # lower the deployment success rate in analytics).
                task_manager.update_task(
                    task_id, "failed",
                    message=clone_error_msg,
                    failure_category="user_error"
                )
            else:
                task_manager.update_task(task_id, "failed", message=clone_error_msg)
            return

        # 2. Analyze
        task_manager.update_task(task_id, "analyzing")
        t0_analyze = time.time()
        findings = analysis_engine.analyze_directory(workspace)
        t_analyze = time.time() - t0_analyze
        
        # Store estimated duration and language in task manager
        update_kwargs = {"status": "analyzing"}
        if "estimated_duration" in findings:
            update_kwargs["estimated_duration"] = findings["estimated_duration"]
        if "language" in findings:
            update_kwargs["language"] = findings["language"]
            
        task_manager.update_task(task_id, **update_kwargs)

        # AI Refinement if confidence is low
        if findings.get("confidence", 0) < 0.7:
            logger.info(f"Task {task_id}: Low confidence ({findings.get('confidence')}). Requesting AI refinement...")
            findings = await ai_service.refine_analysis(findings)
            # Update task again after refinement with potentially new language/framework
            refine_kwargs = {"status": "analyzing"}
            if "language" in findings: refine_kwargs["language"] = findings["language"]
            if "estimated_duration" in findings: refine_kwargs["estimated_duration"] = findings["estimated_duration"]
            task_manager.update_task(task_id, **refine_kwargs)

        # ── Step 2.5: Security Scan ──────────────────────────────────────────
        task_manager.update_task(task_id, "security_scanning")
        security_report = security_scanner.scan(workspace, findings.get("file_index", {}))

        # Attach the report to findings so it's included in any downstream data.
        findings["security_report"] = security_report.model_dump()
        # FIX-4: Only block the pipeline for CRITICAL security findings.
        # The SecurityReport schema already sets `blocked=True` only when CRITICAL
        # issues are present. HIGH/MEDIUM/LOW are advisory — attach the report and
        # let the deployment continue so the user isn't blocked unnecessarily.
        if not security_report.is_clean and security_report.blocked:
            # CRITICAL findings only — generate files first so the user sees the full picture,
            # then pause and ask for push confirmation.
            logger.warning(
                f"Task {task_id}: CRITICAL security findings — pausing pipeline. "
                f"{security_report.summary}"
            )

            # ── Step 3 (early): generate files regardless so they're ready
            task_manager.update_task(task_id, "generating")
            t0_gen = time.time()
            await file_generator.generate_deployment_files(workspace, findings)
            t_generate = time.time() - t0_gen

            # Store workspace path and github_token on the task so the
            # confirm-push endpoint can resume the pipeline later.
            task = task_manager.tasks[task_id]
            task["workspace_id"] = repo_service.workspace_id_for_owner(
                workspace,
                task_id,
            )
            task["_confirmation_persisted"] = False
            task["_workspace"] = workspace
            task["_github_token"] = github_token
            task["_repo_url"] = repo_url
            task["_findings"] = {
                "language": findings.get("language"),
                "estimated_duration": findings.get("estimated_duration"),
            }

            # Pause — set status to awaiting_push_confirmation
            task_manager.update_task(
                task_id,
                "awaiting_push_confirmation",
                security_report=security_report.model_dump(),
            )
            if not await task_manager.persist_task_now(task_id):
                logger.error(
                    "Task {} could not save its push-confirmation checkpoint.",
                    task_id,
                )
                task.pop("workspace_id", None)
                task.pop("_workspace", None)
                task.pop("_github_token", None)
                try:
                    repo_service.cleanup_workspace(workspace, owner_id=task_id)
                except Exception as cleanup_error:
                    logger.critical(
                        "Analysis workspace cleanup failed for task {} ({}).",
                        task_id,
                        type(cleanup_error).__name__,
                    )
                task_manager.update_task(
                    task_id,
                    "failed",
                    message="Could not safely save push-confirmation state.",
                )
                return
            # Background task ends here; the confirm-push endpoint resumes it.
            return

        elif not security_report.is_clean and not security_report.blocked:
            # HIGH/MEDIUM/LOW findings — attach the report as a warning but continue.
            # The frontend will display a warning banner without blocking the user.
            logger.warning(
                f"Task {task_id}: Non-critical security findings (advisory). "
                f"{security_report.summary} — pipeline continues."
            )
            task_manager.tasks[task_id]["security_report"] = security_report.model_dump()
            task_manager.tasks[task_id]["security_warning"] = True
            # Pipeline continues below — non-critical findings are advisory only.


        # ── Step 3: Generate Deployment Files (clean scan path) ─────────────
        task_manager.update_task(task_id, "generating")
        t0_gen = time.time()
        await file_generator.generate_deployment_files(workspace, findings)
        t_generate = time.time() - t0_gen

        # 4. Push changes if token provided
        t_push = 0
        pushed_sha = None
        if github_token:
            task_manager.update_task(task_id, "pushing")
            logger.info(f"Task {task_id}: Attempting to push changes...")
            t0_push = time.time()
            pushed_sha = repo_service.push_changes(
                workspace,
                token=github_token,
                owner_id=task_id,
            )
            t_push = time.time() - t0_push
            if not pushed_sha:
                raise RuntimeError("Could not push the generated deployment files to GitHub.")

        # 5. Cleanup
        repo_service.cleanup_workspace(workspace, owner_id=task_id)
        
        # Log Timing Summary
        summary_msg = (
            f"⏱️ Deployment Preparation Time Summary:\n"
            f"  - Repository Cloning: {t_clone:.2f}s\n"
            f"  - Deep AI Analysis: {t_analyze:.2f}s\n"
            f"  - Asset Generation: {t_generate:.2f}s\n"
        )
        if github_token:
             summary_msg += f"  - Remote GitHub Push: {t_push:.2f}s\n"
        
        summary_msg += f"  => Total Time Saved: {(t_clone + t_analyze + t_generate + t_push):.2f}s vs Manual Deployment"
        logger.info(summary_msg)
        
        # 6. Trigger Live GitHub Actions Monitoring
        if github_token:
            # We spawn this as a background asyncio task so it doesn't block the HTTP response or Task Manager
            import asyncio
            from app.services.github_actions import github_actions_service
            asyncio.create_task(
                github_actions_service.monitor_workflow(
                    repo_url,
                    github_token,
                    task_id=task_id,
                    head_sha=pushed_sha,
                    app_id=app_id,
                    owner_id=user_id,
                )
            )
        else:    
            update_kwargs = {
                "status": "ready_to_deploy",
                "message": "AI analysis complete and Docker/CI-CD files generated. Connect GitHub account to deploy to Minikube."
            }
            if 'findings' in locals():
                if "language" in findings: update_kwargs["language"] = findings["language"]
                if "estimated_duration" in findings: update_kwargs["estimated_duration"] = findings["estimated_duration"]
                if "security_report" in findings: update_kwargs["security_report"] = findings["security_report"]
            task_manager.update_task(task_id, **update_kwargs)
    except Exception as e:
        logger.error("Task {} failed with {}.", task_id, type(e).__name__)
        fail_kwargs = {"status": "failed", "message": "Analysis failed. Please retry."}
        try:
            if 'findings' in locals():
                if "language" in findings: fail_kwargs["language"] = findings["language"]
                if "estimated_duration" in findings: fail_kwargs["estimated_duration"] = findings["estimated_duration"]
        except Exception:
            pass
        task_manager.update_task(task_id, **fail_kwargs)
        # Ensure cleanup on failure
        try:
            if 'workspace' in locals() and workspace:
                repo_service.cleanup_workspace(workspace, owner_id=task_id)
        except Exception as cleanup_error:
            logger.critical(
                "Analysis workspace cleanup failed for task {} ({}).",
                task_id,
                type(cleanup_error).__name__,
            )


def _resolve_push_workspace(task: dict, task_id: str) -> Optional[str]:
    try:
        workspace = task.get("_workspace")
        if workspace:
            resolved_id = repo_service.workspace_id_for_owner(
                workspace,
                task_id,
            )
            persisted_id = task.get("workspace_id")
            if persisted_id is not None and persisted_id != resolved_id:
                raise PermissionError("Workspace ID does not match the task.")
        else:
            workspace = repo_service.resolve_workspace_for_owner(
                task_id,
                task.get("workspace_id"),
            )
            if workspace:
                resolved_id = repo_service.workspace_id_for_owner(
                    workspace,
                    task_id,
                )
                task["workspace_id"] = resolved_id
        if workspace:
            task["_workspace"] = workspace
        return workspace
    except Exception as error:
        logger.warning(
            "Task {} workspace recovery refused ({}).",
            task_id,
            type(error).__name__,
        )
        raise HTTPException(
            status_code=409,
            detail="Task workspace is unavailable or invalid.",
        ) from None


async def _resume_push(
    task_id: str,
    app_id: str,
    owner_id: str,
    claim_id: Optional[str] = None,
):
    """
    Resumes the deployment pipeline after the user confirms the security push.
    Called by the /confirm-push endpoint as a background task.
    """
    task = task_manager.get_task(task_id)
    if not task:
        logger.error("Confirm-push task was not found.")
        return
    if (
        task.get("_push_confirmation_action") != "confirm"
        or not claim_id
        or task.get("_push_confirmation_claim_id") != claim_id
    ):
        logger.error("Confirm-push task refused without an explicit confirmation.")
        return
    try:
        _require_task_identity(task, app_id, owner_id)
    except HTTPException:
        logger.error("Confirm-push task refused because its server identity is inconsistent.")
        task.pop("_github_token", None)
        task.pop("_push_confirmation_claim_id", None)
        task.pop("push_confirmation_state", None)
        from app.db.mongodb import db
        await db.release_push_confirmation_claim(task_id, claim_id)
        task_manager.release_push_confirmation(task_id, "confirm")
        return

    import time
    try:
        workspace = _resolve_push_workspace(task, task_id)
    except HTTPException:
        from app.db.mongodb import db
        await db.release_push_confirmation_claim(task_id, claim_id)
        task_manager.update_task(
            task_id,
            "failed",
            message="Workspace is not available for push.",
        )
        task.pop("workspace_id", None)
        task.pop("_github_token", None)
        task_manager.complete_push_confirmation(task_id, "confirm")
        return
    github_token = task.get("_github_token")
    repo_url     = task.get("_repo_url", task.get("repo_url", ""))
    meta         = task.get("_findings", {})

    if not workspace:
        logger.error(f"confirm-push: no workspace stored for task {task_id}.")
        from app.db.mongodb import db
        await db.release_push_confirmation_claim(task_id, claim_id)
        task.pop("workspace_id", None)
        task_manager.update_task(task_id, "failed", message="Workspace not available for push.")
        task.pop("_github_token", None)
        task_manager.complete_push_confirmation(task_id, "confirm")
        return

    try:
        from app.db.mongodb import db

        if not await db.begin_confirmed_push(
            task_id,
            app_id,
            owner_id,
            claim_id,
        ):
            logger.warning(
                "Task {} push worker no longer owns its MongoDB confirmation claim.",
                task_id,
            )
            task.pop("_github_token", None)
            task.pop("_push_confirmation_claim_id", None)
            task.pop("push_confirmation_state", None)
            await db.release_push_confirmation_claim(task_id, claim_id)
            task_manager.release_push_confirmation(task_id, "confirm")
            return

        task["push_confirmation_state"] = "confirmed"
        task_manager.update_task(
            task_id,
            "pushing",
            push_confirmation_state="confirmed",
            _sync_to_mongo=False,
        )

        t_push = 0
        pushed_sha = None
        if github_token:
            logger.info(f"Task {task_id}: User confirmed push — pushing changes to GitHub...")
            t0_push = time.time()
            pushed_sha = repo_service.push_changes(
                workspace,
                token=github_token,
                owner_id=task_id,
            )
            t_push = time.time() - t0_push
            if not pushed_sha:
                raise RuntimeError("Could not push the generated deployment files to GitHub.")

        repo_service.cleanup_workspace(workspace, owner_id=task_id)
        task["_workspace"] = None
        task.pop("workspace_id", None)

        if github_token:
            import asyncio
            from app.services.github_actions import github_actions_service
            asyncio.create_task(
                github_actions_service.monitor_workflow(
                    repo_url,
                    github_token,
                    task_id=task_id,
                    head_sha=pushed_sha,
                    app_id=app_id,
                    owner_id=owner_id,
                )
            )
        else:
            update_kwargs = {
                "status": "ready_to_deploy",
                "message": "AI analysis complete and Docker/CI-CD files generated. Connect GitHub account to deploy to Minikube."
            }
            if meta.get("language"):           update_kwargs["language"] = meta["language"]
            if meta.get("estimated_duration"): update_kwargs["estimated_duration"] = meta["estimated_duration"]
            task_manager.update_task(task_id, **update_kwargs)
            if not await task_manager.persist_task_now(task_id):
                logger.error(
                    "Task {} ready-to-deploy state could not be persisted after cleanup.",
                    task_id,
                )

    except Exception as e:
        logger.error("Confirm-push task {} failed with {}.", task_id, type(e).__name__)
        task_manager.update_task(
            task_id,
            "failed",
            message="Push failed. Please retry.",
        )
        try:
            if workspace:
                repo_service.cleanup_workspace(workspace, owner_id=task_id)
        except Exception as cleanup_error:
            logger.critical(
                "Confirm-push workspace cleanup failed for task {} ({}).",
                task_id,
                type(cleanup_error).__name__,
            )
    finally:
        stored_task = task_manager.tasks.get(task_id)
        if stored_task:
            stored_task.pop("_github_token", None)
            stored_task.pop("_push_confirmation_claim_id", None)
            task_manager.complete_push_confirmation(task_id, "confirm")

@router.post("/analyze")
async def start_analysis(
    request: AnalyzeRequest,
    background_tasks: BackgroundTasks,
    authenticated_user: Optional[str] = Depends(get_optional_user_id),
):
    """
    Starts repository analysis and asset generation.
    Mandatory authentication in production to prevent unauthenticated resource consumption.
    Anonymous requests only permitted when explicitly allowed in development mode.
    """
    if not authenticated_user:
        if settings.ENVIRONMENT == "production" or not settings.ALLOW_ANONYMOUS_DEV:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required to analyze repositories.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        effective_user = "anonymous_dev"
    else:
        effective_user = authenticated_user

    task_id = str(uuid.uuid4())
    app_id = uuid.uuid4().hex
    logger.info(f"Received analysis request. Assigned task ID: {task_id}")
    
    # Strictly bind user_id to authenticated identity, ignoring body value
    request.user_id = effective_user

    # Initialize task status with user_id for isolation
    task_manager.update_task(
        task_id,
        "initialized",
        repo_url=_sanitize_public_repo_url(request.repo_url),
        user_id=request.user_id,
        app_id=app_id,
    )
    
    background_tasks.add_task(
        analyze_repo_task,
        task_id,
        request.repo_url,
        request.branch,
        request.user_id,
        app_id,
    )
    
    return _serialize_queued_analysis_response(
        "queued",
        task_id,
        (
            f"Analysis for {_sanitize_public_repo_url(request.repo_url)} "
            "has been started in the background."
        ),
    )


@router.post("/confirm-push/{task_id}")
async def confirm_push(
    task_id: str,
    background_tasks: BackgroundTasks,
    current_user: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
):
    """
    User has reviewed the security findings and approved the GitHub push.
    Resumes the paused pipeline from the awaiting_push_confirmation state.
    Enforces tenant ownership.
    """
    task = task_manager.get_task(task_id)
    if not task:
        # Fallback to MongoDB if server was restarted
        from app.db.mongodb import db
        mongo_task = await db.get_deployment_by_id(task_id)
        if mongo_task:
            resolved_task_id = mongo_task.get("id") or task_id
            task_manager.tasks[resolved_task_id] = mongo_task
            task_id = resolved_task_id
            task = mongo_task

    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")

    _require_task_owner(task, current_user, is_admin is True, "confirm")
    app_id, owner_id = _require_task_identity(task)

    if task.get("push_confirmation_state") == "cancelled":
        raise HTTPException(status_code=409, detail="Push confirmation was cancelled.")
    if (
        task.get("push_confirmation_state") == "confirmed"
        and task.get("status") != "awaiting_push_confirmation"
    ):
        return {
            "status": "resuming",
            "message": "Push confirmation was already accepted; no duplicate push was started.",
        }
    if task.get("status") != "awaiting_push_confirmation":
        raise HTTPException(
            status_code=400,
            detail=f"Task is not awaiting confirmation (current status: {task.get('status')})."
        )

    claim = task_manager.claim_push_confirmation(task_id, "confirm")
    if claim in {"already_claimed", "already_completed"}:
        return {
            "status": "resuming",
            "message": "Push confirmation is already being processed.",
        }
    if claim == "conflict":
        raise HTTPException(status_code=409, detail="A different push action is already in progress.")
    if claim != "claimed":
        raise HTTPException(
            status_code=409,
            detail="Task is not safely recoverable for push confirmation.",
        )

    claim_id = uuid.uuid4().hex
    from app.db.mongodb import db

    if not await db.claim_push_confirmation(
        task_id,
        app_id,
        owner_id,
        "confirm",
        claim_id,
    ):
        task_manager.release_push_confirmation(task_id, "confirm")
        raise HTTPException(
            status_code=409,
            detail="Push confirmation is already being processed or is not recoverable.",
        )

    try:
        workspace = _resolve_push_workspace(task, task_id)
        if not workspace:
            raise HTTPException(
                status_code=409,
                detail="Task workspace is unavailable or invalid.",
            )
    except HTTPException:
        await db.release_push_confirmation_claim(task_id, claim_id)
        task_manager.release_push_confirmation(task_id, "confirm")
        raise

    try:
        if not task.get("_github_token") and task.get("user_id"):
            task["_github_token"] = await fetch_github_token(task["user_id"])
    except Exception:
        from app.db.mongodb import db
        await db.release_push_confirmation_claim(task_id, claim_id)
        task.pop("_github_token", None)
        task_manager.release_push_confirmation(task_id, "confirm")
        raise HTTPException(
            status_code=503,
            detail="GitHub credentials could not be fetched; please retry confirmation.",
        ) from None

    logger.info(f"Task {task_id}: User confirmed push despite security findings. Resuming pipeline.")
    task["push_confirmation_state"] = "confirmed"
    task["_push_confirmation_claim_id"] = claim_id
    try:
        background_tasks.add_task(
            _resume_push,
            task_id,
            app_id,
            owner_id,
            claim_id,
        )
    except Exception:
        task.pop("push_confirmation_state", None)
        task.pop("_push_confirmation_claim_id", None)
        await db.release_push_confirmation_claim(task_id, claim_id)
        task_manager.release_push_confirmation(task_id, "confirm")
        task.pop("_github_token", None)
        raise HTTPException(
            status_code=500,
            detail="Push confirmation could not be scheduled.",
        ) from None
    return {"status": "resuming", "message": "Push confirmed. Deployment pipeline is resuming."}


@router.post("/cancel-push/{task_id}")
async def cancel_push(
    task_id: str,
    current_user: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
):
    """
    User has reviewed the security findings and declined the GitHub push.
    Cleans up the workspace and marks the task as cancelled (not failed).
    Enforces tenant ownership.
    """
    task = task_manager.get_task(task_id)
    if not task:
        from app.db.mongodb import db
        mongo_task = await db.get_deployment_by_id(task_id)
        if mongo_task:
            resolved_task_id = mongo_task.get("id") or task_id
            task_manager.tasks[resolved_task_id] = mongo_task
            task_id = resolved_task_id
            task = mongo_task

    if not task:
        raise HTTPException(status_code=404, detail="Task not found.")

    _require_task_owner(task, current_user, is_admin is True, "cancel")
    app_id, owner_id = _require_task_identity(task)

    if task.get("push_confirmation_state") == "cancelled":
        workspace = _resolve_push_workspace(task, task_id)
        previous_workspace_id = task.get("workspace_id")
        if workspace:
            try:
                repo_service.cleanup_workspace(workspace, owner_id=task_id)
            except Exception as cleanup_error:
                logger.error(
                    "Cancel-push cleanup retry failed for task {} ({}).",
                    task_id,
                    type(cleanup_error).__name__,
                )
                raise HTTPException(
                    status_code=500,
                    detail="Temporary workspace cleanup failed; cancellation remains in progress.",
                ) from None
        task["_workspace"] = None
        task.pop("workspace_id", None)
        if previous_workspace_id and not await task_manager.persist_task_now(task_id):
            task["workspace_id"] = previous_workspace_id
            raise HTTPException(
                status_code=503,
                detail="Cancellation state could not be persisted; please retry.",
            ) from None
        task["_cancellation_persisted"] = True
        return {"status": "cancelled", "message": "Push was already cancelled."}
    if task.get("push_confirmation_state") == "confirmed":
        raise HTTPException(status_code=409, detail="Push confirmation was already accepted.")
    if task.get("status") != "awaiting_push_confirmation":
        raise HTTPException(
            status_code=400,
            detail=f"Task is not awaiting confirmation (current status: {task.get('status')})."
        )

    claim = task_manager.claim_push_confirmation(task_id, "cancel")
    if claim == "already_completed":
        return {"status": "cancelled", "message": "Push was already cancelled."}
    if claim == "already_claimed":
        return {"status": "cancelling", "message": "Cancellation is already in progress."}
    if claim != "claimed":
        raise HTTPException(
            status_code=409,
            detail="Task is not safely recoverable for cancellation.",
        )

    try:
        workspace = _resolve_push_workspace(task, task_id)
        if not workspace:
            raise HTTPException(
                status_code=409,
                detail="Task workspace is unavailable or invalid.",
            )
    except HTTPException:
        task_manager.release_push_confirmation(task_id, "cancel")
        raise

    claim_id = uuid.uuid4().hex
    from app.db.mongodb import db

    if not await db.claim_push_confirmation(
        task_id,
        task.get("app_id", ""),
        task.get("user_id", ""),
        "cancel",
        claim_id,
    ):
        task_manager.release_push_confirmation(task_id, "cancel")
        raise HTTPException(
            status_code=409,
            detail="Push cancellation is already being processed or is not recoverable.",
        )

    if not await db.complete_push_cancellation(
        task_id,
        app_id,
        owner_id,
        claim_id,
    ):
        await db.release_push_confirmation_claim(task_id, claim_id)
        task_manager.release_push_confirmation(task_id, "cancel")
        raise HTTPException(
            status_code=409,
            detail="Push cancellation could not claim the task state.",
        )

    task["status"] = "security_warning"
    task["push_confirmation_state"] = "cancelled"
    task["_cancellation_persisted"] = False
    task["current_message"] = (
        "❌ Push cancelled by user. Security findings were not resolved. "
        "Fix the issues and re-deploy to proceed."
    )
    task["_workspace"] = workspace
    task.pop("_github_token", None)
    workspace_id = task.get("workspace_id")
    try:
        repo_service.cleanup_workspace(workspace, owner_id=task_id)
    except Exception as cleanup_error:
        task_manager.complete_push_confirmation(task_id, "cancel")
        logger.error(
            "Cancel-push cleanup failed for task {} ({}).",
            task_id,
            type(cleanup_error).__name__,
        )
        raise HTTPException(
            status_code=500,
            detail="Cancellation was recorded, but temporary workspace cleanup failed; retry cancellation.",
        ) from None

    task["_workspace"] = None
    task.pop("workspace_id", None)
    logger.info("Task {}: User cancelled push. Workspace cleanup completed.", task_id)
    if not await task_manager.persist_task_now(task_id):
        if workspace_id:
            task["workspace_id"] = workspace_id
        task_manager.complete_push_confirmation(task_id, "cancel")
        raise HTTPException(
            status_code=503,
            detail="Workspace was cleaned, but the cancellation state could not be persisted.",
        ) from None
    task["_cancellation_persisted"] = True
    task_manager.complete_push_confirmation(task_id, "cancel")
    return {"status": "cancelled", "message": "Push cancelled. Workspace cleaned up."}


@router.get("/status/{task_id}")
@router.get("/task/{task_id}")
async def get_task_status(
    task_id: str,
    current_user: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
):
    """
    Retrieves task status and metadata for a specific task ID.
    Enforces authentication and tenant ownership verification.
    Returns 403 Forbidden if the task belongs to another user.
    """
    # 1. Primary: check in-memory store
    task = task_manager.get_task(task_id)
    if task:
        try:
            _require_task_owner(task, current_user, is_admin is True, "view")
        except HTTPException:
            logger.warning(
                f"Unauthorized task access by user '{current_user}' to in-memory task '{task_id}'."
            )
            raise
        return serialize_public_task(task)

    # 2. Fallback: check MongoDB
    from app.db.mongodb import db
    mongo_task = await db.get_deployment_by_id(task_id)
    if mongo_task:
        try:
            _require_task_owner(mongo_task, current_user, is_admin is True, "view")
        except HTTPException:
            logger.warning(
                f"Unauthorized task access by user '{current_user}' to persisted task '{task_id}'."
            )
            raise
        logger.info(
            f"Status lookup: task {task_id} not in memory — serving from MongoDB fallback "
            f"(status={mongo_task.get('status')})."
        )
        return serialize_public_task(mongo_task)

    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found")


@router.get("/tasks")
async def list_recent_tasks(
    current_user: str = Depends(get_current_user_id),
    limit: int = 50,
):
    """
    Returns a deduplicated list of all recent deployment tasks for the authenticated user,
    merging persistent MongoDB records with active in-memory tasks.
    Caller-supplied user_id parameters are ignored to prevent unauthorized data access.
    """
    from app.db.mongodb import db, normalize_repo_url

    effective_user_id = current_user

    # 1. Fetch persistent deployments from MongoDB strictly for this user
    mongo_deployments = await db.list_deployments(user_id=effective_user_id, limit=limit)

    # 2. Fetch in-memory tasks strictly for this user
    in_memory = task_manager.list_tasks(user_id=effective_user_id)

    # 3. Merge: key by normalized repository URL so re-tests always update the same row
    merged_map = {}
    for dep in mongo_deployments:
        key = normalize_repo_url(dep.get("repo_url")).lower() or dep.get("id")
        merged_map[key] = dep

    for task in in_memory:
        key = normalize_repo_url(task.get("repo_url")).lower() or task.get("id")
        if key in merged_map:
            merged_map[key] = {**merged_map[key], **serialize_public_task(task)}
        else:
            merged_map[key] = serialize_public_task(task)

    result = [serialize_public_task(task) for task in merged_map.values()]
    result.sort(key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True)
    return result


@router.get("/stats")
async def get_deployment_analytics(
    current_user: str = Depends(get_current_user_id),
):
    """Retrieves deployment statistics from MongoDB, strictly isolated to the authenticated user."""
    from app.db.mongodb import db
    return await db.get_deployment_stats(user_id=current_user)


class AutoFixRequest(BaseModel):
    repo_url: str
    actions: list
    user_id: Optional[str] = None
    task_id: Optional[str] = None   # the original deployment task to update after auto-fix


@router.post("/auto-fix")
async def trigger_auto_fix(
    request: AutoFixRequest,
    current_user: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
):
    """
    Triggers GitHub Auto-Fix mechanism.
    Strictly binds user_id to authenticated identity, verifies task ownership,
    and retrieves GitHub credentials safely without logging.
    """
    effective_user_id = current_user
    request.user_id = effective_user_id

    # If task_id is supplied, verify ownership of the task
    task_id = None
    app_id = None
    owner_id = None
    actions_to_apply = request.actions
    if request.task_id:
        task = task_manager.get_task(request.task_id)
        if not task:
            from app.db.mongodb import db
            task = await db.get_deployment_by_id(request.task_id)
        if not task:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
        _require_task_owner(task, effective_user_id, is_admin is True, "run auto-fix on")
        app_id, owner_id = _require_task_identity(task)
        task_id = task.get("id") or request.task_id
        task_manager.tasks[task_id] = task
        generated_actions = task_manager.get_generated_auto_fix_actions(task_id)
        if generated_actions is None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Generated auto-fix is no longer available in memory; rerun analysis before applying it.",
            )
        from app.db.mongodb import normalize_repo_url
        if normalize_repo_url(request.repo_url) != normalize_repo_url(task.get("repo_url")):
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Task not found.")
        actions_to_apply = generated_actions

    github_token = await fetch_github_token(effective_user_id)
    if not github_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="User GitHub token could not be retrieved."
        )

    clean_url = request.repo_url.replace(".git", "")
    parts = clean_url.split("/")
    if len(parts) < 2:
        raise HTTPException(status_code=400, detail="Invalid repository URL.")

    owner = parts[-2]
    repo = parts[-1]

    from app.services.github_actions import github_actions_service
    try:
        success = await github_actions_service.apply_auto_fix(
            owner, repo, github_token, actions_to_apply
        )
    finally:
        if task_id:
            task_manager.clear_generated_auto_fix(task_id)

    if not success:
        raise HTTPException(status_code=500, detail="Failed to apply auto-fix to repository.")

    # Re-trigger monitoring for the new pipeline run, threading the original task_id
    import asyncio
    asyncio.create_task(
        github_actions_service.monitor_workflow(
            request.repo_url,
            github_token,
            task_id=task_id,
            app_id=app_id,
            owner_id=owner_id,
        )
    )

    return {"status": "success", "message": "Auto-fix applied successfully. GitHub Actions will trigger a rebuild shortly."}

    return {"status": "success", "message": "Auto-fix applied successfully. GitHub Actions will trigger a rebuild shortly."}
