"""考研问答 agent 包（Phase 0）。

模块布局（随步骤逐步充实）：
- graph: LangGraph 状态图（Router/InfoAgent/JudgmentAgent/VerifierAgent）→ T004
- tools: query_school_db / fts_search / run_checks / pool_prior / score_card → T005-T007
- engine: 判断引擎确定性规则 → T007
- api: FastAPI 入口（/api/ask SSE + Accept 协商 / /api/healthz / /api/query）→ T010
"""
import os as _os

# 限制 OpenBLAS/OMP 线程数（避免 Windows 多核下每个 Python 进程仅 import numpy 就提交 ~650MB 私有内存）
for _k in ("OPENBLAS_NUM_THREADS", "OMP_NUM_THREADS", "MKL_NUM_THREADS"):
    _os.environ.setdefault(_k, "2")
