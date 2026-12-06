"""快照演练编排引擎：发布台账、停写屏障、快照组状态机、字节计量与试读。

时序模型（与需求逐条对应）：

1. POST /api/groups 在请求线程内同步完成“建组 + 捕获发起时最后完成发布
   target_version + 打开全局停写窗口 + 启动到点强制恢复定时器”，然后才
   启动后台编排线程。因此接口返回后新发布立即被拒（409）。
2. 编排线程先执行“固定版本”阶段（pin_delay 为演练用模拟耗时）。固定提交
   成功的同一临界区内结束停写窗口、取消定时器、恢复写入，记录真实停写时长。
3. 若停写上限到期时版本仍未固定（截止定时器先拿到屏障），定时器强制恢复
   写入并把组标记为 version_not_pinned_by_deadline —— 该组不可试读。
4. 固定之后两个卷任务并行：按各自配置 sleep 模拟快照耗时；fail=true 则
   该卷失败；成功则整卷复制到 staging 中间副本（ByteMeter 统计峰值），
   再 rename 提升为 snapshots/<gid>/<vol>。
5. 两卷都成功后，用发布台账里的索引/瓦片哈希校验组副本；任一失败或校验
   不过，组 failed 且不可试读；更早的 completed 组不受影响，照常试读。

版本数据采用“不可变版本目录 + 原子 current 指针”，所以停写在版本固定点
结束后，后台卷拷贝即使与新发布并发，也只会读到完整的不可变旧版本树；
试读严格按 pinned_version 从组副本读取并校验哈希。
"""
from __future__ import annotations

import copy
import json
import threading
import time
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import config, storage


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
        self.publish_seq = 0
        self.group_seq = 0
        self.settings: dict[str, float] = {
            "stop_limit_s": config.DEFAULT_STOP_LIMIT_S,
            "pin_delay_s": 0.2,
        }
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

        vol_params: dict[str, dict] = {}
        raw_vols = params.get("volumes") or {}
        for vol in self.VOLUMES:
            raw = raw_vols.get(vol) or {}
            vol_params[vol] = {
                "duration_s": _clamp(raw.get("duration_s"), 1.0, 0.0, 30.0),
                "fail": bool(raw.get("fail", False)),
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
                "status": "running",
                "target_version": target,
                "pinned_version": None,
                "pinned_at": None,
                "stop_limit_s": stop_limit,
                "pin_delay_s": pin_delay,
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
            self._gev_locked(
                g,
                f"进入停写窗口：上限 {stop_limit:.2f}s，到点强制恢复；"
                f"版本固定模拟耗时 {pin_delay:.2f}s",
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

            # 阶段 2：两个卷并行快照（各自耗时 / 成败注入）
            threads = [
                threading.Thread(
                    target=self._run_volume, args=(gid, vol), name=f"{gid}-{vol}", daemon=True
                )
                for vol in self.VOLUMES
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self._finalize_group(gid)
        except Exception as exc:  # 编排兜底：任何意外都让组失败而不是悬挂
            with self.state_lock:
                self._fail_group(gid, "orchestrator_error", f"编排异常：{exc!r}")

    def _run_volume(self, gid: str, vol: str) -> None:
        g = self.groups[gid]
        cfg = g["params"][vol]
        cn = self.VOLUME_CN[vol]
        t0 = time.monotonic()
        with self.state_lock:
            self._gev_locked(
                g,
                f"{cn}快照任务开始：模拟快照耗时 {cfg['duration_s']:.2f}s，"
                f"失败注入={'是' if cfg['fail'] else '否'}",
            )
            self._persist_locked()

        time.sleep(cfg["duration_s"])

        if cfg["fail"]:
            result = {
                "ok": False,
                "volume": vol,
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": True,
                "error_code": "injected_snapshot_failure",
                "error": f"按演练配置注入{cn}快照失败",
                "bytes": 0,
                "files": 0,
            }
            with self.state_lock:
                g["volumes"][vol] = result
                self._gev_locked(g, f"{cn}快照失败（配置注入）：{result['error']}", "error")
                self._persist_locked()
            return

        staging_vol = config.STAGING_ROOT / gid / vol
        prefix = f"staging/{gid}/{vol}"
        src_root = config.TILES_ROOT if vol == "tiles" else config.INDEX_ROOT
        try:
            copied_bytes, file_count = storage.copy_volume_to_staging(
                src_root, staging_vol, self.meter, prefix
            )
            copy_ms = round((time.monotonic() - t0) * 1000, 1)
            final_vol = config.SNAPSHOT_ROOT / gid / vol
            storage.promote_staging(staging_vol, final_vol)
            self.meter.remove_prefix(prefix)  # 已 rename 为正式快照，中间副本计量释放
            result = {
                "ok": True,
                "volume": vol,
                "volume_cn": cn,
                "duration_ms": copy_ms,
                "snapshot_delay_s": cfg["duration_s"],
                "bytes": copied_bytes,
                "files": file_count,
                "path": str(final_vol),
                "injected": False,
                "error": None,
            }
            with self.state_lock:
                g["volumes"][vol] = result
                g["bytes"]["copied_total"] += copied_bytes
                self.stats["intermediate_bytes_copied"] += copied_bytes
                self._gev_locked(
                    g,
                    f"{cn}快照完成：中间副本复制 {file_count} 个文件 / "
                    f"{copied_bytes:,} 字节，已提升为组快照",
                    "ok",
                )
                self._persist_locked()
        except Exception as exc:
            storage.discard_staging(gid, vol, self.meter)
            result = {
                "ok": False,
                "volume": vol,
                "volume_cn": cn,
                "duration_ms": round((time.monotonic() - t0) * 1000, 1),
                "injected": cfg["fail"],
                "error_code": "copy_error",
                "error": repr(exc),
                "bytes": 0,
                "files": 0,
            }
            with self.state_lock:
                g["volumes"][vol] = result
                self._gev_locked(g, f"{cn}快照复制异常：{exc!r}", "error")
                self._persist_locked()

    def _finalize_group(self, gid: str) -> None:
        with self.state_lock:
            g = self.groups[gid]
            vols = g["volumes"]
            failed_vols = [v for v in self.VOLUMES if not (vols.get(v) or {}).get("ok")]
            if failed_vols:
                names = "、".join(self.VOLUME_CN[v] for v in failed_vols)
                g["status"] = "failed"
                g["error_code"] = "volume_snapshot_failed"
                g["error"] = f"{'、'.join(failed_vols)} 快照失败（{names}），该组不可试读"
                g["readable"] = False
                self.stats["groups_failed"] += 1
                self._gev_locked(g, g["error"], "error")
                self._persist_locked()
                return

            target = g["pinned_version"]
            pin_rec = next((p for p in self.publishes if p["version"] == target), None)
            if pin_rec is None:
                self._fail_group(gid, "pin_record_missing", f"台账中找不到固定版本 {target}")
                return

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
                g["error"] = "组副本校验失败：索引/瓦片未同时对应固定版本或哈希不一致"
                g["readable"] = False
                self.stats["groups_failed"] += 1
                self._gev_locked(g, f"{g['error']}；差异：{verification['mismatches'][:5]}", "error")
                self._persist_locked()
                return

            g["status"] = "completed"
            g["readable"] = True
            self.stats["groups_completed"] += 1
            self._gev_locked(
                g,
                f"快照组完成且校验通过：索引与 {verification['tiles_ok']} 张瓦片均对应 "
                f"{target}，可选中试读",
                "ok",
            )
            self._log(
                f"快照组 {gid} 完成（固定 {target}）；中间副本峰值 "
                f"{self.meter.peak:,} 字节",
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
            "stop": g["stop"],
            "bytes": g["bytes"],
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
