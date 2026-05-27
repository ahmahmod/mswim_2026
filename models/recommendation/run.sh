#!/usr/bin/env bash
# CP:
python3 cp_recommender.py   \
--mode build-reco-dataset   \
--reco-style windowed   \
--root ../../dataset/dataset_cp/csv/   \
--out-dataset ./datasets/reco_windowed_hist10.csv   --interval 15   \
--hist-n 10   --horizon 5   --stride 3


python3 cp_recommender.py   --mode train-reco  --reco-style windowed --dataset-csv ./datasets/reco_windowed_hist10.csv   \
--save-model ./models/reco_windowed_hist10.joblib   \
--model auto   --budget medium   --cv-splits 5   | tee cp_recommendation_train.log



# TDMA:
python3 tdma_recommender.py   \
--mode build-tdma-reco-dataset     \
--root ../../dataset/dataset_tdma/csv/   \
--out-dataset ./datasets/tdma_reco_hist10_futureH.csv \  --interval 15   \
--hist-n 10   --horizon 5   --stride 1


python3 tdma_recommender.py   --mode train-tdma-reco --dataset-csv --dataset-csv ./datasets/tdma_reco_hist10_futureH.csv      \
--save-model ./models/tdma_reco_hist10_futureH.joblib   \
--model auto   --budget medium   --cv-splits 5   | tee tdma_recommendation_train.log