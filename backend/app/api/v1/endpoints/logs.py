from fastapi import APIRouter, Depends, Request, Query, HTTPException, status
from pydantic import BaseModel
from sse_starlette.sse import EventSourceResponse
from app.services.log_streamer import log_streamer
from app.core.security import get_current_admin, sse_ticket_store
import asyncio
from typing import Optional

router = APIRouter()

class SSETicketResponse(BaseModel):
    ticket: str
    expires_in_seconds: int

@router.post("/ticket", response_model=SSETicketResponse)
async def generate_log_stream_ticket(
    admin: str = Depends(get_current_admin),
):
    """
    Issues a short-lived, single-use ticket for establishing an SSE connection.
    Requires administrative Bearer token authentication.
    The ticket expires in 30 seconds and is consumed on first connection.
    Prevents leaking long-lived JWTs in URLs and query strings.
    """
    ticket = sse_ticket_store.issue_ticket(admin)
    return SSETicketResponse(ticket=ticket, expires_in_seconds=30)

@router.get("/stream")
async def stream_logs(
    request: Request,
    ticket: Optional[str] = Query(None, description="Single-use SSE connection ticket"),
):
    """
    SSE endpoint to stream backend operational logs.
    Restricted strictly to holders of a valid single-use SSE ticket.
    The ticket is immediately consumed and invalidated to prevent replay.
    Releases streaming resources upon client disconnection.
    """
    if not ticket:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="SSE connection ticket required. Call POST /logs/ticket with admin Bearer token first.",
        )

    admin_username = sse_ticket_store.consume_ticket(ticket)
    if not admin_username:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid, expired, or already used SSE ticket.",
        )

    async def log_generator():
        try:
            async for log in log_streamer.subscribe():
                if await request.is_disconnected():
                    break
                yield {
                    "data": log
                }
        except asyncio.CancelledError:
            pass

    return EventSourceResponse(log_generator())
