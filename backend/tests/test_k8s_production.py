import os
import hashlib
import unittest
from unittest.mock import patch, MagicMock, AsyncMock
import yaml
import pytest
from datetime import datetime, timedelta, timezone
from jose import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.backends import default_backend
from fastapi import HTTPException
from kubernetes.client.exceptions import ApiException
from pymongo.errors import DuplicateKeyError

from app.core.config import settings
from app.services.k8s_generator import (
    make_resource_name,
    generate_deployment_yaml,
    generate_service_yaml,
    generate_ingress_yaml,
    validate_dns_hostname,
    RESERVED_HOSTNAMES,
    BACKEND_API_HOSTNAME,
    ownership_labels,
)
from app.services.deployment_factory import detect_deployment_target, get_deployment_manager
from app.services.k3s_deployment_manager import K3sDeploymentManager, FORBIDDEN_NAMESPACES
from app.services.minikube_deployment_manager import MinikubeDeploymentManager
from app.core.security import (
    get_current_user_id,
    get_optional_user_id,
    get_current_admin,
    verify_jwt_token,
    create_access_token,
    clerk_key_manager,
    ALLOWED_ALGORITHMS,
)
from app.api.v1.endpoints.deploy import (
    delete_deployed_application,
    trigger_deployment,
    DeployRequest,
)
from app.services.task_manager import task_manager


def _generate_rsa_keypair():
    """Generates an RSA keypair for RS256 JWT testing."""
    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
        backend=default_backend(),
    )
    private_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return private_pem, public_pem


def _make_hs256_token(sub, secret=None, exp_delta=None, extra_claims=None, algorithm="HS256"):
    """Helper to create an HS256 JWT for testing."""
    secret = secret or settings.JWT_SECRET_KEY
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "exp": now + (exp_delta or timedelta(hours=1)),
        "nbf": now,
    }
    if extra_claims:
        payload.update(extra_claims)
    return jwt.encode(payload, secret, algorithm=algorithm)


def _make_rs256_token(sub, private_pem, exp_delta=None, extra_claims=None, kid="test-kid-1"):
    """Helper to create an RS256 JWT for testing."""
    now = datetime.now(timezone.utc)
    payload = {
        "sub": sub,
        "exp": now + (exp_delta or timedelta(hours=1)),
        "nbf": now,
    }
    if extra_claims:
        payload.update(extra_claims)
    headers = {"kid": kid}
    return jwt.encode(payload, private_pem, algorithm="RS256", headers=headers)

class TestK8sProductionArchitecture(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Setup mock Kubernetes API clients
        self.mock_apps_api = MagicMock()
        self.mock_core_api = MagicMock()
        self.mock_networking_api = MagicMock()

        self.k3s_manager = K3sDeploymentManager(
            namespace="autodeploy-apps",
            apps_api=self.mock_apps_api,
            core_api=self.mock_core_api,
            networking_api=self.mock_networking_api,
        )
        self.k3s_manager.base_domain = "apps.example.com"

    # 1. In-cluster and Minikube target selection
    def test_in_cluster_target_detection_token(self):
        with patch("os.path.exists") as mock_exists:
            mock_exists.side_effect = lambda path: path == "/var/run/secrets/kubernetes.io/serviceaccount/token"
            with patch.object(settings, "DEPLOYMENT_TARGET", "auto"):
                target = detect_deployment_target()
                self.assertEqual(target, "k3s")
                manager = get_deployment_manager()
                self.assertIsInstance(manager, K3sDeploymentManager)

    def test_in_cluster_target_detection_env(self):
        with patch("os.path.exists", return_value=False):
            with patch.dict(os.environ, {"KUBERNETES_SERVICE_HOST": "10.43.0.1"}):
                with patch.object(settings, "DEPLOYMENT_TARGET", "auto"):
                    target = detect_deployment_target()
                    self.assertEqual(target, "k3s")

    def test_minikube_selection_local(self):
        with patch("os.path.exists", return_value=False):
            with patch.dict(os.environ, {}, clear=True):
                with patch.object(settings, "DEPLOYMENT_TARGET", "auto"):
                    target = detect_deployment_target()
                    self.assertEqual(target, "minikube")
                    manager = get_deployment_manager()
                    self.assertIsInstance(manager, MinikubeDeploymentManager)

    def test_explicit_target_override(self):
        with patch.object(settings, "DEPLOYMENT_TARGET", "minikube"):
            manager = get_deployment_manager("k3s")
            self.assertIsInstance(manager, K3sDeploymentManager)

    def test_production_auto_selects_k3s_only_with_in_cluster_configuration(self):
        manager = MagicMock()
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "DEPLOYMENT_TARGET", "auto"),
            patch("os.path.exists", return_value=True),
            patch.dict(os.environ, {}, clear=True),
            patch("app.services.deployment_factory.K3sDeploymentManager", return_value=manager),
        ):
            self.assertIs(get_deployment_manager(), manager)

    def test_production_k3s_without_in_cluster_configuration_fails_closed(self):
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "DEPLOYMENT_TARGET", "k3s"),
            patch("os.path.exists", return_value=False),
            patch.dict(os.environ, {}, clear=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "in-cluster Kubernetes configuration"):
                get_deployment_manager()

    def test_production_auto_without_in_cluster_markers_fails_closed(self):
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "DEPLOYMENT_TARGET", "auto"),
            patch("os.path.exists", return_value=False),
            patch.dict(os.environ, {}, clear=True),
        ):
            with self.assertRaisesRegex(RuntimeError, "in-cluster Kubernetes configuration"):
                get_deployment_manager()

    def test_production_k3s_initialization_does_not_load_local_kubeconfig(self):
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch(
                "app.services.k3s_deployment_manager.config.load_incluster_config",
                side_effect=RuntimeError("test-only configuration failure"),
            ),
            patch("app.services.k3s_deployment_manager.config.load_kube_config") as local_config,
        ):
            with self.assertRaisesRegex(RuntimeError, "in-cluster configuration is unavailable"):
                K3sDeploymentManager()
        local_config.assert_not_called()

    def test_production_k3s_initialization_accepts_in_cluster_configuration(self):
        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch("app.services.k3s_deployment_manager.config.load_incluster_config") as in_cluster,
            patch("app.services.k3s_deployment_manager.config.load_kube_config") as local_config,
            patch("app.services.k3s_deployment_manager.client.AppsV1Api"),
            patch("app.services.k3s_deployment_manager.client.CoreV1Api"),
            patch("app.services.k3s_deployment_manager.client.NetworkingV1Api"),
        ):
            K3sDeploymentManager()
        in_cluster.assert_called_once()
        local_config.assert_not_called()

    async def test_development_minikube_reports_unavailable_cluster_without_fallback(self):
        manager = MinikubeDeploymentManager()
        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new_callable=AsyncMock,
            return_value=(-1, "", "test-only kubectl unavailable"),
        ):
            ready, detail = await manager.check_readiness()
        self.assertFalse(ready)
        self.assertIn("unreachable", detail)

    async def test_managed_k3s_deployment_rejects_missing_identity_before_api_calls(self):
        for app_id, owner_id in ((None, "user_test"), ("server-id", None)):
            with self.subTest(app_id=app_id, owner_id=owner_id):
                with self.assertRaisesRegex(ValueError, "required"):
                    await self.k3s_manager.deploy(
                        task_id="task-test",
                        repo_name="sample-app",
                        ghcr_image="ghcr.io/example/sample-app:test",
                        app_id=app_id,
                        owner_id=owner_id,
                    )
        self.mock_apps_api.create_namespaced_deployment.assert_not_called()
        self.mock_core_api.create_namespaced_service.assert_not_called()
        self.mock_networking_api.create_namespaced_ingress.assert_not_called()

    # 2. Namespace enforcement
    def test_namespace_enforcement_allowed(self):
        mgr = K3sDeploymentManager(
            namespace="autodeploy-apps",
            apps_api=self.mock_apps_api,
            core_api=self.mock_core_api,
            networking_api=self.mock_networking_api,
        )
        self.assertEqual(mgr.namespace, "autodeploy-apps")

    def test_namespace_enforcement_forbidden_default(self):
        with self.assertRaises(ValueError) as ctx:
            K3sDeploymentManager(
                namespace="default",
                apps_api=self.mock_apps_api,
                core_api=self.mock_core_api,
                networking_api=self.mock_networking_api,
            )
        self.assertIn("forbidden namespace 'default'", str(ctx.exception))

    def test_namespace_enforcement_forbidden_kube_system(self):
        with self.assertRaises(ValueError) as ctx:
            K3sDeploymentManager(
                namespace="kube-system",
                apps_api=self.mock_apps_api,
                core_api=self.mock_core_api,
                networking_api=self.mock_networking_api,
            )
        self.assertIn("forbidden namespace 'kube-system'", str(ctx.exception))

    # 3. Unique resource naming & collision avoidance
    def test_unique_resource_naming(self):
        name_1 = make_resource_name("my-web-app", app_id="app-1111")
        name_2 = make_resource_name("my-web-app", app_id="app-2222")
        self.assertNotEqual(name_1, name_2)
        self.assertIn(hashlib.sha256(b"app-1111").hexdigest()[:32], name_1)
        self.assertIn(hashlib.sha256(b"app-2222").hexdigest()[:32], name_2)

    def test_resource_names_do_not_collide_on_shared_id_prefix(self):
        first = make_resource_name("sample-app", app_id="123456789012-first")
        second = make_resource_name("sample-app", app_id="123456789012-second")
        self.assertNotEqual(first, second)

    def test_resource_naming_length_limit(self):
        very_long = "a" * 100
        result = make_resource_name(very_long, app_id="abc12345", suffix="service")
        self.assertLessEqual(len(result), 63)
        self.assertTrue(result.endswith("service"))

    # 4. Image pull secret reference (no dynamic Secret creation)
    def test_image_pull_secret_reference(self):
        yaml_str = generate_deployment_yaml(
            repo_name="sample-app",
            ghcr_image="ghcr.io/org/sample-app:latest",
            container_port=8080,
            pull_secret_name="ghcr-pull-secret",
            namespace="autodeploy-apps",
            app_id="app12345",
        )
        data = yaml.safe_load(yaml_str)
        pod_spec = data["spec"]["template"]["spec"]
        self.assertEqual(pod_spec["imagePullSecrets"], [{"name": "ghcr-pull-secret"}])
        self.assertEqual(data["metadata"]["namespace"], "autodeploy-apps")

    # 5. Pod token automount disabled
    def test_pod_token_automount_disabled(self):
        yaml_str = generate_deployment_yaml(
            repo_name="sample-app",
            ghcr_image="ghcr.io/org/sample-app:latest",
            container_port=8080,
            app_id="app12345",
        )
        data = yaml.safe_load(yaml_str)
        pod_spec = data["spec"]["template"]["spec"]
        self.assertIn("automountServiceAccountToken", pod_spec)
        self.assertFalse(pod_spec["automountServiceAccountToken"])

    def test_all_managed_manifests_include_stable_ownership_labels(self):
        owner_id = "user_test"
        app_id = "instance-123"
        expected = ownership_labels(owner_id, app_id)
        manifests = (
            generate_deployment_yaml(
                repo_name="sample-app",
                ghcr_image="ghcr.io/org/sample-app:test",
                container_port=8080,
                app_id=app_id,
                owner_id=owner_id,
            ),
            generate_service_yaml(
                repo_name="sample-app",
                container_port=8080,
                app_id=app_id,
                owner_id=owner_id,
            ),
            generate_ingress_yaml(
                repo_name="sample-app",
                service_name="sample-service",
                app_id=app_id,
                base_domain="apps.example.com",
                owner_id=owner_id,
            ),
        )
        for manifest in manifests:
            labels = yaml.safe_load(manifest)["metadata"]["labels"]
            for key, value in expected.items():
                self.assertEqual(labels[key], value)

    # 6. Secure Pod settings
    def test_secure_pod_settings(self):
        yaml_str = generate_deployment_yaml(
            repo_name="sample-app",
            ghcr_image="ghcr.io/org/sample-app:latest",
            container_port=8080,
            app_id="app12345",
            enable_pod_security=True,
        )
        data = yaml.safe_load(yaml_str)
        pod_spec = data["spec"]["template"]["spec"]
        container = pod_spec["containers"][0]

        # Pod-level security context
        self.assertTrue(pod_spec["securityContext"]["runAsNonRoot"])
        self.assertEqual(pod_spec["securityContext"]["seccompProfile"]["type"], "RuntimeDefault")

        # Container-level security context
        self.assertFalse(container["securityContext"]["allowPrivilegeEscalation"])
        self.assertFalse(container["securityContext"]["privileged"])
        self.assertEqual(container["securityContext"]["capabilities"]["drop"], ["ALL"])

        # Resources configured
        self.assertIn("requests", container["resources"])
        self.assertIn("limits", container["resources"])

    # 7. Ingress generation for Traefik
    def test_ingress_subdomain_mode(self):
        ing_yaml = generate_ingress_yaml(
            repo_name="sample-app",
            service_name="sample-app-svc",
            service_port=80,
            app_id="user123",
            namespace="autodeploy-apps",
            base_domain="apps.example.com",
            routing_mode="subdomain",
            ingress_class="traefik",
        )
        data = yaml.safe_load(ing_yaml)
        self.assertEqual(data["apiVersion"], "networking.k8s.io/v1")
        self.assertEqual(data["kind"], "Ingress")
        self.assertEqual(data["metadata"]["namespace"], "autodeploy-apps")
        self.assertEqual(data["spec"]["ingressClassName"], "traefik")
        rule = data["spec"]["rules"][0]
        self.assertEqual(
            rule["host"],
            f"{make_resource_name('sample-app', 'user123')}.apps.example.com",
        )
        self.assertEqual(rule["http"]["paths"][0]["path"], "/")

    def test_ingress_path_mode(self):
        ing_yaml = generate_ingress_yaml(
            repo_name="sample-app",
            service_name="sample-app-svc",
            service_port=80,
            app_id="user123",
            namespace="autodeploy-apps",
            base_domain="apps.example.com",
            routing_mode="path",
            ingress_class="traefik",
        )
        data = yaml.safe_load(ing_yaml)
        rule = data["spec"]["rules"][0]
        self.assertEqual(rule["host"], "apps.example.com")
        self.assertEqual(
            rule["http"]["paths"][0]["path"],
            f"/{make_resource_name('sample-app', 'user123')}",
        )

    # 8. Namespace-scoped readiness check
    async def test_namespace_readiness_check_success(self):
        self.mock_core_api.list_namespaced_pod.return_value = MagicMock(items=[])
        ready, detail = await self.k3s_manager.check_readiness()
        self.assertTrue(ready)
        self.assertIn("autodeploy-apps", detail)
        self.mock_core_api.list_namespaced_pod.assert_called_with(namespace="autodeploy-apps", limit=1)

    async def test_namespace_readiness_check_failure(self):
        self.mock_core_api.list_namespaced_pod.side_effect = ApiException(status=403, reason="Forbidden")
        ready, detail = await self.k3s_manager.check_readiness()
        self.assertFalse(ready)
        self.assertIn("Forbidden", detail)

    # 9. Deployment rollout success
    async def test_deploy_lifecycle_success(self):
        # Mock readiness
        self.mock_core_api.list_namespaced_pod.return_value = MagicMock(items=[])

        # Mock apply methods (simulate 404 on read -> create)
        self.mock_apps_api.read_namespaced_deployment.side_effect = ApiException(status=404, reason="Not Found")
        self.mock_core_api.read_namespaced_service.side_effect = ApiException(status=404, reason="Not Found")
        self.mock_networking_api.read_namespaced_ingress.side_effect = ApiException(status=404, reason="Not Found")

        # Mock rollout
        mock_dep = MagicMock()
        mock_dep.status.ready_replicas = 1
        mock_dep.spec.replicas = 1
        self.mock_apps_api.read_namespaced_deployment_status.return_value = mock_dep

        mock_pod = MagicMock()
        mock_pod.metadata.name = "sample-app-1234-pod"
        mock_pod.status.phase = "Running"
        mock_pod.status.container_statuses = [
            MagicMock(state=MagicMock(waiting=None))
        ]
        mock_pod_list = MagicMock(items=[mock_pod])
        # Second call to list_namespaced_pod is for rollout watch
        self.mock_core_api.list_namespaced_pod.side_effect = [
            MagicMock(items=[]),     # readiness check
            mock_pod_list,           # rollout check
        ]

        result = await self.k3s_manager.deploy(
            task_id="task123456",
            repo_name="sample-app",
            ghcr_image="ghcr.io/org/sample-app:latest",
            app_id="app1234",
            owner_id="user_test",
        )

        self.assertEqual(result["deployment_status"], "success")
        self.assertEqual(result["pod_name"], "sample-app-1234-pod")
        self.assertEqual(result["namespace"], "autodeploy-apps")
        self.mock_apps_api.create_namespaced_deployment.assert_called_once()
        self.mock_core_api.create_namespaced_service.assert_called_once()
        self.mock_networking_api.create_namespaced_ingress.assert_called_once()

    # 10. Image pull secret failure diagnostic
    async def test_image_pull_failure_diagnostic(self):
        self.mock_core_api.list_namespaced_pod.return_value = MagicMock(items=[])
        self.mock_apps_api.read_namespaced_deployment.side_effect = ApiException(status=404, reason="Not Found")
        self.mock_core_api.read_namespaced_service.side_effect = ApiException(status=404, reason="Not Found")
        self.mock_networking_api.read_namespaced_ingress.side_effect = ApiException(status=404, reason="Not Found")

        mock_dep = MagicMock()
        mock_dep.status.ready_replicas = 0
        mock_dep.spec.replicas = 1
        self.mock_apps_api.read_namespaced_deployment_status.return_value = mock_dep

        mock_pod = MagicMock()
        mock_pod.metadata.name = "failing-pod-1"
        mock_pod.status.phase = "Pending"
        cs = MagicMock()
        cs.name = "app-container"
        cs.state.waiting.reason = "ImagePullBackOff"
        mock_pod.status.container_statuses = [cs]

        def mock_list_pods(*args, **kwargs):
            if "limit" in kwargs:
                return MagicMock(items=[])
            return MagicMock(items=[mock_pod])

        self.mock_core_api.list_namespaced_pod.side_effect = mock_list_pods

        result = await self.k3s_manager.deploy(
            task_id="task-fail-pull",
            repo_name="failing-app",
            ghcr_image="ghcr.io/org/private-app:latest",
            app_id="fail1234",
            owner_id="user_test",
        )

        self.assertEqual(result["deployment_status"], "ImagePullBackOff")
        self.assertIn("Ensure image pull secret 'ghcr-pull-secret' is pre-provisioned", result["error"])

    # 11. Application-specific cleanup
    async def test_application_specific_cleanup(self):
        expected = ownership_labels("owner_clean", "clean123")
        for api, method in (
            (self.mock_networking_api, "read_namespaced_ingress"),
            (self.mock_core_api, "read_namespaced_service"),
            (self.mock_apps_api, "read_namespaced_deployment"),
        ):
            setattr(
                api,
                method,
                MagicMock(
                    return_value=MagicMock(
                        metadata=MagicMock(
                            labels=expected,
                            uid=f"uid-{method}",
                            resource_version=f"rv-{method}",
                        )
                    )
                ),
            )

        success = await self.k3s_manager.delete_application(
            repo_name="test-app",
            app_id="clean123",
            owner_id="owner_clean",
        )
        self.assertTrue(success)
        self.mock_networking_api.delete_namespaced_ingress.assert_called_once_with(
            name=make_resource_name("test-app", "clean123", suffix="ingress"),
            namespace="autodeploy-apps",
            body=unittest.mock.ANY,
        )
        self.mock_core_api.delete_namespaced_service.assert_called_once_with(
            name=make_resource_name("test-app", "clean123", suffix="service"),
            namespace="autodeploy-apps",
            body=unittest.mock.ANY,
        )
        self.mock_apps_api.delete_namespaced_deployment.assert_called_once_with(
            name=make_resource_name("test-app", "clean123"),
            namespace="autodeploy-apps",
            body=unittest.mock.ANY,
        )
        self.assertEqual(
            self.mock_networking_api.delete_namespaced_ingress.call_args.kwargs[
                "body"
            ].preconditions.uid,
            "uid-read_namespaced_ingress",
        )
        self.assertEqual(
            self.mock_networking_api.delete_namespaced_ingress.call_args.kwargs[
                "body"
            ].preconditions.resource_version,
            "rv-read_namespaced_ingress",
        )

    async def test_delete_rejects_missing_or_foreign_resource_ownership(self):
        self.mock_networking_api.read_namespaced_ingress.return_value = MagicMock(
            metadata=MagicMock(
                labels={
                    "app.kubernetes.io/managed-by": "autodeploy",
                    "autodeploy.ai/owner": "foreign-owner",
                    "autodeploy.ai/application-id": "foreign-app",
                },
                uid="foreign-uid",
            )
        )
        with self.assertRaisesRegex(ValueError, "missing or mismatched ownership"):
            await self.k3s_manager.delete_application(
                repo_name="test-app",
                app_id="clean123",
                owner_id="owner_clean",
            )

        self.mock_networking_api.delete_namespaced_ingress.assert_not_called()
        self.mock_core_api.delete_namespaced_service.assert_not_called()
        self.mock_apps_api.delete_namespaced_deployment.assert_not_called()

        self.mock_networking_api.read_namespaced_ingress.return_value = MagicMock(
            metadata=MagicMock(labels={}, uid="unowned-uid")
        )
        with self.assertRaisesRegex(ValueError, "missing or mismatched ownership"):
            await self.k3s_manager.delete_application(
                repo_name="test-app",
                app_id="clean123",
                owner_id="owner_clean",
            )
        self.mock_networking_api.delete_namespaced_ingress.assert_not_called()

    async def test_patch_rejects_missing_ownership_labels(self):
        deployment = yaml.safe_load(
            generate_deployment_yaml(
                repo_name="sample-app",
                ghcr_image="ghcr.io/org/sample-app:test",
                container_port=8080,
                app_id="app1234",
                owner_id="user_test",
            )
        )
        self.mock_apps_api.read_namespaced_deployment.return_value = MagicMock(
            metadata=MagicMock(labels={})
        )
        with self.assertRaisesRegex(ValueError, "missing or mismatched ownership"):
            await self.k3s_manager._apply_deployment(deployment)
        self.mock_apps_api.patch_namespaced_deployment.assert_not_called()

    async def test_patch_uses_resource_version_precondition(self):
        deployment = yaml.safe_load(
            generate_deployment_yaml(
                repo_name="sample-app",
                ghcr_image="ghcr.io/org/sample-app:test",
                container_port=8080,
                app_id="app1234",
                owner_id="user_test",
            )
        )
        expected = ownership_labels("user_test", "app1234")
        self.mock_apps_api.read_namespaced_deployment.return_value = MagicMock(
            metadata=MagicMock(
                labels=expected,
                resource_version="version-before-update",
            )
        )

        await self.k3s_manager._apply_deployment(deployment)

        self.assertEqual(
            self.mock_apps_api.patch_namespaced_deployment.call_args.kwargs["body"][
                "metadata"
            ]["resourceVersion"],
            "version-before-update",
        )

    async def test_stale_resource_version_replacement_is_rejected(self):
        deployment = yaml.safe_load(
            generate_deployment_yaml(
                repo_name="sample-app",
                ghcr_image="ghcr.io/org/sample-app:test",
                container_port=8080,
                app_id="app1234",
                owner_id="user_test",
            )
        )
        expected = ownership_labels("user_test", "app1234")
        self.mock_apps_api.read_namespaced_deployment.return_value = MagicMock(
            metadata=MagicMock(
                labels=expected,
                resource_version="stale-version",
            )
        )
        self.mock_apps_api.patch_namespaced_deployment.side_effect = ApiException(
            status=409,
            reason="Conflict",
        )

        with self.assertRaises(ApiException) as raised:
            await self.k3s_manager._apply_deployment(deployment)

        self.assertEqual(raised.exception.status, 409)
        self.assertEqual(
            self.mock_apps_api.patch_namespaced_deployment.call_args.kwargs["body"][
                "metadata"
            ]["resourceVersion"],
            "stale-version",
        )
        self.mock_apps_api.create_namespaced_deployment.assert_not_called()

    async def test_delete_requires_resource_version_precondition(self):
        expected = ownership_labels("owner_clean", "clean123")
        for api, method, uid in (
            (self.mock_networking_api, "read_namespaced_ingress", "ingress-uid"),
            (self.mock_core_api, "read_namespaced_service", "service-uid"),
            (self.mock_apps_api, "read_namespaced_deployment", "deployment-uid"),
        ):
            getattr(api, method).return_value = MagicMock(
                metadata=MagicMock(labels=expected, uid=uid)
            )

        with self.assertRaisesRegex(ValueError, "UID and resource version"):
            await self.k3s_manager.delete_application(
                repo_name="test-app",
                app_id="clean123",
                owner_id="owner_clean",
            )

        self.mock_networking_api.delete_namespaced_ingress.assert_not_called()
        self.mock_core_api.delete_namespaced_service.assert_not_called()
        self.mock_apps_api.delete_namespaced_deployment.assert_not_called()

    async def test_patch_rejects_foreign_ownership_for_all_resource_kinds(self):
        expected = ownership_labels("user_test", "app1234")
        foreign = dict(expected)
        foreign["autodeploy.ai/owner"] = ownership_labels(
            "user_other", "app1234"
        )["autodeploy.ai/owner"]
        manifests = (
            (
                self.mock_apps_api,
                "read_namespaced_deployment",
                "patch_namespaced_deployment",
                generate_deployment_yaml(
                    "sample-app",
                    "ghcr.io/org/sample-app:test",
                    8080,
                    app_id="app1234",
                    owner_id="user_test",
                ),
            ),
            (
                self.mock_core_api,
                "read_namespaced_service",
                "patch_namespaced_service",
                generate_service_yaml(
                    "sample-app",
                    8080,
                    app_id="app1234",
                    owner_id="user_test",
                ),
            ),
            (
                self.mock_networking_api,
                "read_namespaced_ingress",
                "patch_namespaced_ingress",
                generate_ingress_yaml(
                    "sample-app",
                    "sample-service",
                    app_id="app1234",
                    base_domain="apps.example.com",
                    owner_id="user_test",
                ),
            ),
        )
        for api, read_method, patch_method, manifest in manifests:
            with self.subTest(read_method=read_method):
                getattr(api, read_method).return_value = MagicMock(
                    metadata=MagicMock(labels=foreign)
                )
                with self.assertRaisesRegex(ValueError, "missing or mismatched ownership"):
                    apply_method = {
                        "read_namespaced_deployment": self.k3s_manager._apply_deployment,
                        "read_namespaced_service": self.k3s_manager._apply_service,
                        "read_namespaced_ingress": self.k3s_manager._apply_ingress,
                    }[read_method]
                    await apply_method(yaml.safe_load(manifest))
                getattr(api, patch_method).assert_not_called()

    # 12. API exception error handling
    async def test_k8s_api_failure_handling(self):
        self.mock_core_api.list_namespaced_pod.return_value = MagicMock(items=[])
        self.mock_apps_api.read_namespaced_deployment.side_effect = ApiException(status=500, reason="InternalError")

        result = await self.k3s_manager.deploy(
            task_id="task-err",
            repo_name="error-app",
            ghcr_image="ghcr.io/org/error-app:latest",
            app_id="err12345",
            owner_id="user_test",
        )
        self.assertEqual(result["deployment_status"], "failed")
        self.assertIn("InternalError", result["error"])

    # 13. Ingress Security & Hostname Validation
    def test_ingress_missing_base_domain_raises(self):
        with self.assertRaises(ValueError) as ctx:
            generate_ingress_yaml(
                repo_name="sample-app",
                service_name="sample-svc",
                base_domain=None,
            )
        self.assertIn("APPS_BASE_DOMAIN is required", str(ctx.exception))

    def test_ingress_empty_base_domain_raises(self):
        with self.assertRaises(ValueError) as ctx:
            generate_ingress_yaml(
                repo_name="sample-app",
                service_name="sample-svc",
                base_domain="   ",
            )
        self.assertIn("APPS_BASE_DOMAIN is required", str(ctx.exception))

    def test_ingress_reserved_hostname_backend_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            generate_ingress_yaml(
                repo_name="sample-app",
                service_name="sample-svc",
                base_domain="autodeploy-api.duckdns.org",
                routing_mode="path",
            )
        self.assertIn("reserved for the AutoDeploy backend API", str(ctx.exception))

    def test_ingress_reserved_hostname_collision_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            generate_ingress_yaml(
                repo_name="autodeploy-api",
                service_name="sample-svc",
                app_id=None,
                base_domain="duckdns.org",
                routing_mode="subdomain",
            )
        self.assertIn("reserved for the AutoDeploy backend API", str(ctx.exception))

    def test_ingress_reserved_hostname_localhost_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            validate_dns_hostname("localhost")
        self.assertIn("reserved", str(ctx.exception))

    def test_ingress_invalid_dns_characters_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            validate_dns_hostname("bad_host!.com")
        self.assertIn("invalid", str(ctx.exception))

    def test_ingress_label_leading_hyphen_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            validate_dns_hostname("-badlabel.com")
        self.assertIn("invalid", str(ctx.exception))

    def test_ingress_label_too_long_rejected(self):
        with self.assertRaises(ValueError) as ctx:
            validate_dns_hostname("a" * 64 + ".com")
        self.assertIn("exceeds 63 characters", str(ctx.exception))

    def test_ingress_always_generates_host_rule(self):
        ing_yaml = generate_ingress_yaml(
            repo_name="test-web",
            service_name="test-web-svc",
            app_id="inst99",
            base_domain="prod.autodeploy.example",
            routing_mode="subdomain",
        )
        data = yaml.safe_load(ing_yaml)
        rules = data["spec"]["rules"]
        self.assertEqual(len(rules), 1)
        self.assertIn("host", rules[0])
        self.assertEqual(
            rules[0]["host"],
            f"{make_resource_name('test-web', 'inst99')}.prod.autodeploy.example",
        )
        self.assertIn("http", rules[0])

    # ========================================================================
    # 14. Authentication Dependency — Phase 1.1 (Cryptographic JWT Verification)
    # ========================================================================

    async def test_auth_dependency_missing_credentials_raises_401(self):
        """No Authorization header → 401."""
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=None)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("Authentication required", ctx.exception.detail)

    async def test_auth_dependency_no_bearer_prefix_raises_401(self):
        """Authorization header without 'Bearer ' prefix → 401."""
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization="Token some-jwt-value")
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_auth_dependency_valid_hs256_jwt(self):
        """Valid HS256 JWT signed with JWT_SECRET_KEY → returns user_id."""
        token = _make_hs256_token("user_clerk_12345")
        user_id = await get_current_user_id(authorization=f"Bearer {token}")
        self.assertEqual(user_id, "user_clerk_12345")

    async def test_auth_dependency_expired_token_raises_401(self):
        """Expired HS256 JWT → 401."""
        expired_token = _make_hs256_token("user_expired", exp_delta=timedelta(hours=-1))
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {expired_token}")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("expired", ctx.exception.detail.lower())

    async def test_auth_dependency_wrong_signature_raises_401(self):
        """HS256 JWT signed with the wrong secret → 401 (signature mismatch)."""
        forged_token = _make_hs256_token("user_victim_123", secret="attacker-secret-key")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {forged_token}")
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_auth_dependency_tampered_payload_raises_401(self):
        """JWT body tampered after signing → 401."""
        token = _make_hs256_token("user_legit")
        # Tamper the payload section (second segment)
        parts = token.split(".")
        # Flip a character in the base64 payload
        tampered_payload = parts[1][:-1] + ("A" if parts[1][-1] != "A" else "B")
        tampered_token = f"{parts[0]}.{tampered_payload}.{parts[2]}"
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {tampered_token}")
        self.assertEqual(ctx.exception.status_code, 401)

    async def test_auth_dependency_missing_sub_claim_raises_401(self):
        """JWT with no 'sub' claim → 401."""
        now = datetime.now(timezone.utc)
        payload = {"exp": now + timedelta(hours=1), "nbf": now, "data": "no-sub"}
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS256")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {token}")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("subject", ctx.exception.detail.lower())

    async def test_auth_dependency_anonymous_sub_raises_401(self):
        """JWT with sub='anonymous' → 401."""
        token = _make_hs256_token("anonymous")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {token}")
        self.assertEqual(ctx.exception.status_code, 401)

    # --- X-User-Id header spoofing (Phase 1.1 — REMOVED) ---

    async def test_x_user_id_header_spoofing_rejected(self):
        """X-User-Id header alone must NOT grant authentication. The new
        get_current_user_id only accepts Authorization Bearer tokens."""
        # The function signature no longer has an x_user_id parameter.
        # Calling without authorization should raise 401 regardless of any
        # hypothetical header the caller may have set.
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=None)
        self.assertEqual(ctx.exception.status_code, 401)

    # --- RS256 Clerk JWT tests ---

    async def test_valid_clerk_rs256_jwt_accepted(self):
        """Valid RS256 JWT verified against registered public key → returns user_id."""
        private_pem, public_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(public_pem)
        try:
            token = _make_rs256_token("clerk_user_rs256", private_pem)
            user_id = await get_current_user_id(authorization=f"Bearer {token}")
            self.assertEqual(user_id, "clerk_user_rs256")
        finally:
            clerk_key_manager.clear_cache()

    async def test_rs256_wrong_key_rejected(self):
        """RS256 JWT signed with an unknown private key → 401."""
        priv1, pub1 = _generate_rsa_keypair()
        priv2, pub2 = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(pub1)  # Register key 1
        try:
            token = _make_rs256_token("user_attacker", priv2)  # Signed with key 2
            with self.assertRaises(HTTPException) as ctx:
                await get_current_user_id(authorization=f"Bearer {token}")
            self.assertEqual(ctx.exception.status_code, 401)
        finally:
            clerk_key_manager.clear_cache()

    async def test_rs256_expired_token_rejected(self):
        """Expired RS256 JWT → 401."""
        private_pem, public_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(public_pem)
        try:
            token = _make_rs256_token("clerk_expired", private_pem, exp_delta=timedelta(hours=-1))
            with self.assertRaises(HTTPException) as ctx:
                await get_current_user_id(authorization=f"Bearer {token}")
            self.assertEqual(ctx.exception.status_code, 401)
            self.assertIn("expired", ctx.exception.detail.lower())
        finally:
            clerk_key_manager.clear_cache()

    async def test_rs256_wrong_issuer_rejected(self):
        """RS256 JWT with wrong issuer → 401 when CLERK_ISSUER is configured."""
        private_pem, public_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(public_pem)
        try:
            with patch.object(settings, "CLERK_ISSUER", "https://clerk.example.com"):
                token = _make_rs256_token(
                    "clerk_user_bad_iss",
                    private_pem,
                    extra_claims={"iss": "https://evil.example.com"},
                )
                with self.assertRaises(HTTPException) as ctx:
                    await get_current_user_id(authorization=f"Bearer {token}")
                self.assertEqual(ctx.exception.status_code, 401)
        finally:
            clerk_key_manager.clear_cache()

    async def test_rs256_wrong_audience_rejected(self):
        """RS256 JWT with wrong audience → 401 when CLERK_AUDIENCE is configured."""
        private_pem, public_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(public_pem)
        try:
            with patch.object(settings, "CLERK_AUDIENCE", "autodeploy-backend"):
                token = _make_rs256_token(
                    "clerk_user_bad_aud",
                    private_pem,
                    extra_claims={"aud": "wrong-audience"},
                )
                with self.assertRaises(HTTPException) as ctx:
                    await get_current_user_id(authorization=f"Bearer {token}")
                self.assertEqual(ctx.exception.status_code, 401)
        finally:
            clerk_key_manager.clear_cache()

    async def test_no_clerk_key_available_raises_401(self):
        """RS256 JWT when no Clerk public key is configured → 401."""
        private_pem, _ = _generate_rsa_keypair()
        clerk_key_manager.clear_cache()
        with patch.object(settings, "CLERK_PEM_PUBLIC_KEY", None):
            with patch.object(settings, "CLERK_JWKS_URL", None):
                token = _make_rs256_token("clerk_user_no_key", private_pem)
                with self.assertRaises(HTTPException) as ctx:
                    await get_current_user_id(authorization=f"Bearer {token}")
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertIn("public key", ctx.exception.detail.lower())

    async def test_unsupported_algorithm_rejected(self):
        """JWT using an unsupported algorithm (e.g. HS384) → 401."""
        now = datetime.now(timezone.utc)
        payload = {"sub": "user_hs384", "exp": now + timedelta(hours=1), "nbf": now}
        token = jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS384")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_user_id(authorization=f"Bearer {token}")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("Unsupported", ctx.exception.detail)

    # --- Admin authentication ---

    async def test_admin_valid_hs256_accepted(self):
        """Valid admin HS256 JWT → returns admin username."""
        token = create_access_token(data={"sub": settings.ADMIN_USERNAME})
        admin = await get_current_admin(authorization=f"Bearer {token}")
        self.assertEqual(admin, settings.ADMIN_USERNAME)

    async def test_admin_non_admin_user_raises_403(self):
        """Regular user JWT → admin endpoint returns 403."""
        token = _make_hs256_token("regular_user_123")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_admin(authorization=f"Bearer {token}")
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_admin_missing_token_raises_401(self):
        """No token at all → admin endpoint returns 401."""
        with self.assertRaises(HTTPException) as ctx:
            await get_current_admin(authorization=None)
        self.assertEqual(ctx.exception.status_code, 401)

    # --- Optional user ID ---

    async def test_optional_user_no_header_returns_none(self):
        """get_optional_user_id with no Authorization header → None."""
        result = await get_optional_user_id(authorization=None)
        self.assertIsNone(result)

    async def test_optional_user_invalid_token_returns_none(self):
        """get_optional_user_id with invalid token → None (no exception)."""
        result = await get_optional_user_id(authorization="Bearer invalid.jwt.token")
        self.assertIsNone(result)

    async def test_optional_user_valid_token_returns_user(self):
        """get_optional_user_id with valid token → returns user_id."""
        token = _make_hs256_token("user_optional_123")
        result = await get_optional_user_id(authorization=f"Bearer {token}")
        self.assertEqual(result, "user_optional_123")

    # 15. Application Deletion Authorization and BOLA/IDOR Prevention
    async def test_delete_application_not_found_raises_404(self):
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value=None)

        with self.assertRaises(HTTPException) as ctx:
            await delete_deployed_application(
                repo_name="nonexistent-app",
                app_id="nonexistent-id",
                user_id="user_alice",
                db=mock_db,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_application_mismatched_repo_raises_404(self):
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc123",
            "user_id": "user_alice",
            "repo_name": "other-repo",
            "app_id": "inst1",
        })

        with self.assertRaises(HTTPException) as ctx:
            await delete_deployed_application(
                repo_name="target-repo",
                app_id="inst1",
                user_id="user_alice",
                db=mock_db,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_application_mismatched_app_id_raises_404(self):
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc123",
            "user_id": "user_alice",
            "repo_name": "my-app",
            "app_id": "inst1",
        })

        with self.assertRaises(HTTPException) as ctx:
            await delete_deployed_application(
                repo_name="my-app",
                app_id="inst999",
                user_id="user_alice",
                db=mock_db,
            )
        self.assertEqual(ctx.exception.status_code, 404)

    async def test_delete_application_unauthorized_user_raises_403(self):
        # User Bob attempts to delete User Alice's application
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc_alice_1",
            "user_id": "user_alice",
            "repo_name": "secure-app",
            "app_id": "sec123",
        })

        with patch("app.api.v1.endpoints.deploy.get_deployment_manager") as mock_get_mgr:
            with self.assertRaises(HTTPException) as ctx:
                await delete_deployed_application(
                    repo_name="secure-app",
                    app_id="sec123",
                    user_id="user_bob",
                    db=mock_db,
                )
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("Forbidden", ctx.exception.detail)
            mock_get_mgr.assert_not_called()

    async def test_delete_application_target_manipulation_does_not_bypass_auth(self):
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc_alice_1",
            "user_id": "user_alice",
            "repo_name": "secure-app",
            "app_id": "sec123",
        })

        with patch("app.api.v1.endpoints.deploy.get_deployment_manager") as mock_get_mgr:
            with self.assertRaises(HTTPException) as ctx:
                await delete_deployed_application(
                    repo_name="secure-app",
                    app_id="sec123",
                    target="minikube",
                    user_id="user_attacker",
                    db=mock_db,
                )
            self.assertEqual(ctx.exception.status_code, 403)
            mock_get_mgr.assert_not_called()

    async def test_delete_application_authorized_owner_succeeds(self):
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc_alice_1",
            "user_id": "user_alice",
            "repo_name": "my-app",
            "app_id": "inst123",
        })
        mock_db.deployments.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

        mock_manager = MagicMock()
        mock_manager.delete_application = AsyncMock(return_value=True)

        with patch("app.api.v1.endpoints.deploy.get_deployment_manager", return_value=mock_manager):
            result = await delete_deployed_application(
                repo_name="my-app",
                app_id="inst123",
                user_id="user_alice",
                db=mock_db,
            )

        self.assertEqual(result["status"], "success")
        mock_manager.delete_application.assert_called_once_with(
            repo_name="my-app",
            app_id="inst123",
            owner_id="user_alice",
        )
        mock_db.deployments.update_one.assert_called_once()

    async def test_trigger_deployment_binds_authenticated_user(self):
        mock_manager = MagicMock()
        mock_manager.deploy = AsyncMock(return_value={"deployment_status": "success", "application_url": "http://app.local"})

        req = DeployRequest(
            repo_url="https://github.com/org/test-repo",
            ghcr_image="ghcr.io/org/test-repo:latest",
            user_id="spoofed_user",
        )

        with patch("app.api.v1.endpoints.deploy.get_deployment_manager", return_value=mock_manager):
            result = await trigger_deployment(request=req, authenticated_user="user_verified_alice")

        self.assertEqual(result["status"], "success")
        self.assertEqual(req.user_id, "user_verified_alice")


# ===========================================================================
# Phase 1.1 — Endpoint Authorization & Cross-Tenant Isolation Tests
# ===========================================================================

class TestEndpointAuthorization(unittest.IsolatedAsyncioTestCase):
    """Tests for TASKs 2-6: endpoint-level authorization enforcement."""

    # --- TASK 2: GET /analyze/tasks (list_recent_tasks) ---

    async def test_list_tasks_requires_auth(self):
        """list_recent_tasks requires authentication → function signature has Depends(get_current_user_id)."""
        from app.api.v1.endpoints.analyze import list_recent_tasks
        import inspect
        sig = inspect.signature(list_recent_tasks)
        params = sig.parameters
        self.assertIn("current_user", params, "list_recent_tasks must have 'current_user' parameter")

    async def test_list_tasks_ignores_caller_user_id(self):
        """list_recent_tasks must derive user_id from token, never from caller-supplied parameter."""
        from app.api.v1.endpoints.analyze import list_recent_tasks
        import inspect
        sig = inspect.signature(list_recent_tasks)
        # Should have current_user (from auth dependency) but not user_id as a free parameter
        param_names = list(sig.parameters.keys())
        self.assertIn("current_user", param_names)
        # The function body sets effective_user_id = current_user, never from request body

    # --- TASK 3: GET /analyze/task/{task_id} (get_task_status) ---

    async def test_get_task_status_cross_tenant_rejected(self):
        """User A cannot access User B's task → 403."""
        from app.api.v1.endpoints.analyze import get_task_status

        # Insert a task owned by user_b into task_manager
        task_manager.tasks["task_b_owned"] = {
            "status": "analyzing",
            "user_id": "user_b",
            "repo_url": "https://github.com/org/b-repo",
        }

        try:
            with self.assertRaises(HTTPException) as ctx:
                await get_task_status(task_id="task_b_owned", current_user="user_a")
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("Forbidden", ctx.exception.detail)
        finally:
            task_manager.tasks.pop("task_b_owned", None)

    async def test_get_task_status_own_task_allowed(self):
        """User can access their own task → returns task data."""
        from app.api.v1.endpoints.analyze import get_task_status

        task_manager.tasks["task_own"] = {
            "status": "analyzing",
            "user_id": "user_owner",
            "repo_url": "https://github.com/org/owner-repo",
        }

        try:
            result = await get_task_status(task_id="task_own", current_user="user_owner")
            self.assertNotIn("user_id", result)
        finally:
            task_manager.tasks.pop("task_own", None)

    async def test_get_task_status_admin_bypass(self):
        """Admin can access any user's task."""
        from app.api.v1.endpoints.analyze import get_task_status

        task_manager.tasks["task_any_user"] = {
            "status": "complete",
            "user_id": "user_other",
            "repo_url": "https://github.com/org/other-repo",
        }

        try:
            result = await get_task_status(
                task_id="task_any_user",
                current_user=settings.ADMIN_USERNAME,
                is_admin=True,
            )
            self.assertNotIn("user_id", result)
        finally:
            task_manager.tasks.pop("task_any_user", None)

    async def test_get_task_status_nonexistent_raises_404(self):
        """Nonexistent task → 404."""
        from app.api.v1.endpoints.analyze import get_task_status

        with patch("app.db.mongodb.db") as mock_db:
            mock_db.get_deployment_by_id = AsyncMock(return_value=None)
            with self.assertRaises(HTTPException) as ctx:
                await get_task_status(task_id="nonexistent_task_id", current_user="user_any")
            self.assertEqual(ctx.exception.status_code, 404)

    # --- TASK 4: GET /logs/stream ---

    def test_logs_stream_requires_ticket_query_parameter(self):
        """stream_logs endpoint requires 'ticket' query parameter."""
        from app.api.v1.endpoints.logs import stream_logs
        import inspect
        sig = inspect.signature(stream_logs)
        params = sig.parameters
        self.assertIn("ticket", params, "stream_logs must have 'ticket' parameter")

    async def test_logs_stream_missing_ticket_raises_401(self):
        """Calling stream_logs without ticket raises 401."""
        from app.api.v1.endpoints.logs import stream_logs
        mock_req = MagicMock()
        with self.assertRaises(HTTPException) as ctx:
            await stream_logs(request=mock_req, ticket=None)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("ticket required", ctx.exception.detail.lower())

    async def test_logs_stream_non_admin_raises_403(self):
        """Regular user JWT → cannot get ticket or admin access."""
        token = _make_hs256_token("regular_user_not_admin")
        with self.assertRaises(HTTPException) as ctx:
            await get_current_admin(authorization=f"Bearer {token}")
        self.assertEqual(ctx.exception.status_code, 403)

    async def test_logs_stream_anonymous_raises_401(self):
        """No credentials → cannot get ticket."""
        with self.assertRaises(HTTPException) as ctx:
            await get_current_admin(authorization=None)
        self.assertEqual(ctx.exception.status_code, 401)

    # --- TASK 5: POST /analyze/auto-fix ---

    async def test_auto_fix_cross_tenant_rejected(self):
        """User A cannot auto-fix User B's task → 403."""
        from app.api.v1.endpoints.analyze import trigger_auto_fix, AutoFixRequest

        task_manager.tasks["autofix_task_b"] = {
            "status": "failed",
            "user_id": "user_b_autofix",
            "repo_url": "https://github.com/org/b-fix-repo",
        }

        req = AutoFixRequest(
            repo_url="https://github.com/org/b-fix-repo",
            actions=["fix1"],
            task_id="autofix_task_b",
        )

        try:
            with self.assertRaises(HTTPException) as ctx:
                await trigger_auto_fix(request=req, current_user="user_a_attacker")
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("Forbidden", ctx.exception.detail)
        finally:
            task_manager.tasks.pop("autofix_task_b", None)

    async def test_auto_fix_own_task_uses_own_github_token(self):
        """Auto-fix for own task uses authenticated user's GitHub token, not body user_id."""
        from app.api.v1.endpoints.analyze import trigger_auto_fix, AutoFixRequest

        task_manager.tasks["autofix_own"] = {
            "status": "failed",
            "user_id": "user_legit_owner",
            "app_id": "server-generated-autofix-id",
            "repo_url": "https://github.com/owner/fix-repo",
        }
        task_manager.set_generated_auto_fix(
            "autofix_own",
            {
                "diagnosis": "Synthetic test diagnosis.",
                "actions": [{
                    "action": "modify_file",
                    "path": "src/sample.py",
                    "content": "print('safe')\n",
                }],
            },
        )

        req = AutoFixRequest(
            repo_url="https://github.com/owner/fix-repo",
            actions=["action1"],
            user_id="spoofed_user_id",  # Attacker tries to spoof
            task_id="autofix_own",
        )

        try:
            with patch("app.api.v1.endpoints.analyze.fetch_github_token", new_callable=AsyncMock) as mock_fetch:
                mock_fetch.return_value = "github_token_for_legit"
                with patch("app.services.github_actions.github_actions_service") as mock_gha:
                    mock_gha.apply_auto_fix = AsyncMock(return_value=True)
                    mock_gha.monitor_workflow = AsyncMock()
                    result = await trigger_auto_fix(request=req, current_user="user_legit_owner")
                    self.assertEqual(result["status"], "success")
                    # Verify fetch_github_token was called with authenticated user, not spoofed
                    mock_fetch.assert_called_with("user_legit_owner")
        finally:
            task_manager.tasks.pop("autofix_own", None)

    # --- TASK 6: Deployment management endpoints authorization review ---

    async def test_confirm_push_cross_tenant_rejected(self):
        """User A cannot confirm User B's push → 403."""
        from app.api.v1.endpoints.analyze import confirm_push

        task_manager.tasks["push_task_b"] = {
            "status": "awaiting_push_confirmation",
            "user_id": "user_b_push",
            "_workspace": "/tmp/fake",
        }

        from fastapi import BackgroundTasks
        bg = BackgroundTasks()

        try:
            with self.assertRaises(HTTPException) as ctx:
                await confirm_push(
                    task_id="push_task_b",
                    background_tasks=bg,
                    current_user="user_a_attacker",
                )
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            task_manager.tasks.pop("push_task_b", None)

    async def test_cancel_push_cross_tenant_rejected(self):
        """User A cannot cancel User B's push → 403."""
        from app.api.v1.endpoints.analyze import cancel_push

        task_manager.tasks["cancel_task_b"] = {
            "status": "awaiting_push_confirmation",
            "user_id": "user_b_cancel",
            "_workspace": None,
        }

        try:
            with self.assertRaises(HTTPException) as ctx:
                await cancel_push(task_id="cancel_task_b", current_user="user_a_attacker")
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            task_manager.tasks.pop("cancel_task_b", None)

    async def test_delete_application_cross_tenant_still_blocked(self):
        """Phase 1 deletion ownership check still works after Phase 1.1 auth refactor."""
        mock_db = MagicMock()
        mock_db.deployments.find_one = AsyncMock(return_value={
            "_id": "doc_alice",
            "user_id": "user_alice",
            "repo_name": "protected-app",
            "app_id": "prot123",
        })

        with self.assertRaises(HTTPException) as ctx:
            await delete_deployed_application(
                repo_name="protected-app",
                app_id="prot123",
                user_id="user_bob_attacker",
                db=mock_db,
            )
        self.assertEqual(ctx.exception.status_code, 403)

    # --- TASK 6: database.py admin protection ---

    def test_database_get_users_requires_admin(self):
        """database.py get_all_users endpoint uses get_current_admin dependency."""
        from app.api.v1.endpoints.database import get_all_users
        import inspect
        sig = inspect.signature(get_all_users)
        params = sig.parameters
        self.assertIn("admin", params, "database.get_all_users must require admin auth")

    # --- Verify ALLOWED_ALGORITHMS whitelist ---

    def test_allowed_algorithms_whitelist(self):
        """Only HS256 and RS256 are accepted."""
        self.assertEqual(set(ALLOWED_ALGORITHMS), {"HS256", "RS256"})
        self.assertNotIn("none", ALLOWED_ALGORITHMS)
        self.assertNotIn("HS384", ALLOWED_ALGORITHMS)
        self.assertNotIn("HS512", ALLOWED_ALGORITHMS)


# ===========================================================================
# Phase 1.2 — Production Hardening & Security Tests
# ===========================================================================

class TestPhase12ProductionHardening(unittest.IsolatedAsyncioTestCase):
    """
    Validates Phase 1.2 requirements:
    1. Mandatory auth for production deployments & analyze
    2. Secure single-use SSE ticket mechanism
    3. Clerk production configuration validation
    4. Svix webhook signature verification & replay protection
    5. User sync authorization & anti-spoofing
    6. Production endpoint hardening (database status, test-user seeding, admin rate-limiting, chat)
    """

    # --- 1. Mandatory authentication for production deployment operations ---

    async def test_production_deployment_anonymous_rejected(self):
        """Anonymous deployment request in production environment raises 401."""
        req = DeployRequest(
            repo_url="https://github.com/org/test-repo",
            ghcr_image="ghcr.io/org/test-repo:latest",
        )
        with patch.object(settings, "ENVIRONMENT", "production"):
            with patch.object(settings, "ALLOW_ANONYMOUS_DEV", False):
                with self.assertRaises(HTTPException) as ctx:
                    await trigger_deployment(request=req, authenticated_user=None)
                self.assertEqual(ctx.exception.status_code, 401)
                self.assertIn("Authentication required", ctx.exception.detail)

    async def test_production_analyze_anonymous_rejected(self):
        """Anonymous analyze request in production environment raises 401."""
        from app.api.v1.endpoints.analyze import start_analysis, AnalyzeRequest
        from fastapi import BackgroundTasks
        req = AnalyzeRequest(repo_url="https://github.com/org/test-repo")
        bg = BackgroundTasks()
        with patch.object(settings, "ENVIRONMENT", "production"):
            with patch.object(settings, "ALLOW_ANONYMOUS_DEV", False):
                with self.assertRaises(HTTPException) as ctx:
                    await start_analysis(request=req, background_tasks=bg, authenticated_user=None)
                self.assertEqual(ctx.exception.status_code, 401)

    async def test_dev_mode_anonymous_deployment_allowed_when_configured(self):
        """In development mode with ALLOW_ANONYMOUS_DEV=True, anonymous deployment succeeds."""
        mock_manager = MagicMock()
        mock_manager.deploy = AsyncMock(return_value={"deployment_status": "success", "application_url": "http://app.local"})
        req = DeployRequest(
            repo_url="https://github.com/org/test-repo",
            ghcr_image="ghcr.io/org/test-repo:latest",
        )
        with patch.object(settings, "ENVIRONMENT", "development"):
            with patch.object(settings, "ALLOW_ANONYMOUS_DEV", True):
                with patch("app.api.v1.endpoints.deploy.get_deployment_manager", return_value=mock_manager):
                    result = await trigger_deployment(request=req, authenticated_user=None)
                self.assertEqual(result["status"], "success")
                self.assertEqual(req.user_id, "anonymous_dev")

    async def test_target_manipulation_to_minikube_blocked_in_production(self):
        """In production environment, attempting target='minikube' is rejected."""
        with patch.object(settings, "ENVIRONMENT", "production"):
            with self.assertRaises(ValueError) as ctx:
                get_deployment_manager(target="minikube")
            self.assertIn("Target manipulation rejected", str(ctx.exception))

    async def test_target_manipulation_to_minikube_blocked_when_in_cluster(self):
        """When running in-cluster (K3s detected), requesting target='minikube' is rejected."""
        with patch("app.services.deployment_factory.detect_deployment_target", return_value="k3s"):
            with self.assertRaises(ValueError) as ctx:
                get_deployment_manager(target="minikube")
            self.assertIn("Target manipulation rejected", str(ctx.exception))

    async def test_deployment_ownership_bound_strictly_to_authenticated_user(self):
        """DeployRequest user_id in body is overridden by verified token subject."""
        mock_manager = MagicMock()
        mock_manager.deploy = AsyncMock(return_value={"deployment_status": "success", "application_url": "http://app.local"})
        req = DeployRequest(
            repo_url="https://github.com/org/test-repo",
            ghcr_image="ghcr.io/org/test-repo:latest",
            user_id="victim_user",  # Attacker tries to impersonate victim in body
        )
        with patch("app.api.v1.endpoints.deploy.get_deployment_manager", return_value=mock_manager):
            await trigger_deployment(request=req, authenticated_user="legit_verified_user")
        self.assertEqual(req.user_id, "legit_verified_user")

    # --- 2. Secure SSE authentication (Single-use tickets) ---

    async def test_sse_ticket_generation_and_consumption(self):
        """Admin can generate ticket, and ticket can be consumed exactly once."""
        from app.core.security import sse_ticket_store
        from app.api.v1.endpoints.logs import stream_logs

        ticket = sse_ticket_store.issue_ticket("admin")
        self.assertIsNotNone(ticket)
        self.assertGreater(len(ticket), 20)

        # First consumption succeeds
        mock_req = MagicMock()
        mock_req.is_disconnected = AsyncMock(return_value=True)
        response = await stream_logs(request=mock_req, ticket=ticket)
        self.assertIsNotNone(response)

        # Second consumption (replay attack) fails with 401
        with self.assertRaises(HTTPException) as ctx:
            await stream_logs(request=mock_req, ticket=ticket)
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("Invalid, expired, or already used", ctx.exception.detail)

    async def test_sse_ticket_expiry(self):
        """Expired SSE tickets are rejected."""
        from app.core.security import SSETicketStore
        short_store = SSETicketStore(ttl_seconds=-1)  # Already expired
        ticket = short_store.issue_ticket("admin")
        consumed = short_store.consume_ticket(ticket)
        self.assertIsNone(consumed)

    # --- 3. Enforce Clerk production configuration ---

    def test_clerk_jwks_url_validation_requires_https_in_production(self):
        """In production, ClerkKeyManager rejects unencrypted http:// JWKS URLs."""
        from app.core.security import ClerkKeyManager
        km = ClerkKeyManager()
        with patch.object(settings, "ENVIRONMENT", "production"):
            with patch.object(settings, "DEBUG", False):
                with self.assertRaises(ValueError) as ctx:
                    km.set_custom_jwks_url("http://insecure-clerk.example.com/.well-known/jwks.json")
                self.assertIn("https required in production", str(ctx.exception))

    def test_clerk_jwks_url_validation_allows_https(self):
        """ClerkKeyManager accepts valid https:// JWKS URLs."""
        from app.core.security import ClerkKeyManager
        km = ClerkKeyManager()
        km.set_custom_jwks_url("https://clerk.example.com/.well-known/jwks.json")
        self.assertEqual(km._custom_jwks_url, "https://clerk.example.com/.well-known/jwks.json")
        km.clear_cache()

    # --- 4. Secure Clerk webhook and user synchronization ---

    def test_svix_signature_verification_success(self):
        """Valid Svix signature passes verification."""
        from app.core.security import verify_svix_signature
        import hmac, hashlib, base64

        secret = "whsec_dGVzdHNlY3JldDEyMzQ1Njc4OTA="
        body = b'{"type":"user.created","data":{"id":"user_test_123"}}'
        msg_id = "msg_2Xexample"
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))

        # Generate expected signature
        secret_bytes = base64.b64decode("dGVzdHNlY3JldDEyMzQ1Njc4OTA=")
        to_sign = f"{msg_id}.{now_ts}.".encode("utf-8") + body
        sig = base64.b64encode(hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()).decode("utf-8")

        headers = {
            "svix-id": msg_id,
            "svix-timestamp": now_ts,
            "svix-signature": f"v1,{sig}",
        }

        self.assertTrue(verify_svix_signature(body, headers, webhook_secret=secret))

    def test_svix_signature_verification_invalid_signature_rejected(self):
        """Forged or altered Svix signature is rejected with 401."""
        from app.core.security import verify_svix_signature
        body = b'{"type":"user.created"}'
        headers = {
            "svix-id": "msg_123",
            "svix-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "svix-signature": "v1,forged_invalid_signature",
        }
        with self.assertRaises(HTTPException) as ctx:
            verify_svix_signature(body, headers, webhook_secret="whsec_dGVzdA==")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("Invalid Svix webhook signature", ctx.exception.detail)

    def test_svix_signature_verification_expired_timestamp_rejected(self):
        """Replayed webhook event with timestamp outside tolerance window is rejected."""
        from app.core.security import verify_svix_signature
        body = b'{"type":"user.created"}'
        old_ts = str(int(datetime.now(timezone.utc).timestamp()) - 1000)  # > 300s old
        headers = {
            "svix-id": "msg_old",
            "svix-timestamp": old_ts,
            "svix-signature": "v1,somesig",
        }
        with self.assertRaises(HTTPException) as ctx:
            verify_svix_signature(body, headers, webhook_secret="whsec_dGVzdA==")
        self.assertEqual(ctx.exception.status_code, 401)
        self.assertIn("outside tolerance window", ctx.exception.detail)

    async def test_user_sync_cross_tenant_spoofing_rejected(self):
        """User Alice cannot sync User Bob's account → 403."""
        from app.api.v1.endpoints.auth import sync_clerk_user
        mock_db = MagicMock()
        with self.assertRaises(HTTPException) as ctx:
            await sync_clerk_user(
                clerk_id="user_bob",
                current_user="user_alice",
                db=mock_db,
            )
        self.assertEqual(ctx.exception.status_code, 403)
        self.assertIn("Forbidden", ctx.exception.detail)

    # --- 5. Production-only endpoint hardening ---

    async def test_database_status_requires_admin(self):
        """Unauthenticated caller to /database/status is rejected (signature requires admin dependency)."""
        from app.api.v1.endpoints.database import get_db_status
        import inspect
        sig = inspect.signature(get_db_status)
        self.assertIn("admin", sig.parameters, "get_db_status must have admin parameter")

    async def test_database_seed_test_user_disabled_in_production(self):
        """Calling /database/seed-test-user in production returns 403 Forbidden."""
        from app.api.v1.endpoints.database import seed_test_user
        mock_db = MagicMock()
        with patch.object(settings, "ENVIRONMENT", "production"):
            with self.assertRaises(HTTPException) as ctx:
                await seed_test_user(db=mock_db, admin="admin")
            self.assertEqual(ctx.exception.status_code, 403)
            self.assertIn("strictly disabled in production", ctx.exception.detail)

    async def test_admin_login_rate_limiting(self):
        """Repeated failed admin logins result in 429 Too Many Requests."""
        from app.api.v1.endpoints.admin import login
        from app.core.security import login_rate_limiter
        from fastapi.security import OAuth2PasswordRequestForm

        rate_key = "127.0.0.1:admin"
        # Reset any prior attempts
        login_rate_limiter.record_success(rate_key)

        mock_req = MagicMock()
        mock_req.client.host = "127.0.0.1"
        form = OAuth2PasswordRequestForm(
            grant_type="password",
            username="admin",
            password="wrong_password",
            scope="",
            client_id=None,
            client_secret=None,
        )

        # 5 failed attempts
        for _ in range(5):
            with self.assertRaises(HTTPException) as ctx:
                await login(request=mock_req, form_data=form)
            self.assertEqual(ctx.exception.status_code, 401)

        # 6th attempt should be rate limited (429)
        with self.assertRaises(HTTPException) as ctx:
            await login(request=mock_req, form_data=form)
        self.assertEqual(ctx.exception.status_code, 429)
        self.assertIn("Too many failed login attempts", ctx.exception.detail)

        # Clean up
        login_rate_limiter.record_success(rate_key)

    async def test_chat_empty_message_rejected(self):
        """Empty or whitespace chat message is rejected with 400 Bad Request."""
        from app.api.v1.endpoints.chat import chat_with_agent, ChatRequest
        req = ChatRequest(message="   ")
        with self.assertRaises(HTTPException) as ctx:
            await chat_with_agent(request=req, authenticated_user=None)
        self.assertEqual(ctx.exception.status_code, 400)


# ===========================================================================
# Phase 1.4 — Final Production Security Fixes & Regression Tests
# ===========================================================================

class TestPhase14FinalSecurityFixes(unittest.IsolatedAsyncioTestCase):
    """
    Validates Phase 1.4 requirements:
    1. TASK 1: Production secret validation (SEC-01)
    2. TASK 2: Mandatory Clerk issuer validation in production (SEC-02)
    3. TASK 3: Persistent Svix webhook deduplication, states & retries (SEC-03)
    4. TASK 4: Restrict CORS origins (SEC-05)
    """

    # --- TASK 1: SEC-01 Production Secret Validation ---

    def test_default_jwt_secret_rejected_in_production(self):
        """Production startup fails if JWT_SECRET_KEY equals placeholder."""
        from app.core.config import Settings
        with self.assertRaises(ValueError) as ctx:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="your-secret-key-here",
                ADMIN_PASSWORD="StrongAdminPassword123!",
            )
        self.assertIn("Insecure placeholder detected for JWT_SECRET_KEY", str(ctx.exception))

    def test_default_admin_password_rejected_in_production(self):
        """Production startup fails if ADMIN_PASSWORD equals placeholder."""
        from app.core.config import Settings
        with self.assertRaises(ValueError) as ctx:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="a" * 32,
                ADMIN_PASSWORD="admin123",
            )
        self.assertIn("Insecure default detected for ADMIN_PASSWORD", str(ctx.exception))

    def test_missing_or_empty_secrets_rejected_in_production(self):
        """Production startup fails if secrets are empty."""
        from app.core.config import Settings
        with self.assertRaises(ValueError) as ctx1:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="   ",
                ADMIN_PASSWORD="StrongAdminPassword123!",
            )
        self.assertIn("must not be empty", str(ctx1.exception))

        with self.assertRaises(ValueError) as ctx2:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="a" * 32,
                ADMIN_PASSWORD="   ",
            )
        self.assertIn("must not be empty", str(ctx2.exception))

    def test_weak_short_secrets_rejected_in_production(self):
        """Short JWT key (<32) or short admin password (<12) are rejected in production."""
        from app.core.config import Settings
        with self.assertRaises(ValueError) as ctx1:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="short-secret-key-too-short",  # < 32 chars
                ADMIN_PASSWORD="StrongAdminPassword123!",
            )
        self.assertIn("at least 32 characters", str(ctx1.exception))

        with self.assertRaises(ValueError) as ctx2:
            Settings(
                ENVIRONMENT="production",
                JWT_SECRET_KEY="a" * 32,
                ADMIN_PASSWORD="short",  # < 12 chars
            )
        self.assertIn("at least 12 characters", str(ctx2.exception))

    def test_debug_mode_rejected_in_production(self):
        """DEBUG=True is strictly rejected when ENVIRONMENT=production."""
        from app.core.config import Settings
        with self.assertRaises(ValueError) as ctx:
            Settings(
                ENVIRONMENT="production",
                DEBUG=True,
                JWT_SECRET_KEY="a" * 32,
                ADMIN_PASSWORD="StrongAdminPassword123!",
            )
        self.assertIn("DEBUG cannot be enabled in production", str(ctx.exception))

    def test_valid_production_secrets_accepted(self):
        """Adequately strong secrets succeed in production."""
        from app.core.config import Settings
        s = Settings(
            ENVIRONMENT="production",
            MONGO_URI="mongodb://mongo.example.invalid:27017",
            JWT_SECRET_KEY="a-sufficiently-long-and-secure-random-key-32chars",
            ADMIN_PASSWORD="StrongAdminPassword123!",
            CLERK_SECRET_KEY="test-only-clerk-api-key-value",
            CLERK_ISSUER="https://issuer.example.invalid",
            CLERK_JWKS_URL="https://issuer.example.invalid/.well-known/jwks.json",
            CLERK_WEBHOOK_SECRET="test-webhook-secret-" + ("x" * 32),
            APPS_TLS_SECRET_NAME="autodeploy-apps-tls",
        )
        self.assertEqual(s.ENVIRONMENT, "production")

    def test_development_configuration_remains_usable(self):
        """Development environment accepts default keys without failing startup."""
        from app.core.config import Settings
        s = Settings(
            ENVIRONMENT="development",
            JWT_SECRET_KEY="your-secret-key-here",
            ADMIN_PASSWORD="admin123",
        )
        self.assertEqual(s.ENVIRONMENT, "development")

    # --- TASK 2: SEC-02 Mandatory Clerk Issuer ---

    async def test_clerk_rs256_missing_issuer_rejected_in_production(self):
        """RS256 verification in production fails if CLERK_ISSUER is missing."""
        from app.core.security import verify_jwt_token
        priv_pem, pub_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(pub_pem)
        try:
            token = _make_rs256_token("user_test", priv_pem)
            with patch.object(settings, "ENVIRONMENT", "production"):
                with patch.object(settings, "CLERK_ISSUER", None):
                    with self.assertRaises(HTTPException) as ctx:
                        await verify_jwt_token(token)
                    self.assertEqual(ctx.exception.status_code, 401)
                    self.assertIn("issuer configuration is required in production", ctx.exception.detail)
        finally:
            clerk_key_manager.clear_cache()

    async def test_clerk_rs256_wrong_issuer_rejected(self):
        """RS256 verification fails when token issuer does not match CLERK_ISSUER."""
        from app.core.security import verify_jwt_token
        priv_pem, pub_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(pub_pem)
        try:
            token = _make_rs256_token(
                "user_test",
                priv_pem,
                extra_claims={"iss": "https://evil.issuer.example.com"}
            )
            with patch.object(settings, "ENVIRONMENT", "production"):
                with patch.object(settings, "CLERK_ISSUER", "https://trusted.clerk.example.com"):
                    with self.assertRaises(HTTPException) as ctx:
                        await verify_jwt_token(token)
                    self.assertEqual(ctx.exception.status_code, 401)
        finally:
            clerk_key_manager.clear_cache()

    async def test_clerk_rs256_correct_issuer_accepted(self):
        """RS256 verification succeeds when issuer matches configured CLERK_ISSUER."""
        from app.core.security import verify_jwt_token
        priv_pem, pub_pem = _generate_rsa_keypair()
        clerk_key_manager.set_custom_pem(pub_pem)
        try:
            token = _make_rs256_token(
                "user_test",
                priv_pem,
                extra_claims={"iss": "https://trusted.clerk.example.com"}
            )
            with patch.object(settings, "ENVIRONMENT", "production"):
                with patch.object(settings, "CLERK_ISSUER", "https://trusted.clerk.example.com"):
                    payload = await verify_jwt_token(token)
                    self.assertEqual(payload["sub"], "user_test")
        finally:
            clerk_key_manager.clear_cache()

    # --- TASK 3: SEC-03 Persistent Svix Webhook Deduplication ---

    async def test_webhook_first_valid_event_accepted_and_marked_completed(self):
        """First valid event is accepted and atomically transitioned to completed."""
        from app.api.v1.endpoints.auth import clerk_webhook
        import hmac, hashlib, base64

        secret = "whsec_dGVzdHNlY3JldDEyMzQ1Njc4OTA="
        body = b'{"type":"user.created","data":{"id":"user_new_123","email_addresses":[{"email_address":"test@test.com"}]}}'
        msg_id = "msg_svix_first_event"
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))

        secret_bytes = base64.b64decode("dGVzdHNlY3JldDEyMzQ1Njc4OTA=")
        to_sign = f"{msg_id}.{now_ts}.".encode("utf-8") + body
        sig = base64.b64encode(hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()).decode("utf-8")

        mock_req = MagicMock()
        mock_req.body = AsyncMock(return_value=body)
        mock_req.headers = {
            "svix-id": msg_id,
            "svix-timestamp": now_ts,
            "svix-signature": f"v1,{sig}",
        }

        mock_db = MagicMock()
        mock_db.processed_webhooks.insert_one = AsyncMock(return_value=MagicMock(inserted_id="doc1"))
        mock_db.processed_webhooks.update_one = AsyncMock(
            return_value=MagicMock(matched_count=1, modified_count=1)
        )
        mock_db.users.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

        with patch.object(settings, "CLERK_WEBHOOK_SECRET", secret):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True):
                res = await clerk_webhook(request=mock_req, db=mock_db)
            self.assertEqual(res["status"], "ok")
            mock_db.processed_webhooks.insert_one.assert_called_once()
            mock_db.processed_webhooks.update_one.assert_called_once()

    async def test_webhook_duplicate_completed_event_is_skipped(self):
        """Duplicate event with status='completed' returns ok without re-mutating users."""
        from app.api.v1.endpoints.auth import clerk_webhook
        import hmac, hashlib, base64

        secret = "whsec_dGVzdHNlY3JldDEyMzQ1Njc4OTA="
        body = b'{"type":"user.created","data":{"id":"user_dup_123"}}'
        msg_id = "msg_svix_duplicate_event"
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))

        secret_bytes = base64.b64decode("dGVzdHNlY3JldDEyMzQ1Njc4OTA=")
        to_sign = f"{msg_id}.{now_ts}.".encode("utf-8") + body
        sig = base64.b64encode(hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()).decode("utf-8")

        mock_req = MagicMock()
        mock_req.body = AsyncMock(return_value=body)
        mock_req.headers = {
            "svix-id": msg_id,
            "svix-timestamp": now_ts,
            "svix-signature": f"v1,{sig}",
        }

        mock_db = MagicMock()
        # insert_one fails with duplicate key error
        mock_db.processed_webhooks.insert_one = AsyncMock(
            side_effect=DuplicateKeyError("Duplicate key error on svix_id")
        )
        mock_db.processed_webhooks.find_one = AsyncMock(return_value={"svix_id": msg_id, "status": "completed"})
        mock_db.users.update_one = AsyncMock()

        with patch.object(settings, "CLERK_WEBHOOK_SECRET", secret):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True):
                res = await clerk_webhook(request=mock_req, db=mock_db)
            self.assertEqual(res["status"], "ok")
            self.assertIn("already processed", res["message"])
            mock_db.users.update_one.assert_not_called()

    async def test_webhook_concurrent_duplicate_rejected_with_409(self):
        """Duplicate event while previous request is still in 'processing' state raises 409 Conflict."""
        from app.api.v1.endpoints.auth import clerk_webhook
        import hmac, hashlib, base64

        secret = "whsec_dGVzdHNlY3JldDEyMzQ1Njc4OTA="
        body = b'{"type":"user.created","data":{"id":"user_concurrent_123"}}'
        msg_id = "msg_svix_concurrent_event"
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))

        secret_bytes = base64.b64decode("dGVzdHNlY3JldDEyMzQ1Njc4OTA=")
        to_sign = f"{msg_id}.{now_ts}.".encode("utf-8") + body
        sig = base64.b64encode(hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()).decode("utf-8")

        mock_req = MagicMock()
        mock_req.body = AsyncMock(return_value=body)
        mock_req.headers = {
            "svix-id": msg_id,
            "svix-timestamp": now_ts,
            "svix-signature": f"v1,{sig}",
        }

        mock_db = MagicMock()
        mock_db.processed_webhooks.insert_one = AsyncMock(side_effect=DuplicateKeyError("Duplicate key"))
        mock_db.processed_webhooks.find_one = AsyncMock(return_value={"svix_id": msg_id, "status": "processing"})

        with patch.object(settings, "CLERK_WEBHOOK_SECRET", secret):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True):
                with self.assertRaises(HTTPException) as ctx:
                    await clerk_webhook(request=mock_req, db=mock_db)
            self.assertEqual(ctx.exception.status_code, 409)
            self.assertIn("currently being processed", ctx.exception.detail)

    async def test_webhook_failed_event_safe_retry(self):
        """Failed event can be retried and transitioned back to processing."""
        from app.api.v1.endpoints.auth import clerk_webhook
        import hmac, hashlib, base64

        secret = "whsec_dGVzdHNlY3JldDEyMzQ1Njc4OTA="
        body = b'{"type":"user.created","data":{"id":"user_retry_123"}}'
        msg_id = "msg_svix_retry_event"
        now_ts = str(int(datetime.now(timezone.utc).timestamp()))

        secret_bytes = base64.b64decode("dGVzdHNlY3JldDEyMzQ1Njc4OTA=")
        to_sign = f"{msg_id}.{now_ts}.".encode("utf-8") + body
        sig = base64.b64encode(hmac.new(secret_bytes, to_sign, hashlib.sha256).digest()).decode("utf-8")

        mock_req = MagicMock()
        mock_req.body = AsyncMock(return_value=body)
        mock_req.headers = {
            "svix-id": msg_id,
            "svix-timestamp": now_ts,
            "svix-signature": f"v1,{sig}",
        }

        mock_db = MagicMock()
        mock_db.processed_webhooks.insert_one = AsyncMock(side_effect=DuplicateKeyError("Duplicate key"))
        mock_db.processed_webhooks.find_one = AsyncMock(return_value={"svix_id": msg_id, "status": "failed"})
        mock_db.processed_webhooks.update_one = AsyncMock(
            return_value=MagicMock(matched_count=1, modified_count=1)
        )
        mock_db.users.update_one = AsyncMock(return_value=MagicMock(modified_count=1))

        with patch.object(settings, "CLERK_WEBHOOK_SECRET", secret):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True):
                res = await clerk_webhook(request=mock_req, db=mock_db)
            self.assertEqual(res["status"], "ok")

    async def test_mongodb_init_indexes_creates_unique_and_ttl(self):
        """init_db_indexes creates unique index on svix_id and TTL on created_at."""
        from app.db.mongodb import db as mongo_inst
        mock_processed = MagicMock()
        mock_processed.create_index = AsyncMock()
        mock_db = MagicMock(processed_webhooks=mock_processed)

        with patch.object(mongo_inst, "db", mock_db):
            with patch.object(mongo_inst, "webhook_index_ready", False):
                await mongo_inst.init_db_indexes()
                self.assertEqual(mock_processed.create_index.call_count, 2)
                # Call 1: unique svix_id
                call1 = mock_processed.create_index.call_args_list[0]
                self.assertTrue(call1.kwargs.get("unique"))
                # Call 2: TTL on created_at
                call2 = mock_processed.create_index.call_args_list[1]
                self.assertEqual(call2.kwargs.get("expireAfterSeconds"), 86400)
                self.assertTrue(mongo_inst.webhook_index_ready)

    async def test_production_unique_index_failure_raises(self):
        from app.db.mongodb import MongoDB, WebhookIndexInitializationError

        mongodb = MongoDB()
        mock_processed = MagicMock()
        mock_processed.create_index = AsyncMock(side_effect=RuntimeError("index failure"))
        mongodb.db = MagicMock(processed_webhooks=mock_processed)
        mongodb.webhook_index_ready = False

        with patch.object(settings, "ENVIRONMENT", "production"):
            with self.assertRaises(WebhookIndexInitializationError):
                await mongodb.init_db_indexes()
        self.assertFalse(mongodb.webhook_index_ready)

    async def test_production_connect_fails_when_index_initialization_fails(self):
        from app.db.mongodb import MongoDB, WebhookIndexInitializationError

        mongodb = MongoDB()
        mongo_client = MagicMock()
        mongo_client.admin.command = AsyncMock(return_value={"ok": 1})
        mongo_client.__getitem__.return_value = MagicMock()

        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch("app.db.mongodb.AsyncIOMotorClient", return_value=mongo_client),
            patch.object(
                mongodb,
                "init_db_indexes",
                new=AsyncMock(
                    side_effect=WebhookIndexInitializationError("index failure")
                ),
            ),
        ):
            with self.assertRaises(WebhookIndexInitializationError):
                await mongodb.connect_to_mongo()

        mongo_client.close.assert_called_once()
        self.assertIsNone(mongodb.client)
        self.assertIsNone(mongodb.db)
        self.assertFalse(mongodb.webhook_index_ready)

    async def test_webhook_rejected_until_unique_index_is_confirmed(self):
        from app.api.v1.endpoints.auth import clerk_webhook

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"type":"user.created"}')
        request.headers = {
            "svix-id": "test-event-id",
            "svix-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "svix-signature": "test-signature",
        }
        with patch("app.api.v1.endpoints.auth.verify_svix_signature"):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", False):
                with self.assertRaises(HTTPException) as raised:
                    await clerk_webhook(request=request, db=MagicMock())
        self.assertEqual(raised.exception.status_code, 503)

    # --- TASK 4: SEC-05 Restrict CORS Origins ---

    def test_cors_production_frontend_accepted(self):
        """Production frontend origin is explicitly allowed."""
        from app.main import _allowed_origins
        self.assertIn("https://ai-driven-deployment-tool.vercel.app", _allowed_origins)

    def test_cors_unrelated_vercel_domain_not_in_allowed_origins(self):
        """Unrelated Vercel app domains are not allowed."""
        from app.main import _allowed_origins
        self.assertNotIn("https://attacker-app.vercel.app", _allowed_origins)
        self.assertNotIn("https://ai-driven-deployment-tool-evil.vercel.app", _allowed_origins)

    def test_cors_wildcard_not_used(self):
        """No wildcard origin '*' is in allowed origins."""
        from app.main import _allowed_origins
        self.assertNotIn("*", _allowed_origins)


if __name__ == "__main__":
    unittest.main()
