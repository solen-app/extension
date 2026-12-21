# 三家扩展商店权限最小化与合规审查说明

本文档用于 Chrome Web Store、Microsoft Edge Add-ons 与 Firefox Add-ons (AMO) 提审时向审核团队逐项说明扩展用途、权限必要性、无痕保护机制与复测方法。三语结构化字段见 [`store/listings.json`](listings.json)，独立隐私政策见 [`store/PRIVACY.md`](PRIVACY.md)（线上公开页：<https://solenapp.org/privacy#extension>）。

---

## 1. 单一用途声明（Single Purpose）

- **English (for CWS / Edge / AMO Reviewers)**:
  > This extension serves a single purpose: securely handing off user-initiated file downloads, page links, and non-DRM media streams from the browser to the locally installed Solen desktop application via Native Messaging.
- **简体中文**：
  > 本扩展仅具备单一用途：将用户在浏览器中发起的常规文件下载、网页链接与非 DRM 音视频流，通过本机 Native Messaging 安全交接给用户电脑上已安装的 Solen 桌面端应用进行下载管理。

---

## 2. 权限逐项最小化说明（8 项 API 权限 + `host_permissions`）

清单中所有权限均与单一用途直接绑定，无任何冗余或预留权限：

| 权限 | 唯一必要用途 | 隐私与安全约束 |
|---|---|---|
| `nativeMessaging` | 与本机已安装的 Solen 桌面端（固定宿主名 `org.solenapp.solen`）进行本地双向通信，发送下载任务与查询连接状态。 | 仅与本机注册宿主通信，绝不连接开发者服务器或第三方中转节点。 |
| `downloads` | 在开启自动接管且桌面端确认建单后，接管符合条件的浏览器 GET 下载并避免重复下载。 | 仅在桌面端明确返回建单成功后才取消浏览器原生下载；桌面端未运行、POST 表单、小文件或按住 `Option`/`Alt` 时 100% 放行。 |
| `cookies` | 在用户发起下载或明确按域名授权后，读取与目标下载地址精确匹配的登录 Cookie 经本机通道传给 Solen 桌面端。 | 1) 按站点授权回传严格限定普通浏览窗口（`incognito: false`），**绝不触碰无痕/私密窗口 Cookie**；2) 批量链接严格按目标源隔离跨站 Cookie，拦截 `HTTPS -> HTTP` 降级凭据；3) 遵循 Firefox Multi-Account Containers `cookieStoreId` 隔离；4) 凭据仅驻留本机内存传递，可随时在弹窗一键撤销。 |
| `webRequest` | 只读观察请求方法（追踪重定向链初始方法以确保仅接管幂等 GET）与网页音视频流（HLS/DASH/媒体文件）响应特征。 | 仅使用只读监听器（无阻塞/改写权限），不篡改网页内容、不劫持流量。 |
| `tabs` | 读取活动标签页的 URL、标题、无痕窗口标记与容器 ID，展示当前页媒体并在用户点击按钮时打开官网指引页。 | 仅按需读取当前标签页元数据，不收集、不上报浏览历史。 |
| `contextMenus` | 注册「用 Solen 下载」与「用 Solen 下载全部链接」右键菜单项。 | 仅在用户主动右键点击时触发。 |
| `storage` | 使用 `storage.local` 持久化本机偏好（如按站点关闭悬浮条、用户显式授权的普通窗口站点名单）。 | **无痕/私密窗口下严格禁止写入站点记录**（所有私密会话开关仅驻留内存，关闭即销毁）。 |
| `alarms` | 定时清理已关闭或过期的标签页媒体缓存，维持 MV3 Service Worker 轻量状态同步。 | 仅用于本地定时维护，无任何后台静默网络上报。 |
| `http://*/*`, `https://*/*` (`host_permissions`) | 在用户浏览的普通 HTTP/HTTPS 网页上识别非 DRM 音视频流、响应右键提取全部链接，并注入可按站点关闭的 Shadow DOM 视频悬浮条。 | 办公与会议网站默认静默零注入；悬浮条封装在 `closed` Shadow Root 中，全屏与画中画自动隐藏；严格检测并禁止下载 DRM 保护流。 |

---

## 3. 零远程代码加载与零遥测承诺

1. **无远程代码加载（No Remotely Hosted Code）**：
   - 所有 JavaScript、HTML、CSS 与多语言资源均 100% 静态打包在提交的扩展包内。
   - 不使用 `eval()`、`new Function()`、动态 `<script src="https://...">` 或任何远程配置脚本。
2. **零第三方统计与数据收集（Zero Telemetry & Zero Data Collection）**：
   - 扩展不集成任何分析 SDK、广告脚本或错误上报服务。
   - 不收集、不存储、不向任何外部服务器传输用户的浏览历史、下载链接、Cookie 或设备标识。
3. **开源可验证构建**：
   - 公开源码仓库：<https://github.com/solen-app/extension>
   - 仓库提供确定性构建脚本 `scripts/browser_ext.py` 与完整自动化测试 `bash scripts/check.sh`，审核员可直接从源码复现字节级一致的构建包。

---

## 4. 审核员测试指引（Reviewer Notes）

### 场景 A：无需安装桌面端的快速功能与降级核验
1. 加载扩展后点击浏览器工具栏的 Solen 图标，弹窗将自动检测本机 Native Messaging 宿主状态，并清晰显示「未安装 Solen 桌面端」引导卡片。
2. 此时在浏览器中点击任意普通文件下载，浏览器原生下载将 100% 正常工作不受阻断。
3. 打开任意包含 `<video>` 标签的非 DRM 视频网页，悬停视频右上角可看到 Shadow DOM 悬浮条；在弹窗中可切换当前网站的悬浮条开关与查看已识别的非 DRM 媒体流。

### 场景 B：搭配 Solen 桌面端的完整 Native Messaging 联调
1. 从 <https://solenapp.org/download>（或 <https://github.com/solen-app/solen/releases>）安装并启动对应平台的 Solen 桌面端。
2. Solen 启动后会自动向 Chrome / Edge / Firefox 注册 `org.solenapp.solen` Native Messaging 宿主清单（Windows 便携版可在「设置 → 浏览器扩展」点击「重新注册」）。
3. 刷新扩展弹窗，状态将变为「已连接到 Solen」，即可完整验证自动接管 GET 下载、右键单条/批量发送链接、清晰度选择与按站点授权普通窗口 Cookie（含一键撤销）。

---

## 5. 三家商店固定标识对照

| 商店 / 平台 | 固定标识 | 提审入口 |
|---|---|---|
| Chrome Web Store | 扩展 ID：`pmollacndcnpihhfnhlmakahlehhinhg`（由 `manifest.chromium.json` 内 RSA 公钥 `key` 确定性锁定） | <https://chrome.google.com/webstore/devconsole/> |
| Microsoft Edge Add-ons | 扩展 ID：`pmollacndcnpihhfnhlmakahlehhinhg`（与 Chrome 共用确定性 Chromium MV3 包） | <https://partner.microsoft.com/en-us/dashboard/microsoftedge/overview> |
| Firefox Add-ons (AMO) | 扩展 ID：`browser-extension@solenapp.org`（`strict_min_version: 115.0`） | <https://addons.mozilla.org/developers/addon/submit/distribution> |
