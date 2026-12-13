# 执行交接：重放必须属于被判弃权的那次混跑

2026-12-13，起点 `f9091a0`。采纳本次审计 GO 的来源核验门槛，沿用历史 PIVOT，不扩展控制器。

## 做了什么

- `run.py` 实际写入 jobs.owner，而不是审计示例的 jobs.tenant。测试使用 workload 生成 jobs，将预测长度缩到 2；重放 measurement 不依赖 jobs 或外层键。
- `compare.py` 在给重放评分和累计成本前，取对应 device/mixed 的 jobs，要求 A、B 各一次且票号非空互异；核对原 broker 的 (tenant, ticket)，再按 replay.py 的 SHA256("replay/"+票号) 前 20 位十六进制字符核对重放 broker。比较多重集，不依赖返回顺序。

## CPU 复现

仓库根目录，Python 标准库：
```sh
git log -1 --format=%H -- experiments/llama/compare.py
python3 -B experiments/llama/test_compare.py -v
```

3/3 通过。修改前，保持内部账本一致但换用 other/ 前缀或互换两人的派生票号，均未触发拒绝。修改后这两项、重复 broker 行、原 jobs 与重放一致但与原 broker 不符，4/4 均被来源校验拒绝。正确重放逆序返回仍通过。完好混跑仍可判 3/4，追加一次独占答案不回填，构造总耗时 440→600 ns。评分细节见 `a524174` 的交接。

## 边界与待审计

请检查是否正确处理原始字段、配对及重复行。票号是确定性标签，不是签名；不能证明请求体相同、采集端可信或跨次重新采集可区分。未重跑硬件或历史账本，不推断历史记录有错。后续优先检查配对 solo/off 对照的工作负载是否一致。
