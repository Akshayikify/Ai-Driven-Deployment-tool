import os
import re
import hashlib
from typing import Dict, Any, Optional
import yaml
from loguru import logger
from pydantic import BaseModel
from app.core.config import settings

class KubernetesConfig(BaseModel):
    """
    Input model for Kubernetes manifest generation.
    """
    repo_name: str
    ghcr_image: str
    container_port: Optional[int] = None
    replicas: Optional[int] = None
    namespace: Optional[str] = None
    app_id: Optional[str] = None
    owner_id: Optional[str] = None
    pull_secret_name: Optional[str] = None
    service_type: Optional[str] = None
    base_domain: Optional[str] = None
    routing_mode: Optional[str] = None
    ingress_class: Optional[str] = None
    tls_secret_name: Optional[str] = None


MANAGED_BY_LABEL = "app.kubernetes.io/managed-by"
MANAGED_BY_VALUE = "autodeploy"
OWNER_LABEL = "autodeploy.ai/owner"
APPLICATION_ID_LABEL = "autodeploy.ai/application-id"


def _label_hash(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:63]


def ownership_labels(owner_id: str, app_id: str) -> Dict[str, str]:
    if not isinstance(owner_id, str) or not owner_id.strip():
        raise ValueError("A verified application owner is required.")
    if not isinstance(app_id, str) or not app_id.strip():
        raise ValueError("A server-generated application ID is required.")
    return {
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
        OWNER_LABEL: _label_hash(owner_id.strip()),
        APPLICATION_ID_LABEL: _label_hash(app_id.strip()),
    }


def make_resource_name(repo_name: str, app_id: Optional[str] = None, suffix: str = "") -> str:
    """
    Creates a DNS-1123 compliant resource name (max 63 characters).
    Ensures safe, unique names when app_id is provided.
    """
    base = repo_name.lower().strip()
    base = re.sub(r'[^a-z0-9\-]', '-', base)
    base = re.sub(r'-+', '-', base).strip('-')
    if not base:
        base = "app"

    if app_id:
        app_id_segment = hashlib.sha256(app_id.encode("utf-8")).hexdigest()[:32]
        suffix_len = len(suffix) + 1 if suffix else 0
        max_base_len = 63 - len(app_id_segment) - suffix_len - 1
        base = base[:max(max_base_len, 1)].rstrip('-') or "a"
        full = f"{base}-{app_id_segment}"
        if suffix:
            full = f"{full}-{suffix}"
        return full.strip('-')[:63]
    else:
        if suffix:
            max_base = 63 - len(suffix) - 1
            return f"{base[:max_base].rstrip('-')}-{suffix}"
        return base[:63]

def detect_container_port(framework: Optional[str] = None) -> int:
    """
    Detects the container port based on the framework or project type.

    Rules:
    - FastAPI -> 8000
    - Flask -> 5000
    - Express -> 3000
    - React (Static) -> 80
    - Spring Boot -> 8080
    - Django -> 8000
    - Laravel -> 8000
    - PHP Apache -> 80
    - If unknown -> 8080
    """
    if not framework:
        return 8080

    fw = framework.strip().lower()
    if "fastapi" in fw:
        return 8000
    elif "flask" in fw:
        return 5000
    elif "express" in fw:
        return 3000
    elif "react" in fw or "static" in fw:
        return 80
    elif "spring boot" in fw or "springboot" in fw:
        return 8080
    elif "django" in fw:
        return 8000
    elif "laravel" in fw:
        return 8000
    elif "php apache" in fw or "php-apache" in fw or "php" in fw:
        return 80
    else:
        return 8080

def recommend_replicas(project_type: Optional[str] = None) -> int:
    """
    Recommends replica count based on project type.

    Rules:
    - Small project -> 1 replica
    - REST API -> 2 replicas
    - Microservice -> 3 replicas
    - Default: 2 replicas
    """
    if not project_type:
        return 2

    pt = project_type.strip().lower()
    if "small" in pt:
        return 1
    elif "rest api" in pt or "api" in pt:
        return 2
    elif "microservice" in pt:
        return 3
    else:
        return 2

def generate_deployment_yaml(
    repo_name: str,
    ghcr_image: str,
    container_port: int,
    replicas: int = 1,
    pull_secret_name: Optional[str] = None,
    image_pull_policy: str = "Always",
    namespace: Optional[str] = None,
    app_id: Optional[str] = None,
    enable_pod_security: bool = True,
    resource_requests: Optional[Dict[str, str]] = None,
    resource_limits: Optional[Dict[str, str]] = None,
    owner_id: Optional[str] = None,
) -> str:
    """
    Generates a Kubernetes deployment manifest dynamically using PyYAML.
    If pull_secret_name is provided, imagePullSecrets is added to the pod spec.
    Explicitly disables automountServiceAccountToken and sets hardened security defaults.
    """
    container: dict = {
        "name": repo_name,
        "image": ghcr_image,
        "imagePullPolicy": image_pull_policy,
        "ports": [
            {
                "containerPort": container_port
            }
        ],
        # Many frameworks read PORT; keep it in step with the exposed port.
        "env": [{"name": "PORT", "value": str(container_port)}],
        # Only report Ready once the app is actually listening.
        "readinessProbe": {
            "tcpSocket": {"port": container_port},
            "initialDelaySeconds": 3,
            "periodSeconds": 3,
            "failureThreshold": 20,
        },
    }

    if enable_pod_security:
        container["securityContext"] = {
            "allowPrivilegeEscalation": False,
            "privileged": False,
            "capabilities": {
                "drop": ["ALL"]
            }
        }
        container["resources"] = {
            "requests": resource_requests or {"cpu": "100m", "memory": "128Mi"},
            "limits": resource_limits or {"cpu": "500m", "memory": "512Mi"}
        }

    pod_spec: dict = {
        # Strict Pod Security: disable API token automounting
        "automountServiceAccountToken": False,
        "containers": [container],
    }

    if enable_pod_security:
        pod_spec["securityContext"] = {
            "runAsNonRoot": True,
            "seccompProfile": {
                "type": "RuntimeDefault"
            }
        }

    # Inject imagePullSecrets when a registry credential secret is available
    if pull_secret_name:
        pod_spec["imagePullSecrets"] = [{"name": pull_secret_name}]

    deployment_name = make_resource_name(repo_name, app_id)
    labels = {
        "app": repo_name,
        "app.kubernetes.io/name": repo_name,
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
    }
    match_labels = {
        "app": repo_name,
    }
    if app_id:
        labels["app.kubernetes.io/instance"] = app_id
        match_labels["app.kubernetes.io/instance"] = app_id
    if owner_id is not None:
        identity_labels = ownership_labels(owner_id, app_id or "")
        labels.update(identity_labels)
        match_labels.update(identity_labels)

    metadata = {
        "name": deployment_name,
        "labels": labels
    }
    if namespace:
        metadata["namespace"] = namespace

    deployment_dict = {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": metadata,
        "spec": {
            "replicas": replicas,
            "selector": {
                "matchLabels": match_labels
            },
            "template": {
                "metadata": {
                    "labels": labels
                },
                "spec": pod_spec
            }
        }
    }
    return yaml.dump(deployment_dict, sort_keys=False, default_flow_style=False)

def generate_service_yaml(
    repo_name: str,
    container_port: int,
    service_type: str = "NodePort",
    namespace: Optional[str] = None,
    app_id: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> str:
    """
    Generates a Kubernetes service manifest dynamically using PyYAML.
    """
    svc_name = make_resource_name(repo_name, app_id, suffix="service")
    labels = {
        "app": repo_name,
        "app.kubernetes.io/name": repo_name,
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
    }
    match_labels = {
        "app": repo_name,
    }
    if app_id:
        labels["app.kubernetes.io/instance"] = app_id
        match_labels["app.kubernetes.io/instance"] = app_id
    if owner_id is not None:
        identity_labels = ownership_labels(owner_id, app_id or "")
        labels.update(identity_labels)
        match_labels.update(identity_labels)

    metadata = {
        "name": svc_name,
        "labels": labels
    }
    if namespace:
        metadata["namespace"] = namespace

    service_dict = {
        "apiVersion": "v1",
        "kind": "Service",
        "metadata": metadata,
        "spec": {
            "selector": match_labels,
            "ports": [
                {
                    "name": "http",
                    "port": 80,
                    "targetPort": container_port
                }
            ],
            "type": service_type
        }
    }
    return yaml.dump(service_dict, sort_keys=False, default_flow_style=False)

RESERVED_HOSTNAMES = {
    "autodeploy-api.duckdns.org",
    "autodeploy-api",
    "localhost",
    "kubernetes",
    "kubernetes.default",
    "kubernetes.default.svc",
}
BACKEND_API_HOSTNAME = "autodeploy-api.duckdns.org"

def validate_dns_hostname(hostname: str) -> str:
    """
    Validates a hostname per RFC 1123 DNS standards and ensures it does not
    collide with reserved AutoDeploy backend hostnames or control plane addresses.
    """
    if not hostname or not isinstance(hostname, str):
        raise ValueError(
            "APPS_BASE_DOMAIN is required to generate Kubernetes Ingress routing rules. "
            "Refusing to generate host-less catch-all Ingress."
        )

    clean_host = hostname.strip().lower().lstrip(".")
    if not clean_host:
        raise ValueError(
            "APPS_BASE_DOMAIN is required to generate Kubernetes Ingress routing rules. "
            "Refusing to generate host-less catch-all Ingress."
        )

    if len(clean_host) > 253:
        raise ValueError(f"Hostname '{clean_host}' exceeds maximum DNS length of 253 characters.")

    if (
        clean_host in RESERVED_HOSTNAMES
        or clean_host == BACKEND_API_HOSTNAME
        or clean_host.startswith("autodeploy-api.")
    ):
        raise ValueError(
            f"Hostname '{clean_host}' is reserved for the AutoDeploy backend API. "
            "User applications cannot bind or shadow this host."
        )

    labels = clean_host.split(".")
    for label in labels:
        if not label:
            raise ValueError(f"Hostname '{clean_host}' contains an empty label.")
        if len(label) > 63:
            raise ValueError(f"Hostname label '{label}' in '{clean_host}' exceeds 63 characters.")
        if not re.match(r"^[a-z0-9]([a-z0-9\-]*[a-z0-9])?$", label):
            raise ValueError(
                f"Hostname label '{label}' in '{clean_host}' is invalid. "
                "Must consist of lowercase alphanumeric characters or hyphens, "
                "and cannot start or end with a hyphen."
            )

    return clean_host


def _validate_tls_secret_name(secret_name: str) -> str:
    if not secret_name or len(secret_name) > 253:
        raise ValueError("A valid Kubernetes TLS Secret name is required.")
    for label in secret_name.split("."):
        if (
            not label
            or len(label) > 63
            or not re.fullmatch(r"[a-z0-9](?:[-a-z0-9]*[a-z0-9])?", label)
        ):
            raise ValueError("A valid Kubernetes TLS Secret name is required.")
    return secret_name


def generate_ingress_yaml(
    repo_name: str,
    service_name: str,
    service_port: int = 80,
    app_id: Optional[str] = None,
    namespace: Optional[str] = None,
    base_domain: Optional[str] = None,
    routing_mode: str = "subdomain",
    ingress_class: str = "traefik",
    tls_secret_name: Optional[str] = None,
    owner_id: Optional[str] = None,
) -> str:
    """
    Generates a Kubernetes Ingress manifest dynamically using PyYAML for Traefik.
    Strictly requires an explicit base_domain and enforces RFC 1123 DNS host validation
    to prevent host-less catch-all routing and host collision attacks.
    """
    if not base_domain or not base_domain.strip():
        raise ValueError(
            "APPS_BASE_DOMAIN is required to generate Kubernetes Ingress routing rules. "
            "Refusing to generate host-less catch-all Ingress."
        )

    tls_secret_name = tls_secret_name or settings.APPS_TLS_SECRET_NAME
    if tls_secret_name:
        tls_secret_name = _validate_tls_secret_name(tls_secret_name.strip())
    production = settings.ENVIRONMENT == "production"
    if production and not tls_secret_name:
        raise ValueError(
            "Production ingress requires a pre-provisioned Kubernetes TLS Secret; "
            "configure APPS_TLS_SECRET_NAME."
        )

    clean_domain = base_domain.strip().lstrip(".")
    validate_dns_hostname(clean_domain)

    clean_resource_name = make_resource_name(repo_name, app_id)

    if routing_mode.lower() == "path":
        rule_host = clean_domain
        path_prefix = f"/{clean_resource_name}"
    else:
        rule_host = f"{clean_resource_name}.{clean_domain}"
        path_prefix = "/"

    # Validate final generated rule_host
    rule_host = validate_dns_hostname(rule_host)

    ing_name = make_resource_name(repo_name, app_id, suffix="ingress")
    labels = {
        "app": repo_name,
        "app.kubernetes.io/name": repo_name,
        MANAGED_BY_LABEL: MANAGED_BY_VALUE,
    }
    if app_id:
        labels["app.kubernetes.io/instance"] = app_id
    if owner_id is not None:
        labels.update(ownership_labels(owner_id, app_id or ""))

    metadata = {
        "name": ing_name,
        "labels": labels,
        "annotations": {
            "kubernetes.io/ingress.class": ingress_class,
            "traefik.ingress.kubernetes.io/router.entrypoints": (
                "websecure" if tls_secret_name else "web"
            ),
        }
    }
    if namespace:
        metadata["namespace"] = namespace

    rule = {
        "host": rule_host,
        "http": {
            "paths": [
                {
                    "path": path_prefix,
                    "pathType": "Prefix",
                    "backend": {
                        "service": {
                            "name": service_name,
                            "port": {
                                "number": service_port
                            }
                        }
                    }
                }
            ]
        }
    }

    ingress_spec = {
        "ingressClassName": ingress_class,
        "rules": [rule],
    }
    if tls_secret_name:
        ingress_spec["tls"] = [{"hosts": [rule_host], "secretName": tls_secret_name}]

    ingress_dict = {
        "apiVersion": "networking.k8s.io/v1",
        "kind": "Ingress",
        "metadata": metadata,
        "spec": ingress_spec,
    }
    return yaml.dump(ingress_dict, sort_keys=False, default_flow_style=False)

def save_yaml_files(
    repo_name: str,
    deployment_content: str,
    service_content: str,
    output_dir: str,
    ingress_content: Optional[str] = None,
) -> Dict[str, str]:
    """
    Saves the generated deployment, service, and optional ingress yaml files to the specified output directory.
    Maintains backward compatibility with minikube_deployment_manager.py.
    """
    try:
        os.makedirs(output_dir, exist_ok=True)
    except FileNotFoundError as fnf:
        logger.error(f"Directory missing: {fnf}")
        raise FileNotFoundError("Directory missing") from fnf
    except PermissionError as pe:
        logger.error(f"Permission denied: {pe}")
        raise PermissionError("Permission denied") from pe

    dep_path = os.path.join(output_dir, "deployment.yaml")
    svc_path = os.path.join(output_dir, "service.yaml")
    ing_path = os.path.join(output_dir, "ingress.yaml")

    try:
        with open(dep_path, "w") as f:
            f.write(deployment_content)
    except FileNotFoundError as fnf:
        logger.error(f"Directory missing when saving deployment.yaml: {fnf}")
        raise FileNotFoundError("Directory missing") from fnf
    except PermissionError as pe:
        logger.error(f"Permission denied when saving deployment.yaml: {pe}")
        raise PermissionError("Permission denied") from pe

    try:
        with open(svc_path, "w") as f:
            f.write(service_content)
    except FileNotFoundError as fnf:
        logger.error(f"Directory missing when saving service.yaml: {fnf}")
        raise FileNotFoundError("Directory missing") from fnf
    except PermissionError as pe:
        logger.error(f"Permission denied when saving service.yaml: {pe}")
        raise PermissionError("Permission denied") from pe

    result = {
        "deployment_path": dep_path,
        "service_path": svc_path
    }

    if ingress_content:
        try:
            with open(ing_path, "w") as f:
                f.write(ingress_content)
            result["ingress_path"] = ing_path
        except Exception as e:
            logger.error(f"Error saving ingress.yaml: {e}")

    return result

def generate_k8s_files(config: KubernetesConfig) -> Dict[str, Any]:
    """
    Generates deployment and service YAML manifests for a given Kubernetes config and saves them.

    Raises:
        ValueError: For missing repository name or invalid GHCR image format.
        FileNotFoundError: If the target output directory is missing and cannot be created.
        PermissionError: If there are permission issues creating the directory or writing files.
    """
    # 1. Validation
    if not config.repo_name or not config.repo_name.strip():
        logger.error("Missing repository name in config")
        raise ValueError("Missing repository name")

    if not config.ghcr_image or not isinstance(config.ghcr_image, str) or "ghcr.io/" not in config.ghcr_image:
        logger.error("Invalid GHCR image format: must contain 'ghcr.io/'")
        raise ValueError("Invalid GHCR image")

    # 2. Port and Replica Resolution
    port = config.container_port
    if not port:
        inferred = None
        repo_lower = config.repo_name.lower()
        if "fastapi" in repo_lower:
            inferred = "FastAPI"
        elif "flask" in repo_lower:
            inferred = "Flask"
        elif "express" in repo_lower:
            inferred = "Express"
        elif "react" in repo_lower:
            inferred = "React (Static)"
        elif "spring" in repo_lower or "boot" in repo_lower:
            inferred = "Spring Boot"
        elif "django" in repo_lower:
            inferred = "Django"
        elif "laravel" in repo_lower:
            inferred = "Laravel"
        elif "php" in repo_lower:
            inferred = "PHP Apache"

        port = detect_container_port(inferred)

    replicas = config.replicas
    if not replicas:
        inferred_type = None
        repo_lower = config.repo_name.lower()
        if "microservice" in repo_lower:
            inferred_type = "Microservice"
        elif "api" in repo_lower or "service" in repo_lower:
            inferred_type = "REST API"
        elif "small" in repo_lower or "demo" in repo_lower or "test" in repo_lower:
            inferred_type = "Small project"

        replicas = recommend_replicas(inferred_type)

    # 3. Generate YAML strings using Loguru logging as requested
    logger.info("Generating deployment.yaml...")
    deployment_content = generate_deployment_yaml(
        repo_name=config.repo_name,
        ghcr_image=config.ghcr_image,
        container_port=port,
        replicas=replicas,
        pull_secret_name=config.pull_secret_name,
        namespace=config.namespace,
        app_id=config.app_id,
        owner_id=config.owner_id,
    )

    logger.info("Generating service.yaml...")
    svc_name = make_resource_name(config.repo_name, config.app_id, suffix="service")
    service_content = generate_service_yaml(
        repo_name=config.repo_name,
        container_port=port,
        service_type=config.service_type or "NodePort",
        namespace=config.namespace,
        app_id=config.app_id,
        owner_id=config.owner_id,
    )

    ingress_content = None
    if config.base_domain:
        logger.info("Generating ingress.yaml...")
        ingress_content = generate_ingress_yaml(
            repo_name=config.repo_name,
            service_name=svc_name,
            service_port=80,
            app_id=config.app_id,
            namespace=config.namespace,
            base_domain=config.base_domain,
            routing_mode=config.routing_mode or "subdomain",
            ingress_class=config.ingress_class or "traefik",
            tls_secret_name=config.tls_secret_name,
            owner_id=config.owner_id,
        )
    elif config.routing_mode:
        raise ValueError(
            "APPS_BASE_DOMAIN is required when routing_mode is configured. "
            "Refusing to generate host-less catch-all Ingress."
        )

    # 4. Save YAML files to target directory
    import tempfile
    output_dir = os.environ.get("TEMP_K8S_DIR") or os.path.abspath(os.path.join(tempfile.gettempdir(), "auto_deploy_k8s"))

    saved_paths = save_yaml_files(
        repo_name=config.repo_name,
        deployment_content=deployment_content,
        service_content=service_content,
        output_dir=output_dir,
        ingress_content=ingress_content,
    )

    logger.info("Files saved successfully.")

    res = {
        "deployment_yaml_path": saved_paths["deployment_path"],
        "service_yaml_path": saved_paths["service_path"],
        "container_port": port,
        "replicas": replicas
    }
    if "ingress_path" in saved_paths:
        res["ingress_yaml_path"] = saved_paths["ingress_path"]
    return res
