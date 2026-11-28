import asyncio
import datetime
import os
import re
from typing import Dict, Any, Optional, List
from loguru import logger
import yaml

from kubernetes import client, config
from kubernetes.client.exceptions import ApiException

from app.core.config import settings
from app.services.deployment_base import BaseDeploymentManager
from app.services.k8s_generator import (
    APPLICATION_ID_LABEL,
    MANAGED_BY_LABEL,
    MANAGED_BY_VALUE,
    OWNER_LABEL,
    make_resource_name,
    ownership_labels,
    generate_deployment_yaml,
    generate_service_yaml,
    generate_ingress_yaml,
    detect_container_port,
)
from app.services.task_manager import task_manager

FORBIDDEN_NAMESPACES = {"default", "kube-system"}

class K3sDeploymentManager(BaseDeploymentManager):
    """
    Production Kubernetes deployment manager for K3s clusters.
    Uses the official Kubernetes Python client, mounted ServiceAccount token,
    strict namespace isolation (autodeploy-apps), pre-provisioned imagePullSecrets,
    and Traefik Ingress routing without requiring kubectl or Docker socket access.
    """

    def __init__(
        self,
        namespace: Optional[str] = None,
        apps_api: Optional[client.AppsV1Api] = None,
        core_api: Optional[client.CoreV1Api] = None,
        networking_api: Optional[client.NetworkingV1Api] = None,
    ):
        configured_namespace = settings.TARGET_NAMESPACE
        if not isinstance(configured_namespace, str) or not configured_namespace.strip():
            raise ValueError("TARGET_NAMESPACE must be a non-empty application namespace.")
        selected_namespace = namespace or configured_namespace
        if selected_namespace in FORBIDDEN_NAMESPACES:
            raise ValueError(
                f"Deployment into forbidden namespace '{selected_namespace}' rejected. "
                "User workloads must only run in dedicated application namespaces."
            )
        if selected_namespace != configured_namespace:
            raise ValueError("Namespace override rejected; deployments are restricted to TARGET_NAMESPACE.")
        self._namespace = configured_namespace

        self.pull_secret_name = settings.K8S_APP_PULL_SECRET
        self.base_domain = settings.APPS_BASE_DOMAIN
        self.routing_mode = settings.APPS_ROUTING_MODE
        self.ingress_class = settings.K8S_TRAEFIK_INGRESS_CLASS
        self.tls_secret_name = settings.APPS_TLS_SECRET_NAME

        # Allow dependency injection for unit testing
        if apps_api and core_api and networking_api:
            self.apps_api = apps_api
            self.core_api = core_api
            self.networking_api = networking_api
        else:
            self._init_k8s_clients()

        self._locks: Dict[str, asyncio.Lock] = {}

    @property
    def namespace(self) -> str:
        return self._namespace

    def _validate_namespace(self, requested_namespace: Optional[str] = None) -> None:
        if self.namespace in FORBIDDEN_NAMESPACES or self.namespace != settings.TARGET_NAMESPACE:
            raise ValueError("K3s operations are restricted to the configured application namespace.")
        if requested_namespace in FORBIDDEN_NAMESPACES:
            raise ValueError(f"Operation in forbidden namespace '{requested_namespace}' rejected.")
        if requested_namespace is not None and requested_namespace != self.namespace:
            raise ValueError("Namespace override rejected; operations are restricted to TARGET_NAMESPACE.")

    def _ensure_tls_configuration(self) -> None:
        if settings.ENVIRONMENT == "production" and not self.tls_secret_name:
            raise ValueError("Production deployment requires a configured TLS Secret name.")

    @staticmethod
    def _resource_metadata_value(resource: Any, key: str) -> Any:
        metadata = resource.get("metadata") if isinstance(resource, dict) else getattr(resource, "metadata", None)
        if isinstance(metadata, dict):
            if key == "resource_version":
                return metadata.get("resource_version", metadata.get("resourceVersion"))
            return metadata.get(key)
        return getattr(metadata, key, None)

    @classmethod
    def _set_resource_version(cls, resource: Any, manifest: dict) -> None:
        resource_version = cls._resource_metadata_value(resource, "resource_version")
        if not isinstance(resource_version, str) or not resource_version:
            raise ValueError("Cannot safely update a Kubernetes resource without its resource version.")
        manifest.setdefault("metadata", {})["resourceVersion"] = resource_version

    @classmethod
    def _assert_resource_ownership(cls, resource: Any, expected_labels: Dict[str, str]) -> None:
        metadata = resource.get("metadata") if isinstance(resource, dict) else getattr(resource, "metadata", None)
        if isinstance(metadata, dict):
            labels = metadata.get("labels") or {}
        else:
            labels = getattr(metadata, "labels", None) or {}

        required_labels = (
            MANAGED_BY_LABEL,
            OWNER_LABEL,
            APPLICATION_ID_LABEL,
        )
        if any(not expected_labels.get(key) for key in required_labels):
            raise ValueError("Managed resource manifest is missing required ownership labels.")
        if any(labels.get(key) != expected_labels[key] for key in required_labels):
            raise ValueError("Existing Kubernetes resource has missing or mismatched ownership labels.")

    async def _read_owned_resource(self, api: Any, method_name: str, name: str, expected_labels: Dict[str, str]) -> Any:
        try:
            resource = await asyncio.to_thread(
                getattr(api, method_name),
                name=name,
                namespace=self.namespace,
            )
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise

        self._assert_resource_ownership(resource, expected_labels)
        return resource

    @staticmethod
    def _delete_options(resource: Any) -> client.V1DeleteOptions:
        uid = K3sDeploymentManager._resource_metadata_value(resource, "uid")
        resource_version = K3sDeploymentManager._resource_metadata_value(
            resource,
            "resource_version",
        )
        if not isinstance(uid, str) or not uid or not isinstance(resource_version, str) or not resource_version:
            raise ValueError("Cannot safely delete a Kubernetes resource without its UID and resource version.")
        return client.V1DeleteOptions(
            preconditions=client.V1Preconditions(
                uid=uid,
                resource_version=resource_version,
            )
        )

    def _init_k8s_clients(self):
        """Uses the in-cluster ServiceAccount in production and local config only in development."""
        if settings.ENVIRONMENT == "production":
            try:
                config.load_incluster_config()
            except Exception as exc:
                logger.error("Production in-cluster Kubernetes configuration is unavailable.")
                raise RuntimeError(
                    "Production Kubernetes in-cluster configuration is unavailable."
                ) from exc
            logger.info("Loaded in-cluster Kubernetes configuration via ServiceAccount.")
        else:
            try:
                config.load_incluster_config()
                logger.info("Loaded in-cluster Kubernetes configuration via ServiceAccount.")
            except config.ConfigException:
                try:
                    config.load_kube_config()
                    logger.info("Loaded local kubeconfig.")
                except Exception as e:
                    logger.warning(
                        f"Could not load in-cluster or local kubeconfig: {e}. "
                        "API operations will fail unless mocked."
                    )

        self.apps_api = client.AppsV1Api()
        self.core_api = client.CoreV1Api()
        self.networking_api = client.NetworkingV1Api()

    def _get_lock(self, key: str) -> asyncio.Lock:
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def check_readiness(self) -> tuple[bool, str]:
        """
        Namespace-scoped cluster readiness check.
        Verifies API connectivity and namespace accessibility without requiring
        cluster-wide permissions such as 'get nodes'.
        """
        self._validate_namespace()
        try:
            # Perform a lightweight list query scoped strictly to the target namespace
            await asyncio.to_thread(
                self.core_api.list_namespaced_pod,
                namespace=self.namespace,
                limit=1,
            )
            return True, f"Target namespace '{self.namespace}' is accessible and ready."
        except ApiException as e:
            err_msg = f"Kubernetes API check failed for namespace '{self.namespace}': {e.reason} ({e.status})"
            logger.error(err_msg)
            return False, err_msg
        except Exception as e:
            err_msg = f"Failed to connect to Kubernetes API: {e}"
            logger.error(err_msg)
            return False, err_msg

    def _extract_port_from_image(self, repo_name: str) -> int:
        """Heuristic port detection based on repo name."""
        return detect_container_port(repo_name)

    async def deploy(
        self,
        task_id: str,
        repo_name: str,
        ghcr_image: str,
        token: Optional[str] = None,
        app_id: Optional[str] = None,
        container_port: Optional[int] = None,
        replicas: int = 1,
        owner_id: Optional[str] = None,
        **kwargs
    ) -> Dict[str, Any]:
        """
        Deploys an application container to the K3s cluster.
        Creates/updates Deployment, ClusterIP Service, and Traefik Ingress.
        Monitors rollout and returns the live application URL.
        """
        self._validate_namespace(kwargs.pop("namespace", None))
        if not isinstance(app_id, str) or not app_id.strip():
            raise ValueError("A server-generated application ID is required.")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("A verified application owner is required.")
        owner_id = owner_id.strip()
        deployment_name = make_resource_name(repo_name, app_id)
        service_name = make_resource_name(repo_name, app_id, suffix="service")
        ingress_name = make_resource_name(repo_name, app_id, suffix="ingress")
        port = container_port or self._extract_port_from_image(repo_name)

        async with self._get_lock(app_id):
            try:
                task_manager.update_task(
                    task_id,
                    "deploying_to_minikube",
                    message="Connecting to Kubernetes cluster...",
                    user_id=owner_id,
                    app_id=app_id,
                )

                # 1. Namespace readiness check
                ready, detail = await self.check_readiness()
                if not ready:
                    task_manager.update_task(task_id, "failed", message=detail)
                    return {"deployment_status": "failed", "error": detail}

                self._ensure_tls_configuration()

                # 2. Generate manifests
                task_manager.update_task(task_id, "creating_deployment", message="Generating manifests...")
                dep_yaml = generate_deployment_yaml(
                    repo_name=repo_name,
                    ghcr_image=ghcr_image,
                    container_port=port,
                    replicas=replicas,
                    pull_secret_name=self.pull_secret_name,
                    image_pull_policy="Always",
                    namespace=self.namespace,
                    app_id=app_id,
                    enable_pod_security=True,
                    owner_id=owner_id,
                )
                svc_yaml = generate_service_yaml(
                    repo_name=repo_name,
                    container_port=port,
                    service_type="ClusterIP",  # ClusterIP for Ingress routing
                    namespace=self.namespace,
                    app_id=app_id,
                    owner_id=owner_id,
                )
                ing_yaml = generate_ingress_yaml(
                    repo_name=repo_name,
                    service_name=service_name,
                    service_port=80,
                    app_id=app_id,
                    namespace=self.namespace,
                    base_domain=self.base_domain,
                    routing_mode=self.routing_mode,
                    ingress_class=self.ingress_class,
                    tls_secret_name=self.tls_secret_name,
                    owner_id=owner_id,
                )

                dep_dict = yaml.safe_load(dep_yaml)
                svc_dict = yaml.safe_load(svc_yaml)
                ing_dict = yaml.safe_load(ing_yaml)

                # 3. Apply manifests via Kubernetes client
                task_manager.update_task(task_id, "creating_deployment", message="Applying Deployment...")
                await self._apply_deployment(dep_dict)

                task_manager.update_task(task_id, "creating_service", message="Applying Service and Ingress...")
                await self._apply_service(svc_dict)
                await self._apply_ingress(ing_dict)

                # 4. Wait for rollout and pod readiness
                task_manager.update_task(task_id, "waiting_for_pods", message="Waiting for pods to be ready...")
                pod_res = await self._wait_for_rollout(deployment_name, app_id, timeout=300)
                if pod_res["status"] != "success":
                    error_msg = pod_res.get("error", "Deployment failed during rollout.")
                    status_code = pod_res.get("deployment_status", "failed")
                    task_manager.update_task(task_id, "failed", message=error_msg)
                    return {"deployment_status": status_code, "error": error_msg}

                # 5. Determine Ingress URL
                app_url = self._compute_app_url(repo_name, app_id, ing_dict)

                task_manager.update_task(
                    task_id,
                    "application_live",
                    deployment_url=app_url,
                    pod_name=pod_res.get("pod_name", "N/A"),
                    ghcr_image=ghcr_image,
                    repo_name=repo_name,
                )

                logger.info(f"K3s deployment succeeded for {repo_name} (app_id={app_id}): {app_url}")
                return {
                    "deployment_status": "success",
                    "application_url": app_url,
                    "pod_name": pod_res.get("pod_name", "N/A"),
                    "namespace": self.namespace,
                    "deployment_name": deployment_name,
                }

            except Exception as err:
                logger.error(f"K3s deployment failed: {err}")
                task_manager.update_task(task_id, "failed", message=str(err))
                return {"deployment_status": "failed", "error": str(err)}

    async def _apply_deployment(self, dep_dict: dict):
        name = dep_dict["metadata"]["name"]
        try:
            existing = await asyncio.to_thread(
                self.apps_api.read_namespaced_deployment,
                name=name,
                namespace=self.namespace,
            )
            self._assert_resource_ownership(existing, dep_dict["metadata"].get("labels", {}))
            self._set_resource_version(existing, dep_dict)
            # Exists -> Replace/Patch
            await asyncio.to_thread(
                self.apps_api.patch_namespaced_deployment,
                name=name,
                namespace=self.namespace,
                body=dep_dict,
            )
            logger.info(f"Patched Deployment '{name}' in namespace '{self.namespace}'.")
        except ApiException as e:
            if e.status == 404:
                await asyncio.to_thread(
                    self.apps_api.create_namespaced_deployment,
                    namespace=self.namespace,
                    body=dep_dict,
                )
                logger.info(f"Created Deployment '{name}' in namespace '{self.namespace}'.")
            else:
                raise

    async def _apply_service(self, svc_dict: dict):
        name = svc_dict["metadata"]["name"]
        try:
            existing = await asyncio.to_thread(
                self.core_api.read_namespaced_service,
                name=name,
                namespace=self.namespace,
            )
            self._assert_resource_ownership(existing, svc_dict["metadata"].get("labels", {}))
            self._set_resource_version(existing, svc_dict)
            # Preserve existing cluster_ip when patching Service spec
            if existing.spec and existing.spec.cluster_ip:
                svc_dict["spec"]["clusterIP"] = existing.spec.cluster_ip

            await asyncio.to_thread(
                self.core_api.patch_namespaced_service,
                name=name,
                namespace=self.namespace,
                body=svc_dict,
            )
            logger.info(f"Patched Service '{name}' in namespace '{self.namespace}'.")
        except ApiException as e:
            if e.status == 404:
                await asyncio.to_thread(
                    self.core_api.create_namespaced_service,
                    namespace=self.namespace,
                    body=svc_dict,
                )
                logger.info(f"Created Service '{name}' in namespace '{self.namespace}'.")
            else:
                raise

    async def _apply_ingress(self, ing_dict: dict):
        name = ing_dict["metadata"]["name"]
        try:
            existing = await asyncio.to_thread(
                self.networking_api.read_namespaced_ingress,
                name=name,
                namespace=self.namespace,
            )
            self._assert_resource_ownership(existing, ing_dict["metadata"].get("labels", {}))
            self._set_resource_version(existing, ing_dict)
            await asyncio.to_thread(
                self.networking_api.patch_namespaced_ingress,
                name=name,
                namespace=self.namespace,
                body=ing_dict,
            )
            logger.info(f"Patched Ingress '{name}' in namespace '{self.namespace}'.")
        except ApiException as e:
            if e.status == 404:
                await asyncio.to_thread(
                    self.networking_api.create_namespaced_ingress,
                    namespace=self.namespace,
                    body=ing_dict,
                )
                logger.info(f"Created Ingress '{name}' in namespace '{self.namespace}'.")
            else:
                raise

    async def _wait_for_rollout(self, deployment_name: str, app_id: str, timeout: int = 300) -> Dict[str, Any]:
        """
        Polls deployment status and pod states until Ready or timeout.
        Retrieves crash logs and events on container failure.
        """
        start = datetime.datetime.now()
        selector = f"app.kubernetes.io/instance={app_id}"

        while (datetime.datetime.now() - start).total_seconds() < timeout:
            try:
                # 1. Check Deployment status
                dep = await asyncio.to_thread(
                    self.apps_api.read_namespaced_deployment_status,
                    name=deployment_name,
                    namespace=self.namespace,
                )
                ready_replicas = dep.status.ready_replicas if dep.status else 0
                desired_replicas = dep.spec.replicas or 1

                # 2. Check Pods
                pod_list = await asyncio.to_thread(
                    self.core_api.list_namespaced_pod,
                    namespace=self.namespace,
                    label_selector=selector,
                )

                if pod_list.items:
                    for pod in pod_list.items:
                        pod_name = pod.metadata.name
                        phase = pod.status.phase if pod.status else "Unknown"

                        # Check container statuses for errors
                        container_statuses = pod.status.container_statuses if pod.status else []
                        for cs in container_statuses or []:
                            waiting = cs.state.waiting if cs.state else None
                            if waiting and waiting.reason:
                                reason = waiting.reason
                                if reason in ["CrashLoopBackOff", "ImagePullBackOff", "ErrImagePull", "CreateContainerConfigError"]:
                                    # Handle Image Pull Secret failure explicitly
                                    if reason in ["ImagePullBackOff", "ErrImagePull"]:
                                        err_msg = (
                                            f"Image pull failed for container '{cs.name}' in Pod '{pod_name}' ({reason}). "
                                            f"Ensure image pull secret '{self.pull_secret_name}' is pre-provisioned "
                                            f"in namespace '{self.namespace}' and has valid credentials."
                                        )
                                        return {
                                            "status": "failed",
                                            "pod_name": pod_name,
                                            "deployment_status": reason,
                                            "error": err_msg,
                                        }

                                    # Retrieve container crash logs
                                    crash_logs = await self._get_pod_logs(pod_name)
                                    events = await self._get_pod_events(pod_name)
                                    err_msg = f"Pod failed to start: {reason}."
                                    if events:
                                        err_msg += f"\nEvents:\n{events}"
                                    if crash_logs:
                                        err_msg += f"\nLogs:\n{crash_logs}"

                                    return {
                                        "status": "failed",
                                        "pod_name": pod_name,
                                        "deployment_status": reason,
                                        "error": err_msg,
                                        "crash_logs": crash_logs,
                                    }

                        if phase == "Running" and ready_replicas and ready_replicas >= desired_replicas:
                            return {
                                "status": "success",
                                "pod_name": pod_name,
                                "deployment_status": "Running",
                            }

            except ApiException as e:
                logger.warning(f"Error querying rollout status: {e}")

            await asyncio.sleep(3)

        return {
            "status": "timeout",
            "pod_name": "N/A",
            "deployment_status": "Timeout",
            "error": f"Application failed to reach ready state within {timeout}s.",
        }

    async def _get_pod_logs(self, pod_name: str) -> str:
        """Retrieves container logs safely."""
        try:
            # Try previous container logs first in case of crash restart
            logs = await asyncio.to_thread(
                self.core_api.read_namespaced_pod_log,
                name=pod_name,
                namespace=self.namespace,
                tail_lines=80,
                previous=True,
            )
            return logs.strip()
        except Exception:
            try:
                # Fallback to current container logs
                logs = await asyncio.to_thread(
                    self.core_api.read_namespaced_pod_log,
                    name=pod_name,
                    namespace=self.namespace,
                    tail_lines=80,
                )
                return logs.strip()
            except Exception as e:
                return f"(unable to fetch logs: {e})"

    async def _get_pod_events(self, pod_name: str) -> str:
        """Retrieves events related to a specific pod."""
        try:
            events = await asyncio.to_thread(
                self.core_api.list_namespaced_event,
                namespace=self.namespace,
                field_selector=f"involvedObject.name={pod_name}",
            )
            messages = [
                f"[{ev.type}] {ev.reason}: {ev.message}"
                for ev in (events.items or [])
                if ev.message
            ]
            return "\n".join(messages[-5:]) if messages else ""
        except Exception as e:
            return f"(unable to fetch events: {e})"

    def _compute_app_url(self, repo_name: str, app_id: str, ing_dict: dict) -> str:
        """Constructs the accessible URL based on Ingress routing rules."""
        scheme = "https" if ing_dict.get("spec", {}).get("tls") else "http"
        rules = ing_dict.get("spec", {}).get("rules", [])
        if not rules:
            return f"{scheme}://localhost"

        rule = rules[0]
        host = rule.get("host")
        paths = rule.get("http", {}).get("paths", [])
        path_str = paths[0].get("path", "/") if paths else "/"

        if host:
            if path_str == "/":
                return f"{scheme}://{host}"
            return f"{scheme}://{host}{path_str}"
        else:
            # Path routing on cluster default ingress host / IP
            default_host = self.base_domain or "k3s.local"
            return f"{scheme}://{default_host}{path_str}"

    async def delete_application(
        self,
        repo_name: str,
        app_id: Optional[str] = None,
        namespace: Optional[str] = None,
        owner_id: Optional[str] = None,
    ) -> bool:
        """
        Deletes only the resources (Deployment, Service, Ingress) belonging to the specific application ID.
        """
        self._validate_namespace(namespace)
        if not isinstance(app_id, str) or not app_id.strip():
            raise ValueError("A server-generated application ID is required for deletion.")
        if not isinstance(owner_id, str) or not owner_id.strip():
            raise ValueError("A verified application owner is required for deletion.")
        expected_labels = ownership_labels(owner_id.strip(), app_id.strip())

        dep_name = make_resource_name(repo_name, app_id)
        svc_name = make_resource_name(repo_name, app_id, suffix="service")
        ing_name = make_resource_name(repo_name, app_id, suffix="ingress")

        logger.info(f"Cleaning up resources for application '{dep_name}' in namespace '{self.namespace}'...")

        ingress = await self._read_owned_resource(
            self.networking_api, "read_namespaced_ingress", ing_name, expected_labels
        )
        service = await self._read_owned_resource(
            self.core_api, "read_namespaced_service", svc_name, expected_labels
        )
        deployment = await self._read_owned_resource(
            self.apps_api, "read_namespaced_deployment", dep_name, expected_labels
        )

        # Validate all existing resources before deleting any of them.
        resources = (
            (ingress, self.networking_api, "delete_namespaced_ingress", ing_name, "Ingress"),
            (service, self.core_api, "delete_namespaced_service", svc_name, "Service"),
            (deployment, self.apps_api, "delete_namespaced_deployment", dep_name, "Deployment"),
        )
        for resource, api, method_name, name, kind in resources:
            if resource is None:
                continue
            await asyncio.to_thread(
                getattr(api, method_name),
                name=name,
                namespace=self.namespace,
                body=self._delete_options(resource),
            )
            logger.info(f"Deleted owned {kind} '{name}' in namespace '{self.namespace}'.")

        return True
