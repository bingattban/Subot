"""Release acceptance: actual reviewed sources through a local publisher simulation.

No Hugging Face credentials, network, model inference, or private source reads.
"""
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase

from runtime_safety import FINGERPRINT_FILES, compute_source_fingerprint
from tools.publish_space import MANAGED, PRIVATE, blob_id, load_sources, run

ROOT = Path(__file__).resolve().parents[1]


class ReleaseAcceptanceTests(TestCase):
    def test_manifest_exactly_matches_all_published_sources(self):
        self.assertEqual(len(FINGERPRINT_FILES), len(set(FINGERPRINT_FILES)))
        self.assertEqual(len(MANAGED), len(set(MANAGED)))
        self.assertEqual(set(FINGERPRINT_FILES), set(MANAGED))
        self.assertFalse(set(PRIVATE) & set(FINGERPRINT_FILES))
        self.assertFalse(any(p.startswith("cloudflare/") or p.startswith("tests/")
                             for p in FINGERPRINT_FILES))
        self.assertRegex(compute_source_fingerprint(ROOT), r"^[0-9a-f]{64}$")

    def test_verified_release_preserves_private_and_matches_running_fingerprint(self):
        sources = load_sources(ROOT)
        expected = compute_source_fingerprint(ROOT)
        with tempfile.TemporaryDirectory() as temp:
            deployed = Path(temp)
            for name, data in sources.items():
                path = deployed / name
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            # Simulate an old release differing in two source files that were
            # not covered by the previous, narrower fingerprint.
            for name in ("subtitle_quality.py", "resume_store.py"):
                (deployed / name).write_bytes(b"synthetic previous version")
            for name in PRIVATE:
                (deployed / name).write_bytes(b"synthetic private fixture")
            (deployed / "unmanaged.txt").write_bytes(b"synthetic unmanaged fixture")

            def remote_blobs():
                return {str(p.relative_to(deployed)): blob_id(p.read_bytes())
                        for p in deployed.rglob("*") if p.is_file()}

            class LocalAPI:
                def __init__(self):
                    self.sha = "base"
                    self.calls = []

                def repo_info(self, repo, **kwargs):
                    return SimpleNamespace(private=True, sha=self.sha, siblings=[
                        SimpleNamespace(rfilename=name, blob_id=oid)
                        for name, oid in remote_blobs().items()])

                def create_commit(self, **kwargs):
                    if kwargs["parent_commit"] != self.sha:
                        raise ValueError("unexpected parent")
                    self.calls.append(kwargs)
                    for op in kwargs["operations"]:
                        (deployed / op["path_in_repo"]).write_bytes(op["path_or_fileobj"])
                    self.sha = "updated"
                    return SimpleNamespace(oid=self.sha)

            api = LocalAPI()
            before = remote_blobs()
            self.assertNotEqual(compute_source_fingerprint(deployed), expected)
            self.assertEqual(run(api, dict, sources), ("VERIFY_OK", 2))
            self.assertFalse(api.calls)
            self.assertEqual(remote_blobs(), before)
            self.assertEqual(run(api, dict, sources, True), ("PUBLISH_OK", 2))
            self.assertEqual(len(api.calls), 1)
            self.assertEqual({op["path_in_repo"] for op in api.calls[0]["operations"]},
                             {"subtitle_quality.py", "resume_store.py"})
            self.assertEqual(compute_source_fingerprint(deployed), expected)
            after = remote_blobs()
            for name in (*PRIVATE, "unmanaged.txt"):
                self.assertEqual(after[name], before[name])
            self.assertEqual(run(api, dict, sources, True), ("NO_CHANGES", 0))
            self.assertEqual(len(api.calls), 1)

            # Private or unmanaged changes cannot affect the source fingerprint.
            (deployed / PRIVATE[0]).write_bytes(b"changed synthetic private fixture")
            self.assertEqual(compute_source_fingerprint(deployed), expected)
            for name in ("zero_gpu.py", "subtitle_quality.py", "requirements-opus.txt",
                         "resume_store.py", "Dockerfile"):
                path = deployed / name
                original = path.read_bytes()
                path.write_bytes(original + b"\n# synthetic drift\n")
                self.assertNotEqual(compute_source_fingerprint(deployed), expected)
                path.write_bytes(original)
            self.assertEqual(compute_source_fingerprint(deployed), expected)
