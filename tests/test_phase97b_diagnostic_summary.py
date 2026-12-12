"""Offline qualification of retained outcome counts and private diagnostics."""
import ast
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace as NS
from unittest import TestCase, IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, Mock, patch

from runtime_safety import RuntimeEvents
from runtime_diagnostics import render_runtime_outcomes


class RetainedOutcomeTests(TestCase):
    def test_distinct_states_not_payload_counts(self):
        events = RuntimeEvents()
        for state in ("ok", "partial", "no_valid_results", "failed", "fallback",
                      "blocked", "cancelled", "auth_error", "rate_limited",
                      "provider_error", "internal_error"):
            events.record("movie", "search", state, detail="private fixture", count=99)
        counts = events.outcome_counts()
        self.assertEqual(sum(counts.values()), 11)
        self.assertTrue(all(n == 1 for n in counts.values()))
        self.assertIn("Retained event outcomes (not jobs;", events.report())
        self.assertNotIn("private fixture", events.report())
        with patch("runtime_safety.runtime_events", events):
            summary = render_runtime_outcomes()
        self.assertIn("أخطاء 5", summary)
        self.assertIn("جزئية 1", summary)
        self.assertIn("بلا نتائج 1", summary)
        self.assertIn("لا تمثل عدد المهام", summary)
        self.assertNotIn("99", summary)

    def test_capacity_and_expiry_match_raw_report(self):
        events = RuntimeEvents(3)
        with patch("runtime_safety.monotonic", return_value=100):
            for _ in range(4):
                events.record("video", "translate", "failed")
            events.record("movie", "search", "partial")
            counts = events.outcome_counts()
            self.assertEqual((counts["failed"], counts["partial"]), (2, 1))
            self.assertIn("Events retained: 3; total since process start: 5", events.report())
        with patch("runtime_safety.monotonic", return_value=21700):
            self.assertEqual(sum(events.outcome_counts().values()), 0)
            self.assertIn("Events retained: 0; total since process start: 5", events.report())

    def test_concurrent_snapshot_bounded_and_independent(self):
        events = RuntimeEvents(20)
        def write(n):
            events.record("video" if n % 2 else "movie", "delivery", "ok")
            counts = events.outcome_counts()
            return sum(counts.values())
        with ThreadPoolExecutor(max_workers=4) as pool:
            sizes = list(pool.map(write, range(100)))
        self.assertTrue(all(1 <= n <= 20 for n in sizes))
        self.assertEqual(events.outcome_counts()["ok"], 20)
        snapshot = events.outcome_counts()
        snapshot["ok"] = 0
        self.assertEqual(events.outcome_counts()["ok"], 20)

    def test_unknown_fields_do_not_create_new_outcomes(self):
        events = RuntimeEvents()
        events.record("private-source", "search", "ok")
        events.record("video", "private-stage", "ok")
        events.record("video", "search", "private-state")
        self.assertEqual(sum(events.outcome_counts().values()), 0)
        self.assertNotIn("private-", events.report())


class DiagnosticOwnerTests(IsolatedAsyncioTestCase):
    def setUp(self):
        tree = ast.parse((Path(__file__).resolve().parents[1] / "handlers.py").read_text(encoding="utf-8"))
        node = next(n for n in tree.body if isinstance(n, ast.AsyncFunctionDef)
                    and n.name == "diagnostics_command")
        self.probes = Mock(return_value=[])
        self.render = Mock(return_value="safe summary")
        self.run = AsyncMock(return_value=[])
        env = dict(Update=object, ContextTypes=NS(DEFAULT_TYPE=object), os=os,
                   local_probes=self.probes, TEMP_DIRECTORY="fixture",
                   _run_service=self.run, subtitle_service=Mock(),
                   render_diagnostics=self.render)
        exec(compile(ast.Module(body=[node], type_ignores=[]), "<diagnostics>", "exec"), env)
        self.command = env["diagnostics_command"]

    @staticmethod
    def update(user=123, chat="private"):
        return NS(effective_user=NS(id=user), effective_chat=NS(type=chat),
                  message=NS(reply_text=AsyncMock()))

    async def test_direct_nonowner_group_and_invalid_config_denied(self):
        for config, user, chat in (({}, 123, "private"),
                                   ({"BOT_OWNER_ID": "invalid"}, 123, "private"),
                                   ({"BOT_OWNER_ID": "123"}, 456, "private"),
                                   ({"BOT_OWNER_ID": "123"}, 123, "group")):
            update = self.update(user, chat)
            with patch.dict(os.environ, config, clear=True):
                await self.command(update, None)
            update.message.reply_text.assert_not_awaited()
        self.run.assert_not_awaited()
        self.render.assert_not_called()

    async def test_private_owner_keeps_existing_probe_and_reply(self):
        update = self.update()
        with patch.dict(os.environ, {"BOT_OWNER_ID": "123"}, clear=True):
            await self.command(update, None)
        self.run.assert_awaited_once_with(self.probes, "fixture")
        self.render.assert_called_once()
        update.message.reply_text.assert_awaited_once_with("safe summary")
