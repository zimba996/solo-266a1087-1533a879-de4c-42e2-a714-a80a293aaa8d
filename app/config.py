"""路径与运行参数配置。

生产形态由 docker-compose 注入：
  TILES_ROOT=/data/pvc-tiles  （对应 Kubernetes PVC map-tiles-pvc）
  INDEX_ROOT=/data/pvc-index   （对应 Kubernetes PVC map-index-pvc）
  STATE_DIR=/data/state        （演练状态 / 快照组副本 / 中间副本）
本地直接运行时默认落在项目根目录的 data/ 下。
"""
from __future__ import annotations

import os
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _path(env_name: str, default: Path) -> Path:
    value = os.environ.get(env_name)
    return Path(value) if value else default


_DATA_ROOT = _path("MAP_DATA_ROOT", PROJECT_ROOT / "data")

DATA_ROOT: Path = _DATA_ROOT
TILES_ROOT: Path = _path("TILES_ROOT", DATA_ROOT / "pvc-tiles")
INDEX_ROOT: Path = _path("INDEX_ROOT", DATA_ROOT / "pvc-index")
STATE_DIR: Path = _path("STATE_DIR", DATA_ROOT / "state")
SNAPSHOT_ROOT: Path = _path("SNAPSHOT_ROOT", STATE_DIR / "snapshots")
STAGING_ROOT: Path = _path("STAGING_ROOT", STATE_DIR / "staging")
STATE_FILE: Path = _path("STATE_FILE", STATE_DIR / "drill.json")

DEFAULT_STOP_LIMIT_S: float = float(os.environ.get("MAP_STOP_LIMIT_DEFAULT", "8"))

# 每个发布版本生成的瓦片缩放层级（z=0..MAX_Z，每层 2^z x 2^z 张）
MAX_Z = 3
TILE_PX = 64

HOST = os.environ.get("HOST", "0.0.0.0")
PORT = int(os.environ.get("PORT", "8000"))


def ensure_layout() -> None:
    """创建所有卷与快照目录（幂等）。"""
    for path in (
        TILES_ROOT,
        INDEX_ROOT,
        STATE_DIR,
        SNAPSHOT_ROOT,
        STAGING_ROOT,
        TILES_ROOT / "versions",
        INDEX_ROOT / "versions",
    ):
        path.mkdir(parents=True, exist_ok=True)
