# -*- coding: utf-8 -*-
"""记忆/追问指代词表（api 与 graph 共用，防两处口径漂移）。

MEMORY-20261117-01：v1 在 api 与 graph 各有一份正则，跨会话能继承「还是/之前」
却漏掉「这些专业/它们」；这里收口为强指代，删除「还是/之前」这类高误触发词。
- `FOLLOWUP_MAJOR_RE`：线程内/跨线程都认的「指代上一轮专业」；
- `CROSS_SESSION_RE`：仅跨会话继承用，要求明确的回指或继续语义。
"""
from __future__ import annotations

import re

# 指代上一轮列出的专业：这些词命中且 prev_slots 有 major_codes 时才收窄。
FOLLOWUP_MAJOR_RE = re.compile(
    r"这两个|这俩|那两个|那俩|这些专业|上述专业|它们|该专业|这个专业|这几个|"
    r"上次|上回|刚才|继续刚才|接着")

# 跨会话继承：只保留明确回指/继续词；「还是/之前」太宽（「金融还是会计好就业」）。
CROSS_SESSION_RE = re.compile(
    r"上次|上回|刚才|继续刚才|那两个|那俩|这些专业|上述专业|它们|该专业|"
    r"这个专业|这几个|接着")
