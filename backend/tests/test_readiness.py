import asyncio
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from httpx import ASGITransport, AsyncClient

from app.db.mongodb import MongoDB
from app.main import app, db, lifespan


class TestMongoDBReadiness(unittest.IsolatedAsyncioTestCase):
    async def test_normal_lifespan_shutdown_closes_mongodb(self):
        with (
            patch("app.main.db.connect_to_mongo", new=AsyncMock()) as connect,
            patch("app.main.db.close_mongo_connection", new=AsyncMock()) as close,
        ):
            async with lifespan(app):
                pass

        connect.assert_awaited_once()
        close.assert_awaited_once()

    async def test_exceptional_lifespan_exit_still_closes_mongodb(self):
        with (
            patch("app.main.db.connect_to_mongo", new=AsyncMock()),
            patch("app.main.db.close_mongo_connection", new=AsyncMock()) as close,
        ):
            with self.assertRaisesRegex(RuntimeError, "lifespan failure"):
                async with lifespan(app):
                    raise RuntimeError("lifespan failure")

        close.assert_awaited_once()

    async def test_cancelled_lifespan_exit_still_closes_mongodb(self):
        with (
            patch("app.main.db.connect_to_mongo", new=AsyncMock()),
            patch("app.main.db.close_mongo_connection", new=AsyncMock()) as close,
        ):
            with self.assertRaises(asyncio.CancelledError):
                async with lifespan(app):
                    raise asyncio.CancelledError()

        close.assert_awaited_once()

    async def test_cleanup_error_does_not_mask_lifespan_exception(self):
        with (
            patch("app.main.db.connect_to_mongo", new=AsyncMock()),
            patch(
                "app.main.db.close_mongo_connection",
                new=AsyncMock(side_effect=RuntimeError("cleanup failure")),
            ),
        ):
            with self.assertRaisesRegex(ValueError, "original failure"):
                async with lifespan(app):
                    raise ValueError("original failure")

    async def test_cleanup_is_safe_without_a_client(self):
        mongodb = MongoDB()
        mongodb.db = MagicMock()

        await mongodb.close_mongo_connection()

        self.assertIsNone(mongodb.client)
        self.assertIsNone(mongodb.db)

    async def test_repeated_cleanup_closes_client_only_once(self):
        mongodb = MongoDB()
        client = MagicMock()
        mongodb.client = client
        mongodb.db = MagicMock()

        await mongodb.close_mongo_connection()
        await mongodb.close_mongo_connection()

        client.close.assert_called_once()

    async def test_cleanup_clears_global_client_and_database_references(self):
        client = MagicMock()
        with (
            patch.object(db, "client", client),
            patch.object(db, "db", MagicMock()),
        ):
            await db.close_mongo_connection()

            self.assertIsNone(db.client)
            self.assertIsNone(db.db)

        client.close.assert_called_once()

    async def test_successful_ping_reports_ready(self):
        mongodb = MongoDB()
        mongodb.client = MagicMock()
        mongodb.client.admin.command = AsyncMock(return_value={"ok": 1})

        self.assertTrue(await mongodb.verify_connection())
        mongodb.client.admin.command.assert_awaited_once_with("ping")

    async def test_unavailable_database_reports_not_ready(self):
        mongodb = MongoDB()

        self.assertFalse(await mongodb.verify_connection())

    async def test_ping_failure_reports_not_ready(self):
        mongodb = MongoDB()
        mongodb.client = MagicMock()
        mongodb.client.admin.command = AsyncMock(side_effect=RuntimeError("ping failed"))

        self.assertFalse(await mongodb.verify_connection())

    async def test_readiness_endpoint_returns_503_when_ping_fails(self):
        with patch("app.main.db.verify_connection", new=AsyncMock(return_value=False)):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get("/ready")

        self.assertEqual(response.status_code, 503)
        self.assertNotIn("mongodb://", response.text)

    async def test_readiness_endpoint_returns_success_after_ping(self):
        with patch("app.main.db.verify_connection", new=AsyncMock(return_value=True)):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get("/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"status": "ready", "database": "Connected"})

    async def test_health_endpoint_preserves_existing_response(self):
        with patch("app.main.db.client", None):
            async with AsyncClient(
                transport=ASGITransport(app=app),
                base_url="http://test",
            ) as client:
                response = await client.get("/health")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"status": "Backend is running", "database": "Disconnected"},
        )

    async def test_startup_continues_when_mongodb_is_unavailable(self):
        mongo_client = MagicMock()
        mongo_client.admin.command = AsyncMock(side_effect=RuntimeError("MongoDB unavailable"))
        mongo_client.__getitem__.return_value = MagicMock()

        with (
            patch("app.db.mongodb.AsyncIOMotorClient", return_value=mongo_client),
            patch.object(db, "client", None),
            patch.object(db, "db", None),
        ):
            async with lifespan(app):
                async with AsyncClient(
                    transport=ASGITransport(app=app),
                    base_url="http://test",
                ) as client:
                    response = await client.get("/ready")
                self.assertEqual(response.status_code, 503)

            mongo_client.close.assert_called_once()

    async def test_startup_fails_when_required_webhook_index_initialization_fails(self):
        from app.db.mongodb import WebhookIndexInitializationError

        with (
            patch(
                "app.main.db.connect_to_mongo",
                new=AsyncMock(
                    side_effect=WebhookIndexInitializationError(
                        "index initialization failed"
                    )
                ),
            ),
            patch("app.main.db.close_mongo_connection", new=AsyncMock()) as close,
        ):
            with self.assertRaisesRegex(
                WebhookIndexInitializationError, "index initialization failed"
            ):
                async with lifespan(app):
                    self.fail("lifespan should not start without the required index")

        close.assert_awaited_once()
