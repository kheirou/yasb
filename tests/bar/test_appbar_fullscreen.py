# pyright: reportPrivateUsage=false

import ctypes
import ctypes.wintypes
from types import SimpleNamespace
from typing import Any

import pytest

from core import bar_helper
from core.bar_helper import AppBarManager
from core.utils.win32 import app_bar
from core.utils.win32.constants import (
    GWL_EXSTYLE,
    GWL_STYLE,
    HWND_BOTTOM,
    HWND_TOPMOST,
    WS_CAPTION,
    WS_EX_NOACTIVATE,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    WS_MAXIMIZEBOX,
    WS_MINIMIZEBOX,
    WS_THICKFRAME,
)


class _FakeRect:
    def __init__(self, left: int, top: int, right: int, bottom: int) -> None:
        self.left = left
        self.top = top
        self.right = right
        self.bottom = bottom


class _FakeWindow:
    def __init__(
        self,
        hwnd: int,
        *,
        cls: str = "AppWindow",
        visible: bool = True,
        iconic: bool = False,
        cloaked: int = 0,
        style: int = 0x14000000,
        ex_style: int = 0,
        rect: tuple[int, int, int, int] = (0, 0, 3440, 1440),
        pid: int = 99999,
        has_defview: bool = False,
    ) -> None:
        self.hwnd = hwnd
        self.cls = cls
        self.visible = visible
        self.iconic = iconic
        self.cloaked = cloaked
        self.style = style
        self.ex_style = ex_style
        self.rect = rect
        self.pid = pid
        self.has_defview = has_defview


@pytest.fixture
def fake_win32(monkeypatch: pytest.MonkeyPatch):
    windows: list[_FakeWindow] = []
    bar_ex_styles: dict[int, int] = {100: WS_EX_TOOLWINDOW | WS_EX_NOACTIVATE | WS_EX_TOPMOST}
    swp_calls: list[tuple[int, int]] = []
    hooks_installed: list[int] = []
    hooks_uninstalled: list[int] = []
    foreground = [0]

    def by_hwnd(hwnd: int) -> _FakeWindow | None:
        return next((w for w in windows if w.hwnd == hwnd), None)

    def fake_enum_windows() -> list[int]:
        return [w.hwnd for w in windows]

    def fake_is_visible(h: int) -> bool:
        w = by_hwnd(h)
        return w is not None and w.visible

    def fake_is_iconic(h: int) -> bool:
        w = by_hwnd(h)
        return w is not None and w.iconic

    def fake_get_class_name(h: int) -> str:
        w = by_hwnd(h)
        return w.cls if w is not None else ""

    def fake_get_tid_pid(h: int) -> tuple[int, int]:
        w = by_hwnd(h)
        return (1, w.pid if w is not None else 0)

    def fake_find_window_ex(parent: int, _after: int, cls: str | None, _title: str | None) -> int:
        w = by_hwnd(parent)
        return 1 if cls == "SHELLDLL_DefView" and w is not None and w.has_defview else 0

    def fake_get_monitor_info(_mon: int) -> SimpleNamespace:
        return SimpleNamespace(rcMonitor=_FakeRect(0, 0, 3440, 1440))

    def fake_monitor_from_window(_h: int) -> int:
        return 1

    def fake_get_foreground() -> int:
        return foreground[0]

    def fake_dwm_get(hwnd: int, _attr: int, out_ptr: Any, _size: int) -> int:
        w = by_hwnd(hwnd)
        if w is not None:
            ctypes.cast(out_ptr, ctypes.POINTER(ctypes.c_int)).contents.value = w.cloaked
        return 0

    def fake_get_rect(hwnd: int, rect_ptr: Any) -> bool:
        w = by_hwnd(hwnd)
        if w is None:
            return False
        rect = ctypes.cast(rect_ptr, ctypes.POINTER(ctypes.wintypes.RECT)).contents
        rect.left, rect.top, rect.right, rect.bottom = w.rect
        return True

    def fake_get_long(hwnd: int, index: int) -> int:
        if hwnd in bar_ex_styles and index == GWL_EXSTYLE:
            return bar_ex_styles[hwnd]
        w = by_hwnd(hwnd)
        if w is None:
            return 0
        return w.ex_style if index == GWL_EXSTYLE else w.style

    def fake_set_pos(hwnd: int, insert_after: int, *_args: Any) -> bool:
        swp_calls.append((hwnd, insert_after))
        if hwnd in bar_ex_styles:
            if insert_after == HWND_TOPMOST:
                bar_ex_styles[hwnd] |= WS_EX_TOPMOST
            elif insert_after == HWND_BOTTOM:
                bar_ex_styles[hwnd] &= ~WS_EX_TOPMOST
        return True

    def fake_set_hook(*_args: Any) -> int:
        handle = len(hooks_installed) + 1
        hooks_installed.append(handle)
        return handle

    def fake_unhook(handle: int) -> bool:
        hooks_uninstalled.append(handle)
        return True

    monkeypatch.setattr(bar_helper, "enum_windows", fake_enum_windows)
    monkeypatch.setattr(bar_helper, "IsWindowVisible", fake_is_visible)
    monkeypatch.setattr(bar_helper, "IsIconic", fake_is_iconic)
    monkeypatch.setattr(bar_helper, "GetClassName", fake_get_class_name)
    monkeypatch.setattr(bar_helper, "get_window_thread_process_id", fake_get_tid_pid)
    monkeypatch.setattr(bar_helper, "FindWindowEx", fake_find_window_ex)
    monkeypatch.setattr(bar_helper, "GetMonitorInfo", fake_get_monitor_info)
    monkeypatch.setattr(bar_helper, "MonitorFromWindow", fake_monitor_from_window)
    monkeypatch.setattr(bar_helper, "GetForegroundWindow", fake_get_foreground)
    monkeypatch.setattr(bar_helper, "DwmGetWindowAttribute", fake_dwm_get)
    monkeypatch.setattr(bar_helper, "GetWindowRect", fake_get_rect)
    monkeypatch.setattr(bar_helper, "GetWindowLongPtr", fake_get_long)
    monkeypatch.setattr(bar_helper, "SetWindowPos", fake_set_pos)
    monkeypatch.setattr(bar_helper, "SetWinEventHook", fake_set_hook)
    monkeypatch.setattr(bar_helper, "UnhookWinEvent", fake_unhook)

    mgr = AppBarManager()
    orig_bars = dict(mgr._bars)
    orig_state = dict(mgr._bar_intended_state)
    orig_hooks = list(mgr._win_event_hooks)
    mgr._bars.clear()
    mgr._bar_intended_state.clear()
    mgr._win_event_hooks.clear()

    bar = SimpleNamespace(_hide_on_fullscreen=True, monitor_hwnd=1, window_flags={"always_on_top": True})
    mgr.register_bar(100, bar)  # type: ignore[arg-type]

    yield SimpleNamespace(
        mgr=mgr,
        bar=bar,
        windows=windows,
        bar_ex_styles=bar_ex_styles,
        swp_calls=swp_calls,
        hooks_installed=hooks_installed,
        hooks_uninstalled=hooks_uninstalled,
        foreground=foreground,
    )

    mgr.unregister_bar(100)
    mgr._bars.update(orig_bars)
    mgr._bar_intended_state.update(orig_state)
    mgr._win_event_hooks[:] = orig_hooks


def test_cloaked_fullscreen_on_other_desktop_restores_topmost(fake_win32: Any) -> None:
    # Active fullscreen app on Desktop 2 demotes the bar.
    citrix = _FakeWindow(200, cls="WindowsForms10.Window", style=0x170B0000, ex_style=0x00050000, cloaked=0)
    fake_win32.windows[:] = [citrix, _FakeWindow(300, cls="Progman", has_defview=True)]
    fake_win32.foreground[0] = 200

    fake_win32.mgr._handle_fullscreen(100, True)
    assert fake_win32.swp_calls[-1] == (100, HWND_BOTTOM)
    assert not (fake_win32.bar_ex_styles[100] & WS_EX_TOPMOST)

    # Switching to Desktop 1 cloaks the Desktop 2 fullscreen window; sync restores HWND_TOPMOST.
    citrix.cloaked = 2
    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls[-1] == (100, HWND_TOPMOST)
    assert fake_win32.bar_ex_styles[100] & WS_EX_TOPMOST


def test_abn_fullscreen_from_other_desktop_is_ignored(fake_win32: Any) -> None:
    cloaked_fs = _FakeWindow(201, cls="sgaWindowClass", cloaked=2)
    fake_win32.windows[:] = [cloaked_fs, _FakeWindow(300, cls="Progman", has_defview=True)]
    fake_win32.foreground[0] = 201

    fake_win32.mgr._handle_fullscreen(100, True)
    assert fake_win32.swp_calls == []
    assert fake_win32.bar_ex_styles[100] & WS_EX_TOPMOST


def test_win_d_raising_desktop_above_fullscreen_restores_topmost(fake_win32: Any) -> None:
    game = _FakeWindow(202, cls="sgaWindowClass", cloaked=0)
    progman = _FakeWindow(300, cls="Progman", has_defview=True)
    fake_win32.windows[:] = [game, progman]
    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls[-1] == (100, HWND_BOTTOM)

    # Win+D raises Progman above non-topmost windows in Z-order.
    fake_win32.windows[:] = [progman, game]
    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls[-1] == (100, HWND_TOPMOST)


def test_invisible_workerw_does_not_stop_fullscreen_detection(fake_win32: Any) -> None:
    hidden_worker = _FakeWindow(299, cls="WorkerW", visible=False, has_defview=False)
    game = _FakeWindow(203, cls="sgaWindowClass", cloaked=0)
    progman = _FakeWindow(300, cls="Progman", has_defview=True)
    fake_win32.windows[:] = [hidden_worker, game, progman]

    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls[-1] == (100, HWND_BOTTOM)


def test_clickthrough_overlays_and_framed_maximized_windows_do_not_hide_bar(fake_win32: Any) -> None:
    overlay = _FakeWindow(
        204,
        cls="ViceHookOverlay",
        ex_style=WS_EX_TOOLWINDOW | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST,
    )
    framed_max = _FakeWindow(
        205,
        cls="MozillaWindowClass",
        style=0x16000000 | WS_CAPTION | WS_THICKFRAME,
        rect=(-8, -8, 3448, 1448),
    )
    fake_win32.windows[:] = [overlay, framed_max, _FakeWindow(300, cls="Progman", has_defview=True)]

    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls == []
    assert fake_win32.bar_ex_styles[100] & WS_EX_TOPMOST


def test_external_loss_of_topmost_is_repaired_on_sync(fake_win32: Any) -> None:
    fake_win32.windows[:] = [_FakeWindow(300, cls="Progman", has_defview=True)]
    # Simulate external demotion while _bar_intended_state still thinks bar is visible.
    fake_win32.bar_ex_styles[100] &= ~WS_EX_TOPMOST

    fake_win32.mgr._sync_fullscreen_state()
    assert fake_win32.swp_calls[-1] == (100, HWND_TOPMOST)
    assert fake_win32.bar_ex_styles[100] & WS_EX_TOPMOST


def test_hooks_installed_and_uninstalled_with_bar_lifecycle(fake_win32: Any) -> None:
    assert len(fake_win32.hooks_installed) == 3
    fake_win32.mgr.unregister_bar(100)
    assert fake_win32.hooks_uninstalled == [1, 2, 3]


def test_create_appbar_strips_min_max_box_and_applies_topmost(monkeypatch: pytest.MonkeyPatch) -> None:
    styles: dict[tuple[int, int], int] = {
        (500, GWL_STYLE): 0x960B0000,
        (500, GWL_EXSTYLE): WS_EX_TOOLWINDOW,
    }
    swp_calls: list[tuple[int, int]] = []

    def fake_sh_appbar(*_args: Any) -> int:
        return 1

    def fake_get_long(h: int, idx: int) -> int:
        return styles[(h, idx)]

    def fake_set_long(h: int, idx: int, val: int) -> int:
        styles[(h, idx)] = val
        return 0

    def fake_set_pos(h: int, after: int, *_args: Any) -> bool:
        swp_calls.append((h, after))
        return True

    monkeypatch.setattr(app_bar, "SHAppBarMessage", fake_sh_appbar)
    monkeypatch.setattr(app_bar, "GetWindowLongPtr", fake_get_long)
    monkeypatch.setattr(app_bar, "SetWindowLongPtr", fake_set_long)
    monkeypatch.setattr(app_bar, "SetWindowPos", fake_set_pos)

    screen = SimpleNamespace(
        geometry=lambda: SimpleNamespace(x=lambda: 0, y=lambda: 0, width=lambda: 3440, height=lambda: 1440),
        devicePixelRatio=lambda: 1.0,
        name=lambda: "TEST",
    )
    mgr = app_bar.Win32AppBar()
    mgr.create_appbar(500, app_bar.AppBarEdge.Top, 38, screen, reserve_space=True, always_on_top=True)  # type: ignore[arg-type]

    assert not (styles[(500, GWL_STYLE)] & (WS_MINIMIZEBOX | WS_MAXIMIZEBOX))
    assert styles[(500, GWL_EXSTYLE)] & WS_EX_NOACTIVATE
    assert swp_calls == [(500, HWND_TOPMOST)]
