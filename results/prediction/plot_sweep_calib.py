#!/usr/bin/env python3

import argparse
from pathlib import Path

import numpy as np
import pandas as pd
import matplotlib.pyplot as plt
from matplotlib.patches import Patch


def _medians_per_case(data_list):
    """Return list of medians (or nan if empty) for each case."""
    meds = []
    for arr in data_list:
        a = np.asarray(arr, dtype=float)
        a = a[np.isfinite(a)]
        meds.append(float(np.median(a)) if a.size else np.nan)
    return meds


def _flatten_finite(data_list):
    """Concatenate list of arrays, keep only finite values."""
    if not data_list:
        return np.array([], dtype=float)
    arr = np.concatenate([np.asarray(x, dtype=float) for x in data_list if len(x)], axis=0) \
        if any(len(x) for x in data_list) else np.array([], dtype=float)
    return arr[np.isfinite(arr)]


def _add_global_median_line(data_list, label="Overall median", linestyle="--", linewidth=1.8):
    """Add a horizontal line at the median of all values in data_list."""
    allv = _flatten_finite(data_list)
    if allv.size == 0:
        return None
    med = float(np.median(allv))
    plt.axhline(med, linestyle=linestyle, linewidth=linewidth, color="black", alpha=0.9, label=label)
    return med


def _safe_metric_array(df: pd.DataFrame, col: str) -> np.ndarray:
    vals = pd.to_numeric(df.get(col, np.nan), errors="coerce").to_numpy(dtype=float)
    vals = vals[np.isfinite(vals)]
    return 100.0 * vals


def _load_metric_boxes_percent(rounds_dir: Path, xs: list[int], col: str):
    boxes = []
    have_any = False

    for k in xs:
        f = rounds_dir / f"calib_{k:02d}_node_mae.csv"
        if not f.is_file():
            print(f"[skip] missing: {f}")
            boxes.append(np.array([]))
            continue

        df = pd.read_csv(f).replace([np.inf, -np.inf], np.nan)
        arr = _safe_metric_array(df, col)
        boxes.append(arr)
        if len(arr):
            have_any = True

    return boxes, have_any


def _load_boxes_percent(rounds_dir: Path, xs: list[int]):
    pdr_boxes, have_pdr = _load_metric_boxes_percent(rounds_dir, xs, "pdr_next_MAE")
    duty_boxes, have_duty = _load_metric_boxes_percent(rounds_dir, xs, "duty_next_MAE")

    if not (have_pdr or have_duty):
        raise SystemExit("No global PDR/Duty data found to plot (all rounds missing/empty).")

    return pdr_boxes, duty_boxes


def _save_single_boxplot(data, xs, ylabel, title, out_path: Path, showfliers: bool):
    if not any(len(np.asarray(arr)) for arr in data):
        print(f"[skip] no data for: {out_path.name}")
        return

    plt.figure(figsize=(8, 5))
    plt.boxplot(
        data,
        positions=xs,
        widths=0.6,
        showfliers=showfliers,
        medianprops=dict(color="black", linewidth=2.0),
    )
    meds = _medians_per_case(data)
    plt.plot(xs, meds, marker="o", linewidth=2.0, label="Median per calib")
    plt.legend(loc="upper right")

    plt.xlabel("Calibration Length (# windows)", fontsize=14)
    plt.ylabel(ylabel)
    plt.xticks(xs)
    plt.grid()
    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_path, dpi=180)
    plt.savefig(out_path.with_suffix(".pdf"))
    plt.close()
    print(f"Wrote: {out_path}")


def _save_combined_pdr_duty_boxplot(
    pdr_boxes,
    duty_boxes,
    xs,
    out_path: Path,
    showfliers: bool,
    pdr_color: str = "#06109c",
    duty_color: str = "#e4a46c",
    ylabel: str = "MAE (%)",
):
    """
    One figure with two adjacent boxes per calib (colored):
      - PDR box at (k - offset)
      - Duty box at (k + offset)
    MAE is already in percentage.
    """
    if not (any(len(np.asarray(arr)) for arr in pdr_boxes) or any(len(np.asarray(arr)) for arr in duty_boxes)):
        print(f"[skip] no data for: {out_path.name}")
        return

    offset = 0.18
    pdr_pos = [k - offset for k in xs]
    duty_pos = [k + offset for k in xs]

    plt.figure(figsize=(6, 4))

    bp_pdr = plt.boxplot(
        pdr_boxes,
        positions=pdr_pos,
        widths=0.30,
        showfliers=showfliers,
        patch_artist=True,
        boxprops=dict(facecolor=pdr_color, edgecolor="black"),
        medianprops=dict(color="black", linewidth=1.5),
        whiskerprops=dict(color="black"),
        capprops=dict(color="black"),
    )
    for b in bp_pdr["boxes"]:
        b.set_facecolor(pdr_color)

    bp_duty = plt.boxplot(
        duty_boxes,
        positions=duty_pos,
        widths=0.30,
        showfliers=showfliers,
        patch_artist=True,
        boxprops=dict(facecolor=duty_color, edgecolor="black"),
        medianprops=dict(color="black", linewidth=1.5),
        whiskerprops=dict(color="black"),
        capprops=dict(color="black"),
    )
    
    for b in bp_duty["boxes"]:
        b.set_facecolor(duty_color)

    pdr_meds = _medians_per_case(pdr_boxes)
    duty_meds = _medians_per_case(duty_boxes)

    plt.plot(
        pdr_pos,
        pdr_meds,
        marker="o",
        markersize=2,
        markerfacecolor="black",
        markeredgecolor=pdr_color,
        markeredgewidth=1.2,
        linewidth=1.5,
        linestyle="--",
        color=pdr_color,
        label="PDR median trend",
        zorder=3,
    )

    plt.plot(
        duty_pos,
        duty_meds,
        marker="o",
        markersize=2,
        markerfacecolor="black",
        markeredgecolor=duty_color,
        markeredgewidth=1.2,
        linewidth=1.5,
        linestyle="--",
        color=duty_color,
        label="Duty median trend",
        zorder=3,
    )

    plt.xlabel("Calibration Length (# windows)", fontsize=14)
    plt.ylabel(ylabel, fontsize=14)
    plt.xticks(xs, [str(k) for k in xs])

    legend_handles = [
        Patch(facecolor=pdr_color, edgecolor="black", label="PDR"),
        Patch(facecolor=duty_color, edgecolor="black", label="Duty cycle"),
    ]
    plt.legend(handles=legend_handles, loc="upper left")
    plt.grid()

    plt.tight_layout()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    plt.savefig(out_path, dpi=180)
    plt.savefig(out_path.with_suffix(".pdf"))
    plt.close()
    print(f"Wrote: {out_path}")


def _save_metric_family(rounds_dir: Path, xs: list[int], exp_outdir: Path,
                        save_plot_name: str, showfliers: bool, no_single: bool,
                        pdr_col: str, duty_col: str, prefix: str):
    pdr_boxes, have_pdr = _load_metric_boxes_percent(rounds_dir, xs, pdr_col)
    duty_boxes, have_duty = _load_metric_boxes_percent(rounds_dir, xs, duty_col)

    if not (have_pdr or have_duty):
        print(f"[skip] no data found for metric family: {prefix}")
        return

    if not no_single:
        _save_single_boxplot(
            pdr_boxes, xs,
            ylabel="MAE (%)",
            title=f"{prefix} PDR_next MAE distribution across nodes vs calib_every",
            out_path=exp_outdir / f"box_pdr_{prefix}_{save_plot_name}",
            showfliers=bool(showfliers),
        )
        _save_single_boxplot(
            duty_boxes, xs,
            ylabel="MAE (%)",
            title=f"{prefix} Duty_next MAE distribution across nodes vs calib_every",
            out_path=exp_outdir / f"box_duty_{prefix}_{save_plot_name}",
            showfliers=bool(showfliers),
        )

    _save_combined_pdr_duty_boxplot(
        pdr_boxes,
        duty_boxes,
        xs,
        out_path=exp_outdir / f"box_pdr_duty_{prefix}_{save_plot_name}",
        showfliers=bool(showfliers),
    )


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--sweep-outdir", required=True,
                    help="Base sweep output directory (the --outdir you used in the sweep script)")
    ap.add_argument("--exp-folder", required=True,
                    help="Experiment folder path (used only for its name)")
    ap.add_argument("--calib-min", type=int, default=1)
    ap.add_argument("--calib-max", type=int, default=10)
    ap.add_argument("--rounds-dirname", default="rounds",
                    help="Directory name containing per-round node MAE CSVs (default: rounds)")
    ap.add_argument("--save-plot", default="calib_sweep_mae.png",
                    help="Base filename for plots (saved inside <sweep-outdir>/<exp_name>/)")
    ap.add_argument("--showfliers", action="store_true",
                    help="Show outliers in boxplots (default: hidden)")
    ap.add_argument("--no-single", action="store_true",
                    help="If set, do NOT save separate PDR-only and Duty-only plots; only save combined plot.")
    ap.add_argument("--calib-step", type=int, default=1,
                    help="Plot only every n-th calibration value starting from calib-min (e.g., 3 -> 1,4,7,... if calib-min=1)")

    args = ap.parse_args()

    sweep_outdir = Path(args.sweep_outdir).expanduser().resolve()
    exp_folder = Path(args.exp_folder).expanduser().resolve()
    exp_name = exp_folder.name

    exp_outdir = sweep_outdir / exp_name
    rounds_dir = exp_outdir / args.rounds_dirname

    if not exp_outdir.is_dir():
        raise SystemExit(f"Missing exp output dir: {exp_outdir}")
    if not rounds_dir.is_dir():
        raise SystemExit(f"Missing rounds dir: {rounds_dir}")

    save_plot_name = Path(args.save_plot).name
    if args.calib_step <= 0:
        raise SystemExit("--calib-step must be >= 1")

    xs = list(range(int(args.calib_min), int(args.calib_max) + 1, int(args.calib_step)))
    if not xs:
        raise SystemExit("No calibration values selected. Check --calib-min/--calib-max/--calib-step.")

    # Global plots
    pdr_boxes, duty_boxes = _load_boxes_percent(rounds_dir, xs)

    # if not args.no_single:
    #     _save_single_boxplot(
    #         pdr_boxes, xs,
    #         ylabel="MAE (%)",
    #         title="PDR_next MAE distribution across nodes vs calib_every",
    #         out_path=exp_outdir / f"box_pdr_{save_plot_name}",
    #         showfliers=bool(args.showfliers),
    #     )
    #     _save_single_boxplot(
    #         duty_boxes, xs,
    #         ylabel="MAE (%)",
    #         title="Duty_next MAE distribution across nodes vs calib_every",
    #         out_path=exp_outdir / f"box_duty_{save_plot_name}",
    #         showfliers=bool(args.showfliers),
    #     )

    _save_combined_pdr_duty_boxplot(
        pdr_boxes,
        duty_boxes,
        xs,
        out_path=exp_outdir / f"box_pdr_duty_{save_plot_name}",
        showfliers=bool(args.showfliers),
    )

    # # Periodic-only plots
    # _save_metric_family(
    #     rounds_dir=rounds_dir,
    #     xs=xs,
    #     exp_outdir=exp_outdir,
    #     save_plot_name=save_plot_name,
    #     showfliers=bool(args.showfliers),
    #     no_single=bool(args.no_single),
    #     pdr_col="pdr_next_MAE_periodic",
    #     duty_col="duty_next_MAE_periodic",
    #     prefix="periodic",
    # )

    # # Burst-only plots
    # _save_metric_family(
    #     rounds_dir=rounds_dir,
    #     xs=xs,
    #     exp_outdir=exp_outdir,
    #     save_plot_name=save_plot_name,
    #     showfliers=bool(args.showfliers),
    #     no_single=bool(args.no_single),
    #     pdr_col="pdr_next_MAE_burst",
    #     duty_col="duty_next_MAE_burst",
    #     prefix="burst",
    # )


if __name__ == "__main__":
    main()
