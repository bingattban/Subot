"""Regression coverage for the observed decoder boundary failures."""
import math
from types import SimpleNamespace
from unittest import TestCase
from zero_gpu import pack_pipeline_result, repair_pipeline_boundary, validated_result
from long_audio import chunk_cues, ChunkTimingError

class BoundaryTimingTests(TestCase):
    def test_missing_final_gpu_end_preserves_all_text(self):
        original = {"chunks":[{"text":"first","timestamp":(1,2),"language":"english"},
                              {"text":" last words ","timestamp":(55,None),"language":"english"}]}
        packed = pack_pipeline_result(original,{"english":"en"})
        fixed = repair_pipeline_boundary(packed,60)
        self.assertEqual(fixed["segments"],[[1,2,"first"],[55,60," last words "]])
        self.assertIsNone(packed["segments"][-1][1])
        cues, info = validated_result(fixed,60,"en")
        self.assertEqual(info.language,"en")
        self.assertEqual(cues[-1].text," last words ")

    def test_gpu_end_overshoot_clamped_to_real_samples(self):
        fixed = repair_pipeline_boundary({"language":"en","segments":[[58.2,61.89,"words"]]},60)
        self.assertEqual(fixed["segments"],[[58.2,60,"words"]])

    def test_gpu_rejects_interior_missing_end_and_long_guesses(self):
        for rows in ([[2,None,"a"],[59,60,"b"]],[[30,None,"a"]],[[58,62.1,"a"]],
                     [[None,60,"a"]],[[58,math.inf,"a"]],[[60,61,"a"]],
                     [[58,59,"a"],[57,None,"b"]],[[58,57,"a"]],
                     [[58,61,"a"],[59,60,"b"]]):
            with self.subTest(rows=rows), self.assertRaises(ValueError):
                repair_pipeline_boundary({"language":"en","segments":rows},60)

    def test_gpu_language_mismatch_still_rejected(self):
        with self.assertRaises(ValueError):
            repair_pipeline_boundary({"language":"fr","segments":[[59,None,"mot"]]},60,"en")

    def test_gpu_silent_interval_valid_without_guessing(self):
        result={"language":"","segments":[]}
        self.assertEqual(repair_pipeline_boundary(result,60),result)

    def test_cpu_observed_boundary_drift_preserves_text_without_retry(self):
        segments=[SimpleNamespace(start=1,end=2,text="first"),
                  SimpleNamespace(start=899.89,end=901.89,text="last")]
        self.assertEqual(chunk_cues(iter(segments),900000,900000),
                         [[1000,2000,"first"],[899890,900000,"last"]])

    def test_cpu_gross_or_nonboundary_errors_still_retry(self):
        for a,b in ((899.89,902.1),(897,901.89),(900,901),(math.nan,901)):
            with self.subTest(a=a,b=b), self.assertRaises(ChunkTimingError):
                chunk_cues([SimpleNamespace(start=a,end=b,text="words")],900000,900000)
