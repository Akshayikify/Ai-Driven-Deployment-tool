import asyncio
import base64
import hashlib
import hmac
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import yaml
from fastapi import BackgroundTasks, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from jose import jwt
from pydantic import ValidationError
from pymongo.errors import DuplicateKeyError

from app.core.config import Settings, settings
from app.core.security import (
    clerk_key_manager,
    get_current_admin,
    get_current_user_id,
    is_trusted_admin,
)
from app.services.k3s_deployment_manager import K3sDeploymentManager
from app.services.k8s_generator import generate_ingress_yaml
from app.services.task_manager import task_manager


def _hs256_token(subject: str, **claims) -> str:
    payload = {"sub": subject, "exp": int(time.time()) + 600}
    payload.update(claims)
    return jwt.encode(payload, settings.JWT_SECRET_KEY, algorithm="HS256")


def _valid_production_values() -> dict:
    return {
        "ENVIRONMENT": "production",
        "MONGO_URI": "mongodb://mongo.example.invalid:27017",
        "JWT_SECRET_KEY": "test-signing-key-with-at-least-thirty-two-characters",
        "ADMIN_PASSWORD": "test-admin-password-with-length",
        "CLERK_SECRET_KEY": "test-only-clerk-api-key-value",
        "CLERK_ISSUER": "https://issuer.example.invalid",
        "CLERK_JWKS_URL": "https://issuer.example.invalid/.well-known/jwks.json",
        "CLERK_WEBHOOK_SECRET": "test-webhook-secret-" + ("x" * 32),
        "APPS_TLS_SECRET_NAME": "autodeploy-apps-tls",
        "DEBUG": False,
        "ALLOW_ANONYMOUS_DEV": False,
        "CORS_ORIGINS": [],
    }


def _valid_production_settings(**overrides) -> Settings:
    values = _valid_production_values()
    values.update(overrides)
    return Settings(_env_file=None, **values)


_WEBHOOK_TEST_SECRET = "whsec_" + base64.b64encode(
    b"phase-225-webhook-test-secret"
).decode("ascii")


def _signed_webhook_request(event_id: str, payload: dict):
    body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    timestamp = str(int(datetime.now(timezone.utc).timestamp()))
    secret_bytes = base64.b64decode(_WEBHOOK_TEST_SECRET.removeprefix("whsec_"))
    signed_content = f"{event_id}.{timestamp}.".encode("utf-8") + body
    signature = base64.b64encode(
        hmac.new(secret_bytes, signed_content, hashlib.sha256).digest()
    ).decode("ascii")

    request = MagicMock()
    request.body = AsyncMock(return_value=body)
    request.headers = {
        "svix-id": event_id,
        "svix-timestamp": timestamp,
        "svix-signature": f"v1,{signature}",
    }
    return request


class TestAnalysisTaskResponseRedaction(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _valid_security_report():
        return {
            "scanned_files": 3,
            "scan_duration_ms": 12,
            "findings": [
                {
                    "severity": "HIGH",
                    "rule_id": "TEST_RULE",
                    "description": "Test finding",
                    "file_path": "src/example.py",
                    "line_number": 4,
                    "redacted_snippet": "API_KEY=[REDACTED]",
                    "recommendation": "Rotate the exposed value.",
                }
            ],
            "severity_counts": {
                "CRITICAL": 0,
                "HIGH": 1,
                "MEDIUM": 0,
                "LOW": 0,
            },
            "is_clean": False,
            "blocked": False,
            "summary": "One test finding.",
        }

    @staticmethod
    def _valid_auto_fix():
        return {
            "diagnosis": "Update the test configuration.",
            "actions": [
                {
                    "action": "modify_file",
                    "path": "src/example.py",
                    "content": "print('safe')\n",
                }
            ],
        }

    async def test_status_redacts_oauth_and_nested_internal_fields(self):
        from app.api.v1.endpoints.analyze import get_task_status

        task_manager.tasks["redaction-status"] = {
            "id": "redaction-status",
            "status": "analyzing",
            "user_id": "user_alice",
            "app_id": "internal-application-identity",
            "repo_url": "https://github.com/example/repo",
            "language": "Python",
            "_github_token": "TOKEN_MUST_NOT_LEAK_TEST",
            "_workspace": "internal-workspace-path",
            "internal_metadata": {
                "_github_token": "TOKEN_MUST_NOT_LEAK_TEST",
                "authorization": "TOKEN_MUST_NOT_LEAK_TEST",
            },
            "steps": [
                {
                    "title": "Analyze",
                    "status": "complete",
                    "_private": "TOKEN_MUST_NOT_LEAK_TEST",
                    "internal_note": "TOKEN_MUST_NOT_LEAK_TEST",
                }
            ],
        }
        try:
            result = await get_task_status(
                "redaction-status",
                current_user="user_alice",
                is_admin=False,
            )
        finally:
            task_manager.tasks.pop("redaction-status", None)

        serialized = json.dumps(result)
        self.assertNotIn("TOKEN_MUST_NOT_LEAK_TEST", serialized)
        self.assertNotIn("internal-workspace-path", serialized)
        self.assertNotIn("internal-application-identity", serialized)
        self.assertEqual(result["status"], "analyzing")
        self.assertEqual(result["language"], "Python")
        self.assertEqual(result["steps"][0]["title"], "Analyze")
        self.assertNotIn("app_id", result)

    async def test_list_redacts_oauth_token_and_keeps_public_fields(self):
        from app.api.v1.endpoints.analyze import list_recent_tasks
        from app.db.mongodb import db

        task = {
            "id": "redaction-list",
            "status": "complete",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/repo",
            "deployment_url": "https://sample-app.example.invalid",
            "_github_token": "TOKEN_MUST_NOT_LEAK_TEST",
            "diagnostics": {
                "private_key": "TOKEN_MUST_NOT_LEAK_TEST",
                "details": ["public result", {"_internal": "TOKEN_MUST_NOT_LEAK_TEST"}],
            },
        }
        with (
            patch.object(db, "list_deployments", new=AsyncMock(return_value=[])),
            patch.object(task_manager, "list_tasks", return_value=[task]),
        ):
            result = await list_recent_tasks(current_user="user_alice")

        serialized = json.dumps(result)
        self.assertNotIn("TOKEN_MUST_NOT_LEAK_TEST", serialized)
        self.assertEqual(result[0]["status"], "complete")
        self.assertEqual(result[0]["deployment_url"], "https://sample-app.example.invalid")
        self.assertNotIn("diagnostics", result[0])
        self.assertNotIn("app_id", result[0])

    async def test_status_and_list_omit_user_id_without_weakening_owner_checks(self):
        from app.api.v1.endpoints.analyze import get_task_status, list_recent_tasks
        from app.db.mongodb import db

        task = {
            "id": "identity-redaction-task",
            "user_id": "user_alice",
            "status": "running",
        }
        task_manager.tasks[task["id"]] = task
        try:
            status_result = await get_task_status(
                task["id"],
                current_user="user_alice",
                is_admin=False,
            )
            with (
                patch.object(db, "list_deployments", new=AsyncMock(return_value=[])),
                patch.object(task_manager, "list_tasks", return_value=[task]),
            ):
                list_result = await list_recent_tasks(current_user="user_alice")
        finally:
            task_manager.tasks.pop(task["id"], None)

        self.assertNotIn("user_id", status_result)
        self.assertNotIn("user_id", list_result[0])
        self.assertEqual(task["user_id"], "user_alice")

    async def test_nested_task_structures_use_explicit_allowlists(self):
        from app.api.v1.endpoints.analyze import serialize_public_task

        report = self._valid_security_report()
        report["api_key"] = "API_KEY_MUST_NOT_LEAK_TEST"
        report["unrecognized"] = "UNKNOWN_FIELD_MUST_NOT_LEAK_TEST"
        report["unexpected_dictionary"] = {
            "_github_token": "TOKEN_MUST_NOT_LEAK_TEST"
        }
        report["severity_counts"]["unrecognized"] = "UNKNOWN_FIELD_MUST_NOT_LEAK_TEST"
        report["findings"][0]["api_key"] = "API_KEY_MUST_NOT_LEAK_TEST"
        report["findings"][0]["unrecognized"] = "UNKNOWN_FIELD_MUST_NOT_LEAK_TEST"
        report["findings"][0]["_github_token"] = "TOKEN_MUST_NOT_LEAK_TEST"

        auto_fix = self._valid_auto_fix()
        auto_fix["unrecognized"] = {"api_key": "API_KEY_MUST_NOT_LEAK_TEST"}
        auto_fix["actions"][0]["_github_token"] = "TOKEN_MUST_NOT_LEAK_TEST"
        auto_fix["actions"][0]["unrecognized"] = {
            "api_key": "API_KEY_MUST_NOT_LEAK_TEST"
        }

        task = {
            "id": "safe-task-id",
            "user_id": "user_alice",
            "status": "analyzing",
            "app_id": "internal-application-identity",
            "_github_token": "TOKEN_MUST_NOT_LEAK_TEST",
            "security_report": report,
            "auto_fix": auto_fix,
            "steps": [
                {
                    "id": "analyze",
                    "title": "Analyze",
                    "description": "Analysis step",
                    "status": "completed",
                    "unexpected": {"_github_token": "TOKEN_MUST_NOT_LEAK_TEST"},
                }
            ],
            "unexpected_structure": {
                "api_key": "API_KEY_MUST_NOT_LEAK_TEST",
                "nested": {"_github_token": "TOKEN_MUST_NOT_LEAK_TEST"},
            },
        }

        result = serialize_public_task(task)
        serialized = json.dumps(result)

        self.assertNotIn("TOKEN_MUST_NOT_LEAK_TEST", serialized)
        self.assertNotIn("API_KEY_MUST_NOT_LEAK_TEST", serialized)
        self.assertNotIn("UNKNOWN_FIELD_MUST_NOT_LEAK_TEST", serialized)
        self.assertNotIn("internal-application-identity", serialized)
        self.assertNotIn("app_id", result)
        self.assertNotIn("unexpected_structure", result)
        self.assertNotIn("unexpected", result["steps"][0])
        self.assertEqual(result["security_report"]["summary"], "One test finding.")
        self.assertEqual(result["security_report"]["findings"][0]["severity"], "HIGH")
        self.assertEqual(result["auto_fix"]["diagnosis"], "Update the test configuration.")
        self.assertEqual(result["auto_fix"]["actions"][0]["action"], "modify_file")
        self.assertNotIn("api_key", result["security_report"]["findings"][0])
        self.assertNotIn("unrecognized", result["security_report"]["severity_counts"])

    async def test_malformed_nested_structures_are_omitted_safely(self):
        from app.api.v1.endpoints.analyze import serialize_public_task

        task = {
            "id": "malformed-task",
            "user_id": "user_alice",
            "status": "analyzing",
            "security_report": {
                **self._valid_security_report(),
                "findings": [{"severity": ["unexpected"], "api_key": "sentinel"}],
            },
            "auto_fix": {
                "diagnosis": "Invalid action value.",
                "actions": [{"action": [], "path": "file.txt", "content": "safe"}],
            },
            "steps": [
                {"title": {"unexpected": "structure"}},
                "not-a-step",
            ],
        }

        result = serialize_public_task(task)

        self.assertNotIn("security_report", result)
        self.assertNotIn("auto_fix", result)
        self.assertEqual(result["steps"], [])

    async def test_auto_fix_response_redacts_detectable_secret_values(self):
        from app.api.v1.endpoints.analyze import serialize_public_task

        fake_api_key = "sk-" + ("A" * 48)
        fake_token = "ghp_" + ("B" * 40)
        fake_password = "test-only-password-value"
        fake_private_key = (
            "-----BEGIN PRIVATE KEY-----\n"
            "FAKE_PRIVATE_KEY_BODY_FOR_TESTS\n"
            "-----END PRIVATE KEY-----"
        )
        content = (
            f'api_key = "{fake_api_key}"\n'
            f'access_token = "{fake_token}"\n'
            f'password = "{fake_password}"\n'
            f'{fake_private_key}\n'
            'client = os.getenv("SERVICE_API_KEY")\n'
        )
        result = serialize_public_task({
            "id": "auto-fix-content-task",
            "user_id": "user_alice",
            "status": "complete",
            "auto_fix": {
                "diagnosis": f"Credential found: {fake_token}",
                "actions": [{
                    "action": "modify_file",
                    "path": "settings.py",
                    "content": content,
                }],
            },
        })

        serialized = json.dumps(result)
        for fake_secret in (
            fake_api_key,
            fake_token,
            fake_password,
            "FAKE_PRIVATE_KEY_BODY_FOR_TESTS",
            "-----BEGIN PRIVATE KEY-----",
        ):
            self.assertNotIn(fake_secret, serialized)
        self.assertIn('os.getenv("SERVICE_API_KEY")', result["auto_fix"]["actions"][0]["content"])
        self.assertIn("[REDACTED", result["auto_fix"]["actions"][0]["content"])

    async def test_status_and_list_share_nested_serialization_policy(self):
        from app.api.v1.endpoints.analyze import get_task_status, list_recent_tasks
        from app.db.mongodb import db

        task = {
            "id": "shared-policy-task",
            "user_id": "user_alice",
            "status": "awaiting_push_confirmation",
            "repo_url": "https://github.com/example/repo",
            "security_report": self._valid_security_report(),
            "auto_fix": self._valid_auto_fix(),
        }
        task["security_report"]["unrecognized"] = "UNKNOWN_FIELD_MUST_NOT_LEAK_TEST"
        task["auto_fix"]["actions"][0]["api_key"] = "API_KEY_MUST_NOT_LEAK_TEST"
        task_manager.tasks["shared-policy-task"] = task
        try:
            status_result = await get_task_status(
                "shared-policy-task",
                current_user="user_alice",
                is_admin=False,
            )
            with (
                patch.object(db, "list_deployments", new=AsyncMock(return_value=[])),
                patch.object(task_manager, "list_tasks", return_value=[task]),
            ):
                list_result = await list_recent_tasks(current_user="user_alice")
        finally:
            task_manager.tasks.pop("shared-policy-task", None)

        for result in (status_result, list_result[0]):
            serialized = json.dumps(result)
            self.assertNotIn("UNKNOWN_FIELD_MUST_NOT_LEAK_TEST", serialized)
            self.assertNotIn("API_KEY_MUST_NOT_LEAK_TEST", serialized)
            self.assertEqual(result["security_report"]["summary"], "One test finding.")
            self.assertEqual(result["auto_fix"]["actions"][0]["path"], "src/example.py")
            self.assertNotIn("app_id", result)

    async def test_status_owner_authorization_is_unchanged(self):
        from app.api.v1.endpoints.analyze import get_task_status

        task_manager.tasks["owner-check-task"] = {
            "id": "owner-check-task",
            "user_id": "user_bob",
            "status": "complete",
        }
        try:
            with self.assertRaises(HTTPException) as raised:
                await get_task_status(
                    "owner-check-task",
                    current_user="user_alice",
                    is_admin=False,
                )
            self.assertEqual(raised.exception.status_code, 403)

            admin_result = await get_task_status(
                "owner-check-task",
                current_user="user_admin",
                is_admin=True,
            )
            self.assertEqual(admin_result["id"], "owner-check-task")
        finally:
            task_manager.tasks.pop("owner-check-task", None)

    async def test_start_analysis_uses_server_identity_and_sanitizes_response_url(self):
        from app.api.v1.endpoints.analyze import AnalyzeRequest, start_analysis

        request = AnalyzeRequest(
            **{
                "repo_url": (
                    "https://oauth:TOKEN_MUST_NOT_LEAK_TEST@github.com/example/repo"
                    "?access_token=TOKEN_MUST_NOT_LEAK_TEST#private-fragment"
                ),
                "user_id": "forged-user",
                "app_id": "forged-application-id",
            }
        )
        background_tasks = BackgroundTasks()
        with patch.object(task_manager, "update_task") as update_task:
            result = await start_analysis(
                request=request,
                background_tasks=background_tasks,
                authenticated_user="user_alice",
            )

        stored_identity = update_task.call_args.kwargs
        generated_app_id = stored_identity["app_id"]
        self.assertTrue(generated_app_id)
        self.assertNotEqual(generated_app_id, "forged-application-id")
        self.assertEqual(stored_identity["user_id"], "user_alice")
        self.assertEqual(background_tasks.tasks[0].args[-1], generated_app_id)
        self.assertEqual(set(result), {"status", "task_id", "message"})
        self.assertEqual(result["status"], "queued")
        self.assertNotIn("app_id", result)
        self.assertIn("https://github.com/example/repo", result["message"])
        self.assertNotIn("TOKEN_MUST_NOT_LEAK_TEST", json.dumps(result))
        self.assertNotIn("private-fragment", json.dumps(result))


class TestAutoFixPersistenceProtection(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _auto_fix_task():
        return {
            "id": "persistence-autofix",
            "app_id": "server-generated-app-id",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/sample-app",
            "status": "failed",
            "current_message": "Build failed; see generated repair.",
            "auto_fix": {
                "diagnosis": (
                    'Build diagnosis: password="FAKE_PASSWORD_DO_NOT_USE_98765"'
                ),
                "actions": [{
                    "action": "modify_file",
                    "path": "src/config.py",
                    "content": (
                        'api_key = "FAKE_API_KEY_DO_NOT_USE_123456"\n'
                        'authorization = "Bearer FAKE_BEARER_TOKEN_DO_NOT_USE"\n'
                        "def load_config():\n"
                        '    return os.getenv("SERVICE_API_KEY")\n'
                        "-----BEGIN PRIVATE KEY-----\n"
                        "FAKE_PRIVATE_KEY_BODY_DO_NOT_USE\n"
                        "-----END PRIVATE KEY-----\n"
                    ),
                    "nested": {
                        "content": "FAKE_NESTED_SECRET_DO_NOT_USE",
                    },
                }],
                "unknown": "FAKE_UNKNOWN_SECRET_DO_NOT_USE",
            },
        }

    async def test_persistence_schema_redacts_values_and_preserves_safe_source(self):
        from app.services.task_persistence import serialize_task_for_persistence

        persisted = serialize_task_for_persistence(self._auto_fix_task())
        serialized = json.dumps(persisted, default=str)
        for secret in (
            "FAKE_API_KEY_DO_NOT_USE_123456",
            "FAKE_BEARER_TOKEN_DO_NOT_USE",
            "FAKE_PASSWORD_DO_NOT_USE_98765",
            "FAKE_PRIVATE_KEY_BODY_DO_NOT_USE",
            "FAKE_NESTED_SECRET_DO_NOT_USE",
            "FAKE_UNKNOWN_SECRET_DO_NOT_USE",
        ):
            self.assertNotIn(secret, serialized)
        content = persisted["auto_fix"]["actions"][0]["content"]
        self.assertIn("def load_config():", content)
        self.assertIn('os.getenv("SERVICE_API_KEY")', content)
        self.assertIn("[REDACTED", content)
        self.assertNotIn("nested", persisted["auto_fix"]["actions"][0])

    async def test_nested_diagnosis_object_is_not_persisted(self):
        from app.services.task_persistence import serialize_task_for_persistence

        task = self._auto_fix_task()
        task["auto_fix"]["diagnosis"] = {
            "detail": "FAKE_NESTED_DIAGNOSIS_SECRET_DO_NOT_USE"
        }
        persisted = serialize_task_for_persistence(task)
        self.assertNotIn("auto_fix", persisted)
        self.assertNotIn(
            "FAKE_NESTED_DIAGNOSIS_SECRET_DO_NOT_USE",
            json.dumps(persisted),
        )

    async def test_mongodb_receives_only_sanitized_task_and_reload_cannot_recover_secret(self):
        from app.api.v1.endpoints.analyze import serialize_public_task
        from app.db.mongodb import MongoDB
        from app.services.task_persistence import serialize_task_for_persistence

        mongo = MongoDB()
        mongo.db = MagicMock()
        mongo.db.deployments.find_one = AsyncMock(return_value=None)
        mongo.db.deployments.update_one = AsyncMock()
        self.assertTrue(
            await mongo.store_deployment_data(self._auto_fix_task())
        )
        persisted = mongo.db.deployments.update_one.await_args.args[1]["$set"]
        serialized = json.dumps(persisted, default=str)
        self.assertNotIn("FAKE_API_KEY_DO_NOT_USE_123456", serialized)
        self.assertNotIn("FAKE_BEARER_TOKEN_DO_NOT_USE", serialized)
        self.assertNotIn("FAKE_PASSWORD_DO_NOT_USE_98765", serialized)
        self.assertNotIn("FAKE_PRIVATE_KEY_BODY_DO_NOT_USE", serialized)

        mongo.db.deployments.find_one = AsyncMock(
            return_value={**persisted, "_id": "synthetic-object-id"}
        )
        reloaded = await mongo.get_deployment_by_id("persistence-autofix")
        self.assertNotIn("_id", reloaded)
        reserialized = serialize_task_for_persistence(reloaded)
        response = serialize_public_task(reserialized)
        response_text = json.dumps(response)
        for secret in (
            "FAKE_API_KEY_DO_NOT_USE_123456",
            "FAKE_BEARER_TOKEN_DO_NOT_USE",
            "FAKE_PASSWORD_DO_NOT_USE_98765",
            "FAKE_PRIVATE_KEY_BODY_DO_NOT_USE",
        ):
            self.assertNotIn(secret, response_text)

    async def test_task_status_update_schedules_only_sanitized_snapshot(self):
        from app.db.mongodb import db

        task_id = "task-update-autofix"
        task_manager.tasks[task_id] = {
            "id": task_id,
            "app_id": "server-generated-app-id",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/sample-app",
            "status": "failed",
            "steps": [],
        }
        task_manager.set_generated_auto_fix(task_id, self._auto_fix_task()["auto_fix"])
        try:
            with (
                patch.object(db, "store_deployment_data", new=AsyncMock()) as store,
                patch(
                    "asyncio.create_task",
                    side_effect=lambda coroutine: coroutine.close(),
                ),
            ):
                task_manager.update_task(
                    task_id,
                    "failed",
                    message="Synthetic test retry.",
                )
            snapshot = store.call_args.args[0]
            snapshot_text = json.dumps(snapshot)
            self.assertNotIn("FAKE_API_KEY_DO_NOT_USE_123456", snapshot_text)
            self.assertNotIn("FAKE_BEARER_TOKEN_DO_NOT_USE", snapshot_text)
            self.assertNotIn("FAKE_PASSWORD_DO_NOT_USE_98765", snapshot_text)
            self.assertNotIn("FAKE_PRIVATE_KEY_BODY_DO_NOT_USE", snapshot_text)
            self.assertIn("[REDACTED", snapshot_text)
        finally:
            task_manager.tasks.pop(task_id, None)

    async def test_reloaded_sanitized_suggestion_cannot_be_applied_as_raw_patch(self):
        from app.api.v1.endpoints.analyze import AutoFixRequest, trigger_auto_fix
        from app.db.mongodb import db

        task_manager.tasks.pop("persistence-autofix", None)
        persisted = {
            "id": "persistence-autofix",
            "app_id": "server-generated-app-id",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/sample-app",
            "status": "failed",
            "auto_fix": {
                "diagnosis": "Credential [REDACTED]",
                "actions": [{
                    "action": "modify_file",
                    "path": "src/config.py",
                    "content": "api_key = [REDACTED]\n",
                }],
            },
        }
        with (
            patch.object(db, "get_deployment_by_id", new=AsyncMock(return_value=persisted)),
            patch(
                "app.api.v1.endpoints.analyze.fetch_github_token",
                new=AsyncMock(return_value="FAKE_GITHUB_TOKEN_DO_NOT_USE"),
            ) as fetch_token,
            patch("app.services.github_actions.github_actions_service") as gha,
        ):
            gha.apply_auto_fix = AsyncMock(return_value=True)
            with self.assertRaises(HTTPException) as raised:
                await trigger_auto_fix(
                    AutoFixRequest(
                        repo_url="https://github.com/example/sample-app",
                        actions=[{
                            "action": "modify_file",
                            "path": "src/config.py",
                            "content": "caller supplied content",
                        }],
                        task_id="persistence-autofix",
                    ),
                    current_user="user_alice",
                    is_admin=False,
                )
        self.assertEqual(raised.exception.status_code, 409)
        fetch_token.assert_not_awaited()
        gha.apply_auto_fix.assert_not_awaited()
        task_manager.tasks.pop("persistence-autofix", None)

    async def test_manual_apply_uses_transient_raw_patch_once_then_clears_it(self):
        from app.api.v1.endpoints.analyze import AutoFixRequest, trigger_auto_fix

        task_id = "transient-raw-autofix"
        task_manager.tasks[task_id] = {
            "id": task_id,
            "app_id": "server-generated-app-id",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/sample-app",
            "status": "failed",
        }
        raw_content = 'api_key = "FAKE_API_KEY_DO_NOT_USE_123456"\n'
        task_manager.set_generated_auto_fix(
            task_id,
            {
                "diagnosis": "Synthetic credential-shaped test data.",
                "actions": [{
                    "action": "modify_file",
                    "path": "src/config.py",
                    "content": raw_content,
                }],
            },
        )
        try:
            with (
                patch(
                    "app.api.v1.endpoints.analyze.fetch_github_token",
                    new=AsyncMock(return_value="FAKE_GITHUB_TOKEN_DO_NOT_USE"),
                ),
                patch("app.services.github_actions.github_actions_service") as gha,
                patch(
                    "app.api.v1.endpoints.analyze.asyncio.create_task",
                    side_effect=lambda coroutine: coroutine.close(),
                ),
            ):
                gha.apply_auto_fix = AsyncMock(return_value=True)
                gha.monitor_workflow = AsyncMock()
                await trigger_auto_fix(
                    AutoFixRequest(
                        repo_url="https://github.com/example/sample-app",
                        actions=[{
                            "action": "modify_file",
                            "path": "src/config.py",
                            "content": "caller supplied replacement",
                        }],
                        task_id=task_id,
                    ),
                    current_user="user_alice",
                    is_admin=False,
                )
            applied_actions = gha.apply_auto_fix.await_args.args[3]
            self.assertEqual(applied_actions[0]["content"], raw_content)
            self.assertNotIn("auto_fix", task_manager.tasks[task_id])
            self.assertNotIn("_auto_fix_raw_available", task_manager.tasks[task_id])
        finally:
            task_manager.tasks.pop(task_id, None)

    async def test_invalid_persistence_snapshot_fails_without_raw_fallback(self):
        from app.db.mongodb import MongoDB

        mongo = MongoDB()
        mongo.db = MagicMock()
        mongo.db.deployments.update_one = AsyncMock()
        with patch(
            "app.services.task_persistence.serialize_task_for_persistence",
            side_effect=ValueError("synthetic serialization failure"),
        ):
            stored = await mongo.store_deployment_data(self._auto_fix_task())
        self.assertFalse(stored)
        mongo.db.deployments.update_one.assert_not_awaited()


class TestGithubCredentialIsolation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        from app.api.v1.endpoints import analyze

        self.analyze = analyze
        self.analyze._USER_GITHUB_TOKEN_CACHE.clear()

    async def asyncTearDown(self):
        self.analyze._USER_GITHUB_TOKEN_CACHE.clear()

    async def test_global_github_pat_is_not_used(self):
        with patch.dict(os.environ, {"GITHUB_PAT": "test-only-global-value"}):
            with patch.object(settings, "CLERK_SECRET_KEY", ""):
                token = await self.analyze.fetch_github_token("user-without-oauth")
        self.assertIsNone(token)
        self.assertEqual(self.analyze._USER_GITHUB_TOKEN_CACHE, {})

    async def test_one_users_oauth_token_is_not_returned_for_another_user(self):
        fetched_users = []
        test_tokens = {
            "user_alice": "alice-test-oauth-value",
            "user_bob": "bob-test-oauth-value",
        }

        class FakeResponse:
            status_code = 200

            def __init__(self, token):
                self.token = token

            def raise_for_status(self):
                return None

            def json(self):
                return [{"token": self.token}]

        class FakeClient:
            async def __aenter__(self):
                return self

            async def __aexit__(self, exc_type, exc_value, traceback):
                return None

            async def get(self, url, headers):
                user_id = url.split("/users/", 1)[1].split("/", 1)[0]
                fetched_users.append(user_id)
                return FakeResponse(test_tokens[user_id])

        with patch.object(settings, "CLERK_SECRET_KEY", "test-clerk-api-key"):
            with patch.object(self.analyze.httpx, "AsyncClient", return_value=FakeClient()):
                alice_token = await self.analyze.fetch_github_token("user_alice")
                bob_token = await self.analyze.fetch_github_token("user_bob")

        self.assertEqual(fetched_users, ["user_alice", "user_bob"])
        self.assertNotEqual(alice_token, bob_token)

    async def test_auto_fix_rejects_missing_user_github_credential(self):
        from app.api.v1.endpoints.analyze import AutoFixRequest, trigger_auto_fix

        request = AutoFixRequest(
            repo_url="https://github.com/example/repo",
            actions=["test-action"],
        )
        with patch(
            "app.api.v1.endpoints.analyze.fetch_github_token",
            new_callable=AsyncMock,
            return_value=None,
        ):
            with self.assertRaises(HTTPException) as raised:
                await trigger_auto_fix(request, current_user="user_alice", is_admin=False)
        self.assertEqual(raised.exception.status_code, 401)


class TestTrustedAdminAuthorization(unittest.IsolatedAsyncioTestCase):
    async def test_signed_role_claim_does_not_grant_admin(self):
        token = _hs256_token("regular-user", role="admin")
        with self.assertRaises(HTTPException) as raised:
            await get_current_admin(f"Bearer {token}")
        self.assertEqual(raised.exception.status_code, 403)

    async def test_only_server_admin_identity_is_trusted(self):
        token = _hs256_token(settings.ADMIN_USERNAME, role="user")
        self.assertEqual(await get_current_admin(f"Bearer {token}"), settings.ADMIN_USERNAME)
        self.assertTrue(await is_trusted_admin(f"Bearer {token}"))

    async def test_missing_and_invalid_admin_credentials_fail(self):
        with self.assertRaises(HTTPException) as missing:
            await get_current_admin(None)
        self.assertEqual(missing.exception.status_code, 401)

        with self.assertRaises(HTTPException) as invalid:
            await get_current_admin("Bearer not-a-valid-token")
        self.assertEqual(invalid.exception.status_code, 401)

    async def test_clerk_role_claim_cannot_grant_admin_but_user_auth_remains_valid(self):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa

        private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        private_pem = private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
        public_pem = private_key.public_key().public_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        token = jwt.encode(
            {"sub": "regular-clerk-user", "role": "admin", "exp": int(time.time()) + 600},
            private_pem,
            algorithm="RS256",
        )

        clerk_key_manager.set_custom_pem(public_pem.decode("utf-8"))
        try:
            with patch.object(settings, "ENVIRONMENT", "development"):
                with patch.object(settings, "CLERK_ISSUER", None):
                    self.assertEqual(
                        await get_current_user_id(f"Bearer {token}"),
                        "regular-clerk-user",
                    )
                    with self.assertRaises(HTTPException) as raised:
                        await get_current_admin(f"Bearer {token}")
            self.assertEqual(raised.exception.status_code, 403)
        finally:
            clerk_key_manager.clear_cache()


class TestOwnerlessTaskRejection(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        for task_id in (
            "ownerless-status",
            "ownerless-confirm",
            "ownerless-cancel",
            "ownerless-autofix",
        ):
            task_manager.tasks.pop(task_id, None)

    async def test_status_rejects_ownerless_task(self):
        from app.api.v1.endpoints.analyze import get_task_status

        task_manager.tasks["ownerless-status"] = {"status": "analyzing"}
        with self.assertRaises(HTTPException) as raised:
            await get_task_status(
                "ownerless-status", current_user="user_alice", is_admin=False
            )
        self.assertEqual(raised.exception.status_code, 403)

    async def test_confirm_rejects_ownerless_task(self):
        from app.api.v1.endpoints.analyze import confirm_push

        task_manager.tasks["ownerless-confirm"] = {
            "status": "awaiting_push_confirmation",
        }
        with self.assertRaises(HTTPException) as raised:
            await confirm_push(
                "ownerless-confirm",
                BackgroundTasks(),
                current_user="user_alice",
                is_admin=False,
            )
        self.assertEqual(raised.exception.status_code, 403)

    async def test_cancel_rejects_ownerless_task(self):
        from app.api.v1.endpoints.analyze import cancel_push

        task_manager.tasks["ownerless-cancel"] = {
            "status": "awaiting_push_confirmation",
        }
        with self.assertRaises(HTTPException) as raised:
            await cancel_push(
                "ownerless-cancel", current_user="user_alice", is_admin=False
            )
        self.assertEqual(raised.exception.status_code, 403)

    async def test_auto_fix_rejects_ownerless_task(self):
        from app.api.v1.endpoints.analyze import AutoFixRequest, trigger_auto_fix

        task_manager.tasks["ownerless-autofix"] = {"status": "failed"}
        request = AutoFixRequest(
            repo_url="https://github.com/example/repo",
            actions=["test-action"],
            task_id="ownerless-autofix",
        )
        with self.assertRaises(HTTPException) as raised:
            await trigger_auto_fix(
                request, current_user="user_alice", is_admin=False
            )
        self.assertEqual(raised.exception.status_code, 403)


class TestDeploymentIdentityAndOwnership(unittest.IsolatedAsyncioTestCase):
    async def test_production_missing_markers_returns_safe_configuration_error(self):
        from app.api.v1.endpoints.deploy import DeployRequest, trigger_deployment

        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "DEPLOYMENT_TARGET", "k3s"),
            patch("os.path.exists", return_value=False),
            patch.dict(os.environ, {}, clear=True),
            patch("app.api.v1.endpoints.deploy.task_manager.update_task") as update_task,
        ):
            with self.assertRaises(HTTPException) as raised:
                await trigger_deployment(
                    DeployRequest(
                        repo_url="https://github.com/example/sample-app",
                        ghcr_image="ghcr.io/example/sample-app:test",
                        target="k3s",
                    ),
                    authenticated_user="user_alice",
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(
            raised.exception.detail,
            "Deployment service is unavailable due to server configuration.",
        )
        update_task.assert_not_called()

    async def test_in_cluster_configuration_failure_returns_safe_error(self):
        from app.api.v1.endpoints.deploy import DeployRequest, trigger_deployment

        with (
            patch.object(settings, "ENVIRONMENT", "production"),
            patch.object(settings, "DEPLOYMENT_TARGET", "k3s"),
            patch("os.path.exists", return_value=True),
            patch.dict(os.environ, {}, clear=True),
            patch(
                "app.services.k3s_deployment_manager.config.load_incluster_config",
                side_effect=RuntimeError("test-only private configuration path"),
            ),
            patch("app.api.v1.endpoints.deploy.task_manager.update_task") as update_task,
        ):
            with self.assertRaises(HTTPException) as raised:
                await trigger_deployment(
                    DeployRequest(
                        repo_url="https://github.com/example/sample-app",
                        ghcr_image="ghcr.io/example/sample-app:test",
                        target="k3s",
                    ),
                    authenticated_user="user_alice",
                )

        self.assertEqual(raised.exception.status_code, 503)
        self.assertNotIn("private configuration path", raised.exception.detail)
        update_task.assert_not_called()

    async def test_confirmation_schedules_resume_with_persisted_identity(self):
        from app.api.v1.endpoints.analyze import confirm_push
        from app.services.repository import RepositoryService

        workspace_id = "a" * 32
        workspace_temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(workspace_temp_dir.cleanup)
        repository_service = RepositoryService(workspace_temp_dir.name)
        workspace = Path(workspace_temp_dir.name) / f"workspace-{workspace_id}"
        workspace.mkdir()
        (workspace / ".git").mkdir()
        repository_service._write_workspace_owner(
            str(workspace),
            "identity-confirm",
        )
        task_manager.tasks["identity-confirm"] = {
            "id": "identity-confirm",
            "status": "awaiting_push_confirmation",
            "user_id": "user_alice",
            "app_id": "server-generated-app-id",
            "repo_url": "https://github.com/example/sample-app",
            "workspace_id": workspace_id,
            "_workspace": str(workspace),
            "_confirmation_persisted": True,
        }
        try:
            with (
                patch(
                    "app.api.v1.endpoints.analyze.repo_service",
                    repository_service,
                ),
                patch(
                    "app.db.mongodb.db.claim_push_confirmation",
                    new=AsyncMock(return_value=True),
                ),
                patch(
                    "app.api.v1.endpoints.analyze.fetch_github_token",
                    new=AsyncMock(return_value="test-only-github-token"),
                ),
            ):
                background_tasks = BackgroundTasks()
                await confirm_push(
                    "identity-confirm",
                    background_tasks,
                    current_user="user_alice",
                    is_admin=False,
                )
            scheduled = background_tasks.tasks[0]
            self.assertEqual(
                scheduled.args[:3],
                (
                    "identity-confirm",
                    "server-generated-app-id",
                    "user_alice",
                ),
            )
            self.assertRegex(scheduled.args[3], r"^[0-9a-f]{32}$")
        finally:
            task_manager.tasks.pop("identity-confirm", None)

    async def test_auto_fix_monitor_receives_persisted_identity(self):
        from app.api.v1.endpoints.analyze import AutoFixRequest, trigger_auto_fix

        task_manager.tasks["identity-autofix"] = {
            "id": "identity-autofix",
            "status": "failed",
            "user_id": "user_alice",
            "app_id": "server-generated-app-id",
            "repo_url": "https://github.com/example/sample-app",
        }
        task_manager.set_generated_auto_fix(
            "identity-autofix",
            {
                "diagnosis": "Synthetic test diagnosis.",
                "actions": [{
                    "action": "modify_file",
                    "path": "src/sample.py",
                    "content": "print('safe')\n",
                }],
            },
        )
        try:
            with (
                patch(
                    "app.api.v1.endpoints.analyze.fetch_github_token",
                    new=AsyncMock(return_value="test-only-github-token"),
                ),
                patch("app.services.github_actions.github_actions_service") as gha,
                patch(
                    "app.api.v1.endpoints.analyze.asyncio.create_task",
                    side_effect=lambda coroutine: coroutine.close(),
                ),
            ):
                gha.apply_auto_fix = AsyncMock(return_value=True)
                gha.monitor_workflow = AsyncMock()
                await trigger_auto_fix(
                    AutoFixRequest(
                        repo_url="https://github.com/example/sample-app",
                        actions=["test-action"],
                        task_id="identity-autofix",
                    ),
                    current_user="user_alice",
                    is_admin=False,
                )
                gha.monitor_workflow.assert_called_once()
                self.assertEqual(
                    gha.monitor_workflow.call_args.kwargs["app_id"],
                    "server-generated-app-id",
                )
                self.assertEqual(
                    gha.monitor_workflow.call_args.kwargs["owner_id"],
                    "user_alice",
                )
        finally:
            task_manager.tasks.pop("identity-autofix", None)

    async def test_caller_supplied_application_id_is_ignored(self):
        from app.api.v1.endpoints.deploy import DeployRequest, trigger_deployment

        manager = MagicMock()
        manager.deploy = AsyncMock(
            return_value={
                "deployment_status": "success",
                "application_url": "https://sample-app.apps.example.invalid",
            }
        )
        request = DeployRequest(
            repo_url="https://github.com/example/sample-app",
            ghcr_image="ghcr.io/example/sample-app:test",
            user_id="forged-user",
            app_id="forged-application-id",
        )
        with (
            patch("app.api.v1.endpoints.deploy.get_deployment_manager", return_value=manager),
            patch("app.api.v1.endpoints.deploy.task_manager.update_task"),
        ):
            result = await trigger_deployment(request, authenticated_user="user_alice")

        self.assertNotEqual(result["app_id"], "forged-application-id")
        self.assertEqual(manager.deploy.await_args.kwargs["app_id"], result["app_id"])
        self.assertEqual(manager.deploy.await_args.kwargs["owner_id"], "user_alice")

    async def test_github_actions_propagates_task_application_identity_and_owner(self):
        from app.services.github_actions import GitHubActionsService

        task_id = "task-server-id"
        task = {"app_id": "a" * 32, "user_id": "user_alice"}
        run = {
            "id": 123,
            "name": "CI",
            "jobs_url": "https://api.github.test/jobs",
            "head_sha": "b" * 40,
            "status": "completed",
            "conclusion": "success",
        }
        manager = MagicMock()
        manager.deploy = AsyncMock()
        service = GitHubActionsService()

        with (
            patch("app.services.task_manager.task_manager.get_task", return_value=task),
            patch("app.services.task_manager.task_manager.update_task"),
            patch.object(service, "_get_latest_workflow_run", new=AsyncMock(return_value=run)),
            patch.object(service, "_get_job_steps", new=AsyncMock(return_value=[])),
            patch("app.services.deployment_factory.get_deployment_manager", return_value=manager),
            patch("app.services.github_actions.asyncio.sleep", new=AsyncMock()),
            patch(
                "app.services.github_actions.asyncio.create_task",
                side_effect=lambda coroutine: coroutine.close(),
            ),
        ):
            await service.monitor_workflow(
                "https://github.com/example/sample-app",
                "test-only-github-token",
                task_id=task_id,
            )

        self.assertEqual(manager.deploy.call_args.kwargs["app_id"], task["app_id"])
        self.assertEqual(manager.deploy.call_args.kwargs["owner_id"], task["user_id"])

    async def test_managed_deployment_rejects_missing_identity_before_resource_generation(self):
        manager = K3sDeploymentManager(
            apps_api=MagicMock(),
            core_api=MagicMock(),
            networking_api=MagicMock(),
        )
        with self.assertRaisesRegex(ValueError, "server-generated application ID"):
            await manager.deploy(
                task_id="task-managed-boundary",
                repo_name="sample-app",
                ghcr_image="ghcr.io/example/sample-app:test",
                app_id=None,
                owner_id="user_alice",
            )
        manager.apps_api.create_namespaced_deployment.assert_not_called()
        manager.core_api.create_namespaced_service.assert_not_called()
        manager.networking_api.create_namespaced_ingress.assert_not_called()

    async def test_user_cannot_delete_another_users_application(self):
        from app.api.v1.endpoints.deploy import delete_deployed_application

        db = MagicMock()
        db.deployments.find_one = AsyncMock(
            return_value={
                "repo_name": "sample-app",
                "repo_url": "https://github.com/example/sample-app",
                "app_id": "app-instance",
                "user_id": "user_bob",
            }
        )
        with patch("app.api.v1.endpoints.deploy.get_deployment_manager") as manager_factory:
            with self.assertRaises(HTTPException) as raised:
                await delete_deployed_application(
                    "sample-app",
                    app_id="app-instance",
                    user_id="user_alice",
                    is_admin=False,
                    db=db,
                )
        self.assertEqual(raised.exception.status_code, 403)
        manager_factory.assert_not_called()

    async def test_ownerless_application_cannot_be_deleted(self):
        from app.api.v1.endpoints.deploy import delete_deployed_application

        db = MagicMock()
        db.deployments.find_one = AsyncMock(
            return_value={
                "repo_name": "sample-app",
                "repo_url": "https://github.com/example/sample-app",
                "app_id": "app-instance",
            }
        )
        with patch("app.api.v1.endpoints.deploy.get_deployment_manager") as manager_factory:
            with self.assertRaises(HTTPException) as raised:
                await delete_deployed_application(
                    "sample-app",
                    app_id="app-instance",
                    user_id="user_alice",
                    is_admin=False,
                    db=db,
                )
        self.assertEqual(raised.exception.status_code, 409)
        manager_factory.assert_not_called()

    async def test_mongodb_preserves_application_owner(self):
        from app.db.mongodb import MongoDB

        mongo = MongoDB()
        mongo.db = MagicMock()
        mongo.db.deployments.find_one = AsyncMock(return_value=None)
        mongo.db.deployments.update_one = AsyncMock()

        stored = await mongo.store_deployment_data({
            "id": "task-instance",
            "app_id": "application-instance",
            "repo_url": "https://github.com/example/sample-app",
            "user_id": "user_alice",
            "status": "running",
        })

        self.assertTrue(stored)
        update = mongo.db.deployments.update_one.await_args.args[1]
        self.assertEqual(update["$set"]["app_id"], "application-instance")
        self.assertEqual(update["$set"]["user_id"], "user_alice")

    async def test_mongodb_refuses_to_overwrite_another_users_application(self):
        from app.db.mongodb import MongoDB

        mongo = MongoDB()
        mongo.db = MagicMock()
        mongo.db.deployments.find_one = AsyncMock(
            return_value={"_id": "existing", "user_id": "user_bob"}
        )
        mongo.db.deployments.update_one = AsyncMock()

        stored = await mongo.store_deployment_data({
            "id": "task-instance",
            "app_id": "application-instance",
            "repo_url": "https://github.com/example/sample-app",
            "user_id": "user_alice",
            "status": "running",
        })

        self.assertFalse(stored)
        mongo.db.deployments.update_one.assert_not_awaited()


class TestMinikubeOwnershipEnforcement(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _secret_metadata_output(labels, resource_version="secret-rv", uid="secret-uid"):
        label_keys = (
            "app.kubernetes.io/managed-by",
            "autodeploy.ai/owner",
            "autodeploy.ai/application-id",
        )
        return "|".join(
            [resource_version, uid, *(labels.get(key, "") for key in label_keys)]
        )

    @staticmethod
    def _secret_manifest(secret_name):
        return yaml.safe_dump({
            "apiVersion": "v1",
            "kind": "Secret",
            "metadata": {"name": secret_name},
            "type": "kubernetes.io/dockerconfigjson",
            "data": {".dockerconfigjson": "fake-encoded-test-data"},
        })

    async def test_ghcr_secret_is_created_when_absent(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_alice"
        app_id = "app-one"
        secret_name = minikube._ghcr_pull_secret_name(app_id)
        expected_labels = minikube.ownership_labels(owner_id, app_id)
        created_manifests = []
        temporary_paths = []

        async def fake_run_command(command, *args, **kwargs):
            for argument in command:
                if argument.startswith("--from-file=.dockerconfigjson="):
                    temporary_paths.append(argument.split("=", 2)[2])
            if command[1] == "get":
                return 1, "", "NotFound"
            if "--dry-run=client" in command:
                return 0, self._secret_manifest(secret_name), ""
            if command[1] == "create":
                temporary_paths.append(command[-1])
                with open(command[-1], encoding="utf-8") as manifest_file:
                    created_manifests.append(yaml.safe_load(manifest_file))
                return 0, "", ""
            self.fail("Unexpected kubectl operation.")

        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(side_effect=fake_run_command),
        ) as run_command:
            result = await minikube.ensure_ghcr_pull_secret(
                "fake-token-for-create-test",
                github_username="test-user",
                owner_id=owner_id,
                app_id=app_id,
            )

        self.assertEqual(result, secret_name)
        self.assertEqual(created_manifests[0]["metadata"]["labels"], expected_labels)
        self.assertEqual(
            created_manifests[0]["type"],
            "kubernetes.io/dockerconfigjson",
        )
        self.assertEqual(len(temporary_paths), 2)
        self.assertTrue(all(not os.path.exists(path) for path in temporary_paths))
        self.assertFalse(os.path.exists(os.path.dirname(temporary_paths[0])))
        self.assertRegex(
            os.path.basename(temporary_paths[0]),
            r"^credential-[a-z0-9_]+\.json$",
        )
        self.assertRegex(
            os.path.basename(os.path.dirname(temporary_paths[0])),
            r"autodeploy-ghcr-[a-z0-9_]+",
        )
        self.assertEqual(run_command.await_count, 3)
        for command_call in run_command.await_args_list:
            self.assertNotIn(
                "fake-token-for-create-test",
                " ".join(command_call.args[0]),
            )

    async def test_ghcr_secret_update_requires_matching_owner_and_app_labels(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_alice"
        app_id = "app-one"
        secret_name = minikube._ghcr_pull_secret_name(app_id)
        expected_labels = minikube.ownership_labels(owner_id, app_id)
        replaced_manifests = []

        async def fake_run_command(command, *args, **kwargs):
            if command[1] == "get":
                return 0, self._secret_metadata_output(expected_labels), ""
            if "--dry-run=client" in command:
                return 0, self._secret_manifest(secret_name), ""
            if command[1] == "replace":
                with open(command[-1], encoding="utf-8") as manifest_file:
                    replaced_manifests.append(yaml.safe_load(manifest_file))
                return 0, "", ""
            self.fail("Unexpected kubectl operation.")

        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(side_effect=fake_run_command),
        ) as run_command:
            result = await minikube.ensure_ghcr_pull_secret(
                "fake-token-for-update-test",
                github_username="test-user",
                owner_id=owner_id,
                app_id=app_id,
            )

        self.assertEqual(result, secret_name)
        self.assertEqual(
            replaced_manifests[0]["metadata"]["resourceVersion"],
            "secret-rv",
        )
        self.assertEqual(replaced_manifests[0]["metadata"]["labels"], expected_labels)
        self.assertIn("replace", run_command.await_args_list[-1].args[0])

    async def test_ghcr_secret_rejects_foreign_or_missing_ownership_labels(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_alice"
        app_id = "app-one"
        expected = minikube.ownership_labels(owner_id, app_id)
        for labels in (
            {
                **expected,
                "autodeploy.ai/owner": minikube.ownership_labels("user_bob", app_id)[
                    "autodeploy.ai/owner"
                ],
            },
            {"app.kubernetes.io/managed-by": "autodeploy"},
        ):
            with self.subTest(labels=labels):
                with patch(
                    "app.services.minikube_deployment_manager.run_command",
                    new=AsyncMock(
                        return_value=(0, self._secret_metadata_output(labels), "")
                    ),
                ) as run_command:
                    with self.assertRaisesRegex(ValueError, "ownership labels"):
                        await minikube.ensure_ghcr_pull_secret(
                            "fake-token-for-rejection-test",
                            github_username="test-user",
                            owner_id=owner_id,
                            app_id=app_id,
                        )
                run_command.assert_awaited_once()

    async def test_ghcr_secret_create_and_update_conflicts_fail_without_leaking_token(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_alice"
        app_id = "app-one"
        secret_name = minikube._ghcr_pull_secret_name(app_id)
        labels = minikube.ownership_labels(owner_id, app_id)
        fake_token = "fake-token-must-not-appear-in-errors-or-logs"
        scenarios = (
            (
                [(1, "", "NotFound"), (0, self._secret_manifest(secret_name), ""),
                 (1, "", f"AlreadyExists {fake_token}")],
                "concurrently created",
            ),
            (
                [(0, self._secret_metadata_output(labels), ""),
                 (0, self._secret_manifest(secret_name), ""),
                 (1, "", f"Conflict {fake_token}")],
                "changed during update",
            ),
        )

        for results, message in scenarios:
            with self.subTest(message=message):
                with (
                    patch(
                        "app.services.minikube_deployment_manager.run_command",
                        new=AsyncMock(side_effect=results),
                    ),
                    patch("app.services.minikube_deployment_manager.logger.info") as log_info,
                    patch("app.services.minikube_deployment_manager.logger.warning") as log_warning,
                    patch("app.services.minikube_deployment_manager.logger.error") as log_error,
                ):
                    with self.assertRaisesRegex(RuntimeError, message) as raised:
                        await minikube.ensure_ghcr_pull_secret(
                            fake_token,
                            github_username="test-user",
                            owner_id=owner_id,
                            app_id=app_id,
                        )
                self.assertNotIn(fake_token, str(raised.exception))
                log_output = repr(
                    (log_info.call_args_list, log_warning.call_args_list, log_error.call_args_list)
                )
                self.assertNotIn(fake_token, log_output)

    @unittest.skipUnless(os.name == "posix", "POSIX permission checks require a POSIX host.")
    def test_posix_temporary_directory_and_file_permissions_are_owner_only(self):
        from app.services.minikube_deployment_manager import _SecureTemporaryDirectory

        with _SecureTemporaryDirectory() as secure_directory:
            self.assertEqual(
                        os.stat(secure_directory.path).st_mode & 0o777,
                        0o700,
            )
            with secure_directory.create_file(".json") as credential_file:
                        credential_file.write("FAKE_GHCR_CREDENTIAL_DO_NOT_USE")
                        self.assertEqual(
                            os.stat(secure_directory.files[-1]).st_mode & 0o777,
                            0o600,
                        )

    @unittest.skipUnless(os.name == "nt", "Windows ACL checks require a Windows host.")
    def test_windows_temporary_directory_and_file_acl_are_restricted(self):
        from app.services.minikube_deployment_manager import (
            _SecureTemporaryDirectory,
            _verify_windows_acl,
        )

        with _SecureTemporaryDirectory() as secure_directory:
            self.assertTrue(_verify_windows_acl(secure_directory.path))
            with secure_directory.create_file(".json") as credential_file:
                        credential_file.write("FAKE_GHCR_CREDENTIAL_DO_NOT_USE")
                        self.assertTrue(_verify_windows_acl(secure_directory.files[-1]))

    @unittest.skipUnless(os.name == "nt", "Windows ACL checks require a Windows host.")
    async def test_windows_acl_verification_failure_prevents_writing_and_kubectl(self):
        from app.services import minikube_deployment_manager as minikube

        with (
            patch.object(minikube, "_verify_windows_acl", return_value=False),
            patch.object(
                        minikube._SecureTemporaryDirectory,
                        "create_file",
            ) as create_file,
            patch(
                        "app.services.minikube_deployment_manager.run_command",
                        new=AsyncMock(),
            ) as run_command,
        ):
            with self.assertRaisesRegex(RuntimeError, "verify private"):
                        await minikube.ensure_ghcr_pull_secret(
                            "FAKE_GHCR_TOKEN_DO_NOT_USE",
                            "test-user",
                            "user_alice",
                            "app-one",
                        )
        create_file.assert_not_called()
        run_command.assert_not_awaited()

    async def test_temporary_file_creation_failure_stops_before_kubectl(self):
        from app.services import minikube_deployment_manager as minikube

        with (
            patch.object(
                        minikube._SecureTemporaryDirectory,
                        "create_file",
                        side_effect=OSError("synthetic file creation failure"),
            ),
            patch(
                        "app.services.minikube_deployment_manager.run_command",
                        new=AsyncMock(),
            ) as run_command,
        ):
            with self.assertRaisesRegex(OSError, "file creation failure"):
                        await minikube.ensure_ghcr_pull_secret(
                            "FAKE_GHCR_TOKEN_DO_NOT_USE",
                            "test-user",
                            "user_alice",
                            "app-one",
                        )
        run_command.assert_not_awaited()

    async def test_credential_write_failure_cleans_up_without_exposing_token(self):
        from app.services import minikube_deployment_manager as minikube

        fake_token = "FAKE_GHCR_TOKEN_DO_NOT_USE"
        with (
            patch(
                        "app.services.minikube_deployment_manager.run_command",
                        new=AsyncMock(return_value=(1, "", "NotFound")),
            ) as run_command,
            patch("json.dump", side_effect=RuntimeError(fake_token)),
            patch("app.services.minikube_deployment_manager.logger.error") as log_error,
        ):
            with self.assertRaisesRegex(RuntimeError, "securely prepare") as raised:
                        await minikube.ensure_ghcr_pull_secret(
                            fake_token,
                            "test-user",
                            "user_alice",
                            "app-one",
                        )
        self.assertNotIn(fake_token, str(raised.exception))
        self.assertNotIn(fake_token, repr(log_error.call_args_list))
        run_command.assert_awaited_once()

    async def test_kubernetes_command_failure_cleans_temp_files_without_token_leak(self):
        from app.services import minikube_deployment_manager as minikube

        fake_token = "FAKE_GHCR_TOKEN_DO_NOT_USE"
        paths = []

        async def fail_preparation(command, **kwargs):
            for argument in command:
                        if argument.startswith("--from-file=.dockerconfigjson="):
                            paths.append(argument.split("=", 2)[2])
            if command[1] == "get":
                        return 1, "", "NotFound"
            return 1, "", f"synthetic kubectl failure {fake_token}"

        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(side_effect=fail_preparation),
        ):
            with self.assertRaisesRegex(RuntimeError, "prepare GHCR pull Secret") as raised:
                        await minikube.ensure_ghcr_pull_secret(
                            fake_token,
                            "test-user",
                            "user_alice",
                            "app-one",
                        )
        self.assertNotIn(fake_token, str(raised.exception))
        self.assertEqual(len(paths), 1)
        self.assertFalse(os.path.exists(paths[0]))
        self.assertFalse(os.path.exists(os.path.dirname(paths[0])))

    async def test_cleanup_failure_is_reported_and_does_not_log_credentials(self):
        from app.services import minikube_deployment_manager as minikube

        fake_token = "FAKE_GHCR_TOKEN_DO_NOT_USE"
        temporary_paths = []
        original_remove = os.remove
        original_rmdir = os.rmdir

        async def successful_commands(command, **kwargs):
            secret_name = minikube._ghcr_pull_secret_name("app-one")
            if command[1] == "get":
                return 1, "", "NotFound"
            for argument in command:
                if argument.startswith("--from-file=.dockerconfigjson="):
                    temporary_paths.append(argument.split("=", 2)[2])
            if "--dry-run=client" in command:
                return 0, self._secret_manifest(secret_name), ""
            if command[1] == "create":
                temporary_paths.append(command[-1])
                return 0, "", ""
            self.fail("Unexpected kubectl operation.")

        try:
            with (
                patch(
                    "app.services.minikube_deployment_manager.run_command",
                    new=AsyncMock(side_effect=successful_commands),
                ),
                patch(
                    "app.services.minikube_deployment_manager.os.remove",
                    side_effect=OSError("synthetic cleanup failure"),
                ),
                patch(
                    "app.services.minikube_deployment_manager.logger.critical"
                ) as log_critical,
            ):
                with self.assertRaisesRegex(RuntimeError, "manual cleanup") as raised:
                    await minikube.ensure_ghcr_pull_secret(
                        fake_token,
                        "test-user",
                        "user_alice",
                        "app-one",
                    )
        finally:
            for path in temporary_paths:
                try:
                    original_remove(path)
                except FileNotFoundError:
                    pass
            if temporary_paths:
                        try:
                            original_rmdir(os.path.dirname(temporary_paths[0]))
                        except FileNotFoundError:
                            pass
        self.assertNotIn(fake_token, str(raised.exception))
        self.assertNotIn(fake_token, repr(log_critical.call_args_list))

    def test_private_temp_paths_are_random_per_operation(self):
        from app.services.minikube_deployment_manager import _SecureTemporaryDirectory

        created = []
        for _ in range(2):
            with _SecureTemporaryDirectory() as secure_directory:
                with secure_directory.create_file(".json"):
                    created.append(secure_directory.files[-1])
        self.assertNotEqual(created[0], created[1])

    @unittest.skipUnless(os.name == "posix", "POSIX exclusive-create check requires a POSIX host.")
    def test_posix_temporary_file_creation_retries_exclusive_name_collision(self):
        from app.services import minikube_deployment_manager as minikube

        with minikube._SecureTemporaryDirectory() as secure_directory:
            with patch.object(
                minikube.tempfile,
                "_get_candidate_names",
                side_effect=[
                    iter(("collision",)),
                    iter(("collision", "unique")),
                ],
            ) as candidate_names:
                with secure_directory.create_file(".json") as first_file:
                    first_path = secure_directory.files[-1]
                    first_file.write("first")
                with secure_directory.create_file(".json") as second_file:
                    second_path = secure_directory.files[-1]
                    second_file.write("second")

            self.assertEqual(candidate_names.call_count, 2)
            self.assertNotEqual(first_path, second_path)
            self.assertTrue(first_path.endswith("credential-collision.json"))
            self.assertTrue(second_path.endswith("credential-unique.json"))
            with open(first_path, encoding="utf-8") as first_file:
                self.assertEqual(first_file.read(), "first")

    async def test_ghcr_secret_deletion_uses_ownership_and_preconditions(self):
        from app.services import minikube_deployment_manager as minikube

        labels = minikube.ownership_labels("user_alice", "app-one")
        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(
                side_effect=[
                    (0, self._secret_metadata_output(labels), ""),
                    (0, "", ""),
                ]
            ),
        ) as run_command:
            await minikube.delete_owned_ghcr_pull_secret("user_alice", "app-one")
        delete_command = run_command.await_args_list[1].args[0]
        self.assertIn(
            "--preconditions=uid=secret-uid,resourceVersion=secret-rv",
            delete_command,
        )

    async def test_manager_propagates_server_identity(self):
        from app.services import minikube_deployment_manager as minikube

        manager = minikube.MinikubeDeploymentManager()
        with patch(
            "app.services.minikube_deployment_manager.deploy_to_minikube",
            new=AsyncMock(return_value={"deployment_status": "success"}),
        ) as deploy:
            await manager.deploy(
                task_id="task-id",
                repo_name="sample-app",
                ghcr_image="ghcr.io/example/sample-app:test",
                app_id="server-generated-id",
                owner_id="user_alice",
            )

        self.assertEqual(deploy.await_args.kwargs["app_id"], "server-generated-id")
        self.assertEqual(deploy.await_args.kwargs["owner_id"], "user_alice")

    async def test_delete_uses_owner_verified_resource_ids(self):
        from app.services import minikube_deployment_manager as minikube

        manager = minikube.MinikubeDeploymentManager()
        resources = [
            {"metadata": {"uid": "deployment-uid", "resourceVersion": "deployment-rv"}},
            {"metadata": {"uid": "service-uid", "resourceVersion": "service-rv"}},
        ]
        with (
            patch(
                "app.services.minikube_deployment_manager._read_owned_kubectl_resource",
                new=AsyncMock(side_effect=resources),
            ) as read_resource,
            patch(
                "app.services.minikube_deployment_manager.run_command",
                new=AsyncMock(return_value=(0, "", "")),
            ) as run_command,
            patch(
                "app.services.minikube_deployment_manager.delete_owned_ghcr_pull_secret",
                new=AsyncMock(),
            ) as delete_secret,
        ):
            self.assertTrue(
                await manager.delete_application(
                    repo_name="sample-app",
                    app_id="server-generated-id",
                    owner_id="user_alice",
                )
            )

        self.assertEqual(read_resource.await_count, 2)
        self.assertEqual(run_command.await_count, 2)
        delete_secret.assert_awaited_once_with("user_alice", "server-generated-id")
        self.assertIn(
            "--preconditions=uid=deployment-uid,resourceVersion=deployment-rv",
            run_command.await_args_list[0].args[0],
        )
        self.assertIn(
            "--preconditions=uid=service-uid,resourceVersion=service-rv",
            run_command.await_args_list[1].args[0],
        )

    async def test_minikube_resource_reader_rejects_foreign_labels(self):
        from app.services import minikube_deployment_manager as minikube

        expected = {
            "app.kubernetes.io/managed-by": "autodeploy",
            "autodeploy.ai/owner": "owner-hash",
            "autodeploy.ai/application-id": "application-hash",
        }
        response = {
            "metadata": {
                "labels": {
                    **expected,
                    "autodeploy.ai/owner": "another-owner-hash",
                }
            }
        }
        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(return_value=(0, json.dumps(response), "")),
        ):
            with self.assertRaisesRegex(ValueError, "missing or mismatched ownership"):
                await minikube._read_owned_kubectl_resource(
                    "deployment", "sample-app", expected
                )

    async def test_minikube_resource_reader_fails_closed_on_auth_errors(self):
        from app.services import minikube_deployment_manager as minikube

        with patch(
            "app.services.minikube_deployment_manager.run_command",
            new=AsyncMock(return_value=(1, "", "Forbidden")),
        ):
            with self.assertRaisesRegex(RuntimeError, "Unable to verify"):
                await minikube._read_owned_kubectl_resource(
                    "deployment", "sample-app", {}
                )

    async def test_minikube_update_uses_resource_version_and_rejects_replacement(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_test"
        app_id = "app-instance"
        expected = minikube.ownership_labels(owner_id, app_id)
        existing = {
            "metadata": {
                "name": "sample-service",
                "labels": expected,
                "resourceVersion": "version-before-update",
            },
            "spec": {
                "clusterIP": "10.0.0.7",
                "clusterIPs": ["10.0.0.7"],
                "ipFamilies": ["IPv4"],
                "ipFamilyPolicy": "SingleStack",
            },
        }
        manifest = {
            "apiVersion": "v1",
            "kind": "Service",
            "metadata": {"name": "sample-service", "labels": expected},
            "spec": {"type": "ClusterIP", "ports": [{"port": 80}]},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = os.path.join(temp_dir, "service.yaml")
            with open(manifest_path, "w", encoding="utf-8") as manifest_file:
                yaml.safe_dump(manifest, manifest_file)

            with patch(
                "app.services.minikube_deployment_manager.run_command",
                new=AsyncMock(
                    side_effect=[
                        (0, json.dumps(existing), ""),
                        (1, "", "Conflict"),
                    ]
                ),
            ) as run_command:
                with self.assertRaisesRegex(RuntimeError, "changed after ownership verification"):
                    await minikube._apply_owned_manifest(
                        manifest_path,
                        "service",
                        owner_id,
                        app_id,
                    )

            self.assertEqual(run_command.await_count, 2)
            self.assertIn("replace", run_command.await_args_list[1].args[0])
            with open(manifest_path, "r", encoding="utf-8") as manifest_file:
                updated_manifest = yaml.safe_load(manifest_file)
            self.assertEqual(
                updated_manifest["metadata"]["resourceVersion"],
                "version-before-update",
            )
            for field in ("clusterIP", "clusterIPs", "ipFamilies", "ipFamilyPolicy"):
                self.assertEqual(updated_manifest["spec"][field], existing["spec"][field])

    async def test_minikube_create_uses_create_and_fails_on_name_race(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_test"
        app_id = "app-instance"
        expected = minikube.ownership_labels(owner_id, app_id)
        manifest = {
            "apiVersion": "apps/v1",
            "kind": "Deployment",
            "metadata": {"name": "sample-app", "labels": expected},
        }
        with tempfile.TemporaryDirectory() as temp_dir:
            manifest_path = os.path.join(temp_dir, "deployment.yaml")
            with open(manifest_path, "w", encoding="utf-8") as manifest_file:
                yaml.safe_dump(manifest, manifest_file)

            with patch(
                "app.services.minikube_deployment_manager.run_command",
                new=AsyncMock(
                    side_effect=[
                        (1, "", "Error from server (NotFound): not found"),
                        (1, "", "AlreadyExists"),
                    ]
                ),
            ) as run_command:
                with self.assertRaisesRegex(RuntimeError, "Unable to create or update"):
                    await minikube._apply_owned_manifest(
                        manifest_path,
                        "deployment",
                        owner_id,
                        app_id,
                    )

            self.assertEqual(run_command.await_count, 2)
            self.assertIn("create", run_command.await_args_list[1].args[0])

    async def test_minikube_manifest_rejects_missing_or_forged_identity_before_api_calls(self):
        from app.services import minikube_deployment_manager as minikube

        owner_id = "user_test"
        app_id = "app-instance"
        expected = minikube.ownership_labels(owner_id, app_id)
        forged = dict(expected)
        forged["autodeploy.ai/owner"] = minikube.ownership_labels(
            "user_other", app_id
        )["autodeploy.ai/owner"]
        for labels in ({}, forged):
            manifest = {
                "apiVersion": "apps/v1",
                "kind": "Deployment",
                "metadata": {"name": "sample-deployment", "labels": labels},
            }
            with self.subTest(labels=labels), tempfile.TemporaryDirectory() as temp_dir:
                manifest_path = os.path.join(temp_dir, "deployment.yaml")
                with open(manifest_path, "w", encoding="utf-8") as manifest_file:
                    yaml.safe_dump(manifest, manifest_file)
                with patch(
                    "app.services.minikube_deployment_manager.run_command",
                    new=AsyncMock(),
                ) as run_command:
                    with self.assertRaisesRegex(ValueError, "ownership labels"):
                        await minikube._apply_owned_manifest(
                            manifest_path,
                            "deployment",
                            owner_id,
                            app_id,
                        )
                run_command.assert_not_awaited()


class TestProductionConfiguration(unittest.TestCase):
    @staticmethod
    def _production_cors_client():
        config = _valid_production_settings(
            CORS_ORIGINS=[
                "https://ai-driven-deployment-tool.vercel.app",
                "https://app.autodeployai.me",
            ]
        )
        app = FastAPI()
        app.add_middleware(
            CORSMiddleware,
            allow_origins=config.CORS_ORIGINS,
            allow_credentials=True,
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["*"],
        )

        @app.get("/cors-probe")
        def cors_probe():
            return {"ok": True}

        return TestClient(app)

    def test_unknown_environment_is_rejected(self):
        with self.assertRaises(ValidationError):
            Settings(_env_file=None, ENVIRONMENT="prod")

    def test_development_keeps_local_mongodb_default(self):
        config = Settings(_env_file=None, ENVIRONMENT="development", MONGO_URI="")
        self.assertEqual(config.MONGO_URI, "mongodb://localhost:27017")

    def test_production_requires_explicit_mongodb_uri(self):
        with self.assertRaisesRegex(ValueError, "explicit valid MONGO_URI"):
            _valid_production_settings(MONGO_URI="")

    def test_production_rejects_malformed_mongodb_uri(self):
        with self.assertRaisesRegex(ValueError, "valid mongodb"):
            _valid_production_settings(MONGO_URI="not-a-mongodb-uri")

    def test_production_rejects_whitespace_in_mongodb_uri(self):
        with self.assertRaisesRegex(ValueError, "valid mongodb"):
            _valid_production_settings(MONGO_URI="mongodb://mongo.example.invalid /db")

    def test_production_rejects_loopback_mongodb_uri(self):
        with self.assertRaisesRegex(ValueError, "loopback host"):
            _valid_production_settings(MONGO_URI="mongodb://127.0.0.1:27017")

    def test_production_requires_clerk_issuer(self):
        with self.assertRaisesRegex(ValueError, "CLERK_ISSUER"):
            _valid_production_settings(CLERK_ISSUER=None)

    def test_production_requires_clerk_secret_for_github_oauth(self):
        with self.assertRaisesRegex(ValueError, "CLERK_SECRET_KEY"):
            _valid_production_settings(CLERK_SECRET_KEY="")

    def test_production_accepts_test_only_clerk_secret(self):
        config = _valid_production_settings(
            CLERK_SECRET_KEY="test-only-clerk-api-key-value"
        )
        self.assertEqual(config.CLERK_SECRET_KEY, "test-only-clerk-api-key-value")

    def test_production_requires_webhook_secret(self):
        with self.assertRaisesRegex(ValueError, "CLERK_WEBHOOK_SECRET"):
            _valid_production_settings(CLERK_WEBHOOK_SECRET=None)

    def test_production_requires_ingress_tls_secret(self):
        with self.assertRaisesRegex(ValueError, "APPS_TLS_SECRET_NAME"):
            _valid_production_settings(APPS_TLS_SECRET_NAME=None)

    def test_production_rejects_anonymous_development_mode(self):
        with self.assertRaisesRegex(ValueError, "ALLOW_ANONYMOUS_DEV"):
            _valid_production_settings(ALLOW_ANONYMOUS_DEV=True)

    def test_validation_errors_do_not_include_configuration_values(self):
        test_value = "test-only-signing-value-that-must-not-be-echoed"
        with self.assertRaises(ValidationError) as raised:
            Settings(
                _env_file=None,
                ENVIRONMENT="production",
                JWT_SECRET_KEY=test_value,
                ADMIN_PASSWORD="test-admin-password-with-length",
                MONGO_URI="mongodb://mongo.example.invalid:27017",
                CLERK_ISSUER=None,
            )
        self.assertNotIn(test_value, str(raised.exception))

    def test_production_rejects_malformed_tls_secret_name(self):
        with self.assertRaisesRegex(ValueError, "valid Kubernetes Secret name"):
            _valid_production_settings(APPS_TLS_SECRET_NAME="Invalid_Secret")

    def test_valid_production_configuration_is_accepted(self):
        config = _valid_production_settings()
        self.assertEqual(config.ENVIRONMENT, "production")

    def test_production_cors_keeps_frontend_and_explicit_https_origin(self):
        from app.core.config import PRODUCTION_FRONTEND_ORIGIN

        config = _valid_production_settings(
            CORS_ORIGINS=["https://extra.example.invalid"]
        )
        self.assertEqual(
            config.CORS_ORIGINS,
            [PRODUCTION_FRONTEND_ORIGIN, "https://extra.example.invalid"],
        )

    def test_production_cors_rejects_wildcards(self):
        with self.assertRaisesRegex(ValueError, "wildcard"):
            _valid_production_settings(
                CORS_ORIGINS=["https://*.example.invalid"]
            )

    def test_production_cors_rejects_http_origins(self):
        with self.assertRaisesRegex(ValueError, "valid exact origins"):
            _valid_production_settings(
                CORS_ORIGINS=["http://frontend.example.invalid"]
            )

    def test_production_cors_rejects_malformed_origins(self):
        for origin in (
            "https://bad_host.example.invalid",
            "https://frontend.example.invalid/path",
            "https://frontend.example.invalid:",
            "https://user:pass@frontend.example.invalid",
            "https://frontend.example.invalid?",
            "https://frontend.example.invalid#",
        ):
            with self.subTest(origin=origin):
                with self.assertRaisesRegex(ValueError, "malformed|valid exact"):
                    _valid_production_settings(CORS_ORIGINS=[origin])

    def test_development_cors_retains_localhost_origins(self):
        from app.core.config import DEVELOPMENT_CORS_ORIGINS

        config = Settings(
            _env_file=None,
            ENVIRONMENT="development",
            MONGO_URI="",
            CORS_ORIGINS=["http://localhost:5173"],
        )
        self.assertTrue(set(DEVELOPMENT_CORS_ORIGINS).issubset(config.CORS_ORIGINS))
        self.assertIn("http://localhost:5173", config.CORS_ORIGINS)

    def test_environment_cors_value_is_included_in_validated_effective_list(self):
        from app.core.config import PRODUCTION_FRONTEND_ORIGIN

        values = _valid_production_values()
        values.pop("CORS_ORIGINS")
        with patch.dict(
            os.environ,
            {"CORS_ORIGINS": "https://ci-frontend.example.invalid"},
        ):
            config = Settings(_env_file=None, **values)
        self.assertEqual(
            config.CORS_ORIGINS,
            [
                PRODUCTION_FRONTEND_ORIGIN,
                "https://ci-frontend.example.invalid",
            ],
        )

    def test_production_cors_preflight_accepts_both_frontend_origins(self):
        with self._production_cors_client() as client:
            for origin in (
                "https://app.autodeployai.me",
                "https://ai-driven-deployment-tool.vercel.app",
            ):
                with self.subTest(origin=origin):
                    response = client.options(
                        "/cors-probe",
                        headers={
                            "Origin": origin,
                            "Access-Control-Request-Method": "POST",
                        },
                    )

                    self.assertEqual(response.status_code, 200)
                    self.assertEqual(
                        response.headers["access-control-allow-origin"],
                        origin,
                    )
                    self.assertEqual(
                        response.headers["access-control-allow-credentials"],
                        "true",
                    )

    def test_production_cors_preflight_rejects_unrelated_origin(self):
        with self._production_cors_client() as client:
            response = client.options(
                "/cors-probe",
                headers={
                    "Origin": "https://unrelated.example.invalid",
                    "Access-Control-Request-Method": "POST",
                },
            )

        self.assertEqual(response.status_code, 400)
        self.assertNotIn("access-control-allow-origin", response.headers)


class TestK3sNamespaceIsolation(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.apps_api = MagicMock()
        self.core_api = MagicMock()
        self.networking_api = MagicMock()
        self.manager = K3sDeploymentManager(
            apps_api=self.apps_api,
            core_api=self.core_api,
            networking_api=self.networking_api,
        )

    def test_constructor_rejects_non_configured_namespace(self):
        with self.assertRaisesRegex(ValueError, "Namespace override rejected"):
            K3sDeploymentManager(
                namespace="another-application",
                apps_api=self.apps_api,
                core_api=self.core_api,
                networking_api=self.networking_api,
            )

    async def test_deploy_rejects_namespace_override_before_api_calls(self):
        with self.assertRaisesRegex(ValueError, "Namespace override rejected"):
            await self.manager.deploy(
                task_id="namespace-test",
                repo_name="sample-app",
                ghcr_image="ghcr.io/example/sample-app:test",
                namespace="another-application",
            )
        self.apps_api.create_namespaced_deployment.assert_not_called()
        self.core_api.create_namespaced_service.assert_not_called()

    async def test_delete_rejects_namespace_override_before_api_calls(self):
        with self.assertRaisesRegex(ValueError, "Namespace override rejected"):
            await self.manager.delete_application(
                repo_name="sample-app",
                app_id="instance",
                namespace="another-application",
            )
        self.networking_api.delete_namespaced_ingress.assert_not_called()
        self.core_api.delete_namespaced_service.assert_not_called()
        self.apps_api.delete_namespaced_deployment.assert_not_called()


class TestProductionTlsSecretValidation(unittest.IsolatedAsyncioTestCase):
    async def test_backend_references_tls_secret_without_reading_contents(self):
        manager = K3sDeploymentManager(
            apps_api=MagicMock(),
            core_api=MagicMock(),
            networking_api=MagicMock(),
        )
        manager.tls_secret_name = "autodeploy-apps-tls"
        with patch.object(settings, "ENVIRONMENT", "production"):
            manager._ensure_tls_configuration()
            manifest = yaml.safe_load(
                generate_ingress_yaml(
                    repo_name="sample-app",
                    service_name="sample-service",
                    base_domain="apps.example.invalid",
                    tls_secret_name=manager.tls_secret_name,
                    app_id="instance",
                    owner_id="user_test",
                )
            )
        self.assertEqual(
            manifest["spec"]["tls"][0]["secretName"],
            "autodeploy-apps-tls",
        )
        manager.core_api.read_namespaced_secret.assert_not_called()

    async def test_production_fails_closed_when_tls_secret_name_is_missing(self):
        manager = K3sDeploymentManager(
            apps_api=MagicMock(),
            core_api=MagicMock(),
            networking_api=MagicMock(),
        )
        manager.tls_secret_name = None
        with patch.object(settings, "ENVIRONMENT", "production"):
            with self.assertRaisesRegex(ValueError, "configured TLS Secret name"):
                manager._ensure_tls_configuration()
        manager.core_api.read_namespaced_secret.assert_not_called()


class TestWebhookDatabaseAvailability(unittest.IsolatedAsyncioTestCase):
    async def test_webhook_returns_retryable_error_without_database(self):
        from app.api.v1.endpoints.auth import clerk_webhook

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"type":"user.created"}')
        request.headers = {
            "svix-id": "test-event-id",
            "svix-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "svix-signature": "test-signature",
        }
        with patch("app.api.v1.endpoints.auth.verify_svix_signature") as verify:
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", False):
                with self.assertRaises(HTTPException) as raised:
                    await clerk_webhook(request=request, db=None)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "30")
        verify.assert_called_once()

    async def test_webhook_returns_retryable_error_when_database_claim_fails(self):
        from app.api.v1.endpoints.auth import clerk_webhook

        request = MagicMock()
        request.body = AsyncMock(return_value=b'{"type":"user.created"}')
        request.headers = {
            "svix-id": "test-event-id",
            "svix-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "svix-signature": "test-signature",
        }
        mock_db = MagicMock()
        mock_db.processed_webhooks.insert_one = AsyncMock(side_effect=RuntimeError("unavailable"))
        mock_db.processed_webhooks.find_one = AsyncMock(side_effect=RuntimeError("unavailable"))

        with patch("app.api.v1.endpoints.auth.verify_svix_signature"):
            with patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True):
                with self.assertRaises(HTTPException) as raised:
                    await clerk_webhook(request=request, db=mock_db)
        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(raised.exception.headers["Retry-After"], "30")

    async def test_webhook_is_disabled_until_unique_index_is_confirmed(self):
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


class TestWebhookClaimIntegrity(unittest.IsolatedAsyncioTestCase):
    async def _invoke(self, request, db):
        from app.api.v1.endpoints.auth import clerk_webhook

        with (
            patch.object(settings, "CLERK_WEBHOOK_SECRET", _WEBHOOK_TEST_SECRET),
            patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True),
        ):
            return await clerk_webhook(request=request, db=db)

    async def test_unknown_event_status_is_rejected_without_processing(self):
        request = _signed_webhook_request(
            "msg-unknown-state",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(side_effect=DuplicateKeyError("duplicate event"))
        processed.find_one = AsyncMock(
            return_value={"svix_id": "msg-unknown-state", "status": "queued"}
        )
        processed.update_one = AsyncMock()
        users = MagicMock()
        users.update_one = AsyncMock()
        db = MagicMock(processed_webhooks=processed, users=users)

        with self.assertRaises(HTTPException) as raised:
            await self._invoke(request, db)

        self.assertEqual(raised.exception.status_code, 503)
        processed.update_one.assert_not_called()
        users.update_one.assert_not_called()

    async def test_duplicate_completed_event_is_acknowledged_without_reprocessing(self):
        request = _signed_webhook_request(
            "msg-completed-duplicate",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(side_effect=DuplicateKeyError("duplicate event"))
        processed.find_one = AsyncMock(
            return_value={"svix_id": "msg-completed-duplicate", "status": "completed"}
        )
        processed.update_one = AsyncMock()
        users = MagicMock()
        users.update_one = AsyncMock()
        db = MagicMock(processed_webhooks=processed, users=users)

        response = await self._invoke(request, db)

        self.assertEqual(response["status"], "ok")
        self.assertIn("already processed", response["message"])
        users.update_one.assert_not_called()
        processed.update_one.assert_not_called()

    async def test_concurrent_deliveries_cannot_acquire_the_same_claim(self):
        from app.api.v1.endpoints.auth import clerk_webhook

        class AtomicWebhookCollection:
            def __init__(self):
                self.status = None

            async def insert_one(self, document):
                if self.status is not None:
                    raise DuplicateKeyError("duplicate event")
                self.status = document["status"]
                return MagicMock(acknowledged=True)

            async def find_one(self, query):
                return {"svix_id": query["svix_id"], "status": self.status}

            async def update_one(self, query, update):
                if self.status != query["status"]:
                    return MagicMock(matched_count=0, modified_count=0)
                self.status = update["$set"]["status"]
                return MagicMock(matched_count=1, modified_count=1)

        processing_started = asyncio.Event()
        allow_processing_to_finish = asyncio.Event()
        collection = AtomicWebhookCollection()
        users = MagicMock()

        async def hold_user_update(*args, **kwargs):
            processing_started.set()
            await allow_processing_to_finish.wait()
            return MagicMock(acknowledged=True)

        users.update_one = AsyncMock(side_effect=hold_user_update)
        db = MagicMock(processed_webhooks=collection, users=users)
        first_request = _signed_webhook_request(
            "msg-concurrent",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        second_request = _signed_webhook_request(
            "msg-concurrent",
            {"type": "user.created", "data": {"id": "user-test"}},
        )

        with (
            patch.object(settings, "CLERK_WEBHOOK_SECRET", _WEBHOOK_TEST_SECRET),
            patch("app.api.v1.endpoints.auth.mongodb_helper.webhook_index_ready", True),
        ):
            first_delivery = asyncio.create_task(
                clerk_webhook(request=first_request, db=db)
            )
            await processing_started.wait()
            with self.assertRaises(HTTPException) as raised:
                await clerk_webhook(request=second_request, db=db)
            self.assertEqual(raised.exception.status_code, 409)
            allow_processing_to_finish.set()
            result = await first_delivery

        self.assertEqual(result["status"], "ok")
        self.assertEqual(collection.status, "completed")
        users.update_one.assert_awaited_once()

    async def test_failed_claim_acquisition_returns_retryable_error(self):
        request = _signed_webhook_request(
            "msg-claim-failure",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(side_effect=RuntimeError("test database outage"))
        processed.find_one = AsyncMock()
        users = MagicMock()
        users.update_one = AsyncMock()
        db = MagicMock(processed_webhooks=processed, users=users)

        with self.assertRaises(HTTPException) as raised:
            await self._invoke(request, db)

        self.assertEqual(raised.exception.status_code, 503)
        processed.find_one.assert_not_called()
        users.update_one.assert_not_called()

    async def test_completion_matching_zero_records_is_not_acknowledged(self):
        request = _signed_webhook_request(
            "msg-completion-zero",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        processed.update_one = AsyncMock(
            side_effect=[
                MagicMock(matched_count=0, modified_count=0),
                MagicMock(matched_count=1, modified_count=1),
            ]
        )
        users = MagicMock()
        users.update_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        db = MagicMock(processed_webhooks=processed, users=users)

        with self.assertRaises(HTTPException) as raised:
            await self._invoke(request, db)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(processed.update_one.await_count, 2)
        self.assertEqual(
            processed.update_one.await_args_list[0].args[0]["status"],
            "processing",
        )
        self.assertEqual(
            processed.update_one.await_args_list[1].args[0]["status"],
            "processing",
        )

    async def test_completion_database_failure_is_not_acknowledged(self):
        request = _signed_webhook_request(
            "msg-completion-database-failure",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        processed.update_one = AsyncMock(
            side_effect=[
                RuntimeError("test database outage"),
                MagicMock(matched_count=1, modified_count=1),
            ]
        )
        users = MagicMock()
        users.update_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        db = MagicMock(processed_webhooks=processed, users=users)

        with self.assertRaises(HTTPException) as raised:
            await self._invoke(request, db)

        self.assertEqual(raised.exception.status_code, 503)
        self.assertEqual(processed.update_one.await_count, 2)
        self.assertEqual(
            processed.update_one.await_args_list[0].args[1]["$set"]["status"],
            "completed",
        )
        self.assertEqual(
            processed.update_one.await_args_list[1].args[1]["$set"]["status"],
            "failed",
        )

    async def test_failed_event_is_atomically_claimed_and_retried(self):
        request = _signed_webhook_request(
            "msg-failed-retry",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(side_effect=DuplicateKeyError("duplicate event"))
        processed.find_one = AsyncMock(
            return_value={"svix_id": "msg-failed-retry", "status": "failed"}
        )
        processed.update_one = AsyncMock(
            side_effect=[
                MagicMock(matched_count=1, modified_count=1),
                MagicMock(matched_count=1, modified_count=1),
            ]
        )
        users = MagicMock()
        users.update_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        db = MagicMock(processed_webhooks=processed, users=users)

        response = await self._invoke(request, db)

        self.assertEqual(response["status"], "ok")
        self.assertEqual(processed.update_one.await_count, 2)
        self.assertEqual(
            processed.update_one.await_args_list[0].args[0]["status"],
            "failed",
        )
        self.assertEqual(
            processed.update_one.await_args_list[1].args[0]["status"],
            "processing",
        )

    async def test_normal_event_processing_persists_completion_before_acknowledgement(self):
        request = _signed_webhook_request(
            "msg-normal-success",
            {"type": "user.created", "data": {"id": "user-test"}},
        )
        processed = MagicMock()
        processed.insert_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        processed.update_one = AsyncMock(
            return_value=MagicMock(matched_count=1, modified_count=1)
        )
        users = MagicMock()
        users.update_one = AsyncMock(return_value=MagicMock(acknowledged=True))
        db = MagicMock(processed_webhooks=processed, users=users)

        response = await self._invoke(request, db)

        self.assertEqual(response["status"], "ok")
        users.update_one.assert_awaited_once()
        processed.update_one.assert_awaited_once()
        self.assertEqual(
            processed.update_one.await_args.args[1]["$set"]["status"],
            "completed",
        )

class TestProductionIngressTls(unittest.TestCase):
    def test_production_ingress_without_tls_secret_is_rejected(self):
        with patch.object(settings, "ENVIRONMENT", "production"):
            with patch.object(settings, "APPS_TLS_SECRET_NAME", None):
                with self.assertRaisesRegex(ValueError, "pre-provisioned Kubernetes TLS Secret"):
                    generate_ingress_yaml(
                        repo_name="sample-app",
                        service_name="sample-service",
                        base_domain="apps.example.invalid",
                    )

    def test_production_ingress_uses_explicit_tls_secret_and_websecure(self):
        with patch.object(settings, "ENVIRONMENT", "production"):
            manifest = yaml.safe_load(
                generate_ingress_yaml(
                    repo_name="sample-app",
                    service_name="sample-service",
                    base_domain="apps.example.invalid",
                    tls_secret_name="autodeploy-apps-tls",
                )
            )
        host = manifest["spec"]["rules"][0]["host"]
        self.assertEqual(manifest["spec"]["tls"], [{
            "hosts": [host],
            "secretName": "autodeploy-apps-tls",
        }])
        self.assertEqual(
            manifest["metadata"]["annotations"]["traefik.ingress.kubernetes.io/router.entrypoints"],
            "websecure",
        )

    def test_tls_ingress_reports_https_application_url(self):
        manager = K3sDeploymentManager(
            apps_api=MagicMock(),
            core_api=MagicMock(),
            networking_api=MagicMock(),
        )
        manager.base_domain = "apps.example.invalid"
        with patch.object(settings, "ENVIRONMENT", "production"):
            manifest = yaml.safe_load(
                generate_ingress_yaml(
                    repo_name="sample-app",
                    service_name="sample-service",
                    base_domain=manager.base_domain,
                    tls_secret_name="autodeploy-apps-tls",
                )
            )
        self.assertEqual(
            manager._compute_app_url("sample-app", "instance", manifest),
            "https://sample-app.apps.example.invalid",
        )

    def test_invalid_tls_secret_name_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "valid Kubernetes TLS Secret"):
            generate_ingress_yaml(
                repo_name="sample-app",
                service_name="sample-service",
                base_domain="apps.example.invalid",
                tls_secret_name="Invalid_Secret",
            )


if __name__ == "__main__":
    unittest.main()
