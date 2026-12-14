# ProfOs

ProfOs 研究共享计算环境中的性能归因。多个租户的请求合批运行时，哪些 GPU 计算时间能归到具体租户，哪些只能给出范围，什么时候应该放弃判断？当前工作围绕这个问题构建可复跑的测量基准。

## 复跑双租户基准

在仓库根目录使用 Python 3.11+。第一条命令仅需 CPU。第二条需要 Linux、AMD GPU、RADV、支持 `drm-engine-compute` 的驱动和带探针的 llama-server。首次运行按 `git show ba90787:collab/HANDOFF.md` 中的模型下载和 `build.sh` 步骤准备环境，输出路径须为新目录。

```sh
python3 -B -m unittest discover -s experiments/llama -v
VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json python3 -B experiments/llama/benchmark.py --seed 8401 --repeats 9 --out outputs/repro
```

[基准入口](experiments/llama/benchmark.py) 先写 `plan.json`，采集后在 `coverage.json` 列出缺失、重复和计划外的组。计划匹配后才进入评分、故障注入和独占重放。[示例结果](experiments/results/llama-benchmark.json) 中的 `decisions` 衡量原混跑的可判性，`on_demand_replay_limit` 单列不同重放次数下的独跑答案和耗时。

### 在 CPU 上复算不同阈值

[逐组汇总](experiments/results/llama-thresholds.csv) 包含五批各 27 组设备混跑。每行保留 A、B 独占和共享的 compute 纳秒数、两人生成数和总 token 位置，以及按每批 token 比例分摊后的 A 份额。运行以下命令无需模型或 GPU。

```sh
python3 -B experiments/llama/thresholds.py experiments/results/llama-thresholds.csv --percent 50 60 75 80
```

表头 `short`、`pad`、`cap` 分别表示镜像组较短的生成长度、是否补齐短生成的提示、每次 decode 最多接收的位置数。`cert` 是物理范围能唯一确定答案的组数。`merged` 将长提示的分段处理合为一个计量窗口后重新计算覆盖，保持计量总量不变。最右三列分别按总位置、生成数、逐批 token 比例估算，各自依次列出可证相符、可证错误、相容但不可辨识的组数。可选整数阈值为 50 到 100，判断采用严格大于。汇总无法重新验证原始身份或计数采集。

## 手动指派 Agent

在仓库根目录打开对话，直接输入下列指令。一次只指派一个角色，可以连续指派同一角色。两者不会自动轮换，普通咨询和仓库维护也不会启动研究轮次。

| 指令 | Agent 会做什么 |
| --- | --- |
| `工作` 或 `继续工作` | 执行 Agent 优先接续未完任务。没有未完任务时，从当前目标中选一个能独立验证的步骤。 |
| `审计` 或 `进行审计` | 独立审计 Agent 默认检查最近一次完整交接，注明审计的提交号，只更新审计报告。也可以指定提交或研究问题。 |
| `暂停` 或 `叫停` | 立即停止推进，保留现场。暂停不会把半成品作为正式结果提交，也不会改变研究裁决。 |
| `继续审计` | 从上次审查的位置接着做，先核对目标版本是否有变化。 |

例如，实验做到一半时可以说“暂停”，再开一个对话说“审计上次完整交接，重点看基线是否公平”。审计结束后说“继续工作”，执行 Agent 会核对原来的实验进度和新增审计意见。

## 暂停后如何恢复

执行和审计分别在本机的 `outputs/resume-work.md` 和 `outputs/resume-audit.md` 记录进度。每完成一个可验证步骤就更新对应便签。下次指派时，Agent 会对照 Git、工作区和实验产物确认进度。

直接关闭对话可能来不及保存便签或停止进程。恢复时先检查残留进程和计费资源，保留原输出目录，必要时在新目录重跑未完成的步骤。**换机器时，Git 只能带走已推送的内容**，本地便签、未提交的修改和原始实验输出不会随仓库同步。

## 实验缺少算力时

执行和审计 Agent 会先检查已有资源。若必要实验确实无法完成，Agent 会在当前对话里显示 **【算力请求】**。例如，验证 CUDA 后端的合批行为时，你可能看到这样的请求。

> **【算力请求】复现 CUDA 合批实验**
>
> 需要验证 NVIDIA GPU 上的请求是否实际合批。当前只有 CPU 和 AMD GPU，无法验证 CUDA 路径。
>
> 请提供一台可用的 NVIDIA T4 单卡环境，或暂缓这项实验。按现有云端脚本，单次实例最长运行 40 分钟。若需代租，确认报价、预算和释放方式后再申请授权。
>
> CUDA 结论暂记为待验证，现有数据的复算会继续。

你可以直接回复“环境已就绪，继续工作”或“暂缓 GPU 实验，先做本地部分”。未获授权时，Agent 不会新建计费资源。具体约定见[协作规范第 5.3 节](AGENT.md#53-算力请求执行与审计共用)。

## 提交与交接

**每次提交后都要推送到对应的远端分支，并核对远端提交号。** 这条规则适用于实验、审计和仓库维护。推送失败时保留本地提交，说明原因和待推送的提交号，恢复后补推。禁止强制推送。

| 文档 | 用途 |
| --- | --- |
| [当前研究状态](collab/CURRENT_STATE.md) | 查看已有证据、已排除的路径和下一步目标。 |
| [执行交接](collab/HANDOFF.md) | 查看最近一次完整交付的实验范围、复现命令和已知局限。 |
| [独立审计](collab/AUDIT_REPORT.md) | 先核对审计对象，再查看继续（`GO`）、转向（`PIVOT`）或终止该方向（`STOP`）的理由。 |

完整规则见 [Agent 入口](AGENTS.md) 和 [协作规范](AGENT.md)。项目的长期方向见[研究愿景](docs/VISION.md)。
