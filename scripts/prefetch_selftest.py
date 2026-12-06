#!/usr/bin/env python3
"""瓦片提前写入额度闸门 —— 新特性端到端自测。

覆盖需求中的关键不变量：

1. 索引卷慢时，瓦片卷在“索引摘要 ↔ 固定版本台账记录”核对通过前即可
   按每组 ``tiles_prefetch_bytes`` 提前复制；额度够一个文件才开始。
2. 闸门关闭期间，瓦片副本实际字节（含 ``.copy-*`` 临时文件）始终不超过
   额度；API 实时计数与磁盘高频采样双重核对。
3. 额度填 0：索引核对通过前瓦片一字节不写；通过后从已有进度继续，
   两卷原校验通过才 completed / 可试读，哈希与台账一致。
4. 索引复制注入失败 / 索引摘要核对失败：瓦片被中止（tiles_copy_stopped），
   该组 staging 与 snapshots 下两卷副本全部删除，试读 409，旧组不受影响。
5. 直接对 :func:`app.storage.copy_volume_budgeted` + :class:`CopyBudget`
   做进程内检查：临时文件真实落盘并被采样到、小额度阻塞后开闸续拷。

运行：
  python3 scripts/prefetch_selftest.py                 # 自起临时服务
  python3 scripts/prefetch_selftest.py --base-url URL  # 打 Compose/已起服务
  python3 scripts/prefetch_selftest.py --keep-data      # 保留临时数据目录
"""
from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))
import selftest as base  # noqa: E402  复用 Client / start_server

CHECKS: list[dict] = []
SKIPPED: list[str] = []
TIMINGS: list[tuple[str, float]] = []


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    return bool(cond)


def skip(name: str, why: str) -> None:
    SKIPPED.append(f"{name}: {why}")
    print(f"  [SKIP] {name} — {why}")


class FsByteSampler:
    """高频递归统计目录内全部普通文件字节（含点开头的临时文件）。"""

    def __init__(self, root: Path, interval_s: float = 0.002) -> None:
        self.root = root
        self.interval = interval_s
        self._stop = threading.Event()
        self._t0 = time.monotonic()
        self.max_total = 0
        self.max_temp = 0
        self.temp_seen = False
        self.samples: list[tuple[float, int, int, int]] = []
        self.thread = threading.Thread(target=self._run, name="fs-sampler", daemon=True)

    def start(self) -> "FsByteSampler":
        self.thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        self.thread.join(timeout=3)

    def _run(self) -> None:
        while not self._stop.is_set():
            total = temp_bytes = temp_files = 0
            try:
                for p in self.root.rglob("*"):
                    try:
                        if not p.is_file():
                            continue
                        size = p.stat().st_size
                        total += size
                        if p.name.startswith(".copy-") or (
                            p.name.startswith(".") and ".tmp-" in p.name
                        ):
                            temp_bytes += size
                            temp_files += 1
                    except OSError:
                        continue
            except OSError:
                pass
            t = time.monotonic() - self._t0
            self.samples.append((t, total, temp_bytes, temp_files))
            self.max_total = max(self.max_total, total)
            self.max_temp = max(self.max_temp, temp_bytes)
            if temp_files:
                self.temp_seen = True
            self._stop.wait(self.interval)

    def max_bytes_before(self, t_limit: float) -> int:
        return max((total for t, total, _, _ in self.samples if t <= t_limit), default=0)

    def temp_seen_before(self, t_limit: float) -> bool:
        return any(tf > 0 and t <= t_limit for t, _, _, tf in self.samples)


def poll_group(c: base.Client, gid: str, duration_hint: float = 12.0,
               interval: float = 0.025) -> tuple[dict, list[dict], float]:
    """轮询组直到终态；返回 (终态组, prefetch 采样序列, 客户端墙钟)。"""
    t0 = time.monotonic()
    samples: list[dict] = []
    while time.monotonic() - t0 < duration_hint:
        g = c.group(gid)
        pl = g.get("prefetch_live")
        if pl:
            samples.append({"t": round(time.monotonic() - t0, 3), **pl})
        if g["status"] in ("completed", "failed"):
            return g, samples, time.monotonic() - t0
        time.sleep(interval)
    raise TimeoutError(f"{gid} did not reach terminal state")


def assert_trial_ok(c: base.Client, gid: str, want_version: str) -> dict:
    r = c.get(f"/api/groups/{gid}/trial-read")
    assert r.status_code == 200, f"trial-read {r.status_code}: {r.text[:200]}"
    tr = r.json()["trial_read"]
    assert tr["pinned_version"] == want_version
    assert tr["verification"]["ok"] is True
    assert tr["verification"]["tiles_ok"] == tr["verification"]["tiles_total"] == 85
    rel = tr["tiles"][7]["path"]
    rr = c.get(f"/api/groups/{gid}/tiles/{rel}")
    import hashlib
    assert rr.status_code == 200 and hashlib.sha256(rr.content).hexdigest() == \
        next(t for t in tr["tiles"] if t["path"] == rel)["sha256"]
    return tr


# --------------------------------------------------------------------------- #
# 进程内单元：预算闸门 + 带临时文件计量的复制
# --------------------------------------------------------------------------- #
def unit_budget_copier() -> None:
    print("\n== U. 进程内：CopyBudget + copy_volume_budgeted（临时文件计入） ==")
    from app import storage
    from app.prefetch import BudgetAbort, CopyBudget

    tmp = Path(tempfile.mkdtemp(prefix="gsb-prefetch-unit-"))
    try:
        src = tmp / "src"
        dst = tmp / "dst-big"
        src.mkdir()
        (src / "small.txt").write_bytes(b"x" * 300)
        big = src / "big.bin"
        big.write_bytes(bytes((i * 7) & 0xFF for i in range(300_000)))

        meter = storage.ByteMeter()
        budget = CopyBudget(1_000_000)  # 总额度够全部文件 -> 全部属提前阶段
        sampler = FsByteSampler(dst, interval_s=0.001).start()
        b, n = storage.copy_volume_budgeted(src, dst, meter, "unit/big", budget)
        budget.mark_copy_done()
        sampler.stop()
        check("大文件复制返回总字节/文件数正确", b == 300_300 and n == 2, f"b={b} n={n}")
        check("复制过程中采样到 .copy-* 临时文件", sampler.temp_seen,
              f"temp_seen={sampler.temp_seen} temp_max={sampler.max_temp}")
        check("采样到的目录总字节（含临时）从未超过额度",
              sampler.max_total <= 1_000_000, f"max_fs={sampler.max_total}")
        snap = budget.snapshot()
        check("预算记账 early_bytes=全部字节（chunk 实际写入口径）",
              snap["early_bytes"] == 300_300 and snap["early_files"] == 2, json.dumps(snap))
        check("目标目录最终只有正式文件、无 .copy- 残留",
              not list(dst.rglob(".copy-*")), str(list(dst.rglob(".*")))[:200])

        # 小额度（10B）连最小文件都放不下：复制必须阻塞在第一个文件前，
        # 开闸后才继续，且这些文件不计入 early。
        dst2 = tmp / "dst-tight"
        budget2 = CopyBudget(10)
        result: dict = {}

        def run_copy() -> None:
            try:
                result["v"] = storage.copy_volume_budgeted(
                    src, dst2, storage.ByteMeter(), "unit/tight", budget2
                )
            except BudgetAbort as exc:
                result["abort"] = str(exc)

        th = threading.Thread(target=run_copy, daemon=True)
        th.start()
        time.sleep(0.35)
        check("额度不足一个文件时复制阻塞且目标无正式文件",
              th.is_alive() and (not dst2.exists() or not any(dst2.rglob("*"))),
              f"alive={th.is_alive()} exists={dst2.exists()}")
        snap2 = budget2.snapshot()
        check("阻塞阶段相位 waiting_index 且提前字节为 0",
              snap2["phase"] == "waiting_index" and snap2["early_bytes"] == 0,
              json.dumps(snap2))
        budget2.open_gate()
        th.join(timeout=5)
        check("索引开闸后复制完成且无中止", not th.is_alive() and "v" in result, str(result))
        snap2b = budget2.snapshot()
        check("开闸后续拷的文件不计入提前字节",
              snap2b["early_bytes"] == 0 and snap2b["total_bytes"] == 300_300,
              json.dumps(snap2b))
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 端到端场景
# --------------------------------------------------------------------------- #
def run_e2e(c: base.Client, data_dir: Path | None) -> int:
    state_dir = data_dir / "state" if data_dir else None

    print("\n== 0. 发布两个基线版本 ==")
    v1 = c.post("/api/publish", {}).json()["publish"]["version"]
    v2 = c.post("/api/publish", {}).json()["publish"]["version"]
    check("发布版本递增到 v0002", (v1, v2) == ("v0001", "v0002"), f"{v1},{v2}")
    settings = c.state()["settings"]
    check("服务端默认提前额度为 16384 字节",
          int(settings.get("tiles_prefetch_bytes", -1)) == 16384, json.dumps(settings))

    # ------------------------------------------------------------------ #
    print("\n== A. 索引慢(2.2s) + 每组额度 4096：索引确认前先拷一部分 ==")
    t_wall = time.monotonic()
    r = c.post("/api/groups", {
        "stop_limit_s": 8, "pin_delay_s": 0.1,
        "tiles_prefetch_bytes": 4096,
        "volumes": {
            "tiles": {"duration_s": 0.15, "fail": False},
            "index": {"duration_s": 2.2, "fail": False},
        },
    })
    check("A 组创建 201 且回显额度", r.status_code == 201
          and r.json()["group"]["tiles_prefetch_bytes"] == 4096, r.text[:200])
    gid_a = r.json()["group"]["id"]
    sampler_a = FsByteSampler(state_dir / "staging" / gid_a / "tiles").start() \
        if state_dir else None
    g_a, samples_a, wall_a = poll_group(c, gid_a, duration_hint=15)
    if sampler_a:
        sampler_a.stop()
    TIMINGS.append(("A_slow_index_cap4096_wall_s", round(wall_a, 2)))
    check("A 最终 completed", g_a["status"] == "completed", g_a.get("error", ""))
    check("A 整组耗时已记录且约为 pin+慢索引(>=2.2s)",
          g_a.get("duration_ms") and g_a["duration_ms"] >= 2100,
          f"duration_ms={g_a.get('duration_ms')}")
    gate_samples = [s for s in samples_a if s.get("gate_open")]
    pre_gate = [s for s in samples_a if not s.get("gate_open")]
    max_early_api = max((s.get("early_bytes", 0) for s in pre_gate), default=0)
    check("A 闸门关闭期间 API 计数提前字节始终 <= 4096",
          all(s.get("early_bytes", 0) <= 4096 for s in pre_gate),
          f"max={max_early_api}")
    check("A 在索引确认前确实写入了提前字节（重叠证据）",
          max_early_api > 0 and any(s.get("phase") == "waiting_index" and s.get("early_bytes", 0) > 0
                                    for s in pre_gate),
          f"max_early={max_early_api}")
    first_gate_t = gate_samples[0]["t"] if gate_samples else None
    check("A 闸门在慢索引窗口之后才打开（首次观测 gate_open >= 1.9s）",
          first_gate_t is not None and first_gate_t >= 1.9, f"first_gate_t={first_gate_t}")
    pf_a = g_a.get("prefetch") or {}
    check("A 最终提前字节落在 (0, 4096] 且文件数合理(5..40)",
          0 < pf_a.get("early_bytes", 0) <= 4096 and 5 <= pf_a.get("early_files", 0) <= 40,
          json.dumps(pf_a, ensure_ascii=False))
    check("A 闸门后续拷完成全部 171 个瓦片卷文件（2 版本×85 + current）",
          pf_a.get("total_files") == 171 and g_a["volumes"]["tiles"]["ok"] is True,
          f"prefetch={pf_a.get('total_files')} tiles={g_a['volumes']['tiles'] and g_a['volumes']['tiles'].get('files')}")
    tr_a = assert_trial_ok(c, gid_a, v2)
    check("A 试读聚合含整组耗时与提前写入字段",
          tr_a.get("duration_ms") and (tr_a.get("prefetch") or {}).get("early_bytes", 0) > 0,
          json.dumps({k: tr_a.get(k) for k in ("duration_ms", "prefetch", "tiles_prefetch_bytes")}, ensure_ascii=False)[:300])
    if sampler_a:
        fs_pre = sampler_a.max_bytes_before(1.8)
        check("A 磁盘采样：索引开始复制前瓦片目录(含临时文件)字节 <= 4096",
              fs_pre <= 4096, f"fs_max_before_1.8s={fs_pre}")
        check("A 磁盘采样：提前窗口内瓦片目录确有字节落盘", fs_pre > 0, f"fs={fs_pre}")
    else:
        skip("A 磁盘采样", "未提供本地数据目录（--base-url 模式）")

    # ------------------------------------------------------------------ #
    print("\n== B. 额度填 0：索引摘要核对通过前不写瓦片，通过后续拷 ==")
    r = c.post("/api/groups", {
        "stop_limit_s": 8, "pin_delay_s": 0.1,
        "tiles_prefetch_bytes": 0,
        "volumes": {
            "tiles": {"duration_s": 0.15, "fail": False},
            "index": {"duration_s": 2.2, "fail": False},
        },
    })
    check("B 组创建 201 且额度回显 0", r.status_code == 201
          and r.json()["group"]["tiles_prefetch_bytes"] == 0, r.text[:200])
    gid_b = r.json()["group"]["id"]
    g_b, samples_b, wall_b = poll_group(c, gid_b, duration_hint=15)
    TIMINGS.append(("B_cap0_wall_s", round(wall_b, 2)))
    pre_gate_b = [s for s in samples_b if not s.get("gate_open")]
    check("B 闸门关闭期间提前字节恒为 0",
          all(s.get("early_bytes", 0) == 0 for s in pre_gate_b),
          f"vals={[s.get('early_bytes') for s in pre_gate_b][:10]}")
    check("B 存在 waiting_index 相位（瓦片在闸门上等待）",
          any(s.get("phase") == "waiting_index" for s in pre_gate_b),
          json.dumps(samples_b[:8], ensure_ascii=False))
    check("B 最终 completed 且试读通过",
          g_b["status"] == "completed" and g_b["readable"] is True, g_b.get("error", ""))
    assert_trial_ok(c, gid_b, v2)
    check("B 最终 prefetch.early_bytes=0（全部在核对后复制）",
          (g_b.get("prefetch") or {}).get("early_bytes") == 0,
          json.dumps(g_b.get("prefetch"), ensure_ascii=False))

    # 重叠收益的实测对照（同慢索引时长；只记录不做硬性阈值，避免机器抖动误报）
    print(f"  [timing] A(cap=4096) 墙钟 {wall_a:.2f}s / 记录 {g_a.get('duration_ms')}ms；"
          f"B(cap=0) 墙钟 {wall_b:.2f}s / 记录 {g_b.get('duration_ms')}ms")
    TIMINGS.append(("A_duration_ms", g_a.get("duration_ms")))
    TIMINGS.append(("B_duration_ms", g_b.get("duration_ms")))

    # ------------------------------------------------------------------ #
    print("\n== C. 索引复制注入失败 + 瓦片正在提前写：停止并清空两卷副本 ==")
    r = c.post("/api/groups", {
        "stop_limit_s": 8, "pin_delay_s": 0.1,
        "tiles_prefetch_bytes": 8192,
        "volumes": {
            "tiles": {"duration_s": 0.1, "fail": False},
            "index": {"duration_s": 1.0, "fail": True},
        },
    })
    gid_c = r.json()["group"]["id"]
    sampler_c = FsByteSampler(state_dir / "staging" / gid_c / "tiles").start() \
        if state_dir else None
    g_c, samples_c, wall_c = poll_group(c, gid_c, duration_hint=12)
    if sampler_c:
        sampler_c.stop()
    check("C 组失败 code=volume_snapshot_failed",
          g_c["status"] == "failed" and g_c["error_code"] == "volume_snapshot_failed",
          f"{g_c['status']}/{g_c.get('error_code')}")
    check("C 失败原因说明已停止瓦片并清理两卷副本",
          "停止" in (g_c.get("error") or "") and "清理" in (g_c.get("error") or ""),
          g_c.get("error", ""))
    idx_c = g_c["volumes"]["index"] or {}
    tiles_c = g_c["volumes"]["tiles"] or {}
    check("C 索引卷为注入复制失败", idx_c.get("ok") is False and idx_c.get("injected") is True
          and idx_c.get("error_code") == "injected_snapshot_failure", json.dumps(idx_c, ensure_ascii=False)[:200])
    check("C 瓦片卷被中止(tiles_copy_stopped/cancelled)",
          tiles_c.get("ok") is False and tiles_c.get("error_code") == "tiles_copy_stopped"
          and tiles_c.get("cancelled") is True, json.dumps(tiles_c, ensure_ascii=False)[:220])
    pf_c = g_c.get("prefetch") or {}
    check("C 停止前提前字节 >0 且 <= 8192（临时文件计入同一口径）",
          0 < pf_c.get("early_bytes", 0) <= 8192 and pf_c.get("aborted") is True,
          json.dumps(pf_c, ensure_ascii=False))
    check("C 轮询期间 API 提前字节从未超限",
          all(s.get("early_bytes", 0) <= 8192 for s in samples_c if not s.get("gate_open")),
          json.dumps([(s["phase"], s["early_bytes"]) for s in samples_c], ensure_ascii=False)[:300])
    rc = c.get(f"/api/groups/{gid_c}/trial-read")
    check("C 试读 409 group_not_readable",
          rc.status_code == 409 and rc.json().get("error_code") == "group_not_readable", rc.text[:160])
    if state_dir:
        check("C 磁盘：staging/<gid> 已删除", not (state_dir / "staging" / gid_c).exists())
        check("C 磁盘：snapshots/<gid> 已删除", not (state_dir / "snapshots" / gid_c).exists())
        stray = list((state_dir / "staging").glob(f"{gid_c}/**/.copy-*")) if (state_dir / "staging" / gid_c).exists() else []
        check("C 磁盘：无 .copy-* 临时文件残留", not stray, str(stray[:3]))
        check("C 磁盘采样：中止前瓦片目录(含临时)峰值 <= 8192",
              sampler_c.max_total <= 8192, f"fs_max={sampler_c.max_total}")
        check("C 磁盘采样记录到提前写入字节", sampler_c.max_total > 0, f"max={sampler_c.max_total}")
    else:
        skip("C 磁盘清理核对", "未提供本地数据目录（--base-url 模式）")

    # 旧组 A/B 不受 C 影响
    for old, ver in ((gid_a, v2), (gid_b, v2)):
        ro = c.get(f"/api/groups/{old}/trial-read")
        check(f"失败组 C 后旧组 {old} 仍可试读且版本为 {ver}",
              ro.status_code == 200 and ro.json()["trial_read"]["pinned_version"] == ver,
              f"status={ro.status_code}")

    # ------------------------------------------------------------------ #
    print("\n== D. 索引副本摘要核对失败注入：同样中止瓦片并清两卷 ==")
    r = c.post("/api/groups", {
        "stop_limit_s": 8, "pin_delay_s": 0.1,
        "tiles_prefetch_bytes": 4096,
        "volumes": {
            "tiles": {"duration_s": 0.1, "fail": False},
            "index": {"duration_s": 0.5, "fail": False, "verify_fail": True},
        },
    })
    gid_d = r.json()["group"]["id"]
    g_d, samples_d, _ = poll_group(c, gid_d, duration_hint=12)
    check("D 组失败 code=index_summary_verification_failed",
          g_d["status"] == "failed" and g_d["error_code"] == "index_summary_verification_failed",
          f"{g_d['status']}/{g_d.get('error_code')}")
    idx_d = g_d["volumes"]["index"] or {}
    summ = idx_d.get("summary") or {}
    check("D 索引摘要核对结果 sha/version 失配且给出 problems",
          idx_d.get("ok") is False and summ.get("ok") is False
          and summ.get("sha_match") is False and bool(summ.get("problems")),
          json.dumps(summ, ensure_ascii=False)[:300])
    tiles_d = g_d["volumes"]["tiles"] or {}
    check("D 瓦片被中止且记录提前字节",
          tiles_d.get("error_code") == "tiles_copy_stopped"
          and 0 < (g_d.get("prefetch") or {}).get("early_bytes", 0) <= 4096,
          json.dumps(tiles_d, ensure_ascii=False)[:220])
    rd = c.get(f"/api/groups/{gid_d}/trial-read")
    check("D 试读 409", rd.status_code == 409 and rd.json().get("error_code") == "group_not_readable")
    if state_dir:
        check("D 磁盘：staging/snapshots 本组目录均已删除",
              not (state_dir / "staging" / gid_d).exists()
              and not (state_dir / "snapshots" / gid_d).exists())
    else:
        skip("D 磁盘清理核对", "未提供本地数据目录（--base-url 模式）")
    ra = c.get(f"/api/groups/{gid_a}/trial-read")
    check("摘要失败后 A 组依旧可试读", ra.status_code == 200)

    # ------------------------------------------------------------------ #
    print("\n== E. 省略额度参数：走服务端默认 16384，正常完成 ==")
    r = c.post("/api/groups", {
        "stop_limit_s": 5, "pin_delay_s": 0.1,
        "volumes": {
            "tiles": {"duration_s": 0.2, "fail": False},
            "index": {"duration_s": 0.2, "fail": False},
        },
    })
    gid_e = r.json()["group"]["id"]
    g_e, _, _ = poll_group(c, gid_e, duration_hint=12)
    check("E 回显默认额度 16384", g_e.get("tiles_prefetch_bytes") == 16384,
          str(g_e.get("tiles_prefetch_bytes")))
    check("E 正常 completed 且试读通过",
          g_e["status"] == "completed" and g_e["readable"] is True, g_e.get("error", ""))
    assert_trial_ok(c, gid_e, v2)

    # ------------------------------------------------------------------ #
    print("\n== F. 额度大于整卷瓦片字节：索引确认前可整卷提前，仍需原校验 ==")
    r = c.post("/api/groups", {
        "stop_limit_s": 5, "pin_delay_s": 0.1,
        "tiles_prefetch_bytes": 10 * 1024 * 1024,
        "volumes": {
            "tiles": {"duration_s": 0.1, "fail": False},
            "index": {"duration_s": 1.5, "fail": False},
        },
    })
    gid_f = r.json()["group"]["id"]
    g_f, samples_f, _ = poll_group(c, gid_f, duration_hint=15)
    pf_f = g_f.get("prefetch") or {}
    tiles_f = g_f["volumes"]["tiles"] or {}
    check("F completed", g_f["status"] == "completed", g_f.get("error", ""))
    check("F 提前字节等于瓦片卷整卷字节（大额度下全部在闸门前复制）",
          pf_f.get("early_bytes") == tiles_f.get("bytes") and pf_f.get("early_bytes", 0) > 0,
          f"early={pf_f.get('early_bytes')} tiles_bytes={tiles_f.get('bytes')}")
    check("F 闸门前没有任何超限采样",
          all(s.get("early_bytes", 0) <= 10 * 1024 * 1024 for s in samples_f))
    assert_trial_ok(c, gid_f, v2)

    # 全局计量在所有组终态后应归零（提升/清理都释放了 staging 前缀）
    st = c.state()["stats"]
    check("全局当前中间副本字节归零", st["current_intermediate_bytes"] == 0,
          f"current={st['current_intermediate_bytes']}")
    check("全局峰值计量 > 0", st["peak_intermediate_bytes"] > 0,
          f"peak={st['peak_intermediate_bytes']}")

    report = {
        "base_url": c.base,
        "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "checks_total": len(CHECKS),
        "checks_passed": sum(1 for x in CHECKS if x["ok"]),
        "skipped": SKIPPED,
        "timings_s": dict(TIMINGS),
        "groups": {
            gid_a: {"scenario": "slow_index_cap4096", "status": g_a["status"],
                    "duration_ms": g_a.get("duration_ms"), "prefetch": g_a.get("prefetch")},
            gid_b: {"scenario": "cap0_wait_gate", "status": g_b["status"],
                    "duration_ms": g_b.get("duration_ms"), "prefetch": g_b.get("prefetch")},
            gid_c: {"scenario": "index_injected_fail_cleanup", "status": g_c["status"],
                    "code": g_c.get("error_code"), "prefetch": g_c.get("prefetch")},
            gid_d: {"scenario": "index_summary_verify_fail_cleanup", "status": g_d["status"],
                    "code": g_d.get("error_code"), "prefetch": g_d.get("prefetch")},
            gid_e: {"scenario": "default_cap", "status": g_e["status"]},
            gid_f: {"scenario": "cap_larger_than_volume", "status": g_f["status"],
                    "prefetch": g_f.get("prefetch")},
        },
        "checks": CHECKS,
    }
    out = ROOT / "prefetch-report.json"
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n报告已写入 {out}")
    return 0 if all(x["ok"] for x in CHECKS) else 1


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None)
    parser.add_argument("--keep-data", action="store_true")
    args = parser.parse_args()

    proc = tmpdir = logf = None
    try:
        unit_budget_copier()
        if args.base_url:
            c = base.Client(args.base_url.rstrip("/"))
            c.get("/api/health", timeout=10).raise_for_status()
            print(f"使用外部服务：{c.base}")
            rc = run_e2e(c, None)
        else:
            proc, tmpdir, logf = base.start_server()
            c = base.Client("http://127.0.0.1:8123")
            print(f"已启动临时服务，数据目录：{Path(tmpdir)/'data'}")
            rc = run_e2e(c, Path(tmpdir) / "data")
        print(f"\n结果：{sum(1 for x in CHECKS if x['ok'])}/{len(CHECKS)} PASS"
              + (f"，{len(SKIPPED)} SKIP" if SKIPPED else ""))
        return rc
    except Exception as exc:  # noqa: BLE001
        print(f"\n[PREFETCH SELFTEST ERROR] {exc!r}")
        return 2
    finally:
        if proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        if logf is not None:
            logf.close()
        if tmpdir is not None and not args.keep_data:
            shutil.rmtree(tmpdir, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
