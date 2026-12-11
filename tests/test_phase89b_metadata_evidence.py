"""Metadata failure evidence without network or model loading."""
import ast
import logging
from pathlib import Path
import socket
import ssl
import sys
from types import ModuleType
from unittest import TestCase
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from runtime_safety import RuntimeEvents, metadata_failure_detail
from video_duration import VideoDurationError, require_duration


class ExtractorError(Exception):
    def __init__(self, msg, cause=None):
        super().__init__(msg)
        self.msg, self.cause = msg, cause


class DownloadError(Exception):
    def __init__(self, message, inner=None):
        super().__init__(message)
        self.exc_info = (type(inner), inner, None)


class NetworkHTTPError(Exception):
    def __init__(self, status):
        self.status = status


class MetadataEvidenceTests(TestCase):
    def setUp(self):
        net = ModuleType("yt_dlp.networking.exceptions")
        net.HTTPError = NetworkHTTPError
        utils = ModuleType("yt_dlp.utils")
        utils.ExtractorError, utils.DownloadError = ExtractorError, DownloadError
        p = patch.dict(sys.modules, {net.__name__: net, utils.__name__: utils})
        p.start()
        self.addCleanup(p.stop)

    def test_status_and_transport_categories_through_wrappers(self):
        for error, expected in (
            (HTTPError("https://private.invalid",403,"secret",{},None),"metadata_access_denied HTTP 403"),
            (NetworkHTTPError(401),"metadata_access_denied HTTP 401"),
            (NetworkHTTPError(410),"metadata_not_found HTTP 410"),
            (NetworkHTTPError(429),"metadata_rate_limited HTTP 429"),
            (NetworkHTTPError(503),"metadata_server HTTP 503"),
            (NetworkHTTPError(400),"metadata_http HTTP 400"),
            (socket.gaierror("private"),"metadata_dns"),
            (ssl.SSLError("private"),"metadata_tls"),
            (TimeoutError("private"),"metadata_timeout")):
            with self.subTest(expected=expected):
                wrapped = DownloadError("private", ExtractorError("private", error))
                self.assertEqual(metadata_failure_detail(wrapped),expected)

    def test_fixed_observed_messages_and_unknown_errors(self):
        removed = "This video has been deleted and is no longer available."
        challenge = "Got HTTP Error 403 caused by Cloudflare anti-bot challenge; private"
        self.assertEqual(metadata_failure_detail(DownloadError("ERROR: [vk] "+removed)),
                         "metadata_reported_removed")
        self.assertEqual(metadata_failure_detail(ExtractorError(challenge)),
                         "metadata_access_denied HTTP 403")
        for error in (RuntimeError(removed), RuntimeError(challenge),
                      ExtractorError("private URL deleted 403"), NetworkHTTPError(True),
                      NetworkHTTPError("403")):
            self.assertEqual(metadata_failure_detail(error),"metadata_unavailable")

    def test_cycles_and_private_text_do_not_escape(self):
        error = ExtractorError("private secret")
        error.cause = error
        error.__cause__ = error
        self.assertEqual(metadata_failure_detail(error),"metadata_unavailable")
        events = RuntimeEvents()
        events.record("video","metadata","failed",detail=metadata_failure_detail(
            DownloadError("private",NetworkHTTPError(403))))
        self.assertIn("metadata_access_denied HTTP 403",events.report())
        self.assertNotIn("private",events.report())

    def test_metadata_failure_never_calls_browser_or_retries(self):
        tree = ast.parse((Path(__file__).resolve().parents[1]/"subtitle_service.py").read_text(encoding="utf-8"))
        service = next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=="SubtitleService")
        method = next(n for n in service.body if isinstance(n,ast.FunctionDef) and n.name=="get_video_info")
        cls = ast.ClassDef(name="Harness",bases=[],keywords=[],body=[method],decorator_list=[])
        events = RuntimeEvents()
        env = dict(runtime_events=events, logger=logging.getLogger(__name__),
                   VideoDurationError=VideoDurationError, require_duration=require_duration,
                   NoVideoMetadata=type("NoVideoMetadata",(RuntimeError,),{}))
        exec(compile(ast.fix_missing_locations(ast.Module(body=[cls],type_ignores=[])),
                     "<metadata>","exec"),env)
        obj = env["Harness"]()
        obj._normalize_url = Mock(return_value="https://private.invalid")
        obj._get_full_video_info = Mock(side_effect=DownloadError("private",NetworkHTTPError(403)))
        obj._browser_candidates = Mock()
        with self.assertLogs(__name__,level="WARNING") as logs:
            self.assertIsNone(obj.get_video_info("https://private.invalid"))
        obj._browser_candidates.assert_not_called()
        obj._get_full_video_info.assert_called_once()
        self.assertIn("metadata_access_denied HTTP 403",events.report())
        self.assertNotIn("private"," ".join(logs.output)+events.report())
