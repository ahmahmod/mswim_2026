#!/usr/bin/env python3

import argparse
import csv
import fnmatch
import os
import re
from dataclasses import dataclass
from typing import Dict, Iterable, List, Optional, Tuple




ROOT_NODE = "m3-176"

# ----------------------------
# MAC fields (after "MAC_METRICS,")
# ----------------------------
RAW_FIELDS = [
    "iface", "t_ms",
    "wake_ms", "total_ms",
    "chan", "txp_dbm", "cca_th_dbm", "ed_dbm", "rssi_dbm",
    "cca_clear", "state",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
]

# Removed attempt_rate (requested)
DERIVED_FIELDS = [
    "pdr", "loss_queue", "duty_cycle",
    "tx_attempts",
    "busy_ratio", "fail_ratio", "qdrop_ratio",
]

# ----------------------------
# Delta (window-to-window) fields
# ----------------------------
DELTA_RAW_FIELDS = [
    "dt_ms",
    "dwake_ms", "dtotal_ms",
    "dchan", "dtxp_dbm", "dcca_th_dbm", "ded_dbm", "drssi_dbm",
    "dcca_clear", "dstate",
    "dtx_success", "dtx_fail", "dtx_busy", "dtx_queue_drop",
]

# Removed attempt_rate_win (requested)
DELTA_DERIVED_FIELDS = [
    "pdr_win", "loss_queue_win", "duty_cycle_win",
    "tx_attempts_win",
    "busy_ratio_win", "fail_ratio_win", "qdrop_ratio_win",
]

# ----------------------------
# RPL fields (after "RPL_METRICS,")
# Expected format:
# RPL_METRICS,<rank>,<parent_ip>,<joined_flag>,<ft_entries>
# ----------------------------
RPL_FIELDS = ["rpl_rank", "rpl_parent_ip", "rpl_joined", "rpl_ft_entries"]

# child count is computed from parent_ip graph, NOT copied from ft_entries
RPL_DERIVED_FIELDS = ["hops_to_root", "rpl_child_count"]

# Keep drpl_ft_entries for observability of raw FT field changes
DELTA_RPL_FIELDS = ["drpl_rank", "drpl_ft_entries", "dhops_to_root"]

# ----------------------------
# Burstiness fields
# ----------------------------
BURSTINESS_FIELDS = ["app_burstiness", "mac_burstiness"]

# ----------------------------
# NEW engineered fields
# ----------------------------
EXTRA_FIELDS = [
    "reset_flag",
    # rolling mean (last 5) on window metrics
    "pdr_win_roll", "duty_win_roll", "attempts_win_roll", "busy_ratio_win_roll", "qdrop_ratio_win_roll",
    # ewma on window metrics
    "pdr_win_ewma", "duty_win_ewma", "attempts_win_ewma", "busy_ratio_win_ewma", "qdrop_ratio_win_ewma",
    # RSSI stability proxy from last 5 rssi_dbm samples
    "rssi_min", "rssi_max", "rssi_span",
]

PER_NODE_HEADER = (
    ["ts_unix", "node"]
    + RAW_FIELDS
    + DERIVED_FIELDS
    + RPL_FIELDS
    + RPL_DERIVED_FIELDS
    + DELTA_RAW_FIELDS
    + DELTA_DERIVED_FIELDS
    + DELTA_RPL_FIELDS
    + BURSTINESS_FIELDS
    + EXTRA_FIELDS
)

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


# ----------------------------
# Helpers
# ----------------------------
def safe_filename(name: str) -> str:
    return name.replace("/", "_").replace("\\", "_").strip()


def default_outdir_for_single_log(logfile: str) -> str:
    base = os.path.basename(logfile)
    stem, _ = os.path.splitext(base)
    return os.path.join("csv", safe_filename(stem or base))


def to_float(x: str) -> Optional[float]:
    try:
        return float(x)
    except Exception:
        return None


def to_int(x: str) -> Optional[int]:
    try:
        return int(x, 0)
    except Exception:
        try:
            return int(x)
        except Exception:
            return None


def to_num_or_none(x: str) -> Optional[float]:
    x = (x or "").strip()
    if not x:
        return None
    return to_float(x)


def safe_div(num: Optional[float], den: Optional[float]) -> Optional[float]:
    if num is None or den is None or den == 0:
        return None
    return num / den


def delta_value(cur: Optional[float], prev: Optional[float], *, allow_negative: bool) -> Optional[float]:
    if cur is None or prev is None:
        return None
    d = cur - prev
    if (not allow_negative) and d < 0:
        # likely reset/reboot
        return None
    return d


def parse_semicolon_line(line: str) -> Optional[Tuple[str, str, str]]:
    line = line.strip()
    if not line:
        return None
    parts = line.split(";", 2)
    if len(parts) != 3:
        return None
    return parts[0].strip(), parts[1].strip(), parts[2].strip()


def parse_csv_payload(payload: str, prefix: str) -> Optional[List[str]]:
    if not payload.startswith(prefix + ","):
        return None
    items = [x.strip() for x in payload.split(",")]
    if not items or items[0] != prefix:
        return None
    return items[1:]


def hops_from_rank_fallback(rank: Optional[int]) -> Optional[int]:
    if rank is None:
        return None
    if rank < 256:
        return None
    return max(0, (rank // 256) - 1)


def compute_hops_to_root_from_parents(
    node: str,
    root_ip: str,
    node_parent_ip: Dict[str, str],
    ip_to_node: Dict[str, str],
    rank_fallback: Optional[int],
    max_depth: int = 64,
) -> Optional[int]:
    root_ip = root_ip.lower()
    parent_ip = (node_parent_ip.get(node) or "").lower()
    if not parent_ip:
        return hops_from_rank_fallback(rank_fallback)

    if parent_ip == root_ip:
        return 1

    parent_node = ip_to_node.get(parent_ip)
    if not parent_node:
        return hops_from_rank_fallback(rank_fallback)

    hops = 1
    visited = {node}
    cur = parent_node

    for _ in range(max_depth):
        if cur in visited:
            return hops_from_rank_fallback(rank_fallback)
        visited.add(cur)

        p_ip = (node_parent_ip.get(cur) or "").lower()
        if not p_ip:
            return hops_from_rank_fallback(rank_fallback)

        hops += 1
        if p_ip == root_ip:
            return hops

        nxt = ip_to_node.get(p_ip)
        if not nxt:
            return hops_from_rank_fallback(rank_fallback)
        cur = nxt

    return hops_from_rank_fallback(rank_fallback)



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


def rolling_mean_last(values: List[float]) -> Optional[float]:
    if not values:
        return None
    return sum(values) / float(len(values))


def ewma_update(prev: Optional[float], x: Optional[float], alpha: float) -> Optional[float]:
    if x is None:
        return prev
    if prev is None:
        return x
    return alpha * x + (1.0 - alpha) * prev


# ----------------------------
# Aggregator
# ----------------------------
@dataclass
class Agg:
    n: int = 0  # MAC sample count only

    # mean-of-samples for MAC-derived metrics
    sum_lq: float = 0.0
    cnt_lq: int = 0
    sum_dc: float = 0.0
    cnt_dc: int = 0

    sum_tx_attempts: float = 0.0
    cnt_tx_attempts: int = 0
    sum_busy_ratio: float = 0.0
    cnt_busy_ratio: int = 0
    sum_fail_ratio: float = 0.0
    cnt_fail_ratio: int = 0
    sum_qdrop_ratio: float = 0.0
    cnt_qdrop_ratio: int = 0

    sum_chan: float = 0.0
    cnt_chan: int = 0
    sum_txp_dbm: float = 0.0
    cnt_txp_dbm: int = 0
    sum_cca_th_dbm: float = 0.0
    cnt_cca_th_dbm: int = 0
    sum_ed_dbm: float = 0.0
    cnt_ed_dbm: int = 0
    sum_rssi_dbm: float = 0.0
    cnt_rssi_dbm: int = 0
    sum_cca_clear: float = 0.0
    cnt_cca_clear: int = 0
    sum_state: float = 0.0
    cnt_state: int = 0

    # RPL numeric means (aggregated ONLY on RPL_METRICS events)
    sum_rank: float = 0.0
    cnt_rank: int = 0
    sum_ft: float = 0.0
    cnt_ft: int = 0
    sum_hops: float = 0.0
    cnt_hops: int = 0
    sum_child_count: float = 0.0
    cnt_child_count: int = 0

    # last seen RPL state
    last_rank: Optional[int] = None
    last_parent_ip: Optional[str] = None
    last_joined: Optional[int] = None
    last_ft_entries: Optional[int] = None
    last_hops: Optional[int] = None
    last_child_count: Optional[int] = None

    # last cumulative MAC counters (used to compute final per-node PDR)
    last_tx_success: Optional[float] = None
    last_tx_fail: Optional[float] = None
    last_tx_busy: Optional[float] = None
    last_tx_qdrop: Optional[float] = None

    def add_mac(
        self,
        lq: Optional[float],
        dc: Optional[float],
        tx_attempts: Optional[float],
        busy_ratio: Optional[float],
        fail_ratio: Optional[float],
        qdrop_ratio: Optional[float],
        chan: Optional[float],
        txp_dbm: Optional[float],
        cca_th_dbm: Optional[float],
        ed_dbm: Optional[float],
        rssi_dbm: Optional[float],
        cca_clear: Optional[float],
        state: Optional[float],
        tx_success: float,
        tx_fail: float,
        tx_busy: float,
        tx_qdrop: float,
    ) -> None:
        self.n += 1
        self.last_tx_success = tx_success
        self.last_tx_fail = tx_fail
        self.last_tx_busy = tx_busy
        self.last_tx_qdrop = tx_qdrop

        if lq is not None:
            self.sum_lq += lq
            self.cnt_lq += 1
        if dc is not None:
            self.sum_dc += dc
            self.cnt_dc += 1

        if tx_attempts is not None:
            self.sum_tx_attempts += tx_attempts
            self.cnt_tx_attempts += 1
        if busy_ratio is not None:
            self.sum_busy_ratio += busy_ratio
            self.cnt_busy_ratio += 1
        if fail_ratio is not None:
            self.sum_fail_ratio += fail_ratio
            self.cnt_fail_ratio += 1
        if qdrop_ratio is not None:
            self.sum_qdrop_ratio += qdrop_ratio
            self.cnt_qdrop_ratio += 1

        if chan is not None:
            self.sum_chan += chan
            self.cnt_chan += 1
        if txp_dbm is not None:
            self.sum_txp_dbm += txp_dbm
            self.cnt_txp_dbm += 1
        if cca_th_dbm is not None:
            self.sum_cca_th_dbm += cca_th_dbm
            self.cnt_cca_th_dbm += 1
        if ed_dbm is not None:
            self.sum_ed_dbm += ed_dbm
            self.cnt_ed_dbm += 1
        if rssi_dbm is not None:
            self.sum_rssi_dbm += rssi_dbm
            self.cnt_rssi_dbm += 1
        if cca_clear is not None:
            self.sum_cca_clear += cca_clear
            self.cnt_cca_clear += 1
        if state is not None:
            self.sum_state += state
            self.cnt_state += 1

    def add_rpl(
        self,
        rank: Optional[int],
        parent_ip: Optional[str],
        joined: Optional[int],
        ft_entries: Optional[int],
        hops: Optional[int],
        child_count: Optional[int],
    ) -> None:
        if rank is not None:
            self.last_rank = rank
            self.sum_rank += float(rank)
            self.cnt_rank += 1
        if parent_ip:
            self.last_parent_ip = parent_ip
        if joined is not None:
            self.last_joined = joined
        if ft_entries is not None:
            self.last_ft_entries = ft_entries
            self.sum_ft += float(ft_entries)
            self.cnt_ft += 1
        if hops is not None:
            self.last_hops = hops
            self.sum_hops += float(hops)
            self.cnt_hops += 1
        if child_count is not None:
            self.last_child_count = child_count
            self.sum_child_count += float(child_count)
            self.cnt_child_count += 1

    def mean(self, s: float, c: int) -> Optional[float]:
        return safe_div(s, float(c)) if c else None

    def mean_lq(self) -> Optional[float]:
        return self.mean(self.sum_lq, self.cnt_lq)

    def mean_dc(self) -> Optional[float]:
        return self.mean(self.sum_dc, self.cnt_dc)

    def mean_tx_attempts(self) -> Optional[float]:
        return self.mean(self.sum_tx_attempts, self.cnt_tx_attempts)

    def mean_busy_ratio(self) -> Optional[float]:
        return self.mean(self.sum_busy_ratio, self.cnt_busy_ratio)

    def mean_fail_ratio(self) -> Optional[float]:
        return self.mean(self.sum_fail_ratio, self.cnt_fail_ratio)

    def mean_qdrop_ratio(self) -> Optional[float]:
        return self.mean(self.sum_qdrop_ratio, self.cnt_qdrop_ratio)

    def mean_chan(self) -> Optional[float]:
        return self.mean(self.sum_chan, self.cnt_chan)

    def mean_txp_dbm(self) -> Optional[float]:
        return self.mean(self.sum_txp_dbm, self.cnt_txp_dbm)

    def mean_cca_th_dbm(self) -> Optional[float]:
        return self.mean(self.sum_cca_th_dbm, self.cnt_cca_th_dbm)

    def mean_ed_dbm(self) -> Optional[float]:
        return self.mean(self.sum_ed_dbm, self.cnt_ed_dbm)

    def mean_rssi_dbm(self) -> Optional[float]:
        return self.mean(self.sum_rssi_dbm, self.cnt_rssi_dbm)

    def mean_cca_clear(self) -> Optional[float]:
        return self.mean(self.sum_cca_clear, self.cnt_cca_clear)

    def mean_state(self) -> Optional[float]:
        return self.mean(self.sum_state, self.cnt_state)

    def mean_rank(self) -> Optional[float]:
        return self.mean(self.sum_rank, self.cnt_rank)

    def mean_ft(self) -> Optional[float]:
        return self.mean(self.sum_ft, self.cnt_ft)

    def mean_hops(self) -> Optional[float]:
        return self.mean(self.sum_hops, self.cnt_hops)

    def mean_child_count(self) -> Optional[float]:
        return self.mean(self.sum_child_count, self.cnt_child_count)

    def pdr_from_last_counters(self) -> Optional[float]:
        if self.last_tx_success is None:
            return None
        s = self.last_tx_success or 0.0
        f = self.last_tx_fail or 0.0
        b = self.last_tx_busy or 0.0
        q = self.last_tx_qdrop or 0.0
        den = s + f + b + q
        return (s / den) if den > 0 else None


# ----------------------------
# Dataset discovery
# ----------------------------
def find_logs(root: str, pattern: str, recursive: bool) -> Iterable[str]:
    root = os.path.abspath(root)
    if recursive:
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in filenames:
                if fnmatch.fnmatch(fn, pattern):
                    yield os.path.join(dirpath, fn)
    else:
        for fn in os.listdir(root):
            p = os.path.join(root, fn)
            if os.path.isfile(p) and fnmatch.fnmatch(fn, pattern):
                yield p
        for fn in os.listdir(root):
            d = os.path.join(root, fn)
            if not os.path.isdir(d):
                continue
            for inner in os.listdir(d):
                p = os.path.join(d, inner)
                if os.path.isfile(p) and fnmatch.fnmatch(inner, pattern):
                    yield p


# ----------------------------
# Main processing
# ----------------------------
def process_logfile(
    logfile: str,
    outdir: str,
    delimiter: str,
    float_fmt: str,
    interval_s: float,  # kept for backward CLI compatibility; not used after rate feature removal
    root_ip: str,
    network_nodes_expected: Optional[int],
    ewma_span: int,
    exclude_nodes: Optional[set] = None,
) -> Tuple[int, int, int]:
    _ = interval_s  # explicitly unused
    os.makedirs(outdir, exist_ok=True)

    exclude_nodes = exclude_nodes or set()

    writers: Dict[str, Tuple[csv.writer, object]] = {}
    aggs: Dict[str, Agg] = {}

    # RPL state maps
    last_rpl: Dict[str, Tuple[Optional[int], Optional[str], Optional[int], Optional[int]]] = {}
    node_parent_ip: Dict[str, str] = {}

    # Seed with user-provided static mapping (may be refreshed/extended by ifconfig lines)
    node_to_ip: Dict[str, str] = dict(STATIC_NODE_IP)
    ip_to_node: Dict[str, str] = dict(STATIC_IP_TO_NODE)

    # delta memory
    prev_mac: Dict[str, Dict[str, Optional[float]]] = {}
    prev_rpl_num: Dict[str, Dict[str, Optional[float]]] = {}

    # burstiness pairing state
    pending_udp_burstiness: Dict[str, Optional[float]] = {}
    pending_rows: Dict[str, List[str]] = {}

    # rolling/EWMA histories
    hist: Dict[str, Dict[str, List[float]]] = {}
    ewma: Dict[str, Dict[str, Optional[float]]] = {}

    bad_len = 0
    expected_mac = len(RAW_FIELDS)
    expected_mac_with_burst = expected_mac + 1
    root_ip_l = root_ip.lower()

    # EWMA alpha
    span = max(1, int(ewma_span))
    alpha_ewma = 2.0 / (span + 1.0)

    def fmt(v: Optional[float]) -> str:
        return "" if v is None else float_fmt.format(v)

    def fmt_int(v: Optional[int]) -> str:
        return "" if v is None else str(v)

    def get_writer(node: str) -> csv.writer:
        if node in writers:
            return writers[node][0]

        path = os.path.join(outdir, f"{safe_filename(node)}.csv")
        fh = open(path, "w", newline="", encoding="utf-8")
        w = csv.writer(fh, delimiter=delimiter)
        w.writerow(PER_NODE_HEADER)

        writers[node] = (w, fh)
        aggs.setdefault(node, Agg())

        hist[node] = {
            "pdr_win": [],
            "duty_win": [],
            "attempts_win": [],
            "busy_ratio_win": [],
            "qdrop_ratio_win": [],
            "rssi_dbm": [],
        }
        ewma[node] = {
            "pdr_win": None,
            "duty_win": None,
            "attempts_win": None,
            "busy_ratio_win": None,
            "qdrop_ratio_win": None,
        }
        return w

    def push_hist(node: str, key: str, x: Optional[float], maxlen: int = 5) -> None:
        if x is None:
            return
        arr = hist[node][key]
        arr.append(float(x))
        if len(arr) > maxlen:
            del arr[0]

    with open(logfile, "r", encoding="utf-8", errors="replace") as f:
        for line in f:
            parsed = parse_semicolon_line(line)
            if not parsed:
                continue

            ts_str, node, payload = parsed

            # Excluded nodes: still parse ifconfig add lines to maintain IP mapping for topology computations
            if node in exclude_nodes:
                m = IFCONFIG_ADD_RE.search(payload)
                if m:
                    ip = m.group(1).lower()
                    ip_to_node[ip] = node
                    if ip.startswith("fe80::"):
                        node_to_ip[node] = ip
                continue

            # Refresh node<->IP mapping from runtime logs if present
            m = IFCONFIG_ADD_RE.search(payload)
            if m:
                ip = m.group(1).lower()
                ip_to_node[ip] = node

                # Only use link-local IPv6 for parent/child topology mapping
                if ip.startswith("fe80::"):
                    node_to_ip[node] = ip

            # ----------------------------
            # RPL update
            # ----------------------------
            rpl_metrics = parse_csv_payload(payload, "RPL_METRICS")
            if rpl_metrics is not None:
                if len(rpl_metrics) < 4:
                    rpl_metrics = rpl_metrics + [""] * (4 - len(rpl_metrics))
                elif len(rpl_metrics) > 4:
                    rpl_metrics = rpl_metrics[:4]

                rpl_rank = to_int(rpl_metrics[0] or "")
                rpl_parent = (rpl_metrics[1] or "").strip().lower()
                rpl_joined = to_int(rpl_metrics[2] or "")
                rpl_ft = to_int(rpl_metrics[3] or "")

                last_rpl[node] = (rpl_rank, rpl_parent, rpl_joined, rpl_ft)
                if rpl_parent:
                    node_parent_ip[node] = rpl_parent

                hops = compute_hops_to_root_from_parents(
                    node=node,
                    root_ip=root_ip_l,
                    node_parent_ip=node_parent_ip,
                    ip_to_node=ip_to_node,
                    rank_fallback=rpl_rank,
                )
                child_count = compute_child_count_from_parents(
                    node=node,
                    node_parent_ip=node_parent_ip,
                    node_to_ip=node_to_ip,
                )

                aggs.setdefault(node, Agg())
                # Aggregate RPL ONLY here (fixes double counting bug)
                aggs[node].add_rpl(rpl_rank, rpl_parent, rpl_joined, rpl_ft, hops, child_count)

                # RPL deltas (tracked when RPL lines arrive; later attached to MAC rows)
                pr = prev_rpl_num.get(node, {})
                cur_rank_f = float(rpl_rank) if rpl_rank is not None else None
                cur_ft_f = float(rpl_ft) if rpl_ft is not None else None
                cur_hops_f = float(hops) if hops is not None else None

                drpl_rank = delta_value(cur_rank_f, pr.get("rpl_rank"), allow_negative=True)
                drpl_ft = delta_value(cur_ft_f, pr.get("rpl_ft_entries"), allow_negative=True)
                dhops = delta_value(cur_hops_f, pr.get("hops_to_root"), allow_negative=True)

                prev_rpl_num[node] = {
                    "rpl_rank": cur_rank_f,
                    "rpl_ft_entries": cur_ft_f,
                    "hops_to_root": cur_hops_f,
                    "drpl_rank": drpl_rank,
                    "drpl_ft_entries": drpl_ft,
                    "dhops_to_root": dhops,
                }
                continue

            udp_metrics = parse_csv_payload(payload, "UDP_METRICS")
            if udp_metrics is not None:
                app_burstiness = to_num_or_none(udp_metrics[0]) if udp_metrics else None
                if node in pending_rows:
                    row = pending_rows.pop(node)
                    row[PER_NODE_HEADER.index("app_burstiness")] = fmt(app_burstiness)
                    get_writer(node).writerow(row)
                else:
                    pending_udp_burstiness[node] = app_burstiness
                continue

            # ----------------------------
            # MAC sample
            # ----------------------------
            mac_metrics = parse_csv_payload(payload, "MAC_METRICS")
            if mac_metrics is None:
                continue

            if node in pending_rows:
                get_writer(node).writerow(pending_rows.pop(node))

            mac_burstiness = None
            if len(mac_metrics) < expected_mac:
                mac_metrics = mac_metrics + [""] * (expected_mac - len(mac_metrics))
                bad_len += 1
            else:
                if len(mac_metrics) >= expected_mac_with_burst:
                    mac_burstiness = to_num_or_none(mac_metrics[expected_mac])
                    if len(mac_metrics) > expected_mac_with_burst:
                        bad_len += 1
                mac_metrics = mac_metrics[:expected_mac]

            raw = dict(zip(RAW_FIELDS, mac_metrics))

            # current numeric values
            t_ms = to_num_or_none(raw["t_ms"])
            wake_ms = to_num_or_none(raw["wake_ms"])
            total_ms = to_num_or_none(raw["total_ms"])

            chan = to_num_or_none(raw["chan"])
            txp_dbm = to_num_or_none(raw["txp_dbm"])
            cca_th_dbm = to_num_or_none(raw["cca_th_dbm"])
            ed_dbm = to_num_or_none(raw["ed_dbm"])
            rssi_dbm = to_num_or_none(raw["rssi_dbm"])
            cca_clear = to_num_or_none(raw["cca_clear"])
            state = to_num_or_none(raw["state"])

            # cumulative counters
            tx_success = to_num_or_none(raw["tx_success"]) or 0.0
            tx_fail = to_num_or_none(raw["tx_fail"]) or 0.0
            tx_busy = to_num_or_none(raw["tx_busy"]) or 0.0
            tx_qdrop = to_num_or_none(raw["tx_queue_drop"]) or 0.0

            tx_attempts = tx_success + tx_fail + tx_busy

            # cumulative-derived (rate features removed, but ratios are still needed)
            den_total = tx_attempts + tx_qdrop
            pdr = safe_div(tx_success, den_total)
            loss_queue = safe_div(tx_qdrop, den_total)
            duty_cycle = safe_div(wake_ms or 0.0, total_ms) if (total_ms not in (None, 0.0)) else None

            busy_ratio = safe_div(tx_busy, tx_attempts)
            fail_ratio = safe_div(tx_fail, tx_attempts)
            qdrop_ratio = safe_div(tx_qdrop, den_total)

            # Delta computation (per node)
            pm = prev_mac.get(node, {})
            dt_ms = delta_value(t_ms, pm.get("t_ms"), allow_negative=True)

            # cumulative accumulators/counters: negative means likely reset
            dwake_ms = delta_value(wake_ms, pm.get("wake_ms"), allow_negative=False)
            dtotal_ms = delta_value(total_ms, pm.get("total_ms"), allow_negative=False)

            dtx_success = delta_value(tx_success, pm.get("tx_success"), allow_negative=False)
            dtx_fail = delta_value(tx_fail, pm.get("tx_fail"), allow_negative=False)
            dtx_busy = delta_value(tx_busy, pm.get("tx_busy"), allow_negative=False)
            dtx_qdrop = delta_value(tx_qdrop, pm.get("tx_qdrop"), allow_negative=False)

            # config-like / state fields: allow negative change
            dchan = delta_value(chan, pm.get("chan"), allow_negative=True)
            dtxp_dbm = delta_value(txp_dbm, pm.get("txp_dbm"), allow_negative=True)
            dcca_th_dbm = delta_value(cca_th_dbm, pm.get("cca_th_dbm"), allow_negative=True)
            ded_dbm = delta_value(ed_dbm, pm.get("ed_dbm"), allow_negative=True)
            drssi_dbm = delta_value(rssi_dbm, pm.get("rssi_dbm"), allow_negative=True)
            dcca_clear = delta_value(cca_clear, pm.get("cca_clear"), allow_negative=True)
            dstate = delta_value(state, pm.get("state"), allow_negative=True)

            # reset flag if any cumulative counter decreases
            reset_flag = 0
            if pm:
                for k, cur in [
                    ("wake_ms", wake_ms),
                    ("total_ms", total_ms),
                    ("tx_success", tx_success),
                    ("tx_fail", tx_fail),
                    ("tx_busy", tx_busy),
                    ("tx_qdrop", tx_qdrop),
                ]:
                    prev = pm.get(k)
                    if prev is not None and cur is not None and cur < prev:
                        reset_flag = 1
                        break

            prev_mac[node] = {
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
                "tx_qdrop": tx_qdrop,
            }

            # Delta-derived (window metrics)
            tx_attempts_win = None
            if (dtx_success is not None) and (dtx_fail is not None) and (dtx_busy is not None):
                tx_attempts_win = dtx_success + dtx_fail + dtx_busy

            denom_win = None
            if (tx_attempts_win is not None) and (dtx_qdrop is not None):
                denom_win = tx_attempts_win + dtx_qdrop

            pdr_win = safe_div(dtx_success, denom_win) if (dtx_success is not None) else None
            loss_queue_win = safe_div(dtx_qdrop, denom_win) if (dtx_qdrop is not None) else None
            duty_cycle_win = safe_div(dwake_ms, dtotal_ms)

            busy_ratio_win = safe_div(dtx_busy, tx_attempts_win)
            fail_ratio_win = safe_div(dtx_fail, tx_attempts_win)
            qdrop_ratio_win = safe_div(dtx_qdrop, denom_win)

            # Attach last seen RPL state (if any)
            rpl_rank = None
            rpl_parent = None
            rpl_joined = None
            rpl_ft = None
            hops = None

            # child count can be computed independently if node IP is known
            rpl_child_count = compute_child_count_from_parents(
                node=node,
                node_parent_ip=node_parent_ip,
                node_to_ip=node_to_ip,
            )

            if node in last_rpl:
                rpl_rank, rpl_parent, rpl_joined, rpl_ft = last_rpl[node]
                hops = compute_hops_to_root_from_parents(
                    node=node,
                    root_ip=root_ip_l,
                    node_parent_ip=node_parent_ip,
                    ip_to_node=ip_to_node,
                    rank_fallback=rpl_rank,
                )

            # Pull last computed RPL deltas (these may repeat until next RPL update)
            rpl_d = prev_rpl_num.get(node, {})
            drpl_rank = rpl_d.get("drpl_rank")
            drpl_ft_entries = rpl_d.get("drpl_ft_entries")
            dhops_to_root = rpl_d.get("dhops_to_root")

            # Prepare writer and initialize per-node histories if needed
            w = get_writer(node)

            # Update histories (window metrics)
            push_hist(node, "pdr_win", pdr_win)
            push_hist(node, "duty_win", duty_cycle_win)
            push_hist(node, "attempts_win", tx_attempts_win)
            push_hist(node, "busy_ratio_win", busy_ratio_win)
            push_hist(node, "qdrop_ratio_win", qdrop_ratio_win)

            # RSSI raw history
            push_hist(node, "rssi_dbm", rssi_dbm)

            # Rolling means
            pdr_win_roll = rolling_mean_last(hist[node]["pdr_win"])
            duty_win_roll = rolling_mean_last(hist[node]["duty_win"])
            attempts_win_roll = rolling_mean_last(hist[node]["attempts_win"])
            busy_ratio_win_roll = rolling_mean_last(hist[node]["busy_ratio_win"])
            qdrop_ratio_win_roll = rolling_mean_last(hist[node]["qdrop_ratio_win"])

            # EWMA updates
            ewma[node]["pdr_win"] = ewma_update(ewma[node]["pdr_win"], pdr_win, alpha_ewma)
            ewma[node]["duty_win"] = ewma_update(ewma[node]["duty_win"], duty_cycle_win, alpha_ewma)
            ewma[node]["attempts_win"] = ewma_update(ewma[node]["attempts_win"], tx_attempts_win, alpha_ewma)
            ewma[node]["busy_ratio_win"] = ewma_update(ewma[node]["busy_ratio_win"], busy_ratio_win, alpha_ewma)
            ewma[node]["qdrop_ratio_win"] = ewma_update(ewma[node]["qdrop_ratio_win"], qdrop_ratio_win, alpha_ewma)

            pdr_win_ewma = ewma[node]["pdr_win"]
            duty_win_ewma = ewma[node]["duty_win"]
            attempts_win_ewma = ewma[node]["attempts_win"]
            busy_ratio_win_ewma = ewma[node]["busy_ratio_win"]
            qdrop_ratio_win_ewma = ewma[node]["qdrop_ratio_win"]

            # RSSI span proxy
            rssi_vals = hist[node]["rssi_dbm"]
            rssi_min = min(rssi_vals) if rssi_vals else None
            rssi_max = max(rssi_vals) if rssi_vals else None
            rssi_span = (rssi_max - rssi_min) if (rssi_min is not None and rssi_max is not None) else None

            out_row = (
                [ts_str, node]
                + [raw[k] for k in RAW_FIELDS]
                + [
                    fmt(pdr), fmt(loss_queue), fmt(duty_cycle),
                    fmt(tx_attempts),
                    fmt(busy_ratio), fmt(fail_ratio), fmt(qdrop_ratio),
                ]
                + [
                    fmt_int(rpl_rank),
                    (rpl_parent or ""),
                    fmt_int(rpl_joined),
                    fmt_int(rpl_ft),
                ]
                + [
                    fmt_int(hops),
                    fmt_int(rpl_child_count),
                ]
                + [
                    fmt(dt_ms),
                    fmt(dwake_ms), fmt(dtotal_ms),
                    fmt(dchan), fmt(dtxp_dbm), fmt(dcca_th_dbm), fmt(ded_dbm), fmt(drssi_dbm),
                    fmt(dcca_clear), fmt(dstate),
                    fmt(dtx_success), fmt(dtx_fail), fmt(dtx_busy), fmt(dtx_qdrop),
                ]
                + [
                    fmt(pdr_win), fmt(loss_queue_win), fmt(duty_cycle_win),
                    fmt(tx_attempts_win),
                    fmt(busy_ratio_win), fmt(fail_ratio_win), fmt(qdrop_ratio_win),
                ]
                + [
                    fmt(drpl_rank), fmt(drpl_ft_entries), fmt(dhops_to_root),
                ]
                + [
                    fmt(pending_udp_burstiness.pop(node, None)), fmt(mac_burstiness),
                ]
                + [
                    str(reset_flag),
                    fmt(pdr_win_roll), fmt(duty_win_roll), fmt(attempts_win_roll), fmt(busy_ratio_win_roll), fmt(qdrop_ratio_win_roll),
                    fmt(pdr_win_ewma), fmt(duty_win_ewma), fmt(attempts_win_ewma), fmt(busy_ratio_win_ewma), fmt(qdrop_ratio_win_ewma),
                    fmt(rssi_min), fmt(rssi_max), fmt(rssi_span),
                ]
            )
            if out_row[PER_NODE_HEADER.index("app_burstiness")] == "":
                pending_rows[node] = out_row
            else:
                w.writerow(out_row)

            aggs.setdefault(node, Agg())
            # MAC summary aggregation (RPL aggregation is intentionally NOT repeated here)
            aggs[node].add_mac(
                loss_queue, duty_cycle,
                tx_attempts,
                busy_ratio, fail_ratio, qdrop_ratio,
                chan, txp_dbm, cca_th_dbm, ed_dbm, rssi_dbm, cca_clear, state,
                tx_success, tx_fail, tx_busy, tx_qdrop,
            )

    for node, row in list(pending_rows.items()):
        get_writer(node).writerow(row)
        pending_rows.pop(node, None)

    # Close per-node CSV handles
    for _node, (_w, fh) in writers.items():
        fh.close()

    # Refresh final child_count snapshot for all observed nodes (summary "last_*" field)
    for node, a in aggs.items():
        a.last_child_count = compute_child_count_from_parents(
            node=node,
            node_parent_ip=node_parent_ip,
            node_to_ip=node_to_ip,
        )
    
    root = ROOT_NODE
    root_ip_dbg = node_to_ip.get(root, "").lower()
    print("ROOT:", root, root_ip_dbg)

    children = []
    for n, p in sorted(node_parent_ip.items()):
        if (p or "").lower() == root_ip_dbg:
            children.append(n)

    print("CHILDREN OF ROOT:", children)
    print("COUNT:", len(children))

    # ----------------------------
    # node_summary.csv
    # ----------------------------
    node_summary_path = os.path.join(outdir, "node_summary.csv")
    with open(node_summary_path, "w", newline="", encoding="utf-8") as fsum:
        wsum = csv.writer(fsum, delimiter=delimiter)
        wsum.writerow([
            "node", "samples",
            "avg_pdr",
            "avg_loss_queue", "avg_duty_cycle",
            "avg_tx_attempts",
            "avg_busy_ratio", "avg_fail_ratio", "avg_qdrop_ratio",
            "avg_chan", "avg_txp_dbm", "avg_cca_th_dbm", "avg_ed_dbm", "avg_rssi_dbm",
            "avg_cca_clear", "avg_state",
            "last_rank", "last_parent_ip", "last_joined", "last_ft_entries",
            "last_hops_to_root",
            "last_rpl_child_count",
            "mean_rank", "mean_ft_entries", "mean_hops_to_root", "mean_rpl_child_count",
        ])

        for node in sorted(aggs.keys()):
            a = aggs[node]
            pdr_last = a.pdr_from_last_counters()

            wsum.writerow([
                node, a.n,
                "" if pdr_last is None else float_fmt.format(pdr_last),
                "" if a.mean_lq() is None else float_fmt.format(a.mean_lq()),
                "" if a.mean_dc() is None else float_fmt.format(a.mean_dc()),
                "" if a.mean_tx_attempts() is None else float_fmt.format(a.mean_tx_attempts()),
                "" if a.mean_busy_ratio() is None else float_fmt.format(a.mean_busy_ratio()),
                "" if a.mean_fail_ratio() is None else float_fmt.format(a.mean_fail_ratio()),
                "" if a.mean_qdrop_ratio() is None else float_fmt.format(a.mean_qdrop_ratio()),
                "" if a.mean_chan() is None else float_fmt.format(a.mean_chan()),
                "" if a.mean_txp_dbm() is None else float_fmt.format(a.mean_txp_dbm()),
                "" if a.mean_cca_th_dbm() is None else float_fmt.format(a.mean_cca_th_dbm()),
                "" if a.mean_ed_dbm() is None else float_fmt.format(a.mean_ed_dbm()),
                "" if a.mean_rssi_dbm() is None else float_fmt.format(a.mean_rssi_dbm()),
                "" if a.mean_cca_clear() is None else float_fmt.format(a.mean_cca_clear()),
                "" if a.mean_state() is None else float_fmt.format(a.mean_state()),
                str(a.last_rank) if a.last_rank is not None else "",
                (a.last_parent_ip or ""),
                str(a.last_joined) if a.last_joined is not None else "",
                str(a.last_ft_entries) if a.last_ft_entries is not None else "",
                str(a.last_hops) if a.last_hops is not None else "",
                str(a.last_child_count) if a.last_child_count is not None else "",
                "" if a.mean_rank() is None else float_fmt.format(a.mean_rank()),
                "" if a.mean_ft() is None else float_fmt.format(a.mean_ft()),
                "" if a.mean_hops() is None else float_fmt.format(a.mean_hops()),
                "" if a.mean_child_count() is None else float_fmt.format(a.mean_child_count()),
            ])

    # ----------------------------
    # overall_summary.csv
    # ----------------------------
    def overall_pdr_from_last_counters() -> Optional[float]:
        s = f_ = b = q = 0.0
        any_seen = False
        for a in aggs.values():
            if a.last_tx_success is None:
                continue
            any_seen = True
            s += a.last_tx_success or 0.0
            f_ += a.last_tx_fail or 0.0
            b += a.last_tx_busy or 0.0
            q += a.last_tx_qdrop or 0.0
        if not any_seen:
            return None
        den = s + f_ + b + q
        return (s / den) if den > 0 else None

    def mean_of_node_means(getter) -> Optional[float]:
        vals = []
        for a in aggs.values():
            v = getter(a)
            if v is not None:
                vals.append(v)
        return (sum(vals) / len(vals)) if vals else None

    overall_path = os.path.join(outdir, "overall_summary.csv")
    nodes_observed = len(aggs)
    total_samples = sum(a.n for a in aggs.values())

    with open(overall_path, "w", newline="", encoding="utf-8") as fov:
        wov = csv.writer(fov, delimiter=delimiter)
        wov.writerow(["metric", "value"])

        wov.writerow(["nodes_observed", str(nodes_observed)])
        if network_nodes_expected is not None:
            wov.writerow(["nodes_expected_input", str(network_nodes_expected)])
            missing = max(0, network_nodes_expected - nodes_observed)
            wov.writerow(["nodes_missing_vs_input", str(missing)])
        else:
            wov.writerow(["nodes_expected_input", ""])
            wov.writerow(["nodes_missing_vs_input", ""])

        wov.writerow(["total_samples", str(total_samples)])
        wov.writerow(["root_ip", root_ip])

        pdr_overall = overall_pdr_from_last_counters()
        wov.writerow(["overall_pdr_from_last_counters", "" if pdr_overall is None else float_fmt.format(pdr_overall)])

        def write_mean(name: str, func) -> None:
            v = mean_of_node_means(func)
            wov.writerow([name, "" if v is None else float_fmt.format(v)])

        # Clear naming: these are simple mean of node means (not weighted)
        write_mean("mean_of_node_means_loss_queue", lambda a: a.mean_lq())
        write_mean("mean_of_node_means_duty_cycle", lambda a: a.mean_dc())
        write_mean("mean_of_node_means_tx_attempts", lambda a: a.mean_tx_attempts())
        write_mean("mean_of_node_means_busy_ratio", lambda a: a.mean_busy_ratio())
        write_mean("mean_of_node_means_fail_ratio", lambda a: a.mean_fail_ratio())
        write_mean("mean_of_node_means_qdrop_ratio", lambda a: a.mean_qdrop_ratio())

        write_mean("mean_of_node_means_chan", lambda a: a.mean_chan())
        write_mean("mean_of_node_means_txp_dbm", lambda a: a.mean_txp_dbm())
        write_mean("mean_of_node_means_cca_th_dbm", lambda a: a.mean_cca_th_dbm())
        write_mean("mean_of_node_means_ed_dbm", lambda a: a.mean_ed_dbm())
        write_mean("mean_of_node_means_rssi_dbm", lambda a: a.mean_rssi_dbm())
        write_mean("mean_of_node_means_cca_clear", lambda a: a.mean_cca_clear())
        write_mean("mean_of_node_means_state", lambda a: a.mean_state())

        write_mean("mean_of_node_means_rank", lambda a: a.mean_rank())
        write_mean("mean_of_node_means_ft_entries", lambda a: a.mean_ft())
        write_mean("mean_of_node_means_hops_to_root", lambda a: a.mean_hops())
        write_mean("mean_of_node_means_rpl_child_count", lambda a: a.mean_child_count())

        if bad_len:
            wov.writerow(["note_bad_len_lines_padded_or_truncated", str(bad_len)])

    return nodes_observed, total_samples, bad_len


def load_exclude_set(csv_list: str) -> set:
    s = set()
    if csv_list:
        for x in csv_list.split(","):
            x = x.strip()
            if x:
                s.add(x)
    return s


# ----------------------------
# CLI
# ----------------------------
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "input_path",
        help="Path to a log file OR to a dataset root directory (containing case folders).",
    )
    ap.add_argument(
        "-o", "--outbase", default=None,
        help="Base output directory. (default: 'csv' or csv/<log_stem>/)"
    )
    ap.add_argument(
        "--pattern", default="serial*.log",
        help='Filename glob to find logs (default: "serial*.log")'
    )
    ap.add_argument(
        "--recursive", action="store_true",
        help="Recursively scan for logs under input directory"
    )
    ap.add_argument(
        "--skip-existing", action="store_true",
        help="Skip a case if its output already has overall_summary.csv"
    )
    ap.add_argument("--delimiter", default=",", help="CSV delimiter (default: ,)")
    ap.add_argument("--float_fmt", default="{:.6f}", help="Float format (default: {:.6f})")

    # Kept for backward compatibility after removing rate features
    ap.add_argument(
        "--interval", type=float, default=15.0,
        help="Deprecated/unused (kept for backward compatibility)."
    )
    ap.add_argument("--ewma-span", type=int, default=10, help="EWMA span (default: 10)")

    ap.add_argument(
        "--root-ip", default="fe80::dc25:6cc3:d0aa:be80",
        help="Root link-local IPv6 address"
    )
    ap.add_argument(
        "--network-nodes", type=int, default=None,
        help="Expected total number of nodes in the network"
    )

    # Exclude options
    ap.add_argument(
        "--exclude-nodes", default="",
        help="Comma-separated node names to exclude (e.g., 'm3-100,m3-101')."
    )

    args = ap.parse_args()
    inpath = args.input_path
    exclude_nodes = load_exclude_set(args.exclude_nodes)

    # Single logfile mode
    if os.path.isfile(inpath):
        outdir = args.outbase if args.outbase else default_outdir_for_single_log(inpath)

        nodes, samples, bad = process_logfile(
            logfile=inpath,
            outdir=outdir,
            delimiter=args.delimiter,
            float_fmt=args.float_fmt,
            interval_s=args.interval,
            root_ip=args.root_ip,
            network_nodes_expected=args.network_nodes,
            exclude_nodes=exclude_nodes,
            ewma_span=args.ewma_span,
        )

        print(f"Done. Output in: {outdir}")
        print(f"- Per-node CSVs: {nodes} files")
        print(f"- node_summary.csv, overall_summary.csv")
        print(f"- total_samples: {samples}")
        if args.network_nodes is not None:
            print(f"- nodes_expected_input: {args.network_nodes} (missing={max(0, args.network_nodes - nodes)})")
        if bad:
            print(f"- note: {bad} MAC_METRICS lines padded/truncated due to length mismatch")
        print(f"Root IP: {args.root_ip}")
        return
    

    # Directory mode
    if not os.path.isdir(inpath):
        raise SystemExit(f"Error: input_path is neither a file nor a directory: {inpath}")

    outbase = args.outbase if args.outbase else "csv"
    os.makedirs(outbase, exist_ok=True)

    logs = sorted(set(find_logs(inpath, args.pattern, args.recursive)))
    if not logs:
        raise SystemExit(
            f"No logs found under {inpath} with pattern '{args.pattern}' (recursive={args.recursive})"
        )

    total_cases = 0
    total_nodes = 0
    total_samples = 0
    total_bad = 0
    skipped = 0

    for log in logs:
        case_dir = os.path.basename(os.path.dirname(log))
        case_outdir = os.path.join(outbase, safe_filename(case_dir))

        if args.skip_existing and os.path.isfile(os.path.join(case_outdir, "overall_summary.csv")):
            skipped += 1
            continue

        nodes, samples, bad = process_logfile(
            logfile=log,
            outdir=case_outdir,
            delimiter=args.delimiter,
            float_fmt=args.float_fmt,
            interval_s=args.interval,
            root_ip=args.root_ip,
            network_nodes_expected=args.network_nodes,
            ewma_span=args.ewma_span,
            exclude_nodes=exclude_nodes,
        )

        total_cases += 1
        total_nodes += nodes
        total_samples += samples
        total_bad += bad

        print(f"[OK] {case_dir}: log={os.path.basename(log)} -> {case_outdir} (nodes={nodes}, samples={samples})")
    

    print("\n=== Summary ===")
    print(f"Found logs: {len(logs)}")
    if skipped:
        print(f"Skipped (already processed): {skipped}")
    print(f"Processed cases: {total_cases}")
    print(f"Sum of nodes across cases: {total_nodes}")
    print(f"Sum of samples across cases: {total_samples}")
    if total_bad:
        print(f"Total padded/truncated MAC_METRICS lines: {total_bad}")
    if args.network_nodes is not None:
        print(f"nodes_expected_input (per case): {args.network_nodes}")
    print(f"Outputs base: {os.path.abspath(outbase)}")
    print(f"Root IP: {args.root_ip}")


if __name__ == "__main__":
    main()