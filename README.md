# Solen Browser Extension (`solen-app/extension`)

[Solen](https://github.com/solen-app/solen) 官方浏览器扩展仓库（Chrome / Edge / Firefox 共用一套 Manifest V3 源码，支持简体中文、繁体中文与英文）。

- **Chromium（Chrome / Edge）固定扩展 ID**：`pmollacndcnpihhfnhlmakahlehhinhg`
- **Firefox 固定扩展 ID**：`browser-extension@solenapp.org`
- **Native Messaging 宿主名**：`org.solenapp.solen`（宿主契约见 [`contract.json`](contract.json)）
- **隐私与权限说明**：https://solenapp.org/privacy#extension

## 本地检查与打包

```bash
bash scripts/check.sh
uv run --no-sync python scripts/browser_ext.py build --out dist
```

需要与本机检出的 `solen-app/solen` 主仓库交叉核对宿主常量时：

```bash
uv run --no-sync python scripts/browser_ext.py verify --solen-core ../solen
```

构建产物位于 `dist/`：
- `chromium/` 与 `solen-extension-chromium.zip`（含固定 `"key"`，固定扩展 ID `pmollacndcnpihhfnhlmakahlehhinhg`，供开发者模式手动解压加载）
- `chromium-store/` 与 `solen-extension-chromium-store.zip`（移除 `"key"`，仅供上传 Chrome Web Store / Edge Add-ons 商店审核，切勿用于手动加载）
- `firefox/` 与 `solen-extension-firefox.zip`

构建带版本号的确定性 GitHub Release 产物与 `SHA256SUMS`：

```bash
uv run --no-sync python scripts/browser_ext.py release --out dist/release --tag v0.8.0
```

## Firefox 自托管官方签名（Mozilla AMO API v5）

配置环境变量 `AMO_JWT_ISSUER` 与 `AMO_JWT_SECRET` 后，可自动构建携带 `https://solenapp.org/extensions/updates.json` 更新清单的 `unlisted` 包、调用 Mozilla Add-ons API v5 完成官方签名校验并输出 `solen-extension-firefox-<version>.xpi` 与 `updates.json`：

```bash
AMO_JWT_ISSUER="user:..." AMO_JWT_SECRET="..." \
  uv run --no-sync python scripts/amo_sign.py sign --out dist/release --sha256sums dist/release/SHA256SUMS
AMO_JWT_ISSUER="user:..." AMO_JWT_SECRET="..." \
  uv run --no-sync python scripts/amo_sign.py publish-listed --store-dir store
```

## 商店提审物料与展示图（Chrome / Edge / Firefox AMO）

三语商店文案、权限最小化审查说明、独立隐私政策与标准尺寸展示图位于 [`store/`](store/) 目录：

```bash
uv run --no-sync python scripts/store_assets.py render --out store/screenshots
uv run --no-sync python scripts/store_assets.py verify
```

## 许可证

[MIT License](LICENSE)
