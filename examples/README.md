# 合成演练

从包根运行 `python3 -B examples/run_minimal_demo.py`，再加 `--stdlib-only` 比较指纹。
脚本在临时目录复制九份合成输入，依次生成计划、归并、核验、报告与签发结果，退出自动清理。
minimal_case_replay.json 仅展示模型需写入的三部分材料，正式案例必须根据现场材料重写。
sample_outputs 只列合成期望值。无官方案例、白板或正式作答。
对照时比较七个确定性文件，命令轨迹另核时间、顺序及输入输出摘要。
