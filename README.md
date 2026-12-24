# FlClash Auto-Update

> Deadlock-safe, privacy-first Windows profile auto-updater for FlClash.

一个面向 Windows 的轻量级 Python 工具，用于在代理节点失效或订阅链接每日轮换时，**安全、无死锁、免密码**地自动更新 FlClash 配置文件，并在失败时自动回滚。兼容常见的 SSPanel-UIM / Metron / V2Board 面板教程页。

---

## 解决什么问题

1. **死代理死锁（FlClash Issue #2225）**：当节点全部失效时，FlClash 内置的定时更新仍可能尝试走已挂掉的系统代理/内核代理去拉取订阅，导致永远超时失败。
2. **订阅链接每日轮换与人机验证**：部分服务商会在登录页启用 Cloudflare Turnstile / 验证码，且订阅 URL 或 token 可能定期变更，纯 HTTP 模拟登录既脆弱又不安全。
3. **无感恢复与安全回滚**：健康时静默跳过；异常时先关闭 FlClash 并清除系统代理，拉取并校验新 YAML 后原子写入、重启并验证连通性，失败自动回滚到上一份备份。

---

## 架构与双层更新流程

```mermaid
flowchart TD
    A["定时任务或手动触发"] --> B{"是否 --force?"}
    B -- "否" --> C{"FlClash 正在运行?"}
    C -- "否" --> Z1["静默跳过"]
    C -- "是" --> D{"代理健康检查通过?"}
    D -- "是" --> Z2["保持现状并退出"]
    D -- "否" --> E["停止 FlClash 并关闭系统代理"]
    B -- "是" --> E
    E --> F["Tier 1: 直连拉取上次缓存的订阅 URL"]
    F --> G{"YAML 有效且哈希有变化?"}
    G -- "是" --> K["备份旧配置并原子写入新 YAML"]
    G -- "否" --> H["Tier 2: 隔离浏览器无头打开教程页提取链接"]
    H --> I{"登录态有效?"}
    I -- "否/遇到验证码" --> J["弹出 Toast 提醒并启动原版 Edge/Chrome 等待人工登录并关闭窗口"]
    J --> H2["提取新订阅 URL 并直连下载校验"]
    I -- "是" --> H2
    H2 --> K
    K --> L["启动 FlClash 并验证代理健康检查"]
    L -- "通过" --> M["保存 state.json 并发送更新成功通知"]
    L -- "失败" --> N["自动回滚备份并通知用户"]
```

---

## 为什么不直接用 `flclash://install-config` 或 `external-controller`

- **不推荐使用 `flclash://install-config?url=...`**：重复触发该 URI Scheme 往往会创建重复 Profile、弹出前台窗口，甚至在订阅 URL 变化时无法稳定替换当前激活配置，也无法在写入前校验 YAML 有效性与自动回滚。
- **不依赖 `external-controller`**：FlClash 桌面端默认未稳定暴露统一的外部控制接口，且重启/热重载行为随版本变化；若在节点失效状态下直接请求内核刷新，仍可能受限于代理死锁或配置被 FlClash 内存状态覆盖。
- **本项目做法**：停进程 → 清系统代理（`ProxyEnable=0`）→ 直连下载并校验 YAML →（可选）首选节点置顶 → 备份并原子替换目标 `profiles/<id>.yaml` → 重启 FlClash → 健康检查与失败回滚。

---

## 安全与隐私承诺

- **不保存明文密码**：仅在隔离的浏览器配置目录 `browser-profile/` 中保留登录会话 Cookie。
- **绝不绕过验证码 / Turnstile**：遇到登录跳转或人机验证时，立即停止无头尝试，发出 Windows 通知并启动本机**未修改的原版 Edge/Chrome**（独立 `--user-data-dir`，无自动化标记）交由用户人工完成，**关闭该窗口**后 Playwright 仅读取已保存的会话继续提取订阅链接。
- **隔离浏览器环境**：使用独立的 `%LOCALAPPDATA%\FlClashAutoUpdate\browser-profile\` 目录与 `--no-proxy-server` 启动参数，不触碰日常主力浏览器数据。
- **日志脱敏**：`redact_url()` 会自动隐藏订阅 URL 中的敏感查询参数、长路径 token 以及裸 IPv4 地址。
- **数据库最小化访问**：读取 FlClash 的 `database.sqlite` 时严格使用 `mode=ro` 只读 URI；仅当开启 `auto_select_preferred_node` 且 FlClash 已完全停止时，才会在先备份 `database.sqlite` 的前提下以事务更新目标 Profile 的 `profiles.selected_map`，重启健康检查失败会自动回滚。
- **Git 友好**：`config.json`、`state.json`、`backups/`、`browser-profile/` 和日志默认全部被 `.gitignore` 忽略。

---

## 快速开始

> **最省心用法**：完成下面第 1～3 步后，直接双击根目录的 **`管理工具.bat`**，即可在同一个窗口里按编号完成登录绑定、手动更新、健康检查、创建桌面快捷方式和安装/卸载自动化任务。

### 1. 安装依赖

需要 **Windows 10/11** 与 **Python 3.10+**。

```powershell
git clone <your-repo-url>
cd flclash-auto-update
pip install -r requirements.txt
```

浏览器自动化会优先复用本机已安装的 **Microsoft Edge** 或 **Google Chrome**；如果两者都没有，请执行：

```powershell
playwright install chromium
```

### 2. 创建配置文件

复制示例文件为 `config.json`（已被 `.gitignore` 忽略）：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`，至少将 `tutorial_url` 改为你的服务商 FlClash 教程页地址，例如：

```json
{
  "tutorial_url": "https://your-provider.example.com/user/tutorial?os=Windows&client=Flclash",
  "preferred_group": "🔰国外流量",
  "preferred_node_patterns": [
    "美国.*优化",
    "Pro.*日本",
    "Pro.*香港.*(?:家庭宽带|家宽)",
    "香港.*(?:家庭宽带|家宽)"
  ],
  "reorder_preferred_nodes": true,
  "auto_select_preferred_node": true,
  "auto_select_node_patterns": ["美国.*优化", "美国", "US"],
  "allow_insecure_ip_tls": false,
  "daily_schedule_time": "09:00",
  "launch_cooldown_minutes": 30,
  "watch_poll_seconds": 3.0,
  "watch_startup_grace_seconds": 8.0,
  "watch_update_on_new_day": true
}
```

> `flclash_exe`、`flclash_data_dir`、`profile_id`、`mixed_port` 默认会自动发现，无需手动填写。
>
> **分级正则排序与自动切节点说明**：
> - `preferred_node_patterns` 按顺序定义优先级分组（Tier），支持忽略大小写的正则表达式（非法正则自动降级为子串匹配），跨组去重（先命中的优先级更高），且**每个分组内部按数字自然排序**（例如 `01`、`02` … `09`、`10`），确保顺序稳定地置顶到 `preferred_group` 的 `proxies` 列表开头。
> - `auto_select_preferred_node` 默认为 `true`：每次更新并停止 FlClash 后，会先将 `database.sqlite` 备份到 `backups/`，再按 `auto_select_node_patterns`（留空则取 `preferred_node_patterns` 首个命中节点）通过事务更新当前 Profile 的 `selected_map`；若重启后健康检查失败，`database.sqlite` 会随 YAML 配置一并原子回滚。

### 3. 调整 2 个 FlClash 设置（重要）

打开 FlClash，确认以下两项：

1. **开启 `Auto Run`（启动 FlClash 时自动开启代理）**：在 FlClash v0.8.94 中文界面中位于 **`工具 → 应用程序 → 自动运行`**，确保工具重启 FlClash 后代理立即恢复。
2. **关闭对应订阅配置的 `Auto Update`（自动更新）**：在 **`配置 → 当前配置 → 关闭自动更新`**，避免 FlClash 内置更新在死代理状态下争抢并覆盖配置。

### 4. 首次登录绑定

双击运行 `管理工具.bat` 选择 **`[1]`**，或直接双击 `scripts\01_首次登录绑定.bat`（也可执行 `python -m flclash_auto_update --setup-login --verbose`）：

- 会启动本机**未修改的原版 Microsoft Edge / Google Chrome**（使用独立隔离的 `--user-data-dir` 目录，不带任何自动化标记）打开 `tutorial_url`，确保 Cloudflare Turnstile 等人工验证可以正常通过；
- 请手动登录（**务必勾选“记住我”**），完成人机验证并确认已进入 FlClash 教程页；
- **关闭该浏览器窗口**后，脚本会自动使用匹配的浏览器内核读取已保存的登录态并提取订阅链接写入 `state.json`。

> 当后续登录态过期或再次触发人机验证时，Tier 2 兜底也会同样弹出原版 Edge/Chrome 窗口，登录并关闭窗口即可自动继续更新。
>
> **订阅链接自动提取机制**：除直接解析页面中的订阅链接与 `install-config` 深链接外，若教程页仅在点击按钮时动态生成或写入剪贴板，工具会在导航前注入**被动剪贴板捕获钩子**（监听 `navigator.clipboard.writeText`、`document.execCommand("copy")` 与 `copy` 事件），并自动点击可见的 **「复制 Clash 订阅链接」 / 「复制订阅链接」** 等复制按钮（跳过「一键导入」按钮）以捕获真实订阅地址。

### 5. 手动测试一键更新

双击运行 `管理工具.bat` 选择 **`[2]`**，或直接双击 `scripts\02_一键更新梯子.bat`（也可执行 `python -m flclash_auto_update --force --verbose`），确认：

- 日志显示校验通过、原子写入、重启 FlClash 及健康检查 OK；
- 收到 Windows 更新成功 Toast 通知。

### 6. 注册 Windows 定时任务（可选）

双击运行 `管理工具.bat` 选择 **`[7]`**，或直接双击 `scripts\advanced\安装定时任务.bat`（无需管理员权限），会自动创建两个当前用户的任务计划：

- `FlClashAutoUpdate_Logon`：登录后延迟 45 秒执行一次健康检查（仅异常时自动恢复）。
- `FlClashAutoUpdate_Daily`：每天在 `daily_schedule_time`（默认 `09:00`）执行一次。

如需取消，双击运行 `管理工具.bat` 选择 **`[8]`** 或 `scripts\advanced\卸载定时任务.bat`。

---

## 每次打开 FlClash 时自动启动（两种模式）

除了定时任务外，本项目还提供两种**零管理员权限**、**防重启死循环**的“打开 FlClash 自动触发”方案，可根据习惯任选其一（也可配合使用）：

### 模式 A：桌面启动器快捷方式（`--launch` / `--create-shortcut`，推荐）

**零后台常驻**，双击带有 FlClash 原版图标的桌面快捷方式 `FlClash (自动更新)`：

1. 双击运行 `管理工具.bat` 选择 **`[4]`**，或直接双击 `scripts\03_创建桌面启动快捷方式.bat`（也可执行 `python -m flclash_auto_update --create-shortcut`）。
2. 之后用桌面上的 **`FlClash (自动更新)`** 图标启动 FlClash（使用 `pythonw.exe` 无黑框运行）。
3. 启动行为：
   - **FlClash 未运行**：
     - 若距上次更新不足 `launch_cooldown_minutes`（默认 `30` 分钟，设为 `0` 表示每次都检查）且本地配置存在，则跳过网络请求，**直接启动 FlClash**。
     - 否则先关闭系统代理，依次执行 **Tier 1**（直连拉取缓存/数据库 URL；只要返回有效 YAML 就直接使用，不启动浏览器避免拖慢打开速度）→ **Tier 2**（仅 Tier 1 失败或无 URL 时先用无头 Playwright 读取隔离配置目录提取；若登录态失效或遇到人机验证，则弹出原版 Edge/Chrome 登录并关闭窗口后继续），备份并原子写入新配置，记录状态后启动 `FlClash.exe`。
     - **离线保护**：即便更新失败（例如无网络或超时），也会记录日志并弹出 Toast 警告，同时**照常启动 `FlClash.exe`**，绝不阻断使用。
   - **FlClash 已运行**：检查代理健康度；健康则直接唤起现有 FlClash 窗口，异常则自动执行恢复更新。

### 模式 B：轻量后台进程监听（`--watch` / `--install-watcher`）

即使你习惯直接点击**原版 FlClash 图标**（或开始菜单/任务栏固定图标）也能自动触发，无需管理员权限：

1. 双击运行 `管理工具.bat` 选择 **`[5]`**，或直接双击 `scripts\advanced\安装启动监听.bat`（也可执行 `python -m flclash_auto_update --install-watcher`），注册当前用户的 `FlClashAutoUpdate_Watcher` 登录启动任务（延迟 15 秒启动，使用 `pythonw.exe` 无黑框运行）。
2. 工作原理：
   - 使用 Windows `Toolhelp32` API（`CreateToolhelp32Snapshot`）每 `watch_poll_seconds`（默认 `3.0` 秒）零闪烁检测 `FlClash.exe` 进程集合。
   - 仅当检测到“从无到有”的新启动事件（忽略监听器启动前已运行的实例），等待 `watch_startup_grace_seconds`（默认 `8.0` 秒）让内核完成初始化。
   - 若满足以下任一条件，自动执行更新恢复：
     - `watch_update_on_new_day` 为 `true` 且距离上次更新已跨过本地自然日；
     - 代理健康检查失败。
   - 否则静默不做任何操作，零打扰。
3. 如需卸载，双击运行 `管理工具.bat` 选择 **`[6]`**，或直接双击 `scripts\advanced\卸载启动监听.bat`（也可执行 `python -m flclash_auto_update --uninstall-watcher`）。

### 防死循环保护（Anti-Loop Guard）

脚本每次通过 `run_update` / `run_launch` 自行重启（或回滚）FlClash 前后，都会向 `state.json` 写入时间戳 `last_self_restart_ts`。进程监听器检测到新启动事件时，若距离上次脚本自重启不足 **60 秒**，会自动忽略该事件，彻底杜绝无限重启循环。

---

## 目录结构

```text
flclash-auto-update/
├── 管理工具.bat                         # 一站式交互菜单入口（推荐）
├── config.example.json                  # 配置示例（复制为 config.json 使用，后者已忽略）
├── pyproject.toml
├── requirements.txt
├── LICENSE
├── README.md
├── scripts/
│   ├── 01_首次登录绑定.bat              # 步骤 1：打开原版浏览器完成首次登录
│   ├── 02_一键更新梯子.bat              # 步骤 2：强制立即更新一次
│   ├── 03_创建桌面启动快捷方式.bat      # 模式 A：生成桌面 FlClash (自动更新) 快捷方式
│   └── advanced/                        # 进阶后台自动化任务（按需安装/卸载）
│       ├── 安装启动监听.bat
│       ├── 卸载启动监听.bat
│       ├── 安装定时任务.bat
│       └── 卸载定时任务.bat
├── flclash_auto_update/
│   ├── __init__.py
│   ├── __main__.py
│   ├── browser_auth.py
│   ├── cli.py
│   ├── config.py
│   ├── fetcher.py
│   ├── flclash_ctl.py
│   └── notifier.py
├── ios/
│   ├── build_shortcuts.py               # 生成未签名 iOS .shortcut 文件（Mac 备选）
│   ├── bookmarklet.js                   # iPhone Safari 一键书签（出门在外免电脑）
│   └── README.md                        # iPhone 扫码直导 3.1/3.2 与书签说明
├── relay/
│   ├── server.py                        # 轻量云固定中转订阅服务（永久 3.1/3.2 地址）
│   ├── relay_config.example.json
│   ├── Dockerfile
│   ├── docker-compose.yml
│   ├── flclash-relay.service
│   └── README.md                        # 腾讯云轻量云部署与一次性导入说明
└── tests/
    ├── __init__.py
    ├── test_cli_and_browser.py
    ├── test_config.py
    ├── test_fetcher.py
    ├── test_flclash_ctl.py
    ├── test_ios_server.py
    ├── test_ios_shortcuts.py
    ├── test_launch_and_watch.py
    └── test_relay.py
```

---

## CLI 参数说明

```text
python -m flclash_auto_update [选项]

  --force              跳过运行状态与健康检查，强制立即更新订阅
  --check-only         仅检测 FlClash 运行状态、系统代理与代理连通性
  --setup-login        启动原版 Edge/Chrome（隔离 --user-data-dir）人工登录，关闭窗口后由 Playwright 读取会话并提取订阅链接
  --launch             模式 A：启动前按冷却期检查并更新，然后启动 FlClash（离线保护）
  --create-shortcut    在桌面创建使用 FlClash 原版图标的 --launch 快捷方式
  --watch              模式 B：前台/后台运行轻量进程监听器，检测新启动并自动触发更新
  --install-watcher    注册登录自启的进程监听任务（FlClashAutoUpdate_Watcher）
  --uninstall-watcher  卸载进程监听任务
  --ios-import         启动局域网临时扫码页，供 iPhone 一键直导 Shadowrocket 3.1 & 3.2
  --ios-timeout <sec>  --ios-import 自动关闭超时秒数（默认 300）
  --ios-refresh        --ios-import 启动前强制通过浏览器刷新订阅链接
  --sync-relay-cookie  读取隔离浏览器 Cookie 并同步至自建轻量云中转服务
  --force-login        --sync-relay-cookie 前强制重新打开原版浏览器登录
  --install-task       注册登录自启（+45s）与每日定时任务（使用 pythonw.exe 无黑框运行）
  --uninstall-task     卸载已注册的两个定时任务
  --config <path>      指定自定义 config.json 路径
  --verbose            输出详细调试日志
```

---

## 常见问题与排错

### Q1: 提示 TLS 证书校验失败（订阅链接为裸 IPv4 地址）
默认 `verify=True` 严格校验证书。如果你的服务商订阅地址使用**裸 IPv4 HTTPS** 且证书域名不匹配，只有在你充分信任该订阅源的前提下，才可在 `config.json` 中显式设置：

```json
"allow_insecure_ip_tls": true
```

普通域名 HTTPS 订阅仍会强制校验证书，不受此项影响。

### Q2: 提示未找到 `profile_id`
请先在 FlClash 中成功导入并激活过一次订阅配置，再运行本工具；或手动在 `config.json` 中填入对应的 `profile_id`。

### Q3: 更新后依然无法上网
- 查看默认日志文件 **`%LOCALAPPDATA%\FlClashAutoUpdate\logs\updater.log`** 确认失败阶段（若配置了自定义 `state_dir`，则为 `<state_dir>\logs\updater.log`）。
- 默认运行态目录为 **`%LOCALAPPDATA%\FlClashAutoUpdate\`**，包含 `state.json`、`backups/`、`browser-profile/` 和 `logs/`。
- 本工具在 Tier 1 和 Tier 2 都失败时，会保持系统代理关闭以免浏览器完全断网。
- 如果重启后健康检查失败，工具会自动从 `%LOCALAPPDATA%\FlClashAutoUpdate\backups\` 回滚到上一份可用配置。

### Q4: 定时任务触发时浏览器弹出来了
说明 `%LOCALAPPDATA%\FlClashAutoUpdate\browser-profile\` 中保存的站点登录态已过期或触发了人机验证，直接在弹出的原版 Edge/Chrome 窗口中完成登录并**关闭该窗口**，Playwright 会自动读取已保存的会话继续提取新订阅并完成恢复。

---

## iOS Shadowrocket 一键导入（附加）

如果你同时在 iPhone 上使用 Shadowrocket，无需手动搭快捷指令积木，也无需 Mac 签名：

- **轻量云固定中转订阅（彻底免手动，最推荐）**：将 [relay/](relay/README.md) 部署到腾讯云轻量云（仅需 Python + `httpx`，无浏览器），iPhone 小火箭只需导入一次永久地址即可永远自动更新；Cookie 到期时在电脑按 **`管理工具.bat` `[10]`** 一键续期。
- **局域网扫码直导**：在电脑双击 `管理工具.bat` 选 **`[9]`**（或运行 `python -m flclash_auto_update --ios-import`），iPhone 相机扫码即可按顺序一键导入 **3.1 模块** 与 **3.2 订阅**。
- **Safari 一键书签**：使用 [ios/bookmarklet.js](ios/bookmarklet.js) 在教程页顶部弹出悬浮直导条。

完整说明见 [relay/README.md](relay/README.md) 与 [ios/README.md](ios/README.md)。

---

## License

MIT License. See [LICENSE](LICENSE).
