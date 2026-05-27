# Online LLWN Control Experiments

This repository contains scripts to run online recommendation, prediction, and TDMA-based adaptation experiments for a multi-hop Low-Power and Lossy Wireless Network (LLWN) deployment.

The experiments target a FIT IoT-LAB topology.

The control loop monitors per-node performance, detects reliability degradation or bursty traffic, and applies runtime MAC reconfiguration using learned recommendation and prediction models.

---


## Requirements

Before running the experiments, make sure that:

1. The FIT IoT-LAB experiment is configured and the selected M3 nodes are available.
2. The firmware profile directory exists:
   - `./periodic_profile/` for periodic traffic experiments.
   - `./bursty_profile/` for bursty or mixed traffic experiments.
3. The recommender and predictor `.joblib` model files are available at the specified paths.
4. The execution scripts are executable:

```bash
chmod +x online_tdma_run.py prediction_run.py no_prediction_run.py exp.sh
```

---

## Experiment Modes

The repository supports three main execution modes:

1. Recommendation without prediction and without TDMA.
2. Recommendation with prediction but without TDMA.
3. Recommendation with prediction and TDMA adaptation.

---

## 1. Recommendation Without Prediction and Without TDMA

This mode runs the online recommendation loop using only recent observed measurements. It does not use forecasting and does not enable TDMA adaptation.

### Command

```bash
./run_no_pred_no_tdma.sh
```

### Purpose

This experiment evaluates the effect of recommendation alone. The controller observes the last `N` windows, detects nodes whose PDR remains below the target, and applies a recommended GoMacH configuration.

---

## 2. Recommendation With Prediction and Without TDMA

This mode combines online recommendation with forecasting. The prediction model estimates the future PDR over the next horizon and triggers proactive recommendation when future reliability is expected to degrade.

### Command

```bash
./run_no_tdma.sh
```

### Purpose

This experiment evaluates whether prediction improves the responsiveness of the closed-loop controller. Instead of waiting only for observed PDR degradation, the controller forecasts short-term performance and can trigger adaptation earlier.

---

## 3. Recommendation With Prediction and TDMA Adaptation

This mode is the most complete closed-loop configuration. It combines:

- recommendation,
- proactive prediction,
- traffic-regime gating,
- burstiness detection,
- and TDMA adaptation.

It uses separate prediction models for periodic and bursty regimes.

### Command

```bash
./run_tdma.sh
```

### Purpose

This experiment evaluates the full traffic-aware control loop. The controller uses burstiness measurements to decide whether the network is operating under periodic or bursty traffic. Under bursty conditions, it can activate TDMA-oriented adaptation to improve reliability.

---

