"""Windows 运行期防休眠守护模块（SetThreadExecutionState）。"""

from __future__ import annotations

import ctypes
import logging
import sys
import threading

logger = logging.getLogger(__name__)

ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
PREVENT_SLEEP_FLAGS = ES_CONTINUOUS | ES_SYSTEM_REQUIRED  # 0x80000001
RESTORE_SLEEP_FLAGS = ES_CONTINUOUS  # 0x80000000


class PowerGuard:
    """基于活动任务计数自动开启/解除 Windows 防系统睡眠策略。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active_tasks: set[str] = set()
        self._preventing: bool = False

    @property
    def is_preventing_sleep(self) -> bool:
        with self._lock:
            return self._preventing

    @property
    def active_count(self) -> int:
        with self._lock:
            return len(self._active_tasks)

    def _apply_windows_state(self, flags: int) -> bool:
        if sys.platform != "win32":
            return False
        try:
            kernel32 = ctypes.windll.kernel32
            res = kernel32.SetThreadExecutionState(flags)
            return bool(res)
        except Exception as exc:
            logger.warning("调用 SetThreadExecutionState(0x%X) 失败: %s", flags, exc)
            return False

    def acquire(self, task_id: str) -> bool:
        """标记任务处于 running 或 waiting_approval，阻止系统自动睡眠。"""
        with self._lock:
            self._active_tasks.add(task_id)
            if not self._preventing:
                self._apply_windows_state(PREVENT_SLEEP_FLAGS)
                self._preventing = True
            return self._preventing

    def release(self, task_id: str) -> bool:
        """任务结束或停止时释放；全部任务结束后恢复系统正常省电策略。"""
        with self._lock:
            self._active_tasks.discard(task_id)
            if not self._active_tasks and self._preventing:
                self._apply_windows_state(RESTORE_SLEEP_FLAGS)
                self._preventing = False
            return self._preventing

    def release_all(self) -> None:
        """程序退出时强制恢复系统默认电源策略。"""
        with self._lock:
            self._active_tasks.clear()
            if self._preventing:
                self._apply_windows_state(RESTORE_SLEEP_FLAGS)
                self._preventing = False
