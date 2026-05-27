#!/usr/bin/env python3
"""
Run a GoMacH parameter sweep using exp.sh (one experiment per configuration).

This version builds a FULL-FACTORIAL matrix over these 2 parameters:
  - max_alloc_sender_num   (vTDMA-related)
  - burst_pkts             (application burst size)

Fixed:
  - cp_duration_us (WP) = 10 ms
  - cp_duration_max_us = 5 * WP
  - cp_extend_threshold = 5
  - burst period = 15000 ms
  - burst interval = 3 ms

Notes:
- superframe_duration_us is kept at a fixed baseline of 20 * WP plus the time
  needed to accommodate max_alloc slots of 5 ms each.
- This script assumes exp.sh accepts --start-burst-pkts. If your exp.sh does
  not support that argument yet, you need to add it there as well.
"""

import argparse
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import List, Tuple

US_PER_MS = 1000
DEFAULT_SLEEP_BETWEEN_EXPS_S = 150.0
EXP_DURATION_MIN = "30"  # minutes

# Fixed traffic profile requested by user
BURST_PERIOD_MS = 15000
BURST_INTERVAL_MS = 3

def positive_int(x: str) -> int:
    try:
        v = int(x)
    except ValueError as e:
        raise argparse.ArgumentTypeError(f"Expected int, got: {x!r}") from e
    if v <= 0:
        raise argparse.ArgumentTypeError(f"Value must be > 0, got: {v}")
    return v

@dataclass(frozen=True)
class GomachParams:
    cp_duration_us: int
    cp_duration_max_us: int
    superframe_duration_us: int
    cp_extend_threshold: int
    max_alloc_sender_num: int
    enable_vtdma: int  # 0/1
    burst_pkts: int


def sanitize_name(s: str) -> str:
    return (
        s.replace("CONFIG_", "")
         .replace("GNRC_", "")
         .replace("/", "_")
         .replace(" ", "_")
    )



def build_experiment_matrix() -> List[Tuple[str, str, GomachParams]]:
    """
    Returns list of tuples:
      (group_name, exp_id_str, params)
    """
    exps: List[Tuple[str, str, GomachParams]] = []

    # ---- Fixed WP ----
    wp_ms = 10
    wp_us = wp_ms * US_PER_MS  # 10000 us

    # Fixed cp_max = 3 * WP
    cp_max_wp_multiplier = 3
    cp_max_us = cp_max_wp_multiplier * wp_us  # 30000 us

    # max_alloc_sender_num is now constant
    max_alloc = 25
    enable_vtdma = 1

    # Sweep desired TDMA slot counts through SF
    # slot_counts = [10, 20, 30, 40, 50, 60, 70, 80, 90, 100]
    slot_counts = [90, 100]
    burst_pkts_values = [5, 10, 20, 30, 40]

    SLOT_SIZE_US = 5000
    cp_extend_threshold = 5

    for slot_count in slot_counts:
        # SF ≈ CP_max + N * slot_size
        sf_us = cp_max_us + slot_count * SLOT_SIZE_US

        for burst_pkts in burst_pkts_values:
            params = GomachParams(
                cp_duration_us=wp_us,
                cp_duration_max_us=cp_max_us,
                superframe_duration_us=sf_us,
                cp_extend_threshold=cp_extend_threshold,
                max_alloc_sender_num=max_alloc,
                enable_vtdma=enable_vtdma,
                burst_pkts=burst_pkts,
            )

            exp_id = (
                f"CP{wp_us}"
                f"_MAX{cp_max_us}"
                f"_SF{sf_us}"
                f"_SLOTS{slot_count}"
                f"_ALLOC{max_alloc}"
                f"_BPKTS{burst_pkts}"
            )
            exps.append(("BURST_", exp_id, params))

    return exps


def run_one_experiment(cmd: List[str], exp_name: str) -> int:
    print("\n==============================")
    print(f"RUN: {exp_name}")
    print("CMD:", " ".join(cmd))
    print("==============================\n")
    return subprocess.run(cmd, check=False).returncode


def main() -> None:
    p = argparse.ArgumentParser(description="Run GoMacH parameter sweep using exp.sh (one run per config).")
    p.add_argument("--exp-sh", default="./exp.sh")
    p.add_argument("--login", default="mahmod")
    p.add_argument("--site", default="lille")
    p.add_argument("--archi", default="m3")
    p.add_argument("--app-dir", required=True)
    p.add_argument("--nodes", required=True)
    p.add_argument("--root-node", default="m3-100")
    p.add_argument("--root-ip", default="2001:db8::1")

    # Keep the existing exp.sh argument name for compatibility.
    # In your firmware this value is the spacing between packets inside one burst.
    p.add_argument("--start-period-ms", type=positive_int, default=BURST_INTERVAL_MS)

    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--stop-on-fail", action="store_true")

    p.add_argument(
        "--sleep-between-s",
        type=float,
        default=DEFAULT_SLEEP_BETWEEN_EXPS_S,
        help=f"Sleep between experiments in seconds (default: {DEFAULT_SLEEP_BETWEEN_EXPS_S})",
    )

    p.add_argument("extra_exp_args", nargs="*", help="Extra args forwarded to exp.sh (place after --)")
    args = p.parse_args()

    exp_sh = Path(args.exp_sh).resolve()
    app_dir = Path(args.app_dir).resolve()

    if not exp_sh.exists():
        print(f"ERROR: exp.sh not found: {exp_sh}", file=sys.stderr)
        sys.exit(2)
    if not app_dir.is_dir():
        print(f"ERROR: app dir not found: {app_dir}", file=sys.stderr)
        sys.exit(2)

    try:
        exp_sh.chmod(exp_sh.stat().st_mode | 0o111)
    except Exception:
        pass

    matrix = build_experiment_matrix()
    failures: List[str] = []

    print(f"[INFO] Total experiments in matrix: {len(matrix)}")  # 6 * 4 = 24

    for idx, (group_name, exp_id, params) in enumerate(matrix):
        exp_name = f"{sanitize_name(group_name)}_{exp_id}"

        cmd = [
            str(exp_sh),
            "-u", args.login,
            "-s", args.site,
            "-d", EXP_DURATION_MIN,
            "--fir-path", str(app_dir),
            "-n", args.nodes,
            "--archi", args.archi,
            "--name", exp_name,
            "--cp-duration-us", str(params.cp_duration_us),
            "--cp-duration-max-us", str(params.cp_duration_max_us),
            "--superframe-duration-us", str(params.superframe_duration_us),
            "--cp-extend-threshold", str(params.cp_extend_threshold),
            "--max-alloc-sender-num", str(params.max_alloc_sender_num),
            "--enable-vtdma", str(params.enable_vtdma),
            "--root-node", args.root_node,
            "--root-ip", args.root_ip,
            "--start-period-ms", str(BURST_INTERVAL_MS),
            "--start-burst-pkts", str(params.burst_pkts),
        ] + args.extra_exp_args

        if args.dry_run:
            print(f"[DRY-RUN] Would run: {exp_name}")
            print("CMD:", " ".join(cmd))
        else:
            rc = run_one_experiment(cmd, exp_name)
            if rc != 0:
                failures.append(exp_name)
                print(f"[FAIL] {exp_name} exited with code {rc}", file=sys.stderr)
                if args.stop_on_fail:
                    break
            else:
                print(f"[OK] {exp_name}")

        if idx != len(matrix) - 1:
            print(f"\n[SLEEP] Waiting {args.sleep_between_s} seconds before next experiment...\n")
            time.sleep(args.sleep_between_s)

    print("\n========== SUMMARY ==========")
    print(f"Total experiments in matrix: {len(matrix)}")
    if failures:
        print(f"Failures ({len(failures)}):")
        for f in failures:
            print(" -", f)
        sys.exit(1)

    print("All experiments finished successfully.")
    sys.exit(0)


if __name__ == "__main__":
    main()
