#!/usr/bin/env bash
./online_tdma_run.py \
  --exp-sh ./exp.sh \
  --fir-path ./bursty_profile/ \
  --nodes YOUR_NODES_IDs \
  --avg-recommender ../models/recommendation/cp_recommender.py \
  --bundle ../models/recommendation/models/reco_windowed_hist10.joblib \
  --tdma-recommender ../models/recommendation/tdma_recommender.py \
  --tdma-bundle ../models/recommendation/models/tdma_reco_hist10_futureH.joblib \
  --apply-reco \
  --pred-trigger \
  --pred-periodic-bundle ../models/prediction/models/predictor_periodic.joblib \
  --pred-burst-bundle ../models/prediction/models/predictor_burst_new.joblib \
  --predict-script ./predict_next_delta_gated_two_models.py \
