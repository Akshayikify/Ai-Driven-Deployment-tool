from fastapi import APIRouter, HTTPException, Query, Depends, status
from pydantic import BaseModel
from typing import Optional, Dict, Any
from datetime import datetime, timezone
import re
import uuid
from loguru import logger

from app.core.config import settings
from app.core.security import get_current_user_id, get_optional_user_id, is_trusted_admin
from app.db.mongodb import get_database, normalize_repo_url
from app.services.deployment_factory import get_deployment_manager
from app.services.task_manager import task_manager

router = APIRouter()

class DeployRequest(BaseModel):
    repo_url: str
    ghcr_image: str
    user_id: Optional[str] = None
    target: Optional[str] = None
    app_id: Optional[str] = None

# Backward compatibility alias
MinikubeDeployRequest = DeployRequest


def _matches_repo(doc_record: dict, target_repo: str) -> bool:
    """Verifies that a database deployment record matches the requested repository."""
    clean_target = target_repo.strip().lower().replace(".git", "").rstrip("/")
    target_basename = clean_target.split("/")[-1] if "/" in clean_target else clean_target

    for key in ("repo_url", "normalized_repo_url", "repo_name"):
        val = doc_record.get(key)
        if val:
            clean_val = str(val).strip().lower().replace(".git", "").rstrip("/")
            val_basename = clean_val.split("/")[-1] if "/" in clean_val else clean_val
            if target_basename in (val_basename, clean_val) or clean_target in (clean_val, val_basename):
                return True
    return False


@router.post("/minikube")
@router.post("/k8s")
async def trigger_deployment(
    request: DeployRequest,
    authenticated_user: Optional[str] = Depends(get_optional_user_id),
):
    """
    Triggers deployment for a given GHCR image using the configured deployment manager
    (auto-detected K3s in-cluster or Minikube for local dev).
    Enforces mandatory authentication in production; anonymous deployment is only permitted
    when explicitly enabled in development mode.
    """
    # 1. Enforce authentication rules
    if not authenticated_user:
        if settings.ENVIRONMENT == "production" or not settings.ALLOW_ANONYMOUS_DEV:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required for deployment operations.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        # Development mode anonymous fallback
        effective_user = "anonymous_dev"
    else:
        effective_user = authenticated_user

    # Bind request user_id strictly to verified identity
    request.user_id = effective_user

    clean_url = request.repo_url.replace(".git", "")
    repo_name = clean_url.split("/")[-1]

    try:
        manager = get_deployment_manager(request.target)
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid deployment target configuration.",
        ) from None
    except RuntimeError:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Deployment service is unavailable due to server configuration.",
        ) from None

    # Create a unique task ID only after deployment target validation succeeds.
    task_id = str(uuid.uuid4())
    app_id = uuid.uuid4().hex
    task_manager.update_task(
        task_id,
        "initialized",
        repo_url=request.repo_url,
        user_id=request.user_id,
        app_id=app_id,
    )

    result = await manager.deploy(
        task_id=task_id,
        repo_name=repo_name,
        ghcr_image=request.ghcr_image,
        token=None,
        app_id=app_id,
        owner_id=effective_user,
    )

    if result.get("deployment_status") == "success":
        return {
            "status": "success",
            "deployment_url": result.get("application_url", ""),
            "app_id": app_id,
            "pod_name": result.get("pod_name", ""),
        }
    else:
        raise HTTPException(
            status_code=500,
            detail=f"Deployment failed: {result.get('error', 'Unknown error')}"
        )


@router.delete("/app/{repo_name}")
async def delete_deployed_application(
    repo_name: str,
    app_id: Optional[str] = Query(None, description="Unique application instance ID"),
    target: Optional[str] = Query(None, description="Target cluster (k3s or minikube)"),
    user_id: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
    db: Any = Depends(get_database),
):
    """
    Deletes application resources (Deployment, Service, Ingress) for a specific application instance.
    Enforces authentication and strict ownership verification before invoking the deletion manager.
    """
    clean_repo = repo_name.strip().lower().replace(".git", "").rstrip("/")
    repo_basename = clean_repo.split("/")[-1] if "/" in clean_repo else clean_repo

    # 1. Retrieve the corresponding deployment record from MongoDB
    doc = None
    if db is not None:
        if app_id:
            id_filter = {
                "$or": [
                    {"app_id": app_id},
                    {"id": app_id},
                    {"task_id": app_id},
                    {"previous_task_ids": app_id},
                ]
            }
            doc = await db.deployments.find_one(id_filter)

        if not doc:
            repo_filter = {
                "$or": [
                    {"normalized_repo_url": clean_repo},
                    {"normalized_repo_url": repo_basename},
                    {"repo_name": repo_basename},
                    {"repo_url": {"$regex": f"/{re.escape(repo_basename)}(\\.git)?$", "$options": "i"}},
                ]
            }
            if app_id:
                repo_filter["$and"] = [{"app_id": app_id}]
            doc = await db.deployments.find_one(repo_filter)

    # Fallback to in-memory task_manager if DB record not found or DB degraded
    if not doc:
        if app_id:
            task = task_manager.get_task(app_id)
            if not task:
                for t_id, t_data in task_manager.tasks.items():
                    if t_data.get("app_id") == app_id:
                        task = t_data
                        break
            if task:
                doc = task
        else:
            for t_id, t_data in task_manager.tasks.items():
                t_repo = (t_data.get("repo_url") or "").rstrip("/").replace(".git", "").split("/")[-1].lower()
                if t_repo == repo_basename:
                    doc = t_data
                    break

    # 2. Reject non-existent deployments with 404 (avoids resource exposure)
    if not doc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Application deployment '{repo_name}' (app_id={app_id or 'any'}) not found."
        )

    # 3. Verify repository identity
    if not _matches_repo(doc, repo_name):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Deployment record does not match repository '{repo_name}'."
        )

    # 4. Verify application instance ID if supplied
    if app_id:
        doc_app_id = doc.get("app_id") or doc.get("id") or doc.get("task_id")
        doc_prev_ids = doc.get("previous_task_ids") or []
        if doc_app_id != app_id and app_id not in doc_prev_ids:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Deployment record does not match application instance ID '{app_id}'."
            )

    # 5. Verify ownership: must match authenticated user_id
    owner_id = doc.get("user_id")
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deployment ownership is missing; refusing Kubernetes deletion.",
        )
    if is_admin is not True and owner_id != user_id:
        logger.warning(
            f"Unauthorized deletion attempt: user '{user_id}' attempted to delete "
            f"deployment owned by '{owner_id}' (repo='{repo_name}', app_id='{app_id}')"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: You do not have permission to delete this application deployment."
        )

    # 6. Only call Kubernetes deletion manager after authorization succeeds
    effective_app_id = doc.get("app_id") or doc.get("id")
    if not isinstance(effective_app_id, str) or not effective_app_id.strip():
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Deployment application ID is missing; refusing Kubernetes deletion.",
        )
    manager = get_deployment_manager(target)
    success = await manager.delete_application(
        repo_name=repo_name,
        app_id=effective_app_id,
        owner_id=owner_id,
    )

    if not success:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Failed to delete Kubernetes application resources."
        )

    # 7. Update status in MongoDB and task manager
    if db is not None:
        try:
            update_filter = {"_id": doc["_id"]} if "_id" in doc else {"id": doc.get("id")}
            await db.deployments.update_one(
                update_filter,
                {"$set": {"status": "deleted", "deleted_at": datetime.now(timezone.utc).isoformat()}}
            )
        except Exception as e:
            logger.error(f"Failed to mark deployment as deleted in DB: {e}")

    if effective_app_id and effective_app_id in task_manager.tasks:
        task_manager.tasks.pop(effective_app_id, None)

    return {
        "status": "success",
        "message": f"Application '{repo_name}' (app_id={effective_app_id}) deleted successfully."
    }
