import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import BackgroundTasks, HTTPException

from app.api.v1.endpoints import analyze
from app.db.mongodb import MongoDB, db
from app.services.repository import RepositoryService
from app.services.task_manager import task_manager


def _create_owned_workspace(
    service: RepositoryService,
    owner_id: str,
    workspace_id: str,
) -> str:
    workspace = Path(service.base_temp_dir) / f"workspace-{workspace_id}"
    workspace.mkdir()
    (workspace / ".git").mkdir()
    service._write_workspace_owner(str(workspace), owner_id)
    return str(workspace)


def _paused_task(task_id: str, workspace_id: str, workspace: str = "") -> dict:
    task = {
        "id": task_id,
        "app_id": "server-generated-app-id",
        "user_id": "user_alice",
        "repo_url": "https://github.com/example/private-repo",
        "status": "awaiting_push_confirmation",
        "workspace_id": workspace_id,
        "_confirmation_persisted": True,
        "_github_token": "must-not-persist",
        "_workspace": workspace,
        "steps": [
            {"id": "analyze", "status": "completed"},
            {"id": "security", "status": "failed"},
            {"id": "build", "status": "pending"},
        ],
    }
    return task


class TestPausedTaskPersistenceAndRecovery(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.task_ids = []
        self.temp_dirs = []
        self.confirmation_claim_patch = patch.object(
            db,
            "claim_push_confirmation",
            new=AsyncMock(return_value=True),
        )
        self.confirmation_release_patch = patch.object(
            db,
            "release_push_confirmation_claim",
            new=AsyncMock(return_value=True),
        )
        self.confirmation_begin_patch = patch.object(
            db,
            "begin_confirmed_push",
            new=AsyncMock(return_value=True),
        )
        self.cancellation_complete_patch = patch.object(
            db,
            "complete_push_cancellation",
            new=AsyncMock(return_value=True),
        )
        for active_patch in (
            self.confirmation_claim_patch,
            self.confirmation_release_patch,
            self.confirmation_begin_patch,
            self.cancellation_complete_patch,
        ):
            active_patch.start()

    async def asyncTearDown(self):
        for task_id in self.task_ids:
            task_manager.tasks.pop(task_id, None)

        for temp_dir in self.temp_dirs:
            temp_dir.cleanup()
        for active_patch in (
            self.confirmation_claim_patch,
            self.confirmation_release_patch,
            self.confirmation_begin_patch,
            self.cancellation_complete_patch,
        ):
            active_patch.stop()

    def _service(self) -> RepositoryService:
        temp_dir = tempfile.TemporaryDirectory()
        self.temp_dirs.append(temp_dir)
        return RepositoryService(temp_dir.name)

    def _register_task(self, task: dict) -> str:
        task_manager.tasks[task["id"]] = task
        self.task_ids.append(task["id"])
        return task["id"]

    async def test_awaiting_confirmation_transition_persists_only_safe_workspace_id(self):
        task_id = self._register_task({
            "id": "paused-persist-task",
            "app_id": "server-generated-app-id",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/private-repo",
            "status": "running",
            "steps": [
                {"id": "analyze", "status": "completed"},
                {"id": "security", "status": "active"},
                {"id": "build", "status": "pending"},
            ],
            "_github_token": "OAUTH_TOKEN_MUST_NOT_PERSIST",
            "_workspace": "C:\\private\\workspace",
        })
        workspace_id = "b" * 32

        with patch.object(
            db,
            "store_deployment_data",
            new=AsyncMock(return_value=True),
        ) as store:
            task_manager.update_task(
                task_id,
                "awaiting_push_confirmation",
                workspace_id=workspace_id,
            )
            task_manager.tasks[task_id]["_confirmation_persisted"] = False
            persisted = await task_manager.persist_task_now(task_id)

        self.assertTrue(persisted)
        snapshot = store.await_args.args[0]
        serialized = json.dumps(snapshot)
        self.assertEqual(snapshot["id"], task_id)
        self.assertEqual(snapshot["status"], "awaiting_push_confirmation")
        self.assertEqual(snapshot["workspace_id"], workspace_id)
        self.assertNotIn("OAUTH_TOKEN_MUST_NOT_PERSIST", serialized)
        self.assertNotIn("private\\workspace", serialized)
        self.assertNotIn("_workspace", snapshot)

    async def test_failed_paused_persistence_prevents_confirmation_claim(self):
        task_id = self._register_task(
            _paused_task("paused-store-failure", "c" * 32)
        )
        task_manager.tasks[task_id]["_confirmation_persisted"] = False

        with patch.object(
            db,
            "store_deployment_data",
            new=AsyncMock(return_value=False),
        ):
            self.assertFalse(await task_manager.persist_task_now(task_id))

        self.assertEqual(
            task_manager.claim_push_confirmation(task_id, "confirm"),
            "not_persisted",
        )

    async def test_paused_mongo_record_is_keyed_by_task_and_has_workspace_id(self):
        mongo = MongoDB()
        mongo.db = type("FakeDB", (), {})()
        mongo.db.deployments = type("FakeCollection", (), {})()
        mongo.db.deployments.find_one = AsyncMock(return_value=None)
        mongo.db.deployments.update_one = AsyncMock()
        task = _paused_task("paused-mongo-task", "d" * 32)
        task.pop("_workspace")

        self.assertTrue(await mongo.store_deployment_data(task))

        queries = [
            call.args[0]
            for call in mongo.db.deployments.find_one.await_args_list
        ]
        self.assertEqual(queries, [{"id": task["id"]}, {"task_id": task["id"]}])
        update_filter = mongo.db.deployments.update_one.await_args.args[0]
        update = mongo.db.deployments.update_one.await_args.args[1]["$set"]
        self.assertEqual(update_filter, {"_id": task["id"]})
        self.assertEqual(update["workspace_id"], "d" * 32)
        self.assertEqual(update["status"], "awaiting_push_confirmation")
        self.assertNotIn("_github_token", update)
        self.assertNotIn("push_confirmation_state", update)

    async def test_other_task_cannot_overwrite_paused_same_repository_record(self):
        mongo = MongoDB()
        mongo.db = type("FakeDB", (), {})()
        mongo.db.deployments = type("FakeCollection", (), {})()
        paused_record = {
                "_id": "paused-record",
                "id": "paused-task",
                "user_id": "user_alice",
                "status": "awaiting_push_confirmation",
            }
        mongo.db.deployments.find_one = AsyncMock(side_effect=[
            None,
            None,
            paused_record,
            paused_record,
        ])
        mongo.db.deployments.update_one = AsyncMock()

        self.assertTrue(await mongo.store_deployment_data({
            "id": "different-task",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/private-repo",
            "status": "running",
        }))

        self.assertEqual(
            mongo.db.deployments.update_one.await_args.args[0],
            {"_id": "different-task"},
        )
        self.assertTrue(
            mongo.db.deployments.update_one.await_args.kwargs["upsert"]
        )

    async def test_terminal_task_persistence_unsets_stale_workspace_id(self):
        mongo = MongoDB()
        mongo.db = type("FakeDB", (), {})()
        mongo.db.deployments = type("FakeCollection", (), {})()
        mongo.db.deployments.find_one = AsyncMock(return_value={
            "_id": "cancelled-record",
            "id": "cancelled-task",
            "user_id": "user_alice",
            "status": "security_warning",
            "workspace_id": "b" * 32,
        })
        mongo.db.deployments.update_one = AsyncMock()

        self.assertTrue(await mongo.store_deployment_data({
            "id": "cancelled-task",
            "user_id": "user_alice",
            "repo_url": "https://github.com/example/private-repo",
            "status": "security_warning",
            "push_confirmation_state": "cancelled",
        }))

        update = mongo.db.deployments.update_one.await_args.args[1]
        self.assertNotIn("workspace_id", update["$set"])
        self.assertEqual(update["$unset"]["workspace_id"], "")

    async def test_restart_recovery_uses_exact_workspace_and_waits_for_confirmation(self):
        service = self._service()
        task_id = "paused-restart-task"
        self.task_ids.append(task_id)
        workspace_id = "e" * 32
        workspace = _create_owned_workspace(service, task_id, workspace_id)
        mongo_task = _paused_task(task_id, workspace_id)
        mongo_task.pop("_github_token")
        mongo_task.pop("_workspace")

        with (
            patch.object(db, "get_deployment_by_id", new=AsyncMock(return_value=mongo_task)),
            patch.object(analyze, "repo_service", service),
            patch.object(analyze, "fetch_github_token", new=AsyncMock(return_value=None)),
        ):
            task_manager.tasks.pop(task_id, None)
            background_tasks = BackgroundTasks()
            response = await analyze.confirm_push(
                task_id,
                background_tasks,
                current_user="user_alice",
                is_admin=False,
            )

        self.assertEqual(response["status"], "resuming")
        self.assertEqual(len(background_tasks.tasks), 1)
        self.assertEqual(task_manager.tasks[task_id]["_workspace"], workspace)
        self.assertEqual(task_manager.tasks[task_id]["workspace_id"], workspace_id)
        self.assertEqual(
            background_tasks.tasks[0].args,
            (
                task_id,
                "server-generated-app-id",
                "user_alice",
                task_manager.tasks[task_id]["_push_confirmation_claim_id"],
            ),
        )
        self.assertTrue(Path(workspace).is_dir())
        self.assertEqual(task_manager.tasks[task_id]["_push_confirmation_action"], "confirm")

    async def test_missing_workspace_fails_closed_without_scheduling_push(self):
        task_id = self._register_task(_paused_task("paused-missing-workspace", "f" * 32))
        service = self._service()
        background_tasks = BackgroundTasks()

        with patch.object(analyze, "repo_service", service):
            with self.assertRaises(HTTPException) as raised:
                await analyze.confirm_push(
                    task_id,
                    background_tasks,
                    current_user="user_alice",
                    is_admin=False,
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(background_tasks.tasks, [])
        self.assertNotIn("_push_confirmation_action", task_manager.tasks[task_id])

    async def test_cancel_with_missing_workspace_fails_closed(self):
        task_id = self._register_task(
            _paused_task("paused-cancel-missing-workspace", "a" * 32)
        )
        service = self._service()

        with patch.object(analyze, "repo_service", service):
            with self.assertRaises(HTTPException) as raised:
                await analyze.cancel_push(
                    task_id,
                    current_user="user_alice",
                    is_admin=False,
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(
            task_manager.tasks[task_id]["status"],
            "awaiting_push_confirmation",
        )
        self.assertNotIn("_push_confirmation_action", task_manager.tasks[task_id])

    async def test_ambiguous_legacy_workspace_recovery_fails_closed(self):
        task_id = self._register_task(_paused_task("paused-ambiguous-workspace", ""))
        task_manager.tasks[task_id].pop("workspace_id")
        service = self._service()
        _create_owned_workspace(service, task_id, "1" * 32)
        _create_owned_workspace(service, task_id, "2" * 32)
        background_tasks = BackgroundTasks()

        with patch.object(analyze, "repo_service", service):
            with self.assertRaises(HTTPException) as raised:
                await analyze.confirm_push(
                    task_id,
                    background_tasks,
                    current_user="user_alice",
                    is_admin=False,
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(background_tasks.tasks, [])

    async def test_workspace_owned_by_another_task_cannot_be_recovered(self):
        task_id = self._register_task(_paused_task("paused-wrong-owner", "3" * 32))
        service = self._service()
        _create_owned_workspace(service, "different-task-owner", "3" * 32)
        background_tasks = BackgroundTasks()

        with patch.object(analyze, "repo_service", service):
            with self.assertRaises(HTTPException) as raised:
                await analyze.confirm_push(
                    task_id,
                    background_tasks,
                    current_user="user_alice",
                    is_admin=False,
                )

        self.assertEqual(raised.exception.status_code, 409)
        self.assertEqual(background_tasks.tasks, [])

    async def test_cancel_cleans_only_owned_workspace_and_persists_terminal_state(self):
        service = self._service()
        task_id = "paused-cancel-task"
        workspace_id = "4" * 32
        workspace = _create_owned_workspace(service, task_id, workspace_id)
        other_workspace = _create_owned_workspace(
            service,
            "other-cancel-task",
            "5" * 32,
        )
        self._register_task(_paused_task(task_id, workspace_id, workspace))

        with (
            patch.object(analyze, "repo_service", service),
            patch.object(
                db,
                "store_deployment_data",
                new=AsyncMock(return_value=True),
            ) as store,
        ):
            response = await analyze.cancel_push(
                task_id,
                current_user="user_alice",
                is_admin=False,
            )
            repeated = await analyze.cancel_push(
                task_id,
                current_user="user_alice",
                is_admin=False,
            )

        self.assertEqual(response["status"], "cancelled")
        self.assertEqual(repeated["status"], "cancelled")
        self.assertFalse(Path(workspace).exists())
        self.assertTrue(Path(other_workspace).is_dir())
        self.assertEqual(store.await_count, 1)
        persisted = store.await_args.args[0]
        self.assertEqual(persisted["status"], "security_warning")
        self.assertEqual(persisted["push_confirmation_state"], "cancelled")
        self.assertNotIn("workspace_id", persisted)
        self.assertNotIn("_github_token", persisted)

    async def test_cancel_retries_failed_terminal_persistence_idempotently(self):
        service = self._service()
        task_id = "paused-cancel-persist-retry"
        workspace_id = "8" * 32
        workspace = _create_owned_workspace(service, task_id, workspace_id)
        task = _paused_task(task_id, workspace_id, workspace)
        self._register_task(task)
        task_manager.tasks[task_id].pop("_github_token")

        with (
            patch.object(analyze, "repo_service", service),
            patch.object(
                db,
                "store_deployment_data",
                new=AsyncMock(side_effect=[False, True]),
            ) as store,
        ):
            with self.assertRaises(HTTPException) as raised:
                await analyze.cancel_push(
                    task_id,
                    current_user="user_alice",
                    is_admin=False,
                )
            self.assertEqual(raised.exception.status_code, 503)
            retry = await analyze.cancel_push(
                task_id,
                current_user="user_alice",
                is_admin=False,
            )

        self.assertEqual(retry["status"], "cancelled")
        self.assertEqual(store.await_count, 2)
        self.assertFalse(Path(workspace).exists())

    async def test_mongodb_claim_is_atomic_and_mutually_exclusive(self):
        mongo = MongoDB()
        mongo.db = type("FakeDB", (), {})()
        collection = type("FakeCollection", (), {})()
        record = {
            "id": "atomic-confirm-task",
            "app_id": "atomic-app",
            "user_id": "user_alice",
            "status": "awaiting_push_confirmation",
        }
        claim_lock = asyncio.Lock()

        async def atomic_update(query, update):
            async with claim_lock:
                available = (
                    all(record.get(key) == value for key, value in query.items()
                        if key != "$or")
                    and (
                        "confirmation_claim_id" not in record
                        or record.get("confirmation_claim_expires_at")
                        <= query["$or"][1]["confirmation_claim_expires_at"]["$lte"]
                    )
                )
                if not available:
                    return SimpleNamespace(modified_count=0)
                record.update(update["$set"])
                return SimpleNamespace(modified_count=1)

        collection.update_one = atomic_update
        collection.count_documents = AsyncMock(return_value=1)
        mongo.db.deployments = collection

        claims = await asyncio.gather(
            mongo.claim_push_confirmation(
                "atomic-confirm-task",
                "atomic-app",
                "user_alice",
                "confirm",
                "claim-one",
            ),
            mongo.claim_push_confirmation(
                "atomic-confirm-task",
                "atomic-app",
                "user_alice",
                "cancel",
                "claim-two",
            ),
        )

        self.assertEqual(sum(claims), 1)
        self.assertIn(record["confirmation_claim_id"], {"claim-one", "claim-two"})

    async def test_begin_push_and_cancel_are_atomic_task_state_transitions(self):
        mongo = MongoDB()
        mongo.db = type("FakeDB", (), {})()
        mongo.db.deployments = type("FakeCollection", (), {})()
        mongo.db.deployments.update_one = AsyncMock(
            return_value=SimpleNamespace(modified_count=1)
        )
        mongo.db.deployments.count_documents = AsyncMock(return_value=1)

        self.assertTrue(
            await mongo.begin_confirmed_push(
                "atomic-task",
                "atomic-app",
                "user_alice",
                "confirm-claim",
            )
        )
        begin_filter, begin_update = (
            mongo.db.deployments.update_one.await_args.args
        )
        self.assertEqual(begin_filter["status"], "awaiting_push_confirmation")
        self.assertEqual(begin_filter["confirmation_claim_id"], "confirm-claim")
        self.assertEqual(begin_filter["confirmation_claim_action"], "confirm")
        self.assertEqual(begin_update["$set"]["status"], "pushing")
        self.assertIn("confirmation_claim_id", begin_update["$unset"])

        mongo.db.deployments.update_one.reset_mock()
        self.assertTrue(
            await mongo.complete_push_cancellation(
                "atomic-task",
                "atomic-app",
                "user_alice",
                "cancel-claim",
            )
        )
        cancel_filter, cancel_update = (
            mongo.db.deployments.update_one.await_args.args
        )
        self.assertEqual(cancel_filter["status"], "awaiting_push_confirmation")
        self.assertEqual(cancel_filter["confirmation_claim_id"], "cancel-claim")
        self.assertEqual(cancel_filter["confirmation_claim_action"], "cancel")
        self.assertEqual(cancel_update["$set"]["status"], "security_warning")
        self.assertEqual(
            cancel_update["$set"]["push_confirmation_state"],
            "cancelled",
        )
        self.assertIn("confirmation_claim_id", cancel_update["$unset"])

    async def test_resume_worker_requires_and_consumes_atomic_claim_before_push(self):
        service = self._service()
        task_id = self._register_task(
            _paused_task("atomic-worker-task", "9" * 32)
        )
        workspace = _create_owned_workspace(service, task_id, "9" * 32)
        claim_id = "a" * 32
        task = task_manager.tasks[task_id]
        task["_workspace"] = workspace
        task["_github_token"] = "test-oauth-token"
        task["_push_confirmation_claim_id"] = claim_id
        self.assertEqual(
            task_manager.claim_push_confirmation(task_id, "confirm"),
            "claimed",
        )

        with (
            patch.object(analyze, "repo_service", service),
            patch.object(
                service,
                "push_changes",
                return_value="commit-sha",
            ) as push,
            patch.object(
                db,
                "begin_confirmed_push",
                new=AsyncMock(return_value=True),
            ) as begin,
            patch(
                "app.services.github_actions.github_actions_service.monitor_workflow",
                new=AsyncMock(return_value=None),
            ),
            patch(
                "asyncio.create_task",
                side_effect=lambda coroutine: coroutine.close(),
            ),
        ):
            await analyze._resume_push(
                task_id,
                "server-generated-app-id",
                "user_alice",
                claim_id,
            )

        begin.assert_awaited_once_with(
            task_id,
            "server-generated-app-id",
            "user_alice",
            claim_id,
        )
        push.assert_called_once_with(
            workspace,
            token="test-oauth-token",
            owner_id=task_id,
        )
        self.assertFalse(Path(workspace).exists())
        self.assertNotIn("_github_token", task)

    async def test_confirm_retry_does_not_schedule_a_second_resume(self):
        service = self._service()
        task_id = self._register_task(_paused_task("paused-confirm-once", "6" * 32))
        workspace = _create_owned_workspace(service, task_id, "6" * 32)
        task_manager.tasks[task_id]["_workspace"] = workspace
        background_tasks = BackgroundTasks()

        with (
            patch.object(analyze, "repo_service", service),
            patch.object(analyze, "fetch_github_token", new=AsyncMock(return_value=None)),
        ):
            first = await analyze.confirm_push(
                task_id,
                background_tasks,
                current_user="user_alice",
                is_admin=False,
            )
            second = await analyze.confirm_push(
                task_id,
                background_tasks,
                current_user="user_alice",
                is_admin=False,
            )

        self.assertEqual(first["status"], "resuming")
        self.assertEqual(second["status"], "resuming")
        self.assertEqual(len(background_tasks.tasks), 1)

    async def test_resume_worker_never_pushes_without_explicit_claim(self):
        task_id = self._register_task(
            _paused_task("paused-no-auto-push", "7" * 32)
        )
        service = self._service()
        workspace = _create_owned_workspace(service, task_id, "7" * 32)
        task_manager.tasks[task_id]["_workspace"] = workspace

        with (
            patch.object(analyze, "repo_service", service),
            patch.object(
                service,
                "push_changes",
                side_effect=AssertionError("automatic Git push attempted"),
            ) as push,
        ):
            await analyze._resume_push(
                task_id,
                "server-generated-app-id",
                "user_alice",
            )

        push.assert_not_called()
        self.assertTrue(Path(workspace).is_dir())
        self.assertEqual(
            task_manager.tasks[task_id]["status"],
            "awaiting_push_confirmation",
        )
