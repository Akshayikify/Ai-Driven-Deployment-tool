from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.security import OAuth2PasswordRequestForm
from passlib.context import CryptContext
from datetime import timedelta
from typing import List, Optional
from loguru import logger
from app.core.config import settings
from app.core.security import create_access_token, get_current_admin, login_rate_limiter
from app.db.mongodb import get_database, db as mongodb_helper
from motor.motor_asyncio import AsyncIOMotorDatabase
from pydantic import BaseModel

router = APIRouter()

# Password hashing
pwd_context = CryptContext(schemes=["bcrypt"], deprecated="auto")

class Token(BaseModel):
    access_token: str
    token_type: str

class AdminStats(BaseModel):
    total_users: int
    total_deployments: int
    success_rate: float
    failed_rate: float
    running_deployments: int

@router.post("/login", response_model=Token)
async def login(
    request: Request,
    form_data: OAuth2PasswordRequestForm = Depends()
):
    client_ip = request.client.host if request.client else "unknown"
    rate_key = f"{client_ip}:{form_data.username}"

    # 1. Check rate limiter
    if login_rate_limiter.is_rate_limited(rate_key):
        logger.warning(f"Admin login rate limit exceeded for {rate_key}")
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed login attempts. Please wait 60 seconds before retrying.",
        )

    # 2. Check credentials
    if form_data.username != settings.ADMIN_USERNAME or form_data.password != settings.ADMIN_PASSWORD:
        login_rate_limiter.record_failure(rate_key)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Incorrect username or password",
            headers={"WWW-Authenticate": "Bearer"},
        )
    
    # 3. Successful login
    login_rate_limiter.record_success(rate_key)
    access_token_expires = timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    access_token = create_access_token(
        data={"sub": form_data.username}, expires_delta=access_token_expires
    )
    return {"access_token": access_token, "token_type": "bearer"}

@router.get("/stats", response_model=AdminStats)
async def get_admin_stats(
    db: AsyncIOMotorDatabase = Depends(get_database),
    admin: str = Depends(get_current_admin)
):
    users_count = await db.users.count_documents({})
    
    stats = await mongodb_helper.get_deployment_stats() # Total stats
    
    total = stats["total"]
    success = stats["success"]
    failed = stats["failed"]
    running = stats["running"]
    
    success_rate = (success / total * 100) if total > 0 else 0
    failed_rate = (failed / total * 100) if total > 0 else 0
    
    return {
        "total_users": users_count,
        "total_deployments": total,
        "success_rate": round(success_rate, 2),
        "failed_rate": round(failed_rate, 2),
        "running_deployments": running
    }

@router.get("/users")
async def get_all_users(
    db: AsyncIOMotorDatabase = Depends(get_database),
    admin: str = Depends(get_current_admin)
):
    users = await db.users.find().to_list(100)
    # Remove MongoDB _id if it's not serializable or convert to string
    for user in users:
        user["_id"] = str(user["_id"])
    return users

@router.get("/deployments")
async def get_all_deployments(
    db: AsyncIOMotorDatabase = Depends(get_database),
    admin: str = Depends(get_current_admin)
):
    deployments = await db.deployments.find().sort("start_time", -1).to_list(100)
    for dep in deployments:
        dep["_id"] = str(dep["_id"])
    return deployments
