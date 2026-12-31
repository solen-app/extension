# 更新日志

面向使用者与扩展商店审核的变更记录。每个版本一节，标题格式为 `## [X.Y.Z] - YYYY-MM-DD`，发版时该节内容自动提取为 GitHub Release 说明。

## [1.1.0] - 2027-01-01

### 登录态自动接管修复、弹窗精简与本机即时推送通道

- **修复需要登录态的下载被接管后丢失 Cookie 与鉴权头**（[#39](https://github.com/solen-app/extension/issues/39)、[#40](https://github.com/solen-app/extension/pull/40)）：通过 `webRequest.onBeforeSendHeaders`（Chromium `extraHeaders` + Firefox 兼容）建立独立下载请求头 TTL 缓存，完整捕获浏览器实发的 `Cookie`、`Authorization`、`Referer` 与 `Origin`，解决 `rel="noopener noreferrer"`、`SameSite=Strict`、隐藏 `<iframe>` 与 HTTP Basic Auth 等场景的登录态丢失问题；同时补齐权威空 Cookie 区分、CHIPS 分区隔离、非 ASCII Cookie 清洗、HTTPS→HTTP 明文降级拦截与 `scoped_cookies` 协议能力协商。
- **安装即默认全自动托管本机站点登录态并简化弹窗**（[#41](https://github.com/solen-app/extension/issues/41)、[#42](https://github.com/solen-app/extension/pull/42)）：彻底移除弹窗内「允许向 Solen 提供此网站的登录状态」开关、已授权站点管理列表及待审批确认卡片，收到本机 Solen 桌面端查询时自动按目标 URL 返回普通窗口最小必要 Cookie（继续严守无痕窗口隔离与 HTTPS→HTTP 明文降级拦截），并在桌面端支持 `cookie_push` 能力时维护轻量级即时推送通道以消除人工审批与等待延迟。
- **商店同步与向后兼容**：本版本与 Chrome Web Store、Microsoft Edge Add-ons 及 Mozilla AMO 公开商店同步发布，保持向后兼容 `Solen >= 0.7.1`（跨子域 `scoped_cookies` 与即时 `cookie_push` 能力将在桌面端升级至 `v0.9.0+` 后自动握手启用；桌面端下载与文档见 `https://solenapp.org/`）。

## [1.0.6] - 2026-12-28

### 同链接重复点击与客户端重定向下载自动接管修复

- **修复同一链接 30 秒内再次点击自动接管失效**（[#36](https://github.com/solen-app/extension/issues/36)、[#37](https://github.com/solen-app/extension/pull/37)）：在 `DownloadRequests.candidate()` 中跳过已归属历史下载项（`downloadId !== item.id`）的缓存记录，避免阻断后续崭新 GET 请求的匹配，同时保持单次网络请求不被重复消费、并发新 GET 不误杀在途交接、晚到同址 POST 仍严格 fail-closed。
- **修复欢迎页客户端重定向（如 OBS 下载页）无法自动接管**（[#36](https://github.com/solen-app/extension/issues/36)、[#37](https://github.com/solen-app/extension/pull/37)）：适配 Chromium 将页面内 `window.location.href` 与 `<meta http-equiv="refresh">` 跳转写入 `DownloadItem.url`（前驱文档页）+ `DownloadItem.finalUrl`（实际下载地址）的客户端重定向机制，在无服务端 3xx 前驱冲突、最终地址唯一且全链路 GET，并核验同标签页同 Cookie Store 已响应文档页（或同源活跃文档）的前提下可靠衔接接管；完整保留前驱页 `Option`/`Alt` 临时放行、排除站点、HTTPS 降级检测与跨站 `sub_frame` Cookie 隔离。
- **商店同步与向后兼容**：本版本与 Chrome Web Store、Microsoft Edge Add-ons 及 Mozilla AMO 公开商店同步发布，保持兼容 `Solen >= 0.7.1`（桌面端下载与文档见 `https://solenapp.org/`）。

## [1.0.5] - 2026-12-26

### 跨源重定向下载自动接管修复

- **修复同源 `<a download>` 触发跨源 3xx 重定向时自动接管失效**（[#31](https://github.com/solen-app/extension/issues/31)、[#32](https://github.com/solen-app/extension/pull/32)）：针对使用同源下载链接经 307/302 跨源跳转至 GitHub Releases 或 CDN（如 `zed.dev` 下载页）的场景，在 `onHeadersReceived` 提取并归一化 `Location` 响应头，于同标签页、同 Cookie Store、`other -> main_frame` 跨源且 3 秒无歧义窗口内衔接切换后的 `requestId`，完整继承全链路 GET 校验、排除站点、`Option`/`Alt` 临时放行与 HTTPS 降级检测；发生并发抢占或歧义多前驱时强制 fail-closed 放行给浏览器，并补齐单元测试与真实 Chromium Playwright 端到端回归测试。
- **商店同步与向后兼容**：本版本与 Chrome Web Store、Microsoft Edge Add-ons 及 Mozilla AMO 公开商店同步发布，保持兼容 `Solen >= 0.7.1`（桌面端下载与文档见 `https://solenapp.org/`）。

## [1.0.4] - 2026-12-25

### Firefox Add-ons 公开商店正式同步与 Safari 资源包支持

- **Firefox Add-ons (AMO) 公开商店全量追平**（[#29](https://github.com/solen-app/extension/pull/29)）：随 AMO 首次人工审核通过（`status: public`），发布流水线已切换为默认提交 Firefox Add-ons 公开商店（`listed`），官网（`https://solenapp.org/extensions/firefox/`）亦已同步上线官方商店一键安装入口；本版本一次性将公开商店在架版本追平至最新代码（包含 `1.0.2` / `1.0.3` 全部多视频悬浮条、多语言与清单优化），并与 Chrome Web Store、Microsoft Edge Add-ons 同步发布。
- **macOS Safari Web Extension 确定性构建支持**（[#28](https://github.com/solen-app/extension/pull/28)）：新增 `manifest.safari.json`、单次原生消息通道与按 Cookie Store 分类逻辑，输出确定性 Safari Web Extension 资源包供 macOS 桌面端 `.appex` 封装复用。

## [1.0.3] - 2026-12-23

### 商店标题升级、Manifest 元数据补齐与官网入口优化

- **三语名称升级与清单元数据补齐**（[#26](https://github.com/solen-app/extension/issues/26)）：在 `manifest.chromium.json` 与 `manifest.firefox.json` 中补齐 `"short_name": "Solen"` 与 `"homepage_url": "https://solenapp.org/"`；将简中、繁中、英文三语扩展名称与商店标题升级为更具功能辨识度的版本（`Solen — 高速下载接管与网页视频下载` / `Solen — 高速下載接管與網頁影片下載` / `Solen — Download Manager & Video Downloader`）。
- **简介与商店详情补齐官网下载入口**：在三语 `extDescription` 与 `short_description` 中加入官方域名 `solenapp.org`（严格控制在 132 字符以内），并在 `store/listings.json` 三语详情首段补充官网首页与跨平台桌面端下载页直链，文末补充桌面端/扩展开源仓库与隐私政策地址。
- **Chrome Web Store 待审替换开关**：为 `scripts/store_publish.py chrome` 新增可选参数 `--replace-pending`（对应 `release.yml` `workflow_dispatch` 布尔输入 `replace_chrome_pending`，默认 `false`），仅在显式开启时调用 Chrome Web Store API v2 `:cancelSubmission` 取消待审版本并立即上传发布新包，默认保持安全跳过不变。

## [1.0.2] - 2026-12-22

### 多视频信息流悬浮按钮、宿主诊断、本地化与媒体嗅探修复

- **多站点视频悬浮按钮稳定显示与单视频精准归属**（[#18](https://github.com/solen-app/extension/issues/18)、[#19](https://github.com/solen-app/extension/pull/19)）：解除 MSE（`blob:`）视频仅限单 `<video>` 页面挂载的限制，引入通用多视频精准归属（媒体 ID Token、分辨率与时长、播放活跃时间窗口及顶层同源卡片永久链接降级），确保多视频信息流中每个视频都能稳定显示且仅展示自身媒体流；在非静默站点默认以低干扰轻量态可见，穿透透明交互遮罩层，并修复 Service Worker 冷启动竞态与 SPA 动态视频节点监听。
- **Native Messaging `forbidden` 精准诊断**：新增 `host_forbidden` 诊断状态，明确区分「未安装桌面端」与「当前扩展 ID 未在旧版桌面端白名单中」，引导升级 Solen 桌面端至 `v0.7.7+`；同时明确手动解压加载请使用带固定 ID 的 `solen-extension-chromium-<version>.zip`，`solen-extension-chromium-store-<version>.zip` 仅供 Chrome / Edge 商店提审。
- **多语言归一化与精准词典回退**：新增 `src/shared/i18n.js` 规范化 `zh-CN` / `zh-Hans-CN` / `zh-SG` / `zh`（简体中文）与 `zh-TW` / `zh-HK` / `zh-Hant`（繁體中文）标签，弹窗在浏览器未精确命中对应 `_locales` 目录时自动加载精准词典回退。
- **过滤极小二进制 `.mp4` init/Range 碎片**：在网络嗅探阶段解析 `Content-Range` 获取完整资源总大小，滤除 `< 8 KiB` 的 fMP4 初始化分段与 Range 探测碎片，同时完整保留合法 `.m3u8` / `.mpd` 文本清单。

## [1.0.1] - 2026-12-21

### 商店发行包与 AMO 公开目录提审增强

- `scripts/browser_ext.py` 确定性构建与发行流水线新增 `solen-extension-chromium-store-<version>.zip`（自动剥离 `manifest.json` 中的 `key` 字段，直接适配 Chrome Web Store 与 Microsoft Edge Add-ons 商店上传要求），同时继续保留带确定性公钥的离线解压包 `solen-extension-chromium-<version>.zip`。
- 加固 `release.yml` 在 `publish_amo_listed=true` 补提 Firefox 公开商店审核时的幂等保护，自动跳过已签出的自托管 `.xpi` 避免重复提交冲突，并用本版本正式提交 Mozilla AMO 公开商店（`listed`）审核。

## [1.0.0] - 2026-12-21

Solen 浏览器扩展正式面向 Chrome Web Store、Microsoft Edge Add-ons 与 Firefox Add-ons (AMO) 三家官方商店发布的首个正式版本，继续保持双端固定扩展 ID（Chromium `pmollacndcnpihhfnhlmakahlehhinhg`、Firefox `browser-extension@solenapp.org`）与 `>= 0.7.1` 桌面端向后兼容。

### 商店首发与官方签名自动更新

- 完整接入 Mozilla AMO API v5 自托管官方签名 `.xpi` 与 `updates.json` 自动更新清单（[#4](https://github.com/solen-app/extension/issues/4)、[#11](https://github.com/solen-app/extension/pull/11)），并新增 AMO 公开商店（`listed`）一键提审流程（[#14](https://github.com/solen-app/extension/pull/14)）。
- 在 `store/` 目录版本化维护 Chrome / Edge / Firefox 三家商店的简体中文、繁體中文与 English 物料、逐项权限最小化审查说明、独立隐私政策与 Playwright 标准尺寸展示图，全部纳入 `scripts/check.sh` 自动化校验（[#5](https://github.com/solen-app/extension/issues/5)、[#12](https://github.com/solen-app/extension/pull/12)）。

## [0.8.0] - 2026-12-21

自 `0.8.0` 起，Solen 浏览器扩展由独立仓库 [`solen-app/extension`](https://github.com/solen-app/extension) 维护与发布，采用独立语义化版本节奏。本版本保持固定扩展 ID（Chromium `pmollacndcnpihhfnhlmakahlehhinhg`、Firefox `browser-extension@solenapp.org`）与最低宿主兼容线 `0.7.1` 不变，连接已发版旧桌面端时按握手能力自动平滑降级。

### 站点授权 Cookie 与流清单透传

- 新增 Native Messaging 协议 v2 双向能力协商，支持桌面端按需请求目标站点的普通窗口登录态 Cookie（[#1](https://github.com/solen-app/extension/issues/1)、[#7](https://github.com/solen-app/extension/pull/7)）。
- 首次读取某注册域（`eTLD+1`）前须经用户在扩展弹窗中明确授权（支持「仅本次」「允许此网站」「拒绝」，并可随时单站或一键全部撤销）；严格仅查询普通默认 Cookie Store，物理隔离无痕/私密窗口与 Firefox 多账号容器，拦截公共后缀跨租户授权及 HTTPS 到 HTTP 的明文降级请求，使桌面端解析插件无需声明 `browser-cookies` 即可留在操作系统沙盒内运行。
- 交接网页嗅探到的非 DRM HLS / DASH 流时，在单帧预算内可选附带浏览器内存中已捕获的播放列表上下文（`streamManifest`），避免单次消费签名链接在桌面端二次探测时失效。

### 视频悬浮条清晰度直选与办公站点默认静默

- 页面 `<video>` 右上角 Shadow DOM 悬浮操作条在识别出多档清晰度时，支持下拉直接选定目标清晰度一键发送至 Solen 下载，自动区分音视频合流子清单直下与分离音轨主清单画质提示（[#2](https://github.com/solen-app/extension/issues/2)、[#8](https://github.com/solen-app/extension/pull/8)）。
- 内置在线会议、协同文档、云桌面、网页邮箱与在线剪辑等高频非下载域名默认静默名单（支持在扩展弹窗中按站点手动开启；无痕窗口下的站点开关仅驻留内存、绝不落盘），并在全屏与画中画模式下自动隐藏，不遮挡原生播放控件。

### 桌面端四态诊断引导与双引擎自动化测试

- 扩展先于桌面端安装或连接未就绪时，弹窗精准区分并引导四类状态：未安装 Solen 桌面端（提供对应操作系统安装包直达入口）、桌面端已安装但未运行、Windows 便携版尚未执行首次宿主注册、桌面端或扩展版本低于最低兼容线；所有外部引导链接严格锁定 `https://solenapp.org` 官方 HTTPS 白名单（[#3](https://github.com/solen-app/extension/issues/3)、[#9](https://github.com/solen-app/extension/pull/9)）。
- CI 接入 Playwright 无头 Chromium 与 Firefox 双引擎端到端测试，覆盖四态未就绪诊断弹窗、closed Shadow DOM 视频悬浮条交互与全屏隐藏、跨源链接采集、流清单透传及站点 Cookie 授权闭环。
