"""Offline activity history and retention tests with a temporary WAL registry."""

import csv
from datetime import datetime, timedelta, timezone
import importlib.util
import io
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer


SPEC = importlib.util.spec_from_file_location(
    "access_manager_activity", Path(__file__).parents[1] / "access_manager/app/main.py"
)
APP = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(APP)


def timestamp(days=0):
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat(timespec="seconds")


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(APP, "DATA_DIR", directory))
        self.enterContext(patch.object(APP, "request_from_ingress", return_value=True))
        self.registry = APP.Registry(directory / "activity #1.db")
        self.db = self.registry.connection
        self.addCleanup(self.db.close)
        with patch.object(APP, "Registry", return_value=self.registry):
            self.admin = APP.FingerprintAdmin()
        self.admin.ha.ingress_user_is_admin = AsyncMock(return_value=True)
        self.admin.ha.ensure_people_storage_fresh = AsyncMock()
        self.admin.ha.schedule_tags_refresh = Mock()
        app = self.admin.application()
        app.on_startup.clear()
        app.on_cleanup.clear()
        self.client = TestClient(TestServer(app), headers={
            "X-Remote-User-Id": "synthetic-admin", "X-Fingerprint-Admin": "1",
        })
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def seed(self, count=250):
        now = timestamp()
        with self.db:
            self.db.executemany(
                "INSERT INTO events(occurred_at, event_type, detail) VALUES (?, ?, ?)",
                ((now, "matched", f"record {i}") for i in range(count)),
            )

    async def search(self, **filters):
        response = await self.client.post("/api/activity/search", json=filters)
        self.assertEqual(response.status, 200, await response.text())
        self.assertIn("no-store", response.headers["Cache-Control"])
        return await response.json()

    async def test_summary_skips_details_and_legacy_state_keeps_200(self):
        self.registry.add_event("rare", detail="oldest")
        self.seed()
        legacy = await (await self.client.get("/api/state")).json()
        self.assertEqual(len(legacy["events"]), 200)
        summary = await (await self.client.get("/api/state?events=summary")).json()
        self.assertNotIn("events", summary)
        self.assertEqual(summary["activity"], {"first": 1, "latest": 251, "types": ["matched", "rare"]})
        self.assertEqual((await self.search(query="oldest"))["events"][0]["id"], 1)

    async def test_all_pages_remain_stable_when_an_event_arrives(self):
        self.seed(203)
        first = await self.search(page_size=100)
        self.registry.add_event("new")
        second = await self.search(page_size=100, page=2, snapshot=first["snapshot"])
        last = await self.search(page_size=100, page=3, snapshot=first["snapshot"])
        self.assertEqual([row["id"] for page in [first, second, last] for row in page["events"]],
                         list(range(203, 0, -1)))
        self.assertEqual((await self.search())["total"], 204)
        self.assertEqual((await self.search(snapshot=0))["total"], 0)
        self.assertEqual((await self.search(page=9999))["page"], 9)

    async def test_combined_filters_localized_labels_and_literal_text(self):
        self.registry.create_door("front", "Zaguán", "lock.front", "open")
        self.registry.add_event("access_granted", slot=15, detail="María, 50%_1", door_id="front")
        self.registry.add_event("access_denied", detail="Maria", door_id="other")
        for query in ("ZAGUAN", "maría", "50%_", "15"):
            result = await self.search(query=query, door_id="front", event_type="access_granted")
            self.assertEqual(result["total"], 1)
            self.assertEqual(result["events"][0]["door_name"], "Zaguán")
        for query in ("%_", "50%"):
            self.assertEqual((await self.search(query=query))["total"], 1)
        result = await self.search(query="permitido", translated_types=["access_granted"])
        self.assertEqual([row["id"] for row in result["events"]], [1])
        self.assertEqual((await self.search(query="' OR 1=1 --"))["total"], 0)
        self.assertEqual((await self.search(query="ZAGUAN", door_id="other"))["total"], 0)

    async def test_start_inclusive_end_exclusive_and_expired_data_hidden_before_next_write(self):
        start, end = timestamp(3), timestamp(1)
        with self.db:
            self.db.executemany(
                "INSERT INTO events(occurred_at, event_type) VALUES (?, ?)",
                [(timestamp(40), "expired"), (start, "first"), (end, "last")],
            )
        page = await self.search(start=start, end=end)
        self.assertEqual([row["event_type"] for row in page["events"]], ["first"])
        self.assertEqual(self.registry.activity_summary()["types"], ["first", "last"])
        self.assertEqual([row["id"] for row in self.registry.events()], [3, 2])
        self.assertEqual((await self.search())["total"], 2)

    async def test_csv_uses_same_snapshot_filters_and_safe_columns(self):
        self.registry.set_setting("private", "never-export-this")
        self.registry.add_event("other", detail="different type")
        self.seed()
        self.registry.add_event("matched", detail='  =1+1,"línea"\nNueva', source="@admin")
        page = await self.search(event_type="matched")
        self.registry.add_event("matched", detail="later")
        response = await self.client.post("/api/activity/export", json={
            "event_type": "matched", "snapshot": page["snapshot"], "page": 2,
        })
        self.assertEqual(response.status, 200)
        self.assertEqual(response.content_type, "text/csv")
        self.assertIn("no-store", response.headers["Cache-Control"])
        content = (await response.read()).decode("utf-8-sig")
        rows = list(csv.DictReader(io.StringIO(content)))
        self.assertEqual(len(rows), 251)
        self.assertEqual(rows[0]["detail"], "'  =1+1,\"línea\"\nNueva")
        self.assertEqual(rows[0]["source"], "'@admin")
        self.assertNotIn("never-export-this", content)
        self.assertEqual([int(row["id"]) for row in rows], list(range(252, 1, -1)))
        for text in ["\t+1", "\n-42", " ＠ref", "＝2", "@example", "\ufeff=cmd"]:
            self.assertEqual(APP.ActivityQuery.csv_value(text), "'" + text)

    async def test_credential_method_is_searchable_and_exported_after_legacy_columns(self):
        self.registry.add_event("door_lock_opened", source="external")
        for method in ("fingerprint", "keypad"):
            self.registry.add_event(
                "door_lock_opened", source="access_manager", credential_type=method
            )
            result = await self.search(query=method)
            self.assertEqual([e["credential_type"] for e in result["events"]], [method])
        response = await self.client.post("/api/activity/export", json={})
        self.assertEqual(response.status, 200)
        reader = csv.DictReader(io.StringIO((await response.read()).decode("utf-8-sig")))
        self.assertEqual(reader.fieldnames[-2:], ["detail", "credential_type"])
        self.assertEqual([row["credential_type"] for row in reader], ["keypad", "fingerprint", ""])

    async def test_invalid_queries_rejected_for_both_routes(self):
        for endpoint in ("search", "export"):
            for payload in [
                {"page": 0}, {"page": True}, {"page_size": 10000}, {"snapshot": -1},
                {"snapshot": 2**63}, {"snapshot": True}, {"door_id": []}, {"query": "a" * 161},
                {"query":"\ud800"}, {"translated_types":["\ude00"]},
                {"start": "yesterday"}, {"end": "2026-02-31T12:00:00+00:00"},
                {"start": timestamp(1), "end": timestamp(2)}, {"translated_types": [[]]},
                {"translated_types": ["a"] * 129}, {"unknown": "value"},
            ]:
                with self.subTest(payload=payload, endpoint=endpoint):
                    response = await self.client.post("/api/activity/" + endpoint, json=payload)
                    self.assertEqual(response.status, 400)

    async def test_denied_and_revoked_access_cannot_search_or_download(self):
        for endpoint in ("search", "export"):
            path = "/api/activity/" + endpoint
            self.admin.ha.ingress_user_is_admin.return_value = True
            response = await self.client.post(path, headers={"X-Fingerprint-Admin": "0"}, json={})
            self.assertEqual(response.status, 403)
            self.admin.ha.ingress_user_is_admin.return_value = False
            self.assertEqual((await self.client.post(path, json={})).status, 403)

    async def test_retention_rejects_coercion_stale_changes_and_silent_purge(self):
        self.seed(1)
        with self.db:
            self.db.execute("INSERT INTO events(occurred_at,event_type) VALUES (?, 'older')", (timestamp(10),))
        path = "/api/settings/log-retention"
        for value in [True, False, "1", 1.5, None, 2]:
            response = await self.client.put(path, json={"days": value, "acknowledge": True})
            self.assertEqual(response.status, 400)
        for payload in [{"days": 7}, {"days": 7, "expected_days": 14, "acknowledge": True}]:
            self.assertEqual((await self.client.put(path, json=payload)).status, 409)
        self.assertEqual(self.registry.log_retention_days(), 30)
        self.assertEqual((await self.search())["total"], 2)
        response = await self.client.put(path, json={"days": 7, "expected_days": 30, "acknowledge": True})
        self.assertEqual(response.status, 200)
        self.assertEqual(self.registry.log_retention_days(), 7)
        self.assertEqual(self.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)

    def test_retention_and_purge_roll_back_together_on_failure(self):
        self.seed(1)
        with self.db:
            self.db.execute("UPDATE events SET occurred_at=?", (timestamp(10),))
            self.db.execute("CREATE TRIGGER fail_delete BEFORE DELETE ON events "
                            "BEGIN SELECT RAISE(FAIL, 'test failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.registry.set_log_retention_days(7)
        self.assertEqual(self.registry.log_retention_days(), 30)
        self.assertEqual(len(self.registry.events()), 1)

    async def test_strict_cap_survives_id_gaps(self):
        self.seed(10_003)
        with self.db:
            self.db.execute("DELETE FROM events WHERE id IN (2, 4)")
        self.registry.add_event("latest")
        self.assertEqual(self.registry.activity_summary()["first"], 5)
        last = await self.search(page=100, page_size=100)
        self.assertEqual(last["total"], 10_000)
        self.assertEqual(last["events"][-1]["id"], 5)


if __name__ == "__main__":
    unittest.main()
