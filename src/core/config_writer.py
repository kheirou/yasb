"""Write a bar's widget order back to config.yaml without disturbing the rest of the file.

PyYAML would strip every comment and reformat the file, so the lists under
``bars.<name>.widgets.{left,center,right}`` are patched as text instead. The patched text is parsed
again and compared with the original document, and anything unexpected leaves the file untouched.
"""

import copy
import hashlib
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import yaml

ZONES = ("left", "center", "right")

_KEY = re.compile(
    r"""^(?:"(?P<dq>[^"]*)"|'(?P<sq>[^']*)'|(?P<bare>[^\s:#'"\[\]{},&*!|>%@`-][^:#]*?))\s*:(?:\s+(?P<value>.*))?$"""
)
_COMMENT = re.compile(r"\s+#.*$")
_PLAIN = re.compile(r"^[A-Za-z_][A-Za-z0-9_\-.]*$")
_RESERVED = {"true", "false", "yes", "no", "on", "off", "null", "y", "n"}

_lock = threading.Lock()
_expected_hashes: set[str] = set()


def consume_expected_hash(digest: str) -> bool:
    """True once for a config hash that this module wrote, so the file watcher can skip the reload."""
    with _lock:
        if digest in _expected_hashes:
            _expected_hashes.discard(digest)
            return True
    return False


def _content(line: str) -> bool:
    stripped = line.strip()
    return bool(stripped) and not stripped.startswith("#")


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _parse_key(line: str) -> tuple[int, str, str] | None:
    stripped = line.lstrip(" ")
    if not stripped or stripped.startswith(("#", "-")):
        return None
    match = _KEY.match(stripped.rstrip())
    if match is None:
        return None
    key = match.group("dq") or match.group("sq") or (match.group("bare") or "").strip()
    return _indent(line), key, match.group("value") or ""


def _block_end(lines: list[str], start: int, indent: int, dash_ok: bool = False) -> int:
    """One past the last line that belongs to the block opened by ``lines[start]``."""
    end = start + 1
    for i in range(start + 1, len(lines)):
        line = lines[i]
        if not _content(line):
            continue
        current = _indent(line)
        if current > indent or (dash_ok and current == indent and line.lstrip().startswith("-")):
            end = i + 1
        else:
            break
    return end


def _find_key(lines: list[str], lo: int, hi: int, key: str) -> int | None:
    child_indent: int | None = None
    for i in range(lo, hi):
        if not _content(lines[i]):
            continue
        current = _indent(lines[i])
        if child_indent is None:
            child_indent = current
        if current != child_indent:
            continue
        parsed = _parse_key(lines[i])
        if parsed is not None and parsed[1] == key:
            return i
    return None


def _scalar(name: str) -> str:
    if _PLAIN.match(name) and name.lower() not in _RESERVED:
        return name
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


@dataclass
class _Zone:
    line: int
    end: int
    indent: int
    flow: bool
    names: list[str]
    items: list[list[str]] = field(default_factory=lambda: [])
    trailing: list[str] = field(default_factory=lambda: [])
    comment: str = ""


def _parse_zone(lines: list[str], line: int, parent_end: int) -> _Zone | None:
    parsed = _parse_key(lines[line])
    if parsed is None:
        return None
    indent, _, value = parsed
    end = _block_end(lines, line, indent, dash_ok=True)
    end = min(end, parent_end)
    comment_match = _COMMENT.search(value)
    comment = comment_match.group(0) if comment_match else ""
    value = _COMMENT.sub("", value).strip()

    if value.startswith("["):
        text = "\n".join([value, *lines[line + 1 : end]])
        try:
            loaded: Any = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
        if not isinstance(loaded, list) or not all(isinstance(n, str) for n in cast(list[Any], loaded)):
            return None
        return _Zone(line, end, indent, True, cast(list[str], loaded), comment=comment)

    if value not in ("", "~", "null"):
        return None

    zone = _Zone(line, end, indent, False, [], comment=comment)
    pending: list[str] = []
    for current in lines[line + 1 : end]:
        if not _content(current):
            pending.append(current)
            continue
        stripped = current.lstrip()
        if not (stripped.startswith("- ") or stripped == "-"):
            return None
        text = _COMMENT.sub("", stripped[1:]).strip()
        try:
            name: Any = yaml.safe_load(text)
        except yaml.YAMLError:
            return None
        if not isinstance(name, str):
            return None
        zone.names.append(name)
        zone.items.append([*pending, current])
        pending = []
    zone.trailing = pending
    return zone


def _shift(group: list[str], delta: int) -> list[str]:
    shifted: list[str] = []
    for line in group:
        if delta >= 0:
            shifted.append(" " * delta + line if line.strip() else line)
        else:
            cut = min(-delta, _indent(line))
            shifted.append(line[cut:])
    return shifted


def _render(
    key: str,
    indent: int,
    names: list[str],
    old: _Zone | None,
    pool: dict[str, list[list[str]]],
    item_indent: int,
) -> list[str]:
    if old is not None and old.flow:
        return [f"{' ' * indent}{key}: [{', '.join(_scalar(n) for n in names)}]{old.comment}"]
    if not names:
        header = f"{' ' * indent}{key}: []{old.comment if old else ''}"
        return [header, *(old.trailing if old else [])]
    rendered = [f"{' ' * indent}{key}:{old.comment if old else ''}"]
    for name in names:
        group = pool.get(name)
        if group:
            original = group.pop(0)
            delta = item_indent - _indent(original[-1])
            rendered.extend(_shift(original, delta))
        else:
            rendered.append(f"{' ' * item_indent}- {_scalar(name)}")
    if old is not None:
        rendered.extend(old.trailing)
    return rendered


def patch_bar_widgets(text: str, bar_name: str, order: dict[str, list[str]]) -> str | None:
    """Return ``text`` with the bar's widget lists replaced by ``order``, or None if it can't be done safely."""
    try:
        original_doc: Any = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(original_doc, dict):
        return None

    newline = "\r\n" if "\r\n" in text else "\n"
    lines = text.replace("\r\n", "\n").split("\n")

    bars_i = _find_key(lines, 0, len(lines), "bars")
    if bars_i is None:
        return None
    bars_end = _block_end(lines, bars_i, _indent(lines[bars_i]))
    bar_i = _find_key(lines, bars_i + 1, bars_end, bar_name)
    if bar_i is None:
        return None
    bar_end = _block_end(lines, bar_i, _indent(lines[bar_i]))
    widgets_i = _find_key(lines, bar_i + 1, bar_end, "widgets")
    if widgets_i is None:
        return None
    widgets_parsed = _parse_key(lines[widgets_i])
    if widgets_parsed is None or _COMMENT.sub("", widgets_parsed[2]).strip():
        return None
    widgets_indent = widgets_parsed[0]
    widgets_end = _block_end(lines, widgets_i, widgets_indent)

    zones: dict[str, _Zone] = {}
    for zone_name in ZONES:
        zone_i = _find_key(lines, widgets_i + 1, widgets_end, zone_name)
        if zone_i is None:
            continue
        zone = _parse_zone(lines, zone_i, widgets_end)
        if zone is None:
            return None
        zones[zone_name] = zone

    child_indent = next((z.indent for z in zones.values()), widgets_indent + 2)
    item_indent = next((_indent(z.items[0][-1]) for z in zones.values() if z.items), child_indent + 2)

    pool: dict[str, list[list[str]]] = {}
    for zone in zones.values():
        if zone.flow:
            continue
        for name, group in zip(zone.names, zone.items, strict=True):
            pool.setdefault(name, []).append(group)

    edits: list[tuple[int, int, list[str]]] = []
    missing: list[str] = []
    for zone_name in ZONES:
        names = order.get(zone_name, [])
        old = zones.get(zone_name)
        if old is None:
            if names:
                missing.extend(_render(zone_name, child_indent, names, None, pool, item_indent))
            continue
        edits.append((old.line, old.end, _render(zone_name, old.indent, names, old, pool, item_indent)))
    if missing:
        edits.append((widgets_end, widgets_end, missing))

    for start, end, replacement in sorted(edits, key=lambda e: e[0], reverse=True):
        lines[start:end] = replacement

    patched = newline.join(lines)

    expected: dict[str, Any] = copy.deepcopy(cast(dict[str, Any], original_doc))
    try:
        bars_map = cast(dict[str, Any], expected["bars"])
        bar_entry = cast(dict[str, Any], bars_map[bar_name])
        target = cast(dict[str, Any] | None, bar_entry["widgets"])
        if target is None:
            target = {}
            bar_entry["widgets"] = target
        for zone_name in ZONES:
            if zone_name in zones or order.get(zone_name):
                target[zone_name] = list(order.get(zone_name, []))
        result: Any = yaml.safe_load(patched)
    except KeyError, TypeError, yaml.YAMLError:
        return None
    return patched if result == expected else None


def save_bar_widgets(bar_name: str, order: dict[str, list[str]], path: str | None = None) -> bool:
    """Write the widget order of ``bar_name`` to config.yaml. Returns True when the file is up to date."""
    if path is None:
        from core.config import get_config_path

        path = get_config_path()
    config_path = Path(path)
    try:
        raw = config_path.read_bytes()
        bom = raw.startswith(b"\xef\xbb\xbf")
        text = raw[3:].decode("utf-8") if bom else raw.decode("utf-8")
    except (OSError, UnicodeDecodeError) as e:
        logging.warning("Could not read %s to save the widget order: %s", config_path, e)
        return False

    patched = patch_bar_widgets(text, bar_name, order)
    if patched is None:
        logging.warning(
            "The widget order of bar '%s' was not saved: its layout in %s is not supported, edit it by hand.",
            bar_name,
            config_path.name,
        )
        return False
    if patched == text:
        return True

    data = (b"\xef\xbb\xbf" if bom else b"") + patched.encode("utf-8")
    digest = hashlib.md5(data).hexdigest()
    with _lock:
        _expected_hashes.add(digest)
    temp_path = config_path.with_name(config_path.name + ".tmp")
    try:
        temp_path.write_bytes(data)
        os.replace(temp_path, config_path)
    except OSError as e:
        with _lock:
            _expected_hashes.discard(digest)
        temp_path.unlink(missing_ok=True)
        logging.warning("Could not write %s: %s", config_path, e)
        return False
    logging.info("Saved the widget order of bar '%s' to %s", bar_name, config_path.name)
    return True
