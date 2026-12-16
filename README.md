# dsh-Blender-Amx（2.2.1）

> DSH 的无头 Blender 控制引擎：15 个 `blender_*` 工具、无头 worker、作业账本与授权契约层。

## 功能说明

dsh-Blender-Amx 让你在 DSH 里直接驱动本机 Blender：发现安装位置（`discover`）、检查连接（`status`）、体检环境（`doctor`）、执行 Python（`exec --code` / `exec --file`）、截图或渲染（`capture --out`）、跑契约自检（`selftest`）与校验授权（`license`）。对外只暴露 **15 个 `blender_*` 工具**，前缀由 `namespace` 决定；未实现的能力返回 `NOT_IMPLEMENTED`，不会静默成功。插件没有侧栏 UI，界面就是工具调用与 `/amx` 控制台。2.1.0 修掉了一个隐蔽问题：adapter/CLI 无条件传 `undefined` 会把配置文件里的 `host/port/token/blenderExe/logDir` 全部抹掉；同时把 `launchTimeoutMs` 三处不一致的默认值统一为 `120000`。

## 安装方式

要求 **Node.js ≥ 20** 与**本机 Blender**（无 Blender 时 CLI 仍可跑，但 `doctor --json` 会返回 `ok:false` 并以 exit 1 结束）。步骤：

1. 把 `addon/` 装进 Blender 的插件目录（或按 `node core/cli.mjs selftest` 的提示操作）；
2. 用环境变量 `AMX_BLENDER` 指向 `blender.exe`，例如 `set AMX_BLENDER=C:/Program Files/Blender Foundation/Blender 4.2/blender.exe`；
3. 在 DSH profile 里 `link` 本目录并登记 `dsh.profile.bundles`，或并入 `cordis.patch.yml`。

打包产物 `dsh-blender-amx-2.2.0.zip` 是完整的运行产物包（含 `addon`、`adapter`、`core`、`ops`、`skills`、`locale` 与文档），随本仓库 Release 附件发布（下载：https://github.com/Century-Ula/dsh-blender-amx/releases/tag/v2.2.0）；本地副本在 `C:/SSP/E/releases/dsh-blender-amx-2.2.0.zip`。`node tools/build-dist.mjs` 仍保留为旧的精简发布脚本，不用于生成本次资产。

## 使用方法

不依赖 Blender 的最小示例（离线跑契约测试，2 秒内结束）：

```bash
cd dsh-blender-amx
node tests/core.test.mjs
```

本机实测输出：

```text
ℹ pass 12
ℹ fail 0
```

接上 Blender 后再按顺序跑这四条命令：

```bash
node core/cli.mjs discover --json
node core/cli.mjs doctor
node core/cli.mjs exec --code "import bpy; print(bpy.app.version_string)"
node core/cli.mjs capture --out render.png --mode render
```

## 配置项说明

| 配置项 | 默认值 | 说明 |
| --- | --- | --- |
| `namespace` | `blender_` | 注册的工具名前缀，须与 addon 侧一致 |
| `--host` / `--port` | 引擎默认 | 控制台监听地址与端口 |
| `--token` | 无 | 控制台访问令牌 |
| `--blender` | 自动发现 | 指定 Blender 可执行文件，等价于环境变量 `AMX_BLENDER` |
| `--log-dir` | 引擎默认日志目录 | 作业账本与日志落盘位置 |
| `--timeout` | `120000` | 单次调用超时（毫秒），即 `launchTimeoutMs` |
| `blenderExe` | 无 | 配置文件里的 Blender 路径，优先级低于命令行 `--blender` |

构造器会先滤掉显式传入的 `undefined` 再与配置文件合并，因此“没传”不会覆盖“配置里写了”。

## 版本与更新记录

- **2.2.0（2026-12-14）**：创作能力迭代——`ops/material.py` 增加 PBR 贴图槽与色彩空间/插值接线；`ops/uv.py` 增加 UV 纹素密度统计；`ops/audit.py` 增加硬表面着色审计（倒角/加权法线）；`ops/deliver.py` 增加导出前置门禁与 sha256 回执；`ops/qc_rendern.py` 支持 `.blend` 直接渲染并读取几何边界；新增 `tests/cases_tank100.py` 回归用例。工具面仍为 15 个 `blender_*`，既有命令、默认数值与技术选型未变。详见 `CHANGELOG.md` 与 `docs/RELEASE-v2.2.0.md`。
- **2.1.0（2026-11-28）**：控制台前缀改由 `adapter/api.mjs` 的 `API_PREFIX` 统一导出；修复配置优先级（`core/index.mjs`）；`launchTimeoutMs` 统一为 `120000`；`tests/contract_qc.py` 改为自动发现 `tests/cases_*.py`；`docs/配置参考.md` §9.1 同步。
- **2.0.0**：更名为 dsh-Blender-Amx，改为 clean-room 引擎 + 授权契约层，历史条目按原名保留。
- 完整记录见 `CHANGELOG.md`；旧版说明全文保留在 `docs/README.full.md`。
