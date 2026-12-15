"""Keep qualification-only security components outside existing managed callers."""
import ast
from pathlib import Path
from unittest import TestCase

from media_qualification import Adapter, QualificationFailure, require_qualified_adapter
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


ROOT = Path(__file__).resolve().parents[1]
QUALIFICATION_ONLY = frozenset({
    "media_security", "media_budget", "media_workspace", "media_archive",
    "media_local", "media_manifest", "media_dns", "media_transport",
    "media_qualification", "media_html5", "media_structured", "media_hls", "media_dash",
})


def restricted_imports(source):
    """Detect direct imports and common literal dynamic-import spellings.

    Static regression guard, not a Python sandbox or proof against arbitrary
    dynamic execution, aliasing, generated code or future entry points.
    """
    names = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            if node.module is not None:
                names.append(node.module)
            else:
                names.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.Call) and node.args:
            fn = node.func
            literal_import = (
                isinstance(fn, ast.Name) and fn.id in {"__import__", "import_module"}
                or isinstance(fn, ast.Attribute) and fn.attr == "import_module"
            )
            arg = node.args[0]
            if literal_import and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                names.append(arg.value.lstrip("."))
    return tuple(sorted({name.split(".")[0] for name in names} & QUALIFICATION_ONLY))


class SecurityBoundaryAcceptanceTests(TestCase):
    def test_existing_managed_python_has_no_direct_candidate_imports(self):
        checked = []
        for name in sorted(MANAGED):
            path = ROOT / name
            if path.suffix != ".py" or path.stem in QUALIFICATION_ONLY:
                continue
            with self.subTest(path=name):
                # Only this reviewed facade may import the qualification
                # contract; it may not import any candidate implementation.
                allowed = ("media_qualification",) if name == "media_resolver.py" else ()
                self.assertEqual(restricted_imports(path.read_bytes()), allowed)
            checked.append(name)
        for required in ("app.py", "handlers.py", "subtitle_service.py",
                         "browser_client.py", "movie_search_service.py",
                         "long_video_acquisition.py", "cloudflare_core.py"):
            self.assertIn(required, checked)

    def test_guard_detects_direct_and_literal_dynamic_imports(self):
        for source, expected in (
            ("import media_dns as dns", ("media_dns",)),
            ("from media_local import qualify_local_pcm", ("media_local",)),
            ("from . import media_transport", ("media_transport",)),
            ('__import__("media_archive")', ("media_archive",)),
            ('importlib.import_module("media_manifest")', ("media_manifest",)),
            ('import_module(".media_workspace", "fixture")', ("media_workspace",)),
            ("from media_contracts import RequestPath", ()),
        ):
            with self.subTest(source=source):
                self.assertEqual(restricted_imports(source), expected)

    def test_candidate_sources_remain_reviewed_and_denied(self):
        for module in QUALIFICATION_ONLY:
            name = module + ".py"
            self.assertIn(name, MANAGED)
            self.assertIn(name, FINGERPRINT_FILES)
        for adapter in Adapter:
            with self.subTest(adapter=adapter):
                with self.assertRaisesRegex(QualificationFailure, "^adapter_unqualified$"):
                    require_qualified_adapter(adapter)
