#!/usr/bin/env python3
from __future__ import annotations

import argparse
import csv
import fcntl
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Tuple, List

US_PER_MS = 1000

# Global lock: only one recommender+apply job runs at a time.
# This prevents a slow recommender from stacking re-triggers while
# the main tail_follow loop keeps running unblocked.
_reco_lock = threading.Lock()

# -----------------------------
# GoMacH params
# -----------------------------
@dataclass(frozen=True)
class GomachParams:
    cp_duration_us: int
    cp_duration_max_us: int
    superframe_duration_us: int
    cp_extend_threshold: int
    tx_busy_threshold: int
    max_alloc_sender_num: int

class TeeStream:
    """Duplicate writes to both the original stream and a log file.
    Thread-safe: background reco/apply threads also print through this stream."""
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


def run_local_build(app_dir: Path, board: str, params: GomachParams) -> int:
    cmd = ["make", "-C", str(app_dir), f"BOARD={board}", "clean"]
    print("\n[BUILD] cleaning:", " ".join(cmd))
    rc = subprocess.run(cmd, check=False).returncode
    if rc != 0:
        return rc

    make_vars = [
        f"CONFIG_GNRC_GOMACH_CP_DURATION_US={params.cp_duration_us}",
        f"GNRC_GOMACH_CP_DURATION_MAX_US={params.cp_duration_max_us}",
        f"CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US={params.superframe_duration_us}",
        f"CONFIG_GNRC_GOMACH_CP_EXTEND_THRESHOLD={params.cp_extend_threshold}",
        f"CONFIG_GNRC_GOMACH_TX_BUSY_THRESHOLD={params.tx_busy_threshold}",
        f"CONFIG_GNRC_GOMACH_MAX_ALLOC_SENDER_NUM={params.max_alloc_sender_num}",
    ]

    cmd = ["make", "-C", str(app_dir), f"BOARD={board}", "all"] + make_vars
    print("\n[BUILD] building:", " ".join(cmd))
    return subprocess.run(cmd, check=False).returncode


# -----------------------------
# Serial log parsing
# -----------------------------
SEMICOL_RE = re.compile(r"^([^;]+);([^;]+);(.*)$")
RAW_FIELDS = [
    "iface", "t_ms",
    "wake_ms", "total_ms",
    "chan", "txp_dbm", "cca_th_dbm", "ed_dbm", "rssi_dbm",
    "cca_clear", "state",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
]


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


def to_float(x: str) -> Optional[float]:
    try:
        x = (x or "").strip()
        if x == "":
            return None
        return float(x)
    except Exception:
        return None


@dataclass
class NodeState:
    last_tx_success: Optional[float] = None
    last_tx_fail: Optional[float] = None
    last_tx_busy: Optional[float] = None
    last_tx_qdrop: Optional[float] = None
    under_count: int = 0
    cooldown_left: int = 0


MINIMAL_HEADER = [
    "t_ms",
    "wake_ms", "total_ms",
    "tx_success", "tx_fail", "tx_busy", "tx_queue_drop",
    "rssi_dbm", "chan", "txp_dbm", "cca_th_dbm", "ed_dbm",
    "pdr_win_online",
]


class PerNodeCSVWriter:
    def __init__(self, outdir: Path):
        self.outdir = outdir
        self._writers: Dict[str, Tuple[csv.writer, object]] = {}

    def close(self) -> None:
        for _n, (_w, fh) in self._writers.items():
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

        # Line-buffered so data appears immediately on disk
        fh = open(path, "a", newline="", encoding="utf-8", buffering=1)
        w = csv.writer(fh)

        # Write header if file is new OR empty
        try:
            is_empty = (path.stat().st_size == 0)
        except FileNotFoundError:
            is_empty = True

        if is_empty:
            w.writerow(MINIMAL_HEADER)
            fh.flush()

        self._writers[node] = (w, fh)
        return self._writers[node]

    def append_row(self, node: str, row: Dict[str, object]) -> None:
        w, fh = self._get(node)
        w.writerow([row.get(h, "") for h in MINIMAL_HEADER])
        fh.flush()


def tail_follow(path: Path, *, from_start: bool, stop_flag: threading.Event, poll_s: float = 0.2):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        if not from_start:
            f.seek(0, os.SEEK_END)
        while True:
            line = f.readline()
            if line:
                yield line
            else:
                # EOF: if experiment is done, drain is complete — stop.
                # Otherwise keep polling for new data.
                if stop_flag.is_set():
                    return
                time.sleep(poll_s)


def copy_last_n_rows(src_csv: Path, dst_csv: Path, n: int) -> bool:
    try:
        with open(src_csv, "r", encoding="utf-8", errors="replace") as f:
            rows = f.read().splitlines()
    except Exception:
        return False
    if not rows:
        return False
    header = rows[0]
    data = rows[1:]
    if len(data) < 2:
        return False
    tail = data[-n:] if n > 0 else data
    dst_csv.parent.mkdir(parents=True, exist_ok=True)
    with open(dst_csv, "w", encoding="utf-8", newline="") as g:
        g.write(header + "\n")
        for r in tail:
            g.write(r + "\n")
    return True


def build_lastN_folder(live_csv_dir: Path, lastN_dir: Path, n_last: int) -> List[str]:
    if lastN_dir.exists():
        shutil.rmtree(lastN_dir, ignore_errors=True)
    lastN_dir.mkdir(parents=True, exist_ok=True)
    nodes = []
    for p in sorted(live_csv_dir.glob("m3-*.csv")):
        if copy_last_n_rows(p, lastN_dir / p.name, n_last):
            nodes.append(p.stem)
    return nodes


# -----------------------------
# Recommender
# -----------------------------
def run_recommender(
    *,
    recommender_py: Path,
    bundle: Path,
    exp_folder: Path,
    out_csv: Path,
    interval_s: float,
    n_last: int,
    pdr_target: float,
    extra_args: List[str],
) -> int:
    cmd = [
        sys.executable,
        str(recommender_py),
        "--mode", "recommend-lastN",
        "--bundle", str(bundle),
        "--exp-folder", str(exp_folder),
        "--out", str(out_csv),
        "--interval", str(interval_s),
        "--n-last", str(n_last),
        "--start", "0",
        "--pdr-target", str(pdr_target),
    ] + (extra_args or [])
    print("\n[RECO] running:", " ".join(cmd))
    return subprocess.run(cmd, check=False).returncode


# -----------------------------
# Apply reconfiguration via serial FIFO
# -----------------------------
def send_serial_command(cmd_fifo: Path, cmd_lock: Path, line: str) -> None:
    """
    Use the same locking idea as serial_aggregator.sh (flock on lock file),
    then write a single line into the FIFO.
    """
    cmd_fifo = Path(cmd_fifo)
    cmd_lock = Path(cmd_lock)

    if not cmd_fifo.exists():
        raise FileNotFoundError(f"serial cmd fifo not found: {cmd_fifo}")

    cmd_lock.parent.mkdir(parents=True, exist_ok=True)

    with open(cmd_lock, "w") as lf:
        fcntl.flock(lf, fcntl.LOCK_EX)
        try:
            # Opening FIFO for write will block if reader not present; that’s OK when serial_aggregator is running
            with open(cmd_fifo, "w", buffering=1, encoding="utf-8") as ff:
                ff.write(line.rstrip("\n") + "\n")
                ff.flush()
        finally:
            fcntl.flock(lf, fcntl.LOCK_UN)


def _lower_map(headers: List[str]) -> Dict[str, str]:
    return {h.strip().lower(): h for h in headers}


def _pick(headers: List[str], candidates: List[str]) -> Optional[str]:
    m = _lower_map(headers)
    for c in candidates:
        if c.lower() in m:
            return m[c.lower()]
    return None

def apply_recommendations_csv(
    reco_csv: Path,
    cmd_fifo: Path,
    cmd_lock: Path,
    *,
    apply_all: bool = False,
) -> int:
    """
    Reads the avg_recommender output CSV (your format) and sends:
      m3-{node_id}; gomach_reconf <cp_us> <sf_us> <cp_max_us> <max_alloc_sender_num> <use_tdma>

    Expected columns (from your recommender):
      - node
      - CONFIG_GNRC_GOMACH_CP_DURATION_US
      - GNRC_GOMACH_CP_DURATION_MAX_US
      - CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US
      - use_tdma
    Optional:
      - affected  (if present and apply_all==False -> only affected==1 are applied)
      - kmax      (used as max_alloc_sender_num only if use_tdma==1)
    Rule:
      - if use_tdma==0 -> force max_alloc_sender_num=0
    """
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
        has_kmax = "kmax" in headers

        for row in reader:
            node = (row.get("node") or "").strip()
            if not node:
                continue

            # Default behavior: apply only affected nodes if column exists
            if (not apply_all) and has_affected:
                try:
                    if int(float(row.get("affected", "0"))) != 1:
                        continue
                except Exception:
                    continue

            # accept "m3-176" or "176"
            node_id = node.split("-", 1)[1] if node.startswith("m3-") else node

            cp_us = int(float(row["CONFIG_GNRC_GOMACH_CP_DURATION_US"]))
            cp_max_us = int(float(row["GNRC_GOMACH_CP_DURATION_MAX_US"]))
            sf_us = int(float(row["CONFIG_GNRC_GOMACH_SUPERFRAME_DURATION_US"]))
            use_tdma = int(float(row["use_tdma"]))

            max_alloc = 0
            if use_tdma != 0 and has_kmax:
                # If you later enable TDMA, kmax is the best proxy for max_alloc_sender_num
                max_alloc = int(float(row["kmax"]))

            if use_tdma == 0:
                max_alloc = 0

            line = f"m3-{node_id}; gomach_reconf {cp_us} {sf_us} {cp_max_us} {max_alloc} {use_tdma}"
            print(f"[APPLY] {line}")
            send_serial_command(cmd_fifo, cmd_lock, line)
            sent += 1

    return sent
# -----------------------------
# exp.sh runner (parse EXP_ID)
# -----------------------------
EXP_ID_RE = re.compile(r"\(id=([0-9]+)\)")


@dataclass
class ExpInfo:
    exp_name: str
    exp_id: Optional[str] = None



def run_exp_and_capture_info(exp_cmd: List[str], info: ExpInfo) -> int:
    """
    Run exp.sh and parse EXP_ID from its stdout.
    We do NOT write to a dedicated exp_log here anymore, because stdout/stderr
    will be tee'd globally once EXP_ID is known.
    """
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
        print(line, end="")  # will go to stdout (and later to TeeStream when enabled)
        tail.append(line.rstrip("\n"))

        if info.exp_id is None:
            m = EXP_ID_RE.search(line)
            if m:
                info.exp_id = m.group(1).strip()

    rc = proc.wait()

    if rc != 0:
        print(f"\n[DEBUG] exp.sh exited rc={rc}.")
        print("[DEBUG] Last output lines:")
        for l in tail:
            print(l)

    return rc

# -----------------------------
# Main
# -----------------------------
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
    ap.add_argument("--root-ip", default="2001:db8::1")
    ap.add_argument("--start-period-ms", default="500")

    # Monitoring/Reco
    ap.add_argument("--csv-rt-out", default="./csv_rt")
    ap.add_argument("--from-start", action="store_true")
    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--pdr-target", type=float, default=0.80)
    ap.add_argument("--patience", type=int, default=3)
    ap.add_argument("--cooldown", type=int, default=5)
    ap.add_argument("--n-last", type=int, default=10)

    ap.add_argument("--bundle", required=True)
    ap.add_argument("--avg-recommender", required=True)

    ap.add_argument("--extra-reco-args", nargs=argparse.REMAINDER, default=[],
                    help="Extra args forwarded to avg_recommender.py (after --extra-reco-args)")

    ap.add_argument("--exp-extra", nargs=argparse.REMAINDER, default=[],
                    help="Extra args forwarded to exp.sh (after --exp-extra)")

    # GoMacH params
    ap.add_argument("--wp-ms", type=int, default=10)
    ap.add_argument("--max-wp-mult", type=int, default=3)
    ap.add_argument("--sf-wp-mult", type=int, default=40)
    ap.add_argument("--cp-extend-threshold", type=int, default=5)
    ap.add_argument("--tx-busy-threshold", type=int, default=5)
    ap.add_argument("--max-alloc-sender-num", type=int, default=0)

    # build control
    ap.add_argument("--board", default="iotlab-m3")
    # ap.add_argument("--no-prebuild", action="store_true")
    ap.add_argument("--bash-trace", action="store_true")

    # apply online
    ap.add_argument("--apply-reco", action="store_true",
                    help="Apply recommended reconfiguration online via serial command FIFO")
    
    ap.add_argument("--apply-all", action="store_true",
                help="Apply reconfiguration to ALL rows in reco CSV (default: only affected==1 when column exists)")

    args = ap.parse_args()

    exp_sh = Path(args.exp_sh).resolve()
    if not exp_sh.exists():
        raise SystemExit(f"ERROR: exp.sh not found: {exp_sh}")

    app_dir = Path(args.fir_path).resolve()
    if not app_dir.is_dir():
        raise SystemExit(f"ERROR: fir-path is not a directory: {app_dir}")

    recommender_py = Path(args.avg_recommender).resolve()
    bundle = Path(args.bundle).resolve()
    if not recommender_py.exists():
        raise SystemExit(f"ERROR: avg_recommender.py not found: {recommender_py}")
    if not bundle.exists():
        raise SystemExit(f"ERROR: bundle not found: {bundle}")

    exp_name_auto, params = build_single_experiment_from_args(args)
    exp_name = args.name.strip() or exp_name_auto

    # if not args.no_prebuild:
    #     rc_build = run_local_build(app_dir, args.board, params)
    #     if rc_build != 0:
    #         raise SystemExit(f"ERROR: local build failed (rc={rc_build}).")

    # Build exp.sh args (exactly like one_run style)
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
        "--start-period-ms", str(args.start_period_ms),
    ] + list(args.exp_extra or [])

    # Always run via bash (no exec format error, no bash -lc PATH issues)
    if args.bash_trace:
        exp_cmd = ["bash", "-x", str(exp_sh)] + exp_args
    else:
        exp_cmd = ["bash", str(exp_sh)] + exp_args

    # exp log
    # ---- Start exp.sh in a thread, but first capture early output to a "pending" file ----
    logs_rt = Path("./logs_rt").resolve()
    logs_rt.mkdir(parents=True, exist_ok=True)

    tmp_early = logs_rt / f"exp_run_pending_{int(time.time())}.log"
    early_fh = open(tmp_early, "w", encoding="utf-8")

    # Tee stdout/stderr to pending file until EXP_ID is known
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

    # Wait for EXP_ID
    while not exp_done.is_set():
        if info.exp_id:
            break
        time.sleep(0.2)

    if not info.exp_id:
        # exp ended before EXP_ID appeared
        t.join()
        early_fh.flush()
        early_fh.close()
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr
        raise SystemExit(
            f"ERROR: exp.sh failed before EXP_ID could be parsed (rc={exp_rc_holder['rc']}). See: {tmp_early}"
        )

    exp_id = info.exp_id

    # ---- Switch to final log named exactly: logs_rt/exp_run_{exp_id}.log ----
    final_log = logs_rt / f"exp_run_{exp_id}.log"
    final_fh = open(final_log, "w", encoding="utf-8")

    # Copy pending content into final log
    early_fh.flush()
    early_fh.close()
    with open(tmp_early, "r", encoding="utf-8", errors="replace") as rf:
        final_fh.write(rf.read())
    final_fh.flush()
    try:
        tmp_early.unlink()
    except Exception:
        pass

    # Rewire stdout/stderr to final log (Python prints + exp.sh output + apply logs + triggers)
    sys.stdout = TeeStream(orig_stdout, final_fh)
    sys.stderr = TeeStream(orig_stderr, final_fh)

    print(f"\n[LOG] Combined run log: {final_log}")
    print(f"[LOG] EXP_NAME={exp_name} EXP_ID={exp_id}")
    # ---- end exp logging setup ----

    logdir = Path("./logs") / f"{exp_name}_{exp_id}"
    logfile = logdir / f"serial_{exp_name}_{exp_id}.log"

    # Command FIFO/lock (must be created by serial_aggregator.sh called from exp.sh)
    cmd_fifo = logdir / f"serial_cmd_{exp_id}.fifo"
    cmd_lock = logdir / f"serial_cmd_{exp_id}.lock"

    print(f"\n[MONITOR] EXP_NAME={exp_name} EXP_ID={exp_id}")
    print(f"[MONITOR] logfile : {logfile}")
    if args.apply_reco:
        print(f"[MONITOR] cmd fifo : {cmd_fifo}")
        print(f"[MONITOR] cmd lock : {cmd_lock}")

    # Wait logfile
    deadline = time.time() + 600
    while not logfile.exists():
        if exp_done.is_set():
            raise SystemExit(f"ERROR: exp.sh finished but logfile never appeared: {logfile}")
        if time.time() > deadline:
            raise SystemExit(f"ERROR: logfile did not appear within 10 minutes: {logfile}")
        time.sleep(0.5)

    # Realtime per-node CSV out
    outdir = Path(args.csv_rt_out).resolve() / f"{exp_name}_{exp_id}"
    outdir.mkdir(parents=True, exist_ok=True)

    stop_flag = threading.Event()
    writer = PerNodeCSVWriter(outdir)
    st: Dict[str, NodeState] = {}
    last_pdr_win: Dict[str, deque] = {}

    try:
        for line in tail_follow(logfile, from_start=bool(args.from_start), stop_flag=stop_flag, poll_s=0.2):
            # Don't break immediately on exp_done: tail_follow will return empty
            # string (EOF) once the file is fully drained; breaking here would
            # discard the last batch of MAC_METRICS lines.
            parsed = parse_semicolon_line(line)
            if not parsed:
                continue
            _ts_unix, node, payload = parsed

            mac = parse_csv_payload(payload, "MAC_METRICS")
            if mac is None:
                continue

            expected = len(RAW_FIELDS)
            if len(mac) < expected:
                mac = mac + [""] * (expected - len(mac))
            elif len(mac) > expected:
                mac = mac[:expected]

            raw = dict(zip(RAW_FIELDS, mac))

            t_ms = to_float(raw["t_ms"])
            wake_ms = to_float(raw["wake_ms"])
            total_ms = to_float(raw["total_ms"])

            tx_success = to_float(raw["tx_success"]) or 0.0
            tx_fail = to_float(raw["tx_fail"]) or 0.0
            tx_busy = to_float(raw["tx_busy"]) or 0.0
            tx_qdrop = to_float(raw["tx_queue_drop"]) or 0.0

            rssi_dbm = to_float(raw["rssi_dbm"])
            chan = to_float(raw["chan"])
            txp_dbm = to_float(raw["txp_dbm"])
            cca_th_dbm = to_float(raw["cca_th_dbm"])
            ed_dbm = to_float(raw["ed_dbm"])

            ns = st.setdefault(node, NodeState())

            pdr_win = None
            if ns.last_tx_success is not None:
                ds = tx_success - ns.last_tx_success
                df = tx_fail - (ns.last_tx_fail or 0.0)
                db = tx_busy - (ns.last_tx_busy or 0.0)
                dq = tx_qdrop - (ns.last_tx_qdrop or 0.0)

                if ds >= 0 and df >= 0 and db >= 0 and dq >= 0:
                    denom = ds + df + db + dq
                    pdr_win = (ds / denom) if denom > 0 else None

            ns.last_tx_success = tx_success
            ns.last_tx_fail = tx_fail
            ns.last_tx_busy = tx_busy
            ns.last_tx_qdrop = tx_qdrop

            row = {
                "t_ms": "" if t_ms is None else int(t_ms),
                "wake_ms": "" if wake_ms is None else int(wake_ms),
                "total_ms": "" if total_ms is None else int(total_ms),
                "tx_success": int(tx_success),
                "tx_fail": int(tx_fail),
                "tx_busy": int(tx_busy),
                "tx_queue_drop": int(tx_qdrop),
                "rssi_dbm": "" if rssi_dbm is None else rssi_dbm,
                "chan": "" if chan is None else chan,
                "txp_dbm": "" if txp_dbm is None else txp_dbm,
                "cca_th_dbm": "" if cca_th_dbm is None else cca_th_dbm,
                "ed_dbm": "" if ed_dbm is None else ed_dbm,
                "pdr_win_online": "" if pdr_win is None else f"{pdr_win:.6f}",
            }
            writer.append_row(node, row)

            if pdr_win is None:
                continue

            if ns.cooldown_left > 0:
                ns.cooldown_left -= 1
                continue

            if pdr_win < float(args.pdr_target):
                ns.under_count += 1
            else:
                ns.under_count = 0

            dqbuf = last_pdr_win.setdefault(node, deque(maxlen=10))
            dqbuf.append(pdr_win)

            if ns.under_count >= int(args.patience):
                print(f"\n[TRIGGER] node={node} pdr_win={pdr_win:.3f} (<{args.pdr_target}) "
                      f"for {ns.under_count} consecutive windows")

                # Snapshot the lastN data NOW (in main thread, fast/cheap)
                # Use a unique dir per trigger so concurrent jobs don't collide
                lastN_dir = outdir / f"_lastN_tmp_{int(time.time() * 1000)}"
                nodes_included = build_lastN_folder(outdir, lastN_dir, int(args.n_last))
                if not nodes_included:
                    print("[TRIGGER] not enough data yet; skipping")
                    ns.under_count = 0
                    continue

                # Capture all closure args by value before spawning thread
                _reco_out   = outdir / f"recommended_cfg_{int(time.time())}.csv"
                _lastN_dir  = lastN_dir
                _rpy        = recommender_py
                _bundle     = bundle
                _interval   = float(args.interval)
                _n_last     = int(args.n_last)
                _pdr_target = float(args.pdr_target)
                _extra      = list(args.extra_reco_args)
                _apply_reco = args.apply_reco
                _apply_all  = args.apply_all
                _cmd_fifo   = cmd_fifo
                _cmd_lock   = cmd_lock

                def _reco_job(
                    reco_out=_reco_out, lastN=_lastN_dir,
                    rpy=_rpy, bndl=_bundle,
                    interval=_interval, n_last=_n_last,
                    pdr_tgt=_pdr_target, extra=_extra,
                    apply_reco=_apply_reco, apply_all=_apply_all,
                    fifo=_cmd_fifo, lock=_cmd_lock,
                ):
                    # Non-blocking acquire: if a previous job is still running, skip.
                    # This prevents stacking reco jobs while tail_follow keeps draining.
                    if not _reco_lock.acquire(blocking=False):
                        print("[RECO] previous job still running — skipping this trigger")
                        shutil.rmtree(lastN, ignore_errors=True)
                        return
                    try:
                        rc = run_recommender(
                            recommender_py=rpy,
                            bundle=bndl,
                            exp_folder=lastN,
                            out_csv=reco_out,
                            interval_s=interval,
                            n_last=n_last,
                            pdr_target=pdr_tgt,
                            extra_args=extra,
                        )
                        if rc != 0:
                            print(f"[RECO] recommender exited with code {rc}")
                        else:
                            print(f"[RECO] saved: {reco_out}")
                            if apply_reco:
                                try:
                                    n_sent = apply_recommendations_csv(
                                        reco_out, fifo, lock, apply_all=apply_all
                                    )
                                    print(f"[APPLY] sent {n_sent} gomach_reconf commands")
                                except Exception as e:
                                    print(f"[APPLY] FAILED: {e}")
                    finally:
                        _reco_lock.release()
                        shutil.rmtree(lastN, ignore_errors=True)

                threading.Thread(target=_reco_job, daemon=True).start()

                ns.cooldown_left = int(args.cooldown)
                ns.under_count = 0

    except KeyboardInterrupt:
        print("\n[STOP] Ctrl+C received, stopping...")
    finally:
        stop_flag.set()
        writer.close()
        t.join()
        print(f"\n[EXP] exp.sh finished with rc={exp_rc_holder['rc']}")
        try:
            final_fh.flush()
            final_fh.close()
        except Exception:
            pass

        # restore original streams
        sys.stdout = orig_stdout
        sys.stderr = orig_stderr

        sys.exit(exp_rc_holder["rc"])


if __name__ == "__main__":
    main()