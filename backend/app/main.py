from contextlib import asynccontextmanager
import sys
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from app.core.config import settings
from app.core.logging_config import setup_logging
from app.db.mongodb import db
from app.api.v1.api_router import api_router

# Initialize logging
logger = setup_logging()

@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Lifespan starting: initializing resources...")
    try:
        # Startup: Connect to MongoDB
        await db.connect_to_mongo()
        logger.info("Application startup complete.")
        yield
    finally:
        lifespan_exception = sys.exc_info()[1]
        try:
            await db.close_mongo_connection()
        except BaseException:
            if lifespan_exception is None:
                raise
            logger.error("MongoDB cleanup failed while handling a lifespan exception.")
        else:
            logger.info("Application shutdown complete.")

app = FastAPI(
    title=settings.PROJECT_NAME,
    lifespan=lifespan,
    debug=settings.DEBUG
)

# CORS origins are fully merged and validated by Settings before the app starts.
_allowed_origins = list(settings.CORS_ORIGINS)

app.add_middleware(
    CORSMiddleware,
    allow_origins=_allowed_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["*"],
)

# Include API Router
app.include_router(api_router, prefix=settings.API_V1_STR)

@app.get("/health")
def health_check():
    return {"status": "Backend is running", "database": "Connected" if db.client else "Disconnected"}


@app.get("/ready")
async def readiness_check():
    if not await db.verify_connection():
        raise HTTPException(status_code=503, detail="Database unavailable")
    return {"status": "ready", "database": "Connected"}
 
