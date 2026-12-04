from pathlib import Path
from types import SimpleNamespace
import unittest

from tools.publish_space import MANAGED, PRIVATE, NEW_SEARCH_FILES, blob_id, load_sources, plan_changes, run

class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.sources = {name: name.encode() for name in MANAGED}
        self.remote = {name: blob_id(data) for name, data in self.sources.items()}
        self.remote.update({name: "private-blob" for name in PRIVATE})
        self.remote[".gitignore"] = "other-blob"

    def test_real_sources_manifest(self):
        self.assertEqual(set(load_sources()), set(MANAGED))
        self.assertFalse(set(MANAGED) & set(PRIVATE))
        self.assertNotIn(".gitignore", MANAGED)

    def test_no_differences(self):
        self.assertEqual(plan_changes(self.sources, self.remote), [])

    def test_single_change(self):
        self.sources["app.py"] = b"new"
        self.assertEqual(plan_changes(self.sources, self.remote), ["app.py"])

    def test_private_file_missing(self):
        del self.remote[PRIVATE[0]]
        with self.assertRaises(ValueError):
            plan_changes(self.sources, self.remote)

    def test_remote_managed_file_missing(self):
        del self.remote["app.py"]
        with self.assertRaises(ValueError):
            plan_changes(self.sources, self.remote)

    def test_first_search_deployment_adds_only_reviewed_new_files(self):
        for name in NEW_SEARCH_FILES:
            del self.remote[name]
        self.assertEqual(plan_changes(self.sources, self.remote), list(NEW_SEARCH_FILES))
        api = self.fake_api()
        self.assertEqual(run(api, dict, self.sources, True), ("PUBLISH_OK", len(NEW_SEARCH_FILES)))
        self.assertEqual([op["path_in_repo"] for op in api.calls[0]["operations"]], list(NEW_SEARCH_FILES))
        self.assertEqual(api.remote[PRIVATE[0]], "private-blob")

    def test_new_remote_file_with_invalid_blob_refused(self):
        self.remote[NEW_SEARCH_FILES[0]] = None
        with self.assertRaises(ValueError):
            plan_changes(self.sources, self.remote)

    def test_unapproved_source(self):
        self.sources[PRIVATE[0]] = b"synthetic"
        with self.assertRaises(ValueError):
            plan_changes(self.sources, self.remote)

    def fake_api(self, private=True, alter_private=False):
        outer = self
        class API:
            def __init__(self):
                self.remote = dict(outer.remote)
                self.calls = []
            def repo_info(self, repo, **kwargs):
                return SimpleNamespace(private=private, sha="base", siblings=[
                    SimpleNamespace(rfilename=name, blob_id=oid) for name, oid in self.remote.items()
                ])
            def create_commit(self, **kwargs):
                self.calls.append(kwargs)
                for item in kwargs["operations"]:
                    self.remote[item["path_in_repo"]] = blob_id(item["path_or_fileobj"])
                if alter_private:
                    self.remote[PRIVATE[0]] = "unexpected"
                return SimpleNamespace(oid="next")
        return API()

    def test_verify_never_writes(self):
        api = self.fake_api()
        self.sources["app.py"] = b"new"
        self.assertEqual(run(api, dict, self.sources), ("VERIFY_OK", 1))
        self.assertFalse(api.calls)

    def test_apply_preserves_private(self):
        api = self.fake_api()
        self.sources["app.py"] = b"new"
        self.assertEqual(run(api, dict, self.sources, True), ("PUBLISH_OK", 1))
        self.assertEqual(api.calls[0]["parent_commit"], "base")
        self.assertEqual([x["path_in_repo"] for x in api.calls[0]["operations"]], ["app.py"])
        self.assertEqual(api.remote[PRIVATE[0]], "private-blob")

    def test_public_target_refused(self):
        api = self.fake_api(private=False)
        with self.assertRaises(ValueError):
            run(api, dict, self.sources, True)
        self.assertFalse(api.calls)

    def test_noop_apply(self):
        api = self.fake_api()
        self.assertEqual(run(api, dict, self.sources, True), ("NO_CHANGES", 0))
        self.assertFalse(api.calls)

    def test_postcommit_check(self):
        api = self.fake_api(alter_private=True)
        self.sources["app.py"] = b"new"
        with self.assertRaises(ValueError):
            run(api, dict, self.sources, True)

if __name__ == "__main__":
    unittest.main()
