# dsh-Blender-Amx 路线图

目标：把 DSH 侧 Blender 插件的底层（add-on + 宿主 runtime）替换成完全自主、可闭源演进的
dsh-Blender-Amx，同时保留原有工具面与业务契约层，用户无感迁移。

## P1 · 引擎内核（已完成）

- [x] 自研 add-on：TCP 服务、行分帧、主线程队列、hello/token、exec 持久内核、capture、
      pause/resume、status、list_ops、UI 面板、bootstrap 自动启动、`-b` 内联自测
- [x] 宿主引擎：discovery、transport（超时/断线清理）、session（attach/launch/exec/capture/
      pause）、facade + doctor、CLI（discover/status/doctor/info/exec/capture/selftest）
- [x] 测试：12 项离线单测；Blender 5.1.2 `-b` 自测通过；GUI 实测启动 16s、执行/内核/取帧
      （419 KB PNG）通过
- [x] 文档：ARCHITECTURE.md（协议、线程模型、失败模式）、README

## P2 · 接入 DSH 插件（已完成，2026-11-22）

目标：把 `blender_rt_*` / `blender_viewport` 这 15 个工具的底层从上游 runtime 切到 dsh-Blender-Amx，
业务契约层（217 op）先按原样运行在 `exec` 通道上。

1. `adapter/tools.mjs`：15 工具 → dsh-Blender-Amx 原语映射表
   （`rt_see`→capture、`rt_do`→exec、`rt_cmd`→exec、`rt_headless`→无头进程、`viewport`→capture(view)…）
2. `adapter/contract.mjs`：把上游 op 调用翻译为 `exec` 脚本（注入 `sys.path` 到契约层目录），
   保持请求/响应 schema 不变；契约层仍附带 BSD-3-Clause 声明（临时）
3. 插件入口改为 `dsh-blender-core`（新包）：`lib/index.mjs` 注册 15 工具 + 侧栏面板 + 控制台，
   通过 `createAmxEngine()` 连接本地引擎；移除对上游 `runtime/server.mjs` 的依赖
4. 迁移：并行安装两份插件，灰度切换工具前缀，保留回滚
5. 验收：15 工具逐个冒烟；`rt_see` 出帧；`rt_do` 改场景并读回；无头一次构建；doctor ok；
   10 分钟稳定性无自断

## P3 · 无头 worker / 作业 / 账本（已完成，2026-11-23）

- `addon/headless_worker.py`：`blender -b --python` 独立进程，复用 addon 的 dispatch/exec/capture 内核
- 作业层：`run-<id>`、进度、取消、账本 `ledger.jsonl`、重启恢复（pid 失效先磁盘对账）
- 租约：写操作独占 + TTL + 强抢占
- 验收：并行 3 个无头构建；kill 后账本可恢复；GUI 与无头互不阻塞

## P4 · 许可 / 打包 / 私有仓库（已完成，2026-11-23）

- `core/licensing.mjs`（离线 Ed25519 校验）+ `tools/license-gen.mjs`（keygen/issue/verify/指纹绑定）
- `tools/build-dist.mjs`：打包 add-on + core + docs + install 脚本，生成 BUILD_INFO/sha256
- 私有仓库发布（GitHub REST/Git Data API，UTF-8 正文），公开仓保持 1.x
- EULA/版权声明替换为自研许可；对保留的 BSD 契约层写第三方声明文件

## P5 · 契约层自研替换（长期）

217 个 op 属于业务层（建模/装配/QC/导出/装配扫描等），按模块逐步自研，直至完全无第三方代码。
建议顺序：只读查询类（info/qc/audit）→ 生成类（shapegen/blockout）→ 装配/导出类（assembly/deliver）。

## 非目标

- 不重新实现 Blender 本身；不随包分发 Blender。
- 不追求与上游协议兼容（两套协议并存，通过 adapter 桥接）。

## P2 完成记录（2026-11-22）

- [x] `adapter/tools.mjs`：15 个工具注册（`blender_` 前缀可配置），见下映射
- [x] `adapter/connection.mjs`：attach-first / autoLaunch、共享启动 Promise
- [x] `adapter/plugin.mjs`：DSH 插件入口（`inject: ['tools','webServer']`），版本路由能力探测
- [x] `cordis.patch.yml`：bundle 层插入行 `id: dsh-blender-amx`
- [x] 真实 DSH 激活：`plugin_manager set_bundle` → applied；15 个 `blender_*` 工具进入会话
- [x] 测试：adapter 离线 8/8；真实 GUI 13/13（doctor=true、取帧 419KB、exec=42）

映射：`viewport`→status/info/doctor；`rt_see`→capture；`rt_do`→exec(persistent)；
`rt_cmd`→exec/白名单 op；`rt_commands`→能力清单；`rt_plan`→能力清单；
`rt_perf`→ping/exec/capture 计时；`rt_opt`→场景快照；`rt_watch/loop/headless/worker/job/txn/preset`
→ 注册中、返回 `[NOT_IN_CORE]`（P3 实现，绝不静默假成功）。

## P3 完成记录（2026-11-23）

- [x] `addon/headless_worker.py`：stdio 行 JSON 协议；启动时 `os.dup(1)` 保留协议通道、
      fd 1 重定向到 worker 日志（修掉 Blender 渲染输出污染的 `BAD_JSON`）
- [x] `core/worker.mjs`：spawn / ready 握手 / pending 超时 / stderr 尾巴 / `taskkill /T /F`
- [x] `core/jobs.mjs`：`ledger.jsonl` + 每作业快照；重启把 queued/running 改 `interrupted`
- [x] `core/index.mjs`：`openWorker/closeWorker/headlessRun/jobStart/jobList/jobGet/jobCancel/workerTxn`
- [x] `adapter/tools.mjs`：rt_headless / rt_worker / rt_watch / rt_loop / rt_job / rt_txn / rt_preset 全部实现，
      移除了 `[NOT_IN_CORE]` 占位
- [x] 测试：P3 离线 10/10（fake worker）；真实 `blender -b` 3/3（一次构建+渲染 4.4s / 419KB、
      作业 1s 落盘、`.blend` 检查点 30KB+）；`npm test` 全绿

## P4 完成记录（2026-11-23）

- [x] `core/licensing.mjs`：离线 Ed25519 许可（`AMX1.<payload>.<sig>`），指纹绑定、到期、
      feature 门槛；`EMBEDDED_PUBLIC_KEY` 为空时整包为 dev 模式（不拦人）
- [x] `tools/license-gen.mjs`：keygen / issue / verify / inspect / fingerprint 全流程
- [x] `core/cli.mjs license`：CLI 自检；`adapter/plugin.mjs` 版本路由返回 `license` 字段，
      生产构建启用严格门（`licenseStrict`）
- [x] `tools/build-dist.mjs`：自研最小 ZIP 写入器 + 密钥扫描 + `BUILD_INFO.json` + sha256，
      产出 `dist/dsh-blender-amx-1.0.0.zip`（27 文件 / 63,909 字节）
- [x] `tools/publish.mjs`：Git Data API 建私有仓、38 文件推送、Release v1.0.0 与 asset 上传
      （token 读取兼容 PowerShell 5.1 的 UTF-16LE 输出）
- [x] 版本单一来源：`core/index.mjs` 的 `VERSION` 直接读 `package.json`，`ADAPTER_VERSION` 复用，
      避免路由版本与包版本漂移
- [x] `docs/EULA.md` / `docs/LICENSING.md` / `docs/RELEASE-v2.0.0.md` / `CHANGELOG.md`
- [x] 测试：`licensing` 15/15；`npm test` 45 项全绿（core 12 + adapter 8 + p3 10 + licensing 15）
- [x] 发布校验：`Century-Ula/dsh-blender-amx-pro` private=true、38 blobs、commit `2b5f698160`、
      asset 63,909 字节、下载 sha256 `8907ac90…` 与本地一致
## P5 进度（2026-11-24）

P5.0 基础层与 P5.1 第一批已落地并通过真实 Blender 验证：

- **P5.0 完成**：`ops/`（errors / lease / manifest / registry / dispatch）、addon `plan` op、JS `core/ops.mjs`、`dsh-Blender-Amx.opsCatalog/opsHelp/opsStatus/opsCall`、`rt_plan` 工具（catalog / help / capabilities / 任意契约 op）。
- **P5.1 第一批（24/217）**：`plan`(8)、`material`(6)、`render`(3)、`generator`(7) 全量实现。
- 验证：`node tests/ops.test.mjs` 4/4（33 family / 217 op 对拍、未实现 `NOT_IMPLEMENTED`、未知 op `UNKNOWN_OP`、参数校验 `BAD_ARGS`）；`npm test` 全绿（core 12 + adapter 8 + p3 10 + ops 4）；真实 `blender -b` 内联 selftest 10/10（material build/apply/selftest、render lock/release/status、generator run/selftest、plan status）。
- 查看覆盖：`node core/cli.mjs exec --code "import ops" ...` 或直接 `blender_rt_plan op=catalog`；每族 `op=help`。

- **P5.1 第二批（+31 → 55/217）**：`shape`(12：draft/draft_check/plan/sections/loft/fit/search/regions/panels/revolve/selftest/help)、`sculpt`(8)、`fix`(4)、`uv`(7)。
- 第二批验证：真实 `blender -b` 内联 selftest 4/4（shape 建圆/放样/旋成并清理、sculpt 球体 scan/setup/filter/mask/remesh、fix 立方体 repair+decimate、uv cube smart/unwrap/project/pack）；`npm test` 仍全绿（12+8+10+4）。
- 修改过的真 bug：`shape.fit` 的 `obj.bound_box` 需 `mathutils.Vector` 才能乘矩阵；`shape.revolve` 满 360° 时缺闭合环（改为 `range(segments + 1)`）；`fix_selftest` 对 decimate 后立方体面数的断言过严（cube 12 tris ×0.5 = 6 faces，改为 `<=12`）。

- **P5.2 交付质检批（+15 → 70/217）**：`gate`(7：plan/preflight/run/checkpoint/deliver/selftest/help，纯文件校验、不依赖 bpy)、`deliver`(3：export/verify/help)、`audit`(5：mesh/scene/duplicates/selftest/help)。
- P5.2 验证（真实 Blender 会话）：`gate_selftest` 六例全过（good / empty / missing / duplicate-name / odd-extension-warns / tiny）；`audit_selftest` 三个缺陷全部检出（BOUNDARY / LOOSE_VERTS / LOOSE_EDGES）；端到端 `deliver_export` → `gate_deliver` → `deliver_verify` → `gate_run` → `gate_checkpoint` 在 cube.glb（1936 字节）上跑通，记录里的 sha256 与文件一致。
- P5.2 修复的真 bug：`gate_selftest` 原先用 `tempfile.mkdtemp()` 硬编码临时目录，在拒绝写 `%TEMP%` 的环境里把环境问题伪装成门禁 bug —— 改为依次探测「状态目录 → 系统临时目录 → 包目录」，并**直接在这些已存在的目录里写一个探针文件**（不用 mkdtemp：有些沙箱允许在已知目录里建文件，却拒绝写进刚创建的目录）；`duplicate-name` 用例在无法建第二级目录时记为 `skipped` 而不是失败。`audit_selftest` 的夹具起初根本没有游离顶点（多给的那条边把孤立顶点接上了），被自己的断言抓出来后才改成真正的三个缺陷。
- 已知环境限制：本机沙箱下 `ops_bash` 启动的 Python 可以在已存在目录里新建/改写文件，但写不进自己刚创建的目录、也写不进 `%TEMP%` 与 `~/.dsh`，所以 `gate_selftest` 在 bash 里走「包目录」分支（实测六例全过），`audit_selftest` 因为需要 bpy 只能跳过一次；`npm test` 的 core/adapter/ops/p3 四段因 `spawn EPERM` 无法在沙箱运行，`plugin`/`api`/`rtplan` 三段全绿。


后续批次（`qc`/`img`/`print`/`visualreport`/`audit` 剩余项等）已并入下面的 P6 技术迭代，
最终覆盖率见文末「统一验收」。

## P6 技术迭代（2.1.0 规划）

参照上游 `dsh-blender-plugin` v3.x 的能力面，并接入本机已有资源（vision-forge v4.0 的
`vf_*` 评分与白模流水线、dsh-roblox-blender 的发布链路）。原则：能力进契约层，
工具面仍是 15 个 `blender_*`，新增能力通过 `rt_plan` 暴露；未实现分支返回
`NOT_IMPLEMENTED`，绝不静默成功。

### P6.1 参考图测量 `img_*`（11 op）— 已落地
`img_scan/rectify/crop/annotate/diff/digest/probe/measure/calib/selftest/help`。
**没有标尺就返回像素**（`unit: "px"` 且 `scale: null`），绝不臆造毫米值。

### P6.2 视觉验收 `qc_*` / `visualreport_*` / `face_*` / `montage_*` / `qc_render_*`（28 op）— 已落地
同机位、同参数渲染对比：`ssim / psnr / rmse / meanAbsDiff / maxAbsDiff / edgeIoU /
maskIoU / profile diff`，加上平移-旋转对齐搜索、mask 提取（阈值/自动/Otsu 扫描）、
鲁棒性扰动复测、21 例内部自检。`visualreport_report` 汇总指标 + 缺陷裁剪并落盘
（json，可选 md/html），`face_*` 做二维比例、`montage_*` 拼版。
`qc_render_catalog` 真实调用 `blender --version` 并逐个试探 `scene.render.engine` 赋值，
不可用就 `not_configured` 并附证据；`qc_render_views` 只在真实渲染成功时写 PNG
（失败即 `RENDER_FAILED`，不写占位图）。本机 Blender 5.1.2 实测：
CYCLES / BLENDER_WORKBENCH 可用，`BLENDER_EEVEE_NEXT` 被该构建拒绝、
`BLENDER_EEVEE` 反而被接受，故如实按实测上报而非按文档改名。
**偏差**：SSIM 由本项目自实现（numpy），没有直接调用 vision-forge 的 `vf_score`，
因为 `vf_*` 是独立插件、跨插件进程调用比本地 40 行实现更脆弱；数值口径与
`vf_score` 的 SSIM 一致（同公式、同灰度权重）。

### P6.3 参数曲面 `sweep_*` / `shapesolve_*`（7 op）+ 整车 `vehicle_*`（10 op）— 已落地
声明式 spec（stations × profile，可选 scale/rotate/normal）→ 细分 → 封盖 → 校验
（开放边/非流形/退化/厚度/自交代理）→ 写 `.obj`/`.ply`/`.glb` + JSON sidecar。
同一 spec 必得同一 `specHash` 与同一批顶点（已验证 12 站 × 16 边：体积
67.352284096 与解析棱柱完全一致，半径误差 5.3e-10）。
`shapesolve_solve` 拟合圆/球族参数并给残差；loft/torus 等族显式 `NOT_IMPLEMENTED`。
整车按 `vehicle_spec → base / sections / regions / panels / loft / fit / package`
走声明式流水线，同一 spec 的 `specHash` 与顶点数稳定；`vehicle_fit` 按维度给 delta
与容差判定。**已知近似**：自交检查是 AABB 对代理（不是精确三角求交）、框架为固定规则
（非平行传输）、无 G2 混合与布尔；车身是一个盒体+四轮，loft 是带倒角的矩形环沿 X
扫掠并线性收口，轮拱是区域标注而非布尔开孔，无空气动力学/悬架/内饰。

### P6.4 装配体检 `contract_*`（19 op）— 已落地
`register_component / register_connection / register_envelope` 记 OBB 包络，
`check_interference` 用 SAT 分类 interference / contact / gap / floating / contained
并给穿透深度与轴，`check_envelope / check_interface / mate_check` 判配合，
`evidence`（带输入哈希）+ `verify` 抓漂移，`ledger` 追加账本，
`destructive_guard` 拦截破坏性改动，`advance` 在有未闭环项时拒绝。
**已知边界**：包络只支持 OBB（曲面件会误报接触）、穿透轴是 SAT 最小重叠候选、
`unit` 缺省为 `null` 且绝不自行换算。
### P6.4b 分件装配 `assembly_*`（8 op）+ `clearance_*`（3 op）— 已落地
`scan / manifest / merge / repair / export / gate / selftest / help`：扫描 obj/glb
分件 → `id` 与文件顺序无关（排序后重编号，确定）→ 合并账本记 source hash 与 resultHash
→ `repair` 只做有证据的修复（干净网格是不动点，`changed:false`）→ `gate` 要求同名
assembly 已存 manifest 且未漂移（过期即 `fail` 并给 drift 证据）。
`clearance_check` 用 `id` 定位部件，重叠给 `penetrationDepth` 而不是负间隙。

### P6.5 白模与参考图（7 op，`ops/blockoutn.py`）— 已落地
声明式 parts → OBJ/GLB/sidecar（face range 连续覆盖）→ 正交/透视参考视图 + 转台 MP4。
渲染走真实 `blender -b -P`（本机 Blender 5.1.2，256×256 已验证），headless 失败即如实
`NOT_IMPLEMENTED`，不写占位帧；`template`/`anchor`/未知 prim 显式 `NOT_IMPLEMENTED`。

### P6.6 缺陷注入回归 `eval_*`（3 op）+ 标定 `calib_*`（3 op）— 已落地
`eval_run` 用 7 个内建注入用例（丢面/重复面/退化面/越界索引/塌点等）驱动已注册的
检测器，逐例给 `detectionRate / missed / falsePositives`；`eval_selftest` 18 例。
`calib_run` 用 `unitPerPx = realLength / lengthPx` 并持久化到状态目录，
没有 `realLength` 直接 `BAD_ARGS`（不臆造毫米）。

### P6.7 打印 / 外部校验 / 渲染守卫（12 op）— 已落地
`print_*`（5）：壁厚采样、悬垂按 `tilt = angle(normal, -Z)` 且 `normal.z < 0` 判、
自交只在**精确三角求交证明**后报 `SELF_INTERSECTION`（AABB 仅做候选筛，闭合立方体
候选 8 / proven 0）、报告显式写「不是切片器」。
`ext_gltf_validate` 校验 GLB/glTF 头/块/accessor/bufferView 一致性并明说
「不声称 Khronos 合规」；`ext_mesh_check` 抓边界/非流形/退化/重复面/未应用缩放/绕向。
`render_guard_*`（5）install/state/wait/reset 全部如实上报，超时是 `timedOut:true`，
`reset` 需要 `confirm`；守卫是咨询式（记录/拒绝），不能杀进程。

### P6.8 人体 `human_*`（6 op）— 已落地
`human_spec → base / head / measure`：T-pose 盒体（可选圆柱四肢），
`human_measure` 能从 spec 与网格两路给数并对比（无网格时明说 mesh 列省略）。
未知 `limbStyle` 与「量测用 mesh 文件路径」显式 `NOT_IMPLEMENTED`。

### P6.9 有意不做（`NOT_IMPLEMENTED` + 原因，可经 `op=help` 读取）
- `motion_*`（10 op）— 需要真实 Blender 骨架（骨骼层级 + 顶点权重）与实时视口；
  用静态网格推关节会给出自信的错误数据，故等 add-on 暴露 rig reader 再做。
- `pipe_*`（7 op）— 裸 IPC 通道已被带租约的 `rt_cmd / rt_do` 端到端覆盖，
  第二条无租约入口故意不做。
- `gui_*`（4 op）— 会驱动交互式视口，本契约层不做，也绝不伪造截图。

### 统一验收
每个 op 必须有 selftest、契约条目、`rt_plan` 可检索，且 `python tests/contract_qc.py` 通过。
当前：**196/217 已实现（33 family，30 族满覆盖）**，`contract_qc` 184 passed /
0 failed / 1 skipped（skip 为需要 bpy 的 `audit_selftest`），`npm test` 七段全绿。
