from fastapi import APIRouter, Depends, HTTPException, Header, Request, status
from app.db.mongodb import get_database, db as mongodb_helper
from motor.motor_asyncio import AsyncIOMotorDatabase
from pymongo.errors import DuplicateKeyError
import httpx
import json
from app.core.config import settings
from app.core.security import get_current_user_id, is_trusted_admin, verify_svix_signature
from loguru import logger
from datetime import datetime, timezone
from typing import Optional

router = APIRouter()

WEBHOOK_EVENT_STATES = frozenset({"processing", "completed", "failed"})
WEBHOOK_STATE_TRANSITIONS = frozenset({
    ("processing", "completed"),
    ("processing", "failed"),
    ("failed", "processing"),
})


def _webhook_unavailable() -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        detail="Webhook processing is temporarily unavailable.",
        headers={"Retry-After": "30"},
    )


async def _transition_webhook_event(
    db: AsyncIOMotorDatabase,
    svix_id: str,
    expected_status: str,
    next_status: str,
    extra_fields: Optional[dict] = None,
) -> None:
    if (
        expected_status not in WEBHOOK_EVENT_STATES
        or next_status not in WEBHOOK_EVENT_STATES
        or (expected_status, next_status) not in WEBHOOK_STATE_TRANSITIONS
    ):
        raise ValueError("Invalid webhook event state transition.")

    update_fields = {
        "status": next_status,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }
    if extra_fields:
        update_fields.update(extra_fields)

    try:
        result = await db.processed_webhooks.update_one(
            {"svix_id": svix_id, "status": expected_status},
            {"$set": update_fields},
        )
    except Exception:
        logger.error("MongoDB failed while persisting a webhook event state transition.")
        raise _webhook_unavailable()

    if (
        getattr(result, "matched_count", 0) != 1
        or getattr(result, "modified_count", 0) != 1
    ):
        logger.error("Webhook event state transition did not update its claimed record.")
        raise _webhook_unavailable()


@router.post("/sync-user")
async def sync_clerk_user(
    clerk_id: str,
    current_user: str = Depends(get_current_user_id),
    is_admin: bool = Depends(is_trusted_admin),
    db: AsyncIOMotorDatabase = Depends(get_database)
):
    """
    Syncs user data from Clerk to MongoDB using the verified caller's Clerk ID.
    Enforces authorization: users may only synchronize their own profile.
    Prevents an attacker from creating or synchronizing another user's identity.
    """
    if current_user != clerk_id and is_admin is not True:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: You cannot synchronize another user's account.",
        )

    if not settings.CLERK_SECRET_KEY:
        raise HTTPException(status_code=500, detail="Clerk Secret Key missing")

    # Fetch user data from Clerk API
    clerk_url = f"https://api.clerk.com/v1/users/{clerk_id}"
    headers = {"Authorization": f"Bearer {settings.CLERK_SECRET_KEY}"}

    clerk_user = {}
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            response = await client.get(clerk_url, headers=headers)
            if response.status_code == 200:
                clerk_user = response.json()
            else:
                logger.warning(f"Clerk API returned status {response.status_code}")
    except httpx.TimeoutException:
        logger.warning(f"Clerk API request timed out for user {clerk_id}. Falling back to basic record.")
    except Exception as e:
        logger.warning(f"Could not reach Clerk API for user {clerk_id}: {e}. Falling back to basic record.")

    # Extract relevant fields (with safe fallbacks)
    email = next((e["email_address"] for e in clerk_user.get("email_addresses", [])), None) if clerk_user else None
    if not email:
        email = f"{clerk_id}@user.local"

    now_iso = datetime.now(timezone.utc).isoformat()
    user_payload = {
        "clerk_id": clerk_id,
        "email": email,
        "first_name": clerk_user.get("first_name"),
        "last_name": clerk_user.get("last_name"),
        "profile_image_url": clerk_user.get("image_url"),
        "last_active_at": now_iso,
        "updated_at": now_iso
    }

    try:
        result = await db.users.update_one(
            {"clerk_id": clerk_id},
            {"$set": user_payload, "$setOnInsert": {"created_at": now_iso}},
            upsert=True
        )

        status_text = "Updated" if result.modified_count > 0 else "Created/Synced"
        logger.info(f"User {clerk_id} {status_text} in MongoDB cluster")
        return {"message": f"User {status_text} successfully in MongoDB cluster", "userId": clerk_id}
    except Exception as e:
        logger.error(f"Failed to store user in MongoDB: {e}")
        raise HTTPException(status_code=500, detail="Failed to store user profile.")

@router.post("/webhook")
async def clerk_webhook(
    request: Request,
    db: AsyncIOMotorDatabase = Depends(get_database)
):
    """
    Endpoint for Clerk Webhooks.
    Cryptographically verifies the Svix webhook signature and timestamp before processing.
    Atomically claims svix-id in MongoDB to prevent duplicate or concurrent execution.
    Tracks 'processing', 'completed', and retryable 'failed' states.
    """
    # 1. Read raw body bytes for signature validation
    body_bytes = await request.body()

    # 2. Extract svix headers
    headers_dict = {
        "svix-id": request.headers.get("svix-id", ""),
        "svix-timestamp": request.headers.get("svix-timestamp", ""),
        "svix-signature": request.headers.get("svix-signature", ""),
    }

    # 3. Verify signature before any database interaction or JSON parsing
    verify_svix_signature(body_bytes, headers_dict)

    svix_id = headers_dict["svix-id"]

    # 4. Atomic claim in MongoDB processed_webhooks collection
    if db is None or not mongodb_helper.webhook_index_ready:
        raise _webhook_unavailable()

    now_dt = datetime.now(timezone.utc)
    claim_result = None
    claim_acquired = False
    try:
        claim_result = await db.processed_webhooks.insert_one({
            "svix_id": svix_id,
            "status": "processing",
            "created_at": now_dt,
            "updated_at": now_dt.isoformat(),
        })
    except DuplicateKeyError:
        try:
            existing = await db.processed_webhooks.find_one({"svix_id": svix_id})
        except Exception:
            logger.error("MongoDB is unavailable while checking the webhook event claim.")
            raise _webhook_unavailable()

        if not existing:
            logger.error("MongoDB could not confirm the existing webhook event claim.")
            raise _webhook_unavailable()

        current_status = existing.get("status")
        if current_status not in WEBHOOK_EVENT_STATES:
            logger.error("Webhook event has an unknown or unsupported persisted status.")
            raise _webhook_unavailable()
        if current_status == "completed":
            logger.info(f"Duplicate webhook {svix_id} already completed. Skipping.")
            return {"status": "ok", "message": "Event already processed."}
        if current_status == "processing":
            logger.warning(f"Concurrent webhook execution detected for {svix_id}. Rejecting duplicate.")
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Webhook event currently being processed by another worker."
            )

        try:
            retry_result = await db.processed_webhooks.update_one(
                {"svix_id": svix_id, "status": "failed"},
                {"$set": {
                    "status": "processing",
                    "updated_at": datetime.now(timezone.utc).isoformat(),
                }},
            )
        except Exception:
            logger.error("MongoDB failed while acquiring a retryable webhook event claim.")
            raise _webhook_unavailable()
        if (
            getattr(retry_result, "matched_count", 0) != 1
            or getattr(retry_result, "modified_count", 0) != 1
        ):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Webhook event currently being re-processed."
            )
        claim_acquired = True
        logger.info(f"Retrying previously failed webhook {svix_id}.")
    except Exception:
        logger.error("MongoDB is unavailable while acquiring the webhook event claim.")
        raise _webhook_unavailable()

    if claim_result is not None:
        if getattr(claim_result, "acknowledged", True) is False:
            logger.error("MongoDB did not acknowledge the webhook event claim.")
            raise _webhook_unavailable()
        claim_acquired = True
    if not claim_acquired:
        logger.error("MongoDB did not confirm acquisition of the webhook event claim.")
        raise _webhook_unavailable()

    try:
        payload = json.loads(body_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        await _transition_webhook_event(
            db,
            svix_id,
            "processing",
            "failed",
            {"error": "Invalid JSON", "failed_at": datetime.now(timezone.utc).isoformat()},
        )
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.")
    if not isinstance(payload, dict):
        await _transition_webhook_event(
            db,
            svix_id,
            "processing",
            "failed",
            {"error": "Invalid JSON", "failed_at": datetime.now(timezone.utc).isoformat()},
        )
        raise HTTPException(status_code=400, detail="Invalid JSON webhook payload.")

    event_type = payload.get("type")
    data = payload.get("data", {})

    try:
        if event_type in ["user.created", "user.updated"]:
            clerk_id = data.get("id")
            if not clerk_id:
                await _transition_webhook_event(
                    db,
                    svix_id,
                    "processing",
                    "completed",
                    {"completed_at": datetime.now(timezone.utc).isoformat(), "note": "Missing clerk_id"},
                )
                return {"status": "ignored", "reason": "missing clerk_id in event data"}

            email = next((e["email_address"] for e in data.get("email_addresses", [])), None)
            now_iso = datetime.now(timezone.utc).isoformat()

            user_payload = {
                "clerk_id": clerk_id,
                "email": email,
                "first_name": data.get("first_name"),
                "last_name": data.get("last_name"),
                "profile_image_url": data.get("image_url"),
                "updated_at": now_iso
            }

            user_result = await db.users.update_one(
                {"clerk_id": clerk_id},
                {"$set": user_payload, "$setOnInsert": {"created_at": now_iso}},
                upsert=True
            )
            if getattr(user_result, "acknowledged", True) is False:
                raise RuntimeError("MongoDB did not acknowledge the user update.")
            logger.info(f"Webhook verified and processed for user: {clerk_id}")
    except Exception:
        logger.error("Webhook event processing failed; recording a retryable failure.")
        await _transition_webhook_event(
            db,
            svix_id,
            "processing",
            "failed",
            {
                "error": "Processing failed",
                "failed_at": datetime.now(timezone.utc).isoformat(),
            },
        )
        raise _webhook_unavailable()

    try:
        await _transition_webhook_event(
            db,
            svix_id,
            "processing",
            "completed",
            {"completed_at": datetime.now(timezone.utc).isoformat()},
        )
    except HTTPException:
        try:
            await _transition_webhook_event(
                db,
                svix_id,
                "processing",
                "failed",
                {
                    "error": "Completion state could not be confirmed",
                    "failed_at": datetime.now(timezone.utc).isoformat(),
                },
            )
        except HTTPException:
            logger.error("Webhook completion failed and the event could not be marked retryable.")
        raise _webhook_unavailable()

    return {"status": "ok"}
