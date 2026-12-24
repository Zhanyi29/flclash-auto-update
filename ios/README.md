# iOS Shadowrocket 快捷指令（免手动搭积木）

本目录提供两个通过 GitHub Actions（`macos-latest` + `shortcuts sign --mode anyone`）生成的 **Apple 签名 `.shortcut` 文件**，在 iPhone 上点一下即可直接安装，无需手动搭建动作。

## 下载安装

前往仓库 Releases 的 `ios-shortcuts` 标签页直接下载并导入到 iPhone「快捷指令」App：

- **`Open-Shadowrocket-Tutorial.shortcut`**（主屏幕快捷打开教程页）
  - 自动先执行 `shadowrocket://disconnect` 断开失效代理，等待 1 秒后用 Safari 打开你的教程页。
  - 导入时会弹出一次提示，填入你的 Shadowrocket 教程页 URL（例如 `https://your-provider.example.com/user/tutorial?os=iOS&client=Shadowrocket`），之后可添加到主屏幕。
- **`Shadowrocket-Import-3.1-and-3.2.shortcut`**（Safari 共享表单一键导入 3.1 + 3.2）
  - 从当前 Safari 教程页读取 `moduleLinkValue`（3.1 模块）与 `sublinkValue`（3.2 订阅），跳过网页二次确认弹窗。
  - 自动跳转小火箭导入 **3.1 模块**（`shadowrocket://install?module=...`）→ 等待你点保存后返回快捷指令 → 自动跳转小火箭导入 **3.2 订阅配置**（`sub://...`）。

## 唯一前置设置（只开一次）

在 iPhone 上打开：**设置 → 快捷指令 → 高级 → 开启「允许运行脚本」**（否则 Safari 网页内的 JavaScript 提取动作会被系统拦截）。

## 日常使用

1. 在主屏幕点击 **Open Shadowrocket Tutorial** → 自动断开旧代理并在 Safari 打开教程页（复用 Safari 登录态）。
2. 点击 Safari 底部 **分享（↑）→ Shadowrocket Import 3.1 and 3.2**：
   - 自动跳转小火箭导入 **3.1 模块** → 确认保存；
   - 点击左上角返回快捷指令 → 自动跳转小火箭导入 **3.2 订阅配置** → 确认保存即可。

## 本地重新生成（可选）

仅依赖 Python 3.10+ 标准库：

```bash
python3 ios/build_shortcuts.py --out-dir ios/dist
```

> 生成的文件为未签名二进制 plist（`ios/dist/`），在 macOS 上可通过 `/usr/bin/shortcuts sign --mode anyone` 签名后导入 iOS；或直接通过 `.github/workflows/build-ios-shortcuts.yml` 自动构建并发布到 Release。
