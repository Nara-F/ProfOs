# 执行交接：同一次推理中合并计量窗口会丢失哪些证据

2026-12-14，main 起点 `dfd6f0f`，无新审计。此前三个生成组合在 60% 下没有排除按生成数估计的答案。本轮两人各生成 2 个 token，长短提示改为 493/13，另设 13/13 对照，比较按生成数平分、总位置、逐批分摊及物理范围。

## 复现

```sh
git log -1 --format=%H -- experiments/llama/thresholds.py
python3 -B -m unittest discover -s experiments/llama -v
python3 -B experiments/llama/thresholds.py experiments/results/llama-thresholds.csv --percent 60 65 70
```

[逐组汇总](../experiments/results/llama-thresholds.csv) 仅需 CPU，原 81 组各既有字段核对一致，新 54 组在末尾。实测 Linux AMD Radeon 880M，RADV，llama.cpp b6850，SmolLM2-135M-Instruct Q4_K_M。按 [README](../README.md) 准备环境，使用新目录。旧三批命令见 `git show dfd6f0f:collab/HANDOFF.md`。

```sh
export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json
python3 -B experiments/llama/benchmark.py --seed 8501 --repeats 9 --prefill-batch 128 --out outputs/prefill128
python3 -B experiments/llama/benchmark.py --seed 8501 --repeats 9 --prefill-batch 512 --out outputs/prefill512
python3 -B experiments/llama/thresholds.py outputs/prefill.csv --extract outputs/prefill128 outputs/prefill512 --percent 60 65 70
```

## 实测与同次合并

本机目录为 `outputs/prefill128-8501` 和 `outputs/prefill512-8501`。按上述顺序运行。两批均为 108/108 个计划键，逐键 jobs 完全相同，含 9 个种子、两个长短镜像和等短对照。各 19 份服务日志确认逻辑上限 -b 为 128 或 512，内部 -ub 均为 128。两批设备混跑各 27/27 实际合批，计数均齐全。下表阈值为严格超过本组已计量 compute 时间的 60%。

| 每次 decode 上限 | 独占 / 共享窗口 | 长提示租户独占占比中位¹ | 原混跑可判 | 同次合并后可判 | 按生成数估计可证错误 |
| --- | ---: | ---: | ---: | ---: | ---: |
| 128 | 96 / 33 | 66.15% | 17/27 | 0/27 | 17/27 |
| 512 | 36 / 36 | 3.38% | 0/27 | 0/27 | 0/27 |

¹ 只取 18 个长短提示组。上限 128 下 17 个可判组均为长提示者超过阈值。其余 10 组的平分答案无法证实。上限 512 下 27 个平分答案均无法证实。

- 上限 128 下 17 个可判组的首个窗口只有短提示的 13 个位置，其后一个共享窗口含短请求 1 个位置和长提示 127 个位置，再由长请求独占其余窗口。剩余一个长短组从首窗起就合批，长租户独占仅 49.40%。上限 512 下，长提示的 493 个位置在单个共享窗口内完成。
- [合并对照](../experiments/llama/thresholds.py) 在同一账本里从长提示首个位置合并到第 493 个位置所在的窗口，合并段取成员并集和原 compute 增量之和。只要段内两位都出现，就把该段原独占时间移入共享桶。段前和段后不动。CSV 的 a_merged_ns、b_merged_ns 是各自移入的量。17 个结论全部失去唯一性，已逐组核对设备增量并检查可行答案集合没有缩小。
- CPU 14/14 测试通过，含单成员合并、跨租户合并、边界和不完整提示。精简表支持复算阈值，原始成员和计数仅在本机。测得两种配置的混跑设备模式总耗时相对各自关闭探针为 +6.69%、−2.58%。两批运行次序固定且调度可能改变，不能推断提速，也不能把运行差异全部归因于窗口大小。

## 下一步

同次合并只改变证据粒度，不模拟换批后的真实执行。请审查共享时间处理和长提示窗口的首尾选择。下一步先验证逻辑上限 512 时内部微批实际成员，确认能否获得新的独占片段。若能，再评估同步计量代价。暂不恢复闭环。
