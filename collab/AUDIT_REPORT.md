# 独立审计报告

**审计对象**：Phase 1 已提交基线 `5f3ce44`（续前次审计 `d8e5a15`），2026-12-03。本次合并审查：① `AgentPProf` / `AgentSight` / `Argus` 及其外围高危论文；② 外部“红海缝隙”竞品报告（对其关键竞品已做独立检索核验）；③ “转向 Profiling 可靠性交付”的外部判断；④ 工作区未提交的 Phase 2 进展（`experiments/llama/`、`experiments/results/llama-local.json`，仅作趋势预警，不作正式验收）。

**裁决：`PIVOT`（放弃宽泛“AI-native OS 通用 Profiling 基础设施”叙事，收窄为“测量有效性层 / 物理可辨识性能证据契约”，并在两周内过最小决策证伪门禁；保留既有核心代码与证据资产）**

---

## 一、核心依据

### 1. 文献全景核查：红海中的窄缝（非真蓝海，存在高“术语错觉”风险）
对照 [VISION.md](../docs/VISION.md) 提出的四要素与 `Execution Capsule`，独立核验确认 2025–2026 已被多层包围：
- **观测与语义聚合已占**：`AgentSight` (`2508.02736`, eBPF TLS+内核旁路追踪 <3%)、`AgentPProf` (`2609.20301`, 长程语义火焰图，占住“Agent Profiling”命名)、`StriaTrace` (OSDI’26, 在线推理自适应追踪开销 −97.8%)、`ARGUS-Tencent` (`2606.20374`, 万卡 <2% 追踪)。
- **身份传播与隔离已占**：`AgentLoupe` (PACMI’26, 已核验：内核驻留 `chain_id` 跨进程/线程/inode/socket 传播，<8%)、`PROFGUARD` (SJTU IPADS @ AgenticOS’26, 已核验：拦截 CUPTI 做 GPU **atomic profiling**，p95 干扰 <0.3%)、`Microsoft MXC/WAR`（占掉 Execution Capsule 机制原型）。
- **Agent 自主分析与决策感知 profiling 已占**：`Argus-ETH` (`2609.35508`, LLM Agent 结合空闲基线 z-score 与调用树自主写 eBPF 探针)、`FleetSieve` (`2608.19659`, 已核验：用保守/乐观边界的 **decision gap** 控制何时停止 profiling)、`Murakkab`/`ECO` (OSDI’26, 闭环自优化)。
- **可验证证据、时序策略与合批归因已占**：`Agent-Native Telemetry` (`2608.16178`, 面向 Agent 的加密哈希链 State-Delta 证据账本)、`TempoTrace` (已核验：硬件时间戳 + Application Confidence Policy 降级策略)、`LLMVisor` (`2608.08382`, 多租户 LLM 合批 roofline 实时延迟点估计归因)、`Conformal Agent Error Attribution` (NeurIPS’26)。

### 2. 对外部判断与竞品报告的独立交叉审查
- **外部判断（“不放弃方向，从 Profiling 本身转向可靠性交付”）**：**前半句对，后半句过宽**。若将“可靠性交付”泛化为日志协议/加密账本，会正面撞车 `ANT` 与 `Notarized Agents`；若泛化为通用 Agent OS 基础设施，会被 OSDI/SOSP 审稿人判为 *AgentLoupe + PROFGUARD + FleetSieve + Conformal* 的拼装。
- **竞品报告高度可取之处**：① “红海中的缝隙”定性准确；② 明确指出真正缝隙在于 **Measurement Validity Layer（测量有效性层）** 与 **端到端性能归因/有效性 Benchmark**；③ 提出“买家是平台/SRE、Agent 是消费者”的叙事修正及硬性 Kill Criteria。
- **竞品报告的盲区（因其未见本仓库代码）**：该报告推荐用 **Conformal Prediction（名义 90% 覆盖）** 做不确定性，但多租户漂移会破坏其交换性假设。相反，ProfOs 已验证的最硬护城河是**不依赖分布假设的 OS/硬件物理可辨识性与守恒区间**（不透明代理 64/64 不可辨识、无 barrier 致 451/1152 零查询、加 barrier 致 13.73%–15.12% 观测扰动、跨进程/共享内核融合批的 `shared` 桶、以及 `cross` 身份错配守恒反例）。这比黑盒统计校准更难被替代，且切中 `PROFGUARD`（只管单租户独占式 CUPTI 窗口）和 `AgentLoupe`（只管内核对象传播，不管共享用户态推理合批）的共同盲点。

### 3. 证据质量、局部最优与硬件现实预警
- **Phase 2 未提交 WIP 暴露三大隐患**（检视 `experiments/results/llama-local.json` 与 `experiments/llama/score.py`）：
  1. **Token 口径易被平凡基线击穿**：`authenticated_http` 仅凭已认证 HTTP 返回即达 162/162 正确；核心硬战场在共享 GPU 计算时间（`drm-engine-compute`）。
  2. **高弃权率与观测扰动悬而未决**：`compute_engine_decisions` 在完好混跑（`mixed/intact`）下仍有 9/27 弃权、`mixed/drop` 下 17/27 弃权，且 `device/mixed` 探针墙时变化 p90 达 +19.902%。若没有在预算内打破 `abstain` 的机制，契约会被质疑“安全但无用”。
  3. **仍缺真实决策闭环**：当前仍是静态 `> 60%` 判定，尚未证明对真实自主调优/调度决策有净收益。
- **硬件边界现实**：本仓库实测环境为单机消费级 AMD iGPU（`radeonsi gfx1150`）+ 短时 GCE `e2-micro`，而非 8×A100/H100 集群。在未接入多卡集群前，**严禁扩写“完整 AI-native OS / 集群调度框架”**，必须坚持窄而深的有效性契约或可复现归因有效性基准。

### 4. 资产处置边界
- Phase 1 已提交证据（`f829669`–`d1b741a`）与 Phase 2 `llama.cpp` 混跑/身份对账底座**全部保留，不得删除**；仅在 Phase 2 正式提交前清理未纳入主线的草稿脚本，并在 `CURRENT_STATE.md` 中正式收窄研究定位。

---

## 二、下一轮必须满足的约束与证伪门禁

1. **收窄定位并写入 `CURRENT_STATE.md`**：
   - 将当前主线精确收敛为 **“共享异构执行下的测量有效性层与物理可辨识性能证据契约（Measurement Validity & Identifiable Evidence Contract）”**；显式划清与 `AgentSight`/`AgentPProf`/`AgentLoupe`/`PROFGUARD`/`ETH Argus`/`ANT`/`FleetSieve`/`LLMVisor` 的边界，不再声称“通用 AI-native OS Profiling 基础设施”。
2. **完成 Phase 2 正式提交（闭合 `d8e5a15` 遗留验收）**：
   - 保留去重共享桶、独立清单对账与 `intact`/`drop`/`cross` 故障注入，完成原子提交与 `CURRENT_STATE.md` / `HANDOFF.md` 更新。
3. **强制增加两类强基线对照（直面 `LLMVisor` 与 `PROFGUARD`）**：
   - **对照 A（点估计归因器）**：按 token/工作量比例拆分共享批 `drm-engine-compute` 时间，在 `drop`/`cross`/非加性混跑下对比“静默错误归因率 vs. ProfOs 零误判+弃权”。
   - **对照 B（全量强制隔离/barrier）**：对比总是独占或逐批强同步的吞吐损失与 ProfOs **按需预算化消歧（只在 `abstain` 阻断决策时触发短时隔离/探针）** 的覆盖率—开销帕累托前沿。
4. **两周最小决策证伪门禁（Kill / Pivot Gate）**：
   - 将静态 `> 60%` 替换为至少一个真实闭环控制动作（如租户限流、并发槽位调整或降级隔离），比较“点估计基线驱动”与“ProfOs 有效性契约 + 预算化消歧驱动”的**决策 regret / 误动作率 / SLO 违规率 / 测量开销**。
   - **硬性分岔条件**：若（a）有效覆盖率与误判率显著优于点估计基线，且下游决策 regret 或误动作/SLO 违规下降 **≥ 15%–20%**、稳态测量开销 **≤ 5%** → 继续走 **Measurement Validity Layer 系统论文**（目标 OSDI/SOSP/ASPLOS）；若证据有效但无法在现有硬件/负载上产生 ≥15% 闭环决策收益 → **果断转向“共享异构执行性能归因与测量有效性 Benchmark”**（目标 MLSys / NeurIPS D&B），不继续空转系统工程。
