"""午休黑屏控制。

QML 负责把小组件区域扩散成整屏黑色遮罩。这里使用显示器 DDC/CI 的
VCP 0xD6（Power Mode）直接控制面板电源，而不是通过
``SC_MONITORPOWER`` 让 Windows 挂起显示链路：

- DDC/CI 关屏只改变显示器电源模式，Windows 会话保持唤醒；
- 关闭之后仍然用 ``GetAsyncKeyState`` / ``QCursor.pos`` 轮询输入，
  检测到任意鼠标或键盘操作后通过 DDC/CI 把显示切回开启；
- 显示器不支持 DDC/CI 时自动退回整屏纯黑遮罩，不会影响输入和退出按钮。

DDC 调用可能阻塞数百毫秒，因此放在后台线程执行，并带有代次检查，避免
“先关后开”的线程顺序错乱。
"""

import ctypes
import sys
import threading
from ctypes import wintypes

from PySide6.QtCore import Property, QObject, QTimer, Signal, Slot
from PySide6.QtGui import QCursor
from loguru import logger


_WM_SYSCOMMAND = 0x0112
_HWND_BROADCAST = 0xFFFF
_SC_MONITORPOWER = 0xF170
_MONITOR_ON = -1

_ES_CONTINUOUS = 0x80000000
_ES_DISPLAY_REQUIRED = 0x00000002

_MONITOR_DEFAULTTONEAREST = 2
_VCP_POWER_MODE = 0xD6
_POWER_ON = 1
_POWER_OFF = 4


class _PhysicalMonitor(ctypes.Structure):
    _fields_ = [
        ("hPhysicalMonitor", wintypes.HANDLE),
        ("szPhysicalMonitorDescription", wintypes.WCHAR * 128),
    ]


class _DdcController:
    """通过 DDC/CI 控制当前鼠标所在显示器的电源模式。"""

    def __init__(self):
        self._lock = threading.Lock()
        self._handles: list[int] = []
        self._initialized = False
        self._power_supported = False

    def _initialize(self) -> None:
        if self._initialized or sys.platform != "win32":
            return
        self._initialized = True
        try:
            user32 = ctypes.WinDLL("user32")
            dxva2 = ctypes.WinDLL("dxva2")

            user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
            user32.GetCursorPos.restype = wintypes.BOOL
            user32.MonitorFromPoint.argtypes = [
                wintypes.POINT,
                wintypes.DWORD,
            ]
            user32.MonitorFromPoint.restype = wintypes.HANDLE

            dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.argtypes = [
                wintypes.HANDLE,
                ctypes.POINTER(wintypes.DWORD),
            ]
            dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
            dxva2.GetPhysicalMonitorsFromHMONITOR.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                ctypes.POINTER(_PhysicalMonitor),
            ]
            dxva2.GetPhysicalMonitorsFromHMONITOR.restype = wintypes.BOOL
            dxva2.SetVCPFeature.argtypes = [
                wintypes.HANDLE,
                wintypes.BYTE,
                wintypes.DWORD,
            ]
            dxva2.SetVCPFeature.restype = wintypes.BOOL
            dxva2.GetVCPFeatureAndVCPFeatureReply.argtypes = [
                wintypes.HANDLE,
                wintypes.BYTE,
                ctypes.c_void_p,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
            ]
            dxva2.GetVCPFeatureAndVCPFeatureReply.restype = wintypes.BOOL
            dxva2.DestroyPhysicalMonitors.argtypes = [
                wintypes.DWORD,
                ctypes.POINTER(_PhysicalMonitor),
            ]

            point = wintypes.POINT()
            if not user32.GetCursorPos(ctypes.byref(point)):
                return
            monitor = user32.MonitorFromPoint(
                point, _MONITOR_DEFAULTTONEAREST
            )
            if not monitor:
                return

            count = wintypes.DWORD()
            if not dxva2.GetNumberOfPhysicalMonitorsFromHMONITOR(
                monitor, ctypes.byref(count)
            ):
                return
            if count.value == 0:
                return

            monitors = (_PhysicalMonitor * count.value)()
            if not dxva2.GetPhysicalMonitorsFromHMONITOR(
                monitor, count.value, monitors
            ):
                return

            self._handles = [
                int(monitors[index].hPhysicalMonitor)
                for index in range(count.value)
            ]

            current = wintypes.DWORD()
            maximum = wintypes.DWORD()
            for handle in self._handles:
                if dxva2.GetVCPFeatureAndVCPFeatureReply(
                    wintypes.HANDLE(handle),
                    _VCP_POWER_MODE,
                    None,
                    ctypes.byref(current),
                    ctypes.byref(maximum),
                ) and current.value:
                    self._power_supported = True
                    break
            logger.info(
                "DDC/CI power control %s",
                "available" if self._power_supported else "not available",
            )
        except Exception:
            logger.exception("Failed to initialize DDC/CI")
            self._handles = []
            self._power_supported = False

    def set_power(self, on: bool) -> bool:
        with self._lock:
            self._initialize()
            if not self._handles:
                return False
            if not on and not self._power_supported:
                return False
            try:
                dxva2 = ctypes.WinDLL("dxva2")
                value = _POWER_ON if on else _POWER_OFF
                result = False
                for handle in self._handles:
                    if dxva2.SetVCPFeature(
                        wintypes.HANDLE(handle),
                        _VCP_POWER_MODE,
                        value,
                    ):
                        result = True
                return result
            except Exception:
                logger.exception("Failed to set DDC/CI power mode")
                return False

    def close(self) -> None:
        with self._lock:
            if not self._handles:
                return
            try:
                dxva2 = ctypes.WinDLL("dxva2")
                monitors = (_PhysicalMonitor * len(self._handles))()
                for index, handle in enumerate(self._handles):
                    monitors[index].hPhysicalMonitor = handle
                dxva2.DestroyPhysicalMonitors(
                    len(self._handles), monitors
                )
            except Exception:
                logger.exception("Failed to destroy physical monitors")
            self._handles = []


class BlackScreenController(QObject):
    activeChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._active = False
        self._awake = True
        self._last_cursor = None
        self._keys_down: set[int] = set()
        self._ddc = _DdcController()
        self._power_lock = threading.Lock()
        self._power_generation = 0

        # 等小组件扩散动画快结束时再关闭面板，避免动画被直接跳过。
        self._power_timer = QTimer(self)
        self._power_timer.setSingleShot(True)
        self._power_timer.setInterval(850)
        self._power_timer.timeout.connect(self._turn_panel_off)

        # DDC 关屏后系统仍保持唤醒，因此可以正常收到输入状态。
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
        self._request_panel_power(True)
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
    def _poll_keys() -> tuple[set[int], bool]:
        """读取当前按下的虚拟键，以及自上次读取后是否发生过按键。"""
        if sys.platform != "win32":
            return set(), False
        try:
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

    def _request_panel_power(self, on: bool) -> None:
        """在后台线程执行 DDC 调用，并用代次避免关/开顺序错乱。"""
        self._power_generation += 1
        generation = self._power_generation

        def worker():
            with self._power_lock:
                if generation != self._power_generation:
                    return
                if self._ddc.set_power(on):
                    logger.info(
                        "DDC/CI panel power -> %s", "on" if on else "off"
                    )

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _system_wake_fallback() -> None:
        """DDC 之外的系统级唤醒兜底。"""
        if sys.platform != "win32":
            return
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            user32.SendMessageW(
                _HWND_BROADCAST,
                _WM_SYSCOMMAND,
                _SC_MONITORPOWER,
                _MONITOR_ON,
            )
            kernel32.SetThreadExecutionState(
                _ES_CONTINUOUS | _ES_DISPLAY_REQUIRED
            )
            kernel32.SetThreadExecutionState(_ES_CONTINUOUS)
        except Exception:
            logger.exception("Failed to force display on")

    def _turn_panel_off(self) -> None:
        self._request_panel_power(False)
        # 关屏之后再开始检测输入，避免把关屏过程误判为唤醒。
        self._awake = False
        self._last_cursor = QCursor.pos()
        self._keys_down, _ = self._poll_keys()
        self._wake_timer.start()

    def _wake(self) -> None:
        if self._awake:
            return
        self._awake = True
        self._wake_timer.stop()
        self._request_panel_power(True)
        self._system_wake_fallback()
        logger.info("Display woken by user input")

    def _check_input_wake(self) -> None:
        if not self._active or self._awake:
            return
        cursor = QCursor.pos()
        keys, pressed = self._poll_keys()
        moved = self._last_cursor is not None and cursor != self._last_cursor
        new_keys = keys - self._keys_down
        if moved or pressed or new_keys:
            self._wake()

    def release(self) -> None:
        if self._active:
            self.stop()
        # 退出前同步恢复显示器电源，并释放 DDC 句柄。
        self._power_generation += 1
        self._ddc.set_power(True)
        self._ddc.close()
