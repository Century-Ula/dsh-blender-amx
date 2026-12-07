# dsh-Blender-Amx

在 DeepSeek Harness 里直接驱动 Blender：模型在会话中调用 `blender_*` 工具建模、改材质、出图、导出，你随时能在侧栏面板或独立控制台里看到同一个 Blender 会话。

## 它解决什么

没有它的时候，"让 AI 用 Blender 做个东西"通常落在一段一次性脚本上：跑完才知道对不对，错了重跑，中间过程看不见。dsh-Blender-Amx 把这件事拆成三块：

- **通道**：15 个 `blender_*` 工具，覆盖"看现状 → 改一处 → 截一帧确认 → 交付"的循环。
- **技能**：随包内置 `amx-modeling`，告诉模型这个循环的正确顺序与坑（租约、headless 无状态、截图成本）。
- **面板**：侧栏与独立控制台复用同一份 HTTP API，人和模型操作的是同一个会话。

## 常用工具

| 工具 | 用途 |
| --- | --- |
| `blender_viewport` | `op="status"` 看会话是否在线、当前场景与选择 |
| `blender_rt_do` | 在持久内核里运行 bpy，变量跨调用保留 |
| `blender_rt_see` | 截取视口/渲染帧，以图片返回，模型真的能看见 |
| `blender_rt_plan` | 执行一个契约 op（`blender_rt_cmd` 查目录与帮助） |
| `blender_rt_headless` / `blender_rt_job` | 起无头 Blender 做导出、批处理、长任务 |

其余：`blender_rt_worker`（持久无头内核）、`blender_rt_txn`（检查点/回滚）、`blender_rt_loop`（多步带截图）、`blender_rt_opt`（场景建议）、`blender_rt_perf`（延迟自检）、`blender_rt_preset`（片段库）、`blender_rt_watch`（帧序列）、`blender_rt_cmd`（契约目录/帮助）、`blender_rt_commands`（能力清单）。

## 面板与控制台

- 侧栏面板：`status` 三个状态灯（引擎、许可、技能）、契约 op 列表可过滤、直接运行 bpy、一键截图、看日志。
- 独立控制台：`/dsh-blender-amx`，功能同上，可以直接书签或放到第二块屏幕。
- 面板与控制台走的是同一个地址 `/dsh-blender-amx/api/*`，不存在"面板显示的和模型看到的不是一回事"。

## 设置

首选项里的配置项都是可选的，留空即用默认值：

- `namespace`：工具名前缀。默认 `blender_`；本机 profile 用 `blender_`，因此工具叫 `blender_rt_do`。
- `host` / `port` / `token`：必须与 Blender 内插件（addon）一致。
- `blenderExe`：留空则自动探测；`autoLaunch` 决定没有会话时是否自动拉起 Blender。
- `logDir`：日志目录，默认包内 `logs/`。
- `licenseKey` / `licenseStrict`：许可密钥；`licenseStrict: false` 供开发使用。

设置表单由宿主注入的 `schemastery` 生成。它不是必装依赖：宿主没提供时插件照常加载，只是不显示设置表单（而不是整个插件消失）。

## 契约 op 的覆盖度

契约层声明的目录是完整的 33 个家族 / 217 个 op，但**实现是渐进的**。用 `blender_rt_cmd op="catalog"` 能看到每个家族当前实现了多少；调用尚未实现的 op 会明确返回 `NOT_IMPLEMENTED`，而不是假装成功。

这意味着：33 个家族里 **30 族已满覆盖**（196/217 op），包括 QC / 视觉验收（`qc_*`、`visualreport_*`、`face_*`、`montage_*`、`qc_render_*`）、装配（`contract_*`、`assembly_*`、`clearance_*`）、参数曲面与整车（`sweep_*`、`shapesolve_*`、`vehicle_*`）、白模（`blockout_*`）、打印（`print_*`）、标定与回归（`calib_*`、`eval_*`）、人体（`human_*`）以及交付闸门（`gate_*`、`deliver_*`）。只有 `motion_*`（10）、`pipe_*`（7）、`gui_*`（4）是**有意不做**的，原因写在 `help` 里（需要真实骨架 / 已被带租约的 `rt_cmd` 覆盖 / 不做交互式视口）。调用任何未实现 op 都会明确返回 `NOT_IMPLEMENTED` 并附原因，而不是假装成功。

## 与上游 `dsh-blender-plugin` 的关系

两者工具面一致（同样 15 个工具、同样的 `rt_*` 语义），可以并存但**不要同时启用**：同时注册会得到两套前缀（`blender_*` 与 `blender_*`），模型容易混用。切换时在 profile 里把其中一个 `disabled: true`。

## 排查

- 启动日志：`logs/startup.log`（面板与控制台的"日志"按钮读的就是它）。
- `/dsh-blender-amx-version`：确认适配层是否加载、许可模式、路由是否注册成功。
- `npm run doctor`、`npm run addon:selftest`：分别在宿主机和 Blender 里自检通道。
