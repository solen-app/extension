# Solen 浏览器扩展隐私政策 / Privacy Policy

生效日期：2026-12-21  
线上公开页面：<https://solenapp.org/privacy#extension>  
开源代码仓库：<https://github.com/solen-app/extension>

---

## 中文版（简体中文 / 繁體中文通用）

Solen 浏览器扩展（适用于 Chrome、Microsoft Edge 与 Firefox）是 Solen 桌面下载器的官方配套扩展。我们坚持「数据留在用户本机、最小权限、零遥测」原则。

### 1. 我们不收集任何数据
- 本扩展**不收集、不存储于云端、不出售、也不向开发者或任何第三方服务器传输**您的个人身份信息、浏览历史、下载记录、Cookie 或设备标识。
- 本扩展不包含任何广告、第三方统计脚本或自动崩溃上报模块。
- 本扩展不加载或执行任何远程托管代码（No Remotely Hosted Code）。

### 2. 本机数据交换（Native Messaging）
- 仅当您主动发起下载、右键发送链接或开启自动接管时，扩展会通过浏览器标准的本地 **Native Messaging** 协议，将目标下载链接、来源网页（`Referer`）、浏览器标识（`User-Agent`）、建议文件名及与目标地址匹配的必要请求头发送到您**同一台电脑上已安装的 Solen 桌面端**（`org.solenapp.solen`）。
- 在普通浏览窗口中，扩展仅在本地解析当前页的 HLS/DASH 播放列表以识别可用画质及 DRM 保护状态（检测到 DRM 保护时明确禁止下载）。

### 3. 按站点 Cookie 授权与无痕/私密窗口隔离
- **普通窗口按域名授权**：当桌面端解析需要登录态的页面时，仅在您通过扩展弹窗明确确认授权该注册域后，扩展才会读取普通浏览窗口（`incognito: false`）中匹配目标地址的必要 Cookie 并经本机内存通道传给 Solen 桌面端。您可随时在扩展弹窗中撤销单个或全部站点授权。
- **无痕/私密窗口严格隔离**：
  - 站点 Cookie 授权功能**绝不读取**任何无痕/私密窗口的 Cookie；
  - 在无痕/私密窗口中修改视频悬浮条开关仅对当次会话生效，**绝不写入** `storage.local`；
  - 批量下载链接严格按目标源（origin）隔离跨站 Cookie，且拒绝在 `HTTPS -> HTTP` 降级重定向时附带凭据；
  - 完整遵循 Firefox Multi-Account Containers 容器隔离。
- **本机留存提醒**：无痕/私密浏览的保护范围限于浏览器本身。一旦您主动将任务发送至本机 Solen 桌面端，桌面端会在您本机保存下载文件与任务记录；无痕来源的敏感请求头仅驻留宿主内存不落盘。

### 4. 本地存储与删除
- 扩展仅在您的浏览器本地 `storage.local` 中保存基础偏好（按站点悬浮条可见性、已授权的普通窗口域名列表）。
- 您可随时在扩展弹窗中一键撤销全部站点授权，或卸载扩展以清除全部本地存储数据。

### 5. 联系方式与开源审计
- 如对本隐私政策有疑问或安全反馈，请通过 GitHub Issues 联系我们：<https://github.com/solen-app/extension/issues>。

---

## English Version

Solen Browser Extension (for Chrome, Microsoft Edge, and Firefox) is the official companion extension for the Solen desktop download manager. It is designed around strict local-only communication, least-privilege permissions, and zero telemetry.

### 1. No Data Collection
- We **do not collect, transmit to developer or third-party servers, store in the cloud, or sell** any personal information, browsing history, download history, cookies, or device identifiers.
- The extension contains **no ads, no analytics SDKs, and no telemetry or automatic crash reporting**.
- The extension loads **no remotely hosted code**; all code is bundled and auditable inside the extension package.

### 2. Local Native Messaging Handoff
- Only when you initiate a download, use the context menu, or enable automatic download takeover does the extension transmit the target URL, referring page (`Referer`), browser `User-Agent`, suggested filename, and matching request headers strictly over local browser **Native Messaging** to the **Solen desktop application installed on your own computer** (`org.solenapp.solen`).
- In regular browser windows, the extension may inspect HLS/DASH playlists locally to detect available video qualities and DRM protection (DRM-protected streams are explicitly disabled for download).

### 3. Per-Site Cookie Authorization & Private Window Isolation
- **Normal Windows Only**: Site cookie authorization only reads matching cookies from regular browser windows (`incognito: false`) after your explicit per-site confirmation in the extension popup, and sends them in memory to the local Solen desktop app. You can revoke any or all authorized sites at any time.
- **Strict Private/Incognito Isolation**:
  - Private/incognito window cookies are **never** accessed for site cookie authorization;
  - Toggling per-site preferences in a private/incognito window stays in memory for that session only and is **never** persisted to `storage.local`;
  - Batch link handoffs strictly isolate cookies per target origin and block credential transmission on `HTTPS -> HTTP` downgrades;
  - Firefox Multi-Account Containers (`cookieStoreId`) isolation is strictly respected.
- **Local Desktop Storage Notice**: Private browsing applies within your browser. Once you explicitly send a download task to your local Solen desktop app, the desktop app may keep a local task history entry and the downloaded file on your computer, while private sign-in headers remain in memory only and are never written to disk.

### 4. Local Preferences & Deletion
- The extension stores only local preferences in `storage.local` (per-site floating bar toggles and explicitly authorized normal-window domains).
- You can revoke all authorized sites with one click in the popup or uninstall the extension to remove all stored data immediately.

### 5. Contact & Open-Source Verification
- Source code: <https://github.com/solen-app/extension>
- Privacy questions or security reports: <https://github.com/solen-app/extension/issues>
