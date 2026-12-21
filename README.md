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
- `chromium/` 与 `solen-extension-chromium.zip`
- `firefox/` 与 `solen-extension-firefox.zip`

构建带版本号的确定性 GitHub Release 产物与 `SHA256SUMS`：

```bash
uv run --no-sync python scripts/browser_ext.py release --out dist/release --tag v0.8.0
```

## 许可证

[MIT License](LICENSE)
