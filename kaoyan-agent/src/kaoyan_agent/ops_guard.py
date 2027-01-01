"""P2 预防性护栏：受保护路径/密钥/DB schema/部署文件拦截（PLAN v3）。

ops_guard 只做**预防性约束与沙箱参数构造**，不代替沙箱隔离：
- 沙箱参数里把受保护路径以只读 bind 挂载；
- diff 守卫在 patch 落盘前拦截高危改动（纵深防御）；
- clean clone 必须在 allowlist 根目录下且带齐关键文件，否则 fail-closed。
"""
from __future__ import annotations

import os
from pathlib import Path

# 注意：路径写真实位置（gate.py 在 scripts/，复现测试在 _staging/tests/）。
PROTECTED_PATHS = (
    "tests/", "_staging/tests/", "scripts/gate.py",
    "data/golden_set.json", "data/engine_meta.json",
    "scripts/run_golden_set.py", "scripts/validate_db.py",
    "scripts/loadtest.py", "scripts/check_soak.py",
    "deploy/", "kaoyan.env", ".env",
)
CREDENTIAL_FILENAMES = {".env", "kaoyan.env"}
SECRET_MARKERS = ("KAUYAN_SECRET", "KAUYAN_ADMIN_PASS", "API_KEY",
                  "refresh_token", "BEGIN PRIVATE KEY")
DB_MARKERS = ("ALTER TABLE", "CREATE TABLE", "DROP TABLE", "schema.py")

CLONE_REQUIRED = ("scripts/gate.py", "_staging/tests/test_ops_worker_repro.py",
                  "data/golden_set.json", "tests/", "deploy/")
# 默认镜像需预装 git + pytest；见 ops/Dockerfile.worker。
DEFAULT_IMAGE = "kaoyan-ops-worker:local"
_DEFAULT_CLONE_ROOT = Path(__file__).resolve().parents[2] / "_staging" / "ops-clones"


def _diff_targets(diff_text: str) -> list[str]:
    """解析 unified diff 的路径头（review C2：+++/---、rename、diff --git 全覆盖）。"""
    targets = []
    for line in (diff_text or "").splitlines():
        if line.startswith("diff --git "):
            for tok in line.split()[3:]:
                if tok.startswith(("a/", "b/")):
                    targets.append(tok)
        elif line.startswith(("+++ ", "--- ")):
            raw = line[4:].split("\t")[0].strip()
            if raw and raw != "/dev/null":
                targets.append(raw)
        elif line.startswith(("rename from ", "rename to ")):
            targets.append(line.split(" ", 2)[2])
        # GIT binary patch 无路径头，由 preceding diff --git 覆盖。
    return [t.replace("\\", "/") for t in targets]


def _hit(text: str) -> list[str]:
    # Windows 反斜杠路径归一化后再做受保护路径匹配（review C2）。
    text = text.replace("\\", "/")
    problems = []
    for p in PROTECTED_PATHS:
        if p in text:
            problems.append(f"protected_path:{p}")
            break
    for s in SECRET_MARKERS:
        if s in text:
            problems.append(f"secret_marker:{s}")
            break
    for d in DB_MARKERS:
        if d in text:
            problems.append(f"db_schema:{d}")
            break
    return problems


def check_diff(diff_text: str) -> dict:
    """对 unified diff 做 fail-closed 检查；命中即禁止应用。"""
    problems = []
    for target in _diff_targets(diff_text):
        problems.extend(_hit(target))
    for line in (diff_text or "").splitlines():
        if not line.startswith(("+", "-")) or line.startswith(("+++", "---")):
            continue
        problems.extend(_hit(line[1:]))
    return {"ok": not problems, "problems": sorted(set(problems))}


def clone_root() -> Path:
    raw = (os.environ.get("KAUYAN_OPS_CLONE_ROOT") or "").strip()
    return Path(raw).resolve() if raw else _DEFAULT_CLONE_ROOT.resolve()


def _is_link_or_junction(path: Path) -> bool:
    is_junction = getattr(path, "is_junction", None)
    return path.is_symlink() or bool(is_junction and is_junction())


def validate_clean_clone(clean_clone: Path) -> Path:
    """clean clone must be allowlisted, complete, and contain no credential files."""
    root = clone_root()
    raw = Path(clean_clone)
    if _is_link_or_junction(raw):
        raise ValueError("clean_clone must not be a symlink or junction")
    p = raw.resolve()
    if not p.is_relative_to(root):
        raise ValueError(f"clean_clone outside allowlisted root: {root}")
    missing = [rel for rel in CLONE_REQUIRED if not (p / rel).exists()]
    if missing:
        raise ValueError("clean_clone incomplete: " + ",".join(missing))
    git_meta = p / ".git"
    if _is_link_or_junction(git_meta):
        raise ValueError("clean_clone git metadata must not be a symlink or junction")
    if git_meta.exists() and not git_meta.is_dir():
        raise ValueError("clean_clone git metadata must be a directory")
    linked = [rel for rel in CLONE_REQUIRED if _is_link_or_junction(p / rel)]
    if linked:
        raise ValueError("clean_clone baseline symlinks: " + ",".join(linked))
    for directory, dirs, files in os.walk(p, followlinks=False):
        entries = dirs + files
        if any(_is_link_or_junction(Path(directory) / name) for name in entries):
            raise ValueError("clean_clone contains symlink paths")
        if any(name.casefold() in CREDENTIAL_FILENAMES
               or name.casefold().startswith(".env.")
               or name.casefold() in {".ssh", ".aws", ".azure", ".kube", ".gnupg"}
               for name in entries):
            raise ValueError("clean_clone contains credential-bearing paths")
        if Path(directory) != p and any(name.casefold() == ".git" for name in entries):
            raise ValueError("clean_clone contains nested git metadata")
        if Path(directory) == p and any(
                name.casefold() == ".git" and name != ".git" for name in entries):
            raise ValueError("clean_clone has ambiguous git metadata path")
        dirs[:] = [name for name in dirs if name.casefold() != ".git"]
    return p



def sandbox_image() -> str:
    """可配置镜像；默认镜像必须预装 git + pytest（见 ops/Dockerfile.worker）。"""
    return (os.environ.get("KAUYAN_OPS_IMAGE") or "").strip() or DEFAULT_IMAGE


def sandbox_args(clean_clone: Path, command: list[str], *,
                 image: str | None = None) -> list[str]:
    """构造无网络、无凭据的 Docker 执行参数（宿主编排器负责 LLM/HTTP egress）。

    受保护路径在沙箱内只读挂载；不挂 .env / SSH / gh / Tailscale。
    """
    root = validate_clean_clone(clean_clone)
    args = [
        "docker", "run", "--rm", "-i", "--network=none",
        "--memory", "512m", "--pids-limit", "128", "--cpus", "1.0",
        "--cap-drop=ALL", "--security-opt=no-new-privileges",
        "-e", "KAUYAN_LLM=none",          # 沙箱内绝不调用外部 LLM
        "-e", "PYTHONPATH=/work/src",     # 导入挂载 clone 的 patch 后代码
        "--tmpfs", "/work:rw,nosuid,nodev,size=65536k",
        "-w", "/work",
    ]
    # 按顶层项挂载工作树，不挂整棵 clone，避免 .git 历史进入沙箱。
    for entry in root.iterdir():
        if entry.name.casefold() == ".git":
            continue
        args += ["-v", f"{entry}:/work/{entry.name}"]
    for rel in PROTECTED_PATHS:
        target = root / rel
        if target.exists():
            args += ["-v", f"{target}:/work/{rel}:ro"]
    return args + [image or sandbox_image()] + list(command)


def code_worker_allowed(lane: str, state: str) -> bool:
    """只有 code_bug lane 且已人工批准到 fix_ready 才允许进入沙箱 Worker。"""
    return lane == "code_bug" and state == "fix_ready"
