"""Offline tests for the future additive-dispatch qualification contract."""
from unittest import TestCase
from unittest.mock import patch

from media_qualification import (
    Adapter, MissingControl, QualificationFailure, qualification_status,
    require_qualified_adapter,
)
from runtime_safety import FINGERPRINT_FILES
from tools.publish_space import MANAGED


class AdapterQualificationTests(TestCase):
    def test_all_candidates_explicitly_unqualified(self):
        for adapter in Adapter:
            with self.subTest(adapter=adapter):
                status = qualification_status(adapter)
                self.assertEqual(status["adapter"], adapter.value)
                self.assertIs(status["qualified"], False)
                self.assertTrue(status["missing_controls"])
                self.assertTrue(all(value in {c.value for c in MissingControl}
                                    for value in status["missing_controls"]))
                with self.assertRaisesRegex(QualificationFailure, "^adapter_unqualified$"):
                    require_qualified_adapter(adapter)

    def test_network_and_process_controls_not_claimed(self):
        def missing(adapter):
            return set(qualification_status(adapter)["missing_controls"])

        self.assertIn("controlled_egress", missing(Adapter.HTTPS_METADATA))
        self.assertIn("resolver_egress", missing(Adapter.SYSTEM_DNS))
        self.assertIn("process_isolation", missing(Adapter.SYSTEM_DNS))
        self.assertIn("process_isolation", missing(Adapter.LOCAL_PCM))
        self.assertIn("provider_authorization", missing(Adapter.HLS_REFERENCES))
        self.assertIn("artifact_validation", missing(Adapter.CAPTION_ARCHIVE))
        self.assertIn("storage_isolation", missing(Adapter.OWNED_WORKSPACE))

    def test_unknown_and_untyped_inputs_are_denied_without_echo(self):
        for value in (None, True, 1, {}, "https_metadata", "private-fixture-path"):
            for operation in (qualification_status, require_qualified_adapter):
                with self.subTest(value_type=type(value).__name__, operation=operation.__name__):
                    with self.assertRaises(QualificationFailure) as caught:
                        operation(value)
                    self.assertEqual(str(caught.exception), "adapter_unqualified")

    def test_diagnostics_cannot_mutate_gate(self):
        status = qualification_status(Adapter.LOCAL_PCM)
        status["qualified"] = True
        status["missing_controls"] = ()
        self.assertFalse(qualification_status(Adapter.LOCAL_PCM)["qualified"])
        self.assertIn("process_isolation",
                      qualification_status(Adapter.LOCAL_PCM)["missing_controls"])
        with self.assertRaises(QualificationFailure):
            require_qualified_adapter(Adapter.LOCAL_PCM)

    def test_configuration_cannot_override_missing_controls(self):
        with patch.dict("os.environ", {"SUBOT_ENABLE_NEW_ADAPTERS": "1",
                                       "SUBOT_ADAPTER_QUALIFIED": "true"}):
            for adapter in Adapter:
                with self.assertRaises(QualificationFailure):
                    require_qualified_adapter(adapter)

    def test_manifest(self):
        self.assertIn("media_qualification.py", FINGERPRINT_FILES)
        self.assertIn("media_qualification.py", MANAGED)
