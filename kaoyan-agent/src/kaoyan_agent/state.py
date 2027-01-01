"""AgentState：LangGraph 全图共享状态（T004 定义，随 T005-T009 扩充）。"""
from __future__ import annotations

from typing import TypedDict


class Citation(TypedDict, total=False):
    """证据卡：VerifierAgent 校验对象，前端引用卡数据源。"""

    url: str | None          # 官方 URL（无逐格 URL 时为 None，走 evidence_ref）
    evidence_ref: str        # 库内证据指针（源文件#源键 [来源类型]）
    grade: str | None        # 来源分级（skill 原词）
    checked_at: str | None   # 核验日期


class AgentState(TypedDict, total=False):
    question: str            # 用户原问
    original_user_question: str   # O2：用户原问逐字节保留（compose/verifier 用）
    retrieval_query: str | None   # O2：仅检索用查询（L2/L3 入口，非 compose）
    question_contract: dict       # O2：question contract（KY_QUESTION_CONTRACT=1 时）
    intent: str              # info | judgment | unknown
    school: str | None       # 归一全名校名
    multi_schools: list[str] # 泛称模糊命中多校（「上海」→ 上交/上大/上财），info 并列查询
    major_code: str | None   # 专业码
    major_codes: list[str]   # UI-FIX：目录轮列出的多个专业码（「这两个专业」追问收窄）
    subject_filter: list[str]  # R58：subject 口径（如 ["408"]）；优先于继承的 major_code
    subject_search: dict       # SUBJECT-SEARCH-20261122-01：科目反查上下文
                               # （term/page/list_all/filters）——「下一批」
                               # 「只看江苏」跨轮续问继承；api._merge_slots 落槽
    year: int | None         # 目标年份（无 → None，禁止跨年补位）
    year_from: int | None    # R47：年份区间（「近3年」）；与 year 二选一
    year_to: int | None
    dimensions: list[str]    # R47：用户要的维度（score/subjects/quota/ratio/trend）
    major_category: str | None   # FEAT-20261125-01：专业大类/门类
    major_keyword: str | None    # 专业关键词
    subject_term: str | None     # 考试科目名或制式（如 运筹学/11408/22408）
    region: str | None           # 地理大区
    province: str | None         # 省份
    province_area: str | None    # 国家线 A/B 区
    tier: str | None             # 院校层级（985/211/双一流）
    school_type: str | None      # 院校类型
    degree_type: str | None      # 学位类型（学硕/专硕，防混口径）
    study_mode: str | None       # 培养方式（全日制/非全日制）
    duration_years: str | None   # 学制年数（如 "2,3"）
    duration_min: float | None   # 学制下限
    duration_max: float | None   # 学制上限
    tuition_min: int | None      # 学费下限（元/年）
    tuition_max: int | None      # 学费上限（元/年）
    score_min: int | None        # 总分下限
    score_max: int | None        # 总分上限
    w_min: int | None            # 超国家线分差下限
    w_max: int | None            # 超国家线分差上限
    first_year_min: int | None   # 专业首次招录年份下限（如 2027=2027新开专业）
    first_year_max: int | None   # 专业首次招录年份上限
    faceted_ctx: dict            # 跨轮收窄的多维检索上下文
    compare_mode: bool           # 是否对比模式
    compare_cross_subject: bool  # 是否显式要求跨专业/跨科目对比
    compare_pairs: list[dict]    # 精确 (school, major_code) 对比目标列表
    sub_intent: str | None       # 多路径细分子意图（concept_compare/policy_qa/global_stats/frontier_change/frontier_new_major/forecast）
    _fallback_from_info: bool    # info_node faceted_empty 软回退 chat 一次守卫（防循环）
    rewritten_intent: str | None # 前置 LLM 需求理解摘要
    history_total_msgs: int      # F-03：线程累计消息数，供 planner 真 Epoch 冻结窗口使用
    clarify_question: str | None  # R47：planner 生成的上下文澄清话术
    planned: bool             # R47：本轮由 planner 决策（非旧 router）
    lane: str                 # W5b：fast|deep——快慢轨显式化（decide_lane 前置规则快筛）
    year_oob: int | None     # R39：用户写了超出库支持范围的年份（明确答复，不静默丢弃）
    rows: list[dict]         # DB 命中行（tools.query_school_db 输出）
    answer: str              # 草拟答案（Verifier 前）或终答
    citations: list[Citation]
    checks: dict             # JudgmentAgent 引擎载荷（run_checks/pool_prior/score_card）
    rejected: bool           # Verifier 拒答旗标（fail-loud）
    reject_reason: str
    history: list[dict]      # 多轮上下文（api 层按 thread_id 维护，[{role,content}]）
    prev_slots: dict         # 上一轮槽位（school/major_code/year），追问省略校名时继承
    charts: list[dict]       # 图表 payload（charts.py 机械生成，前端 ChartCard 消费）
    web_images: list[dict]   # 联网兜底配图 [{title,image}]（web_images 工具，R16）
    effort: str              # 思考强度档（none|low|high，前端 Segmented，R20）
    web: str                 # 联网模式（auto|on|off，前端开关，R20）
    images: list[str]        # R33：用户上传图片的 data URL（组装多模态 content
                             # parts 用；llm.py 原样透传给 OpenAI 兼容端点）
    memory: list[str]        # R34：**本人**长期记忆条目（api 层按 owner 取，规则
                             # 挑选后注入 user 尾部；数值判定不受其影响）
    episodic_tail: str       # Phase 3.2：按需情景回忆尾部块（仅 KY_MEM_EPISODIC_RECALL=1 且命中 cue 时注入，绝不进 system 前缀）
    route: dict              # R36：本轮路由决策（mode/intent/signal/slot/inherit/
                             # garbled），用于线上排错与评测对账
    region_multi: bool       # R40：多校来自地域映射（江苏/成都…）——只取每校最新一年
    audit: dict              # MEM-LLM-20261122-01 S2：结果审核轨迹
                             # （verdict/fixed_slots/redo/reason），进 checks.audit
    _audit_redo: bool        # S2 重派守卫：audit→info 已发生过一次（上限 1）
    _audit_defer: bool       # PERF-CONC-20261124-01：请求级延后开关。仅 SSE
                             # 路径置 True；JSON/invoke 路径不置（保持图内同步，
                             # 否则 audit_pending 无人消费、审核丢失）
    audit_base_answer: str   # S0-1：延后审核暂存**审核前答案**（初次 verifier
                             # 校正前）。审核/重查落定后按同步图顺序重放 verifier；
                             # 不进 checks（避免被 _walk_numbers 当成溯源来源）。
    compose_data: str        # REQ-2：已核验数据区文本，供断点续写跳过重查直接使用
    owner: str | None        # C1b（PLAN-W5-REMAINING-20261130-01）：请求归属键
                             # （u:/d:/ip:，api 层三路径注入；图内**只读**——
                             # school_recommend_node 写资产时落真实 owner）。
                             # 图内任何节点不得改写/依赖该键做业务分支。
    thread_id: str | None    # C1b：会话 ID（api 层注入；资产落库 thread 归属，
                             # 读端 _require_owner 据此判越权）。同上只读。
    recent_entities: dict    # KY-SEP-P0: 跨轮保序实体列表（序数指代）
    planner_usage: dict      # KY-SEP-P0: Planner token 记账载荷
    inherited: dict          # KY-SEP-P0: 跨轮继承/话题切换标记
