# Phase 2 执行交接

2026-12-04，Phase 2 已提交。上一轮基线为 `5f3ce44`。按更新审计 `77f35d8` 的门槛，本轮转向**共享异构执行性能归因与测量有效性基准**。单边身份错接时，可信证据改善了排队决策，但在身份完整的负载上，同步诊断成本远超 5%。本轮云资源已清理。

## 实验和复现

单机 Linux，AMD Radeon 集显（RADV gfx1150），Python 3.11+，CMake/Ninja/C++、Vulkan SDK。使用真实 llama.cpp b6850、SmolLM2-135M-Instruct Q4_K_M。模型摘要由 runner 检查。以下命令从仓库根目录运行，试验目录须为新目录；原始数据保存在忽略的 `outputs/` 中。[上游服务](https://github.com/ggml-org/llama.cpp/tree/59fc1ec8e83b14354c1a3a8acf8c5c2cbf9af42f/tools/server) · [模型版本](https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/tree/09816acd5d99df7be770d85ea30822623dab342c)

```sh
mkdir -p outputs/phase2
curl -fL --retry 2 https://huggingface.co/bartowski/SmolLM2-135M-Instruct-GGUF/resolve/09816acd5d99df7be770d85ea30822623dab342c/SmolLM2-135M-Instruct-Q4_K_M.gguf -o outputs/phase2/model.gguf
experiments/llama/build.sh
export VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json
python3 experiments/llama/run.py --seed 8301 --repeats 9 --out outputs/phase2/repro
python3 experiments/llama/score.py outputs/phase2/repro/trials.jsonl --output outputs/phase2/repro/scores.json --ledger outputs/phase2/repro/ledger.jsonl
python3 experiments/llama/replay.py outputs/phase2/repro/trials.jsonl --out outputs/phase2/repro-replay
python3 experiments/llama/compare.py outputs/phase2/repro/trials.jsonl outputs/phase2/repro-replay --output outputs/phase2/repro/comparison.json
python3 experiments/llama/control.py outputs/phase2/repro/trials.jsonl --out outputs/phase2/repro-control --summary outputs/phase2/repro/control.json
```

本机 SDK 分布在系统与 Linuxbrew 时，可给 build.sh 加 `-DVulkan_INCLUDE_DIR=/home/linuxbrew/.linuxbrew/include -DVulkan_LIBRARY=/lib/x86_64-linux-gnu/libvulkan.so.1 -DVulkan_GLSLC_EXECUTABLE=/home/linuxbrew/.linuxbrew/bin/glslc`。逐 decode 的系统调用交叉检查由以下命令复现，strace 会改变时序，其结果仅用于提交计数。

```sh
mkdir -p outputs/phase2/check-cs
strace --kill-on-exit -f -yy -s 160 -X verbose -e trace=write,ioctl -o outputs/phase2/check-cs/server.strace python3 experiments/llama/run.py --out outputs/phase2/check-cs/run --modes device --repeats 1 --seed 8144
python3 experiments/llama/device_evidence.py outputs/phase2/check-cs/run/8144-device/device.jsonl --strace outputs/phase2/check-cs/server.strace --trials outputs/phase2/check-cs/run/trials.jsonl --output outputs/phase2/check-cs/result.json
```

## 对账、计量与适用边界

- 两名真实进程经 Unix socket 进入 broker，按预注册进程的 SO_PEERCRED 识别租户。服务端在入队前记录票据与 task ID，HTTP 回执独立返回 task ID。实际进入成功 llama_decode 的切片按 slot 当前 task 和 token 数入账。父进程的提交清单、单独分词结果、实际返回的生成数用于评分。重试、无法解释的多 seq、缺少设备计数的窗口分别处理；缺 compute 字段会使整组 compute 阈值判断不可用。
- CPU 计时记录 API 宿主窗口。设备模式在 decode 两端等待、读取同一 DRM client 的 compute/gfx 增量，并记录实际提交的 command buffer 与 dispatch 计数。两个引擎分别报告。窗口只覆盖该服务进程的被测 decode；加载、部分复制、其他 client 等窗口外工作不计入。slot 身份证明批次参与关系，不能证明每个 shader 为每个成员贡献了多少忙时。
- 三种探针模式关闭、仅成员、成员加设备计量按种子轮换；等量、长短互换均配独跑和混跑。单边断链和交叉置换为同一原始数据上的故障注入。若两条可信边共同给出同一个错误，这套检查仍可能漏检。只有完好身份、全量 compute 计数及物理上下界一致时，才确认阈值。对原混跑不可辨识的部分保留共享桶。
- 设备混跑相对关闭模式的配对耗时变化中位为 +1.83%，p10–p90 为 −9.76% 到 +19.90%；仅成员模式中位为 −3.39%，不足以宣称加速。关探针时混跑/独跑的吞吐比中位为 1.161。token 基线、独跑诊断答案、共享 compute 物理可辨识判决各有独立分母。

## 点估计、隔离与开销

27 组混跑均用实际 token 位置比例拆分各批 compute 时间，以完好身份下同一执行的物理可行范围评分。身份完整时，两种点估计均有 18 组可证相符、9 组不可识别。单边入队 ID 错接时，优先信任入队的基线有 18 个可证错误，证据契约 27 次弃权；仅信任认证 HTTP 回执的基线仍有 18 组可证相符、9 组不可识别。这项差异取决于使用哪一条身份记录。混跑与配对独跑的实测总 compute 比值中位数为 0.845，表明隔离改变了工作成本。[点估计与隔离对照](../experiments/results/llama-comparison.json)

按记录顺序分别允许 0、1、3、6、9 次诊断重放，相对关探针混跑的总耗时依次增加 2.56%、7.74%、17.65%、32.06%、47.02%。五种预算都保留原混跑的 18 个可证结论，各自另得相应数量的独跑答案。全量独跑得到 27 个独跑答案，总耗时增加 31.87%。计时取每组首提交到末响应，排除启动和组间空闲。`9bb87f7`

## 真实排队动作与门槛裁决

4 个种子、3 种负载、2 种身份条件、2 种策略，共 48 次双请求排队、96 个业务响应。两份新请求同时等待一个槽位，控制器用前次反馈决定谁先运行。按 token 比例的点估计优先信任入队身份；证据契约遇身份冲突回退 FIFO，遇物理歧义时每种子最多同步重放一次。每种策略沿用相同生成长度上限并随机轮换运行次序。[闭环结果与原始记录摘要哈希](../experiments/results/llama-control.json)

| 身份条件和策略 | 明显长作业先行¹ | 平均每对排序损失² | 每请求平均完成时间 | 超过 150 ms 实验阈值 | 控制开销 / 服务时间³ |
| --- | ---: | ---: | ---: | ---: | ---: |
| 完整，点估计 | 1/9 | 9.7 ms | 283.5 ms | 16/24 | 0.13% |
| 完整，证据契约 | 0/8 | 3.9 ms | 457.0 ms | 16/24 | 36.04% |
| 错接，点估计 | 8/8 | 180.1 ms | 364.0 ms | 24/24 | 0.14% |
| 错接，证据契约 | 4/8 | 106.2 ms | 323.1 ms | 20/24 | 0.27% |

¹ 分母为同次执行中服务时间相差超过 1.5 倍的请求对。² 用同次实测服务时间固定计算，相对短作业先行多付出的总完成时间。³ 包括策略计算及同步诊断；两策略共同使用的历史采集时间另计。实际请求完成时间含等待和同步诊断。

错接组的排序损失降低 41.0%。完整组执行 4 次双请求诊断，共用 1.988 秒。审计要求有效覆盖和误判优于强基线、决策至少改善 15%–20%、稳态开销不超过 5%；本轮未同时满足。真实故障率、跨设备迁移和生产 SLO 尚无证据。下一轮交付集中在可复跑的归因与测量有效性基准。`8387c28`

## 云端费用

`fb3d343`，Iowa 两个区申请 T4 返回 `ZONE_RESOURCE_POOL_EXHAUSTED`，两次记录均为零残留。使用一台 `e2-standard-8` 做 CPU 对照，外部计时窗口 464.69 秒，按 VM、磁盘、临时 IPv4 公开价保守估算 **US$0.035599**，实际账单行项未核实。清理回执与收尾复查均显示本轮 VM 和盘为 0。若需重跑云端，下式会新建计费资源；本机结果复算无需执行。

```sh
python3 experiments/llama/cloud.py --project "${PROFOS_GCP_PROJECT:?}" --zone us-central1-a --backend cpu
```

云端同一模型、不同种子；已按 SHA-256 校验串口回收内容，并复算 36 组汇总。云实验证明 CPU 服务的成员关系可复现，跨 GPU 厂商的设备计量仍未验证。[云端记录](../experiments/results/llama-cloud.json)
