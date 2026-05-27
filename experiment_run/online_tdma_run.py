#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import fcntl
import functools
import importlib.util
import math
import os
import re
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple, List

import joblib
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, TransformerMixin

# -----------------------------
# Compatibility shim for bundles that pickle SparseToDense from __main__
# -----------------------------
class SparseToDense(BaseEstimator, TransformerMixin):
    def fit(self, X, y=None):
        return self

    def transform(self, X):
        return X.toarray() if hasattr(X, "toarray") else X


US_PER_MS = 1000

FIXED_TDMA_CP_US = 10 * US_PER_MS
FIXED_TDMA_CP_MAX_US = 5 * FIXED_TDMA_CP_US
TDMA_SLOT_US = 5 * US_PER_MS
FIXED_TDMA_MAX_ALLOC_SLOTS = 100
FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS = 30

# Extra slots to add on top of max_alloc for varied data profiles (e.g. burstiness -> non-burst) 
# that may require more time to stabilize and show benefits.

def compute_tdma_sf_us(max_alloc_slots: int) -> int:
    slots = max(0, int(max_alloc_slots))
    return int(FIXED_TDMA_CP_MAX_US + slots * TDMA_SLOT_US)


def mark_cooldown_from_reco_csv(
    reco_csv: Path,
    trig_state: Dict[str, "NodeTriggerState"],
    *,
    cooldown: int,
    apply_all: bool,
) -> int:
    """
    After a recommendation is applied, mark cooldown for every node that was
    actually reconfigured (affected==1 unless apply_all).
    Returns number of nodes marked.
    """
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return 0

    marked = 0
    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return 0

        headers = set(r.fieldnames)
        has_affected = "affected" in headers

        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            st = trig_state.setdefault(node, NodeTriggerState())
            st.cooldown_left = int(cooldown)
            st.under_count = 0
            st.pred_under_count = 0
            # optional: also stop proactive immediately after a global update
            # st.pred_cooldown_left = 0

            marked += 1

    return marked
# -----------------------------
# joblib caching (avoid repeated bundle loads)
# -----------------------------
_ORIG_JOBLIB_LOAD = joblib.load

@functools.lru_cache(maxsize=16)
def cached_joblib_load(path_str: str):
    return _ORIG_JOBLIB_LOAD(path_str)

# -----------------------------
# Dynamic import helpers
# -----------------------------
def load_recommender_module(reco_py_path: Path):
    spec = importlib.util.spec_from_file_location("avg_recommender_mod", str(reco_py_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not import recommender module: {reco_py_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    # patch module joblib.load to use cache (and avoid recursion by using _ORIG_JOBLIB_LOAD inside cache)
    if hasattr(mod, "joblib") and hasattr(mod.joblib, "load"):
        mod.joblib.load = lambda p: cached_joblib_load(str(p))
    return mod


def load_predict_module(predict_py_path: Path):
    spec = importlib.util.spec_from_file_location("predict_next_delta_mod", str(predict_py_path))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not import predictor module: {predict_py_path}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


# -----------------------------
# Minimal “all_extract-like” online feature builder
# -----------------------------

# MAC fields after "MAC_METRICS,"
RAW_FIELDS = [
    "iface", "t_ms",
    "wake_ms", "total_ms",
    "chan", "txp_dbm", "cca_th_dbm", "ed_dbm", "rssi_dbm",
    "cca_clear", "state",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
    "mac_burstiness",
]

# RPL fields after "RPL_METRICS,"
# Expected: RPL_METRICS,<rank>,<parent_ip>,<joined_flag>,<ft_entries>
RPL_FIELDS = ["rpl_rank", "rpl_parent_ip", "rpl_joined", "rpl_ft_entries"]

SEMICOL_RE = re.compile(r"^([^;]+);([^;]+);(.*)$")

IFCONFIG_ADD_RE = re.compile(r"\bifconfig\b.*\badd\b\s+([0-9a-fA-F:]+)")

STATIC_NODE_IP = {
    "m3-95":  "fe80::ec1a:a605:46d1:c2d9",
    "m3-96":  "fe80::e449:92fa:8265:160d",
    "m3-97":  "fe80::5c0f:9995:1957:47e5",
    "m3-98":  "fe80::5cee:1770:cdab:7ba9",
    "m3-100": "fe80::dc7d:e226:624d:e645",
    "m3-101": "fe80::a4da:e993:b3cc:9f60",
    "m3-102": "fe80::b8d0:5b74:8db9:373f",
    "m3-103": "fe80::d8c0:5ba4:ed59:171f",
    "m3-104": "fe80::6c79:499f:b1bf:efbd",
    "m3-105": "fe80::e4e2:fc97:38b5:a479",
    "m3-106": "fe80::dce5:5c81:4c98:361e",
    "m3-108": "fe80::f8dc:ed8c:23df:551d",
    "m3-109": "fe80::a49a:2891:748e:22a4",
    "m3-110": "fe80::bcf1:935c:5bf0:704",
    "m3-111": "fe80::5cde:3003:d441:5055",
    "m3-112": "fe80::bcb2:caf3:7a23:96b7",
    "m3-113": "fe80::ec39:47e6:e72e:23a6",
    "m3-114": "fe80::ec89:5bb4:308:bfcc",
    "m3-115": "fe80::645d:eb28:53f8:f7c",
    "m3-116": "fe80::78f0:356f:f34e:27ae",
    "m3-117": "fe80::bc55:e417:ed:7c21",
    "m3-118": "fe80::a442:bc75:f8b3:ec7b",
    "m3-119": "fe80::a40f:86f2:12df:e53",
    "m3-120": "fe80::a40d:a3e8:4bc0:f714",
    "m3-121": "fe80::7874:f46f:9433:80e3",
    "m3-122": "fe80::bc6d:9e53:ba10:2066",
    "m3-123": "fe80::7890:b0a2:20d2:2e58",
    "m3-124": "fe80::5880:3c4d:ec49:584d",
    "m3-125": "fe80::a4a1:f4a4:54c1:d0d5",
    "m3-126": "fe80::5c6e:7b9e:514d:8363",
    "m3-127": "fe80::fc6e:333a:59c9:83bf",
    "m3-128": "fe80::a4e1:a65b:a2bc:7032",
    "m3-129": "fe80::5880:abb5:edaa:192e",
    "m3-130": "fe80::b8d4:c52:34c2:3250",
    "m3-131": "fe80::a8b8:5f9:c3dc:8f50",
    "m3-132": "fe80::bcff:b9cf:f12d:2383",
    "m3-133": "fe80::b80c:fe30:da17:c61b",
    "m3-134": "fe80::bcf1:ab7c:33d8:ef1c",
    "m3-135": "fe80::5cbe:23ea:8b5a:cf52",
    "m3-136": "fe80::5c6f:fb66:536c:7fc0",
    "m3-137": "fe80::5c5e:31c1:b30e:e7ee",
    "m3-138": "fe80::dcae:953:8388:3f4c",
    "m3-139": "fe80::a411:92f9:f20e:646c",
    "m3-140": "fe80::68e8:f93c:9f4f:39a5",
    "m3-141": "fe80::e4b3:5109:c12f:7f2d",
    "m3-142": "fe80::6cd9:d7e3:c369:f96f",
    "m3-143": "fe80::a442:f14d:b30e:e7ee",
    "m3-144": "fe80::6808:232c:e541:f17",
    "m3-145": "fe80::5c1d:a6a4:ab3:627",
    "m3-146": "fe80::b8dc:5ab2:9650:486",
    "m3-147": "fe80::a4b7:9e7d:7e4c:a462",
    "m3-148": "fe80::ac75:f847:6c2a:dae8",
    "m3-149": "fe80::d840:a916:af85:554b",
    "m3-150": "fe80::ec6f:ccd4:9cd7:885f",
    "m3-151": "fe80::acae:8487:50c1:dcc5",
    "m3-152": "fe80::dc2e:f9ad:9b6a:3f42",
    "m3-153": "fe80::68e8:3b4c:fda9:270f",
    "m3-154": "fe80::b834:1f86:5997:7a5",
    "m3-156": "fe80::d840:3d47:d39:b7bf",
    "m3-157": "fe80::a4be:5689:ce29:3a61",
    "m3-159": "fe80::bc91:a39c:2b20:d734",
    "m3-160": "fe80::ac8b:ee2e:d21f:ce13",
    "m3-161": "fe80::a423:68db:d8e4:ca0a",
    "m3-162": "fe80::781c:a95d:67e0:73b4",
    "m3-163": "fe80::a402:bcae:ece4:de2a",
    "m3-164": "fe80::5860:2ff6:e98b:a7c1",
    "m3-165": "fe80::a49e:72d8:3a90:a0e6",
    "m3-166": "fe80::5c7f:f326:3b44:17e8",
    "m3-167": "fe80::ac97:9019:8e5:7429",
    "m3-168": "fe80::fcf6:5394:71eb:5f81",
    "m3-169": "fe80::a4f2:7cfe:2ca4:9e6a",
    "m3-170": "fe80::7c36:8c6c:bc5a:aad8",
    "m3-171": "fe80::5cce:c9c1:bb06:efd6",
    "m3-172": "fe80::a4ff:9228:9209:6a9",
    "m3-173": "fe80::dcdf:81cf:e9d5:1b9b",
    "m3-174": "fe80::b874:1de7:9b72:cf7a",
    "m3-175": "fe80::ecc5:e23e:525d:d655",
    "m3-176": "fe80::dc25:6cc3:d0aa:be80",
    "m3-177": "fe80::e45b:49b5:cb16:ffc6",
    "m3-178": "fe80::b834:67b6:81ef:bf6d",
    "m3-179": "fe80::6c85:385d:2820:92f6",
    "m3-180": "fe80::7814:fcec:44bd:d0b1",
    "m3-181": "fe80::d820:6f5b:a920:5d28",
    "m3-182": "fe80::5800:ee8b:ae95:1a05",
    "m3-183": "fe80::dce1:45bd:45e1:6ff7",
    "m3-184": "fe80::dc2d:b6f3:62e8:58ae",
    "m3-185": "fe80::ac5a:fa07:a24f:9ec3",
    "m3-186": "fe80::e4b3:719d:d18b:ffe1",
    "m3-188": "fe80::a41b:f812:645d:3091",
    "m3-189": "fe80::a421:9a9a:8a65:fe2d",
    "m3-190": "fe80::6cd6:306c:206e:1eac",
    "m3-191": "fe80::6453:38ca:940d:e1",
    "m3-192": "fe80::dc6e:c927:831c:4f10",
    "m3-193": "fe80::b8fc:f8a1:208d:9c01",
    "m3-195": "fe80::6c5a:a6e2:de36:487c",
}
STATIC_NODE_IP = {k: v.lower() for k, v in STATIC_NODE_IP.items()}
STATIC_IP_TO_NODE = {ip: node for node, ip in STATIC_NODE_IP.items()}


def to_float(x: str) -> Optional[float]:
    try:
        x = (x or "").strip()
        if x == "":
            return None
        return float(x)
    except Exception:
        return None


def parse_semicolon_line(line: str) -> Optional[Tuple[str, str, str]]:
    line = line.strip()
    if not line:
        return None
    m = SEMICOL_RE.match(line)
    if not m:
        return None
    return m.group(1).strip(), m.group(2).strip(), m.group(3).strip()


def parse_csv_payload(payload: str, prefix: str) -> Optional[List[str]]:
    if not payload.startswith(prefix + ","):
        return None
    parts = [x.strip() for x in payload.split(",")]
    if not parts or parts[0] != prefix:
        return None
    return parts[1:]

METRIC_NAMES = {"UDP_METRICS", "RPL_METRICS", "MAC_METRICS"}

def to_int(x: str) -> Optional[int]:
    v = to_float(x)
    return None if v is None else int(v)

def has_embedded_metric_token(fields: List[str]) -> bool:
    for f in fields:
        tok = (f or "").strip()
        if tok in METRIC_NAMES:
            return True
    return False

def parse_csv_payload_strict(payload: str, prefix: str, expected_len: int) -> Optional[List[str]]:
    row = parse_csv_payload(payload, prefix)
    if row is None:
        return None

    row = [(x or "").strip() for x in row]

    # Reject interleaved/corrupted rows like:
    # RPL_METRICS,...,1,UDP_METRICS,0.966
    if has_embedded_metric_token(row):
        print(f"[PARSE] skip corrupted {prefix} row with embedded metric token: {payload}")
        return None

    # Strict length check: skip bad rows instead of pad/truncate
    if len(row) != expected_len:
        print(f"[PARSE] skip malformed {prefix} row len={len(row)} expected={expected_len}: {payload}")
        return None

    return row

def safe_div(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or b == 0:
        return None
    return a / b


def ewma_alpha(span: int) -> float:
    span = max(1, int(span))
    return 2.0 / (span + 1.0)


def ewma_update(prev: Optional[float], x: Optional[float], alpha: float) -> Optional[float]:
    if x is None:
        return prev
    if prev is None:
        return x
    return float(alpha * x + (1.0 - alpha) * prev)


def hops_from_rank(rank: Optional[int]) -> Optional[int]:
    if rank is None:
        return None
    if rank < 256:
        return None
    return max(0, (rank // 256) - 1)

def clear_node_pdr_history(node: str, last_pdr_win: Dict, trig_state: Dict) -> None:
    if node in last_pdr_win:
        last_pdr_win[node].clear()

def compute_hops_to_root_from_parents(
    node: str,
    root_ip: str,
    node_parent_ip: Dict[str, str],
    ip_to_node: Dict[str, str],
    rank_fallback: Optional[int],
    max_depth: int = 64,
) -> Optional[int]:
    root_ip = (root_ip or "").lower()
    parent_ip = (node_parent_ip.get(node) or "").lower()
    if not parent_ip:
        return hops_from_rank(rank_fallback)

    if parent_ip == root_ip:
        return 1

    parent_node = ip_to_node.get(parent_ip)
    if not parent_node:
        return hops_from_rank(rank_fallback)

    hops = 1
    visited = {node}
    cur = parent_node

    for _ in range(max_depth):
        if cur in visited:
            return hops_from_rank(rank_fallback)
        visited.add(cur)

        p_ip = (node_parent_ip.get(cur) or "").lower()
        if not p_ip:
            return hops_from_rank(rank_fallback)

        hops += 1
        if p_ip == root_ip:
            return hops

        nxt = ip_to_node.get(p_ip)
        if not nxt:
            return hops_from_rank(rank_fallback)
        cur = nxt

    return hops_from_rank(rank_fallback)


def compute_child_count_from_parents(
    node: str,
    node_parent_ip: Dict[str, str],
    node_to_ip: Dict[str, str],
) -> Optional[int]:
    node_ip = (node_to_ip.get(node) or "").lower()
    if not node_ip:
        return None

    # Build parent -> direct children map
    parent_to_children: Dict[str, List[str]] = {}
    for child, p_ip in node_parent_ip.items():
        child = (child or "").strip()
        p_ip = (p_ip or "").lower().strip()
        if not child or not p_ip or child == node:
            continue
        parent_to_children.setdefault(p_ip, []).append(child)

    # Count all descendants (children + grandchildren + ...)
    visited = set()
    stack = list(parent_to_children.get(node_ip, []))
    total = 0

    while stack:
        cur = stack.pop()
        if cur in visited:
            continue
        visited.add(cur)
        total += 1

        cur_ip = (node_to_ip.get(cur) or "").lower()
        if cur_ip:
            stack.extend(parent_to_children.get(cur_ip, []))

    return total


# This header is intentionally close to your all_extract output:
FEATURE_HEADER = (
    ["ts_unix", "node"]
    + RAW_FIELDS
    + ["pdr", "loss_queue", "duty_cycle", "tx_attempts", "busy_ratio", "fail_ratio", "qdrop_ratio"]
    + RPL_FIELDS
    + ["hops_to_root", "rpl_child_count"]
    + ["dt_ms", "dwake_ms", "dtotal_ms", "dchan", "dtxp_dbm", "dcca_th_dbm", "ded_dbm", "drssi_dbm", "dcca_clear", "dstate",
       "dtx_success", "dtx_fail", "dtx_busy", "dtx_queue_drop"]
    + ["pdr_win", "loss_queue_win", "duty_cycle_win", "tx_attempts_win", "busy_ratio_win", "fail_ratio_win", "qdrop_ratio_win"]
    + ["drpl_rank", "drpl_ft_entries", "dhops_to_root"]
    + ["reset_flag",
       "pdr_win_roll", "duty_win_roll", "attempts_win_roll", "busy_ratio_win_roll", "qdrop_ratio_win_roll",
       "pdr_win_ewma", "duty_win_ewma", "attempts_win_ewma", "busy_ratio_win_ewma", "qdrop_ratio_win_ewma",
       "rssi_min", "rssi_max", "rssi_span", "app_burstiness", "udp_burstiness"]
)

@dataclass
class OnlineNodeFeatState:
    # previous MAC raw (for deltas)
    prev: Dict[str, Optional[float]] = None

    # last RPL tuple + prev numeric for delta
    last_rpl_rank: Optional[int] = None
    last_rpl_parent_ip: Optional[str] = None
    last_rpl_joined: Optional[int] = None
    last_rpl_ft: Optional[int] = None
    prev_rpl_rank_f: Optional[float] = None
    prev_rpl_ft_f: Optional[float] = None
    prev_hops_f: Optional[float] = None

    # rolling histories (last 5) + ewma values
    hist_pdr: deque = None
    hist_duty: deque = None
    hist_att: deque = None
    hist_busy: deque = None
    hist_qdrop: deque = None
    hist_rssi: deque = None

    ew_pdr: Optional[float] = None
    ew_duty: Optional[float] = None
    ew_att: Optional[float] = None
    ew_busy: Optional[float] = None
    ew_qdrop: Optional[float] = None
    last_app_burstiness: Optional[float] = None

    def __post_init__(self):
        if self.prev is None:
            self.prev = {}
        self.hist_pdr = self.hist_pdr or deque(maxlen=5)
        self.hist_duty = self.hist_duty or deque(maxlen=5)
        self.hist_att = self.hist_att or deque(maxlen=5)
        self.hist_busy = self.hist_busy or deque(maxlen=5)
        self.hist_qdrop = self.hist_qdrop or deque(maxlen=5)
        self.hist_rssi = self.hist_rssi or deque(maxlen=5)


class PerNodeFeatureCSVWriter:
    """
    Writes feature-rich per-node CSVs compatible with predictor/recommender parsers.
    """
    def __init__(self, outdir: Path):
        self.outdir = outdir
        self._writers: Dict[str, Tuple[csv.writer, object]] = {}

    def close(self) -> None:
        for _, (_, fh) in self._writers.items():
            try:
                fh.close()
            except Exception:
                pass
        self._writers.clear()

    def _get(self, node: str) -> Tuple[csv.writer, object]:
        if node in self._writers:
            return self._writers[node]
        self.outdir.mkdir(parents=True, exist_ok=True)
        path = self.outdir / f"{node}.csv"
        fh = open(path, "a", newline="", encoding="utf-8", buffering=1)
        w = csv.writer(fh)
        # header if new/empty
        try:
            empty = (path.stat().st_size == 0)
        except FileNotFoundError:
            empty = True
        if empty:
            w.writerow(FEATURE_HEADER)
            fh.flush()
        self._writers[node] = (w, fh)
        return self._writers[node]

    def append_row(self, node: str, row: Dict[str, object]) -> None:
        w, fh = self._get(node)
        w.writerow([row.get(h, "") for h in FEATURE_HEADER])
        fh.flush()


# -----------------------------
# Fast tail follower
# -----------------------------
def tail_follow(path: Path, *, from_start: bool, done_flag: threading.Event, poll_s: float = 0.2):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        if not from_start:
            f.seek(0, os.SEEK_END)
        while True:
            line = f.readline()
            if line:
                yield line
            else:
                if done_flag.is_set():
                    return
                time.sleep(poll_s)


# -----------------------------
# GoMacH params for exp.sh
# -----------------------------
@dataclass(frozen=True)
class GomachParams:
    cp_duration_us: int
    cp_duration_max_us: int
    superframe_duration_us: int
    cp_extend_threshold: int
    tx_busy_threshold: int
    max_alloc_sender_num: int


@dataclass(frozen=True)
class NodeAppliedCfg:
    cp_us: int
    sf_us: int
    cp_max_us: int
    max_alloc: int
    use_tdma: int


def build_single_experiment_from_args(args) -> Tuple[str, GomachParams]:
    wp_us = int(args.wp_ms) * US_PER_MS
    params = GomachParams(
        cp_duration_us=wp_us,
        cp_duration_max_us=int(args.max_wp_mult) * wp_us,
        superframe_duration_us=int(args.sf_wp_mult) * wp_us,
        cp_extend_threshold=int(args.cp_extend_threshold),
        tx_busy_threshold=int(args.tx_busy_threshold),
        max_alloc_sender_num=int(args.max_alloc_sender_num),
    )
    exp_name = f"TIMING_3D_CP{params.cp_duration_us}_MAX{params.cp_duration_max_us}_SF{params.superframe_duration_us}"
    return exp_name, params


# -----------------------------
# Apply reconfiguration via serial FIFO
# -----------------------------
def send_serial_command(cmd_fifo: Path, cmd_lock: Path, line: str) -> None:
    cmd_fifo = Path(cmd_fifo)
    cmd_lock = Path(cmd_lock)
    if not cmd_fifo.exists():
        raise FileNotFoundError(f"serial cmd fifo not found: {cmd_fifo}")

    cmd_lock.parent.mkdir(parents=True, exist_ok=True)
    with open(cmd_lock, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            with open(cmd_fifo, "w", buffering=1, encoding="utf-8") as ff:
                ff.write(line.rstrip("\n") + "\n")
                ff.flush()
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def send_runtime_cfg(
    node: str,
    cfg: NodeAppliedCfg,
    cmd_fifo: Path,
    cmd_lock: Path,
    *,
    prefix: str = "[APPLY]",
) -> None:
    node = str(node).strip()
    if not node:
        return
    node_id = node.split("-", 1)[1] if node.startswith("m3-") else node
    max_alloc = int(FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS) if int(cfg.use_tdma) != 0 else 0
    line = f"m3-{node_id};gomach_reconf {int(cfg.cp_us)} {int(cfg.sf_us)} {int(cfg.cp_max_us)} {max_alloc} {int(cfg.use_tdma)}"
    print(f"{prefix} {line}")
    send_serial_command(cmd_fifo, cmd_lock, line)


def resolve_runtime_max_alloc(
    row: Dict[str, str],
    *,
    prev_cfg: Optional[NodeAppliedCfg] = None,
    default_tdma_max_alloc: int = 0,
) -> int:
    try:
        use_tdma = int(float(row.get("use_tdma", 0)))
    except Exception:
        use_tdma = 0

    if use_tdma == 0:
        return 0

    return int(FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS)

def apply_recommendations_csv(
    reco_csv: Path,
    cmd_fifo: Path,
    cmd_lock: Path,
    *,
    node_last_cfg: Optional[Dict[str, NodeAppliedCfg]] = None,
    default_tdma_max_alloc: int = 0,
    apply_all: bool = False,
) -> int:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        print(f"[APPLY] reco csv missing: {reco_csv}")
        return 0

    required_cols = {
        "node",
        "CONFIG_GNRC_GOMACH_CP_DURATION_US",
        "GNRC_GOMACH_CP_DURATION_MAX_US",
        "CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US",
        "use_tdma",
    }

    sent = 0
    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise RuntimeError(f"[APPLY] reco csv has no header: {reco_csv}")

        headers = set(reader.fieldnames)
        missing = sorted(required_cols - headers)
        if missing:
            raise RuntimeError(f"[APPLY] reco csv missing columns {missing}. Have columns={reader.fieldnames}")

        has_affected = "affected" in headers

        for row in reader:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            node_id = node.split("-", 1)[1] if node.startswith("m3-") else node

            cp_us = int(float(row["CONFIG_GNRC_GOMACH_CP_DURATION_US"]))
            cp_max_us = int(float(row["GNRC_GOMACH_CP_DURATION_MAX_US"]))
            sf_us = int(float(row["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"]))
            use_tdma = int(float(row["use_tdma"]))

            prev_cfg = None if node_last_cfg is None else node_last_cfg.get(node)
            max_alloc = resolve_runtime_max_alloc(
                row,
                prev_cfg=prev_cfg,
                default_tdma_max_alloc=default_tdma_max_alloc,
            )

            line = f"m3-{node_id};gomach_reconf {cp_us} {sf_us} {cp_max_us} {max_alloc} {use_tdma}"
            print(f"[APPLY] {line}")
            send_serial_command(cmd_fifo, cmd_lock, line)
            sent += 1

    return sent



def extract_tdma_max_alloc_from_reco_csv(reco_csv: Path) -> Optional[int]:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return None

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return None

        vals: List[int] = []
        for row in reader:
            raw = row.get("recommended_slots", row.get("recommended_max_alloc", row.get("max_alloc", "")))
            if raw in (None, ""):
                continue
            try:
                vals.append(max(0, int(float(raw))))
            except Exception:
                continue

    if not vals:
        return None
    return int(vals[0])     

def write_tdma_runtime_csv(
    out_csv: Path,
    *,
    nodes: List[str],
    max_alloc: int,
    action: str,
    trigger_node: str,
    trigger_burstiness: float,
) -> Path:
    out_csv = Path(out_csv)
    out_csv.parent.mkdir(parents=True, exist_ok=True)

    max_alloc = max(0, int(max_alloc))
    cp_us = int(FIXED_TDMA_CP_US)
    cp_max_us = int(FIXED_TDMA_CP_MAX_US)
    sf_us = int(compute_tdma_sf_us(max_alloc))
    fieldnames = [
        "node",
        "affected",
        "action",
        "trigger_node",
        "trigger_burstiness",
        "recommended_slots",
        "max_alloc",
        "recommended_max_alloc",
        "CONFIG_GNRC_GOMACH_CP_DURATION_US",
        "GNRC_GOMACH_CP_DURATION_MAX_US",
        "CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US",
        "use_tdma",
    ]

    with open(out_csv, "w", encoding="utf-8", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for node in sorted({str(n).strip() for n in nodes if str(n).strip()}):
            writer.writerow({
                "node": node,
                "affected": 1,
                "action": action,
                "trigger_node": trigger_node,
                "trigger_burstiness": f"{float(trigger_burstiness):.6f}",
                "recommended_slots": max_alloc,
                "max_alloc": int(FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS),
                "recommended_max_alloc": int(FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS),
                "CONFIG_GNRC_GOMACH_CP_DURATION_US": cp_us,
                "GNRC_GOMACH_CP_DURATION_MAX_US": cp_max_us,
                "CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US": sf_us,
                "use_tdma": 1,
            })
    return out_csv


def parse_tdma_reco_action(reco_csv: Path) -> Optional[str]:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return None
    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return None
        for row in reader:
            action = (row.get("action") or "").strip()
            if action:
                return action
    return None


def parse_nodes_expr(nodes_expr: str) -> List[str]:
    out: List[str] = []
    for part in str(nodes_expr).split("+"):
        part = part.strip()
        if not part:
            continue
        m = re.fullmatch(r"(?:m3-)?(\d+)-(\d+)", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            lo, hi = sorted((a, b))
            out.extend([f"m3-{x}" for x in range(lo, hi + 1)])
            continue
        if part.startswith("m3-"):
            out.append(part)
        else:
            out.append(f"m3-{part}")
    return sorted(set(out))


def read_reco_configs(
    reco_csv: Path,
    *,
    prev_cfgs: Optional[Dict[str, NodeAppliedCfg]] = None,
    default_tdma_max_alloc: int = 0,
) -> Dict[str, NodeAppliedCfg]:
    reco_csv = Path(reco_csv)
    out: Dict[str, NodeAppliedCfg] = {}
    if not reco_csv.exists():
        return out

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return out

        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue
            try:
                cp_us = int(float(row["CONFIG_GNRC_GOMACH_CP_DURATION_US"]))
                cp_max_us = int(float(row["GNRC_GOMACH_CP_DURATION_MAX_US"]))
                sf_us = int(float(row["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"]))
                use_tdma = int(float(row.get("use_tdma", 0)))
                prev_cfg = None if prev_cfgs is None else prev_cfgs.get(node)
                max_alloc = resolve_runtime_max_alloc(
                    row,
                    prev_cfg=prev_cfg,
                    default_tdma_max_alloc=default_tdma_max_alloc,
                )
            except Exception:
                continue

            out[node] = NodeAppliedCfg(
                cp_us=cp_us,
                sf_us=sf_us,
                cp_max_us=cp_max_us,
                max_alloc=max_alloc,
                use_tdma=use_tdma,
            )
    return out


def reco_is_infeasible(reco_csv: Path) -> bool:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return True

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return True
        rows = list(r)
        if not rows:
            return True

        headers = set(r.fieldnames)
        for row in rows:
            if "feasible" in headers:
                try:
                    if int(float(row.get("feasible", "1"))) == 0:
                        return True
                except Exception:
                    pass
            if "status" in headers:
                status = (row.get("status") or "").strip().lower()
                if status in {"infeasible", "no_feasible"}:
                    return True
            if "reason" in headers:
                reason = (row.get("reason") or "").strip().lower()
                if "infeasible" in reason or "no feasible" in reason:
                    return True

    return False


def reco_is_same_as_last_applied(
    reco_csv: Path,
    node_last_cfg: Dict[str, NodeAppliedCfg],
    *,
    apply_all: bool,
) -> bool:
    reco_cfg = read_reco_configs(reco_csv, prev_cfgs=node_last_cfg)
    if not reco_cfg:
        return False

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return False
        headers = set(r.fieldnames)
        has_affected = "affected" in headers

        matched_any = False
        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            new_cfg = reco_cfg.get(node)
            old_cfg = node_last_cfg.get(node)
            if new_cfg is None or old_cfg is None:
                return False
            if new_cfg != old_cfg:
                return False
            matched_any = True

    return matched_any


def reco_uses_tdma(
    reco_csv: Path,
    *,
    apply_all: bool,
) -> bool:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return False

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return False

        headers = set(r.fieldnames)
        has_affected = "affected" in headers
        if "use_tdma" not in headers:
            return False

        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            try:
                if int(float(row.get("use_tdma", "0"))) == 1:
                    return True
            except Exception:
                continue

    return False

def force_non_tdma_in_reco_csv(
    reco_csv: Path,
    *,
    apply_all: bool,
) -> int:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return 0

    with open(reco_csv, "r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return 0
        rows = list(reader)
        fieldnames = list(reader.fieldnames)

    if "use_tdma" not in fieldnames:
        fieldnames.append("use_tdma")
    if "max_alloc" not in fieldnames:
        fieldnames.append("max_alloc")

    has_affected = "affected" in fieldnames
    updated = 0

    for row in rows:
        node = (row.get("node") or "").strip()
        if not node:
            continue

        if (not apply_all) and has_affected:
            try:
                if int(float(row.get("affected", "0"))) != 1:
                    continue
            except Exception:
                continue

        row["use_tdma"] = "0"
        row["max_alloc"] = "0"
        updated += 1

    with open(reco_csv, "w", encoding="utf-8", errors="replace", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return updated


def force_tdma_in_reco_csv(
    reco_csv: Path,
    *,
    forced_max_alloc: int,
    apply_all: bool,
) -> int:
    reco_csv = Path(reco_csv)
    if not reco_csv.exists():
        return 0

    with open(reco_csv, "r", encoding="utf-8", errors="replace", newline="") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            return 0
        rows = list(reader)
        fieldnames = list(reader.fieldnames)

    if "use_tdma" not in fieldnames:
        fieldnames.append("use_tdma")
    if "CONFIG_GNRC_GOMACH_CP_DURATION_US" not in fieldnames:
        fieldnames.append("CONFIG_GNRC_GOMACH_CP_DURATION_US")
    if "GNRC_GOMACH_CP_DURATION_MAX_US" not in fieldnames:
        fieldnames.append("GNRC_GOMACH_CP_DURATION_MAX_US")
    if "CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US" not in fieldnames:
        fieldnames.append("CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US")
    if "max_alloc" not in fieldnames:
        fieldnames.append("max_alloc")

    has_affected = "affected" in fieldnames
    updated = 0

    for row in rows:
        node = (row.get("node") or "").strip()
        if not node:
            continue

        if (not apply_all) and has_affected:
            try:
                if int(float(row.get("affected", "0"))) != 1:
                    continue
            except Exception:
                continue

        max_alloc = max(0, int(forced_max_alloc))
        row["use_tdma"] = "1"
        row["CONFIG_GNRC_GOMACH_CP_DURATION_US"] = str(int(FIXED_TDMA_CP_US))
        row["GNRC_GOMACH_CP_DURATION_MAX_US"] = str(int(FIXED_TDMA_CP_MAX_US))
        row["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"] = str(int(compute_tdma_sf_us(max_alloc)))
        row["max_alloc"] = str(int(max_alloc))
        updated += 1

    with open(reco_csv, "w", encoding="utf-8", errors="replace", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)

    return updated

def update_last_cfg_from_reco_csv(
    reco_csv: Path,
    node_last_cfg: Dict[str, NodeAppliedCfg],
    *,
    default_tdma_max_alloc: int = 0,
    apply_all: bool,
) -> int:
    updated = 0
    reco_cfg = read_reco_configs(
        reco_csv,
        prev_cfgs=node_last_cfg,
        default_tdma_max_alloc=default_tdma_max_alloc,
    )
    if not reco_cfg:
        return 0

    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return 0
        headers = set(r.fieldnames)
        has_affected = "affected" in headers

        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            cfg = reco_cfg.get(node)
            if cfg is None:
                continue
            node_last_cfg[node] = cfg
            updated += 1

    return updated

def apply_global_tdma_fallback(
    *,
    all_nodes: List[str],
    trigger_node: str,
    trigger_reco_csv: Path,
    node_last_cfg: Dict[str, NodeAppliedCfg],
    mode: str,
    tdma_max_alloc: int,
    cmd_fifo: Path,
    cmd_lock: Path,
) -> int:
    sent = 0
    reco_cfg = read_reco_configs(trigger_reco_csv)
    trigger_cfg = reco_cfg.get(trigger_node)

    for node in sorted({str(n).strip() for n in all_nodes if str(n).strip()}):
        if mode == "trigger_cfg_all":
            if trigger_cfg is None:
                print(f"[FALLBACK] trigger node {trigger_node} has no proposed config in reco csv; aborting trigger_cfg_all")
                return sent
            base = trigger_cfg
        else:
            base = node_last_cfg.get(node)
            if base is None:
                print(f"[FALLBACK] node {node} has no last known config; skipping")
                continue

        max_alloc = max(0, int(tdma_max_alloc))
        sf_us = int(compute_tdma_sf_us(max_alloc))
        line = (
            f"{node};gomach_reconf "
            f"{int(FIXED_TDMA_CP_US)} {sf_us} {int(FIXED_TDMA_CP_MAX_US)} {max_alloc} 1"
        )
        print(f"[FALLBACK] {line}")
        send_serial_command(cmd_fifo, cmd_lock, line)

        node_last_cfg[node] = NodeAppliedCfg(
            cp_us=int(FIXED_TDMA_CP_US),
            sf_us=int(compute_tdma_sf_us(max_alloc)),
            cp_max_us=int(FIXED_TDMA_CP_MAX_US),
            max_alloc=max_alloc,
            use_tdma=1,
        )
        sent += 1

    return sent


# Lock prevents concurrent in-process recommender calls from racing on sys.argv
_reco_argv_lock = threading.Lock()

# Only one reco job runs at a time; prevents stacking while tail_follow drains.
_reco_job_lock = threading.Lock()

# -----------------------------
# Recommender runner (in-process)
# -----------------------------
def run_recommender(
    *,
    recommender_mod,
    recommender_py: Path,
    bundle: Path,
    exp_folder: Path,
    out_csv: Path,
    interval_s: float,
    n_last: int,
    pdr_target: float,
    extra_args: List[str],
    mode: str = "recommend-lastN",
) -> int:
    if not hasattr(recommender_mod, "main"):
        raise RuntimeError("Recommender module has no main()")

    argv = [
        str(recommender_py),
        "--mode", str(mode),
        "--bundle", str(bundle),
        "--exp-folder", str(exp_folder),
        "--out", str(out_csv),
        "--interval", str(interval_s),
        "--n-last", str(n_last),
        "--start", "0",
        "--pdr-target", str(pdr_target),
    ] + (extra_args or [])

    print("\n[RECO] running:", " ".join(argv))

    with _reco_argv_lock:
        old_argv = sys.argv
        try:
            sys.argv = argv
            try:
                recommender_mod.main()
                return 0
            except SystemExit as e:
                code = e.code
                if code is None:
                    return 0
                if isinstance(code, int):
                    return int(code)
                return 1
        finally:
            sys.argv = old_argv


# -----------------------------
# Predictor call: avg predicted PDR over next H (per node)
# -----------------------------

def predict_avg_pdr_nextH_for_node(
    *,
    predict_mod,
    node_csv: Path,
    interval_s: float,
    agg_windows: int,
    strict_features: bool,
    clip_outputs: bool,
    ewma_span: Optional[float],
    H: int,
    rollout_mode: str = "ar",
    calib_every: int = 1,
    # current config from manager state
    cp_us: float,
    max_us: float,
    sf_us: float,
    # single-bundle legacy mode
    pred_bundle_path: Optional[Path] = None,
    # dual-bundle gated mode
    pred_periodic_bundle_path: Optional[Path] = None,
    pred_burst_bundle_path: Optional[Path] = None,
    gate_burstiness_col: str = "app_burstiness",
    gate_threshold: float = 0.5,
) -> Optional[float]:

    df = pd.read_csv(node_csv).replace([np.inf, -np.inf], np.nan)
    if df.empty or len(df) < 2:
        return None

    if "node" not in df.columns:
        df["node"] = node_csv.stem
    df["node"] = df["node"].astype(str)

    if "t_ms" not in df.columns:
        df["t_ms"] = np.arange(len(df), dtype=float)
    df["t_ms"] = pd.to_numeric(df["t_ms"], errors="coerce")

    prepared_df = predict_mod.prepare_state_frame(
        node_df=df,
        interval_s=float(interval_s),
        agg_windows_n=int(agg_windows),
    )

    # -------------------------
    # Legacy single-bundle mode
    # -------------------------
    if pred_bundle_path is not None:
        bundle = cached_joblib_load(str(pred_bundle_path))
        models = bundle["models"]
        meta = bundle.get("meta", {})
        feature_cols = list(meta.get("features") or [])
        if not feature_cols:
            raise RuntimeError("Prediction bundle meta has no 'features'.")

        medians = dict(meta.get("medians", {}))
        do_clip = bool(clip_outputs) or bool(meta.get("clip_outputs", False))

        feature_mode = predict_mod.infer_feature_mode("auto", feature_cols, meta)

        feat_df = predict_mod.build_feature_frame_delta(
            node_df=df,
            feature_cols=feature_cols,
            medians=medians,
            interval_s=float(interval_s),
            strict_features=bool(strict_features),
            agg_windows_n=int(agg_windows),
            feature_mode=feature_mode,
            cp_us=float(cp_us) if feature_mode == "config-based" else None,
            max_us=float(max_us) if feature_mode == "config-based" else None,
            sf_us=float(sf_us) if feature_mode == "config-based" else None,
            prepared_df=prepared_df,
        )

        pred_pdr, _ = predict_mod.run_rollout(
            models=models,
            feat_df=feat_df,
            feature_cols=list(feature_cols),
            clip_outputs=bool(do_clip),
            mode=str(rollout_mode),
            calib_every=int(calib_every),
            ewma_span=ewma_span,
        )

        pred_pdr = pd.to_numeric(pd.Series(pred_pdr), errors="coerce").dropna().values
        if len(pred_pdr) == 0:
            return None
        return float(np.mean(pred_pdr[-int(H):]))

    # -------------------------
    # New dual-bundle gated mode
    # -------------------------
    if pred_periodic_bundle_path is None or pred_burst_bundle_path is None:
        raise RuntimeError("No prediction bundle(s) configured.")

    periodic_bundle = cached_joblib_load(str(pred_periodic_bundle_path))
    burst_bundle = cached_joblib_load(str(pred_burst_bundle_path))

    periodic_models = periodic_bundle["models"]
    periodic_meta = periodic_bundle.get("meta", {})
    periodic_features = list(periodic_meta.get("features") or [])
    periodic_medians = dict(periodic_meta.get("medians", {}))
    periodic_clip = bool(clip_outputs) or bool(periodic_meta.get("clip_outputs", False))
    periodic_mode = predict_mod.infer_feature_mode("auto", periodic_features, periodic_meta)

    burst_models = burst_bundle["models"]
    burst_meta = burst_bundle.get("meta", {})
    burst_features = list(burst_meta.get("features") or [])
    burst_medians = dict(burst_meta.get("medians", {}))
    burst_clip = bool(clip_outputs) or bool(burst_meta.get("clip_outputs", False))
    burst_mode = predict_mod.infer_feature_mode("auto", burst_features, burst_meta)

    periodic_feat_df = predict_mod.build_feature_frame_delta(
        node_df=df,
        feature_cols=periodic_features,
        medians=periodic_medians,
        interval_s=float(interval_s),
        strict_features=bool(strict_features),
        agg_windows_n=int(agg_windows),
        feature_mode=periodic_mode,
        cp_us=float(cp_us) if periodic_mode == "config-based" else None,
        max_us=float(max_us) if periodic_mode == "config-based" else None,
        sf_us=float(sf_us) if periodic_mode == "config-based" else None,
        prepared_df=prepared_df,
    )

    burst_feat_df = predict_mod.build_feature_frame_delta(
        node_df=df,
        feature_cols=burst_features,
        medians=burst_medians,
        interval_s=float(interval_s),
        strict_features=bool(strict_features),
        agg_windows_n=int(agg_windows),
        feature_mode=burst_mode,
        cp_us=float(cp_us) if burst_mode == "config-based" else None,
        max_us=float(max_us) if burst_mode == "config-based" else None,
        sf_us=float(sf_us) if burst_mode == "config-based" else None,
        prepared_df=prepared_df,
    )

    regime, gate_value = predict_mod.select_regime_from_state(
        prepared_df=prepared_df,
        burstiness_col=str(gate_burstiness_col),
        threshold=float(gate_threshold),
    )

    print(
        f"[PRED-GATE] node={node_csv.stem} "
        f"{gate_burstiness_col}={gate_value:.6f} "
        f"threshold={float(gate_threshold):.6f} regime={regime}"
    )

    if regime == "burst":
        feat_df = burst_feat_df
        models = burst_models
        feature_cols = burst_features
        do_clip = burst_clip
    else:
        feat_df = periodic_feat_df
        models = periodic_models
        feature_cols = periodic_features
        do_clip = periodic_clip

    pred_pdr, _ = predict_mod.run_rollout(
        models=models,
        feat_df=feat_df,
        feature_cols=list(feature_cols),
        clip_outputs=bool(do_clip),
        mode=str(rollout_mode),
        calib_every=int(calib_every),
        ewma_span=ewma_span,
    )

    pred_pdr = pd.to_numeric(pd.Series(pred_pdr), errors="coerce").dropna().values
    if len(pred_pdr) == 0:
        return None

    return float(np.mean(pred_pdr[-int(H):]))

def run_exp_and_capture_info(exp_cmd: List[str], info: ExpInfo) -> int:
    proc = subprocess.Popen(
        exp_cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        bufsize=1,
        universal_newlines=True,
        env={**os.environ, "PYTHONUNBUFFERED": "1"},
    )

    tail = deque(maxlen=160)
    assert proc.stdout is not None
    for line in proc.stdout:
        print(line, end="")
        tail.append(line.rstrip("\n"))
        if info.exp_id is None:
            m = EXP_ID_RE.search(line)
            if m:
                info.exp_id = m.group(1).strip()

    rc = proc.wait()
    if rc != 0:
        print(f"\n[DEBUG] exp.sh exited rc={rc}. Last output lines:")
        for l in tail:
            print(l)
    return rc

def get_affected_nodes(reco_csv: Path, apply_all: bool = False) -> List[str]:
    nodes = []
    with open(reco_csv, "r", encoding="utf-8", errors="replace") as f:
        r = csv.DictReader(f)
        if not r.fieldnames:
            return nodes
        has_affected = "affected" in r.fieldnames
        for row in r:
            node = (row.get("node") or "").strip()
            if not node:
                continue
            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", 0))) != 1:
                        continue
                except Exception:
                    continue
            nodes.append(node)
    return nodes
# -----------------------------
# Main
# -----------------------------
@dataclass
class NodeTriggerState:
    under_count: int = 0
    cooldown_left: int = 0
    pred_under_count: int = 0
    # pred_cooldown_left: int = 0
    # win_idx: int = 0                 # counts “windows” (valid pdr_win samples)
    # last_reconf_win: int = -10**9    # last window index when reconf happened


EXP_ID_RE = re.compile(r"\(id=([0-9]+)\)")

@dataclass
class ExpInfo:
    exp_name: str
    exp_id: Optional[str] = None

class TeeStream:
    """Thread-safe: both the main loop and background reco/predict threads
    write through this without interleaving output."""
    def __init__(self, orig, log_fh):
        self.orig = orig
        self.log_fh = log_fh
        self._lock = threading.Lock()

    def write(self, s: str) -> int:
        with self._lock:
            n = self.orig.write(s)
            self.orig.flush()
            self.log_fh.write(s)
            self.log_fh.flush()
        return n

    def flush(self) -> None:
        with self._lock:
            self.orig.flush()
            self.log_fh.flush()


def mark_cooldown_for_nodes(
    nodes: List[str],
    trig_state: Dict[str, "NodeTriggerState"],
    *,
    cooldown: int,
) -> int:
    marked = 0
    for node in sorted({str(n).strip() for n in nodes if str(n).strip()}):
        st = trig_state.setdefault(node, NodeTriggerState())
        st.cooldown_left = int(cooldown)
        st.under_count = 0
        st.pred_under_count = 0
        marked += 1
    return marked


def split_nodes_by_cooldown(
    nodes: List[str],
    trig_state: Dict[str, "NodeTriggerState"],
) -> Tuple[List[str], List[str]]:
    ready, blocked = [], []
    for node in sorted({str(n).strip() for n in nodes if str(n).strip()}):
        st = trig_state.setdefault(node, NodeTriggerState())
        if st.cooldown_left > 0:
            blocked.append(node)
        else:
            ready.append(node)
    return ready, blocked

def main() -> None:
    ap = argparse.ArgumentParser()

    # exp.sh
    ap.add_argument("--exp-sh", default="./exp.sh")
    ap.add_argument("--login", default="mahmod")
    ap.add_argument("--site", default="grenoble")
    ap.add_argument("--archi", default="m3")
    ap.add_argument("--duration-min", default="60")
    ap.add_argument("--fir-path", required=True)
    ap.add_argument("--nodes", required=True)
    ap.add_argument("--name", default="", help="Override EXP_NAME")

    ap.add_argument("--root-node", default="m3-176")
    ap.add_argument("--root-ip", default="2001:db8::1")  # root link-local (used for hops)
    ap.add_argument("--start-c-interval-ms", type=int, default=500,
                    help="Continuous phase packet interval in ms. Use 0 to skip sending the start command.")
    ap.add_argument("--start-x-min", default="10",
                    help="Duration of the first continuous phase in minutes (supports fractional values).")
    ap.add_argument("--start-b-interval-ms", type=int, default=2,
                    help="Intra-burst packet interval in ms during the bursty phase.")
    ap.add_argument("--start-y-min", default="25",
                    help="Duration of the bursty phase in minutes (supports fractional values).")
    ap.add_argument("--start-z-min", default="60",
                    help="Duration of the final continuous phase in minutes (supports fractional values).")
    ap.add_argument("--start-burst-pkts", type=int, default=30,
                    help="Packets sent in each burst during the bursty phase.")
    ap.add_argument("--start-burst-period-ms", type=int, default=20000,
                    help="Time between two burst launches in ms.")
    ap.add_argument("--start-period-ms", type=int, default=None,
                    help="Deprecated alias for --start-c-interval-ms.")

    # Online pipeline settings
    ap.add_argument("--from-start", action="store_true")
    ap.add_argument("--interval", type=float, default=30.0)

    # Triggering
    ap.add_argument("--pdr-target", type=float, default=0.80)
    ap.add_argument("--patience", type=int, default=3)
    ap.add_argument("--cooldown", type=int, default=5)
    ap.add_argument("--n-last", type=int, default=10)

    # Reco
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--avg-recommender", required=True)
    ap.add_argument("--extra-reco-args", nargs=argparse.REMAINDER, default=[])

    # Apply online
    ap.add_argument("--apply-reco", action="store_true")
    ap.add_argument("--apply-all", action="store_true")
    ap.add_argument("--burstiness-threshold", type=float, default=0.5,
                    help="Enter burst-driven TDMA immediately if any node reports app burstiness above this threshold; restore normal configs when all known nodes are at or below it.")
    ap.add_argument("--burst-tdma-max-alloc", type=int, default=FIXED_TDMA_MAX_ALLOC_SLOTS,
                    help="Fallback max_alloc used while burstiness-driven TDMA is active when the TDMA recommender cannot produce a valid slot count.")
    ap.add_argument("--tdma-bundle", required=True,
                    help="Bundle for the TDMA max_alloc recommender.")
    ap.add_argument("--tdma-recommender", required=True,
                    help="Python recommender script supporting --mode recommend-tdma-lastN.")
    ap.add_argument("--tdma-alloc-min", type=int, default=10)
    ap.add_argument("--tdma-alloc-max", type=int, default=100)
    ap.add_argument("--tdma-alloc-step", type=int, default=5)
    ap.add_argument("--tdma-burst-agg", default="last", choices=["mean", "max", "last"],
                    help="Aggregation used by the TDMA slot recommender for app_burstiness over the last N windows.")
    ap.add_argument("--tdma-on-patience", type=int, default=3,
                    help="Enter TDMA when one node reports app_burstiness > threshold for this many consecutive UDP_METRICS windows.")
    ap.add_argument("--tdma-off-patience", type=int, default=3,
                    help="Exit TDMA when the OFF quorum is satisfied for this many consecutive decision rounds.")
    ap.add_argument("--tdma-on-node-ratio", type=float, default=0.0,
                    help="Fraction of evaluated non-root nodes required for TDMA ON. 0.0 keeps the legacy one-node trigger.")
    ap.add_argument("--tdma-off-node-ratio", type=float, default=0.9,
                    help="Fraction of evaluated non-root nodes required for TDMA OFF. 1.0 means all evaluated non-root nodes.")


    # GoMacH params (compile-time for exp.sh)
    ap.add_argument("--wp-ms", type=int, default=10)
    ap.add_argument("--max-wp-mult", type=int, default=3)
    ap.add_argument("--sf-wp-mult", type=int, default=40)
    ap.add_argument("--cp-extend-threshold", type=int, default=5)
    ap.add_argument("--tx-busy-threshold", type=int, default=5)
    ap.add_argument("--max-alloc-sender-num", type=int, default=0)
    ap.add_argument("--board", default="iotlab-m3")
    ap.add_argument("--bash-trace", action="store_true")
    ap.add_argument("--exp-extra", nargs=argparse.REMAINDER, default=[])

    # Feature builder
    ap.add_argument("--feat-ewma-span", type=int, default=5,
                    help="EWMA span for online feature CSVs (must match your training extraction).")
    ap.add_argument("--feat-out", default="./csv_feat_rt",
                    help="Output base dir for feature-rich per-node CSVs.")

    # Proactive prediction trigger
    ap.add_argument("--pred-trigger", action="store_true")
    ap.add_argument("--pred-bundle", default="",
                help="Single prediction bundle (legacy path). Leave empty when using dual gated mode.")
    ap.add_argument("--pred-periodic-bundle", default="",
                    help="Periodic prediction bundle used when burstiness <= threshold.")
    ap.add_argument("--pred-burst-bundle", default="",
                    help="Burst prediction bundle used when burstiness > threshold.")
    ap.add_argument("--predict-script", default="./predict_next_delta_gated_two_models.py")
    ap.add_argument("--pred-gate-burstiness-col", default="app_burstiness",
                    choices=["app_burstiness", "mac_burstiness", "none"])

    ap.add_argument("--pred-gate-threshold", type=float, default=0.5)
    ap.add_argument("--pred-h", type=int, default=5)
    ap.add_argument("--pred-rollout", choices=["teacher", "ar", "ar_calib"], default="ar_calib")
    ap.add_argument("--pred-calib-every", type=int, default=2)
    ap.add_argument("--pred-ewma-span", type=float, default=5.0)
    ap.add_argument("--pred-agg-windows", type=int, default=1)
    ap.add_argument("--pred-cap-kmax", type=int, default=11)
    ap.add_argument("--pred-strict-features", action="store_true")
    ap.add_argument("--pred-clip-outputs", action="store_true")
    ap.add_argument("--pred-cooldown", type=int, default=5)
    ap.add_argument("--stop-updates-after-tdma", action="store_true",
                    help="After TDMA is latched, freeze all future runtime updates (prediction/reactive/recommendation).")
    # ap.add_argument("--reconf-min-gap", type=int, default=5,
    #             help="Minimum number of NEW windows before the same node can be reconfigured again.")

    args = ap.parse_args()
    runtime_control_enabled = bool(args.apply_reco or args.pred_trigger)

    if not runtime_control_enabled:
        print("[MODE] runtime prediction/recommendation disabled "
            "(both --apply-reco and --pred-trigger are off)")

    if args.start_period_ms is not None:
        args.start_c_interval_ms = int(args.start_period_ms)

    if args.pred_trigger:
        dual_pred = bool(args.pred_periodic_bundle or args.pred_burst_bundle)

        if dual_pred:
            if not args.pred_periodic_bundle or not args.pred_burst_bundle:
                raise SystemExit(
                    "ERROR: dual prediction mode requires both "
                    "--pred-periodic-bundle and --pred-burst-bundle"
                )
            if args.pred_bundle:
                raise SystemExit(
                    "ERROR: use either --pred-bundle or "
                    "(--pred-periodic-bundle and --pred-burst-bundle), not both"
                )
        else:
            if not args.pred_bundle:
                raise SystemExit("ERROR: --pred-trigger requires --pred-bundle")

    exp_sh = Path(args.exp_sh).resolve()
    if not exp_sh.exists():
        raise SystemExit(f"ERROR: exp.sh not found: {exp_sh}")

    app_dir = Path(args.fir_path).resolve()
    if not app_dir.is_dir():
        raise SystemExit(f"ERROR: fir-path is not a directory: {app_dir}")

    recommender_mod = None
    tdma_recommender_mod = None
    predict_mod = None

    recommender_py = Path(args.avg_recommender).resolve()
    bundle = Path(args.bundle).resolve()
    tdma_recommender_py = Path(args.tdma_recommender).resolve()
    tdma_bundle = Path(args.tdma_bundle).resolve()
    pred_bundle_path = None
    pred_periodic_bundle_path = None
    pred_burst_bundle_path = None

    if runtime_control_enabled:
        if not recommender_py.exists():
            raise SystemExit(f"ERROR: avg_recommender.py not found: {recommender_py}")
        if not bundle.exists():
            raise SystemExit(f"ERROR: bundle not found: {bundle}")
        if not tdma_recommender_py.exists():
            raise SystemExit(f"ERROR: tdma recommender script not found: {tdma_recommender_py}")
        if not tdma_bundle.exists():
            raise SystemExit(f"ERROR: tdma bundle not found: {tdma_bundle}")

        recommender_mod = load_recommender_module(recommender_py)
        tdma_recommender_mod = load_recommender_module(tdma_recommender_py)
        _ = cached_joblib_load(str(bundle))
        _ = cached_joblib_load(str(tdma_bundle))

    if args.pred_trigger:
        predict_py = Path(args.predict_script).resolve()
        if not predict_py.exists():
            raise SystemExit(f"ERROR: predict script not found: {predict_py}")

        use_dual_pred = bool(args.pred_periodic_bundle or args.pred_burst_bundle)

        if use_dual_pred:
            pred_periodic_bundle_path = Path(args.pred_periodic_bundle).resolve()
            pred_burst_bundle_path = Path(args.pred_burst_bundle).resolve()

            if not pred_periodic_bundle_path.exists():
                raise SystemExit(f"ERROR: periodic pred bundle not found: {pred_periodic_bundle_path}")
            if not pred_burst_bundle_path.exists():
                raise SystemExit(f"ERROR: burst pred bundle not found: {pred_burst_bundle_path}")

            _ = cached_joblib_load(str(pred_periodic_bundle_path))
            _ = cached_joblib_load(str(pred_burst_bundle_path))
        else:
            pred_bundle_path = Path(args.pred_bundle).resolve()
            if not pred_bundle_path.exists():
                raise SystemExit(f"ERROR: pred bundle not found: {pred_bundle_path}")

            _ = cached_joblib_load(str(pred_bundle_path))

        predict_mod = load_predict_module(predict_py)

    exp_name_auto, params = build_single_experiment_from_args(args)
    exp_name = args.name.strip() or exp_name_auto

    exp_args = [
        "-u", args.login,
        "-s", args.site,
        "-d", str(args.duration_min),
        "--fir-path", str(app_dir),
        "-n", str(args.nodes),
        "--archi", str(args.archi),
        "--board", str(args.board),
        "--name", exp_name,

        "--cp-duration-us", str(params.cp_duration_us),
        "--cp-duration-max-us", str(params.cp_duration_max_us),
        "--superframe-duration-us", str(params.superframe_duration_us),
        "--cp-extend-threshold", str(params.cp_extend_threshold),
        "--tx-busy-threshold", str(params.tx_busy_threshold),
        "--max-alloc-sender-num", str(params.max_alloc_sender_num),

        "--root-node", str(args.root_node),
        "--root-ip", str(args.root_ip),
        "--start-c-interval-ms", str(args.start_c_interval_ms),
        "--start-x-min", str(args.start_x_min),
        "--start-b-interval-ms", str(args.start_b_interval_ms),
        "--start-y-min", str(args.start_y_min),
        "--start-z-min", str(args.start_z_min),
        "--start-burst-pkts", str(args.start_burst_pkts),
        "--start-burst-period-ms", str(args.start_burst_period_ms),
    ] + list(args.exp_extra or [])

    exp_cmd = (["bash", "-x", str(exp_sh)] if args.bash_trace else ["bash", str(exp_sh)]) + exp_args

    # ---- logging setup (pending -> exp_run_{id}.log)
    logs_rt = Path("./logs_rt").resolve()
    logs_rt.mkdir(parents=True, exist_ok=True)

    tmp_early = logs_rt / f"exp_run_pending_{int(time.time())}.log"
    early_fh = open(tmp_early, "w", encoding="utf-8")

    orig_stdout = sys.stdout
    orig_stderr = sys.stderr
    sys.stdout = TeeStream(orig_stdout, early_fh)
    sys.stderr = TeeStream(orig_stderr, early_fh)

    info = ExpInfo(exp_name=exp_name)
    exp_done = threading.Event()
    exp_rc_holder = {"rc": 0}

    def exp_thread():
        rc = run_exp_and_capture_info(exp_cmd, info)
        exp_rc_holder["rc"] = rc
        exp_done.set()

    t = threading.Thread(target=exp_thread, daemon=True)
    t.start()
    print("[EXP_CMD]", " ".join(exp_cmd))

    while not exp_done.is_set():
        if info.exp_id:
            break
        time.sleep(0.2)

    if not info.exp_id:
        t.join()
        early_fh.flush()
        early_fh.close()
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        raise SystemExit(f"ERROR: exp.sh ended before EXP_ID parsed (rc={exp_rc_holder['rc']}). See: {tmp_early}")

    exp_id = info.exp_id
    final_log = logs_rt / f"exp_run_{exp_id}.log"
    final_fh = open(final_log, "w", encoding="utf-8")
    early_fh.flush()
    early_fh.close()
    with open(tmp_early, "r", encoding="utf-8", errors="replace") as rf:
        final_fh.write(rf.read())
    final_fh.flush()
    try:
        tmp_early.unlink()
    except Exception:
        pass

    sys.stdout = TeeStream(orig_stdout, final_fh)
    sys.stderr = TeeStream(orig_stderr, final_fh)

    print(f"\n[LOG] Combined run log: {final_log}")
    print(f"[LOG] EXP_NAME={exp_name} EXP_ID={exp_id}")

    logdir = Path("./logs") / f"{exp_name}_{exp_id}"
    logfile = logdir / f"serial_{exp_name}_{exp_id}.log"
    cmd_fifo = logdir / f"serial_cmd_{exp_id}.fifo"
    cmd_lock = logdir / f"serial_cmd_{exp_id}.lock"

    print(f"[MONITOR] logfile : {logfile}")
    if args.apply_reco:
        print(f"[MONITOR] cmd fifo : {cmd_fifo}")
        print(f"[MONITOR] cmd lock : {cmd_lock}")

    deadline = time.time() + 600
    while not logfile.exists():
        if exp_done.is_set():
            raise SystemExit(f"ERROR: exp.sh finished but logfile never appeared: {logfile}")
        if time.time() > deadline:
            raise SystemExit(f"ERROR: logfile did not appear within 10 minutes: {logfile}")
        time.sleep(0.5)

    # Feature output folder (THIS becomes the predictor exp-folder)
    feat_outdir = Path(args.feat_out).resolve() / f"{exp_name}_{exp_id}"
    feat_writer = PerNodeFeatureCSVWriter(feat_outdir)

    # online topology maps
    node_to_ip = dict(STATIC_NODE_IP)
    ip_to_node = dict(STATIC_IP_TO_NODE)
    node_parent_ip: Dict[str, str] = {}

    # node states
    feat_state: Dict[str, OnlineNodeFeatState] = {}
    trig_state: Dict[str, NodeTriggerState] = {}
    last_pdr_win: Dict[str, deque] = {}

    experiment_nodes = parse_nodes_expr(str(args.nodes))

    initial_use_tdma = 0
    initial_max_alloc = 0

    initial_node_cfg: Dict[str, NodeAppliedCfg] = {}
    for n in experiment_nodes:
        initial_node_cfg[n] = NodeAppliedCfg(
            cp_us=int(params.cp_duration_us),
            sf_us=int(params.superframe_duration_us),
            cp_max_us=int(params.cp_duration_max_us),
            max_alloc=initial_max_alloc,
            use_tdma=initial_use_tdma,
        )

    def _parse_root_nodes_for_burst_eval(value: object) -> set[str]:
        raw = str(value or "").strip()
        if not raw:
            return set()
        parts = re.split(r"[,+\s]+", raw)
        return {p.strip() for p in parts if p.strip()}

    burst_eval_excluded_nodes = _parse_root_nodes_for_burst_eval(args.root_node)
    if burst_eval_excluded_nodes:
        print(f"[BURST] excluding root node(s) from TDMA burstiness evaluation: {sorted(burst_eval_excluded_nodes)}")

    node_last_cfg: Dict[str, NodeAppliedCfg] = {
        n: NodeAppliedCfg(
            cp_us=int(cfg.cp_us),
            sf_us=int(cfg.sf_us),
            cp_max_us=int(cfg.cp_max_us),
            max_alloc=int(cfg.max_alloc),
            use_tdma=int(cfg.use_tdma),
        )
        for n, cfg in initial_node_cfg.items()
    }


    tdma_latched = False
    tdma_latched_max_alloc = int(max(0, args.burst_tdma_max_alloc))
    tdma_saved_cfg: Dict[str, NodeAppliedCfg] = {}
    node_burstiness: Dict[str, float] = {}
    node_burstiness_ts: Dict[str, float] = {}
    eval_burst_nodes = sorted([n for n in experiment_nodes if n not in burst_eval_excluded_nodes])
    burst_round_seen_nodes: set[str] = set()
    on_quorum_streak = 0
    off_quorum_streak = 0

    pending_trigger_nodes: set[str] = set()
    pending_trigger_lock = threading.Lock()

    alpha = ewma_alpha(int(args.feat_ewma_span))
    # stop_flag = threading.Event()

    try:
        def _required_quorum_count(total_nodes: int, ratio: float, *, legacy_one: bool = False) -> int:
            total_nodes = max(0, int(total_nodes))
            if total_nodes == 0:
                return 0
            ratio = float(ratio)
            if legacy_one and ratio <= 0.0:
                return 1
            ratio = max(0.0, min(1.0, ratio))
            return max(1, int(math.ceil(ratio * total_nodes)))

        def _reset_burst_decision_state() -> None:
            nonlocal on_quorum_streak, off_quorum_streak
            burst_round_seen_nodes.clear()
            on_quorum_streak = 0
            off_quorum_streak = 0

        def _reset_runtime_state_after_mode_change() -> None:
            with pending_trigger_lock:
                pending_trigger_nodes.clear()
            _reset_burst_decision_state()
            for nn in experiment_nodes:
                st = trig_state.setdefault(nn, NodeTriggerState())
                st.cooldown_left = int(args.cooldown)
                st.under_count = 0
                st.pred_under_count = 0
                clear_node_pdr_history(nn, last_pdr_win, trig_state)

        def _enter_burst_tdma(trigger_node: str, burstiness_value: float) -> None:
            nonlocal tdma_latched, tdma_saved_cfg, tdma_latched_max_alloc
            # One-shot OFF->ON transition only.
            # Latch immediately so no other path can trigger TDMA again during this transition.
            if tdma_latched:
                return

            tdma_saved_cfg = {n: cfg for n, cfg in node_last_cfg.items()}
            tdma_latched = True

            recommended_alloc = None
            tdma_raw_out = feat_outdir / f"tdma_recommended_slots_{int(time.time())}.csv"
            tdma_apply_out = feat_outdir / f"tdma_runtime_cfg_{int(time.time())}.csv"
            tdma_action = "fallback_tdma"

            try:
                rc = run_recommender(
                    recommender_mod=tdma_recommender_mod,
                    recommender_py=tdma_recommender_py,
                    bundle=tdma_bundle,
                    exp_folder=feat_outdir,
                    out_csv=tdma_raw_out,
                    interval_s=float(args.interval),
                    # n_last=int(args.n_last),
                    n_last=int(args.tdma_on_patience),
                    pdr_target=float(args.pdr_target),
                    extra_args=[
                        "--alloc-min", str(int(args.tdma_alloc_min)),
                        "--alloc-max", str(int(args.tdma_alloc_max)),
                        "--alloc-step", str(int(args.tdma_alloc_step)),
                        "--burstiness-threshold", str(float(args.burstiness_threshold)),
                        "--burst-agg", str(args.tdma_burst_agg),
                        "--root-nodes", str(args.root_node),
                        "--skip-trigger-gate",
                    ],
                    mode="recommend-tdma-lastN",
                )
                if rc == 0:
                    recommended_alloc = extract_tdma_max_alloc_from_reco_csv(tdma_raw_out)
                    tdma_action = parse_tdma_reco_action(tdma_raw_out) or "recommend-tdma-lastN"
                else:
                    print(f"[BURST-TDMA] TDMA recommender exited with code {rc}; using fallback max_alloc")
            except Exception as e:
                print(f"[BURST-TDMA] TDMA recommender failed ({e}); using fallback max_alloc")

            if recommended_alloc is None or int(recommended_alloc) <= 0:
                recommended_alloc = int(max(0, args.burst_tdma_max_alloc))
                tdma_action = "fallback_tdma"

            if recommended_alloc is None or int(recommended_alloc) <= 0:
                recommended_alloc = int(max(0, args.burst_tdma_max_alloc))
                tdma_action = "fallback_tdma"

            recommended_alloc = int(max(0, recommended_alloc))

            tdma_cfg = NodeAppliedCfg(
                cp_us=int(FIXED_TDMA_CP_US),
                sf_us=int(compute_tdma_sf_us(recommended_alloc)),
                cp_max_us=int(FIXED_TDMA_CP_MAX_US),
                max_alloc=int(FIXED_TDMA_RUNTIME_MAX_ALLOC_USERS),
                use_tdma=1,
            )

            write_tdma_runtime_csv(
                tdma_apply_out,
                nodes=experiment_nodes,
                max_alloc=recommended_alloc,
                action=tdma_action,
                trigger_node=trigger_node,
                trigger_burstiness=float(burstiness_value),
            )

            sent = 0
            if args.apply_reco:
                for nn in experiment_nodes:
                    send_runtime_cfg(nn, tdma_cfg, cmd_fifo, cmd_lock, prefix="[BURST-TDMA-ON]")
                    node_last_cfg[nn] = tdma_cfg
                    sent += 1
                    time.sleep(0.100)   # wait 100 ms before sending to the next node

            tdma_latched_max_alloc = recommended_alloc
            _reset_runtime_state_after_mode_change()
            print(
                f"[BURST-TDMA] enabled: node={trigger_node} app_burstiness={burstiness_value:.3f} "
                f"(>{float(args.burstiness_threshold):.3f}); max_alloc={recommended_alloc}; "
                f"cp_us={int(FIXED_TDMA_CP_US)} cp_max_us={int(FIXED_TDMA_CP_MAX_US)} sf_us={int(tdma_cfg.sf_us)}; "
                f"action={tdma_action}; sent={sent}"
            )

        def _exit_burst_tdma(max_burstiness_value: float) -> None:
            nonlocal tdma_latched, tdma_saved_cfg
            if not tdma_latched:
                return

            restore_map: Dict[str, NodeAppliedCfg] = {}

            for nn in experiment_nodes:
                cfg = tdma_saved_cfg.get(nn)
                if cfg is None:
                    cfg = initial_node_cfg[nn]

                restore_map[nn] = NodeAppliedCfg(
                    cp_us=int(cfg.cp_us),
                    sf_us=int(cfg.sf_us),
                    cp_max_us=int(cfg.cp_max_us),
                    max_alloc=0,
                    use_tdma=0,
                )

            sent = 0
            if args.apply_reco:
                for nn in experiment_nodes:
                    cfg = restore_map[nn]
                    send_runtime_cfg(nn, cfg, cmd_fifo, cmd_lock, prefix="[BURST-TDMA-OFF]")
                    node_last_cfg[nn] = cfg
                    sent += 1

            tdma_latched = False
            tdma_saved_cfg = {}
            _reset_runtime_state_after_mode_change()
            print(
                f"[BURST-TDMA] disabled: max_burstiness={max_burstiness_value:.3f} "
                f"(<= {float(args.burstiness_threshold):.3f}); restored={sent}"
            )
        
        def _refresh_burstiness_state(now_ts: float, trigger_node: Optional[str] = None,
                              trigger_burstiness: Optional[float] = None) -> None:
            nonlocal on_quorum_streak, off_quorum_streak
            if not runtime_control_enabled:
                burst_round_seen_nodes.clear()
                on_quorum_streak = 0
                off_quorum_streak = 0
                return

            stale_s = max(2.0 * float(args.interval), 5.0)

            stale_nodes = [
                nn for nn, ts0 in node_burstiness_ts.items()
                if (now_ts - ts0) > stale_s
            ]
            for nn in stale_nodes:
                node_burstiness.pop(nn, None)
                node_burstiness_ts.pop(nn, None)
                burst_round_seen_nodes.discard(nn)

            if trigger_node is not None and trigger_burstiness is not None:
                nn = str(trigger_node)
                if nn not in burst_eval_excluded_nodes:
                    burst_round_seen_nodes.add(nn)

            if not eval_burst_nodes:
                return

            fresh_eval_nodes = [
                n for n in eval_burst_nodes
                if n in node_burstiness_ts and (now_ts - node_burstiness_ts[n]) <= stale_s
            ]

            have_round_for_all = all(n in burst_round_seen_nodes for n in eval_burst_nodes)
            have_fresh_for_all = len(fresh_eval_nodes) == len(eval_burst_nodes)
            if not (have_round_for_all and have_fresh_for_all):
                return

            thr = float(args.burstiness_threshold)
            on_pat = max(1, int(args.tdma_on_patience))
            off_pat = max(1, int(args.tdma_off_patience))
            on_need = _required_quorum_count(len(eval_burst_nodes), float(args.tdma_on_node_ratio), legacy_one=True)
            off_need = _required_quorum_count(len(eval_burst_nodes), float(args.tdma_off_node_ratio), legacy_one=False)

            count_above = sum(1 for n in eval_burst_nodes if float(node_burstiness.get(n, 0.0)) > thr)
            count_below = sum(1 for n in eval_burst_nodes if float(node_burstiness.get(n, 0.0)) <= thr)

            latest_view = ", ".join(
                f"{n}={float(node_burstiness.get(n, float('nan'))):.3f}"
                for n in eval_burst_nodes
            )

            if not tdma_latched:
                off_quorum_streak = 0
                if count_above >= on_need:
                    on_quorum_streak += 1
                else:
                    on_quorum_streak = 0

                print(
                    f"[BURST-ROUND] tdma=off above={count_above}/{len(eval_burst_nodes)} need={on_need} "
                    f"on_streak={on_quorum_streak}/{on_pat}"
                )

                if on_quorum_streak >= on_pat:
                    trigger_nn = max(eval_burst_nodes, key=lambda n: float(node_burstiness.get(n, float('-inf'))))
                    trigger_val = float(node_burstiness.get(trigger_nn, 0.0))
                    burst_round_seen_nodes.clear()
                    _enter_burst_tdma(trigger_nn, trigger_val)
                    return
            else:
                on_quorum_streak = 0
                if count_below >= off_need:
                    off_quorum_streak += 1
                else:
                    off_quorum_streak = 0

                print(
                    f"[BURST-ROUND] tdma=on below={count_below}/{len(eval_burst_nodes)} need={off_need} "
                    f"off_streak={off_quorum_streak}/{off_pat}"
                )

                if off_quorum_streak >= off_pat:
                    max_burst = max(float(node_burstiness.get(n, 0.0)) for n in eval_burst_nodes)
                    burst_round_seen_nodes.clear()
                    _exit_burst_tdma(max_burst)
                    return

            burst_round_seen_nodes.clear()


        print(f"[MODE] TDMA transitions use global quorum streaks and decide only after one fresh UDP burstiness sample has been received from every evaluated non-root node since the last decision round.")

        def _start_joint_reco_if_idle(nodes: List[str], reason: str, trigger_node: Optional[str] = None) -> None:
            nonlocal pending_trigger_nodes

            if not runtime_control_enabled:
                burst_round_seen_nodes.clear()
                on_quorum_streak = 0
                off_quorum_streak = 0
                return
            

            nodes = sorted({str(n).strip() for n in nodes if str(n).strip()})
            if not nodes:
                return

            if tdma_latched:
                print(f"[RECO] skipped {reason} because burstiness-driven TDMA is active")
                return

            if not _reco_job_lock.acquire(blocking=False):
                with pending_trigger_lock:
                    pending_trigger_nodes.update(nodes)
                print(f"[RECO] busy — deferred {reason} nodes: {nodes}")
                return

            reco_out = feat_outdir / f"recommended_cfg_{reason}_{int(time.time())}.csv"
            exp_fold = feat_outdir
            rmod = recommender_mod
            rpy = recommender_py
            bndl = bundle
            interval = float(args.interval)
            n_last = int(args.n_last)
            pdr_tgt = float(args.pdr_target)
            apply = args.apply_reco
            apply_all = args.apply_all
            cooldown = int(args.cooldown)
            fifo = cmd_fifo
            lck = cmd_lock
            trigger_node_local = trigger_node or (nodes[0] if nodes else None)

            force_nodes = ",".join(nodes)
            extra = list(args.extra_reco_args) + ["--force-affected", force_nodes]

            def _joint_reco_job():
                nonlocal pending_trigger_nodes, tdma_latched, tdma_latched_max_alloc
                try:
                    print(f"[RECO] launching {reason} joint job for nodes: {nodes}")
                    rc = run_recommender(
                        recommender_mod=rmod,
                        recommender_py=rpy,
                        bundle=bndl,
                        exp_folder=exp_fold,
                        out_csv=reco_out,
                        interval_s=interval,
                        n_last=n_last,
                        pdr_target=pdr_tgt,
                        extra_args=extra,
                    )
                    if rc != 0:
                        print(f"[RECO] {reason} recommender exited with code {rc}")
                        return

                    print(f"[RECO] {reason} saved: {reco_out}")

                    if tdma_latched:
                        print("[RECO] ignoring recommender output because burstiness-driven TDMA is active")
                        return

                    n_forced_non_tdma = force_non_tdma_in_reco_csv(
                        reco_out,
                        apply_all=bool(apply_all),
                    )
                    if n_forced_non_tdma:
                        print(
                            f"[RECO] forced non-TDMA on {n_forced_non_tdma} recommended rows "
                            f"(TDMA is controlled only by app burstiness)"
                        )

                    if apply:
                        affected_nodes = get_affected_nodes(reco_out, apply_all=bool(apply_all))

                        # Mark cooldown BEFORE sending commands, so the main loop cannot
                        # immediately requeue the same nodes while apply is still running.
                        n_mark = mark_cooldown_for_nodes(
                            affected_nodes,
                            trig_state,
                            cooldown=cooldown,
                        )

                        with pending_trigger_lock:
                            pending_trigger_nodes.difference_update(affected_nodes)

                        print(f"[COOLDOWN] {reason} pre-marked cooldown for {n_mark} nodes")

                        try:
                            n_sent = apply_recommendations_csv(
                                reco_out,
                                fifo,
                                lck,
                                node_last_cfg=node_last_cfg,
                                default_tdma_max_alloc=0,
                                apply_all=apply_all,
                            )
                        except Exception:
                            # rollback cooldown if apply failed
                            for nn in affected_nodes:
                                st = trig_state.setdefault(nn, NodeTriggerState())
                                st.cooldown_left = 0
                            raise

                        print(f"[APPLY] {reason} sent {n_sent} gomach_reconf commands")

                        n_upd = update_last_cfg_from_reco_csv(
                            reco_out,
                            node_last_cfg,
                            default_tdma_max_alloc=0,
                            apply_all=bool(apply_all),
                        )
                        print(f"[APPLY] updated last config for {n_upd} nodes")

                        for marked_node in affected_nodes:
                            clear_node_pdr_history(marked_node, last_pdr_win, trig_state)
                finally:
                    _reco_job_lock.release()

                    with pending_trigger_lock:
                        deferred = sorted(pending_trigger_nodes)
                        pending_trigger_nodes.clear()

                    ready_deferred, blocked_deferred = split_nodes_by_cooldown(deferred, trig_state)

                    if blocked_deferred:
                        print(f"[RECO] deferred nodes still in cooldown, skipped for now: {blocked_deferred}")

                    if tdma_latched:
                        if ready_deferred:
                            print("[BURST-TDMA] deferred updates dropped while burstiness-driven TDMA is active")
                    elif ready_deferred:
                        print(f"[RECO] processing deferred nodes next: {ready_deferred}")
                        _start_joint_reco_if_idle(ready_deferred, "deferred", trigger_node=ready_deferred[0])

            threading.Thread(target=_joint_reco_job, daemon=True).start()

        for line in tail_follow(logfile, from_start=bool(args.from_start), done_flag=exp_done, poll_s=0.2):
            try:
                parsed = parse_semicolon_line(line)
                if not parsed:
                    continue
                ts_unix, node, payload = parsed
                now_ts = float(ts_unix)
                _refresh_burstiness_state(now_ts)

                # Update node<->IP mapping if present
                m = IFCONFIG_ADD_RE.search(payload)
                if m:
                    ip = m.group(1).lower()
                    ip_to_node[ip] = node

                    # Keep only link-local IPv6 in node_to_ip for RPL topology
                    # because RPL parent_ip values are link-local (fe80::...)
                    if ip.startswith("fe80::"):
                        node_to_ip[node] = ip

                # Handle application burstiness lines first (used for immediate TDMA on/off)
                payload_clean = payload.lstrip("> ").strip()
                udp = parse_csv_payload_strict(payload_clean, "UDP_METRICS", 1)
                if udp is not None:
                    burstiness = to_float(udp[0])
                    if burstiness is None:
                        print(f"[PARSE] skip malformed UDP_METRICS value: {payload_clean}")
                        continue

                    fs = feat_state.setdefault(node, OnlineNodeFeatState())
                    fs.last_app_burstiness = burstiness

                    if node not in burst_eval_excluded_nodes:
                        node_burstiness[node] = float(burstiness)
                        node_burstiness_ts[node] = float(ts_unix)
                        _refresh_burstiness_state(float(ts_unix), trigger_node=node, trigger_burstiness=float(burstiness))
                    continue

                # Handle RPL lines (store last state; deltas computed when MAC row written)
                rpl = parse_csv_payload_strict(payload_clean, "RPL_METRICS", 4)
                if rpl is not None:
                    # numeric fields: rank, joined, ft
                    if (rpl[0] and to_float(rpl[0]) is None) or \
                    (rpl[2] and to_float(rpl[2]) is None) or \
                    (rpl[3] and to_float(rpl[3]) is None):
                        print(f"[PARSE] skip malformed RPL_METRICS numeric field: {payload_clean}")
                        continue

                    rpl_rank = to_int(rpl[0]) if rpl[0] else None
                    rpl_parent = (rpl[1] or "").strip().lower() or None
                    rpl_joined = to_int(rpl[2]) if rpl[2] else None
                    rpl_ft = to_int(rpl[3]) if rpl[3] else None

                    fs = feat_state.setdefault(node, OnlineNodeFeatState())
                    fs.last_rpl_rank = rpl_rank
                    fs.last_rpl_parent_ip = rpl_parent
                    fs.last_rpl_joined = rpl_joined
                    fs.last_rpl_ft = rpl_ft

                    if rpl_parent:
                        node_parent_ip[node] = rpl_parent
                    continue

                mac = parse_csv_payload_strict(payload_clean, "MAC_METRICS", len(RAW_FIELDS))
                if mac is None:
                    continue

                raw = dict(zip(RAW_FIELDS, mac))
                critical_mac_fields = [
                    "t_ms", "wake_ms", "total_ms",
                    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
                    "mac_burstiness",
                ]

                bad_mac = False
                for k in critical_mac_fields:
                    v = (raw.get(k) or "").strip()
                    if v and to_float(v) is None:
                        print(f"[PARSE] skip malformed MAC_METRICS field {k}='{v}': {payload_clean}")
                        bad_mac = True
                        break

                if bad_mac:
                    continue

                fs = feat_state.setdefault(node, OnlineNodeFeatState())
                ts = ts_unix

                # current numeric
                t_ms = to_float(raw["t_ms"])
                wake_ms = to_float(raw["wake_ms"])
                total_ms = to_float(raw["total_ms"])

                chan = to_float(raw["chan"])
                txp_dbm = to_float(raw["txp_dbm"])
                cca_th_dbm = to_float(raw["cca_th_dbm"])
                ed_dbm = to_float(raw["ed_dbm"])
                rssi_dbm = to_float(raw["rssi_dbm"])
                cca_clear = to_float(raw["cca_clear"])
                state = to_float(raw["state"])
                mac_burstiness = to_float(raw.get("mac_burstiness"))

                tx_success = to_float(raw["tx_success"]) or 0.0
                tx_fail = to_float(raw["tx_fail"]) or 0.0
                tx_busy = to_float(raw["tx_busy"]) or 0.0
                tx_qdrop = to_float(raw["tx_queue_drop"]) or 0.0

                tx_attempts = tx_success + tx_fail + tx_busy
                den_total = tx_attempts + tx_qdrop
                pdr = safe_div(tx_success, den_total)
                loss_queue = safe_div(tx_qdrop, den_total)
                duty_cycle = safe_div(wake_ms or 0.0, total_ms) if total_ms not in (None, 0.0) else None
                busy_ratio = safe_div(tx_busy, tx_attempts)
                fail_ratio = safe_div(tx_fail, tx_attempts)
                qdrop_ratio = safe_div(tx_qdrop, den_total)

                # deltas
                pm = fs.prev
                dt_ms = (t_ms - pm.get("t_ms")) if (t_ms is not None and pm.get("t_ms") is not None) else None

                def d_nonneg(key: str, cur: Optional[float]) -> Optional[float]:
                    prev = pm.get(key)
                    if cur is None or prev is None:
                        return None
                    d = cur - prev
                    return d if d >= 0 else None

                def d_allow(key: str, cur: Optional[float]) -> Optional[float]:
                    prev = pm.get(key)
                    if cur is None or prev is None:
                        return None
                    return cur - prev

                dwake_ms = d_nonneg("wake_ms", wake_ms)
                dtotal_ms = d_nonneg("total_ms", total_ms)
                dtx_success = d_nonneg("tx_success", tx_success)
                dtx_fail = d_nonneg("tx_fail", tx_fail)
                dtx_busy = d_nonneg("tx_busy", tx_busy)
                dtx_qdrop = d_nonneg("tx_queue_drop", tx_qdrop)

                dchan = d_allow("chan", chan)
                dtxp_dbm = d_allow("txp_dbm", txp_dbm)
                dcca_th_dbm = d_allow("cca_th_dbm", cca_th_dbm)
                ded_dbm = d_allow("ed_dbm", ed_dbm)
                drssi_dbm = d_allow("rssi_dbm", rssi_dbm)
                dcca_clear = d_allow("cca_clear", cca_clear)
                dstate = d_allow("state", state)

                reset_flag = 0
                if pm:
                    for k, cur in [
                        ("wake_ms", wake_ms),
                        ("total_ms", total_ms),
                        ("tx_success", tx_success),
                        ("tx_fail", tx_fail),
                        ("tx_busy", tx_busy),
                        ("tx_queue_drop", tx_qdrop),
                    ]:
                        prev = pm.get(k)
                        if prev is not None and cur is not None and cur < prev:
                            reset_flag = 1
                            break

                fs.prev = {
                    "t_ms": t_ms,
                    "wake_ms": wake_ms,
                    "total_ms": total_ms,
                    "chan": chan,
                    "txp_dbm": txp_dbm,
                    "cca_th_dbm": cca_th_dbm,
                    "ed_dbm": ed_dbm,
                    "rssi_dbm": rssi_dbm,
                    "cca_clear": cca_clear,
                    "state": state,
                    "tx_success": tx_success,
                    "tx_fail": tx_fail,
                    "tx_busy": tx_busy,
                    "tx_queue_drop": tx_qdrop,
                }

                tx_attempts_win = None
                if dtx_success is not None and dtx_fail is not None and dtx_busy is not None:
                    tx_attempts_win = dtx_success + dtx_fail + dtx_busy
                denom_win = None
                if tx_attempts_win is not None and dtx_qdrop is not None:
                    denom_win = tx_attempts_win + dtx_qdrop

                pdr_win = safe_div(dtx_success, denom_win) if dtx_success is not None else None
                loss_queue_win = safe_div(dtx_qdrop, denom_win) if dtx_qdrop is not None else None
                duty_cycle_win = safe_div(dwake_ms, dtotal_ms)
                busy_ratio_win = safe_div(dtx_busy, tx_attempts_win)
                fail_ratio_win = safe_div(dtx_fail, tx_attempts_win)
                qdrop_ratio_win = safe_div(dtx_qdrop, denom_win)

                # RPL attach + topo-derived hops/child
                rpl_rank = fs.last_rpl_rank
                rpl_parent = fs.last_rpl_parent_ip
                rpl_joined = fs.last_rpl_joined
                rpl_ft = fs.last_rpl_ft

                if rpl_parent:
                    node_parent_ip[node] = rpl_parent

                hops = compute_hops_to_root_from_parents(
                    node=node,
                    root_ip=str(args.root_ip).lower(),
                    node_parent_ip=node_parent_ip,
                    ip_to_node=ip_to_node,
                    rank_fallback=rpl_rank,
                )
                child_count = compute_child_count_from_parents(node, node_parent_ip, node_to_ip)

                # RPL deltas
                cur_rank_f = float(rpl_rank) if rpl_rank is not None else None
                cur_ft_f = float(rpl_ft) if rpl_ft is not None else None
                cur_hops_f = float(hops) if hops is not None else None

                drpl_rank = (cur_rank_f - fs.prev_rpl_rank_f) if (cur_rank_f is not None and fs.prev_rpl_rank_f is not None) else None
                drpl_ft = (cur_ft_f - fs.prev_rpl_ft_f) if (cur_ft_f is not None and fs.prev_rpl_ft_f is not None) else None
                dhops = (cur_hops_f - fs.prev_hops_f) if (cur_hops_f is not None and fs.prev_hops_f is not None) else None

                fs.prev_rpl_rank_f = cur_rank_f
                fs.prev_rpl_ft_f = cur_ft_f
                fs.prev_hops_f = cur_hops_f

                # rolling + ewma updates
                if pdr_win is not None:
                    fs.hist_pdr.append(float(pdr_win))
                if duty_cycle_win is not None:
                    fs.hist_duty.append(float(duty_cycle_win))
                if tx_attempts_win is not None:
                    fs.hist_att.append(float(tx_attempts_win))
                if busy_ratio_win is not None:
                    fs.hist_busy.append(float(busy_ratio_win))
                if qdrop_ratio_win is not None:
                    fs.hist_qdrop.append(float(qdrop_ratio_win))
                if rssi_dbm is not None:
                    fs.hist_rssi.append(float(rssi_dbm))

                def mean_deque(dq: deque) -> Optional[float]:
                    return float(np.mean(dq)) if len(dq) else None

                pdr_win_roll = mean_deque(fs.hist_pdr)
                duty_win_roll = mean_deque(fs.hist_duty)
                att_win_roll = mean_deque(fs.hist_att)
                busy_win_roll = mean_deque(fs.hist_busy)
                qdrop_win_roll = mean_deque(fs.hist_qdrop)

                fs.ew_pdr = ewma_update(fs.ew_pdr, pdr_win, alpha)
                fs.ew_duty = ewma_update(fs.ew_duty, duty_cycle_win, alpha)
                fs.ew_att = ewma_update(fs.ew_att, tx_attempts_win, alpha)
                fs.ew_busy = ewma_update(fs.ew_busy, busy_ratio_win, alpha)
                fs.ew_qdrop = ewma_update(fs.ew_qdrop, qdrop_ratio_win, alpha)

                rssi_min = min(fs.hist_rssi) if len(fs.hist_rssi) else None
                rssi_max = max(fs.hist_rssi) if len(fs.hist_rssi) else None
                rssi_span = (rssi_max - rssi_min) if (rssi_min is not None and rssi_max is not None) else None

                # write row to feature CSV
                out_row = {
                    "ts_unix": ts,
                    "node": node,
                    **{k: raw.get(k, "") for k in RAW_FIELDS},
                    "pdr": "" if pdr is None else f"{pdr:.6f}",
                    "loss_queue": "" if loss_queue is None else f"{loss_queue:.6f}",
                    "duty_cycle": "" if duty_cycle is None else f"{duty_cycle:.6f}",
                    "tx_attempts": "" if tx_attempts is None else f"{tx_attempts:.6f}",
                    "busy_ratio": "" if busy_ratio is None else f"{busy_ratio:.6f}",
                    "fail_ratio": "" if fail_ratio is None else f"{fail_ratio:.6f}",
                    "qdrop_ratio": "" if qdrop_ratio is None else f"{qdrop_ratio:.6f}",

                    "rpl_rank": "" if rpl_rank is None else str(rpl_rank),
                    "rpl_parent_ip": "" if rpl_parent is None else str(rpl_parent),
                    "rpl_joined": "" if rpl_joined is None else str(rpl_joined),
                    "rpl_ft_entries": "" if rpl_ft is None else str(rpl_ft),
                    "hops_to_root": "" if hops is None else str(hops),
                    "rpl_child_count": "" if child_count is None else str(child_count),

                    "dt_ms": "" if dt_ms is None else f"{dt_ms:.6f}",
                    "dwake_ms": "" if dwake_ms is None else f"{dwake_ms:.6f}",
                    "dtotal_ms": "" if dtotal_ms is None else f"{dtotal_ms:.6f}",
                    "dchan": "" if dchan is None else f"{dchan:.6f}",
                    "dtxp_dbm": "" if dtxp_dbm is None else f"{dtxp_dbm:.6f}",
                    "dcca_th_dbm": "" if dcca_th_dbm is None else f"{dcca_th_dbm:.6f}",
                    "ded_dbm": "" if ded_dbm is None else f"{ded_dbm:.6f}",
                    "drssi_dbm": "" if drssi_dbm is None else f"{drssi_dbm:.6f}",
                    "dcca_clear": "" if dcca_clear is None else f"{dcca_clear:.6f}",
                    "dstate": "" if dstate is None else f"{dstate:.6f}",
                    "dtx_success": "" if dtx_success is None else f"{dtx_success:.6f}",
                    "dtx_fail": "" if dtx_fail is None else f"{dtx_fail:.6f}",
                    "dtx_busy": "" if dtx_busy is None else f"{dtx_busy:.6f}",
                    "dtx_queue_drop": "" if dtx_qdrop is None else f"{dtx_qdrop:.6f}",

                    "pdr_win": "" if pdr_win is None else f"{pdr_win:.6f}",
                    "loss_queue_win": "" if loss_queue_win is None else f"{loss_queue_win:.6f}",
                    "duty_cycle_win": "" if duty_cycle_win is None else f"{duty_cycle_win:.6f}",
                    "tx_attempts_win": "" if tx_attempts_win is None else f"{tx_attempts_win:.6f}",
                    "busy_ratio_win": "" if busy_ratio_win is None else f"{busy_ratio_win:.6f}",
                    "fail_ratio_win": "" if fail_ratio_win is None else f"{fail_ratio_win:.6f}",
                    "qdrop_ratio_win": "" if qdrop_ratio_win is None else f"{qdrop_ratio_win:.6f}",

                    "drpl_rank": "" if drpl_rank is None else f"{drpl_rank:.6f}",
                    "drpl_ft_entries": "" if drpl_ft is None else f"{drpl_ft:.6f}",
                    "dhops_to_root": "" if dhops is None else f"{dhops:.6f}",

                    "reset_flag": str(int(reset_flag)),
                    "pdr_win_roll": "" if pdr_win_roll is None else f"{pdr_win_roll:.6f}",
                    "duty_win_roll": "" if duty_win_roll is None else f"{duty_win_roll:.6f}",
                    "attempts_win_roll": "" if att_win_roll is None else f"{att_win_roll:.6f}",
                    "busy_ratio_win_roll": "" if busy_win_roll is None else f"{busy_win_roll:.6f}",
                    "qdrop_ratio_win_roll": "" if qdrop_win_roll is None else f"{qdrop_win_roll:.6f}",

                    "pdr_win_ewma": "" if fs.ew_pdr is None else f"{fs.ew_pdr:.6f}",
                    "duty_win_ewma": "" if fs.ew_duty is None else f"{fs.ew_duty:.6f}",
                    "attempts_win_ewma": "" if fs.ew_att is None else f"{fs.ew_att:.6f}",
                    "busy_ratio_win_ewma": "" if fs.ew_busy is None else f"{fs.ew_busy:.6f}",
                    "qdrop_ratio_win_ewma": "" if fs.ew_qdrop is None else f"{fs.ew_qdrop:.6f}",

                    "rssi_min": "" if rssi_min is None else f"{rssi_min:.6f}",
                    "rssi_max": "" if rssi_max is None else f"{rssi_max:.6f}",
                    "rssi_span": "" if rssi_span is None else f"{rssi_span:.6f}",
                    "app_burstiness": "" if fs.last_app_burstiness is None else f"{fs.last_app_burstiness:.6f}",
                    "udp_burstiness": "" if fs.last_app_burstiness is None else f"{fs.last_app_burstiness:.6f}",
                }
                feat_writer.append_row(node, out_row)

                # -----------------------------
                # TRIGGERS (reactive + proactive) using LAST-N AVG of pdr_win
                # -----------------------------
                tsn = trig_state.setdefault(node, NodeTriggerState())
                if not runtime_control_enabled:
                    continue

                # cooldown handling
                # ONE shared cooldown: blocks both reactive + proactive
                if tsn.cooldown_left > 0:
                    tsn.cooldown_left -= 1
                    # optional: reset patience while cooling down (prevents “carry-over” instant retrigger)
                    tsn.under_count = 0
                    tsn.pred_under_count = 0
                    continue

                # While burstiness-driven TDMA is active, keep parsing/logging windows
                # but suppress all proactive/reactive updates until burstiness falls again.
                if tdma_latched:
                    tsn.under_count = 0
                    tsn.pred_under_count = 0
                    with pending_trigger_lock:
                        nodes_to_launch = sorted(pending_trigger_nodes)
                        pending_trigger_nodes.clear()
                    continue

                # ------------------------------------------------------------------
                # Proactive prediction trigger — runs on EVERY new window as soon
                # as the node CSV has at least 2 rows (the minimum needed to build
                # delta features).  Deliberately placed BEFORE the last-N deque
                # gate so it is not held back waiting for the reactive buffer to
                # fill up.
                # ------------------------------------------------------------------
                if (
                    args.pred_trigger
                    and predict_mod is not None
                    and (pred_bundle_path is not None or (
                            pred_periodic_bundle_path is not None
                            and pred_burst_bundle_path is not None
                        )
                    )
                    and pdr_win is not None
                ):
                    try:
                        cur_cfg = node_last_cfg.get(node)
                        if cur_cfg is None:
                            cur_cp_us = float(params.cp_duration_us)
                            cur_max_us = float(params.cp_duration_max_us)
                            cur_sf_us = float(params.superframe_duration_us)
                            cur_max_alloc = int(params.max_alloc_sender_num) if int(params.max_alloc_sender_num) > 0 else 0
                        else:
                            cur_cp_us = float(cur_cfg.cp_us)
                            cur_max_us = float(cur_cfg.cp_max_us)
                            cur_sf_us = float(cur_cfg.sf_us)
                            cur_max_alloc = int(cur_cfg.max_alloc) if int(cur_cfg.use_tdma) != 0 else 0

                        avg_pred_pdr = predict_avg_pdr_nextH_for_node(
                            predict_mod=predict_mod,
                            node_csv=feat_outdir / f"{node}.csv",
                            cp_us=cur_cp_us,
                            max_us=cur_max_us,
                            sf_us=cur_sf_us,
                            interval_s=float(args.interval),
                            agg_windows=int(args.pred_agg_windows),
                            strict_features=bool(args.pred_strict_features),
                            clip_outputs=bool(args.pred_clip_outputs),
                            ewma_span=float(args.pred_ewma_span) if args.pred_ewma_span is not None else None,
                            H=int(args.pred_h),
                            rollout_mode=str(args.pred_rollout),
                            calib_every=int(args.pred_calib_every),
                            pred_bundle_path=pred_bundle_path,
                            pred_periodic_bundle_path=pred_periodic_bundle_path,
                            pred_burst_bundle_path=pred_burst_bundle_path,
                            gate_burstiness_col=str(args.pred_gate_burstiness_col),
                            gate_threshold=float(args.pred_gate_threshold),
                        )

                    except Exception as e:
                        avg_pred_pdr = None
                        print(f"[PRED] node={node} forecast failed: {e}")

                    if avg_pred_pdr is not None:
                        if avg_pred_pdr < float(args.pdr_target):
                            tsn.pred_under_count += 1
                        else:
                            tsn.pred_under_count = 0

                        if tsn.pred_under_count >= int(args.patience):
                            with pending_trigger_lock:
                                pending_trigger_nodes.add(node)

                            print(
                                f"\n[PRED-TRIGGER] node={node} avg_pred_pdr_next{int(args.pred_h)}={avg_pred_pdr:.3f} "
                                f"(<{args.pdr_target}) for {tsn.pred_under_count} consecutive checks => queued proactive reconfigure"
                            )
                            tsn.pred_under_count = 0
                            tsn.under_count = 0

                # Update last-N deque from pdr_win (not instantaneous pdr_win)
                if pdr_win is not None:
                    dq = last_pdr_win.setdefault(node, deque(maxlen=int(args.n_last)))
                    dq.append(float(pdr_win))

                dq = last_pdr_win.get(node)
                if dq is None or len(dq) < max(2, int(args.n_last)):
                    continue

                pdr_avg_lastN = float(np.mean(np.array(dq, dtype=float)))

                # Reactive patience on last-N average
                if pdr_avg_lastN < float(args.pdr_target):
                    tsn.under_count += 1
                else:
                    tsn.under_count = 0

                # Reactive trigger
                if tsn.under_count >= int(args.patience):
                    print(f"\n[TRIGGER] node={node} pdr_avg_lastN={pdr_avg_lastN:.3f} (<{args.pdr_target}) "
                        f"for {tsn.under_count} consecutive checks => queued reactive reconfigure")

                    with pending_trigger_lock:
                        pending_trigger_nodes.add(node)

                    tsn.under_count = 0
                    tsn.pred_under_count = 0
                
                # HERE
                with pending_trigger_lock:
                    nodes_to_launch = sorted(pending_trigger_nodes)
                    pending_trigger_nodes.clear()

                ready_nodes, blocked_nodes = split_nodes_by_cooldown(nodes_to_launch, trig_state)

                if blocked_nodes:
                    print(f"[RECO] queued nodes skipped because they are cooling down: {blocked_nodes}")

                if tdma_latched and ready_nodes:
                    print(f"[BURST-TDMA] ignoring queued updates while TDMA is active: {ready_nodes}")
                elif ready_nodes:
                    _start_joint_reco_if_idle(ready_nodes, "merged", trigger_node=node)
            
            except Exception as e:
                print(f"[PARSE] unhandled parse error, skipped line: {e}; raw={line.strip()}")
                continue


    except KeyboardInterrupt:
        print(f"\n[STOP] Ctrl+C received, stopping experiment {exp_id}...")
    finally:
        # stop_flag.set()
        feat_writer.close()
        t.join()
        print(f"\n[EXP] exp.sh finished with rc={exp_rc_holder['rc']}")
        try:
            final_fh.flush()
            final_fh.close()
        except Exception:
            pass
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        sys.exit(exp_rc_holder["rc"])


if __name__ == "__main__":
    main()