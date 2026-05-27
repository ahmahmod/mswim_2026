# python single_plot_global.py  --log ../logs/scaled_with_tdma_interval3_burst15_con1000_50_nodes/  \
# --window-s 30 --annot-updates --update-cluster-s 30 --save-subdir scaled --shade-mode std

python single_plot_global.py  \
--log ../logs/scaled_with_tdma_interval3_burst15_con1000_50_nodes/  \
--window-s 30 --update-cluster-s 30 --save-subdir scaled --shade-mode std \
--pdr-target 80


python scaled_plot_pdr_std_two_logs.py \
--log1 ../logs/scaled_with_tdma_interval3_burst15_con1000_50_nodes/ \
--log2 ../logs/scaled_no_manager_interval3_burst15_con1000_50_nodes/  \
--window-s 30 --label1 "Our framework" --label2 "Static" \
--draw-updates --annot-updates  --pdr-target 80
