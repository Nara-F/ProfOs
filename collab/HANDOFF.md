# 执行交接：哪些证据能识别返回任务错接

2026-12-14，main 起点 `37d8405`。上轮已采纳 `c563a6d` 的计划检查意见。本轮固定同一组解码窗口和物理边界，比较身份来源，补做等 token 总数的真实推理实验。

## 复现

Linux 本机 AMD Radeon 880M，RADV，llama.cpp b6850，SmolLM2-135M-Instruct Q4_K_M。按 [README](../README.md) 准备环境，两个输出目录须为新目录。

```sh
git log -1 --format=%H -- experiments/llama/identity.py
python3 -B -m unittest discover -s experiments/llama -v
export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json
python3 -B experiments/llama/benchmark.py --seed 8401 --repeats 9 --out outputs/base
python3 -B experiments/llama/benchmark.py --seed 8401 --repeats 9 --pad-short --out outputs/padded
python3 -B experiments/llama/identity.py outputs/base outputs/padded --output outputs/identity-repro.json
```

- CPU 10/10 通过，包括相同总量、完全重叠的时间窗、部分重叠、计数矛盾、逆序及共同错接。
- 基线沿用本机 `outputs/benchmark-8401`，新采集 `outputs/padded-8401`。各 108/108 组、27/27 个设备混跑均实际合批。已从原始窗口复核计划、摘要、token 位置、独占时间与请求时间边界。[结果含两份来源哈希](../experiments/results/llama-identity.json)，原始账本仅留本机。
- 每组两个请求。原长短组合为 (提示 13，生成 48) 和 (13，8)。补齐组改后者为 (53，8)，分词接口与逐 task decode 位置交叉验证。按提示数加生成数减一，两边从 60/20 变为 60/60。等长对照均为 40/40。两批都只有 18 个长短组能证明长生成租户占 compute 严格超过 60%，9 个等长组弃权。

## 故障模型与结果

[离线注入](../experiments/llama/identity.py) 交换入队 task ID、HTTP 回执的 (task ID, slot) 或两者。broker 与 launcher 收据来自同一 HTTP 响应，两份副本按票号同步修改。保留租户、票号、HTTP 计数和时间戳。完好身份下同次执行的物理可行集合只用于评分。各方法都保留共享桶并检查逐 task 位置总数。

补齐组每格分母为 27。双边要求入队和 HTTP 一致。HTTP 时间法还要求每次解码完全落在其所有成员的 HTTP 事务内。否决表示证据矛盾，弃权表示范围不能确定唯一答案。

| 离线故障 | 双边 | 仅 HTTP | HTTP 加时间 |
| --- | --- | --- | --- |
| 无 | 18 可证相符，9 弃权 | 18 可证相符，9 弃权 | 18 可证相符，9 弃权 |
| 入队交换 | 27 弃权 | 18 可证相符，9 弃权 | 18 可证相符，9 弃权 |
| HTTP 交换 | 27 弃权 | 18 可证错误，9 弃权 | 18 时间否决，9 弃权 |
| 两边交换 | 18 可证错误，9 弃权 | 18 可证错误，9 弃权 | 18 时间否决，9 弃权 |

原组合在 HTTP 交换时三种方法均有 18 个计数否决和 9 个弃权。补齐后总数失去鉴别力。18 个可判组交换 HTTP 后，每组所有成员的最大时间越界量从 140.47 到 194.33 ms，中位 175.37 ms。完好绑定无越界。

## 结论与下一步

- 交叉核对能挡住单边错接，也会放弃仅入队错接时的可证结论。共同错接仍能骗过它。在本机同步 HTTP 路径，计数加时间检查已能拦住这批可证错误。
- 时间法需要同一时钟域和可信的事务边界。当前未模拟完整响应互换、计时同时受损、跨机或真实故障率。还可利用提示与生成分项，本轮仅控制总数。补齐提示改变了输入内容，不能从跨运行比较推断填充的因果性能代价。
- 请关注故障强度、时间对照是否公平及未覆盖条件。下一步检验固定 60% 和长短组合是否掩盖了可辨识范围的变化，按同次物理上下界评价其他阈值，暂不恢复控制器。
