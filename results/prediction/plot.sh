./plot_subset_prediction.py --subset-nodes m3-176,m3-166,m3-156   --x-as-window   --last-n 2    --save-pdf   --outdir predictions/plots_subset --subplot-cols 1 --pred-dir predictions/prediction_3h_436098/

./plot_sweep_calib.py --sweep-outdir predictions_sweep/ --exp-folder ./predictions_sweep/prediction_3h_436098/ --calib-step 1 --calib-min 1 --calib-max 20