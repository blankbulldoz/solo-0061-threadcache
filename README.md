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

命令在临时 SQLite 库与随机空闲 HTTP 端口执行实际流程。也可只运行 `open`、`submit`、`prefill`、`decode`、`cancel`、`expire`、`evict`、`events`、`export`、`replay`、`workbench` 或 `constrained`，例如 `python3 -m examples.walkthrough prefill`。基础项目的自动化测试套件暂缓，清单登记的是可运行的生产流程验证。

## 结构约束生成

提交请求时可带可选的 `constraint`，声明若干“由现有词元组成的结构”。模式字符串直接用词表字符书写（词表 `1..15` 即 `林桥钟灯云岸潮舟石雨纸弦声。｜`），字段槽写作 `{name}`，字段候选值是一组长度可不同的词元串：

```json
{
  "id": "marked-line",
  "prompt": [1, 2, 3, 4],
  "limit": 4,
  "patience": 8,
  "temperature": 0.7,
  "seed": 12,
  "constraint": {
    "structures": [
      "林｜桥。",
      "林｜桥。｜钟。",
      {"pattern": "{head}｜桥。", "fields": {"head": ["林", "钟林"]}}
    ]
  }
}
```

- 每种结构编译为有限续写集合；每次解码先求当前输出前缀的**局部合法后继** `local_allowed`，再做配额前瞻：若选某字符后沿最短剩余结构仍不能在 `limit` 个可见词元内收尾，该字符进入 `quota_blocked` 并从有效集 `allowed` 中剪枝。当前前缀本身是完整结构时，结束符 `0` 同时在 `allowed` 中，即“允许结束”与“允许继续”可同时成立。
- 采样仍走原 `threadcache/sampler.choose`：同一温度、同一请求种子、同一抽彩位置（`draws`），只是分布限制在 `allowed` 上；温度 0 仍在允许集内取最高分、同分取最小编号。无 `constraint` 的请求走原路径，事件与概率逐值不变。
- 每次约束解码事件新增 `constraint` 观测块（`terminal`、`local_allowed`、`allowed`、`quota_blocked`、`remaining`）；请求快照新增 `markers`，把完成的生成结果直接读回为字段标记（如 `{"head": "林"}`），供下游标记消费。
- 三类结局可区分：约束最短结构超过 `limit` 或模式含词表外字符/字段不一致时，提交命令返回 HTTP 422（`constraint_infeasible` / `constraint_token` / `constraint_fields`）且不消耗操作游标；可行请求正常 `completed`（`eos` 或 `limit`）并带 `markers`；运行中 `cancel` 仍为 `cancelled/operator` 并保留已生成输出。防御性的运行时死路终态为 `infeasible/constraint_dead_end`。
- 约束随规范化操作写入 SQLite 与轨迹档案，档案重放按同一契约重建，校验规则不变。

一条可复跑的端到端轨迹（真实 HTTP、临时库、随机端口，含断言与 JSON 证据落盘）：

```bash
python3 -m examples.constrained_trace            # 打印完整轨迹，全部断言通过时退出码 0
python3 -m examples.constrained_trace --out /tmp/r003/trace.json
python3 -m examples.walkthrough constrained      # 同一轨迹的走查清单入口
```

该轨迹用同一提示前缀 `[1,2,3,4]` 下的五个请求验证：`cs-trap` 首步字符 `钟` 局部合法但最短需 5 词元、超过配额 4 被剪枝，`林` 沿 `林｜桥。` 按时完成并读回 `head=林`；`cs-end`（seed 0）与 `cs-go`（seed 2，T=0.7）在同一决策前缀 `林｜桥。` 上分别抽到结束符与续写 `｜`，复现 `林｜桥。` 与 `林｜桥。｜钟。` 两条分支；`cs-nosolution` 提交期 422 无解、`cs-cancel` 人工取消；无约束同行 `cs-plain`（`[1,2,3,4]`, limit 4, T=0.9, seed 5）与基线 `examples.walkthrough decode` 的 `eos-path` 逐事件词元和概率完全一致（`雨/纸/结束符`）。浏览器工作台的提交表单也提供“结构约束”与“字段候选 JSON”输入，请求行展示读回标记，轨迹表展示有效集与配额剪枝。
