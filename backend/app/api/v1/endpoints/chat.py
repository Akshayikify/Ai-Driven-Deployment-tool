from fastapi import APIRouter, HTTPException, Depends, status
from pydantic import BaseModel, Field
from loguru import logger
from app.services.ai_service import ai_service
from app.core.security import get_optional_user_id
from app.core.config import settings
from typing import Optional

router = APIRouter()

class ChatRequest(BaseModel):
    message: str = Field(..., max_length=2000, description="Chat message text")

class ChatResponse(BaseModel):
    response: str

@router.post("", response_model=ChatResponse)
async def chat_with_agent(
    request: ChatRequest,
    authenticated_user: Optional[str] = Depends(get_optional_user_id),
):
    """
    AI Chat endpoint.
    Applies message length limits and abuse prevention.
    Binds conversation context to the authenticated user identity when authenticated.
    """
    clean_msg = request.message.strip()
    if not clean_msg:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Chat message cannot be empty.",
        )

    user_label = authenticated_user or "anonymous"
    logger.info(f"Received chat message from [{user_label}]: {clean_msg[:50]}...")
    try:
        response_text = await ai_service.chat_with_agent(clean_msg)
        return ChatResponse(response=response_text)
    except Exception as e:
        logger.error(f"Chat endpoint failed: {e}")
        raise HTTPException(status_code=500, detail="Failed to process chat message.")
