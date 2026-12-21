"""三家商店物料合规校验（含 <= 132 字符上限、权限对齐与 PNG 尺寸）及 Playwright 截图渲染测试。"""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

import store_assets


def test_verify_store_assets_passes_on_repository_store_dir() -> None:
    result = store_assets.verify_store_assets()
    assert set(result["locales"].keys()) == {"zh-CN", "zh-TW", "en"}
    for loc, stats in result["locales"].items():
        assert stats["title_len"] <= store_assets.MAX_TITLE_CHARS, loc
        assert stats["short_description_len"] <= store_assets.MAX_SHORT_DESCRIPTION_CHARS, loc
    assert result["permissions_count"] == 9
    assert result["screenshots"] == {
        spec.filename: f"{spec.width}x{spec.height}" for spec in store_assets.EXPECTED_SCREENSHOTS
    }


def test_verify_store_assets_rejects_short_description_over_132_chars(tmp_path: Path) -> None:
    fake_store = tmp_path / "store"
    shutil.copytree(store_assets.STORE_DIR, fake_store)
    listings_path = fake_store / "listings.json"
    data = json.loads(listings_path.read_text(encoding="utf-8"))
    data["locales"]["en"]["short_description"] = "x" * 133
    listings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    with pytest.raises(ValueError, match="132"):
        store_assets.verify_store_assets(fake_store)


def test_verify_store_assets_rejects_missing_permission_justification(tmp_path: Path) -> None:
    fake_store = tmp_path / "store"
    shutil.copytree(store_assets.STORE_DIR, fake_store)
    listings_path = fake_store / "listings.json"
    data = json.loads(listings_path.read_text(encoding="utf-8"))
    del data["locales"]["zh-CN"]["permissions"]["cookies"]
    listings_path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    with pytest.raises(ValueError, match="cookies"):
        store_assets.verify_store_assets(fake_store)


def test_render_store_screenshots_produces_exact_1280x800_and_640x400_pngs(tmp_path: Path) -> None:
    subset = (
        store_assets.EXPECTED_SCREENSHOTS[0],
        store_assets.EXPECTED_SCREENSHOTS[-1],
    )
    out = store_assets.render_store_screenshots(tmp_path, specs=subset)
    assert out == {
        "01-media-and-takeover-1280x800.png": "1280x800",
        "promo-tile-640x400.png": "640x400",
    }
    for spec in subset:
        assert store_assets.read_png_dimensions(tmp_path / spec.filename) == (spec.width, spec.height)
