
#!/usr/bin/env python3

import argparse
import os
import re
import time
from typing import Dict, List, Optional, Tuple

import joblib
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import (
    ExtraTreesRegressor,
    GradientBoostingRegressor,
    HistGradientBoostingRegressor,
    RandomForestRegressor,
)
from sklearn.impute import SimpleImputer
from sklearn.inspection import permutation_importance
from sklearn.linear_model import Lasso, Ridge
from sklearn.metrics import mean_absolute_error, mean_squared_error, r2_score
from sklearn.model_selection import GroupKFold
from sklearn.neighbors import KNeighborsRegressor
from sklearn.neural_network import MLPRegressor
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler
from sklearn.svm import SVR

try:
    from xgboost import XGBRegressor
except Exception:
    XGBRegressor = None


# -----------------------------
# Feature helpers
# -----------------------------
FORBIDDEN_PREDICT_COLS = {
    "slot_count",
    "alloc_sender_num",
    "max_alloc_sender_num",
    "burst_pkts",
}

DEFAULT_CTX_COLS = (
    "pdr_now,duty_now,attempt_rate,tx_attempts,busy_ratio,fail_ratio,loss_queue,"
    "qdrop_ratio,"
    "rssi_dbm,txp_dbm,chan,hops_to_root,rpl_child_count,"
    "reset_flag,"
    "pdr_win_roll,duty_win_roll,attempts_win_roll,busy_ratio_win_roll,qdrop_ratio_win_roll,"
    "pdr_win_ewma,duty_win_ewma,attempts_win_ewma,busy_ratio_win_ewma,qdrop_ratio_win_ewma,"
    "rssi_min,rssi_max,rssi_span,"
    "app_burstiness,mac_burstiness"
)


def resolve_ctx_cols(ctx_cols: List[str], burstiness_col: str) -> List[str]:
    cols = [str(c).strip() for c in ctx_cols if str(c).strip()]

    # remove forbidden scenario-descriptor inputs from predictive feature list
    cols = [c for c in cols if c not in FORBIDDEN_PREDICT_COLS]

    # keep only the chosen observed burstiness signal
    cols = [c for c in cols if c not in {"app_burstiness", "mac_burstiness"}]
    if burstiness_col in {"app_burstiness", "mac_burstiness"}:
        cols.append(burstiness_col)

    # stable order, unique
    out = []
    seen = set()
    for c in cols:
        if c not in seen:
            out.append(c)
            seen.add(c)
    return out




def get_base_num_for_feature_mode(df: pd.DataFrame, feature_mode: str) -> List[str]:
    mode = (feature_mode or "config-based").lower().strip()

    if mode == "config-blind":
        return []

    if mode == "config-based":
        base_num = ["wp_ms", "k_max", "k_sf"]
        for extra in ["cp_duration_us", "cp_max_us", "sf_us", "sf_div_cpmax", "cpmax_div_sf"]:
            if extra in df.columns:
                base_num.append(extra)
        return base_num

    raise ValueError(f"Unknown feature_mode: {feature_mode}")


def get_feature_names_from_pipeline(pipe: Pipeline) -> List[str]:
    prep = pipe.named_steps["prep"]
    try:
        names = prep.get_feature_names_out()
        return [str(n) for n in names]
    except Exception:
        names = []
        for name, trans, cols in prep.transformers_:
            if name == "remainder" and trans == "drop":
                continue
            if hasattr(trans, "named_steps") and "ohe" in trans.named_steps:
                ohe = trans.named_steps["ohe"]
                try:
                    ohe_names = ohe.get_feature_names_out(cols)
                    names.extend([str(n) for n in ohe_names])
                except Exception:
                    names.extend([f"{name}__{c}" for c in cols])
            else:
                names.extend([f"{name}__{c}" for c in cols])
        return names


def plot_importance_barh(
    names: List[str],
    values: np.ndarray,
    out_png: str,
    top_k: int = 25,
    title: str = "",
):
    v = np.asarray(values, dtype=float)
    mask = np.isfinite(v)
    names = [n for n, m in zip(names, mask) if m]
    v = v[mask]
    if v.size == 0:
        print(f"[importance] no finite importances for {out_png}")
        return

    idx = np.argsort(np.abs(v))[::-1][:top_k]
    names_k = [names[i] for i in idx][::-1]
    v_k = v[idx][::-1]

    plt.figure()
    plt.barh(range(len(v_k)), v_k)
    plt.yticks(range(len(v_k)), names_k)
    plt.title(title)
    plt.tight_layout()
    plt.savefig(out_png, dpi=200)
    plt.close()
    print(f"[importance] saved: {out_png}")


def maybe_tree_importance(pipe: Pipeline) -> Optional[np.ndarray]:
    est = pipe.named_steps["model"]
    fi = getattr(est, "feature_importances_", None)
    if fi is None:
        return None
    return np.asarray(fi, dtype=float)


def compute_permutation_importance(
    pipe: Pipeline,
    X: pd.DataFrame,
    y: pd.Series,
    n_repeats: int,
    seed: int,
    scoring: str,
):
    r = permutation_importance(
        pipe,
        X,
        y,
        n_repeats=n_repeats,
        random_state=seed,
        scoring=scoring,
        n_jobs=-1,
    )
    return r.importances_mean, r.importances_std


# -----------------------------
# Utils
# -----------------------------
def safe_div(a, b):
    a = np.asarray(a, dtype=float)
    b = np.asarray(b, dtype=float)
    out = np.full_like(a, np.nan, dtype=float)
    m = b != 0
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
        "RMSE": float(mean_squared_error(y_true, y_pred) ** 0.5),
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


# -----------------------------
# Folder parsing (periodic + burst)
# -----------------------------
SCEN_CP_RE = re.compile(
    r"CP(?P<cp>\d+)_MAX(?P<mx>\d+)_SF(?P<sf>\d+)_(?P<exp>\d+)$",
    re.IGNORECASE,
)

SCEN_BURST_RE = re.compile(
    r"BURST__CP(?P<cp>\d+)_MAX(?P<mx>\d+)_SF(?P<sf>\d+)"
    r"_SLOTS(?P<slots>\d+)_ALLOC(?P<alloc>\d+)_BPKTS(?P<bpkts>\d+)"
    r"_(?P<exp>\d+)$",
    re.IGNORECASE,
)


def parse_scenario_folder(name: str) -> Optional[Dict[str, object]]:
    s = os.path.basename(str(name).rstrip(os.sep))

    m = SCEN_BURST_RE.search(s)
    if m:
        g = {k: int(v) for k, v in m.groupdict().items()}
        return {
            "scenario_type": "burst",
            "cp_us": g["cp"],
            "max_us": g["mx"],
            "sf_us": g["sf"],
            "slot_count": g["slots"],
            "alloc_sender_num": g["alloc"],
            "burst_pkts": g["bpkts"],
            "exp_id": g["exp"],
        }

    m = SCEN_CP_RE.search(s)
    if m:
        g = {k: int(v) for k, v in m.groupdict().items()}
        return {
            "scenario_type": "periodic",
            "cp_us": g["cp"],
            "max_us": g["mx"],
            "sf_us": g["sf"],
            "slot_count": 0,
            "alloc_sender_num": 0,
            "burst_pkts": 0,
            "exp_id": g["exp"],
        }

    return None


def infer_case_meta_from_overall_summary(path: str) -> Optional[Dict[str, int]]:
    if not os.path.exists(path):
        return None

    try:
        odf = pd.read_csv(path).replace([np.inf, -np.inf], np.nan)
    except Exception:
        return None

    if {"metric", "value"}.issubset(odf.columns):
        kv = {}
        for _, r in odf.iterrows():
            kv[str(r["metric"]).strip()] = r["value"]

        def kv_int(*names, default=None):
            for n in names:
                if n in kv and pd.notna(kv[n]):
                    try:
                        return int(float(kv[n]))
                    except Exception:
                        pass
            return default

        case_name = str(kv.get("case_name", "")).strip()
        parsed = parse_scenario_folder(case_name) or {}

        return {
            "cp_us": kv_int("cp_duration_us", "CP_DURATION_US", default=parsed.get("cp_us")),
            "max_us": kv_int("cp_duration_max_us", "cp_max_us", "CP_DURATION_MAX_US",
                             default=parsed.get("max_us")),
            "sf_us": kv_int("superframe_duration_us", "sf_us", "SUPERFRAME_US",
                            default=parsed.get("sf_us")),
            "exp_id": parsed.get("exp_id"),
        }

    return None
# -----------------------------
# Delta derivation
# -----------------------------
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
    "d_tx_qdrop": [
        "d_tx_qdrop",
        "tx_queue_drop_delta",
        "tx_qdrop_delta",
        "delta_tx_qdrop",
        "delta_tx_queue_drop",
    ],
    "d_wake_ms": ["d_wake_ms", "wake_ms_delta", "delta_wake_ms"],
    "d_total_ms": ["d_total_ms", "total_ms_delta", "delta_total_ms"],
}


def _pick(df: pd.DataFrame, names: List[str]) -> Optional[str]:
    for n in names:
        if n in df.columns:
            return n
    return None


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


def ensure_window_metrics(df: pd.DataFrame, interval_s: float) -> pd.DataFrame:
    df = df.copy()
    if "node" not in df.columns:
        raise ValueError("Missing 'node'")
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

        if "busy_ratio_win" in df.columns:
            df["busy_ratio"] = pd.to_numeric(df["busy_ratio_win"], errors="coerce")
        else:
            df["busy_ratio"] = np.nan

        if "fail_ratio_win" in df.columns:
            df["fail_ratio"] = pd.to_numeric(df["fail_ratio_win"], errors="coerce")
        else:
            df["fail_ratio"] = np.nan

        if "qdrop_ratio_win" in df.columns:
            df["qdrop_ratio"] = pd.to_numeric(df["qdrop_ratio_win"], errors="coerce")
        else:
            df["qdrop_ratio"] = np.nan

        if "loss_queue_win" in df.columns:
            df["loss_queue"] = pd.to_numeric(df["loss_queue_win"], errors="coerce")
        else:
            df["loss_queue"] = np.nan

        if "attempt_rate_win" in df.columns:
            df["attempt_rate"] = pd.to_numeric(df["attempt_rate_win"], errors="coerce")
        else:
            df["attempt_rate"] = safe_div(df["tx_attempts"].values, rate_den_s)

        if "reset_flag" in df.columns:
            df["reset_flag"] = (
                pd.to_numeric(df["reset_flag"], errors="coerce").fillna(0).astype(int)
            )
        else:
            df["reset_flag"] = 0

        return df

    d_cols = {k: _pick(df, v) for k, v in DELTA_CANDS.items()}
    have_any_delta = any(d_cols.values())

    def col_to_num(c):
        return pd.to_numeric(df[c], errors="coerce") if c in df.columns else pd.Series(np.nan, index=df.index)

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

    reset_flag = (
        (d_tx_success.isna() & d_tx_fail.isna() & d_tx_busy.isna() & d_tx_qdrop.isna())
        .astype(int)
    )
    df["reset_flag"] = reset_flag.values

    tx_attempts = (d_tx_success.fillna(0) + d_tx_fail.fillna(0) + d_tx_busy.fillna(0)).astype(float)
    denom_pdr = (tx_attempts + d_tx_qdrop.fillna(0)).astype(float)

    pdr_now = safe_div(d_tx_success.fillna(0).values, denom_pdr.values)
    loss_queue = safe_div(d_tx_qdrop.fillna(0).values, denom_pdr.values)
    duty_now = safe_div(d_wake_ms.fillna(0).values, d_total_ms.values)

    attempt_rate = safe_div(tx_attempts.values, rate_den_s)
    busy_ratio = safe_div(d_tx_busy.fillna(0).values, tx_attempts.values)
    fail_ratio = safe_div(d_tx_fail.fillna(0).values, tx_attempts.values)

    df["pdr_now"] = pdr_now
    df["duty_now"] = duty_now
    df["tx_attempts"] = tx_attempts.values
    df["attempt_rate"] = attempt_rate
    df["busy_ratio"] = busy_ratio
    df["fail_ratio"] = fail_ratio
    df["loss_queue"] = loss_queue

    return df


# -----------------------------
# Dataset discovery/build
# -----------------------------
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


def build_windowed_dataset_mix(
    root_dirs: List[str],
    out_csv: str,
    ctx_cols: List[str],
    interval_s: float,
    min_rows_per_node: int = 5,
    cap_kmax: int = 11,
    clip_targets_01: bool = False,
) -> None:
    if isinstance(root_dirs, str):
        root_dirs = [root_dirs]

    all_exp_dirs = []
    norm_roots = []

    for root_dir in root_dirs:
        root_dir = os.path.abspath(root_dir)
        if not os.path.isdir(root_dir):
            raise ValueError(f"Not a directory: {root_dir}")
        norm_roots.append(root_dir)
        all_exp_dirs.extend(find_leaf_experiment_dirs(root_dir))

    exp_dirs = sorted(set(all_exp_dirs))

    print(f"[build-dataset] roots={norm_roots}")
    print(f"[build-dataset] found {len(exp_dirs)} leaf experiment folders")

    rows = []

    for exp_path in exp_dirs:
        folder_name = os.path.basename(exp_path.rstrip(os.sep))

        cfg = parse_scenario_folder(folder_name)
        if cfg is None:
            cfg = infer_case_meta_from_overall_summary(
                os.path.join(exp_path, "overall_summary.csv")
            )

        if cfg is None:
            print(f"[skip][cfg] {exp_path}")
            continue

        cp_us = cfg["cp_us"]
        max_us = cfg["max_us"]
        sf_us = cfg["sf_us"]
        exp_id = cfg.get("exp_id")

        wp_ms = float(cp_us) / 1000.0
        k_max_case = float(max_us) / float(cp_us) if cp_us > 0 else np.nan
        k_sf_case = float(sf_us) / float(cp_us) if cp_us > 0 else np.nan
        if np.isfinite(k_max_case):
            k_max_case = float(min(k_max_case, cap_kmax))

        node_files = sorted(
            [f for f in os.listdir(exp_path) if re.match(r"m3-\d+\.csv$", f)]
        )
        if not node_files:
            continue

        for nf in node_files:
            p = os.path.join(exp_path, nf)
            try:
                df = pd.read_csv(p).replace([np.inf, -np.inf], np.nan)
            except Exception as e:
                print(f"[skip][read] {p}: {e}")
                continue

            if df.empty:
                continue

            if "node" not in df.columns:
                df["node"] = os.path.splitext(nf)[0]
            df["node"] = df["node"].astype(str)

            if "t_ms" not in df.columns:
                df["t_ms"] = np.arange(len(df), dtype=float) * float(interval_s) * 1000.0
            df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")

            try:
                df = ensure_window_metrics(df, interval_s=interval_s)
                df = apply_feature_aliases(df)
            except Exception as e:
                print(f"[skip][metrics] {p}: {type(e).__name__}: {e}")
                continue

            keep = [
                "node", "t_ms",
                "pdr_now", "duty_now",
                "tx_attempts", "attempt_rate",
                "busy_ratio", "fail_ratio",
                "loss_queue", "qdrop_ratio",
                "reset_flag",
            ]
            for c in ctx_cols:
                if c in df.columns and c not in keep:
                    keep.append(c)

            df = df[[c for c in keep if c in df.columns]].copy()
            for c in df.columns:
                if c != "node":
                    df[c] = pd.to_numeric(df[c], errors="coerce")

            df = df.sort_values(["node", "t_ms"]).copy()

            df["case_folder"] = folder_name
            df["case_id"] = df["case_folder"].astype(str)
            if exp_id is not None:
                df["exp_id"] = int(exp_id)

            df["wp_ms"] = float(wp_ms)
            df["k_sf"] = float(k_sf_case)
            df["k_max"] = float(k_max_case)

            df["cp_duration_us"] = float(cp_us)
            df["cp_max_us"] = float(max_us)
            df["sf_us"] = float(sf_us)
            df["sf_div_cpmax"] = safe_div(df["sf_us"].values, df["cp_max_us"].values)
            df["cpmax_div_sf"] = safe_div(df["cp_max_us"].values, df["sf_us"].values)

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
        raise RuntimeError("No usable data found under the provided roots.")

    out = pd.concat(rows, ignore_index=True)
    out = out.drop_duplicates(subset=["case_id", "node", "t_ms"], keep="first").reset_index(drop=True)

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)

    print(f"[build-dataset] wrote: {out_csv}")
    print(
        f"  rows={len(out)} "
        f"case_id={out['case_id'].nunique()} "
        f"cases={out['case_folder'].nunique()} "
        f"nodes={out['node'].nunique()}"
    )

# -----------------------------
# Models
# -----------------------------
def _xgb_tree_method() -> str:
    has_gpu = bool(os.environ.get("COLAB_GPU")) or os.path.exists("/proc/driver/nvidia/version")
    return "gpu_hist" if has_gpu else "hist"


def make_regressor(
    model_name: str,
    seed: int,
    reg_preset: str,
    budget: str,
    n_estimators_override: Optional[int],
):
    name = model_name.lower().strip()
    preset = (reg_preset or "general").lower().strip()
    budget = (budget or "light").lower().strip()

    if preset not in {"general", "balanced", "flex"}:
        preset = "general"
    if budget not in {"light", "medium", "heavy"}:
        budget = "light"

    budget_map = {
        "light": {"rf": 100, "et": 100, "gbrt": 150, "hgbt": 200, "xgb": 200},
        "medium": {"rf": 300, "et": 300, "gbrt": 350, "hgbt": 400, "xgb": 600},
        "heavy": {"rf": 900, "et": 900, "gbrt": 900, "hgbt": 600, "xgb": 1200},
    }

    rf_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["rf"]
    et_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["et"]
    gbrt_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["gbrt"]
    hgbt_iter = budget_map[budget]["hgbt"]
    xgb_trees = int(n_estimators_override) if n_estimators_override else budget_map[budget]["xgb"]

    if preset == "general":
        tree_depth = 12
        leaf = 10
        split = 20
        feat = 0.5
        subs = 0.7
        lr = 0.04
        l2 = 1.0
        hgb_leaf = 25
        gbr_leaf = 15
        svr_C = 3.0
        svr_eps = 0.03
        ridge_a = 10.0
        lasso_a = 5e-3
        knn_k = 45
        mlp_alpha = 1e-3
        xgb_depth = 4
        xgb_sub = 0.8
        xgb_col = 0.8
        xgb_l2 = 2.0
        xgb_child = 10.0
    elif preset == "balanced":
        tree_depth = 16
        leaf = 4
        split = 10
        feat = 0.7
        subs = 0.8
        lr = 0.05
        l2 = 0.5
        hgb_leaf = 15
        gbr_leaf = 8
        svr_C = 8.0
        svr_eps = 0.02
        ridge_a = 2.0
        lasso_a = 2e-3
        knn_k = 25
        mlp_alpha = 5e-4
        xgb_depth = 6
        xgb_sub = 0.9
        xgb_col = 0.9
        xgb_l2 = 1.0
        xgb_child = 5.0
    else:
        tree_depth = 22
        leaf = 2
        split = 4
        feat = 0.9
        subs = 0.95
        lr = 0.06
        l2 = 0.2
        hgb_leaf = 8
        gbr_leaf = 4
        svr_C = 15.0
        svr_eps = 0.015
        ridge_a = 1.0
        lasso_a = 1e-3
        knn_k = 15
        mlp_alpha = 1e-4
        xgb_depth = 8
        xgb_sub = 1.0
        xgb_col = 1.0
        xgb_l2 = 1.0
        xgb_child = 1.0

    if name == "rf":
        return RandomForestRegressor(
            n_estimators=rf_trees,
            max_depth=tree_depth,
            min_samples_leaf=leaf,
            min_samples_split=split,
            max_features=feat,
            bootstrap=True,
            max_samples=subs,
            n_jobs=-1,
            random_state=seed,
        )
    if name == "extratrees":
        return ExtraTreesRegressor(
            n_estimators=et_trees,
            max_depth=tree_depth,
            min_samples_leaf=max(2, leaf),
            min_samples_split=max(4, split // 2),
            max_features=feat,
            bootstrap=True,
            max_samples=subs,
            n_jobs=-1,
            random_state=seed,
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
            learning_rate=lr,
            n_estimators=gbrt_trees,
            max_depth=2 if preset == "general" else 3,
            subsample=0.8 if preset != "flex" else 1.0,
            min_samples_leaf=gbr_leaf,
            random_state=seed,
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
            activation="relu",
            alpha=mlp_alpha,
            learning_rate_init=5e-4 if preset == "general" else 1e-3,
            max_iter=max_iter,
            early_stopping=True,
            n_iter_no_change=30,
            random_state=seed,
        )
    if name == "xgb":
        if XGBRegressor is None:
            raise ValueError("xgboost is not installed/importable.")
        tm = _xgb_tree_method()
        has_gpu = tm == "gpu_hist"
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
    def fit(self, X, y=None):
        return self

    def transform(self, X):
        return X.toarray() if hasattr(X, "toarray") else X


def make_onehot(force_dense: bool):
    try:
        return OneHotEncoder(handle_unknown="ignore", sparse_output=not force_dense)
    except TypeError:
        return OneHotEncoder(handle_unknown="ignore", sparse=not force_dense)


def build_pipeline(
    model_name: str,
    seed: int,
    use_node_feature: bool,
    num_cols: List[str],
    reg_preset: str,
    budget: str,
    n_estimators_override: Optional[int],
) -> Pipeline:
    cat_cols = ["node"] if use_node_feature else []
    force_dense = needs_dense(model_name)

    num_steps = [("imputer", SimpleImputer(strategy="median"))]
    if needs_scaling(model_name):
        num_steps.append(("scaler", StandardScaler()))
    num_transformer = Pipeline(num_steps)

    transformers = [("num", num_transformer, num_cols)]
    if cat_cols:
        cat_transformer = Pipeline(
            [
                ("imputer", SimpleImputer(strategy="most_frequent")),
                ("ohe", make_onehot(force_dense=force_dense)),
            ]
        )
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



# -----------------------------
# Train bundle
# -----------------------------
def _train_models_from_df(
    df: pd.DataFrame,
    *,
    dataset_label: str,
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
    burstiness_col: str,
    feature_mode: str,
    clip_outputs: bool,
    plots_dir: str = "plots",
    imp_topk: int = 25,
    do_perm_importance: bool = False,
    perm_repeats: int = 5,
) -> None:
    t0 = time.perf_counter()

    df = df.copy().replace([np.inf, -np.inf], np.nan)

    required = [
        "case_id",
        "case_folder",
        "node",
        "pdr_now",
        "duty_now",
        "pdr_next",
        "duty_next",
    ]
    if str(feature_mode).lower() == "config-based":
        required += ["wp_ms", "k_max", "k_sf"]

    miss = [c for c in required if c not in df.columns]
    if miss:
        raise ValueError(f"Missing columns in dataset for {dataset_label}: {miss}")

    id_cols = {"case_id", "case_folder", "node"}
    for c in df.columns:
        if c not in id_cols:
            df[c] = pd.to_numeric(df[c], errors="coerce")

    resolved_ctx_cols = resolve_ctx_cols(ctx_cols, burstiness_col)
    base_num = get_base_num_for_feature_mode(df, feature_mode)

    ctx_used = [c for c in resolved_ctx_cols if c in df.columns and c not in FORBIDDEN_PREDICT_COLS]
    num_cols = base_num + ctx_used
    num_cols = [c for c in num_cols if df[c].notna().mean() >= 0.30]

    feat_cols = (["node"] if use_node_feature else []) + num_cols

    df = df.dropna(subset=["case_id", "node", "pdr_next", "duty_next"]).copy()
    X = df[feat_cols].copy()
    groups = df["case_id"].astype(str)

    n_groups = groups.nunique()
    n_splits = max(2, min(cv_splits, n_groups))
    tol = 0.05
    candidates = [m.strip() for m in auto_candidates.split(",") if m.strip()] if model == "auto" else [model]
    n_estimators_override = n_estimators if n_estimators and n_estimators > 0 else None

    def select_best(title: str, y: pd.Series) -> str:
        gkf = GroupKFold(n_splits=n_splits)
        rows = []
        for m in candidates:
            reps = []
            for tr, te in gkf.split(X, y, groups=groups):
                pipe = build_pipeline(
                    m,
                    seed,
                    use_node_feature,
                    num_cols,
                    reg_preset,
                    budget,
                    n_estimators_override,
                )
                pipe.fit(X.iloc[tr], y.iloc[tr])
                pred = pipe.predict(X.iloc[te])
                if clip_outputs:
                    pred = clip01(pred)
                reps.append(regression_report(y.iloc[te], pred, tol=tol))
            avg = {k: float(np.mean([r[k] for r in reps])) for k in reps[0].keys()}
            avg["model"] = m
            avg["cv_folds"] = n_splits
            rows.append(avg)
        dfm = (
            pd.DataFrame(rows)
            .sort_values(["MAE", "RMSE"], ascending=[True, True])
            .reset_index(drop=True)
        )
        show = ["model", "MAE", "RMSE", "R2", "P95_abs_error", "Pearson_r", f"Hit@{tol}", "cv_folds"]
        print(f"\n=== CV LEADERBOARD: {dataset_label} / {title} ===")
        print(dfm[show].to_string(index=False))
        return str(dfm.iloc[0]["model"])

    chosen = {}
    if model == "auto":
        chosen["pdr"] = select_best("pdr_next", df["pdr_next"].astype(float))
        chosen["duty"] = select_best("duty_next", df["duty_next"].astype(float))
    else:
        chosen["pdr"] = model
        chosen["duty"] = model

    print(f"\n=== FIT FINAL MODELS ({dataset_label}) ===")
    models = {}
    for key, mname in chosen.items():
        pipe = build_pipeline(
            mname,
            seed,
            use_node_feature,
            num_cols,
            reg_preset,
            budget,
            n_estimators_override,
        )
        y = df["pdr_next"].astype(float) if key == "pdr" else df["duty_next"].astype(float)
        pipe.fit(X, y)
        models[key] = pipe
        print(f"  {key:>4} <- {mname}")

    os.makedirs(plots_dir, exist_ok=True)

    for key, pipe in models.items():
        y = df["pdr_next"].astype(float) if key == "pdr" else df["duty_next"].astype(float)
        feat_names = get_feature_names_from_pipeline(pipe)

        fi = maybe_tree_importance(pipe)
        if fi is not None and len(fi) == len(feat_names):
            out_png = os.path.join(plots_dir, f"{dataset_label}_feat_importance_tree_{key}.png")
            plot_importance_barh(
                feat_names,
                fi,
                out_png,
                top_k=imp_topk,
                title=f"{dataset_label} tree feature importance ({key})",
            )
        else:
            print(
                f"[importance] no native tree importances for "
                f"model={pipe.named_steps['model'].__class__.__name__} ({key})"
            )

        if do_perm_importance:
            cap = min(len(df), 20000)
            X_sub = X.iloc[:cap].copy()
            y_sub = y.iloc[:cap].copy()

            mean_imp, std_imp = compute_permutation_importance(
                pipe,
                X_sub,
                y_sub,
                n_repeats=int(perm_repeats),
                seed=int(seed),
                scoring="neg_mean_absolute_error",
            )

            out_png = os.path.join(plots_dir, f"{dataset_label}_feat_importance_perm_{key}.png")
            plot_importance_barh(
                feat_names,
                mean_imp,
                out_png,
                top_k=imp_topk,
                title=f"{dataset_label} permutation importance ({key})",
            )

            out_csv = os.path.join(plots_dir, f"{dataset_label}_feat_importance_perm_{key}.csv")
            pd.DataFrame(
                {
                    "feature": feat_names,
                    "perm_mean": mean_imp,
                    "perm_std": std_imp,
                }
            ).sort_values("perm_mean", ascending=False).to_csv(out_csv, index=False)
            print(f"[importance] saved: {out_csv}")

    medians = {c: float(pd.to_numeric(df[c], errors="coerce").median()) for c in num_cols}

    bundle = {
        "models": models,
        "meta": {
            "dataset_csv": dataset_label,
            "seed": seed,
            "features": feat_cols,
            "num_cols": num_cols,
            "ctx_used": ctx_used,
            "resolved_ctx_cols": resolved_ctx_cols,
            "burstiness_col": burstiness_col,
            "burst_threshold": None,
            "feature_mode": str(feature_mode),
            "regime_name": dataset_label,
            "use_node_feature": bool(use_node_feature),
            "cv_group": "case_id",
            "cv_splits": int(n_splits),
            "reg_preset": reg_preset,
            "budget": budget,
            "n_estimators_override": n_estimators_override,
            "clip_outputs": bool(clip_outputs),
            "chosen_models": chosen,
            "medians": medians,
        },
    }

    os.makedirs(os.path.dirname(out_bundle) or ".", exist_ok=True)
    joblib.dump(bundle, out_bundle)

    t1 = time.perf_counter()
    print(f"\n[train:{dataset_label}] Total time: {t1 - t0:.2f} s ({(t1 - t0) / 60:.2f} min)")
    print(f"[train:{dataset_label}] Saved model bundle: {out_bundle}")


def train_models(
    dataset_csv: str,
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
    burstiness_col: str,
    feature_mode: str,
    clip_outputs: bool,
    plots_dir: str = "plots",
    imp_topk: int = 25,
    do_perm_importance: bool = False,
    perm_repeats: int = 5,
) -> None:
    df = pd.read_csv(dataset_csv, low_memory=False).replace([np.inf, -np.inf], np.nan)
    _train_models_from_df(
        df=df,
        dataset_label=os.path.basename(dataset_csv),
        out_bundle=out_bundle,
        seed=seed,
        cv_splits=cv_splits,
        model=model,
        auto_candidates=auto_candidates,
        reg_preset=reg_preset,
        budget=budget,
        n_estimators=n_estimators,
        use_node_feature=use_node_feature,
        ctx_cols=ctx_cols,
        burstiness_col=burstiness_col,
        feature_mode=feature_mode,
        clip_outputs=clip_outputs,
        plots_dir=plots_dir,
        imp_topk=imp_topk,
        do_perm_importance=do_perm_importance,
        perm_repeats=perm_repeats,
    )


def train_two_regime_models(
    dataset_csv: str,
    periodic_out_bundle: str,
    burst_out_bundle: str,
    seed: int,
    cv_splits: int,
    model: str,
    auto_candidates: str,
    reg_preset: str,
    budget: str,
    n_estimators: int,
    use_node_feature: bool,
    ctx_cols: List[str],
    burstiness_col: str,
    burst_threshold: float,
    periodic_feature_mode: str,
    burst_feature_mode: str,
    clip_outputs: bool,
    plots_dir: str = "plots",
    imp_topk: int = 25,
    do_perm_importance: bool = False,
    perm_repeats: int = 5,
) -> None:
    df = pd.read_csv(dataset_csv, low_memory=False).replace([np.inf, -np.inf], np.nan)

    if burstiness_col == "none":
        raise ValueError("train-two-models requires --burstiness-col app_burstiness or mac_burstiness")

    if burstiness_col not in df.columns:
        raise ValueError(f"Missing burstiness column in dataset: {burstiness_col}")

    b = pd.to_numeric(df[burstiness_col], errors="coerce").fillna(0.0)
    periodic_df = df.loc[b <= float(burst_threshold)].copy()
    burst_df = df.loc[b > float(burst_threshold)].copy()

    if periodic_df.empty:
        raise RuntimeError("No periodic rows found after regime split.")
    if burst_df.empty:
        raise RuntimeError("No burst rows found after regime split.")

    print(f"[split] burstiness_col={burstiness_col} threshold={float(burst_threshold):.3f}")
    print(f"[split] periodic rows: {len(periodic_df)}")
    print(f"[split] burst rows   : {len(burst_df)}")

    _train_models_from_df(
        df=periodic_df,
        dataset_label=f"periodic_le_{float(burst_threshold):.3f}",
        out_bundle=periodic_out_bundle,
        seed=seed,
        cv_splits=cv_splits,
        model=model,
        auto_candidates=auto_candidates,
        reg_preset=reg_preset,
        budget=budget,
        n_estimators=n_estimators,
        use_node_feature=use_node_feature,
        ctx_cols=ctx_cols,
        burstiness_col=burstiness_col,
        feature_mode=periodic_feature_mode,
        clip_outputs=clip_outputs,
        plots_dir=plots_dir,
        imp_topk=imp_topk,
        do_perm_importance=do_perm_importance,
        perm_repeats=perm_repeats,
    )

    _train_models_from_df(
        df=burst_df,
        dataset_label=f"burst_gt_{float(burst_threshold):.3f}",
        out_bundle=burst_out_bundle,
        seed=seed,
        cv_splits=cv_splits,
        model=model,
        auto_candidates=auto_candidates,
        reg_preset=reg_preset,
        budget=budget,
        n_estimators=n_estimators,
        use_node_feature=use_node_feature,
        ctx_cols=ctx_cols,
        burstiness_col=burstiness_col,
        feature_mode=burst_feature_mode,
        clip_outputs=clip_outputs,
        plots_dir=plots_dir,
        imp_topk=imp_topk,
        do_perm_importance=do_perm_importance,
        perm_repeats=perm_repeats,
    )


# -----------------------------
# HYBRID recommender
# -----------------------------
def kmax_from_ft_entries_piecewise(ft: float, kmin: int, kmax: int) -> int:
    if ft is None or not np.isfinite(ft):
        ft = 0.0
    if ft <= 1:
        k = 3
    elif ft <= 3:
        k = 5
    elif ft <= 6:
        k = 7
    else:
        k = 9
    return int(np.clip(k, kmin, kmax))


def kmax_from_ft_entries_linear(
    ft: float,
    ft_med: float,
    ft_iqr: float,
    k0: int,
    alpha: float,
    kmin: int,
    kmax: int,
) -> int:
    if ft is None or not np.isfinite(ft):
        ft = 0.0
    denom = float(ft_iqr) if float(ft_iqr) > 1e-9 else 1.0
    z = (float(ft) - float(ft_med)) / denom
    k = int(np.rint(k0 + alpha * max(0.0, z)))
    return int(np.clip(k, kmin, kmax))


def build_node_kmax_map(
    node_state: pd.DataFrame,
    nodes: List[str],
    ft_col: str,
    policy: str,
    kmin: int,
    kmax_cap: int,
    k0: int,
    alpha: float,
) -> Dict[str, int]:
    policy = (policy or "piecewise").lower().strip()
    out: Dict[str, int] = {}

    if ft_col not in node_state.columns:
        for n in nodes:
            out[n] = int(kmin)
        return out

    ft_series = pd.to_numeric(node_state[ft_col], errors="coerce")
    ft_med = float(ft_series.median())
    ft_iqr = float(ft_series.quantile(0.75) - ft_series.quantile(0.25))

    ctx_map = {}
    for _, r in node_state[["node", ft_col]].iterrows():
        ctx_map[str(r["node"])] = float(r[ft_col]) if pd.notna(r[ft_col]) else 0.0

    for n in nodes:
        ft = ctx_map.get(str(n), 0.0)
        if policy == "linear":
            km = kmax_from_ft_entries_linear(
                ft,
                ft_med,
                ft_iqr,
                k0=k0,
                alpha=alpha,
                kmin=kmin,
                kmax=kmax_cap,
            )
        else:
            km = kmax_from_ft_entries_piecewise(ft, kmin=kmin, kmax=kmax_cap)
        out[n] = int(np.clip(km, kmin, kmax_cap))
    return out


def sample_global_pairs(
    rng,
    n,
    wp_min_ms,
    wp_max_ms,
    wp_step_ms,
    ksf_min,
    ksf_max,
):
    start = ((int(wp_min_ms) + wp_step_ms - 1) // wp_step_ms) * wp_step_ms
    end = (int(wp_max_ms) // wp_step_ms) * wp_step_ms
    if end < start:
        raise ValueError(f"No valid wp_ms multiples of {wp_step_ms} in range [{wp_min_ms},{wp_max_ms}].")

    wp_values = np.arange(start, end + 1, wp_step_ms, dtype=int)
    ksf_values = np.arange(int(ksf_min), int(ksf_max) + 1, dtype=int)
    grid = pd.MultiIndex.from_product([wp_values, ksf_values], names=["wp_ms", "k_sf"]).to_frame(index=False)

    if n is not None and int(n) > 0 and int(n) < len(grid):
        seed = int(rng.integers(0, 2**31 - 1))
        grid = grid.sample(n=int(n), random_state=seed)

    return grid.reset_index(drop=True)


def read_state_from_experiment_folder(
    exp_folder: str,
    interval_s: float,
    ctx_cols: List[str],
) -> pd.DataFrame:
    exp_folder = os.path.abspath(exp_folder)
    node_files = sorted([f for f in os.listdir(exp_folder) if re.match(r"m3-\d+\.csv$", f)])
    if not node_files:
        raise RuntimeError(f"No m3-*.csv found in {exp_folder}")

    rows = []
    for nf in node_files:
        p = os.path.join(exp_folder, nf)
        try:
            df = pd.read_csv(p).replace([np.inf, -np.inf], np.nan)
        except Exception:
            continue
        if df.empty:
            continue

        if "node" not in df.columns:
            df["node"] = os.path.splitext(nf)[0]
        df["node"] = df["node"].astype(str)

        if "t_ms" in df.columns:
            df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")
            df = df.sort_values("t_ms")

        df_tail = df.tail(2).copy()
        if df_tail.shape[0] < 2:
            continue

        df_tail = ensure_window_metrics(df_tail, interval_s=interval_s)
        df_tail = apply_feature_aliases(df_tail)
        last = df_tail.tail(1).copy()

        keep = [
            "node",
            "pdr_now",
            "duty_now",
            "tx_attempts",
            "busy_ratio",
            "fail_ratio",
            "loss_queue",
            "qdrop_ratio",
            "reset_flag",
        ]
        for c in ctx_cols:
            if c in last.columns and c not in keep:
                keep.append(c)

        last = last[[c for c in keep if c in last.columns]].copy()
        rows.append(last)

    if not rows:
        raise RuntimeError("Could not read any usable node state (need >=2 rows/node).")

    st = pd.concat(rows, ignore_index=True)
    for c in st.columns:
        if c != "node":
            st[c] = pd.to_numeric(st[c], errors="coerce")
    return st


def recommend_hybrid(
    bundle_path: str,
    exp_folder: str,
    out_csv: str,
    pdr_target: float,
    pdr_safety: float,
    pdr_agg_mode: str,
    w_duty: float,
    wp_min_ms: int,
    wp_max_ms: int,
    wp_step_ms: int,
    ksf_min: int,
    ksf_max: int,
    kmax_min: int,
    kmax_max: int,
    n_candidates: int,
    seed: int,
    kmax_policy: str,
    kmax_k0: int,
    kmax_alpha: float,
    ft_col: str,
    interval_s: float,
    ctx_cols: List[str],
    burstiness_col: str,
    clip_outputs: bool,
) -> None:
    bundle = joblib.load(bundle_path)
    models = bundle["models"]
    meta = bundle["meta"]

    feat_cols = list(meta["features"])
    num_cols = list(meta["num_cols"])
    medians: Dict[str, float] = dict(meta.get("medians", {}))
    use_node_feature = bool(meta.get("use_node_feature", False))
    clip_model = bool(meta.get("clip_outputs", False)) or bool(clip_outputs)

    resolved_ctx_cols = resolve_ctx_cols(ctx_cols, burstiness_col)
    state = read_state_from_experiment_folder(
        exp_folder,
        interval_s=interval_s,
        ctx_cols=resolved_ctx_cols,
    )
    nodes = sorted(state["node"].astype(str).unique().tolist())

    for c in num_cols:
        if c not in state.columns:
            state[c] = medians.get(c, 0.0)
        state[c] = pd.to_numeric(state[c], errors="coerce").fillna(medians.get(c, 0.0))

    rng = np.random.default_rng(seed)
    cand = sample_global_pairs(rng, n_candidates, wp_min_ms, wp_max_ms, wp_step_ms, ksf_min, ksf_max)

    pdr_threshold = float(pdr_target + pdr_safety)
    best = None

    for _, rr in cand.iterrows():
        wp_ms = int(rr["wp_ms"])
        k_sf = int(rr["k_sf"])
        wp_us = float(wp_ms) * 1000.0

        node_kmax = build_node_kmax_map(
            node_state=state,
            nodes=nodes,
            ft_col=ft_col,
            policy=kmax_policy,
            kmin=kmax_min,
            kmax_cap=kmax_max,
            k0=kmax_k0,
            alpha=kmax_alpha,
        )

        eval_df = state.copy()
        eval_df["wp_ms"] = float(wp_ms)
        eval_df["k_sf"] = float(k_sf)
        eval_df["k_max"] = eval_df["node"].map(node_kmax).astype(float)

        eval_df["cp_duration_us"] = wp_us
        eval_df["cp_max_us"] = wp_us * eval_df["k_max"].astype(float)
        eval_df["sf_us"] = wp_us * float(k_sf)
        eval_df["sf_div_cpmax"] = safe_div(eval_df["sf_us"].values, eval_df["cp_max_us"].values)
        eval_df["cpmax_div_sf"] = safe_div(eval_df["cp_max_us"].values, eval_df["sf_us"].values)

        for c in feat_cols:
            if c not in eval_df.columns:
                if c == "node":
                    eval_df[c] = eval_df["node"].astype(str)
                else:
                    eval_df[c] = medians.get(c, 0.0)

        for c in num_cols:
            if c in eval_df.columns:
                eval_df[c] = pd.to_numeric(eval_df[c], errors="coerce").fillna(medians.get(c, 0.0))

        Xp = eval_df[feat_cols].copy()
        if not use_node_feature and "node" in Xp.columns:
            Xp = Xp.drop(columns=["node"])

        pdr = models["pdr"].predict(Xp)
        duty = models["duty"].predict(Xp)
        if clip_model:
            pdr = clip01(pdr)
            duty = clip01(duty)

        agg = pdr_aggregate(pdr, pdr_agg_mode)
        if not np.isfinite(agg) or agg < pdr_threshold:
            continue

        candidate_out = eval_df[["node", "k_max"]].copy()
        candidate_out["pred_pdr_next"] = np.asarray(pdr, dtype=float)
        candidate_out["pred_duty_next"] = np.asarray(duty, dtype=float)
        candidate_out["CONFIG_GNRC_GOMACH_CP_DURATION_US"] = int(wp_us)
        candidate_out["GNRC_GOMACH_CP_DURATION_MAX_US"] = (
            candidate_out["k_max"].astype(float) * float(wp_us)
        ).round().astype(int)
        candidate_out["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"] = int(wp_us * float(k_sf))

        score = float(np.mean(w_duty * duty))
        candidate = {
            "wp_ms": wp_ms,
            "k_sf": k_sf,
            "wp_us": int(wp_us),
            "sf_us": int(wp_us * k_sf),
            "pdr_agg": float(agg),
            "mean_pdr": float(np.mean(pdr)),
            "mean_duty": float(np.mean(duty)),
            "score": score,
            "out_df": candidate_out.copy(),
        }

        if best is None or score < best["score"]:
            best = candidate

    if best is None:
        raise RuntimeError(
            f"No feasible hybrid config found under pdr_agg={pdr_agg_mode} "
            f"threshold={pdr_threshold:.3f}"
        )

    out = best["out_df"].copy()
    out["k_max"] = out["k_max"].astype(int)
    out = out.sort_values(["k_max", "node"], ascending=[False, True]).reset_index(drop=True)

    print("\n=== HYBRID RECOMMENDATION (mixed periodic+bursty trainer) ===")
    print(f"Burstiness input: {burstiness_col}")
    print(f"Global: WP_ms={best['wp_ms']}  k_sf={best['k_sf']}")
    print(
        f"Constraint: {pdr_agg_mode}(PDR_next)={best['pdr_agg']:.4f}  | "
        f"mean(PDR_next)={best['mean_pdr']:.4f}"
    )
    print(f"Objective: mean duty_next={best['mean_duty']:.4f}")
    print(out.to_string(index=False))

    os.makedirs(os.path.dirname(out_csv) or ".", exist_ok=True)
    out.to_csv(out_csv, index=False)
    print(f"\nSaved: {out_csv}")


# -----------------------------
# CLI
# -----------------------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--mode",
        required=True,
        choices=["build-dataset", "train", "train-two-models", "recommend-exp"],
    )

    # build-dataset
    ap.add_argument(
        "--root",
        action="append",
        default=[],
        help="Root directory containing experiment folders (repeat --root for multiple paths).",
    )
    ap.add_argument("--out-dataset", default="offline_windowed_cp_only.csv")
    ap.add_argument("--interval", type=float, default=15.0, help="Window interval seconds (match your logs)")
    ap.add_argument("--min-rows-per-node", type=int, default=5)
    ap.add_argument("--cap-kmax", type=int, default=11)
    ap.add_argument("--clip-outputs", action="store_true")

    # features
    ap.add_argument("--use-node-feature", action="store_true")
    ap.add_argument(
        "--ctx-cols",
        default=DEFAULT_CTX_COLS,
        help="Comma-separated feature columns to use from per-node CSVs if present. "
             "slot_count/alloc/burst_pkts are never used as predictive inputs.",
    )
    ap.add_argument(
        "--burstiness-col",
        default="app_burstiness",
        choices=["app_burstiness", "mac_burstiness", "none"],
        help="Observed burstiness signal to use in train/recommend. "
             "'none' disables burstiness as an explicit input.",
    )

    # train
    ap.add_argument("--dataset-csv", default="offline_windowed_cp_only.csv")
    ap.add_argument("--save-model", default="models/offline_windowed_predictor_cp_only.joblib")
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--cv-splits", type=int, default=5)
    ap.add_argument(
        "--model",
        default="auto",
        choices=["auto", "hgbt", "xgb", "rf", "extratrees", "gbrt", "svr", "ridge", "lasso", "knn", "mlp"],
    )
    ap.add_argument("--auto-candidates", default="hgbt,xgb,rf,extratrees,gbrt,svr,ridge,lasso,knn,mlp")
    ap.add_argument("--reg-preset", default="general", choices=["general", "balanced", "flex"])
    ap.add_argument("--budget", default="light", choices=["light", "medium", "heavy"])
    ap.add_argument("--n-estimators", type=int, default=0)
    ap.add_argument(
        "--feature-mode",
        default="config-based",
        choices=["config-based", "config-blind"],
        help="Feature mode for single-model training.",
    )
    ap.add_argument(
        "--burst-threshold",
        type=float,
        default=0.5,
        help="Rows with burstiness > threshold are treated as bursty.",
    )
    ap.add_argument(
        "--save-periodic-model",
        default="models/periodic_predictor.joblib",
        help="Output bundle for periodic model in train-two-models mode.",
    )
    ap.add_argument(
        "--save-burst-model",
        default="models/burst_predictor.joblib",
        help="Output bundle for burst model in train-two-models mode.",
    )
    ap.add_argument(
        "--periodic-feature-mode",
        default="config-based",
        choices=["config-based", "config-blind"],
        help="Feature mode for the periodic model.",
    )
    ap.add_argument(
        "--burst-feature-mode",
        default="config-blind",
        choices=["config-based", "config-blind"],
        help="Feature mode for the burst model.",
    )

    # recommend-exp
    ap.add_argument("--bundle", default="models/offline_windowed_predictor_cp_only.joblib")
    ap.add_argument("--exp-folder", default="")
    ap.add_argument("--out", default="recommended_cfg_cp_only.csv")

    ap.add_argument("--pdr-target", type=float, default=0.80)
    ap.add_argument("--pdr-safety", type=float, default=0.02)
    ap.add_argument("--pdr-agg", default="p10", choices=["mean", "min", "p10"])

    ap.add_argument("--w-duty", type=float, default=1.0)

    ap.add_argument("--wp-min-ms", type=int, default=10)
    ap.add_argument("--wp-max-ms", type=int, default=30)
    ap.add_argument("--wp-step-ms", type=int, default=5)

    ap.add_argument("--ksf-min", type=int, default=10)
    ap.add_argument("--ksf-max", type=int, default=50)

    ap.add_argument("--kmax-min", type=int, default=3)
    ap.add_argument("--kmax-max", type=int, default=11)

    ap.add_argument(
        "--n-candidates",
        type=int,
        default=0,
        help="Number of wp/k_sf pairs to sample from the full grid. "
             "0 means evaluate the full grid.",
    )

    ap.add_argument("--kmax-policy", default="piecewise", choices=["piecewise", "linear"])
    ap.add_argument("--kmax-k0", type=int, default=4)
    ap.add_argument("--kmax-alpha", type=float, default=1.5)
    ap.add_argument(
        "--ft-col",
        default="rpl_child_count",
        help="Forwarding/load proxy used to set per-node k_max in hybrid mode.",
    )

    # plots
    ap.add_argument("--plots-dir", default="plots", help="Where to save feature-importance plots.")
    ap.add_argument("--imp-topk", type=int, default=25)
    ap.add_argument(
        "--perm-importance",
        action="store_true",
        help="Also compute permutation importance (model-agnostic but slower).",
    )
    ap.add_argument("--perm-repeats", type=int, default=5)

    args = ap.parse_args()

    raw_ctx_cols = [c.strip() for c in (args.ctx_cols or "").split(",") if c.strip()]
    resolved_ctx_cols = resolve_ctx_cols(raw_ctx_cols, args.burstiness_col)

    if args.mode == "build-dataset":
        if not args.root:
            raise SystemExit("At least one --root is required for mode=build-dataset")
        build_windowed_dataset_mix(
            root_dirs=args.root,
            out_csv=args.out_dataset,
            ctx_cols=resolved_ctx_cols,
            interval_s=float(args.interval),
            min_rows_per_node=args.min_rows_per_node,
            cap_kmax=args.cap_kmax,
            clip_targets_01=bool(args.clip_outputs),
        )
        return

    if args.mode == "train":
        train_models(
            dataset_csv=args.dataset_csv,
            out_bundle=args.save_model,
            seed=args.seed,
            cv_splits=args.cv_splits,
            model=args.model,
            auto_candidates=args.auto_candidates,
            reg_preset=args.reg_preset,
            budget=args.budget,
            n_estimators=args.n_estimators,
            use_node_feature=bool(args.use_node_feature),
            ctx_cols=resolved_ctx_cols,
            burstiness_col=args.burstiness_col,
            feature_mode=args.feature_mode,
            clip_outputs=bool(args.clip_outputs),
            plots_dir=args.plots_dir,
            imp_topk=args.imp_topk,
            do_perm_importance=bool(args.perm_importance),
            perm_repeats=int(args.perm_repeats),
        )
        return

    if args.mode == "train-two-models":
        train_two_regime_models(
            dataset_csv=args.dataset_csv,
            periodic_out_bundle=args.save_periodic_model,
            burst_out_bundle=args.save_burst_model,
            seed=args.seed,
            cv_splits=args.cv_splits,
            model=args.model,
            auto_candidates=args.auto_candidates,
            reg_preset=args.reg_preset,
            budget=args.budget,
            n_estimators=args.n_estimators,
            use_node_feature=bool(args.use_node_feature),
            ctx_cols=resolved_ctx_cols,
            burstiness_col=args.burstiness_col,
            burst_threshold=float(args.burst_threshold),
            periodic_feature_mode=args.periodic_feature_mode,
            burst_feature_mode=args.burst_feature_mode,
            clip_outputs=bool(args.clip_outputs),
            plots_dir=args.plots_dir,
            imp_topk=args.imp_topk,
            do_perm_importance=bool(args.perm_importance),
            perm_repeats=int(args.perm_repeats),
        )
        return

    if args.mode == "recommend-exp":
        if not args.exp_folder:
            raise SystemExit("--exp-folder is required for mode=recommend-exp")
        recommend_hybrid(
            bundle_path=args.bundle,
            exp_folder=args.exp_folder,
            out_csv=args.out,
            pdr_target=args.pdr_target,
            pdr_safety=args.pdr_safety,
            pdr_agg_mode=args.pdr_agg,
            w_duty=args.w_duty,
            wp_min_ms=args.wp_min_ms,
            wp_max_ms=args.wp_max_ms,
            wp_step_ms=args.wp_step_ms,
            ksf_min=args.ksf_min,
            ksf_max=args.ksf_max,
            kmax_min=args.kmax_min,
            kmax_max=args.kmax_max,
            n_candidates=args.n_candidates,
            seed=args.seed,
            kmax_policy=args.kmax_policy,
            kmax_k0=args.kmax_k0,
            kmax_alpha=args.kmax_alpha,
            ft_col=args.ft_col,
            interval_s=float(args.interval),
            ctx_cols=resolved_ctx_cols,
            burstiness_col=args.burstiness_col,
            clip_outputs=bool(args.clip_outputs),
        )
        return


if __name__ == "__main__":
    main()
