"""Interactive drag-to-rearrange mode for bar widgets."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, override

from PyQt6.QtCore import QEvent, QObject, QPoint, QRect, Qt
from PyQt6.QtGui import (
    QColor,
    QContextMenuEvent,
    QKeyEvent,
    QMouseEvent,
    QPainter,
    QPaintEvent,
    QPen,
)
from PyQt6.QtWidgets import QApplication, QWidget

from core.bar import ZONES

if TYPE_CHECKING:
    from core.bar import Bar
    from core.widgets.base import BaseWidget

MIN_EMPTY_ZONE_WIDTH = 48


@dataclass(frozen=True)
class _WidgetHit:
    zone: str
    index: int
    widget: BaseWidget
    rect: QRect


@dataclass(frozen=True)
class _DropTarget:
    zone: str
    index: int
    indicator_x: int


class _ArrangeOverlay(QWidget):
    """Transparent layer over ``bar.bar_frame`` that captures drags and draws guides."""

    def __init__(self, manager: BarArrangeManager, parent: QWidget):
        super().__init__(parent)
        self._manager = manager
        self.setMouseTracking(True)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setProperty("cssEngineDisableShadow", True)
        self.setGeometry(parent.rect())

    @override
    def paintEvent(self, a0: QPaintEvent | None) -> None:
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

        bar = self._manager.bar
        frame = bar.bar_frame

        # Dashed guides for each zone so empty zones remain visible drop targets
        zone_pen = QPen(QColor(76, 194, 255, 110), 1, Qt.PenStyle.DashLine)
        painter.setPen(zone_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        for zone in ZONES:
            container = bar.zone_containers.get(zone)
            if container is None or not container.isVisible():
                continue
            top_left = container.mapTo(frame, QPoint(0, 0))
            zone_rect = QRect(top_left, container.size()).adjusted(1, 1, -2, -2)
            if zone_rect.isValid():
                if not any(w.isVisible() for w in bar.zone_widgets(zone)):
                    painter.fillRect(zone_rect, QColor(76, 194, 255, 22))
                painter.drawRoundedRect(zone_rect, 4, 4)

        # Highlight hovered or dragged widget
        active = self._manager.drag_source or self._manager.hovered
        if active is not None:
            fill = QColor(76, 194, 255, 65) if self._manager.dragging else QColor(76, 194, 255, 35)
            border = QColor(76, 194, 255, 210)
            rect = active.rect.adjusted(1, 1, -1, -1)
            painter.fillRect(rect, fill)
            painter.setPen(QPen(border, 1))
            painter.drawRoundedRect(rect, 4, 4)

        # Insertion line while dragging
        target = self._manager.drop_target
        if self._manager.dragging and target is not None:
            x = max(2, min(target.indicator_x, self.width() - 3))
            painter.setPen(QPen(QColor(76, 194, 255, 255), 3))
            painter.drawLine(x, 3, x, max(3, self.height() - 4))

    @override
    def mousePressEvent(self, a0: QMouseEvent | None) -> None:
        if a0 is not None:
            self._manager.handle_mouse_press(a0)

    @override
    def mouseMoveEvent(self, a0: QMouseEvent | None) -> None:
        if a0 is not None:
            self._manager.handle_mouse_move(a0)

    @override
    def mouseReleaseEvent(self, a0: QMouseEvent | None) -> None:
        if a0 is not None:
            self._manager.handle_mouse_release(a0)

    @override
    def leaveEvent(self, a0: QEvent | None) -> None:
        self._manager.handle_leave()
        super().leaveEvent(a0)

    @override
    def contextMenuEvent(self, a0: QContextMenuEvent | None) -> None:
        if a0 is None:
            return
        bar_pos = self.mapTo(self._manager.bar, a0.pos())
        forwarded = QContextMenuEvent(a0.reason(), bar_pos, a0.globalPos(), a0.modifiers())
        self._manager.bar.contextMenuEvent(forwarded)
        a0.accept()


class BarArrangeManager(QObject):
    """Controls drag-to-rearrange mode for a single ``Bar``."""

    def __init__(self, bar: Bar):
        super().__init__(bar)
        self.bar = bar
        self._overlay: _ArrangeOverlay | None = None
        self._saved_min_widths: dict[str, int] = {}
        self._press_pos: QPoint | None = None
        self.hovered: _WidgetHit | None = None
        self.drag_source: _WidgetHit | None = None
        self.drop_target: _DropTarget | None = None
        self.dragging = False

    def start(self) -> None:
        self.bar.arranging = True
        for zone, container in self.bar.zone_containers.items():
            self._saved_min_widths[zone] = container.minimumWidth()
            if container.minimumWidth() < MIN_EMPTY_ZONE_WIDTH:
                container.setMinimumWidth(MIN_EMPTY_ZONE_WIDTH)

        self._overlay = _ArrangeOverlay(self, self.bar.bar_frame)
        self._overlay.show()
        self._overlay.raise_()
        self.bar.bar_frame.installEventFilter(self)

        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.installEventFilter(self)

    def stop(self) -> None:
        self.bar.arranging = False
        self._reset_drag()
        self.hovered = None

        app = QApplication.instance()
        if isinstance(app, QApplication):
            app.removeEventFilter(self)
        self.bar.bar_frame.removeEventFilter(self)

        for zone, min_width in self._saved_min_widths.items():
            container = self.bar.zone_containers.get(zone)
            if container is not None:
                container.setMinimumWidth(min_width)
        self._saved_min_widths.clear()

        if self._overlay is not None:
            overlay, self._overlay = self._overlay, None
            overlay.hide()
            overlay.deleteLater()

        autohide = self.bar.autohide_manager
        if autohide is not None and autohide.is_enabled():
            autohide.restart_hide_timer()

    def _reset_drag(self) -> None:
        self._press_pos = None
        self.drag_source = None
        self.drop_target = None
        self.dragging = False

    def _widget_at(self, pos: QPoint) -> _WidgetHit | None:
        frame = self.bar.bar_frame
        for zone in ZONES:
            for index, widget in enumerate(self.bar.zone_widgets(zone)):
                if not widget.isVisible():
                    continue
                top_left = widget.mapTo(frame, QPoint(0, 0))
                rect = QRect(top_left, widget.size())
                if rect.contains(pos):
                    return _WidgetHit(zone, index, widget, rect)
        return None

    def _zone_at_x(self, x: int) -> str:
        frame = self.bar.bar_frame
        best_zone = "left"
        best_dist: float | None = None
        for zone in ZONES:
            container = self.bar.zone_containers.get(zone)
            if container is None:
                continue
            left = container.mapTo(frame, QPoint(0, 0)).x()
            right = left + container.width()
            if left <= x <= right:
                return zone
            dist = min(abs(x - left), abs(x - right))
            if best_dist is None or dist < best_dist:
                best_dist = dist
                best_zone = zone
        return best_zone

    def compute_drop_target(self, pos: QPoint, src_zone: str, src_index: int) -> _DropTarget:
        """Determine destination zone, post-removal list index, and indicator x-coordinate."""
        frame = self.bar.bar_frame
        dst_zone = self._zone_at_x(pos.x())
        widgets = self.bar.zone_widgets(dst_zone)
        remaining: list[BaseWidget] = [
            w for i, w in enumerate(widgets) if not (dst_zone == src_zone and i == src_index)
        ]

        last_visible_rect: QRect | None = None
        for rem_idx, widget in enumerate(remaining):
            if not widget.isVisible():
                continue
            top_left = widget.mapTo(frame, QPoint(0, 0))
            rect = QRect(top_left, widget.size())
            mid_x = rect.left() + rect.width() / 2.0
            if pos.x() < mid_x:
                return _DropTarget(dst_zone, rem_idx, rect.left())
            last_visible_rect = rect

        if last_visible_rect is not None:
            return _DropTarget(dst_zone, len(remaining), last_visible_rect.right() + 1)

        container = self.bar.zone_containers.get(dst_zone)
        if container is not None:
            left = container.mapTo(frame, QPoint(0, 0)).x()
            zone_cfg = self.bar.config.layouts.model_dump()[dst_zone]
            alignment = zone_cfg["alignment"]
            if alignment == "right":
                indicator_x = left + container.width() - 4
            elif alignment == "center":
                indicator_x = left + container.width() // 2
            else:
                indicator_x = left + 4
        else:
            indicator_x = pos.x()
        return _DropTarget(dst_zone, len(remaining), indicator_x)

    def handle_mouse_press(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        pos = event.position().toPoint()
        hit = self._widget_at(pos)
        if hit is None:
            self._reset_drag()
            return
        self._press_pos = pos
        self.drag_source = hit
        self.dragging = False
        self.drop_target = None
        if self._overlay is not None:
            self._overlay.setCursor(Qt.CursorShape.ClosedHandCursor)
            self._overlay.update()
        event.accept()

    def handle_mouse_move(self, event: QMouseEvent) -> None:
        pos = event.position().toPoint()
        if self.drag_source is not None and (event.buttons() & Qt.MouseButton.LeftButton):
            if not self.dragging and self._press_pos is not None:
                threshold = max(4, QApplication.startDragDistance())
                if (pos - self._press_pos).manhattanLength() >= threshold:
                    self.dragging = True
            if self.dragging:
                self.drop_target = self.compute_drop_target(pos, self.drag_source.zone, self.drag_source.index)
                if self._overlay is not None:
                    self._overlay.update()
            event.accept()
            return

        hit = self._widget_at(pos)
        if hit != self.hovered:
            self.hovered = hit
            if self._overlay is not None:
                cursor = Qt.CursorShape.OpenHandCursor if hit is not None else Qt.CursorShape.ArrowCursor
                self._overlay.setCursor(cursor)
                self._overlay.update()

    def handle_mouse_release(self, event: QMouseEvent) -> None:
        if event.button() != Qt.MouseButton.LeftButton:
            return
        source = self.drag_source
        target = self.drop_target
        was_dragging = self.dragging
        self._reset_drag()

        if was_dragging and source is not None and target is not None:
            if (target.zone, target.index) != (source.zone, source.index):
                self.bar.commit_move(source.zone, source.index, target.zone, target.index)

        pos = event.position().toPoint()
        self.hovered = self._widget_at(pos)
        if self._overlay is not None:
            cursor = Qt.CursorShape.OpenHandCursor if self.hovered is not None else Qt.CursorShape.ArrowCursor
            self._overlay.setCursor(cursor)
            self._overlay.update()
        event.accept()

    def handle_leave(self) -> None:
        if not self.dragging and self.hovered is not None:
            self.hovered = None
            if self._overlay is not None:
                self._overlay.setCursor(Qt.CursorShape.ArrowCursor)
                self._overlay.update()

    @override
    def eventFilter(self, a0: QObject | None, a1: QEvent | None) -> bool:
        if a1 is None:
            return False
        if a0 is self.bar.bar_frame and a1.type() == QEvent.Type.Resize:
            if self._overlay is not None:
                self._overlay.setGeometry(self.bar.bar_frame.rect())
            return False
        if a1.type() == QEvent.Type.KeyPress:
            key_event = a1
            if isinstance(key_event, QKeyEvent) and key_event.key() == Qt.Key.Key_Escape:
                if self.dragging:
                    self._reset_drag()
                    if self._overlay is not None:
                        self._overlay.update()
                else:
                    self.bar.set_arranging(False)
                return True
        return False
