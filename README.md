# Solen Browser Extension (`solen-app/extension`)

[Solen](https://github.com/solen-app/solen) 官方浏览器扩展仓库（Chrome / Edge / Firefox / macOS Safari 共用一套 Manifest V3 核心源码，支持简体中文、繁体中文与英文）。

- **官网扩展说明**：https://solenapp.org/extensions/chrome
- **隐私与权限说明**：https://solenapp.org/privacy#extension
- **Native Messaging 宿主名**：`org.solenapp.solen`（跨仓宿主契约见 [`contract.json`](contract.json)）
- **开发者模式固定扩展 ID（Chromium）**：`pmollacndcnpihhfnhlmakahlehhinhg`（手动解压加载用）

## 官方安装渠道

| 浏览器 | 安装渠道 | 扩展 ID / 说明 |
|---|---|---|
| **Chrome** | [Chrome Web Store](https://chromewebstore.google.com/detail/solen-browser-extension/coiiepkdgdmgpcjhcnlicfaankpkonli) | 商店扩展 ID：`coiiepkdgdmgpcjhcnlicfaankpkonli` |
| **Microsoft Edge** | [Microsoft Edge Add-ons](https://microsoftedge.microsoft.com/addons/detail/ohlknknbajjhbgeinagempjhnpmbpblb) | 商店扩展 ID：`ohlknknbajjhbgeinagempjhnpmbpblb` |
| **Firefox** | [Firefox Add-ons (AMO `listed` 正式版)](https://addons.mozilla.org/firefox/addon/46c3d07172764ce0bb5a/) | 固定扩展 ID：`browser-extension@solenapp.org`（要求 Firefox 115+） |
| **macOS Safari** | 随 [Solen macOS 安装包](https://solenapp.org/download) 内置（`.appex`） | 随经 Apple Developer ID 签名与公证的 `Solen.app` 一并安装，在「Safari → 设置 → 扩展」勾选启用，经本机回环鉴权通道与桌面端通信 |

- 桌面端自动接管要求扩展 `>= 0.7.1`；按站点授权的普通窗口 Cookie 纯内存注入（免 macOS 完全磁盘访问权限、保持插件 OS 沙盒隔离）要求扩展 `>= 0.8.0`。

## 本地检查与打包

常规检查与全目标构建：

```bash
bash scripts/check.sh
uv run --no-sync python scripts/browser_ext.py build --out dist
```

与本机检出的 `solen-app/solen` 主仓库交叉核对宿主常量（`crates/app/src/browser.rs` 与 `contract.json`）：

```bash
SOLEN_CORE_DIR=../solen bash scripts/check.sh
# 或单独运行核验脚本
uv run --no-sync python scripts/browser_ext.py verify --solen-core ../solen
```

仅构建指定目标（如 Safari Web Extension 资源包）：

```bash
uv run --no-sync python scripts/browser_ext.py build --out dist --target safari
```

构建产物位于 `dist/`：
- `chromium/` 与 `solen-extension-chromium.zip`（含固定 `"key"`，固定扩展 ID `pmollacndcnpihhfnhlmakahlehhinhg`，供开发者模式手动解压加载）
- `chromium-store/` 与 `solen-extension-chromium-store.zip`（移除 `"key"`，仅供上传 Chrome Web Store / Edge Add-ons 商店审核，切勿用于手动加载）
- `firefox/` 与 `solen-extension-firefox.zip`（Manifest V3 + `browser_specific_settings.gecko`，供 Firefox 打包与 AMO 提审）
- `safari/` 与 `solen-extension-safari.zip`（非持久 ES module background，剥离 Safari 不支持的 `downloads`/`webRequest` 权限，供 macOS `Solen.app` 封装 `.appex`）

构建带版本号的确定性 GitHub Release 产物与 `SHA256SUMS`：

```bash
uv run --no-sync python scripts/browser_ext.py release --out dist/release --tag v1.0.5
```

## Firefox 官方发布与自托管签名（Mozilla AMO API v5）

正式发版默认提交 Firefox Add-ons 公开商店（`listed` 通道）；如需为无商店环境签出携带 `https://solenapp.org/extensions/updates.json` 更新清单的自托管 `unlisted` `.xpi`，配置环境变量 `AMO_JWT_ISSUER` 与 `AMO_JWT_SECRET` 后运行：

```bash
AMO_JWT_ISSUER="user:..." AMO_JWT_SECRET="..." \
  uv run --no-sync python scripts/amo_sign.py publish-listed --store-dir store
AMO_JWT_ISSUER="user:..." AMO_JWT_SECRET="..." \
  uv run --no-sync python scripts/amo_sign.py sign --out dist/release --sha256sums dist/release/SHA256SUMS
```

## 商店提审物料与自动发布（Chrome / Edge / Firefox AMO）

三语商店文案、权限最小化审查说明、独立隐私政策与标准尺寸展示图位于 [`store/`](store/) 目录：

```bash
uv run --no-sync python scripts/store_assets.py render --out store/screenshots
uv run --no-sync python scripts/store_assets.py verify
```

推送 `v*` 标签（或在 Actions 中手动触发 `release.yml` 并填入已发版 `tag`）时，若仓库已配置对应 Secrets，流水线将自动把商店包上传并提交审核（Chrome / Edge 若已有版本正在审核中则自动安全跳过，绝不撤销排队审核；Firefox AMO 默认提交公开商店 `listed` 通道，如需补签自托管 `unlisted` `.xpi` 并同步 `updates.json`，可在 `workflow_dispatch` 中显式启用 `sign_amo_unlisted=true` 并关闭 `publish_amo_listed`）：

- **Firefox Add-ons（AMO API v5，默认 `listed`）**：配置 `AMO_JWT_ISSUER`、`AMO_JWT_SECRET`。
- **Microsoft Edge Add-ons（Publish API v1.1）**：配置 `EDGE_CLIENT_ID`、`EDGE_API_KEY`（可选 `EDGE_PRODUCT_ID`，默认 `09290f4f-1153-45ab-a9d6-82b9deb78a58`）。
- **Chrome Web Store（API v2）**：配置 `CHROME_CLIENT_ID`、`CHROME_CLIENT_SECRET`、`CHROME_REFRESH_TOKEN`（可选 `CHROME_PUBLISHER_ID`、`CHROME_EXTENSION_ID`，已内置公开默认值）。

## 设计文档与许可证

- 远程 `solen-daemon` 配对架构评估见 [`docs/remote-daemon-design.md`](docs/remote-daemon-design.md)。
- 本仓库按 [MIT License](LICENSE) 授权。
