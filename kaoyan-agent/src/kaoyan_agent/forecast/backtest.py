# -*- coding: utf-8 -*-
"""P0-B 4 窗口滚动回测引擎与模型比较（M0 / M1 / M2 / M3）。

窗口定义（严格前向，无未来信息泄漏）：
- W1: <=2022 -> 2023
- W2: <=2023 -> 2024
- W3: <=2024 -> 2025
- W4: <=2025 -> 2026

模型梯队：
- M0: 去年 W（Persistence）+ 经验残差区间
- M1: 3 年滚动中位（n<3 回退近 n 年）+ 分层 Conformal 残差区间
- M2: numpy 阻尼 L2 分位数回归（q10/q50/q90）+ Split CQR 校准
- M3: LightGBM Quantile（离线可选包可用时）+ Split CQR 校准
"""
from __future__ import annotations

import math
import sqlite3
from typing import Any

import numpy as np

from .contract import build_pit_features, extract_target_panel

ROLLING_WINDOWS: tuple[tuple[str, int, int], ...] = (
    ("W1_2023", 2022, 2023),
    ("W2_2024", 2023, 2024),
    ("W3_2025", 2024, 2025),
    ("W4_2026", 2025, 2026),
)

FEATURE_COLS: tuple[str, ...] = (
    "w_lag1",
    "w_med3",
    "dw_lag1",
    "w_vol3",
    "n_hist",
    "is_school_line_only",
    "is_dept0_line",
    "n_dept_lines",
    "dept_spread",
    "area_is_B",
    "degree_is_0854",
    "tier_code",
    "pool_w_med_T",
    "plan_missing",
    "plan_count_log",
    "has_subj_change_past",
)


def _featurize(feat: dict[str, Any]) -> np.ndarray:
    pc = feat.get("plan_count_latest")
    pc_log = math.log1p(max(0, int(pc))) if pc is not None else 0.0
    vals = [
        float(feat["w_lag1"]),
        float(feat["w_med3"]),
        float(feat["dw_lag1"]),
        float(feat["w_vol3"]),
        float(feat["n_hist"]),
        float(feat["is_school_line_only"]),
        float(feat["is_dept0_line"]),
        float(feat["n_dept_lines"]),
        float(feat["dept_spread"]),
        float(feat["area_is_B"]),
        float(feat["degree_is_0854"]),
        float(feat["tier_code"]),
        float(feat["pool_w_med_T"]),
        float(feat["plan_missing"]),
        pc_log,
        float(feat["has_subj_change_past"]),
    ]
    return np.asarray(vals, dtype=np.float64)


def build_transitions(
    valid_rows: list[dict[str, Any]],
    con: sqlite3.Connection,
    *,
    max_target_year: int,
    min_target_year: int = 2019,
    include_known_shocks: bool = False,
) -> list[dict[str, Any]]:
    """构造严格 PIT 监督学习样本：(features at T, target W at T+1)，其中 T+1 <= max_target_year。"""
    targets_by_year: dict[int, dict[tuple[int, str, str], dict[str, Any]]] = {}
    for r in valid_rows:
        y = int(r["year"])
        if min_target_year <= y <= max_target_year:
            key = (int(r["university_id"]), str(r["major_code"]), str(r["subject_scheme"]))
            targets_by_year.setdefault(y, {})[key] = r

    samples: list[dict[str, Any]] = []
    for eval_y in sorted(targets_by_year):
        cutoff_y = eval_y - 1
        feats = build_pit_features(
            valid_rows,
            con,
            cutoff_year=cutoff_y,
            include_known_shocks_for_year=(eval_y if include_known_shocks else None),
        )
        for key, tgt in targets_by_year[eval_y].items():
            f = feats.get(key)
            if f is None:
                continue
            samples.append({
                "key": key,
                "cutoff_year": cutoff_y,
                "eval_year": eval_y,
                "feat": f,
                "x": _featurize(f),
                "y": float(tgt["w_value"]),
            })
    return samples


def _pinball_loss(y: np.ndarray, yhat: np.ndarray, q: float) -> float:
    e = y - yhat
    return float(np.mean(np.maximum(q * e, (q - 1.0) * e)))


def _conformal_margin(scores: np.ndarray, alpha: float = 0.20) -> float:
    n = len(scores)
    if n == 0:
        return 0.0
    level = min(1.0, math.ceil((n + 1) * (1.0 - alpha)) / n)
    return float(np.quantile(scores, level))


def _bucket_key(feat: dict[str, Any]) -> tuple[str, str]:
    n = int(feat["n_hist"])
    nb = "1" if n <= 1 else ("2" if n == 2 else "3+")
    sc_f = 0.6 if int(feat.get("full_score_scale") or 500) == 300 else 1.0
    w = float(feat["w_med3"])
    wb = "high" if w >= 90 * sc_f else ("mid" if w >= 40 * sc_f else "low")
    return nb, wb


# ---------------- 模型族：M0 / M1 / M2 / M3 ----------------

class M0Persistence:
    name = "M0_last_w"

    def __init__(self):
        self.q_lo_res = -15.0
        self.q_hi_res = 15.0

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        pool = cal_samples or train_samples
        if not pool:
            return
        res = np.array([s["y"] - float(s["feat"]["w_lag1"]) for s in pool], dtype=np.float64)
        self.q_lo_res = float(np.quantile(res, 0.10))
        self.q_hi_res = float(np.quantile(res, 0.90))

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        q50 = np.array([float(f["w_lag1"]) for f in feats], dtype=np.float64)
        q10 = np.minimum(q50, q50 + self.q_lo_res)
        q90 = np.maximum(q50, q50 + self.q_hi_res)
        return q10, q50, q90


class M1RollingMedian:
    """3 年滚动中位强基线 + 分层 Split Conformal 残差区间。"""

    name = "M1_med3_conformal"

    def __init__(self):
        self.global_lo = -14.0
        self.global_hi = 14.0
        self.by_nb: dict[str, tuple[float, float]] = {}
        self.by_bucket: dict[tuple[str, str], tuple[float, float]] = {}
        self.cqr_adj = 0.0

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        fit_pool = train_samples or cal_samples
        if fit_pool:
            all_res = np.array([s["y"] - float(s["feat"]["w_med3"]) for s in fit_pool], dtype=np.float64)
            self.global_lo = float(np.quantile(all_res, 0.10))
            self.global_hi = float(np.quantile(all_res, 0.90))
            nb_map: dict[str, list[float]] = {}
            bk_map: dict[tuple[str, str], list[float]] = {}
            for s in fit_pool:
                r = s["y"] - float(s["feat"]["w_med3"])
                bk = _bucket_key(s["feat"])
                nb_map.setdefault(bk[0], []).append(r)
                bk_map.setdefault(bk, []).append(r)
            self.by_nb = {
                k: (float(np.quantile(v, 0.10)), float(np.quantile(v, 0.90)))
                for k, v in nb_map.items() if len(v) >= 30
            }
            self.by_bucket = {
                k: (float(np.quantile(v, 0.10)), float(np.quantile(v, 0.90)))
                for k, v in bk_map.items() if len(v) >= 40
            }
        if cal_samples:
            scores = []
            for s in cal_samples:
                q10_0, _, q90_0 = self._raw_predict_one(s["feat"])
                y = s["y"]
                scores.append(max(q10_0 - y, y - q90_0))
            self.cqr_adj = _conformal_margin(np.asarray(scores, dtype=np.float64), alpha=0.20)

    def _raw_predict_one(self, f: dict[str, Any]) -> tuple[float, float, float]:
        q50 = float(f["w_med3"])
        bk = _bucket_key(f)
        lo, hi = self.by_bucket.get(bk) or self.by_nb.get(bk[0]) or (self.global_lo, self.global_hi)
        q10 = min(q50, q50 + lo)
        q90 = max(q50, q50 + hi)
        return q10, q50, q90

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        q10_l, q50_l, q90_l = [], [], []
        for f in feats:
            lo, mid, hi = self._raw_predict_one(f)
            q10_l.append(min(mid, lo - self.cqr_adj))
            q50_l.append(mid)
            q90_l.append(max(mid, hi + self.cqr_adj))
        return (
            np.asarray(q10_l, dtype=np.float64),
            np.asarray(q50_l, dtype=np.float64),
            np.asarray(q90_l, dtype=np.float64),
        )


def _fit_adam_quantile(
    Xs: np.ndarray,
    target: np.ndarray,
    q: float,
    *,
    l2: float = 15.0,
    epochs: int = 350,
    lr: float = 0.08,
) -> tuple[np.ndarray, float]:
    n, d = Xs.shape
    w = np.zeros(d, dtype=np.float64)
    b = float(np.quantile(target, q))
    m_w = np.zeros(d, dtype=np.float64)
    v_w = np.zeros(d, dtype=np.float64)
    m_b = 0.0
    v_b = 0.0
    b1, b2, eps = 0.9, 0.999, 1e-8
    for t in range(1, epochs + 1):
        pred = Xs @ w + b
        err = target - pred
        g_pred = np.where(err > 0.0, -q, np.where(err < 0.0, 1.0 - q, 0.0))
        gw = (Xs.T @ g_pred) / n + (l2 / max(1, n)) * w
        gb = float(np.mean(g_pred))
        m_w = b1 * m_w + (1.0 - b1) * gw
        v_w = b2 * v_w + (1.0 - b2) * (gw * gw)
        m_b = b1 * m_b + (1.0 - b1) * gb
        v_b = b2 * v_b + (1.0 - b2) * (gb * gb)
        mw_hat = m_w / (1.0 - b1 ** t)
        vw_hat = v_w / (1.0 - b2 ** t)
        mb_hat = m_b / (1.0 - b1 ** t)
        vb_hat = v_b / (1.0 - b2 ** t)
        w -= lr * mw_hat / (np.sqrt(vw_hat) + eps)
        b -= lr * mb_hat / (math.sqrt(vb_hat) + eps)
    return w, b


class M2NumpyQuantileCQR:
    """零新依赖 numpy 分位数回归（以 w_med3 为残差中心）+ Split CQR 校准。"""

    name = "M2_np_quantile_cqr"

    def __init__(self, l2: float = 15.0, epochs: int = 350, lr: float = 0.08):
        self.l2 = l2
        self.epochs = epochs
        self.lr = lr
        self.mu: np.ndarray | None = None
        self.sd: np.ndarray | None = None
        self.models: dict[float, tuple[np.ndarray, float]] = {}
        self.cqr_adj = 0.0

    def _fit_one_quantile(self, Xs: np.ndarray, r: np.ndarray, q: float) -> tuple[np.ndarray, float]:
        return _fit_adam_quantile(Xs, r, q, l2=self.l2, epochs=self.epochs, lr=self.lr)

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        fit_pool = train_samples or cal_samples
        X = np.vstack([s["x"] for s in fit_pool])
        y = np.array([s["y"] for s in fit_pool], dtype=np.float64)
        base = np.array([float(s["feat"]["w_med3"]) for s in fit_pool], dtype=np.float64)
        r = y - base
        self.mu = np.mean(X, axis=0)
        self.sd = np.where(np.std(X, axis=0) < 1e-6, 1.0, np.std(X, axis=0))
        Xs = (X - self.mu) / self.sd
        for q in (0.10, 0.50, 0.90):
            self.models[q] = self._fit_one_quantile(Xs, r, q)
        if cal_samples:
            q10, _, q90 = self._raw_predict([s["feat"] for s in cal_samples],
                                            np.vstack([s["x"] for s in cal_samples]))
            yc = np.array([s["y"] for s in cal_samples], dtype=np.float64)
            scores = np.maximum(q10 - yc, yc - q90)
            self.cqr_adj = _conformal_margin(scores, alpha=0.20)

    def _raw_predict(self, feats: list[dict[str, Any]], X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        Xs = (X - self.mu) / self.sd
        base = np.array([float(f["w_med3"]) for f in feats], dtype=np.float64)
        preds = {}
        for q in (0.10, 0.50, 0.90):
            w, b = self.models[q]
            preds[q] = base + (Xs @ w + b)
        q50 = preds[0.50]
        q10 = np.minimum(q50, preds[0.10])
        q90 = np.maximum(q50, preds[0.90])
        return q10, q50, q90

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        X = np.vstack([_featurize(f) for f in feats])
        q10, q50, q90 = self._raw_predict(feats, X)
        q10 = np.minimum(q50, q10 - self.cqr_adj)
        q90 = np.maximum(q50, q90 + self.cqr_adj)
        return q10, q50, q90


class M3LightGBMQuantileCQR:
    """离线对照：LightGBM Quantile (q10/q50/q90) + Split CQR 校准。"""

    name = "M3_lgbm_quantile_cqr"

    def __init__(self):
        self.models: dict[float, Any] = {}
        self.cqr_adj = 0.0

    @staticmethod
    def available() -> bool:
        try:
            import lightgbm  # noqa: F401
            return True
        except ImportError:
            return False

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        import lightgbm as lgb

        fit_pool = train_samples or cal_samples
        X = np.vstack([s["x"] for s in fit_pool])
        y = np.array([s["y"] for s in fit_pool], dtype=np.float64)
        for q in (0.10, 0.50, 0.90):
            m = lgb.LGBMRegressor(
                objective="quantile",
                alpha=q,
                n_estimators=200,
                learning_rate=0.05,
                num_leaves=31,
                min_child_samples=40,
                subsample=0.8,
                subsample_freq=1,
                colsample_bytree=0.8,
                reg_alpha=1.0,
                reg_lambda=5.0,
                random_state=42,
                n_jobs=2,
                verbose=-1,
            )
            m.fit(X, y)
            self.models[q] = m
        if cal_samples:
            Xc = np.vstack([s["x"] for s in cal_samples])
            yc = np.array([s["y"] for s in cal_samples], dtype=np.float64)
            q10, _, q90 = self._raw_predict(Xc)
            scores = np.maximum(q10 - yc, yc - q90)
            self.cqr_adj = _conformal_margin(scores, alpha=0.20)

    def _raw_predict(self, X: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        p10 = np.asarray(self.models[0.10].predict(X), dtype=np.float64)
        p50 = np.asarray(self.models[0.50].predict(X), dtype=np.float64)
        p90 = np.asarray(self.models[0.90].predict(X), dtype=np.float64)
        q10 = np.minimum(p50, p10)
        q90 = np.maximum(p50, p90)
        return q10, p50, q90

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        X = np.vstack([_featurize(f) for f in feats])
        q10, q50, q90 = self._raw_predict(X)
        q10 = np.minimum(q50, q10 - self.cqr_adj)
        q90 = np.maximum(q50, q90 + self.cqr_adj)
        return q10, q50, q90


def _m4_features(f: dict[str, Any]) -> np.ndarray:
    nh = float(f["n_hist"])
    shrink = nh / (nh + 2.0)
    w_med3 = float(f["w_med3"])
    w_ewma = float(f.get("w_ewma", w_med3))
    dw_ewma = max(-25.0, min(25.0, w_ewma - w_med3)) * shrink
    dw_lag = max(-35.0, min(35.0, float(f["dw_lag1"]))) * shrink
    w_rel = max(-40.0, min(40.0, float(f.get("w_rel_pool", 0.0)))) * shrink
    rev = float(f["w_lag1"]) - w_med3
    neg_rev = max(-35.0, min(0.0, rev)) * shrink
    pos_rev = min(35.0, max(0.0, rev)) * shrink
    pegged_x_wrel = (1.0 if int(f.get("national_line_pegged") or 0) == 1 else 0.0) * w_rel
    pool_dw = max(-20.0, min(20.0, float(f.get("pool_dw_T") or 0.0))) * shrink
    return np.asarray([
        dw_ewma,
        dw_lag,
        w_rel,
        float(f.get("caliber_changed", 0)) * shrink,
        float(f["has_subj_change_past"]) * shrink,
        neg_rev,
        pos_rev,
        pegged_x_wrel,
        pool_dw,
    ], dtype=np.float64)


def _m4_sigma(f: dict[str, Any]) -> float:
    return max(5.0, float(f.get("sigma_tilde") or (
        0.65 * float(f["w_vol3"]) + 0.35 * abs(float(f["dw_lag1"]))
        + 0.12 * max(0.0, float(f["w_lag1"]) - 25.0)
        + (5.0 if int(f.get("is_985", 0)) else 0.0)
    )))


def _m4_mondrian_keys(f: dict[str, Any]) -> tuple[tuple[str, str], str]:
    nh = "2+" if int(f["n_hist"]) >= 2 else "1"
    regime = "high" if (float(f["w_med3"]) >= 40.0 or int(f.get("is_985", 0)) == 1) else "low"
    return (nh, regime), regime


class M4AnchorResidualCQR:
    """PIT v2 零偏置收缩残差点预测 + 分层归一化 Mondrian CQR（最小组 n_g>=80）。"""

    name = "M4_anchor_residual_cqr"
    MIN_GROUP_CAL = 80

    def __init__(self, l2_mid: float = 200.0):
        self.l2_mid = l2_mid
        self.w50: np.ndarray | None = None
        self.sd: np.ndarray | None = None
        self.global_z: tuple[float, float] = (-2.0, 2.0)
        self.z_by_coarse: dict[str, tuple[float, float]] = {}
        self.z_by_fine: dict[tuple[str, str], tuple[float, float]] = {}
        self.cqr_adj: float = 0.0
        self.cqr_by_coarse: dict[str, float] = {}
        self.cqr_by_fine: dict[tuple[str, str], float] = {}

    def _pred_mid_arr(self, feats: list[dict[str, Any]]) -> np.ndarray:
        X = np.vstack([_m4_features(f) for f in feats])
        Xs = X / self.sd
        base = np.array([float(f["w_med3"]) for f in feats], dtype=np.float64)
        delta = np.clip(Xs @ self.w50, -10.0, 10.0)
        return base + delta

    def _raw_predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        q50 = self._pred_mid_arr(feats)
        sig = np.array([_m4_sigma(f) for f in feats], dtype=np.float64)
        zlo = np.empty(len(feats), dtype=np.float64)
        zhi = np.empty(len(feats), dtype=np.float64)
        for i, f in enumerate(feats):
            fk, ck = _m4_mondrian_keys(f)
            a, b = self.z_by_fine.get(fk, self.z_by_coarse.get(ck, self.global_z))
            zlo[i] = a
            zhi[i] = b
        q10 = np.minimum(q50, q50 + zlo * sig)
        q90 = np.maximum(q50, q50 + zhi * sig)
        return q10, q50, q90, sig

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        fit_pool = train_samples or cal_samples
        feats = [s["feat"] for s in fit_pool]
        X = np.vstack([_m4_features(f) for f in feats])
        self.sd = np.where(np.std(X, axis=0) < 1e-6, 1.0, np.std(X, axis=0))
        Xs = X / self.sd
        y = np.array([s["y"] for s in fit_pool], dtype=np.float64)
        base = np.array([float(f["w_med3"]) for f in feats], dtype=np.float64)
        sig = np.array([_m4_sigma(f) for f in feats], dtype=np.float64)

        # 零截距 L1 中位收缩回归（仅学局部均回与平滑修正，防跨年宏观漂移过拟合）
        w = np.zeros(Xs.shape[1], dtype=np.float64)
        m_w = np.zeros_like(w)
        v_w = np.zeros_like(w)
        b1, b2, eps = 0.9, 0.999, 1e-8
        r = y - base
        n = max(1, len(fit_pool))
        for t in range(1, 301):
            err = r - (Xs @ w)
            g_pred = np.where(err > 0.0, -0.5, np.where(err < 0.0, 0.5, 0.0))
            gw = (Xs.T @ g_pred) / n + (self.l2_mid / n) * w
            m_w = b1 * m_w + (1.0 - b1) * gw
            v_w = b2 * v_w + (1.0 - b2) * (gw * gw)
            w -= 0.04 * (m_w / (1.0 - b1 ** t)) / (np.sqrt(v_w / (1.0 - b2 ** t)) + eps)
        self.w50 = w

        # 经验分层归一化残差分位（限幅防极端稀疏年份外推，交 Split CQR 单调对齐）
        q50_tr = self._pred_mid_arr(feats)
        z_tr = (y - q50_tr) / sig
        def _bounded_zq(vals: list[float] | np.ndarray) -> tuple[float, float]:
            lo = max(-2.0, min(-0.4, float(np.quantile(vals, 0.12))))
            hi = min(2.0, max(0.4, float(np.quantile(vals, 0.88))))
            return lo, hi
        self.global_z = _bounded_zq(z_tr)
        coarse_z: dict[str, list[float]] = {}
        fine_z: dict[tuple[str, str], list[float]] = {}
        for f, zv in zip(feats, z_tr):
            fk, ck = _m4_mondrian_keys(f)
            coarse_z.setdefault(ck, []).append(float(zv))
            fine_z.setdefault(fk, []).append(float(zv))
        self.z_by_coarse = {
            k: _bounded_zq(v)
            for k, v in coarse_z.items() if len(v) >= 40
        }
        self.z_by_fine = {
            k: _bounded_zq(v)
            for k, v in fine_z.items() if len(v) >= 40
        }

        self.cqr_adj = 0.0
        self.cqr_by_coarse = {}
        self.cqr_by_fine = {}
        self.fine_weights: dict[tuple[str, str], float] = {}
        if cal_samples:
            cal_feats = [s["feat"] for s in cal_samples]
            yc = np.array([s["y"] for s in cal_samples], dtype=np.float64)
            q10, _, q90, sig_c = self._raw_predict(cal_feats)
            scores = np.maximum(q10 - yc, yc - q90) / sig_c
            self.cqr_adj = _conformal_margin(scores, alpha=0.20)
            coarse_map: dict[str, list[float]] = {}
            fine_map: dict[tuple[str, str], list[float]] = {}
            for f, sc in zip(cal_feats, scores):
                fk, ck = _m4_mondrian_keys(f)
                coarse_map.setdefault(ck, []).append(float(sc))
                fine_map.setdefault(fk, []).append(float(sc))
            self.cqr_by_coarse = {
                k: _conformal_margin(np.asarray(v, dtype=np.float64), alpha=0.20)
                for k, v in coarse_map.items() if len(v) >= self.MIN_GROUP_CAL
            }
            for k, v in fine_map.items():
                if len(v) >= self.MIN_GROUP_CAL:
                    self.cqr_by_fine[k] = _conformal_margin(np.asarray(v, dtype=np.float64), alpha=0.20)
                    self.fine_weights[k] = len(v) / (len(v) + 120.0)

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        q10, q50, q90, sig = self._raw_predict(feats)
        adjs = []
        for f, s in zip(feats, sig):
            fk, ck = _m4_mondrian_keys(f)
            base_adj = self.cqr_by_coarse.get(ck, self.cqr_adj)
            if fk in self.cqr_by_fine:
                wf = self.fine_weights.get(fk, 0.5)
                adj = wf * self.cqr_by_fine[fk] + (1.0 - wf) * base_adj
            else:
                adj = base_adj
            adjs.append(adj * s)
        adj_arr = np.asarray(adjs, dtype=np.float64)
        return (
            np.minimum(q50, q10 - adj_arr),
            q50,
            np.maximum(q50, q90 + adj_arr),
        )


_SHOCK_DIM = 12


def _scale_factor(f: dict[str, Any]) -> float:
    return float(f.get("full_score_scale") or 500) / 500.0


def _norm_feat_for_anchor(f: dict[str, Any]) -> dict[str, Any]:
    """将 300 分制样本按比例缩放到 500 分制等价尺度供 Stage-1 锚点学习，不改原字典。"""
    sc = _scale_factor(f)
    if abs(sc - 1.0) < 1e-6:
        return f
    inv = 1.0 / sc
    return {
        **f,
        "w_lag1": float(f["w_lag1"]) * inv,
        "w_lag2": float(f.get("w_lag2", f["w_lag1"])) * inv,
        "w_med3": float(f["w_med3"]) * inv,
        "w_ewma": float(f.get("w_ewma", f["w_med3"])) * inv,
        "dw_lag1": float(f["dw_lag1"]) * inv,
        "w_vol3": float(f["w_vol3"]) * inv,
        "w_vol5": float(f.get("w_vol5", f["w_vol3"])) * inv,
        "w_rel_pool": float(f.get("w_rel_pool", 0.0)) * inv,
        "sigma_tilde": max(5.0, float(f.get("sigma_tilde", 5.0)) * inv),
    }


def _m5_shock_features(f: dict[str, Any]) -> np.ndarray:
    """Stage-2 已知外生冲击特征（仅 2024+ 完整截面使用，严防缺失代理与跨口径翻倍伪相关）。"""
    sc = _scale_factor(f)
    inv = 1.0 / sc
    if _is_plan_caliber_suspect(f):
        log_pr, exp30, shr30 = 0.0, 0.0, 0.0
    else:
        pr = f.get("plan_ratio_next")
        log_pr = float(f.get("log_plan_ratio_next") or 0.0)
        log_pr = max(-1.5, min(1.5, log_pr))
        exp30 = 1.0 if (pr is not None and float(pr) >= 1.30) else 0.0
        shr30 = 1.0 if (pr is not None and float(pr) <= 0.70) else 0.0
    ex_r = float(f.get("exempt_ratio") or 0.0)
    ctype = str(f.get("subj_change_next_type") or "")
    is_to_408 = 1.0 if "改考408" in ctype else 0.0
    is_from_408 = 1.0 if "408改自命题" in ctype else 0.0
    is_swap = 1.0 if "换课" in ctype else 0.0
    is_other_subj = 1.0 if (ctype and not is_to_408 and not is_from_408 and not is_swap) else 0.0
    prev_rev = max(-30.0, min(30.0, (float(f["w_lag1"]) - float(f["w_med3"])) * inv)) / 15.0
    pn = f.get("plan_count_next")
    small_pool = 1.0 if (pn is not None and int(pn) <= 5) else 0.0
    peer_408 = max(0.0, min(1.0, float(f.get("peer_408_pressure") or 0.0)))
    rr_norm = max(0.0, min(1.0, float(f.get("retest_ratio_norm") or 0.0)))
    return np.asarray([
        log_pr, exp30, shr30, ex_r,
        is_to_408, is_from_408, is_other_subj,
        prev_rev, small_pool, is_swap,
        peer_408, rr_norm,
    ], dtype=np.float64)


_TAIL_DIM = 16


def _m5_tail_features(f: dict[str, Any]) -> np.ndarray:
    """爆冷/暴热尾部二分类特征：12 维冲击特征 + 波动度/同层高度/贴国家线/高校层次。"""
    base12 = _m5_shock_features(f)
    sc = _scale_factor(f)
    inv = 1.0 / sc
    vol_norm = min(2.0, max(0.0, float(f.get("w_vol3") or 0.0) * inv / 15.0))
    rel_pool_norm = max(-2.0, min(2.0, float(f.get("w_rel_pool") or 0.0) * inv / 25.0))
    is_pegged = 1.0 if int(f.get("national_line_pegged") or 0) == 1 else 0.0
    is_high_tier = 1.0 if int(f.get("tier_code") or 1) >= 2 else 0.0
    return np.concatenate([
        base12,
        np.asarray([vol_norm, rel_pool_norm, is_pegged, is_high_tier], dtype=np.float64),
    ])


def _fit_l1_shock_residual(X: np.ndarray, res: np.ndarray, *, l2: float = 320.0, steps: int = 240) -> np.ndarray:
    """零截距 L1 中位收缩回归（优化 MAE/Pinball_q50，避免极端冲击把平稳样本拉离条件中位数）。"""
    w = np.zeros(X.shape[1], dtype=np.float64)
    m_w = np.zeros_like(w)
    v_w = np.zeros_like(w)
    n = max(1, len(res))
    b1, b2, eps = 0.9, 0.999, 1e-8
    for t in range(1, steps + 1):
        err = res - (X @ w)
        g_pred = np.where(err > 0.0, -0.5, np.where(err < 0.0, 0.5, 0.0))
        gw = (X.T @ g_pred) / n + (l2 / n) * w
        m_w = b1 * m_w + (1.0 - b1) * gw
        v_w = b2 * v_w + (1.0 - b2) * (gw * gw)
        w -= 0.03 * (m_w / (1.0 - b1 ** t)) / (np.sqrt(v_w / (1.0 - b2 ** t)) + eps)
    return w


def _sigmoid(z: np.ndarray | float) -> np.ndarray | float:
    zc = np.clip(z, -20.0, 20.0)
    return 1.0 / (1.0 + np.exp(-zc))


def _fit_l2_logistic(X: np.ndarray, y: np.ndarray, *, prior_p: float,
                     l2: float = 80.0, steps: int = 160) -> tuple[np.ndarray, float]:
    p0 = max(0.02, min(0.98, float(prior_p)))
    b0 = math.log(p0 / (1.0 - p0))
    w = np.zeros(X.shape[1], dtype=np.float64)
    b = b0
    m_w = np.zeros_like(w)
    v_w = np.zeros_like(w)
    m_b = v_b = 0.0
    n = max(1, len(y))
    for t in range(1, steps + 1):
        p = _sigmoid(X @ w + b)
        diff = p - y
        gw = (X.T @ diff) / n + (l2 / n) * w
        gb = float(np.mean(diff)) + (10.0 / n) * (b - b0)
        m_w = 0.9 * m_w + 0.1 * gw
        v_w = 0.999 * v_w + 0.001 * (gw * gw)
        m_b = 0.9 * m_b + 0.1 * gb
        v_b = 0.999 * v_b + 0.001 * (gb * gb)
        w -= 0.05 * (m_w / (1.0 - 0.9 ** t)) / (np.sqrt(v_w / (1.0 - 0.999 ** t)) + 1e-8)
        b -= 0.05 * (m_b / (1.0 - 0.9 ** t)) / (math.sqrt(v_b / (1.0 - 0.999 ** t)) + 1e-8)
    return w, float(b)


def _fit_platt(logits: np.ndarray, y: np.ndarray) -> tuple[float, float]:
    """2 参数 Platt Scaling（Adam 优化防欠收敛，同时防 Isotonic 小样本阶梯过拟合）。"""
    if len(logits) < 30 or float(np.std(logits)) < 1e-4 or float(np.sum(y)) < 3:
        return 1.0, 0.0
    a, b = 1.0, 0.0
    ma = va = mb = vb = 0.0
    n = float(len(y))
    for t in range(1, 261):
        p = _sigmoid(a * logits + b)
        diff = p - y
        ga = float(np.dot(diff, logits)) / n + 2.0 * (a - 1.0) / n
        gb = float(np.mean(diff)) + 2.0 * b / n
        ma = 0.9 * ma + 0.1 * ga
        va = 0.999 * va + 0.001 * ga * ga
        mb = 0.9 * mb + 0.1 * gb
        vb = 0.999 * vb + 0.001 * gb * gb
        a -= 0.04 * (ma / (1.0 - 0.9 ** t)) / (math.sqrt(va / (1.0 - 0.999 ** t)) + 1e-8)
        b -= 0.04 * (mb / (1.0 - 0.9 ** t)) / (math.sqrt(vb / (1.0 - 0.999 ** t)) + 1e-8)
        a = max(0.2, min(2.5, a))
        b = max(-2.5, min(2.5, b))
    return float(a), float(b)


def _shock_stratum(f: dict[str, Any]) -> tuple[str, str]:
    scale_key = "300" if int(f.get("full_score_scale") or 500) == 300 else "500"
    pn = f.get("plan_count_next")
    ctype = str(f.get("subj_change_next_type") or "")
    has_shock = bool(
        ctype
        or _m7_safe_plan_shock(f)
        or (pn is not None and int(pn) <= 5 and not _is_plan_caliber_suspect(f))
    )
    return (scale_key, "shock" if has_shock else "calm")


def _shock_hier_strata(
    f: dict[str, Any],
) -> tuple[tuple[str, str, str, str], tuple[str, str, str], tuple[str, str]]:
    """分级 Mondrian Conformal 键：细分 -> 层次 -> 粗层，防止低波动普通校主导 211/0854 分位。"""
    scale_key, regime = _shock_stratum(f)
    tier = "985" if int(f.get("is_985") or 0) == 1 else ("211" if int(f.get("is_211") or 0) == 1 else "other")
    deg = "0854" if int(f.get("degree_is_0854") or 0) == 1 else "std"
    return (scale_key, tier, deg, regime), (scale_key, tier, regime), (scale_key, regime)


def _shock_drivers(f: dict[str, Any], p_boom: float, p_bust: float) -> list[str]:
    drivers: list[str] = []
    ctype = str(f.get("subj_change_next_type") or "")
    if "改考408" in ctype:
        drivers.append("初试改考408（易劝退部分考生出现降分爆冷，但试题难度与门槛同步上升）")
    elif "408改自命题" in ctype:
        drivers.append("408改考自命题（历年常见考生回流扎堆，存在涨分暴热风险）")
    elif "换课" in ctype:
        drivers.append("考试科目换课调整（历史呈现极高双尾剧震，建议严控保底仓位）")
    elif ctype:
        drivers.append(f"初试科目调整（{ctype}）")

    pr = f.get("plan_ratio_next")
    pn = f.get("plan_count_next")
    pl = f.get("plan_count_latest")
    cal_suspect = _is_plan_caliber_suspect(f)
    if cal_suspect and pr is not None:
        drivers.append("招生计划数值较上年出现跨口径/翻倍突变（疑似推免或统计口径差异，已屏蔽缩招/扩招特征，请核实官网）")
    elif pr is not None:
        pct_chg = round((float(pr) - 1.0) * 100)
        if pct_chg >= 30:
            drivers.append(f"招生名额较上期扩招 +{pct_chg}%（历年大幅扩招常现“吸粉扎堆”涨分风险）")
        elif pct_chg <= -30:
            drivers.append(f"招生名额缩招 {pct_chg}%（统考容错空间收缩）")
    if pn is not None and int(pn) <= 5 and not cal_suspect:
        drivers.append(f"统考拟招仅 {int(pn)} 人（极小名额样本，单人分数波动极大）")
    if str(f.get("exam_type") or "") == "22408":
        drivers.append("22408 卷型（英二+数二+408 扎堆热度高，实测波动显著高于 11408 与自命题）")

    ex_r = f.get("exempt_ratio")
    if ex_r is not None and float(ex_r) >= 0.50:
        drivers.append(f"推免占总计划 {round(float(ex_r) * 100)}%（统考剩余竞争池较窄）")

    rev = float(f["w_lag1"]) - float(f["w_med3"])
    sc = _scale_factor(f)
    if rev <= -15.0 * sc:
        drivers.append("上一年显著低于近3年中位（存在“大小年”均值反弹回补可能）")
    elif rev >= 15.0 * sc:
        drivers.append("上一年显著高于近3年中位（关注高分劝退回调可能）")

    if int(f.get("national_line_pegged") or 0) == 1:
        drivers.append("历年院线贴国家线（初试过线压力低，实际淘汰集中在复试环节）")
    rr = f.get("retest_ratio")
    if rr is not None and float(rr) >= 1.8:
        drivers.append(f"历史复试淘汰比约 {float(rr):.2f}:1（复试竞争较激烈）")
    if float(f.get("peer_408_pressure") or 0.0) >= 0.25 and "改考408" not in ctype:
        drivers.append("同专业友校集中改考408（存在自命题生源分流与调剂外溢波动）")
    if not drivers and p_boom >= 0.18:
        drivers.append("所处分层与近期斜率呈现上行抬分趋势")
    elif not drivers and p_bust >= 0.17:
        drivers.append("近期高位回调迹象明显，具备一定低位观察空间")
    return drivers[:4]


class M5RegimeCQRTail:
    """两阶段残差解耦预测模型：M4+ 全历史锚点 + 2024+ 冲击残差、贝叶斯收缩双尾概率与非对称 Mondrian CQR。"""

    name = "M5_regime_cqr_tail"
    MIN_STRATUM_CAL = 60
    MIN_HIER_CAL = 45
    # 分层 Mondrian 平滑结构参数：
    # SHRINK_K=0 为硬 fallback；>0 时 fine→mid→coarse 按 w=n/(n+K) 做经验贝叶斯凸组合，避免小样本层极端分位；
    # TAIL_ALPHA 为双侧尾部覆盖率分位（越小 → 分位越高 → 区间越宽），0.088 为本轮扫描选定值。
    SHRINK_K = 0.0
    TAIL_ALPHA = 0.088
    EB_K = 40.0

    def __init__(self, l2_shock: float = 320.0):
        self.l2_shock = l2_shock
        self.anchor = M4AnchorResidualCQR()
        self.w_res = np.zeros(_SHOCK_DIM, dtype=np.float64)
        self.w_boom = np.zeros(_TAIL_DIM, dtype=np.float64)
        self.b_boom = -2.0
        self.w_bust = np.zeros(_TAIL_DIM, dtype=np.float64)
        self.b_bust = -2.1
        self.platt_boom: tuple[float, float] = (1.0, 0.0)
        self.platt_bust: tuple[float, float] = (1.0, 0.0)
        self.cluster_priors: dict[str, tuple[float, float]] = {}
        self.global_asym: tuple[float, float] = (0.0, 0.0)
        self.stratum_asym: dict[tuple[str, str], tuple[float, float]] = {}
        self.mid_asym: dict[tuple[str, str, str], tuple[float, float]] = {}
        self.fine_asym: dict[tuple[str, str, str, str], tuple[float, float]] = {}
        self.mid_n: dict[tuple[str, str, str], int] = {}
        self.fine_n: dict[tuple[str, str, str, str], int] = {}

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        # Stage 1：全历史稳定锚点（按满分比例归一到 500 分制尺度）
        tr_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in train_samples
        ]
        cal_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in cal_samples
        ]
        self.anchor.fit(tr_s1, cal_s1)

        # Stage 2：严格隔离在 2024+ 完整计划/改考截面（若离线单测样本仅 <2024 且总量小则退化全样本）
        pool = train_samples or cal_samples
        stage2 = [s for s in pool if int(s.get("eval_year") or 0) >= 2024]
        if len(stage2) < 80:
            stage2 = pool

        feats2 = [s["feat"] for s in stage2]
        y_norm = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(stage2, feats2)], dtype=np.float64)
        prev_norm = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in feats2], dtype=np.float64)
        _, q50_base, _ = self.anchor.predict([_norm_feat_for_anchor(f) for f in feats2])
        res = y_norm - q50_base
        X2 = np.vstack([_m5_shock_features(f) for f in feats2])
        # 点残差仅学习外生冲击列（置零 7=prev_rev 与 9=is_swap，由 Stage-1 处理历史均回；并用 L1 中位回归对齐 MAE）
        X_reg = X2.copy()
        X_reg[:, 7] = 0.0
        X_reg[:, 9] = 0.0
        self.w_res = _fit_l1_shock_residual(X_reg, res, l2=self.l2_shock)
        n_from408 = float(np.sum(X_reg[:, 5] > 0.5))
        self.w_res[5] *= n_from408 / (n_from408 + self.EB_K)

        # 5 大宏观簇先验与 16 维尾部爆冷/暴热二分类概率头
        y_boom = (y_norm - prev_norm >= 15.0).astype(np.float64)
        y_bust = (y_norm - prev_norm <= -15.0).astype(np.float64)
        g_boom = float(np.mean(y_boom)) if len(y_boom) else 0.12
        g_bust = float(np.mean(y_bust)) if len(y_bust) else 0.11
        cl_map: dict[str, list[tuple[float, float]]] = {}
        for f, bo, bu in zip(feats2, y_boom, y_bust):
            cl = str(f.get("macro_cluster") or "eng_sci")
            cl_map.setdefault(cl, []).append((float(bo), float(bu)))
        self.cluster_priors = {}
        for cl, pairs in cl_map.items():
            nc = float(len(pairs))
            sh = nc / (nc + self.EB_K)
            mbo = sum(x[0] for x in pairs) / nc
            mbu = sum(x[1] for x in pairs) / nc
            self.cluster_priors[cl] = (sh * mbo + (1.0 - sh) * g_boom, sh * mbu + (1.0 - sh) * g_bust)

        Xt2 = np.vstack([_m5_tail_features(f) for f in feats2])
        Xt2[:, 9] = 0.0
        self.w_boom, self.b_boom = _fit_l2_logistic(Xt2, y_boom, prior_p=g_boom, l2=60.0, steps=220)
        self.w_bust, self.b_bust = _fit_l2_logistic(Xt2, y_bust, prior_p=g_bust, l2=60.0, steps=220)
        n_to408 = float(np.sum(Xt2[:, 4] > 0.5))
        for arr in (self.w_boom, self.w_bust):
            arr[4] *= n_to408 / (n_to408 + self.EB_K)
            arr[5] *= n_from408 / (n_from408 + self.EB_K)

        # 校准集上跑 Platt 概率校准 + 非对称 Mondrian Conformal 残差调整
        cal_use = [s for s in (cal_samples or stage2) if int(s.get("eval_year") or 2024) >= 2024] or (cal_samples or stage2)
        cf = [s["feat"] for s in cal_use]
        yc_norm = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(cal_use, cf)], dtype=np.float64)
        pc_norm = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in cf], dtype=np.float64)
        Xtc = np.vstack([_m5_tail_features(f) for f in cf])
        Xtc[:, 9] = 0.0
        self.platt_boom = _fit_platt(Xtc @ self.w_boom + self.b_boom, (yc_norm - pc_norm >= 15.0).astype(np.float64))
        self.platt_bust = _fit_platt(Xtc @ self.w_bust + self.b_bust, (yc_norm - pc_norm <= -15.0).astype(np.float64))

        q10_c, q50_c, q90_c, sig_c = self._raw_norm_predict(cf)
        lo_scores = (q10_c - yc_norm) / sig_c
        hi_scores = (yc_norm - q90_c) / sig_c
        # 双侧各 10% 尾部分位（合计 80% 覆盖）
        self.global_asym = (
            _conformal_margin(lo_scores, alpha=self.TAIL_ALPHA),
            _conformal_margin(hi_scores, alpha=self.TAIL_ALPHA),
        )
        by_st: dict[tuple[str, str], tuple[list[float], list[float]]] = {}
        by_mid: dict[tuple[str, str, str], tuple[list[float], list[float]]] = {}
        by_fine: dict[tuple[str, str, str, str], tuple[list[float], list[float]]] = {}
        for f, ls, hs in zip(cf, lo_scores, hi_scores):
            fk, mk, st = _shock_hier_strata(f)
            by_st.setdefault(st, ([], []))
            by_st[st][0].append(float(ls))
            by_st[st][1].append(float(hs))
            by_mid.setdefault(mk, ([], []))
            by_mid[mk][0].append(float(ls))
            by_mid[mk][1].append(float(hs))
            by_fine.setdefault(fk, ([], []))
            by_fine[fk][0].append(float(ls))
            by_fine[fk][1].append(float(hs))
        self.stratum_asym = {
            st: (
                _conformal_margin(np.asarray(lvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
                _conformal_margin(np.asarray(hvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
            )
            for st, (lvals, hvals) in by_st.items() if len(lvals) >= self.MIN_STRATUM_CAL
        }
        self.mid_asym = {}
        self.mid_n = {}
        for mk, (lvals, hvals) in by_mid.items():
            n_m = len(lvals)
            if n_m >= self.MIN_HIER_CAL:
                self.mid_n[mk] = n_m
                self.mid_asym[mk] = (
                    _conformal_margin(np.asarray(lvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
                    _conformal_margin(np.asarray(hvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
                )
        self.fine_asym = {}
        self.fine_n = {}
        for fk, (lvals, hvals) in by_fine.items():
            n_f = len(lvals)
            if n_f >= self.MIN_HIER_CAL:
                self.fine_n[fk] = n_f
                self.fine_asym[fk] = (
                    _conformal_margin(np.asarray(lvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
                    _conformal_margin(np.asarray(hvals, dtype=np.float64), alpha=self.TAIL_ALPHA),
                )

    def _raw_norm_predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        norm_feats = [_norm_feat_for_anchor(f) for f in feats]
        q10_b, q50_b, q90_b = self.anchor.predict(norm_feats)
        sig_b = np.array([_m4_sigma(nf) for nf in norm_feats], dtype=np.float64)
        X = np.vstack([_m5_shock_features(f) for f in feats])
        X_reg = X.copy()
        X_reg[:, 7] = 0.0
        X_reg[:, 9] = 0.0
        delta_s = np.clip(X_reg @ self.w_res, -8.0, 8.0)
        q50 = q50_b + delta_s
        # 换课引发方差膨胀 1.6x
        mult = np.where(X[:, 9] > 0.5, 1.6, 1.0)
        sig = sig_b * mult
        q10 = np.minimum(q50, q10_b + delta_s - (sig - sig_b) * 0.5)
        q90 = np.maximum(q50, q90_b + delta_s + (sig - sig_b) * 0.5)
        return q10, q50, q90, sig

    def predict_full(self, feats: list[dict[str, Any]]) -> dict[str, Any]:
        if not feats:
            empty = np.asarray([], dtype=np.float64)
            return {"q10": empty, "q50": empty, "q90": empty,
                    "p_boom": empty, "p_bust": empty, "drivers": []}
        q10_n, q50_n, q90_n, sig_n = self._raw_norm_predict(feats)
        scales = np.array([_scale_factor(f) for f in feats], dtype=np.float64)
        lo_adjs = []
        hi_adjs = []
        for f, s in zip(feats, sig_n):
            fk, mk, ck = _shock_hier_strata(f)
            coarse = self.stratum_asym.get(ck, self.global_asym)
            if mk in self.mid_asym:
                wm = self.mid_n[mk] / (self.mid_n[mk] + self.SHRINK_K) if self.SHRINK_K > 0 else 1.0
                mid = (wm * self.mid_asym[mk][0] + (1.0 - wm) * coarse[0],
                       wm * self.mid_asym[mk][1] + (1.0 - wm) * coarse[1])
            else:
                mid = coarse
            if fk in self.fine_asym:
                wf = self.fine_n[fk] / (self.fine_n[fk] + self.SHRINK_K) if self.SHRINK_K > 0 else 1.0
                fine = (wf * self.fine_asym[fk][0] + (1.0 - wf) * mid[0],
                        wf * self.fine_asym[fk][1] + (1.0 - wf) * mid[1])
            else:
                fine = mid
            la, ha = fine
            lo_adjs.append(la * s)
            hi_adjs.append(ha * s)
        q10_f = np.minimum(q50_n, q10_n - np.asarray(lo_adjs, dtype=np.float64)) * scales
        q50_f = q50_n * scales
        q90_f = np.maximum(q50_n, q90_n + np.asarray(hi_adjs, dtype=np.float64)) * scales

        Xt = np.vstack([_m5_tail_features(f) for f in feats])
        Xt[:, 9] = 0.0
        a_bo, b_bo = self.platt_boom
        a_bu, b_bu = self.platt_bust
        p_bo = _sigmoid(a_bo * (Xt @ self.w_boom + self.b_boom) + b_bo)
        p_bu = _sigmoid(a_bu * (Xt @ self.w_bust + self.b_bust) + b_bu)
        # 对宏簇先验做轻量贝叶斯微调（8% 簇先验锚 + 92% 个体校准预测），保留 Platt 校准度并防跨学科极端外推
        p_boom_out = np.empty(len(feats), dtype=np.float64)
        p_bust_out = np.empty(len(feats), dtype=np.float64)
        drivers_all: list[list[str]] = []
        for i, f in enumerate(feats):
            cl = str(f.get("macro_cluster") or "eng_sci")
            c_bo, c_bu = self.cluster_priors.get(cl, (0.12, 0.11))
            pb1 = float(np.clip(0.92 * p_bo[i] + 0.08 * c_bo, 0.01, 0.95))
            pb2 = float(np.clip(0.92 * p_bu[i] + 0.08 * c_bu, 0.01, 0.95))
            p_boom_out[i] = round(pb1, 4)
            p_bust_out[i] = round(pb2, 4)
            drivers_all.append(_shock_drivers(f, pb1, pb2))
        return {
            "q10": q10_f,
            "q50": q50_f,
            "q90": q90_f,
            "p_boom": p_boom_out,
            "p_bust": p_bust_out,
            "drivers": drivers_all,
        }

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        out = self.predict_full(feats)
        return out["q10"], out["q50"], out["q90"]


def _roc_auc_np(y: np.ndarray, p: np.ndarray) -> float:
    pos = y > 0.5
    n_pos = int(np.sum(pos))
    n_neg = int(len(y) - n_pos)
    if n_pos == 0 or n_neg == 0:
        return 0.5
    order = np.argsort(p)
    ranks = np.empty_like(order, dtype=np.float64)
    ranks[order] = np.arange(1, len(p) + 1, dtype=np.float64)
    sp = p[order]
    i, n = 0, len(sp)
    while i < n:
        j = i + 1
        while j < n and sp[j] == sp[i]:
            j += 1
        if j - i > 1:
            ranks[order[i:j]] = 0.5 * (i + 1 + j)
        i = j
    return round((float(np.sum(ranks[pos])) - n_pos * (n_pos + 1) / 2.0) / (n_pos * n_neg), 4)


def _topk_precision_np(y: np.ndarray, p: np.ndarray, k: int = 20) -> float:
    if len(y) == 0:
        return 0.0
    idx = np.argsort(-p)[: min(k, len(y))]
    return round(float(np.mean(y[idx])), 4)


def _m6_shock_features(f: dict[str, Any]) -> np.ndarray:
    """S2 严格外生冲击 + 考研非线性交互特征（保留 Stage-1 均回分工，不重复计数）。"""
    base12 = _m5_shock_features(f)
    prev_rev = base12[7]
    log_pr = base12[0]
    is_to_408 = base12[4]
    is_high_tier = 1.0 if int(f.get("tier_code") or 1) >= 2 else 0.0
    bust_x_exp = max(0.0, -prev_rev) * max(0.0, log_pr)
    boom_x_shr = max(0.0, prev_rev) * max(0.0, -log_pr)
    tier_x_408 = is_high_tier * is_to_408
    return np.concatenate([base12, np.asarray([bust_x_exp, boom_x_shr, tier_x_408], dtype=np.float64)])


def _m6_tail_features(f: dict[str, Any]) -> np.ndarray:
    """S2 26 维非线性交互双尾概率特征（大小年×扩招、层次×均回、高分带 w>=40）。"""
    base16 = _m5_tail_features(f)
    sc = _scale_factor(f)
    inv = 1.0 / sc
    w_lag = float(f["w_lag1"]) * inv
    prev_rev = base16[7]
    log_pr = base16[0]
    is_to_408 = base16[4]
    vol_norm = base16[12]
    rel_pool = base16[13]
    is_pegged = base16[14]
    is_high_tier = base16[15]

    w_high = 1.0 if w_lag >= 40.0 else 0.0
    w_mid = 1.0 if (15.0 <= w_lag < 40.0) else 0.0
    w_ex40 = max(0.0, min(2.5, (w_lag - 40.0) / 30.0))
    bust_x_exp = max(0.0, -prev_rev) * max(0.0, log_pr)
    boom_x_shr = max(0.0, prev_rev) * max(0.0, -log_pr)
    tier_x_rev = is_high_tier * prev_rev
    tier_x_408 = is_high_tier * is_to_408
    high_x_rev = w_high * prev_rev
    rel_sq = rel_pool * abs(rel_pool)
    pegged_x_vol = is_pegged * vol_norm
    return np.concatenate([
        base16,
        np.asarray([
            w_high, w_mid, w_ex40, bust_x_exp, boom_x_shr,
            tier_x_rev, tier_x_408, high_x_rev, rel_sq, pegged_x_vol,
        ], dtype=np.float64),
    ])


def _m6_hier_keys(f: dict[str, Any]) -> tuple[tuple, tuple, tuple, tuple, tuple]:
    """S2/M6v2 5 级分层 Mondrian 键：改用稳健 w_med3 避开单年均值回归偏置，并保持 deg 优先于 w_band。"""
    sc = _scale_factor(f)
    scale_key, regime = _shock_stratum(f)
    w_med = float(f.get("w_med3", f["w_lag1"])) / sc
    w_band = "hi" if w_med >= 40.0 else "std"
    tier = "985" if int(f.get("is_985") or 0) == 1 else ("211" if int(f.get("is_211") or 0) == 1 else "other")
    deg = "0854" if int(f.get("degree_is_0854") or 0) == 1 else "std"
    return (
        (scale_key, tier, deg, w_band, regime),
        (scale_key, tier, deg, regime),
        (scale_key, tier, w_band, regime),
        (scale_key, tier, regime),
        (scale_key, regime),
    )


def _sym_guarded_margins(
    lv: np.ndarray, hv: np.ndarray, alpha: float, sym_w: float
) -> tuple[float, float]:
    """对称尾护栏：用联合对称分位数防止单年非对称波动导致单侧 margin 塌陷或转负。"""
    ql = _conformal_margin(lv, alpha=alpha)
    qh = _conformal_margin(hv, alpha=alpha)
    if sym_w <= 0.0:
        return ql, qh
    qs = _conformal_margin(np.maximum(lv, hv), alpha=min(0.45, 2.0 * alpha))
    return (
        (1.0 - sym_w) * ql + sym_w * max(ql, qs),
        (1.0 - sym_w) * qh + sym_w * max(qh, qs),
    )


def _m6_sigma(nf: dict[str, Any]) -> float:
    """M6 长窗波动增强尺度：对 n_hist>=4 院校补足 5 年超额波动（保持 q50 不变，修复长序列欠覆盖）。"""
    base_s = _m4_sigma(nf)
    nh = float(nf.get("n_hist") or 0)
    if nh < 4.0:
        return base_s
    sh5 = (nh - 3.0) / (nh + 2.0)
    v3 = float(nf.get("w_vol3") or 0.0)
    v5 = float(nf.get("w_vol5", v3))
    return max(5.0, base_s + 0.75 * sh5 * max(0.0, v5 - v3))


class M6HierNonlinearCQRTail:
    """S2/M6v2 候选模型：M4 全历史锚点 + 15 维外生交互 L1 残差 + 26 维非线性双尾概率头 + 5 级 EB 收缩对称护栏 Mondrian CQR。"""

    name = "M6_hier_nonlin_cqr"
    MIN_CAL = 20
    MIN_COARSE = 30
    TAIL_ALPHA = 0.095
    SYM_W = 0.40
    SHRINK_K = 80.0
    EB_K = 40.0

    def __init__(self, l2_shock: float = 320.0):
        self.l2_shock = l2_shock
        self.anchor = M4AnchorResidualCQR()
        self.w_res = np.zeros(15, dtype=np.float64)
        self.w_boom = np.zeros(26, dtype=np.float64)
        self.b_boom = -2.0
        self.w_bust = np.zeros(26, dtype=np.float64)
        self.b_bust = -2.1
        self.platt_boom: tuple[float, float] = (1.0, 0.0)
        self.platt_bust: tuple[float, float] = (1.0, 0.0)
        self.cluster_priors: dict[str, tuple[float, float]] = {}
        self.global_asym: tuple[float, float] = (0.0, 0.0)
        self.levels: list[dict[tuple, tuple[int, float, float]]] = [{}, {}, {}, {}, {}]

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        tr_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in train_samples
        ]
        cal_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in cal_samples
        ]
        self.anchor.fit(tr_s1, cal_s1)

        pool = train_samples or cal_samples
        stage2 = [s for s in pool if int(s.get("eval_year") or 0) >= 2024]
        if len(stage2) < 80:
            stage2 = pool

        feats2 = [s["feat"] for s in stage2]
        y_norm = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(stage2, feats2)], dtype=np.float64)
        prev_norm = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in feats2], dtype=np.float64)
        _, q50_base, _ = self.anchor.predict([_norm_feat_for_anchor(f) for f in feats2])
        res = y_norm - q50_base

        X2 = np.vstack([_m6_shock_features(f) for f in feats2])
        X_reg = X2.copy()
        X_reg[:, 7] = 0.0
        X_reg[:, 9] = 0.0
        self.w_res = _fit_l1_shock_residual(X_reg, res, l2=self.l2_shock)
        n_from408 = float(np.sum(X_reg[:, 5] > 0.5))
        self.w_res[5] *= n_from408 / (n_from408 + self.EB_K)

        y_boom = (y_norm - prev_norm >= 15.0).astype(np.float64)
        y_bust = (y_norm - prev_norm <= -15.0).astype(np.float64)
        g_boom = float(np.mean(y_boom)) if len(y_boom) else 0.12
        g_bust = float(np.mean(y_bust)) if len(y_bust) else 0.11
        cl_map: dict[str, list[tuple[float, float]]] = {}
        for f, bo, bu in zip(feats2, y_boom, y_bust):
            cl_map.setdefault(str(f.get("macro_cluster") or "eng_sci"), []).append((float(bo), float(bu)))
        self.cluster_priors = {}
        for cl, pairs in cl_map.items():
            nc = float(len(pairs))
            sh = nc / (nc + self.EB_K)
            self.cluster_priors[cl] = (
                sh * (sum(x[0] for x in pairs) / nc) + (1.0 - sh) * g_boom,
                sh * (sum(x[1] for x in pairs) / nc) + (1.0 - sh) * g_bust,
            )

        Xt2 = np.vstack([_m6_tail_features(f) for f in feats2])
        Xt2[:, 9] = 0.0
        self.w_boom, self.b_boom = _fit_l2_logistic(Xt2, y_boom, prior_p=g_boom, l2=85.0, steps=240)
        self.w_bust, self.b_bust = _fit_l2_logistic(Xt2, y_bust, prior_p=g_bust, l2=85.0, steps=240)
        n_to408 = float(np.sum(Xt2[:, 4] > 0.5))
        for arr in (self.w_boom, self.w_bust):
            arr[4] *= n_to408 / (n_to408 + self.EB_K)
            arr[5] *= n_from408 / (n_from408 + self.EB_K)

        cal_use = [s for s in (cal_samples or stage2) if int(s.get("eval_year") or 2024) >= 2024] or (cal_samples or stage2)
        cf = [s["feat"] for s in cal_use]
        yc_norm = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(cal_use, cf)], dtype=np.float64)
        pc_norm = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in cf], dtype=np.float64)
        Xtc = np.vstack([_m6_tail_features(f) for f in cf])
        Xtc[:, 9] = 0.0
        self.platt_boom = _fit_platt(Xtc @ self.w_boom + self.b_boom, (yc_norm - pc_norm >= 15.0).astype(np.float64))
        self.platt_bust = _fit_platt(Xtc @ self.w_bust + self.b_bust, (yc_norm - pc_norm <= -15.0).astype(np.float64))

        q10_c, q50_c, q90_c, sig_c = self._raw_norm_predict(cf)
        lo_scores = (q10_c - yc_norm) / sig_c
        hi_scores = (yc_norm - q90_c) / sig_c
        self.global_asym = _sym_guarded_margins(lo_scores, hi_scores, alpha=self.TAIL_ALPHA, sym_w=self.SYM_W)
        buckets: list[dict[tuple, tuple[list[float], list[float]]]] = [{}, {}, {}, {}, {}]
        for f, ls, hs in zip(cf, lo_scores, hi_scores):
            for idx, k in enumerate(_m6_hier_keys(f)):
                buckets[idx].setdefault(k, ([], []))
                buckets[idx][k][0].append(float(ls))
                buckets[idx][k][1].append(float(hs))
        mins = (self.MIN_CAL, self.MIN_CAL, self.MIN_CAL, self.MIN_CAL, self.MIN_COARSE)
        self.levels = []
        for idx, b in enumerate(buckets):
            lvl: dict[tuple, tuple[int, float, float]] = {}
            for k, (lv, hv) in b.items():
                if len(lv) >= mins[idx]:
                    ql, qh = _sym_guarded_margins(
                        np.asarray(lv, dtype=np.float64),
                        np.asarray(hv, dtype=np.float64),
                        alpha=self.TAIL_ALPHA,
                        sym_w=self.SYM_W,
                    )
                    lvl[k] = (len(lv), ql, qh)
            self.levels.append(lvl)

    def _raw_norm_predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
        norm_feats = [_norm_feat_for_anchor(f) for f in feats]
        q10_b, q50_b, q90_b = self.anchor.predict(norm_feats)
        sig_b = np.array([_m6_sigma(nf) for nf in norm_feats], dtype=np.float64)
        X = np.vstack([_m6_shock_features(f) for f in feats])
        X_reg = X.copy()
        X_reg[:, 7] = 0.0
        X_reg[:, 9] = 0.0
        delta_s = np.clip(X_reg @ self.w_res, -12.0, 12.0)
        q50 = q50_b + delta_s
        mult = np.where(X[:, 9] > 0.5, 1.6, 1.0)
        sig = sig_b * mult
        q10 = np.minimum(q50, q10_b + delta_s - (sig - sig_b) * 0.5)
        q90 = np.maximum(q50, q90_b + delta_s + (sig - sig_b) * 0.5)
        return q10, q50, q90, sig

    def predict_full(self, feats: list[dict[str, Any]]) -> dict[str, Any]:
        if not feats:
            empty = np.asarray([], dtype=np.float64)
            return {"q10": empty, "q50": empty, "q90": empty,
                    "p_boom": empty, "p_bust": empty, "drivers": []}
        q10_n, q50_n, q90_n, sig_n = self._raw_norm_predict(feats)
        scales = np.array([_scale_factor(f) for f in feats], dtype=np.float64)
        lo_adjs: list[float] = []
        hi_adjs: list[float] = []
        for f, s in zip(feats, sig_n):
            lo_m, hi_m = self.global_asym
            keys = _m6_hier_keys(f)
            # 自粗到细 Empirical-Bayes 分层收缩（global → L4 → L3 → L2 → L1 → L0）
            for idx in range(len(keys) - 1, -1, -1):
                entry = self.levels[idx].get(keys[idx])
                if entry is not None:
                    nk, ql, qh = entry
                    w_eb = float(nk) / (float(nk) + self.SHRINK_K)
                    lo_m = w_eb * ql + (1.0 - w_eb) * lo_m
                    hi_m = w_eb * qh + (1.0 - w_eb) * hi_m
            lo_adjs.append(lo_m * s)
            hi_adjs.append(hi_m * s)
        q10_f = np.minimum(q50_n, q10_n - np.asarray(lo_adjs, dtype=np.float64)) * scales
        q50_f = q50_n * scales
        q90_f = np.maximum(q50_n, q90_n + np.asarray(hi_adjs, dtype=np.float64)) * scales

        Xt = np.vstack([_m6_tail_features(f) for f in feats])
        Xt[:, 9] = 0.0
        a_bo, b_bo = self.platt_boom
        a_bu, b_bu = self.platt_bust
        p_bo = _sigmoid(a_bo * (Xt @ self.w_boom + self.b_boom) + b_bo)
        p_bu = _sigmoid(a_bu * (Xt @ self.w_bust + self.b_bust) + b_bu)
        p_boom_out = np.empty(len(feats), dtype=np.float64)
        p_bust_out = np.empty(len(feats), dtype=np.float64)
        drivers_all: list[list[str]] = []
        for i, f in enumerate(feats):
            cl = str(f.get("macro_cluster") or "eng_sci")
            c_bo, c_bu = self.cluster_priors.get(cl, (0.12, 0.11))
            pb1 = float(np.clip(0.92 * p_bo[i] + 0.08 * c_bo, 0.01, 0.95))
            pb2 = float(np.clip(0.92 * p_bu[i] + 0.08 * c_bu, 0.01, 0.95))
            p_boom_out[i] = round(pb1, 4)
            p_bust_out[i] = round(pb2, 4)
            drivers_all.append(_shock_drivers(f, pb1, pb2))
        return {
            "q10": q10_f,
            "q50": q50_f,
            "q90": q90_f,
            "p_boom": p_boom_out,
            "p_bust": p_bust_out,
            "drivers": drivers_all,
        }

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        out = self.predict_full(feats)
        return out["q10"], out["q50"], out["q90"]


def _is_plan_caliber_suspect(f: dict[str, Any]) -> bool:
    if int(f.get("plan_caliber_suspect") or 0) == 1:
        return True
    pr = f.get("plan_ratio_next")
    pl = f.get("plan_count_latest")
    if pr is not None and pl is not None:
        prf = float(pr)
        plf = float(pl)
        if plf >= 20 and (prf <= 0.30 or prf >= 3.0):
            return True
        cal_l = str(f.get("plan_caliber_latest") or "未知")
        cal_n = str(f.get("plan_caliber_next") or "未知")
        if plf >= 10 and cal_l != cal_n and ("未知" in (cal_l, cal_n) or "含推免" in cal_l):
            if (0.42 <= prf <= 0.59) or (1.70 <= prf <= 2.35):
                return True
    return False


def _m7_safe_plan_shock(f: dict[str, Any]) -> bool:
    if _is_plan_caliber_suspect(f):
        return False
    pr = f.get("plan_ratio_next")
    if pr is None:
        return False
    prf = float(pr)
    return prf >= 1.30 or prf <= 0.70


def _m7_robust_vol(f: dict[str, Any]) -> float:
    sc = _scale_factor(f)
    v3 = float(f.get("w_vol3") or 0.0) / sc
    v5 = float(f.get("w_vol5", v3 * sc)) / sc
    dw = abs(float(f.get("dw_lag1") or 0.0)) / sc
    nh = float(f.get("n_hist") or 1)
    sh = nh / (nh + 2.0)
    vol_hat = 0.50 * v3 + 0.25 * v5 + 0.25 * dw
    return max(3.5, min(28.0, sh * vol_hat + (1.0 - sh) * 8.0))


def _m7_tier(f: dict[str, Any]) -> str:
    if int(f.get("is_985") or 0) == 1:
        return "985"
    if int(f.get("is_211") or 0) == 1:
        return "211"
    return "other"


def _m7_fine_keys(f: dict[str, Any]) -> tuple[tuple, tuple, tuple, tuple]:
    sk = "s300" if int(f.get("full_score_scale") or 500) <= 320 else "s500"
    deg = "0854" if int(f.get("degree_is_0854") or 0) == 1 else "std"
    ctype = str(f.get("subj_change_next_type") or "")
    reg = "shock" if (ctype or _m7_safe_plan_shock(f)) else "calm"
    rv = _m7_robust_vol(f)
    vb = "hiV" if rv >= 14.0 else ("midV" if rv >= 7.0 else "loV")
    return ((sk, deg, reg), (sk, vb, reg), (sk, vb), (sk,))


def _v5_base_med_norm(f: dict[str, Any]) -> float:
    sc = _scale_factor(f)
    return float(f.get("w_base_med") if f.get("w_base_med") is not None else f.get("w_med3", f["w_lag1"])) / sc


def _v5_sigma_eb_norm(f: dict[str, Any]) -> float:
    sc = _scale_factor(f)
    if f.get("w_sigma_eb") is not None:
        return max(5.0, min(35.0, float(f["w_sigma_eb"]) / sc))
    return _m7_robust_vol(f)


def _v5_thr_norm(f: dict[str, Any]) -> float:
    return max(12.0, 1.5 * _v5_sigma_eb_norm(f))


def _v5_huber_features(f: dict[str, Any]) -> np.ndarray:
    sc = _scale_factor(f)
    inv = 1.0 / sc
    mu = _v5_base_med_norm(f)
    lag1 = float(f["w_lag1"]) * inv
    dev_mu = max(-45.0, min(45.0, lag1 - mu))
    dw1 = max(-45.0, min(45.0, float(f.get("dw_lag1") or 0.0) * inv))
    tier_n = float(int(f.get("tier_code") or 1) - 1)  # 0=other,1=211,2=985
    is_22408 = 1.0 if int(f.get("is_22408") or 0) == 1 else 0.0
    is_11408 = 1.0 if int(f.get("is_11408") or 0) == 1 else 0.0
    is_0854 = 1.0 if int(f.get("degree_is_0854") or 0) == 1 else 0.0
    is_peg_lag = 1.0 if int(f.get("is_peg_lag1") or (1 if lag1 == 0.0 else 0)) == 1 else 0.0
    ctype = str(f.get("subj_change_next_type") or "")
    to_408 = 1.0 if "改考408" in ctype else 0.0
    log_pr = 0.0 if _is_plan_caliber_suspect(f) else max(-1.2, min(1.2, float(f.get("log_plan_ratio_next") or 0.0)))
    peer_408 = max(0.0, min(1.0, float(f.get("peer_408_pressure") or 0.0)))
    return np.asarray([
        dev_mu, dev_mu * tier_n, dw1,
        is_22408, is_11408, is_0854,
        is_peg_lag, to_408, log_pr, peer_408,
    ], dtype=np.float64)


def _v5_tail_gbdt_features(f: dict[str, Any]) -> np.ndarray:
    h10 = _v5_huber_features(f)
    sc = _scale_factor(f)
    inv = 1.0 / sc
    mu = _v5_base_med_norm(f)
    lag1 = float(f["w_lag1"]) * inv
    sig = _v5_sigma_eb_norm(f)
    z_lag = max(-4.0, min(4.0, (lag1 - mu) / sig))
    tier_n = float(int(f.get("tier_code") or 1) - 1)
    n_h = float(f.get("n_hist") or 1)
    rel_pool = max(-45.0, min(45.0, float(f.get("w_rel_pool") or 0.0) * inv))
    return np.concatenate([h10, np.asarray([lag1, mu, sig, z_lag, tier_n, n_h, rel_pool], dtype=np.float64)])


def _fit_gbdt_prob(
    X: np.ndarray,
    y: np.ndarray,
    *,
    n_trees: int = 34,
    max_depth: int = 3,
    min_leaf: int = 40,
    lr: float = 0.12,
    l2: float = 35.0,
) -> tuple[float, list[tuple]]:
    n, d = X.shape
    p0 = float(np.clip(np.mean(y), 0.02, 0.45)) if n else 0.12
    base_logit = float(np.log(p0 / (1.0 - p0)))
    if n < 2 * min_leaf or float(np.sum(y)) < 15.0:
        return base_logit, []
    # Precompute 9 quantile thresholds per column once for speed
    col_ths = [np.unique(np.quantile(X[:, j], np.linspace(0.1, 0.9, 9))) for j in range(d)]
    F = np.full(n, base_logit, dtype=np.float64)
    trees: list[tuple] = []

    def _build(g: np.ndarray, h: np.ndarray, idx: np.ndarray, depth: int) -> tuple:
        gs = float(np.sum(g[idx]))
        hs = float(np.sum(h[idx]))
        if depth >= max_depth or len(idx) < 2 * min_leaf:
            return ("leaf", float(np.clip(gs / (hs + l2), -2.5, 2.5)))
        best_gain = 0.0
        best_split = None
        base_sc = (gs * gs) / (hs + l2)
        for j in range(d):
            ths = col_ths[j]
            if len(ths) == 0:
                continue
            col = X[idx, j]
            for th in ths:
                m = col <= th
                nl = int(np.sum(m))
                nr = len(idx) - nl
                if nl < min_leaf or nr < min_leaf:
                    continue
                gl = float(np.sum(g[idx[m]]))
                hl = float(np.sum(h[idx[m]]))
                gr = gs - gl
                hr = hs - hl
                gain = (gl * gl) / (hl + l2) + (gr * gr) / (hr + l2) - base_sc
                if gain > best_gain:
                    best_gain = gain
                    best_split = (j, float(th), idx[m], idx[~m])
        if best_split is None:
            return ("leaf", float(np.clip(gs / (hs + l2), -2.5, 2.5)))
        j, th, il, ir = best_split
        return ("node", j, th, _build(g, h, il, depth + 1), _build(g, h, ir, depth + 1))

    for _ in range(n_trees):
        p = _sigmoid(F)
        g = y - p
        h = np.maximum(p * (1.0 - p), 1e-4)
        tree = _build(g, h, np.arange(n), 0)
        trees.append(tree)
        upd = np.empty(n, dtype=np.float64)
        stack = [(tree, np.arange(n))]
        while stack:
            nd, ix = stack.pop()
            if nd[0] == "leaf":
                upd[ix] = nd[1]
            else:
                _, j, th, lt, rt = nd
                m = X[ix, j] <= th
                if np.any(m):
                    stack.append((lt, ix[m]))
                if np.any(~m):
                    stack.append((rt, ix[~m]))
        F += lr * upd
    return base_logit, trees


def _pred_gbdt_logit(base_logit: float, trees: list[tuple], X: np.ndarray, lr: float = 0.12) -> np.ndarray:
    out = np.full(X.shape[0], base_logit, dtype=np.float64)
    if not trees or X.shape[0] == 0:
        return out
    all_idx = np.arange(X.shape[0])
    for tree in trees:
        upd = np.empty(X.shape[0], dtype=np.float64)
        stack = [(tree, all_idx)]
        while stack:
            nd, ix = stack.pop()
            if nd[0] == "leaf":
                upd[ix] = nd[1]
            else:
                _, j, th, lt, rt = nd
                m = X[ix, j] <= th
                if np.any(m):
                    stack.append((lt, ix[m]))
                if np.any(~m):
                    stack.append((rt, ix[~m]))
        out += lr * upd
    return out


def _classify_regime_tag(f: dict[str, Any], q50_val: float) -> str:
    if int(f.get("national_line_pegged") or 0) == 1:
        return "pegged"
    sc = _scale_factor(f)
    mu = _v5_base_med_norm(f) * sc
    sig = _v5_sigma_eb_norm(f) * sc
    thr = max(12.0 * sc, 1.5 * sig)
    prev = float(f["w_lag1"])
    if q50_val <= mu - thr:
        return "true_bust"
    if prev >= mu + thr and q50_val <= mu - 0.5 * sig:
        return "revert_break_low"
    if prev >= mu + thr and q50_val <= prev - 10.0 * sc:
        return "revert_down"
    if q50_val >= mu + thr:
        return "true_boom"
    if prev <= mu - thr and q50_val >= prev + 10.0 * sc:
        return "revert_up"
    return "calm"


class M7CompactSplitCQRTail:
    """M7 v5 双轨紧凑型置信带模型：
    - 点预测轨：M4 锚点 + 正则 Huber-IRLS 残差（融合 dev_mu*tier 粘性与 22408 卷型）
    - 概率轨：相对院校自身稳健基准 μ 与 EB 收缩 MAD 波动率 σ_EB 的 Bollinger max(12, 1.5σ)
      真爆冷 / 真暴热纯 NumPy 逻辑回归 GBDT + Platt 锐度校准（彻底剥离回归均值伪爆冷）
    - 副标签：高位击穿下沿（revert_break_low）与高位回调（revert_down）
    - 2 年多年度滚动校准 + 物理域硬截断 + 50%/80% 双层 Split CQR 置信带
    """

    name = "M7_compact_split_cqr"
    TAIL_ALPHA = 0.080
    CORE_ALPHA = 0.250
    SCALE_POWER = 0.50
    SHRINK_K = 30.0
    MIN_CAL = 35
    CAL_YEARS = 2
    EB_K = 40.0

    def __init__(self, l2_shock: float = 320.0):
        self.l2_shock = l2_shock
        self.anchor = M4AnchorResidualCQR()
        self.w_res = np.zeros(15, dtype=np.float64)
        self.huber_model: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
        self.w_boom = np.zeros(26, dtype=np.float64)
        self.b_boom = -2.0
        self.w_bust = np.zeros(26, dtype=np.float64)
        self.b_bust = -2.1
        self.platt_boom: tuple[float, float] = (1.0, 0.0)
        self.platt_bust: tuple[float, float] = (1.0, 0.0)
        self.gbdt_boom: tuple[float, list[tuple]] = (-2.0, [])
        self.gbdt_bust: tuple[float, list[tuple]] = (-2.1, [])
        self.platt_t_boom: tuple[float, float] = (1.0, 0.0)
        self.platt_t_bust: tuple[float, float] = (1.0, 0.0)
        self.cluster_priors: dict[str, tuple[float, float]] = {}
        self.true_priors: tuple[float, float] = (0.12, 0.11)
        self.peg_m: tuple[float, float] = (0.0, 1.0)
        self.peg_m50: tuple[float, float] = (0.0, 0.5)
        self.tier_g: dict[str, tuple[float, float]] = {}
        self.tier_g50: dict[str, tuple[float, float]] = {}
        self.tier_lv: dict[str, list[dict[tuple, tuple[int, float, float]]]] = {}
        self.tier_lv50: dict[str, list[dict[tuple, tuple[int, float, float]]]] = {}

    def _mask_suspect_plan(self, X: np.ndarray, feats: list[dict[str, Any]]) -> np.ndarray:
        Xm = X.copy()
        for i, f in enumerate(feats):
            if _is_plan_caliber_suspect(f):
                Xm[i, :4] = 0.0
        return Xm

    def _pred_q50_norm(self, feats: list[dict[str, Any]]) -> np.ndarray:
        nfs = [_norm_feat_for_anchor(f) for f in feats]
        _, q50_b, _ = self.anchor.predict(nfs)
        X = np.vstack([_m6_shock_features(f) for f in feats])
        X = self._mask_suspect_plan(X, feats)
        X[:, 7] = 0.0
        X[:, 9] = 0.0
        res_m6 = np.clip(X @ self.w_res, -10.0, 10.0)
        return q50_b + res_m6

    def _scale(self, f: dict[str, Any]) -> float:
        rv = _m7_robust_vol(f)
        return (rv ** self.SCALE_POWER) * (10.0 ** (1.0 - self.SCALE_POWER))

    def fit(self, train_samples: list[dict[str, Any]], cal_samples: list[dict[str, Any]]) -> None:
        tr_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in train_samples
        ]
        cal_s1 = [
            {**s, "feat": _norm_feat_for_anchor(s["feat"]), "y": float(s["y"]) / _scale_factor(s["feat"])}
            for s in cal_samples
        ]
        self.anchor.fit(tr_s1, cal_s1)

        pool = train_samples or cal_samples
        stage2 = [s for s in pool if int(s.get("eval_year") or 0) >= 2024] or pool
        feats2 = [s["feat"] for s in stage2]
        y_norm = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(stage2, feats2)], dtype=np.float64)
        prev_norm = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in feats2], dtype=np.float64)
        _, q50_base, _ = self.anchor.predict([_norm_feat_for_anchor(f) for f in feats2])

        X2 = self._mask_suspect_plan(np.vstack([_m6_shock_features(f) for f in feats2]), feats2)
        X2[:, 7] = 0.0
        X2[:, 9] = 0.0
        self.w_res = _fit_l1_shock_residual(X2, y_norm - q50_base, l2=self.l2_shock)
        n_from408 = float(np.sum(X2[:, 5] > 0.5))
        self.w_res[5] *= n_from408 / (n_from408 + self.EB_K)

        # 点预测第二轨：保留属性兼容（原 Huber-IRLS 拟合结果未被 _pred_q50_norm 消费，跳过无效计算）
        np_idx2 = [i for i, f in enumerate(feats2) if int(f.get("national_line_pegged") or 0) != 1]
        self.huber_model = None

        # 尾部 YoY 旧参考头（保留作对照 p_yoy_boom / p_yoy_bust）
        y_boom = (y_norm - prev_norm >= 15.0).astype(np.float64)
        y_bust = (y_norm - prev_norm <= -15.0).astype(np.float64)
        g_boom = float(np.mean(y_boom)) if len(y_boom) else 0.12
        g_bust = float(np.mean(y_bust)) if len(y_bust) else 0.11
        cl_map: dict[str, list[tuple[float, float]]] = {}
        for f, bo, bu in zip(feats2, y_boom, y_bust):
            cl_map.setdefault(str(f.get("macro_cluster") or "eng_sci"), []).append((float(bo), float(bu)))
        self.cluster_priors = {}
        for cl, pairs in cl_map.items():
            nc = float(len(pairs))
            sh = nc / (nc + self.EB_K)
            self.cluster_priors[cl] = (
                sh * (sum(x[0] for x in pairs) / nc) + (1.0 - sh) * g_boom,
                sh * (sum(x[1] for x in pairs) / nc) + (1.0 - sh) * g_bust,
            )

        Xt2 = self._mask_suspect_plan(np.vstack([_m6_tail_features(f) for f in feats2]), feats2)
        Xt2[:, 9] = 0.0
        self.w_boom, self.b_boom = _fit_l2_logistic(Xt2, y_boom, prior_p=g_boom, l2=85.0, steps=240)
        self.w_bust, self.b_bust = _fit_l2_logistic(Xt2, y_bust, prior_p=g_bust, l2=85.0, steps=240)
        n_to408 = float(np.sum(Xt2[:, 4] > 0.5))
        for arr in (self.w_boom, self.w_bust):
            arr[4] *= n_to408 / (n_to408 + self.EB_K)
            arr[5] *= n_from408 / (n_from408 + self.EB_K)

        # 真爆冷 / 真暴热主概率头（Bollinger max(12, 1.5*σ_EB) 相对自身历史中位 μ，仅在非贴线样本训练！）
        if len(np_idx2) >= 120:
            ft_np = [feats2[i] for i in np_idx2]
            Xg2 = np.vstack([_v5_tail_gbdt_features(f) for f in ft_np])
            mu2 = np.array([_v5_base_med_norm(f) for f in ft_np], dtype=np.float64)
            thr2 = np.array([_v5_thr_norm(f) for f in ft_np], dtype=np.float64)
            yn2 = y_norm[np_idx2]
            yt_bo = (yn2 >= mu2 + thr2).astype(np.float64)
            yt_bu = (yn2 <= mu2 - thr2).astype(np.float64)
            self.true_priors = (float(np.mean(yt_bo)), float(np.mean(yt_bu)))
            self.gbdt_boom = _fit_gbdt_prob(Xg2, yt_bo, n_trees=34, max_depth=3, min_leaf=40, lr=0.12, l2=35.0)
            self.gbdt_bust = _fit_gbdt_prob(Xg2, yt_bu, n_trees=34, max_depth=3, min_leaf=40, lr=0.12, l2=35.0)
        else:
            self.gbdt_boom = (-2.0, [])
            self.gbdt_bust = (-2.1, [])

        # 严格 PIT Split-Conformal 校准池：有独立 cal_samples 时严禁把训练集年份拉回校准集（防样本内泄漏）
        cal_use = list(cal_samples) if cal_samples else list(pool)
        cf = [s["feat"] for s in cal_use]
        yc = np.array([float(s["y"]) / _scale_factor(f) for s, f in zip(cal_use, cf)], dtype=np.float64)
        pc = np.array([float(f["w_lag1"]) / _scale_factor(f) for f in cf], dtype=np.float64)
        Xtc = self._mask_suspect_plan(np.vstack([_m6_tail_features(f) for f in cf]), cf)
        Xtc[:, 9] = 0.0
        self.platt_boom = _fit_platt(Xtc @ self.w_boom + self.b_boom, (yc - pc >= 15.0).astype(np.float64))
        self.platt_bust = _fit_platt(Xtc @ self.w_bust + self.b_bust, (yc - pc <= -15.0).astype(np.float64))

        np_cal = [i for i, f in enumerate(cf) if int(f.get("national_line_pegged") or 0) != 1]
        if len(np_cal) >= 80 and self.gbdt_bust[1]:
            cfc = [cf[i] for i in np_cal]
            Xgc = np.vstack([_v5_tail_gbdt_features(f) for f in cfc])
            muc = np.array([_v5_base_med_norm(f) for f in cfc], dtype=np.float64)
            thrc = np.array([_v5_thr_norm(f) for f in cfc], dtype=np.float64)
            ycc = yc[np_cal]
            lg_bo = _pred_gbdt_logit(self.gbdt_boom[0], self.gbdt_boom[1], Xgc, lr=0.12)
            lg_bu = _pred_gbdt_logit(self.gbdt_bust[0], self.gbdt_bust[1], Xgc, lr=0.12)
            self.platt_t_boom = _fit_platt(lg_bo, (ycc >= muc + thrc).astype(np.float64))
            self.platt_t_bust = _fit_platt(lg_bu, (ycc <= muc - thrc).astype(np.float64))
        else:
            self.platt_t_boom = (1.0, 0.0)
            self.platt_t_bust = (1.0, 0.0)

        qc = self._pred_q50_norm(cf)
        peg_idx = [i for i, f in enumerate(cf) if int(f.get("national_line_pegged") or 0) == 1]
        if peg_idx:
            lp = np.maximum(0.0, qc[peg_idx] - yc[peg_idx])
            hp = np.maximum(0.0, yc[peg_idx] - qc[peg_idx])
            self.peg_m = (_conformal_margin(lp, self.TAIL_ALPHA), _conformal_margin(hp, self.TAIL_ALPHA))
            self.peg_m50 = (_conformal_margin(lp, self.CORE_ALPHA), _conformal_margin(hp, self.CORE_ALPHA))

        self.tier_g, self.tier_g50, self.tier_lv, self.tier_lv50 = {}, {}, {}, {}
        for t in ("985", "211", "other"):
            idx = [
                i for i, f in enumerate(cf)
                if int(f.get("national_line_pegged") or 0) != 1 and _m7_tier(f) == t
            ]
            if not idx:
                continue
            ft = [cf[i] for i in idx]
            yt = yc[idx]
            qt = qc[idx]
            st = np.array([self._scale(f) for f in ft], dtype=np.float64)
            lr = np.maximum(0.0, (qt - yt) / st)
            hr = np.maximum(0.0, (yt - qt) / st)
            self.tier_g[t] = (_conformal_margin(lr, self.TAIL_ALPHA), _conformal_margin(hr, self.TAIL_ALPHA))
            self.tier_g50[t] = (_conformal_margin(lr, self.CORE_ALPHA), _conformal_margin(hr, self.CORE_ALPHA))
            bks: list[dict[tuple, tuple[list[float], list[float]]]] = [{}, {}, {}, {}]
            for f, lv, hv in zip(ft, lr, hr):
                for j, k in enumerate(_m7_fine_keys(f)):
                    bks[j].setdefault(k, ([], []))
                    bks[j][k][0].append(float(lv))
                    bks[j][k][1].append(float(hv))
            lvs: list[dict[tuple, tuple[int, float, float]]] = []
            lvs50: list[dict[tuple, tuple[int, float, float]]] = []
            for b in bks:
                lm: dict[tuple, tuple[int, float, float]] = {}
                lm50: dict[tuple, tuple[int, float, float]] = {}
                for k, (ls, hs) in b.items():
                    if len(ls) >= self.MIN_CAL:
                        la = np.asarray(ls, dtype=np.float64)
                        ha = np.asarray(hs, dtype=np.float64)
                        lm[k] = (len(ls), _conformal_margin(la, self.TAIL_ALPHA), _conformal_margin(ha, self.TAIL_ALPHA))
                        lm50[k] = (len(ls), _conformal_margin(la, self.CORE_ALPHA), _conformal_margin(ha, self.CORE_ALPHA))
                lvs.append(lm)
                lvs50.append(lm50)
            self.tier_lv[t] = lvs
            self.tier_lv50[t] = lvs50

    def _lookup(
        self,
        f: dict[str, Any],
        t: str,
        lv_map: dict[str, list[dict[tuple, tuple[int, float, float]]]],
        g_map: dict[str, tuple[float, float]],
    ) -> tuple[float, float]:
        lo_m, hi_m = g_map.get(t, (1.5, 1.5))
        lvs = lv_map.get(t, [])
        keys = _m7_fine_keys(f)
        for j in range(len(keys) - 1, -1, -1):
            if j < len(lvs):
                ent = lvs[j].get(keys[j])
                if ent is not None:
                    nk, ql, qh = ent
                    w = float(nk) / (float(nk) + self.SHRINK_K)
                    lo_m = w * ql + (1.0 - w) * lo_m
                    hi_m = w * qh + (1.0 - w) * hi_m
        # 防单点脏口径残差放大至整 4 位专业（3.5×σ_EB 上界）
        return min(3.5, max(0.0, lo_m)), min(3.5, max(0.0, hi_m))

    def predict_full(self, feats: list[dict[str, Any]]) -> dict[str, Any]:
        if not feats:
            empty = np.asarray([], dtype=np.float64)
            return {
                "q10": empty, "q25": empty, "q50": empty, "q75": empty, "q90": empty,
                "p_boom": empty, "p_bust": empty, "drivers": [],
            }
        q50n = self._pred_q50_norm(feats)
        scales = np.array([_scale_factor(f) for f in feats], dtype=np.float64)
        n = len(feats)
        q10 = np.empty(n, dtype=np.float64)
        q25 = np.empty(n, dtype=np.float64)
        q75 = np.empty(n, dtype=np.float64)
        q90 = np.empty(n, dtype=np.float64)
        for i, f in enumerate(feats):
            if int(f.get("national_line_pegged") or 0) == 1:
                l80, h80 = self.peg_m
                l50, h50 = self.peg_m50
                s = 1.0
            else:
                t = _m7_tier(f)
                l80, h80 = self._lookup(f, t, self.tier_lv, self.tier_g)
                l50, h50 = self._lookup(f, t, self.tier_lv50, self.tier_g50)
                s = self._scale(f)
            q10[i] = (q50n[i] - l80 * s) * scales[i]
            q90[i] = (q50n[i] + h80 * s) * scales[i]
            q25[i] = (q50n[i] - l50 * s) * scales[i]
            q75[i] = (q50n[i] + h50 * s) * scales[i]
        q50 = q50n * scales

        # 物理域硬截断投影（按分制动态兜底国家线，防 300 分制被 260 误压至 20.0）
        hi_cap = np.array([max(10.0, float(f.get("full_score_scale") or 500) - float(f.get("nat_line_ref_latest") or (165.0 if int(f.get("full_score_scale") or 500) == 300 else 260.0)) - 20.0 * (0.6 if int(f.get("full_score_scale") or 500) == 300 else 1.0)) for f in feats], dtype=np.float64)
        q10 = np.clip(q10, 0.0, hi_cap)
        q25 = np.clip(q25, 0.0, hi_cap)
        q50 = np.clip(q50, 0.0, hi_cap)
        q75 = np.clip(q75, 0.0, hi_cap)
        q90 = np.clip(q90, 0.0, hi_cap)
        q25 = np.minimum(q25, q50)
        q10 = np.minimum(q10, q25)
        q75 = np.maximum(q75, q50)
        q90 = np.maximum(q90, q75)

        Xt = self._mask_suspect_plan(np.vstack([_m6_tail_features(f) for f in feats]), feats)
        Xt[:, 9] = 0.0
        a_bo, b_bo = self.platt_boom
        a_bu, b_bu = self.platt_bust
        p_yoy_bo_raw = _sigmoid(a_bo * (Xt @ self.w_boom + self.b_boom) + b_bo)
        p_yoy_bu_raw = _sigmoid(a_bu * (Xt @ self.w_bust + self.b_bust) + b_bu)

        Xg = np.vstack([_v5_tail_gbdt_features(f) for f in feats])
        if self.gbdt_bust[1]:
            at_bo, bt_bo = self.platt_t_boom
            at_bu, bt_bu = self.platt_t_bust
            pt_bo_raw = _sigmoid(at_bo * _pred_gbdt_logit(self.gbdt_boom[0], self.gbdt_boom[1], Xg, lr=0.12) + bt_bo)
            pt_bu_raw = _sigmoid(at_bu * _pred_gbdt_logit(self.gbdt_bust[0], self.gbdt_bust[1], Xg, lr=0.12) + bt_bu)
        else:
            pt_bo_raw = p_yoy_bo_raw
            pt_bu_raw = p_yoy_bu_raw

        p_boom_out = np.empty(n, dtype=np.float64)
        p_bust_out = np.empty(n, dtype=np.float64)
        p_yoy_boom_out = np.empty(n, dtype=np.float64)
        p_yoy_bust_out = np.empty(n, dtype=np.float64)
        reversion_tags: list[str] = []
        z_vs_base: list[float] = []
        drivers_all: list[list[str]] = []
        tp_bo, tp_bu = self.true_priors
        for i, f in enumerate(feats):
            cl = str(f.get("macro_cluster") or "eng_sci")
            c_bo, c_bu = self.cluster_priors.get(cl, (0.12, 0.11))
            ybo = float(np.clip(0.92 * p_yoy_bo_raw[i] + 0.08 * c_bo, 0.01, 0.95))
            ybu = float(np.clip(0.92 * p_yoy_bu_raw[i] + 0.08 * c_bu, 0.01, 0.95))
            p_yoy_boom_out[i] = round(ybo, 4)
            p_yoy_bust_out[i] = round(ybu, 4)
            # Wave 6: 仅连续>=3年贴线且无负面冲击且原始 p_boom<0.25 时收缩
            has_neg_shock = bool(float(f.get("plan_delta") or 0.0) < 0 or int(f.get("subj_change_2027") or 0) == 1 or (f.get("plan_next") is not None and float(f.get("plan_next") or 0) <= 5))
            if int(f.get("national_line_pegged") or 0) == 1 and int(f.get("n_hist") or 0) >= 3 and not has_neg_shock and float(pt_bo_raw[i]) < 0.25:
                pb1, pb2 = min(0.08, float(np.clip(0.5 * pt_bo_raw[i], 0.01, 0.08))), 0.01
            else:
                pb1, pb2 = float(np.clip(0.94 * pt_bo_raw[i] + 0.06 * tp_bo, 0.01, 0.85)), float(np.clip(0.94 * pt_bu_raw[i] + 0.06 * tp_bu, 0.01, 0.85))
            p_boom_out[i] = round(pb1, 4)
            p_bust_out[i] = round(pb2, 4)
            rtag = _classify_regime_tag(f, float(q50[i]))
            reversion_tags.append(rtag)
            mu_s = _v5_base_med_norm(f) * scales[i]
            sig_s = max(5.0 * scales[i], _v5_sigma_eb_norm(f) * scales[i])
            z_vs_base.append(round((float(q50[i]) - mu_s) / sig_s, 2))
            drivers_all.append(_shock_drivers(f, pb1, pb2))
        return {
            "q10": q10,
            "q25": q25,
            "q50": q50,
            "q75": q75,
            "q90": q90,
            "p_boom": p_boom_out,
            "p_bust": p_bust_out,
            "p_yoy_boom": p_yoy_boom_out,
            "p_yoy_bust": p_yoy_bust_out,
            "reversion_tag": reversion_tags,
            "z_pred_vs_base": z_vs_base,
            "drivers": drivers_all,
        }

    def predict(self, feats: list[dict[str, Any]]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        out = self.predict_full(feats)
        return out["q10"], out["q50"], out["q90"]


def compute_tail_metrics(
    y: np.ndarray,
    prev_w: np.ndarray,
    scales: np.ndarray,
    p_boom: np.ndarray,
    p_bust: np.ndarray,
) -> dict[str, Any]:
    """评估爆冷/爆炸二分类概率的 Brier Score 与期望校准误差 ECE。"""
    n = int(len(y))
    if n == 0:
        return {"n": 0}
    dw_norm = (y - prev_w) / np.maximum(0.1, scales)
    yb = (dw_norm >= 15.0).astype(np.float64)
    ys = (dw_norm <= -15.0).astype(np.float64)

    def _ece(yt: np.ndarray, pt: np.ndarray, bins: int = 10) -> float:
        ece = 0.0
        for i in range(bins):
            lo, hi = i / bins, (i + 1) / bins
            mask = (pt >= lo) & (pt < hi if i < bins - 1 else pt <= hi)
            cnt = int(np.sum(mask))
            if cnt > 0:
                ece += (cnt / n) * abs(float(np.mean(yt[mask])) - float(np.mean(pt[mask])))
        return round(float(ece), 4)

    brier_bo = float(np.mean((p_boom - yb) ** 2))
    brier_bu = float(np.mean((p_bust - ys) ** 2))
    base_bo = float(np.mean((float(np.mean(yb)) - yb) ** 2))
    base_bu = float(np.mean((float(np.mean(ys)) - ys) ** 2))
    return {
        "n": n,
        "boom_rate": round(float(np.mean(yb)), 4),
        "bust_rate": round(float(np.mean(ys)), 4),
        "brier_boom": round(brier_bo, 4),
        "brier_bust": round(brier_bu, 4),
        "brier_skill_boom": round(1.0 - brier_bo / max(1e-6, base_bo), 4),
        "brier_skill_bust": round(1.0 - brier_bu / max(1e-6, base_bu), 4),
        "ece_boom": _ece(yb, p_boom),
        "ece_bust": _ece(ys, p_bust),
        "roc_auc_boom": _roc_auc_np(yb, p_boom),
        "roc_auc_bust": _roc_auc_np(ys, p_bust),
        "top20_prec_boom": _topk_precision_np(yb, p_boom, 20),
        "top20_prec_bust": _topk_precision_np(ys, p_bust, 20),
    }


# ---------------- 指标与子组评估 ----------------

def compute_metrics(y: np.ndarray, q10: np.ndarray, q50: np.ndarray,
                    q90: np.ndarray) -> dict[str, Any]:
    n = int(len(y))
    if n == 0:
        return {"n": 0}
    abs_err = np.abs(y - q50)
    in80 = (y >= q10) & (y <= q90)
    widths = q90 - q10
    p10 = _pinball_loss(y, q10, 0.10)
    p50 = _pinball_loss(y, q50, 0.50)
    p90 = _pinball_loss(y, q90, 0.90)
    wink80 = widths + 10.0 * np.maximum(0.0, q10 - y) + 10.0 * np.maximum(0.0, y - q90)
    return {
        "n": n,
        "mae": round(float(np.mean(abs_err)), 4),
        "rmse": round(float(np.sqrt(np.mean((y - q50) ** 2))), 4),
        "hit10": round(float(np.mean(abs_err <= 10.0)), 4),
        "cov80": round(float(np.mean(in80)), 4),
        "width80": round(float(np.mean(widths)), 4),
        "p90_width": round(float(np.quantile(widths, 0.90)), 4),
        "max_width": round(float(np.max(widths)), 4),
        "winkler80": round(float(np.mean(wink80)), 4),
        "pinball_q10": round(p10, 4),
        "pinball_q50": round(p50, 4),
        "pinball_q90": round(p90, 4),
        "pinball_avg": round((p10 + p50 + p90) / 3.0, 4),
    }


def _subgroup_masks(eval_samples: list[dict[str, Any]]) -> dict[str, np.ndarray]:
    feats = [s["feat"] for s in eval_samples]
    w_lag = np.array([float(f["w_lag1"]) for f in feats])
    dw = np.array([float(f["dw_lag1"]) for f in feats])
    nh = np.array([int(f["n_hist"]) for f in feats])
    lt = np.array([str(f["line_type"]) for f in feats])
    t985 = np.array([int(f["is_985"]) for f in feats])
    t211 = np.array([int(f["is_211"]) for f in feats])
    d0854 = np.array([int(f["degree_is_0854"]) for f in feats])
    pk = np.array([-1 if f["plan_count_latest"] is None else int(f["plan_count_latest"]) for f in feats])
    peg = np.array([int(f.get("national_line_pegged") or 0) for f in feats])
    return {
        "pegged_0": peg == 0,
        "pegged_1": peg == 1,
        "w_ge_100": w_lag >= 100.0,
        "w_ge_90": w_lag >= 90.0,
        "w_40_89": (w_lag >= 40.0) & (w_lag < 90.0),
        "w_lt_40": w_lag < 40.0,
        "rebound_dw_le_m25": (nh >= 2) & (dw <= -25.0),
        "line_dept": lt == "dept_line",
        "line_school_only": lt == "school_line_only",
        "line_dept0": lt == "dept0_line",
        "hist_1": nh == 1,
        "hist_2": nh == 2,
        "hist_ge_3": nh >= 3,
        "tier_985": t985 == 1,
        "tier_211_non985": (t211 == 1) & (t985 == 0),
        "tier_other": (t985 == 0) & (t211 == 0),
        "deg_08": d0854 == 0,
        "deg_0854": d0854 == 1,
        "pool_k_le_10": (pk >= 0) & (pk <= 10),
        "pool_k_gt_10": pk > 10,
        "pool_k_missing": pk < 0,
    }


def _evaluate_model_window(
    model_cls,
    train_samples: list[dict[str, Any]],
    cal_samples: list[dict[str, Any]],
    eval_samples: list[dict[str, Any]],
) -> dict[str, Any]:
    m = model_cls()
    m.fit(train_samples, cal_samples)
    feats = [s["feat"] for s in eval_samples]
    y = np.array([s["y"] for s in eval_samples], dtype=np.float64)
    tail_m: dict[str, Any] | None = None
    tail_m_bollinger: dict[str, Any] | None = None
    if hasattr(m, "predict_full"):
        pred = m.predict_full(feats)
        q10, q50, q90 = pred["q10"], pred["q50"], pred["q90"]
        if "p_boom" in pred and "p_bust" in pred and len(feats) > 0:
            prev_w = np.array([float(f["w_lag1"]) for f in feats], dtype=np.float64)
            scales = np.array([_scale_factor(f) for f in feats], dtype=np.float64)
            pb_eval = pred.get("p_yoy_boom", pred["p_boom"])
            ps_eval = pred.get("p_yoy_bust", pred["p_bust"])
            tail_m = compute_tail_metrics(y, prev_w, scales, pb_eval, ps_eval)
            if "p_yoy_boom" in pred or "p_yoy_bust" in pred:
                tail_m_bollinger = compute_tail_metrics(y, prev_w, scales, pred["p_boom"], pred["p_bust"])
    else:
        q10, q50, q90 = m.predict(feats)
    # 硬不变式校验
    if not (np.all(q10 <= q50 + 1e-9) and np.all(q50 <= q90 + 1e-9)):
        raise ValueError(f"分位数单调性违例 in {m.name}")
    all_m = compute_metrics(y, q10, q50, q90)
    masks = _subgroup_masks(eval_samples)
    hist3 = masks["hist_ge_3"]
    subgroups = {
        k: compute_metrics(y[mask], q10[mask], q50[mask], q90[mask])
        for k, mask in masks.items()
    }
    res = {
        "model": m.name, "all": all_m,
        "hist_ge_3": compute_metrics(y[hist3], q10[hist3], q50[hist3], q90[hist3]),
        "subgroups": subgroups, "cqr_adj": round(float(getattr(m, "cqr_adj", 0.0)), 4),
    }
    if tail_m is not None:
        res["tail_metrics"] = tail_m
    if tail_m_bollinger is not None:
        res["tail_metrics_bollinger"] = tail_m_bollinger
    return res


def select_best_model(window_results: list[dict[str, Any]]) -> dict[str, Any]:
    """模型保留判据：复杂度更高的模型必须在 >=3/4 窗口同时满足
    pinball_avg < M1 且 MAE <= M1 + 0.3 且 cov80 in [0.75, 0.85]，否则回退 M1。"""
    m1_name = "M1_med3_conformal"
    candidates = [k for k in window_results[0]["models"] if k not in ("M0_last_w", m1_name)]
    decisions = {}
    chosen = m1_name
    best_pinball = sum(w["models"][m1_name]["all"]["pinball_avg"] for w in window_results) / len(window_results)

    for cname in candidates:
        wins = 0
        cov_ok = 0
        avg_pb = 0.0
        avg_mae = 0.0
        for w in window_results:
            c_all = w["models"][cname]["all"]
            b_all = w["models"][m1_name]["all"]
            avg_pb += c_all["pinball_avg"] / len(window_results)
            avg_mae += c_all["mae"] / len(window_results)
            if c_all["pinball_avg"] < b_all["pinball_avg"] and c_all["mae"] <= b_all["mae"] + 0.3:
                wins += 1
            if 0.75 <= c_all["cov80"] <= 0.85:
                cov_ok += 1
        accepted = (wins >= 3 and cov_ok >= 3)
        decisions[cname] = {
            "wins_vs_m1": wins,
            "cov_ok_windows": cov_ok,
            "avg_pinball": round(avg_pb, 4),
            "avg_mae": round(avg_mae, 4),
            "accepted": accepted,
        }
        if accepted and avg_pb < best_pinball:
            best_pinball = avg_pb
            chosen = cname

    return {"selected_model": chosen, "decisions": decisions}


def run_rolling_backtest(
    con: sqlite3.Connection,
    *,
    major_prefix: str = "08",
    include_lgbm: bool = True,
    include_m5: bool = False,
    include_m6: bool = False,
    include_m7: bool = False,
) -> dict[str, Any]:
    """执行全部 4 个滚动窗口回测并返回结构化报告。"""
    valid_rows, abstain_rows = extract_target_panel(con, major_prefix=major_prefix)
    use_m5 = bool(include_m5 or include_m6 or include_m7 or str(major_prefix).strip().lower() in ("all", "*"))
    model_classes: list[type] = [
        M0Persistence, M1RollingMedian, M2NumpyQuantileCQR, M4AnchorResidualCQR,
    ]
    if use_m5:
        model_classes.append(M5RegimeCQRTail)
    if include_m6:
        model_classes.append(M6HierNonlinearCQRTail)
    if include_m7:
        model_classes.append(M7CompactSplitCQRTail)
    if include_lgbm and M3LightGBMQuantileCQR.available():
        model_classes.append(M3LightGBMQuantileCQR)

    # 预先按年份构建全部样本（每条样本只读 cutoff = eval_year - 1 数据）
    all_samples = build_transitions(
        valid_rows, con, max_target_year=2026, include_known_shocks=use_m5
    )

    windows_out: list[dict[str, Any]] = []
    for wid, cutoff_y, eval_y in ROLLING_WINDOWS:
        # 严格只取 eval_year <= cutoff_y 构造训练与校准，再在 eval_year == eval_y 上评估
        train_s = [s for s in all_samples if s["eval_year"] < cutoff_y]
        cal_s = [s for s in all_samples if s["eval_year"] == cutoff_y]
        eval_s = [s for s in all_samples if s["eval_year"] == eval_y]
        models_res = {}
        for cls in model_classes:
            res = _evaluate_model_window(cls, train_s, cal_s, eval_s)
            models_res[res["model"]] = res
        windows_out.append({
            "window_id": wid,
            "train_max_year": cutoff_y,
            "eval_year": eval_y,
            "n_train": len(train_s),
            "n_cal": len(cal_s),
            "n_eval": len(eval_s),
            "models": models_res,
        })

    selection = select_best_model(windows_out)
    return {
        "major_prefix": major_prefix,
        "valid_panel_rows": len(valid_rows),
        "abstain_panel_rows": len(abstain_rows),
        "windows": windows_out,
        "selection": selection,
    }
