"""午休黑屏控制。

QML 负责把小组件区域扩散成整屏黑色遮罩；这个对象负责保存黑屏状态、
关闭/唤醒显示器，以及监听任意鼠标或键盘输入来唤醒屏幕。
"""

import sys

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QCursor
from loguru import logger


_WM_SYSCOMMAND = 0x0112
_HWND_BROADCAST = 0xFFFF
_SC_MONITORPOWER = 0xF170
_MONITOR_OFF = 2
_MONITOR_ON = -1

_ES_CONTINUOUS = 0x80000000
_ES_DISPLAY_REQUIRED = 0x00000002


class BlackScreenController(QObject):
    activeChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._active = False
        self._awake = True
        self._last_cursor = None
        self._keys_down: set[int] = set()

        # 等小组件扩散动画快结束时再关闭背光，避免动画被直接跳过。
        self._power_timer = QTimer(self)
        self._power_timer.setSingleShot(True)
        self._power_timer.setInterval(850)
        self._power_timer.timeout.connect(self._turn_monitor_off)

        # 显示器关闭后，Qt 仍然能收到 Windows 的输入状态；用轮询检测任意
        # 鼠标移动、点击或按键，主动把显示器唤醒。
        self._wake_timer = QTimer(self)
        self._wake_timer.setInterval(120)
        self._wake_timer.timeout.connect(self._check_input_wake)

    @Property(bool, notify=activeChanged)
    def active(self) -> bool:
        return self._active

    @Slot()
    def start(self) -> None:
        if self._active:
            return
        self._active = True
        self._awake = False
        self._wake_timer.stop()
        self.activeChanged.emit(True)
        self._power_timer.start()
        logger.info("Nap black screen started")

    @Slot()
    def stop(self) -> None:
        if not self._active:
            return
        self._power_timer.stop()
        self._wake_timer.stop()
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

    @staticmethod
    def _poll_keys() -> tuple[set[int], bool]:
        """读取当前按下的虚拟键，以及自上次读取后是否发生过按键。"""
        if sys.platform != "win32":
            return set(), False
        try:
            import ctypes

            user32 = ctypes.windll.user32
            down = set()
            pressed_since_last = False
            for vk in range(1, 0xFF):
                state = user32.GetAsyncKeyState(vk)
                if state & 0x8000:
                    down.add(vk)
                if state & 0x0001:
                    pressed_since_last = True
            return down, pressed_since_last
        except Exception:
            return set(), False

    def _turn_monitor_off(self) -> None:
        self._send_monitor_power(_MONITOR_OFF)
        # 关闭显示器之后再开始检测输入，避免关闭过程中误判为唤醒。
        self._awake = False
        self._last_cursor = QCursor.pos()
        self._keys_down, _ = self._poll_keys()
        self._wake_timer.start()

    def _turn_monitor_on(self) -> None:
        self._send_monitor_power(_MONITOR_ON)
        if sys.platform != "win32":
            return
        try:
            import ctypes

            # 强制显示器保持点亮，防止系统立即再次休眠。
            ctypes.windll.kernel32.SetThreadExecutionState(
                _ES_CONTINUOUS | _ES_DISPLAY_REQUIRED
            )
            ctypes.windll.kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
        except Exception:
            logger.exception("Failed to force display on")

    def _check_input_wake(self) -> None:
        if not self._active or self._awake:
            return

        cursor = QCursor.pos()
        keys, pressed = self._poll_keys()
        moved = self._last_cursor is not None and cursor != self._last_cursor
        new_keys = keys - self._keys_down
        if moved or pressed or new_keys:
            self._awake = True
            self._wake_timer.stop()
            self._turn_monitor_on()
            logger.info("Display woken by user input")

    def release(self) -> None:
        if self._active:
            self.stop()
