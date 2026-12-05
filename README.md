# 异地机房差分盘迁移 + QEMU 重启试机工作台（FastAPI + QEMU）

接收机房要确认**迁来的系统盘重启后仍可用**。本服务在原有「差分盘生成 + 逐字节回读校验 +
发布成品」能力之上，新增了完整的**两轮 QEMU x86 启动演练**：

1. 在网页④区选择一份**已发布的可启动样例成品**（差分 qcow2 + 选定 RAW 底盘）；
2. 服务用 `qemu-system-x86_64`（TCG 软件模拟，无 KVM 也可跑）启动 x86 来宾；
3. **第 1 次启动（写入轮）**：内置的 512 字节 MBR 引导来宾把试机标记写进一张临时
   **演练盘**，经 COM1 串口输出 `GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1`
   确认写入，然后经 QEMU `0x604` 优雅关机端口关机；
4. 编排器**等待 QEMU 进程退出**后，用**同一张演练盘**发起**第 2 次启动（读回轮）**；
5. 只有第 2 轮经串口收到 `GSB-READBACK-MARKER marker=GSB-DRILL-MARKER-V1` 与
   `GSB-READBACK-OK` 才算通过——证明标记跨重启保持、差分链上的系统盘可启动；
6. 超时或缺少/写错预期标记时，报告与页面明确指出**失败的是第 1 次还是第 2 次启动**
   （`failed_round=1/2` + 中文原因 + 两轮各自的串口日志）；
7. 两轮始终使用发起时选定的**差分盘与 RAW 底盘**，原始成品/底盘只读；演练在后台线程
   进行，**期间仍可照常生成、发布新成品**（已用并发 E2E 验证）；
8. 演练结束（无论成败/取消）自动删除演练目录下的临时盘（`*.qcow2`/`*.raw`），
   仅保留 `report.json` 与串口/QEMU 日志作为证据。

技术栈：FastAPI + 原生 HTML/JS 单页（无外部 CDN 依赖）+ QEMU
（`qemu-img`/`qemu-io` 与 `qemu-system-x86_64` + SeaBIOS，Debian `qemu-utils`、
`qemu-system-x86`、`seabios`、`nasm` 包）+ Docker Compose。

> 原有的差分迁移流水线（选底盘 → 填字节上限 → 生成 qcow2 差分 → 仅靠选定底盘回读
> SHA-256/`qemu-img compare` → 四项校验通过才发布）完整保留，其 43 项 E2E 仍全部通过。
> 夹具的源 RAW 底盘 LBA 0 现在嵌入了上述真实引导扇区，因此每条成功迁移发布的成品
> （底盘 A 直接由底盘提供 LBA0；底盘 B 的 LBA0 由差分块携带）都天然可启动、可试机。

---

## 1. 目录结构

```
/workspace
├── Dockerfile              # python:3.12-slim-bookworm + qemu-utils + qemu-system-x86 + seabios + nasm；构建时汇编引导扇区
├── docker-compose.yml      # 一键启动，端口 8000，./data 持久化，QEMU_SYSTEM/ACCEL/超时环境变量
├── requirements.txt        # fastapi / uvicorn
├── .dockerignore / .gitignore
├── app/
│   ├── main.py             # FastAPI 路由、lifespan（夹具→预置成品→中断演练恢复）、产品/演练 API
│   ├── config.py           # DATA_DIR 布局、QEMU_IMG/IO/SYSTEM 解析、加速选择、超时、夹具版本
│   ├── qemu.py             # qemu-img / qemu-io / qemu-system --version 子进程封装
│   ├── fixtures.py         # 确定性生成源链 + 两份样例底盘（LBA0 嵌入引导来宾）
│   ├── engine.py           # 差分计算、生成、接收目录回读、判定、last 发布 + 产品目录发布
│   ├── store.py            # 底盘清单 / last 成品 / 产品目录 index / 演练报告 / 尝试历史（JSON）
│   ├── drill.py            # 【新】两轮演练编排：建链、QEMU 轮询、串口判定、失败归因、清理、取消/恢复
│   ├── guest_protocol.py   # 【新】串口协议常量与解析（与 boot.asm 逐字一致）
│   ├── guest/
│   │   ├── boot.asm        # 【新】512 字节 16 位 x86 MBR 来宾（NASM）：写标记/读回两阶段状态机
│   │   └── boot-sector.bin # 【新】汇编产物（构建脚本/Dockerfile 都会重新生成并校验）
│   ├── utils.py            # SHA-256、字节格式化
│   └── web/index.html      # 中文单页（内联 CSS/JS）：①底盘 ②上限 ③结果 ④重启试机
├── scripts/
│   ├── init_fixtures.py    # 手动生成/重建样例镜像（--force）
│   ├── build_guest.py      # 【新】nasm 汇编 boot.asm → boot-sector.bin 并校验签名/协议 token
│   ├── e2e_check.py        # 原有迁移验收脚本（43 项断言，对运行中的服务）
│   ├── drill_e2e.py        # 【新】试机主流程 E2E（41 项：通过路径/清理/只读/并发/校验）
│   ├── drill_fault_check.py# 【新】故障注入 E2E（17 项：第1轮超时、第2轮缺读回的归因）
│   └── fault_guests/       # 【新】hang.asm / writeonly.asm 两个故障引导扇区
└── data/                   # 运行数据（gitignore；首次启动自动生成）
    ├── bases/              # 接收端样例 RAW 底盘 A/B + manifest.json（文件名+SHA-256+引导元数据）
    ├── source/             # 只读源链：source-base.raw（LBA0=引导来宾）+ source-disk.qcow2
    ├── jobs/<attempt-id>/  # 迁移作业工作区与 meta.json
    ├── receive/<attempt-id>/ # 模拟接收目录：diff.qcow2 + 底盘副本 + readback.raw
    ├── artifacts/last/     # 最近一次成功成品（diff.qcow2 + artifact.json，/download/last）
    ├── artifacts/products/<product-id>/ # 【新】每份已发布成品 diff.qcow2 + product.json
    │   └── index.json      # 【新】产品目录（网页④区数据源）
    ├── drills/<drill-id>/  # 【新】演练目录：报告 + 串口/QEMU 日志；临时盘结束即删
    └── state/              # attempts.jsonl / drills.jsonl
```

## 2. 快速开始（Docker Compose，推荐）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 镜像内安装 Debian bookworm 的 `qemu-utils`（qemu-img/qemu-io 7.2）、
  `qemu-system-x86`（qemu-system-x86_64 + 依赖的 `seabios`/`ipxe-qemu`）与 `nasm`；
  构建时执行 `python scripts/build_guest.py` 重新汇编并校验引导扇区。
- 首次启动 lifespan 顺序：`ensure_fixtures()`（若 `data/bases/manifest.json` 的
  `fixture_version` 不是 2 或缺镜像则重建——旧版不带引导扇区的 `./data` 会自动升级）
  → 产品目录为空时用「底盘 A + 64 MiB 上限」自动跑一次成功迁移，预置一份可直接试机的
  样例成品 → 恢复上次进程遗留的演练（标记中断并清理孤儿临时盘）。
- 容器以 root 运行以避免 bind-mount `./data` 属主问题；输入镜像生成后 `chmod 0444`，
  服务对源链/底盘/已发布成品只复制、只读打开，绝不写入原件。
- 默认 `QEMU_ACCEL=auto`：有 `/dev/kvm` 且可读写时用 KVM，否则用 TCG 软件模拟
  （本夹具来宾极小，TCG 下每轮 QEMU 进程约 0.1–0.5 秒）。需要 KVM 可在 compose 中
  取消注释 `devices: - /dev/kvm:/dev/kvm`。
- 每轮超时默认 120 秒（`GSB_DRILL_ROUND_TIMEOUT`，API 允许 10–600，网页档位 60/120/180/300）。
- 停止：`docker compose down`；数据保留在 `./data`。清空样例可删除 `data/` 后重启。
- 健康检查：`GET /api/health`（返回 qemu-img / qemu-system 版本、加速方式、引导扇区就绪、
  夹具版本等）；Docker HEALTHCHECK 也打该端点。

## 3. 本地直接运行（无 Docker 时）

需要 Debian/Ubuntu 主机的 QEMU 工具与 Python 3.11+：

```bash
sudo apt-get update && sudo apt-get install -y qemu-utils qemu-system-x86 seabios nasm python3-venv
cd /workspace
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python scripts/build_guest.py       # 生成 app/guest/boot-sector.bin（仓库已带一份）
python scripts/init_fixtures.py     # 可选；服务启动时也会自动生成
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

QEMU 不在 PATH 或使用解包工具链时可用环境变量指定：
`QEMU_IMG`、`QEMU_IO`、`QEMU_SYSTEM`、`QEMU_BIOS_DIR`（给解包的 QEMU 指定 `-L`  BIOS 目录）、
`QEMU_ACCEL=tcg|kvm|auto`；数据目录用 `DATA_DIR` 或 `GSB_DATA_DIR` 覆盖。

验收脚本（服务起来后另开终端）：

```bash
python scripts/e2e_check.py      # 原有迁移流程：43 项断言
python scripts/drill_e2e.py      # 试机主流程：41 项断言（含并发与清理）
python scripts/drill_fault_check.py  # 失败归因：17 项断言（会注册 fault-* 故障产品）
```

## 4. 网页操作与预期结果

页面四张卡片：

- **① 选择接收端样例 RAW 底盘**：A（`chassis-sample-a.raw`，与源 RAW 底盘逐字节相同，
  小差分 851,968 B / 8 块 / 7 段）与 B（`chassis-sample-b.raw`，异源模板，
  11,993,088 B / 178 块），各显示大小与完整 SHA-256。
- **② 传输字节上限**：默认 5 MiB，1/2/5/20/100 MiB 快捷档位。
- **③ 本次生成与校验结果 + 上次可用成品**：四项校验、SHA、块统计、下载按钮；
  失败给中文原因且不替换 last。每次成功生成都会同时在④区产品目录中新增一份可试机成品。
- **④ 重启试机（本次新增）**：
  - 成品列表逐行显示产品编号、名称、配套底盘短 SHA、差分大小/块数、`可启动 · 试机协议 v1`
    徽标、下载链接与「▶ 开始两轮试机」按钮；最新发布带「最新发布」标记。
  - 工具栏可选每轮超时；「⚡ 生成 A 底盘可启动成品并立即试机」一键完成
    A/64 MiB 生成 → 发布 → 自动开试机。
  - 演练面板：总 verdict 横幅（进行中/✅两轮通过/❌失败并点名轮次/已取消/异常）、
    链与标记元信息、**两张轮次卡片**（状态徽标、耗时、QEMU 退出码、完整串口日志 `<pre>`、
    完整日志链接）、运行中可「■ 取消本次演练」。
  - 最近演练记录表：时间、成品/底盘、两轮状态徽标、总结果/失败轮次；点击行回看任意报告。
  - 页面每 1.5 秒轮询进行中的演练；刷新/重开页面会自动附着到仍在运行的演练。

推荐演示路径：

| # | 操作 | 预期 |
|---|---|---|
| 1 | `docker compose up --build` 后打开页面 | 健康徽标显示 QEMU 版本；④区已有启动预置的 A 成品 |
| 2 | 对 A 成品点「开始两轮试机」（或点⚡一键按钮） | 约 1–3 秒后绿色「两轮通过」；第1轮串口 `phase=write`+`GSB-WRITE-CONFIRM`，第2轮 `phase=read`+`GSB-READBACK-MARKER`+`GSB-READBACK-OK`，两轮 QEMU 退出码均 0；演练目录只剩报告与日志 |
| 3 | 用①选 B、上限 20 MiB 生成成功，再对新 B 成品试机 | B 的 LBA0 引导扇区由差分块携带，同样两轮通过 |
| 4 | 演练进行中再点一次①–③的生成 | 迁移正常完成并发布；演练不受影响（`drill_e2e.py` 并发用例已覆盖 2 演练 + 1 发布并行） |
| 5 | 运行 `python scripts/drill_fault_check.py`，或在页面点击 `fault-hang-*`/`fault-writeonly-*` 行 | 挂起样例：**第 1 次启动超时**（10 s 看门狗）；只写不读样例：**第 2 次启动缺少读回标记**；页面横幅与轮次卡片明确点名失败轮次 |

原有迁移演示表（A/5MiB 成功、B/5MiB 超限拒绝且 last 仍为 A、B/20MiB 成功切换、
A/2MiB 切回）继续有效，实测差分体积与基线一致。

## 5. 试机实现原理

### 5.1 可启动来宾：512 字节实模式 MBR（`app/guest/boot.asm`）

- NASM `-f bin` 汇编为恰好 512 字节、末尾 `0xAA55` 的 MBR；SeaBIOS 从磁盘 LBA0
  加载并跳转，代码自设段/栈，用 COM1（I/O `0x3F8`，轮询 LSR THRE）输出 ASCII 协议行，
  用 `INT 13h AH=42h/43h` 扩展读写（DAP + LBA）访问磁盘。
- 标记位置固定为 **LBA 61440（字节偏移 30 MiB）**，位于确定性夹具的空白间隙
  （夹具内容区在 1/4/8/10/16/24/32/40/48/56/60 MiB）；标记魔数
  `GSB-DRILL-MARKER-V1`（19 字节）。
- **状态机靠磁盘标记自区分两轮**（这正是「重启后保持」的物理语义）：
  启动先读标记扇区；魔数不存在 → 写入 512 字节标记记录（整扇区清零后写魔数）→
  再读回逐字节比对 → 打印 `GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1 ...` →
  经 `0x604` 端口写 `0x2000` 请求 QEMU 优雅关机；魔数存在 → 打印
  `GSB-READBACK-MARKER marker=...` 与 `GSB-READBACK-OK` → 同样优雅关机。
- 关键正确性细节（实测调试中确认）：
  - 关机必须走 QEMU `0x604` 优雅路径（实测该端口写 `0x2000` 后 QEMU 以 rc=0 退出并
    关闭/刷新 qcow2 链）。**不要**在其后再写 `isa-debug-exit` 的 `0xf4`：该设备的
    写处理直接 `exit(33)`，会在 QEMU 块层刷新前中止，导致顶层 overlay 的标记写入丢失
    （首轮进程内读回成功、次轮却仍是写入阶段）。编排器的 QEMU 命令行因此不含
    isa-debug-exit 设备，只保留看门狗 `kill` 作为兜底。
  - 串口协议字符串在 `app/guest_protocol.py` 中集中定义，`scripts/build_guest.py`
    汇编后校验二进制内含全部 token，避免来宾与解析器漂移。

### 5.2 演练磁盘链（三次层，原件只读）

每次演练在 `data/drills/<drill-id>/` 内构造：

```
drill-disk.qcow2   全新可写 overlay = 「演练盘」，两轮都启动它（标记只写在这一层）
   └─ diff.qcow2    所选已发布产品 diff.qcow2 的副本（chmod 0444，backing=裸文件名）
        └─ chassis-sample-X.raw   所选 RAW 底盘的副本（chmod 0444）
```

- 产品 diff 自身记录的 backing 是裸底盘名（迁移流水线在接收目录内以 cwd 创建），
  复制到演练目录后与底盘副本同目录，相对引用自然解析。
- 顶层演练 overlay 用 `qemu-img create -f qcow2 -b diff.qcow2 -F qcow2 ...` 创建；
  **backing 格式必须显式传 `qcow2`**（`qemu.create_overlay` 的默认 `-F raw` 只适用于
  RAW 底盘；若误标 raw，QEMU 会把 qcow2 产品差分当 RAW 读，LBA0 变成 `QFI\xfb`
  头，SeaBIOS 找不到引导签名，来宾不运行、表现为第 1 轮超时——该问题在交付前实测中
  发现并修复，且加入了链预飞行检查）。
- 启动 QEMU 前用 `qemu-img convert` 展开整条链读 LBA0，断言 `0xAA55` 引导签名
  （并记录是否含本协议 banner）；不可启动的成品直接得到 `setup_error` 而非干等超时。
- QEMU 命令固定：`-accel tcg|kvm -machine pc -m 256 -smp 1 -nic none`（无网络设备，
  避开 e1000 ROM 依赖与网络干扰）、`-drive file=drill-disk.qcow2,format=qcow2,if=ide`、
  `-boot order=c,menu=off`、`-serial file:roundN-serial.log`、`-display none`、
  `-no-reboot`；解包工具链时追加 `-L <BIOS 目录>`。

### 5.3 编排、判定与并发（`app/drill.py`）

- `DrillRunner` 单例在 FastAPI 进程内维护演练报告与取消事件；`POST /api/drills`
  校验产品后起 daemon 线程立即返回报告，轮询 `GET /api/drills/<id>`（页面 1.5 s）。
- 每轮用 `subprocess.Popen` 启动 QEMU，0.25 s 粒度 `wait` 循环，同时响应取消事件与
  轮超时：超时 → `kill()` 并把该轮记为 `timeout`；取消 → `terminate/kill` 记
  `cancelled`。进程退出后读取串口日志，`guest_protocol.parse_serial` 提取阶段/确认/
  读回标记/错误行。
- 判定：第 1 轮必须进程退出且日志含
  `GSB-WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1`（`write_round_ok`）；
  第 2 轮必须含 `GSB-READBACK-MARKER marker=...` 且 `GSB-READBACK-OK`
  （`read_round_ok`）。任一不满足：
  - 超时 → `failure_kind=timeout`；退出但缺标记 → `missing_marker`；标记值不符 →
    `bad_marker`；QEMU 异常退出 → 计入 `qemu_error` 细节。
  - 报告写 `failed_round`（1 或 2）与中文 `reason`（明确「失败发生在第 N 次启动」，
    并附本轮串口/QEMU 摘录）；第 1 轮失败则不启动第 2 轮。
- 状态每次变迁都原子写 `report.json` 并追加 `state/drills.jsonl`；内存报告优先于磁盘。
- **并发**：演练线程不获取迁移的 `MIGRATION_LOCK`、不写 `artifacts/last`；每次演练
  独立目录；产品目录 index 用 `PRODUCTS_LOCK` + 临时文件 `os.replace` 原子更新。
  因此多个演练与迁移发布可并行（`drill_e2e.py` 并发用例：2 个演练 + 1 个 B/100MiB
  发布同时进行，全部成功）。
- **清理**：`finally` 中删除演练目录内全部 `*.qcow2`/`*.raw`（含只读副本，先 chmod），
  写入 `cleanup.disk_files_removed`；保留 `report.json`、`round{1,2}-serial.log`、
  `round{1,2}-qemu.log`。服务启动时 `recover_interrupted()` 把上次进程遗留的
  running 演练标为 `error/interrupted` 并清理其孤儿盘。
- 取消：`POST /api/drills/<id>/cancel` 置事件，轮询循环终止 QEMU。

### 5.4 产品目录与启动预置（`app/store.py` / `app/engine.py` / `app/main.py`）

- 每次迁移成功在 `publish_last_artifact` 之外额外 `publish_product`：
  `artifacts/products/<attempt-id>/diff.qcow2`（稳定产品 ID = 迁移 attempt_id）+
  `product.json`（底盘元数据、差分统计、`bootable=true`、`guest_protocol`、标记位置），
  并更新 `artifacts/products/index.json`。旧的 `artifacts/last` 与 `/download/last`
  行为完全不变（原 `e2e_check.py` 依赖它）。
- lifespan：夹具就绪后，若产品目录为空但存在旧 `last/artifact.json`（升级场景）则
  收养为产品；否则自动跑一次 `chassis-sample-a.raw` + 64 MiB 的参考迁移预置成品。

## 6. HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 中文工作台页面（含④试机区） |
| GET | `/api/health` | 健康检查：qemu-img/qemu-system 版本与可用性、accel、boot_guest_ready、fixture_version |
| GET | `/api/bases` | 两份底盘清单 |
| GET | `/api/state` | 底盘 + last 成品 + **products** + 最近 10 条 drills + 迁移历史 |
| POST | `/api/migrations` | 原有同步迁移：`{"base_filename","limit_bytes"}`；status success/rejected_limit/rejected_verify/error |
| GET | `/api/artifact/last` | 最近成功成品元数据（无则 404） |
| GET | `/download/last` | 下载最近成功 `diff.qcow2` |
| GET | `/api/products` | **已发布成品目录**（网页④数据源，最新在前） |
| GET | `/api/products/{id}` | 单个产品完整 `product.json` |
| GET | `/api/products/{id}/download` | 下载该产品的 `diff.qcow2` |
| POST | `/api/drills` | **发起两轮试机**：`{"product_id","round_timeout_seconds"?}`（超时 10–600，缺省 120）；立即返回演练报告（status=queued/running） |
| GET | `/api/drills` | 最近演练报告列表 |
| GET | `/api/drills/{id}` | 单个演练完整报告（两轮状态、串口全文、判定、清理） |
| POST | `/api/drills/{id}/cancel` | 取消进行中的演练 |
| GET | `/api/drills/{id}/serial/{1\|2}` | 某轮 COM1 串口原始文本（`text/plain`） |

业务性失败（演练未通过/超限/回读不符）HTTP 仍为 200，由 `status`/`failed_round`/
`reason` 表达；未知产品/演练 404，非法文件名/编号 400，超时越界 422，QEMU 系统模拟器
缺失 503，内部异常 500 并落档。所有服务端生成的动态文本在页面经 HTML 转义。

## 7. 随仓样例的确定性哈希（fixture_version=2，本沙箱实测）

```
app/guest/boot-sector.bin  512 B
  sha256 = b0c086c13d894262a0ec5cbd8d43d66f3a5469ea8510dc68bdf42cce756924a1
chassis-sample-a.raw  67,108,864 B（与 data/source/source-base.raw 逐字节相同；LBA0=引导来宾）
  sha256 = 1d8a710da657b588f3a21733cc6fb5f30130fabe0558065e1e04f448acfd8a99
chassis-sample-b.raw  67,108,864 B（sector0 仍为 B 自己的 MBR 标签；真实引导扇区由差分块携带）
  sha256 = 11d9940fea8da66e9c612f243cb7465be084758171700a34842a977a9517a313
源盘展开 RAW（source-disk.qcow2 + source-base.raw）SHA-256：
  f0b20b406310467d1fb3452512b6edbdf97289096942b500385bb86c608102b3
A 差分实测 851,968 B（≈0.81 MiB，8 个 64 KiB 块 / 7 段）；B 差分实测 11,993,088 B（≈11.44 MiB，178 块）
```

> 与初版基线相比，A 底盘与源展开 RAW 的哈希变化仅因 LBA0 从静态标签改为可执行引导
> 扇区；其余区域规则与 A/B 差分体积、块数完全不变（`e2e_check.py` 全部结构性断言通过）。
> 重建夹具若内容规则不变，上述哈希保持一致。

## 8. 实际测试记录（本沙箱内真实执行）

构建/验证环境：Debian 12 bookworm 用户态（宿主内核 7.0），普通用户 uid=1000，
**无 root/sudo、无 Docker 二进制与 daemon、无 `/dev/kvm`**。为做真实验证，从
Debian 官方 pool 下载并解包了与 Dockerfile 同发行版同系列的
`qemu-system-x86 1:7.2+dfsg-7+deb12u18+b3`、`qemu-system-common/data`、
`qemu-utils` 同版本、`seabios 1.16.2-1`、`nasm 2.16.01-1` 及依赖库到 `/tmp/gsb-qemu-root`，
用 `LD_LIBRARY_PATH` 包装运行，QEMU 自报 `QEMU emulator version 7.2.22`；
Python 侧在 `/tmp/gsb-venv` 安装 FastAPI 0.165.1 / Uvicorn 0.55.0（pip 引导）后
直接运行本仓库代码（`GSB_DATA_DIR=/workspace/data`）。这与 Docker 镜像内
`apt-get install qemu-system-x86 qemu-utils seabios nasm` + 同版本 FastAPI 的运行
路径等价；**但 `docker compose up --build` 本身在本沙箱未能执行**（见第 10 节）。

已执行并通过：

1. **引导扇区构建**：`python scripts/build_guest.py` → 512 B、`0xAA55`、五个协议
   token 齐全；两份故障扇区经 `drill_fault_check.py` 用 NASM 2.16 汇编成功。
2. **夹具重建**：`python scripts/init_fixtures.py --force` 成功（fixture_version=2），
   校验 `chassis-sample-a.raw` 与 `source-base.raw` 的 LBA0 与最终
   `boot-sector.bin` 逐字节相同，四个输入镜像权限 `0444`。
3. **静态检查**：`python -m py_compile app/*.py scripts/*.py` 全部通过；页面内联 JS
   抽取后 `node --check` 通过（Node v22.23.4）；`docker-compose.yml` 经 PyYAML
   解析通过（单服务 web、8000、`./data:/data`、新环境变量就位）；Dockerfile 引用的
   四个 apt 包均在 bookworm 仓库索引中且 `qemu-system-x86` 硬依赖 `seabios`。
4. **原有迁移 E2E 回归**：`python scripts/e2e_check.py --base-url http://127.0.0.1:8000`
   → **43/43 PASS**。覆盖健康/页面/两底盘元数据与同源关系、400/422、A 成功
   （851,968 B/8 块/回读 SHA 一致/backing 精确为 A）、48 MiB 显式清零块保留、
   A/1B 与 B/5MiB 两类超限拒绝且 last 不被替换、下载产物在全新目录独立回读一致、
   B/100MiB 切换、A/2MiB 切回、历史记录。
5. **试机主流程 E2E**：`python scripts/drill_e2e.py` → **41/41 PASS**。覆盖健康字段、
   页面④区接线、新迁移产品入目录、**两轮真实 QEMU 启动 → passed**（r1
   `WRITE-CONFIRM marker=GSB-DRILL-MARKER-V1` rc=0；r2 `phase=read` +
   `READBACK-MARKER` + `READBACK-OK` rc=0；两轮 ~164 ms 进程时长）、串口端点与
   400 校验、报告/日志落盘、**临时盘全部删除而证据保留**、底盘与产品差分 SHA 演练
   前后不变、未知产品 404/超时越界 422/未知演练 404、以及
   **2 个并发演练 + 1 个 B/100MiB 并发发布全部成功且新产品入目录**、演练历史可查。
6. **失败归因 E2E**：`python scripts/drill_fault_check.py` → **17/17 PASS**。
   - `fault-hang-*`（有效 MBR 但只打印 banner 后 `hlt` 永不关机）：10 s 看门狗终止，
     报告 `status=failed, failed_round=1, failure_kind=timeout`，中文原因含
     「第 1 次启动」，第 2 轮保持 pending，失败演练同样清理临时盘；
   - `fault-writeonly-*`（每轮都写标记+WRITE-CONFIRM+优雅关机，但从不读回）：
     第 1 轮 passed（rc=0），第 2 轮 failed / `missing_marker` /
     `failed_round=2`，原因含「第 2 次启动」与 READBACK 标记要求。
7. **真实浏览器 DOM 交互（jsdom 24 + Node 22，加载运行中的真实页面与真实 API；
   harness 为 /tmp 临时脚本，未入库）**：
   - 主流程 harness 12 项断言全过：健康徽标、2 张底盘卡、10 个产品行、演练历史行、
     环境说明；点击最新正常产品的「开始两轮试机」→ 面板出现
     `drill-verdict passed`，两轮串口分别含 WRITE-CONFIRM / READBACK-OK，轮次徽标
     均「通过」，历史刷新，**无任何页面运行时错误**；
   - 失败 UI harness 7 项断言全过：点击 `fault-writeonly-*` 行 → 红色横幅
     「❌ 试机未通过：失败发生在第 2 次启动（读回轮）（缺少预期标记）」，
     轮次徽标 `["通过","失败"]`，第 2 轮串口为只写内容，历史行高亮，无页面错误。
8. **引导/链级独立冒烟**（临时脚本）：在全新三层 qcow2 链上连续两轮启动，
   第 1 轮 rc=0 后用 `qemu-img convert` 探针确认 30 MiB 标记扇区已持久化，
   第 2 轮进入 `phase=read` 并报告 READBACK-OK。

调试中发现并修复的两个真实缺陷（已固化为代码约束与断言）：

- 演练 overlay 误用迁移 helper 的 `-F raw`（其 backing 是 qcow2 产品差分），
  导致 QEMU 把 qcow2 当 RAW、LBA0 读到 `QFI\xfb` 头、来宾不启动 → 改为
  `backing_format="qcow2"` 并加 LBA0 签名预飞行。
- 来宾在 `0x604` 优雅关机后又写 `isa-debug-exit 0xf4`，被同步 `exit(33)`
  提前中止、qcow2 写入未刷新 → 移除该后备路径/设备，统一走 `0x604` 优雅关机，
  看门狗仅在真挂死时兜底。

测试期间启动的临时 uvicorn（127.0.0.1:8000）与 QEMU 进程已停止；交付前已清空
`data/artifacts|drills|jobs|receive|state` 运行时目录，仅保留最终确定性夹具
`data/bases` 与 `data/source`（约 77 MB，已被 `.gitignore` 忽略但随工作区提供）。

## 9. 设计上的安全/正确性约束

- 源 qcow2、源 RAW、两份样例底盘在夹具生成后均为 `0444`；服务对它们只执行
  `qemu-img info/convert/compare`、`qemu-io` 读取与哈希，演练中再复制到隔离目录，
  原件与已发布产品目录从不被 QEMU 以写方式打开（产品/底盘副本也 chmod 0444，
  只有顶层演练 overlay 可写）。
- 迁移每次尝试独立目录；只有回读 + 上限双判定通过才原子进入 `artifacts/last` 与
  产品目录；失败不动 last。演练每次独立目录，结束即删盘。
- 文件名/编号经 `Path(name).name` 与字符白名单 + 目录归属校验，拒绝路径穿越；
  页面动态文本全部 HTML 转义；串口日志以 `text/plain` 提供。
- 演练任务为进程内 daemon 线程 + JSON 报告，单 uvicorn worker 下状态可靠；
  服务重启会把未完成演练标记中断并清理孤儿盘。
- 无鉴权/多用户/审计登录，定位为可信内网/演示工作台；生产使用应置于反向代理与
  认证之后。

## 10. 已知限制 / 遗留项

- **本沙箱未能实际执行 `docker compose up --build`**：环境无 Docker/容器运行时、
  无 root（也无 rootless 条件）。Dockerfile/compose 仅做了 YAML/包名/语法级核对，
  容器内行为由「Debian bookworm 同版本 qemu-system-x86 7.2.22 解包二进制 +
  同版本 FastAPI/Uvicorn 直接运行本仓库代码」的等价测试覆盖（含全部 E2E 与 jsdom）。
  在装有 Docker 的主机上 `docker compose up --build` 应可直接跑通；若构建网络受限，
  按第 3 节本地方式可立即运行。
- 引导来宾是**固定的 512 字节实模式自检 MBR**（自有串口协议 + INT13 读写），
  用于确定性验证「差分链系统盘跨重启标记保持、可被固件引导」；它不是真实 Linux/GRUB
  系统。接入真实迁移系统时，可保留同一编排/判定框架，把 `app/guest/boot.asm` 替换为
  真实引导扇区/自检镜像并对齐 `app/guest_protocol.py` 的串口 token 与标记位置。
- 样例数据集仍是固定 64 MiB 确定性夹具（两份底盘 + 一条源链），引擎按通用路径工作
  （换 `data/source` 源链与 `data/bases` 清单即可用于真实镜像，块粒度 64 KiB 对齐），
  但未接入真实大盘/真实操作系统的自动化试机；TCG 对复杂引导会更慢，可用超时档位调整。
- 迁移生成仍是同步请求 + 进程内锁（64 MiB 夹具单次 1–3 秒）；演练已是后台任务。
  真实数十/数百 GiB 盘的生成与试机若要多副本/长任务，需要把任务状态与队列外移
  （当前报告 JSON 与线程绑定单进程）、分块并发与断点续传。
- jsdom 交互 harness 与 Guest 链冒烟脚本放在 `/tmp`，不属于交付仓库；仓库内交付的
  自动化验收是 `scripts/e2e_check.py`、`scripts/drill_e2e.py`、
  `scripts/drill_fault_check.py`（标准库 + 对运行服务）。未做真实浏览器截图/视觉回归。
- 按惯例未自行 `git commit`；全部改动为工作区文件（初始提交为平台归档），需要时可自行提交。
