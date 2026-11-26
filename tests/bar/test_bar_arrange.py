# pyright: reportPrivateUsage=false

from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from PyQt6.QtCore import QEvent, QPointF, Qt
from PyQt6.QtGui import QContextMenuEvent, QKeyEvent, QMouseEvent
from PyQt6.QtWidgets import QApplication, QMenu

from core import bar as bar_module
from core.bar import Bar
from core.bar_arrange import MIN_EMPTY_ZONE_WIDTH
from core.utils.win32 import app_bar
from core.validation.bar import BarConfig
from core.widgets.base import BaseWidget

type MakeBar = Callable[..., Bar]


class _FakeAppBar:
    def create_appbar(self, *args: Any, **kwargs: Any) -> None:
        pass

    def remove_appbar(self) -> None:
        pass


def _widget(name: str, width: int = 80) -> BaseWidget:
    w = BaseWidget()
    w.widget_name = name
    w.setFixedWidth(width)
    return w


@pytest.fixture
def make_bar(qapp: QApplication, monkeypatch: pytest.MonkeyPatch) -> Iterator[MakeBar]:
    monkeypatch.setattr(app_bar, "Win32AppBar", _FakeAppBar)
    bars: list[Bar] = []

    def make(
        widgets: dict[str, list[BaseWidget]] | None = None,
        bar_name: str = "primary-bar",
        bar_id: str | None = None,
        **config: Any,
    ) -> Bar:
        screen = QApplication.primaryScreen()
        assert screen is not None
        widget_map = {"left": [], "center": [], "right": [], **(widgets or {})}
        widget_names = {zone: [w.widget_name or "" for w in widget_map[zone]] for zone in ("left", "center", "right")}
        bar = Bar(
            bar_id=bar_id or f"{bar_name}-{len(bars)}",
            bar_name=bar_name,
            bar_screen=screen,
            stylesheet="",
            widgets=widget_map,
            config=BarConfig.model_validate({"animation": {"enabled": False}, "widgets": widget_names, **config}),
            init=True,
        )
        bars.append(bar)
        qapp.processEvents()
        return bar

    yield make
    for bar in bars:
        bar.skip_animation = True
        bar.close()


def test_move_widget_within_and_across_zones(make_bar: MakeBar):
    a, b, c = _widget("a"), _widget("b"), _widget("c")
    bar = make_bar({"left": [a, b], "center": [c], "right": []})

    assert bar.move_widget_at("left", 0, "left", 1)
    assert [w.widget_name for w in bar.zone_widgets("left")] == ["b", "a"]

    assert bar.move_widget_at("left", 1, "right", 0)
    assert [w.widget_name for w in bar.zone_widgets("left")] == ["b"]
    assert [w.widget_name for w in bar.zone_widgets("right")] == ["a"]
    assert a.parent_layout_type == "right"
    assert bar._widget_config_map == {"left": ["b"], "center": ["c"], "right": ["a"]}

    # Right layout keeps its leading stretch before the newly inserted widget
    right_layout = bar._zone_layouts["right"]
    assert right_layout.indexOf(a) == 1


def test_commit_move_syncs_sibling_bars_and_saves_config(
    make_bar: MakeBar, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "bars:\n  primary-bar:\n    widgets:\n      left:\n        - a\n        - b\n      center: []\n      right: []\n",
        encoding="utf-8",
    )
    from core.config_writer import save_bar_widgets as real_save

    def _save(name: str, order: dict[str, list[str]]) -> bool:
        return real_save(name, order, path=str(cfg))

    monkeypatch.setattr(bar_module, "save_bar_widgets", _save)

    bar1 = make_bar({"left": [_widget("a"), _widget("b")]}, bar_name="primary-bar")
    bar2 = make_bar({"left": [_widget("a"), _widget("b")]}, bar_name="primary-bar")
    other = make_bar({"left": [_widget("x"), _widget("y")]}, bar_name="other-bar")

    bar1.commit_move("left", 0, "center", 0)

    assert [w.widget_name for w in bar1.zone_widgets("center")] == ["a"]
    assert [w.widget_name for w in bar2.zone_widgets("center")] == ["a"]
    assert [w.widget_name for w in other.zone_widgets("left")] == ["x", "y"]

    saved = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert saved["bars"]["primary-bar"]["widgets"] == {"left": ["b"], "center": ["a"], "right": []}


def test_arrange_mode_overlay_autohide_context_menu_and_escape(make_bar: MakeBar):
    a = _widget("a")
    bar = make_bar({"left": [a]}, window_flags={"auto_hide": True})

    assert not bar.arranging
    assert bar.zone_containers["right"].minimumWidth() == 0

    bar.set_arranging(True)
    assert bar.arranging
    assert bar._arrange_manager is not None
    assert bar._arrange_manager._overlay is not None
    assert bar.zone_containers["right"].minimumWidth() >= MIN_EMPTY_ZONE_WIDTH
    assert bar.autohide_manager is not None
    assert bar.autohide_manager._should_stay_visible() is True

    # Right-clicking over a widget still opens the bar context menu in arrange mode
    widget_center = a.mapTo(bar, a.rect().center())
    bar.contextMenuEvent(
        QContextMenuEvent(QContextMenuEvent.Reason.Mouse, widget_center, bar.mapToGlobal(widget_center))
    )
    menus = bar.findChildren(QMenu)
    assert len(menus) >= 1
    texts = [action.text() for action in menus[0].actions() if action.text()]
    assert "Done Arranging" in texts
    menus[0].close()

    # Escape exits arrange mode and restores empty zone min widths
    esc = QKeyEvent(QEvent.Type.KeyPress, Qt.Key.Key_Escape, Qt.KeyboardModifier.NoModifier)
    assert bar._arrange_manager.eventFilter(bar, esc) is True
    assert not bar.arranging
    assert bar.zone_containers["right"].minimumWidth() == 0


def test_arrange_drag_moves_widget_across_zones(make_bar: MakeBar, monkeypatch: pytest.MonkeyPatch):
    def _noop_save(_name: str, _order: dict[str, list[str]]) -> bool:
        return True

    monkeypatch.setattr(bar_module, "save_bar_widgets", _noop_save)
    a, b = _widget("a", 80), _widget("b", 80)
    bar = make_bar({"left": [a, b], "center": [], "right": []})
    bar.set_arranging(True)

    mgr = bar._arrange_manager
    assert mgr is not None
    start = a.mapTo(bar.bar_frame, a.rect().center())
    right_container = bar.zone_containers["right"]
    end = right_container.mapTo(bar.bar_frame, right_container.rect().center())

    press = QMouseEvent(
        QEvent.Type.MouseButtonPress,
        QPointF(start),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    move = QMouseEvent(
        QEvent.Type.MouseMove,
        QPointF(end),
        Qt.MouseButton.NoButton,
        Qt.MouseButton.LeftButton,
        Qt.KeyboardModifier.NoModifier,
    )
    release = QMouseEvent(
        QEvent.Type.MouseButtonRelease,
        QPointF(end),
        Qt.MouseButton.LeftButton,
        Qt.MouseButton.NoButton,
        Qt.KeyboardModifier.NoModifier,
    )

    mgr.handle_mouse_press(press)
    mgr.handle_mouse_move(move)
    assert mgr.dragging is True
    mgr.handle_mouse_release(release)

    assert [w.widget_name for w in bar.zone_widgets("left")] == ["b"]
    assert [w.widget_name for w in bar.zone_widgets("right")] == ["a"]
