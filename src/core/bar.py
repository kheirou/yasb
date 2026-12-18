import logging
import weakref
from typing import TYPE_CHECKING, override

from PyQt6.QtCore import QEvent, QObject, QRect, Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QContextMenuEvent, QResizeEvent, QScreen, QShowEvent
from PyQt6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QWidget

from core.bar_helper import (
    AppBarManager,
    AutoHideManager,
    AutoWidthManager,
    BarAnimationManager,
    BarCliManager,
    BarContextMenu,
    MaximizedWindowWatcher,
    OsThemeManager,
)
from core.bar_style import AdaptiveBarFrame, BarFrame
from core.config_writer import save_bar_widgets
from core.events.service import EventService
from core.utils.qobject import is_valid_qobject
from core.utils.utilities import is_valid_percentage_str, percent_to_float, refresh_widget_style
from core.utils.win32 import app_bar
from core.utils.win32.backdrop import enable_blur
from core.utils.win32.bindings.user32 import MonitorFromWindow
from core.validation.bar import BarConfig
from settings import APP_BAR_TITLE

if TYPE_CHECKING:
    from core.bar_arrange import BarArrangeManager
    from core.widgets.base import BaseWidget

ZONES = ("left", "center", "right")

# Every live bar, so a widget moved on one screen can be replayed on the bars of the same name
_BARS: weakref.WeakSet[Bar] = weakref.WeakSet()


class Bar(QWidget):
    handle_bar_management = pyqtSignal(str, str)

    def __init__(
        self,
        bar_id: str,
        bar_name: str,
        bar_screen: QScreen,
        stylesheet: str,
        widgets: dict[str, list[BaseWidget]],
        config: BarConfig,
        init: bool = False,
    ):
        super().__init__()
        self.skip_animation = False
        self.config = config
        self._event_service = EventService()
        self.hide()
        self.setScreen(bar_screen)
        self._bar_id = bar_id
        self._bar_name = bar_name
        self.alignment = self.config.alignment.model_dump()
        self._align = self.alignment["align"]
        self.window_flags = self.config.window_flags.model_dump()
        self.dimensions = self.config.dimensions.model_dump()
        self.padding = self.config.padding.model_dump()
        self.animation = self.config.animation.model_dump()
        self._context_menu = self.config.context_menu
        self._layouts = self.config.layouts
        self._autohide_bar = self.window_flags["auto_hide"]
        self._widgets = widgets  # Store widgets reference for context menu
        self._widget_config_map = self.config.widgets.model_dump() or {}
        self._is_auto_width = str(self.config.dimensions.width).lower() == "auto"
        self._style = self.config.style
        self._os_theme_manager = None
        self.autohide_manager: AutoHideManager | None = None
        self._maximized_watcher = None
        self._animation_manager = None
        self._auto_width_manager = None
        self._cli_manager = None
        self.arranging = False
        self._arrange_manager: BarArrangeManager | None = None
        self._zone_layouts: dict[str, QHBoxLayout] = {}
        self._zone_containers: dict[str, QFrame] = {}
        self.target_screen = bar_screen

        self.screen_name = self.target_screen.name()
        self.app_bar_edge = app_bar.AppBarEdge.Top if self.alignment["position"] == "top" else app_bar.AppBarEdge.Bottom

        self.setWindowTitle(APP_BAR_TITLE)
        self.setStyleSheet(stylesheet)
        self.setWindowFlag(Qt.WindowType.Tool)
        self.setWindowFlag(Qt.WindowType.FramelessWindowHint)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)

        if self._style == "adaptive":
            self.bar_frame = AdaptiveBarFrame(self, self.alignment["position"], self.config.style_adaptive_exclude)
            self.bar_frame.setProperty("class", f"bar {self.config.class_name} adaptive")
        else:
            self.bar_frame = BarFrame(self)
            self.bar_frame.setProperty("class", f"bar {self.config.class_name}")

        # Force-disable CSS box/text-shadow for the bar and bar frame
        self.setProperty("cssEngineDisableShadow", True)
        self.bar_frame.setProperty("cssEngineDisableShadow", True)

        # Set cursor for the bar frame, so that it doesn't inherit from the parent widget.
        self.bar_frame.setCursor(Qt.CursorShape.ArrowCursor)

        self.app_bar_manager = app_bar.Win32AppBar()

        if self.window_flags["always_on_top"]:
            self.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint)

        try:
            self._os_theme_manager = OsThemeManager(self.bar_frame, self)
            self._os_theme_manager.update_theme_class()
        except Exception as e:
            logging.error("Failed to initialize theme manager: %s", e)
            self._os_theme_manager = None

        self._hide_on_fullscreen = self.window_flags["hide_on_fullscreen"] and self.window_flags["always_on_top"]

        self.position_bar(init)
        self.monitor_hwnd = MonitorFromWindow(int(self.winId()))

        self._add_widgets(widgets)

        if self._is_auto_width:
            self._auto_width_manager = AutoWidthManager(self, self)
            self.bar_frame.installEventFilter(self)
            QTimer.singleShot(0, self._auto_width_manager.sync)

        self.target_screen.geometryChanged.connect(self.on_geometry_changed, Qt.ConnectionType.QueuedConnection)  # pyright: ignore[reportCallIssue]

        self._cli_manager = BarCliManager(self, self)
        self.handle_bar_management.connect(self._cli_manager.handle)
        self._event_service.register_event("handle_bar_cli", self.handle_bar_management)

        # Initialize animation manager
        self._animation_manager = BarAnimationManager(self, self)
        # If animation is enabled, initial show uses fade effect because of DWM issues
        self._initial_show = True

        if (self._hide_on_fullscreen or self.window_flags["windows_app_bar"]) and self.app_bar_manager:
            AppBarManager().register_bar(int(self.winId()), self)

        self.update_app_bar()

        if self.window_flags["auto_hide"]:
            self.autohide_manager = AutoHideManager(self, self)
            self.autohide_manager.setup_autohide()

        if self.window_flags["hide_on_maximized"] and not self.window_flags["windows_app_bar"]:
            self._maximized_watcher = MaximizedWindowWatcher(self, self)

        if self.config.blur_effect.enabled:
            enable_blur(
                self.winId(),
                DarkMode=self.config.blur_effect.dark_mode,
                RoundCorners=self.config.blur_effect.round_corners,
                RoundCornersType=self.config.blur_effect.round_corners_type,
                BorderColor=self.config.blur_effect.border_color,
            )

        self.show()
        _BARS.add(self)

    @property
    def bar_id(self) -> str:
        return self._bar_id

    @property
    def bar_name(self) -> str:
        return self._bar_name

    @property
    def zone_containers(self) -> dict[str, QFrame]:
        return self._zone_containers

    def zone_widgets(self, zone: str) -> list[BaseWidget]:
        return list(self._widgets.get(zone, []))

    def set_arranging(self, enabled: bool) -> None:
        """Turn the drag-to-rearrange mode on or off."""
        if enabled == self.arranging:
            return
        if enabled:
            from core.bar_arrange import BarArrangeManager

            self._arrange_manager = BarArrangeManager(self)
            self._arrange_manager.start()
        elif self._arrange_manager is not None:
            manager, self._arrange_manager = self._arrange_manager, None
            manager.stop()
            manager.deleteLater()
            if self._is_auto_width and self._auto_width_manager is not None:
                QTimer.singleShot(0, self._auto_width_manager.sync)

    def _zone_insert_position(self, zone: str, index: int) -> int:
        """The layout slot for list position ``index`` of a zone, keeping clear of its stretch spacers."""
        layout = self._zone_layouts[zone]
        items = self._widgets.get(zone, [])
        if index < len(items):
            return layout.indexOf(items[index])
        if items:
            return layout.indexOf(items[-1]) + 1
        zone_config = self.config.layouts.model_dump()[zone]
        leading_stretch = zone_config["stretch"] and zone_config["alignment"] in ("right", "center")
        return 1 if leading_stretch else 0

    def move_widget_at(self, src_zone: str, src_index: int, dst_zone: str, dst_index: int) -> bool:
        """Move one widget between or within zones; ``dst_index`` counts the list with the widget taken out."""
        source = self._widgets.get(src_zone, [])
        if src_zone not in self._zone_layouts or dst_zone not in self._zone_layouts:
            return False
        if not 0 <= src_index < len(source):
            return False

        widget = source.pop(src_index)
        self._zone_layouts[src_zone].removeWidget(widget)
        target = self._widgets.setdefault(dst_zone, [])
        dst_index = max(0, min(dst_index, len(target)))
        self._zone_layouts[dst_zone].insertWidget(self._zone_insert_position(dst_zone, dst_index), widget, 0)
        target.insert(dst_index, widget)

        widget.parent_layout_type = dst_zone
        propagate = getattr(widget, "_propagate_bar_context", None)
        if callable(propagate):
            propagate()
        self._widget_config_map = {zone: [w.widget_name or "" for w in self._widgets.get(zone, [])] for zone in ZONES}
        refresh_widget_style(widget, *widget.findChildren(QWidget))
        return True

    def commit_move(self, src_zone: str, src_index: int, dst_zone: str, dst_index: int) -> None:
        """Move a widget, repeat the move on the same bar of the other screens, then save the new order."""
        if not self.move_widget_at(src_zone, src_index, dst_zone, dst_index):
            return
        for other in list(_BARS):
            if other is not self and other.bar_name == self._bar_name and is_valid_qobject(other):
                other.move_widget_at(src_zone, src_index, dst_zone, dst_index)
        self._save_widget_order()

    def _save_widget_order(self) -> None:
        order: dict[str, list[str]] = {}
        for zone in ZONES:
            names = [w.widget_name for w in self._widgets.get(zone, [])]
            if any(name is None for name in names):
                return
            order[zone] = [name for name in names if name is not None]
        configured = self.config.widgets
        if sum(len(names) for names in order.values()) != len(configured.left + configured.center + configured.right):
            logging.warning(
                "Bar '%s' has widgets that failed to build, so the new order was not saved to the config.",
                self._bar_name,
            )
            return
        if save_bar_widgets(self._bar_name, order):
            self.config.widgets.left = list(order["left"])
            self.config.widgets.center = list(order["center"])
            self.config.widgets.right = list(order["right"])

    def on_geometry_changed(self, geo: QRect) -> None:
        logging.info(
            "Screen geometry changed. Updating position for bar %s on screen %s",
            self._bar_name,
            self.target_screen.name(),
        )
        self.position_bar()
        self.monitor_hwnd = MonitorFromWindow(int(self.winId()))
        # Re-register AppBar when screen config changes (resolution/monitor added/removed)
        self.update_app_bar()

        if self.autohide_manager and self.autohide_manager.is_enabled():
            self.autohide_manager.setup_detection_zone()

        if self._is_auto_width and self._auto_width_manager:
            QTimer.singleShot(0, self._auto_width_manager.sync)

    def update_app_bar(self) -> None:
        if self.app_bar_manager:
            # Always register AppBar for notifications, but only reserve space when windows_app_bar is true
            reserve_space = self.window_flags["windows_app_bar"]
            scale_screen_height = self.target_screen.devicePixelRatio() > 1.0
            self.app_bar_manager.create_appbar(
                self.winId().__int__(),
                self.app_bar_edge,
                self.dimensions["height"] + self.padding["top"] + self.padding["bottom"],
                self.target_screen,
                scale_screen_height,
                self._bar_name,
                reserve_space,
                self.window_flags["always_on_top"],
            )

    def try_remove_app_bar(self) -> None:
        if self.app_bar_manager:
            self.app_bar_manager.remove_appbar()

    def bar_pos(self, bar_w: int, bar_h: int, screen_w: int, screen_h: int) -> tuple[int, int]:
        screen_x = self.target_screen.geometry().x()
        screen_y = self.target_screen.geometry().y()

        if self._align == "center" or self.alignment.get("center", False):
            available_x = screen_x + self.padding["left"]
            available_width = screen_w - self.padding["left"] - self.padding["right"]
            if bar_w >= available_width:
                x = available_x
            else:
                x = int(available_x + (available_width - bar_w) / 2)
        elif self._align == "right":
            x = int(screen_x + screen_w - bar_w - self.padding["right"])
            min_x = screen_x + self.padding["left"]
            if x < min_x:
                x = min_x
        else:
            x = int(screen_x + self.padding["left"])
            max_x = screen_x + screen_w - bar_w - self.padding["right"]
            if x > max_x:
                x = max_x

        if self.alignment["position"] == "bottom":
            y = int(screen_y + screen_h - bar_h - self.padding["bottom"])
        else:
            y = int(screen_y + self.padding["top"])

        return x, y

    def position_bar(self, init: bool = False) -> None:
        bar_width = self.dimensions["width"]
        bar_height = self.dimensions["height"]

        screen_width = self.target_screen.geometry().width()
        screen_height = self.target_screen.geometry().height()

        if self._is_auto_width:
            if self.bar_frame.layout() is not None:
                bar_width = self._auto_width_manager.update() if self._auto_width_manager else 0
            else:
                bar_width = 0

        elif is_valid_percentage_str(str(self.dimensions["width"])):
            percent = percent_to_float(self.dimensions["width"])
            bar_width = int(screen_width * percent)

        # Ensure bar width does not exceed screen width
        available_width = screen_width - self.padding["left"] - self.padding["right"]
        if bar_width > available_width:
            bar_width = available_width

        bar_x, bar_y = self.bar_pos(bar_width, bar_height, screen_width, screen_height)

        # Only the window grows for the edge curves, AppBar is still told dimensions.height
        extra = 0
        if isinstance(self.bar_frame, AdaptiveBarFrame):
            spans_screen = bar_width >= screen_width and not self._is_auto_width
            extra = self.bar_frame.use_edge_curves(spans_screen)
        if extra and self.alignment["position"] == "bottom":
            bar_y -= extra

        self.bar_frame.setGeometry(0, 0, bar_width, bar_height + extra)
        self.setGeometry(bar_x, bar_y, bar_width, bar_height + extra)

    def _add_widgets(self, widgets: dict[str, list[BaseWidget]]):
        bar_layout = QGridLayout()
        bar_layout.setContentsMargins(0, 0, 0, 0)
        bar_layout.setSpacing(0)

        for column_num, layout_type in enumerate(["left", "center", "right"]):
            config = self.config.layouts.model_dump()[layout_type]
            layout = QHBoxLayout()
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            layout_container = QFrame()
            layout_container.setProperty("class", f"container container-{layout_type}")

            # Add widgets
            if layout_type in widgets:
                for widget in widgets[layout_type]:
                    widget.parent_layout_type = layout_type
                    widget.bar_id = self.bar_id
                    widget.monitor_hwnd = self.monitor_hwnd
                    layout.addWidget(widget, 0)

            if config["alignment"] == "left" and config["stretch"]:
                layout.addStretch(1)

            elif config["alignment"] == "right" and config["stretch"]:
                layout.insertStretch(0, 1)

            elif config["alignment"] == "center" and config["stretch"]:
                layout.insertStretch(0, 1)
                layout.addStretch(1)

            layout_container.setLayout(layout)
            bar_layout.addWidget(layout_container, 0, column_num)
            self._zone_layouts[layout_type] = layout
            self._zone_containers[layout_type] = layout_container

        self.bar_frame.setLayout(bar_layout)

    def show_bar(self):
        if self._animation_manager:
            self._animation_manager.show_bar()

    def hide_bar(self):
        if self._animation_manager:
            self._animation_manager.hide_bar()

    @override
    def showEvent(self, a0: QShowEvent | None) -> None:
        super().showEvent(a0)
        if self.animation.get("enabled", False) and self._animation_manager:
            # Use fade on initial show to avoid DWM blur/shadow flash with slide
            if getattr(self, "_initial_show", False):
                self._initial_show = False
                self._animation_manager.start_fade(True)
            else:
                self.show_bar()

    @override
    def closeEvent(self, a0: QCloseEvent | None) -> None:
        _BARS.discard(self)
        self.set_arranging(False)
        if (self._hide_on_fullscreen or self.window_flags["windows_app_bar"]) and self.app_bar_manager:
            AppBarManager().unregister_bar(int(self.winId()))

        if self._maximized_watcher:
            self._maximized_watcher.cleanup()
        if self.autohide_manager:
            self.autohide_manager.cleanup()
        if self._animation_manager:
            self._animation_manager.cleanup()
        self.try_remove_app_bar()

    @override
    def resizeEvent(self, a0: QResizeEvent | None) -> None:
        super().resizeEvent(a0)
        # On a DPI change Qt keeps the old native size when the logical size is unchanged
        if a0 is not None and a0.size() != self.bar_frame.size():
            QTimer.singleShot(0, self.position_bar)

    @override
    def changeEvent(self, a0: QEvent | None) -> None:
        if a0 is not None and a0.type() == QEvent.Type.PaletteChange:
            if self._os_theme_manager:
                self._os_theme_manager.update_theme_class()
        super().changeEvent(a0)

    @override
    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        if (
            self._is_auto_width
            and self._auto_width_manager
            and a0 == self.bar_frame
            and a1 is not None
            and a1.type() == QEvent.Type.LayoutRequest
        ):
            previous_width = self._auto_width_manager.current_auto_width
            new_width = self._auto_width_manager.update()
            if new_width != previous_width:
                self._auto_width_manager.apply(new_width)

        return super().eventFilter(a0, a1)

    def hide(self):
        if self.skip_animation:
            super().hide()
        elif self.isVisible() and self.animation.get("enabled") and self._animation_manager:
            self._animation_manager.hide_bar()
        else:
            super().hide()

    @override
    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        """Handle right-click context menu"""
        if a0 is None:
            return
        if not self._context_menu or not self.rect().contains(a0.pos()):
            a0.ignore()
            return

        if not self.arranging:
            widget_at_pos = self.childAt(a0.pos())
            # If the click is on a widget, ignore the context menu
            if widget_at_pos and widget_at_pos != self.bar_frame and widget_at_pos != self:
                parent_widget = widget_at_pos
                while parent_widget and parent_widget != self:
                    if hasattr(parent_widget, "parent_layout_type"):
                        a0.ignore()
                        return
                    parent_widget = parent_widget.parent()

        BarContextMenu(
            parent=self,
            bar_name=self._bar_name,
            widgets=self._widgets,
            widget_config_map=self._widget_config_map,
            autohide_bar=self._autohide_bar,
        ).show(a0.pos())
