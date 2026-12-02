from typing import Dict, Any, Optional
import asyncio
import datetime
import threading
from loguru import logger

from app.services.task_persistence import serialize_task_for_persistence


class TaskManager:
    def __init__(self):
        # In-memory store for now. In production, use Redis or Database.
        self.tasks: Dict[str, Any] = {}
        # Legacy alias map retained for compatibility with existing in-memory state.
        self.task_aliases: Dict[str, str] = {}
        self._pending_persistence: Dict[str, set] = {}
        self._persistence_lock = threading.Lock()
        self._confirmation_lock = threading.Lock()

    def update_task(self, task_id: str, status: str, message: str = "", user_id: Optional[str] = None, **kwargs):
        """
        Updates the status of a specific task.
        Status options: 'cloning', 'analyzing', 'generating', 'pushing', 'building', 'deploying', 'completed', 'failed'
        """
        sync_to_mongo = kwargs.pop("_sync_to_mongo", True)
        if task_id not in self.tasks:
            repo_url = kwargs.get("repo_url", "Unknown")

            self.tasks[task_id] = {
                "id": task_id,
                "user_id": user_id,
                "created_at": datetime.datetime.now().isoformat(),
                "start_time": datetime.datetime.now(),
                "repo_url": repo_url,
                "environment": kwargs.get("environment", "production"),
                "commit": kwargs.get("commit", "N/A"),
                "duration": kwargs.get("duration", "-"),
                "steps": [
                    {"id": "upload",   "title": "Code Uploaded",  "description": "Project files successfully uploaded to the platform", "status": "completed", "timestamp": "Just now"},
                    {"id": "analyze",  "title": "AI Analysis",    "description": "Analyzing project structure and dependencies", "status": "pending"},
                    {"id": "security", "title": "Security Scan",  "description": "Scanning for hardcoded secrets and API keys", "status": "pending"},
                    {"id": "build",    "title": "Build Process",  "description": "Building application for deployment", "status": "pending"},
                    {"id": "minikube_deploy", "title": "Deploying To Minikube", "description": "Preparing Kubernetes manifests", "status": "pending"},
                    {"id": "minikube_deployment", "title": "Creating Deployment", "description": "Applying deployment manifest to cluster", "status": "pending"},
                    {"id": "minikube_service", "title": "Creating Service", "description": "Applying service manifest to cluster", "status": "pending"},
                    {"id": "minikube_pods", "title": "Waiting For Pods", "description": "Waiting for pods to be in Running state", "status": "pending"},
                    {"id": "minikube_live", "title": "Application Live", "description": "Deployment is live on local Minikube cluster", "status": "pending"},
                ],
                "current_message": "Task initialized",
                "status": "pending"
            }
        
        task = self.tasks[task_id]
        
        if user_id and task.get("user_id") and task["user_id"] != user_id:
            raise ValueError("A task's authenticated owner cannot be changed.")
        if (
            "app_id" in kwargs
            and task.get("app_id")
            and kwargs["app_id"] != task["app_id"]
        ):
            raise ValueError("A task's application identity cannot be changed.")

        # If user_id was provided later, update it (though it should be provided at creation)
        if user_id:
            task["user_id"] = user_id
            
        # Update extra fields if provided
        for key, value in kwargs.items():
            task[key] = value

        if status == "cloning":
            self._update_step(task, "analyze", "active")
            task["current_message"] = "Cloning repository..."
            task["status"] = "running"
        elif status == "analyzing":
            self._update_step(task, "analyze", "active")
            task["current_message"] = "Analyzing project structure..."
            task["status"] = "running"
        elif status == "security_scanning":
            self._update_step(task, "analyze", "completed")
            self._update_step(task, "security", "active")
            task["current_message"] = "🔍 Scanning for hardcoded secrets and API keys..."
            task["status"] = "running"
        elif status == "security_failed":
            # Security alerts are treated as warnings only — they do NOT mark the
            # deployment as failed and are NOT persisted to MongoDB.
            # The frontend still sees the findings for display purposes.
            self._update_step(task, "security", "failed")
            task["current_message"] = f"⚠️ Security findings detected (not stored): {message}"
            task["status"] = "security_warning"  # distinct non-failed status
            # Store the security report dict on the task for the frontend to display
            if "security_report" in kwargs:
                task["security_report"] = kwargs["security_report"]
            # Calculate duration
            if "start_time" in task:
                diff = datetime.datetime.now() - task["start_time"]
                seconds = int(diff.total_seconds())
                task["duration"] = f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s"
        elif status == "awaiting_push_confirmation":
            # Pipeline has generated files but paused — waiting for the user to
            # explicitly approve or cancel the GitHub push after reviewing findings.
            self._update_step(task, "security", "failed")   # amber warning icon on Security step
            self._update_step(task, "build", "pending")     # downstream steps remain pending
            task["current_message"] = (
                "⏸️ Security findings detected. Awaiting your confirmation to push to GitHub."
            )
            task["status"] = "awaiting_push_confirmation"
            if "security_report" in kwargs:
                task["security_report"] = kwargs["security_report"]
        elif status == "generating":
            self._update_step(task, "security", "completed")
            self._update_step(task, "build", "active")
            task["current_message"] = "Generating deployment files..."
            task["status"] = "running"
        elif status == "pushing":
            self._update_step(task, "build", "active")
            task["current_message"] = "Pushing changes to GitHub..."
            task["status"] = "running"
        elif status == "building":
            self._update_step(task, "analyze", "completed")
            self._update_step(task, "build", "active")
            task["current_message"] = "GitHub Actions Pipeline: Building..."
            task["status"] = "running"
        elif status == "deploying":
            self._update_step(task, "build", "completed")
            self._update_step(task, "minikube_deploy", "active")
            task["current_message"] = "GitHub Actions Pipeline: Deploying..."
            task["status"] = "running"
        elif status == "deploying_to_minikube":
            self._update_step(task, "build", "completed")
            self._update_step(task, "minikube_deploy", "active")
            task["current_message"] = "Deploying to Minikube..."
            task["status"] = "running"
        elif status == "creating_deployment":
            self._update_step(task, "minikube_deploy", "completed")
            self._update_step(task, "minikube_deployment", "active")
            task["current_message"] = "Creating Kubernetes Deployment..."
            task["status"] = "running"
        elif status == "creating_service":
            self._update_step(task, "minikube_deployment", "completed")
            self._update_step(task, "minikube_service", "active")
            task["current_message"] = "Creating Kubernetes Service..."
            task["status"] = "running"
        elif status == "waiting_for_pods":
            self._update_step(task, "minikube_service", "completed")
            self._update_step(task, "minikube_pods", "active")
            task["current_message"] = "Waiting for pods to be in Running state..."
            task["status"] = "running"
        elif status == "application_live":
            self._update_step(task, "minikube_pods", "completed")
            self._update_step(task, "minikube_live", "completed")
            task["current_message"] = "Application Live!"
            task["status"] = "success"
            
            # Calculate duration
            if "start_time" in task:
                diff = datetime.datetime.now() - task["start_time"]
                seconds = int(diff.total_seconds())
                if seconds < 60:
                    task["duration"] = f"{seconds}s"
                else:
                    task["duration"] = f"{seconds // 60}m {seconds % 60}s"
        elif status == "ready_to_deploy":
            self._update_step(task, "upload", "completed")
            self._update_step(task, "analyze", "completed")
            self._update_step(task, "security", "completed")
            self._update_step(task, "build", "pending")
            task["current_message"] = message or "AI analysis complete and deployment files generated."
            task["status"] = "ready_to_deploy"
            if "start_time" in task:
                diff = datetime.datetime.now() - task["start_time"]
                seconds = int(diff.total_seconds())
                task["duration"] = f"{seconds}s" if seconds < 60 else f"{seconds // 60}m {seconds % 60}s"
        elif status == "completed":
            self._update_step(task, "analyze", "completed")
            self._update_step(task, "build", "completed")
            self._update_step(task, "minikube_deploy", "completed")
            self._update_step(task, "minikube_deployment", "completed")
            self._update_step(task, "minikube_service", "completed")
            self._update_step(task, "minikube_pods", "completed")
            self._update_step(task, "minikube_live", "completed")
            task["current_message"] = "Deployment complete!"
            task["status"] = "success"
            
            # Calculate duration
            if "start_time" in task:
                diff = datetime.datetime.now() - task["start_time"]
                seconds = int(diff.total_seconds())
                if seconds < 60:
                    task["duration"] = f"{seconds}s"
                else:
                    task["duration"] = f"{seconds // 60}m {seconds % 60}s"
        elif status == "failed":
            task["current_message"] = f"Error: {message}"
            task["status"] = "failed"
            # Calculate duration even on failure
            if "start_time" in task:
                diff = datetime.datetime.now() - task["start_time"]
                seconds = int(diff.total_seconds())
                if seconds < 60:
                    task["duration"] = f"{seconds}s"
                else:
                    task["duration"] = f"{seconds // 60}m {seconds % 60}s"
            
            # Mark current active steps as pending or failed
            for step in task["steps"]:
                if step["status"] == "active":
                    step["status"] = "pending"
            
        task["updated_at"] = datetime.datetime.now().isoformat()
        logger.debug(f"Task {task_id} updated to {status}")
        
        # Async sync to MongoDB for analytics and history.
        # Skip storage if the task is in an advisory / pre-deployment state.
        _skip_statuses = {"security_warning", "awaiting_push_confirmation", "ready_to_deploy"}
        if not sync_to_mongo:
            logger.debug("Task {}: MongoDB sync deferred to explicit lifecycle persistence.", task_id)
        elif task.get("status") in _skip_statuses:
            logger.debug(
                f"Task {task_id}: Skipping MongoDB sync — status is '{task.get('status')}' "
                f"(explicit lifecycle persistence is handled separately)."
            )
        else:
            try:
                from app.db.mongodb import db

                snapshot = serialize_task_for_persistence(task)
                persistence_task = asyncio.create_task(
                    db.store_deployment_data(snapshot)
                )
                self._track_persistence_task(task_id, persistence_task)
            except Exception as e:
                logger.warning(
                    "Failed to trigger MongoDB sync for task {} ({}).",
                    task_id,
                    type(e).__name__,
                )

    async def _store_task_snapshot(self, snapshot: dict) -> bool:
        from app.db.mongodb import db

        try:
            stored = await db.store_deployment_data(snapshot)
        except Exception as error:
            logger.error(
                "MongoDB task persistence failed for task {} ({}).",
                snapshot.get("id", "<unknown>"),
                type(error).__name__,
            )
            return False
        return stored is True

    def _track_persistence_task(self, task_id: str, persistence_task) -> None:
        if not isinstance(persistence_task, asyncio.Task):
            return
        with self._persistence_lock:
            self._pending_persistence.setdefault(task_id, set()).add(
                persistence_task
            )

        def discard(completed_task):
            try:
                if completed_task.result() is not True:
                    logger.error("MongoDB did not persist task {}.", task_id)
            except Exception as error:
                logger.error(
                    "MongoDB task persistence failed for task {} ({}).",
                    task_id,
                    type(error).__name__,
                )
            with self._persistence_lock:
                pending = self._pending_persistence.get(task_id)
                if pending is not None:
                    pending.discard(completed_task)
                    if not pending:
                        self._pending_persistence.pop(task_id, None)

        persistence_task.add_done_callback(discard)

    async def persist_task_now(self, task_id: str) -> bool:
        """Persist the current sanitized task state and report database failure."""
        current_loop = asyncio.get_running_loop()
        with self._persistence_lock:
            pending = tuple(self._pending_persistence.get(task_id, ()))

        pending_in_loop = [
            task for task in pending
            if task.get_loop() is current_loop and not task.done()
        ]
        if any(
            task.get_loop() is not current_loop and not task.done()
            for task in pending
        ):
            logger.error(
                "Cannot persist task {} while a prior update is pending on another event loop.",
                task_id,
            )
            return False
        if pending_in_loop:
            await asyncio.gather(*pending_in_loop, return_exceptions=True)

        task = self.tasks.get(task_id)
        if task is None:
            logger.error("Cannot persist missing task {}.", task_id)
            return False
        try:
            snapshot = serialize_task_for_persistence(task)
        except Exception as error:
            logger.error(
                "Refusing to persist task {} ({}).",
                task_id,
                type(error).__name__,
            )
            return False

        stored = await self._store_task_snapshot(snapshot)
        if not stored:
            logger.error("MongoDB did not persist task {}.", task_id)
            return False
        if task.get("status") == "awaiting_push_confirmation":
            task["_confirmation_persisted"] = True
        return True

    def claim_push_confirmation(self, task_id: str, action: str) -> str:
        if action not in {"confirm", "cancel"}:
            raise ValueError("Invalid push confirmation action.")
        with self._confirmation_lock:
            task = self.tasks.get(task_id)
            if task is None:
                return "missing"
            claimed_action = task.get("_push_confirmation_action")
            if claimed_action:
                if claimed_action != action:
                    return "conflict"
                return (
                    "already_completed"
                    if task.get("_push_confirmation_completed") is True
                    else "already_claimed"
                )
            if task.get("status") != "awaiting_push_confirmation":
                return "not_awaiting"
            if task.get("_confirmation_persisted") is False:
                return "not_persisted"
            task["_push_confirmation_action"] = action
            return "claimed"

    def release_push_confirmation(self, task_id: str, action: str) -> None:
        with self._confirmation_lock:
            task = self.tasks.get(task_id)
            if task and task.get("_push_confirmation_action") == action:
                task.pop("_push_confirmation_action", None)
                task.pop("_push_confirmation_completed", None)

    def complete_push_confirmation(self, task_id: str, action: str) -> None:
        with self._confirmation_lock:
            task = self.tasks.get(task_id)
            if task and task.get("_push_confirmation_action") == action:
                task["_push_confirmation_completed"] = True

    def set_generated_auto_fix(self, task_id: str, auto_fix: Any) -> bool:
        """Retain generated patch content only in this process for manual application."""
        if not isinstance(auto_fix, dict):
            return False
        diagnosis = auto_fix.get("diagnosis")
        actions = auto_fix.get("actions")
        if not isinstance(diagnosis, str) or not isinstance(actions, list):
            return False

        normalized_actions = []
        for action in actions:
            if not isinstance(action, dict):
                return False
            action_type = action.get("action")
            path = action.get("path")
            content = action.get("content")
            if (
                not isinstance(action_type, str)
                or action_type not in {"create_file", "modify_file"}
                or not isinstance(path, str)
                or not isinstance(content, str)
            ):
                return False
            normalized_actions.append({
                "action": action_type,
                "path": path,
                "content": content,
            })

        task = self.tasks.get(task_id)
        if task is None:
            return False
        task["auto_fix"] = {"diagnosis": diagnosis, "actions": normalized_actions}
        task["_auto_fix_raw_available"] = True
        return True

    def get_generated_auto_fix_actions(self, task_id: str) -> Optional[list]:
        task = self.tasks.get(task_id)
        if not task or task.get("_auto_fix_raw_available") is not True:
            return None
        auto_fix = task.get("auto_fix")
        if not isinstance(auto_fix, dict) or not isinstance(auto_fix.get("actions"), list):
            return None
        return auto_fix["actions"]

    def clear_generated_auto_fix(self, task_id: str) -> None:
        task = self.tasks.get(task_id)
        if task is not None:
            task.pop("auto_fix", None)
            task.pop("_auto_fix_raw_available", None)

    def _update_step(self, task: dict, step_id: str, status: str):
        for step in task["steps"]:
            if step["id"] == step_id:
                # Don't downgrade status (e.g., from completed to active)
                if status == "active" and step["status"] == "completed":
                    return
                step["status"] = status
                if status in ("completed", "failed"):
                    step["timestamp"] = datetime.datetime.now().strftime("%H:%M:%S")
                break

    def get_task(self, task_id: str) -> Optional[Dict[str, Any]]:
        if task_id in self.tasks:
            return self.tasks[task_id]
        # Fallback to alias if an older task was superseded by a re-test
        aliased_id = self.task_aliases.get(task_id)
        if aliased_id and aliased_id in self.tasks:
            return self.tasks[aliased_id]
        return None

    def list_tasks(self, user_id: Optional[str] = None) -> list:
        from app.db.mongodb import normalize_repo_url
        all_tasks = list(self.tasks.values())
        if user_id:
            all_tasks = [t for t in all_tasks if t.get("user_id") == user_id]

        # Deduplicate by normalized repo_url so only the latest run for each repo is returned
        seen_repos = set()
        deduped = []
        for t in sorted(all_tasks, key=lambda x: str(x.get("updated_at") or x.get("created_at") or ""), reverse=True):
            r_url = normalize_repo_url(t.get("repo_url")).lower()
            if r_url:
                if r_url in seen_repos:
                    continue
                seen_repos.add(r_url)
            deduped.append(t)
        return deduped

task_manager = TaskManager()
