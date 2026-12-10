"""Offline paired field comparison; accepts manually verified numeric evidence only.

Run locally: python tools/compare_field_runs.py < private-measurements.json
No bot imports, network, file writes, automatic quality approval or cache clearing.
"""
import json
import math
import statistics
import sys

MAX_INPUT = 256 * 1024
MAX_RUNS = 100
METRICS = ("elapsed", "download", "transcribe", "translate", "send", "bytes")
REVIEWS = ("meaning", "timing", "coverage")
CONDITIONS = ("cold", "warm", "unknown")
OUTCOMES = ("ok", "failed", "partial")


def _number(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def _summary(values):
    return {"n": len(values), "median": statistics.median(values),
            "min": min(values), "max": max(values)} if values else {"n": 0}


def _validate_run(run):
    allowed = {"condition", "outcome", "audio_seconds", "review", *METRICS}
    if (type(run) is not dict or not set(run) <= allowed
            or run.get("condition") not in CONDITIONS
            or run.get("outcome") not in OUTCOMES):
        raise ValueError("Invalid measurement row")
    for key in ("audio_seconds", *METRICS):
        value = run.get(key)
        if value is not None and (not _number(value, 2**40 if key == "bytes" else 86400)
                                  or (key == "bytes" and type(value) is not int)
                                  or (key == "audio_seconds" and value == 0)):
            raise ValueError("Invalid numeric evidence")
    review = run.get("review", {})
    if (type(review) is not dict or not set(review) <= set(REVIEWS)
            or any(value not in ("pass", "fail", "unknown") for value in review.values())):
        raise ValueError("Invalid review evidence")


def _group(runs, condition):
    selected = [r for r in runs if r["condition"] == condition]
    successful = [r for r in selected if r["outcome"] == "ok"]
    metrics = {k: _summary([r[k] for r in successful if r.get(k) is not None])
               for k in METRICS}
    # RTF only for verified cold samples with a measured transcription interval.
    metrics["rtf"] = _summary([r["transcribe"] / r["audio_seconds"] for r in successful
                               if condition == "cold" and r.get("transcribe") is not None
                               and r.get("audio_seconds") is not None
                               and r["transcribe"] / r["audio_seconds"] <= 86400])
    reviews = {k: {state: sum(r.get("review", {}).get(k, "unknown") == state
                             for r in successful)
                   for state in ("pass", "fail", "unknown")} for k in REVIEWS}
    return {"attempts": len(selected), "ok": len(successful),
            "failed": sum(r["outcome"] == "failed" for r in selected),
            "partial": sum(r["outcome"] == "partial" for r in selected),
            "metrics": metrics, "human_review": reviews}


def compare(data):
    """One cohort: same authorized sample and conditions, one intended change.

    Caller attests comparability; the tool cannot verify hardware, cache state,
    source identity, reference quality or whether every attempt was supplied.
    """
    if (type(data) is not dict or set(data) != {"comparable", "baseline", "candidate"}
            or data["comparable"] is not True):
        raise ValueError("Comparable measurements must be explicitly confirmed")
    for side in ("baseline", "candidate"):
        runs = data[side]
        if type(runs) is not list or not 1 <= len(runs) <= MAX_RUNS:
            raise ValueError("Invalid measurement count")
        for run in runs:
            _validate_run(run)
    result = {}
    for condition in CONDITIONS:
        before, after = (_group(data[side], condition) for side in ("baseline", "candidate"))
        changes = {}
        if condition != "unknown":
            for metric in (*METRICS, "rtf"):
                a, b = before["metrics"][metric], after["metrics"][metric]
                # Never substitute missing metrics with zero; require three
                # measured successful runs on each side and a positive baseline.
                if a["n"] >= 3 and b["n"] >= 3 and a["median"] > 0:
                    changes[metric] = round(100 * (a["median"] - b["median"]) / a["median"], 3)
        result[condition] = {"baseline": before, "candidate": after,
                             "median_reduction_percent": changes}
    return {"conditions": result, "automatic_acceptance": False}


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("Input too large")
        result = compare(json.loads(raw))
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        print("Invalid or non-comparable measurement input.", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
