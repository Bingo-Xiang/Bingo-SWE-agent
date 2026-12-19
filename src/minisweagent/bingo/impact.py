"""Python AST and JS/TS/Vue module and symbol dependencies for review."""

import ast
import posixpath
import re
from pathlib import Path

FRONTEND = (".ts", ".tsx", ".js", ".jsx", ".mjs", ".mts", ".cts", ".cjs", ".vue")
IMPORT = re.compile(
    r"""(?:\b(?:import|export)\s+(?:[^;"']*?\bfrom\s*)?|\b(?:import|require)\s*\(\s*)["']([^"']+)["']"""
)
EXPORT = re.compile(
    r"\bexport\s+(?:default\s+)?(?:declare\s+)?(?:async\s+)?(?:function|class|type|interface|const|let|enum)\s+(\w+)"
)


def frontend_symbols(source: str) -> dict[str, tuple[str, str]]:
    result = {}
    declarations = list(EXPORT.finditer(source))
    for i, match in enumerate(declarations):
        block = source[match.start() : declarations[i + 1].start() if i + 1 < len(declarations) else len(source)]
        signature = block if re.search(r"\b(interface|type|enum)\b", match.group()) else block.split("{", 1)[0].strip()
        result[match[1]] = (block, signature)
    for key in ("defineProps", "defineEmits", "defineExpose", "defineModel", "export default"):
        lines = "\n".join(re.findall(re.escape(key) + r"[^;]*?(?:;|</script>|$)", source))
        if lines:
            result[key] = (lines, lines)
    return result


def resolve_frontend(path: str, spec: str, tracked: set[str]) -> str | None:
    if spec.startswith("."):
        target = posixpath.join(posixpath.dirname(path), spec)
    elif spec.startswith(("@/", "~/")):
        prefix = path.rsplit("/src/", 1)[0] + "/src/" if "/src/" in path else "src/"
        target = prefix + spec[2:]
    else:
        return None
    target = posixpath.normpath(target.split("?")[0])
    choices = [target]
    if target.endswith(".js"):
        choices.append(target[:-3] + ".ts")
    choices.extend(target + prefix + ext for prefix in ("", "/index") for ext in FRONTEND)
    return next((name for name in choices if name in tracked), None)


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
    if path.endswith(FRONTEND):
        old, new = frontend_symbols(before), frontend_symbols(after)
    elif path.endswith((".py", ".pyi")):
        compile(after, path, "exec", dont_inherit=True)
        try:
            old = symbols(before)
        except SyntaxError:
            old = {}
        new = symbols(after)
    else:
        return {"symbols": [], "interfaces": ["unknown"]}
    names = sorted(k for k in old.keys() | new.keys() if old.get(k) != new.get(k))
    interfaces = [k for k in names if k not in old or k not in new or old[k][1] != new[k][1]]
    return {"symbols": names, "interfaces": interfaces}


class ImpactIndex:
    def __init__(self, root: Path, paths: list[str]):
        self.edges: dict[str, set[str]] = {}
        self.references: dict[str, set[str]] = {}
        self.exports: dict[str, set[str]] = {}
        tracked = set(paths)
        modules: dict[str, set[str]] = {}
        for path in paths:
            if path.endswith(FRONTEND):
                file = root / path
                if file.is_file() and not file.is_symlink() and file.stat().st_size <= 1_000_000:
                    source = file.read_text(encoding="utf-8", errors="replace")
                    self.edges[path] = {
                        target for spec in IMPORT.findall(source) if (target := resolve_frontend(path, spec, tracked))
                    }
                    self.exports[path] = set(frontend_symbols(source))
                    self.references[path] = set(re.findall(r"\b[A-Za-z_$][\w$]*\b", source))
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
                self.exports[path] = {
                    n.name for n in tree.body if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))
                }
                refs = self.references[path] = set()
                for node in ast.walk(tree):
                    if isinstance(node, ast.Name):
                        refs.add(node.id)
                    elif isinstance(node, ast.Attribute):
                        refs.add(node.attr)
                    elif isinstance(node, ast.alias):
                        refs.add(node.name)
                    if isinstance(node, ast.Import):
                        imports.update(alias.name.split(".")[-1] for alias in node.names)
                    elif isinstance(node, ast.ImportFrom):
                        imports.add((node.module or "").split(".")[-1])
                        imports.update(alias.name for alias in node.names if alias.name in modules)
                self.edges[path] = {dep for name in imports for dep in modules.get(name, ())}

    def symbol_users(self, path: str, names: list[str]) -> dict[str, list[str]]:
        return {
            name: sorted(
                p
                for p, deps in self.edges.items()
                if path in deps and p != path and name.split(".")[-1] in self.references.get(p, set())
            )
            for name in names
        }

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
