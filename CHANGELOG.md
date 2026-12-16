# Changelog

dsh-Blender-Amx follows a simple release cadence; each release is a closed-source
build distributed from the private repository. Entries before 2.0.0 predate the
rename and are kept verbatim under their original name.

## [2.2.1] - 2026-12-16

- 发布维护：升级版本并发布包含适配器、核心、技能、工具与文档的校验包；功能逻辑不变。
- English: Release maintenance: version bump and a verified archive containing adapter, core, skills, tools and documentation; no functional changes.

## [2.2.0] — 2026-12-14

创作能力迭代，工具面与命令面不变（仍是 15 个 `blender_*`，未新增/改名命令、路径或默认数值）。

### 已落地
- `ops/material.py`：PBR 贴图槽（`baseColor` / `metallic` / `roughness` / `normal` / `ao`），
  按槽位设置色彩空间与插值并接线到材质节点；仍为纯声明式实现，不依赖 bpy。
- `ops/uv.py`：新增 `_newell_2d` 与 `_texel_density`，输出 UV 纹素密度统计。
- `ops/audit.py`：新增硬表面着色审计，`DEFAULT_SHARP_ANGLE = 30.0`，报告
  `HARD_EDGES_UNBEVELED` / `NO_WEIGHTED_NORMALS`；场景清单按 `manifest` 统计孤立数据块。
- `ops/deliver.py`：导出前置门禁（`strict` / `manifestPath`）阻断
  `NO_MATERIAL` / `NO_FACES` / `UNAPPLIED_TRANSFORM` / `SHARED_MESH`，回执记录 sha256。
- `ops/qc_rendern.py`：支持 `.blend` 直接渲染输入（保留场景自身的材质、世界与灯光），
  并从 `.blend` 读取几何边界（包围盒）。
- 新增 `tests/cases_tank100.py` 回归用例，覆盖上述能力。

## [2.1.0] — 2026-11-28

技术迭代，参照上游 `dsh-blender-plugin` v3.x 的能力面，并把本机已有资源
（vision-forge v4.0 的 `vf_*` 评分/白模流水线、dsh-roblox-blender 的发布链路）
纳入设计半径。原则没变：**能力进契约层，工具面仍是 15 个 `blender_*`**，
新能力通过 `blender_rt_plan` 检索；未实现分支返回 `NOT_IMPLEMENTED`，绝不静默成功。

### 已落地
- `adapter/console.mjs` 不再各自硬编码前缀：内嵌控制台页改用
  `adapter/api.mjs` 导出的 `API_PREFIX`，console 落点与 API 前缀同源。
- `core/index.mjs` 修复配置优先级：构造器先滤掉 `undefined` 的显式选项再与配置文件合并，
  此前 adapter/CLI 无条件传 `undefined` 会把配置文件里的 `host/port/token/blenderExe/logDir`
  全部抹掉。文档 `docs/配置参考.md` §9.1 已同步。
- `launchTimeoutMs` 默认值统一为 `120000`（插件 schema 原为 60000，引擎 doctor 原为
  90000，连接层为 120000，三处不一致）。
- `tests/contract_qc.py` 改为自动发现 `tests/cases_*.py`，各族用例可并行编写；
  共享夹具抽到 `tests/qc_support.py`。
- 新增 `docs/操作教程.md`、`docs/配置参考.md`、`docs/AI-安装提示词.md`、
  `docs/RELEASE-v2.1.0.md`。
- **P6.1 `img_*`（11 op，`ops/img.py`）**：`scan / rectify / crop / annotate / diff /
  digest / probe / measure / calib / selftest / help`，bpy-free，numpy/Pillow 惰性导入。
  铁律：**没有标尺就返回像素**（`unit:"px"`、`scale:null`），只有显式 `calib`
  才换算并回带 `scale.source`；没有 `realLength` 直接 `BAD_ARGS`，不臆造毫米。
- **P6.2 视觉验收（28 op）**：`ops/qc.py`（16）、`ops/visualreport.py`（3）、
  `ops/face.py`（4）、`ops/montage.py`（2）、`ops/qc_rendern.py`（3）。
  同机位对比给 `ssim/psnr/rmse/meanAbsDiff/maxAbsDiff/edgeIoU/maskIoU/profile-diff`
  逐项数值加平移-旋转对齐搜索，不产出臆造的单一「评分」；`qc_self_check` 21 例内部自检。
  `qc_render_catalog` 真的调用 `blender --version` 并逐个试探 `render.engine` 赋值，
  不可用即 `not_configured` 并附证据（本机 Blender 5.1.2：CYCLES / BLENDER_WORKBENCH 可用，
  `BLENDER_EEVEE_NEXT` 被该构建拒绝），`qc_render_views` 只在真实渲染成功时写 PNG，
  失败即 `RENDER_FAILED`，不写占位图。
- **P6.3 参数曲面（17 op）**：`ops/sweepn.py`（4）、`ops/shapesolven.py`（3）、
  `ops/vehiclen.py`（10）。同一 spec ⇒ 同一 `specHash` 与同一批顶点
  （12 站 × 16 边体积 `67.352284096` 与解析棱柱一致，半径误差 `5.3e-10`）；
  整车按 `spec → base/sections/regions/panels/loft/fit/package` 走声明式流水线。
- **P6.4 装配（30 op）**：`ops/contractn.py`（19）、`ops/assemblyn.py`（8）、
  `ops/clearancen.py`（3）。OBB 包络 + SAT 干涉分类
  （interference/contact/gap/floating/contained）+ 穿透深度与轴；分件扫描 id 与文件顺序
  无关（排序后重编号），`repair` 在干净网格上是不动点，`gate` 会拒绝过期 manifest。
- **P6.5 白模与参考图（7 op，`ops/blockoutn.py`）**：声明式 parts → OBJ/GLB/sidecar →
  正交/透视参考视图 + 转台 MP4，渲染走真实 `blender -b -P`（本机 5.1.2 已验证 256×256）。
- **P6.6 缺陷注入与标定（6 op）**：`ops/evaln.py`（3，7 个内建注入用例，检出率/漏检/
  误报逐项给数）、`ops/calibn.py`（3，`unitPerPx = realLength / lengthPx` 并持久化）。
- **P6.7 打印与外部校验（12 op）**：`ops/printn.py`（5）、`ops/extn.py`（2）、
  `ops/render_guardn.py`（5）。打印判定只在**证明**自交时报 `SELF_INTERSECTION`
  （AABB 代理只做候选筛，精确三角求交定论）；`ext_gltf_validate` 校验 GLB/glTF 的
  头/块/accessor/bufferView 一致性并明说「不声称 Khronos 合规」；渲染守卫的
  install/state/wait/reset 全部如实上报，宽限超时是 `timedOut:true` 而不是成功。
- **P6.8 人体与整车（16 op）**：`ops/humann.py`（6，T-pose 盒体/圆柱，量测可从 spec 与网格
  两路给数并对比）、`ops/vehiclen.py` 见 P6.3。
- 契约覆盖率 70/217 → **196/217（33 family，30 族满覆盖）**；
  `tests/contract_qc.py` **184 passed / 0 failed / 1 skipped**（skip 为需要 bpy 的
  `audit_selftest`），`npm test` 七段全绿。

### 有意未实现（已在 `op=help` 与 `docs/ROADMAP.md` 写明原因）
- `motion_*`（10）：需要真实骨架与顶点权重，静态网格推关节会给出自信的错误数据。
- `pipe_*`（7）：裸 IPC 通道已被带租约的 `rt_cmd/rt_do` 覆盖，第二条无租约通道故意不做。
- `gui_*`（4）：会驱动交互式视口，本契约层不做，也绝不伪造截图。

## [2.0.0] — 2026-11-27

更名 + 去 UI：BlenderCore 改名为 dsh-Blender-Amx，并**移除 DSH 侧栏面板**。
工具面不变（15 个 `blender_*`），人工入口收敛到独立控制台页。

### Rename
- 包名 `dsh-blender-amx`；品牌 `dsh-Blender-Amx`；add-on 文件 `addon/amx_addon.py`；
  技能目录 `skills/amx-modeling`。
- 状态目录迁移到 `~/.dsh/dsh-blender-amx`，旧的 `~/.dsh/blendercore` 首次使用时
  **复制**而非移动（旧目录保持可读，回滚不丢数据）。
- 环境变量前缀 `AMX_*`，保留 `BLENDERCORE_*` 只读回退；配置文件主名
  `dsh-blender-amx.config.json`，旧的 `blendercore.config.json` 仍被读取。
  `core/brand.mjs` 集中承载这些兼容映射，是本仓库唯一允许出现旧名的地方。

### Removed (DSH UI)
- `client/index.js`（`sidebar.panellist` 面板与主面板）整份删除；
  `package.json` 去掉 `dsh.client`、`./client` 导出与 `files` 里的 `client`。
  DSH 左侧栏此后不再出现 dsh-Blender-Amx 的任何入口。
- 面板附带的设置表单随之移除；运行期参数改由配置文件 / `AMX_*` 环境变量提供。

### Routes
- 独立控制台 `/amx`（原 `/blendercore`），JSON API `/amx/api/*`，
  健康检查 `/amx-version`。控制台页内的 API 前缀改为引用 `API_PREFIX`，
  不再有第二份硬编码。

## [1.1.0] — 2026-11-27

BlenderCore becomes a first-class DSH plugin rather than only a tool surface:
it now has a client half (sidebar panel), a standalone console page, a settings
schema, and a bundled skill. Nothing was removed; the 15 tools are unchanged.

### Client
- `client/index.js` — sidebar entry (`sidebar.panellist`) and main panel keyed
  `blendercore`: live status, license and skill pills, filterable contract-op
  list with help lookup, op invocation, persistent Python execution, viewport
  capture, log tail. Styled only with `--dsw-alias-*` tokens.
- `dsh.client = { platform: 'web', inject: [] }` plus `./client`, `./icon`,
  `./locale/*.json` exports; `icon.svg` and `locale/{en,zh-CN}.json` added.

### Host
- `adapter/api.mjs` — `/blendercore/api/*` JSON API shared by the panel and the
  console: `status`, `log`, `ops`, `help`, `jobs`, `see`, `run`, `call`,
  `jobs/cancel`; stable `{ok:false, error:{code,message}}` envelopes.
- `adapter/console.mjs` — self-contained `/blendercore` console page (no CDN, no
  build step, light/dark via CSS variables).
- `export const Config` — settings schema for namespace/host/port/token/
  blenderExe/autoLaunch/logDir/licenseKey/licenseStrict. Resolved at runtime
  from a list of candidate module ids and profile roots, and left `undefined`
  when schemastery cannot be found: a static import of a DSH-internal package
  makes the whole plugin vanish when the link goes stale.
- Routes are registered inside `ctx.effect` with per-route error isolation, so a
  duplicate `(kind, path)` on reload cannot take the plugin down.

### Skill
- `skills/blendercore-modeling/SKILL.md` registered through the `skills`
  service (`registerProvider`), async `list`/`get` (the host calls `.then` on
  the return value; a sync provider is silently skipped).

### Contract layer
- New families, all registered against the 217-op catalog: `gate` (7),
  `deliver` (3), `audit` (5) — coverage 55 → 70 of 217.
- `gate_*` is file-based and bpy-free: missing, zero-byte, undersized,
  duplicated-name deliverables fail; `gate_deliver` refuses to record a delivery
  when preflight fails and stores sha256 of what actually shipped.
- `deliver_export` exports through Blender's own operators (glb/gltf/fbx/obj/
  stl/usd) and asserts the file exists afterwards; `deliver_verify` re-checks a
  file later, optionally against a recorded manifest.
- `audit_mesh` reports non-manifold/boundary edges, loose vertices and edges,
  degenerate faces, n-gons and unapplied scale/rotation per object; `audit_scene`
  and `audit_duplicates` cover inventory and shared datablocks.

### Fixed
- `bc_rt_plan` inverted its engine guard: `requireCore()` returns `null` when the
  engine is attached and an error block when it is not, and the tool tested the
  result the wrong way round. Every `catalog` / `help` / op call therefore
  answered `contractLayer: unavailable (BlenderCore engine not attached)` while
  the engine *was* attached, which made the entire 217-op contract unreachable
  from the tool surface. Routed through the same `const missing = requireCore(...)`
  pattern as the other tools, with `tests/rtplan.test.mjs` pinning that catalog,
  help and op calls reach the core and that a genuinely missing core still
  reports `NOT_AVAILABLE`.
- `gate_selftest` created its fixtures with `tempfile.mkdtemp()` and reported the
  resulting `PermissionError` as a gate failure. It now probes a list of existing
  directories (state dir → OS temp → package) by writing a plain probe file
  instead of a fresh directory — sandboxes routinely allow new files next to
  known ones but deny everything inside a directory the process just created —
  and records `duplicate-name` as skipped when a second directory cannot be
  created.
- `audit_selftest`'s fixture had no loose vertex at all: the extra edge happened
  to connect the isolated vertex, so `LOOSE_VERTS` could never be observed. The
  fixture is now one triangle face + one loose edge + one isolated vertex, and
  the assertion demands all three codes.

## [1.0.0] — 2026-11-23

First commercial release of the original BlenderCore engine.

### Engine
- Original add-on protocol v1 over TCP: newline-delimited JSON
  `{v,id,op,args}` → `{v,id,ok,result|error}`, versioned and independent from
  any third-party Blender bridge.
- Main-thread command drain via `bpy.app.timers`; socket threads never touch
  `bpy` state.
- Persistent Python kernel for `exec`, stdout/stderr capture, `EXEC_ERROR`
  envelopes with tracebacks, pause/resume gate, scene snapshot, window
  screenshot with render fallback.
- Blender discovery across Windows/macOS/Linux install roots, explicit
  `BLENDERCORE_BLENDER` / config file override, version probing.
- Session layer with launch/attach, handshake, tools wait, restart and
  kill-tree cleanup.

### Headless
- `blender -b` worker with the same protocol surface as the GUI add-on.
- Blender's C-level render progress is redirected away from the protocol
  channel (`os.dup(1)` guard), so frames and JSON never interleave.
- Durable job ledger: queued/running jobs become `interrupted` after an engine
  restart (`ENGINE_RESTARTED`) instead of vanishing.
- `.blend` transaction checkpoints (save/open).

### DSH integration
- 15 tools: `viewport`, `rt_see/do/cmd/commands/plan/perf/opt/headless/worker/
  watch/loop/job/txn/preset`, all mapped onto engine primitives.
- `bc_` namespace by default so BlenderCore can run beside other Blender
  plugins.
- `/blendercore-version` health route with engine, adapter, namespace and
  licence state; web-server API shape is probed at runtime.

### Licensing
- Offline Ed25519 licence tokens (`BC1.<payload>.<signature>`) with customer,
  plan, expiry, feature and machine-binding claims.
- Dev builds (no embedded public key) behave as unlicensed-but-functional for
  local development; production builds embed the public key and gate startup
  with `licenseStrict`.
- `tools/license-gen.mjs` for key generation, issuing, verification and
  inspection.

## [0.1.0] — 2026-11-22

Internal prototype: add-on, session layer, adapter, headless worker, jobs.
