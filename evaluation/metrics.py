"""Aggregate only observed data. Official reports are the sole source of test outcomes."""

from math import ceil
from statistics import median


def ratio(n, d):
    return n / d if d else None


def total(values):
    return sum(values) if values and None not in values else None


def counts(report: dict, key: str) -> tuple:
    group = report.get("tests_status", {}).get(key)
    if not group:
        return None, None
    passed = len(group["success"])
    return passed, passed + len(group["failure"])


def price_usage(stats: dict, price: dict) -> float | None:
    if price.get("input") is not None and price.get("output") is not None:
        if (
            stats["input"] is not None
            and stats["output"] is not None
            and (price["cached"] is None or stats["cached"] is not None)
        ):
            discount = 0 if price["cached"] is None else stats["cached"] * (price["input"] - price["cached"])
            return (stats["input"] * price["input"] + stats["output"] * price["output"] - discount) / 1e6
        return None
    return stats.get("cost")


def measure(events: list, price: dict) -> dict:
    replies = [e for e in events if e["kind"] == "response"]
    steps = sum(e["kind"] == "step" for e in events)
    complete = len(replies) == steps
    stats = {
        k: total([e.get(k) for e in replies]) if complete else None
        for k in ("input", "output", "cached", "tokens", "cost")
    }
    stats["cost"] = price_usage(stats, price)
    calls = sum(e["kind"] == "call" for e in events)
    results = [e["code"] for e in events if e["kind"] == "result"]
    errors = sum(code != 0 for code in results)
    return dict(
        **stats,
        steps=steps,
        calls=calls,
        results=len(results),
        errors=errors,
        invalid=sum(e["invalid"] for e in replies),
        responses=len(replies),
        compressions=replies[-1]["compressions"] if replies else None,
    )


def summary(rows: list[dict]) -> dict:
    n = len(rows)
    ok = sum(r.get("resolved") is True for r in rows)
    valid = [r for r in rows if r.get("resolved") is not None and r["status"] != "infra"]
    runs = [r for r in rows if "exit" in r]

    def add(k):
        return sum(r.get(k) or 0 for r in runs)

    def rate(code):
        return ratio(sum(r["exit"] in code for r in runs), len(runs))

    timings = sorted(r["duration"] for r in runs)
    submitted = [r for r in valid if r.get("exit") == "Submitted"]
    errors = [r for r in valid if r.get("errors") or r.get("invalid")]
    patches = [r for r in rows if r.get("patch")]
    reg = [r for r in valid if r.get("p2p_n")]
    s = dict(
        tasks=n,
        resolved=ok,
        resolved_rate=ratio(ok, n),
        evaluated=len(valid),
        infrastructure=sum(r["status"] == "infra" for r in rows),
        failed=sum(r["status"] in {"failed", "empty"} for r in rows),
        pass_at_1=ratio(ok, n) if len(runs) == len(valid) == n else None,
        pass_at_3=None,
        patch_apply_rate=ratio(total([r.get("applied") for r in patches]), len(patches))
        if patches and all(r.get("applied") is not None for r in patches)
        else None,
        empty_patch_rate=ratio(sum(r.get("patch") is False for r in rows), n) if runs else None,
        regression_rate=ratio(sum(r["p2p"] < r["p2p_n"] for r in reg), len(reg)),
        tool_success_rate=ratio(add("results") - add("errors"), add("results")),
        tool_error_rate=ratio(add("errors"), add("results")),
        invalid_call_rate=ratio(add("invalid"), add("responses")),
        api_errors=sum(r["exit"] == "APIError" for r in runs) if runs else None,
        retry_count=None,
        infinite_loop_rate=None,
        timeout_rate=rate({"Timeout", "TimeExceeded"}),
        crash_rate=rate({"Crash"}),
        recovery_rate=ratio(sum(r["resolved"] for r in errors), len(errors)),
        false_success_rate=ratio(sum(not r["resolved"] for r in submitted), len(submitted)),
        p50=median(timings) if timings else None,
        p95=timings[ceil(0.95 * len(timings)) - 1] if timings else None,
    )
    for key in ("f2p", "p2p"):
        s[key + "_rate"] = ratio(sum(r.get(key) or 0 for r in valid), sum(r.get(key + "_n") or 0 for r in valid))
    for key in ("steps", "calls", "input", "output", "cached", "tokens", "duration", "cost", "compressions"):
        value = total([r.get(key) for r in runs])
        s[key] = value
        s["average_" + key] = ratio(value, len(runs)) if value is not None else None
        if key in ("tokens", "duration", "cost"):
            s[key + "_per_success"] = ratio(value, ok) if value is not None else None
    return s
