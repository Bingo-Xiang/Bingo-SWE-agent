"""Reproduce the committed manifests explicitly, never resample during evaluation."""

import json
import random
import sys
from pathlib import Path

import pyarrow.parquet as pq

STRATA = [
    ("psf/requests", "<15 min fix"),
    ("django/django", "15 min - 1 hour"),
    ("sympy/sympy", "1-4 hours"),
    ("pytest-dev/pytest", "<15 min fix"),
    ("scikit-learn/scikit-learn", "15 min - 1 hour"),
]


def sample(path: Path) -> list[dict]:
    rows = pq.read_table(path, columns=["instance_id", "repo", "difficulty", "base_commit", "image"]).to_pylist()
    rng = random.Random(42)
    selected = [
        rng.choice(sorted([r for r in rows if (r["repo"], r["difficulty"]) == pair], key=lambda r: r["instance_id"]))
        for pair in [*STRATA, ("sphinx-doc/sphinx", "<15 min fix")]
    ]
    # Requests-5414 failed four network timeout P2P tests even with gold on Docker Desktop.
    return [selected[i] for i in (3, 1, 2, 5, 4)]


if __name__ == "__main__":
    tasks = sample(Path(sys.argv[1]))
    for name, n in [("smoke", 1), ("quick", 5)]:
        Path(__file__).with_name(name + ".json").write_text(json.dumps(tasks[:n], indent=2) + "\n", encoding="utf8")
