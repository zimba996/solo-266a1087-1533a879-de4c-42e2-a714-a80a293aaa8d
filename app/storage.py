"""两个“PVC 卷”上的地图数据布局、发布写入、快照拷贝与一致性校验。

卷布局（瓦片卷 TILES_ROOT / 索引卷 INDEX_ROOT 各自是一个独立目录，
在 Compose 中分别挂载到两个命名卷，模拟两块 PVC）：

  <VOL>/current.json                 原子切换的当前版本指针
  <VOL>/versions/<v>/...             不可变的版本数据（发布后不再修改）

索引卷 versions/<v>/index.json：版本清单（瓦片路径 / 大小 / sha256）。
瓦片卷 versions/<v>/<z>/<x>/<y>.png：该版本的真实 PNG 瓦片。

快照流程把整个卷复制到 staging 中间副本，再原子 rename 为快照组目录，
因此试读读到的是快照组自己的副本，与在线卷完全隔离。
"""
from __future__ import annotations

import hashlib
import os
import re
import shutil
import struct
import threading
import time
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Iterator

from . import config

TILE_REL_RE = re.compile(r"^(\d{1,2})/(\d{1,3})/(\d{1,3})\.png$")
VERSION_RE = re.compile(r"^v\d{4,}$")


# --------------------------------------------------------------------------- #
# 字节计量：统计 staging 中间副本当前占用与历史峰值
# --------------------------------------------------------------------------- #
class ByteMeter:
    """按逻辑字节（文件 st_size 之和）计量中间副本。

    key 形如 ``staging/<gid>/<vol>/<相对路径>``；文件复制完成后 add，
    提升为正式快照或失败清理后按前缀 remove。
    """

    def __init__(self, peak_baseline: int = 0) -> None:
        self._lock = threading.Lock()
        self._bytes: dict[str, int] = {}
        self.current = 0
        self.peak = peak_baseline

    def add(self, key: str, size: int) -> None:
        with self._lock:
            old = self._bytes.get(key, 0)
            self._bytes[key] = size
            self.current += size - old
            if self.current > self.peak:
                self.peak = self.current

    def remove_prefix(self, prefix: str) -> int:
        with self._lock:
            removed = 0
            for key in [k for k in self._bytes if k.startswith(prefix)]:
                removed += self._bytes.pop(key)
            self.current -= removed
            return removed

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return {"current_intermediate_bytes": self.current,
                    "peak_intermediate_bytes": self.peak}


# --------------------------------------------------------------------------- #
# 基础文件工具
# --------------------------------------------------------------------------- #
def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def atomic_write_bytes(path: Path, data: bytes) -> None:
    """同目录临时文件 + os.replace 原子落盘。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(
        f".{path.name}.tmp-{os.getpid()}-{threading.get_ident()}-{time.time_ns()}"
    )
    try:
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _png_chunk(tag: bytes, payload: bytes) -> bytes:
    return (
        struct.pack(">I", len(payload))
        + tag
        + payload
        + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)
    )


def make_tile_png(seed: int, z: int, x: int, y: int, px: int = config.TILE_PX) -> bytes:
    """生成一张带版本/坐标特征的最小合法 PNG（纯色底 + 网格 + 版本色条）。

    同一种子（版本序号）产出同一字节；不同版本颜色与图案不同，
    便于在试读时肉眼/哈希区分快照到底固定了哪个发布。
    """
    base_r = (seed * 37 + z * 11 + x * 5 + y * 3) & 0xFF
    base_g = (seed * 71 + z * 17 + x * 13 + y * 7) & 0xFF
    base_b = (seed * 109 + z * 23 + x * 19 + y * 11) & 0xFF

    raw = bytearray()
    stripe = px // 4
    for row in range(px):
        raw.append(0)  # PNG filter type 0 (None) per scanline
        for col in range(px):
            is_grid = (row % 8 == 0) or (col % 8 == 0)
            is_stripe = (row < stripe and ((col + row + seed) % 16 < 6))
            if is_grid:
                raw.extend((20, 24, 32))
            elif is_stripe:
                raw.extend((min(255, base_r + 60), min(255, base_g + 60),
                            min(255, base_b + 60)))
            else:
                raw.extend((base_r, base_g, base_b))

    ihdr = struct.pack(">IIBBBBB", px, px, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", zlib.compress(bytes(raw), level=6))
        + _png_chunk(b"IEND", b"")
    )


def iter_tile_relpaths() -> Iterator[tuple[int, int, int, str]]:
    for z in range(config.MAX_Z + 1):
        for x in range(2 ** z):
            for y in range(2 ** z):
                yield z, x, y, f"{z}/{x}/{y}.png"


# --------------------------------------------------------------------------- #
# 发布：在两个 PVC 上写入一个不可变新版本
# --------------------------------------------------------------------------- #
@dataclass
class Release:
    version: str
    seq: int
    published_at: str
    tiles: list[dict] = field(default_factory=list)
    index_sha256: str = ""
    index_bytes: int = 0
    tiles_bytes: int = 0

    @property
    def total_bytes(self) -> int:
        return self.index_bytes + self.tiles_bytes


def publish_release(seq: int, published_at: str) -> Release:
    """写入新版本到索引卷与瓦片卷，并原子切换两个 current 指针。

    调用方（engine）持有全局写锁，保证发布之间以及与停写屏障互斥。
    """
    version = f"v{seq:04d}"
    release = Release(version=version, seq=seq, published_at=published_at)

    tile_entries: list[dict] = []
    tile_blob_total = 0
    for z, x, y, rel in iter_tile_relpaths():
        data = make_tile_png(seq, z, x, y)
        digest = sha256_bytes(data)
        tile_path = config.TILES_ROOT / "versions" / version / rel
        atomic_write_bytes(tile_path, data)
        tile_entries.append({
            "path": rel,
            "z": z, "x": x, "y": y,
            "size": len(data),
            "sha256": digest,
        })
        tile_blob_total += len(data)

    manifest = {
        "version": version,
        "seq": seq,
        "published_at": published_at,
        "map_name": "GSB 演练地图",
        "tile_format": "image/png",
        "tile_size_px": config.TILE_PX,
        "max_zoom": config.MAX_Z,
        "tile_count": len(tile_entries),
        "tiles_bytes": tile_blob_total,
        "tiles": tile_entries,
    }
    index_data = (
        __import__("json").dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    )
    index_path = config.INDEX_ROOT / "versions" / version / "index.json"
    atomic_write_bytes(index_path, index_data)

    # 两个卷各自的 current 指针（原子 rename，读侧永远看到完整指针）
    index_pointer = {
        "version": version,
        "published_at": published_at,
        "index_path": f"versions/{version}/index.json",
        "index_sha256": sha256_bytes(index_data),
        "tile_count": len(tile_entries),
    }
    tiles_pointer = {
        "version": version,
        "published_at": published_at,
        "tile_root": f"versions/{version}",
        "tile_count": len(tile_entries),
        "tiles_bytes": tile_blob_total,
    }
    atomic_write_bytes(
        config.INDEX_ROOT / "current.json",
        __import__("json").dumps(index_pointer, ensure_ascii=False, indent=2).encode(),
    )
    atomic_write_bytes(
        config.TILES_ROOT / "current.json",
        __import__("json").dumps(tiles_pointer, ensure_ascii=False, indent=2).encode(),
    )

    release.tiles = tile_entries
    release.index_sha256 = sha256_bytes(index_data)
    release.index_bytes = len(index_data)
    release.tiles_bytes = tile_blob_total
    return release


def read_current(volume_root: Path) -> dict | None:
    path = volume_root / "current.json"
    if not path.exists():
        return None
    import json
    return json.loads(path.read_text(encoding="utf-8"))


# --------------------------------------------------------------------------- #
# 快照：整卷复制为中间副本，计量字节，成功后提升
# --------------------------------------------------------------------------- #
def copy_volume_to_staging(
    src_root: Path,
    staging_vol: Path,
    meter: ByteMeter,
    meter_prefix: str,
    on_file: Callable[[int, int], None] | None = None,
) -> tuple[int, int]:
    """把一个卷目录完整复制到 staging_vol，逐文件计入 meter。

    返回 (总字节, 文件数)。复制采用“先写临时文件再替换”，避免中间副本里
    出现半成品文件被其他流程读到。
    """
    staging_vol.mkdir(parents=True, exist_ok=True)
    total_bytes = 0
    file_count = 0
    for src_path in sorted(src_root.rglob("*")):
        if src_path.is_dir():
            staging_vol.joinpath(src_path.relative_to(src_root)).mkdir(
                parents=True, exist_ok=True
            )
            continue
        rel = src_path.relative_to(src_root)
        dst_path = staging_vol / rel
        dst_path.parent.mkdir(parents=True, exist_ok=True)
        size = src_path.stat().st_size
        tmp_dst = dst_path.with_name(f".copy-{threading.get_ident()}-{time.time_ns()}")
        with open(src_path, "rb") as fin, open(tmp_dst, "wb") as fout:
            shutil.copyfileobj(fin, fout, length=1024 * 256)
            fout.flush()
            os.fsync(fout.fileno())
        os.replace(tmp_dst, dst_path)
        meter.add(f"{meter_prefix}/{rel.as_posix()}", size)
        total_bytes += size
        file_count += 1
        if on_file is not None:
            on_file(total_bytes, file_count)
    return total_bytes, file_count


def promote_staging(staging_vol: Path, final_vol: Path) -> None:
    """同一 STATE_DIR 文件系统内 rename 提升，原子可见。"""
    final_vol.parent.mkdir(parents=True, exist_ok=True)
    if final_vol.exists():
        shutil.rmtree(final_vol)
    os.replace(staging_vol, final_vol)


def discard_staging(group_id: str, volume: str, meter: ByteMeter) -> None:
    staging_vol = config.STAGING_ROOT / group_id / volume
    shutil.rmtree(staging_vol, ignore_errors=True)
    meter.remove_prefix(f"staging/{group_id}/{volume}")


def cleanup_all_staging() -> None:
    """进程启动时清理上次异常退出残留的中间副本。"""
    if config.STAGING_ROOT.exists():
        shutil.rmtree(config.STAGING_ROOT, ignore_errors=True)
    config.STAGING_ROOT.mkdir(parents=True, exist_ok=True)


# --------------------------------------------------------------------------- #
# 快照组一致性校验：组副本中的索引与瓦片必须同属固定版本且哈希一致
# --------------------------------------------------------------------------- #
def verify_group(
    group_id: str,
    pinned_version: str,
    tiles_manifest: list[dict],
    expected_index_sha: str | None = None,
) -> dict:
    import json

    snap_index_dir = config.SNAPSHOT_ROOT / group_id / "index"
    snap_tiles_dir = config.SNAPSHOT_ROOT / group_id / "tiles"
    result = {
        "pinned_version": pinned_version,
        "index_present": False,
        "index_version_match": False,
        "index_sha_match": False,
        "tiles_total": len(tiles_manifest),
        "tiles_checked": 0,
        "tiles_ok": 0,
        "mismatches": [],
        "ok": False,
    }

    index_file = snap_index_dir / "versions" / pinned_version / "index.json"
    if index_file.is_file():
        result["index_present"] = True
        data = index_file.read_bytes()
        manifest = json.loads(data.decode("utf-8"))
        result["index_version_match"] = manifest.get("version") == pinned_version
        result["index_sha256"] = sha256_bytes(data)
        if expected_index_sha:
            result["index_sha_match"] = result["index_sha256"] == expected_index_sha
        result["manifest_tile_count"] = manifest.get("tile_count")

    for entry in tiles_manifest:
        rel = entry["path"]
        tile_file = snap_tiles_dir / "versions" / pinned_version / rel
        result["tiles_checked"] += 1
        if not tile_file.is_file():
            result["mismatches"].append({"path": rel, "problem": "missing"})
            continue
        actual = tile_file.read_bytes()
        if len(actual) != entry["size"] or sha256_bytes(actual) != entry["sha256"]:
            result["mismatches"].append({"path": rel, "problem": "checksum_mismatch"})
            continue
        result["tiles_ok"] += 1

    sha_ok = (not expected_index_sha) or result["index_sha_match"]
    result["ok"] = (
        result["index_present"]
        and result["index_version_match"]
        and sha_ok
        and result["tiles_checked"] == result["tiles_total"]
        and result["tiles_ok"] == result["tiles_total"]
        and not result["mismatches"]
    )
    return result


# --------------------------------------------------------------------------- #
# 试读路径安全解析：只允许访问快照组内固定版本树 / 在线卷当前版本树
# --------------------------------------------------------------------------- #
def _safe_resolve(base: Path, *parts: str) -> Path | None:
    try:
        root = base.resolve()
        target = root.joinpath(*parts).resolve()
    except (OSError, ValueError):
        return None
    if target == root or root in target.parents:
        return target
    return None


def resolve_group_tile(group_id: str, pinned_version: str, rel: str) -> Path | None:
    if not TILE_REL_RE.match(rel):
        return None
    return _safe_resolve(
        config.SNAPSHOT_ROOT / group_id / "tiles" / "versions" / pinned_version,
        rel,
    )


def resolve_group_index(group_id: str, pinned_version: str) -> Path | None:
    return _safe_resolve(
        config.SNAPSHOT_ROOT / group_id / "index" / "versions" / pinned_version,
        "index.json",
    )


def resolve_live_tile(rel: str) -> tuple[str, Path] | None:
    if not TILE_REL_RE.match(rel):
        return None
    pointer = read_current(config.TILES_ROOT)
    if not pointer:
        return None
    version = pointer["version"]
    path = _safe_resolve(config.TILES_ROOT / "versions" / version, rel)
    if path is None or not path.is_file():
        return None
    return version, path
