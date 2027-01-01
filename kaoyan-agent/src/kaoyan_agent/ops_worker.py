"""P2 沙箱修复 Worker（PLAN v3）：宿主编排 + 无网络 Docker 执行 + TDD。

- 宿主机编排器：Tailscale HTTP / LLM egress / 工单状态；沙箱：无网络、无凭据；
- 只有 code_bug lane 且人工批准到 fix_ready 才允许进入；
- 先跑失败复现测试（红），再 apply patch，再跑绿；全量 gate 仅 PR-ready 时一次；
- 红阶段前后对复现测试做哈希比对，patch 篡改测试即 blocked（review C1）；
- 同一工单单飞（ops_run 部分唯一索引 + claim_run 检查，review C4）；
- 不 commit / push / PR；产物只回写 ops.db；
- 反向对照真实跑红→apply→绿，因不可修复而 blocked、无 patch、run 标红。
"""
from __future__ import annotations

import hashlib
import logging
import re
import shutil
import subprocess
import tempfile
import time
from pathlib import Path

from . import ops_events, ops_guard, ops_tickets, ops_watchdog

_log = logging.getLogger("kaoyan.ops-worker")
REPRO_TEST = "_staging/tests/test_ops_worker_repro.py"
_SENSITIVE_RE = re.compile(
    r"(?i)KAUYAN_[A-Z0-9_]*(?:SECRET|TOKEN|PASS|KEY)\s*[:=]\s*[^\s,;]+|"
    r"(?:API|ACCESS|REFRESH|AUTH)[_-]?(?:KEY|TOKEN|SECRET|PASSWORD)"
    r"\s*[:=]\s*[^\s,;]+|(?i:\btoken|secret|password|authorization|cookie)"
    r"\s*[:=]\s*[^\s,;]+|\bBearer\s+[A-Za-z0-9._~+/-]+=*|"
    r"\bsk-[A-Za-z0-9_-]{20,}\b|\bgh[pousr]_[A-Za-z0-9]{20,}\b|"
    r"\bAIza[0-9A-Za-z_-]{35}\b|\bxox[abposr]-[A-Za-z0-9-]{10,}\b")


def _clean_worker_text(value: str, limit: int) -> str:
    return ops_events.clean_ops_text(value, limit)


def _clean_result(result: dict) -> dict:
    try:
        rc = int(result.get("rc", 127))
    except (TypeError, ValueError):
        rc = 127
    return {
        "rc": rc,
        "stdout": _clean_worker_text(result.get("stdout", ""), 4000),
        "stderr": _clean_worker_text(result.get("stderr", ""), 2000),
    }

# 固定对照 patch：只加一行注释，不能修复复现缺陷（review C3）。
NEGATIVE_CONTROL_PATCH = (
    "--- /dev/null\n"
    "+++ b/_staging/ops_worker_negative_control.txt\n"
    "@@ -0,0 +1 @@\n"
    "+# negative control: no fix\n"
)


def default_runner(args: list[str], *, input_text: str | None = None,
                   timeout: int = 300) -> dict:
    """真实执行器：无 shell、无 env 继承之外的凭据注入；缺失 Docker 时快速失败返回诊断信息。"""
    if args and str(args[0]) == "docker" and shutil.which("docker") is None:
        return {"rc": 127, "stdout": "", "stderr": "docker_unavailable: docker binary not found"}
    try:
        p = subprocess.run(args, input=input_text, text=True,
                           capture_output=True, timeout=timeout, check=False)
        return _clean_result({"rc": p.returncode, "stdout": p.stdout,
                              "stderr": p.stderr})
    except (OSError, subprocess.SubprocessError) as exc:
        return {"rc": 127, "stdout": "",
                "stderr": _clean_worker_text(f"{type(exc).__name__}: {exc}", 300)}


def approve_fix(path: Path, ticket_id: str, *, actor: str = "admin") -> dict:
    detail = ops_tickets.get_ticket(path, ticket_id)
    if not detail:
        raise ops_tickets.TicketError("ticket not found")
    t = detail["ticket"]
    if t["lane"] != "code_bug" or t["state"] not in ("reproduced", "fix_ready"):
        raise ops_tickets.TicketError(
            f"fix not allowed: lane={t['lane']} state={t['state']}")
    if t["state"] == "reproduced":
        ops_tickets.transition(path, ticket_id, "fix_ready", actor=actor,
                               reason="human approved fix")
    return {"ok": True, "ticket_id": ticket_id}


def _patch_text(path: Path, ticket_id: str) -> str:
    detail = ops_tickets.get_ticket(path, ticket_id)
    for e in detail.get("evidence", []):
        if e.get("kind") == "patch":
            return str(e.get("excerpt") or "")
    return ""


def _sha256(p: Path) -> str:
    try:
        return hashlib.sha256(p.read_bytes()).hexdigest()
    except OSError:
        return ""


def run_fix(path: Path, ticket_id: str, *, clean_clone: Path,
            runner=None, full_gate: bool = False,
            negative_control: bool = False, timeout: int = 300) -> dict:
    """单次修复执行；单飞由 ops_run 部分唯一索引强制（不依赖调用方自觉）。"""
    started = time.monotonic()
    run = ops_watchdog.claim_run(path, ticket_id, "fix", lease_min=15)
    if not run.get("ok"):
        return {"decision": "blocked", "patch_applied": False,
                "run_id": None, "reason": run.get("reason", "claim_failed")}
    run_id = run["run_id"]

    def exec_fn(args, *, input_text=None, timeout=300):
        if not ops_watchdog.heartbeat(path, run_id).get("ok"):
            return {"rc": 127, "stdout": "", "stderr": "worker lease lost"}
        try:
            result = (runner or default_runner)(args, input_text=input_text,
                                               timeout=timeout)
        finally:
            ops_watchdog.heartbeat(path, run_id)
        if not isinstance(result, dict):
            return {"rc": 127, "stdout": "", "stderr": "runner result invalid"}
        return _clean_result(result)

    def block(reason: str, *, patch_applied: bool = False,
              **extra) -> dict:
        # review C4 复核：ticket 可能已被 watchdog/admin 转终态，transition 会抛；
        # 无论流转是否成功，run 必须结束并释放单飞槽位。
        reason = ops_events.clean_ops_text(reason, 300)
        try:
            ops_tickets.transition(path, ticket_id, "blocked", actor="worker",
                                   reason=reason)
        except ops_tickets.TicketError as exc:
            reason = f"{reason};ticket_transition_skipped:{exc}"[:300]
        finally:
            ops_watchdog.finish_run(path, run_id, "blocked",
                                    result={"decision": "blocked",
                                            "reason": reason})
        return {"decision": "blocked", "patch_applied": patch_applied,
                "run_id": run_id, "reason": reason, **extra}

    def fail(reason: str) -> dict:
        ops_watchdog.finish_run(path, run_id, "failed",
                                result={"reason": reason})
        raise ops_tickets.TicketError(reason)

    detail = ops_tickets.get_ticket(path, ticket_id)
    if not detail:
        fail("ticket not found")
    t = detail["ticket"]
    if not ops_guard.code_worker_allowed(t["lane"], t["state"]):
        if t["lane"] != "code_bug":
            fail("fix lane not allowed")
        return block("approval_required:fix_ready")
    try:
        root = ops_guard.validate_clean_clone(clean_clone)
    except ValueError as exc:
        return block("clean_clone_invalid:" + str(exc)[:120])
    repro_path = root / REPRO_TEST
    repro_before = _sha256(repro_path)
    commands = {
        "red": ops_guard.sandbox_args(root,
                                      ["python", "-m", "pytest", REPRO_TEST, "-q"]),
        "apply": ops_guard.sandbox_args(root, ["git", "apply", "-"]),
        "green": ops_guard.sandbox_args(root,
                                        ["python", "-m", "pytest", REPRO_TEST, "-q"]),
    }
    patch = NEGATIVE_CONTROL_PATCH if negative_control else _patch_text(path, ticket_id)
    if not patch:
        return block("no_patch_evidence")
    if ops_events.contains_sensitive_value(patch):
        return block("patch_contains_sensitive_value")
    guard = ops_guard.check_diff(patch)
    if not guard["ok"]:
        return block("guard_rejected:" + ",".join(guard["problems"]),
                     problems=guard["problems"])
    red = exec_fn(commands["red"])
    if time.monotonic() - started > timeout:
        return block("budget_exceeded", red=red)
    if red["rc"] == 0:
        reason = "negative_control_repro_not_red" if negative_control \
            else "reproduction_test_not_red"
        return block(reason, red=red)
    applied = exec_fn(commands["apply"], input_text=patch)
    if applied["rc"] != 0:
        return block("patch_apply_failed", applied=applied)
    if _sha256(repro_path) != repro_before:        # review C1：测试不可被 patch 篡改
        return block("repro_test_tampered",
                     before=repro_before, after=_sha256(repro_path))
    green = exec_fn(commands["green"])
    if green["rc"] != 0:
        reason = "negative_control_unfixable" if negative_control \
            else "tests_not_green_after_patch"
        return block(reason, green=green)
    if negative_control:
        # 对照必须不可修复；意外变绿同样 fail-closed。
        return block("negative_control_unexpected_green", green=green)
    gate_result = None
    if full_gate:
        gate_path = root / "scripts" / "gate.py"
        gate_before = _sha256(gate_path)
        gate_cmd = ops_guard.sandbox_args(
            root, ["python", "scripts/gate.py", "--report", "json"])
        gate_result = exec_fn(gate_cmd)
        if _sha256(gate_path) != gate_before:
            return block("gate_script_tampered", gate=gate_result)
        if gate_result["rc"] != 0:
            return block("full_gate_failed", gate=gate_result)
        gate_result = {"rc": gate_result["rc"],
                       "stdout": _clean_worker_text(gate_result.get("stdout"), 4000),
                       "stderr": _clean_worker_text(gate_result.get("stderr"), 2000)}
    ops_tickets.append_evidence(path, ticket_id, "patch_result",
                                excerpt=f"red={red['rc']} green={green['rc']} "
                                        f"gate={gate_result and gate_result['rc']}")
    ops_watchdog.finish_run(path, run_id, "completed",
                            result={"decision": "patch_ready"})
    ops_tickets.transition(path, ticket_id, "pr_open", actor="worker",
                           reason="patch ready; no commit/push")
    return {"decision": "patch_ready", "patch_applied": True,
            "run_id": run["run_id"], "gate": gate_result}


def preflight_worktree(path: Path, ticket_id: str,
                       *, repo_root: Path | None = None,
                       actor: str = "admin", runner=None) -> dict:
    """Windows/Linux 通用无 Docker 只读 git worktree 预检：隔离检验受保护基线与补丁可行性。"""
    detail = ops_tickets.get_ticket(path, ticket_id)
    if not detail:
        raise ops_tickets.TicketError("ticket not found")
    root = Path(repo_root) if repo_root else Path(__file__).resolve().parents[2]
    if not (root / ".git").exists():
        return {"ok": False, "mode": "git_worktree_readonly",
                "ticket_id": ticket_id, "reason": "git_repo_missing"}

    run_cmd = runner or default_runner
    wt_parent = Path(tempfile.mkdtemp(prefix="kaoyan-wt-"))
    wt_dir = wt_parent / "worktree"
    patch = _patch_text(path, ticket_id)
    summary_parts: list[str] = []
    ok = False
    try:
        add_res = run_cmd(["git", "-C", str(root), "worktree", "add",
                           "--detach", str(wt_dir), "HEAD"], timeout=60)
        if add_res.get("rc") != 0:
            summary_parts.append(f"worktree_add_failed:{add_res.get('stderr', '')[:120]}")
        else:
            missing = [rel for rel in ops_guard.CLONE_REQUIRED
                       if not (wt_dir / rel).exists()]
            if missing:
                summary_parts.append(f"missing_required:{','.join(missing)}")
            else:
                summary_parts.append("required_paths=ok")
                if patch:
                    guard = ops_guard.check_diff(patch)
                    if not guard["ok"]:
                        summary_parts.append("guard_rejected:" + ",".join(guard["problems"]))
                    else:
                        chk = run_cmd(["git", "-C", str(wt_dir), "apply", "--check", "-"],
                                      input_text=patch, timeout=60)
                        ok = chk.get("rc") == 0
                        summary_parts.append("patch_check=" + ("ok" if ok else f"fail:{chk.get('rc')}"))
                else:
                    ok = True
                    summary_parts.append("no_patch_structural_ok")
    finally:
        if wt_dir.exists():
            run_cmd(["git", "-C", str(root), "worktree", "remove", "--force", str(wt_dir)],
                    timeout=30)
        shutil.rmtree(wt_parent, ignore_errors=True)

    summary = "; ".join(summary_parts)
    ops_tickets.append_evidence(path, ticket_id, "preflight",
                                ref="git_worktree_readonly",
                                excerpt=_clean_worker_text(summary, 400))
    return {"ok": ok, "mode": "git_worktree_readonly",
            "ticket_id": ticket_id, "summary": summary,
            "has_patch": bool(patch)}
