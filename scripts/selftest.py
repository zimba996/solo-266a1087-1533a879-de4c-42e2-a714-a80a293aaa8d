#!/usr/bin/env python3
"""端到端自测：用真实 HTTP 驱动 Flask 应用，验证三个必测场景。

两种运行方式：
  1) 自带临时数据目录启动服务（默认）：
       python3 scripts/selftest.py
  2) 对已通过 Docker Compose 启动的服务运行：
       python3 scripts/selftest.py --base-url http://localhost:8000

输出：控制台逐项 PASS/FAIL，并写 selftest-report.json。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parents[1]

CHECKS: list[dict] = []
TIMINGS: dict[str, float] = {}


def check(name: str, cond: bool, detail: str = "") -> bool:
    CHECKS.append({"name": name, "ok": bool(cond), "detail": detail})
    print(f"  [{'PASS' if cond else 'FAIL'}] {name}" + (f" — {detail}" if detail and not cond else ""))
    return bool(cond)


class Client:
    def __init__(self, base: str):
        self.base = base.rstrip("/")

    def get(self, path: str, **kw):
        kw.setdefault("timeout", 30)
        return requests.get(self.base + path, **kw)

    def post(self, path: str, body: dict | None = None, **kw):
        kw.setdefault("timeout", 60)
        return requests.post(self.base + path, json=body or {}, **kw)

    def state(self) -> dict:
        return self.get("/api/state").json()

    def group(self, gid: str) -> dict:
        return self.get(f"/api/groups/{gid}").json()["group"]

    def wait_terminal(self, gid: str, timeout: float = 30.0) -> dict:
        t0 = time.monotonic()
        last = None
        while time.monotonic() - t0 < timeout:
            g = self.group(gid)
            last = g
            if g["status"] in ("completed", "failed"):
                TIMINGS[f"wait_terminal_{gid}_s"] = round(time.monotonic() - t0, 2)
                return g
            time.sleep(0.1)
        raise TimeoutError(f"group {gid} not terminal within {timeout}s; last={last}")

    def wait_stop_forced(self, timeout: float = 6.0) -> dict:
        t0 = time.monotonic()
        while time.monotonic() - t0 < timeout:
            s = self.state().get("stop")
            if s and not s["active"] and s.get("forced"):
                TIMINGS["deadline_client_observed_s"] = round(time.monotonic() - t0, 2)
                return s
            time.sleep(0.05)
        raise TimeoutError("stop was not force-resumed")


def start_server() -> tuple[subprocess.Popen, Path, object]:
    tmp = Path(tempfile.mkdtemp(prefix="gsb-selftest-"))
    data = tmp / "data"
    data.mkdir(parents=True)
    log_path = tmp / "server.log"
    logf = open(log_path, "wb")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(ROOT)
    env["MAP_DATA_ROOT"] = str(data)
    env["PORT"] = "8123"
    env["HOST"] = "127.0.0.1"
    env["MAP_STOP_LIMIT_DEFAULT"] = "8"
    proc = subprocess.Popen(
        [sys.executable, "-m", "app.server"],
        cwd=str(ROOT), env=env, stdout=logf, stderr=subprocess.STDOUT,
    )
    base = "http://127.0.0.1:8123"
    deadline = time.monotonic() + 40
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            logf.close()
            print(log_path.read_text(errors="replace")[-4000:])
            raise RuntimeError("server process exited early")
        try:
            r = requests.get(base + "/api/health", timeout=2)
            if r.status_code == 200:
                break
        except requests.RequestException:
            time.sleep(0.3)
    else:
        proc.terminate()
        raise RuntimeError("server health timeout")
    return proc, tmp, logf


def tile_sha(client: Client, gid: str | None, rel: str) -> tuple[int, str, bytes]:
    url = f"/api/groups/{gid}/tiles/{rel}" if gid else f"/api/live/tiles/{rel}"
    r = client.get(url)
    r.raise_for_status()
    return len(r.content), hashlib.sha256(r.content).hexdigest(), r.content


def run(base_url: str | None) -> int:
    owned = False
    proc = None
    tmpdir = None
    logf = None
    if base_url:
        c = Client(base_url)
        c.get("/api/health", timeout=10).raise_for_status()
        print(f"使用外部服务：{base_url}")
    else:
        proc, tmpdir, logf = start_server()
        c = Client("http://127.0.0.1:8123")
        owned = True
        print(f"已启动临时服务，数据目录：{tmpdir / 'data'}")

    try:
        # ------------------------------------------------------------------ #
        print("\n== 0. 发布两个基线版本 ==")
        r1 = c.post("/api/publish", {})
        check("首次发布 201", r1.status_code == 201, f"status={r1.status_code} body={r1.text[:200]}")
        v1 = r1.json()["publish"]["version"]
        r2 = c.post("/api/publish", {})
        v2 = r2.json()["publish"]["version"]
        check("第二次发布版本递增", v2 == f"v{int(v1[1:]) + 1:04d}", f"{v1} -> {v2}")
        st = c.state()
        check("在线瓦片卷 current 指向最新", st["volumes"]["tiles"]["current"]["version"] == v2)
        check("在线索引卷 current 指向最新", st["volumes"]["index"]["current"]["version"] == v2)

        # ------------------------------------------------------------------ #
        print("\n== 1. 旧组 G_OLD：正常双卷快照 + 试读基线 ==")
        t0 = time.monotonic()
        r = c.post("/api/groups", {
            "stop_limit_s": 5, "pin_delay_s": 0.1,
            "volumes": {
                "tiles": {"duration_s": 0.4, "fail": False},
                "index": {"duration_s": 0.4, "fail": False},
            },
        })
        check("创建旧快照组 201", r.status_code == 201, r.text[:200])
        g_old = r.json()["group"]["id"]
        g_old_rec = c.wait_terminal(g_old)
        TIMINGS["gold_group_total_s"] = round(time.monotonic() - t0, 2)
        check("旧组最终 completed", g_old_rec["status"] == "completed", g_old_rec.get("error", ""))
        check("旧组 readable=True", g_old_rec["readable"] is True)
        check("旧组两卷均成功",
              g_old_rec["volumes"]["tiles"]["ok"] and g_old_rec["volumes"]["index"]["ok"])
        tr = c.get(f"/api/groups/{g_old}/trial-read")
        check("旧组试读 200", tr.status_code == 200, tr.text[:200])
        tro = tr.json()["trial_read"]
        check("旧组固定版本=发起时最后完成发布", tro["pinned_version"] == v2,
              f"pinned={tro['pinned_version']} target={g_old_rec['target_version']}")
        check("旧组校验全部通过", tro["verification"]["ok"] is True,
              json.dumps(tro["verification"], ensure_ascii=False)[:400])
        rel0 = tro["tiles"][0]["path"]
        size, digest, _ = tile_sha(c, g_old, rel0)
        want = tro["tiles"][0]
        check("旧组瓦片字节与台账 SHA256 一致", digest == want["sha256"] and size == want["size"],
              f"{rel0} {digest[:12]} vs {want['sha256'][:12]}")
        ri = c.get(f"/api/groups/{g_old}/index")
        check("旧组索引路由返回组副本 index.json", ri.status_code == 200
              and ri.json()["version"] == v2)

        # ------------------------------------------------------------------ #
        print("\n== 2. 交错发布：G_A 固定 V3，停写中发布被拒，恢复后并发发布 V4 ==")
        v3 = c.post("/api/publish", {}).json()["publish"]["version"]
        check("交错前发布 V3", v3 == f"v{int(v2[1:]) + 1:04d}", v3)

        t0 = time.monotonic()
        r = c.post("/api/groups", {
            "stop_limit_s": 10, "pin_delay_s": 1.2,
            "volumes": {
                "tiles": {"duration_s": 2.0, "fail": False},
                "index": {"duration_s": 2.0, "fail": False},
            },
        })
        check("创建交错场景组 G_A 201", r.status_code == 201, r.text[:200])
        g_a = r.json()["group"]["id"]

        # 停写窗口内尝试发布 -> 必须 409
        rr = c.post("/api/publish", {})
        check("停写期间发布被拒绝(409 write_stopped)",
              rr.status_code == 409 and rr.json().get("error_code") == "write_stopped",
              f"status={rr.status_code} body={rr.text[:160]}")

        # 等待版本固定
        pinned = None
        for _ in range(80):
            g = c.group(g_a)
            if g["pinned_version"]:
                pinned = g["pinned_version"]
                break
            time.sleep(0.05)
        check("G_A 在固定阶段后 pin 为发起时最新 V3", pinned == v3, f"pinned={pinned} want={v3}")

        # 停写已结束、卷快照仍在后台跑（2s）：此时交错发布 V4 必须成功
        rv4 = c.post("/api/publish", {})
        check("写入恢复后、快照拷贝期间交错发布 V4 成功", rv4.status_code == 201, rv4.text[:160])
        v4 = rv4.json()["publish"]["version"]
        check("交错发布版本为 V4", v4 == f"v{int(v3[1:]) + 1:04d}", v4)

        g_a_rec = c.wait_terminal(g_a, timeout=25)
        TIMINGS["interleave_group_total_s"] = round(time.monotonic() - t0, 2)
        check("G_A 最终 completed", g_a_rec["status"] == "completed", g_a_rec.get("error", ""))
        stop_ms = g_a_rec["stop"]["duration_ms"] or 0
        check("停写时长被记录且约等于固定模拟耗时(1.2s)",
              900 <= stop_ms <= 2600, f"duration_ms={stop_ms}")
        check("停写未触发到点强制", g_a_rec["stop"]["capped"] is False)
        check("停写期间拦截计数 >=1", g_a_rec["stop"]["rejected_writes"] >= 1,
              f"rejected={g_a_rec['stop']['rejected_writes']}")

        tr_a = c.get(f"/api/groups/{g_a}/trial-read")
        check("G_A 试读 200", tr_a.status_code == 200, tr_a.text[:200])
        tra = tr_a.json()["trial_read"]
        check("G_A 索引/瓦片均对应 V3（发起时最后完成发布）",
              tra["pinned_version"] == v3 and tra["index"]["version"] == v3
              and tra["verification"]["ok"],
              f"pinned={tra['pinned_version']} ver_ok={tra['verification']['ok']}")

        # 组副本瓦片哈希 == V3 台账；同一瓦片在线当前已是 V4 且内容不同
        rel_a = tra["tiles"][10]["path"]
        size_a, sha_a, _ = tile_sha(c, g_a, rel_a)
        want_a = next(t for t in tra["tiles"] if t["path"] == rel_a)
        check("G_A 组副本瓦片哈希匹配 V3", sha_a == want_a["sha256"], f"{sha_a[:12]}")
        live_idx = c.get("/api/live/index").json()["index"]
        check("在线索引已前进到 V4", live_idx["version"] == v4, live_idx["version"])
        live_tile_entry = next(t for t in live_idx["tiles"] if t["path"] == rel_a)
        _, sha_live, _ = tile_sha(c, None, rel_a)
        check("在线瓦片对应 V4 且与 G_A 的 V3 内容不同",
              sha_live == live_tile_entry["sha256"] and sha_live != sha_a,
              f"group={sha_a[:10]} live={sha_live[:10]}")

        # ------------------------------------------------------------------ #
        print("\n== 3. 停写到期：上限 1s < 固定延迟 2.5s，版本未固定 -> 组不可读 ==")
        v5 = c.post("/api/publish", {}).json()["publish"]["version"]
        t0 = time.monotonic()
        r = c.post("/api/groups", {
            "stop_limit_s": 1.0, "pin_delay_s": 2.5,
            "volumes": {
                "tiles": {"duration_s": 0.5, "fail": False},
                "index": {"duration_s": 0.5, "fail": False},
            },
        })
        check("到期场景组 G_B 已创建", r.status_code == 201, r.text[:200])
        g_b = r.json()["group"]["id"]

        forced = c.wait_stop_forced(timeout=6)
        elapsed = time.monotonic() - t0
        check("截止定时器到点强制恢复写入", forced["forced"] is True and forced["active"] is False,
              f"stop={forced}")
        check("客户端观测到约 1s 到期（容差 0.7~2.2s）", 0.7 <= elapsed <= 2.2, f"elapsed={elapsed:.2f}s")

        # 到点后发布必须立即恢复可用
        rp = c.post("/api/publish", {})
        check("到点恢复后发布成功（写入恢复）", rp.status_code == 201, rp.text[:160])
        v6 = rp.json()["publish"]["version"]

        g_b_rec = c.wait_terminal(g_b, timeout=12)
        TIMINGS["expiry_group_total_s"] = round(time.monotonic() - t0, 2)
        check("G_B 失败", g_b_rec["status"] == "failed", g_b_rec.get("status"))
        check("失败原因为 version_not_pinned_by_deadline",
              g_b_rec["error_code"] == "version_not_pinned_by_deadline",
              f"code={g_b_rec['error_code']}")
        check("G_B 不可试读", g_b_rec["readable"] is False)
        rb = c.get(f"/api/groups/{g_b}/trial-read")
        check("G_B 试读返回 409 group_not_readable",
              rb.status_code == 409 and rb.json().get("error_code") == "group_not_readable",
              f"status={rb.status_code}")
        check("G_B 停写时长按上限记录（约 1000ms）",
              700 <= (g_b_rec["stop"]["duration_ms"] or 0) <= 2200,
              f"ms={g_b_rec['stop']['duration_ms']}")

        # 旧组照常可用
        ro = c.get(f"/api/groups/{g_old}/trial-read")
        check("到期失败后旧组 G_OLD 仍可试读且仍为 V2",
              ro.status_code == 200 and ro.json()["trial_read"]["pinned_version"] == v2)
        ra = c.get(f"/api/groups/{g_a}/trial-read")
        check("到期失败后交错组 G_A 仍可试读且仍为 V3",
              ra.status_code == 200 and ra.json()["trial_read"]["pinned_version"] == v3)

        # ------------------------------------------------------------------ #
        print("\n== 4. 单卷失败：索引卷注入失败，瓦片提前复制被联动停止并清理 ==")
        r = c.post("/api/groups", {
            "stop_limit_s": 5, "pin_delay_s": 0.15,
            "tiles_prefetch_bytes": 16384,
            "volumes": {
                "tiles": {"duration_s": 0.6, "fail": False},
                "index": {"duration_s": 0.6, "fail": True},
            },
        })
        check("单卷失败场景组 G_C 已创建", r.status_code == 201, r.text[:200])
        g_c = r.json()["group"]["id"]
        g_c_rec = c.wait_terminal(g_c, timeout=15)
        check("G_C 失败", g_c_rec["status"] == "failed", g_c_rec.get("error", ""))
        check("失败原因为 volume_snapshot_failed",
              g_c_rec["error_code"] == "volume_snapshot_failed", g_c_rec.get("error_code"))
        check("索引卷结果为注入失败",
              g_c_rec["volumes"]["index"] is not None
              and g_c_rec["volumes"]["index"]["ok"] is False
              and g_c_rec["volumes"]["index"].get("injected") is True)
        check("索引失败后瓦片卷被联动中止(tiles_copy_stopped)",
              g_c_rec["volumes"]["tiles"] is not None
              and g_c_rec["volumes"]["tiles"]["ok"] is False
              and g_c_rec["volumes"]["tiles"].get("error_code") == "tiles_copy_stopped"
              and g_c_rec["volumes"]["tiles"].get("cancelled") is True,
              json.dumps(g_c_rec["volumes"]["tiles"], ensure_ascii=False)[:220])
        check("G_C 提前写入字节记录在本组额度内且闸门已中止",
              (g_c_rec.get("prefetch") or {}).get("aborted") is True
              and 0 <= (g_c_rec.get("prefetch") or {}).get("early_bytes", 0)
              <= g_c_rec.get("tiles_prefetch_bytes", 0),
              json.dumps(g_c_rec.get("prefetch"), ensure_ascii=False))
        if tmpdir is not None:
            state_dir = Path(tmpdir) / "data" / "state"
            check("G_C 磁盘上 staging/snapshots 两卷副本均已清理",
                  not (state_dir / "staging" / g_c).exists()
                  and not (state_dir / "snapshots" / g_c).exists())
        rc = c.get(f"/api/groups/{g_c}/trial-read")
        check("G_C 试读返回 409", rc.status_code == 409, f"status={rc.status_code}")
        ro2 = c.get(f"/api/groups/{g_old}/trial-read")
        check("单卷失败后旧组 G_OLD 依旧可试读", ro2.status_code == 200)

        # ------------------------------------------------------------------ #
        print("\n== 5. 计量、隔离与路由安全 ==")
        st = c.state()
        peak = st["stats"]["peak_intermediate_bytes"]
        check("中间副本峰值字节 > 0（真实目录拷贝计量）", peak > 0, f"peak={peak:,}")
        check("G_C 失败组不产生已提升的组副本字节",
              (g_c_rec["bytes"]["snapshot_total"] or 0) == 0,
              f"snapshot_total={g_c_rec['bytes']['snapshot_total']}")
        check("当前中间副本已释放（提升/清理后为 0）",
              st["stats"]["current_intermediate_bytes"] == 0,
              f"current={st['stats']['current_intermediate_bytes']}")
        check("全局事件流包含停写/失败/完成记录", len(st["events"]) >= 10, f"events={len(st['events'])}")

        # 路径穿越必须被拒绝
        trav = c.get(f"/api/groups/{g_old}/tiles/%2e%2e%2f%2e%2e%2f%2e%2e%2fetc%2fpasswd")
        check("组瓦片路径穿越被拒(4xx)", 400 <= trav.status_code < 500, f"status={trav.status_code}")
        ok_tile = c.get(f"/api/groups/{g_old}/tiles/{rel0}")
        check("合法组瓦片路由 200 且为 PNG",
              ok_tile.status_code == 200 and ok_tile.headers.get("Content-Type") == "image/png"
              and ok_tile.content[:8] == b"\x89PNG\r\n\x1a\n")
        bad_g = c.get("/api/groups/G9999/trial-read")
        check("不存在的组返回 404", bad_g.status_code == 404)

        # 组列表完整
        ids = [g["id"] for g in c.get("/api/groups").json()["groups"]]
        check("四个快照组均在列表中", {g_old, g_a, g_b, g_c} <= set(ids), f"ids={ids}")

        # ------------------------------------------------------------------ #
        print("\n== 6. 瓦片提前写入闸门：慢索引 + 字节上限 / 填 0 / 摘要核对失败 ==")
        # 6a. 索引慢 1.6s，瓦片额度 4096：闸门前先拷一部分且不超限
        t0 = time.monotonic()
        r = c.post("/api/groups", {
            "stop_limit_s": 8, "pin_delay_s": 0.1,
            "tiles_prefetch_bytes": 4096,
            "volumes": {
                "tiles": {"duration_s": 0.15, "fail": False},
                "index": {"duration_s": 1.6, "fail": False},
            },
        })
        check("提前写入场景组 G_D 已创建并回显额度",
              r.status_code == 201 and r.json()["group"]["tiles_prefetch_bytes"] == 4096,
              r.text[:200])
        g_d = r.json()["group"]["id"]
        pf_samples: list[dict] = []
        g_d_rec = None
        while time.monotonic() - t0 < 20:
            g_d_rec = c.group(g_d)
            pl = g_d_rec.get("prefetch_live")
            if pl:
                pf_samples.append(pl)
            if g_d_rec["status"] in ("completed", "failed"):
                break
            time.sleep(0.04)
        TIMINGS["prefetch_cap_group_s"] = round(time.monotonic() - t0, 2)
        pre_gate = [s for s in pf_samples if not s.get("gate_open")]
        check("G_D 最终 completed", g_d_rec["status"] == "completed", g_d_rec.get("error", ""))
        check("G_D 闸门前提前字节始终 <= 4096",
              all(s.get("early_bytes", 0) <= 4096 for s in pre_gate),
              f"max={max((s.get('early_bytes', 0) for s in pre_gate), default=0)}")
        check("G_D 索引确认前已有提前写入并进入等待相位",
              any(s.get("early_bytes", 0) > 0 and s.get("phase") == "waiting_index"
                  for s in pre_gate),
              json.dumps(pf_samples[:12], ensure_ascii=False)[:300])
        first_gate = next((i for i, s in enumerate(pf_samples) if s.get("gate_open")), None)
        check("G_D 闸门在慢索引窗口后打开（采样序列后半段）",
              first_gate is not None and first_gate >= max(1, len(pre_gate) // 2),
              f"samples={len(pf_samples)} first_gate_idx={first_gate}")
        pf_d = g_d_rec.get("prefetch") or {}
        check("G_D 提前字节落在 (0,4096] 且续拷完整(511 个瓦片卷文件)",
              0 < pf_d.get("early_bytes", 0) <= 4096 and pf_d.get("total_files") == 511,
              json.dumps(pf_d, ensure_ascii=False))
        tr_d = c.get(f"/api/groups/{g_d}/trial-read")
        check("G_D 试读 200 且锁定最新 V6、原校验通过",
              tr_d.status_code == 200
              and tr_d.json()["trial_read"]["pinned_version"] == v6
              and tr_d.json()["trial_read"]["verification"]["ok"] is True,
              tr_d.text[:200])

        # 6b. 额度填 0：闸门前一字节不写
        r = c.post("/api/groups", {
            "stop_limit_s": 8, "pin_delay_s": 0.1,
            "tiles_prefetch_bytes": 0,
            "volumes": {
                "tiles": {"duration_s": 0.15, "fail": False},
                "index": {"duration_s": 1.0, "fail": False},
            },
        })
        g_e = r.json()["group"]["id"]
        g_e_rec = c.wait_terminal(g_e, timeout=15)
        check("G_E(cap=0) completed 且提前字节为 0",
              g_e_rec["status"] == "completed"
              and (g_e_rec.get("prefetch") or {}).get("early_bytes") == 0,
              json.dumps(g_e_rec.get("prefetch"), ensure_ascii=False))
        check("G_E(cap=0) 试读通过",
              c.get(f"/api/groups/{g_e}/trial-read").status_code == 200)

        # 6c. 索引摘要核对失败注入：组失败码正确、瓦片联动停止、试读 409
        r = c.post("/api/groups", {
            "stop_limit_s": 8, "pin_delay_s": 0.1,
            "tiles_prefetch_bytes": 4096,
            "volumes": {
                "tiles": {"duration_s": 0.1, "fail": False},
                "index": {"duration_s": 0.4, "fail": False, "verify_fail": True},
            },
        })
        g_f = r.json()["group"]["id"]
        g_f_rec = c.wait_terminal(g_f, timeout=12)
        check("G_F 摘要核对失败 -> index_summary_verification_failed",
              g_f_rec["status"] == "failed"
              and g_f_rec["error_code"] == "index_summary_verification_failed",
              g_f_rec.get("error_code"))
        check("G_F 瓦片联动中止且预写字节在额度内",
              (g_f_rec["volumes"]["tiles"] or {}).get("error_code") == "tiles_copy_stopped"
              and (g_f_rec.get("prefetch") or {}).get("aborted") is True
              and (g_f_rec.get("prefetch") or {}).get("early_bytes", 0) <= 4096,
              json.dumps(g_f_rec.get("prefetch"), ensure_ascii=False))
        check("G_F 试读 409",
              c.get(f"/api/groups/{g_f}/trial-read").status_code == 409)
        check("新场景后旧组 G_OLD 仍可试读",
              c.get(f"/api/groups/{g_old}/trial-read").status_code == 200)
        ids = [g["id"] for g in c.get("/api/groups").json()["groups"]]
        check("七个快照组均在列表中",
              {g_old, g_a, g_b, g_c, g_d, g_e, g_f} <= set(ids), f"ids={ids}")

        # 汇总实测数据
        report = {
            "base_url": c.base,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "checks_total": len(CHECKS),
            "checks_passed": sum(1 for x in CHECKS if x["ok"]),
            "timings_s": TIMINGS,
            "versions": {"v1": v1, "v2": v2, "v3": v3, "v4": v4, "v5": v5, "v6": v6},
            "groups": {
                g_old: {"status": g_old_rec["status"], "pinned": g_old_rec["pinned_version"],
                        "stop_ms": g_old_rec["stop"]["duration_ms"], "readable": True},
                g_a: {"status": g_a_rec["status"], "pinned": g_a_rec["pinned_version"],
                      "stop_ms": g_a_rec["stop"]["duration_ms"],
                      "rejected": g_a_rec["stop"]["rejected_writes"]},
                g_b: {"status": g_b_rec["status"], "code": g_b_rec["error_code"],
                      "stop_ms": g_b_rec["stop"]["duration_ms"]},
                g_c: {"status": g_c_rec["status"], "code": g_c_rec["error_code"],
                      "index_ok": g_c_rec["volumes"]["index"]["ok"],
                      "tiles_code": (g_c_rec["volumes"]["tiles"] or {}).get("error_code"),
                      "prefetch": g_c_rec.get("prefetch")},
                g_d: {"status": g_d_rec["status"], "cap": 4096,
                      "duration_ms": g_d_rec.get("duration_ms"),
                      "prefetch": g_d_rec.get("prefetch")},
                g_e: {"status": g_e_rec["status"], "cap": 0,
                      "prefetch": g_e_rec.get("prefetch")},
                g_f: {"status": g_f_rec["status"], "code": g_f_rec["error_code"],
                      "prefetch": g_f_rec.get("prefetch")},
            },
            "peak_intermediate_bytes": peak,
            "checks": CHECKS,
        }
        out = ROOT / "selftest-report.json"
        out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入 {out}")
        return 0 if all(x["ok"] for x in CHECKS) else 1
    finally:
        if owned and proc is not None:
            proc.terminate()
            try:
                proc.wait(timeout=8)
            except subprocess.TimeoutExpired:
                proc.kill()
        if logf is not None:
            logf.close()
        if tmpdir is not None and "--keep-data" not in sys.argv:
            shutil.rmtree(tmpdir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default=None, help="测试已运行的 Compose/Flask 服务")
    parser.add_argument("--keep-data", action="store_true", help="保留临时数据目录（调试）")
    args = parser.parse_args()
    try:
        return run(args.base_url)
    except Exception as exc:  # noqa: BLE001
        print(f"\n[SELFTEST ERROR] {exc!r}")
        return 2


if __name__ == "__main__":
    sys.exit(main())
