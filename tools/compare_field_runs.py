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
METRICS = ("elapsed", "download", "transcribe", "translate", "send", "bytes", "queued")
REVIEWS = ("meaning", "timing", "coverage")
CONDITIONS = ("cold", "warm", "unknown")
OUTCOMES = ("ok", "failed", "partial")


def _number(value, limit):
    return type(value) in (int, float) and 0 <= value <= limit and math.isfinite(value)


def _summary(values):
    if not values:
        return {"n": 0}
    median = statistics.median(values)
    if not math.isfinite(median):
        # The mean of two individually finite nonnegative values may overflow.
        low, high = statistics.median_low(values), statistics.median_high(values)
        median = low + (high - low) / 2
    return {"n": len(values), "median": median,
            "min": min(values), "max": max(values)}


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
    ratios = []
    if condition == "cold":
        for run in successful:
            if run.get("transcribe") is not None and run.get("audio_seconds") is not None:
                ratio = run["transcribe"] / run["audio_seconds"]
                if math.isfinite(ratio) and ratio <= 86400:
                    ratios.append(ratio)
    metrics["rtf"] = _summary(ratios)
    # Use paired measurements from the same successful attempt; queue time is
    # excluded from active elapsed. File size is not network traffic.
    shares, rates = [], []
    for run in successful:
        elapsed, download, size = (run.get(k) for k in ("elapsed", "download", "bytes"))
        if elapsed is not None and elapsed > 0 and download is not None and download <= elapsed:
            shares.append(100 * (download / elapsed))
        if condition == "cold" and download is not None and download > 0 and size is not None and size > 0:
            rate = (size / 2**20) / download
            if math.isfinite(rate):
                rates.append(rate)
    metrics["download_share_percent"] = _summary(shares)
    metrics["completed_file_mib_per_second"] = _summary(rates)
    # Only sum waiting and active time from the same measured attempt.
    metrics["total_job_seconds"] = _summary([
        r["queued"] + r["elapsed"] for r in successful
        if r.get("queued") is not None and r.get("elapsed") is not None
    ])
    # Separate complete human review from isolated per-criterion counts.
    reviewed = {"all_pass": 0, "any_fail": 0, "incomplete": 0}
    for run in successful:
        states = [run.get("review", {}).get(k, "unknown") for k in REVIEWS]
        key = ("any_fail" if "fail" in states else
               "all_pass" if all(v == "pass" for v in states) else "incomplete")
        reviewed[key] += 1
    reviews = {k: {state: sum(r.get("review", {}).get(k, "unknown") == state
                             for r in successful)
                   for state in ("pass", "fail", "unknown")} for k in REVIEWS}
    return {"attempts": len(selected), "ok": len(successful),
            "failed": sum(r["outcome"] == "failed" for r in selected),
            "partial": sum(r["outcome"] == "partial" for r in selected),
            "metrics": metrics, "human_review": reviews,
            "combined_human_review": reviewed}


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
        unavailable = {}
        if condition != "unknown":
            for metric in (*METRICS, "rtf", "total_job_seconds"):
                a, b = before["metrics"][metric], after["metrics"][metric]
                # Never substitute missing metrics with zero; require three
                # measured successful runs on each side and a positive baseline.
                if a["n"] >= 3 and b["n"] >= 3 and a["median"] > 0:
                    reduction = 100 * (a["median"] - b["median"]) / a["median"]
                    if math.isfinite(reduction):
                        changes[metric] = round(reduction, 3)
                    else:
                        unavailable[metric] = "nonfinite"
        result[condition] = {"baseline": before, "candidate": after,
                             "median_reduction_percent": changes,
                             "unavailable_reduction_percent": unavailable}
    return {"conditions": result, "automatic_acceptance": False}


def _unique_object(pairs):
    """Reject ambiguous duplicate JSON keys rather than silently taking the last."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate measurement key")
        result[key] = value
    return result


def main():
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT + 1)
        if len(raw) > MAX_INPUT:
            raise ValueError("Input too large")
        result = compare(json.loads(raw, object_pairs_hook=_unique_object))
        rendered = json.dumps(result, ensure_ascii=True, allow_nan=False, indent=2)
    except (ValueError, TypeError, UnicodeError, OverflowError, RecursionError):
        print("Invalid or non-comparable measurement input.", file=sys.stderr)
        return 2
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
