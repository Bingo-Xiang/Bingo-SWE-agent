"""Conservative Python import dependencies and review hints for changed APIs."""

import ast
from pathlib import Path


def symbols(source: str) -> dict[str, tuple[str, str]]:
    tree = ast.parse(source)
    result = {}

    def visit(body: list[ast.stmt], prefix: str) -> None:
        for node in body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                name = prefix + node.name
                implementation = ast.dump(node)
                if isinstance(node, ast.ClassDef):
                    visit(node.body, name + ".")
                node.body = []
                result[name] = (implementation, ast.dump(node))
            elif isinstance(node, (ast.Assign, ast.AnnAssign)):
                for target in node.targets if isinstance(node, ast.Assign) else [node.target]:
                    if isinstance(target, ast.Name):
                        result[prefix + target.id] = (ast.dump(node), ast.dump(node))

    visit(tree.body, "")
    return result


def changes(path: str, before: str, after: str) -> dict:
    if not path.endswith(".py"):
        return {"symbols": [], "interfaces": ["unknown"]}
    compile(after, path, "exec", dont_inherit=True)
    old, new = symbols(before), symbols(after)
    names = sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
    interfaces = [k for k in names if k not in old or k not in new or old[k][1] != new[k][1]]
    return {"symbols": names, "interfaces": interfaces}


class ImpactIndex:
    def __init__(self, root: Path, paths: list[str]):
        self.edges: dict[str, set[str]] = {}
        modules: dict[str, set[str]] = {}
        for path in paths:
            if path.endswith(".py"):
                name = Path(path).stem
                modules.setdefault(name, set()).add(path)
        for group in modules.values():
            for path in group:
                file = root / path
                if file.is_symlink() or not file.is_file() or file.stat().st_size > 1_000_000:
                    continue
                try:
                    tree = ast.parse(file.read_bytes())
                except (SyntaxError, ValueError, RecursionError):
                    continue
                imports = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        imports.update(alias.name.split(".")[-1] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        imports.add((node.module or "").split(".")[-1])
                        imports.update(alias.name for alias in node.names if alias.name in modules)
                self.edges[path] = {dep for name in imports for dep in modules.get(name, ())}

    def reads(self, paths: list[str]) -> set[str]:
        seen = set(paths)
        todo = list(paths)
        while todo:
            for dep in self.edges.get(todo.pop(), set()) - seen:
                seen.add(dep)
                todo.append(dep)
        return seen

    def affected(self, paths: list[str]) -> list[str]:
        reverse: dict[str, set[str]] = {}
        for path, deps in self.edges.items():
            for dep in deps:
                reverse.setdefault(dep, set()).add(path)
        seen = set(paths)
        todo = list(paths)
        while todo:
            for user in reverse.get(todo.pop(), set()) - seen:
                seen.add(user)
                todo.append(user)
        return sorted(seen.difference(paths))
