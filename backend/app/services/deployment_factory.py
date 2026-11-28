import os
from typing import Optional
from loguru import logger

from app.core.config import settings
from app.services.deployment_base import BaseDeploymentManager
from app.services.k3s_deployment_manager import K3sDeploymentManager
from app.services.minikube_deployment_manager import MinikubeDeploymentManager


def _in_cluster_configuration_detected() -> bool:
    sa_token_path = "/var/run/secrets/kubernetes.io/serviceaccount/token"
    return os.path.exists(sa_token_path) or "KUBERNETES_SERVICE_HOST" in os.environ


def detect_deployment_target() -> str:
    """
    Detects whether the application is running inside a Kubernetes cluster (K3s)
    or in a local development environment (Minikube).
    """
    configured_target = settings.DEPLOYMENT_TARGET.strip().lower()
    in_cluster = _in_cluster_configuration_detected()

    if settings.ENVIRONMENT == "production":
        if configured_target in {"minikube", "local"}:
            raise ValueError("Production deployments require the configured K3s in-cluster path.")
        if configured_target not in {"auto", "k3s", "production"}:
            raise ValueError("Unsupported production deployment target.")
        if not in_cluster:
            raise RuntimeError(
                "Production deployments require in-cluster Kubernetes configuration."
            )
        return "k3s"

    if configured_target in {"k3s", "production"}:
        return "k3s"
    if configured_target in {"minikube", "local"}:
        return "minikube"
    if configured_target != "auto":
        raise ValueError("Unsupported deployment target.")

    if in_cluster:
        logger.info("Detected in-cluster Kubernetes configuration. Using K3s deployment manager.")
        return "k3s"

    logger.info("No in-cluster Kubernetes markers detected. Defaulting to Minikube deployment manager for local development.")
    return "minikube"

def get_deployment_manager(target: Optional[str] = None) -> BaseDeploymentManager:
    """
    Factory function returning the appropriate deployment manager based on configuration or auto-detection.
    Guards against unintended target manipulation: in production environment or when running in-cluster,
    Minikube selection is rejected.
    """
    requested = None
    if target:
        requested = target.strip().lower()
        requested = {"production": "k3s", "local": "minikube"}.get(requested, requested)
        if requested not in {"k3s", "minikube"}:
            raise ValueError("Unsupported deployment target.")
        if settings.ENVIRONMENT == "production" and requested == "minikube":
            logger.warning("Target manipulation blocked: Minikube is not permitted in production.")
            raise ValueError("Target manipulation rejected: Minikube is not permitted in production.")

    detected = detect_deployment_target()
    if requested == "minikube" and detected == "k3s":
        logger.warning("Target manipulation blocked: Minikube is not permitted in-cluster.")
        raise ValueError("Target manipulation rejected: Minikube is not permitted in production.")
    selected_target = requested or detected

    if selected_target == "k3s":
        return K3sDeploymentManager()
    elif selected_target == "minikube":
        return MinikubeDeploymentManager()
    else:
        raise ValueError("Unsupported deployment target.")
