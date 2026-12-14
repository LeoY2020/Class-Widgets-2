import sys
from pathlib import Path
from PySide6.QtCore import QObject, Signal, QRect, QRectF, QPointF, Qt, QTimer
from PySide6.QtGui import QRegion, QCursor, QPainterPath
from PySide6.QtWidgets import QWidget
from loguru import logger

from src.core import QML_PATH
from src.core.storage.directories import CW_PATH

from src.core.themes.manager import DEFAULT_THEME_ID

from src.core.themes.interceptor import ThemeUrlInterceptor
from src.core.windows.windows import ReleasableWindow


class WidgetsWindow(ReleasableWindow, QObject):
    themeReadyToReload = Signal()
    qmlReady = Signal()
    themeLoadFailed = Signal(str)

    def __init__(self, app_central: QObject):
        super().__init__(app_central)
        self.app_central = app_central
        self.accepts_input = True
        self._theme_reloading = False

        self.engine.addImportPath(CW_PATH)
        self.qml_main_path = Path(QML_PATH / "MainInterface.qml")
        self.interactive_rect = QRegion()
        self._mask_update_pending = False
        self._qml_ready = False
        # 每个小组件对应一个透明模糊窗口，只覆盖小组件自身区域。
        self._blur_windows: list[QWidget] = []
        
        # 初始化主题拦截器
        self.interceptor = ThemeUrlInterceptor(self)
        self.engine.setUrlInterceptor(self.interceptor)

        self.engine.objectCreated.connect(self.on_qml_ready, type=Qt.ConnectionType.QueuedConnection)
        self.engine.warnings.connect(self._on_qml_warnings)

    def _start_listening(self):
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.update_mouse_state)
        self.timer.start(33)  # 大约每秒30帧检测一次
        black_screen = getattr(self.app_central, "black_screen", None)
        if black_screen is not None:
            black_screen.activeChanged.connect(self._on_black_screen_changed)

    def _on_black_screen_changed(self, active: bool):
        """黑屏遮罩出现/收起时同步窗口输入区域。

        收起动画需要一段时间，动画结束后再刷新一次，避免黑色遮罩扩散时
        被旧的窗口 mask 裁掉。
        """
        self.schedule_mask_update()
        QTimer.singleShot(1200, self.schedule_mask_update)

    def run(self):
        """启动widgets窗口"""
        self.app_central.widgets_model.load_config()
        # Connect before the first load so an invalid startup theme can be
        # replaced immediately when the failure handler selects the default.
        self.app_central.theme_manager.themeChanged.connect(self.on_theme_changed)
        self._load_with_theme()

    def release(self):
        if self.is_released:
            return

        timer = getattr(self, "timer", None)
        if timer:
            timer.stop()
        for helper in self._blur_windows:
            helper.close()
            helper.deleteLater()
        self._blur_windows.clear()
        try:
            self.app_central.theme_manager.themeChanged.disconnect(self.on_theme_changed)
        except (RuntimeError, TypeError):
            pass
        super().release()

    def _load_with_theme(self):
        """加载QML并应用主题"""
        # 确保 src/qml 在导入路径中，以便能找到 ClassWidgets 模块
        self.engine.addImportPath(str(QML_PATH))

        current_theme_id = self.app_central.theme_manager.currentTheme
        if current_theme_id:
            # 验证主题是否存在
            if not self.app_central.theme_manager.isThemePathValid(current_theme_id):
                logger.error(f"Current theme '{current_theme_id}' path is invalid during initial load")
                logger.info(f"Falling back to default theme: {DEFAULT_THEME_ID}")
                # 切换到默认主题
                self.app_central.theme_manager.themeChange(DEFAULT_THEME_ID)
                current_theme_id = self.app_central.theme_manager.currentTheme

            current_theme_path = self.app_central.theme_manager.getThemePath(current_theme_id)
            if current_theme_path:
                logger.info(f"Setting theme interceptor path: {current_theme_path}")
                self.interceptor.set_theme(current_theme_path)
            else:
                logger.warning(f"Theme path is empty for theme: {current_theme_id}")
        else:
            logger.warning("No current theme ID set")

        self.load(self.qml_main_path)

        self._start_listening()

    @property
    def is_qml_ready(self) -> bool:
        return self._qml_ready

    def on_theme_changed(self):
        """主题变更时重新加载界面"""
        if self._theme_reloading:
            logger.info("Theme reload in progress, skipping")
            return

        self._theme_reloading = True
        logger.info("Theme changed, starting reload process")

        current_theme_id = self.app_central.theme_manager.currentTheme

        if not self.app_central.theme_manager.isThemePathValid(current_theme_id):
            logger.error(f"Theme '{current_theme_id}' path is invalid during theme change")
            logger.info(f"Falling back to default theme: {DEFAULT_THEME_ID}")
            self.app_central.theme_manager.themeChange(DEFAULT_THEME_ID)
            current_theme_id = self.app_central.theme_manager.currentTheme

        if current_theme_id:
            current_theme_path = self.app_central.theme_manager.getThemePath(current_theme_id)
            if current_theme_path:
                logger.info(f"Updating theme interceptor path: {current_theme_path}")
                self.interceptor.set_theme(current_theme_path)
            else:
                logger.warning(f"Theme path is empty for theme: {current_theme_id}")
                self.interceptor.set_theme(None)
        else:
            logger.warning("No current theme ID set during theme change")
            self.interceptor.set_theme(None)

        # Do not collect QML garbage from inside a Loader warning/object
        # creation callback. On some Qt versions this blocks the GUI thread
        # while the failing component is still being torn down.
        QTimer.singleShot(0, self._finish_theme_reload)

    def _finish_theme_reload(self):
        # Theme components are resolved by QML's type cache. Clear it before
        # recreating the theme-owned Loader contents. The widget reload is
        # intentionally deferred until the theme Loader reports Ready.
        try:
            self.engine.clearComponentCache()
            self.app_central.theme_manager.themeReadyToReload.emit()
        except Exception:
            logger.exception("Theme component reload failed")
            self.abort_theme_reload()
            return
        logger.info("Theme component cache cleared; waiting for theme readiness")


    def _trigger_widget_reload(self):
        """触发 widgets 重新加载"""
        logger.info("Triggering widget reload")
        self.app_central.theme_manager.widgetsReadyToReload.emit()

    def confirm_theme_load_ready(self):
        """Release the theme reload gate after a theme component is Ready."""
        if not self._theme_reloading:
            return

        self._trigger_widget_reload()
        self._theme_reloading = False
        logger.info("Theme component is ready; widget reload signal sent")

    def abort_theme_reload(self):
        """Allow the recovery path to select and load the fallback theme."""
        if self._theme_reloading:
            self._theme_reloading = False
            logger.info("Theme reload aborted; waiting for fallback theme")

    def on_qml_ready(self, obj, obj_url):
        if Path(obj_url.toLocalFile()).resolve() != self.qml_main_path.resolve():
            return

        if obj is None:
            failed_theme = self.app_central.theme_manager.currentTheme
            logger.error(f"Main QML Load Failed for theme '{failed_theme}'")
            self._apply_empty_mask()
            self._qml_ready = False
            self.abort_theme_reload()
            self.themeLoadFailed.emit(failed_theme)
            return

        if self._qml_ready:
            return

        widgets_loader = obj.findChild(QObject, "widgetsLoader")
        if widgets_loader:
            widgets_loader.geometryChanged.connect(self.schedule_mask_update)
            widgets_loader.contentGeometryChanged.connect(self.schedule_mask_update)

            # 连接浮窗容器的几何变化信号
            floating_container = obj.findChild(QObject, "floatingWidgetContainer")
            if floating_container:
                floating_container.geometryChanged.connect(self.schedule_mask_update)
                logger.info("Floating widget container connected for mask updates")

            self.schedule_mask_update()
            self._qml_ready = True
            self.qmlReady.emit()
            return
        logger.error("'widgetsLoader' object has not found'")
        self._apply_empty_mask()
        self.abort_theme_reload()
        self.themeLoadFailed.emit(self.app_central.theme_manager.currentTheme)

    def _on_qml_warnings(self, warnings):
        """Log QML warnings without treating runtime diagnostics as load failures.

        Qt reports binding loops and non-bindable-property notices through the
        same warnings channel as component errors. The main QML object and
        Loader status are the authoritative signals for a failed theme load;
        warnings alone are not.
        """
        theme_path = self.app_central.theme_manager.getThemePath(
            self.app_central.theme_manager.currentTheme
        )
        if not theme_path:
            return

        theme_root = Path(theme_path).resolve()
        for warning in warnings:
            source_path = Path(warning.url().toLocalFile()).resolve()
            try:
                source_path.relative_to(theme_root)
            except ValueError:
                continue

            description = warning.description()
            logger.warning("Theme QML warning at {}: {}", source_path, description)

    def _ensure_blur_helpers(self, count: int):
        """创建只覆盖单个小组件区域的透明模糊窗口。"""
        while len(self._blur_windows) < count:
            helper = QWidget()
            helper.setWindowFlags(
                Qt.Tool
                | Qt.FramelessWindowHint
                | Qt.WindowTransparentForInput
                | Qt.WindowDoesNotAcceptFocus
                | Qt.WindowStaysOnTopHint
            )
            helper.setAttribute(Qt.WA_TranslucentBackground, True)
            helper.setAttribute(Qt.WA_TransparentForMouseEvents, True)
            helper.setAttribute(Qt.WA_ShowWithoutActivating, True)
            helper.setFocusPolicy(Qt.NoFocus)
            helper.show()
            self._blur_windows.append(helper)

    @staticmethod
    def _enable_accent_blur(helper: QWidget):
        """对单个辅助窗口启用 Acrylic 模糊，区域仅等于该小组件。"""
        try:
            import ctypes
            from ctypes import wintypes

            class AccentPolicy(ctypes.Structure):
                _fields_ = [
                    ("AccentState", ctypes.c_int),
                    ("AccentFlags", ctypes.c_int),
                    ("GradientColor", ctypes.c_uint),
                    ("AnimationId", ctypes.c_int),
                ]

            class WindowCompositionAttribData(ctypes.Structure):
                _fields_ = [
                    ("Attribute", ctypes.c_int),
                    ("Data", ctypes.c_void_p),
                    ("SizeOfData", ctypes.c_size_t),
                ]

            accent = AccentPolicy()
            accent.AccentState = 4  # ACCENT_ENABLE_ACRYLICBLURBEHIND
            accent.AccentFlags = 0
            accent.GradientColor = 0x01000000  # 近乎全透明，仅提供模糊
            accent.AnimationId = 0

            data = WindowCompositionAttribData()
            data.Attribute = 19  # WCA_ACCENT_POLICY
            data.Data = ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p)
            data.SizeOfData = ctypes.sizeof(accent)

            set_window_composition_attribute = (
                ctypes.windll.user32.SetWindowCompositionAttribute
            )
            set_window_composition_attribute.argtypes = [
                wintypes.HWND,
                ctypes.POINTER(WindowCompositionAttribData),
            ]
            set_window_composition_attribute.restype = wintypes.BOOL
            set_window_composition_attribute(
                wintypes.HWND(int(helper.winId())),
                ctypes.byref(data),
            )
        except Exception:
            logger.exception("Failed to enable widget background blur")

    @staticmethod
    def _item_blur_geometry(item) -> tuple[QRect, float] | None:
        """返回小组件实际可见区域的场景矩形与圆角半径。

        delegate 的宽度包含右侧 spacing，直接使用会让模糊扩展到组件之间
        的间隙；这里改用 loader 中的实际内容项，并随其缩放/动画映射到场景。
        """
        try:
            content = item.property("contentItem")
            if content is None:
                return None
            content_w = float(content.width())
            content_h = float(content.height())
            if content_w <= 1 or content_h <= 1:
                return None

            top_left = content.mapToScene(QPointF(0.0, 0.0))
            bottom_right = content.mapToScene(
                QPointF(content_w, content_h)
            )
            left = int(round(min(top_left.x(), bottom_right.x())))
            top = int(round(min(top_left.y(), bottom_right.y())))
            width = int(round(abs(bottom_right.x() - top_left.x())))
            height = int(round(abs(bottom_right.y() - top_left.y())))
            if width <= 1 or height <= 1:
                return None

            radius = float(item.property("contentCornerRadius") or 0.0)
            # 内容可能被 visualScale / 拖拽缩放，按实际宽度换算圆角。
            radius *= width / content_w
            radius = max(0.0, min(radius, min(width, height) / 2))
            return QRect(left, top, width, height), radius
        except Exception:
            logger.debug("Failed to compute widget blur geometry")
            return None

    @staticmethod
    def _apply_rounded_mask(
        helper: QWidget, width: int, height: int, radius: float
    ):
        """让模糊辅助窗口跟随小组件圆角，避免四角露出矩形模糊。"""
        if radius <= 0.5:
            helper.clearMask()
            return
        path = QPainterPath()
        path.addRoundedRect(
            QRectF(0.0, 0.0, float(width), float(height)),
            radius,
            radius,
        )
        helper.setMask(QRegion(path.toFillPolygon().toPolygon()))

    def _set_widget_blur(self, rects: list[tuple[QRect, float]]):
        """只对每个小组件自身的矩形区域启用背景模糊。

        主窗口是整个屏幕大小的透明窗口，直接在主窗口上启用
        ``SetWindowCompositionAttribute`` 会把整屏都模糊掉。这里改为给每个
        小组件创建一个与它完全等大的透明辅助窗口，只对这些小窗口启用
        Acrylic 模糊，并把它们压在主窗口下方，因此只有小组件背景被模糊。
        辅助窗口同时按组件圆角裁剪，并排除组件之间的 spacing。
        """
        if sys.platform != "win32" or not self.root_window:
            return

        rects = rects or []
        if not rects:
            for helper in self._blur_windows:
                helper.hide()
            return

        self._ensure_blur_helpers(len(rects))
        try:
            import ctypes

            swp_nosize = 0x0001
            swp_nomove = 0x0002
            swp_noactivate = 0x0010
            main_hwnd = int(self.root_window.winId())

            for index, helper in enumerate(self._blur_windows):
                if index >= len(rects):
                    helper.hide()
                    continue

                rect, radius = rects[index]
                width = int(rect.width())
                height = int(rect.height())
                helper.setGeometry(
                    int(self.root_window.x() + rect.x()),
                    int(self.root_window.y() + rect.y()),
                    width,
                    height,
                )
                self._apply_rounded_mask(helper, width, height, radius)
                helper.show()
                if not helper.property("cw_blur_enabled"):
                    self._enable_accent_blur(helper)
                    helper.setProperty("cw_blur_enabled", True)
                # 辅助窗口保持在主窗口正下方，避免遮住小组件内容。
                ctypes.windll.user32.SetWindowPos(
                    int(helper.winId()),
                    main_hwnd,
                    0, 0, 0, 0,
                    swp_nosize | swp_nomove | swp_noactivate,
                )
        except Exception:
            logger.exception("Failed to update widget background blur")

    def _apply_empty_mask(self):
        """Keep a failed or incomplete QML load from exposing the full window."""
        self.interactive_rect = QRegion()
        self._set_widget_blur([])
        if self.root_window:
            self.root_window.setMask(QRegion(QRect(0, 0, 1, 1)))

    def schedule_mask_update(self):
        if self._mask_update_pending:
            return

        self._mask_update_pending = True
        QTimer.singleShot(0, self.update_mask)

    # 裁剪窗口
    def update_mask(self):
        self._mask_update_pending = False
        if not self.root_window:
            return

        mask = QRegion()
        widgets_loader = self.root_window.findChild(QObject, "widgetsLoader")
        if not widgets_loader:
            # An empty region clears the native mask and makes this full-screen
            # transparent window cover the entire desktop while QML is loading.
            self._apply_empty_mask()
            return

        black_screen_overlay = self.root_window.findChild(
            QObject, "blackScreenOverlay"
        )
        if black_screen_overlay and black_screen_overlay.property("visible"):
            # 黑屏遮罩需要覆盖整屏并接收“退出黑屏”按钮的点击。
            self.interactive_rect = QRegion(
                QRect(0, 0, self.root_window.width(), self.root_window.height())
            )
            self.root_window.setMask(QRegion())
            self._set_widget_blur([])
            return

        menu_show = widgets_loader.property("menuVisible") or False
        edit_mode = widgets_loader.property("editMode") or False
        if menu_show or edit_mode:
            self.interactive_rect = QRegion()
            self.root_window.setMask(QRegion())
            self._set_widget_blur([])
            return

        # 小组件在 WidgetsLayout（水平 ListView）中。ListView 会把 delegate 挂到自己的
        # contentItem 下，层级不固定，因此递归搜查带 widgetIndex 属性的项。
        # 位置用 mapToScene 换算，自动处理 contentItem 偏移。
        widget_rects: list[tuple[QRect, float]] = []
        widgets_layout = widgets_loader.findChild(QObject, "widgetsFlow")
        if widgets_layout:
            spacing = float(widgets_layout.property("spacing") or 0.0)

            def visit(item):
                for child in item.childItems():
                    if child.property("widgetIndex") is not None:
                        if child.width() <= 0 or child.height() <= 0 or not child.isVisible():
                            continue
                        scene_pos = child.mapToScene(QPointF(0.0, 0.0))
                        rect = QRect(
                            int(scene_pos.x()),
                            int(scene_pos.y()),
                            int(child.width()),
                            int(child.height()),
                        )
                        yield rect, child
                    else:
                        yield from visit(child)

            found = False
            for rect, child in visit(widgets_layout):
                found = True
                mask = mask.united(QRegion(rect))
                geometry = self._item_blur_geometry(child)
                if geometry is None:
                    # 内容尚未加载时退回 delegate 几何，并手动扣掉右侧 spacing。
                    grow = float(child.property("growFactor") or 1.0)
                    inset = int(round(spacing * grow / 2))
                    fallback_width = max(rect.width() - inset * 2, 1)
                    geometry = (
                        QRect(
                            rect.x() + inset,
                            rect.y(),
                            fallback_width,
                            rect.height(),
                        ),
                        0.0,
                    )
                widget_rects.append(geometry)

            # 兜底：若遍历未找到任何 delegate（例如 QML 层级变动），
            # 退化为使用容器自身几何。否则 mask 会是空的，
            # 窗口整体穿透输入，小组件点击（如点击隐藏）会完全失效。
            if not found:
                layout_w = int(widgets_layout.width())
                layout_h = int(widgets_layout.height())
                if layout_w > 0 and layout_h > 0:
                    layout_rect = QRect(
                        int(widgets_layout.mapToScene(QPointF(0.0, 0.0)).x()),
                        int(widgets_layout.mapToScene(QPointF(0.0, 0.0)).y()),
                        layout_w,
                        layout_h,
                    )
                    widget_rects.append((layout_rect, 0.0))
                    mask = mask.united(QRegion(layout_rect))

        # 浮窗区域加入 mask
        floating_container = self.root_window.findChild(QObject, "floatingWidgetContainer")
        # 非浮窗模式下容器不可见，因此不会扩大透明窗口的可交互区域。
        if floating_container and floating_container.isVisible():
            fw_x = int(floating_container.x())
            fw_y = int(floating_container.y())
            fw_scale = float(floating_container.property("scale") or 1.0)
            fw_w = int(floating_container.width() * fw_scale)
            fw_h = int(floating_container.height() * fw_scale)
            if fw_w > 0 and fw_h > 0:
                rect = QRect(fw_x, fw_y, fw_w, fw_h)
                mask = mask.united(QRegion(rect))
                geometry = self._item_blur_geometry(floating_container)
                if geometry is None:
                    radius = float(
                        floating_container.property("contentCornerRadius") or 0.0
                    ) * fw_scale
                    geometry = (rect, radius)
                widget_rects.append(geometry)

        self.interactive_rect = mask
        if mask.isEmpty():
            # setMask(QRegion()) clears the native mask, which makes the
            # full-screen transparent window cover the entire desktop. Keep a
            # minimal non-empty mask until a widget has a valid geometry.
            mask = QRegion(QRect(0, 0, 1, 1))
        self.root_window.setMask(mask)
        # 只模糊小组件实际占据的区域，避免整屏模糊。
        self._set_widget_blur(widget_rects)

    def update_mouse_state(self):
        if not self.interactive_rect:
            return  # 没有 mask 就不处理
        if getattr(self.app_central.black_screen, "active", False):
            return  # 午休黑屏时不参与悬停淡出
        if not self.app_central.configs.interactions.hover_fade:
            return  # 配置文件

        global_pos = QCursor.pos()
        local_pos = self.root_window.mapFromGlobal(global_pos)

        in_mask = self.interactive_rect.contains(local_pos)

        if in_mask and not self.accepts_input:
            self.root_window.setProperty(
                "mouseHovered",
                True
            )
            self.accepts_input = True

            # 鼠标不在有效区域
        elif not in_mask and self.accepts_input:
            self.root_window.setProperty(
                "mouseHovered",
                False
            )
            self.accepts_input = False
