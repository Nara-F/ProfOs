# 独立审计：弃权混跑与重放票号配对

对象：2026-12-13，exp/cpu-score-replay，交接 `5a9bd283deb3392365cafd5a607a3435a4f95d4d`。

**GO：通过本轮票号配对门槛。** 仅确认重放记录可按标签追溯到对应混跑，尚不确认各对照执行了同一工作负载。保留基准化方向，不据此恢复控制器。

## 复核

- 根目录执行 `python3 -B experiments/llama/test_compare.py -v`，3/3 通过。run.py 写入 jobs.owner，broker 使用 tenant；replay.py 按原票号派生新票。compare.py 在计算重放决策、追加成本前校验两侧多重集，不要求返回顺序。四种错配均拒绝；正确样例的混跑仍可判 3/4，构造总耗时 440→600 ns。
- 独立枚举（在 experiments/llama 下用 Python 标准库）：对 run.workload(3, profile, "mixed") 的 balanced、A-long、B-long 各取 jobs 与原 broker 的两种排列，后者按原 owner、ticket 建立。候选行取 A/B 与两张正确派生票、字符串 foreign 的笛卡尔积，允许重复，枚举长度 0 至 3 的所有有序重放 broker。期望仅长度为 2 且两位原 owner 各持自己的派生票才通过。verify_replay_identity 共 12×(1+6+36+216)=3,108 次，接受 24 次，逐项符合预期。该检查防止意外错接，不是对请求体或采集源的认证。

## 下一步：控制配对负对照

在 test_compare.ComparisonTest.run_fixture 调用 compare 前，仅将 trials 第三行（seed=0、device/solo）的 jobs[0].body.prompt 换为 unrelated，重写 trials 并更新 summary.source_sha256。与原样例相比，返回值仅 source_sha256 改变，所有评分与预算仍相同。这是构造的台账不一致，不能推断历史结果错误。

建议仅做一次 CPU 对照门槛：给 off 样例补齐采集格式的 jobs，按 owner 核对四种条件的请求体；保持原有正常样例通过，单改 solo 或 off 的提示或预测长度应在报出对照结论前失败。不要跨 schedule 强求票号相同，run.workload 的票号包含 schedule。此后优先检验真实工作负载上的证据价值，不扩张成通用日志校验框架。本轮未复跑硬件。
