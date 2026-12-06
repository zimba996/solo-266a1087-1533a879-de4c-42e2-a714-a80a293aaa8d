"""快照演练编排引擎：发布台账、停写屏障、快照组状态机、字节计量与试读。

时序模型（与需求逐条对应）：

1. POST /api/groups 在请求线程内同步完成“建组 + 捕获发起时最后完成发布
   target_version + 打开全局停写窗口 + 启动到点强制恢复定时器”，然后才
   启动后台编排线程。因此接口返回后新发布立即被拒（409）。
2. 编排线程先执行“固定版本”阶段（pin_delay 为演练用模拟耗时）。固定提交
   成功的同一临界区内结束停写窗口、取消定时器、恢复写入，记录真实停写时长。
3. 若停写上限到期时版本仍未固定（截止定时器先拿到屏障），定时器强制恢复
   写入并把组标记为 version_not_pinned_by_deadline —— 该组不可试读。
4. 固定之后索引卷与瓦片卷并行任务，但引入“瓦片提前写入额度闸门”：
   - 索引卷按各自配置 sleep 模拟慢快照，复制到 staging 后立即做
     **索引摘要核对**（副本 index.json 的版本 + SHA256 + 清单条目与
     发布台账中固定版本记录一致）；通过后打开 CopyBudget 闸门。
   - 瓦片卷准备好后，若每组 `tiles_prefetch_bytes > 0`，可在索引确认前
     逐文件提前复制：每个文件开始前校验“已实际写入字节（含临时文件）
     + 本文件 <= 额度”，额度够一个文件就先写、不够则等待；额度填 0 时
     瓦片在闸门打开前一个字节都不写。
   - 闸门打开后瓦片从 staging 已有进度继续复制剩余文件（原子落盘、
     同名同大小跳过）。
5. 索引复制注入失败 / 复制异常 / 摘要核对失败：budget.abort() 让瓦片在
   文件边界停止，组判失败并由编排层 `discard_group_copies` 清掉该组
   staging 与 snapshots 下两卷副本；瓦片被中止记录为 tiles_copy_stopped。
6. 两卷复制都成功后统一 promote 为 snapshots/<gid>/<vol>，再跑原
   `storage.verify_group` 全量校验（索引哈希 + 每张瓦片 size/sha256）；
   任一失败或校验不过，组 failed 且不可试读；更早的 completed 组不受影响，
   照常试读。

版本数据采用“不可变版本目录 + 原子 current 指针”，所以停写在版本固定点
结束后，后台卷拷贝即使与新发布并发，也只会读到完整的不可变旧版本树；
试读严格按 pinned_version 从组副本读取并校验哈希。
"""
from __future__ import annotations

import copy
import json
import os
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, storage
from .prefetch import BudgetAbort, CopyBudget


# --------------------------------------------------------------------------- #
# 异常 -> HTTP 状态
# --------------------------------------------------------------------------- #
class DrillError(Exception):
    status = 400
    code = "drill_error"

    def __init__(self, message: str, code: str | None = None, status: int | None = None):
        super().__init__(message)
        if code:
            self.code = code
        if status:
            self.status = status


class WriteStopped(DrillError):
    status = 409
    code = "write_stopped"


class StopAlreadyActive(DrillError):
    status = 409
    code = "stop_already_active"


class NoCompletedPublish(DrillError):
    status = 409
    code = "no_completed_publish"


class GroupNotFound(DrillError):
    status = 404
    code = "group_not_found"


class GroupNotReadable(DrillError):
    status = 409
    code = "group_not_readable"


def _now_iso() -> str:
    return datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")


def _clamp(value: Any, default: float, lo: float, hi: float) -> float:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return default
    if v != v:  # NaN
        return default
    return min(hi, max(lo, v))


def _clamp_int(value: Any, default: int, lo: int, hi: int) -> int:
    try:
        v = int(float(value))
    except (TypeError, ValueError):
        return default
    return min(hi, max(lo, v))


# 瓦片提前写入字节上限的允许范围（演练卷很小，上限给到 64MiB 足够）
PREFETCH_CAP_MAX = 64 * 1024 * 1024
DEFAULT_PREFETCH_CAP = _clamp_int(
    os.environ.get("MAP_TILES_PREFETCH_DEFAULT", "16384"), 16384, 0, PREFETCH_CAP_MAX
)


# --------------------------------------------------------------------------- #
# 停写会话
# --------------------------------------------------------------------------- #
class StopSession:
    def __init__(self, group_id: str, limit_s: float):
        now = datetime.now().astimezone()
        self.group_id = group_id
        self.limit_s = limit_s
        self.started_mono = time.monotonic()
        self.started_iso = now.isoformat(timespec="seconds")
        self.deadline_iso = (now + timedelta(seconds=limit_s)).isoformat(timespec="seconds")
        self.deadline_mono = self.started_mono + limit_s
        self.active = True
        self.expired = False      # 是否由截止定时器强制结束
        self.forced = False
        self.pinned = False
        self.ended_mono: float | None = None
        self.ended_iso: str | None = None
        self.duration_ms: float | None = None
        self.rejected_writes = 0
        self.timer: threading.Timer | None = None

    def finish_locked(self, forced: bool) -> float:
        self.active = False
        self.forced = forced
        if forced:
            self.expired = True
        self.ended_mono = time.monotonic()
        self.ended_iso = _now_iso()
        self.duration_ms = round((self.ended_mono - self.started_mono) * 1000, 1)
        return self.duration_ms


# --------------------------------------------------------------------------- #
# 引擎
# --------------------------------------------------------------------------- #
class DrillEngine:
    VOLUMES = ("tiles", "index")
    VOLUME_CN = {"tiles": "瓦片卷", "index": "索引卷"}

    def __init__(self) -> None:
        config.ensure_layout()
        storage.cleanup_all_staging()  # 清理上次残留的中间副本

        self.state_lock = threading.RLock()
        self.write_lock = threading.RLock()  # 串行化发布写操作

        self.publishes: list[dict] = []
        self.groups: dict[str, dict] = {}
        self.group_order: list[str] = []
        self.group_seq = 0
        self.publish_seq = 0
        self.settings: dict[str, float] = {
            "stop_limit_s": config.DEFAULT_STOP_LIMIT_S,
            "pin_delay_s": 0.2,
            "tiles_prefetch_bytes": float(DEFAULT_PREFETCH_CAP),
        }
        # 每组的瓦片额度/索引闸门协调器（仅进程内，重启后随组失败重建语义）
        self.coords: dict[str, CopyBudget] = {}
        self.stats: dict[str, int] = {
            "publishes_total": 0,
            "groups_total": 0,
            "groups_completed": 0,
            "groups_failed": 0,
            "rejected_writes_total": 0,
            "intermediate_bytes_copied": 0,
            "peak_intermediate_bytes": 0,
        }
        self.events: deque[dict] = deque(maxlen=200)
        self.event_seq = 0
        self.stop: StopSession | None = None
        self.meter = storage.ByteMeter(peak_baseline=0)

        self._load_state()
        self.meter.peak = int(self.stats.get("peak_intermediate_bytes", 0))
        self._log("引擎已启动，两个 PVC 卷与快照目录就绪", "ok")

    # --------------------------- 持久化 --------------------------- #
    def _load_state(self) -> None:
        if not config.STATE_FILE.exists():
            return
        try:
            data = json.loads(config.STATE_FILE.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        self.publishes = data.get("publishes", [])
        self.publish_seq = int(data.get("publish_seq", len(self.publishes)))
        self.group_seq = int(data.get("group_seq", 0))
        self.settings.update(data.get("settings", {}))
        self.stats.update(data.get("stats", {}))
        for g in data.get("groups", []):
            gid = g["id"]
            if g.get("status") == "running":
                g["status"] = "failed"
                g["error_code"] = "interrupted_by_restart"
                g["error"] = "服务重启时该快照组仍在运行，演练标记为失败"
                g["readable"] = False
                g.setdefault("events", []).append(
                    {"t": _now_iso(), "level": "error", "msg": g["error"]}
                )
            self.groups[gid] = g
            self.group_order.append(gid)
        for ev in data.get("events", [])[-100:]:
            self.events.append(ev)
            self.event_seq = max(self.event_seq, ev.get("id", 0))

    def _persist_locked(self) -> None:
        self.stats["peak_intermediate_bytes"] = max(
            int(self.stats.get("peak_intermediate_bytes", 0)), self.meter.peak
        )
        payload = {
            "publish_seq": self.publish_seq,
            "group_seq": self.group_seq,
            "settings": self.settings,
            "stats": self.stats,
            "publishes": self.publishes,
            "groups": [self.groups[gid] for gid in self.group_order],
            "events": list(self.events)[-100:],
        }
        tmp = config.STATE_FILE.with_name(f".drill-{time.time_ns()}.tmp")
        try:
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os_replace(tmp, config.STATE_FILE)
        except OSError:
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass

    def persist(self) -> None:
        with self.state_lock:
            self._persist_locked()

    # --------------------------- 事件 --------------------------- #
    def _log(self, msg: str, level: str = "info") -> None:
        self.event_seq += 1
        self.events.append(
            {"id": self.event_seq, "t": _now_iso(), "level": level, "msg": msg}
        )

    def _gev_locked(self, g: dict, msg: str, level: str = "info") -> None:
        g.setdefault("events", []).append({"t": _now_iso(), "level": level, "msg": msg})
        self._log(f"[{g['id']}] {msg}", level)

    # --------------------------- 设置 --------------------------- #
    def update_settings(self, patch: dict) -> dict:
        with self.state_lock:
            if "stop_limit_s" in patch:
                self.settings["stop_limit_s"] = _clamp(
                    patch["stop_limit_s"], self.settings["stop_limit_s"], 0.2, 60.0
                )
            if "pin_delay_s" in patch:
                self.settings["pin_delay_s"] = _clamp(
                    patch["pin_delay_s"], self.settings["pin_delay_s"], 0.0, 10.0
                )
            if "tiles_prefetch_bytes" in patch:
                self.settings["tiles_prefetch_bytes"] = float(
                    _clamp_int(
                        patch["tiles_prefetch_bytes"],
                        int(self.settings.get("tiles_prefetch_bytes", DEFAULT_PREFETCH_CAP)),
                        0,
                        PREFETCH_CAP_MAX,
                    )
                )
            self._persist_locked()
            return dict(self.settings)

    # --------------------------- 发布 --------------------------- #
    def publish(self, slow_ms: float = 0.0) -> dict:
        # 快速路径：停写中直接拒绝（计数在锁内补记）
        if self.stop is not None and self.stop.active:
            self._reject_write()
            raise WriteStopped("停写窗口内禁止发布；到达停写上限后会自动恢复写入")

        with self.write_lock:
            with self.state_lock:
                if self.stop is not None and self.stop.active:
                    self._reject_write_locked()
                    raise WriteStopped("停写窗口内禁止发布；到达停写上限后会自动恢复写入")
                self.publish_seq += 1
                seq = self.publish_seq
                published_at = _now_iso()
                if slow_ms > 0:
                    time.sleep(min(float(slow_ms), 5000) / 1000.0)

            release = storage.publish_release(seq, published_at)

            record = {
                "version": release.version,
                "seq": release.seq,
                "published_at": release.published_at,
                "tile_count": len(release.tiles),
                "index_bytes": release.index_bytes,
                "tiles_bytes": release.tiles_bytes,
                "total_bytes": release.total_bytes,
                "index_sha256": release.index_sha256,
                "tiles": release.tiles,
            }
            with self.state_lock:
                self.publishes.append(record)
                self.stats["publishes_total"] += 1
                self._log(
                    f"发布完成 {record['version']}：{record['tile_count']} 张瓦片，"
                    f"共 {record['total_bytes']:,} 字节（索引 {record['index_bytes']:,} / "
                    f"瓦片 {record['tiles_bytes']:,}）",
                    "ok",
                )
                self._persist_locked()
            return copy.deepcopy(record)

    def _reject_write(self) -> None:
        with self.state_lock:
            self._reject_write_locked()

    def _reject_write_locked(self) -> None:
        s = self.stop
        if s is None:
            return
        s.rejected_writes += 1
        self.stats["rejected_writes_total"] += 1
        g = self.groups.get(s.group_id)
        if g is not None:
            g["stop"]["rejected_writes"] = s.rejected_writes
        self._log(f"停写期间拦截一次发布请求（组 {s.group_id}，累计 {s.rejected_writes}）", "warn")

    # --------------------------- 发起快照组 --------------------------- #
    def create_group(self, params: dict) -> dict:
        stop_limit = _clamp(params.get("stop_limit_s"), self.settings["stop_limit_s"], 0.2, 60.0)
        pin_delay = _clamp(params.get("pin_delay_s"), self.settings["pin_delay_s"], 0.0, 10.0)

        # 每组的瓦片提前写入字节上限：缺省走服务端默认；显式 0 = 等索引
        # 摘要核对通过后再写瓦片。
        if params.get("tiles_prefetch_bytes", params.get("prefetch_bytes")) is None:
            prefetch_cap = _clamp_int(
                self.settings.get("tiles_prefetch_bytes", DEFAULT_PREFETCH_CAP),
                DEFAULT_PREFETCH_CAP, 0, PREFETCH_CAP_MAX,
            )
        else:
            prefetch_cap = _clamp_int(
                params.get("tiles_prefetch_bytes", params.get("prefetch_bytes")),
                DEFAULT_PREFETCH_CAP, 0, PREFETCH_CAP_MAX,
            )

        vol_params: dict[str, dict] = {}
        raw_vols = params.get("volumes") or {}
        for vol in self.VOLUMES:
            raw = raw_vols.get(vol) or {}
            vol_params[vol] = {
                "duration_s": _clamp(raw.get("duration_s"), 1.0, 0.0, 30.0),
                "fail": bool(raw.get("fail", False)),
                # 索引专用：复制后故意篡改副本，触发“摘要核对失败”分支
                "verify_fail": bool(raw.get("verify_fail", False)),
            }

        with self.state_lock:
            if self.stop is not None and self.stop.active:
                raise StopAlreadyActive(
                    f"已有停写窗口进行中（组 {self.stop.group_id}），请等待版本固定完成"
                )
            if not self.publishes:
                raise NoCompletedPublish("尚无任何完成的发布，请先发布新版地图再发起快照")

            self.group_seq += 1
            gid = f"G{self.group_seq:04d}"
            target = self.publishes[-1]["version"]  # 快照发起时最后一次完成的发布
            now = _now_iso()
            g: dict[str, Any] = {
                "id": gid,
                "seq": self.group_seq,
                "created_at": now,
                "started_unix": time.time(),
                "duration_ms": None,
                "status": "running",
                "target_version": target,
                "pinned_version": None,
                "pinned_at": None,
                "stop_limit_s": stop_limit,
                "pin_delay_s": pin_delay,
                "tiles_prefetch_bytes": prefetch_cap,
                "params": vol_params,
                "stop": {
                    "started_at": None,
                    "deadline_at": None,
                    "ended_at": None,
                    "duration_ms": None,
                    "capped": False,
                    "forced": False,
                    "pinned": False,
                    "rejected_writes": 0,
                },
                "volumes": {vol: None for vol in self.VOLUMES},
                "prefetch": {
                    "cap_bytes": prefetch_cap,
                    "gate_open": False,
                    "aborted": False,
                    "phase": "waiting_pin",
                    "early_bytes": 0,
                    "early_files": 0,
                    "total_bytes": 0,
                    "total_files": 0,
                },
                "events": [],
                "error_code": None,
                "error": None,
                "readable": False,
                "verification": None,
                "bytes": {"snapshot_total": 0, "copied_total": 0},
            }
            self.groups[gid] = g
            self.group_order.append(gid)
            self.stats["groups_total"] += 1

            session = StopSession(gid, stop_limit)
            session.timer = threading.Timer(stop_limit, self._on_stop_deadline, args=(gid,))
            session.timer.daemon = True
            self.stop = session

            g["stop"]["started_at"] = session.started_iso
            g["stop"]["deadline_at"] = session.deadline_iso
            self._gev_locked(
                g,
                f"发起双卷快照；快照发起时最后完成发布为 {target}，记为固定目标",
            )
            cap_desc = (
                "0（瓦片等待索引摘要核对通过后再写）"
                if prefetch_cap == 0
                else f"{prefetch_cap:,} 字节（索引确认前瓦片最多提前写这么多，临时文件计入）"
            )
            self._gev_locked(
                g,
                f"进入停写窗口：上限 {stop_limit:.2f}s，到点强制恢复；"
                f"版本固定模拟耗时 {pin_delay:.2f}s；瓦片提前写入额度 {cap_desc}",
                "warn",
            )
            session.timer.start()
            self._persist_locked()

        thread = threading.Thread(target=self._run_group, args=(gid,), name=f"snap-{gid}", daemon=True)
        thread.start()
        return self.get_group(gid)

    # --------------------------- 停写截止 --------------------------- #
    def _on_stop_deadline(self, gid: str) -> None:
        with self.state_lock:
            s = self.stop
            if s is None or s.group_id != gid or not s.active:
                return
            duration = s.finish_locked(forced=True)
            g = self.groups.get(gid)
            if g is not None:
                g["stop"].update({
                    "ended_at": s.ended_iso,
                    "duration_ms": duration,
                    "capped": True,
                    "forced": True,
                })
                self._gev_locked(
                    g,
                    f"到达停写上限 {s.limit_s:.2f}s（实际停写 {duration:.0f}ms），"
                    "强制恢复写入",
                    "error",
                )
            self._log(f"停写截止定时器触发：组 {gid} 已恢复写入", "error")
            self._persist_locked()

    def _release_stop_locked(self, gid: str) -> float | None:
        s = self.stop
        if s is None or s.group_id != gid or not s.active:
            return s.duration_ms if s else None
        duration = s.finish_locked(forced=False)
        if s.timer is not None:
            s.timer.cancel()
        g = self.groups.get(gid)
        if g is not None:
            g["stop"].update({
                "ended_at": s.ended_iso,
                "duration_ms": duration,
                "capped": False,
                "forced": False,
            })
        return duration

    # --------------------------- 快照组编排 --------------------------- #
    def _run_group(self, gid: str) -> None:
        g = self.groups[gid]
        target = g["target_version"]
        budget = CopyBudget(int(g.get("tiles_prefetch_bytes", 0)))
        self.coords[gid] = budget
        try:
            # 阶段 1：固定所需版本（演练用模拟耗时，可被截止定时器抢先）
            time.sleep(g["pin_delay_s"])

            with self.state_lock:
                s = self.stop
                expired = bool(s and s.group_id == gid and s.expired)
                if expired:
                    self._fail_group(
                        gid,
                        "version_not_pinned_by_deadline",
                        f"停写上限 {g['stop_limit_s']:.2f}s 到达时所需版本 {target} "
                        "尚未固定；写入已按要求恢复，该快照组不可试读",
                    )
                    return
                g["pinned_version"] = target
                g["pinned_at"] = _now_iso()
                g["stop"]["pinned"] = True
                duration = self._release_stop_locked(gid)
                self._gev_locked(
                    g,
                    f"所需版本已固定为 {target}；停写结束，恢复写入"
                    f"（实际停写 {duration:.0f}ms）",
                    "ok",
                )
                self._persist_locked()

            pin_rec = next((p for p in self.publishes if p["version"] == target), None)

            # 阶段 2：索引（慢卷 + 摘要闸门）与瓦片（额度内提前复制 + 续拷）
            # 并行；瓦片线程先启动，使其“卷准备好”后尽早拿到第一个文件。
            t_tiles = threading.Thread(
                target=self._run_tiles_volume, args=(gid, budget),
                name=f"{gid}-tiles", daemon=True,
            )
            t_index = threading.Thread(
                target=self._run_index_volume, args=(gid, budget, pin_rec),
                name=f"{gid}-index", daemon=True,
            )
            t_tiles.start()
            t_index.start()
            t_tiles.join()
            t_index.join()

            self._finalize_group(gid, budget)
        except Exception as exc:  # 编排兜底：任何意外都让组失败而不是悬挂
            budget.abort()
            with self.state_lock:
                self._fail_group(gid, "orchestrator_error", f"编排异常：{exc!r}")
        finally:
            self._record_group_duration(gid)

    def _record_group_duration(self, gid: str) -> None:
        """终端组记录整组耗时（发起请求建组 -> 编排落到终态）。"""
        with self.state_lock:
            g = self.groups.get(gid)
            if g is None:
                return
            if g.get("duration_ms") is None and g.get("started_unix"):
                g["duration_ms"] = round((time.time() - g["started_unix"]) * 1000, 1)
            coord = self.coords.get(gid)
            if coord is not None and g["status"] in ("completed", "failed"):
                g["prefetch"].update(coord.snapshot())
            self._persist_locked()

    def _pin_record(self, target: str) -> dict | None:
        with self.state_lock:
            return next((p for p in self.publishes if p["version"] == target), None)

    def _run_index_volume(self, gid: str, budget: CopyBudget, pin_rec: dict | None) -> None:
        """索引卷任务：模拟慢快照 -> 复制到 staging -> 摘要与台账核对 -> 开闸/中止。"""
        g = self.groups[gid]
        cfg = g["params"]["index"]
        cn = self.VOLUME_CN["index"]
        target = g["pinned_version"] or g["target_version"]
        t0 = time.monotonic()
        with self.state_lock:
            self._gev_locked(
                g,
                f"{cn}快照任务开始：模拟快照耗时 {cfg['duration_s']:.2f}s（慢卷），"
                f"失败注入={'是' if cfg['fail'] else '否'}，"
                f"摘要核对失败注入={'是' if cfg.get('verify_fail') else '否'}",
            )
            self._persist_locked()

        if not budget.sleep_abortable(cfg["duration_s"]):
            return  # 理论上索引任务不会被外部中止；保留 cooperative 语义

        if cfg["fail"]:
            result = {
                "ok": False,
                "volume": "index",
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": True,
                "error_code": "injected_snapshot_failure",
                "error": f"按演练配置注入{cn}快照失败（复制阶段）",
                "bytes": 0,
                "files": 0,
            }
            with self.state_lock:
                g["volumes"]["index"] = result
                self._gev_locked(g, f"{cn}复制失败（配置注入）：{result['error']}", "error")
                self._persist_locked()
            budget.abort("index injected failure")
            return

        staging_vol = config.STAGING_ROOT / gid / "index"
        prefix = f"staging/{gid}/index"
        try:
            copied_bytes, file_count = storage.copy_volume_to_staging(
                config.INDEX_ROOT, staging_vol, self.meter, prefix
            )

            # 故障注入：把刚复制的索引副本改坏（追加字节使摘要失配），
            # 真实场景对应“索引副本损坏/与固定版本记录不一致”。
            injected_verify_fail = bool(cfg.get("verify_fail"))
            if injected_verify_fail:
                bad_index = staging_vol / "versions" / target / "index.json"
                if bad_index.is_file():
                    with open(bad_index, "ab") as fh:
                        fh.write(b"\n")

            record = pin_rec or self._pin_record(target) or {}
            summary = storage.verify_index_summary(staging_vol, target, record)

            if not summary["ok"]:
                result = {
                    "ok": False,
                    "volume": "index",
                    "volume_cn": cn,
                    "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                    "snapshot_delay_s": cfg["duration_s"],
                    "injected": injected_verify_fail,
                    "error_code": "index_summary_verification_failed",
                    "error": f"{cn}副本摘要与固定版本 {target} 的台账记录核对失败："
                             + "；".join(summary["problems"][:4]),
                    "bytes": copied_bytes,
                    "files": file_count,
                    "summary": summary,
                }
                with self.state_lock:
                    g["volumes"]["index"] = result
                    self._gev_locked(
                        g,
                        f"{cn}摘要核对失败：{'；'.join(summary['problems'][:4])}",
                        "error",
                    )
                    self._persist_locked()
                budget.abort("index summary verification failed")
                return

            # 摘要核对通过：开放瓦片后续复制
            budget.open_gate()
            check_ms = round((time.monotonic() - t0) * 1000, 1)
            result = {
                "ok": True,
                "volume": "index",
                "volume_cn": cn,
                "duration_ms": check_ms,
                "snapshot_delay_s": cfg["duration_s"],
                "bytes": copied_bytes,
                "files": file_count,
                "path": str(staging_vol),
                "injected": False,
                "summary_checked": True,
                "index_sha256": summary["index_sha256"],
                "error": None,
            }
            with self.state_lock:
                g["volumes"]["index"] = result
                g["bytes"]["copied_total"] += copied_bytes
                self.stats["intermediate_bytes_copied"] += copied_bytes
                self._gev_locked(
                    g,
                    f"{cn}复制完成并通过摘要核对（版本 {target}，"
                    f"index SHA256 前 12 位 {str(summary['index_sha256'])[:12]}，"
                    f"{file_count} 个文件 / {copied_bytes:,} 字节，耗时 {check_ms:.0f}ms）；"
                    "已开放闸门，瓦片从已有进度继续复制",
                    "ok",
                )
                self._persist_locked()
        except Exception as exc:
            storage.discard_staging(gid, "index", self.meter)
            result = {
                "ok": False,
                "volume": "index",
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": cfg["fail"],
                "error_code": "copy_error",
                "error": repr(exc),
                "bytes": 0,
                "files": 0,
            }
            with self.state_lock:
                g["volumes"]["index"] = result
                self._gev_locked(g, f"{cn}复制异常：{exc!r}", "error")
                self._persist_locked()
            budget.abort("index copy error")

    def _run_tiles_volume(self, gid: str, budget: CopyBudget) -> None:
        """瓦片卷任务：准备延迟后按额度闸门逐文件提前复制，索引确认后续拷。"""
        g = self.groups[gid]
        cfg = g["params"]["tiles"]
        cn = self.VOLUME_CN["tiles"]
        cap = int(g.get("tiles_prefetch_bytes", 0))
        t0 = time.monotonic()
        with self.state_lock:
            self._gev_locked(
                g,
                f"{cn}快照任务开始：卷准备模拟耗时 {cfg['duration_s']:.2f}s；"
                f"提前写入额度上限 {cap:,} 字节（0=等索引摘要核对通过）；"
                f"失败注入={'是' if cfg['fail'] else '否'}",
            )
            self._persist_locked()

        if not budget.sleep_abortable(cfg["duration_s"]):
            self._store_tiles_cancelled(gid, budget, t0, "索引失败，瓦片卷准备阶段即被停止")
            return

        if cfg["fail"]:
            # 瓦片自身的注入失败（与索引闸门无关的原有故障注入）
            result = {
                "ok": False,
                "volume": "tiles",
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": True,
                "error_code": "injected_snapshot_failure",
                "error": f"按演练配置注入{cn}快照失败",
                "bytes": 0,
                "files": 0,
                "prefetch_bytes": budget.snapshot()["early_bytes"],
            }
            budget.abort("tiles injected failure")
            with self.state_lock:
                g["volumes"]["tiles"] = result
                self._gev_locked(g, f"{cn}复制失败（配置注入）：{result['error']}", "error")
                self._persist_locked()
            return

        staging_vol = config.STAGING_ROOT / gid / "tiles"
        prefix = f"staging/{gid}/tiles"
        try:
            copied_bytes, file_count = storage.copy_volume_budgeted(
                config.TILES_ROOT, staging_vol, self.meter, prefix, budget
            )
            budget.mark_copy_done()
            pre = budget.snapshot()
            copy_ms = round((time.monotonic() - t0) * 1000, 1)
            result = {
                "ok": True,
                "volume": "tiles",
                "volume_cn": cn,
                "duration_ms": copy_ms,
                "snapshot_delay_s": cfg["duration_s"],
                "bytes": copied_bytes,
                "files": file_count,
                "path": str(staging_vol),
                "injected": False,
                "prefetch_bytes": pre["early_bytes"],
                "prefetch_files": pre["early_files"],
                "error": None,
            }
            with self.state_lock:
                g["volumes"]["tiles"] = result
                g["bytes"]["copied_total"] += copied_bytes
                self.stats["intermediate_bytes_copied"] += copied_bytes
                g["prefetch"].update({
                    "cap_bytes": cap,
                    "gate_open": pre["gate_open"],
                    "aborted": False,
                    "phase": pre["phase"],
                    "early_bytes": pre["early_bytes"],
                    "early_files": pre["early_files"],
                    "total_bytes": pre["total_bytes"],
                    "total_files": pre["total_files"],
                })
                if cap > 0 and pre["early_bytes"] > 0:
                    self._gev_locked(
                        g,
                        f"{cn}复制完成：共 {file_count} 个文件 / {copied_bytes:,} 字节；"
                        f"索引确认前提前写入 {pre['early_bytes']:,} 字节 / "
                        f"{pre['early_files']} 个文件（上限 {cap:,} 字节，含临时文件），"
                        f"总耗时 {copy_ms:.0f}ms",
                        "ok",
                    )
                else:
                    self._gev_locked(
                        g,
                        f"{cn}复制完成：{file_count} 个文件 / {copied_bytes:,} 字节，"
                        f"总耗时 {copy_ms:.0f}ms（额度为 0，全部在索引摘要核对后复制）",
                        "ok",
                    )
                self._persist_locked()
        except BudgetAbort:
            self._store_tiles_cancelled(
                gid, budget, t0,
                "索引卷复制或摘要核对失败，瓦片提前复制已停止",
            )
        except Exception as exc:
            storage.discard_staging(gid, "tiles", self.meter)
            pre = budget.snapshot()
            result = {
                "ok": False,
                "volume": "tiles",
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": cfg["fail"],
                "error_code": "copy_error",
                "error": repr(exc),
                "bytes": 0,
                "files": pre["total_files"],
                "prefetch_bytes": pre["early_bytes"],
            }
            with self.state_lock:
                g["volumes"]["tiles"] = result
                g["prefetch"].update(pre)
                self._gev_locked(g, f"{cn}复制异常：{exc!r}", "error")
                self._persist_locked()

    def _store_tiles_cancelled(
        self, gid: str, budget: CopyBudget, t0: float, reason: str
    ) -> None:
        pre = budget.snapshot()
        result = {
            "ok": False,
            "volume": "tiles",
            "volume_cn": self.VOLUME_CN["tiles"],
            "duration_ms": round((time.monotonic() - t0) * 1000, 1),
            "injected": False,
            "error_code": "tiles_copy_stopped",
            "error": f"{reason}；已写提前字节 {pre['early_bytes']:,}，本组两卷副本将被清理",
            "bytes": 0,
            "files": pre["total_files"],
            "cancelled": True,
            "prefetch_bytes": pre["early_bytes"],
            "prefetch_files": pre["early_files"],
        }
        with self.state_lock:
            g = self.groups[gid]
            g["volumes"]["tiles"] = result
            g["prefetch"].update(pre)
            self._gev_locked(
                g,
                f"瓦片复制已停止：{reason}；停止前提前写入 {pre['early_bytes']:,} 字节"
                f"（{pre['early_files']} 个文件，临时文件已计入额度）",
                "error",
            )
            self._persist_locked()

    def _finalize_group(self, gid: str, budget: CopyBudget | None = None) -> None:
        with self.state_lock:
            g = self.groups[gid]
            if budget is not None:
                g["prefetch"].update(budget.snapshot())
            vols = g["volumes"]
            idx_res = vols.get("index")
            tiles_res = vols.get("tiles")

            # ---- 索引卷失败（注入复制失败 / 复制异常 / 摘要核对失败）：
            #      根因归索引，停止瓦片（budget.abort 已发），清掉两卷副本 ----
            if not (idx_res or {}).get("ok"):
                raw_code = (idx_res or {}).get("error_code") or "volume_snapshot_failed"
                if raw_code in ("injected_snapshot_failure", "copy_error"):
                    group_code = "volume_snapshot_failed"
                else:
                    group_code = raw_code  # index_summary_verification_failed
                root_reason = (idx_res or {}).get("error") or "索引卷快照失败"
                g["status"] = "failed"
                g["error_code"] = group_code
                g["error"] = (
                    f"{root_reason}；已停止本组瓦片复制，"
                    "并清理该组索引卷与瓦片卷的全部副本"
                )
                g["readable"] = False
                self.stats["groups_failed"] += 1
                self._gev_locked(g, g["error"], "error")
                self._persist_locked()
                storage.discard_group_copies(gid, self.meter)
                self._log(f"组 {gid} 因索引卷失败终止，两卷组副本已清理", "error")
                return

            # ---- 索引通过但瓦片失败（含被中止 / 复制异常 / 注入失败） ----
            if not (tiles_res or {}).get("ok"):
                g["status"] = "failed"
                g["error_code"] = "volume_snapshot_failed"
                g["error"] = (
                    f"瓦片卷快照未成功（{(tiles_res or {}).get('error_code') or 'unknown'}："
                    f"{(tiles_res or {}).get('error') or '未知错误'}）；该组不可试读，"
                    "已清理本组两卷副本"
                )
                g["readable"] = False
                self.stats["groups_failed"] += 1
                self._gev_locked(g, g["error"], "error")
                self._persist_locked()
                storage.discard_group_copies(gid, self.meter)
                return

            target = g["pinned_version"]
            pin_rec = next((p for p in self.publishes if p["version"] == target), None)
            if pin_rec is None:
                self._fail_group(gid, "pin_record_missing", f"台账中找不到固定版本 {target}")
                storage.discard_group_copies(gid, self.meter)
                return

            # 两卷复制都完成：把 staging 中间副本同文件系统 rename 提升为
            # snapshots/<gid>/<vol> 正式组副本，释放中间副本计量前缀。
            for vol in self.VOLUMES:
                staging_vol = config.STAGING_ROOT / gid / vol
                final_vol = config.SNAPSHOT_ROOT / gid / vol
                if staging_vol.exists():
                    storage.promote_staging(staging_vol, final_vol)
                self.meter.remove_prefix(f"staging/{gid}/{vol}")

            # 原校验：组副本索引摘要 SHA + 全部瓦片 size/sha256 与台账逐一核对
            verification = storage.verify_group(
                gid, target, pin_rec["tiles"], pin_rec.get("index_sha256")
            )
            g["verification"] = verification
            g["bytes"]["snapshot_total"] = sum(
                int((vols[v] or {}).get("bytes", 0)) for v in self.VOLUMES
            )
            if not verification["ok"]:
                g["status"] = "failed"
                g["error_code"] = "consistency_verification_failed"
                g["error"] = "组副本原校验失败：索引/瓦片未同时对应固定版本或哈希不一致"
                g["readable"] = False
                self.stats["groups_failed"] += 1
                self._gev_locked(g, f"{g['error']}；差异：{verification['mismatches'][:5]}", "error")
                self._persist_locked()
                return

            g["status"] = "completed"
            g["readable"] = True
            self.stats["groups_completed"] += 1
            pre = g.get("prefetch") or {}
            pre_desc = (
                f"，索引确认前提前写入 {pre.get('early_bytes', 0):,} 字节"
                f"（上限 {pre.get('cap_bytes', 0):,}）"
                if pre.get("early_bytes", 0)
                else "（未使用提前写入额度）"
            )
            self._gev_locked(
                g,
                f"快照组完成且两卷原校验通过：索引与 {verification['tiles_ok']} 张瓦片均对应 "
                f"{target}，可选中试读{pre_desc}",
                "ok",
            )
            self._log(
                f"快照组 {gid} 完成（固定 {target}）；整组耗时 "
                f"{(g.get('duration_ms') or 0):.0f}ms；中间副本峰值 {self.meter.peak:,} 字节",
                "ok",
            )
            self._persist_locked()

    def _fail_group(self, gid: str, code: str, message: str) -> None:
        g = self.groups.get(gid)
        if g is None:
            return
        g["status"] = "failed"
        g["error_code"] = code
        g["error"] = message
        g["readable"] = False
        self.stats["groups_failed"] += 1
        self._gev_locked(g, message, "error")
        # 若停写会话仍在（兜底），确保恢复
        s = self.stop
        if s is not None and s.group_id == gid and s.active:
            self._release_stop_locked(gid)
        self._persist_locked()

    # --------------------------- 查询 / 试读 --------------------------- #
    def get_group(self, gid: str) -> dict:
        with self.state_lock:
            g = self.groups.get(gid)
            if g is None:
                raise GroupNotFound(f"快照组 {gid} 不存在")
            return self._group_public_locked(g)

    def _group_public_locked(self, g: dict) -> dict:
        out = copy.deepcopy(g)
        s = self.stop
        if s is not None and s.group_id == g["id"] and s.active:
            out["stop"]["duration_ms_live"] = round(
                (time.monotonic() - s.started_mono) * 1000, 1
            )
            out["stop"]["rejected_writes"] = s.rejected_writes
        if g.get("status") == "running" and g.get("started_unix"):
            out["duration_ms_live"] = round((time.time() - g["started_unix"]) * 1000, 1)
        coord = self.coords.get(g["id"])
        if coord is not None:
            out["prefetch_live"] = coord.snapshot()
        # 顶层便捷别名：当前/终态“索引确认前实际提前写入字节数”
        pf = out.get("prefetch_live") or out.get("prefetch") or {}
        out["prefetch_bytes"] = int(pf.get("early_bytes", 0) or 0)
        out["prefetch_cap_bytes"] = int(
            g.get("tiles_prefetch_bytes", pf.get("cap_bytes", 0)) or 0
        )
        return out

    def state(self) -> dict:
        with self.state_lock:
            stop_public = None
            if self.stop is not None:
                s = self.stop
                stop_public = {
                    "group_id": s.group_id,
                    "active": s.active,
                    "limit_s": s.limit_s,
                    "started_at": s.started_iso,
                    "deadline_at": s.deadline_iso,
                    "duration_ms": s.duration_ms,
                    "duration_ms_live": (
                        round((time.monotonic() - s.started_mono) * 1000, 1) if s.active else None
                    ),
                    "expired": s.expired,
                    "forced": s.forced,
                    "pinned": s.pinned,
                    "rejected_writes": s.rejected_writes,
                }
            return {
                "time": _now_iso(),
                "settings": dict(self.settings),
                "stop": stop_public,
                "volumes": {
                    "tiles": {
                        "name_cn": "瓦片卷（PVC: map-tiles-pvc）",
                        "path": str(config.TILES_ROOT),
                        "current": storage.read_current(config.TILES_ROOT),
                    },
                    "index": {
                        "name_cn": "索引卷（PVC: map-index-pvc）",
                        "path": str(config.INDEX_ROOT),
                        "current": storage.read_current(config.INDEX_ROOT),
                    },
                },
                "publishes": [
                    {k: v for k, v in p.items() if k != "tiles"}
                    for p in copy.deepcopy(self.publishes)
                ],
                "groups": [
                    self._group_public_locked(self.groups[gid])
                    for gid in reversed(self.group_order)
                ],
                "events": list(self.events)[-120:],
                "stats": {**self.stats, **self.meter.snapshot()},
            }

    def trial_read(self, gid: str) -> dict:
        g = self.get_group(gid)
        if g["status"] != "completed" or not g["readable"]:
            raise GroupNotReadable(
                f"快照组 {gid} 状态为 {g['status']}"
                f"（{g.get('error_code') or '未完成'}），不可试读；旧的已完成快照组仍可使用"
            )
        target = g["pinned_version"]
        pin_rec = next((p for p in self.publishes if p["version"] == target), None)
        if pin_rec is None:
            raise GroupNotReadable(f"快照组 {gid} 固定版本 {target} 的台账记录缺失")

        index_path = storage.resolve_group_index(gid, target)
        if index_path is None or not index_path.is_file():
            raise GroupNotReadable(f"快照组 {gid} 内找不到索引副本")
        index_manifest = json.loads(index_path.read_text(encoding="utf-8"))

        # 瓦片清单同样取自该组副本内的索引（试读不回退读在线卷或台账数据）；
        # 台账哈希已在组完成时由 verify_group 对副本做过全量比对。
        tiles = [
            {
                "path": t["path"],
                "z": t["z"], "x": t["x"], "y": t["y"],
                "size": t["size"],
                "sha256": t["sha256"],
                "url": f"/api/groups/{gid}/tiles/{t['path']}",
            }
            for t in index_manifest["tiles"]
        ]
        return {
            "group_id": gid,
            "pinned_version": target,
            "created_at": g["created_at"],
            "duration_ms": g.get("duration_ms"),
            "stop": g["stop"],
            "bytes": g["bytes"],
            "prefetch": g.get("prefetch") or {},
            "tiles_prefetch_bytes": g.get("tiles_prefetch_bytes", 0),
            "verification": g["verification"],
            "index": index_manifest,
            "tiles": tiles,
        }

    def readable_group_or_raise(self, gid: str) -> dict:
        g = self.get_group(gid)
        if g["status"] != "completed" or not g["readable"]:
            raise GroupNotReadable(
                f"快照组 {gid} 不可试读（{g.get('error_code') or g['status']}）"
            )
        return g

    def group_index_path(self, gid: str) -> Path:
        g = self.readable_group_or_raise(gid)
        path = storage.resolve_group_index(gid, g["pinned_version"])
        if path is None or not path.is_file():
            raise GroupNotReadable(f"快照组 {gid} 索引副本缺失")
        return path

    def group_tile_path(self, gid: str, rel: str) -> Path:
        g = self.readable_group_or_raise(gid)
        path = storage.resolve_group_tile(gid, g["pinned_version"], rel)
        if path is None or not path.is_file():
            raise GroupNotFound(f"快照组 {gid} 中没有瓦片 {rel}")
        return path


def os_replace(src: Path, dst: Path) -> None:
    import os
    os.replace(src, dst)
