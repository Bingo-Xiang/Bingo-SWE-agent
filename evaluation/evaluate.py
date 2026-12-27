"""CLI for the two pinned Bingo SWE-bench Verified suites."""

import argparse
import json
import os
import re
import signal
import sys
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event

import yaml
from common import DATASET, DIGEST, HARNESS, HERE, REV, dataset, disk, doctor, invoke, path, read, save, scrub, write
from dotenv import load_dotenv
from execution import events, grade, prediction
from filelock import FileLock
from metrics import counts, measure
from report import compare, generate, history


def case(task: dict, run: Path, cfg: dict, stop: Event, predict=prediction, score=grade) -> None:
    iid = task["instance_id"]
    folder = run / iid
    result = folder / "result.json"
    if stop.is_set() or (result.exists() and read(result)["status"] not in {"infra", "cancelled", "pending"}):
        return
    folder.mkdir(exist_ok=True)
    gold = cfg["kind"] == "gold"
    row = dict(
        instance_id=iid,
        repo=task["repo"],
        difficulty=task["difficulty"],
        issue=scrub(task["problem_statement"]),
        status="pending",
    )
    try:
        if disk(run) < cfg["min_free_gb"]:
            raise RuntimeError("Insufficient free space")
        if not gold:
            done = folder / "agent.json"
            if not done.exists():
                attempt = folder / ("attempt-" + uuid.uuid4().hex)
                attempt.mkdir()
                state = predict(task, cfg, attempt, stop)
                save(done, dict(**state, attempt=attempt.name))
            state = read(done)
            attempt = folder / state["attempt"]
            records = events(attempt)
            save_events = "".join(json.dumps(e, ensure_ascii=False) + "\n" for e in records)
            write(folder / "events.jsonl", save_events)
            patch = (attempt / "change.patch").read_bytes().decode()
            write(folder / "change.patch", patch)
            row.update(**state, **measure(records, cfg["agent"]["pricing"]), patch=bool(patch.strip()))
            if state["exit"] != "Submitted":
                row["reason"] = state.get("error", state["exit"])
            write(
                folder / "prediction.jsonl",
                json.dumps(dict(instance_id=iid, model_patch=patch, model_name_or_path="Bingo")) + "\n",
            )
        if stop.is_set():
            raise InterruptedError
        data = score(task, cfg, folder, stop, gold)
        row["official"] = data
        if data.get("empty"):
            row.update(status="empty", resolved=False, reason=row.get("reason", "Empty patch"))
            return
        if gold and not data["resolved"]:
            raise RuntimeError("Gold baseline failed, see official test results")
        if data.get("infra_failure"):
            raise RuntimeError(data.get("infra_failure_reason") or "Harness infrastructure")
        row["f2p"], row["f2p_n"] = counts(data, "FAIL_TO_PASS")
        row["p2p"], row["p2p_n"] = counts(data, "PASS_TO_PASS")
        row.update(
            resolved=data["resolved"],
            applied=data.get("patch_successfully_applied"),
            status="resolved" if data["resolved"] else "failed",
        )
        if not data["resolved"]:
            row.setdefault("reason", data.get("reason", "Unresolved"))
    except InterruptedError:
        row.update(status="cancelled", reason="Cancelled")
    except Exception as exc:
        row.update(status="infra", reason=scrub(f"{type(exc).__name__}: {exc}")[:800])
    finally:
        save(result, row)
        print(iid, row["status"], flush=True)


def execute(run: Path, cfg: dict, tasks: list, stop: Event, predict=prediction, score=grade) -> dict:
    with FileLock(str(run / "active.lock"), timeout=0):
        with ThreadPoolExecutor(max_workers=cfg["workers"]) as pool:
            futures = [pool.submit(case, t, run, cfg, stop, predict, score) for t in tasks]
            for future in futures:
                future.result()
        return generate(run)


def create(root: Path, cfg: dict, tasks: list, version: str) -> Path:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    run = root / "results" / (stamp + "-" + uuid.uuid4().hex[:10])
    run.mkdir(parents=True)
    budget = dict(
        agent=cfg["agent"], workers=cfg["workers"], timeout=cfg["harness_timeout"], revision=REV, harness=HARNESS
    )
    save(
        run / "metadata.json",
        dict(
            id=run.name,
            kind=cfg["kind"],
            mode=cfg["mode"],
            version=version,
            dataset=DATASET,
            digest=DIGEST,
            budget=budget,
            ids=[t["instance_id"] for t in tasks],
        ),
    )
    write(run / "config.yaml", yaml.safe_dump(cfg, allow_unicode=True))
    return run


def location(root: Path, rid: str) -> Path:
    if not re.fullmatch(r"\d{8}-\d{6}-[0-9a-f]{10}", rid or ""):
        raise ValueError("Invalid --run-id")
    run = root / "results" / rid
    if run.resolve().parent != (root / "results").resolve() or not (run / "metadata.json").is_file():
        raise ValueError("Unknown run")
    return run


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["doctor", "init", "validate", "run", "resume", "report", "history", "compare", "clean"]
    )
    parser.add_argument("--config", type=Path, default=HERE / "config.yaml")
    parser.add_argument("--mode", choices=["quick", "smoke"])
    for key in ("root", "model", "version", "run-id"):
        parser.add_argument("--" + key)
    parser.add_argument("--runs", nargs=2)
    parser.add_argument("--workers", type=int, choices=[1, 2])
    for key in ("timeout", "max-steps", "max-tokens"):
        parser.add_argument("--" + key, type=int)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    cfg = yaml.safe_load(args.config.read_bytes())
    if "MSWEA_GLOBAL_CONFIG_DIR" in os.environ:
        os.environ["MSWEA_GLOBAL_CONFIG_DIR"] = str(path(os.environ["MSWEA_GLOBAL_CONFIG_DIR"]))
    root = path(args.root or cfg["root"])
    if root.is_relative_to(HERE.parent):
        raise ValueError("Store evaluation data outside the checkout")
    cfg["root"] = str(root)
    action = args.action
    if action == "doctor":
        info = doctor(cfg)
        print(json.dumps(info, ensure_ascii=False, indent=2))
        return int(bool(info["errors"]))
    if action == "init":
        for mode in ("smoke", "quick"):
            print(mode, [t["instance_id"] for t in dataset(root, mode, True)])
        return 0
    if action == "clean":
        if not args.dry_run:
            raise ValueError("Only --dry-run is supported. Containers are automatically removed.")
        print(invoke(["docker", "ps", "-a", "--filter", "label=bingo.eval=1"]))
        return 0
    if action == "history":
        for item in history(root / "results"):
            print(
                item["id"],
                item["kind"],
                item["mode"],
                item["version"],
                item["metrics"]["resolved_rate"],
                "infra",
                item["metrics"]["infrastructure"],
            )
        return 0
    if action == "compare":
        if not args.runs:
            raise ValueError("Specify --runs ID1 ID2")
        print(json.dumps(compare(*(read(location(root, rid) / "metadata.json") for rid in args.runs)), indent=2))
        return 0
    if action == "report":
        print(generate(location(root, args.run_id)))
        return 0
    load_dotenv(Path(os.getenv("MSWEA_GLOBAL_CONFIG_DIR", HERE.parent / ".mini-config")) / ".env")
    if action == "resume":
        run = location(root, args.run_id)
        cfg = yaml.safe_load((run / "config.yaml").read_bytes())
        meta = read(run / "metadata.json")
        if meta["kind"] not in ("gold", "agent") or meta["digest"] != DIGEST or meta["budget"]["harness"] != HARNESS:
            raise ValueError("Run incompatible")
        cfg["root"] = str(root)
    else:
        cfg["kind"] = "gold" if action == "validate" else "agent"
        cfg["mode"] = "smoke" if action == "validate" else args.mode or cfg["mode"]
        cfg["workers"] = args.workers or cfg["workers"]
        for key in ("model", "timeout", "max_steps", "max_tokens"):
            if getattr(args, key) is not None:
                cfg["agent"][key] = getattr(args, key)
        if cfg["kind"] == "agent":
            cfg["agent"]["model"] = cfg["agent"]["model"] or os.getenv("MSWEA_MODEL_NAME")
    if cfg["mode"] not in ("smoke", "quick") or cfg["workers"] not in (1, 2):
        raise ValueError("Invalid mode/workers")
    if min(cfg["agent"][k] for k in ("timeout", "max_tokens", "max_steps")) <= 0 or cfg["harness_timeout"] <= 0:
        raise ValueError("Invalid limits")
    price = cfg["agent"]["pricing"]
    if (
        set(price) != {"input", "output", "cached"}
        or (price["input"] is None) != (price["output"] is None)
        or any(v is not None and (not isinstance(v, (int, float)) or v < 0) for v in price.values())
    ):
        raise ValueError("Invalid pricing configuration")
    if cfg["kind"] == "agent" and not cfg["agent"]["model"]:
        raise ValueError("Missing model configuration")
    serialized = json.dumps(cfg)
    if scrub(serialized) != serialized or re.search(
        r'"[^"]*(api.?key|password|credential|secret|access.token|authorization)[^"]*"\s*:', serialized, re.I
    ):
        raise ValueError("Credentials may only be provided through the environment")
    info = doctor(cfg)
    if info["errors"]:
        raise RuntimeError(info["errors"])
    tasks = dataset(root, cfg["mode"])
    if action == "resume" and (
        meta["ids"] != [t["instance_id"] for t in tasks]
        or meta["kind"] != cfg["kind"]
        or meta["budget"]["agent"] != cfg["agent"]
        or meta["budget"]["workers"] != cfg["workers"]
        or meta["budget"]["timeout"] != cfg["harness_timeout"]
    ):
        raise ValueError("Run task or budget mismatch")
    if action != "resume":
        version = args.version or invoke(["git", "rev-parse", "--short", "HEAD"], cwd=HERE).strip()
        run = create(root, cfg, tasks, scrub(version))
    print(run, flush=True)
    stop = Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    metrics = execute(run, cfg, tasks, stop)
    print(json.dumps(metrics, ensure_ascii=False), run / "report.html")
    if stop.is_set():
        return 130
    return int(bool(metrics["infrastructure"]) or (cfg["kind"] == "gold" and not metrics["resolved"]))


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as error:
        print(scrub(str(error)), file=sys.stderr)
        sys.exit(2)
