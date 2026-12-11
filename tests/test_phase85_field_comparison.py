"""Field comparison uses measurements, not invented baseline or quality."""
import json
from pathlib import Path
import subprocess
import sys
from unittest import TestCase

from tools.compare_field_runs import compare


def run(elapsed, condition="cold", outcome="ok", **extra):
    return dict(condition=condition, outcome=outcome, elapsed=elapsed, **extra)


class FieldComparisonTests(TestCase):
    def test_median_range_failures_and_separate_cache_groups(self):
        result = compare({"comparable": True,
                          "baseline": [run(100),run(90),run(110),run(1,"warm"),
                                       run(3,outcome="failed")],
                          "candidate": [run(80),run(70),run(90),run(2,"warm"),
                                        run(4,outcome="partial")]})
        cold = result["conditions"]["cold"]
        self.assertEqual(cold["baseline"]["metrics"]["elapsed"],
                         {"n":3,"median":100,"min":90,"max":110})
        self.assertEqual(cold["baseline"]["failed"],1)
        self.assertEqual(cold["candidate"]["partial"],1)
        self.assertEqual(cold["median_reduction_percent"]["elapsed"],20)
        self.assertEqual(result["conditions"]["warm"]["median_reduction_percent"],{})
        self.assertFalse(result["automatic_acceptance"])

    def test_rtf_and_review_are_not_inferred_from_speed(self):
        before = [run(100, audio_seconds=120, transcribe=60)]*3
        after = [run(50, audio_seconds=120, transcribe=30,
                     review={"meaning":"fail","timing":"pass"})]*3
        result = compare({"comparable":True,"baseline":before,"candidate":after})
        cold = result["conditions"]["cold"]
        self.assertEqual(cold["median_reduction_percent"]["rtf"],50)
        self.assertEqual(cold["candidate"]["human_review"]["meaning"]["fail"],3)
        self.assertEqual(cold["candidate"]["human_review"]["coverage"]["unknown"],3)
        self.assertFalse(result["automatic_acceptance"])

    def test_missing_metrics_and_unknown_conditions_have_no_claim(self):
        rows = [run(None,"unknown",transcribe=1,audio_seconds=10)]*3
        result = compare({"comparable":True,"baseline":rows,"candidate":rows})
        unknown = result["conditions"]["unknown"]
        self.assertEqual(unknown["median_reduction_percent"],{})
        self.assertEqual(unknown["baseline"]["metrics"]["elapsed"],{"n":0})
        self.assertEqual(unknown["baseline"]["metrics"]["rtf"],{"n":0})

    def test_invalid_or_noncomparable_data_rejected(self):
        for rows in ([run(float("nan"))],[run(-1)],[run(1,url="private")],
                     [run(1,review={"meaning":"private text"})],[run(True)],
                     [run(1,bytes=1.5)],[run(1,audio_seconds=0)]):
            with self.assertRaises(ValueError):
                compare({"comparable":True,"baseline":rows,"candidate":[run(2)]})
        with self.assertRaises(ValueError):
            compare({"comparable":False,"baseline":[run(1)],"candidate":[run(2)]})

    def test_nonfinite_reduction_is_explicitly_unavailable(self):
        baseline = [run(5e-324, audio_seconds=5e-324, transcribe=1)]*3
        candidate = [run(86400, audio_seconds=120, transcribe=30)]*3
        result = compare({"comparable":True,"baseline":baseline,"candidate":candidate})
        cold = result["conditions"]["cold"]
        self.assertEqual(cold["baseline"]["metrics"]["elapsed"]["n"],3)
        self.assertNotIn("elapsed",cold["median_reduction_percent"])
        self.assertEqual(cold["unavailable_reduction_percent"],{"elapsed":"nonfinite"})
        self.assertEqual(cold["baseline"]["metrics"]["rtf"],{"n":0})
        self.assertEqual(cold["candidate"]["metrics"]["rtf"]["median"],0.25)
        json.dumps(result,allow_nan=False)

    def test_cli_rejects_duplicate_keys_without_private_input(self):
        script = Path(__file__).resolve().parents[1]/"tools"/"compare_field_runs.py"
        for raw in (
            '{"comparable":false,"comparable":true,"baseline":[{"condition":"cold","outcome":"ok"}],"candidate":[{"condition":"cold","outcome":"ok"}]}',
            '{"comparable":true,"baseline":[{"condition":"cold","outcome":"ok","elapsed":"private","elapsed":1}],"candidate":[{"condition":"cold","outcome":"ok"}]}',
            '{"comparable":true,"baseline":[{"condition":"cold","outcome":"ok","review":{"meaning":"fail","meaning":"pass"}}],"candidate":[{"condition":"cold","outcome":"ok"}]}',
        ):
            with self.subTest(raw=raw):
                result = subprocess.run([sys.executable,str(script)],input=raw,
                                        capture_output=True,text=True,timeout=15)
                self.assertEqual(result.returncode,2)
                self.assertEqual(result.stdout,"")
                self.assertEqual(result.stderr.strip(),"Invalid or non-comparable measurement input.")

    def test_cli_emits_strict_json_for_extreme_valid_measurements(self):
        script = Path(__file__).resolve().parents[1]/"tools"/"compare_field_runs.py"
        data = {"comparable":True,"baseline":[run(5e-324)]*3,
                "candidate":[run(100)]*3}
        result = subprocess.run([sys.executable,str(script)],input=json.dumps(data),
                                capture_output=True,text=True,timeout=15)
        self.assertEqual(result.returncode,0,result.stderr)
        self.assertEqual(result.stderr,"")
        self.assertEqual(json.loads(result.stdout)["conditions"]["cold"]["unavailable_reduction_percent"],
                         {"elapsed":"nonfinite"})

    def test_download_and_queue_metrics_use_same_successful_attempt(self):
        rows = [run(100, download=90, bytes=90*2**20, queued=30),
                run(50, download=10, bytes=20*2**20, queued=0),
                run(10, download=20, queued=None),
                run(100, outcome="failed", download=99, queued=100)]
        result = compare({"comparable":True,"baseline":rows,"candidate":rows})
        metrics = result["conditions"]["cold"]["baseline"]["metrics"]
        self.assertEqual(metrics["queued"], {"n":2,"median":15,"min":0,"max":30})
        self.assertEqual(metrics["download_share_percent"], {"n":2,"median":55,"min":20,"max":90})
        self.assertEqual(metrics["completed_file_mib_per_second"], {"n":2,"median":1.5,"min":1,"max":2})
        self.assertNotIn("completed_file_mib_per_second",result["conditions"]["cold"]["median_reduction_percent"])

    def test_download_metrics_preserve_missing_and_cache_conditions(self):
        rows = [run(0, download=0, bytes=100),
                run(1, download=5e-324, bytes=2**40),
                run(1, download=None, bytes=10),
                run(20, "warm", download=10, bytes=2**20),
                run(20, "unknown", download=10, bytes=2**20)]
        result = compare({"comparable":True,"baseline":rows,"candidate":rows})
        for condition in ("cold","warm","unknown"):
            metrics = result["conditions"][condition]["baseline"]["metrics"]
            self.assertEqual(metrics["completed_file_mib_per_second"], {"n":0})
        self.assertEqual(result["conditions"]["warm"]["baseline"]["metrics"]["download_share_percent"]["median"],50)
        self.assertEqual(result["conditions"]["unknown"]["median_reduction_percent"],{})
        json.dumps(result,allow_nan=False)

    def test_queue_validation_and_reduction(self):
        baseline = [run(100, queued=20)]*3
        candidate = [run(100, queued=10)]*3
        result = compare({"comparable":True,"baseline":baseline,"candidate":candidate})
        self.assertEqual(result["conditions"]["cold"]["median_reduction_percent"]["queued"],50)
        self.assertEqual(result["conditions"]["cold"]["median_reduction_percent"]["elapsed"],0)
        for invalid in (-1, True, float("inf"), 86401):
            with self.assertRaises(ValueError):
                compare({"comparable":True,"baseline":[run(1,queued=invalid)],"candidate":candidate})

    def test_even_median_of_extreme_finite_rates_stays_finite(self):
        rows = [run(1, download=1e-308, bytes=2**20)]*2
        result = compare({"comparable":True,"baseline":rows,"candidate":rows})
        rate = result["conditions"]["cold"]["baseline"]["metrics"]["completed_file_mib_per_second"]
        self.assertEqual(rate["n"],2)
        self.assertEqual(rate["median"],rate["min"])
        json.dumps(result,allow_nan=False)
