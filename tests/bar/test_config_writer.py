import hashlib
from pathlib import Path

import yaml

from core.config_writer import consume_expected_hash, patch_bar_widgets, save_bar_widgets

SAMPLE_CONFIG = """\
# Top-level comment
watch_config: true
watch_stylesheet: true

bars:
  primary-bar:
    enabled: true
    screens: ["*"]
    widgets:
      left:
        # Home button
        - "home"
        - "komorebi_workspaces" # ws comment
      center:
        - "clock"
      right: [] # empty right
  secondary-bar:
    enabled: true
    widgets:
      left:
        - "clock"

widgets:
  weather:
    type: "yasb.weather.WeatherWidget"
    options:
      api_key: "$env:YASB_WEATHER_API_KEY"
"""


def test_patch_preserves_comments_env_vars_and_other_bars():
    order = {
        "left": ["komorebi_workspaces"],
        "center": ["clock", "home"],
        "right": [],
    }
    patched = patch_bar_widgets(SAMPLE_CONFIG, "primary-bar", order)
    assert patched is not None

    assert "# Top-level comment" in patched
    assert "# Home button" in patched
    assert "# ws comment" in patched
    assert "# empty right" in patched
    assert '"$env:YASB_WEATHER_API_KEY"' in patched

    loaded = yaml.safe_load(patched)
    assert loaded["bars"]["primary-bar"]["widgets"] == order
    assert loaded["bars"]["secondary-bar"]["widgets"] == {"left": ["clock"]}


def test_patch_handles_flow_lists_and_missing_zones():
    text = """\
bars:
  main:
    widgets:
      left: [a, b] # inline comment
      right: [c]
"""
    order = {"left": ["b"], "center": ["a"], "right": ["c"]}
    patched = patch_bar_widgets(text, "main", order)
    assert patched is not None
    assert "left: [b] # inline comment" in patched

    loaded = yaml.safe_load(patched)
    assert loaded["bars"]["main"]["widgets"] == order


def test_patch_preserves_crlf_line_endings():
    crlf = SAMPLE_CONFIG.replace("\n", "\r\n")
    order = {"left": ["home"], "center": ["komorebi_workspaces", "clock"], "right": []}
    patched = patch_bar_widgets(crlf, "primary-bar", order)
    assert patched is not None
    assert "\r\n" in patched
    assert "\n" not in patched.replace("\r\n", "")


def test_patch_returns_none_on_unsupported_layout():
    inline_widgets = """\
bars:
  main:
    widgets: {left: [a], center: [], right: []}
"""
    assert patch_bar_widgets(inline_widgets, "main", {"left": [], "center": ["a"], "right": []}) is None
    assert patch_bar_widgets(SAMPLE_CONFIG, "missing-bar", {"left": [], "center": [], "right": []}) is None


def test_save_bar_widgets_writes_file_and_registers_expected_hash(tmp_path: Path):
    cfg = tmp_path / "config.yaml"
    cfg.write_bytes(b"\xef\xbb\xbf" + SAMPLE_CONFIG.encode("utf-8"))

    order = {"left": ["komorebi_workspaces", "home"], "center": ["clock"], "right": []}
    assert save_bar_widgets("primary-bar", order, path=str(cfg))

    raw = cfg.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    digest = hashlib.md5(raw).hexdigest()
    assert consume_expected_hash(digest) is True
    assert consume_expected_hash(digest) is False

    loaded = yaml.safe_load(raw[3:].decode("utf-8"))
    assert loaded["bars"]["primary-bar"]["widgets"] == order
