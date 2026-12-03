# 执行交接 · Phase 1

2026-12-03。本轮从初始化基线 `6eb2ebc` 开始。上轮独立审计为 `PENDING`，无待回应裁决。执行目标是交付可以被复查、也可以明确弃权的两租户性能证据。

## 交付和复现

从仓库根目录运行。CPU、入口及分析脚本使用 Python 标准库。GPU 实验需要 Linux、物理 AMD radeonsi、可读 DRM fdinfo、C 编译器、EGL/OpenGL 4.3 开发头文件及链接库。系统调用实验另需能跟踪自身子进程且识别 AMDGPU ioctl 的 strace。实测环境为 Linux 7.0.0-43、Ryzen AI 9 H 365、Mesa radeonsi gfx1150。以驱动返回的 renderer 字符串为准。

```sh
mkdir -p outputs
python3 experiments/capabilities.py > outputs/capabilities.json
python3 experiments/cpu.py --seed 4701 --repeats 21 --tasks 8 --unit 4000 --output outputs/cpu.jsonl
python3 experiments/evaluate.py outputs/cpu.jsonl --evidence outputs/cpu-evidence.jsonl > outputs/cpu-summary.json
python3 experiments/gpu.py --reps 24 --seed 617 --raw outputs/gpu.jsonl --summary outputs/gpu-summary.json
python3 experiments/gpu_clients.py --reps 24 --seed 617 --raw outputs/gpu-clients.jsonl --summary outputs/gpu-clients-summary.json
python3 experiments/gpu_submissions.py --reps 3 --summary outputs/gpu-submissions.json
python3 experiments/ingress.py --output outputs/ingress.jsonl --summary outputs/ingress-summary.json
python3 experiments/ingress.py --gpu --output outputs/ingress-gpu.jsonl --summary outputs/ingress-gpu-summary.json
```

提交 `f829669` 涵盖 CPU 与主机探针，`535ade9` 涵盖 GPU 三组实验，`f7dc63d` 将真实进程的 Unix peer 身份连到设备请求。版本化数据位于 [experiments/results](../experiments/results)，逐请求原始数据位于忽略目录 `outputs/`。同种子重放任务、标签掩码与试验条件，实际计时随调度、频率及背景负载变化。

## 读数与适用条件

- **CPU 参考。** 父进程持有提交清单。worker 内的 `RUSAGE_THREAD` 为任务参考计时，传播标签路径使用 `CLOCK_THREAD_CPUTIME_ID`，全窗口独立读取进程 CPU 时钟。这两种任务时钟共享部分内核计量基础。两个 worker、21 个种子、3 个工作量分布、2 种路由、2 种丢失条件共 252 批。
- **CPU 契约。** 每方下界为已归属的 CPU，上界允许把匿名任务窗口及任务外开销全给该方。独占 worker 只把匿名任务窗口归给预先绑定的租户。区间反映归属不确定性；没有对计时误差给出统计置信度。当下界超过 60% 时选择该方，两方上界都不超过 60% 时判为均未超限，其余弃权。252 批参考值均落在区间内，193 次确定判断与参考一致，另有 59 次弃权。
- **CPU 计量干扰。** 每批以随机次序重放带参考、仅标签计时、裸工作三个版本并校验相同输出。仅标签相对裸工作的墙时变化，各种子内取中位数再跨种子取中位数为 +0.15%。全部配对变化的第 10–90 百分位为 −5.55% 到 +7.28%。采样范围不支持对生产开销承诺千分位精度。
- **GPU 计量干扰。** 24 次重复 × 3 种负载 × 4 种模式。每 dispatch 校验一条 lane 的输出。无中间 barrier 的 72 个计时批次均出现零；带 barrier 后 A 的设备查询时间份额中位数为 88.786%、11.210%、49.999%。带查询和 barrier 的查询总和相对 DRM gfx 增量中位偏差约 −1.7%。查询范围含 barrier，DRM 计量按 client，两者没有逐请求独立真值等价关系。[Linux DRM 计量规范](https://docs.kernel.org/gpu/drm-usage-stats.html)
- **共享和隔离。** 独占 client 的并发/独跑镜像都能翻转重方。两侧 fence 同时待完成证明两批均在飞；该观测不足以确定物理执行是否同时发生。不要将两 client 的引擎时间相加当整卡利用率。
- **身份和端到端判断。** 父进程注册存活子进程，服务端读取 `SO_PEERCRED`。只有注册的合作代理能转递其观察到的上游 PID，测试另含客户端错误标注和未注册连接。合作、直连各 4/4 批识别重方；不透明代理的 64 个请求有 15.277 ms GPU 查询时间，全数进入未知桶。CPU 提交时间与设备查询时间分别记录。入口串行按固定清单提交，两个租户的实际并发由独立 client 实验覆盖。[Linux Unix socket 语义](https://man7.org/linux/man-pages/man7/unix.7.html)
- **本机权限。** self 用户态 task-clock / cycles 调用 `perf_event_open` 返回 `EACCES`，私有 tracefs 实例不可访问。部分全局追踪开关可写；本轮没有改动宿主机全局追踪。独立的应用内采集、DRM client 统计和仅跟踪自己子进程的 ioctl 探针均已实际运行。

## GPU 硬件追踪的独立检查

提交 `d1b741a` 在未映射的 1×1 X11 窗口内用两次 swap 提供 Mesa SQTT 的帧边界，需有 X 显示、X11 头文件和支持该路径的 radeonsi。帧内含 clear，以及一批 16 个同 shader 的 dispatch；没有逐 dispatch 查询或 barrier。原始 RGP 写入忽略目录，库文件经固定 SHA-256 核验后才加载。

```sh
python3 experiments/gpu_sqtt.py --capture outputs/shared.rgp --summary outputs/gpu-sqtt.json
curl -fL https://raw.githubusercontent.com/ROCm/rocprof-trace-decoder/7e58204a955e5787b9b38087f3ad502f07ff78ef/releases/linux_glibc_2_28_x86_64/librocprof-trace-decoder.so -o outputs/rocprof-trace-decoder.so
python3 experiments/gpu_sqtt_decode.py --decoder outputs/rocprof-trace-decoder.so --capture outputs/shared.rgp --summary outputs/gpu-sqtt-decode.json
```

31,593,760 字节 SQTT payload 解码出 4,128 次占用状态变更，组成 2,064 个波前起止区间，覆盖 6 个 WGP、24 个 WGP–SIMD，未配对边界为 0。按起始 PC 分组得到 2,048、8、8 个波前。同一程序可来自任一租户，occupancy 记录中没有请求 ID。这个探针验证硬件证据的可取得性；单个波前分配给哪个原始请求仍需上游对应关系。二次采集复现了相同的波前区间数与 PC 分布。[解码汇总](../experiments/results/gpu-sqtt-decode.json) · [AMD 解码器接口](https://github.com/ROCm/rocprof-trace-decoder/blob/7e58204a955e5787b9b38087f3ad502f07ff78ef/include/trace_decoder_types.h)

## 云端调度参考与费用

已获批准后创建一台 Iowa `us-central1-a` 的 `e2-micro`，10 GiB 标准启动盘，无外网地址和服务账户，最长运行 10 分钟并自动删除。脚本通过启动元数据运行无外部依赖的 Python 探针，从串口回收结果后立即请求删除。以下命令会创建一台新的计费实例，记录中的影像和参数与本次一致。

```sh
python3 experiments/gce_sched.py --project "${PROFOS_GCP_PROJECT:?}" --output outputs/gce.json
```

- Guest 为 Debian 12、Linux 6.1.0-56-cloud-amd64。在独立 tracefs instance 中只启用目标 TID 的 `sched_switch`，将 `mono` 切换时间区间与真实 worker 的任务窗口相交。检查丢事件、边界截断和跨 CPU 配对。提交清单提供参考身份，guest 调度器独立计量在核运行区间。
- 3 个种子、轻重镜像和两种标签覆盖率共 192 个请求，采到 450 个成对切换事件、5 次迁移、零丢事件。每请求线程 CPU 时钟与调度参考绝对差中位数 3.2995 µs、最大 83.051 µs；12 批总量的相对差均不超过 0.0282%。观测点位于客体内核，宿主机物理核时间仍未知。[实验及清理回执](../experiments/results/gce.json)
- 北京时间 11:54:02 提交创建，11:54:46 提交删除，11:56:38 服务端确认删除完成。按原名以及实验标签复查，剩余 VM 与启动盘均为 0。
- 按公开价，实例为 0.008376428 USD/h，10 GiB 磁盘为 0.00054795 USD/h。用创建前至清理复查后的 165.12 秒计算，税前估算 0.000409 USD，未扣免费额度。已核验身份具有费用报表读取权限，当前会话没有读取到账单行项。在 Billing Reports 中选择对应项目、Compute Engine、用量日期覆盖 12 月 2–3 日，并可用 VM 标签 `experiment=profos-sched` 定位；日期区间和项目级明细也覆盖启动盘。[VM 定价](https://cloud.google.com/products/compute/pricing/general-purpose) · [磁盘定价](https://cloud.google.com/compute/disks-image-pricing) · [费用报表](https://docs.cloud.google.com/billing/docs/how-to/reports)

## 希望独立审计优先检查

1. CPU 区间是否把观测范围内最多可分配的资源全部覆盖；在共享线程、嵌套任务或取消后仍运行的情况下需要增加什么前提。
2. 真实推理服务的动态合批能交付哪种逐租户量；受信任的批次成员清单能验证参与关系，同一个共享 kernel 的 wall time 本身没有给出唯一分摊。
3. 面对数据不完整时，要求 agent 弃权会损失多少可用判断。是否值得用额外探针或临时隔离补测，应以真实工作负载的干扰预算判定。
