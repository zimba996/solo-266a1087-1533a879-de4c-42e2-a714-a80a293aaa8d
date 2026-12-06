"""瓦片提前复制（prefetch）的逐文件额度闸门与索引确认门。

需求时序（与页面参数 ``tiles_prefetch_bytes`` 对应）：

* 值班员为每组设置“瓦片提前写入字节上限” ``cap``。``cap == 0`` 时，
  瓦片卷在索引副本摘要与固定版本台账记录核对通过之前一个字节都不写。
* ``cap > 0`` 时，瓦片卷准备好后即可逐文件复制：每个文件开始前都要求
  “已实际写入（含正在落盘的临时文件）字节 + 本文件大小 <= cap”，
  额度够写一个文件就先写；不够则在闸门上等待。
* 索引卷复制完成并通过摘要核对（版本 + index.json SHA256 + 清单条目）
  后调用 :meth:`CopyBudget.open_gate`，瓦片循环从 staging 中已有进度
  继续复制剩余文件（已原子落盘的文件不会重写）。
* 索引复制或摘要校验失败时调用 :meth:`CopyBudget.abort`，瓦片在当前
  文件边界（最多一个小瓦片复制时长）停止；编排层随后删除该组两卷副本。

计数口径：额度按“文件完整大小”在文件开始前判定，复制过程中按实际
write 的字节累加 ``early_bytes``——临时文件（``.copy-*``）写入的字节
同样计入，因此任何时刻瓦片副本（含临时文件）的实际字节数都不会越过
上限。
"""
from __future__ import annotations

import threading
from dataclasses import dataclass


class BudgetAbort(Exception):
    """瓦片复制被索引失败/校验失败中止。"""


@dataclass(frozen=True)
class Admission:
    go: bool
    early: bool  # 该文件是否在索引确认前的提前复制阶段


class CopyBudget:
    """单组瓦片复制的额度 + 索引确认门 + 中止信号（线程安全）。"""

    def __init__(self, cap_bytes: int) -> None:
        self._cond = threading.Condition()
        self.cap_bytes = max(0, int(cap_bytes))
        self.gate_open = False
        self.aborted = False
        self.copy_done = False

        # 提前阶段实际写入字节（含临时文件写入；逐 chunk 累加）
        self.early_bytes = 0
        self.early_files = 0
        # 瓦片副本累计复制字节 / 文件数（含索引确认后的续拷）
        self.total_bytes = 0
        self.total_files = 0

        self._waiting = False
        self._current_early = False
        self._phase = "starting"

    # ------------------------------------------------------------------ #
    # 瓦片复制循环调用
    # ------------------------------------------------------------------ #
    def before_file(self, size: int) -> Admission:
        """阻塞到下一个文件可以开始；返回是否放行及是否属于提前阶段。

        返回 ``Admission(go=False)`` 表示整组应中止（索引失败）。
        """
        with self._cond:
            while True:
                if self.aborted:
                    self._waiting = False
                    self._phase = "aborted"
                    return Admission(False, False)
                if self.gate_open:
                    self._waiting = False
                    self._current_early = False
                    self._phase = "resuming" if not self.copy_done else "done"
                    return Admission(True, False)

                # 索引尚未确认
                if self.cap_bytes <= 0:
                    # 填 0：等索引摘要核对通过后再写
                    self._waiting = True
                    self._phase = "waiting_index"
                    self._cond.wait()
                    continue

                if self.early_bytes + max(0, int(size)) <= self.cap_bytes:
                    # 额度够写这一个文件：立即开始提前复制
                    self._waiting = False
                    self._current_early = True
                    self._phase = "prefetching"
                    return Admission(True, True)

                # 剩余额度连一个文件都放不下：暂停，等索引确认后续拷
                self._waiting = True
                self._phase = "waiting_index"
                self._cond.wait()

    def note_written(self, chunk_bytes: int, early: bool) -> None:
        """复制线程每写一个 chunk 调用；临时文件落盘字节即时计入。"""
        n = max(0, int(chunk_bytes))
        with self._cond:
            self.total_bytes += n
            if early:
                self.early_bytes += n

    def note_file_committed(self, size: int, early: bool) -> None:
        """一个文件已原子替换为正式文件名后记账（文件数口径）。"""
        with self._cond:
            self.total_files += 1
            if early:
                self.early_files += 1

    def mark_copy_done(self) -> None:
        with self._cond:
            self.copy_done = True
            if not self.aborted:
                self._phase = "done"
            self._cond.notify_all()

    def sleep_abortable(self, seconds: float) -> bool:
        """准备阶段 sleep；索引失败可立即唤醒。返回 False 表示已中止。"""
        with self._cond:
            if self.aborted:
                return False
            self._cond.wait(timeout=max(0.0, float(seconds)))
            return not self.aborted

    # ------------------------------------------------------------------ #
    # 索引任务 / 编排层调用
    # ------------------------------------------------------------------ #
    def open_gate(self) -> None:
        """索引副本摘要与固定版本记录核对通过：放行后续复制。"""
        with self._cond:
            self.gate_open = True
            self._waiting = False
            if not self.copy_done and not self.aborted:
                self._phase = "resuming"
            self._cond.notify_all()

    def abort(self, reason: str = "") -> None:
        """索引复制或校验失败：停止瓦片复制。"""
        with self._cond:
            self.aborted = True
            self._waiting = False
            self._phase = "aborted"
            self.abort_reason = reason
            self._cond.notify_all()

    # ------------------------------------------------------------------ #
    # 状态快照（API 轮询 / 持久化 / 页面展示）
    # ------------------------------------------------------------------ #
    def snapshot(self) -> dict:
        with self._cond:
            return {
                "cap_bytes": self.cap_bytes,
                "gate_open": self.gate_open,
                "aborted": self.aborted,
                "phase": self._phase,
                "early_bytes": self.early_bytes,
                "early_files": self.early_files,
                "total_bytes": self.total_bytes,
                "total_files": self.total_files,
                "waiting": self._waiting,
                "copy_done": self.copy_done,
            }
