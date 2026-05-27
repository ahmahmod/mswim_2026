#!/usr/bin/env bash
python3 new_prediction_two_regimes.py   \
--mode build-dataset   \
--root ../../dataset/dataset_cp/csv/   \
--root ../../dataset/dataset_tdma/csv/   \
--out-dataset ./data/mixed_cp_burst.csv   --interval 15   \
--burstiness-col app_burstiness

python3 new_prediction_two_regimes.py   --mode train-two-models   --dataset-csv ./data/mixed_cp_burst.csv   \
--save-periodic-model ./models/predictor_periodic.joblib   --save-burst-model ./models/predictor_burst.joblib   \
--model auto   --budget medium   --cv-splits 5   --burstiness-col app_burstiness   --burst-threshold 0.5   \
--periodic-feature-mode config-based   \
--burst-feature-mode config-blind   | tee prediction_train.log