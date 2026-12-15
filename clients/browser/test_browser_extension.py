import json
import re
from pathlib import Path

from package_firefox import build_firefox_package


ROOT = Path(__file__).resolve().parent


def test_chromium_manifest_declares_required_permissions():
    manifest = json.loads((ROOT / "manifest.json").read_text())
    assert manifest["manifest_version"] == 3
    assert {"alarms", "storage", "tabs", "scripting"} <= set(manifest["permissions"])
    assert "<all_urls>" in manifest["host_permissions"]
    assert manifest["background"]["service_worker"] == "background.js"


def test_firefox_package_uses_supported_background_scripts(tmp_path):
    build_firefox_package(tmp_path)
    manifest = json.loads((tmp_path / "manifest.json").read_text())
    assert manifest["manifest_version"] == 3
    assert manifest["background"]["scripts"] == ["background.js"]
    assert "service_worker" not in manifest["background"]
    assert "connect-src http: https:" in manifest["content_security_policy"]["extension_pages"]
    assert all((tmp_path / filename).is_file() for filename in ("background.js", "options.html", "options.js"))


def test_background_tracks_domains_and_draws_blocking_overlay():
    source = (ROOT / "background.js").read_text()
    assert 'app_id: `website:${current.domain}`' in source
    assert 'tracker.kind !== "website"' in source
    assert 'domain.endsWith(`.${tracker.app_id}`)' in source
    assert 'id = "timetrack-blocking-overlay"' in source
    assert "chrome.tabs.onActivated" in source
    assert "chrome.windows.onFocusChanged" in source
    assert re.search(r"chrome\.alarms\.create\(ALARM_NAME,\s*\{\s*periodInMinutes:\s*1\s*\}", source)
    assert "display_name: current.displayName" in source
    assert "icon_url: current.iconUrl" in source
    assert "tracker.category_enabled" in source


def test_firefox_pairing_runs_in_background_and_unpaired_client_stays_quiet():
    background = (ROOT / "background.js").read_text()
    options = (ROOT / "options.js").read_text()
    assert 'message?.type === "pair"' in background
    assert "async function pairBrowser(payload)" in background
    assert "if (!(await credentials())) return;" in background
    assert 'type: "pair"' in options
    assert "fetch(" not in options


def test_firefox_manifest_allows_api_connections():
    manifest = json.loads((ROOT / "manifest.firefox.json").read_text())
    assert "connect-src http: https:" in manifest["content_security_policy"]["extension_pages"]
