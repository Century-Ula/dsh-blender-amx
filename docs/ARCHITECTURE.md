# dsh-Blender-Amx 架构说明

dsh-Blender-Amx 是一个**原创、clean-room** 的 Blender 控制引擎：Blender 侧一个自研 add-on，
宿主侧一个 Node 引擎（发现 / 启动 / 传输 / 会话）。它不复制、不衍生任何第三方 add-on 或
runtime 代码，目的是给 DSH 插件（以及后续闭源产品）提供可自主演进、可自研替换的底层。

> 状态：P1（引擎内核 + add-on + CLI + 测试）已完成并在 Blender 5.1.2 GUI/后台两种模式实测通过。
> P2–P4 见 [ROADMAP.md](ROADMAP.md)。

## 1. 为什么不是直接改上游

上一代 `dsh-blender-plugin` 的底层由两部分组成：

| 部分 | 现状 | 问题 |
| --- | --- | --- |
| Blender add-on（`addon/dsh_blender_bridge.py`） | `ahujasid/blender-mcp`（MIT）的改名衍生 | 需要保留 MIT 版权声明，不能宣称原创 |
| 宿主 runtime（`runtime/*.mjs` + 217 op 契约层） | BSD-3-Clause（sixtyseven67） | 可闭源分发但需保留版权声明；架构与命名受制于人 |

dsh-Blender-Amx 的边界：

- **重新实现**：add-on、线协议、端口、命名、主线程调度、执行内核、取帧、租约、启动/发现、
  无头 worker、作业账本、本地 HTTP 后端、许可与打包。
- **暂不重写**：业务契约层（217 个 op）与 skills/docs。它们通过“执行 Python”的通用通道复用，
  属于业务层而非传输底层；P3 起按模块逐步自研替换（见 ROADMAP）。
- **不随包分发**：Blender 本体与 Roblox/Blender 官方组件都不分发，只在用户机器上启动。

## 2. 模块

```
dsh-blender-amx/
├── addon/
│   ├── amx_addon.py   # 自研 add-on：TCP 服务 + 主线程执行器 + 取帧 + 面板
│   └── bootstrap.py           # blender --python 启动脚本（引擎自动拉起用）
├── core/
│   ├── protocol.mjs           # 帧格式 / 帧解析器 / 错误映射
│   ├── transport.mjs          # TCP 客户端：请求-响应、超时、断线清理
│   ├── session.mjs            # 会话：attach / launch / exec / capture / pause
│   ├── discovery.mjs          # Blender 发现：env → 配置 → PATH → 安装目录
│   ├── index.mjs              # 门面：createAmxEngine / doctor / status
│   └── cli.mjs                # 命令行：discover/status/doctor/exec/capture/selftest
├── tests/
│   ├── core.test.mjs          # 离线单测（fake add-on，不启动 Blender）
│   ├── gui.test.mjs           # 真实 Blender GUI 集成测试（手动跑）
│   └── fixture/fake-addon.mjs # 协议级假 add-on
└── docs/{ARCHITECTURE,ROADMAP}.md
```

## 3. 线协议 v1

传输：`127.0.0.1:9888`（`AMX_PORT` 可改）TCP，**每行一个 UTF-8 JSON**。

```jsonc
// 请求
{ "v": 1, "id": "17", "op": "exec", "args": { "code": "result = 1 + 1" } }
// 成功
{ "v": 1, "id": "17", "ok": true, "result": { ... }, "elapsedMs": 3 }
// 失败
{ "v": 1, "id": "17", "ok": false, "error": { "code": "EXEC_ERROR", "message": "..." } }
```

ops：`hello`（握手 + token 校验）、`ping`、`info`、`exec`、`capture`、`pause`、`resume`、
`status`、`list_ops`。

设计取舍：

- **行分帧**而不是 Content-Length：add-on 侧实现最简，坏帧直接报协议错误，不做容错猜测。
- **id 由客户端生成**、响应原样带回：支持单连接多请求流水，但客户端按 id 匹配。
- **认证可选**：`AMX_TOKEN` 非空时 `hello` 必须带同一 token（防本机其它进程误连）。
- **端口 9888 有意避开**上游 9876/9877，两份实现可同时存在于一台机器。

## 4. Blender 侧线程模型（关键约束）

`bpy` 只能在主线程访问，所以：

1. TCP 线程只做 `recv` + 行分帧 + `queue.put((request, socket))`；
2. `bpy.app.timers.register(drain, persistent=True)` 在主线程每 ~20ms 排空队列、执行 op、
   把响应写回 socket；
3. `bpy.app.timers` **不是线程安全的**，因此只在 `start()`（主线程）注册一次，socket 线程
   绝不直接 `register()`；
4. `bpy.app.background` 下没有 GUI 主循环，socket server 无法工作：后台模式只提供
   `run_selftest()` 内联自测；真实通道由 GUI 进程提供。

执行语义：

- `exec` 用持久命名空间 `kernel`（首次注入 `bpy`/`mathutils`），实现 REPL 式状态保持；
  `persistent=false` 时用一次性命名空间。
- 捕获 stdout/stderr；异常不抛出到 socket，而是返回 `ok:false, error.code=EXEC_ERROR`，
  避免一个坏脚本打断会话。
- `pause/resume` 提供“用户正在手动操作”闸门：暂停时阻塞 `exec`/`capture`（`ping/info/status`
  仍可用）。
- 取帧优先窗口截图（`bpy.ops.screen.screenshot`，需要窗口上下文），失败回退到 Workbench
  渲染（后台也可用），实测 Blender 5.1.2 GUI 下渲染回退产出 419 KB PNG。

## 5. 宿主侧（Node）

- `discovery`：`AMX_BLENDER` → 配置文件 → PATH → 常见安装根（含 `C:\MS`、版本号排序）。
- `session.launch()`：写入 bootstrap（`--factory-startup --python`）→ spawn Blender →
  轮询 attach 直到握手成功（默认 90s）→ 返回 hello；失败时把 Blender 日志路径带进错误。
- `transport`：单连接、每请求独立超时、断线时统一 fail 所有 pending。
- `doctor()`：discovery / attach / handshake / scene / info / exec 六项检查，返回结构化报告，
  供 CLI 与后续 DSH 插件健康面板复用。

## 6. 失败模式

| 场景 | 行为 |
| --- | --- |
| Blender 未安装 | `discover().ok=false`，错误里列搜索过的根 |
| 端口被占 | add-on 返回 `BIND_FAILED`；引擎可换 `AMX_PORT` |
| Blender 启动崩溃 | `launch()` 轮询时检测子进程退出 → `BLENDER_EXITED` + 日志路径 |
| op 超时 | 客户端 `REQUEST_TIMEOUT`；服务端仍会执行完并记 `served` |
| 脚本报错 | `EXEC_ERROR`（含 traceback），会话不中断 |
| 连接中途断开 | 所有 pending 立即失败 `CONNECTION_CLOSED`，由会话层重连 |
| 暂停中调用 exec | `PAUSED`，并给出暂停原因 |

## 7. 可验证性

- `npm test`：12 项离线单测（协议分帧、超时、会话、门面 doctor、发现），不依赖 Blender。
- `node core/cli.mjs selftest`：在 `blender -b` 里跑 add-on 内联自测（hello/exec/kernel/
  capture/pause/list_ops），实测 Blender 5.1.2 通过。
- `node tests/gui.test.mjs`：真实 GUI 启动 + 执行 + 取帧 + 状态，实测 19s 完成。

## 适配层（P2）

- `adapter/tools.mjs`：把 15 个工具映射到引擎原语；P3 起 headless/worker/job/txn/watch/loop/preset 全部落地，
  不再有 `[NOT_IN_CORE]` 占位。
- `adapter/connection.mjs`：attach-first，失败再 launch；并发调用共享同一个启动 Promise。
- `adapter/plugin.mjs`：DSH 插件入口，`inject: ['tools','webServer']`。
  版本路由注册做能力探测（registerRoute → addRoute → route → register），
  全部不可用则跳过路由、仅注册工具，保证插件永远可以激活。
- 插件 ID：`dsh-blender-amx`；默认工具前缀：`blender_`（本机实测用 `blender_`）；端口：9888（上游是 9876/9877）。

## 无头执行与作业（P3）

- 无头传输：`addon/headless_worker.py` 由引擎以 `blender -b --factory-startup --python` 拉起，
  走 stdin/stdout 行 JSON；dispatch 表复用 GUI add-on（`AmxServer`），因此 exec 内核、
  pause 闸门、错误封装的语义与 GUI 完全一致。
- **stdout 隔离**：Blender 自己的 C 级输出（渲染进度、警告）写 fd 1，会污染协议帧。
  worker 启动时先 `os.dup(1)` 保留协议通道，再把 fd 1 重定向到 `AMX_WORKER_LOG`；
  协议帧写复制句柄，Blender 噪声全部进日志。这是实测踩到 `BAD_JSON` 后定下的规则。
- 进程管理：`core/worker.mjs` spawn（windowsHide）、ready 握手、按 id 的 pending + 超时、
  stderr/stdout 尾巴、`taskkill /PID /T /F` 杀整棵树；崩溃时所有 pending 立即 `WORKER_EXITED`。
- 作业账本：`core/jobs.mjs` 写 `<logDir>/jobs/ledger.jsonl` + 每作业 `<id>.json`；
  启动时重放账本，queued/running 一律改 `interrupted`（`ENGINE_RESTARTED`），不静默丢工作。
- 事务：`workerTxn(begin|restore)` 把持久无头 worker 的场景存/取为 `.blend` 检查点。
- 失败模式：无 Blender → `NO_BLENDER`；worker 提前退出 → `WORKER_EXITED`；
  作业未完成即重启 → `interrupted`；恢复不存在的检查点 → exec 报错（不改场景）。

## P3 可验证性

- `npm test`：core 12 + adapter 8 + P3 10 项离线用例（fake worker），不需要 Blender。
- `npm run test:headless`：真实 Blender 5.1.2 `-b`：一次构建+渲染（4.4s，419KB PNG）、
  作业账本落盘、`.blend` 检查点写入。