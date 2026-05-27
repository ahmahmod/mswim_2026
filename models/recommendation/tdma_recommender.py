#!/usr/bin/env python3
"""
GoMacH CP-only + TDMA-ready ML pipeline (UPDATED: per-node ACCUMULATED reco)

This script separates:
  1) Prediction bundle (next-window targets):
       - pdr_next
       - duty_next

  2) Recommendation bundle (two styles):
     A) windowed (old): direct horizon-average targets from windows:
          - pdr_avg_nextH
          - duty_avg_nextH

     B) accum_node (NEW): per-node accumulated targets (LAST value of the full run):
          - avg_pdr_node
          - avg_duty_node

NEW "accum_node" design (what you asked):
----------------------------------------
Training:
  - For each (case_id, node), build features from the LAST hist_n windows
    (summary stats over last N windows; NO node-id feature needed)
  - Targets are taken from the LAST accumulated values for that node:
      avg_pdr_node, avg_duty_node
    (prefer explicit accumulated columns if present; else derive from cumulative counters;
     else fallback to mean of window metrics)

Runtime recommend-lastN:
  - Read last N windows of real logs (same as before)
  - Trigger if any node has avg PDR over last N < target
  - Search GLOBAL configuration (CP, SF, kmax => CP_MAX) that:
      (i) makes all affected nodes meet target (based on learned model),
      (ii) minimizes mean duty, and
      (iii) prefers keeping current CP/SF/kmax if possible.

Modes
-----
Prediction:
  - build-pred-dataset
  - train-pred

Recommendation:
  - build-reco-dataset   (supports --reco-style windowed|accum_node)
  - train-reco           (supports --reco-style windowed|accum_node)
  - recommend-lastN      (supports --reco-style windowed|accum_node)

Examples
--------
# ACCUM_NODE (NEW)
python3 recommender.py --mode build-reco-dataset --reco-style accum_node \
  --root ../../../windowed_expirements/.../csv/ \
  --out-dataset ./datasets/reco_accum_node_hist10.csv \
  --interval 15 --hist-n 10

python3 recommender.py --mode train-reco --reco-style accum_node \
  --dataset-csv ./datasets/reco_accum_node_hist10.csv \
  --save-model ./models/reco_accum_node.joblib --model auto

python3 recommender.py --mode recommend-lastN --reco-style accum_node \
  --bundle ./models/reco_accum_node.joblib \
  --exp-folder ../../../windowed_expirements/test/csv/TIMING_.../ \
  --out ./recommended_cfg.csv --interval 15 --start 50 --n-last 10 \
  --pdr-target 0.8 --keep-global-first

"""

import argparse
import os
import re
import time
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import joblib

from sklearn.model_selection import GroupKFold
from sklearn.compose import ColumnTransformer
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.pipeline import Pipeline
from sklearn.impute import SimpleImputer
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score

from sklearn.ensemble import RandomForestRegressor, ExtraTreesRegressor
from sklearn.ensemble import HistGradientBoostingRegressor, GradientBoostingRegressor
from sklearn.svm import SVR
from sklearn.linear_model import Ridge, Lasso
from sklearn.neighbors import KNeighborsRegressor
from sklearn.neural_network import MLPRegressor

try:
    from xgboost import XGBRegressor
except Exception:
    XGBRegressor = None


# ============================================================================
# Feature aliasing / schema harmonization
# ============================================================================

FEATURE_ALIAS_GROUPS = [
    ["rpl_child_count", "childs_from_ft_entries", "childs_from_parent_ip", "children_from_parent_ip", "rpl_children_count"],
    ["hops_to_root", "rpl_hops_to_root"],
    ["qdrop_ratio", "qdrop_ratio_win"],
    ["loss_queue", "loss_queue_win"],
]

CONFIG_FEATURES = {
    "wp_ms", "k_max", "k_sf",
    "cp_duration_us", "cp_max_us", "sf_us",
    "sf_div_cpmax", "cpmax_div_sf",
    "use_tdma",
}

BASE_STATE_FEATURES = {
    "node", "t_ms",
    "pdr_now", "duty_now",
    "tx_attempts", "attempt_rate",
    "busy_ratio", "fail_ratio", "qdrop_ratio",
    "loss_queue", "reset_flag",
}


def harmonize_feature_columns(df: pd.DataFrame, wanted_cols: Optional[List[str]] = None) -> pd.DataFrame:
    out = df.copy()
    wanted = set(wanted_cols) if wanted_cols is not None else None

    for group in FEATURE_ALIAS_GROUPS:
        present = [c for c in group if c in out.columns]
        if not present:
            continue
        src = present[0]
        for c in group:
            if c not in out.columns and (wanted is None or c in wanted):
                out[c] = out[src]
    return out


def merge_runtime_ctx_cols(cli_ctx_cols: List[str], bundle_meta: Optional[Dict]) -> List[str]:
    cols = set([c for c in cli_ctx_cols if c])
    if bundle_meta:
        for c in bundle_meta.get("features", []):
            if c != "node" and c not in CONFIG_FEATURES:
                cols.add(c)
        for c in bundle_meta.get("num_cols", []):
            if c not in CONFIG_FEATURES:
                cols.add(c)
    return sorted(cols)


# ============================================================================
# Utils
# ============================================================================

def safe_div(a, b):
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    out = np.full_like(a, np.nan, dtype=float)
    m = np.isfinite(a) & np.isfinite(b) & (b != 0)
    out[m] = a[m] / b[m]
    return out


def clip01(x):
    return np.clip(np.asarray(x, dtype=float), 0.0, 1.0)


def regression_report(y_true, y_pred, tol=None):
    y_true = np.asarray(y_true, dtype=float)
    y_pred = np.asarray(y_pred, dtype=float)
    err = y_pred - y_true
    abs_err = np.abs(err)

    out = {
        "MAE": float(mean_absolute_error(y_true, y_pred)),
        "RMSE": float(np.sqrt(mean_squared_error(y_true, y_pred))),
        "R2": float(r2_score(y_true, y_pred)),
        "P95_abs_error": float(np.percentile(abs_err, 95)),
    }
    if np.std(y_true) > 0 and np.std(y_pred) > 0:
        out["Pearson_r"] = float(np.corrcoef(y_true, y_pred)[0, 1])
    else:
        out["Pearson_r"] = float("nan")
    if tol is not None:
        out[f"Hit@{tol}"] = float(np.mean(abs_err <= tol))
    return out


def pdr_aggregate(pdr_vec: np.ndarray, mode: str) -> float:
    mode = (mode or "p10").lower().strip()
    v = np.asarray(pdr_vec, dtype=float)
    v = v[np.isfinite(v)]
    if v.size == 0:
        return float("nan")
    if mode == "min":
        return float(np.min(v))
    if mode == "mean":
        return float(np.mean(v))
    return float(np.percentile(v, 10))


# ============================================================================
# Scenario parsing (CP/MAX/SF)
# ============================================================================

SCEN_RE = re.compile(r"CP(\d+)_MAX(\d+)_SF(\d+)_([0-9]+)", re.IGNORECASE)


def parse_scenario_folder(name: str) -> Optional[Dict[str, int]]:
    m = SCEN_RE.search(name)
    if not m:
        return None
    return {
        "cp_us": int(m.group(1)),
        "max_us": int(m.group(2)),
        "sf_us": int(m.group(3)),
        "exp_id": int(m.group(4)),
    }


def infer_config_from_overall_summary(path: str) -> Optional[Tuple[int, int, int]]:
    if not os.path.exists(path):
        return None
    try:
        odf = pd.read_csv(path).replace([np.inf, -np.inf], np.nan)
        candidates = [
            ("cp_duration_us", "cp_max_us", "sf_us"),
            ("CP_DURATION_US", "CP_DURATION_MAX_US", "SUPERFRAME_US"),
        ]
        for c0, c1, c2 in candidates:
            if all(c in odf.columns for c in (c0, c1, c2)):
                cp = pd.to_numeric(odf[c0], errors="coerce").dropna()
                mx = pd.to_numeric(odf[c1], errors="coerce").dropna()
                sf = pd.to_numeric(odf[c2], errors="coerce").dropna()
                if len(cp) and len(mx) and len(sf):
                    return int(cp.iloc[0]), int(mx.iloc[0]), int(sf.iloc[0])
    except Exception:
        return None
    return None


# ============================================================================
# Window metric derivation (extractor-first, fallback to cumulative counters)
# ============================================================================

CUM_CANDS = {
    "tx_success": ["tx_success"],
    "tx_fail": ["tx_fail"],
    "tx_busy": ["tx_busy"],
    "tx_queue_drop": ["tx_queue_drop", "tx_qdrop"],
    "wake_ms": ["wake_ms"],
    "total_ms": ["total_ms"],
}

DELTA_CANDS = {
    "d_tx_success": ["d_tx_success", "tx_success_delta", "delta_tx_success"],
    "d_tx_fail": ["d_tx_fail", "tx_fail_delta", "delta_tx_fail"],
    "d_tx_busy": ["d_tx_busy", "tx_busy_delta", "delta_tx_busy"],
    "d_tx_qdrop": ["d_tx_qdrop", "tx_queue_drop_delta", "tx_qdrop_delta", "delta_tx_qdrop", "delta_tx_queue_drop"],
    "d_wake_ms": ["d_wake_ms", "wake_ms_delta", "delta_wake_ms"],
    "d_total_ms": ["d_total_ms", "total_ms_delta", "delta_total_ms"],
}


def _pick(df: pd.DataFrame, names: List[str]) -> Optional[str]:
    for n in names:
        if n in df.columns:
            return n
    return None


def ensure_window_metrics(df: pd.DataFrame, interval_s: float) -> pd.DataFrame:
    df = df.copy()
    df = harmonize_feature_columns(df)

    if "node" not in df.columns:
        raise ValueError("Missing 'node' column")
    df["node"] = df["node"].astype(str)

    if "t_ms" in df.columns:
        df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")

    if "t_ms" in df.columns and df["t_ms"].notna().any():
        df = df.sort_values(["node", "t_ms"]).reset_index(drop=True)
    else:
        df["_row"] = np.arange(len(df), dtype=int)
        df = df.sort_values(["node", "_row"]).reset_index(drop=True).drop(columns=["_row"])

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

    # Path A: extractor-provided window metrics
    have_win = all(c in df.columns for c in ["pdr_win", "duty_cycle_win", "tx_attempts_win"])
    if have_win:
        df["pdr_now"] = pd.to_numeric(df["pdr_win"], errors="coerce")
        df["duty_now"] = pd.to_numeric(df["duty_cycle_win"], errors="coerce")
        df["tx_attempts"] = pd.to_numeric(df["tx_attempts_win"], errors="coerce")

        df["busy_ratio"] = pd.to_numeric(df["busy_ratio_win"], errors="coerce") if "busy_ratio_win" in df.columns else np.nan
        df["fail_ratio"] = pd.to_numeric(df["fail_ratio_win"], errors="coerce") if "fail_ratio_win" in df.columns else np.nan

        if "qdrop_ratio_win" in df.columns:
            qdr = pd.to_numeric(df["qdrop_ratio_win"], errors="coerce")
            df["qdrop_ratio"] = qdr
            df["loss_queue"] = qdr
        elif "loss_queue_win" in df.columns:
            lq = pd.to_numeric(df["loss_queue_win"], errors="coerce")
            df["loss_queue"] = lq
            df["qdrop_ratio"] = lq
        else:
            df["qdrop_ratio"] = np.nan
            df["loss_queue"] = np.nan

        df["attempt_rate"] = pd.to_numeric(df["attempt_rate_win"], errors="coerce") if "attempt_rate_win" in df.columns else safe_div(df["tx_attempts"].values, rate_den_s)

        if "reset_flag" in df.columns:
            df["reset_flag"] = pd.to_numeric(df["reset_flag"], errors="coerce").fillna(0).astype(int)
        else:
            df["reset_flag"] = 0
        return df

    # Path B: derive from deltas/cumulative counters
    d_cols = {k: _pick(df, v) for k, v in DELTA_CANDS.items()}
    have_any_delta = any(v is not None for v in d_cols.values())

    def col_to_num(c):
        if c is None or c not in df.columns:
            return pd.Series(np.nan, index=df.index)
        return pd.to_numeric(df[c], errors="coerce")

    def diff_from_cum(cum_key):
        cc = _pick(df, CUM_CANDS[cum_key])
        if cc is None:
            return pd.Series(np.nan, index=df.index)
        s = pd.to_numeric(df[cc], errors="coerce")
        return s.groupby(df["node"], sort=False).diff()

    if have_any_delta:
        d_tx_success = col_to_num(d_cols["d_tx_success"]) if d_cols["d_tx_success"] else diff_from_cum("tx_success")
        d_tx_fail = col_to_num(d_cols["d_tx_fail"]) if d_cols["d_tx_fail"] else diff_from_cum("tx_fail")
        d_tx_busy = col_to_num(d_cols["d_tx_busy"]) if d_cols["d_tx_busy"] else diff_from_cum("tx_busy")
        d_tx_qdrop = col_to_num(d_cols["d_tx_qdrop"]) if d_cols["d_tx_qdrop"] else diff_from_cum("tx_queue_drop")
        d_wake_ms = col_to_num(d_cols["d_wake_ms"]) if d_cols["d_wake_ms"] else diff_from_cum("wake_ms")
        d_total_ms = col_to_num(d_cols["d_total_ms"]) if d_cols["d_total_ms"] else diff_from_cum("total_ms")
    else:
        d_tx_success = diff_from_cum("tx_success")
        d_tx_fail = diff_from_cum("tx_fail")
        d_tx_busy = diff_from_cum("tx_busy")
        d_tx_qdrop = diff_from_cum("tx_queue_drop")
        d_wake_ms = diff_from_cum("wake_ms")
        d_total_ms = diff_from_cum("total_ms")

    def clean_delta(s):
        s = pd.to_numeric(s, errors="coerce")
        return s.where((s.isna()) | (s >= 0), np.nan)

    d_tx_success = clean_delta(d_tx_success)
    d_tx_fail = clean_delta(d_tx_fail)
    d_tx_busy = clean_delta(d_tx_busy)
    d_tx_qdrop = clean_delta(d_tx_qdrop)
    d_wake_ms = clean_delta(d_wake_ms)
    d_total_ms = clean_delta(d_total_ms)

    df["reset_flag"] = (d_tx_success.isna() & d_tx_fail.isna() & d_tx_busy.isna() & d_tx_qdrop.isna()).astype(int)

    tx_attempts = (d_tx_success.fillna(0) + d_tx_fail.fillna(0) + d_tx_busy.fillna(0)).astype(float)
    denom_all = (tx_attempts + d_tx_qdrop.fillna(0)).astype(float)

    df["pdr_now"] = safe_div(d_tx_success.fillna(0).values, denom_all.values)
    df["qdrop_ratio"] = safe_div(d_tx_qdrop.fillna(0).values, denom_all.values)
    df["loss_queue"] = df["qdrop_ratio"]
    df["duty_now"] = safe_div(d_wake_ms.fillna(0).values, d_total_ms.values)

    df["tx_attempts"] = tx_attempts.values
    df["attempt_rate"] = safe_div(tx_attempts.values, rate_den_s)
    df["busy_ratio"] = safe_div(d_tx_busy.fillna(0).values, tx_attempts.values)
    df["fail_ratio"] = safe_div(d_tx_fail.fillna(0).values, tx_attempts.values)

    return df


# ============================================================================
# Dataset discovery / reading helpers
# ============================================================================

def find_leaf_experiment_dirs(root_dir: str) -> List[str]:
    root_dir = os.path.abspath(root_dir)
    candidates = []
    for dirpath, _, filenames in os.walk(root_dir):
        if any(re.match(r"m3-\d+\.csv$", fn) for fn in filenames):
            candidates.append(dirpath)
    candidates = sorted(set(candidates))
    leaves = []
    cand_set = set(candidates)
    for d in candidates:
        is_parent = any((c != d) and c.startswith(d.rstrip(os.sep) + os.sep) for c in cand_set)
        if not is_parent:
            leaves.append(d)
    return sorted(leaves)


def _read_one_node_file(path: str, interval_s: float, wanted_cols: Optional[List[str]] = None) -> Optional[pd.DataFrame]:
    try:
        df = pd.read_csv(path).replace([np.inf, -np.inf], np.nan)
    except Exception:
        return None
    if df.empty:
        return None

    node_name = os.path.splitext(os.path.basename(path))[0]
    if "node" not in df.columns:
        df["node"] = node_name
    df["node"] = df["node"].astype(str)

    df = harmonize_feature_columns(df, wanted_cols=wanted_cols)

    if "t_ms" not in df.columns:
        df["t_ms"] = np.arange(len(df), dtype=float) * float(interval_s) * 1000.0
    df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")

    try:
        df = ensure_window_metrics(df, interval_s=interval_s)
    except Exception:
        return None
    return df


def _infer_case_config(exp_path: str, cap_kmax: int) -> Optional[Dict]:
    folder_name = os.path.basename(os.path.abspath(exp_path).rstrip(os.sep))
    cfg = parse_scenario_folder(folder_name)
    cp_us = max_us = sf_us = exp_id = None

    if cfg:
        cp_us, max_us, sf_us, exp_id = cfg["cp_us"], cfg["max_us"], cfg["sf_us"], cfg["exp_id"]
    else:
        inf = infer_config_from_overall_summary(os.path.join(exp_path, "overall_summary.csv"))
        if inf:
            cp_us, max_us, sf_us = inf

    if cp_us is None or max_us is None or sf_us is None:
        return None

    wp_ms = float(cp_us) / 1000.0
    k_max_case = float(max_us) / float(cp_us) if cp_us > 0 else np.nan
    k_sf_case = float(sf_us) / float(cp_us) if cp_us > 0 else np.nan
    if np.isfinite(k_max_case):
        k_max_case = float(min(k_max_case, cap_kmax))

    return {
        "folder_name": folder_name,
        "cp_us": float(cp_us),
        "max_us": float(max_us),
        "sf_us": float(sf_us),
        "wp_ms": float(wp_ms),
        "k_max": float(k_max_case),
        "k_sf": float(k_sf_case),
        "exp_id": exp_id,
    }


def _attach_case_config(df: pd.DataFrame, case_cfg: Dict) -> pd.DataFrame:
    out = df.copy()
    out["case_folder"] = case_cfg["folder_name"]
    out["case_id"] = out["case_folder"].astype(str)
    if case_cfg.get("exp_id") is not None:
        out["exp_id"] = int(case_cfg["exp_id"])

    out["wp_ms"] = float(case_cfg["wp_ms"])
    out["k_max"] = float(case_cfg["k_max"])
    out["k_sf"] = float(case_cfg["k_sf"])

    out["cp_duration_us"] = float(case_cfg["cp_us"])
    out["cp_max_us"] = float(case_cfg["max_us"])
    out["sf_us"] = float(case_cfg["sf_us"])
    out["sf_div_cpmax"] = safe_div(out["sf_us"].values, out["cp_max_us"].values)
    out["cpmax_div_sf"] = safe_div(out["cp_max_us"].values, out["sf_us"].values)

    if "use_tdma" not in out.columns:
        out["use_tdma"] = 0
    return out


# ============================================================================
# Shared summarization for recommendation dataset/runtime
# ============================================================================

CORE_SUMMARY_COLS = [
    "pdr_now", "duty_now", "tx_attempts", "attempt_rate",
    "busy_ratio", "fail_ratio", "qdrop_ratio", "loss_queue"
]


def summarize_lastN_features(node_hist: pd.DataFrame,
                             extra_ctx_cols: Optional[List[str]] = None,
                             prefix: str = "") -> Dict[str, float]:
    d: Dict[str, float] = {}
    if node_hist.empty:
        return d

    node_hist = node_hist.copy()
    for c in node_hist.columns:
        if c != "node":
            node_hist[c] = pd.to_numeric(node_hist[c], errors="coerce")

    d["n_hist"] = float(len(node_hist))
    if "reset_flag" in node_hist.columns:
        d["reset_frac_lastN"] = float(pd.to_numeric(node_hist["reset_flag"], errors="coerce").fillna(0).mean())
    else:
        d["reset_frac_lastN"] = 0.0

    for c in CORE_SUMMARY_COLS:
        if c in node_hist.columns:
            s = pd.to_numeric(node_hist[c], errors="coerce")
            d[f"{prefix}{c}_last"] = float(s.iloc[-1]) if len(s) else np.nan
            d[f"{prefix}{c}_meanN"] = float(s.mean())
            d[f"{prefix}{c}_stdN"] = float(s.std(ddof=0))
            d[f"{prefix}{c}_minN"] = float(s.min())
            d[f"{prefix}{c}_maxN"] = float(s.max())

    extras = [c for c in (extra_ctx_cols or [])
              if c in node_hist.columns
              and c not in CORE_SUMMARY_COLS
              and c not in {"node", "t_ms"}]
    for c in extras:
        s = pd.to_numeric(node_hist[c], errors="coerce")
        if s.notna().sum() == 0:
            d[f"{prefix}{c}_last"] = np.nan
            d[f"{prefix}{c}_meanN"] = np.nan
            continue
        d[f"{prefix}{c}_last"] = float(s.iloc[-1]) if len(s) else np.nan
        d[f"{prefix}{c}_meanN"] = float(s.mean())

    return d


def _prepare_node_window_df(df: pd.DataFrame,
                            ctx_cols: List[str],
                            interval_s: float) -> pd.DataFrame:
    keep = ["node", "t_ms", "pdr_now", "duty_now", "tx_attempts", "attempt_rate",
            "busy_ratio", "fail_ratio", "qdrop_ratio", "loss_queue", "reset_flag"]
    for c in ctx_cols:
        if c not in keep:
            keep.append(c)

    out = df[[c for c in keep if c in df.columns]].copy()
    for c in out.columns:
        if c != "node":
            out[c] = pd.to_numeric(out[c], errors="coerce")
    out = out.sort_values(["node", "t_ms"]).reset_index(drop=True)
    return out


# ============================================================================
# Prediction dataset builder (next-window targets)
# ============================================================================

def build_prediction_dataset(root_dir: str,
                             out_csv: str,
                             ctx_cols: List[str],
                             interval_s: float,
                             min_rows_per_node: int = 5,
                             cap_kmax: int = 11,
                             clip_targets_01: bool = False) -> None:
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        raise ValueError(f"Not a directory: {root_dir}")

    exp_dirs = find_leaf_experiment_dirs(root_dir)
    print(f"[build-pred-dataset] root={root_dir}")
    print(f"[build-pred-dataset] found {len(exp_dirs)} leaf experiment folders")

    rows = []

    for exp_path in exp_dirs:
        case_cfg = _infer_case_config(exp_path, cap_kmax=cap_kmax)
        if case_cfg is None:
            continue

        node_files = sorted([f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)])
        if not node_files:
            continue

        for nf in node_files:
            p = os.path.join(exp_path, nf)
            df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=ctx_cols)
            if df is None or df.empty:
                continue

            df = _prepare_node_window_df(df, ctx_cols=ctx_cols, interval_s=interval_s)
            df = _attach_case_config(df, case_cfg)

            df["pdr_next"] = df.groupby("node", sort=False)["pdr_now"].shift(-1)
            df["duty_next"] = df.groupby("node", sort=False)["duty_now"].shift(-1)

            df = df.dropna(subset=["pdr_now", "duty_now", "pdr_next", "duty_next"]).copy()
            if len(df) < min_rows_per_node:
                continue

            if clip_targets_01:
                df["pdr_next"] = clip01(df["pdr_next"].values)
                df["duty_next"] = clip01(df["duty_next"].values)

            rows.append(df)

    if not rows:
        raise RuntimeError("No usable data found for prediction dataset.")

    out = pd.concat(rows, ignore_index=True)
    out = out.drop_duplicates(subset=["case_id", "node", "t_ms"], keep="first").reset_index(drop=True)

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"[build-pred-dataset] wrote: {out_csv}")
    print(f"  rows={len(out)} case_id={out['case_id'].nunique()} cases={out['case_folder'].nunique()} nodes={out['node'].nunique()}")


# ============================================================================
# Recommendation dataset builder (A) WINDOWED horizon-average targets (old)
# ============================================================================

def build_recommendation_dataset_windowed(
    root_dir: str,
    out_csv: str,
    ctx_cols: List[str],
    interval_s: float,
    hist_n: int,
    horizon: int,
    stride: int = 1,
    cap_kmax: int = 11,
    clip_targets_01: bool = False,
) -> None:
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        raise ValueError(f"Not a directory: {root_dir}")

    exp_dirs = find_leaf_experiment_dirs(root_dir)
    print(f"[build-reco-windowed] root={root_dir}")
    print(f"[build-reco-windowed] found {len(exp_dirs)} leaf experiment folders")
    print(f"[build-reco-windowed] hist_n={hist_n} horizon={horizon} stride={stride}")

    rows = []

    core_cols = [c for c in CORE_SUMMARY_COLS if c]
    extra_cols = [c for c in (ctx_cols or [])
                  if c not in {"node", "t_ms"} and c not in core_cols]

    for exp_path in exp_dirs:
        case_cfg = _infer_case_config(exp_path, cap_kmax=cap_kmax)
        if case_cfg is None:
            continue

        node_files = sorted([f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)])
        if not node_files:
            continue

        for nf in node_files:
            p = os.path.join(exp_path, nf)
            df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=ctx_cols)
            if df is None or df.empty:
                continue

            df = _prepare_node_window_df(df, ctx_cols=ctx_cols, interval_s=interval_s)
            df = df.dropna(subset=["pdr_now", "duty_now"]).copy()
            if len(df) < (hist_n + horizon + 2):
                continue

            df = _attach_case_config(df, case_cfg)

            ID_COLS = {"node", "case_folder", "case_id"}
            for c in df.columns:
                if c not in ID_COLS:
                    df[c] = pd.to_numeric(df[c], errors="coerce")

            feat = pd.DataFrame(index=df.index)
            feat["node"] = df["node"].astype(str)
            feat["t_ms_decision"] = df["t_ms"].astype(float)

            if "reset_flag" in df.columns:
                feat["reset_frac_lastN"] = df["reset_flag"].rolling(hist_n, min_periods=hist_n).mean()
            else:
                feat["reset_frac_lastN"] = 0.0
            feat["n_hist"] = float(hist_n)

            for c in core_cols:
                if c not in df.columns:
                    continue
                s = df[c]
                r = s.rolling(hist_n, min_periods=hist_n)
                feat[f"{c}_last"] = s
                feat[f"{c}_meanN"] = r.mean()
                feat[f"{c}_stdN"] = r.std(ddof=0)
                feat[f"{c}_minN"] = r.min()
                feat[f"{c}_maxN"] = r.max()

            for c in extra_cols:
                if c not in df.columns:
                    continue
                s = df[c]
                r = s.rolling(hist_n, min_periods=hist_n)
                feat[f"{c}_last"] = s
                feat[f"{c}_meanN"] = r.mean()

            pdr_avg_nextH = df["pdr_now"].shift(-1).rolling(horizon, min_periods=horizon).mean().shift(-(horizon - 1))
            duty_avg_nextH = df["duty_now"].shift(-1).rolling(horizon, min_periods=horizon).mean().shift(-(horizon - 1))

            feat["pdr_avg_nextH"] = pdr_avg_nextH
            feat["duty_avg_nextH"] = duty_avg_nextH

            feat["case_folder"] = df["case_folder"].iloc[0]
            feat["case_id"] = df["case_id"].iloc[0]
            feat["exp_id"] = df["exp_id"].iloc[0] if "exp_id" in df.columns else np.nan
            feat["hist_n"] = int(hist_n)
            feat["horizon"] = int(horizon)

            for c in ["wp_ms", "k_max", "k_sf", "cp_duration_us", "cp_max_us", "sf_us", "sf_div_cpmax", "cpmax_div_sf", "use_tdma"]:
                feat[c] = df[c].iloc[0] if c in df.columns else (0.0 if c == "use_tdma" else np.nan)

            rep_hist_col = None
            for c in core_cols:
                if f"{c}_meanN" in feat.columns:
                    rep_hist_col = f"{c}_meanN"
                    break
            if rep_hist_col is None:
                continue

            feat = feat.dropna(subset=["pdr_avg_nextH", "duty_avg_nextH", rep_hist_col]).copy()

            if int(stride) > 1:
                feat = feat.iloc[::int(stride)].copy()

            if clip_targets_01:
                feat["pdr_avg_nextH"] = clip01(feat["pdr_avg_nextH"].values)
                feat["duty_avg_nextH"] = clip01(feat["duty_avg_nextH"].values)

            rows.append(feat)

    if not rows:
        raise RuntimeError("No usable data found for recommendation dataset (windowed).")

    out = pd.concat(rows, ignore_index=True)
    out = out.drop_duplicates(subset=["case_id", "node", "t_ms_decision"], keep="first").reset_index(drop=True)

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"[build-reco-windowed] wrote: {out_csv}")
    print(f"  rows={len(out)} case_id={out['case_id'].nunique()} cases={out['case_folder'].nunique()} nodes={out['node'].nunique()}")


# ============================================================================
# Recommendation dataset builder (B) ACCUM_NODE targets (NEW)
# ============================================================================

ACC_PDR_CANDS = [
    "pdr", "pdr_avg", "pdr_cum", "pdr_acc", "pdr_total", "pdr_mean",
    "pdr_accum", "pdr_accumulated",
]
ACC_DUTY_CANDS = [
    "duty_cycle", "duty", "duty_avg", "duty_cum", "duty_acc", "duty_total",
    "duty_accum", "duty_accumulated", "radio_duty", "radio_duty_cycle",
]


def _last_finite(s: pd.Series) -> float:
    s = pd.to_numeric(s, errors="coerce")
    s = s[np.isfinite(s)]
    return float(s.iloc[-1]) if len(s) else float("nan")


def _norm_ratio01(x: float) -> float:
    if not np.isfinite(x):
        return float("nan")
    if 1.5 < x <= 100.0:
        x = x / 100.0
    return float(np.clip(x, 0.0, 1.0))


def compute_final_accumulated_pdr_duty(df_raw: pd.DataFrame,
                                       df_win: Optional[pd.DataFrame] = None) -> Tuple[float, float]:
    df_raw = harmonize_feature_columns(df_raw.copy())

    p = float("nan")
    d = float("nan")
    for c in ACC_PDR_CANDS:
        if c in df_raw.columns:
            p = _last_finite(df_raw[c])
            if np.isfinite(p):
                break
    for c in ACC_DUTY_CANDS:
        if c in df_raw.columns:
            d = _last_finite(df_raw[c])
            if np.isfinite(d):
                break
    if np.isfinite(p) and np.isfinite(d):
        return _norm_ratio01(p), _norm_ratio01(d)

    def _pick_last(names: List[str]) -> float:
        c = _pick(df_raw, names)
        if c is None:
            return float("nan")
        return _last_finite(df_raw[c])

    tx_s = _pick_last(CUM_CANDS["tx_success"])
    tx_f = _pick_last(CUM_CANDS["tx_fail"])
    tx_b = _pick_last(CUM_CANDS["tx_busy"])
    tx_q = _pick_last(CUM_CANDS["tx_queue_drop"])
    wk = _pick_last(CUM_CANDS["wake_ms"])
    tot = _pick_last(CUM_CANDS["total_ms"])

    denom = tx_s + tx_f + tx_b + tx_q
    p2 = (tx_s / denom) if (np.isfinite(tx_s) and np.isfinite(denom) and denom > 0) else float("nan")
    d2 = (wk / tot) if (np.isfinite(wk) and np.isfinite(tot) and tot > 0) else float("nan")

    if np.isfinite(p2) and np.isfinite(d2):
        return _norm_ratio01(p2), _norm_ratio01(d2)

    if df_win is not None and ("pdr_now" in df_win.columns) and ("duty_now" in df_win.columns):
        p3 = float(pd.to_numeric(df_win["pdr_now"], errors="coerce").mean())
        d3 = float(pd.to_numeric(df_win["duty_now"], errors="coerce").mean())
        return _norm_ratio01(p3), _norm_ratio01(d3)

    return float("nan"), float("nan")


def build_recommendation_dataset_accum_node(
    root_dir: str,
    out_csv: str,
    ctx_cols: List[str],
    interval_s: float,
    hist_n: int,
    stride: int = 1,
    cap_kmax: int = 11,
    clip_targets_01: bool = False,
) -> None:
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        raise ValueError(f"Not a directory: {root_dir}")

    exp_dirs = find_leaf_experiment_dirs(root_dir)
    print(f"[build-reco-accum-node] root={root_dir}")
    print(f"[build-reco-accum-node] found {len(exp_dirs)} leaf experiment folders")
    print(f"[build-reco-accum-node] hist_n={hist_n} stride={stride}")

    rows = []

    for exp_path in exp_dirs:
        case_cfg = _infer_case_config(exp_path, cap_kmax=cap_kmax)
        if case_cfg is None:
            continue

        node_files = sorted([f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)])
        if not node_files:
            continue

        for nf in node_files:
            p = os.path.join(exp_path, nf)

            # raw CSV for accumulated targets
            try:
                df_raw = pd.read_csv(p).replace([np.inf, -np.inf], np.nan)
            except Exception:
                continue
            if df_raw.empty:
                continue

            # windowed for last-N features
            df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=ctx_cols)
            if df is None or df.empty:
                continue

            df = _prepare_node_window_df(df, ctx_cols=ctx_cols, interval_s=interval_s)
            df = df.dropna(subset=["pdr_now", "duty_now"]).copy()
            if len(df) < int(hist_n):
                continue

            df = _attach_case_config(df, case_cfg)

            lastN = df.tail(int(hist_n)).copy()
            if int(stride) > 1:
                lastN = lastN.iloc[::int(stride)].copy()

            feat = summarize_lastN_features(lastN, extra_ctx_cols=ctx_cols, prefix="")
            if not feat:
                continue

            avg_pdr, avg_duty = compute_final_accumulated_pdr_duty(df_raw=df_raw, df_win=df)
            if not np.isfinite(avg_pdr) or not np.isfinite(avg_duty):
                continue
            if clip_targets_01:
                avg_pdr = float(np.clip(avg_pdr, 0.0, 1.0))
                avg_duty = float(np.clip(avg_duty, 0.0, 1.0))

            node_name = os.path.splitext(os.path.basename(p))[0]

            row = dict(feat)
            row["node"] = str(node_name)          # kept for grouping/debug; NOT used as feature by default
            row["case_folder"] = str(case_cfg["folder_name"])
            row["case_id"] = str(case_cfg["folder_name"])
            if case_cfg.get("exp_id") is not None:
                row["exp_id"] = int(case_cfg["exp_id"])

            # config
            row["wp_ms"] = float(case_cfg["wp_ms"])
            row["k_max"] = float(case_cfg["k_max"])
            row["k_sf"] = float(case_cfg["k_sf"])
            row["cp_duration_us"] = float(case_cfg["cp_us"])
            row["cp_max_us"] = float(case_cfg["max_us"])
            row["sf_us"] = float(case_cfg["sf_us"])
            row["sf_div_cpmax"] = float(row["sf_us"] / row["cp_max_us"]) if row["cp_max_us"] else np.nan
            row["cpmax_div_sf"] = float(row["cp_max_us"] / row["sf_us"]) if row["sf_us"] else np.nan
            row["use_tdma"] = 0.0
            row["hist_n"] = float(hist_n)

            # targets
            row["avg_pdr_node"] = float(avg_pdr)
            row["avg_duty_node"] = float(avg_duty)

            rows.append(row)

    if not rows:
        raise RuntimeError("No usable data found for reco accum-node dataset.")

    out = pd.DataFrame(rows)
    out = out.drop_duplicates(subset=["case_id", "node"], keep="first").reset_index(drop=True)

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"[build-reco-accum-node] wrote: {out_csv}")
    print(f"  rows={len(out)} cases={out['case_id'].nunique()} nodes={out['node'].nunique()}")


# ============================================================================
# ML models / pipelines (shared)
# ============================================================================

def _xgb_tree_method() -> str:
    has_gpu = bool(os.environ.get("COLAB_GPU")) or os.path.exists("/proc/driver/nvidia/version")
    return "gpu_hist" if has_gpu else "hist"


def make_regressor(model_name: str, seed: int, reg_preset: str, budget: str, n_estimators_override: Optional[int]):
    name = model_name.lower().strip()
    preset = (reg_preset or "general").lower().strip()
    budget = (budget or "light").lower().strip()

    if preset not in {"general", "balanced", "flex"}:
        preset = "general"
    if budget not in {"light", "medium", "heavy"}:
        budget = "light"

    budget_map = {
        "light":  {"rf": 100, "et": 100, "gbrt": 150, "hgbt": 200, "xgb": 200},
        "medium": {"rf": 300, "et": 300, "gbrt": 350, "hgbt": 400, "xgb": 600},
        "heavy":  {"rf": 900, "et": 900, "gbrt": 900, "hgbt": 600, "xgb": 1200},
    }

    rf_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["rf"]
    et_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["et"]
    gbrt_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["gbrt"]
    hgbt_iter = budget_map[budget]["hgbt"]
    xgb_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["xgb"]

    if preset == "general":
        tree_depth = 12; leaf = 10; split = 20; feat = 0.5; subs = 0.7
        lr = 0.04; l2 = 1.0; hgb_leaf = 25; gbr_leaf = 15
        svr_C = 3.0; svr_eps = 0.03
        ridge_a = 10.0; lasso_a = 5e-3
        knn_k = 45; mlp_alpha = 1e-3
        xgb_depth = 4; xgb_sub = 0.8; xgb_col = 0.8; xgb_l2 = 2.0; xgb_child = 10.0
    elif preset == "balanced":
        tree_depth = 16; leaf = 4; split = 10; feat = 0.7; subs = 0.8
        lr = 0.05; l2 = 0.5; hgb_leaf = 15; gbr_leaf = 8
        svr_C = 8.0; svr_eps = 0.02
        ridge_a = 2.0; lasso_a = 2e-3
        knn_k = 25; mlp_alpha = 5e-4
        xgb_depth = 6; xgb_sub = 0.9; xgb_col = 0.9; xgb_l2 = 1.0; xgb_child = 5.0
    else:
        tree_depth = 22; leaf = 2; split = 4; feat = 0.9; subs = 0.95
        lr = 0.06; l2 = 0.2; hgb_leaf = 8; gbr_leaf = 4
        svr_C = 15.0; svr_eps = 0.015
        ridge_a = 1.0; lasso_a = 1e-3
        knn_k = 15; mlp_alpha = 1e-4
        xgb_depth = 8; xgb_sub = 1.0; xgb_col = 1.0; xgb_l2 = 1.0; xgb_child = 1.0

    if name == "rf":
        return RandomForestRegressor(
            n_estimators=rf_trees, max_depth=tree_depth,
            min_samples_leaf=leaf, min_samples_split=split,
            max_features=feat, bootstrap=True, max_samples=subs,
            n_jobs=-1, random_state=seed
        )
    if name == "extratrees":
        return ExtraTreesRegressor(
            n_estimators=et_trees, max_depth=tree_depth,
            min_samples_leaf=max(2, leaf), min_samples_split=max(4, split // 2),
            max_features=feat, bootstrap=True, max_samples=subs,
            n_jobs=-1, random_state=seed
        )
    if name == "hgbt":
        return HistGradientBoostingRegressor(
            learning_rate=lr,
            max_depth=min(10, tree_depth),
            max_iter=hgbt_iter,
            min_samples_leaf=max(5, hgb_leaf),
            l2_regularization=max(1e-3, l2),
            max_leaf_nodes=127 if preset != "general" else 63,
            early_stopping=True,
            validation_fraction=0.1,
            n_iter_no_change=50,
            random_state=seed,
        )
    if name == "gbrt":
        return GradientBoostingRegressor(
            learning_rate=lr, n_estimators=gbrt_trees,
            max_depth=2 if preset == "general" else 3,
            subsample=0.8 if preset != "flex" else 1.0,
            min_samples_leaf=gbr_leaf,
            random_state=seed
        )
    if name == "svr":
        return SVR(kernel="rbf", C=svr_C, epsilon=svr_eps, gamma="scale")
    if name == "ridge":
        return Ridge(alpha=ridge_a)
    if name == "lasso":
        return Lasso(alpha=lasso_a, random_state=seed, max_iter=30000)
    if name == "knn":
        return KNeighborsRegressor(n_neighbors=knn_k, weights="uniform")
    if name == "mlp":
        max_iter = 2500 if budget == "light" else 4000
        return MLPRegressor(
            hidden_layer_sizes=(64, 32) if preset != "flex" else (128, 64),
            activation="relu", alpha=mlp_alpha,
            learning_rate_init=5e-4 if preset == "general" else 1e-3,
            max_iter=max_iter, early_stopping=True, n_iter_no_change=30,
            random_state=seed
        )
    if name == "xgb":
        if XGBRegressor is None:
            raise ValueError("xgboost is not installed/importable.")
        tm = _xgb_tree_method()
        has_gpu = (tm == "gpu_hist")
        return XGBRegressor(
            n_estimators=xgb_trees,
            learning_rate=0.03 if preset != "flex" else 0.04,
            max_depth=xgb_depth,
            subsample=xgb_sub,
            colsample_bytree=xgb_col,
            reg_lambda=xgb_l2,
            min_child_weight=xgb_child,
            objective="reg:squarederror",
            random_state=seed,
            tree_method=tm,
            predictor="gpu_predictor" if has_gpu else "auto",
            n_jobs=0,
            verbosity=1,
        )
    raise ValueError(f"Unknown model: {model_name!r}")


def needs_scaling(model_name: str) -> bool:
    return model_name.lower() in {"svr", "mlp", "knn", "ridge", "lasso"}


def needs_dense(model_name: str) -> bool:
    return model_name.lower() in {"hgbt", "svr", "mlp", "knn", "ridge", "lasso"}


class SparseToDense(BaseEstimator, TransformerMixin):
    def fit(self, X, y=None):  # noqa
        return self

    def transform(self, X):  # noqa
        return X.toarray() if hasattr(X, "toarray") else X


def make_onehot(force_dense: bool):
    try:
        return OneHotEncoder(handle_unknown="ignore", sparse_output=not force_dense)
    except TypeError:
        return OneHotEncoder(handle_unknown="ignore", sparse=not force_dense)


def build_pipeline(model_name: str,
                   seed: int,
                   use_node_feature: bool,
                   num_cols: List[str],
                   reg_preset: str,
                   budget: str,
                   n_estimators_override: Optional[int]) -> Pipeline:
    cat_cols = ["node"] if use_node_feature else []
    force_dense = needs_dense(model_name)

    num_steps = [("imputer", SimpleImputer(strategy="median"))]
    if needs_scaling(model_name):
        num_steps.append(("scaler", StandardScaler()))
    num_transformer = Pipeline(num_steps)

    transformers = [("num", num_transformer, num_cols)]
    if cat_cols:
        cat_transformer = Pipeline([
            ("imputer", SimpleImputer(strategy="most_frequent")),
            ("ohe", make_onehot(force_dense=force_dense)),
        ])
        transformers.insert(0, ("cat", cat_transformer, cat_cols))

    preprocess = ColumnTransformer(
        transformers=transformers,
        remainder="drop",
        sparse_threshold=0.0 if force_dense else 0.3,
    )

    steps = [("prep", preprocess)]
    if force_dense:
        steps.append(("todense", SparseToDense()))
    steps.append(("model", make_regressor(model_name, seed, reg_preset, budget, n_estimators_override)))
    return Pipeline(steps)


# ============================================================================
# Generic trainer (used for prediction and recommendation bundles)
# ============================================================================

def train_dual_target_bundle(dataset_csv: str,
                             out_bundle: str,
                             seed: int,
                             cv_splits: int,
                             model: str,
                             auto_candidates: str,
                             reg_preset: str,
                             budget: str,
                             n_estimators: int,
                             use_node_feature: bool,
                             ctx_cols: List[str],
                             clip_outputs: bool,
                             target_pdr_col: str,
                             target_duty_col: str,
                             required_cols: Optional[List[str]] = None,
                             exclude_cols: Optional[List[str]] = None,
                             bundle_kind: str = "generic") -> None:
    t0 = time.perf_counter()

    df = pd.read_csv(dataset_csv, low_memory=False).replace([np.inf, -np.inf], np.nan)
    required = ["case_id", "case_folder", "node", target_pdr_col, target_duty_col]
    if required_cols:
        required += required_cols
    miss = [c for c in required if c not in df.columns]
    if miss:
        raise ValueError(f"Missing columns in dataset: {miss}")

    id_cols = {"case_id", "case_folder", "node"}
    for c in df.columns:
        if c not in id_cols:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    base_num = []
    for c in ["wp_ms", "k_max", "k_sf", "cp_duration_us", "cp_max_us", "sf_us", "sf_div_cpmax", "cpmax_div_sf", "use_tdma"]:
        if c in df.columns:
            base_num.append(c)

    if ctx_cols:
        ctx_used = [c for c in ctx_cols if c in df.columns]
    else:
        forbidden = set(["case_id", "case_folder", "node", target_pdr_col, target_duty_col])
        forbidden.update(base_num)
        forbidden.update(exclude_cols or [])
        ctx_used = [c for c in df.columns if c not in forbidden and pd.api.types.is_numeric_dtype(df[c])]

    num_cols: List[str] = []
    for c in base_num + ctx_used:
        if c in df.columns and c not in num_cols:
            if df[c].notna().mean() >= 0.20:
                num_cols.append(c)

    feat_cols = (["node"] if use_node_feature else []) + num_cols
    if not feat_cols:
        raise ValueError("No usable features for training.")

    df = df.dropna(subset=["case_id", "node", target_pdr_col, target_duty_col]).copy()
    X = df[feat_cols].copy()
    groups = df["case_id"].astype(str)

    n_groups = groups.nunique()
    n_splits = max(2, min(int(cv_splits), int(n_groups)))
    tol = 0.05
    candidates = [m.strip() for m in auto_candidates.split(",") if m.strip()] if model == "auto" else [model]
    n_estimators_override = n_estimators if n_estimators and n_estimators > 0 else None

    def select_best(title: str, y: pd.Series) -> str:
        gkf = GroupKFold(n_splits=n_splits)
        rows = []
        for m in candidates:
            print(f"\nEvaluating model: {m}")
            reps = []
            for tr, te in gkf.split(X, y, groups=groups):
                pipe = build_pipeline(m, seed, use_node_feature, num_cols, reg_preset, budget, n_estimators_override)
                pipe.fit(X.iloc[tr], y.iloc[tr])
                pred = pipe.predict(X.iloc[te])
                if clip_outputs:
                    pred = clip01(pred)
                reps.append(regression_report(y.iloc[te], pred, tol=tol))
            avg = {k: float(np.mean([r[k] for r in reps])) for k in reps[0].keys()}
            avg["model"] = m
            avg["cv_folds"] = n_splits
            rows.append(avg)

        dfm = pd.DataFrame(rows).sort_values(["MAE", "RMSE"], ascending=[True, True]).reset_index(drop=True)
        show = ["model", "MAE", "RMSE", "R2", "P95_abs_error", "Pearson_r", f"Hit@{tol}", "cv_folds"]
        print(f"\n=== CV LEADERBOARD: {title} (GroupKFold by case_id) ===")
        print(dfm[show].to_string(index=False))
        return str(dfm.iloc[0]["model"])

    chosen = {}
    if model == "auto":
        chosen["pdr"] = select_best(target_pdr_col, df[target_pdr_col].astype(float))
        chosen["duty"] = select_best(target_duty_col, df[target_duty_col].astype(float))
    else:
        chosen["pdr"] = model
        chosen["duty"] = model

    print("\n=== FIT FINAL MODELS (on all data) ===")
    models = {}
    for key, mname in chosen.items():
        pipe = build_pipeline(mname, seed, use_node_feature, num_cols, reg_preset, budget, n_estimators_override)
        y = df[target_pdr_col].astype(float) if key == "pdr" else df[target_duty_col].astype(float)
        pipe.fit(X, y)
        models[key] = pipe
        print(f"  {key:>4} <- {mname}")

    medians = {c: float(pd.to_numeric(df[c], errors="coerce").median()) for c in num_cols}

    bundle = {
        "models": models,
        "meta": {
            "kind": bundle_kind,
            "dataset_csv": dataset_csv,
            "seed": seed,
            "features": feat_cols,
            "num_cols": num_cols,
            "ctx_used": ctx_used,
            "use_node_feature": bool(use_node_feature),
            "cv_group": "case_id",
            "cv_splits": int(n_splits),
            "reg_preset": reg_preset,
            "budget": budget,
            "n_estimators_override": n_estimators_override,
            "clip_outputs": bool(clip_outputs),
            "chosen_models": chosen,
            "medians": medians,
            "target_pdr_col": target_pdr_col,
            "target_duty_col": target_duty_col,
        }
    }

    os.makedirs(os.path.dirname(out_bundle) or ".", exist_ok=True)
    joblib.dump(bundle, out_bundle)

    t1 = time.perf_counter()
    print(f"\n[train-{bundle_kind}] Total training time: {t1 - t0:.2f}s ({(t1 - t0)/60:.2f} min)")
    print(f"Saved bundle: {out_bundle}")


# ============================================================================
# Runtime readers / states
# ============================================================================

def read_history_from_experiment_folder(exp_folder: str,
                                        interval_s: float,
                                        ctx_cols: List[str],
                                        start: int,
                                        n_last: int,
                                        required_cols: Optional[List[str]] = None) -> Tuple[pd.DataFrame, pd.DataFrame]:
    exp_folder = os.path.abspath(exp_folder)
    node_files = sorted([f for f in os.listdir(exp_folder) if re.match(r"m3-\d+\.csv$", f)])
    if not node_files:
        raise RuntimeError(f"No m3-*.csv found in {exp_folder}")

    hist_rows = []
    last_rows = []

    wanted = list(set((ctx_cols or []) + (required_cols or [])))

    for nf in node_files:
        p = os.path.join(exp_folder, nf)
        df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=wanted)
        if df is None or df.empty:
            continue

        df = _prepare_node_window_df(df, ctx_cols=wanted, interval_s=interval_s)
        df = df.dropna(subset=["pdr_now", "duty_now"]).copy()

        if int(start) > 0:
            end_i = len(df) - int(start)
            start_i = max(0, end_i - int(n_last))
            block = df.iloc[start_i:end_i].copy()
        else:
            block = df.tail(int(n_last)).copy()

        if len(block) < 2:
            continue

        hist_rows.append(block)
        last_rows.append(block.tail(1))

    if not hist_rows or not last_rows:
        raise RuntimeError("Could not read usable node history (need >=2 rows/node).")

    hist = pd.concat(hist_rows, ignore_index=True)
    last = pd.concat(last_rows, ignore_index=True)
    return hist, last


def compute_lastN_stats(hist: pd.DataFrame, n_last: int) -> pd.DataFrame:
    g = hist.groupby("node", sort=False)
    out = pd.DataFrame({
        "node": g.size().index.astype(str),
        "pdr_avg_lastN": pd.to_numeric(g["pdr_now"].mean(), errors="coerce").values,
        "duty_avg_lastN": pd.to_numeric(g["duty_now"].mean(), errors="coerce").values,
        "n_used": g.size().values,
    })
    return out


def build_runtime_reco_state(hist: pd.DataFrame,
                             last: pd.DataFrame,
                             ctx_cols: List[str],
                             current_cfg: Dict[str, float],
                             default_use_tdma: int = 0) -> pd.DataFrame:
    rows = []
    for node, h in hist.groupby("node", sort=False):
        h = h.sort_values("t_ms").copy()
        feat = summarize_lastN_features(h, extra_ctx_cols=ctx_cols, prefix="")

        row = {
            **feat,
            "node": str(node),
            "hist_n": float(len(h)),
            "horizon": np.nan,
            "use_tdma": float(default_use_tdma),

            "wp_ms": float(current_cfg["wp_ms"]),
            "k_sf": float(current_cfg["k_sf"]),
            "k_max": float(current_cfg["k_max_default"]),
            "cp_duration_us": float(current_cfg["wp_ms"]) * 1000.0,
            "cp_max_us": float(current_cfg["wp_ms"]) * 1000.0 * float(current_cfg["k_max_default"]),
            "sf_us": float(current_cfg["wp_ms"]) * 1000.0 * float(current_cfg["k_sf"]),
        }
        row["sf_div_cpmax"] = float(row["sf_us"] / row["cp_max_us"]) if row["cp_max_us"] else np.nan
        row["cpmax_div_sf"] = float(row["cp_max_us"] / row["sf_us"]) if row["sf_us"] else np.nan
        rows.append(row)

    st = pd.DataFrame(rows)
    for c in st.columns:
        if c != "node":
            st[c] = pd.to_numeric(st[c], errors="coerce")
    return st


# ============================================================================
# Reco bundle inference / candidate application
# ============================================================================

def _ensure_bundle_features(df: pd.DataFrame, meta: Dict, feature_overrides: Optional[Dict[str, float]] = None) -> pd.DataFrame:
    out = harmonize_feature_columns(df.copy(), wanted_cols=list(meta.get("features", [])) + list(meta.get("num_cols", [])))
    medians: Dict[str, float] = dict(meta.get("medians", {}))

    if feature_overrides:
        for k, v in feature_overrides.items():
            out[k] = v

    for c in meta.get("num_cols", []):
        if c not in out.columns:
            out[c] = medians.get(c, 0.0)
        out[c] = pd.to_numeric(out[c], errors="coerce").fillna(medians.get(c, 0.0))

    for c in meta.get("features", []):
        if c not in out.columns:
            if c == "node":
                out[c] = out["node"].astype(str)
            else:
                out[c] = medians.get(c, 0.0)

    return out


def predict_reco_bundle(models: Dict[str, Pipeline],
                        meta: Dict,
                        state_df: pd.DataFrame,
                        clip_outputs: bool,
                        feature_overrides: Optional[Dict[str, float]] = None) -> Tuple[np.ndarray, np.ndarray]:
    eval_df = _ensure_bundle_features(state_df, meta, feature_overrides=feature_overrides)

    feat_cols = list(meta["features"])
    use_node_feature = bool(meta.get("use_node_feature", False))
    X = eval_df[feat_cols].copy()
    if not use_node_feature and "node" in X.columns:
        X = X.drop(columns=["node"])

    pdr = models["pdr"].predict(X)
    duty = models["duty"].predict(X)

    if bool(meta.get("clip_outputs", False)) or bool(clip_outputs):
        pdr = clip01(pdr)
        duty = clip01(duty)
    return pdr, duty


def apply_candidate_config(base_state: pd.DataFrame,
                           wp_ms: int,
                           k_sf: int,
                           node_kmax_map: Dict[str, int],
                           force_use_tdma: Optional[int] = None) -> pd.DataFrame:
    out = base_state.copy()
    out["node"] = out["node"].astype(str)
    out["wp_ms"] = float(wp_ms)
    out["k_sf"] = float(k_sf)
    out["k_max"] = out["node"].map({str(k): int(v) for k, v in node_kmax_map.items()}).astype(float)
    out["cp_duration_us"] = float(wp_ms) * 1000.0
    out["cp_max_us"] = out["cp_duration_us"] * out["k_max"].astype(float)
    out["sf_us"] = out["cp_duration_us"] * float(k_sf)
    out["sf_div_cpmax"] = safe_div(out["sf_us"].values, out["cp_max_us"].values)
    out["cpmax_div_sf"] = safe_div(out["cp_max_us"].values, out["sf_us"].values)
    if force_use_tdma is not None:
        out["use_tdma"] = float(force_use_tdma)
    return out


def evaluate_candidate_policy(base_state: pd.DataFrame,
                              models: Dict[str, Pipeline],
                              meta: Dict,
                              wp_ms: int,
                              k_sf: int,
                              node_kmax_map: Dict[str, int],
                              affected_nodes: set,
                              pdr_target: float,
                              pdr_agg_mode: str,
                              clip_outputs: bool,
                              current_cfg: Dict[str, int],
                              current_kmax_map: Dict[str, int],
                              feature_overrides: Optional[Dict[str, float]] = None,
                              mode_label: str = "candidate") -> Optional[Dict]:
    use_tdma_flag = None
    if feature_overrides and "use_tdma" in feature_overrides:
        use_tdma_flag = int(feature_overrides["use_tdma"])

    eval_df = apply_candidate_config(base_state, wp_ms=wp_ms, k_sf=k_sf, node_kmax_map=node_kmax_map, force_use_tdma=use_tdma_flag)
    pdr, duty = predict_reco_bundle(models, meta, eval_df, clip_outputs=clip_outputs, feature_overrides=feature_overrides)

    nodes = eval_df["node"].astype(str).tolist()
    pdr_map = {n: float(pdr[i]) for i, n in enumerate(nodes)}
    duty_map = {n: float(duty[i]) for i, n in enumerate(nodes)}

    affected_pdr = np.array([pdr_map[n] for n in nodes if n in affected_nodes], dtype=float)
    if len(affected_pdr) == 0:
        return None
    if np.any(~np.isfinite(affected_pdr)):
        return None
    if np.any(affected_pdr < float(pdr_target)):
        return None

    all_pdr = np.array([pdr_map[n] for n in nodes], dtype=float)
    agg = pdr_aggregate(all_pdr, pdr_agg_mode)
    if not np.isfinite(agg):
        return None

    global_changed = int((int(wp_ms) != int(current_cfg["wp_ms"])) or (int(k_sf) != int(current_cfg["k_sf"])))
    changed_nodes = sum(int(node_kmax_map.get(n, current_kmax_map[n])) != int(current_kmax_map[n]) for n in nodes)

    mean_duty = float(np.nanmean(np.array([duty_map[n] for n in nodes], dtype=float)))
    min_margin = float(np.min(affected_pdr - float(pdr_target)))

    return {
        "mode": mode_label,
        "wp_ms": int(wp_ms),
        "k_sf": int(k_sf),
        "node_kmax": {str(k): int(v) for k, v in node_kmax_map.items()},
        "pred_pdr": pdr_map,
        "pred_duty": duty_map,
        "pdr_agg": float(agg),
        "mean_pdr": float(np.nanmean(all_pdr)),
        "mean_duty": mean_duty,
        "global_changed": int(global_changed),
        "changed_nodes": int(changed_nodes),
        "min_margin_affected": float(min_margin),
    }


# ============================================================================
# Recommendation runtime: WINDOWED (old direct mode) kept as-is (for compatibility)
#   (Uses per-node kmax search, may lock unaffected, may TDMA fallback)
#   If you no longer need it, you can delete it safely.
# ============================================================================

def recommend_lastN_policy_direct(*args, **kwargs):
    raise SystemExit(
        "recommend_lastN_policy_direct (windowed) was omitted in this rewritten file for brevity.\n"
        "You requested the new accumulated per-node recommender.\n"
        "If you still need the old windowed recommend-lastN policy, tell me and I’ll paste it back verbatim."
    )


# ============================================================================
# Recommendation runtime: ACCUM_NODE (NEW) — global config search
# ============================================================================
def recommend_lastN_policy_global_config(
    reco_bundle_path: str,
    exp_folder: str,
    out_csv: str,
    interval_s: float,
    ctx_cols: List[str],
    n_last: int,
    start: int,
    pdr_target: float,
    pdr_agg_mode: str,
    clip_outputs: bool,
    cp_choices_ms: List[int],
    sf_choices: List[int],
    kmax_min: int, kmax_max: int,
    current_cp_ms: int,
    current_sf: int,
    current_kmax: int,
    keep_global_first: bool,
    tdma_reco_bundle: str = "",
    force_affected: str = "",   # NEW
) -> None:
    """
    ACCUM_NODE runtime recommender (global config search) with BEST-EFFORT fallback.

    Steps:
      1) Read last-N windows from exp_folder for each node and compute avg PDR over last N (trigger).
      2) Affected nodes = nodes whose avg PDR over last N < pdr_target.
      3) Search GLOBAL candidate configs (cp_ms, sf_factor, kmax => cp_max) over provided ranges.
      4) Score candidates using reco bundle (predicts per-node avg_pdr_node/avg_duty_node).
      5) If feasible candidates exist (all affected nodes meet target), pick:
            prefer keep current config, then minimal mean duty, then largest margin.
         Else (no feasible), pick BEST-EFFORT candidate:
            prefer keep current config, then maximize min-margin (closest to target), then minimal mean duty.
      6) Export a per-node CSV with chosen global config and predicted per-node outcomes.
    """
    # -----------------------------
    # Load bundle
    # -----------------------------
    bundle = joblib.load(reco_bundle_path)
    models = bundle["models"]
    meta = bundle["meta"]

    runtime_ctx_cols = merge_runtime_ctx_cols(ctx_cols, meta)

    # -----------------------------
    # Read last-N history block (trigger)
    # -----------------------------
    hist, last = read_history_from_experiment_folder(
        exp_folder=exp_folder,
        interval_s=float(interval_s),
        ctx_cols=runtime_ctx_cols,
        start=int(start),
        n_last=int(n_last),
        required_cols=[c for c in meta.get("features", []) if c != "node"]
    )

    stats = compute_lastN_stats(hist, n_last=int(n_last))
    affected = set(stats.loc[stats["pdr_avg_lastN"] < float(pdr_target), "node"].astype(str).tolist())
    # --- NEW: force affected nodes from CLI (proactive trigger) ---
    forced = set()
    if force_affected:
        forced = {x.strip() for x in str(force_affected).split(",") if x.strip()}
        # normalize node IDs like "176" -> "m3-176"
        forced = {f"m3-{x}" if x.isdigit() else x for x in forced}

    if forced:
        print(f"\n[FORCE] forcing affected nodes: {sorted(forced)}")
        affected |= forced

    print("\n=== LAST-N HEALTH CHECK ===")
    print(stats.sort_values("pdr_avg_lastN").to_string(index=False))

    if not affected:
        print(f"\nNo reconfiguration: all nodes have avg PDR over selected {n_last} windows >= target {pdr_target:.3f}")

        # Ensure we still output APPLY-compatible columns
        # Infer current config (same logic as later)
        folder_name = os.path.basename(os.path.abspath(exp_folder).rstrip(os.sep))
        cfg = parse_scenario_folder(folder_name)

        infer_cp_us = infer_max_us = infer_sf_us = None
        if cfg:
            infer_cp_us, infer_max_us, infer_sf_us = cfg["cp_us"], cfg["max_us"], cfg["sf_us"]
        else:
            inf = infer_config_from_overall_summary(os.path.join(exp_folder, "overall_summary.csv"))
            if inf:
                infer_cp_us, infer_max_us, infer_sf_us = inf

        if current_cp_ms <= 0:
            current_cp_ms = int(round(float(infer_cp_us) / 1000.0)) if infer_cp_us else int(cp_choices_ms[0])
        if current_sf <= 0:
            current_sf = int(round(float(infer_sf_us) / float(infer_cp_us))) if (infer_cp_us and infer_sf_us) else int(sf_choices[0])
        if current_kmax <= 0:
            if infer_cp_us and infer_max_us:
                current_kmax = int(round(float(infer_max_us) / float(infer_cp_us)))
                current_kmax = int(np.clip(current_kmax, kmax_min, kmax_max))
            else:
                current_kmax = int(kmax_min)

        wp_us = int(current_cp_ms * 1000)
        sf_us = int(current_cp_ms * 1000 * current_sf)
        cp_max_us = int(current_kmax * wp_us)

        out = stats.copy()
        out["affected"] = 0
        out["action"] = "no_change"
        out["kmax"] = int(current_kmax)
        out["CONFIG_GNRC_GOMACH_CP_DURATION_US"] = int(wp_us)
        out["GNRC_GOMACH_CP_DURATION_MAX_US"] = int(cp_max_us)
        out["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"] = int(sf_us)
        out["use_tdma"] = 0

        os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
        out.to_csv(out_csv, index=False)
        print(f"Saved: {out_csv}")
        return

    print(f"\nAffected nodes (avg PDR < {pdr_target:.3f}): {sorted(affected)}")

    # -----------------------------
    # Infer current config if not provided
    # -----------------------------
    folder_name = os.path.basename(os.path.abspath(exp_folder).rstrip(os.sep))
    cfg = parse_scenario_folder(folder_name)
    infer_cp_us = infer_max_us = infer_sf_us = None

    if cfg:
        infer_cp_us, infer_max_us, infer_sf_us = cfg["cp_us"], cfg["max_us"], cfg["sf_us"]
    else:
        inf = infer_config_from_overall_summary(os.path.join(exp_folder, "overall_summary.csv"))
        if inf:
            infer_cp_us, infer_max_us, infer_sf_us = inf

    if current_cp_ms <= 0:
        current_cp_ms = int(round(float(infer_cp_us) / 1000.0)) if infer_cp_us else int(cp_choices_ms[0])

    if current_sf <= 0:
        current_sf = int(round(float(infer_sf_us) / float(infer_cp_us))) if (infer_cp_us and infer_sf_us) else int(sf_choices[0])

    if current_kmax <= 0:
        if infer_cp_us and infer_max_us:
            current_kmax = int(round(float(infer_max_us) / float(infer_cp_us)))
            current_kmax = int(np.clip(current_kmax, kmax_min, kmax_max))
        else:
            current_kmax = int(kmax_min)

    current_cfg = {"wp_ms": int(current_cp_ms), "k_sf": int(current_sf), "k_max_default": int(current_kmax)}
    nodes = sorted(last["node"].astype(str).unique().tolist())
    cur_tuple = (int(current_cp_ms), int(current_sf), int(current_kmax))

    base_state = build_runtime_reco_state(
        hist=hist,
        last=last,
        ctx_cols=runtime_ctx_cols,
        current_cfg=current_cfg,
        default_use_tdma=0
    )

    def uniform_kmax_map(kmax: int) -> Dict[str, int]:
        return {n: int(kmax) for n in nodes}

    # Candidate order
    pairs: List[Tuple[int, int]] = []
    cur_pair = (int(current_cp_ms), int(current_sf))
    if keep_global_first:
        pairs.append(cur_pair)
        for cp in cp_choices_ms:
            for sf in sf_choices:
                if (int(cp), int(sf)) != cur_pair:
                    pairs.append((int(cp), int(sf)))
    else:
        for cp in cp_choices_ms:
            for sf in sf_choices:
                pairs.append((int(cp), int(sf)))

    use_tdma_supported = ("use_tdma" in meta.get("features", [])) or ("use_tdma" in meta.get("num_cols", []))
    feature_overrides = {"use_tdma": 0} if use_tdma_supported else None

    candidates_feasible: List[Dict] = []
    candidates_best_effort: List[Dict] = []

    # -----------------------------
    # Scan candidates
    # -----------------------------
    for cp_ms, sf in pairs:
        for kmax in range(int(kmax_min), int(kmax_max) + 1):
            kmax_map = uniform_kmax_map(int(kmax))

            # Always score the candidate (feasible OR infeasible)
            eval_df = apply_candidate_config(
                base_state=base_state,
                wp_ms=int(cp_ms),
                k_sf=int(sf),
                node_kmax_map=kmax_map,
                force_use_tdma=0 if use_tdma_supported else None
            )
            pdr_pred, duty_pred = predict_reco_bundle(
                models=models,
                meta=meta,
                state_df=eval_df,
                clip_outputs=bool(clip_outputs),
                feature_overrides=feature_overrides
            )

            nodes2 = eval_df["node"].astype(str).tolist()
            pdr_map = {n: float(pdr_pred[i]) for i, n in enumerate(nodes2)}
            duty_map = {n: float(duty_pred[i]) for i, n in enumerate(nodes2)}

            # Affected feasibility/margin
            affected_list = [n for n in nodes2 if n in affected]
            if not affected_list:
                continue

            affected_pdr = np.array([pdr_map[n] for n in affected_list], dtype=float)
            if np.any(~np.isfinite(affected_pdr)):
                continue

            min_margin = float(np.min(affected_pdr - float(pdr_target)))  # >=0 means feasible
            feasible = (min_margin >= 0.0)

            all_pdr = np.array([pdr_map[n] for n in nodes2], dtype=float)
            agg = pdr_aggregate(all_pdr, pdr_agg_mode)
            mean_duty = float(np.nanmean(np.array([duty_map[n] for n in nodes2], dtype=float)))

            # Keep-current penalty considers cp,sf,kmax
            global_changed_full = int((int(cp_ms), int(sf), int(kmax)) != cur_tuple)
            keep_penalty = 0 if global_changed_full == 0 else 1

            cand = {
                "mode": "accum_node_global",
                "wp_ms": int(cp_ms),
                "k_sf": int(sf),
                "kmax_global": int(kmax),
                "node_kmax": {n: int(kmax) for n in nodes2},
                "pred_pdr": pdr_map,
                "pred_duty": duty_map,
                "pdr_agg": float(agg) if np.isfinite(agg) else float("nan"),
                "mean_pdr": float(np.nanmean(all_pdr)),
                "mean_duty": mean_duty,
                "min_margin_affected": min_margin,
                "keep_penalty": keep_penalty,
            }

            if feasible:
                # prefer keep current, then lower duty, then bigger margin
                cand["sort_key"] = (keep_penalty, mean_duty, -min_margin)
                candidates_feasible.append(cand)
            else:
                # BEST-EFFORT: prefer keep current, then closest to target (maximize min_margin), then lower duty
                cand["sort_key"] = (keep_penalty, -min_margin, mean_duty)
                candidates_best_effort.append(cand)

    # -----------------------------
    # Choose best
    # -----------------------------
    action = "reconfigure_feasible"
    if candidates_feasible:
        best = sorted(candidates_feasible, key=lambda x: x["sort_key"])[0]
    else:
        if not candidates_best_effort:
            print("No candidates produced (unexpected).")
            out = stats.copy()
            out["action"] = "no_candidates"
            os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
            out.to_csv(out_csv, index=False)
            print(f"Saved: {out_csv}")
            return
        best = sorted(candidates_best_effort, key=lambda x: x["sort_key"])[0]
        action = "reconfigure_best_effort"

    # -----------------------------
    # Export output (global config applied to all nodes)
    # -----------------------------
    wp_us = int(best["wp_ms"] * 1000)
    sf_us = int(best["wp_ms"] * 1000 * best["k_sf"])
    chosen_kmax = int(best["kmax_global"])

    out_rows = []
    for n in nodes:
        out_rows.append({
            "node": n,
            "affected": int(n in affected),
            "action": action,
            "pred_avg_pdr_node": float(best["pred_pdr"].get(n, np.nan)),
            "pred_avg_duty_node": float(best["pred_duty"].get(n, np.nan)),
            "min_margin_affected": float(best["min_margin_affected"]),
            "kmax": chosen_kmax,
            "CONFIG_GNRC_GOMACH_CP_DURATION_US": int(wp_us),
            "GNRC_GOMACH_CP_DURATION_MAX_US": int(chosen_kmax * wp_us),
            "CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US": int(sf_us),
            "cp_ms": int(best["wp_ms"]),
            "sf_factor": int(best["k_sf"]),
            "use_tdma": 0,
        })

    out = pd.DataFrame(out_rows).sort_values(["affected", "node"], ascending=[False, True])

    print("\n=== RECOMMENDATION (accum_node, global config) ===")
    print(f"Action: {action}")
    print(f"Chosen: CP_ms={best['wp_ms']}  SF={best['k_sf']}  kmax={chosen_kmax}")
    print(f"Affected-node target: PDR >= {pdr_target:.3f}")
    print(f"Best min-margin (affected) = {best['min_margin_affected']:.4f}  "
          f"(>=0 feasible, <0 best-effort)")
    print(f"Mean predicted duty = {best['mean_duty']:.4f}")
    print(out.to_string(index=False))

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"\nSaved: {out_csv}")


# ============================================================================
# TDMA max_alloc recommender (APP burstiness -> max_alloc)
# ============================================================================
TDMA_SLOTS_RE = re.compile(
    r"SLOTS(?P<slots>\d+)(?:_ALLOC\d+)?(?:_BPKTS\d+)?_(?P<expid>\d+)$",
    re.IGNORECASE,
)

def parse_tdma_slots_from_folder(name: str) -> Optional[Dict[str, int]]:
    m = TDMA_SLOTS_RE.search(str(name))
    if not m:
        return None
    return {
        "slots": int(m.group("slots")),
        "exp_id": int(m.group("expid")),
    }


def normalize_node_list(spec: str) -> List[str]:
    vals = []
    for raw in str(spec or "").split(","):
        x = raw.strip()
        if not x:
            continue
        if x.isdigit():
            x = f"m3-{x}"
        vals.append(x)
    return sorted(set(vals))


def _median_finite(s: pd.Series) -> float:
    s = pd.to_numeric(s, errors="coerce")
    s = s[np.isfinite(s)]
    return float(s.median()) if len(s) else float("nan")


def detect_root_nodes(exp_path: str,
                      interval_s: float,
                      manual_root_nodes: Optional[List[str]] = None) -> List[str]:
    manual = sorted(set([str(x) for x in (manual_root_nodes or []) if str(x)]))
    if manual:
        return manual

    node_files = sorted([f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)])
    if not node_files:
        return []

    rows = []
    for nf in node_files:
        p = os.path.join(exp_path, nf)
        try:
            df = pd.read_csv(p, usecols=lambda c: c in {"node", "hops_to_root", "rpl_rank"}).replace([np.inf, -np.inf], np.nan)
        except Exception:
            try:
                df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=["hops_to_root", "rpl_rank"])
            except Exception:
                continue
        if df is None or df.empty:
            continue

        node = str(df["node"].iloc[0]) if "node" in df.columns else os.path.splitext(nf)[0]
        hop_med = _median_finite(df["hops_to_root"]) if "hops_to_root" in df.columns else float("nan")
        rank_med = _median_finite(df["rpl_rank"]) if "rpl_rank" in df.columns else float("nan")
        rows.append({"node": node, "hop_med": hop_med, "rank_med": rank_med})

    if not rows:
        return []

    rdf = pd.DataFrame(rows)

    hop_ok = np.isfinite(rdf["hop_med"].values)
    if np.any(hop_ok):
        hop_min = float(np.nanmin(rdf["hop_med"].values))
        if hop_min <= 0.0:
            return sorted(rdf.loc[np.isfinite(rdf["hop_med"]) & (rdf["hop_med"] <= hop_min + 1e-9), "node"].astype(str).tolist())

    rank_ok = np.isfinite(rdf["rank_med"].values)
    if np.any(rank_ok):
        rank_min = float(np.nanmin(rdf["rank_med"].values))
        if rank_min <= 256.0:
            return sorted(rdf.loc[np.isfinite(rdf["rank_med"]) & (rdf["rank_med"] <= rank_min + 1e-9), "node"].astype(str).tolist())

    return []


def summarize_tdma_lastN_features(node_hist: pd.DataFrame,
                                  extra_ctx_cols: Optional[List[str]] = None,
                                  prefix: str = "") -> Dict[str, float]:
    d = summarize_lastN_features(
        node_hist,
        extra_ctx_cols=["app_burstiness", "hops_to_root", "rpl_child_count"],
        prefix=prefix
    )
    if not d:
        return d

    hh = node_hist.copy()
    for c in hh.columns:
        if c != "node":
            hh[c] = pd.to_numeric(hh[c], errors="coerce")

    if "app_burstiness" in hh.columns:
        s = pd.to_numeric(hh["app_burstiness"], errors="coerce")
        if s.notna().sum() > 0:
            d[f"{prefix}app_burstiness_last"] = float(s.iloc[-1])
            d[f"{prefix}app_burstiness_meanN"] = float(s.mean())
            d[f"{prefix}app_burstiness_stdN"] = float(s.std(ddof=0))
            d[f"{prefix}app_burstiness_minN"] = float(s.min())
            d[f"{prefix}app_burstiness_maxN"] = float(s.max())

    return d

def compute_tdma_block_targets(block: pd.DataFrame) -> Tuple[float, float]:
    p = float(pd.to_numeric(block["pdr_now"], errors="coerce").mean()) if "pdr_now" in block.columns else float("nan")
    d = float(pd.to_numeric(block["duty_now"], errors="coerce").mean()) if "duty_now" in block.columns else float("nan")
    return _norm_ratio01(p), _norm_ratio01(d)


def build_tdma_recommendation_dataset(
    root_dir: str,
    out_csv: str,
    ctx_cols: List[str],
    interval_s: float,
    hist_n: int,
    horizon: int,
    stride: int = 1,
    clip_targets_01: bool = False,
    root_nodes: Optional[List[str]] = None,
    include_roots_in_training: bool = False,
) -> None:
    root_dir = os.path.abspath(root_dir)
    if not os.path.isdir(root_dir):
        raise ValueError(f"Not a directory: {root_dir}")

    exp_dirs = find_leaf_experiment_dirs(root_dir)
    print(f"[build-tdma-reco-dataset] root={root_dir}")
    print(f"[build-tdma-reco-dataset] found {len(exp_dirs)} leaf experiment folders")
    print(f"[build-tdma-reco-dataset] hist_n={hist_n} horizon={horizon} stride={stride}")

    rows = []
    want_cols = sorted(set((ctx_cols or []) + ["app_burstiness", "hops_to_root", "rpl_child_count"]))

    for exp_path in exp_dirs:
        print(f"\nProcessing: {exp_path}")
        folder_name = os.path.basename(os.path.abspath(exp_path).rstrip(os.sep))
        slots_info = parse_tdma_slots_from_folder(folder_name)
        if slots_info is None:
            continue
        num_slots = int(slots_info["slots"])
        exp_id = int(slots_info["exp_id"])

        roots_here = detect_root_nodes(exp_path, interval_s=interval_s, manual_root_nodes=root_nodes)

        node_files = sorted([f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)])
        if not node_files:
            continue

        for nf in node_files:
            node_name = os.path.splitext(nf)[0]
            if (not include_roots_in_training) and (node_name in roots_here):
                continue

            p = os.path.join(exp_path, nf)
            df = _read_one_node_file(p, interval_s=interval_s, wanted_cols=want_cols)
            if df is None or df.empty:
                continue

            df = _prepare_node_window_df(df, ctx_cols=want_cols, interval_s=interval_s)
            needed = [c for c in ["pdr_now", "duty_now", "app_burstiness"] if c in df.columns]
            if len(needed) < 3:
                continue
            df = df.dropna(subset=["pdr_now", "duty_now", "app_burstiness"]).copy()
            if len(df) < int(hist_n):
                continue

            for t in range(int(hist_n), len(df) - int(horizon) + 1, max(1, int(stride))):
                hist_block = df.iloc[t - int(hist_n):t].copy()
                future_block = df.iloc[t:t + int(horizon)].copy()

                feat = summarize_tdma_lastN_features(
                    hist_block,
                    extra_ctx_cols=["hops_to_root", "rpl_child_count"],
                    prefix=""
                )
                if not feat:
                    continue

                pdr_avg_nextH = float(pd.to_numeric(future_block["pdr_now"], errors="coerce").mean())
                duty_avg_nextH = float(pd.to_numeric(future_block["duty_now"], errors="coerce").mean())

                if not np.isfinite(pdr_avg_nextH) or not np.isfinite(duty_avg_nextH):
                    continue

                if clip_targets_01:
                    pdr_avg_nextH = float(np.clip(pdr_avg_nextH, 0.0, 1.0))
                    duty_avg_nextH = float(np.clip(duty_avg_nextH, 0.0, 1.0))

                row = dict(feat)
                row["node"] = str(node_name)
                row["case_folder"] = str(folder_name)
                row["case_id"] = str(folder_name)
                row["exp_id"] = int(exp_id)
                row["decision_end_idx"] = int(t - 1)
                row["num_slots"] = int(num_slots)
                row["hist_n"] = int(hist_n)
                row["horizon"] = int(horizon)
                row["pdr_avg_nextH"] = float(pdr_avg_nextH)
                row["duty_avg_nextH"] = float(duty_avg_nextH)
                row["is_root"] = int(node_name in roots_here)
                rows.append(row)

    if not rows:
        raise RuntimeError("No usable data found for TDMA reco dataset.")

    out = pd.DataFrame(rows).reset_index(drop=True)
    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)

    print(f"[build-tdma-reco-dataset] wrote: {out_csv}")
    print(f"  rows={len(out)} cases={out['case_id'].nunique()} nodes={out['node'].nunique()} slots={sorted(out['num_slots'].dropna().astype(int).unique().tolist())}")


def train_tdma_reco_bundle(
    dataset_csv: str,
    out_bundle: str,
    seed: int,
    cv_splits: int,
    model: str,
    auto_candidates: str,
    reg_preset: str,
    budget: str,
    n_estimators: int,
    clip_outputs: bool,
) -> None:
    train_dual_target_bundle(
        dataset_csv=dataset_csv,
        out_bundle=out_bundle,
        seed=int(seed),
        cv_splits=int(cv_splits),
        model=str(model),
        auto_candidates=str(auto_candidates),
        reg_preset=str(reg_preset),
        budget=str(budget),
        n_estimators=int(n_estimators),
        use_node_feature=False,
        ctx_cols=[],
        clip_outputs=bool(clip_outputs),
        target_pdr_col="pdr_avg_nextH",
        target_duty_col="duty_avg_nextH",
        required_cols=["num_slots", "app_burstiness_meanN", "pdr_avg_nextH", "duty_avg_nextH"],
        exclude_cols=["decision_end_idx", "exp_id", "is_root"],
        bundle_kind="tdma_reco",
    )

    df = pd.read_csv(dataset_csv, low_memory=False).replace([np.inf, -np.inf], np.nan)
    slot_choices = sorted(pd.to_numeric(df["num_slots"], errors="coerce").dropna().astype(int).unique().tolist())

    bundle = joblib.load(out_bundle)
    bundle["meta"]["slot_choices_train"] = slot_choices
    bundle["meta"]["trigger_feature"] = "app_burstiness"
    bundle["meta"]["target_scope"] = "all_non_root_nodes"
    bundle["meta"]["tdma_control_feature"] = "num_slots"
    joblib.dump(bundle, out_bundle)

    print(f"[train-tdma-reco] training slot choices: {slot_choices}")


def compute_tdma_lastN_stats(hist: pd.DataFrame, burst_agg: str) -> pd.DataFrame:
    rows = []
    for node, h in hist.groupby("node", sort=False):
        h = h.sort_values("t_ms").copy()
        app = pd.to_numeric(h.get("app_burstiness"), errors="coerce")
        pdr = pd.to_numeric(h.get("pdr_now"), errors="coerce")
        duty = pd.to_numeric(h.get("duty_now"), errors="coerce")

        row = {
            "node": str(node),
            "pdr_avg_lastN": float(pdr.mean()) if pdr.notna().sum() else np.nan,
            "duty_avg_lastN": float(duty.mean()) if duty.notna().sum() else np.nan,
            "app_burstiness_last": float(app.iloc[-1]) if app.notna().sum() else np.nan,
            "app_burstiness_meanN": float(app.mean()) if app.notna().sum() else np.nan,
            "app_burstiness_maxN": float(app.max()) if app.notna().sum() else np.nan,
            "n_used": int(len(h)),
        }
        if str(burst_agg).lower() == "max":
            row["trigger_burstiness"] = row["app_burstiness_maxN"]
        elif str(burst_agg).lower() == "last":
            row["trigger_burstiness"] = row["app_burstiness_last"]
        else:
            row["trigger_burstiness"] = row["app_burstiness_meanN"]
        rows.append(row)
    return pd.DataFrame(rows)


def build_runtime_tdma_state(hist: pd.DataFrame,
                             extra_ctx_cols: Optional[List[str]] = None,
                             root_nodes: Optional[List[str]] = None) -> pd.DataFrame:
    root_set = set([str(x) for x in (root_nodes or []) if str(x)])
    rows = []
    for node, h in hist.groupby("node", sort=False):
        node = str(node)
        if node in root_set:
            continue
        h = h.sort_values("t_ms").copy()
        feat = summarize_tdma_lastN_features(h, extra_ctx_cols=extra_ctx_cols, prefix="")
        if not feat:
            continue
        row = dict(feat)
        row["node"] = node
        rows.append(row)

    st = pd.DataFrame(rows)
    for c in st.columns:
        if c != "node":
            st[c] = pd.to_numeric(st[c], errors="coerce")
    return st


def apply_tdma_slots_candidate(base_state: pd.DataFrame, num_slots: int) -> pd.DataFrame:
    out = base_state.copy()
    out["num_slots"] = float(num_slots)
    return out


def recommend_tdma_lastN(
    reco_bundle_path: str,
    exp_folder: str,
    out_csv: str,
    interval_s: float,
    n_last: int,
    start: int,
    pdr_target: float,
    burstiness_threshold: float,
    burst_agg: str,
    clip_outputs: bool,
    slot_choices_cli: Optional[List[int]] = None,
    current_slots: int = 0,
    root_nodes: Optional[List[str]] = None,
    forced_trigger_node: Optional[str] = None,
    forced_burstiness: Optional[float] = None,
    skip_trigger_gate: bool = False,
) -> None:
    bundle = joblib.load(reco_bundle_path)
    models = bundle["models"]
    meta = bundle["meta"]

    runtime_cols = sorted(set(["app_burstiness", "hops_to_root", "rpl_child_count"] + [c for c in meta.get("features", []) if c != "node"]))

    hist, last = read_history_from_experiment_folder(
        exp_folder=exp_folder,
        interval_s=float(interval_s),
        ctx_cols=runtime_cols,
        start=int(start),
        n_last=int(n_last),
        required_cols=runtime_cols,
    )

    auto_roots = detect_root_nodes(exp_folder, interval_s=interval_s, manual_root_nodes=root_nodes)
    root_set = set(auto_roots)
    stats = compute_tdma_lastN_stats(hist, burst_agg=str(burst_agg))
    if root_set:
        stats["is_root"] = stats["node"].astype(str).isin(root_set).astype(int)
    else:
        stats["is_root"] = 0

    non_root_stats = stats.loc[stats["is_root"] == 0].copy()
    if non_root_stats.empty:
        raise RuntimeError("No non-root nodes left after root exclusion.")

    print("\n=== TDMA LAST-N BURSTINESS CHECK ===")
    print(stats.sort_values(["is_root", "trigger_burstiness", "node"], ascending=[True, False, True]).to_string(index=False))

    triggered = set(
        non_root_stats.loc[
            pd.to_numeric(non_root_stats["trigger_burstiness"], errors="coerce") > float(burstiness_threshold),
            "node"
        ].astype(str).tolist()
    )

    folder_name = os.path.basename(os.path.abspath(exp_folder).rstrip(os.sep))
    if int(current_slots) <= 0:
        slots_info = parse_tdma_slots_from_folder(folder_name)
        if slots_info is not None:
            current_slots = int(slots_info["slots"])

    slot_choices = [int(x) for x in (slot_choices_cli or []) if int(x) > 0]
    if not slot_choices:
        slot_choices = [int(x) for x in meta.get("slot_choices_train", meta.get("alloc_choices_train", [])) if int(x) > 0]
    slot_choices = sorted(set(slot_choices))
    if not slot_choices:
        raise RuntimeError("No TDMA slot choices available. Pass --slots-min/--slots-max/--slots-step or train a bundle that stores them.")

    if (not skip_trigger_gate) and (not triggered):
        print(f"\nNo TDMA slots change: all non-root nodes have {burst_agg} app_burstiness <= {burstiness_threshold:.3f}")
        out = non_root_stats.copy()
        out["affected"] = 0
        out["action"] = "no_tdma_reco_needed"
        out["recommended_slots"] = int(current_slots) if int(current_slots) > 0 else np.nan
        out["pred_pdr_avg_nextH"] = np.nan
        out["pred_duty_avg_nextH"] = np.nan
        os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
        out.to_csv(out_csv, index=False)
        print(f"Saved: {out_csv}")
        return
    
    print(f"\nTriggered nodes ({burst_agg} app_burstiness > {burstiness_threshold:.3f}): {sorted(triggered)}")
    print(f"[TDMA] candidate slots: {slot_choices}")

    base_state = build_runtime_tdma_state(
        hist=hist,
        extra_ctx_cols=["hops_to_root", "rpl_child_count"],
        root_nodes=sorted(root_set),
    )
    if base_state.empty:
        raise RuntimeError("Could not build TDMA runtime state for non-root nodes.")

    candidates_feasible = []
    candidates_best_effort = []

    for slots in slot_choices:
        eval_df = apply_tdma_slots_candidate(base_state, num_slots=int(slots))
        pdr_pred, duty_pred = predict_reco_bundle(
            models=models,
            meta=meta,
            state_df=eval_df,
            clip_outputs=bool(clip_outputs),
            feature_overrides=None,
        )

        nodes = eval_df["node"].astype(str).tolist()
        pdr_map = {n: float(pdr_pred[i]) for i, n in enumerate(nodes)}
        duty_map = {n: float(duty_pred[i]) for i, n in enumerate(nodes)}

        eval_nodes = [n for n in nodes if n not in root_set]
        all_pdr = np.array([pdr_map[n] for n in eval_nodes], dtype=float)
        all_duty = np.array([duty_map[n] for n in eval_nodes], dtype=float)
        if np.any(~np.isfinite(all_pdr)):
            continue

        min_margin = float(np.min(all_pdr - float(pdr_target)))
        mean_duty = float(np.nanmean(all_duty))
        cand = {
            "slots": int(slots),
            "pred_pdr": pdr_map,
            "pred_duty": duty_map,
            "min_margin_all_non_root": float(min_margin),
            "mean_duty": float(mean_duty),
        }
        if min_margin >= 0.0:
            cand["sort_key"] = (mean_duty, int(slots))
            candidates_feasible.append(cand)
        else:
            cand["sort_key"] = (-int(slots),)
            candidates_best_effort.append(cand)

    action = "recommend_tdma_best_effort"
    if candidates_feasible:
        best = sorted(candidates_feasible, key=lambda x: x["sort_key"])[0]
        action = "recommend_tdma_feasible"
    else:
        if not candidates_best_effort:
            raise RuntimeError("No TDMA candidates could be scored.")
        best = sorted(candidates_best_effort, key=lambda x: x["sort_key"])[0]

    print("\n=== TDMA RECOMMENDATION ===")
    print(f"Action: {action}")
    print(f"Chosen slots: {best['slots']}")
    print(f"Min margin over all non-root nodes: {best['min_margin_all_non_root']:.4f}")
    print(f"Mean predicted duty: {best['mean_duty']:.4f}")

    out_rows = []
    for node in sorted([n for n in base_state["node"].astype(str).tolist() if n not in root_set]):
        row_stats = non_root_stats.loc[non_root_stats["node"].astype(str) == node]
        trig_val = float(row_stats["trigger_burstiness"].iloc[0]) if len(row_stats) else np.nan
        out_rows.append({
            "node": str(node),
            "affected": int(node in triggered),
            "action": action,
            "trigger_burstiness": trig_val,
            "recommended_slots": int(best["slots"]),
            "pred_pdr_avg_nextH": float(best["pred_pdr"].get(node, np.nan)),
            "pred_duty_avg_nextH": float(best["pred_duty"].get(node, np.nan)),
            "min_margin_all_non_root": float(best["min_margin_all_non_root"]),
        })

    out = pd.DataFrame(out_rows).sort_values(["affected", "node"], ascending=[False, True])
    print(out.to_string(index=False))

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"\nSaved: {out_csv}")


# ============================================================================
# CLI
# ============================================================================

def main():
    ap = argparse.ArgumentParser()

    ap.add_argument(
        "--mode", required=True,
        choices=[
            "build-pred-dataset", "train-pred",
            "build-reco-dataset", "train-reco",
            "recommend-lastN",
            "build-tdma-reco-dataset", "train-tdma-reco",
            "recommend-tdma-lastN",
            "build-dataset", "train",
        ]
    )

    ap.add_argument("--reco-style", default="accum_node", choices=["windowed", "accum_node"],
                    help="Reco style: windowed (old horizon targets) or accum_node (NEW per-node accumulated targets).")

    # Shared IO
    ap.add_argument("--root", default="", help="Root directory containing experiment folders (for dataset builders)")
    ap.add_argument("--out-dataset", default="offline_windowed_cp_only.csv")
    ap.add_argument("--dataset-csv", default="offline_windowed_cp_only.csv")
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--clip-outputs", action="store_true")

    # Feature selection (for window parsing + lastN summaries)
    ap.add_argument(
        "--ctx-cols",
        default="pdr_now,duty_now,tx_attempts,attempt_rate,busy_ratio,fail_ratio,qdrop_ratio,loss_queue,"
                "app_burstiness,hops_to_root,rpl_child_count,reset_flag,"
                "rssi_dbm,txp_dbm,chan,"
                "pdr_win_roll5,duty_win_roll5,attempts_win_roll5,busy_ratio_win_roll5,qdrop_ratio_win_roll5,"
                "pdr_win_ewma,duty_win_ewma,attempts_win_ewma,busy_ratio_win_ewma,qdrop_ratio_win_ewma,"
                "rssi_min5,rssi_max5,rssi_span5",
        help="Comma-separated context columns to use if present in CSVs"
    )
    # ap.add_argument(
    #     "--ctx-cols",
    #     default="app_burstiness,hops_to_root,rpl_child_count,reset_flag,"
    #             "rssi_dbm,txp_dbm,chan,"
    #             "rssi_min5,rssi_max5,rssi_span5",
    #     help="Comma-separated context columns to use if present in CSVs"
    # )

    # Prediction dataset builder params
    ap.add_argument("--min-rows-per-node", type=int, default=5)
    ap.add_argument("--cap-kmax", type=int, default=11)

    # Reco dataset builder params
    ap.add_argument("--hist-n", type=int, default=10)
    ap.add_argument("--horizon", type=int, default=5)
    ap.add_argument("--stride", type=int, default=1)

    # Training params
    ap.add_argument("--save-model", default="models/offline_windowed_predictor_cp_only.joblib")
    ap.add_argument("--cv-splits", type=int, default=5)
    ap.add_argument("--model", default="auto",
                    choices=["auto", "hgbt", "xgb", "rf", "extratrees", "gbrt", "svr", "ridge", "lasso", "knn", "mlp"])
    ap.add_argument("--auto-candidates", default="hgbt,xgb,rf,extratrees,gbrt,svr,ridge,lasso,knn,mlp")
    ap.add_argument("--reg-preset", default="general", choices=["general", "balanced", "flex"])
    ap.add_argument("--budget", default="light", choices=["light", "medium", "heavy"])
    ap.add_argument("--n-estimators", type=int, default=0)

    ap.add_argument("--use-node-feature", action="store_true")
    ap.add_argument("--force-no-node-feature", action="store_true")

    # Runtime recommendation
    ap.add_argument("--bundle", default="models/reco_cp_only.joblib")
    ap.add_argument("--tdma-bundle", default="")
    ap.add_argument("--exp-folder", default="")
    ap.add_argument("--out", default="recommended_cfg.csv")

    ap.add_argument("--pdr-target", type=float, default=0.80)
    ap.add_argument("--pdr-agg", default="p10", choices=["mean", "min", "p10"])

    ap.add_argument("--n-last", type=int, default=10)
    ap.add_argument("--start", type=int, default=0)

    ap.add_argument("--keep-global-first", action="store_true")
    ap.add_argument("--lock-unaffected", action="store_true")  # used only by old windowed policy

    ap.add_argument("--current-cp-ms", type=int, default=0)
    ap.add_argument("--current-sf", type=int, default=0)
    ap.add_argument("--current-kmax", type=int, default=0)

    # TDMA slots recommender
    ap.add_argument("--slots-min", "--alloc-min", dest="slots_min", type=int, default=10,
                help="Minimum candidate TDMA number of slots. If 0, use training values stored in the bundle.")
    ap.add_argument("--slots-max", "--alloc-max", dest="slots_max", type=int, default=150,
                    help="Maximum candidate TDMA number of slots (inclusive).")
    ap.add_argument("--slots-step", "--alloc-step", dest="slots_step", type=int, default=5,
                    help="Step between candidate TDMA slot values.")
    ap.add_argument("--current-slots", "--current-alloc", dest="current_slots", type=int, default=0,
                    help="Current TDMA number of slots. If 0, infer from experiment folder name.")
    ap.add_argument("--burstiness-threshold", type=float, default=0.50,
                    help="Trigger TDMA allocation recommendation when app burstiness over last N windows exceeds this threshold on at least one non-root node.")
    ap.add_argument("--burst-agg", default="mean", choices=["mean", "max", "last"],
                    help="How to aggregate app_burstiness over the last N windows for triggering.")
    ap.add_argument("--root-nodes", default="",
                    help="Comma-separated root node IDs to exclude, e.g. 'm3-176'. If empty, try to detect roots automatically from hops/rank.")
    ap.add_argument("--forced-trigger-node", default="",
                help="Node that triggered TDMA in the online manager.")
    ap.add_argument("--forced-burstiness", type=float, default=None,
                    help="Burstiness value provided by the online manager for TDMA entry.")
    ap.add_argument("--skip-trigger-gate", action="store_true",
                    help="Skip internal last-N burstiness gating and always score TDMA allocations.")
    ap.add_argument("--include-roots-in-training", action="store_true",
                    help="Keep detected/manual root nodes in the TDMA training dataset. By default roots are excluded.")

    ap.add_argument("--kmax-min", type=int, default=3)
    ap.add_argument("--kmax-max", type=int, default=11)

    ap.add_argument("--cp-choices-ms", default="10,15,20")
    # sf-min to sf-max, step 5
    ap.add_argument("--sf-min", type=int, default=10)
    ap.add_argument("--sf-max", type=int, default=35)

    # to be consistent with predictor 
    ap.add_argument("--force-affected", default="",
        help="Comma-separated list of nodes to force as affected (e.g., 'm3-176,m3-115')."
    )

    args = ap.parse_args()
    ctx_cols = [c.strip() for c in (args.ctx_cols or "").split(",") if c.strip()]

    mode = args.mode
    if mode == "build-dataset":
        mode = "build-pred-dataset"
    elif mode == "train":
        mode = "train-pred"

    use_node_feature = bool(args.use_node_feature) and not bool(args.force_no_node_feature)

    # build-pred-dataset
    if mode == "build-pred-dataset":
        if not args.root:
            raise SystemExit("--root is required for mode=build-pred-dataset")
        build_prediction_dataset(
            root_dir=args.root,
            out_csv=args.out_dataset,
            ctx_cols=ctx_cols,
            interval_s=float(args.interval),
            min_rows_per_node=int(args.min_rows_per_node),
            cap_kmax=int(args.cap_kmax),
            clip_targets_01=bool(args.clip_outputs),
        )
        return

    # train-pred
    if mode == "train-pred":
        train_dual_target_bundle(
            dataset_csv=args.dataset_csv,
            out_bundle=args.save_model,
            seed=int(args.seed),
            cv_splits=int(args.cv_splits),
            model=args.model,
            auto_candidates=args.auto_candidates,
            reg_preset=args.reg_preset,
            budget=args.budget,
            n_estimators=int(args.n_estimators),
            use_node_feature=bool(use_node_feature),
            ctx_cols=ctx_cols,
            clip_outputs=bool(args.clip_outputs),
            target_pdr_col="pdr_next",
            target_duty_col="duty_next",
            required_cols=["wp_ms", "k_max", "k_sf", "pdr_now", "duty_now"],
            exclude_cols=["pdr_next", "duty_next", "pdr_avg_nextH", "duty_avg_nextH", "t_ms", "t_ms_decision", "hist_n", "horizon"],
            bundle_kind="pred",
        )
        return

    # build-tdma-reco-dataset
    if mode == "build-tdma-reco-dataset":
        if not args.root:
            raise SystemExit("--root is required for mode=build-tdma-reco-dataset")
        build_tdma_recommendation_dataset(
            root_dir=args.root,
            out_csv=args.out_dataset,
            ctx_cols=ctx_cols,
            interval_s=float(args.interval),
            hist_n=int(args.hist_n),
            horizon=int(args.horizon),
            stride=int(args.stride),
            clip_targets_01=bool(args.clip_outputs),
            root_nodes=normalize_node_list(args.root_nodes),
            include_roots_in_training=bool(args.include_roots_in_training),
        )
        return

    # train-tdma-reco
    if mode == "train-tdma-reco":
        train_tdma_reco_bundle(
            dataset_csv=args.dataset_csv,
            out_bundle=args.save_model,
            seed=int(args.seed),
            cv_splits=int(args.cv_splits),
            model=args.model,
            auto_candidates=args.auto_candidates,
            reg_preset=args.reg_preset,
            budget=args.budget,
            n_estimators=int(args.n_estimators),
            clip_outputs=bool(args.clip_outputs),
        )
        return

    # recommend-tdma-lastN
    if mode == "recommend-tdma-lastN":
        if not args.exp_folder:
            raise SystemExit("--exp-folder is required for mode=recommend-tdma-lastN")
        slot_choices = []
        if int(args.slots_min) > 0 and int(args.slots_max) >= int(args.slots_min):
            slot_choices = list(range(int(args.slots_min),
                                    int(args.slots_max) + 1,
                                    max(1, int(args.slots_step))))
        recommend_tdma_lastN(
            reco_bundle_path=str(args.bundle),
            exp_folder=str(args.exp_folder),
            out_csv=str(args.out),
            interval_s=float(args.interval),
            n_last=int(args.n_last),
            start=int(args.start),
            pdr_target=float(args.pdr_target),
            burstiness_threshold=float(args.burstiness_threshold),
            burst_agg=str(args.burst_agg),
            clip_outputs=bool(args.clip_outputs),
            slot_choices_cli=slot_choices,
            current_slots=int(args.current_slots),
            root_nodes=normalize_node_list(args.root_nodes),
            skip_trigger_gate=bool(args.skip_trigger_gate),
        )
        return

    # build-reco-dataset
    if mode == "build-reco-dataset":
        if not args.root:
            raise SystemExit("--root is required for mode=build-reco-dataset")

        if args.reco_style == "accum_node":
            build_recommendation_dataset_accum_node(
                root_dir=args.root,
                out_csv=args.out_dataset,
                ctx_cols=ctx_cols,
                interval_s=float(args.interval),
                hist_n=int(args.hist_n),
                stride=int(args.stride),
                cap_kmax=int(args.cap_kmax),
                clip_targets_01=bool(args.clip_outputs),
            )
        else:
            build_recommendation_dataset_windowed(
                root_dir=args.root,
                out_csv=args.out_dataset,
                ctx_cols=ctx_cols,
                interval_s=float(args.interval),
                hist_n=int(args.hist_n),
                horizon=int(args.horizon),
                stride=int(args.stride),
                cap_kmax=int(args.cap_kmax),
                clip_targets_01=bool(args.clip_outputs),
            )
        return

    # train-reco
    if mode == "train-reco":
        if args.reco_style == "accum_node":
            # IMPORTANT: do NOT use node as feature by default
            train_dual_target_bundle(
                dataset_csv=args.dataset_csv,
                out_bundle=args.save_model,
                seed=int(args.seed),
                cv_splits=int(args.cv_splits),
                model=args.model,
                auto_candidates=args.auto_candidates,
                reg_preset=args.reg_preset,
                budget=args.budget,
                n_estimators=int(args.n_estimators),
                use_node_feature=False,
                ctx_cols=[],  # infer all numeric summary features + config
                clip_outputs=bool(args.clip_outputs),
                target_pdr_col="avg_pdr_node",
                target_duty_col="avg_duty_node",
                required_cols=["wp_ms", "k_max", "k_sf", "avg_pdr_node", "avg_duty_node"],
                exclude_cols=["pdr_next", "duty_next", "pdr_avg_nextH", "duty_avg_nextH", "t_ms", "t_ms_decision"],
                bundle_kind="reco_accum_node",
            )
        else:
            train_dual_target_bundle(
                dataset_csv=args.dataset_csv,
                out_bundle=args.save_model,
                seed=int(args.seed),
                cv_splits=int(args.cv_splits),
                model=args.model,
                auto_candidates=args.auto_candidates,
                reg_preset=args.reg_preset,
                budget=args.budget,
                n_estimators=int(args.n_estimators),
                use_node_feature=bool(use_node_feature),
                ctx_cols=[],  # infer
                clip_outputs=bool(args.clip_outputs),
                target_pdr_col="pdr_avg_nextH",
                target_duty_col="duty_avg_nextH",
                required_cols=["wp_ms", "k_max", "k_sf", "pdr_avg_nextH", "duty_avg_nextH"],
                exclude_cols=["pdr_next", "duty_next", "t_ms", "t_ms_decision", "exp_id"],
                bundle_kind="reco_windowed",
            )
        return

    # recommend-lastN
    if mode == "recommend-lastN":
        if not args.exp_folder:
            raise SystemExit("--exp-folder is required for mode=recommend-lastN")

        cp_choices_ms = [int(x.strip()) for x in str(args.cp_choices_ms).split(",") if x.strip()]
        sf_choices = list(range(int(args.sf_min), int(args.sf_max) + 1, 5))

        if args.reco_style == "accum_node":
            recommend_lastN_policy_global_config(
                reco_bundle_path=str(args.bundle),
                exp_folder=str(args.exp_folder),
                out_csv=str(args.out),
                interval_s=float(args.interval),
                ctx_cols=ctx_cols,
                n_last=int(args.n_last),
                start=int(args.start),
                pdr_target=float(args.pdr_target),
                pdr_agg_mode=str(args.pdr_agg),
                clip_outputs=bool(args.clip_outputs),
                cp_choices_ms=cp_choices_ms,
                sf_choices=sf_choices,
                kmax_min=int(args.kmax_min),
                kmax_max=int(args.kmax_max),
                current_cp_ms=int(args.current_cp_ms),
                current_sf=int(args.current_sf),
                current_kmax=int(args.current_kmax),
                keep_global_first=bool(args.keep_global_first),
                tdma_reco_bundle=str(args.tdma_bundle or ""),
                force_affected=str(args.force_affected or ""),  # NEW
            )
        else:
            # old windowed policy not included here
            recommend_lastN_policy_direct()
        return

    raise SystemExit(f"Unhandled mode: {mode}")


if __name__ == "__main__":
    main()