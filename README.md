# 弦栈

弦栈是一个纯 Python 的自回归推理工作台。浏览器可以逐步运行请求，查看已生成词元、共享前缀页、页池压力，以及模型和操作档案的重算结果。

## 启动

需要 Python 3.10 或更新版本及 SQLite 支持，应用依赖 Python 标准库。运行命令后，在浏览器打开 `http://127.0.0.1:8761`。

```bash
python3 -m compileall -q threadcache examples
python3 -m threadcache --port 8761
```

SQLite 文件默认为 `.threadcache-data/runs.sqlite3`，可用 `--database /path/to/runs.sqlite3` 指定。默认只监听本机。使用独立数据库路径可保留隔离的运行记录。

点击「演示起点」可逐步观察两个共同前缀的请求与一个短等待请求。点击「完整演示」可直接查看第 8 步。`river-a` 保留已生成词元后撤销，`river-b` 用同一个整页前缀达到输出配额，`short-wait` 在排队期限到达时过期。另一个冷提示随后触发空闲页回收。点击「混合预填」可查看解码中的请求与跨步预填的冷队首并存：暖请求命中共享整页后插入，尾请求按期限过期，另一个预填到一半的请求被撤销并立即归还保留页。页面可下载轨迹档案，也可读取 JSON 档案并用当前模型重算校验。

复跑同一混合走查的逐步记录（每步解码、实际预填、占页，到期与撤销释放，以及重启和单请求对照）：

```bash
python3 -m examples.record
```

## JSON 入口

| 方法与路径 | 输入或结果 |
|---|---|
| `GET /api/catalog` | 模型指纹、词表、演示配置 |
| `GET /api/runs` | 运行编号、模型和操作游标 |
| `POST /api/runs` | `{"id":"sample","settings":{"model":"spruce","page_size":2,"pages":5,"lanes":2,"token_budget":5}}` |
| `POST /api/demo` | `{"id":"sample-demo","mode":"start"}`，`mode` 也可为 `played` 或 `mixed`；可附带 `settings` 覆盖预设 |
| `GET /api/runs/sample` | 固定配置、请求、物理页、保留页与事件总数 |
| `POST /api/runs/sample/commands` | `{"revision":0,"command":{"kind":"submit","request":{"id":"line-a","prompt":[1,2,3,4],"limit":4,"patience":8,"temperature":0.7,"seed":12}}}` |
| `GET /api/runs/sample/events?after=0&limit=20` | 从游标续读，返回 `events`、`next`、`total` 和 `more` |
| `GET /api/runs/sample/archive` | 导出可独立重放的 `threadcache/1` 档案 |
| `POST /api/replay` | 提交完整档案，返回验证结果与重算状态 |

提示可以长于每步预算：请求在接纳步只计算预算允许的一段，后续步继续预填，填满提示后才开始解码。这段期间请求状态为 `prefilling`，仍占活动名额和页预留，可撤销，但不计入排队期限。`GET /api/runs/{id}` 的请求视图用 `prompt_progress` / `prefill_remaining` 显示进度，`ready` 是填完的步。

所有 POST 使用 `application/json`。其他操作命令包括 `{"kind":"advance","steps":1}` 和 `{"kind":"cancel","id":"line-a"}`。一次可推进 1 至 8 步。每次成功写操作返回新的 `revision`；并发冲突为 HTTP 409，刷新状态后可重新执行。界面会将操作和事件游标分开显示。

## 运行走查

```bash
python3 -m examples.walkthrough all
```

命令在临时 SQLite 库与随机空闲 HTTP 端口执行实际流程。也可只运行 `open`、`submit`、`prefill`、`decode`、`long-prompt`、`mixed`、`restart`、`cancel`、`expire`、`evict`、`events`、`export`、`replay` 或 `workbench`，例如 `python3 -m examples.walkthrough prefill`。`mixed` 与 `restart` 覆盖跨步预填：前者验证逐步的解码、实际预填与占页账，以及到期和撤销释放；后者在预填中途关闭并重开原库继续，再把冷提示和种子解码的最终词元与单请求直接推理对照。基础项目的自动化测试套件暂缓，清单登记的是可运行的生产流程验证。
