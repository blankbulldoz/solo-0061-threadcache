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

提交请求可带自定义终止串：`"stop":["林桥","林桥。"]`（也接受单个字符串、同义字段 `stop_strings` 或词元编号数组如 `[[1,2],[1,2,14]]`）。同起点按最长匹配处理，短串已命中而长串仍可接时会多等一个词元消歧；终止串本身不出现在 `output`/`text` 中。快照提供 `held`、`held_text`、`stop_waiting`、`stop_match`，事件流提供 `stop_candidate`、`stop_wait`、`stop_match`、`stop_flush`。

## 运行走查

```bash
python3 -m examples.walkthrough all
```

命令在临时 SQLite 库与随机空闲 HTTP 端口执行实际流程。也可只运行 `open`、`submit`、`prefill`、`decode`、`cancel`、`expire`、`evict`、`events`、`export`、`replay`、`workbench` 或 `stop`，例如 `python3 -m examples.walkthrough prefill`。`stop` 工作流（或直接运行 `python3 -m examples.stopstrings`）用固定权重逐步复跑终止串五场景：接成长串「林桥。」、退回短串「林桥」、半个候选遇 EOS、半个候选用尽配额、等待期间撤销，并逐项核对事件/快照的公开内容不撤回、半截文本放行，以及导出档案在空白服务重放后可见词元与结束原因完全相同。基础项目的自动化测试套件暂缓，清单登记的是可运行的生产流程验证。
