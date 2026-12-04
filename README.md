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
| `GET /api/runs/sample/stream?after=0` | SSE 订阅 `text/event-stream`：先回放游标后的持久事件，再推实时事件；帧带 `id:<事件序号>` 与 `event:<种类>`，支持 `Last-Event-ID` 头、`label` 与 `capacity`（1–4096） |
| `GET /api/runs/sample/subscriptions` | 各订阅的 `live` 队列深度/上限/高水位/丢弃/溢出状态，以及 `recent` 中因 `backlog_overflow` 注销的留存记录 |
| `GET /subscribe` | 浏览器订阅页（EventSource 自动带游标重连，实时词元、终止边界与积压统计） |
| `GET /api/runs/sample/archive` | 导出可独立重放的 `threadcache/1` 档案 |
| `POST /api/replay` | 提交完整档案，返回验证结果与重算状态 |

所有 POST 使用 `application/json`。其他操作命令包括 `{"kind":"advance","steps":1}` 和 `{"kind":"cancel","id":"line-a"}`。一次可推进 1 至 8 步。每次成功写操作返回新的 `revision`；并发冲突为 HTTP 409，刷新状态后可重新执行。界面会将操作和事件游标分开显示。

## 事件订阅与复现场景

工作台之外的本地页面可以只订阅一次运行：`GET /api/runs/<id>/stream?after=<最后处理的事件序号>` 返回 SSE。连接先注册每订阅有界队列（默认 64 条，可用 `capacity` 缩小），再从 SQLite 操作日志重建的事件时间线回放历史，随后切换到实时扇出；注册早于持久快照，重叠事件按 `seq` 去重，所以历史切实时不缺口、不重复。慢消费者把队列打满时，命令提交只做非阻塞入队（不被慢客户端拖慢），服务端累计 `dropped` 并发送 `event: resync` 后关闭；客户端用自己最后处理的游标经 `?after=` 或 `Last-Event-ID` 重连，由持久记录补齐。空闲每 15 秒发 `: ping`。

一条命令跑完整复现场景（临时 SQLite、随机端口、真实 HTTP 与线程，约 2 秒，43 项断言）：

```bash
python3 -m examples.stream_demo            # 完整叙事与逐条核对表
python3 -m examples.walkthrough stream     # 同一校验的静默走查
python3 -m examples.stream_demo --quiet
```

场景中客户端 A 从 `after=0` 追 6 条历史并在驱动推进时单连接收齐 42 条事件（接缝 `replay-done through=6` 后首帧 `seq=7`）；慢客户端 B 以原始套接字慢读并暂停，驱动一条 `advance steps:8` 单命令扇出 24 个事件，把 B 请求的 `capacity=8` 队列打到 `high_water=8、dropped=16、close_reason=backlog_overflow`，积压窗口命令最慢约 15 ms；B 恢复后收到 `resync`、带游标重连补齐。另有强断重连（C：after=10 → 11..42）与同库重启后 `after=12` 补齐 13..42 的见证。两个交错请求最终逐条核对：`alpha` 12 个词元后 `completed/limit`（seq 41），`beta` 10 个词元后 `cancelled/operator`（seq 37），A/B 收到的序号均恰为 1..42。

手工订阅与观察：

```bash
curl -N 'http://127.0.0.1:8761/api/runs/demo/stream?after=0&label=manual'
curl -N -H 'Last-Event-ID: 12' 'http://127.0.0.1:8761/api/runs/demo/stream'
python3 -m examples.stream_client --base http://127.0.0.1:8761 --run demo --after 0
curl -s http://127.0.0.1:8761/api/runs/demo/subscriptions | python3 -m json.tool
```

## 运行走查

```bash
python3 -m examples.walkthrough all
```

命令在临时 SQLite 库与随机空闲 HTTP 端口执行实际流程。也可只运行 `open`、`submit`、`prefill`、`decode`、`cancel`、`expire`、`evict`、`events`、`export`、`replay`、`workbench` 或 `stream`，例如 `python3 -m examples.walkthrough prefill`。订阅专项场景也可直接运行 `python3 -m examples.stream_demo`。基础项目的自动化测试套件暂缓，清单登记的是可运行的生产流程验证。
