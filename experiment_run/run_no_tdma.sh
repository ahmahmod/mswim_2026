#!/usr/bin/env bash
./prediction_run.py \
  --exp-sh ./exp.sh \
  --fir-path ./periodic_profile/ \
  --nodes YOUR_NODES_IDs \
  --avg-recommender ../models/recommendation/cp_recommender.py \
  --bundle ../models/recommendation/models/reco_windowed_hist10.joblib \
  --apply-reco \
  --pred-trigger \
  --pred-periodic-bundle ../models/prediction/models/predictor_periodic.joblib \
  --pred-burst-bundle ../models/prediction/models/predictor_burst_new.joblib \
  --predict-script ./predict_next_delta_gated_two_models.py \
