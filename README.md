# 弦栈

弦栈是一个纯 Python 的自回归推理工作台。浏览器可以逐步运行请求，查看已生成词元、共享前缀页、页池压力，以及模型和操作档案的重算结果。

## 启动

需要 Python 3.10 或更新版本及 SQLite 支持，应用依赖 Python 标准库。运行命令后，在浏览器打开 `http://127.0.0.1:8761`。

```bash
python3 -m compileall -q threadcache examples
python3 -m threadcache --port 8761
```

SQLite 文件默认为 `.threadcache-data/runs.sqlite3`，可用 `--database /path/to/runs.sqlite3` 指定。默认只监听本机。使用独立数据库路径可保留隔离的运行记录。

点击「演示起点」可逐步观察两个共同前缀的请求与一个短等待请求。点击「完整演示」可直接查看第 8 步。`river-a` 保留已生成词元后撤销，`river-b` 用同一个整页前缀达到输出配额，`short-wait` 在排队期限到达时过期。另一个冷提示随后触发空闲页回收。页面可下载轨迹档案，也可读取 JSON 档案并用当前模型重算校验。

## JSON 入口

| 方法与路径 | 输入或结果 |
|---|---|
| `GET /api/catalog` | 模型指纹、词表、演示配置 |
| `GET /api/runs` | 运行编号、模型和操作游标 |
| `POST /api/runs` | `{"id":"sample","settings":{"model":"spruce","page_size":2,"pages":5,"lanes":2,"token_budget":5}}` |
| `POST /api/demo` | `{"id":"sample-demo","mode":"start"}`，`mode` 也可为 `played` |
| `GET /api/runs/sample` | 固定配置、请求、物理页、保留页与事件总数 |
| `POST /api/runs/sample/commands` | `{"revision":0,"command":{"kind":"submit","request":{"id":"line-a","prompt":[1,2,3,4],"limit":4,"patience":8,"temperature":0.7,"seed":12}}}` |
| `GET /api/runs/sample/events?after=0&limit=20` | 从游标续读，返回 `events`、`next`、`total` 和 `more` |
| `GET /api/runs/sample/archive` | 导出可独立重放的 `threadcache/1` 档案 |
| `POST /api/replay` | 提交完整档案，返回验证结果与重算状态 |

所有 POST 使用 `application/json`。其他操作命令包括 `{"kind":"advance","steps":1}` 和 `{"kind":"cancel","id":"line-a"}`。一次可推进 1 至 8 步。每次成功写操作返回新的 `revision`；并发冲突为 HTTP 409，刷新状态后可重新执行。界面会将操作和事件游标分开显示。

## 运行走查

```bash
python3 -m examples.walkthrough all
```

命令在临时 SQLite 库与随机空闲 HTTP 端口执行实际流程。也可只运行 `open`、`submit`、`prefill`、`decode`、`cancel`、`expire`、`evict`、`events`、`export`、`replay` 或 `workbench`，例如 `python3 -m examples.walkthrough prefill`。基础项目的自动化测试套件暂缓，清单登记的是可运行的生产流程验证。

## 前缀缓存验证（可重复的三层证据）

```bash
python3 -m examples.prefix_check all        # 一次运行全部用例、故障自检并写证据档案
python3 -m examples.prefix_check reference  # 打印可独立复查的黄金数值参照表
python3 -m unittest tests.test_prefix_cache -v
```

`examples/prefix_check.py` 驱动 `threadcache/prefix_audit.py`，只使用标准库与弦栈自身的确定性权重，把前缀缓存的正确性拆成三个互不掩盖的层次：

1. **复用资格**：用独立重写的「同模型指纹 + 完整前缀、连续整页、遇缺即停」调度参照，逐请求核对预填事件的 `hit_pages` 与物理页号；再逐块核对命中页的 `(指纹, 完整前缀)` 键和页内词元。页内词元相同但祖先不同的页（如 `[7,8]` 而同页祖先分别是 `(1,2)` 与 `(3,4)`）必须判为不同页。
2. **因果数值**：`IndependentOracle` 用与 `kernel.py` 不同的求和路径做直线因果前向，逐位置比对页内每个 Cell 的完整 logits（容差 1e-9；实测一致到 4e-16），并用同一采样契约独立重演每次抽取的词元与 12 位概率。
3. **所有权与可重复性**：核对链↔持有者双向一致、索引键、预留账与容量不变量；对「真共享后撤销一方」在撤销瞬间和幸存者结束后分别检查共享页持有者、内容深指纹（词元 + 全部 KV/logits + 完整前缀）与私有页释放；每个脚本再用同一批操作二次直跑并经 `reconstruction` 重建，事件与池快照摘要必须相同。

固定小用例（温度、种子、页宽与页位置全部写死在 `threadcache/prefix_audit.py`）：

| 用例 | 控制参数 | 针对的担心 |
|---|---|---|
| `ancestor-guard` | spruce，页宽 2；A `[1,2,7,8]` T=0 seed=1，B `[3,4,7,8]` T=0 seed=2 | 同尾页词元 `[7,8]`、祖先不同；两请求首抽碰巧同为词元 8，但末位置 logits 最大差 0.287——输出同词也能靠资格层/数值层归因 |
| `ancestor-chain` | 页宽 2；`anchor=[3,4,9,10]`、`lookalike=[1,2,7,8]`、`victim=[3,4,7,8]`（T=0.7 seed=2024） | 非零命中计数下的错页：victim 只合法命中页 `#1`（前缀 `(3,4)`），尾块自建 `#5` 前缀 `(3,4,7,8)`；危险同尾页 `#4` 前缀 `(1,2,7,8)` 绝不能进链 |
| `share-cancel` | 页宽 2；`share-a` T=0.9 seed=12、`share-b` T=0.7 seed=2024，同提示 `[1,2,3,4]` | 真共享 `#1/#2` 后撤销 A：A 私有页 `#3` 释放、预留归还；B 链 `[1,2,4]` 与共享页内容指纹不变，跨越撤销点连续完成 6 抽 `[钟,纸,潮,桥,纸,潮]` |
| `reuse-w2` / `reuse-w4` | 页宽 2 与 4；同提示同 T=0.7 seed=4242 双胞胎 | 真正复用：同拍内 A 建页 B 复用同一物理页对象、双持有者；双胞胎轨迹逐事件相同，并与无缓存冷跑引擎完全一致 |
| `signature-guard` | spruce vs 黄杉 cedar | 模型指纹是缓存键第一维：同前缀跨指纹零命中，两套权重数值各自与参照一致 |

另有三项**故障注入自检**（`drill-qualification` / `drill-causal` / `drill-ownership`）：向影子运行分别注入「只按页内块词元判定资格」「位置 3 logits +0.5」「撤销时无视其他持有者删共享页」，确认检查器会把它们分类为资格错 / 因果计算错 / 所有权破坏，并定位到具体块、物理页和链位置。因此即使真实运行里所有采样碰巧同词，也能区分是复用资格错、因果计算错还是全部正确。

每次 `all` 运行在 `evidence/prefix_cache_evidence.json` 写出完整证据包（模型指纹与权重种子、黄金数值钉、每个用例的检查明细、索引目录、参照 logits 与事件、摘要）。失败时控制台报告直接给出：具体完整前缀（实际 vs 期望）、物理页号与持有者、首个 logits 偏离的链位置/分量/数值，或首次采样偏离的抽次与生成位置；退出码为 1。`reference` 子命令打印 9 条固定参照轨迹（如 `ancestor-chain/victim` = `[6,13,7,2,10]`、`share-cancel/share-b` = `[3,11,7,2,11,7]`）与首抽 logits，内嵌黄金钉在每次 `all` 时逐行重算核对。
