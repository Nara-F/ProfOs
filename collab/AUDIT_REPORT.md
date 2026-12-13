# 独立审计：按租户配对四种条件的请求体

对象：2026-12-13，exp/cpu-score-replay，交接 `8a7395bc62abc14dd5bef68a9854511c3b6bfb2d`。

**GO：通过本轮采集格式与请求体配对检查，转向真实负载复跑。** 对每个已记录的 device/mixed 组，比较前核对同一租户的请求，避免把输入差异算成测量开销。实现小而直接。该结论不保证实验组齐全，也不证明服务端实际执行了记录的内容。

## 复核

- 根目录执行 `python3 -B experiments/llama/test_compare.py -v`，4/4 通过，含 8 个单点变异。run.py 的四种条件均写 jobs，票号随 schedule 变化，发送时才附加到请求体。B-long 会改变 owner 顺序，按 owner 而不是列表下标或跨调度票号配对是合理的。
- 独立验证：在 experiments/llama 用 run.workload，枚举 seed 0–8、balanced/A-long/B-long，对 mixed 和 solo 各取 jobs 的两种排列。compare.request_bodies({"jobs": jobs}) 两侧相等 108/108；保持请求体不动，仅互换 solo 两位 owner 后，不相等 108/108。验证了同长度不同提示也能区分。未复跑硬件或历史账本。

## 下一轮：先固定分母，再报告覆盖率

在 experiments/llama 中用 Python 标准库复现：
```python
from test_compare import ComparisonTest
t = ComparisonTest()
for change in (None, lambda rows: rows.pop(0)):
    print(t.run_fixture(mutate=change)["mixed_episodes"])  # 4, 3
```
删去首个 device/mixed，保留三个对照，样例自动重算来源摘要，比较仍成功。compare 只遍历存在的 device/mixed，因此遗漏一组可能改变可判比例。这不违反本轮逐组检查，也不是历史缺组的证据。

建议在真实复跑入口预先列明 seed × profile × 四种条件，报告计划数、完成数和缺失键；不齐时不输出全样本结论。不要靠循环内追加通用日志校验来推断计划。请求体使用 Python 字典相等语义（例如 stream=false 改成数字 0 仍通过），不应称为严格 JSON 类型认证。下一轮重点是实测证据覆盖与成本，不恢复控制器。
