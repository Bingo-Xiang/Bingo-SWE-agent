"""Private Git branches and worktrees. Only the final apply touches the original checkout."""

import json
import os
import subprocess
from pathlib import Path
from uuid import uuid4

from minisweagent.bingo.delegation import MultiAgentConfig, snapshot
from minisweagent.bingo.impact import ImpactIndex, changes


def git(root: Path, *args: str, data: bytes | None = None) -> bytes:
    env = {
        k: v
        for k, v in os.environ.items()
        if k.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME", "LANG"}
    }
    env.update(
        GIT_CONFIG_NOSYSTEM="1",
        GIT_CONFIG_GLOBAL=os.devnull,
        GIT_TERMINAL_PROMPT="0",
        GIT_LITERAL_PATHSPECS="1",
        GIT_OPTIONAL_LOCKS="0",
    )
    try:
        completed = subprocess.run(
            [
                "git",
                "-c",
                "user.name=Bingo",
                "-c",
                "user.email=bingo@localhost",
                "-c",
                "core.hooksPath=" + os.devnull,
                "-c",
                "core.longpaths=true",
                "-C",
                str(root),
                *args,
            ],
            input=data,
            capture_output=True,
            timeout=60,
            env=env,
        )
    except subprocess.TimeoutExpired as error:
        raise ValueError(f"Git {args[0]} timed out") from error
    if completed.returncode:
        raise ValueError(f"Git {args[0]} failed: " + completed.stderr.decode("utf-8", "replace")[:500])
    return completed.stdout


def oid(root: Path, ref: str = "HEAD") -> str:
    return git(root, "rev-parse", "--verify", ref).decode().strip()


def names(raw: bytes) -> list[str]:
    return [s for s in raw.decode().split("\0") if s]


def write_report(path: Path, report: dict) -> None:
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")


class Workspace:
    def __init__(self, root: Path, folder: Path, config: MultiAgentConfig, resume_base: str | None = None):
        self.root, self.folder, self.config = root, folder, config
        self.repo = folder / "repo"
        self.roots = [(root / p).resolve() for p in config.write_roots]
        if not self.roots or any(not p.is_relative_to(root) for p in self.roots):
            raise ValueError("Set write_roots inside the workspace")
        if (
            config.check_image.startswith("-")
            or bool(config.check_image) != bool(config.checks or config.worker_checks)
            or any(not cmd or not cmd[0] for cmd in config.checks + config.worker_checks)
        ):
            raise ValueError("Provide check_image and nonempty checks together")
        if git(root, "rev-parse", "--show-prefix").strip():
            raise ValueError("Use the Git repository root")
        self.base = oid(root)
        self.require_clean()
        self.tracked = names(git(root, "ls-files", "-z"))
        if any(p.startswith(".bingo/") for p in self.tracked):
            raise ValueError("The .bingo directory must be reserved for runtime output")
        if resume_base:
            if resume_base != self.base or oid(self.repo, "refs/heads/baseline") != self.base:
                raise ValueError("Checkpoint workspace base changed")
        else:
            self.repo.mkdir()
            git(self.repo, "init", "-q")
            git(self.repo, "fetch", "--quiet", "--no-tags", str(root), "HEAD")
            if oid(self.repo, "FETCH_HEAD") != self.base:
                raise ValueError("Base changed during snapshot")
            git(self.repo, "branch", "baseline", self.base)
        self.index = ImpactIndex(root, self.tracked)
        self.verified: dict | None = None
        self.applied = False

    def require_clean(self) -> None:
        dirty = names(git(self.root, "status", "--porcelain=v1", "-z", "--untracked-files=all"))
        if oid(self.root) != self.base or any(not item.startswith("?? .bingo/") for item in dirty):
            raise ValueError("Base changed or working tree is dirty. Use read-only delegation.")

    def authorize(self, paths: list[str], create: list[str] | None = None) -> None:
        if self.applied:
            raise ValueError("Batch already applied")
        additions = set(create or [])
        if additions and (
            not self.config.development or not additions <= set(paths) or additions.intersection(self.tracked)
        ):
            raise ValueError("Invalid creation scope")
        if len({p.casefold() for p in paths}) != len(paths) or not (set(paths) - additions).issubset(self.tracked):
            raise ValueError("Only unique existing tracked files are writable")
        for path in paths:
            snapshot(self.root, self.roots, [path], create=tuple(additions), development=self.config.development)

    def tree(self, label: str) -> Path:
        path = self.folder / label
        git(self.repo, "worktree", "add", "-q", "-b", label, str(path), self.base)
        return path

    def collect(
        self,
        label: str,
        files: dict[str, str],
        allowed: list[str],
        edits: dict[str, str],
        dependencies: dict,
        create: list[str] | None = None,
    ) -> dict:
        if not edits or not set(edits).issubset(allowed):
            raise ValueError("Missing or out-of-scope changes")
        work = self.folder / label
        if not set(create or []) <= edits.keys():
            raise ValueError("Not all declared files were created")
        self.authorize(allowed, create)
        original = snapshot(work, [work], list(edits), create=tuple(create or []), development=self.config.development)
        impact = {}
        for path, text in edits.items():
            if files[path].replace("\r\n", "\n") != original[path].replace("\r\n", "\n"):
                raise ValueError("Worktree does not match input")
            text = text.replace("\r\n", "\n")
            if "\r\n" in original[path]:
                text = text.replace("\n", "\r\n")
            impact[path] = changes(path, original[path], text)
            impact[path]["references"] = self.index.symbol_users(path, impact[path]["symbols"])
            target = work / path
            target.parent.mkdir(parents=True, exist_ok=True)
            with target.open("xb" if path in (create or []) else "wb") as stream:
                stream.write(text.encode())
        if create:
            git(work, "add", "--", *create)
        actual = names(git(work, "diff", "--name-only", "-z", self.base))
        if set(actual) != set(edits) or git(work, "ls-files", "-o", "-z") or oid(work) != self.base:
            raise ValueError("Unexpected worktree changes")
        git(work, "diff", "--check", self.base)
        for p in actual:
            if p.endswith(".json"):
                json.loads((work / p).read_text(encoding="utf-8"))
        checks = {"checks": ["diff --check", "Python compile where applicable"]}
        self._checks(work, label, checks, worker=True)
        git(work, "add", "--", *actual)
        git(work, "commit", "-qm", "Bingo " + label)
        head = oid(work)
        if set(names(git(work, "diff", "--name-only", "-z", self.base, head))) != set(edits):
            raise ValueError("Commit exceeds authorization")
        patch = self.folder / (label + ".patch")
        patch.write_bytes(git(work, "diff", "--binary", self.base, head))
        report = dict(
            base_commit=self.base,
            head_commit=head,
            patch=str(patch),
            worktree=str(work),
            changed=actual,
            impact=impact,
            affected=self.index.affected(actual),
            dependencies=dependencies,
            checks=checks["checks"],
        )
        write_report(self.folder / (label + ".json"), report)
        return report

    def _checks(self, work: Path, label: str, report: dict, worker: bool = False) -> None:
        for i, command in enumerate(self.config.worker_checks if worker else self.config.checks):
            container = "bingo-" + uuid4().hex
            log = self.folder / f"{label}-{i}.log"
            args = [
                "docker",
                "run",
                "--rm",
                "--name",
                container,
                "--pull=never",
                "--network=none",
                "--read-only",
                "--cap-drop=ALL",
                "--security-opt=no-new-privileges",
                "--memory=1g",
                "--cpus=2",
                "--pids-limit=128",
                "--tmpfs",
                "/tmp:size=256m",
                "--mount",
                f"type=bind,source={work},target=/code,readonly",
                "-w",
                "/code",
                "--entrypoint",
                command[0],
                self.config.check_image,
                *command[1:],
            ]
            with log.open("wb") as output:
                try:
                    proc = subprocess.run(
                        args, stdout=output, stderr=subprocess.STDOUT, timeout=self.config.check_timeout
                    )
                except subprocess.TimeoutExpired as error:
                    subprocess.run(["docker", "rm", "-f", container], capture_output=True, timeout=15)
                    raise ValueError(f"Check timed out, see {log}") from error
            report["checks"].append(dict(command=command, code=proc.returncode, log=str(log)))
            if proc.returncode:
                with log.open("rb") as output:
                    output.seek(max(0, log.stat().st_size - 1600))
                    tail = output.read().decode("utf-8", "replace")
                raise ValueError(f"Check failed, see {log}: {tail}")

    def integrate(self, artifacts: dict[str, dict]) -> dict:
        self.verified = None
        self.require_clean()
        label = "merge-" + uuid4().hex[:10]
        work = self.tree(label)
        report = dict(
            base_commit=self.base,
            worktree=str(work),
            checks=[],
            verified=False,
            inputs={k: v["head_commit"] for k, v in artifacts.items()},
        )
        try:
            changed = set()
            for artifact in artifacts.values():
                if artifact["base_commit"] != self.base or changed.intersection(artifact["changed"]):
                    raise ValueError("Conflicting changes")
                changed.update(artifact["changed"])
                git(work, "cherry-pick", artifact["head_commit"])
            report["commit"] = oid(work)
            if set(names(git(work, "diff", "--name-only", "-z", self.base, "HEAD"))) != changed:
                raise ValueError("Integrated changes do not match reviewed scope")
            git(work, "diff", "--check", self.base, "HEAD")
            for path in changed:
                if path.endswith(".py"):
                    compile((work / path).read_bytes(), path, "exec", dont_inherit=True)
            report["checks"].append("Git diff and Python compilation")
            patch = self.folder / (label + ".patch")
            patch.write_bytes(git(work, "diff", "--binary", self.base, "HEAD"))
            integrated = ImpactIndex(work, sorted(set(self.tracked) | changed))
            affected = sorted(set(self.index.affected(list(changed))) | set(integrated.affected(list(changed))))
            interfaces = {
                p: delta["interfaces"]
                for item in artifacts.values()
                for p, delta in item["impact"].items()
                if delta["interfaces"]
            }
            report.update(
                patch=str(patch),
                changed=sorted(changed),
                affected=affected,
                interfaces=interfaces,
                tests=[
                    p
                    for p in affected
                    if Path(p).name.startswith("test_") or p.endswith("_test.py") or ".spec." in p or ".test." in p
                ],
            )
            for artifact in artifacts.values():
                own = set(artifact["changed"])
                if integrated.reads(artifact["changed"]) & (changed - own):
                    raise ValueError("New cross-task import requires a new review batch")
            self._checks(work, label, report)
            if git(work, "status", "--porcelain") or oid(work) != report["commit"]:
                raise ValueError("Integration changed during checks")
            self.require_clean()
            report["verified"] = True
            self.verified = report
            return report.copy()
        except (ValueError, OSError, SyntaxError) as error:
            report["error"] = str(error)
            raise ValueError(f"Integration failed in {work}: {error}") from error
        finally:
            write_report(self.folder / (label + ".json"), report)

    def apply(self, commit: str, reviewed: bool) -> dict:
        report = self.verified
        if not reviewed or not report or commit != report["commit"] or self.applied:
            raise ValueError("Review the current verified commit before applying")
        self.require_clean()
        self.authorize(report["changed"], [p for p in report["changed"] if p not in self.tracked])
        patch = git(self.repo, "diff", "--binary", self.base, commit)
        git(self.root, "apply", "--check", "--whitespace=nowarn", "-", data=patch)
        self.require_clean()
        git(self.root, "apply", "--whitespace=nowarn", "-", data=patch)
        self.applied = True
        return {"applied": commit, "changed": report["changed"]}
