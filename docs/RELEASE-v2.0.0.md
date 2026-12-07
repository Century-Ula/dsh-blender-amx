# dsh-Blender-Amx 2.0.0

更名 + 去 UI 版本。引擎、add-on 协议、无头与作业能力沿用 1.x，
变化集中在名字、安装形态与人工入口。

## 本版变化

### 1. 更名：BlenderCore → dsh-Blender-Amx

| 项 | 旧 | 新 |
| --- | --- | --- |
| 包名 | `blendercore` | `dsh-blender-amx` |
| 品牌 | `BlenderCore` | `dsh-Blender-Amx` |
| add-on | `addon/blendercore_addon.py` | `addon/amx_addon.py` |
| 技能 | `skills/blendercore-modeling` | `skills/amx-modeling` |
| 状态目录 | `~/.dsh/blendercore` | `~/.dsh/dsh-blender-amx` |
| 环境变量 | `BLENDERCORE_*` | `AMX_*` |
| 配置文件 | `blendercore.config.json` | `dsh-blender-amx.config.json` |
| 控制台 | `/blendercore` | `/amx` |
| API | `/blendercore/api/*` | `/amx/api/*` |
| 健康检查 | `/blendercore-version` | `/amx-version` |

兼容策略（`core/brand.mjs` 集中实现，是本仓库唯一允许出现旧名的地方）：

- 状态目录：首次使用时把 `~/.dsh/blendercore` **复制**到新位置，不移动、不删除，
  回滚只需改回环境变量；
- 环境变量：优先读 `AMX_*`，缺失时回退 `BLENDERCORE_*`；
- 配置文件：主名之外继续读取旧名的 `blendercore.config.json`，只读不写。

### 2. 移除 DSH 侧栏 UI

DSH 左侧栏里的 dsh-Blender-Amx 面板、主面板与设置表单整份删除：

- 删除 `client/index.js`（原 `sidebar.panellist` + 主面板）；
- `package.json` 去掉 `dsh.client` 声明、`./client` 导出与 `files` 中的 `client`；
- 插件装载后**只在会话里提供 15 个 `blender_*` 工具 + `/amx` 控制台页 + 技能**，
  不再向 DSH 注入任何 UI 插槽。

运行期参数改为配置文件 / `AMX_*` 环境变量，示例：

```json
{
  "workDir": "C:\\Users\\<you>\\AppData\\Local\\dsh-blender-rt",
  "blenderExe": "C:\\MS\\Blender 5.1\\blender.exe",
  "addonHost": "127.0.0.1",
  "addonPort": 9888
}
```

### 3. 路由同源

控制台页内嵌 JS 原先硬编码 `/dsh-blender-amx/api`，与真实 API 前缀 `/amx/api`
不一致（页内调用必然 404）。本版把前缀改为引用 `adapter/api.mjs` 导出的
`API_PREFIX`，`tests/api.test.mjs` 覆盖“页面与 API 必须同源”这条断言。

## 安装

```bash
# 1. profile 的 package.json 挂 link: 依赖
#    dependencies:        "dsh-blender-amx": "link:C:/SSP/E/dsh-blender-amx"
#    dsh.profile.bundles: 追加 "dsh-blender-amx"
cd C:/Users/<you>/.dsh/profiles/desktop && pnpm install

# 2. 重启 DSH，然后验证
node tests/plugin.test.mjs    # 15 tools / 3 routes / 1 skill provider
node tests/api.test.mjs       # status/log/ops/help/see/run/call/jobs/console
```

控制台：`http://127.0.0.1:<DSH 端口>/amx`；健康检查：`/amx-version`。

## 兼容性说明

- 工具名不变（`blender_*`），已写好的会话提示词无需改写；
- add-on 需要重新在 Blender 里安装 `addon/amx_addon.py`（模块名改为 `amx_addon`，
  旧模块名不再提供）；
- 与上游 `dsh-blender-plugin` 仍可并存于一台机器（本实现 9888，上游 9876/9877），
  但两者注册的工具名相同，同一会话不要同时启用。

## 已知限制

- 契约层 33 family / 217 op 中约 70 项已实现（P5.1 + P5.2），其余调用返回
  `NOT_IMPLEMENTED`，不会静默成功；
- 本版不含参考图测量、同机位视觉验收、参数曲面、装配体检等能力，
  这些在 2.1.0 规划中，详见 `docs/ROADMAP.md`。

## 验证

```bash
npm test                          # 离线单测（不需要 Blender）
node tests/gui.test.mjs           # 真实 GUI 集成（会打开 Blender，约 20s）
npm run addon:selftest            # blender -b 内联自测
python tests/contract_qc.py       # 契约质检（bpy 不可用时如实 skip）
```
