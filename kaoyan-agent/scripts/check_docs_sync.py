#!/usr/bin/env python3
"""Check docs/module-map.md and docs/TEST-MAP.md synchronization against the codebase."""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
_BRACE_RE = re.compile(r"\{([^{}]+)\}")


def _expand_braces(token: str) -> list[str]:
    m = _BRACE_RE.search(token)
    if not m:
        return [token]
    prefix, body, suffix = token[: m.start()], m.group(1), token[m.end() :]
    out: list[str] = []
    for part in body.split(","):
        out.extend(_expand_braces(prefix + part.strip() + suffix))
    return out


def _documented_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in re.findall(r"`([^`\n]+)`", text):
        raw = raw.strip()
        if any(c in raw for c in ".py.jsx.js.css/"):
            for exp in _expand_braces(raw):
                tokens.add(exp.replace("\\", "/"))
    return tokens


def check_sync(root: Path = ROOT) -> dict:
    errors: list[str] = []
    mod_doc = root / "docs" / "module-map.md"
    test_doc = root / "docs" / "TEST-MAP.md"
    if not mod_doc.is_file():
        errors.append("missing docs/module-map.md")
    if not test_doc.is_file():
        errors.append("missing docs/TEST-MAP.md")
    if errors:
        return {"ok": False, "errors": errors}

    mod_text = mod_doc.read_text(encoding="utf-8")
    mod_tokens = _documented_tokens(mod_text)

    # 1. Backend modules under src/kaoyan_agent/
    pkg_dir = root / "src" / "kaoyan_agent"
    actual_py: set[str] = set()
    for p in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in p.parts or p.name == "__init__.py":
            continue
        actual_py.add(p.relative_to(pkg_dir).as_posix())

    missing_py = sorted(
        rel
        for rel in actual_py
        if (f"src/kaoyan_agent/{rel}" not in mod_tokens) and (rel not in mod_tokens)
    )
    if missing_py:
        errors.append(f"undocumented backend modules in docs/module-map.md: {missing_py}")

    stale_py = sorted(
        tok
        for tok in mod_tokens
        if tok.startswith("src/kaoyan_agent/")
        and tok.endswith(".py")
        and "*" not in tok
        and not (root / tok).is_file()
    )
    if stale_py:
        errors.append(f"stale backend paths in docs/module-map.md: {stale_py}")

    # 2. Frontend non-test modules under frontend/src/
    fe_dir = root / "frontend" / "src"
    if fe_dir.is_dir():
        actual_fe: set[str] = set()
        for p in sorted(fe_dir.rglob("*")):
            if not p.is_file() or "__tests__" in p.parts:
                continue
            if p.suffix not in {".js", ".jsx", ".ts", ".tsx", ".css"}:
                continue
            actual_fe.add(f"frontend/src/{p.relative_to(fe_dir).as_posix()}")

        missing_fe = sorted(
            rel
            for rel in actual_fe
            if (rel not in mod_tokens) and (rel.removeprefix("frontend/src/") not in mod_tokens)
        )
        if missing_fe:
            errors.append(f"undocumented frontend modules in docs/module-map.md: {missing_fe}")

        stale_fe = sorted(
            tok
            for tok in mod_tokens
            if tok.startswith("frontend/src/")
            and tok.endswith((".js", ".jsx", ".css"))
            and "*" not in tok
            and not (root / tok).is_file()
        )
        if stale_fe:
            errors.append(f"stale frontend paths in docs/module-map.md: {stale_fe}")

    # 3. docs/TEST-MAP.md checks
    test_text = test_doc.read_text(encoding="utf-8")
    test_tokens = _documented_tokens(test_text)

    prot_dir = root / "tests"
    prot_files = sorted(p.name for p in prot_dir.glob("test_*.py")) if prot_dir.is_dir() else []
    missing_prot = [
        name
        for name in prot_files
        if (name not in test_text) and (Path(name).stem not in test_text)
    ]
    if missing_prot:
        errors.append(f"missing protected tests in docs/TEST-MAP.md: {missing_prot}")

    m_prot_files = re.search(r"受保护测试（tests/，(\d+)\s*个\s*test_\*\.py", test_text)
    if m_prot_files and int(m_prot_files.group(1)) != len(prot_files):
        errors.append(
            f"docs/TEST-MAP.md protected file count mismatch: stated {m_prot_files.group(1)}, actual {len(prot_files)}"
        )

    stg_dir = root / "_staging" / "tests"
    stg_count = len(list(stg_dir.glob("test_*.py"))) if stg_dir.is_dir() else 0
    m_stg = re.search(r"_staging/tests/，(\d+)\s*个\s*test_\*\.py", test_text)
    if m_stg:
        stated = int(m_stg.group(1))
        if stated != stg_count:
            errors.append(
                f"docs/TEST-MAP.md staging count mismatch: stated {stated}, actual {stg_count}"
            )
    else:
        errors.append("docs/TEST-MAP.md missing `_staging/tests/，<N> 个 test_*.py` count header")

    for req_stg in (
        "test_stg_stage1_hardening_20261205",
        "test_stg_graph_info_char_20261205",
        "test_stg_docs_sync_20261205",
    ):
        if stg_dir.is_dir() and (stg_dir / f"{req_stg}.py").is_file() and req_stg not in test_text:
            errors.append(f"new staging suite missing from docs/TEST-MAP.md: {req_stg}")

    fe_tests_dir = root / "frontend" / "src" / "lib" / "__tests__"
    if fe_tests_dir.is_dir():
        fe_tests = sorted(p.name for p in fe_tests_dir.glob("*.test.js"))
        missing_fe_tests = [
            n
            for n in fe_tests
            if (n not in test_text) and (f"frontend/src/lib/__tests__/{n}" not in test_tokens)
        ]
        if missing_fe_tests:
            errors.append(f"missing frontend unit tests in docs/TEST-MAP.md: {missing_fe_tests}")

    return {
        "ok": not errors,
        "backend_modules": len(actual_py),
        "protected_test_files": len(prot_files),
        "staging_test_files": stg_count,
        "errors": errors,
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", type=Path, default=ROOT)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    res = check_sync(args.root.resolve())
    if args.json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    elif res["ok"]:
        print(
            f"docs sync OK: backend={res['backend_modules']} "
            f"protected_tests={res['protected_test_files']} "
            f"staging_tests={res['staging_test_files']}"
        )
    else:
        for err in res["errors"]:
            print(f"FAIL: {err}", file=sys.stderr)
    return 0 if res["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
