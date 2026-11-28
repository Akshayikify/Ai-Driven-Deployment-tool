import json
import ipaddress
import re
from typing import Any, List, Literal, Optional, Union
from urllib.parse import urlparse, urlsplit
from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PRODUCTION_FRONTEND_ORIGIN = "https://ai-driven-deployment-tool.vercel.app"
DEVELOPMENT_CORS_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:8080",
    "http://127.0.0.1:8080",
    "http://localhost:8000",
    "http://127.0.0.1:8000",
)

INSECURE_JWT_SECRETS = {
    "your-secret-key-here",
    "secret",
    "changeme",
    "jwt-secret",
    "123456",
    "password",
    "default",
}

INSECURE_ADMIN_PASSWORDS = {
    "admin123",
    "admin",
    "password",
    "123456",
    "changeme",
    "root",
}

class Settings(BaseSettings):
    PROJECT_NAME: str = "AI Auto Deployment Backend"
    API_V1_STR: str = "/api/v1"
    
    # CORS Preferences
    CORS_ORIGINS: Union[List[str], str] = []

    @field_validator("CORS_ORIGINS", mode="before")
    @classmethod
    def assemble_cors_origins(cls, v: Union[str, List[str]]) -> Union[List[str], str]:
        if isinstance(v, str):
            cleaned = v.strip()
            if not cleaned.startswith("["):
                return [item.strip() for item in cleaned.split(",") if item.strip()]
            return cleaned
        elif isinstance(v, (list, str)):
            return v
        raise ValueError("CORS_ORIGINS must be a string or list of origins.")

    # MongoDB Settings
    MONGO_URI: str = ""
    MONGO_DB_NAME: str = "ai_deployment_tool"

    # Kubernetes & Deployment Target Settings
    DEPLOYMENT_TARGET: str = "auto"  # "auto", "k3s", "minikube"
    TARGET_NAMESPACE: str = "autodeploy-apps"
    K8S_APP_PULL_SECRET: str = "ghcr-pull-secret"
    APPS_BASE_DOMAIN: Optional[str] = None
    APPS_TLS_SECRET_NAME: Optional[str] = None
    APPS_ROUTING_MODE: str = "subdomain"  # "subdomain" or "path"
    K8S_TRAEFIK_INGRESS_CLASS: str = "traefik"

    # Environment
    ENVIRONMENT: Literal["development", "production"] = "development"
    ALLOW_ANONYMOUS_DEV: bool = False  # Only permissible when ENVIRONMENT == "development"
    DEBUG: bool = False
    GOOGLE_API_KEY: str = ""
    GEMINI_MODEL: str = "gemini-flash-latest"
    OPENROUTER_API_KEY: str = ""
    OPENROUTER_MODEL: str = "google/gemini-2.5-flash"
    GROQ_API_KEY: str = ""
    GROQ_MODEL: str = "openai/gpt-oss-120b"
    CLERK_SECRET_KEY: str = ""
    CLERK_PEM_PUBLIC_KEY: Optional[str] = None
    CLERK_ISSUER: Optional[str] = None
    CLERK_JWKS_URL: Optional[str] = None
    CLERK_AUDIENCE: Optional[str] = None
    CLERK_WEBHOOK_SECRET: Optional[str] = None
    
    # Admin Credentials
    ADMIN_USERNAME: str = "admin"
    ADMIN_PASSWORD: str = "admin123"
    JWT_SECRET_KEY: str = "your-secret-key-here"
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = 30

    @model_validator(mode="after")
    def validate_production_security(self) -> "Settings":
        """
        Enforces strict production secret validation before the application serves requests.
        Ensures development configuration remains usable without blocking local engineers.
        Never prints or reflects secret values in exception messages.
        """
        configured_origins = self.CORS_ORIGINS
        if isinstance(configured_origins, str):
            try:
                configured_origins = (
                    json.loads(configured_origins)
                    if configured_origins.strip().startswith("[")
                    else [item.strip() for item in configured_origins.split(",") if item.strip()]
                )
            except json.JSONDecodeError:
                raise ValueError("CORS_ORIGINS must be a list of exact origins.") from None
        if not isinstance(configured_origins, list) or any(
            not isinstance(origin, str) for origin in configured_origins
        ):
            raise ValueError("CORS_ORIGINS must be a list of exact origins.")

        effective_origins = [PRODUCTION_FRONTEND_ORIGIN]
        effective_origins.extend(configured_origins)
        if self.ENVIRONMENT == "development":
            effective_origins.extend(DEVELOPMENT_CORS_ORIGINS)

        validated_origins = []
        for origin in effective_origins:
            candidate = origin.strip()
            if not candidate or any(character.isspace() for character in candidate):
                raise ValueError("CORS_ORIGINS contains a malformed origin.")
            if "*" in candidate:
                raise ValueError("CORS_ORIGINS must not contain wildcard origins.")
            try:
                parsed_origin = urlsplit(candidate)
                hostname = parsed_origin.hostname
                port = parsed_origin.port
            except ValueError:
                raise ValueError("CORS_ORIGINS contains a malformed origin.") from None
            allowed_schemes = {"https"} if self.ENVIRONMENT == "production" else {"http", "https"}
            if (
                parsed_origin.scheme not in allowed_schemes
                or not hostname
                or parsed_origin.username is not None
                or parsed_origin.password is not None
                or parsed_origin.path
                or parsed_origin.query
                or parsed_origin.fragment
                or "?" in candidate
                or "#" in candidate
                or parsed_origin.netloc.endswith(":")
            ):
                raise ValueError("CORS_ORIGINS must contain valid exact origins.")
            normalized_host = hostname.lower().rstrip(".")
            try:
                ipaddress.ip_address(normalized_host)
                is_ip_address = True
            except ValueError:
                is_ip_address = False
            hostname_labels = normalized_host.split(".")
            valid_dns_name = all(
                len(label) <= 63
                and re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in hostname_labels
            )
            if (
                len(normalized_host) > 253
                or not (is_ip_address or valid_dns_name)
                or (self.ENVIRONMENT == "production" and not is_ip_address and len(hostname_labels) < 2)
                or (port is not None and port < 1)
            ):
                raise ValueError("CORS_ORIGINS contains a malformed origin.")
            if self.ENVIRONMENT == "production":
                try:
                    is_loopback = ipaddress.ip_address(normalized_host).is_loopback
                except ValueError:
                    is_loopback = (
                        normalized_host == "localhost"
                        or normalized_host.endswith(".localhost")
                    )
                if is_loopback:
                    raise ValueError("Production CORS origins cannot use loopback hosts.")
            default_port = 443 if parsed_origin.scheme == "https" else 80
            normalized_netloc = normalized_host
            if ":" in normalized_host and not normalized_host.startswith("["):
                normalized_netloc = f"[{normalized_host}]"
            if port is not None and port != default_port:
                normalized_netloc = f"{normalized_netloc}:{port}"
            validated_origins.append(f"{parsed_origin.scheme}://{normalized_netloc}")
        self.CORS_ORIGINS = list(dict.fromkeys(validated_origins))

        if self.ENVIRONMENT == "development" and not self.MONGO_URI.strip():
            self.MONGO_URI = "mongodb://localhost:27017"
        elif self.MONGO_URI:
            mongo_uri = urlparse(self.MONGO_URI)
            if (
                any(character.isspace() for character in self.MONGO_URI)
                or mongo_uri.scheme not in {"mongodb", "mongodb+srv"}
                or not mongo_uri.hostname
            ):
                raise ValueError("MONGO_URI must be a valid mongodb:// or mongodb+srv:// URI.")

        if self.ENVIRONMENT == "production":
            # 1. JWT Signing Key Policy
            jwt_sec = self.JWT_SECRET_KEY
            if not jwt_sec or not jwt_sec.strip():
                raise ValueError("Production configuration error: JWT_SECRET_KEY must not be empty.")
            if jwt_sec.strip().lower() in INSECURE_JWT_SECRETS:
                raise ValueError("Production configuration error: Insecure placeholder detected for JWT_SECRET_KEY.")
            if len(jwt_sec.strip()) < 32:
                raise ValueError("Production configuration error: JWT_SECRET_KEY must be at least 32 characters long.")

            # 2. Admin Password Policy
            admin_pwd = self.ADMIN_PASSWORD
            if not admin_pwd or not admin_pwd.strip():
                raise ValueError("Production configuration error: ADMIN_PASSWORD must not be empty.")
            if admin_pwd.strip().lower() in INSECURE_ADMIN_PASSWORDS:
                raise ValueError("Production configuration error: Insecure default detected for ADMIN_PASSWORD.")
            if len(admin_pwd.strip()) < 12:
                raise ValueError("Production configuration error: ADMIN_PASSWORD must be at least 12 characters long.")

            # 3. Clerk Webhook Secret (if configured)
            # 4. Anonymous dev setting forbidden in production
            if self.ALLOW_ANONYMOUS_DEV:
                raise ValueError("Production configuration error: ALLOW_ANONYMOUS_DEV cannot be enabled in production.")

            # 5. DEBUG mode must be disabled in production
            if self.DEBUG:
                raise ValueError("Production configuration error: DEBUG cannot be enabled in production.")

            mongo_uri = urlparse(self.MONGO_URI)
            if (
                not self.MONGO_URI.strip()
                or any(character.isspace() for character in self.MONGO_URI)
                or mongo_uri.scheme not in {"mongodb", "mongodb+srv"}
                or not mongo_uri.hostname
            ):
                raise ValueError("Production configuration error: an explicit valid MONGO_URI is required.")
            hostname = mongo_uri.hostname.lower().rstrip(".")
            try:
                loopback_host = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback_host = hostname == "localhost" or hostname.endswith(".localhost")
            if loopback_host:
                raise ValueError("Production configuration error: MONGO_URI cannot use a loopback host.")

            issuer = urlparse(self.CLERK_ISSUER or "")
            if (
                any(character.isspace() for character in (self.CLERK_ISSUER or ""))
                or issuer.scheme != "https"
                or not issuer.hostname
            ):
                raise ValueError("Production configuration error: a valid HTTPS CLERK_ISSUER is required.")
            if not (self.CLERK_PEM_PUBLIC_KEY or self.CLERK_JWKS_URL):
                raise ValueError(
                    "Production configuration error: CLERK_PEM_PUBLIC_KEY or CLERK_JWKS_URL is required."
                )
            if not self.CLERK_SECRET_KEY.strip():
                raise ValueError(
                    "Production configuration error: CLERK_SECRET_KEY is required for GitHub OAuth integration."
                )
            if self.CLERK_JWKS_URL:
                jwks_url = urlparse(self.CLERK_JWKS_URL)
                if (
                    any(character.isspace() for character in self.CLERK_JWKS_URL)
                    or jwks_url.scheme != "https"
                    or not jwks_url.hostname
                ):
                    raise ValueError("Production configuration error: CLERK_JWKS_URL must use HTTPS.")

            webhook_secret = (self.CLERK_WEBHOOK_SECRET or "").strip()
            if (
                len(webhook_secret) < 32
                or webhook_secret.lower() in {"whsec_placeholder", "secret", "changeme", "replace-me"}
            ):
                raise ValueError(
                    "Production configuration error: a valid CLERK_WEBHOOK_SECRET is required."
                )

            if not self.APPS_TLS_SECRET_NAME or not self.APPS_TLS_SECRET_NAME.strip():
                raise ValueError(
                    "Production configuration error: APPS_TLS_SECRET_NAME is required for ingress TLS."
                )
            tls_secret_name = self.APPS_TLS_SECRET_NAME.strip()
            if len(tls_secret_name) > 253 or any(
                not label
                or len(label) > 63
                or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", label)
                for label in tls_secret_name.split(".")
            ):
                raise ValueError(
                    "Production configuration error: APPS_TLS_SECRET_NAME must be a valid Kubernetes Secret name."
                )

        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        case_sensitive=True,
        extra="ignore",
        hide_input_in_errors=True,
    )

settings = Settings()
