"""Solen 浏览器扩展校验与确定性打包工具（Chrome / Edge、Firefox 与 Safari 共用 MV3 核心源码）。

用法：
- `python scripts/browser_ext.py verify [--solen-core PATH]`：核对三端清单、固定扩展 ID 与宿主契约一致、
  三语 `_locales` 键集对齐、图标与 JS 语法；
- `python scripts/browser_ext.py build --out dist [--target TARGET]`：生成 `chromium/`、`chromium-store/`、
  `firefox/`、`safari/` 目录与确定性 `.zip` 包；
- `python scripts/browser_ext.py release --out dist/release [--tag vX.Y.Z] [--notes-out PATH]`：
  双次构建校验字节确定性，输出带版本号的 `.zip` 发行资产与 `SHA256SUMS`，并从 `CHANGELOG.md` 提取对应版本说明。
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any, cast

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_SRC = REPO_ROOT / "src"
CONTRACT_PATH = REPO_ROOT / "contract.json"
CHANGELOG_PATH = REPO_ROOT / "CHANGELOG.md"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
REQUIRED_LOCALES = ("zh_CN", "zh_TW", "en")
REQUIRED_ICONS = ("16.png", "32.png", "48.png", "128.png")
REQUIRED_SHARED_MODULES = (
    "constants.js",
    "rules.js",
    "media.js",
    "native.js",
    "batch.js",
    "overlay.js",
    "cookies.js",
    "onboarding.js",
    "i18n.js",
)
REQUIRED_PERMISSIONS = (
    "alarms",
    "contextMenus",
    "cookies",
    "downloads",
    "nativeMessaging",
    "storage",
    "tabs",
    "webRequest",
)
REQUIRED_SAFARI_PERMISSIONS = (
    "alarms",
    "contextMenus",
    "cookies",
    "nativeMessaging",
    "storage",
    "tabs",
)
FORBIDDEN_SAFARI_PERMISSIONS = (
    "downloads",
    "webRequest",
    "webRequestBlocking",
)
MANIFEST_SOURCE_FILES = (
    "manifest.chromium.json",
    "manifest.firefox.json",
    "manifest.safari.json",
)
ZIP_FIXED_TIME = (2026, 1, 1, 0, 0, 0)
MANIFEST_V3 = 3
TARGETS = ("chromium", "chromium-store", "firefox", "safari")


def chromium_extension_id_from_key(pub_key_b64: str) -> str:
    """按 Chromium 规范由 manifest `"key"`（SubjectPublicKeyInfo DER base64）计算 32 位 `a`–`p` 扩展 ID。"""
    der = base64.b64decode(pub_key_b64, validate=True)
    digest = hashlib.sha256(der).digest()[:16]
    chars: list[str] = []
    for byte in digest:
        chars.append(chr(ord("a") + (byte >> 4)))
        chars.append(chr(ord("a") + (byte & 0x0F)))
    return "".join(chars)


def _load_json_dict(path: Path) -> dict[str, Any]:
    raw: Any = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        msg = f"{path} 顶层必须是 JSON 对象"
        raise TypeError(msg)
    return cast("dict[str, Any]", raw)


def read_contract(contract_path: Path = CONTRACT_PATH) -> dict[str, str]:
    """读取 `contract.json` 中定义的跨仓库宿主通信契约常量。"""
    data = _load_json_dict(contract_path)
    return {
        "NATIVE_HOST_NAME": str(data["native_host_name"]),
        "CHROMIUM_EXTENSION_ID": str(data["chromium_extension_id"]),
        "FIREFOX_EXTENSION_ID": str(data["firefox_extension_id"]),
        "MIN_EXTENSION_VERSION": str(data["min_extension_version"]),
        "MAX_BATCH_ITEMS": str(data["max_batch_items"]),
    }


def cross_check_solen_core(core_dir: Path, contract: dict[str, str]) -> None:
    """当提供 Solen 主仓库路径时，交叉核对 `contract.json` 与 Rust 宿主常量完全一致。"""
    browser_rs = core_dir / "crates" / "app" / "src" / "browser.rs"
    intake_rs = core_dir / "crates" / "app" / "src" / "intake.rs"
    b_text = browser_rs.read_text(encoding="utf-8")
    for name in ("NATIVE_HOST_NAME", "CHROMIUM_EXTENSION_ID", "FIREFOX_EXTENSION_ID", "MIN_EXTENSION_VERSION"):
        match = re.search(rf'pub const {name}:\s*&str\s*=\s*"([^"]+)"\s*;', b_text)
        if not match or match.group(1) != contract[name]:
            actual = match.group(1) if match else None
            msg = f"Rust {name} ({actual!r}) 与 contract.json ({contract[name]!r}) 不一致"
            raise ValueError(msg)
    i_text = intake_rs.read_text(encoding="utf-8")
    m_lines = re.search(r"pub const MAX_LINES:\s*usize\s*=\s*(\d+)\s*;", i_text)
    if not m_lines or m_lines.group(1) != contract["MAX_BATCH_ITEMS"]:
        actual_lines = m_lines.group(1) if m_lines else None
        msg = f"Rust intake::MAX_LINES ({actual_lines!r}) 与 contract.json ({contract['MAX_BATCH_ITEMS']!r}) 不一致"
        raise ValueError(msg)


def read_js_constants(constants_js: Path) -> dict[str, str]:
    """从 `src/shared/constants.js` 提取宿主名、版本与批量上限常量。"""
    text = constants_js.read_text(encoding="utf-8")
    wanted = ("NATIVE_HOST_NAME", "EXTENSION_VERSION", "MIN_EXTENSION_VERSION", "MIN_HOST_VERSION")
    found: dict[str, str] = {}
    for name in wanted:
        match = re.search(rf'export const {name}\s*=\s*"([^"]+)"\s*;', text)
        if not match:
            msg = f"{constants_js} 中缺少常量 {name}"
            raise ValueError(msg)
        found[name] = match.group(1)
    max_match = re.search(r"export const MAX_BATCH_ITEMS\s*=\s*(\d+)\s*;", text)
    if not max_match:
        msg = f"{constants_js} 中缺少常量 MAX_BATCH_ITEMS"
        raise ValueError(msg)
    found["MAX_BATCH_ITEMS"] = max_match.group(1)
    return found


def _load_locale_keys(msg_file: Path) -> set[str]:
    if not msg_file.is_file():
        msg = f"缺少语言包：{msg_file}"
        raise ValueError(msg)
    data = _load_json_dict(msg_file)
    keys: set[str] = set()
    for key, entry in data.items():
        if not isinstance(entry, dict):
            msg = f"{msg_file} 中键 {key} 不是对象"
            raise TypeError(msg)
        entry_map = cast("dict[str, Any]", entry)
        message_val = entry_map.get("message")
        if not isinstance(message_val, str) or not message_val.strip():
            msg = f"{msg_file} 中键 {key} 的 message 缺失或为空"
            raise ValueError(msg)
        keys.add(key)
    return keys


def _check_locales(src: Path, manifests: list[dict[str, Any]]) -> None:
    locale_keys = {
        locale: _load_locale_keys(src / "_locales" / locale / "messages.json") for locale in REQUIRED_LOCALES
    }
    baseline = locale_keys[REQUIRED_LOCALES[0]]
    for locale in REQUIRED_LOCALES[1:]:
        diff_missing = baseline - locale_keys[locale]
        diff_extra = locale_keys[locale] - baseline
        if diff_missing or diff_extra:
            msg = (
                f"语言包 {locale} 与 {REQUIRED_LOCALES[0]} 键集不一致："
                f"缺 {sorted(diff_missing)}，多 {sorted(diff_extra)}"
            )
            raise ValueError(msg)

    msg_re = re.compile(r"__MSG_([A-Za-z0-9_]+)__")
    for manifest in manifests:
        serialized = json.dumps(manifest, ensure_ascii=False)
        for key in msg_re.findall(serialized):
            if key not in baseline:
                msg = f"manifest 引用了未定义的国际化键：__MSG_{key}__"
                raise ValueError(msg)


def _check_icons(src: Path) -> None:
    for icon in REQUIRED_ICONS:
        path = src / "icons" / icon
        if not path.is_file() or not path.read_bytes().startswith(PNG_SIGNATURE):
            msg = f"扩展图标缺失或不是合法 PNG：{path}"
            raise ValueError(msg)


def _check_js_syntax(src: Path) -> None:
    node = shutil.which("node")
    if not node:
        return
    for js_file in sorted(src.rglob("*.js")):
        result = subprocess.run([node, "--check", str(js_file)], capture_output=True, text=True, check=False)
        if result.returncode != 0:
            msg = f"JS 语法检查失败（{js_file}）：{result.stderr.strip()}"
            raise ValueError(msg)


def _check_shared_modules(src: Path) -> None:
    for mod in REQUIRED_SHARED_MODULES:
        path = src / "shared" / mod
        if not path.is_file():
            msg = f"缺少共享 JS 模块：{path}"
            raise ValueError(msg)


def _check_permissions(
    name: str,
    manifest: dict[str, Any],
    *,
    required: tuple[str, ...] = REQUIRED_PERMISSIONS,
    forbidden: tuple[str, ...] = (),
) -> None:
    perms: object = manifest.get("permissions")
    if not isinstance(perms, list):
        msg = f"{name} 缺少 permissions 数组"
        raise TypeError(msg)
    perm_set: set[str] = {p for p in cast("list[object]", perms) if isinstance(p, str)}
    missing = [p for p in required if p not in perm_set]
    if missing:
        msg = f"{name} 缺少必需权限：{missing}"
        raise ValueError(msg)
    disallowed = [p for p in forbidden if p in perm_set]
    if disallowed:
        msg = f"{name} 包含目标浏览器不支持的权限：{disallowed}"
        raise ValueError(msg)


def verify_extension(
    src: Path = EXT_SRC,
    contract_path: Path = CONTRACT_PATH,
    solen_core: Path | None = None,
) -> dict[str, str]:
    """校验浏览器扩展源码、清单、三语键集、图标与宿主契约的一致性。"""
    contract = read_contract(contract_path)
    if solen_core is not None:
        cross_check_solen_core(solen_core, contract)
    js_consts = read_js_constants(src / "shared" / "constants.js")

    chromium = _load_json_dict(src / "manifest.chromium.json")
    firefox = _load_json_dict(src / "manifest.firefox.json")
    safari = _load_json_dict(src / "manifest.safari.json")

    if (
        chromium.get("manifest_version") != MANIFEST_V3
        or firefox.get("manifest_version") != MANIFEST_V3
        or safari.get("manifest_version") != MANIFEST_V3
    ):
        msg = "Chromium、Firefox 与 Safari 清单均须为 manifest_version 3"
        raise ValueError(msg)

    _check_permissions("manifest.chromium.json", chromium)
    _check_permissions("manifest.firefox.json", firefox)
    _check_permissions(
        "manifest.safari.json",
        safari,
        required=REQUIRED_SAFARI_PERMISSIONS,
        forbidden=FORBIDDEN_SAFARI_PERMISSIONS,
    )
    safari_bg = safari.get("background")
    if (
        not isinstance(safari_bg, dict)
        or safari_bg.get("scripts") != ["background.js"]
        or safari_bg.get("type") != "module"
        or safari_bg.get("persistent") is not False
    ):
        msg = "manifest.safari.json 的 background 必须为非持久 ES module scripts: ['background.js']"
        raise ValueError(msg)
    _check_shared_modules(src)

    ver_c = chromium.get("version")
    ver_f = firefox.get("version")
    ver_s = safari.get("version")
    if not isinstance(ver_c, str) or ver_c != ver_f or ver_c != ver_s or ver_c != js_consts["EXTENSION_VERSION"]:
        msg = (
            f"扩展版本号不一致：chromium={ver_c!r}, firefox={ver_f!r}, "
            f"safari={ver_s!r}, js={js_consts['EXTENSION_VERSION']!r}"
        )
        raise ValueError(msg)

    for key in ("NATIVE_HOST_NAME", "MIN_EXTENSION_VERSION", "MAX_BATCH_ITEMS"):
        if js_consts[key] != contract[key]:
            msg = f"JS {key} ({js_consts[key]!r}) 与 contract.json ({contract[key]!r}) 不一致"
            raise ValueError(msg)

    if js_consts["MIN_HOST_VERSION"] != contract["MIN_EXTENSION_VERSION"]:
        msg = (
            f"JS MIN_HOST_VERSION ({js_consts['MIN_HOST_VERSION']!r}) 与契约最低兼容基线 "
            f"({contract['MIN_EXTENSION_VERSION']!r}) 不一致"
        )
        raise ValueError(msg)

    pub_key = chromium.get("key")
    if not isinstance(pub_key, str) or not pub_key:
        msg = "manifest.chromium.json 缺少固定扩展 ID 所需的 RSA 公钥 key"
        raise ValueError(msg)
    computed_id = chromium_extension_id_from_key(pub_key)
    if computed_id != contract["CHROMIUM_EXTENSION_ID"]:
        msg = f"Chromium 扩展 ID 不一致：算出 {computed_id}，契约为 {contract['CHROMIUM_EXTENSION_ID']}"
        raise ValueError(msg)

    bss_raw = firefox.get("browser_specific_settings")
    bss = cast("dict[str, Any]", bss_raw) if isinstance(bss_raw, dict) else {}
    gecko_raw = bss.get("gecko")
    gecko = cast("dict[str, Any]", gecko_raw) if isinstance(gecko_raw, dict) else {}
    gecko_id_raw = gecko.get("id")
    if not isinstance(gecko_id_raw, str) or gecko_id_raw != contract["FIREFOX_EXTENSION_ID"]:
        msg = f"Firefox 扩展 ID 不一致：manifest 为 {gecko_id_raw!r}，契约为 {contract['FIREFOX_EXTENSION_ID']!r}"
        raise ValueError(msg)

    _check_locales(src, [chromium, firefox, safari])
    _check_icons(src)
    _check_js_syntax(src)

    return {
        "version": ver_c,
        "min_host_version": js_consts["MIN_HOST_VERSION"],
        "chromium_id": computed_id,
        "firefox_id": gecko_id_raw,
        "native_host": contract["NATIVE_HOST_NAME"],
    }


def _resolve_build_targets(targets: tuple[str, ...] | list[str] | None) -> tuple[str, ...]:
    if not targets or "all" in targets:
        return TARGETS
    resolved: list[str] = []
    for raw in targets:
        if raw not in TARGETS:
            msg = f"未知构建目标：{raw!r}（可选：{', '.join(TARGETS)}）"
            raise ValueError(msg)
        if raw not in resolved:
            resolved.append(raw)
    return tuple(resolved)


def build_extension(
    out_dir: Path,
    src: Path = EXT_SRC,
    targets: tuple[str, ...] | list[str] | None = None,
) -> dict[str, Path]:
    """按目标浏览器生成确定性目录与 `.zip` 包（默认构建全部目标，可通过 `targets` 筛选如 `('safari',)`）。"""
    verify_extension(src)
    selected_targets = _resolve_build_targets(targets)
    out_dir.mkdir(parents=True, exist_ok=True)
    artifacts: dict[str, Path] = {}

    for target in selected_targets:
        target_dir = out_dir / target
        if target_dir.exists():
            shutil.rmtree(target_dir)
        target_dir.mkdir(parents=True)

        for item in sorted(src.rglob("*")):
            rel = item.relative_to(src)
            if rel.name in MANIFEST_SOURCE_FILES:
                continue
            dest = target_dir / rel
            if item.is_dir():
                dest.mkdir(parents=True, exist_ok=True)
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, dest)

        manifest_target = "chromium" if target == "chromium-store" else target
        manifest_src = src / f"manifest.{manifest_target}.json"
        if target == "chromium-store":
            manifest_data = _load_json_dict(manifest_src)
            manifest_data.pop("key", None)
            (target_dir / "manifest.json").write_text(
                json.dumps(manifest_data, ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
            )
        else:
            shutil.copy2(manifest_src, target_dir / "manifest.json")

        zip_path = out_dir / f"solen-extension-{target}.zip"
        with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
            for file_path in sorted(target_dir.rglob("*")):
                if file_path.is_dir():
                    continue
                rel_posix = file_path.relative_to(target_dir).as_posix()
                info = zipfile.ZipInfo(rel_posix, date_time=ZIP_FIXED_TIME)
                info.compress_type = zipfile.ZIP_DEFLATED
                info.external_attr = 0o644 << 16
                zf.writestr(info, file_path.read_bytes())

        artifacts[target] = zip_path
    return artifacts


def extract_changelog_notes(version: str, changelog_path: Path = CHANGELOG_PATH) -> str:
    """从 `CHANGELOG.md` 提取指定版本的变更说明正文。"""
    if not changelog_path.is_file():
        msg = f"缺少更新日志：{changelog_path}"
        raise ValueError(msg)
    lines = changelog_path.read_text(encoding="utf-8").splitlines()
    header_re = re.compile(rf"^## \[{re.escape(version)}\](?:\s+-\s+\d{{4}}-\d{{2}}-\d{{2}})?\s*$")
    next_section_re = re.compile(r"^## \[")
    collecting = False
    collected: list[str] = []
    for line in lines:
        if not collecting:
            if header_re.match(line):
                collecting = True
            continue
        if next_section_re.match(line):
            break
        collected.append(line)
    if not collecting:
        msg = f"{changelog_path} 中未找到版本章节 ## [{version}]"
        raise ValueError(msg)
    notes = "\n".join(collected).strip()
    if not notes:
        msg = f"{changelog_path} 中版本章节 ## [{version}] 内容为空"
        raise ValueError(msg)
    return notes + "\n"


def sha256_hex(path: Path) -> str:
    """计算文件的十六进制 SHA-256 摘要。"""
    return hashlib.sha256(path.read_bytes()).hexdigest()


def package_release(
    out_dir: Path,
    *,
    tag: str | None = None,
    notes_out: Path | None = None,
    src: Path = EXT_SRC,
    contract_path: Path = CONTRACT_PATH,
    changelog_path: Path = CHANGELOG_PATH,
) -> dict[str, str]:
    """校验版本与更新日志，双次构建核验确定性并生成带版本号的发行 `.zip` 与 `SHA256SUMS`。"""
    info = verify_extension(src=src, contract_path=contract_path)
    version = info["version"]
    expected_tag = f"v{version}"
    if tag is not None and tag != expected_tag:
        msg = f"发行标签 {tag!r} 与扩展清单版本 {expected_tag!r} 不一致"
        raise ValueError(msg)

    notes = extract_changelog_notes(version, changelog_path)
    if notes_out is not None:
        notes_out.parent.mkdir(parents=True, exist_ok=True)
        notes_out.write_text(notes, encoding="utf-8")

    if out_dir.exists():
        shutil.rmtree(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    staging_root = out_dir / ".staging"
    first = build_extension(staging_root / "first", src=src)
    second = build_extension(staging_root / "second", src=src)

    asset_hashes: dict[str, str] = {}
    asset_paths: dict[str, str] = {}
    for target in TARGETS:
        first_bytes = first[target].read_bytes()
        second_bytes = second[target].read_bytes()
        if first_bytes != second_bytes:
            msg = f"{target} 构建产物不满足字节级确定性"
            raise ValueError(msg)
        asset_name = f"solen-extension-{target}-{version}.zip"
        dest_zip = out_dir / asset_name
        dest_zip.write_bytes(first_bytes)
        asset_hashes[asset_name] = sha256_hex(dest_zip)
        asset_paths[target] = str(dest_zip)

    shutil.rmtree(staging_root)

    sums_lines = [f"{asset_hashes[name]}  {name}" for name in sorted(asset_hashes)]
    sums_path = out_dir / "SHA256SUMS"
    sums_path.write_text("\n".join(sums_lines) + "\n", encoding="utf-8")

    return {
        "version": version,
        "tag": expected_tag,
        "chromium_zip": asset_paths["chromium"],
        "chromium_store_zip": asset_paths["chromium-store"],
        "firefox_zip": asset_paths["firefox"],
        "safari_zip": asset_paths["safari"],
        "sha256sums": str(sums_path),
    }


def main(argv: list[str] | None = None) -> int:
    """命令行入口：`verify` 与 `build`。"""
    parser = argparse.ArgumentParser(description="Solen 浏览器扩展校验与打包工具")
    sub = parser.add_subparsers(dest="cmd", required=True)
    verify_p = sub.add_parser("verify", help="校验扩展清单、ID、三语与语法")
    verify_p.add_argument(
        "--solen-core",
        type=Path,
        default=Path(os.environ["SOLEN_CORE_DIR"]) if os.environ.get("SOLEN_CORE_DIR") else None,
        help="可选：Solen 主仓库路径，用于交叉核对 Rust 宿主常量",
    )
    build_p = sub.add_parser("build", help="构建 Chrome/Edge、Firefox 与 Safari 扩展包")
    build_p.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "dist",
        help="输出目录（默认 dist）",
    )
    build_p.add_argument(
        "--target",
        action="append",
        choices=[*TARGETS, "all"],
        default=None,
        help="可选：仅构建指定目标（可重复传入，默认构建全部目标）",
    )
    release_p = sub.add_parser("release", help="生成带版本号的确定性发行资产与 SHA256SUMS")
    release_p.add_argument(
        "--out",
        type=Path,
        default=REPO_ROOT / "dist" / "release",
        help="发行产物输出目录（默认 dist/release）",
    )
    release_p.add_argument(
        "--tag",
        type=str,
        default=None,
        help="可选：核对 Git 标签（须等于 v<version>）",
    )
    release_p.add_argument(
        "--notes-out",
        type=Path,
        default=None,
        help="可选：将提取自 CHANGELOG.md 的当前版本说明写入该路径",
    )
    args = parser.parse_args(argv)

    if args.cmd == "verify":
        info = verify_extension(solen_core=args.solen_core)
        sys.stdout.write(json.dumps(info, ensure_ascii=False) + "\n")
        return 0
    if args.cmd == "build":
        artifacts = build_extension(args.out, targets=args.target)
        sys.stdout.write(json.dumps({k: str(v) for k, v in artifacts.items()}, ensure_ascii=False) + "\n")
        return 0
    if args.cmd == "release":
        rel = package_release(args.out, tag=args.tag, notes_out=args.notes_out)
        sys.stdout.write(json.dumps(rel, ensure_ascii=False) + "\n")
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
