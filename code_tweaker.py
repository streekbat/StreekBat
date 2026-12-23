import ast
import hashlib
import keyword
import random
import re
from typing import Dict, List

_PY_SYNONYMS: Dict[str, List[str]] = {
    "res": ["result", "out_val", "ret_val", "ans_val"],
    "ans": ["result", "output", "best_ans", "final_val"],
    "cnt": ["count", "tally", "total_cnt", "num_found"],
    "cur": ["curr", "current", "curr_val", "active"],
    "tmp": ["temp", "scratch", "hold_val", "buf"],
    "seen": ["visited", "tracked", "recorded", "checked"],
    "total": ["acc", "running_sum", "sum_val", "agg"],
}

_NOTE_VARIANTS = [
    "",
    "Clean single-pass implementation",
    "Keep state transitions minimal",
    "Verify edge cases before returning",
    "Maintain invariant across iterations",
    "Linear scan over input bounds",
]


def _seed_rng(user_key: str, run_date: str, lang: str) -> random.Random:
    digest = hashlib.sha256(f"{user_key}:{run_date}:{lang}".encode("utf-8")).hexdigest()
    return random.Random(int(digest[:16], 16))


def _tweak_python(code: str, rng: random.Random) -> str:
    tweaked = code
    try:
        tree = ast.parse(code)
        used_global = set(keyword.kwlist) | set(dir(__builtins__))
        for node in ast.walk(tree):
            if isinstance(node, ast.Name):
                used_global.add(node.id)
            elif isinstance(node, ast.arg):
                used_global.add(node.arg)

        for node in ast.walk(tree):
            if not isinstance(node, ast.FunctionDef):
                continue
            has_nested = any(
                isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda, ast.Global, ast.Nonlocal))
                for child in ast.walk(node)
                if child is not node
            )
            if has_nested:
                continue

            arg_names = {a.arg for a in node.args.posonlyargs + node.args.args + node.args.kwonlyargs}
            if node.args.vararg:
                arg_names.add(node.args.vararg.arg)
            if node.args.kwarg:
                arg_names.add(node.args.kwarg.arg)

            stored = {
                n.id
                for n in ast.walk(node)
                if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store) and n.id not in arg_names
            }

            rename_map: Dict[str, str] = {}
            for var in sorted(stored):
                if var in _PY_SYNONYMS:
                    candidates = [c for c in _PY_SYNONYMS[var] if c not in used_global]
                    if candidates:
                        chosen = rng.choice(candidates)
                        rename_map[var] = chosen
                        used_global.add(chosen)

            if rename_map:
                for child in ast.walk(node):
                    if isinstance(child, ast.Name) and child.id in rename_map:
                        child.id = rename_map[child.id]

        candidate = ast.unparse(tree)
        compile(candidate, "<streekbat-tweak>", "exec")
        tweaked = candidate
    except Exception:
        tweaked = code

    lines = tweaked.splitlines()
    out: List[str] = []
    add_blank_before_return = rng.choice([True, False])
    for line in lines:
        stripped = line.lstrip()
        if add_blank_before_return and stripped.startswith("return ") and out and out[-1].strip() != "":
            out.append("")
        out.append(line)

    note = rng.choice(_NOTE_VARIANTS)
    if note:
        out.insert(0, f"# {note}")

    final_code = "\n".join(out) + ("\n\n" if rng.choice([True, False]) else "\n")
    try:
        compile(final_code, "<streekbat-tweak>", "exec")
        return final_code
    except Exception:
        return code


def _tweak_c_style(code: str, rng: random.Random) -> str:
    lines = code.splitlines()
    out: List[str] = []
    split_brace = rng.choice([True, False])
    blank_before_return = rng.choice([True, False])
    in_block_comment = False

    for line in lines:
        stripped = line.strip()
        if "/*" in stripped:
            in_block_comment = True
        if "*/" in stripped:
            in_block_comment = False
            out.append(line)
            continue

        if not in_block_comment and not stripped.startswith(("//", "#")) and not stripped.endswith("\\"):
            if blank_before_return and stripped.startswith("return ") and out and out[-1].strip() != "":
                out.append("")

            if split_brace and '"' not in line and "'" not in line and re.search(r"\)\s*\{\s*$", line):
                indent = line[: len(line) - len(line.lstrip())]
                head = re.sub(r"\s*\{\s*$", "", line)
                out.append(head)
                out.append(f"{indent}{{")
                continue

        out.append(line)

    note = rng.choice(_NOTE_VARIANTS)
    if note:
        out.insert(0, f"// {note}")

    return "\n".join(out) + ("\n\n" if rng.choice([True, False]) else "\n")


def tweak_solution(base_code: str, lang: str, user_key: str, run_date: str) -> str:
    """Apply deterministic, syntax-safe variations per (user, date, lang)."""
    if not base_code or not base_code.strip():
        return base_code

    norm_lang = (lang or "").strip().lower()
    rng = _seed_rng(str(user_key), str(run_date), norm_lang)

    if norm_lang in ("python", "python3"):
        return _tweak_python(base_code, rng)
    if norm_lang in ("cpp", "c++", "java"):
        return _tweak_c_style(base_code, rng)
    return base_code
