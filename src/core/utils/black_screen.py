"""午休黑屏控制。

QML 负责把小组件区域扩散成整屏黑色遮罩；这个对象只保存黑屏状态，并在
Windows 上尽量关闭显示器背光。普通 LCD 无法只点亮屏幕的某个小区域，
因此退出按钮所在的区域也只能在显示器被唤醒后才可见——任何鼠标/键盘输入
都会唤醒显示器，之后即可点击右下角的退出按钮。
"""

import sys

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from loguru import logger


_WM_SYSCOMMAND = 0x0112
_HWND_BROADCAST = 0xFFFF
_SC_MONITORPOWER = 0xF170
_MONITOR_OFF = 2
_MONITOR_ON = -1


class BlackScreenController(QObject):
    activeChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._active = False
        # 等小组件扩散动画快结束时再关闭背光，避免动画被直接跳过。
        self._power_timer = QTimer(self)
        self._power_timer.setSingleShot(True)
        self._power_timer.setInterval(850)
        self._power_timer.timeout.connect(self._turn_monitor_off)

    @Property(bool, notify=activeChanged)
    def active(self) -> bool:
        return self._active

    @Slot()
    def start(self) -> None:
        if self._active:
            return
        self._active = True
        self.activeChanged.emit(True)
        self._power_timer.start()
        logger.info("Nap black screen started")

    @Slot()
    def stop(self) -> None:
        if not self._active:
            return
        self._power_timer.stop()
        self._turn_monitor_on()
        self._active = False
        self.activeChanged.emit(False)
        logger.info("Nap black screen stopped")

    @Slot(bool)
    def setActive(self, active: bool) -> None:
        if active:
            self.start()
        else:
            self.stop()

    @staticmethod
    def _send_monitor_power(state: int) -> None:
        if sys.platform != "win32":
            return
        try:
            import ctypes

            ctypes.windll.user32.SendMessageW(
                _HWND_BROADCAST,
                _WM_SYSCOMMAND,
                _SC_MONITORPOWER,
                state,
            )
        except Exception:
            logger.exception("Failed to change monitor power state")

    def _turn_monitor_off(self) -> None:
        self._send_monitor_power(_MONITOR_OFF)

    def _turn_monitor_on(self) -> None:
        self._send_monitor_power(_MONITOR_ON)

    def release(self) -> None:
        if self._active:
            self.stop()
