# dsh-Blender-Amx · 无头 Blender 控制引擎 — 中文介绍

## 1. 它是什么
这是一个用于 DeepSeek Harness 的 Blender 控制插件。它通过 blender_* 工具、无头 worker、作业账本和授权契约层，让 Agent 在后台驱动 Blender 完成操作。

## 2. 主要功能
1. 提供 15 个 blender_* 工具，覆盖 Blender 场景与作业操作。
2. 使用无头 worker 执行任务，并用作业账本记录状态。
3. 内含适配器、核心、技能、工具、语言资源与文档。
4. 通过工具调用或 /amx 控制台操作，不提供 DSH 侧栏界面。

## 3. 环境与依赖
DSH 适配器需要 Node.js ≥ 20。Blender（bpy）是可选的外部宿主，由包内 addon/ops 使用；适配器本身不要求第三方 npm 依赖。

## 4. 安装
将 ZIP 发布包解压到本地插件目录，并通过 DSH 插件工具加载启用。确认本机 Blender 可执行环境已正确配置；本版本安装包版本为 2.2.1。

## 5. 使用方式
在 DSH 会话中调用 blender_* 工具提交作业，或通过 /amx 控制台查看与管理任务。完整参数、技能和契约说明见包内 README、docs/ 与 license 文档。

## 6. 发布包与校验
当前发布版本为 **2.2.1**。发布文件包括 `dsh-blender-amx-2.2.1.zip`、SHA-256 校验文件和构建元数据；可在仓库的 `releases/` 目录及本版本 GitHub Release 附件中获取。下载后请核对校验值。

## 7. 兼容性与边界
Blender 与相关外部执行环境不由插件安装包提供；未安装或未配置 Blender 时，无头作业无法完成。本次更新不改变控制接口与功能行为。
