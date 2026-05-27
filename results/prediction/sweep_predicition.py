#!/usr/bin/env python3

import argparse
import subprocess
import sys
from pathlib import Path
from typing import List

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
import time

def fmt_sec(sec: float) -> str:
    sec = float(sec)
    h = int(sec // 3600)
    m = int((sec % 3600) // 60)
    s = sec % 60
    if h > 0:
        return f"{h:d}h {m:02d}m {s:05.2f}s"
    if m > 0:
        return f"{m:d}m {s:05.2f}s"
    return f"{s:.3f}s"

def run_one(
    predict_script: Path,
    exp_folder: Path,
    outdir: Path,
    interval: float,
    agg_windows: int,
    strict_features: bool,
    calib_every: int,
    extra_args: List[str],
    bundle: Path = None,
    periodic_bundle: Path = None,
    burst_bundle: Path = None,
) -> Path:
    """
    Runs the predictor once.
    The predictor writes: outdir/<EXP_FOLDER_NAME>/summary.csv
    Returns that summary.csv path.
    """
    cmd = [
        sys.executable, str(predict_script),
        "--exp-folder", str(exp_folder),
        "--interval", str(interval),
        "--agg-windows", str(agg_windows),
        "--rollout", "ar_calib",
        "--calib-every", str(calib_every),
        "--outdir", str(outdir),
    ]

    if bundle is not None:
        cmd += ["--bundle", str(bundle)]
    elif periodic_bundle is not None and burst_bundle is not None:
        cmd += [
            "--periodic-bundle", str(periodic_bundle),
            "--burst-bundle", str(burst_bundle),
        ]
    else:
        raise ValueError("Provide either bundle OR (periodic_bundle and burst_bundle).")

    if strict_features:
        cmd.append("--strict-features")

    cmd += extra_args

    print(">>>", " ".join(cmd))
    subprocess.run(cmd, check=True)

    summary_csv = outdir / exp_folder.name / "summary.csv"
    if not summary_csv.is_file():
        raise FileNotFoundError(f"Missing summary.csv at: {summary_csv}")
    return summary_csv


def save_round_node_mae(summary_csv: Path, out_csv: Path) -> None:
    """
    Read predictor summary.csv (per-node), keep per-node metrics, and save to out_csv.
    """
    df = pd.read_csv(summary_csv).replace([np.inf, -np.inf], np.nan)

    metric_cols = [
        "pdr_next_MAE", "pdr_next_RMSE",
        "duty_next_MAE", "duty_next_RMSE",
        "pdr_next_MAE_periodic", "pdr_next_RMSE_periodic",
        "duty_next_MAE_periodic", "duty_next_RMSE_periodic",
        "pdr_next_MAE_burst", "pdr_next_RMSE_burst",
        "duty_next_MAE_burst", "duty_next_RMSE_burst",
        "periodic_windows", "burst_windows",
        "periodic_eval_rows_pdr", "periodic_eval_rows_duty",
        "burst_eval_rows_pdr", "burst_eval_rows_duty",
    ]

    for col in metric_cols:
        if col in df.columns:
            df[col] = pd.to_numeric(df[col], errors="coerce")
        else:
            df[col] = np.nan

    p = df["pdr_next_MAE"].to_numpy(dtype=float)
    d = df["duty_next_MAE"].to_numpy(dtype=float)
    df["avg_mae"] = np.nanmean(np.vstack([p, d]), axis=0)

    keep = ["node"] + metric_cols + ["avg_mae"]
    out_csv.parent.mkdir(parents=True, exist_ok=True)
    df[keep].to_csv(out_csv, index=False)


def _mean_col(df: pd.DataFrame, col: str) -> float:
    if col not in df.columns:
        return np.nan
    return float(pd.to_numeric(df[col], errors="coerce").mean(skipna=True))


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--predict-script", required=True, help="Path to predict_next_delta.py")
    ap.add_argument("--exp-folder", required=True, help="Experiment folder (contains m3-*.csv)")
    ap.add_argument("--bundle", default="", help="Single-model bundle .joblib")
    ap.add_argument("--periodic-bundle", default="", help="Bundle used when burstiness <= threshold")
    ap.add_argument("--burst-bundle", default="", help="Bundle used when burstiness > threshold")
    ap.add_argument("--outdir", default="predictions_sweep", help="Base output directory for all runs")

    ap.add_argument("--interval", type=float, default=15.0)
    ap.add_argument("--agg-windows", type=int, default=1)
    ap.add_argument("--strict-features", action="store_true")

    ap.add_argument("--calib-min", type=int, default=1)
    ap.add_argument("--calib-max", type=int, default=10)
    ap.add_argument("--calib-step", type=int, default=1,
                help="Step for calib sweep. Example: 2 -> 1,3,5,...")

    ap.add_argument("--extra", nargs=argparse.REMAINDER, default=[],
                    help="Extra args passed to predictor (prefix with --extra). Example: --extra --clip-outputs --cap-kmax 11")

    ap.add_argument("--save-csv", default="calib_sweep_results.csv",
                    help="Write aggregated results CSV name (inside <outdir>/<exp_name>/)")
    ap.add_argument("--save-plot", default="calib_sweep_mae.png",
                    help="Base plot filename (passed to the plot script)")

    # plotting control (passed through to the plot script)
    ap.add_argument("--plot-script", default="plot_sweep.py",
                    help="Plot script filename (in the same folder as this sweep script).")
    ap.add_argument("--plot-showfliers", action="store_true",
                    help="Pass --showfliers to plot script.")
    ap.add_argument("--plot-no-single", action="store_true",
                    help="Pass --no-single to plot script (only combined plot).")
    ap.add_argument("--no-plot", action="store_true",
                    help="Do not call the plot script (just run sweeps + save files).")

    args = ap.parse_args()
    # add validation
    if int(args.calib_step) <= 0:
        raise SystemExit("--calib-step must be >= 1")
    if int(args.calib_min) > int(args.calib_max):
        raise SystemExit("--calib-min must be <= --calib-max")

    predict_script = Path(args.predict_script).expanduser().resolve()
    exp_folder = Path(args.exp_folder).expanduser().resolve()
    outdir_base = Path(args.outdir).expanduser().resolve()

    if not predict_script.is_file():
        raise SystemExit(f"Not a file: {predict_script}")
    if not exp_folder.is_dir():
        raise SystemExit(f"Not a folder: {exp_folder}")

    use_dual_bundles = bool(args.periodic_bundle or args.burst_bundle)

    bundle = None
    periodic_bundle = None
    burst_bundle = None

    if use_dual_bundles:
        if args.bundle:
            raise SystemExit("Use either --bundle OR (--periodic-bundle and --burst-bundle), not both.")
        if not args.periodic_bundle or not args.burst_bundle:
            raise SystemExit("Dual-bundle sweep requires both --periodic-bundle and --burst-bundle.")

        periodic_bundle = Path(args.periodic_bundle).expanduser().resolve()
        burst_bundle = Path(args.burst_bundle).expanduser().resolve()

        if not periodic_bundle.is_file():
            raise SystemExit(f"Not a file: {periodic_bundle}")
        if not burst_bundle.is_file():
            raise SystemExit(f"Not a file: {burst_bundle}")
    else:
        if not args.bundle:
            raise SystemExit("Single-bundle sweep requires --bundle.")
        bundle = Path(args.bundle).expanduser().resolve()
        if not bundle.is_file():
            raise SystemExit(f"Not a file: {bundle}")

    # Save everything under: <outdir>/<exp_folder_name>/
    sweep_outdir = outdir_base / exp_folder.name
    sweep_outdir.mkdir(parents=True, exist_ok=True)

    # Ensure filenames only
    save_plot_name = Path(args.save_plot).name
    save_csv_name = Path(args.save_csv).name

    rows = []
    t_sweep_all_start = time.perf_counter()

    # ---- Run sweeps; save per-round outputs ----
    for k in range(int(args.calib_min), int(args.calib_max) + 1, int(args.calib_step)):
        t_round_start = time.perf_counter()

        # Each calib run uses its own predictor output folder to avoid overwriting
        round_base_outdir = sweep_outdir / f"calib_{k:02d}"
        round_base_outdir.mkdir(parents=True, exist_ok=True)

        # Time predictor execution only
        t_predict_start = time.perf_counter()
        summary_csv = run_one(
            predict_script=predict_script,
            exp_folder=exp_folder,
            outdir=round_base_outdir,
            interval=float(args.interval),
            agg_windows=int(args.agg_windows),
            strict_features=bool(args.strict_features),
            calib_every=int(k),
            extra_args=list(args.extra),
            bundle=bundle,
            periodic_bundle=periodic_bundle,
            burst_bundle=burst_bundle,
        )
        predict_elapsed_s = time.perf_counter() - t_predict_start

        # Save per-node MAEs for this calib round (used later for boxplots)
        node_mae_csv = sweep_outdir / "rounds" / f"calib_{k:02d}_node_mae.csv"
        save_round_node_mae(summary_csv, node_mae_csv)

        # Aggregate means for the sweep summary table
        df_node = pd.read_csv(node_mae_csv).replace([np.inf, -np.inf], np.nan)
        pdr_mean = _mean_col(df_node, "pdr_next_MAE")
        duty_mean = _mean_col(df_node, "duty_next_MAE")
        avg_mean = _mean_col(df_node, "avg_mae")

        round_elapsed_s = time.perf_counter() - t_round_start

        rows.append({
            "calib_every": int(k),
            "pdr_next_MAE_mean": _mean_col(df_node, "pdr_next_MAE"),
            "pdr_next_RMSE_mean": _mean_col(df_node, "pdr_next_RMSE"),
            "duty_next_MAE_mean": _mean_col(df_node, "duty_next_MAE"),
            "duty_next_RMSE_mean": _mean_col(df_node, "duty_next_RMSE"),
            "pdr_next_MAE_periodic_mean": _mean_col(df_node, "pdr_next_MAE_periodic"),
            "pdr_next_RMSE_periodic_mean": _mean_col(df_node, "pdr_next_RMSE_periodic"),
            "duty_next_MAE_periodic_mean": _mean_col(df_node, "duty_next_MAE_periodic"),
            "duty_next_RMSE_periodic_mean": _mean_col(df_node, "duty_next_RMSE_periodic"),
            "pdr_next_MAE_burst_mean": _mean_col(df_node, "pdr_next_MAE_burst"),
            "pdr_next_RMSE_burst_mean": _mean_col(df_node, "pdr_next_RMSE_burst"),
            "duty_next_MAE_burst_mean": _mean_col(df_node, "duty_next_MAE_burst"),
            "duty_next_RMSE_burst_mean": _mean_col(df_node, "duty_next_RMSE_burst"),
            "avg_mae_mean": _mean_col(df_node, "avg_mae"),
            "nodes": int(len(df_node)),
            "predict_time_s": float(predict_elapsed_s),      # predictor subprocess only
            "round_total_time_s": float(round_elapsed_s),    # predictor + postprocessing
            "node_mae_csv": str(node_mae_csv),
            "summary_csv": str(summary_csv),
            "round_outdir": str(round_base_outdir),
        })

        print(
            f"calib_every={k}  "
            f"pdr_MAE={pdr_mean:.6f}  duty_MAE={duty_mean:.6f}  avg={avg_mean:.6f}  "
            f"predict_time={fmt_sec(predict_elapsed_s)}  "
            f"round_total={fmt_sec(round_elapsed_s)}"
        )

    total_sweep_elapsed_s = time.perf_counter() - t_sweep_all_start
    print(f"Total sweep time (without plotting): {fmt_sec(total_sweep_elapsed_s)}")
    res = pd.DataFrame(rows).sort_values("calib_every").reset_index(drop=True)

    # ---- Save sweep table ----
    csv_path = sweep_outdir / save_csv_name
    res.to_csv(csv_path, index=False)
    print(f"\nWrote: {csv_path}")

    # ---- Call the plotting script (same folder) ----
    if args.no_plot:
        print("Skipping plot script (--no-plot).")
        return

    this_dir = Path(__file__).resolve().parent
    plot_script = (this_dir / args.plot_script).resolve()
    if not plot_script.is_file():
        raise SystemExit(f"Plot script not found: {plot_script}")

    plot_cmd = [
        sys.executable, str(plot_script),
        "--sweep-outdir", str(outdir_base),
        "--exp-folder", str(exp_folder),
        "--calib-min", str(int(args.calib_min)),
        "--calib-max", str(int(args.calib_max)),
        "--save-plot", str(save_plot_name),
    ]
    if args.plot_showfliers:
        plot_cmd.append("--showfliers")
    if args.plot_no_single:
        plot_cmd.append("--no-single")

    print("\n>>> plotting:", " ".join(plot_cmd))
    subprocess.run(plot_cmd, check=True)


if __name__ == "__main__":
    main()
