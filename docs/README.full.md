# dsh-Blender-Amx

原创、clean-room 的 Blender 控制底层：Blender 侧自研 add-on + 宿主侧 Node 引擎（发现、
启动、传输、会话、执行、取帧）。给 DeepSeek Harness 插件用，也可以独立作为本机 Blender
自动化通道。

- **不是** `blender-mcp` / `dsh-blender-plugin` 的衍生版：协议、端口、命名、代码全部独立实现；
- **不分发** Blender 本体与任何官方组件，只在用户机器上启动已安装的 Blender；
- 可与上游插件同时存在于一台机器（本实现用 9888，上游用 9876/9877）。

## 作为 DSH 插件安装（可选）

dsh-Blender-Amx 是一个完整的 DSH 插件：15 个 `blender_*` 工具 + 独立控制台页 + 内置技能。
**v2.0.0 起不再提供侧栏面板与设置表单**——DSH 左侧栏里不会出现任何 dsh-Blender-Amx 入口，
人工操作全部走独立控制台页。可与上游 `dsh-blender-plugin` 并存（端口与实现独立），
但两者注册的工具名相同，**不要同时启用**：

```bash
# 把仓库根目录以 link: 依赖挂进 profile（开发用法）
#   profile 的 package.json:
#     dependencies:        "dsh-blender-amx": "link:C:/SSP/E/dsh-blender-amx"
#     dsh.profile.bundles: 追加 "dsh-blender-amx"
cd C:/Users/<you>/.dsh/profiles/desktop && pnpm install
```

然后重启 DSH。加载成功后可以看到：

- 会话里出现 15 个 `blender_*` 工具：`viewport`、`rt_see`、`rt_do`、`rt_cmd`、
  `rt_commands`、`rt_plan`、`rt_perf`、`rt_opt`、`rt_headless`、`rt_worker`、
  `rt_watch`、`rt_loop`、`rt_job`、`rt_txn`、`rt_preset`；
- 独立控制台 `http://127.0.0.1:<DSH 端口>/amx`（同一套 API，不依赖前端构建）；
- 技能目录里出现 `amx-modeling`；
- 健康检查 `/amx-version`（含 `skill` 与 `routes` 状态）；
- **DSH 侧栏没有任何 dsh-Blender-Amx 入口**：`client/` 目录、`dsh.client` 声明与
  `./client` 导出在 v2.0.0 已全部删除。

## 无头执行与作业

不需要打开 GUI 也能跑：引擎用 `blender -b` 拉起独立进程，复用同一套 exec 内核。

```bash
# 一次性无头执行（可顺带渲染一帧）
node core/cli.mjs exec --code "result = 1 + 1"   # GUI 通道
node -e "const {createAmxEngine}=await import('./core/index.mjs');const c=createAmxEngine();console.log(await c.headlessRun({code:'result=1+1'}))"

# 真实无头集成测试（构建场景 + 渲染 + 作业账本 + .blend 检查点）
npm run test:headless
```

插件里对应 7 个工具：`rt_headless`（一次性）、`rt_worker`（常驻无头会话）、
`rt_job`（后台作业 + 账本）、`rt_txn`（场景检查点）、`rt_watch`（连拍）、
`rt_loop`（步骤循环）、`rt_preset`（片段库）。作业记录落在 `<logDir>/jobs/`，
引擎重启后未完成的作业会标记为 `interrupted`，不会静默消失。

## 快速开始

```bash
# 1. 发现 Blender（会自动探测，也可用 AMX_BLENDER 指定）
node core/cli.mjs discover --json

# 2. 在 Blender 里启动 add-on 后再连：两种方式
#    a) 打开 Blender，编辑 → 偏好设置 → 插件 → 安装 addon/amx_addon.py，
#       在 3D 视图侧栏 dsh-Blender-Amx 面板点“Start server”
#    b) 让引擎直接拉起 Blender（推荐，自动带 bootstrap）：
# 注：这里的「侧栏」指 Blender 3D 视图的 N 面板，与 DSH 左侧栏无关。
node core/cli.mjs doctor --launch --json

# 3. 执行 Python / 取帧
node core/cli.mjs exec --code "result = [o.name for o in bpy.data.objects]"
node core/cli.mjs capture --out shot.png
```

## 命令行

| 命令 | 作用 |
| --- | --- |
| `discover` | Blender 安装探测 |
| `status` | add-on 连接状态（`--launch` 时自动拉起 Blender） |
| `doctor` | 六项健康检查（discovery/attach/handshake/scene/info/exec） |
| `info` | Blender 版本、场景摘要、服务端状态 |
| `exec --code/--file` | 在主线程执行 Python（默认持久内核） |
| `capture --out` | 取一帧 PNG（窗口截图 → 渲染回退） |
| `selftest` | 在 `blender -b` 里跑 add-on 内联自测 |

全局参数：`--host --port --token --blender --log-dir --timeout --json`。

## Python 侧使用

```python
import sys
sys.path.insert(0, r"C:\path\to\dsh-blender-amx\addon")
import amx_addon as bc

bc.start_server(port=9888)          # GUI 里启动；后台模式返回 BACKGROUND_UNSUPPORTED
bc.server_status()                   # {"running": True, "clients": 1, ...}
bc.stop_server()
```

## 协议

`127.0.0.1:9888` TCP，每行一个 JSON：`{v:1, id, op, args}` → `{v:1, id, ok, result|error}`。
细节见 [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)。

## 测试

```bash
npm test                      # 离线单测（fake add-on，不需要 Blender）：core/adapter/plugin/api/rtplan/p3/ops
npm run test:plugin           # 插件装配：15 工具 / 3 路由 / 1 技能 + API 端点
python tests/contract_qc.py   # 契约层质检：33 family / 217 op，当前 184 passed / 0 failed / 1 skipped
npm run addon:selftest        # blender -b 内联自测（需要 Blender）
node tests/gui.test.mjs       # 真实 GUI 集成（会打开 Blender，约 20s）
```

契约层（`ops/`，经 `blender_rt_plan` 检索）已实现 **196/217 op、33 个 family、30 族满覆盖**：

| 批次 | family | 说明 |
| --- | --- | --- |
| P6.1 | `img_*` 11 | 参考图测量；没有标尺就返回像素，不臆造毫米 |
| P6.2 | `qc_*` 16 · `visualreport_*` 3 · `face_*` 4 · `montage_*` 2 · `qc_render_*` 3 | 同机位对比、缺陷报告、真实渲染视图 |
| P6.3 | `sweep_*` 4 · `shapesolve_*` 3 · `vehicle_*` 10 | 参数曲面与整车，同 spec ⇒ 同 `specHash` |
| P6.4 | `contract_*` 19 · `assembly_*` 8 · `clearance_*` 3 | 装配契约、分件扫描/合并/修复/门禁 |
| P6.5 | `blockout_*` 7 | 白模 + 正交/透视参考图 + 转台 |
| P6.6 | `eval_*` 3 · `calib_*` 3 | 缺陷注入回归、像素→长度标定 |
| P6.7 | `print_*` 5 · `ext_*` 2 · `render_guard_*` 5 | 打印判定、glTF 校验、渲染守卫 |
| P6.8 | `human_*` 6 | 人体白模与量测 |

**有意未实现（`NOT_IMPLEMENTED` + 原因，`op=help` 可查）**：`motion_*`（10，需要真实骨架）、
`pipe_*`（7，已被带租约的 `rt_cmd/rt_do` 覆盖）、`gui_*`（4，不做交互式视口）。
未实现分支一律显式报错，绝不静默成功。

## 路线图

P1 已完成（本文档描述的能力）；P2 适配 DSH 插件 15 工具与契约层；P3 无头 worker/作业/账本；
P4 许可与私有仓库发布；P6 技术迭代 2.1.0 已落地（见上表）。详见 [docs/ROADMAP.md](docs/ROADMAP.md)
与 [docs/RELEASE-v2.1.0.md](docs/RELEASE-v2.1.0.md)。

## 许可

私有项目，保留所有权利；见 [LICENSE](LICENSE)。不含任何第三方 add-on/runtime 代码。
