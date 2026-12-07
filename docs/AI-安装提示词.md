# AI 安装提示词

把下面第 1 节整段复制给任意一个能读写文件、能跑命令的 AI（DSH 里的 Agent、Claude Code、Codex 都行），
它就能自己完成「装插件 → 重启 DSH → 自检 → 失败回退」。

第 1 节是给 AI 的；第 2、3 节是给人看的：为什么这么写、AI 回什么算合格。

---

## 1. 直接粘这段

````text
请帮我安装本地 DSH 插件 dsh-blender-amx（DSH = DeepSeek Harness），并完成自检。
仓库已存在于本机，不需要下载。

## 背景（先读，不要跳过）
- 这是一个 v2.0.0 的 DSH bundle 插件。它**没有侧栏面板、没有设置表单**，
  装好后 DSH 左侧栏**不会**出现任何图标，这是正常的，不要去找、也不要报告"缺少界面"。
- 它对外只提供：15 个前缀为 blender_ 的工具、一个内置技能 amx-modeling、
  一条控制台路由 <DSH 端口>/amx、一个健康检查 <DSH 端口>/amx-version、
  一组 JSON API <DSH 端口>/amx/api/*。
  （<DSH 端口> 就是当前 DSH Web 正在监听的端口，不要写死成任何固定端口号。）
- 它需要一个本机 Blender 4.0+ 和空闲的 127.0.0.1:9888。

## 步骤 1：确认仓库位置
仓库根目录：<在这里填绝对路径，例如 C:/SSP/E/dsh-blender-amx>
确认这几样都存在：package.json（name 必须是 dsh-blender-amx）、adapter/plugin.mjs、
core/cli.mjs、addon/amx_addon.py、cordis.patch.yml。
缺任何一个就停下来报告，不要自己造文件。

## 步骤 2：把它挂进 DSH profile（两步都要做）
1) 找到当前在用的 profile 目录，典型是 ~/.dsh/profiles/<profile 名>，
   里面有 package.json、cordis.yml、cordis.patch.yml。
   判断依据：该 package.json 的 dsh.profile.bundles 里已经有别的 bundle。
2) 在这个 package.json 里：
   - 在 dependencies 增加一行（用 link: 指向仓库绝对路径，注意是正斜杠）：
       "dsh-blender-amx": "link:<仓库绝对路径，例如 C:/SSP/E/dsh-blender-amx>"
   - 在 dsh.profile.bundles 数组里追加字符串 "dsh-blender-amx"（只加一次，别重复）。
   改完保持 JSON 合法，缩进风格跟文件里现有的一致。
3) 在该 profile 目录执行依赖安装：
       cd <profile 目录> && pnpm install
   如果 pnpm 不在 PATH，先找到它再用它的绝对路径；不要退回 npm/yarn 混装。

## 步骤 3：重启 DSH
必须**重启 DSH 进程**（不是刷新页面、不是重新加载插件列表）：
插件在进程启动时注册工具与路由。
重启后确认是同一个 DSH Web 端口；如果端口变了，后面所有 URL 都要换成新端口。

## 步骤 4：自检（逐条跑，把输出贴给我）
在仓库根目录执行：

  a) node core/cli.mjs discover --json
     期望：ok: true，并给出 blenderExe。
  b) node core/cli.mjs doctor --launch --json
     期望：六项检查（discovery / attach / handshake / scene / info / exec）全部通过。
     这一步会自己拉起 Blender，允许它慢（默认等到 60 秒）。
  c) 浏览器或 curl 打开 http://127.0.0.1:<DSH端口>/amx-version
     期望：HTTP 200 + JSON，含 ok:true、engineVersion、namespace（默认 blender_）、
     routes 里 version/api/console 三项为 true、status.license。
  d) 打开 http://127.0.0.1:<DSH端口>/amx
     期望：能打开控制台页，右上角三枚状态胶囊（Blender 在线 / 许可 / 启动正常）。
  e) 确认工具：Agent 工具列表里应有 15 个 blender_* 工具，名字是
     blender_viewport, blender_rt_see, blender_rt_do, blender_rt_cmd, blender_rt_commands,
     blender_rt_plan, blender_rt_perf, blender_rt_opt, blender_rt_headless, blender_rt_worker,
     blender_rt_watch, blender_rt_loop, blender_rt_job, blender_rt_txn, blender_rt_preset。
     数量不对或名字不对，就报告实际列表，不要猜。
  f) 冒烟：调用 blender_viewport，参数 {"op":"info"}，
     期望返回 Blender 版本与场景摘要。

## 步骤 5：失败时的回退（按错误码对症，不要瞎试）
- ok:false 且 error 含 "no Blender installation found"：
  设 AMX_BLENDER=<blender 可执行文件绝对路径>（Windows 是 blender.exe），重跑步骤 4a。
- 连不上 / CONNECTION_EXCEPTION / CONNECTION_CLOSED：
  先确认 Blender 里 add-on 的 server 是否在监听，或在插件配置里允许 autoLaunch；
  确认插件配置 port 与 add-on 偏好的 Port 一致；token 非空时两边要一致。
- BIND_FAILED / 端口占用：netstat -ano | findstr :9888 找占用者；
  换端口要三处一起改（插件配置 port、add-on 偏好 Port、手动启动时的 AMX_PORT），然后重启 DSH。
- BLENDER_EXITED：看返回里的 Blender 日志路径，多半是端口冲突或 Blender 路径错。
- 插件报 "licence not accepted"：先看 /amx-version 的 status.license；
  mode 是 dev 表示开发构建、本不该拦人；确属发行构建且缺令牌时，
  把令牌放进 AMX_LICENSE 或包根/状态目录下的 dsh-blender-amx.license 文件；
  临时排查可把插件配置 licenseStrict 设为 false。
- /amx-version 或 /amx 返回 404：插件可能没加载或路由被占用，
  看 <仓库根>/logs/startup.log 的尾部；插件设计上允许"工具可用但路由挂不上"。
  同时确认 profile 的 bundles 里确实有 dsh-blender-amx，并且已经 pnpm install。
- 工具名冲突（tool "..." is already registered）：同时装了上游 dsh-blender-plugin，
  二者工具同名，只能留一个。
- 后台/无头模式什么都连不上：这是正常的，后台没有 GUI 主循环，socket server 起不来。
  改用 node core/cli.mjs exec --code "result = 1 + 1" 或 blender_rt_headless 验证。

## 约束（请严格遵守）
1. 不要尝试在 DSH 界面里找这个插件的面板、设置页或侧栏入口——v2.0.0 已经移除，没有。
2. 不要修改仓库源码来"让安装通过"；只改 profile 的 package.json 与配置。
3. 不要编造工具名、参数名、路由路径或环境变量；不确定就停下来问。
4. 不要引用仓库里不存在的脚本；tools/ 下只有 build-dist.mjs、extract-contract.mjs、
   gen-ops-manifest.mjs、license-gen.mjs、publish.mjs。
5. 契约层有 217 个 op 名，但大部分没实现（写作时约 81 个可调用，以 catalog 的实时输出为准）；
   其余调用会返回 NOT_IMPLEMENTED。不要因为看到 op 名就宣称"支持"。
6. 每完成一步就把真实命令输出贴出来；没跑过的步骤不要写成"已验证"。

## 最后请给我
- 改动了哪些文件（绝对路径）+ 每处改动的 diff 片段
- 步骤 4 每条的自检结果（通过/失败 + 关键输出）
- 如果有失败：错误码、已尝试的回退、还需要我提供什么
````

---

## 2. 这段提示词为什么这么写

| 提示词里的约束 | 对应的事实 |
| --- | --- |
| 「没有侧栏、没有设置表单，别去找」 | v2.0.0 移除了 `client/`、`dsh.client`、`./client` 导出、`sidebar.panellist` 与设置表单 |
| 「<DSH 端口>」而不是固定端口 | 控制台/健康检查/API 都挂在 DSH 的 `webServer` 上，端口随 DSH 实例走 |
| 「地址一律写成 `<DSH 端口>/amx`」 | 真实路由是 `/amx`、`/amx-version`、`/amx/api/*`，端口随 DSH 实例走 |
| 「link: + bundles 两步都要」 | 前者装依赖，后者才让 loader 插入条目；少一步插件不会加载 |
| 「必须重启 DSH」 | 工具与路由在 `apply()` 阶段注册，热重载不保证 |
| 「217 里大部分没实现」 | 契约层 33 族 / 217 op，写作时约 81 项可调用，其余 `NOT_IMPLEMENTED` |
| 「后台连不上是正常的」 | `bpy.app.background` 下无 GUI 主循环，socket server 无法工作 |
| 「不要引用不存在的脚本」 | `tools/` 只有 5 个脚本，AI 很爱顺手编 `setup.mjs`、`install.mjs` |

`link:` 写法举例（Windows，正斜杠）：

```json
"dsh-blender-amx": "link:C:/SSP/E/dsh-blender-amx"
```

---

## 3. AI 的回话怎么判合格

合格的回复应当同时具备：

1. **给得出绝对路径**：profile 的 `package.json` 路径、仓库路径，不是你从 README 抄来的示例路径。
2. **贴得出真实输出**：`discover --json` 里有 `ok: true` 和真实 `blenderExe`；
   `/amx-version` 里有真实的 `engineVersion` 和三个 `routes` 布尔值。
3. **区分「加载成功」与「连接成功」**：`/amx-version` 通过 = 插件加载了；
   `status.connected: true` = Blender 连上了。两者是两件事，合格回复不会混。
4. **不虚构**：没有出现在 15 个工具列表里的工具名不会出现；没跑过的命令不会写成「已验证」。
5. **失败时给错误码**：说得出是 `no Blender installation found`、`BIND_FAILED`、
   `BLENDER_EXITED` 还是 `NOT_IMPLEMENTED`，而不是笼统说「环境有问题」。

不合格的信号：

- 让你「到左侧栏点插件图标」；
- 给出一个写死的端口加自定义路径的地址，而不是 `<DSH 端口>/amx`；
- 说「已支持 217 个建模 op」；
- 说「已开启设置面板/配置文件已自动生成并生效」，但你找不到文件；
- 只给结论不给命令输出。

---

## 4. 附录：AI 可以独立跑的验证命令清单

```bash
# 仓库根目录
node core/cli.mjs discover --json                  # Blender 找没找到
node core/cli.mjs status --json                    # 连上没有
node core/cli.mjs doctor --launch --json           # 六项检查（会自己拉起 Blender）
node core/cli.mjs exec --code "result = len(bpy.data.objects)"
node core/cli.mjs license --json                   # 许可状态
npm run test:plugin                                # 15 工具 / 3 路由 / 1 技能
npm run addon:selftest                             # add-on 自检（不需要 GUI）
```

```bash
# 换取 DSH 端口后
curl http://127.0.0.1:<DSH端口>/amx-version
curl http://127.0.0.1:<DSH端口>/amx/api/status
curl http://127.0.0.1:<DSH端口>/amx/api/ops
```

`/amx/api/*` 的完整清单见《配置参考》第 7 节与控制台页源码（`adapter/api.mjs`）。
