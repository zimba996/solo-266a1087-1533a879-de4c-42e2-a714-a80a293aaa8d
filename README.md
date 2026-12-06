# 地图服务双 PVC 快照演练台（Flask + Docker Compose）

地图服务的**瓦片**与**索引**分别存放在两个 Kubernetes PVC 上。本项目用 Flask
实现一个本地快照演练页：可以发布新版地图、为两个卷分别设置快照耗时与成败、
设置停写上限并发起双卷快照；对已完成的快照组执行“试读”时，只从该组自己的
副本读取索引和瓦片，且二者必须同时对应**快照发起时最后一次完成的发布**。
停写到达上限必须强制恢复写入；若届时版本尚未固定，或任一卷快照失败，
该组不可试读，旧快照组照常可用。页面展示停写时长与中间副本峰值字节数。

**瓦片提前写入闸门（本次新增）**：索引卷较慢时，值班员可在演练页为每组设置
“瓦片提前写入字节上限”。额度 > 0 时，瓦片卷准备好且额度够写一个文件，就可以
在**索引副本摘要与固定版本台账记录核对通过之前**先复制一部分；核对通过前瓦片
副本（含 `.copy-*` 临时文件）实际写入字节始终不得超过该额度；索引核对通过后
从已有进度继续复制。额度填 `0` 则完全等待索引核对通过再写瓦片。索引复制或
摘要核对失败时，立即停止本组瓦片复制并清空该组两卷副本；只有两卷都通过原有
全量校验后才开放试读。页面每组显示提前写入字节（含额度进度条与相位）、整组
耗时与失败原因。

---

## 1. 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 打开 http://localhost:8000
docker compose logs -f          # 查看日志
docker compose down             # 停止（保留命名卷数据）
docker compose down -v          # 停止并删除三个演练卷（清空数据）
```

Compose 把三个命名卷挂进容器，前两个分别模拟题目中的两块 PVC：

| Compose 卷 | 容器内路径 | 对应 Kubernetes PVC | 内容 |
| --- | --- | --- | --- |
| `map-tiles-pvc` | `/data/pvc-tiles` | `map-tiles-pvc` | 瓦片 PNG（按版本不可变目录） |
| `map-index-pvc` | `/data/pvc-index` | `map-index-pvc` | 索引清单 `index.json` + current 指针 |
| `map-drill-state` | `/data/state` | （演练状态卷） | 台账 `drill.json`、`snapshots/<组>/` 正式组副本、`staging/` 中间副本 |

> 生产 K8s 拓扑参考见 [`deploy/k8s.yaml`](deploy/k8s.yaml)（两个 PVC + 挂载它们的
> Deployment + Service）。本演练不依赖真实集群。

无 Docker 时的本地运行：

```bash
./run_local.sh                 # 自动建 .venv 并安装 requirements.txt，Waitress 监听 :8000
# 或手动：
python3 -m pip install -r requirements.txt
python3 -m app.server          # Flask 自带服务器，监听 0.0.0.0:8000
```

## 2. 页面操作与必测场景

页面为单页控制台（中文，原生 JS，无外部 CDN 依赖）；空闲时每秒轮询
`/api/state`，有运行中组时自动提速到 250ms，便于观察提前写入字节增长。

快照配置卡片新增：

- **瓦片提前写入字节上限（字节/组）**：默认 `16384`，可逐组修改；填 `0`
  表示瓦片必须等到索引摘要核对通过后才开始写。输入框上限 64 MiB，服务端
  也会再次钳制。
- 索引卷故障注入新增 **“摘要核对失败”** 勾选（与原“复制失败”并列）：复制后
  篡改索引副本，触发摘要 SHA 与台账不一致的分支。

1. **发布新版地图**：点“发布新版本”。每版生成 85 张合法 PNG 瓦片
   （z=0..3，`2^z × 2^z` 张，64×64，颜色/图案随版本变化；单张约 308–314 字节，
   一版瓦片约 26.5 KB，索引清单约 15.7 KB）和一份带每张瓦片
   `size + sha256` 的索引清单；两个卷先写不可变的 `versions/vXXXX/`，再原子
   切换 `current.json`，最后写入发布台账——台账提交后该发布才计为“完成”。
2. **正常双卷快照 + 试读**：在“发起双卷快照”卡片设置两卷的快照耗时（秒）与
   故障勾选、停写上限、版本固定模拟耗时、瓦片提前写入字节上限，点击发起。
   快照组列表出现 `G0001…`；组行新增**整组耗时**与**提前写入**列（字节数 /
   额度进度条 / 相位：提前复制中 → 等索引核对 → 核对后续拷 → 完成），失败组在
   状态列直接显示截断的失败原因（悬停看全文，“日志”展开完整事件与校验 JSON）。
   完成后点该行“试读”（或在左下下拉选择后点“试读选中组”）。试读面板给出校验
   清单、组副本/在线卷两套 85 张瓦片马赛克对照、索引摘要、停写时长、**整组耗时、
   提前写入字节/上限**与组副本字节。
3. **索引慢 + 瓦片先拷一部分（本次主场景）**：建议参数——停写上限 `8s`、
   固定模拟 `0.1s`、瓦片卷耗时 `0.15s`、索引卷耗时 `2.5~3s`、提前额度
   `4096`（约够 13 个文件）。发起后可看到：瓦片很快在索引仍处于慢快照时写入
   约 3.9 KB / 13 个文件并停在“等索引核对”；约 2.6s 索引复制+摘要核对通过后
   进度条变绿、相位转“核对后续拷”，瓦片从 staging 已有进度补齐其余文件；
   组 `completed` 后试读 200，哈希全过。对照把额度填 `0`（其余相同）：
   闸门前提前字节恒为 0，瓦片在索引核对后才复制全部文件，整组耗时略长
   （本次实测同参数下 cap=4096 组 2675.9ms vs cap=0 组 2730.6ms，差值即被
   重叠掉的前缀拷贝；数据量小，绝对值差异不大，重叠事实由轮询/磁盘采样确证）。
4. **交错发布**：把“版本固定模拟耗时”调到 ≥1s、两卷快照耗时调到 2s 左右，
   发起后立刻点发布——停写窗口内会收到 409 并被计数；版本固定、写入恢复后
   （卷快照仍在后台复制）再发布新版，在线卷前进，而快照组试读仍锁定发起时
   的版本，哈希逐一比对一致。
5. **停写到期**：把“停写上限”设为 `1s`、“版本固定模拟耗时”设为 `2.5s`
   （即上限先于固定步骤到达）。顶部状态徽章会在约 1s 时从“停写中”变为
   “上次停写到点恢复”；之后发布立即成功；该组最终标记
   `version_not_pinned_by_deadline`，试读返回 409；此前的旧组仍可试读。
   到期发生在卷任务启动之前，因此不会产生任何提前写入。
6. **索引复制失败 → 联动停止 + 清两卷**：勾选索引卷“复制失败”（索引耗时
   可设 1s、瓦片耗时 0.1s、额度 8192，让瓦片先写约 8 KB / 26 文件）。组最终
   `failed / volume_snapshot_failed`，索引卷记录注入失败；瓦片卷记录
   `tiles_copy_stopped`（`cancelled=true`，带停止前提前字节）；组错误原因写明
   “已停止本组瓦片复制，并清理该组索引卷与瓦片卷的全部副本”；磁盘上
   `state/staging/<组>/` 与 `state/snapshots/<组>/` 均不存在、无 `.copy-*`
   残留；试读 409，旧组不受影响。
7. **索引摘要核对失败 → 同样停止 + 清理**：勾选索引卷“摘要核对失败”
   （不要勾“复制失败”）。索引副本被追加字节，摘要核对报
   `index_summary_verification_failed`（SHA 与台账不一致 + problems 明细）；
   瓦片同样 `tiles_copy_stopped`，两卷副本被清理，试读 409，旧组照常可读。

页面顶部与组行还展示：每组停写时长（到点强制结束的组带“到点”标记）、
全局**中间副本峰值字节**与当前中间副本字节（`staging/` 计量）、
每组可展开的事件日志和校验 JSON。

## 3. 实现要点

```
app/
  config.py    路径/参数（环境变量覆盖，Compose 注入 PVC 挂载路径）
  prefetch.py  CopyBudget：每组瓦片提前写入额度闸门 + 索引确认 Event/Condition
               + 中止信号；逐文件额度判定、chunk 实际写入计数（临时文件计入）
  storage.py   卷布局、PNG 生成、原子写、整卷复制到 staging、
               copy_volume_budgeted（额度闸门 + 断点续拷）、
               verify_index_summary（索引摘要↔台账闸门核对）、
               verify_group（两卷原全量校验）、discard_group_copies（清两卷）、
               ByteMeter、试读路径安全解析（正则 + resolve 防穿越）
  engine.py    DrillEngine：发布台账、全局停写会话 + threading.Timer 截止、
               快照组状态机、索引闸门/瓦片额度双线程编排、失败联动清理、
               JSON 持久化、试读聚合、整组耗时与 prefetch 状态暴露
  server.py    Flask 路由 / API / 错误码 / 页面与文件服务
  templates/index.html, static/app.js, static/styles.css
scripts/selftest.py           端到端回归自测（70 项；可自启临时服务，也可 --base-url 打 Compose）
scripts/prefetch_selftest.py 提前写入闸门专项自测（54 项；含磁盘高频采样与进程内单元检查）
deploy/k8s.yaml      真实双 PVC 拓扑参考
Dockerfile / docker-compose.yml / requirements.txt
```

### 时序与一致性设计

- **版本固定点在发起请求内同步完成捕获**：`POST /api/groups` 在请求线程中
  建组、把 `target_version` 记为发布台账最后一条完成记录、打开全局停写会话并
  启动截止定时器，然后才启动后台编排线程。因此响应返回后任何发布都被拒。
- **停写窗口只覆盖“固定所需版本”的临界区**：后台线程执行可配置的固定模拟
  耗时；固定提交与结束停写在同一把状态锁内完成（与截止定时器互斥，形成
  线性化竞争：谁先拿到锁谁生效）。固定成功即取消定时器、恢复写入并记录真实
  停写时长；若截止定时器先触发，则强制恢复写入、置 `expired`，编排线程醒来
  后把组判为 `version_not_pinned_by_deadline`。
- **为什么写入恢复后仍能拷出一致副本**：发布是“不可变版本目录 + 原子
  `current.json` 指针”的追加式布局，固定版本的目录在发布完成后永不修改；
  快照复制的是整个卷，即使复制期间有新发布追加，也不会破坏固定版本树。
  试读不依赖组副本里的 `current`，而是严格按组记录的 `pinned_version` 从
  `snapshots/<gid>/<vol>/versions/<pinned>/` 读取，并用发布台账中的
  索引哈希与每张瓦片的 `size/sha256` 做全量校验。
- **快照副本流程（带提前写入闸门）**：固定完成后，索引、瓦片两个卷任务并行。
  索引卷先按配置 sleep 模拟慢快照，再把整卷复制到
  `staging/<gid>/index/`，随后执行**索引摘要闸门核对**
  （`storage.verify_index_summary`：副本 `versions/<pinned>/index.json`
  存在、`version == pinned`、整份字节 SHA256 == 台账记录的
  `index_sha256`、`tile_count/tiles_bytes` 与台账一致）。核对通过才
  `CopyBudget.open_gate()`；失败则 `budget.abort()`。
- **瓦片额度闸门与“临时文件也计入”**：瓦片卷完成自身准备延迟后进入
  `copy_volume_budgeted`，逐文件复制（`.copy-<tid>-<ns>` 临时文件 +
  fsync + 原子 `os.replace`）。每个文件开始前在 `CopyBudget` 条件变量上
  判定：闸门关闭时，若 `early_bytes（已按 chunk 实际写入累加，含正在落盘的
  临时文件）+ 本文件 size <= tiles_prefetch_bytes` 就立即放行（额度够写一个
  文件才开始），否则阻塞等待闸门；`cap=0` 时所有文件都在闸门上等待。额度
  判定以“整文件大小预留”为准、chunk 计数为实际写入口径，因此任何时刻瓦片
  副本目录（含隐藏临时文件）的字节数都不会越过上限（专项测试用 2ms 磁盘
  采样与 API 计数双重验证）。闸门打开后循环继续，已原子落盘且同大小的文件
  幂等跳过——即“从已有进度继续复制”。
- **提升与原校验**：两卷复制都成功后，才把 `staging/<gid>/<vol>` 同文件系统
  `os.replace` 提升为 `snapshots/<gid>/<vol>` 并释放 `ByteMeter` 前缀，
  然后跑原有 `storage.verify_group` 全量校验（索引哈希 + 85 张瓦片
  size/sha256 逐一比对）；通过才 `completed + readable=true`，试读与组文件
  路由才开放。
- **失败联动与清理**：索引注入复制失败、复制异常或摘要核对失败时，索引任务
  调 `budget.abort()`，瓦片在当前文件边界（瓦片均为 KB 级，至多一个文件
  时长）收到中止并落 `tiles_copy_stopped/cancelled` 结果；编排 join 两线程后
  由 `discard_group_copies` 删除 `staging/<gid>` 与 `snapshots/<gid>` 两卷
  全部副本并释放计量前缀。瓦片自身注入失败同样走组失败 + 清理。固定超时发生
  在卷任务启动之前，组按 `version_not_pinned_by_deadline` 失败且无副本。
  组副本原校验不过保留副本供排查（与旧行为一致），组仍不可试读。
  已 `completed` 的组记录与副本不被任何后续组影响。
- **中间副本计量**：`ByteMeter` 按逻辑字节统计 staging 当前占用与历史峰值
  （进程内线程安全，峰值基线持久化到 `state/drill.json`）；提前额度是独立的
  组级闸门计数，二者口径互补。
- **并发**：发布用 `write_lock` 串行化；停写为全局单会话（固定阶段极短，
  重叠发起返回 409 `stop_already_active`）；每组索引/瓦片两线程通过
  `CopyBudget`（Condition）协作，多组可并行，字节计量线程安全。状态变更经
  `RLock` 并原子写 JSON。组级 `prefetch_live`（相位/提前字节/闸门/中止）随
  `/api/state`、`/api/groups/<id>` 实时返回，终态快照落入组记录与
  `drill.json`；每组 `duration_ms` 为建组到终态的整组耗时。

### HTTP API 摘要

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/api/health` | 健康检查 |
| `GET` | `/api/state` | 全量状态：卷指针、发布台账、组列表、事件、停写会话、字节统计 |
| `POST` | `/api/publish` | 发布新版；body `{"slow_ms":0}`；停写中 409 |
| `POST` | `/api/settings` | 更新默认停写上限 / 固定延迟 / 默认提前额度 |
| `POST` | `/api/groups` | 发起双卷快照；body 见下（含每组提前额度与索引摘要故障注入） |
| `GET` | `/api/groups/<id>` | 组详情（事件、卷结果、停写指标、`prefetch`/`prefetch_live`、整组 `duration_ms`、校验） |
| `GET` | `/api/groups/<id>/trial-read` | 试读聚合（索引清单 + 瓦片清单 + 校验）；不可读 409 |
| `GET` | `/api/groups/<id>/index` | 仅返回该组副本的固定版 `index.json` |
| `GET` | `/api/groups/<id>/tiles/<z>/<x>/<y>.png` | 仅返回该组固定版本树内的瓦片（路径白名单 + 防穿越） |
| `GET` | `/api/live/index`、`/api/live/tiles/...` | 在线地图服务：始终读两个卷的当前发布 |

发起快照的 body 示例（即页面“发起双卷快照”卡片实际提交的载荷）：

```json
{
  "stop_limit_s": 8,
  "pin_delay_s": 0.2,
  "tiles_prefetch_bytes": 16384,
  "volumes": {
    "tiles": { "duration_s": 1.0, "fail": false },
    "index": { "duration_s": 1.0, "fail": false, "verify_fail": false }
  }
}
```

- `tiles_prefetch_bytes`：本组索引确认前瓦片最多提前写入的字节数（含临时
  文件）；省略时取服务端默认 `MAP_TILES_PREFETCH_DEFAULT`（默认 16384）；
  `0` = 等索引摘要核对通过再写；服务端钳制到 `[0, 67108864]`。
- `volumes.index.verify_fail`：演练注入，复制索引后篡改副本，使摘要核对失败。
- 组详情/状态中的 `prefetch_live`（运行中）与终态 `prefetch` 含
  `cap_bytes / gate_open / aborted / phase / early_bytes / early_files /
  total_bytes / total_files`；`duration_ms` 为整组耗时。

## 4. 自动化自测与实测结果

```bash
# 回归套件：自动起临时服务 + 临时数据目录，跑完即清理，写 selftest-report.json
python3 scripts/selftest.py
# 专项套件：提前写入闸门（含 2ms 磁盘采样、清理落盘核对、进程内预算单元检查）
python3 scripts/prefetch_selftest.py
# 对 Docker Compose / 任意已起服务（对外模式跳过需要本地数据目录的磁盘采样项）
python3 scripts/selftest.py --base-url http://localhost:8000
python3 scripts/prefetch_selftest.py --base-url http://localhost:8000
```

本次交付前在沙箱（Python 3.11.2 + Flask 3.1.3 + Waitress 3.0.2，与
`requirements.txt` / Dockerfile 一致）实测：

- **`scripts/selftest.py`：70/70 全部 PASS**（原 54 项场景全部保留，第 4 节
  按新语义改写索引失败断言并新增第 6 节提前闸门 16 项；报告
  `selftest-report.json`）。
- **`scripts/prefetch_selftest.py`：54/54 全部 PASS**（自起临时服务 + 真实
  临时数据目录；报告 `prefetch-report.json`）。其中进程内单元 9 项直接验证
  `CopyBudget`/`copy_volume_budgeted`：300 KB 文件复制时采样到 `.copy-*`
  临时文件、目录总字节（含临时）不超额度、小额度阻塞后开闸续拷且续拷字节
  不计入提前量。
- **Dockerfile 同款 Waitress 入口实测**：以
  `python -m waitress --host=0.0.0.0 --port=8000 app.server:app`
  （与 Dockerfile `CMD` 完全一致，仅数据根目录换临时路径）起服务后，
  `selftest.py --base-url` **69/69 PASS**（差额 1 项为仅自有数据目录模式
  执行的磁盘清理断言），`prefetch_selftest.py --base-url` **46/46 PASS +
  3 SKIP**（3 项磁盘采样/清理核对在自有模式的 54 项中已全过）；服务日志无
  traceback。
- **Compose 校验**：下载官方 Compose v2.32.4 二进制执行
  `docker-compose -f docker-compose.yml config` 退出码 0，正确渲染 1 服务、
  3 命名卷（`map-tiles-pvc/map-index-pvc/map-drill-state`）、3 挂载、
  8000 端口与 healthcheck。

专项套件一次运行（2 个基线版本、6 个快照组；报告中的关键实测）：

| 场景 | 组 | 配置 | 实测 |
| --- | --- | --- | --- |
| 索引慢 + 额度提前拷 | G0001(A) | pin 0.1s；瓦片准备 0.15s；**索引 2.2s**；**cap 4096** | `completed`/试读 200，固定 `v0002`，85 瓦片哈希全过；闸门前 API 计数与 2ms 磁盘采样（含临时文件）峰值 **3,895 B / 13 文件 ≤ 4096**；约 2.6s 闸门才打开（首次观测 gate_open≥1.9s），随后补齐全部 **171** 个瓦片卷文件（2 版本×85 + current）；整组 **2675.9 ms**，客户端墙钟 2.68s |
| 额度填 0 对照 | G0002(B) | 同上但 **cap 0** | `completed`/试读通过；闸门前 `early_bytes` 恒 0、相位 `waiting_index`；最终提前字节 0、总文件 171；整组 **2730.6 ms** / 墙钟 2.73s |
| 索引复制注入失败 | G0003(C) | 瓦片 0.1s + cap 8192；索引 1.0s `fail` | 组 `failed/volume_snapshot_failed`；瓦片 `tiles_copy_stopped/cancelled`，中止前提前写 **7,951 B / 26 文件 ≤ 8192**；轮询全程未超限；试读 409；`staging/G0003`、`snapshots/G0003` 均不存在、无 `.copy-*` 残留（磁盘断言全过）；旧组 G0001/G0002 试读仍 200 |
| 索引摘要核对失败 | G0004(D) | 瓦片 0.1s + cap 4096；索引 0.5s `verify_fail` | 组 `failed/index_summary_verification_failed`；摘要结果 `sha_match=false` 且带 problems（实测副本 sha `c506f843…` ≠ 台账 `489e9c81…`）；瓦片联动停止（3,895 B/13 文件）；两卷目录已清；试读 409；A 组仍可读 |
| 省略额度参数 | G0005(E) | 两卷各 0.2s，不传 cap | 服务端缺省 **16384** 回显正确；`completed` + 试读通过 |
| 额度大于整卷 | G0006(F) | cap 10 MiB；索引 1.5s | `completed`；提前字节 **52,829 B / 171 文件 == 瓦片卷整卷字节**（全部在闸门前复制），原校验仍全过才开放试读 |

回归套件保留的历史场景实测（本次 70 项运行，6 个发布版本、7 个快照组）：

| 场景 | 组 | 关键实测 |
| --- | --- | --- |
| 正常基线 + 试读 | G0001 | pin 0.1s、两卷 0.4s：`completed` 固定 `v0002`，停写约 102ms，校验全过；端到端 0.94s |
| 交错发布 | G0002 | pin 1.2s、两卷 2.0s：停写中发布 409（拦截 1）；恢复后并发发布 V4；组锁定 `v0003` 哈希一致、在线已 V4 且同路径哈希不同；端到端 4.0s |
| 停写到期 | G0003 | 上限 1.0s / pin 2.5s：约 1.0s 强制恢复，到点后发布 V6 成功；组 `version_not_pinned_by_deadline`，试读 409；端到端 2.57s |
| 索引失败联动清理 | G0004 | 索引 0.6s 注入失败、cap 16384：组 `volume_snapshot_failed`，索引注入失败，瓦片 `tiles_copy_stopped` 且提前字节在额度内、`aborted=true`；磁盘两卷目录清理断言通过；试读 409；端到端 0.83s |
| 闸门专项（回归内） | G0005–G0007 | cap=4096 慢索引组 2.88s 完成且提前量合规、511 文件（6 版本）续拷完整、试读锁定 V6；cap=0 组提前字节 0 完成；`verify_fail` 组 `index_summary_verification_failed` + 瓦片联动停止 + 试读 409 |
| 计量 / 安全 | — | 全部组终态后当前中间副本归 0、峰值 >0；`../` 穿越 4xx；合法组瓦片 `image/png` + PNG 魔数；不存在组 404；7 个组均在列表 |

其余核对：`python3 -m compileall app scripts` 通过；`node --check app/static/app.js`
通过；`docker-compose.yml` 经 PyYAML 解析与官方 Compose v2 `config` 双重核对。
（自测过程中还修复了 `scripts/selftest.py` 的 `Client.get/post` 在
`--base-url` 模式下重复传 `timeout` 导致外部服务自测无法启动的既有缺陷。）

## 5. 已知边界 / 未完成项（如实说明）

1. **本沙箱没有 Docker 守护进程、无 root/sudo 且用户命名空间被禁止**
   （`unshare -U` 返回 Operation not permitted，系统也无 dockerd/containerd/runc
   与 `/var/run/docker.sock`），因此**未能在交付沙箱内真正执行
   `docker compose up --build`**；已完成的替代验证：官方 Compose v2.32.4
   二进制 `docker compose config` 退出码 0；用 Dockerfile 中同一 Waitress
   `CMD` 在 :8000 跑通两套自测（69/69、46/46+3SKIP）；依赖按
   `requirements.txt` 同版本安装（Flask 3.1.3 / waitress 3.0.2）。在有
   Docker 的机器上执行 `docker compose up --build -d`，打开
   http://localhost:8000 即可按第 2 节场景 3/6/7 在原网页发起快照并试读，
   随后可跑 `python3 scripts/selftest.py --base-url http://localhost:8000`
   与 `python3 scripts/prefetch_selftest.py --base-url http://localhost:8000`
   复现全部 API 断言（磁盘采样/清理三项需在能访问容器卷或自起服务的自有模式
   下运行）。
2. 快照是**本地目录复制的演练模型**（staging 中间副本 → rename 组副本），
   没有对接真实 Kubernetes CSI `VolumeSnapshot` / 快照控制器；“快照耗时”
   与“成败/摘要失败”是页面可注入的模拟参数，用于编排演练与故障演示。提前
   字节闸门是应用层的协作式额度（逐文件边界取消），不是存储层 QoS/限流。
3. 停写是**应用级屏障**（HTTP 发布返回 409 + 引擎状态位 + 截止定时器），
   不是存储卷级 freeze；真实环境中应配合快照前的文件系统 freeze / CSI
   一致性快照。
4. 状态持久化为单进程 JSON（`state/drill.json`），按单副本演练设计；
   进程重启后仍在 running 的组会被标记 `interrupted_by_restart`，
   残留 staging 中间副本启动时清理；进程内 `CopyBudget` 闸门不跨重启保留
   （重启后运行组整体判失败，符合既有语义）。
5. 未做浏览器自动化截图（环境无浏览器/无 X）；前端逻辑经 `node --check`
   语法检查、静态资源由 Waitress 正常返回，且页面所调用的全部 API 与载荷
   均被两套 HTTP 自测覆盖；轮询渲染逻辑与新单元格为原生 JS，未做真实
   浏览器像素级验证。
6. 按要求本次只交付工作区改动，**未创建 git commit**；如需提交可再执行。
