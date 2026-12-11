"""Runtime target and real PTB 22.8 configuration, without network calls."""
import asyncio
import logging
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import Mock, patch
from telegram.ext import Application
from telegram.error import NetworkError, TimedOut, Conflict, InvalidToken, RetryAfter
from runtime_safety import (python_runtime, telegram_builder, run_telegram_polling,
                            report_polling_error, SecretFormatter)

ROOT = Path(__file__).resolve().parents[1]

class RuntimeStabilityTests(TestCase):
    def test_python_target_and_compatibility_warning_input(self):
        self.assertEqual(python_runtime((3,11,14)),("3.11.14",True))
        self.assertEqual(python_runtime((3,10,13)),("3.10.13",False))
        self.assertEqual(python_runtime((3,12,1)),("3.12.1",False))

    def test_deployment_and_ci_declarations_match(self):
        self.assertIn('python_version: "3.11"', (ROOT/"README.md").read_text(encoding="utf-8"))
        self.assertIn("FROM python:3.11-slim", (ROOT/"Dockerfile").read_text())
        workflow=(ROOT/".github/workflows/ci.yml").read_text()
        self.assertEqual(workflow.count("python-version: '3.11'"),2)
        self.assertIn("  compatibility-310:",workflow)
        self.assertEqual(workflow.count("python-version: '3.10'"),1)
        # Verify the exact qualified version independently in each dependency
        # job. The shared function checks installed metadata, not merely the
        # presence of an import or a version declaration.
        dependencies = workflow.split("\n  dependencies:\n", 1)[1].split(
            "\n  compatibility-310:\n", 1)[0]
        compatibility = workflow.split("\n  compatibility-310:\n", 1)[1].split(
            "\n  qualification-312:\n", 1)[0]
        candidate = workflow.split("\n  qualification-312:\n", 1)[1]
        self.assertIn("runs-on: ubuntu-24.04", candidate)
        self.assertNotIn("runs-on: ubuntu-latest", candidate)
        self.assertIn("python-version: '3.12.12'", candidate)
        self.assertIn("sys.version_info[:3] == (3, 12, 12)", candidate)
        self.assertIn("Offline regression and privacy checks", candidate)
        for job, pin in ((dependencies, "2026.11.23"),
                         (compatibility, "2026.10.21"),
                         (candidate, "2026.11.23")):
            with self.subTest(pin=pin):
                self.assertIn("python -m pip install -r requirements.txt", job)
                self.assertIn("python -m pip check", job)
                self.assertIn(f'assert downloader_qualification() == ("match", "{pin}")', job)

    def test_real_builder_constructs_ptb_application_offline(self):
        # Construction must not call Telegram; close both HTTP clients.
        async def check():
            app=telegram_builder(Application.builder().token("123456:synthetic_token")).build()
            # PTB 22.8 exposes the ordinary request as bot.request, but
            # stores the getUpdates request in _request[0]. Inspect this
            # pinned-version detail only in the offline test, not production.
            polling_request, api_request = app.bot._request
            try:
                self.assertEqual(app.update_processor.max_concurrent_updates,4)
                self.assertIs(api_request,app.bot.request)
                self.assertIsNot(polling_request,api_request)
                self.assertEqual(api_request.read_timeout,30)
                self.assertEqual(polling_request.read_timeout,20)
            finally:
                await asyncio.gather(api_request.shutdown(),polling_request.shutdown())
        asyncio.run(check())

    def test_bounded_bootstrap_and_pending_updates_preserved(self):
        app=Mock()
        run_telegram_polling(app,["message","callback_query"])
        app.run_polling.assert_called_once_with(allowed_updates=["message","callback_query"],
            timeout=30,bootstrap_retries=3,drop_pending_updates=False)

    def test_polling_error_classified_without_raw_payload(self):
        for error in (NetworkError("secret value"),TimedOut("secret value"),
                      Conflict("secret value"),InvalidToken("secret value"),RetryAfter(3)):
            logger=Mock()
            self.assertTrue(report_polling_error(None,error,logger))
            self.assertNotIn("secret value",str(logger.mock_calls))
        logger=Mock()
        self.assertFalse(report_polling_error(object(),NetworkError("job error"),logger))
        self.assertFalse(report_polling_error(None,RuntimeError("unexpected"),logger))
        logger.assert_not_called()

    def test_new_credentials_and_omdb_query_redacted(self):
        secrets={"OMDB_API_KEY":"omdb-synthetic-secret",
                 "OPENSUBTITLES_API_KEY":"os-synthetic-key",
                 "OPENSUBTITLES_USERNAME":"os-synthetic-user",
                 "OPENSUBTITLES_PASSWORD":"os-synthetic-password"}
        with patch.dict(os.environ,secrets):
            record=logging.LogRecord("test",logging.ERROR,"",1,
                " ".join(secrets.values())+" https://www.omdbapi.com/?apikey=other-secret",(),None)
            out=SecretFormatter("%(message)s").format(record)
        for value in (*secrets.values(),"other-secret"):
            self.assertNotIn(value,out)
