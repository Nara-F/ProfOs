# 执行交接：对照组必须提交同一工作负载

2026-12-13，起点 `919f17b`。采纳审计 GO 后的 CPU 负对照建议，不扩展控制器。

`run.py` 在四种条件下均保存 jobs，票号包含 schedule。`compare.py` 对每个 device/mixed 的 (seed, profile)，在评分与累计耗时前要求它和三个对照各有 A、B 两位 owner 各一次，按 owner 比较完整请求体。允许 jobs 顺序和跨调度票号不同。重放票号仍单独核验。

## CPU 复现

仓库根目录，Python 标准库：
```sh
git log -1 --format=%H -- experiments/llama/compare.py
python3 -B experiments/llama/test_compare.py -v
```

4/4 通过。off 样例补入逆序、独立复制的 jobs。四个条件分别单改首个请求的 prompt 或 n_predict，再计算源文件摘要。旧实现拒绝 0/8，新实现拒绝 8/8。正常合成账本可判 3/4，构造混跑总耗时仍为 440 ns，追加一次独占重放后为 600 ns。

## 边界与下一步

只核对记录中的请求体，不证明服务端执行内容或采集端可信。未复跑硬件或历史原始账本，不推断历史数据有错。请审查按租户配对是否符合实际采集格式。后续优先在真实负载上贯通采集、重放与比较，检验证据价值，不再扩展通用日志检查。
