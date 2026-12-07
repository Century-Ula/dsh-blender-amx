# dsh-Blender-Amx 2.1.0 — 技术迭代发布说明

2.1.0 是 2.0.0（更名 + 去 DSH 侧栏 UI）之后的能力版：契约层从 **70/217** 扩到
**196/217 op**，33 个 family 里 30 族满覆盖；工具面仍然是 15 个 `blender_*`，
新能力一律通过 `blender_rt_plan` 检索执行，不新增工具、不恢复任何侧栏面板。

## 1. 本版做了什么

| 批次 | family（op 数） | 关键点 |
| --- | --- | --- |
| P6.1 | `img_*` 11 | 参考图测量：digest/scan/probe/measure/calib/crop/rectify/annotate/diff。**没有标尺就返回像素**（`unit:"px"`、`scale:null`），缺 `realLength` 直接 `BAD_ARGS` |
| P6.2 | `qc_*` 16 · `visualreport_*` 3 · `face_*` 4 · `montage_*` 2 · `qc_render_*` 3 | 同机位同参数对比（ssim/psnr/rmse/meanAbsDiff/edgeIoU/maskIoU/profile），平移-旋转对齐搜索，21 例内部自检；渲染视图只在真实渲染成功时写 PNG |
| P6.3 | `sweep_*` 4 · `shapesolve_*` 3 · `vehicle_*` 10 | 参数曲面与整车：同 spec ⇒ 同 `specHash` 与同批顶点；整车 spec→base/sections/regions/panels/loft/fit/package |
| P6.4 | `contract_*` 19 · `assembly_*` 8 · `clearance_*` 3 | OBB + SAT 干涉分类与穿透深度；分件扫描 id 与文件顺序无关，`repair` 对干净网格是不动点，`gate` 拒绝过期 manifest |
| P6.5 | `blockout_*` 7 | 声明式 parts → OBJ/GLB/sidecar → 正交/透视参考图 + 转台 MP4（真实 `blender -b`） |
| P6.6 | `eval_*` 3 · `calib_*` 3 | 7 个缺陷注入用例的检出率/漏检/误报；`unitPerPx = realLength / lengthPx` 并持久化 |
| P6.7 | `print_*` 5 · `ext_*` 2 · `render_guard_*` 5 | 壁厚/悬垂/自交（精确三角求交定论）；GLB/glTF 一致性校验；渲染守卫 install/state/wait/reset |
| P6.8 | `human_*` 6 | T-pose 人体白模与量测（spec 与网格两路给数） |

同时修掉的真实缺陷：

- `adapter/console.mjs` 内嵌页面硬编码 `var API = '/dsh-blender-amx/api'`，与
  `adapter/api.mjs` 的 `API_PREFIX = '/amx/api'` 不一致 → 控制台 404。现统一取 `API_PREFIX`。
- `core/index.mjs` 构造器用 `{...config, ...options}` 合并，adapter/CLI 无条件传
  `undefined` 会抹掉配置文件里的 `host/port/token/blenderExe/logDir`。现先滤掉 `undefined`。
- `launchTimeoutMs` 三处默认值不一（60000 / 90000 / 120000），统一为 **120000**。
- `print_report` 的闭合立方体被 AABB 面对代理误报 `SELF_INTERSECTION_PROXY`；
  改为 AABB 候选 + 精确三角求交，只在 `proven` 时报 `SELF_INTERSECTION`。
- `assembly_repair` 的法线翻转奇偶性写反，导致正确绕向的闭合网格被判“不闭合”。
- `audit_gate` 在 `parts` 快捷路径丢掉已声明的 findings，会忘掉 `EXPORT_UNVERIFIED`。
- `ext_gltf_validate` 把“JSON 块本来就 4 字节对齐”误报为“没有空格填充”。

## 2. 有意不做（不是没做完）

| family | 原因（`blender_rt_plan {op:"help"}` 可读到同一段话） |
| --- | --- |
| `motion_*`（10） | 需要真实 Blender 骨架（骨骼层级 + 顶点权重）与实时视口；从静态网格推关节会给出自信的错误数据 |
| `pipe_*`（7） | 裸 IPC 通道已被带租约的 `rt_cmd` / `rt_do` 端到端覆盖，第二条无租约入口故意不做 |
| `gui_*`（4） | 会驱动交互式视口，本契约层不做，也绝不伪造截图 |

其余 21 个 family 全部满覆盖；未实现分支统一返回 `NOT_IMPLEMENTED`，绝不静默成功。

## 3. 验证

```bash
npm test                                   # 七段：core/adapter/plugin/api/rtplan/p3/ops 全绿
python tests/contract_qc.py                # 184 passed / 0 failed / 1 skipped
node tests/ops.test.mjs                    # 5 pass（含 NOT_IMPLEMENTED / UNKNOWN_OP / BAD_ARGS）
blender -b -P addon/amx_addon.py -- --selftest   # add-on 内联自测（需要 Blender）
```

- 唯一的 `skip` 是 `audit_selftest`（需要 bpy），与 2.0.0 行为一致。
- 契约层在**没有 numpy/Pillow** 的 PATH python 3.13 下也能 `import ops`；
  图像相关分支惰性导入，缺库时返回 `NO_IMAGING` 而不是崩溃。
- 本机实测：Blender **5.1.2**；`qc_render_catalog` 报告 CYCLES / BLENDER_WORKBENCH 可用，
  `BLENDER_EEVEE_NEXT` 被该构建拒绝（`BLENDER_EEVEE` 反而被接受），如实上报而不按文档改名。

## 4. 已知近似（读结果时请打折）

- 曲面：自交用 AABB 对做候选 + 精确三角求交定论；框架是固定参考轴而非平行传输；无 G2 混合与布尔。
- 印刷：不是切片器；壁厚是射线采样，悬垂只在 `normal.z < 0` 时按 `tilt` 判定。
- 装配：包络只支持 OBB，曲面件可能误报接触；穿透轴取 SAT 最小重叠候选。
- 渲染：`qc_render_views` 的取景是 bbox 拟合，恒带 `approximate:true`；`BLENDER_EEVEE` 在无 GL
  上下文的无头环境仍会 `NOT_IMPLEMENTED`。
- 人体/整车：盒体/圆柱白模，无材质、UV、绑定；轮拱是区域标注而非布尔开孔。

## 5. 升级步骤

```bash
cd C:/Users/<you>/.dsh/profiles/desktop
# package.json: "dsh-blender-amx": "link:C:/SSP/E/dsh-blender-amx"，bundles 里保留 "dsh-blender-amx"
pnpm install
# 重启 DSH（让新版本与“无侧栏 UI”生效）
```

> 2.0.0 起不再提供 DSH 侧栏面板与设置表单；人工入口是 `<DSH 端口>/amx` 控制台页，
> 版本探针 `<DSH 端口>/amx-version`，API 前缀 `/amx/api/*`。

## 6. 兼容性

- 状态目录 `~/.dsh/dsh-blender-amx`（首次使用时从旧的 `~/.dsh/blendercore` **复制**）。
- 环境变量前缀 `AMX_*`，`BLENDERCORE_*` 只读回退；配置文件主名 `dsh-blender-amx.config.json`，
  旧的 `blendercore.config.json` 仍可读。
- 与上游 `dsh-blender-plugin` 的 15 个工具同名，**不要同时启用**（工具名冲突）。
