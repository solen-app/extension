# 浏览器扩展连接局域网 `solen-daemon` 设计评估（面向 `v0.10.0`）

本文档配合 Solen 主路线 `v0.10.0`（无头服务 `solen-daemon` 与 Docker / NAS 部署），评估当用户当前设备**未安装或未运行本机 Solen 桌面端**时，浏览器扩展如何安全、可控地将下载任务与网页媒体投递至局域网已配对的 `solen-daemon` 实例。

---

## 一、目标场景与边界

### 1.1 目标场景
- 用户在公司电脑、Chromebook 或轻薄本的浏览器中浏览网页，本地未运行桌面端 Solen，但家庭/内网 NAS 上常驻运行 `solen-daemon`（Docker 容器或 Linux 无头服务）。
- 用户通过扩展弹窗将浏览器与一台或多台局域网 `solen-daemon` 实例完成一次显式配对后，可将文件直链、右键全部链接或网页媒体流直接投递至远端 `solen-daemon` 队列执行，断网或合盖不影响远端继续下载。

### 1.2 明确不做的事
- **不开放无鉴权局域网发现/自动接管**：严禁通过 mDNS / 端口扫描自动静默连接未配对实例。
- **不将浏览器扩展变成远程文件管理器**：写路径仍由 `solen-daemon` 服务端按配对时锁定的可写根目录白名单强约束，扩展不可越权指定宿主机任意绝对路径。
- **不破坏本机桌面端优先原则**：当本机 Native Messaging 宿主在线时默认优先投递本机，远端模式为显式切换的可选目标（Target Switcher），并在弹窗顶栏以清晰徽章标明当前投递目标（`本机 Solen` vs `远端实例名`）。
- **无痕 / 私密窗口隔离红线不变**：无痕窗口禁止写入任何配对配置、禁止触发自动远端 Cookie 授权；手动投递时若远端链路非 HTTPS（见第四节），禁止附带 `Cookie` 与 `Authorization` 凭据头。

---

## 二、通信协议设计与复用

### 2.1 传输层选型对比

| 候选方案 | 优点 | 缺点与限制 | 结论 |
|---|---|---|---|
| **HTTPS JSON-RPC / REST + 可选 WSS** | 复用浏览器原生 `fetch` / `WebSocket`；完美契合 MV3 Service Worker / Event Page 按需唤醒模型（无需常驻长连接）；可穿过反向代理（Caddy / Nginx / Tailscale / Cloudflare Tunnel） | 局域网裸 IP 无公信证书时需妥善处理 TLS / 混合内容边界 | **采用（首选）** |
| 纯 WebSocket 常驻连接 | 支持服务端实时推送 | MV3 Service Worker 30 秒空闲自动挂起会导致频繁断连重连，耗电且不稳定 | 仅用于弹窗打开时的状态订阅，不作后台常驻通道 |
| 复用 `aria2` JSON-RPC 2.0 | 生态已有现成客户端 | 缺乏 Solen 专属的 `choose_video`、`download_batch`（带 `headerTable` 压缩）、站点规则同步与版本能力协商语义 | 不采用；扩展仍说 Solen 原生桥接协议 |

### 2.2 协议信封复用（与 Native Messaging v2 对齐）

为避免在扩展端维护第二套业务逻辑，远端通道直接复用 `src/shared/native.js` 的请求-响应语义，通过 `BridgeTransport` 抽象将底层传输与上层协议解耦：

- **本地传输（现有）**：
  - Chrome / Edge / Firefox：`runtime.connectNative("org.solenapp.solen")`；
  - Safari：`runtime.sendNativeMessage("app.solen.desktop.safari", message)`。
- **远端传输（`v0.10.0` 新增）**：
  - 端点：`POST <daemonOrigin>/api/v1/extension/rpc`（单条 JSON 请求体，复用 `hello` / `download` / `download_batch` / `choose_video` / `get_rules`）；
  - 请求头：
    - `Content-Type: application/json`
    - `Authorization: Bearer <device_token>`
    - `X-Solen-Client: extension/<version>`
    - `X-Solen-Protocol: 2`
  - 响应体：沿用 `{ ok, accepted, appRunning, hostVersion, minExtensionVersion, protocolVersion, capabilities, ... }` 字段，新增 `instanceKind: "daemon"` 与 `instanceName` 供弹窗展示；
  - 能力降级：若远端实例未宣告 `site_cookies` 或当前链路未启用 TLS，扩展自动关闭 `site_cookies` 能力位与自动接管敏感头透传。

---

## 三、配对与鉴权方案

### 3.1 配对流程（一次性配对码，复用 `v0.10.0` 扫码机制）
1. 用户在 `solen-daemon` Web 控制台或 CLI 生成一次性配对凭证（有效期 3 分钟、单次消费）：包含 `origin`（如 `https://nas.home.arpa:8443` 或字面量内网地址 `http://192.168.1.10:19420`）、`pairCode`（高熵随机码）与**应用层实例身份公钥指纹 `serverKeyFingerprint`**（`solen-daemon` 持有的 Ed25519 公钥 SHA-256；注意 WebExtension `fetch()` API 无法读取对端 TLS 证书 SPKI，因此实例身份验真须在应用层由服务端对挑战随机数签名，扩展通过 Web Crypto 校验公钥与指纹）。
2. 用户在扩展弹窗「连接远端 Solen」页粘贴配对串（或由 Web 控制台扫码/复制）。
3. 扩展后台脚本生成 128-bit 一次性挑战 `clientNonce`，向 `POST <origin>/api/v1/pair/exchange` 提交 `{ pairCode, clientNonce, deviceName, browser, extensionVersion }`：
   - 服务端校验 `pairCode` 未过期且未被使用，立即作废 `pairCode`；
   - 服务端返回 `serverPublicKey`、`signature = Sign(serverPrivateKey, pairCode || clientNonce || origin)` 与 256-bit CSPRNG 设备令牌 `deviceToken`、`deviceId`（服务端仅存令牌哈希，支持单设备一键撤销，并限定可写根目录与最小权限集，仅允许 `download.create` 与 `status.read`，不可修改守护进程系统配置）；
   - 扩展核对 `SHA-256(serverPublicKey) === serverKeyFingerprint` 且签名验证通过后才接受并保存配对结果。
4. 扩展将 `{ instanceId, name, origin, deviceId, deviceToken, serverPublicKey, isTls, createdAt }` 存入普通配置 `storage.local`（绝不写入 `storage.sync`，防止同步到外部云端账号）。

### 3.2 撤销与防重放
- 服务端撤销设备后，所有携带该 `deviceToken` 的请求立即返回 `HTTP 401` + `{ ok: false, code: "device-revoked" }`；
- 扩展收到 `device-revoked` 后立即清除本地 `deviceToken` 并将状态切回未配对，绝不静默重试；
- 自动接管规则同步（`hello` / `get_rules`）携带请求超时（3 秒）与指数退避，远端不可达时自动放行给浏览器原生下载，维持「零丢单」铁律。

---

## 四、HTTPS、混合内容与 Private Network Access (PNA) 限制分析

浏览器对访问局域网（RFC 1918 / `127.0.0.1` / `*.local`）的约束是远端扩展落地的核心技术难点，各层面边界如下：

### 4.1 混合内容（Mixed Content）边界
- **严禁在 `content.js`（网页上下文）直连远端 daemon**：在 `https://` 网页中从内容脚本发起 `http://192.168.x.x` 请求会被浏览器混合内容策略硬拦截，且会暴露 `deviceToken` 给页面脚本风险边界。
- **全部网络请求严格收口在 Background Service Worker / Event Page**：所有远端请求均由特权扩展后台上下文发起，由扩展自身持有 `deviceToken` 并通过 `runtime.sendMessage` 向弹窗与内容脚本返回脱敏状态，彻底隔离页面脚本与混合内容策略。

### 4.2 Private Network Access (PNA) 与 CORS 预检
- Chromium（Chrome / Edge）已逐步对公网/扩展源访问私有网络地址（`10.0.0.0/8`、`172.16.0.0/12`、`192.168.0.0/16`、`fc00::/7`、`localhost`）强制实施 PNA 预检。
- **`solen-daemon` 服务端必须按浏览器源特征分层校验 `Origin`（绝不放行普通网页 `http://`/`https://` 源，亦绝不返回 `Access-Control-Allow-Origin: *`）**：
  - **Chromium（Chrome / Edge）**：扩展 ID 固定且已知，预检与正式请求均严格白名单匹配官方固定源 `chrome-extension://<官方固定 ID>`；
  - **Firefox / Safari**：Firefox 每个浏览器配置生成随机 `moz-extension://<UUID>`，Safari 在重装或重启后会轮换 `safari-web-extension://<UUID>`，且 `OPTIONS` 预检请求本身不携带 `Authorization` 头，因此无法用静态扩展 ID 白名单预匹配。服务端策略为：仅对 `Origin` 匹配 `^(?:moz-extension|safari-web-extension)://[0-9a-fA-F-]+$` 且 `Access-Control-Request-Headers` 包含 `authorization` 的 `OPTIONS` 预检原样回显该 `Origin` 并返回 `Access-Control-Allow-Private-Network: true`、`Access-Control-Allow-Credentials: false`、`Vary: Origin`；所有非 `OPTIONS` 正式请求均强制执行 `Authorization: Bearer <device_token>` 校验（配对接口 `/api/v1/pair/exchange` 仅在用户主动开启 3 分钟配对窗口且携带高熵 `pairCode` 时开放）。
- **防 DNS Rebinding**：`solen-daemon` 必须严格校验请求 `Host` 头匹配已配置的主机名白名单或本机监听接口字面 IP，拒绝未知 `Host`。

### 4.3 局域网 TLS 证书与明文 HTTP 降级策略
局域网 NAS 用户常面临两类部署环境：
1. **标准受信任 HTTPS（强烈推荐）**：经内网 ACME DNS-01 证书、Tailscale HTTPS（`*.ts.net`）或反代域名访问。浏览器原生信任证书，全程传输加密，全能力开放（支持直链、批量、媒体流及经用户显式授权的普通窗口站点 Cookie 透传）。
2. **局域网明文 HTTP（仅作受限兼容选项）**：
   - WebExtension `fetch()` API 无法绕过浏览器对不可信自签 TLS 证书的拦截（用户需先在系统钥匙串信任私有 CA，或在独立标签页确认例外）；
   - 由于浏览器扩展无法主动解析 DNS，明文 `http://` **严格仅允许字面量地址**（RFC 1918 私网 IPv4、RFC 4193 IPv6 ULA、`127.0.0.1`、`[::1]` 或 `localhost`），**禁止明文域名**（含 `*.local`），防止域名被解析至公网或遭遇 DNS Rebinding；
   - **如实告知并硬化安全边界**：明文 HTTP 下，除下载目标 URL（含查询参数中可能携带的临时签名令牌）外，`pairCode` 与 `Authorization: Bearer <device_token>` 在局域网链路中亦以明文传输，存在同网段被动窃听与会话劫持风险；因此配对页必须明确提示该风险并优先推荐 HTTPS，同时扩展端在明文 HTTP 模式下**强制禁用 `site_cookies` 能力**并**剥离所有目标站点的 `Cookie`、`Authorization` 与敏感鉴权请求头**，绝不向明文远端转发网站登录态。

---

## 五、权限最小化与商店审核合规

当前三家商店在审版本（`v1.0.x`）的 `host_permissions` 为 `["http://*/*", "https://*/*"]`（已用于内容脚本与 `webRequest`/`cookies` 媒体嗅探），但在接入远端 daemon 时仍需坚守最小权限与隐私声明透明原则：

1. **Safari 与未来收敛权限时的按需授权**：
   - 若后续在 Chromium / Firefox / Safari 推出精简权限版本，远端 daemon 源应通过 `optional_host_permissions`（在用户点击「配对远端实例」时以用户手势调用 `permissions.request({ origins: [daemonOrigin + "/*"] })`）按单实例动态申请，取消配对时立即调用 `permissions.remove(...)` 回收权限。
2. **隐私合规与商店审核说明**：
   - 明确声明远端地址完全由用户自行输入与本地配对，扩展不内置、不硬编码任何第三方远端服务器，亦不向 Solen 官方服务器上报任何下载历史或凭据。
3. **本机与远端模式清晰分离**：
   - 默认模式恒为 `local`（本机桌面端）；未显式配对远端实例时，远端模块处于零网络活动、零后台定时器的完全休眠状态。

---

## 六、分阶段实施路线（对齐 `v0.10.0`）

| 阶段 | 前置依赖 | 交付内容 |
|---|---|---|
| **M1 · 传输抽象重构** | 无（可在扩展仓独立前置） | 将 `NativeBridgeClient` 拆为 `NativeMessagingTransport`（Chromium/Firefox）、`SafariNativeTransport`（`sendNativeMessage`）与统一 `BridgeClient` 接口 |
| **M2 · Daemon 配对与 RPC** | `solen-app/solen` `v0.10.0` 落地 `/api/v1/pair/exchange` 与 `/api/v1/extension/rpc` | 扩展弹窗新增远端实例配对/切换/撤销面板，实现明文内网链路自动剥离敏感头与 PNA/CORS 联调 |
| **M3 · 端到端回归与 1.x 冻结** | Docker 多架构 `solen-daemon` 就绪 | Playwright 模拟受信任 HTTPS 与明文内网两类 daemon 桩，验证撤销立即阻断、无痕隔离、敏感头剥离与离线不丢单 |
