"""Offline request routing and retry pinning: python tests/test_request_account_routing.py."""
import asyncio
from contextlib import ExitStack
import hashlib
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
TEST_HOME = tempfile.TemporaryDirectory(prefix="muse-request-routing-")
os.environ.update(MUSE2API_HOME=TEST_HOME.name, MUSE2API_PROFILE_ROOT=TEST_HOME.name,
                  MUSE2API_KEY="test-only", MUSE2API_AUTO_UPDATE="0")

import app
from store import Store
from test_async_images import Client


class RoutingTestCase(unittest.TestCase):
    def setUp(self):
        self.contexts = ExitStack()
        self.addCleanup(self.contexts.close)
        self.store = Store(app.CFG)
        self.store.accounts = [
            {"id": "acc-a", "enabled": True, "cookies": {"hatch_sess": "fixture-a"}},
            {"id": "acc-b", "enabled": True, "cookies": {"hatch_sess": "fixture-b"}},
            {"id": "acc-disabled", "enabled": False, "cookies": {"hatch_sess": "fixture-disabled"}},
        ]
        self.store.tasks = {}
        for target, name, value in (
            (app, "store", self.store),
            (app, "ACCOUNT_POOL", app.AccountPoolManager(self.store)),
            (app, "GEN_LOCK", app.ConcurrencyLock(2)),
            (app, "VIDEO_HEDGE", False),
            (app, "BUSY_RETRIES", 1),
            (app, "BUSY_RETRY_DELAY", 0),
            (app, "BUSY_RETRY_MIN_REMAINING", 0),
        ):
            self.contexts.enter_context(patch.object(target, name, value))
        for name in ("start", "close_current_page", "reset_thread"):
            self.contexts.enter_context(patch.object(app.engine, name))
        self.contexts.enter_context(patch.object(app, "_renew_and_persist", return_value=None))
        self.contexts.enter_context(patch.object(app, "_sync_cookies"))
        self.contexts.enter_context(patch("socket.create_connection", side_effect=AssertionError("unexpected network")))

    def assert_released(self):
        self.assertFalse(app.ACCOUNT_POOL.busy_accounts)
        self.assertFalse(app.GEN_LOCK.locked())


class RequestAccountRoutingTests(RoutingTestCase):
    variants = [
        ("/v1/images/generations", "json", False, 200),
        ("/v1/images/generations", "json", True, 202),
        ("/v1/images/tasks", "json", True, 202),
        ("/v1/images/edits", "json", False, 200),
        ("/v1/images/edits", "json", True, 202),
        ("/v1/images/edits", "multipart", False, 200),
        ("/v1/images/edits", "multipart", True, 202),
        ("/v1/videos", "json", True, 200),
        ("/v1/videos/generations", "json", True, 200),
    ]

    def setUp(self):
        super().setUp()
        self.client = Client(app.app, {"Authorization": "Bearer test-only"})

        def generate(prompt, kind, timeout, **kwargs):
            aid = kwargs.get("account_id") or "acc-a"
            if kwargs.get("on_acquired"):
                kwargs["on_acquired"]()
            if kwargs.get("on_account"):
                kwargs["on_account"](aid, 1)
            return {"filename": "fixture.png" if kind == "image" else "fixture.mp4",
                    "size": 1, "kind": kind}, aid

        self.generate = self.contexts.enter_context(patch.object(app, "_run_generation", side_effect=generate))

    def post(self, variant, account=None, headers=None):
        path, encoding, async_mode, _ = variant
        body = {"prompt": "routing fixture", "async": async_mode, **(account or {})}
        if encoding == "multipart":
            body["async"] = str(async_mode).lower()
            result = asyncio.run(self.client.post(path, data=body, headers=headers,
                files={"image": ("fixture.png", b"reference fixture", "image/png")}))
        else:
            result = asyncio.run(self.client.post(path, json=body, headers=headers))
        self.wait_workers()
        return result

    def wait_workers(self):
        deadline = time.monotonic() + 2
        while any(t["status"] in ("queued", "processing") for t in self.store.tasks.values()):
            self.assertLess(time.monotonic(), deadline, "worker did not finish")
            time.sleep(0.005)

    def test_all_endpoints_forward_the_selected_account(self):
        for variant in self.variants:
            with self.subTest(variant=variant):
                self.generate.reset_mock()
                response = self.post(variant, {"account_id": "acc-b"})
                self.assertEqual(response.status_code, variant[3], response.body)
                self.generate.assert_called_once()
                self.assertEqual(self.generate.call_args.kwargs.get("account_id"), "acc-b")
                if "task_id" in response.json():
                    task = self.store.get_task(response.json()["task_id"])
                    self.assertEqual(task["status"], "completed")
                    self.assertEqual(task["account"], "acc-b")

    def test_omitted_or_null_account_keeps_automatic_selection(self):
        for variant in self.variants:
            values = [{}] if variant[1] == "multipart" else [{}, {"account_id": None}]
            for value in values:
                with self.subTest(variant=variant, value=value):
                    self.generate.reset_mock()
                    response = self.post(variant, value)
                    self.assertEqual(response.status_code, variant[3], response.body)
                    self.generate.assert_called_once()
                    self.assertIsNone(self.generate.call_args.kwargs.get("account_id"))

    def test_unknown_and_disabled_accounts_fail_before_admission(self):
        with patch.object(self.store, "create_task", wraps=self.store.create_task) as create_task, \
                patch.object(app, "_prepare_reference_images", return_value=[]) as prepare:
            for variant in self.variants:
                for aid, expected in (("missing", 404), ("acc-disabled", 409)):
                    with self.subTest(variant=variant, account=aid):
                        response = self.post(variant, {"account_id": aid})
                        self.assertEqual(response.status_code, expected, response.body)
            self.generate.assert_not_called()
            create_task.assert_not_called()
            prepare.assert_not_called()

    def test_invalid_account_values_are_rejected(self):
        with patch.object(self.store, "create_task", wraps=self.store.create_task) as create_task:
            for variant in self.variants:
                values = [""] if variant[1] == "multipart" else ["", 123, False, {}, []]
                for value in values:
                    with self.subTest(variant=variant, value=value):
                        response = self.post(variant, {"account_id": value})
                        self.assertEqual(response.status_code, 422, response.body)
            self.generate.assert_not_called()
            create_task.assert_not_called()

    def test_multipart_account_must_be_a_text_field(self):
        with patch.object(self.store, "create_task") as create_task:
            response = asyncio.run(self.client.post("/v1/images/edits",
                data={"prompt": "routing fixture", "async": "true"},
                files={"account_id": ("account.txt", b"acc-b", "text/plain")}))
            self.wait_workers()
            self.assertEqual(response.status_code, 422, response.body)
            self.generate.assert_not_called()
            create_task.assert_not_called()

    def test_idempotency_includes_selected_account(self):
        variant = ("/v1/images/tasks", "json", True, 202)
        headers = {"Idempotency-Key": "routing-fixture"}
        first = self.post(variant, {"account_id": "acc-a"}, headers)
        self.assertEqual(first.status_code, 202, first.body)
        duplicate = self.post(variant, {"account_id": "acc-a"}, headers)
        self.assertEqual(duplicate.status_code, 202, duplicate.body)
        self.assertEqual(first.json()["task_id"], duplicate.json()["task_id"])
        conflict = self.post(variant, {"account_id": "acc-b"}, headers)
        self.assertEqual(conflict.status_code, 409, conflict.body)
        self.generate.assert_called_once()

    def test_automatic_idempotency_reuses_tasks_created_before_account_routing(self):
        legacy_request = app.ImageRequest(**{"prompt": "routing fixture", "async": True}).model_dump(by_alias=True)
        legacy_request.pop("account_id")
        key = "legacy-routing-fixture"
        task = self.store.create_task("image", "routing fixture")
        self.store.update_task(task["id"], status="completed",
            image_request_key=hashlib.sha256(key.encode()).hexdigest(),
            image_request_hash=hashlib.sha256(json.dumps(
                {"request": legacy_request, "references": []},
                sort_keys=True, ensure_ascii=False).encode()).hexdigest())
        for account in ({}, {"account_id": None}):
            response = self.post(("/v1/images/tasks", "json", True, 202), account,
                                 {"Idempotency-Key": key})
            self.assertEqual(response.status_code, 202, response.body)
            self.assertEqual(response.json()["task_id"], task["id"])
        self.generate.assert_not_called()


class PinnedAccountGenerationTests(RoutingTestCase):
    result = {"filename": "fixture.mp4", "size": 1, "kind": "video"}

    def test_retries_stay_on_the_selected_account(self):
        for error_type in (app.MuseGenerationError, app.MuseAuthError,
                           app.MuseProxyError, app.MuseServiceBusyError):
            with self.subTest(error=error_type.__name__):
                with patch.object(app.engine, "generate", side_effect=[error_type("fixture failure"), self.result]) as generate:
                    result, aid = app._run_generation("fixture", "video", 30, account_id="acc-a")
                self.assertEqual(result, self.result)
                self.assertEqual(aid, "acc-a")
                self.assertEqual([c.kwargs["account_id"] for c in generate.call_args_list], ["acc-a", "acc-a"])
                self.assert_released()

    def test_persistent_failure_is_bounded_and_keeps_original_error(self):
        error = app.MuseGenerationError("original failure")
        with patch.object(app.engine, "generate", side_effect=error) as generate:
            with self.assertRaises(app.MuseGenerationError) as raised:
                app._run_generation("fixture", "image", 30, account_id="acc-a")
        self.assertIs(raised.exception, error)
        self.assertEqual([c.kwargs["account_id"] for c in generate.call_args_list], ["acc-a", "acc-a"])
        self.assert_released()

    def test_persistent_overload_never_uses_another_account(self):
        error = app.MuseServiceBusyError("fixture overload")
        with patch.object(app.engine, "generate", side_effect=error) as generate:
            with self.assertRaises(app.MuseServiceBusyError) as raised:
                app._run_generation("fixture", "video", 30, account_id="acc-a")
        self.assertIs(raised.exception, error)
        self.assertEqual([c.kwargs["account_id"] for c in generate.call_args_list], ["acc-a"] * 3)
        self.assert_released()

    def test_refusal_is_terminal(self):
        error = app.MuseModelRefusalError("fixture refusal")
        with patch.object(app.engine, "generate", side_effect=error) as generate:
            with self.assertRaises(app.MuseModelRefusalError) as raised:
                app._run_generation("fixture", "video", 30, account_id="acc-a")
        self.assertIs(raised.exception, error)
        generate.assert_called_once()
        self.assert_released()

    def test_automatic_selection_still_rotates_after_failure(self):
        with patch.object(app.engine, "generate", side_effect=[app.MuseAuthError("fixture expired"), self.result]) as generate:
            _, aid = app._run_generation("fixture", "image", 30)
        self.assertEqual([c.kwargs["account_id"] for c in generate.call_args_list], ["acc-a", "acc-b"])
        self.assertEqual(aid, "acc-b")
        self.assert_released()

    def test_pinned_video_does_not_start_a_hedge(self):
        with patch.object(app, "VIDEO_HEDGE", True), \
                patch.object(app, "_overload_recent", return_value=True), \
                patch.object(app, "_run_generation_hedged") as hedge, \
                patch.object(app.engine, "generate", return_value=self.result) as generate:
            _, aid = app._run_generation("fixture", "video", 30, account_id="acc-b")
        self.assertEqual(aid, "acc-b")
        generate.assert_called_once()
        hedge.assert_not_called()
        self.assert_released()

    def test_busy_selected_account_waits_instead_of_using_idle_account(self):
        pool = app.ACCOUNT_POOL
        pool.acquire(account_id="acc-a")
        waiting = threading.Event()
        result = []
        real_wait = pool.cond.wait

        def wait(timeout):
            waiting.set()
            return real_wait(timeout)

        def worker():
            try:
                result.append(app._run_generation("fixture", "image", 30, account_id="acc-a"))
            except Exception as exc:
                result.append(exc)

        with patch.object(pool.cond, "wait", side_effect=wait), \
                patch.object(app.engine, "generate", return_value=self.result) as generate:
            thread = threading.Thread(target=worker, daemon=True)
            thread.start()
            try:
                self.assertTrue(waiting.wait(2), "selected account did not wait")
                generate.assert_not_called()
            finally:
                pool.release("acc-a")
                thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(result, [(self.result, "acc-a")])
            generate.assert_called_once()
        self.assert_released()

    def test_queue_timeout_does_not_fall_back_or_leak_a_slot(self):
        pool = app.ACCOUNT_POOL
        pool.acquire(account_id="acc-a")
        with patch.object(app, "QUEUE_POLICY", SimpleNamespace(settings=lambda: {"queue_timeout": 0.02})), \
                patch.object(app.engine, "generate") as generate:
            try:
                with self.assertRaisesRegex(app.MuseGenerationError, "等待空闲账号超时"):
                    app._run_generation("fixture", "image", 30, account_id="acc-a")
                generate.assert_not_called()
                self.assertEqual(pool.busy_accounts, {"acc-a"})
                self.assertFalse(app.GEN_LOCK.locked())
            finally:
                pool.release("acc-a")
        self.assert_released()

    def test_account_removed_or_disabled_while_waiting_never_falls_back(self):
        for removed in (False, True):
            with self.subTest(removed=removed):
                selected = self.store.accounts[0]
                pool = app.ACCOUNT_POOL
                pool.acquire(account_id="acc-a")

                def change_account(timeout):
                    if removed:
                        self.store.accounts.remove(selected)
                    else:
                        selected["enabled"] = False
                    pool.release("acc-a")

                with patch.object(pool.cond, "wait", side_effect=change_account), \
                        patch.object(app.engine, "generate") as generate:
                    with self.assertRaises(app.MuseAuthError):
                        app._run_generation("fixture", "image", 30, account_id="acc-a")
                    generate.assert_not_called()
                self.assert_released()
                if removed:
                    self.store.accounts.insert(0, selected)
                selected["enabled"] = True

    def test_account_disabled_before_retry_keeps_original_failure(self):
        error = app.MuseAuthError("original authentication failure")

        def fail(*args, **kwargs):
            self.store.accounts[0]["enabled"] = False
            raise error

        with patch.object(app.engine, "generate", side_effect=fail) as generate:
            with self.assertRaises(app.MuseAuthError) as raised:
                app._run_generation("fixture", "image", 30, account_id="acc-a")
        self.assertIs(raised.exception, error)
        generate.assert_called_once()
        self.assert_released()


if __name__ == "__main__":
    unittest.main(verbosity=2)
