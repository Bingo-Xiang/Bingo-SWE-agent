"""Pinned input data and small local I/O helpers."""

import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import uuid
from pathlib import Path

import pyarrow.parquet as pq
import requests

HERE = Path(__file__).resolve().parent
DATASET = "SWE-bench/SWE-bench_Verified"
REV = "78f471bf655a3137b2e8a75af1501690ec009ec3"
DIGEST = "030cfd7f2a704c4c0226e7f104c725a3b41230b1d3517f9c915ad7ea5be3fa25"
HARNESS = "5.0.2"


def path(value: str) -> Path:
    if os.name != "nt" and re.match(r"^[A-Za-z]:[\\/]", value):
        value = "/mnt/" + value[0].lower() + value[2:].replace("\\", "/")
    elif os.name == "nt" and re.match("^/mnt/[a-z]/", value):
        value = value[5] + ":" + value[6:]
    return Path(value).expanduser().resolve()


def write(file: Path, data: str) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    tmp = file.with_name(file.name + "." + uuid.uuid4().hex + ".tmp")
    tmp.write_bytes(data.encode())
    tmp.replace(file)


def save(file: Path, data) -> None:
    write(file, json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False))


def read(file: Path):
    return json.loads(file.read_bytes())


def scrub(text: str) -> str:
    for name, value in os.environ.items():
        if len(value) >= 6 and re.search("KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH", name, re.I):
            text = text.replace(value, "[redacted]")
    text = re.sub(r"(?is)<(?:think|reasoning)>.*?(?:</(?:think|reasoning)>|$)", "", text)
    return re.sub(
        r"(?i)(?:sk-[\w-]{12,}|gh[pousr]_\w{10,}|github_pat_\w+|https?://[^/\s]+:[^/\s]+@|(?:bearer\s+|(?:api[_-]?key|password|token|secret)[\"']?\s*[:=]\s*[\"']?)[^\s\"',;]+)",
        "[redacted]",
        text,
    )


def invoke(cmd: list, timeout: int = 30, **kw) -> str:
    result = subprocess.run(cmd, capture_output=True, timeout=timeout, **kw)
    if result.returncode:
        raise RuntimeError(
            scrub((result.stderr or result.stdout).decode("utf8", "replace")[-800:]) or f"{cmd[0]} failed"
        )
    return result.stdout.decode("utf8")


def harness(root: Path) -> str:
    exe = root / "harness" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(exe) if exe.exists() else sys.executable


def disk(root: Path) -> float:
    while not root.exists():
        if root.parent == root:
            raise ValueError("Storage volume unavailable")
        root = root.parent
    return round(shutil.disk_usage(root).free / 2**30, 2)


def doctor(cfg: dict) -> dict:
    root = path(cfg["root"])
    info = {"python": sys.version.split()[0], "storage": str(root), "free_gib": disk(root), "errors": []}
    if info["free_gib"] < cfg["min_free_gb"]:
        info["errors"].append("Insufficient storage")
    if os.name == "nt":
        try:
            p = subprocess.run(["wsl", "--status"], capture_output=True, timeout=10)
            info["wsl"] = (p.stdout + p.stderr).decode("utf-16le", "replace").strip()
        except (OSError, subprocess.TimeoutExpired):
            info["wsl"] = None
        settings = Path(os.getenv("APPDATA", "")) / "Docker" / "settings-store.json"
        info["desktop_data"] = None
        if settings.is_file():
            try:
                info["desktop_data"] = read(settings).get("DataFolder")
            except (OSError, ValueError):
                pass
        data = Path(os.getenv("LOCALAPPDATA", "")) / "Docker/wsl/disk/docker_data.vhdx"
        if data.is_file():
            info["desktop_data"] = str(data.resolve())
            if disk(data.resolve().parent) < cfg["min_free_gb"]:
                info["errors"].append("Insufficient Docker disk space")
    try:
        info["docker"] = invoke(["docker", "info", "--format", "{{.OSType}} {{.DockerRootDir}}"]).strip()
        if not info["docker"].startswith("linux "):
            info["errors"].append("Linux Docker Engine required")
    except (OSError, RuntimeError, subprocess.TimeoutExpired) as e:
        info["errors"].append("Docker: " + str(e))
    try:
        info["swebench"] = invoke(
            [harness(root), "-c", "import importlib.metadata as m; print(m.version('swebench'))"]
        ).strip()
        if info["swebench"] != HARNESS:
            info["errors"].append("Require swebench==" + HARNESS)
    except (OSError, RuntimeError, subprocess.TimeoutExpired):
        info["errors"].append("Install evaluation/requirements.txt in harness venv")
    return info


def dataset(root: Path, mode: str, download: bool = False) -> list[dict]:
    file = root / "test.parquet"
    if not file.exists() and download:
        r = requests.get(
            f"https://huggingface.co/datasets/{DATASET}/resolve/{REV}/data/test-00000-of-00001.parquet", timeout=90
        )
        r.raise_for_status()
        if hashlib.sha256(r.content).hexdigest() != DIGEST:
            raise ValueError("Unexpected download")
        root.mkdir(parents=True, exist_ok=True)
        file.write_bytes(r.content)
    if not file.exists():
        raise ValueError("Run init first")
    if hashlib.sha256(file.read_bytes()).hexdigest() != DIGEST:
        raise ValueError("Dataset checksum mismatch")
    manifest = read(HERE / (mode + ".json"))
    if len(manifest) != {"smoke": 1, "quick": 5}[mode] or (
        mode == "quick" and manifest[:1] != read(HERE / "smoke.json")
    ):
        raise ValueError("Invalid nested subsets")
    rows = pq.read_table(file, filters=[("instance_id", "in", [t["instance_id"] for t in manifest])]).to_pylist()
    index = {r["instance_id"]: r for r in rows}
    required = {"instance_id", "image", "repo", "base_commit", "difficulty"}
    if len(index) != len(manifest) or any(
        set(t) != required or any(index[t["instance_id"]][k] != v for k, v in t.items()) for t in manifest
    ):
        raise ValueError("Manifest mismatch")
    return [index[t["instance_id"]] for t in manifest]
