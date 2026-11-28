import datetime
from datetime import timezone, timedelta
from typing import Optional, Dict, Any, Tuple
import secrets
import hmac
import hashlib
import base64
from urllib.parse import urlparse
import httpx
from fastapi import Depends, HTTPException, Header, Query, Request, status
from jose import jwt, jwk, JWTError
from jose.exceptions import ExpiredSignatureError, JWTClaimsError
from loguru import logger

from app.core.config import settings

ALLOWED_ALGORITHMS = ["HS256", "RS256"]

class ClerkKeyManager:
    """
    Manages and caches Clerk public keys / JWKS for RS256 cryptographic verification.
    Enforces production requirements: trusted endpoints, key rotation, timeout protections.
    """
    def __init__(self):
        self._cache: Dict[str, Any] = {}
        self._custom_pem: Optional[str] = None
        self._custom_jwks_url: Optional[str] = None

    def set_custom_pem(self, pem_key: Optional[str]):
        """Allows injecting or resetting a PEM key dynamically (e.g. for unit testing)."""
        self._custom_pem = pem_key

    def set_custom_jwks_url(self, url: Optional[str]):
        """Allows injecting a custom JWKS URL dynamically (e.g. for testing)."""
        if url:
            self._validate_jwks_url(url)
        self._custom_jwks_url = url

    def register_jwk(self, kid: str, key_dict: dict):
        """Allows directly registering a JWK key in memory for testing."""
        self._cache[kid] = jwk.construct(key_dict)

    def clear_cache(self):
        self._cache.clear()
        self._custom_pem = None
        self._custom_jwks_url = None

    @staticmethod
    def _validate_jwks_url(url: str):
        parsed = urlparse(url)
        if parsed.scheme != "https" and not (settings.DEBUG or settings.ENVIRONMENT == "development"):
            raise ValueError(f"Insecure JWKS URL scheme '{parsed.scheme}'; https required in production.")
        if not parsed.netloc:
            raise ValueError("Invalid JWKS URL: missing network location / hostname.")

    async def get_key_for_token(self, token_header: dict) -> Any:
        # 1. Directly configured PEM public key (setting or injected)
        pem = self._custom_pem or settings.CLERK_PEM_PUBLIC_KEY
        if pem:
            return pem

        kid = token_header.get("kid")
        # 2. Check cached JWK by key ID
        if kid and kid in self._cache:
            return self._cache[kid]

        # 3. Fetch from remote JWKS URL if configured
        jwks_url = self._custom_jwks_url or settings.CLERK_JWKS_URL
        if jwks_url:
            self._validate_jwks_url(jwks_url)
            try:
                async with httpx.AsyncClient(timeout=5.0) as client:
                    resp = await client.get(jwks_url)
                    if resp.status_code == 200:
                        jwks_data = resp.json()
                        for key_data in jwks_data.get("keys", []):
                            k_id = key_data.get("kid")
                            if k_id:
                                self._cache[k_id] = jwk.construct(key_data)
                        if kid and kid in self._cache:
                            return self._cache[kid]
            except Exception as e:
                logger.warning(f"Failed to fetch Clerk JWKS from {jwks_url}: {e}")

        # 4. If single cached key without kid match, return first available
        if self._cache and not kid:
            return next(iter(self._cache.values()))

        return None

clerk_key_manager = ClerkKeyManager()


# ---------------------------------------------------------------------------
# Single-use SSE Ticket Store
# ---------------------------------------------------------------------------
class SSETicketStore:
    """
    Manages single-use, short-lived cryptographic tickets for SSE connections.
    Replaces passing long-lived JWTs in URLs.
    Tickets expire in 30 seconds, are invalidated immediately upon first use,
    and are never logged.
    """
    def __init__(self, ttl_seconds: int = 30):
        self.ttl = ttl_seconds
        # ticket -> (admin_username, expiry_datetime)
        self._tickets: Dict[str, Tuple[str, datetime.datetime]] = {}

    def issue_ticket(self, admin_username: str) -> str:
        self._cleanup()
        ticket = secrets.token_urlsafe(32)
        expire = datetime.datetime.now(timezone.utc) + timedelta(seconds=self.ttl)
        self._tickets[ticket] = (admin_username, expire)
        return ticket

    def consume_ticket(self, ticket: str) -> Optional[str]:
        self._cleanup()
        if not ticket or ticket not in self._tickets:
            return None
        admin_username, expire = self._tickets.pop(ticket)
        if datetime.datetime.now(timezone.utc) > expire:
            return None
        return admin_username

    def _cleanup(self):
        now = datetime.datetime.now(timezone.utc)
        expired = [t for t, (_, exp) in self._tickets.items() if now > exp]
        for t in expired:
            self._tickets.pop(t, None)

sse_ticket_store = SSETicketStore()


# ---------------------------------------------------------------------------
# In-memory Login Rate Limiter
# ---------------------------------------------------------------------------
class LoginRateLimiter:
    """
    Rate limits repeated failed login attempts per IP / identifier.
    Max 5 failed attempts per 60 seconds before a temporary lockout.
    """
    def __init__(self, max_attempts: int = 5, window_seconds: int = 60):
        self.max_attempts = max_attempts
        self.window = window_seconds
        # key -> [timestamps]
        self._attempts: Dict[str, list] = {}

    def is_rate_limited(self, key: str) -> bool:
        self._cleanup(key)
        attempts = self._attempts.get(key, [])
        return len(attempts) >= self.max_attempts

    def record_failure(self, key: str):
        self._cleanup(key)
        now = datetime.datetime.now(timezone.utc).timestamp()
        if key not in self._attempts:
            self._attempts[key] = []
        self._attempts[key].append(now)

    def record_success(self, key: str):
        self._attempts.pop(key, None)

    def _cleanup(self, key: str):
        now = datetime.datetime.now(timezone.utc).timestamp()
        if key in self._attempts:
            self._attempts[key] = [t for t in self._attempts[key] if now - t < self.window]
            if not self._attempts[key]:
                self._attempts.pop(key, None)

login_rate_limiter = LoginRateLimiter()


async def verify_jwt_token(token: str) -> Dict[str, Any]:
    """
    Cryptographically verifies a JWT token.
    Supports:
    - RS256 for asymmetric Clerk authentication tokens (verified against Clerk public key / JWKS).
    - HS256 for internal / admin application-issued tokens (verified against JWT_SECRET_KEY).

    Rejects malformed tokens, unsupported algorithms, invalid signatures, expired tokens,
    wrong issuers, and wrong audiences with HTTP 401.
    Never falls back to unverified claims.
    """
    if not token or not isinstance(token, str):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed: Missing or invalid token format.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        header = jwt.get_unverified_header(token)
    except JWTError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed: Malformed token header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    alg = header.get("alg")
    if not alg or alg not in ALLOWED_ALGORITHMS:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Authentication failed: Unsupported signing algorithm '{alg}'.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    payload: Dict[str, Any] = {}

    if alg == "HS256":
        try:
            payload = jwt.decode(
                token,
                settings.JWT_SECRET_KEY,
                algorithms=["HS256"],
                options={
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                }
            )
        except ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Token has expired.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except JWTClaimsError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Authentication failed: Claim validation error: {e}",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except JWTError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Invalid token signature.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    elif alg == "RS256":
        key = await clerk_key_manager.get_key_for_token(header)
        if not key:
            logger.error("No Clerk public key or JWKS available to verify RS256 token.")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Clerk public key not available for signature verification.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        decode_options = {
            "verify_signature": True,
            "verify_exp": True,
            "verify_nbf": True,
        }
        expected_iss = settings.CLERK_ISSUER
        if not expected_iss and settings.ENVIRONMENT == "production":
            logger.error("CLERK_ISSUER must be configured in production for RS256 token verification.")
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Clerk issuer configuration is required in production.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if expected_iss:
            decode_options["verify_iss"] = True

        expected_aud = settings.CLERK_AUDIENCE
        if expected_aud:
            decode_options["verify_aud"] = True

        try:
            payload = jwt.decode(
                token,
                key,
                algorithms=["RS256"],
                issuer=expected_iss if expected_iss else None,
                audience=expected_aud if expected_aud else None,
                options=decode_options,
            )
        except ExpiredSignatureError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Token has expired.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except JWTClaimsError as e:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=f"Authentication failed: Claim validation error: {e}",
                headers={"WWW-Authenticate": "Bearer"},
            )
        except JWTError:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication failed: Invalid token signature.",
                headers={"WWW-Authenticate": "Bearer"},
            )

    # Validate subject identity
    sub = payload.get("sub") or payload.get("user_id") or payload.get("clerk_id")
    if not sub or str(sub).lower() in ("anonymous", "none", ""):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication failed: Missing subject claim in token.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    return payload


async def get_current_user_id(
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> str:
    """
    Extracts and cryptographically validates the authenticated user ID from Authorization Bearer token.
    Rejects unauthenticated callers or arbitrary identity headers with HTTP 401.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required: Missing or invalid Authorization Bearer header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    token = authorization.split("Bearer ", 1)[1].strip()
    payload = await verify_jwt_token(token)
    user_id = payload.get("sub") or payload.get("user_id") or payload.get("clerk_id")
    return str(user_id)


async def get_optional_user_id(
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> Optional[str]:
    """
    Optional user extractor for development or public read endpoints.
    Never used to bypass production deployment authorization.
    """
    if not authorization or not authorization.startswith("Bearer "):
        return None
    try:
        return await get_current_user_id(authorization=authorization)
    except HTTPException:
        return None


async def get_current_admin(
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> str:
    """
    Cryptographically verifies that the caller has administrative privileges via Bearer token.
    Used for standard admin endpoints and issuing SSE tickets.
    """
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Admin authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    auth_token = authorization.split("Bearer ", 1)[1].strip()
    payload = await verify_jwt_token(auth_token)
    token_header = jwt.get_unverified_header(auth_token)
    username = payload.get("sub")

    if token_header.get("alg") != "HS256" or username != settings.ADMIN_USERNAME:
        logger.warning("Unauthorized administrative access attempt.")
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Forbidden: Administrative privileges required.",
        )

    return str(username)


async def is_trusted_admin(
    authorization: Optional[str] = Header(None, alias="Authorization"),
) -> bool:
    """Return whether the verified bearer token is the server-issued admin identity."""
    if not authorization or not authorization.startswith("Bearer "):
        return False
    try:
        await get_current_admin(authorization=authorization)
        return True
    except HTTPException:
        return False


def verify_svix_signature(
    payload_body: bytes,
    headers: Dict[str, str],
    webhook_secret: Optional[str] = None,
    tolerance_seconds: int = 300,
) -> bool:
    """
    Cryptographically verifies Svix webhook signatures per Svix spec without third-party dependencies.
    Header requirements:
    - svix-id: Unique message identifier
    - svix-timestamp: Unix timestamp in seconds
    - svix-signature: Space-separated signatures, each formatted as 'v1,<base64_sig>'

    Protects against replay attacks via timestamp tolerance check.
    """
    secret = webhook_secret or settings.CLERK_WEBHOOK_SECRET
    if not secret:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Clerk webhook secret is not configured on the server."
        )

    msg_id = headers.get("svix-id")
    msg_timestamp = headers.get("svix-timestamp")
    msg_signature = headers.get("svix-signature")

    if not msg_id or not msg_timestamp or not msg_signature:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Svix webhook verification headers."
        )

    # 1. Verify timestamp to prevent replay attacks
    try:
        ts = int(msg_timestamp)
        now = int(datetime.datetime.now(timezone.utc).timestamp())
        if abs(now - ts) > tolerance_seconds:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Webhook event timestamp outside tolerance window."
            )
    except ValueError:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Svix timestamp header format."
        )

    # 2. Extract base64 secret bytes (handle whsec_ prefix if present)
    if secret.startswith("whsec_"):
        secret_content = secret[len("whsec_"):]
    else:
        secret_content = secret

    try:
        secret_bytes = base64.b64decode(secret_content)
    except Exception:
        secret_bytes = secret.encode("utf-8")

    # 3. Construct signature payload: f"{msg_id}.{msg_timestamp}.{body_str}"
    to_sign = f"{msg_id}.{msg_timestamp}.".encode("utf-8") + payload_body
    computed_digest = hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()
    expected_b64 = base64.b64encode(computed_digest).decode("utf-8")

    # 4. Compare with passed signatures
    passed_signatures = msg_signature.split(" ")
    matched = False
    for item in passed_signatures:
        parts = item.split(",", 1)
        if len(parts) == 2 and parts[0] == "v1":
            if hmac.compare_digest(parts[1], expected_b64):
                matched = True
                break

    if not matched:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid Svix webhook signature."
        )

    return True


def create_access_token(data: dict, expires_delta: Optional[timedelta] = None) -> str:
    """Creates an HS256 signed JWT for administrative / internal access."""
    to_encode = data.copy()
    now = datetime.datetime.now(timezone.utc)
    if expires_delta:
        expire = now + expires_delta
    else:
        expire = now + timedelta(minutes=settings.ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire, "nbf": now})
    return jwt.encode(to_encode, settings.JWT_SECRET_KEY, algorithm="HS256")
