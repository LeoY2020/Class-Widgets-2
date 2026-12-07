"""午休黑屏控制。

QML 负责把小组件区域扩散成整屏黑色遮罩。这里只保存黑屏状态，不再直接
关闭显示器背光——通过 ``SC_MONITORPOWER`` 关闭显示器后，部分 Windows
设备无法被普通鼠标/键盘输入唤醒（俗称“睡死”）。因此改用整屏纯黑遮罩，
既保持视觉效果，也保证点击、移动鼠标或按键都能正常操作退出按钮。
"""

from PySide6.QtCore import Property, QObject, Signal, Slot
from loguru import logger


class BlackScreenController(QObject):
    activeChanged = Signal(bool)

    def __init__(self, parent: QObject | None = None):
        super().__init__(parent)
        self._active = False

    @Property(bool, notify=activeChanged)
    def active(self) -> bool:
        return self._active

    @Slot()
    def start(self) -> None:
        if self._active:
            return
        self._active = True
        self.activeChanged.emit(True)
        logger.info("Nap black screen started")

    @Slot()
    def stop(self) -> None:
        if not self._active:
            return
        self._active = False
        self.activeChanged.emit(False)
        logger.info("Nap black screen stopped")

    @Slot(bool)
    def setActive(self, active: bool) -> None:
        if active:
            self.start()
        else:
            self.stop()

    def release(self) -> None:
        if self._active:
            self.stop()
