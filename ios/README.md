# iOS Shadowrocket 一键导入（免手动搭积木）

> **最彻底方案（零手机操作、无视上游每日换链）**：如果你有腾讯云轻量云或任意 Linux VPS，推荐直接部署 [**`relay/` 轻量云固定中转订阅服务**](../relay/README.md)——iPhone 小火箭只需导入一次永久地址，之后打开即自动刷新，电脑只需约每周点一次 **`管理工具.bat` `[10]`** 续期 Cookie。
>
> **说明**：Apple 要求使用已登录 iCloud 的真实 Mac 才能对 `.shortcut` 文件签名（`shortcuts sign --mode anyone`），GitHub Actions 托管的 `macos-latest` 会报错 `Error: In order to do this, you must be signed into iCloud.`。因此本项目同时提供以下无需苹果签名的本地/书签备选方案。

---

## 方案一（最省心，推荐）：电脑局域网扫码直导 3.1 & 3.2

**优点**：无需在 iPhone 登录官网、无需过 Cloudflare 人机验证、无需安装任何快捷指令。

1. 确保 iPhone 与电脑连接同一个 Wi-Fi / 局域网。
2. 在电脑双击根目录 **`管理工具.bat`**，选择 **`[9]`**（或运行 `python -m flclash_auto_update --ios-import`；若需重新抓最新订阅链接可加 `--ios-refresh`）。
3. 终端会打印局域网临时地址与二维码（同时提供仅本机预览的二维码页面地址）。
4. 用 **iPhone 相机扫码**在 Safari 打开页面，按顺序点击三个大按钮：
   - **`0. 先断开旧代理`**（避免旧节点失效卡住）
   - **`3.1 一键导入模块 (规则模块)`** → 跳转 Shadowrocket 保存后切回 Safari
   - **`3.2 一键导入订阅配置`** → 跳转 Shadowrocket 保存即可

> **安全特性**：使用随机 URL 路径 Token（`/s/<token>`），零外部 CDN，不落盘、不在日志打印原始 Token，默认 5 分钟自动关闭（按 `Ctrl+C` 可立即结束）。

---

## 方案二（出门在外不靠电脑）：Safari 一键书签（Bookmarklet）

**优点**：只需在 iPhone Safari 添加 1 条书签，不需要 Mac、不需要快捷指令 App，跳过网页二次确认弹窗。

1. 打开 [`bookmarklet.js`](bookmarklet.js)，复制最下方以 `javascript:` 开头的单行代码。
2. 在 iPhone Safari 收藏任意网页为书签 → **编辑该书签** → 名称改为 `小火箭导入`，网址替换为刚复制的那整行 `javascript:...` 并保存。
3. 在 Safari 登录并打开你的 Shadowrocket 教程页后，点开书签栏中的 **`小火箭导入`**。
4. 页面顶部会出现深色悬浮条，直接依次点击 **`断开旧代理`** → **`3.1 导入模块`** → **`3.2 导入订阅`**（点 **`×`** 关闭悬浮条）。

---

## 方案三（仅限拥有 Mac 的用户）：本地签名 `.shortcut`

如果你有已登录 iCloud 的 Mac，可以下载 CI 构建的未签名 `.shortcut` 产物（或本地生成），再自行签名导入 iPhone：

```bash
python3 ios/build_shortcuts.py --out-dir ios/dist
/usr/bin/shortcuts sign --mode anyone \
  --input ios/dist/Open-Shadowrocket-Tutorial.shortcut \
  --output Open-Shadowrocket-Tutorial-signed.shortcut
/usr/bin/shortcuts sign --mode anyone \
  --input ios/dist/Shadowrocket-Import-3.1-and-3.2.shortcut \
  --output Shadowrocket-Import-3.1-and-3.2-signed.shortcut
```

> 若使用签名后的快捷指令，需在 iPhone 打开：**设置 → 快捷指令 → 高级 → 开启「允许运行脚本」**。
