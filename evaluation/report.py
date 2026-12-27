import csv
import io
import json
from pathlib import Path

from common import HERE, read, save, write
from execution import events
from metrics import summary

FIELDS = "instance_id repo difficulty status resolved f2p f2p_n p2p p2p_n steps calls tokens duration cost exit reason".split()


def history(root: Path) -> list:
    return [
        dict(read(p), metrics=read(p.parent / "metrics.json"))
        for p in sorted(root.glob("*/metadata.json"))
        if (p.parent / "metrics.json").exists()
    ]


def compare(a: dict, b: dict) -> dict:
    if (
        a["kind"] != b["kind"]
        or a["kind"] == "gold"
        or a["budget"] != b["budget"]
        or sorted(a["ids"]) != sorted(b["ids"])
    ):
        raise ValueError("Incompatible task set, run type or budget")
    if any(len(r["outcomes"]) != len(r["ids"]) or r["metrics"]["infrastructure"] for r in (a, b)):
        raise ValueError("Incomplete run or infrastructure error")
    before = {k for k, v in a["outcomes"].items() if v}
    after = {k for k, v in b["outcomes"].items() if v}
    delta = {}
    for k in ("resolved_rate", "tokens", "duration", "cost"):
        x, y = a["metrics"][k], b["metrics"][k]
        delta[k] = y - x if x is not None and y is not None else None
    return dict(
        delta=delta,
        gained=sorted(after - before),
        lost=sorted(before - after),
        both_failed=sorted(set(a["ids"]) - before - after),
    )


def generate(run: Path) -> dict:
    meta = read(run / "metadata.json")
    rows = []
    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=FIELDS, extrasaction="ignore")
    writer.writeheader()
    predictions = ""
    for iid in meta["ids"]:
        folder = run / iid
        row = (
            read(folder / "result.json")
            if (folder / "result.json").exists()
            else dict(instance_id=iid, status="pending")
        )
        if (folder / "prediction.jsonl").exists():
            predictions += (folder / "prediction.jsonl").read_text(encoding="utf8")
        writer.writerow(
            {
                k: ("'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v)
                for k, v in row.items()
            }
        )
        row["events"] = events(folder)
        if (folder / "change.patch").exists():
            row["diff"] = (folder / "change.patch").read_text(encoding="utf8")
        rows.append(row)
    metrics = summary(rows)
    if meta["kind"] == "gold":
        metrics["pass_at_1"] = None
    write(run / "summary.csv", "\ufeff" + output.getvalue())
    write(run / "predictions.jsonl", predictions)
    save(run / "metrics.json", metrics)
    meta["outcomes"] = {r["instance_id"]: r["resolved"] for r in rows if r.get("resolved") is not None}
    meta["metrics"] = metrics
    save(run / "metadata.json", meta)
    trend = [
        r
        for r in history(run.parent)
        if r["kind"] == meta["kind"]
        and r["ids"] == meta["ids"]
        and r["budget"] == meta["budget"]
        and len(r["outcomes"]) == len(meta["ids"])
        and not r["metrics"]["infrastructure"]
    ]
    previous = [r for r in trend if r["id"] < meta["id"]]
    comparison = None
    if previous and meta["kind"] == "agent" and any(t["id"] == meta["id"] for t in trend):
        comparison = dict(previous=previous[-1]["id"], **compare(previous[-1], meta))
    payload = json.dumps(
        dict(meta=meta, rows=rows, m=metrics, trend=trend, comparison=comparison), ensure_ascii=False
    ).replace("<", r"\u003c")
    write(run / "report.html", (HERE / "report.html").read_text(encoding="utf8").replace("__DATA__", payload))
    return metrics
