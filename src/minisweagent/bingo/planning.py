"""Build and validate a replacement graph before mutating running tasks."""

from dataclasses import dataclass
from graphlib import CycleError, TopologicalSorter
from uuid import uuid4

from minisweagent.bingo.delegation import DelegateRequest, Replan


@dataclass
class Draft:
    nodes: dict[str, DelegateRequest]
    retired: set[str]
    affected: set[str]
    added: list[str]


def draft(existing: dict[str, DelegateRequest], change: Replan) -> Draft:
    targets = set(change.targets)
    added = {uuid4().hex: r.model_copy(deep=True) for r in change.additions}
    op = change.operation
    sizes = {
        "add": not targets and bool(added),
        "split": len(targets) == 1 and len(added) >= 2,
        "merge": len(targets) >= 2 and len(added) == 1,
        "dependencies": len(targets) == 1 and not added,
        "refresh": bool(targets) and not added,
    }
    if (
        not sizes[op]
        or len(targets) != len(change.targets)
        or not targets <= existing.keys()
        or (change.depends_on and op != "dependencies")
    ):
        raise ValueError("Invalid graph operation or targets")
    retired = targets if op in {"merge", "split"} else set()
    nodes = {k: r.model_copy(deep=True) for k, r in existing.items() if k not in retired}
    if retired:
        inherited = sorted({dep for k in retired for dep in existing[k].depends_on} - retired)
        for request in added.values():
            request.depends_on = list(dict.fromkeys(request.depends_on + inherited))
        for request in nodes.values():
            if targets.intersection(request.depends_on):
                request.depends_on = [d for d in request.depends_on if d not in retired] + list(added)
    if op == "dependencies":
        key = change.targets[0]
        if set(nodes[key].depends_on) == set(change.depends_on):
            raise ValueError("No dependency change")
        nodes[key].depends_on = change.depends_on.copy()
    nodes.update(added)
    edges = {k: r.depends_on for k, r in nodes.items()}
    for deps in edges.values():
        if not set(deps) <= nodes.keys() or len(deps) != len(set(deps)) or len(deps) > 8:
            raise ValueError("Unknown, duplicate or excessive dependencies")
    try:
        order = list(TopologicalSorter(edges).static_order())
    except CycleError as error:
        raise ValueError("Dependency cycle") from error
    affected = (targets - retired) | added.keys()
    for key in order:
        if affected.intersection(edges[key]):
            affected.add(key)
    return Draft({key: nodes[key] for key in order}, retired, affected, list(added))
