# 执行交接：共享解码内部的微批成员验证

2026-12-14，main 起点 `375a6fb`。已按用户要求在本轮结束后停止。无新审计。上一轮在逻辑批上限 512、微批上限 128 时，整次 decode 的设备计量对 27 组混跑均不足以判断是否有租户占比严格超过 60%。本轮验证内部实际切分能否提供更细的成员证据。

## 最小改动

[ubatch.patch](../experiments/llama/ubatch.patch) 在 llama.cpp b6850 的 decoder 循环中，对每个成功处理的实际 ubatch 回调一次。仅本次调用传递上下文。[服务端](../experiments/llama/profos-decode.hpp) 将每个微批的 (slot, position) 序列与本次 decode 输入记录在同一张回执上。`--ubatches` 在 device 模式启用，off 保持关闭。没有新增微批同步或读取设备计数。

[核对入口](../experiments/llama/ubatches.py) 要求单个微批有 1 至 128 个位置，按 slot 检查顺序、位置和计数，并核对外层任务号、入队记录和 HTTP 返回槽位。允许不同 slot 之间交织顺序改变并计数。旧二进制缺少微批记录时拒绝出具该结果。评分仍按原 decode 窗口进行。

## 复现

Linux、AMD Radeon 880M、RADV、SmolLM2-135M-Instruct Q4_K_M。模型准备见 [README](../README.md)，从仓库根目录运行，输出目录须为新目录。系统有 Vulkan SDK 时可省略本机的三个 CMake 覆盖参数。

```sh
git log -1 --format=%H -- experiments/llama/ubatch.patch
python3 -B -m unittest discover -s experiments/llama -v
PROFOS_LLAMA_WORK="$PWD/outputs/micro" experiments/llama/build.sh \
  -DVulkan_INCLUDE_DIR=/home/linuxbrew/.linuxbrew/include \
  -DVulkan_LIBRARY=/lib/x86_64-linux-gnu/libvulkan.so.1 \
  -DVulkan_GLSLC_EXECUTABLE=/home/linuxbrew/.linuxbrew/bin/glslc
VK_DRIVER_FILES=/usr/share/vulkan/icd.d/radeon_icd.json python3 -B experiments/llama/benchmark.py \
  --out outputs/micro/repro --binary outputs/micro/build/bin/llama-server \
  --seed 8501 --repeats 9 --prefill-batch 512 --ubatches
```

本机使用独立构建目录，源树来自已有的固定版本。第一次预构建期间编辑了构建脚本，链接后 shell 读到不完整的引号并退出。已检查脚本语法并重新执行完整构建命令，退出码为 0，核对新动态库及服务器版本。未使用那次失败命令产出的二进制采集。旧服务未覆盖。新编译器为 GCC 15.2，未用两次构建间的耗时差估计探针开销。

## 结果与边界

- CPU 17/17 通过，含跨 slot 交织、位置缺失、重复、逆序、错槽、过大切片、缺失探针和任务错接。两份服务的 108 个计划键逐组请求一致。新运行 `outputs/micro/observe` 完成 108/108，19 份服务日志确认 -b 512、-ub 128。已核对计划、试验和重放 SHA-256，复算评分与[入库摘要](../experiments/results/llama-ubatches.json) 一致。
- 下表只计原采集中的 device 组，不含热身和重放。每个任务的位置从 0 到提示数加生成数减 2 连续，逐个 decode 展平微批后与输入顺序完全相同。未见失败、缺失计数或位置错接。

| 调度 | 组数 | decode | 共享 decode | 微批 | 共享微批 | 位置总数 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 混跑 | 27 | 72 | 36 | 145 | 30 | 9,396 |
| 独跑 | 27 | 108 | 0 | 162 | 0 | 9,396 |

- 19/27 个混跑组在共享 decode 内出现了单租户微批，其中 18/18 个长短提示组、1/9 个等短提示组。合计 79 个此类微批，含 8,868 个位置。其余单租户微批处于单租户 decode 中。
- 共享 decode 中，11 次先有一个两人各占 1 个位置的微批，再跟 128、128、128、108 个位置的单租户微批。另 6 次切为 1、128、128、128、109，每个微批都只有一位租户。全部形状见摘要的 `ubatch_membership.shared_decode_shapes`。
- 微批是模型图执行的输入集合。异步 GPU 工作尚无逐微批完成证据，不能据此把共享 compute 时间转给某位租户。原混跑仍为 0/27 可判。原始账本仅留本机。

后续若重新指派，请优先检查微批同步对执行的改变、父窗口与子窗口能否守恒以及窗口外工作。本轮没有实施微批计时，没有开启独立审计。
