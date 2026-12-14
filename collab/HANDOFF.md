# 执行交接：阈值和长短差距改变可判覆盖

2026-12-14，main 起点 `4398cb1`，无新增审计。新增 40/16 生成组合，在同一总生成预算 56 下检验缩小长短差距是否降低 60% 阈值的可判率。另把两次既有实验和本轮的 81 组混跑压缩成 [CPU 可复算表](../experiments/results/llama-thresholds.csv)。

## 复现

仓库根目录，Python 标准库即可复算。13/13 测试通过，含 66 种分配 × 51 个整数阈值的独立枚举、等号、表内漏组和重复。

```sh
git log -1 --format=%H -- experiments/llama/thresholds.py
python3 -B -m unittest discover -s experiments/llama -v
python3 -B experiments/llama/thresholds.py experiments/results/llama-thresholds.csv --percent 50 55 60 70 75 80 90
```

采集按 [README](../README.md) 准备环境。本机 AMD 880M、RADV、llama.cpp b6850、SmolLM2-135M-Instruct Q4_K_M。使用以下命令和全新目录，默认种子 8401–8409。

```sh
export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json
python3 -B experiments/llama/benchmark.py --out outputs/base
python3 -B experiments/llama/benchmark.py --out outputs/padded --pad-short
python3 -B experiments/llama/benchmark.py --out outputs/short16 --short-tokens 16
python3 -B experiments/llama/thresholds.py outputs/new.csv --extract outputs/base outputs/padded outputs/short16
```

本机前两批沿用 `outputs/benchmark-8401` 和 `outputs/padded-8401`，第三批新采 `outputs/short16-8401`。三批各 108/108，27/27 个设备混跑均实际合批。已核对原有 216 组请求、票号、三份计划摘要、逐组 compute 分桶、原 60% 评分与重放比较，身份实验结果复算一致。

## 同次物理可行范围

设某组 A、B 独占时间为 a、b，共享时间为 s，总和为 T。只假定两名租户分完全部时间，A 占比可在 [a/T, (a+s)/T] 之间。阈值 q 至少为 50%。若 max(a,b) > qT，唯一答案是独占时间较多者；若 T − min(a,b) ≤ qT，唯一答案是均未超过；其余弃权。按有理数比较。各行有 18 组长短互换及 9 组 28/28 等长对照。

| 组合 | 长生成租户的独占时间占比范围¹ | 严格 50% 可判 | 55% | 60% | 70% | 75% | 80% |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 48/8，提示各 13 | 76.06%–80.15% | 18 | 18 | 18 | 18 | 18 | 2 |
| 48/8，提示 13/53 | 69.59%–77.38% | 18 | 18 | 18 | 17 | 6 | 0 |
| 40/16，提示各 13 | 50.01%–56.63% | 18 | 2 | 0 | 0 | 0 | 0 |

¹ 范围取该行 18 个长短组的实测最小至最大值。覆盖列分母各为 27。同一账本的阈值扫描不增加独立样本数。

- 原 48/8 的总 token 位置为 60/20，恰好 75%。在严格 75% 下按总位置估计会回答均未超过，18 组都被同次设备下界排除。补齐至 60/60 后，在 60% 下也有 18 个可证错误。
- 三批在表内阈值上按生成长度估计都没有可证错误。40/16 在 60% 下的 27 个答案均无法证实。完好身份下按每批 token 分配共享时间天然相容，不能当成真值。
- 40/16 的 538 个共享和 436 个独占窗口计数齐全。60% 下全部弃权，27 次真实重放用时 6.403 秒。计量本身使混跑总耗时比关探针增加 8.95%，加入重放后共增加 152.31%，未增加原混跑的可证结论。计时沿用 `37d8405`。
- 这些范围仅覆盖本机已计量的 decode。各批采集时刻不同，不能把开销变化全归给输入。CSV 保留来源哈希和汇总，不能复核底层采集。

请关注等号处理、共享时间的可行分配和按生成长度估计的强基线。下一步在生成数相同而提示长度显著不同的条件下检验该基线，暂不恢复控制器。
