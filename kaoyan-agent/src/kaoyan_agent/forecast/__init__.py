# -*- coding: utf-8 -*-
"""P0-B 院线风险预测离线底座（Target Contract / 滚动回测 / 只读快照）。

本包仅用于离线批处理与回测验证，不直接接入在线问答/推荐路由。
"""
from .contract import (
    ABSTAIN_LINE_TYPES,
    FEATURE_VERSION,
    TARGET_CONTRACT_VERSION,
    VALID_LINE_TYPES,
    ContractViolationError,
    build_pit_features,
    extract_target_panel,
    validate_target_row,
)

__all__ = [
    "ABSTAIN_LINE_TYPES",
    "ContractViolationError",
    "FEATURE_VERSION",
    "TARGET_CONTRACT_VERSION",
    "VALID_LINE_TYPES",
    "build_pit_features",
    "extract_target_panel",
    "validate_target_row",
]
