# 轻量云固定中转订阅服务（Shadowrocket 彻底免手动）

将本目录部署到你的腾讯云轻量云（或任意 Linux VPS）后，只需要在 iPhone Shadowrocket 导入**一次永久地址**。以后上游即使每天更换订阅链接/Token，服务端也会自动追踪并拉取最新 **3.1 模块** 与 **3.2 订阅**，小火箭打开即自动更新，完全不用再打开网页或电脑。

> **极致轻量**：服务端只依赖 Python 3.10+ 和 `httpx`，**无需**安装 Chromium / Playwright，内存占用约 20～30 MB。

---

## 1. 在轻量云部署（二选一）

先生成一段随机安全口令（请妥善保存，后面电脑 `config.json` 也要填同一串）：

```bash
python3 -c "import secrets; print(secrets.token_urlsafe(24))"
```

克隆仓库并准备配置（`relay_config.json` 与 `relay_state/` 已加入 `.gitignore`，不会入库）：

```bash
git clone https://github.com/<your-user>/flclash-auto-update.git
cd flclash-auto-update/relay
cp relay_config.example.json relay_config.json
nano relay_config.json
```

至少修改这两项：
- `secret_token`：填入上面生成的随机口令（至少 16 位）
- `tutorial_url`：填入你的 Shadowrocket 教程页 URL（例如 `https://your-provider.example.com/user/tutorial?os=iOS&client=Shadowrocket`）

### 方式 A：Docker Compose（推荐）

```bash
mkdir -p relay_state && chmod 777 relay_state
docker compose up -d --build
```

### 方式 B：纯 Python + systemd

```bash
pip3 install -r requirements.txt
sudo cp flclash-relay.service /etc/systemd/system/
# 如仓库路径不是 /opt/flclash-auto-update，请先编辑 ExecStart / WorkingDirectory
sudo systemctl daemon-reload
sudo systemctl enable --now flclash-relay
```

### 开放防火墙端口
在腾讯云轻量云控制台「防火墙」放行 TCP **`18923`** 端口（建议配合 Caddy / Nginx 反代成 HTTPS 域名，并在 `relay_config.json` 中设置 `"public_base_url": "https://你的域名"`）。

---

## 2. 从电脑一键同步登录 Cookie

在你本地电脑的 `config.json` 中添加两行：

```json
"relay_url": "http://<你的轻量云IP>:18923",
"relay_secret_token": "<与服务端相同的随机口令>"
```

双击根目录 **`管理工具.bat`** 选择 **`[10]`**（或运行 `python -m flclash_auto_update --sync-relay-cookie --verbose`）：
- 会自动读取你电脑隔离浏览器里已保存的登录 Cookie 并推送到轻量云（自动验证教程页可提取 3.1/3.2）；
- 如果 Cookie 已过期或剩余不足 12 小时，会自动弹出原版 Edge/Chrome 让你登录一次后关闭窗口，再自动上传。

> 以后每当官网的“记住我” Cookie 到期（通常约 7 天一次），只需在电脑双击 `管理工具.bat` 按 **`10`** 续一次即可，**iPhone 上永远不用重导订阅**。
>
> **自动无感续期与过期提醒**：
> - 电脑端每次执行 FlClash 更新或登录绑定后，若 `config.json` 中已配置 `relay_url` 与 `relay_secret_token`，会自动无头顺手同步最新 Cookie 到轻量云（失败仅记录警告，绝不影响电脑端更新）。
> - 当云端 Cookie 已过期或剩余不足 `cookie_warn_hours`（默认 `24` 小时）时，会自动在小火箭节点列表最顶部插入一条本地提示项（`⚠️ 云端Cookie...`）。
>
> **云端节点优先级排序**：
> - `/shadowrocket` 返回订阅前会按 `preferred_node_patterns`（默认：**美国优化 → 日本 Pro → 香港 Pro/Basic 家宽**）做分级正则 + 数字自然排序，且保持所有节点连接参数原样不变（可通过 `reorder_shadowrocket_nodes: false` 关闭）。

---

## 3. iPhone 上一次性导入（以后永久自动更新）

1. 用 iPhone Safari 打开：
   ```text
   http(s)://<你的轻量云IP或域名>/<secret_token>/ios
   ```
2. 依次点击页面里的 **`3.1 一键导入永久模块`** 与 **`3.2 一键导入永久订阅`**（保存即可）。
3. 在小火箭打开自动更新开关：
   - **设置 → 订阅** → 开启 **「打开时更新」** 与 **「自动后台更新」**；
   - **设置 → 模块** → 开启 **「自动后台更新」**。

---

## 接口一览

所有接口均通过 `/<secret_token>/...` 路径校验（常数时间比较，不匹配一律返回 `404`）：

| 路径 | 方法 | 作用 |
| :--- | :---: | :--- |
| `/<token>/ios` | GET | 手机端一次性导入页面（指向永久 3.1 & 3.2 地址 + 显示 Cookie 剩余时长） |
| `/<token>/shadowrocket-module` | GET | 永久 3.1 模块地址 |
| `/<token>/shadowrocket` | GET | 永久 3.2 订阅地址（透传 `Subscription-Userinfo`） |
| `/<token>/clash` | GET | 永久 Clash/FlClash 订阅地址 |
| `/<token>/status` | GET | 脱敏健康状态 JSON（含 Cookie 过期时间，不返回任何密钥） |
| `/<token>/cookie?verify=1` | POST | 供电脑端更新上游登录 Cookie |
