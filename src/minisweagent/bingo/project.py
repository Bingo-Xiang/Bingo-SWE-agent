"""Private project baseline, guarded delivery and local, versioned project memory."""

import json
import re
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from uuid import uuid4

from minisweagent.bingo.delegation import MultiAgentConfig, snapshot, version
from minisweagent.bingo.impact import ImpactIndex
from minisweagent.bingo.workspace import git, names, oid, write_report


def state_dir(root: Path) -> Path:
    directory = root / ".bingo"
    if directory.is_symlink() or directory.resolve() != directory:
        raise ValueError("Runtime output cannot be redirected")
    directory.mkdir(exist_ok=True)
    ignore = directory / ".gitignore"
    if not ignore.exists() and not ignore.is_symlink():
        with ignore.open("x", encoding="utf-8") as stream:
            stream.write("*\n")
    return directory


class ProjectMemory:
    def __init__(self, root: Path):
        self.root = root
        self.path = state_dir(root) / "project.sqlite3"
        if self.path.is_symlink():
            raise ValueError("Unsafe memory path")

    def remember(self, delivery: str, stack: list[str], decisions: list[str], paths: list[str]) -> None:
        def safe(text: str) -> bool:
            return not re.search(
                r"(?i)secret|password|credential|token|api.?key|sk-[\w-]{8,}|github_pat_|ghp_|@|://", text
            )

        data = dict(
            stack=[s for s in stack if safe(s)],
            decisions=[s for s in decisions if safe(s)],
            files={p: version((self.root / p).read_text(encoding="utf-8")) for p in paths if safe(p)},
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS deliveries(id TEXT PRIMARY KEY,created REAL,data TEXT)")
            db.execute("INSERT OR IGNORE INTO deliveries VALUES(?,?,?)", (delivery, time.time(), json.dumps(data)))
            db.execute(
                "DELETE FROM deliveries WHERE id NOT IN (SELECT id FROM deliveries ORDER BY created DESC LIMIT 32)"
            )

    def recall(self, roots: list[Path]) -> list[dict]:
        if not self.path.exists():
            return []
        with closing(sqlite3.connect(self.path)) as db:
            rows = db.execute("SELECT id,data FROM deliveries ORDER BY created DESC LIMIT 6").fetchall()
        results = []
        for key, raw in rows:
            item = json.loads(raw)
            valid = []
            for name, digest in item["files"].items():
                try:
                    text = snapshot(self.root, roots, [name], development=True)[name]
                except (ValueError, OSError):
                    continue
                if version(text.replace("\r\n", "\n")) == digest:
                    valid.append(name)
            if valid and len(valid) == len(item["files"]):
                results.append(dict(delivery=key, stack=item["stack"], decisions=item["decisions"], current=valid))
        return results


class Project:
    def __init__(self, root: Path, config: MultiAgentConfig):
        self.root = root.resolve(strict=True)
        self.config = config
        self.id = uuid4().hex
        self.folder = state_dir(self.root) / ("build-" + self.id[:12])
        self.work = self.folder / "source"
        self.memory = ProjectMemory(self.root)
        self.read = [(self.root / p).resolve() for p in config.read_roots]
        self.write = [(self.root / p).resolve() for p in config.write_roots]
        if not self.write or any(not p.is_relative_to(self.root) for p in self.read + self.write):
            raise ValueError("Development needs scoped project-relative write_roots")
        self.manifest = self.folder.parent / "generated.json"
        self.seed: dict[str, str] = {}
        self.original = self._head()
        self.work.mkdir(parents=True)
        git(self.work, "init", "-q")
        if self.original and not self.seed:
            git(self.work, "fetch", "--quiet", "--no-tags", str(self.root), "HEAD")
            if oid(self.work, "FETCH_HEAD") != self.original:
                raise ValueError("HEAD changed during initialization")
            git(self.work, "checkout", "-q", "--detach", self.original)
        else:
            for name, content in self.seed.items():
                target = self.work / name
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(content.encode())
                git(self.work, "add", "--", name)
            git(self.work, "commit", "--allow-empty", "-qm", "Initialize private project")
        self.base = oid(self.work)
        self.plan_file = self.folder / "plan.json"
        self.patches: list[str] = []
        self.digest = ""

    def _head(self) -> str | None:
        entries = {p.name for p in self.root.iterdir()} - {".bingo", ".git"}
        if not (self.root / ".git").exists() or not git(self.root, "rev-list", "--all", "--max-count=1"):
            if not entries:
                return None
            if self.manifest.is_symlink() or not self.manifest.is_file():
                raise ValueError("Use an empty directory, previous generated project or clean Git checkout")
            expected = json.loads(self.manifest.read_text(encoding="utf-8"))
            if not expected or len(expected) > 1024:
                raise ValueError("Invalid project manifest")
            seed = {}
            for path, digest in expected.items():
                content = snapshot(self.root, self.read, [path], development=True)[path]
                if version(content) != digest:
                    raise ValueError(
                        "Generated project changed. Commit your edits to a Git baseline before continuing."
                    )
                seed[path] = content
            self.seed = seed
            return "generated-" + version(expected)
        if git(self.root, "rev-parse", "--show-prefix").strip():
            raise ValueError("Use the repository root")
        dirty = names(git(self.root, "status", "--porcelain=v1", "--untracked-files=all", "-z"))
        if any(not p.startswith("?? .bingo/") for p in dirty) or git(self.root, "ls-files", "--", ".bingo"):
            raise ValueError("Working tree must be clean; reserve .bingo for local output")
        return oid(self.root)

    def inventory(self) -> dict:
        allowed = []
        frameworks = set()
        for name in names(git(self.work, "ls-files", "-z")):
            if len(allowed) >= 400:
                break
            try:
                text = snapshot(
                    self.work, [(self.work / p).resolve() for p in self.config.read_roots], [name], development=True
                )[name]
            except (OSError, ValueError):
                continue
            allowed.append(name)
            if Path(name).name in {"package.json", "requirements.txt", "pyproject.toml", "Cargo.toml", "go.mod"}:
                frameworks.update(
                    x.lower()
                    for x in re.findall(
                        r"(?i)\b(fastapi|flask|django|sqlalchemy|sqlite|next|vue|react|typescript|vite|express|svelte|pytest|vitest|axum|gin)\b",
                        text,
                    )
                )
        graph = ImpactIndex(self.work, allowed)
        return dict(
            files=allowed,
            frameworks=sorted(frameworks),
            interfaces={p: sorted(v)[:20] for p, v in graph.exports.items() if v},
            imports={p: sorted(v) for p, v in graph.edges.items() if v},
            memory=self.memory.recall(self.read),
        )

    def advance(self, paths: list[str]) -> None:
        git(self.work, "add", "--", *paths)
        git(self.work, "commit", "-qm", "Verified development round")
        self.patches.append(oid(self.work))

    def prepare(self) -> dict:
        head = oid(self.work)
        self.changed = names(git(self.work, "diff", "--name-only", "-z", self.base, head))
        if not self.changed:
            raise ValueError("The plan produced no change")
        self.patch = self.folder / "delivery.patch"
        patch = git(self.work, "diff", "--binary", self.base, head)
        self.patch.write_bytes(patch)
        self.digest = version(patch.hex())
        return dict(commit=head, patch=str(self.patch), changed=self.changed, rounds=self.patches)

    def deliver(self, stack: list[str], decisions: list[str]) -> None:
        if not self.digest or self.original != self._head():
            raise ValueError("Target changed before delivery")
        patch = self.patch.read_bytes()
        if self.digest != version(patch.hex()):
            raise ValueError("Delivery patch has changed")
        tracked = set(names(git(self.work, "ls-tree", "-rz", "--name-only", self.base)))
        for name in self.changed:
            snapshot(self.root, self.write, [name], create=() if name in tracked else (name,), development=True)
        args = ["--git-dir=" + str(self.work / ".git"), "--work-tree=" + str(self.root), "apply", "--whitespace=nowarn"]
        git(self.root, *args, "--check", "-", data=patch)
        if self._head() != self.original:
            raise ValueError("Target changed before delivery")
        git(self.root, *args, "-", data=patch)
        if not self.original or self.seed:
            paths = set(self.seed) | set(self.changed)
            data = {p: version((self.root / p).read_bytes().decode("utf-8")) for p in paths}
            write_report(self.folder / "generated.json", data)
            (self.folder / "generated.json").replace(self.manifest)
        write_report(self.folder / "applied.json", dict(delivery=self.id, files=self.changed))
        self.memory.remember(self.id, stack, decisions, self.changed)
