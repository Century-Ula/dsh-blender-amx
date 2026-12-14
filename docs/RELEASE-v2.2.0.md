# dsh-Blender-Amx 2.2.0 — 创作能力迭代发布说明

2.2.0 是基于 2.1.0 的创作能力迭代版：围绕 Blender 资产制作链路补强材质、UV、硬表面着色审计、导出前置门禁与渲染质检五个 `ops` 模块，并加入对应回归用例。工具面保持 **15 个 `blender_*`**，既有命令、路径、默认数值与技术选型不变，不新增侧栏 UI。

## 1. 本版做了什么

| 模块 | 关键变化 |
| --- | --- |
| `ops/material.py` | PBR 贴图槽 `baseColor` / `metallic` / `roughness` / `normal` / `ao`，按槽位设置色彩空间与插值并接线到材质节点 |
| `ops/uv.py` | 新增 `_newell_2d` 与 `_texel_density`，输出 UV 纹素密度统计 |
| `ops/audit.py` | 硬表面着色审计，`DEFAULT_SHARP_ANGLE = 30.0`，报告 `HARD_EDGES_UNBEVELED` / `NO_WEIGHTED_NORMALS`；场景清单按 `manifest` 统计孤立数据块 |
| `ops/deliver.py` | 导出前置门禁（`strict` / `manifestPath`）阻断 `NO_MATERIAL` / `NO_FACES` / `UNAPPLIED_TRANSFORM` / `SHARED_MESH`，回执记录 sha256 |
| `ops/qc_rendern.py` | 支持 `.blend` 直接渲染输入（保留场景自身的材质、世界与灯光），并从 `.blend` 读取几何边界（包围盒） |
| `tests/cases_tank100.py` | 针对上述能力的新增回归用例（随源码仓库提供，运行产物包不含 `tests/`） |

## 2. 安装包内容

运行产物 `dsh-blender-amx-2.2.0.zip` 为完整可运行树，非旧的精简 dist：

- 入口与元数据：`package.json`、`cordis.patch.yml`、`README.md`、`CHANGELOG.md`、`LICENSE`、`icon.svg`、`BUILD_INFO.json`
- 运行目录：`addon/`、`adapter/`、`core/`、`ops/`、`skills/`、`locale/`、`docs/`
- 工具：仅保留 `tools/license-gen.mjs`
- 不包含：`.git/`、`tests/`、`logs/`、`reports/`、`dist/`、`_tmp/`、`releases/`、`__pycache__/`、`*.pyc`、`*.log`、`*.blend1`、`*.zip` 与任何点开头的隐藏文件；旧版只打 `addon/adapter/core` 的精简包会缺少 `ops` 等目录。

## 3. 验证

```bash
npm test                      # core/adapter/plugin/api/rtplan/p3/ops
python tests/contract_qc.py   # 含 tests/cases_tank100.py
node -e "import('./core/index.mjs').then(m=>console.log(m.VERSION))"   # 2.2.0
```

完整发布验证（打包、版本、解压运行自检、GitHub Release 资产 sha256 复核）记录在发布回执中。

## 4. 兼容性与已知边界

- 运行要求不变：**Node.js ≥ 20**，本机 Blender 可选（无 Blender 时 CLI 仍可运行，`doctor --json` 返回 `ok:false`）。
- 状态目录、环境变量前缀、配置文件主名沿用 2.1.0；工具名与上游 `dsh-blender-plugin` 同名，不要同时启用。
- 本版不新增渲染/建模能力以外的引擎功能，不含授权私钥；`tools/license-gen.mjs` 仅用于离线签发与校验。

## 5. 升级步骤

1. 备份当前安装目录；解压 `dsh-blender-amx-2.2.0.zip` 到新的 `dsh-blender-amx` 目录（或覆盖旧目录，旧 `tests/` 等开发文件保留不影响运行）。
2. 在 DSH profile 里重新 `link` 新目录（沿用 `"dsh-blender-amx": "link:C:/SSP/E/dsh-blender-amx"` 与 `dsh.profile.bundles`）。
3. 重启 DSH，确认版本探针 `<DSH 端口>/amx-version` 返回 `2.2.0`。

> 历史版本说明见 `docs/RELEASE-v2.1.0.md`，本版未改动任何旧版 release 或 tag。
