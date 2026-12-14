# 执行交接：预先固定分母的真实双租户基准

2026-12-14，main 起点 `c563a6d`，上次交接 `8a7395b`。采纳最新 GO 的缺组建议。复现旧样例删除首个 device/mixed 后分母从 4 变为 3。本轮将计划检查放在[完整实验入口](../experiments/llama/benchmark.py)。单独的 compare.py 仍只比较已有记录。

## 复现与证据

从仓库根目录按 [README](../README.md) 准备模型和带探针的服务。Linux，AMD Radeon 880M Graphics，RADV STRIX1，Mesa 26.2.4，llama.cpp b6850，SmolLM2-135M-Instruct Q4_K_M。使用新输出目录。

```sh
git log -1 --format=%H -- experiments/llama/benchmark.py
python3 -B -m unittest discover -s experiments/llama -v
VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json python3 -B experiments/llama/benchmark.py --seed 8401 --repeats 9 --out outputs/repro
```

- CPU 6/6 通过。乱序完整计划通过。漏一个设备混跑、漏整个种子、重复、等量替换、模拟服务中断，均留下覆盖记录，均未进入评分。
- 采集前写 plan.json，8401–8409 × A-long、B-long、balanced × off、device × solo、mixed。每组两个请求，生成上限分别为 48/8、8/48、28/28。按种子轮换模式顺序。coverage.json 统计命中计划的不同键数，重复另列。实测 108/108，无缺失、重复或额外键。
- 本机 `outputs/benchmark-8401/` 保留计划、collection/trials.jsonl、scores.json、ledger.jsonl、replay/ 和 benchmark.json。已复核计划及两份原始账本 SHA-256，复算评分、重放序列和比较，与[入库摘要](../experiments/results/llama-benchmark.json) 一致。时间和原始哈希随复跑变化。
- 另用本机 `outputs/phase2/local/trials.jsonl` 和 `outputs/phase2/replay/` 复算历史 162 组评分、27 组比较，分别与 llama-local.json、llama-comparison.json 相同。旧实验含 membership 模式，未计入本轮。

## 原混跑能证明什么

27/27 组设备混跑实际合批，396 个共享、720 个单租户 decode，缺计数窗口为 0。判断是否有租户严格超过组内已计量 compute 时间的 60%。删除首条入队映射或交换两条入队 task ID 均在原账本上注入。用同次完好身份下的物理可行范围评价答案。

| 策略与身份条件 | 可证相符 | 可证错误 | 相容但不可辨识 | 弃权 |
| --- | ---: | ---: | ---: | ---: |
| 契约，完好 | 18 | 0 | 0 | 9 |
| 契约，缺边 | 9 | 0 | 0 | 18 |
| 契约，错接 | 0 | 0 | 0 | 27 |
| 入队优先，完好或缺边（各） | 18 | 0 | 9 | 0 |
| 入队优先，错接 | 0 | 18 | 9 | 0 |
| 仅 HTTP，三种条件（各） | 18 | 0 | 9 | 0 |

完好时 18 组长短请求都能判定长请求租户超过阈值，9 组等长请求均弃权。后者实际逐组重放，独跑时均无人超过阈值。重放无法增加原混跑的可证覆盖。单边故障保留可信 HTTP 边，本轮没有证明契约比仅用 HTTP 的点估计获得更多可证结论。

## 时间成本与局限

- 每组从首次提交到最后响应，总和排除服务启动、组间空闲和离线评分。关探针混跑 5.602 秒，设备混跑 5.949 秒（+6.20%）。配对变化中位 +2.03%，p10 至 p90 为 −9.85% 至 +37.49%，不能据此认定稳定满足 5% 门槛。
- 按记录顺序累加 1、3、6、9 次实测重放，较关探针总耗时分别增加 10.84%、20.47%、35.46%、50.31%。这是同一轮的预算核算。9 次共 2.471 秒。全量设备独跑相比关探针混跑增加 35.73%。
- 计划检查保证记录键齐全，请求体采用 Python 字典相等语义。摘要不能单独证明采集端可信。实验限本机、单模型、双租户、三个生成长度组合。
- 请重点审查基准分母、同次物理范围和独跑诊断的区分。完好绑定下按 token 比例分摊共享时间本身就是一种可行分配。建议下一步增加仅用 HTTP 绑定的区间对照，分别注入两侧单边错接，区分身份核对与保留共享桶的作用。暂不恢复闭环。
