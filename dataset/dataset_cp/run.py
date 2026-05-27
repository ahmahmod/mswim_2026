#!/usr/bin/env python3
"""
Run a GoMacH parameter sweep using exp.sh (one experiment per configuration).

This version builds a FULL-FACTORIAL matrix over these 3 parameters:
  - cp_duration_us
  - cp_duration_max_us
  - superframe_duration_us

Meaning:
  for each cp_duration_us (WP), we run ALL combinations of:
    - cp_duration_max multiplier values
    - superframe multiplier values

Other parameters remain fixed at their middle (baseline) values.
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
EXP_DURATION_MIN = "60"  # minutes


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


def mid(vals):
    return vals[len(vals) // 2]  # middle element (odd length)


def build_experiment_matrix() -> List[Tuple[str, str, GomachParams]]:
    """
    Returns list of tuples:
      (group_name, exp_id_str, params)

    group_name: logical group (for readability)
    exp_id_str: unique label payload used in --name
    """
    exps: List[Tuple[str, str, GomachParams]] = []

    # 3 values each (your chosen sets)
    wp_ms_values = [10, 15, 20]                 # affects cp_duration_us directly
    max_wp_multipliers = [3, 5, 7]              # cp_duration_max_us = mult * cp_duration_us
    superframe_wp_multipliers = [10, 15, 20, 25, 30]    # superframe_duration_us = mult * cp_duration_us

    # Other params: keep at "mid" baseline
    extend_values = [3, 5, 7]
    tx_busy_values = [3, 5, 7]
    max_alloc_values = [0]  #no vtdma

    base_cp_extend = mid(extend_values)       # 5
    base_tx_busy = mid(tx_busy_values)        # 5
    base_max_alloc = mid(max_alloc_values)    # 7

    # FULL FACTORIAL over the 3 timing parameters
    for wp_ms in wp_ms_values:
        wp_us = wp_ms * US_PER_MS  # cp_duration_us
        for max_mult in max_wp_multipliers:
            cp_max_us = max_mult * wp_us
            for sf_mult in superframe_wp_multipliers:
                sf_us = sf_mult * wp_us

                params = GomachParams(
                    cp_duration_us=wp_us,
                    cp_duration_max_us=cp_max_us,
                    superframe_duration_us=sf_us,
                    cp_extend_threshold=base_cp_extend,
                    max_alloc_sender_num=base_max_alloc,
                )

                # Make name explicit + unique
                exp_id = f"CP{wp_us}_MAX{cp_max_us}_SF{sf_us}"
                exps.append(("TIMING_3D", exp_id, params))

    return exps


def sanitize_name(s: str) -> str:
    return (
        s.replace("CONFIG_", "")
         .replace("GNRC_", "")
         .replace("/", "_")
         .replace(" ", "_")
    )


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
    p.add_argument("--root-ip", default="2001:db8::a4e3:a18d:611b:6f91")

    p.add_argument("--start-period-ms", type=positive_int, default=500)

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
            "--root-node", args.root_node,
            "--root-ip", args.root_ip,
            "--start-period-ms", str(args.start_period_ms),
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
