from abc import ABC, abstractmethod
from typing import Dict, Any, Optional

class BaseDeploymentManager(ABC):
    """
    Abstract base class for Kubernetes deployment managers.
    Enables pluggable deployment targets (e.g. Minikube for local development,
    K3s for production).
    """

    @abstractmethod
    async def deploy(
        self,
        task_id: str,
        repo_name: str,
        ghcr_image: str,
        token: Optional[str] = None,
        app_id: Optional[str] = None,
        owner_id: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Orchestrates application deployment to the target cluster.
        Returns a dict containing 'deployment_status', 'application_url', 'pod_name', etc.
        """
        pass

    @abstractmethod
    async def delete_application(
        self,
        repo_name: str,
        app_id: Optional[str] = None,
        namespace: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> bool:
        """
        Deletes all resources associated with a specific application instance.
        """
        pass

    @abstractmethod
    async def check_readiness(self) -> tuple[bool, str]:
        """
        Checks cluster readiness to accept new deployments.
        Must be scoped appropriately (e.g. namespace-scoped for production).
        """
        pass
