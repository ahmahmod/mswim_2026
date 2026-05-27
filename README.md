# AI-Enabled Traffic-Aware Closed-Loop Framework for MAC-Layer Control in Multi-Hop IoT Networks

This repository contains the dataset, implementation, machine-learning models, and experimental results for the paper submitted to **MSWiM 2026**.

The framework targets runtime MAC-layer control in multi-hop IoT networks. It combines online monitoring, prediction, recommendation, and traffic-aware TDMA adaptation to improve reliability while controlling radio duty-cycle cost.

Each folder includes the required Bash scripts and README files needed to reproduce the corresponding experiments.

## Repository Structure

```text
.
├── dataset
├── expirement_run
├── models
├── README.md
├── results
└── RIOT
```

## Folder Description

| Folder | Description |
|---|---|
| `dataset/` | Contains the experimental datasets used for training, validation, and evaluation. |
| `expirement_run/` | Contains the scripts and configuration files used to launch the online experiments. |
| `models/` | Contains the trained machine-learning models used for prediction and recommendation. |
| `results/` | Contains the experimental outputs, logs, figures, and evaluation results. |
| `RIOT/` | Contains the modified RIOT OS implementation used to support runtime MAC-layer control. |
