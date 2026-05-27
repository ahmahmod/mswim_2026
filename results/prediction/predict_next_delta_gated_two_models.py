#!/usr/bin/env python3
import argparse
import math
import re
from pathlib import Path
from typing import Dict, Optional, List, Tuple

import joblib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, TransformerMixin


class SparseToDense(BaseEstimator, TransformerMixin):
    def fit(self, X, y=None):
        return self

    def transform(self, X):
        if hasattr(X, "toarray"):
            return X.toarray()
        return X


# -----------------------------
# Feature / config helpers
# -----------------------------
CONFIG_FEATURES = {
    "wp_ms",
    "k_max",
    "k_sf",
    "cp_duration_us",
    "cp_max_us",
    "sf_us",
    "sf_div_cpmax",
    "cpmax_div_sf",
}

CONFIG_ALIAS_CANDS = {
    "cp_duration_us": ["cp_duration_us", "CP_DURATION_US"],
    "cp_max_us": ["cp_max_us", "cp_duration_max_us", "CP_DURATION_MAX_US"],
    "sf_us": ["sf_us", "superframe_duration_us", "SUPERFRAME_US"],
    "wp_ms": ["wp_ms", "cp_duration_ms", "CP_DURATION_MS"],
    "k_max": ["k_max"],
    "k_sf": ["k_sf"],
}

CUM_CANDS = {
    "tx_success": ["tx_success"],
    "tx_fail": ["tx_fail"],
    "tx_busy": ["tx_busy"],
    "tx_queue_drop": ["tx_queue_drop", "tx_qdrop"],
    "wake_ms": ["wake_ms"],
    "total_ms": ["total_ms"],
}

DELTA_CANDS = {
    "d_tx_success": ["d_tx_success", "dtx_success", "tx_success_delta", "delta_tx_success"],
    "d_tx_fail": ["d_tx_fail", "dtx_fail", "tx_fail_delta", "delta_tx_fail"],
    "d_tx_busy": ["d_tx_busy", "dtx_busy", "tx_busy_delta", "delta_tx_busy"],
    "d_tx_qdrop": [
        "d_tx_qdrop",
        "dtx_queue_drop",
        "tx_queue_drop_delta",
        "tx_qdrop_delta",
        "delta_tx_qdrop",
        "delta_tx_queue_drop",
    ],
    "d_wake_ms": ["d_wake_ms", "dwake_ms", "wake_ms_delta", "delta_wake_ms"],
    "d_total_ms": ["d_total_ms", "dtotal_ms", "total_ms_delta", "delta_total_ms"],
}

CONFIG_FEATURE_COLS = {
    "wp_ms", "k_max", "k_sf",
    "cp_duration_us", "cp_max_us", "sf_us",
    "sf_div_cpmax", "cpmax_div_sf",
}

def bundle_uses_config_features(feature_cols: List[str]) -> bool:
    return any(c in CONFIG_FEATURE_COLS for c in feature_cols if c != "node")

def _pick(df: pd.DataFrame, names: List[str]) -> Optional[str]:
    for n in names:
        if n in df.columns:
            return n
    return None


def safe_div(a, b):
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    out = np.full_like(a, np.nan, dtype=float)
    m = b != 0
    out[m] = a[m] / b[m]
    return out


def clip01(x):
    return np.clip(np.asarray(x, dtype=float), 0.0, 1.0)


def mae(y_true, y_pred):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    return float(np.mean(np.abs(y_pred - y_true)))


def rmse(y_true, y_pred):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    return float(np.sqrt(np.mean((y_pred - y_true) ** 2)))

def masked_metrics(y_true, y_pred, mask):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    mask = np.asarray(mask, dtype=bool) & np.isfinite(y_true) & np.isfinite(y_pred)

    if not mask.any():
        return np.nan, np.nan, 0

    return (
        mae(y_true[mask], y_pred[mask]),
        rmse(y_true[mask], y_pred[mask]),
        int(mask.sum()),
    )

def apply_feature_aliases(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()
    aliases = {
        "childs_from_ft_entries": "rpl_child_count",
        "pdr_win_roll5": "pdr_win_roll",
        "duty_win_roll5": "duty_win_roll",
        "attempts_win_roll5": "attempts_win_roll",
        "busy_ratio_win_roll5": "busy_ratio_win_roll",
        "qdrop_ratio_win_roll5": "qdrop_ratio_win_roll",
        "rssi_min5": "rssi_min",
        "rssi_max5": "rssi_max",
        "rssi_span5": "rssi_span",
    }
    for old_name, new_name in aliases.items():
        if old_name not in df.columns and new_name in df.columns:
            df[old_name] = df[new_name]
    return df


def infer_feature_mode(requested_mode: str, bundle_feature_cols: List[str], bundle_meta: Dict) -> str:
    requested = (requested_mode or "auto").lower().strip()
    bundle_declared = str(bundle_meta.get("feature_mode", "")).strip().lower()
    if requested in {"config-based", "config-blind"}:
        return requested
    if bundle_declared in {"config-based", "config-blind"}:
        return bundle_declared
    expects_cfg = any(c in CONFIG_FEATURES for c in bundle_feature_cols)
    return "config-based" if expects_cfg else "config-blind"


def prepare_state_frame(
    node_df: pd.DataFrame,
    interval_s: float,
    agg_windows_n: int,
) -> pd.DataFrame:
    df = ensure_window_metrics(node_df.copy(), interval_s=float(interval_s))
    if int(agg_windows_n) > 1:
        df = aggregate_windows(df, n=int(agg_windows_n), base_interval_s=float(interval_s))
    df = _attach_config_from_csv(df)
    df = apply_feature_aliases(df)
    return df


def select_regime_from_state(
    prepared_df: pd.DataFrame,
    burstiness_col: str,
    threshold: float,
) -> Tuple[str, float]:
    col = str(burstiness_col or "app_burstiness").strip()

    if prepared_df.empty or col == "none" or col not in prepared_df.columns:
        return "periodic", float("nan")

    s = pd.to_numeric(prepared_df[col], errors="coerce").dropna()
    if s.empty:
        return "periodic", float("nan")

    last_burst = float(s.iloc[-1])
    regime = "burst" if last_burst > float(threshold) else "periodic"
    return regime, last_burst


# -----------------------------
# Delta (per-window) derivation
# -----------------------------
def ensure_window_metrics(df: pd.DataFrame, interval_s: float) -> pd.DataFrame:
    df = df.copy()
    if "node" not in df.columns:
        raise ValueError("Missing 'node' column")
    df["node"] = df["node"].astype(str)

    if "t_ms" in df.columns:
        df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")
    if "t_ms" in df.columns and df["t_ms"].notna().any():
        df = df.sort_values(["node", "t_ms"]).reset_index(drop=True)
    else:
        df["_row"] = np.arange(len(df), dtype=int)
        df = df.sort_values(["node", "_row"]).reset_index(drop=True)
        df = df.drop(columns=["_row"])

    dt_ms_col = None
    for cand in ["dt_ms", "d_t_ms", "delta_t_ms"]:
        if cand in df.columns:
            dt_ms_col = cand
            break

    if dt_ms_col is not None:
        dt_ms = pd.to_numeric(df[dt_ms_col], errors="coerce")
        dt_s = dt_ms / 1000.0
        rate_den_s = dt_s.where(dt_s > 0, np.nan).values
    else:
        rate_den_s = np.full(len(df), float(interval_s)) if interval_s else np.full(len(df), np.nan)

    have_win = all(c in df.columns for c in ["pdr_win", "duty_cycle_win", "tx_attempts_win"])
    if have_win:
        df["pdr_now"] = pd.to_numeric(df["pdr_win"], errors="coerce")
        df["duty_now"] = pd.to_numeric(df["duty_cycle_win"], errors="coerce")
        df["tx_attempts"] = pd.to_numeric(df["tx_attempts_win"], errors="coerce")

        df["busy_ratio"] = pd.to_numeric(df["busy_ratio_win"], errors="coerce") if "busy_ratio_win" in df.columns else np.nan
        df["fail_ratio"] = pd.to_numeric(df["fail_ratio_win"], errors="coerce") if "fail_ratio_win" in df.columns else np.nan
        df["qdrop_ratio"] = pd.to_numeric(df["qdrop_ratio_win"], errors="coerce") if "qdrop_ratio_win" in df.columns else np.nan
        df["loss_queue"] = pd.to_numeric(df["loss_queue_win"], errors="coerce") if "loss_queue_win" in df.columns else np.nan
        if "attempt_rate_win" in df.columns:
            df["attempt_rate"] = pd.to_numeric(df["attempt_rate_win"], errors="coerce")
        else:
            df["attempt_rate"] = safe_div(df["tx_attempts"].values, rate_den_s)

        if "reset_flag" in df.columns:
            df["reset_flag"] = pd.to_numeric(df["reset_flag"], errors="coerce").fillna(0).astype(int)
        else:
            df["reset_flag"] = 0

        # expose compatible raw-delta fields if available; otherwise keep as NaN
        for src, dst in [
            ("d_tx_success", "d_tx_success"),
            ("dtx_success", "d_tx_success"),
            ("d_tx_fail", "d_tx_fail"),
            ("dtx_fail", "d_tx_fail"),
            ("d_tx_busy", "d_tx_busy"),
            ("dtx_busy", "d_tx_busy"),
            ("d_tx_qdrop", "d_tx_qdrop"),
            ("dtx_queue_drop", "d_tx_qdrop"),
            ("d_wake_ms", "d_wake_ms"),
            ("dwake_ms", "d_wake_ms"),
            ("d_total_ms", "d_total_ms"),
            ("dtotal_ms", "d_total_ms"),
        ]:
            if dst not in df.columns:
                df[dst] = np.nan
            if src in df.columns:
                df[dst] = pd.to_numeric(df[src], errors="coerce")

        # best effort denom for cumulative PDR
        df["denom_pdr"] = pd.to_numeric(df.get("tx_attempts_win", np.nan), errors="coerce")
        if "qdrop_ratio_win" in df.columns and "tx_attempts_win" in df.columns:
            qr = pd.to_numeric(df["qdrop_ratio_win"], errors="coerce")
            att = pd.to_numeric(df["tx_attempts_win"], errors="coerce")
            with np.errstate(divide="ignore", invalid="ignore"):
                denom = np.where(np.isfinite(qr) & np.isfinite(att) & (1.0 - qr > 1e-12), att / (1.0 - qr), np.nan)
            df["denom_pdr"] = denom

        return df

    d_cols = {k: _pick(df, v) for k, v in DELTA_CANDS.items()}
    have_any_delta = any(d_cols.values())

    def col_to_num(c):
        return pd.to_numeric(df[c], errors="coerce") if (c is not None and c in df.columns) else pd.Series(np.nan, index=df.index)

    if have_any_delta:
        d_tx_success = col_to_num(d_cols["d_tx_success"]) if d_cols["d_tx_success"] else None
        d_tx_fail = col_to_num(d_cols["d_tx_fail"]) if d_cols["d_tx_fail"] else None
        d_tx_busy = col_to_num(d_cols["d_tx_busy"]) if d_cols["d_tx_busy"] else None
        d_tx_qdrop = col_to_num(d_cols["d_tx_qdrop"]) if d_cols["d_tx_qdrop"] else None
        d_wake_ms = col_to_num(d_cols["d_wake_ms"]) if d_cols["d_wake_ms"] else None
        d_total_ms = col_to_num(d_cols["d_total_ms"]) if d_cols["d_total_ms"] else None

        def maybe_from_cum(cum_name):
            cc = _pick(df, CUM_CANDS[cum_name])
            if cc is None:
                return None
            s = pd.to_numeric(df[cc], errors="coerce")
            return s.groupby(df["node"], sort=False).diff()

        if d_tx_success is None:
            d_tx_success = maybe_from_cum("tx_success")
        if d_tx_fail is None:
            d_tx_fail = maybe_from_cum("tx_fail")
        if d_tx_busy is None:
            d_tx_busy = maybe_from_cum("tx_busy")
        if d_tx_qdrop is None:
            d_tx_qdrop = maybe_from_cum("tx_queue_drop")
        if d_wake_ms is None:
            d_wake_ms = maybe_from_cum("wake_ms")
        if d_total_ms is None:
            d_total_ms = maybe_from_cum("total_ms")
    else:
        def cum_diff(cum_key):
            cc = _pick(df, CUM_CANDS[cum_key])
            if cc is None:
                return pd.Series(np.nan, index=df.index)
            s = pd.to_numeric(df[cc], errors="coerce")
            return s.groupby(df["node"], sort=False).diff()

        d_tx_success = cum_diff("tx_success")
        d_tx_fail = cum_diff("tx_fail")
        d_tx_busy = cum_diff("tx_busy")
        d_tx_qdrop = cum_diff("tx_queue_drop")
        d_wake_ms = cum_diff("wake_ms")
        d_total_ms = cum_diff("total_ms")

    def clean_delta(s):
        s = pd.to_numeric(s, errors="coerce")
        return s.where((s.isna()) | (s >= 0), np.nan)

    d_tx_success = clean_delta(d_tx_success)
    d_tx_fail = clean_delta(d_tx_fail)
    d_tx_busy = clean_delta(d_tx_busy)
    d_tx_qdrop = clean_delta(d_tx_qdrop)
    d_wake_ms = clean_delta(d_wake_ms)
    d_total_ms = clean_delta(d_total_ms)

    reset_flag = ((d_tx_success.isna() & d_tx_fail.isna() & d_tx_busy.isna() & d_tx_qdrop.isna()).astype(int))
    tx_attempts = (d_tx_success.fillna(0) + d_tx_fail.fillna(0) + d_tx_busy.fillna(0)).astype(float)
    denom_pdr = (tx_attempts + d_tx_qdrop.fillna(0)).astype(float)

    df["pdr_now"] = safe_div(d_tx_success.fillna(0).values, denom_pdr.values)
    df["duty_now"] = safe_div(d_wake_ms.fillna(0).values, d_total_ms.values)
    df["tx_attempts"] = tx_attempts.values
    df["attempt_rate"] = safe_div(tx_attempts.values, rate_den_s)
    df["busy_ratio"] = safe_div(d_tx_busy.fillna(0).values, tx_attempts.values)
    df["fail_ratio"] = safe_div(d_tx_fail.fillna(0).values, tx_attempts.values)
    df["qdrop_ratio"] = safe_div(d_tx_qdrop.fillna(0).values, denom_pdr.values)
    df["loss_queue"] = safe_div(d_tx_qdrop.fillna(0).values, denom_pdr.values)
    df["reset_flag"] = reset_flag.values

    df["d_tx_success"] = d_tx_success
    df["d_tx_fail"] = d_tx_fail
    df["d_tx_busy"] = d_tx_busy
    df["d_tx_qdrop"] = d_tx_qdrop
    df["d_wake_ms"] = d_wake_ms
    df["d_total_ms"] = d_total_ms
    df["denom_pdr"] = denom_pdr.values
    return df


# -----------------------------
# Aggregate N windows into one "super-window"
# -----------------------------
DELTA_SUM_COLS = ["d_tx_success", "d_tx_fail", "d_tx_busy", "d_tx_qdrop", "d_wake_ms", "d_total_ms", "denom_pdr"]


def aggregate_windows(df: pd.DataFrame, n: int, base_interval_s: float) -> pd.DataFrame:
    if n <= 1:
        return df

    df = df.copy()
    df = df.sort_values(["node", "t_ms"]).reset_index(drop=True)

    skip_cols = set([
        "node", "t_ms", "pdr_now", "duty_now", "tx_attempts", "attempt_rate",
        "busy_ratio", "fail_ratio", "qdrop_ratio", "loss_queue", "reset_flag"
    ])
    skip_cols |= set(DELTA_SUM_COLS)

    num_candidates = []
    for c in df.columns:
        if c in skip_cols or c == "node":
            continue
        if pd.api.types.is_numeric_dtype(df[c]):
            num_candidates.append(c)

    df["_i"] = df.groupby("node", sort=False).cumcount()
    df["_blk"] = (df["_i"] // int(n)).astype(int)

    agg_spec = {c: "sum" for c in DELTA_SUM_COLS if c in df.columns}
    agg_spec["t_ms"] = "last"
    if "reset_flag" in df.columns:
        agg_spec["reset_flag"] = "max"
    for c in num_candidates:
        agg_spec[c] = "mean"

    g = df.groupby(["node", "_blk"], sort=False).agg(agg_spec).reset_index(drop=False)

    interval_eff = float(base_interval_s) * float(n)
    d_tx_success = pd.to_numeric(g.get("d_tx_success", np.nan), errors="coerce").fillna(0.0)
    d_tx_fail = pd.to_numeric(g.get("d_tx_fail", np.nan), errors="coerce").fillna(0.0)
    d_tx_busy = pd.to_numeric(g.get("d_tx_busy", np.nan), errors="coerce").fillna(0.0)
    d_tx_qdrop = pd.to_numeric(g.get("d_tx_qdrop", np.nan), errors="coerce").fillna(0.0)
    d_wake_ms = pd.to_numeric(g.get("d_wake_ms", np.nan), errors="coerce")
    d_total_ms = pd.to_numeric(g.get("d_total_ms", np.nan), errors="coerce")
    denom_pdr = pd.to_numeric(g.get("denom_pdr", np.nan), errors="coerce")

    tx_attempts = (d_tx_success + d_tx_fail + d_tx_busy).astype(float)
    g["pdr_now"] = safe_div(d_tx_success.values, denom_pdr.values)
    g["duty_now"] = safe_div(d_wake_ms.values, d_total_ms.values)
    g["tx_attempts"] = tx_attempts.values
    g["attempt_rate"] = safe_div(tx_attempts.values, interval_eff) if interval_eff > 0 else np.full(len(g), np.nan)
    g["busy_ratio"] = safe_div(d_tx_busy.values, tx_attempts.values)
    g["fail_ratio"] = safe_div(d_tx_fail.values, tx_attempts.values)
    g["qdrop_ratio"] = safe_div(d_tx_qdrop.values, denom_pdr.values)
    g["loss_queue"] = safe_div(d_tx_qdrop.values, denom_pdr.values)

    return g.drop(columns=["_blk"], errors="ignore")


# -----------------------------
# Config attachment (CSV-only)
# -----------------------------
def _attach_config_from_csv(df: pd.DataFrame) -> pd.DataFrame:
    df = df.copy()

    def get_num_any(names):
        for n in names:
            if n in df.columns:
                return pd.to_numeric(df[n], errors="coerce")
        return None

    cp_us = get_num_any(CONFIG_ALIAS_CANDS["cp_duration_us"])
    cp_max_us = get_num_any(CONFIG_ALIAS_CANDS["cp_max_us"])
    sf_us = get_num_any(CONFIG_ALIAS_CANDS["sf_us"])
    wp_ms = get_num_any(CONFIG_ALIAS_CANDS["wp_ms"])
    k_max = get_num_any(CONFIG_ALIAS_CANDS["k_max"])
    k_sf = get_num_any(CONFIG_ALIAS_CANDS["k_sf"])

    # derive cp_us / wp_ms
    if cp_us is None and wp_ms is not None:
        cp_us = wp_ms.astype(float) * 1000.0
    if wp_ms is None and cp_us is not None:
        wp_ms = cp_us.astype(float) / 1000.0

    # derive k_max and cp_max_us
    if k_max is None and cp_us is not None and cp_max_us is not None:
        k_max = safe_div(cp_max_us.values, cp_us.values)
        k_max = pd.Series(k_max, index=df.index)
    if cp_max_us is None and cp_us is not None and k_max is not None:
        cp_max_us = cp_us.astype(float) * pd.to_numeric(k_max, errors="coerce").astype(float)

    # derive k_sf and sf_us
    if k_sf is None and cp_us is not None and sf_us is not None:
        k_sf = safe_div(sf_us.values, cp_us.values)
        k_sf = pd.Series(k_sf, index=df.index)
    if sf_us is None and cp_us is not None and k_sf is not None:
        sf_us = cp_us.astype(float) * pd.to_numeric(k_sf, errors="coerce").astype(float)

    # write normalized columns only if derivable
    if cp_us is not None:
        df["cp_duration_us"] = pd.to_numeric(cp_us, errors="coerce")
    if cp_max_us is not None:
        df["cp_max_us"] = pd.to_numeric(cp_max_us, errors="coerce")
    if sf_us is not None:
        df["sf_us"] = pd.to_numeric(sf_us, errors="coerce")
    if wp_ms is not None:
        df["wp_ms"] = pd.to_numeric(wp_ms, errors="coerce")
    if k_max is not None:
        df["k_max"] = pd.to_numeric(k_max, errors="coerce")
    if k_sf is not None:
        df["k_sf"] = pd.to_numeric(k_sf, errors="coerce")

    if "sf_us" in df.columns and "cp_max_us" in df.columns:
        df["sf_div_cpmax"] = safe_div(df["sf_us"].values, df["cp_max_us"].values)
    if "cp_max_us" in df.columns and "sf_us" in df.columns:
        df["cpmax_div_sf"] = safe_div(df["cp_max_us"].values, df["sf_us"].values)

    return df


# -----------------------------
# Feature frame builder
# -----------------------------
def build_feature_frame_delta(
    node_df: pd.DataFrame,
    feature_cols: List[str],
    medians: Dict[str, float],
    interval_s: float,
    strict_features: bool,
    agg_windows_n: int,
    feature_mode: str,
    cp_us: Optional[float] = None,
    max_us: Optional[float] = None,
    sf_us: Optional[float] = None,
    prepared_df: Optional[pd.DataFrame] = None,
) -> pd.DataFrame:
    if prepared_df is not None:
        df = prepared_df.copy()
    else:
        df = prepare_state_frame(
            node_df=node_df,
            interval_s=float(interval_s),
            agg_windows_n=int(agg_windows_n),
        )

    mode = (feature_mode or "config-blind").lower().strip()
    bundle_cfg_features = [c for c in feature_cols if c in CONFIG_FEATURES]

    # inject config ONLY in config-based mode, from CLI args
    if feature_mode == "config-based":
        if cp_us is None or max_us is None or sf_us is None:
            raise ValueError(
                "config-based mode requires --cp-us, --max-us, and --sf-us"
            )

        cp_us = float(cp_us)
        max_us = float(max_us)
        sf_us = float(sf_us)

        df["cp_duration_us"] = cp_us
        df["cp_max_us"] = max_us
        df["sf_us"] = sf_us
        df["wp_ms"] = cp_us / 1000.0
        df["k_sf"] = sf_us / cp_us if cp_us > 0 else np.nan

        kmax = max_us / cp_us if cp_us > 0 else np.nan
        df["k_max"] = kmax
        df["sf_div_cpmax"] = safe_div(df["sf_us"].values, df["cp_max_us"].values)
        df["cpmax_div_sf"] = safe_div(df["cp_max_us"].values, df["sf_us"].values)

    elif mode == "config-blind":
        if bundle_cfg_features:
            raise ValueError(
                "This bundle expects config-derived features "
                f"{bundle_cfg_features}, but --feature-mode=config-blind was requested. "
                "Use a config-blind bundle or run config-based mode with config columns present in the CSV."
            )
    else:
        raise ValueError(f"Unknown feature_mode: {feature_mode}")

    missing_before_fill = []
    allnan_before_fill = []
    for c in feature_cols:
        if c == "node":
            continue
        if c not in df.columns:
            missing_before_fill.append(c)
        else:
            s = pd.to_numeric(df[c], errors="coerce")
            if s.notna().sum() == 0:
                allnan_before_fill.append(c)

    if strict_features:
        missing_from_csv = [c for c in feature_cols if c != "node" and c not in df.columns]
        if missing_from_csv:
            raise ValueError(
                f"Missing required raw features before fill: {missing_from_csv}"
            )
    
    for c in feature_cols:
        if c not in df.columns:
            df[c] = medians.get(c, np.nan)

    for c in feature_cols:
        if c == "node":
            df[c] = df["node"].astype(str)
        else:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    df[feature_cols] = df[feature_cols].replace([np.inf, -np.inf], np.nan)
    for c in feature_cols:
        if c == "node":
            continue
        if df[c].isna().any():
            df[c] = df[c].fillna(medians.get(c, 0.0))

    if strict_features and (missing_before_fill or allnan_before_fill):
        raise ValueError(
            "Required features missing from CSV before median filling. "
            f"missing={missing_before_fill}, all_nan={allnan_before_fill}"
        )

    return df


# -----------------------------
# Autoregressive rollout
# -----------------------------
def run_rollout(
    models: Dict,
    feat_df: pd.DataFrame,
    feature_cols: List[str],
    clip_outputs: bool,
    mode: str,
    calib_every: int,
    ewma_span: Optional[float] = None,
) -> Tuple[np.ndarray, np.ndarray]:
    mode = (mode or "teacher").lower().strip()
    X_all = feat_df[feature_cols].copy()

    if mode == "teacher":
        p = models["pdr"].predict(X_all)
        d = models["duty"].predict(X_all)
        if clip_outputs:
            p = clip01(p)
            d = clip01(d)
        return p, d

    if mode not in {"ar", "ar_calib"}:
        raise ValueError(f"Unknown rollout mode: {mode}")

    work = feat_df.copy()
    p_out = np.full(len(work), np.nan, dtype=float)
    d_out = np.full(len(work), np.nan, dtype=float)

    has_pdr_now = ("pdr_now" in feature_cols) and ("pdr_now" in work.columns)
    has_duty_now = ("duty_now" in feature_cols) and ("duty_now" in work.columns)

    pdr_ewma_cols = [c for c in feature_cols if ("ewma" in c.lower() and "pdr" in c.lower() and c in work.columns)]
    duty_ewma_cols = [c for c in feature_cols if ("ewma" in c.lower() and "duty" in c.lower() and c in work.columns)]

    alpha = None
    if ewma_span is not None:
        ewma_span = float(ewma_span)
        if ewma_span <= 0:
            raise ValueError("--ewma-span must be > 0")
        alpha = 2.0 / (ewma_span + 1.0)

    real_ref = feat_df
    calib_every = int(calib_every) if calib_every is not None else 0
    if mode == "ar_calib" and calib_every < 1:
        calib_every = 1

    def _ewma_update(prev_ewma, x_new):
        if alpha is None or not np.isfinite(alpha):
            return prev_ewma
        if not np.isfinite(x_new):
            return prev_ewma
        if not np.isfinite(prev_ewma):
            return float(x_new)
        return float(alpha * x_new + (1.0 - alpha) * prev_ewma)

    for i in range(len(work)):
        Xi = work.loc[[i], feature_cols].copy()

        pi = float(models["pdr"].predict(Xi)[0])
        di = float(models["duty"].predict(Xi)[0])

        if clip_outputs:
            pi = float(clip01([pi])[0])
            di = float(clip01([di])[0])

        p_out[i] = pi
        d_out[i] = di

        if i + 1 < len(work):
            j = i + 1
            if has_pdr_now:
                work.at[j, "pdr_now"] = pi
            if has_duty_now:
                work.at[j, "duty_now"] = di

            if alpha is not None:
                for c in pdr_ewma_cols:
                    prev_ew = pd.to_numeric(work.at[i, c], errors="coerce")
                    work.at[j, c] = _ewma_update(prev_ew, pi)
                for c in duty_ewma_cols:
                    prev_ew = pd.to_numeric(work.at[i, c], errors="coerce")
                    work.at[j, c] = _ewma_update(prev_ew, di)

            if mode == "ar_calib" and (j % calib_every) == 0:
                if has_pdr_now and "pdr_now" in real_ref.columns:
                    v = pd.to_numeric(real_ref.at[j, "pdr_now"], errors="coerce")
                    if np.isfinite(v):
                        work.at[j, "pdr_now"] = float(v)
                if has_duty_now and "duty_now" in real_ref.columns:
                    v = pd.to_numeric(real_ref.at[j, "duty_now"], errors="coerce")
                    if np.isfinite(v):
                        work.at[j, "duty_now"] = float(v)
                for c in pdr_ewma_cols:
                    if c in real_ref.columns:
                        v = pd.to_numeric(real_ref.at[j, c], errors="coerce")
                        if np.isfinite(v):
                            work.at[j, c] = float(v)
                for c in duty_ewma_cols:
                    if c in real_ref.columns:
                        v = pd.to_numeric(real_ref.at[j, c], errors="coerce")
                        if np.isfinite(v):
                            work.at[j, c] = float(v)

    return p_out, d_out




def _select_regime_value_at_index(gate_series: pd.Series, idx: int, threshold: float) -> Tuple[str, float]:
    if gate_series is None or idx >= len(gate_series):
        return "periodic", float("nan")
    try:
        v = pd.to_numeric(pd.Series([gate_series.iloc[idx]]), errors="coerce").iloc[0]
    except Exception:
        v = np.nan
    if not np.isfinite(v):
        return "periodic", float("nan")
    return ("burst" if float(v) > float(threshold) else "periodic"), float(v)


def _update_work_next_step(
    work: pd.DataFrame,
    real_ref: pd.DataFrame,
    feature_cols: List[str],
    i: int,
    pred_pdr: float,
    pred_duty: float,
    mode: str,
    calib_every: int,
    alpha: Optional[float],
):
    if i + 1 >= len(work):
        return

    j = i + 1
    has_pdr_now = ("pdr_now" in feature_cols) and ("pdr_now" in work.columns)
    has_duty_now = ("duty_now" in feature_cols) and ("duty_now" in work.columns)
    pdr_ewma_cols = [c for c in feature_cols if ("ewma" in c.lower() and "pdr" in c.lower() and c in work.columns)]
    duty_ewma_cols = [c for c in feature_cols if ("ewma" in c.lower() and "duty" in c.lower() and c in work.columns)]

    def _ewma_update(prev_ewma, x_new):
        if alpha is None or not np.isfinite(alpha):
            return prev_ewma
        if not np.isfinite(x_new):
            return prev_ewma
        if not np.isfinite(prev_ewma):
            return float(x_new)
        return float(alpha * x_new + (1.0 - alpha) * prev_ewma)

    if has_pdr_now:
        work.at[j, "pdr_now"] = pred_pdr
    if has_duty_now:
        work.at[j, "duty_now"] = pred_duty

    if alpha is not None:
        for c in pdr_ewma_cols:
            prev_ew = pd.to_numeric(work.at[i, c], errors="coerce")
            work.at[j, c] = _ewma_update(prev_ew, pred_pdr)
        for c in duty_ewma_cols:
            prev_ew = pd.to_numeric(work.at[i, c], errors="coerce")
            work.at[j, c] = _ewma_update(prev_ew, pred_duty)

    if mode == "ar_calib" and (j % calib_every) == 0:
        if has_pdr_now and "pdr_now" in real_ref.columns:
            v = pd.to_numeric(real_ref.at[j, "pdr_now"], errors="coerce")
            if np.isfinite(v):
                work.at[j, "pdr_now"] = float(v)
        if has_duty_now and "duty_now" in real_ref.columns:
            v = pd.to_numeric(real_ref.at[j, "duty_now"], errors="coerce")
            if np.isfinite(v):
                work.at[j, "duty_now"] = float(v)
        for c in pdr_ewma_cols:
            if c in real_ref.columns:
                v = pd.to_numeric(real_ref.at[j, c], errors="coerce")
                if np.isfinite(v):
                    work.at[j, c] = float(v)
        for c in duty_ewma_cols:
            if c in real_ref.columns:
                v = pd.to_numeric(real_ref.at[j, c], errors="coerce")
                if np.isfinite(v):
                    work.at[j, c] = float(v)


def run_rollout_gated_two_models(
    periodic_models: Dict,
    periodic_feat_df: pd.DataFrame,
    periodic_feature_cols: List[str],
    periodic_clip_outputs: bool,
    burst_models: Dict,
    burst_feat_df: pd.DataFrame,
    burst_feature_cols: List[str],
    burst_clip_outputs: bool,
    gate_series: pd.Series,
    gate_threshold: float,
    mode: str,
    calib_every: int,
    ewma_span: Optional[float] = None,
) -> Tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    mode = (mode or "teacher").lower().strip()
    if len(periodic_feat_df) != len(burst_feat_df):
        raise ValueError("Periodic and burst feature frames must have the same number of rows.")

    n = len(periodic_feat_df)
    p_out = np.full(n, np.nan, dtype=float)
    d_out = np.full(n, np.nan, dtype=float)
    regime_out = np.empty(n, dtype=object)
    gate_out = np.full(n, np.nan, dtype=float)

    alpha = None
    if ewma_span is not None:
        ewma_span = float(ewma_span)
        if ewma_span <= 0:
            raise ValueError("--ewma-span must be > 0")
        alpha = 2.0 / (ewma_span + 1.0)

    if mode not in {"teacher", "ar", "ar_calib"}:
        raise ValueError(f"Unknown rollout mode: {mode}")

    periodic_work = periodic_feat_df.copy()
    burst_work = burst_feat_df.copy()
    periodic_real = periodic_feat_df
    burst_real = burst_feat_df

    calib_every = int(calib_every) if calib_every is not None else 0
    if mode == "ar_calib" and calib_every < 1:
        calib_every = 1

    for i in range(n):
        regime, gate_value = _select_regime_value_at_index(gate_series, i, gate_threshold)
        regime_out[i] = regime
        gate_out[i] = gate_value

        if regime == "burst":
            Xi = burst_work.loc[[i], burst_feature_cols].copy()
            pi = float(burst_models["pdr"].predict(Xi)[0])
            di = float(burst_models["duty"].predict(Xi)[0])
            if burst_clip_outputs:
                pi = float(clip01([pi])[0])
                di = float(clip01([di])[0])
        else:
            Xi = periodic_work.loc[[i], periodic_feature_cols].copy()
            pi = float(periodic_models["pdr"].predict(Xi)[0])
            di = float(periodic_models["duty"].predict(Xi)[0])
            if periodic_clip_outputs:
                pi = float(clip01([pi])[0])
                di = float(clip01([di])[0])

        p_out[i] = pi
        d_out[i] = di

        if mode in {"ar", "ar_calib"}:
            _update_work_next_step(
                work=periodic_work,
                real_ref=periodic_real,
                feature_cols=periodic_feature_cols,
                i=i,
                pred_pdr=pi,
                pred_duty=di,
                mode=mode,
                calib_every=calib_every,
                alpha=alpha,
            )
            _update_work_next_step(
                work=burst_work,
                real_ref=burst_real,
                feature_cols=burst_feature_cols,
                i=i,
                pred_pdr=pi,
                pred_duty=di,
                mode=mode,
                calib_every=calib_every,
                alpha=alpha,
            )

    return p_out, d_out, regime_out, gate_out

# -----------------------------
# Plot helpers
# -----------------------------
def _rolling_weighted_pdr(pdr: np.ndarray, denom: np.ndarray, n: int) -> np.ndarray:
    pdr = np.asarray(pdr, dtype=float)
    denom = np.asarray(denom, dtype=float)
    denom_use = np.where(np.isfinite(pdr) & np.isfinite(denom), denom, 0.0)
    succ_use = np.where(np.isfinite(pdr) & np.isfinite(denom), pdr * denom, 0.0)
    s_denom = pd.Series(denom_use).rolling(window=n, min_periods=1).sum().to_numpy()
    s_succ = pd.Series(succ_use).rolling(window=n, min_periods=1).sum().to_numpy()
    return np.divide(s_succ, s_denom, out=np.full_like(s_denom, np.nan, dtype=float), where=s_denom > 0)


def plot_all_nodes_subplots_pdr_lastN(
    pred_csv_files: List[Path],
    out_png_path: Path,
    last_n: int,
    time_col: str = "t_ms",
    x_as_window: bool = True,
    subplot_cols: int = 0,
):
    if not pred_csv_files or int(last_n) <= 0:
        return
    nwin = int(last_n)
    n = len(pred_csv_files)
    cols = int(subplot_cols) if int(subplot_cols) > 0 else int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / cols))

    fig_w = max(8.0, cols * 3.2)
    fig_h = max(4.0, rows * 2.2)
    fig, axes = plt.subplots(rows, cols, figsize=(fig_w, fig_h), sharex=False, sharey=True)
    axes = np.atleast_1d(axes).ravel()

    for ax, f in zip(axes, pred_csv_files):
        df = pd.read_csv(f).replace([np.inf, -np.inf], np.nan)
        if df.empty:
            ax.set_axis_off()
            continue
        node = str(df["node"].iloc[0]) if "node" in df.columns else f.stem.replace("_pred", "")
        if time_col not in df.columns:
            df[time_col] = np.arange(len(df), dtype=int)
        df = df.sort_values(time_col).reset_index(drop=True)
        x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].values
        x_label = "Window #" if x_as_window else time_col

        denom = pd.to_numeric(df.get("denom_pdr_next", np.nan), errors="coerce").to_numpy(dtype=float)
        pred_p = pd.to_numeric(df.get("pred_pdr_next", np.nan), errors="coerce").to_numpy(dtype=float)
        true_p = pd.to_numeric(df.get("true_pdr_next", np.nan), errors="coerce").to_numpy(dtype=float)

        roll_pred = _rolling_weighted_pdr(pred_p, denom, n=nwin)
        roll_true = _rolling_weighted_pdr(true_p, denom, n=nwin)

        ax.plot(x, roll_pred, linewidth=1.3, label="pred")
        ax.plot(x, roll_true, linewidth=0.5, linestyle="--", label="true")
        ax.set_title(node, fontsize=9)
        ax.set_xlabel(x_label, fontsize=8)
        ax.set_ylim(-0.05, 1.05)
        ax.grid(True, alpha=0.25)

    for ax in axes[len(pred_csv_files):]:
        ax.set_axis_off()

    fig.supylabel(f"PDR over last {nwin} windows")
    fig.suptitle(f"All nodes - Rolling accumulated PDR (last {nwin}) (pred vs real)", y=0.995)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper right", frameon=False)
    out_png_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout(rect=[0.02, 0.02, 0.98, 0.96])
    fig.savefig(out_png_path, dpi=160)
    plt.close(fig)
    print(f"Wrote: {out_png_path}")


def plot_all_nodes_subplots_next_vs_true(
    pred_csv_files: List[Path],
    out_png_path: Path,
    y_pred_col: str,
    y_true_col: str,
    ylabel: str,
    title: str,
    time_col: str = "t_ms",
    x_as_window: bool = True,
    subplot_cols: int = 0,
):
    if not pred_csv_files:
        return

    n = len(pred_csv_files)
    cols = int(subplot_cols) if int(subplot_cols) > 0 else int(math.ceil(math.sqrt(n)))
    rows = int(math.ceil(n / cols))

    fig_w = max(8.0, cols * 3.2)
    fig_h = max(4.0, rows * 2.2)
    fig, axes = plt.subplots(rows, cols, figsize=(fig_w, fig_h), sharex=False, sharey=True)
    axes = np.atleast_1d(axes).ravel()

    for ax, f in zip(axes, pred_csv_files):
        df = pd.read_csv(f).replace([np.inf, -np.inf], np.nan)
        if df.empty:
            ax.set_axis_off()
            continue
        node = str(df["node"].iloc[0]) if "node" in df.columns else f.stem.replace("_pred", "")
        if time_col not in df.columns:
            df[time_col] = np.arange(len(df), dtype=int)
        df = df.sort_values(time_col).reset_index(drop=True)
        x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].values
        x_label = "Window #" if x_as_window else time_col
        yp = pd.to_numeric(df.get(y_pred_col, np.nan), errors="coerce").to_numpy(dtype=float)
        yt = pd.to_numeric(df.get(y_true_col, np.nan), errors="coerce").to_numpy(dtype=float)
        ax.plot(x, yp, linewidth=1.3, label="pred")
        ax.plot(x, yt, linewidth=1.0, linestyle="--", label="true")
        ax.set_title(node, fontsize=9)
        ax.set_xlabel(x_label, fontsize=8)
        ax.grid(True, alpha=0.25)

    for ax in axes[len(pred_csv_files):]:
        ax.set_axis_off()

    fig.supylabel(ylabel)
    fig.suptitle(title, y=0.995)
    handles, labels = axes[0].get_legend_handles_labels()
    fig.legend(handles, labels, loc="upper right", frameon=False)
    out_png_path.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout(rect=[0.02, 0.02, 0.98, 0.96])
    fig.savefig(out_png_path, dpi=160)
    plt.close(fig)
    print(f"Wrote: {out_png_path}")


def plot_accumulated_pdr(
    pred_csv_path: Path,
    out_png_dir: Path,
    time_col: str = "t_ms",
    last_n: int = 0,
    x_as_window: bool = False,
):
    df = pd.read_csv(pred_csv_path).replace([np.inf, -np.inf], np.nan)
    if df.empty:
        return
    out_png_dir.mkdir(parents=True, exist_ok=True)

    node = str(df["node"].iloc[0]) if "node" in df.columns else pred_csv_path.stem.replace("_pred", "")
    if time_col not in df.columns:
        df[time_col] = np.arange(len(df), dtype=int)
    df = df.sort_values(time_col).reset_index(drop=True)
    x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].values
    x_label = "Window #" if x_as_window else time_col

    if "denom_pdr_next" not in df.columns:
        return
    if "pred_pdr_next" not in df.columns or "true_pdr_next" not in df.columns:
        return

    denom = pd.to_numeric(df["denom_pdr_next"], errors="coerce").fillna(0.0).values
    true_p = pd.to_numeric(df["true_pdr_next"], errors="coerce").values
    pred_p = pd.to_numeric(df["pred_pdr_next"], errors="coerce").values

    if last_n and int(last_n) > 0:
        n = int(last_n)
        denom_true = np.where(np.isfinite(denom) & np.isfinite(true_p), denom, 0.0)
        succ_true = np.where(np.isfinite(true_p), true_p * denom, 0.0)
        denom_pred = np.where(np.isfinite(denom) & np.isfinite(pred_p), denom, 0.0)
        succ_pred = np.where(np.isfinite(pred_p), pred_p * denom, 0.0)

        s_denom_true = pd.Series(denom_true).rolling(window=n, min_periods=1).sum().to_numpy()
        s_succ_true = pd.Series(succ_true).rolling(window=n, min_periods=1).sum().to_numpy()
        s_denom_pred = pd.Series(denom_pred).rolling(window=n, min_periods=1).sum().to_numpy()
        s_succ_pred = pd.Series(succ_pred).rolling(window=n, min_periods=1).sum().to_numpy()

        roll_true = np.divide(s_succ_true, s_denom_true, out=np.full_like(s_denom_true, np.nan, dtype=float), where=s_denom_true > 0)
        roll_pred = np.divide(s_succ_pred, s_denom_pred, out=np.full_like(s_denom_pred, np.nan, dtype=float), where=s_denom_pred > 0)

        plt.figure(figsize=(5, 2))
        plt.plot(x, roll_pred, label=f"rolling pred PDR (last {n})")
        plt.plot(x, roll_true, label=f"rolling real PDR (last {n})")
        plt.ylim(-0.05, 1.05)
        plt.xlabel(x_label)
        plt.ylabel(f"PDR over last {n} windows")
        plt.title(f"{node} - Rolling accumulated PDR (pred vs real)")
        plt.legend()
        plt.tight_layout()
        plt.savefig(out_png_dir / f"{node}_pdr_rolling_last{n}_pred_vs_real.png", dpi=160)
        plt.close()
        return

    true_succ = np.where(np.isfinite(true_p), true_p * denom, np.nan)
    pred_succ = np.where(np.isfinite(pred_p), pred_p * denom, np.nan)
    denom_use = np.where(np.isfinite(denom) & np.isfinite(true_p), denom, 0.0)
    true_succ_use = np.where(np.isfinite(true_succ), true_succ, 0.0)
    pred_succ_use = np.where(np.isfinite(pred_succ), pred_succ, 0.0)
    cum_denom = np.cumsum(denom_use)
    cum_true = np.divide(np.cumsum(true_succ_use), cum_denom, out=np.full_like(cum_denom, np.nan), where=cum_denom > 0)
    cum_pred = np.divide(np.cumsum(pred_succ_use), cum_denom, out=np.full_like(cum_denom, np.nan), where=cum_denom > 0)

    plt.figure(figsize=(5, 2))
    plt.plot(x, cum_pred, label="accumulated pred PDR")
    plt.plot(x, cum_true, label="accumulated real PDR")
    plt.ylim(-0.05, 1.05)
    plt.xlabel(x_label)
    plt.ylabel("Cumulative PDR")
    plt.title(f"{node} - Accumulated PDR (pred vs real)")
    plt.legend()
    plt.tight_layout()
    plt.savefig(out_png_dir / f"{node}_pdr_cumulative_pred_vs_real.png", dpi=160)
    plt.close()


def plot_node_next_vs_true(pred_csv_path: Path, out_png_dir: Path, time_col: str = "t_ms", x_as_window: bool = False):
    df = pd.read_csv(pred_csv_path).replace([np.inf, -np.inf], np.nan)
    if df.empty:
        return

    node = str(df["node"].iloc[0]) if "node" in df.columns else pred_csv_path.stem.replace("_pred", "")
    out_png_dir.mkdir(parents=True, exist_ok=True)

    if time_col not in df.columns:
        df[time_col] = np.arange(len(df), dtype=int)
    df = df.sort_values(time_col).reset_index(drop=True)
    x = np.arange(len(df), dtype=int) if x_as_window else df[time_col].values
    x_label = "Window #" if x_as_window else time_col

    has_pdr = ("pred_pdr_next" in df.columns) and ("true_pdr_next" in df.columns) and df["true_pdr_next"].notna().any()
    has_duty = ("pred_duty_next" in df.columns) and ("true_duty_next" in df.columns) and df["true_duty_next"].notna().any()

    if has_pdr:
        plt.figure(figsize=(5, 2))
        plt.plot(x, df["pred_pdr_next"], label="pred pdr_next")
        plt.plot(x, df["true_pdr_next"], label="real pdr_next")
        plt.xlabel(x_label)
        plt.ylabel("PDR (next)")
        plt.title(f"{node} - Pred vs Real PDR_next")
        plt.ylim(-0.05, 1.05)
        plt.legend()
        plt.tight_layout()
        plt.savefig(out_png_dir / f"{node}_pdr_next.png", dpi=160)
        plt.close()

    if has_duty:
        plt.figure(figsize=(5, 2))
        plt.plot(x, df["pred_duty_next"], label="pred duty_next")
        plt.plot(x, df["true_duty_next"], label="real duty_next")
        plt.xlabel(x_label)
        plt.ylabel("Duty cycle (next)")
        plt.title(f"{node} - Pred vs Real Duty_next")
        plt.ylim(-0.05, 1.05)
        plt.legend()
        plt.tight_layout()
        plt.savefig(out_png_dir / f"{node}_duty_next.png", dpi=160)
        plt.close()


# -----------------------------
# Main
# -----------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--exp-folder", required=True, help="Path to ONE experiment folder (contains m3-*.csv)")
    ap.add_argument("--bundle", help="Trained model bundle (.joblib)")
    ap.add_argument("--outdir", default="predictions", help="Output base directory")
    ap.add_argument("--clip-outputs", action="store_true", help="Clip predicted ratios to [0,1]")
    ap.add_argument("--time-col", default="t_ms", help="Time column name in node CSVs (default: t_ms)")
    ap.add_argument("--interval", type=float, default=15.0, help="Base window interval seconds (must match logs)")
    ap.add_argument("--agg-windows", type=int, default=1, help="Aggregate every N windows into one step")
    ap.add_argument("--strict-features", action="store_true", help="Fail if required features are missing in the CSV")

    ap.add_argument(
        "--rollout",
        choices=["teacher", "ar", "ar_calib"],
        default="teacher",
        help=(
            "teacher: predict using true features; "
            "ar: pure autoregressive; "
            "ar_calib: AR but overwrite pdr_now/duty_now with real values every N steps (--calib-every)."
        ),
    )
    ap.add_argument("--calib-every", type=int, default=0, help="Calibration period in aggregated steps for ar_calib")
    ap.add_argument("--pdr-last-n", type=int, default=0, help="If >0: plot rolling accumulated PDR over last N aggregated windows")
    ap.add_argument("--x-as-window", action="store_true", help="Use window index on x-axis instead of time")
    ap.add_argument("--all-nodes-figs", action="store_true", help="Also produce multi-node subplot figures")
    ap.add_argument("--subplot-cols", type=int, default=6, help="Number of columns in all-nodes subplot figures")
    ap.add_argument(
        "--ewma-span",
        type=float,
        default=None,
        help=(
            "EWMA span used in training for EWMA features. Required for --rollout ar and ar_calib "
            "when the feature set includes EWMA columns."
        ),
    )

    ap.add_argument(
        "--feature-mode",
        default="auto",
        choices=["auto", "config-based", "config-blind"],
        help="auto = infer from bundle features; config-based = inject config from CLI args; config-blind = no config features",
    )

    ap.add_argument("--cp-us", type=float, default=10000,
                    help="CP duration in microseconds for config-based mode.")
    ap.add_argument("--max-us", type=float, default=30000,
                    help="CP max duration in microseconds for config-based mode.")
    ap.add_argument("--sf-us", type=float, default=400000,
                    help="Superframe duration in microseconds for config-based mode.")

    ap.add_argument(
        "--burstiness-col",
        default="auto",
        choices=["auto", "app_burstiness", "mac_burstiness", "none"],
        help="Optional validation hint for the burstiness feature expected by the bundle.",
    )

    ap.add_argument("--periodic-bundle", default="",
                    help="Bundle used when burstiness <= threshold.")
    ap.add_argument("--burst-bundle", default="",
                    help="Bundle used when burstiness > threshold.")
    ap.add_argument("--gate-burstiness-col", default="app_burstiness",
                    choices=["app_burstiness", "mac_burstiness", "none"],
                    help="Observed state column used to choose periodic vs burst bundle.")
    ap.add_argument("--gate-threshold", type=float, default=0.5,
                    help="Burst regime is selected when gate burstiness > threshold.")

    ap.add_argument(
        "--max-minutes",
        type=float,
        default=0.0,
        help="If > 0, use only the first N minutes from the experiment start."
    )

    args = ap.parse_args()

    exp_path = Path(args.exp_folder).expanduser().resolve()
    if not exp_path.is_dir():
        raise SystemExit(f"Not a folder: {exp_path}")

    use_dual_bundles = bool(args.periodic_bundle or args.burst_bundle)

    if use_dual_bundles:
        if args.bundle:
            raise SystemExit("Use either --bundle OR (--periodic-bundle and --burst-bundle), not both.")
        if not args.periodic_bundle or not args.burst_bundle:
            raise SystemExit("Dual-model mode requires both --periodic-bundle and --burst-bundle.")

        periodic_bundle = joblib.load(args.periodic_bundle)
        burst_bundle = joblib.load(args.burst_bundle)

        periodic_meta = periodic_bundle.get("meta", {})
        burst_meta = burst_bundle.get("meta", {})

        periodic_features = list(periodic_meta.get("features") or [])
        burst_features = list(burst_meta.get("features") or [])

        if not periodic_features:
            raise SystemExit("Periodic bundle meta does not contain 'features'.")
        if not burst_features:
            raise SystemExit("Burst bundle meta does not contain 'features'.")

        periodic_feature_mode = infer_feature_mode("auto", periodic_features, periodic_meta)
        burst_feature_mode = infer_feature_mode("auto", burst_features, burst_meta)

        print(f"[gate] dual-model mode enabled")
        print(f"[gate] burstiness_col={args.gate_burstiness_col} threshold={args.gate_threshold}")
        print(f"[periodic] feature_mode={periodic_feature_mode}")
        print(f"[burst] feature_mode={burst_feature_mode}")

        if periodic_feature_mode == "config-based":
            if args.cp_us is None or args.max_us is None or args.sf_us is None:
                raise SystemExit("Periodic bundle is config-based, so --cp-us, --max-us, and --sf-us are required.")

        if args.rollout in {"ar", "ar_calib"}:
            uses_ewma = any("ewma" in str(c).lower() for c in (periodic_features + burst_features))
            if uses_ewma and args.ewma_span is None:
                ap.error("--ewma-span is required for autoregressive rollout when one selected bundle uses EWMA features.")

    else:
        if not args.bundle:
            raise SystemExit("Single-model mode requires --bundle.")

        bundle = joblib.load(args.bundle)
        models = bundle["models"]
        meta_bundle = bundle.get("meta", {})
        feature_cols = list(meta_bundle.get("features") or [])

        if not feature_cols:
            raise SystemExit("Bundle meta does not contain 'features'. Re-train with saving meta['features'].")

        uses_cfg = bundle_uses_config_features(feature_cols)

        if args.feature_mode == "auto":
            feature_mode = "config-based" if uses_cfg else "config-blind"
        else:
            feature_mode = args.feature_mode

        if feature_mode == "config-based" and not uses_cfg:
            raise SystemExit("Bundle does not use config features, but --feature-mode config-based was requested.")

        if feature_mode == "config-blind" and uses_cfg:
            raise SystemExit("Bundle uses config features, but --feature-mode config-blind was requested.")

        if feature_mode == "config-based":
            if args.cp_us is None or args.max_us is None or args.sf_us is None:
                raise SystemExit("config-based mode requires --cp-us, --max-us, and --sf-us")

        bundle_burstiness_col = str(meta_bundle.get("burstiness_col", "none"))

        print(f"[mode] feature_mode={feature_mode}")
        if feature_mode == "config-based":
            print(f"[mode] cp_us={args.cp_us} max_us={args.max_us} sf_us={args.sf_us}")
        print(f"[mode] bundle_burstiness_col={bundle_burstiness_col}")

        if args.burstiness_col != "auto":
            if bundle_burstiness_col != str(args.burstiness_col):
                raise SystemExit(
                    f"Burstiness mismatch: bundle expects '{bundle_burstiness_col}', "
                    f"but --burstiness-col {args.burstiness_col} was provided."
                )

        feature_mode = infer_feature_mode(args.feature_mode, feature_cols, meta_bundle)
        medians = dict(meta_bundle.get("medians", {}))
        clip_default = bool(meta_bundle.get("clip_outputs", False))

        if args.rollout in {"ar", "ar_calib"}:
            uses_ewma = any("ewma" in str(c).lower() for c in feature_cols)
            if uses_ewma and args.ewma_span is None:
                ap.error("--ewma-span is required for autoregressive rollout when the bundle uses EWMA features.")

    out_base = Path(args.outdir).expanduser().resolve() / exp_path.name
    out_base.mkdir(parents=True, exist_ok=True)

    node_files = sorted([p for p in exp_path.iterdir() if p.is_file() and re.match(r"m3-\d+\.csv$", p.name)])
    if not node_files:
        raise SystemExit(f"No m3-*.csv files found in: {exp_path}")
    
    # Optional: limit processing to the first N minutes from the experiment start
    time_limit_ms = None
    if args.max_minutes and float(args.max_minutes) > 0:
        start_times = []

        for nf in node_files:
            try:
                tmp = pd.read_csv(nf)
            except Exception:
                continue

            if args.time_col not in tmp.columns:
                continue

            s = pd.to_numeric(tmp[args.time_col], errors="coerce").dropna()
            if not s.empty:
                start_times.append(float(s.min()))

        if not start_times:
            raise SystemExit(
                f"--max-minutes was given, but no valid '{args.time_col}' column was found in the experiment files."
            )

        global_start_ms = min(start_times)
        time_limit_ms = global_start_ms + float(args.max_minutes) * 60.0 * 1000.0

        print(
            f"[time-limit] using first {float(args.max_minutes):.3f} minutes "
            f"from experiment start: start_ms={global_start_ms:.3f}, stop_ms={time_limit_ms:.3f}"
        )

    summary_rows = []
    if use_dual_bundles:
        do_clip = bool(args.clip_outputs)
        predict_feature_mode_label = "dual-model"
        predict_features_label = {
            "periodic": periodic_features,
            "burst": burst_features,
        }
    else:
        do_clip = bool(args.clip_outputs) or clip_default
        predict_feature_mode_label = feature_mode
        predict_features_label = feature_cols

    print(f"[predict] feature_mode={predict_feature_mode_label}")
    print(f"[predict] features={predict_features_label}")

    for nf in node_files:
        node_name = nf.stem
        df = pd.read_csv(nf).replace([np.inf, -np.inf], np.nan)

        if args.time_col not in df.columns:
            df[args.time_col] = np.arange(len(df), dtype=int)

        df[args.time_col] = pd.to_numeric(df[args.time_col], errors="coerce")
        df = df.sort_values(args.time_col).reset_index(drop=True)

        if time_limit_ms is not None:
            df = df[df[args.time_col] <= time_limit_ms].copy()
            df = df.reset_index(drop=True)
            
        if len(df) < 2:
            print(f"[skip] {node_name}: too few rows ({len(df)})")
            continue

        if "node" not in df.columns:
            df["node"] = node_name
        else:
            df["node"] = df["node"].astype(str)

        if args.time_col != "t_ms":
            df["t_ms"] = df[args.time_col]
        else:
            df["t_ms"] = df["t_ms"]

        try:
            prepared_df = prepare_state_frame(
                node_df=df,
                interval_s=float(args.interval),
                agg_windows_n=int(args.agg_windows),
            )

            if use_dual_bundles:
                periodic_models = periodic_bundle["models"]
                periodic_medians = dict(periodic_meta.get("medians", {}))
                periodic_clip_default = bool(periodic_meta.get("clip_outputs", False))

                burst_models = burst_bundle["models"]
                burst_medians = dict(burst_meta.get("medians", {}))
                burst_clip_default = bool(burst_meta.get("clip_outputs", False))

                periodic_feat_df = build_feature_frame_delta(
                    node_df=df,
                    feature_cols=periodic_features,
                    medians=periodic_medians,
                    interval_s=float(args.interval),
                    strict_features=bool(args.strict_features),
                    agg_windows_n=int(args.agg_windows),
                    feature_mode=periodic_feature_mode,
                    cp_us=args.cp_us if periodic_feature_mode == "config-based" else None,
                    max_us=args.max_us if periodic_feature_mode == "config-based" else None,
                    sf_us=args.sf_us if periodic_feature_mode == "config-based" else None,
                    prepared_df=prepared_df,
                )

                burst_feat_df = build_feature_frame_delta(
                    node_df=df,
                    feature_cols=burst_features,
                    medians=burst_medians,
                    interval_s=float(args.interval),
                    strict_features=bool(args.strict_features),
                    agg_windows_n=int(args.agg_windows),
                    feature_mode=burst_feature_mode,
                    cp_us=args.cp_us if burst_feature_mode == "config-based" else None,
                    max_us=args.max_us if burst_feature_mode == "config-based" else None,
                    sf_us=args.sf_us if burst_feature_mode == "config-based" else None,
                    prepared_df=prepared_df,
                )

                feat_df = periodic_feat_df.copy()
                gate_series_this_node = pd.to_numeric(
                    prepared_df.get(str(args.gate_burstiness_col), np.nan),
                    errors="coerce",
                )
                gate_last = float(gate_series_this_node.dropna().iloc[-1]) if gate_series_this_node.notna().any() else float("nan")
                gate_last_regime = "burst" if np.isfinite(gate_last) and gate_last > float(args.gate_threshold) else "periodic"
                print(
                    f"[gate] node={node_name} mode=per-window "
                    f"last_{args.gate_burstiness_col}={gate_last:.6f} "
                    f"threshold={float(args.gate_threshold):.6f} "
                    f"last_regime={gate_last_regime}"
                )

                models_this_node = None
                feature_cols_this_node = None
                do_clip_this_node = None
                regime_this_node = "dual-dynamic"
                feature_mode_this_node = "dual-dynamic"
                gate_value_this_node = gate_last

            else:
                feat_df = build_feature_frame_delta(
                    node_df=df,
                    feature_cols=feature_cols,
                    medians=medians,
                    interval_s=float(args.interval),
                    strict_features=bool(args.strict_features),
                    agg_windows_n=int(args.agg_windows),
                    feature_mode=feature_mode,
                    cp_us=args.cp_us,
                    max_us=args.max_us,
                    sf_us=args.sf_us,
                    prepared_df=prepared_df,
                )

                models_this_node = models
                feature_cols_this_node = feature_cols
                do_clip_this_node = do_clip
                regime_this_node = "single"
                feature_mode_this_node = feature_mode
                gate_value_this_node = float("nan")

        except Exception as e:
            print(f"[skip] {node_name}: feature build failed: {e}")
            continue

        true_pdr_next = pd.to_numeric(feat_df["pdr_now"], errors="coerce").shift(-1).values
        true_duty_next = pd.to_numeric(feat_df["duty_now"], errors="coerce").shift(-1).values
        denom_pdr_next = pd.to_numeric(feat_df.get("denom_pdr", np.nan), errors="coerce").shift(-1).values

        if use_dual_bundles:
            pred_pdr_next, pred_duty_next, regime_series_this_node, gate_series_out = run_rollout_gated_two_models(
                periodic_models=periodic_models,
                periodic_feat_df=periodic_feat_df,
                periodic_feature_cols=periodic_features,
                periodic_clip_outputs=bool(args.clip_outputs) or periodic_clip_default,
                burst_models=burst_models,
                burst_feat_df=burst_feat_df,
                burst_feature_cols=burst_features,
                burst_clip_outputs=bool(args.clip_outputs) or burst_clip_default,
                gate_series=gate_series_this_node,
                gate_threshold=float(args.gate_threshold),
                mode=str(args.rollout),
                calib_every=int(args.calib_every),
                ewma_span=args.ewma_span,
            )
            regime_col_out = regime_series_this_node
            gate_col_out = gate_series_out
        else:
            pred_pdr_next, pred_duty_next = run_rollout(
                models=models_this_node,
                feat_df=feat_df,
                feature_cols=feature_cols_this_node,
                clip_outputs=do_clip_this_node,
                mode=str(args.rollout),
                calib_every=int(args.calib_every),
                ewma_span=args.ewma_span,
            )
            regime_col_out = np.full(len(feat_df), regime_this_node, dtype=object)
            gate_col_out = np.full(len(feat_df), gate_value_this_node, dtype=float)

        out = pd.DataFrame({
            "node": node_name,
            "t_ms": feat_df["t_ms"].values,
            "pdr_now": pd.to_numeric(feat_df["pdr_now"], errors="coerce").values,
            "duty_now": pd.to_numeric(feat_df["duty_now"], errors="coerce").values,
            "pred_pdr_next": pred_pdr_next,
            "pred_duty_next": pred_duty_next,
            "true_pdr_next": true_pdr_next,
            "true_duty_next": true_duty_next,
            "denom_pdr_next": denom_pdr_next,
            "agg_windows": int(args.agg_windows),
            "interval_s": float(args.interval),
            "interval_eff_s": float(args.interval) * float(args.agg_windows),
            "rollout": str(args.rollout),
            "calib_every": int(args.calib_every),
            "feature_mode": feature_mode_this_node,
            "regime": regime_col_out,
            "gate_burstiness_value": gate_col_out,
        })

        row_sum = {
            "node": node_name,
            "rows_used": int(len(out)),
            "rollout": str(args.rollout),
            "feature_mode": feature_mode_this_node,
            "regime": regime_this_node,
            "gate_burstiness_value": float(pd.to_numeric(out["gate_burstiness_value"], errors="coerce").mean(skipna=True)),
        }
        if use_dual_bundles:
            row_sum["periodic_windows"] = int((out["regime"].astype(str) == "periodic").sum())
            row_sum["burst_windows"] = int((out["regime"].astype(str) == "burst").sum())
        m_p = np.isfinite(out["true_pdr_next"].values)
        if m_p.any():
            row_sum["pdr_next_MAE"] = mae(out.loc[m_p, "true_pdr_next"], out.loc[m_p, "pred_pdr_next"])
            row_sum["pdr_next_RMSE"] = rmse(out.loc[m_p, "true_pdr_next"], out.loc[m_p, "pred_pdr_next"])
        else:
            row_sum["pdr_next_MAE"] = np.nan
            row_sum["pdr_next_RMSE"] = np.nan

        m_d = np.isfinite(out["true_duty_next"].values)
        if m_d.any():
            row_sum["duty_next_MAE"] = mae(out.loc[m_d, "true_duty_next"], out.loc[m_d, "pred_duty_next"])
            row_sum["duty_next_RMSE"] = rmse(out.loc[m_d, "true_duty_next"], out.loc[m_d, "pred_duty_next"])
        else:
            row_sum["duty_next_MAE"] = np.nan
            row_sum["duty_next_RMSE"] = np.nan

        regime_s = out["regime"].astype(str)

        p_true = pd.to_numeric(out["true_pdr_next"], errors="coerce").to_numpy(dtype=float)
        p_pred = pd.to_numeric(out["pred_pdr_next"], errors="coerce").to_numpy(dtype=float)
        d_true = pd.to_numeric(out["true_duty_next"], errors="coerce").to_numpy(dtype=float)
        d_pred = pd.to_numeric(out["pred_duty_next"], errors="coerce").to_numpy(dtype=float)

        periodic_mask = regime_s.eq("periodic").to_numpy()
        burst_mask = regime_s.eq("burst").to_numpy()

        p_mae, p_rmse, p_n = masked_metrics(p_true, p_pred, periodic_mask)
        d_mae, d_rmse, d_n = masked_metrics(d_true, d_pred, periodic_mask)
        row_sum["periodic_eval_rows_pdr"] = p_n
        row_sum["periodic_eval_rows_duty"] = d_n
        row_sum["pdr_next_MAE_periodic"] = p_mae
        row_sum["pdr_next_RMSE_periodic"] = p_rmse
        row_sum["duty_next_MAE_periodic"] = d_mae
        row_sum["duty_next_RMSE_periodic"] = d_rmse

        p_mae, p_rmse, p_n = masked_metrics(p_true, p_pred, burst_mask)
        d_mae, d_rmse, d_n = masked_metrics(d_true, d_pred, burst_mask)
        row_sum["burst_eval_rows_pdr"] = p_n
        row_sum["burst_eval_rows_duty"] = d_n
        row_sum["pdr_next_MAE_burst"] = p_mae
        row_sum["pdr_next_RMSE_burst"] = p_rmse
        row_sum["duty_next_MAE_burst"] = d_mae
        row_sum["duty_next_RMSE_burst"] = d_rmse

        summary_rows.append(row_sum)
        out_file = out_base / f"{node_name}_pred.csv"
        out.to_csv(out_file, index=False)
        print(f"[ok] {node_name}: wrote {out_file} (agg={args.agg_windows}, rollout={args.rollout}, mode={feature_mode_this_node})")

    summary = pd.DataFrame(summary_rows).sort_values("node").reset_index(drop=True) if summary_rows else pd.DataFrame()
    if not summary.empty:
        avg_row = {"node": "ALL_AVG"}
        if "feature_mode" in summary.columns:
            uniq_modes = summary["feature_mode"].dropna().astype(str).unique()
            avg_row["feature_mode"] = uniq_modes[0] if len(uniq_modes) == 1 else "mixed"
        if "rollout" in summary.columns:
            uniq = summary["rollout"].dropna().astype(str).unique()
            avg_row["rollout"] = uniq[0] if len(uniq) == 1 else "mixed"
        sum_cols = {
            "rows_used",
            "periodic_windows",
            "burst_windows",
            "periodic_eval_rows_pdr",
            "periodic_eval_rows_duty",
            "burst_eval_rows_pdr",
            "burst_eval_rows_duty",
        }

        num_cols = summary.select_dtypes(include=[np.number]).columns
        for c in num_cols:
            if c in sum_cols:
                avg_row[c] = int(pd.to_numeric(summary[c], errors="coerce").fillna(0).sum())
            else:
                avg_row[c] = float(pd.to_numeric(summary[c], errors="coerce").mean(skipna=True))
        summary = pd.concat([summary, pd.DataFrame([avg_row])], ignore_index=True)

    summary_file = out_base / "summary.csv"
    summary.to_csv(summary_file, index=False)
    print(f"\nWrote summary: {summary_file}")
    if not summary.empty:
        print(summary.to_string(index=False))

    png_dir = out_base / "plots"
    pred_files = sorted(out_base.glob("m3-*_pred.csv"))
    for pred_file in pred_files:
        plot_node_next_vs_true(pred_file, png_dir, time_col="t_ms", x_as_window=bool(args.x_as_window))
        plot_accumulated_pdr(pred_file, png_dir, time_col="t_ms", last_n=int(args.pdr_last_n), x_as_window=bool(args.x_as_window))

    if bool(args.all_nodes_figs):
        plot_all_nodes_subplots_next_vs_true(
            pred_csv_files=pred_files,
            out_png_path=png_dir / "ALL_NODES_SUBPLOTS_pdr_next.png",
            y_pred_col="pred_pdr_next",
            y_true_col="true_pdr_next",
            ylabel="PDR_next",
            title="All nodes - PDR_next (pred solid, true dashed)",
            time_col="t_ms",
            x_as_window=bool(args.x_as_window),
            subplot_cols=int(args.subplot_cols),
        )
        plot_all_nodes_subplots_next_vs_true(
            pred_csv_files=pred_files,
            out_png_path=png_dir / "ALL_NODES_SUBPLOTS_duty_next.png",
            y_pred_col="pred_duty_next",
            y_true_col="true_duty_next",
            ylabel="Duty_next",
            title="All nodes - Duty_next (pred solid, true dashed)",
            time_col="t_ms",
            x_as_window=bool(args.x_as_window),
            subplot_cols=int(args.subplot_cols),
        )
        if int(args.pdr_last_n) > 0:
            plot_all_nodes_subplots_pdr_lastN(
                pred_csv_files=pred_files,
                out_png_path=png_dir / f"ALL_NODES_SUBPLOTS_pdr_last{int(args.pdr_last_n)}.png",
                last_n=int(args.pdr_last_n),
                time_col="t_ms",
                x_as_window=bool(args.x_as_window),
                subplot_cols=int(args.subplot_cols),
            )
    print(f"\nSaved outputs in: {out_base}")


if __name__ == "__main__":
    main()
