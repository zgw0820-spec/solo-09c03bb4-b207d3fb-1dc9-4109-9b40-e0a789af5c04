# 异地机房差分盘迁移工作台（FastAPI + QEMU qcow2）

把异地机房里**关机虚拟机**的系统盘迁到本地/接收端时，接收端已经有同款
RAW 系统模板（底盘）。本服务在网页上让操作员：

1. 选择接收端的一份**样例 RAW 底盘**（内置两份内容不同的样例，可分别试）；
2. 填写**传输字节上限**；
3. 用 QEMU 以所选底盘为 backing file 生成迁移用 **qcow2 差分盘**；
4. 把新盘放进模拟的**接收目录**，只靠选定底盘回读，与源盘逐字节比对
   （SHA-256 + `qemu-img compare`，**包含源顶层显式清零的块**）；
5. 只有「回读相符 **且** 差分盘实际下载字节数 ≤ 上限」才发布新下载；
   否则页面说明原因，**上一次成功成品及其底盘文件名/SHA-256 仍可下载**。

技术栈：FastAPI + 原生 HTML/JS 单页（无外部 CDN 依赖）+ QEMU
（`qemu-img` / `qemu-io`，Debian `qemu-utils` 包）+ Docker Compose。

---

## 1. 目录结构

```
/workspace
├── Dockerfile              # python:3.12-slim-bookworm + qemu-utils
├── docker-compose.yml      # 一键启动，端口 8000，./data 持久化
├── requirements.txt        # fastapi / uvicorn
├── .dockerignore / .gitignore
├── app/
│   ├── main.py             # FastAPI 路由、生命周期初始化、下载端点
│   ├── config.py           # DATA_DIR 布局、QEMU 二进制解析、块/盘大小
│   ├── qemu.py             # qemu-img / qemu-io 子进程封装
│   ├── fixtures.py          # 确定性生成源链 + 两份接收样例底盘
│   ├── engine.py           # 差分计算、生成、接收目录回读、判定、成品发布
│   ├── store.py            # 底盘清单 / 上次成品 / 尝试历史（JSON）
│   ├── utils.py            # SHA-256、字节格式化
│   └── web/index.html      # 中文单页（内联 CSS/JS）
├── scripts/
│   ├── init_fixtures.py    # 手动生成/重建样例镜像（--force）
│   └── e2e_check.py        # 标准库 E2E 验收脚本（对运行中的服务）
└── data/                   # 运行数据（gitignore；首次启动自动生成）
    ├── bases/              # 接收端样例 RAW 底盘 A/B + manifest.json（文件名+SHA-256）
    ├── source/             # 只读源链：source-base.raw + source-disk.qcow2（一层 qcow2）
    ├── jobs/<attempt-id>/  # 每次尝试的工作区与 meta.json
    ├── receive/<attempt-id>/  # 模拟接收目录：diff.qcow2 + 所选底盘副本 + readback.raw
    ├── artifacts/last/     # 最近一次成功成品 diff.qcow2 + artifact.json
    └── state/             # attempts.jsonl
```

## 2. 快速开始（Docker Compose，推荐）

```bash
cd /workspace
docker compose up --build
# 浏览器打开 http://localhost:8000
```

- 首次启动时容器内会用 QEMU 自动生成 `data/` 下的确定性样例镜像
  （约 10 秒内；若 `data/bases/manifest.json` 已存在则直接复用）。
- 镜像内安装的是 Debian bookworm 的 `qemu-utils`（qemu-img/qemu-io 7.2 系列）。
- 容器以 root 运行，避免宿主机 bind-mount 的 `./data` 属主导致写入失败；
  所有**输入镜像在生成后 chmod 0444，且代码只以只读方式打开**。
- 停止：`docker compose down`；数据保留在 `./data`，加 `-v` 不适用（bind mount），
  清空样例可删除 `data/` 后重新启动。

健康检查：`GET /api/health`（返回 QEMU 版本、DATA_DIR、夹具就绪状态）。

## 3. 本地直接运行（无 Docker 时）

需要 Debian/Ubuntu 主机上的 QEMU 用户态工具与 Python 3.11+：

```bash
sudo apt-get update && sudo apt-get install -y qemu-utils python3-venv
cd /workspace
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
python scripts/init_fixtures.py          # 可选；服务启动时也会自动生成
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

QEMU 不在 PATH 时可用环境变量指定：`QEMU_IMG=/path/qemu-img QEMU_IO=/path/qemu-io`，
数据目录可用 `DATA_DIR=/path/data`（或 `GSB_DATA_DIR`）覆盖。

验收脚本（服务起来后，另开终端）：

```bash
python scripts/e2e_check.py --base-url http://127.0.0.1:8000
# 可选 --data-dir /workspace/data；脚本内独立回读会调用 PATH 或 QEMU_IMG 的 qemu-img
```

## 4. 网页操作与预期结果

页面三张主要区域：

- **① 选择接收端样例 RAW 底盘**：两张卡片，各显示文件名、大小、完整 SHA-256
  （可一键复制）与说明。
  - `chassis-sample-a.raw`（样例 A · 同源系统模板）：与源 RAW 底盘**逐字节相同**，
    差分只有 qcow2 顶层的 8 个 64 KiB 块。
  - `chassis-sample-b.raw`（样例 B · 旧版异源模板）：磁盘多处内容不同，
    差分涉及 178 个块。
- **② 传输字节上限**：字节输入框 + 1/2/5/20/100 MiB 快捷档位，实时换算 MiB。
  默认 5 MiB。
- **③ 结果与「上次可用成品」**：本次四项校验（SHA 一致 / qemu-img compare /
  回读链只引用选定底盘 / 未超限）、配套底盘文件名与 SHA-256、源与回读 SHA、
  **差分盘实际下载字节数**、块统计、QEMU 技术细节；成功给下载按钮，
  失败给中文原因；右侧常驻上次成功成品卡片与 `/download/last` 下载。

推荐演示路径（页面顶部也有提示）：

| 步骤 | 底盘 | 上限 | 实测差分大小 | 结果 |
|---|---|---|---|---|
| 1 | A | 5 MiB（或 2 MiB、1 MiB） | **851,968 B ≈ 0.81 MiB**（8 块 / 7 段） | ✅ 成功，发布 A 下载 |
| 2 | B | 5 MiB | **11,993,088 B ≈ 11.44 MiB**（178 块） | ⚠️ 回读相符但超限，拒绝新下载；上次 A 仍可下载 |
| 3 | B | 20 MiB | 同上 11.44 MiB | ✅ 成功，成品切换为 B（底盘 SHA 同步切换） |
| 4 | A | 2 MiB | 0.81 MiB | ✅ 成功，成品切回 A |

## 5. 实现原理（为什么能保证逐字节一致，包括零块）

源盘在夹具中被构造成严格的两层链：

- `data/source/source-base.raw`：64 MiB RAW 源底盘，含标记区域；
  其 48 MiB 处的 64 KiB 块原本填充 `0xAB` + 标记；
- `data/source/source-disk.qcow2`：**唯一一层 qcow2**，
  `qemu-img create -b source-base.raw -F raw -o cluster_size=65536`，
  顶层通过 `qemu-io write -s <payload>` 写入若干改动，并用
  `qemu-io write -z` **显式清零 48 MiB 块**（模拟虚拟机内的清零/丢弃）。

每次迁移的流水线（`app/engine.py`）：

1. `qemu-img info` 取源 qcow2 虚拟大小；`qemu-img convert -f qcow2 -O raw`
   把源链展开为工作 RAW `source.full.raw`（源镜像只读，不改动）。
2. 建 `data/receive/<attempt-id>/` 作为接收目录，把所选样例底盘以其
   清单文件名复制进去（chmod 0444）。
3. 在该目录内创建 `diff.qcow2`：
   `qemu-img create -f qcow2 -b <底盘文件名> -F raw -o cluster_size=65536 diff.qcow2 <源大小>`，
   并以接收目录为 cwd，使 qcow2 内记录的 backing 是**裸文件名**而非绝对路径。
4. 以 64 KiB（= qcow2 cluster）为粒度逐块比较 `source.full.raw` 与选定底盘
   （底盘短于盘长时 EOF 按零处理）；把所有**不同块合并成连续对齐段**，
   从源 RAW 中精确抽取字节，用 `qemu-io -c "write -s <载荷> <偏移> <长度>"`
   经 QEMU 块层写入差分 overlay。相同块保持 overlay 未分配，回读时由底盘提供。
   - 关键：写入的是**整个源块的原始字节**，所以源顶层显式清零、而底盘非零的块
     会被写成全零簇，不会被底盘的非零内容“盖回来”。
5. 在接收目录内 `qemu-img convert -f qcow2 -O raw diff.qcow2 readback.raw`
   （链路只有 `diff.qcow2 + 选定底盘`），然后：
   - 比较 readback 与 source.full 的 SHA-256 和长度；
   - 跑 `qemu-img compare` 交叉确认；
   - 解析 `qemu-img info --output=json` 的 `backing-filename`，
     断言它就是所选底盘的裸文件名且文件在接收目录内。
6. `diff.qcow2` 的 `st_size` 即 HTTP 下载字节数（FileResponse 的
   Content-Length）。与用户上限比较。
7. 仅当四项全部通过且不超限：把差分盘与 `artifact.json`
   （底盘文件名/SHA-256、源/回读 SHA、下载字节、块统计、下载文件名）
   原子替换到 `data/artifacts/last/`。否则不动 last，返回中文原因并落档 meta。

并发：进程内一把锁串行化迁移；每次尝试独立目录；last 指针用临时文件 +
`os.replace` 原子发布。

## 6. HTTP API

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/` | 中文工作台页面 |
| GET | `/api/health` | 健康检查 / QEMU 版本 |
| GET | `/api/bases` | 两份底盘清单（文件名、大小、SHA-256、说明） |
| GET | `/api/state` | 底盘 + 上次成功成品 + 最近尝试历史 |
| POST | `/api/migrations` |  body `{"base_filename": "...", "limit_bytes": <int>}`；返回完整尝试结果（`status`：`success` / `rejected_limit` / `rejected_verify` / `error`） |
| GET | `/api/artifact/last` | 上次成功成品元数据（无则 404） |
| GET | `/download/last` | 下载上次成功的 `diff.qcow2`，`Content-Disposition` 文件名带配套底盘名 |

业务性拒绝（超限/回读不符）HTTP 仍为 200，由 `status` + `reason` 表达；
底盘名非法返回 400，上限非法返回 422，服务内部异常返回 500 并记录错误尝试。

## 7. 随仓样例底盘的 SHA-256（确定性生成）

```
chassis-sample-a.raw  67,108,864 B
  sha256 = 9e4c2f385363470b9ffdd0b3f93159f5e3d5a5d5737292d55b8df83ffac7ea86
  （与 data/source/source-base.raw 完全相同）
chassis-sample-b.raw  67,108,864 B
  sha256 = 11d9940fea8da66e9c612f243cb7465be084758171700a34842a977a9517a313
源盘展开 RAW（source-disk.qcow2 + source-base.raw）的 SHA-256：
  4b050749431a246161bf20e88e8dd875a1accafb4207e0d0f6a48efb566f0a8a
```

页面与 `/api/bases` 始终实时计算/读取这些值；重建夹具后若内容规则不变，
哈希保持一致。

## 8. 实际测试记录（本沙箱内真实执行）

> 本构建环境是 Debian 12 容器，**没有 Docker 二进制/daemon、没有 root/sudo**，
> 因此无法在这里真正执行 `docker compose up`。为完成关键功能验证，我以普通用户
> 从 Debian 官方 pool 下载并解包了与 Dockerfile 同发行版同系列的
> `qemu-utils 7.2+dfsg-7+deb12u18`（含依赖 liburing/libaio/libfdt）到
> `/tmp/qemu-root`，用 wrapper 注入 `LD_LIBRARY_PATH`；Python 侧在
> `/tmp/fvenv` 安装 FastAPI 0.165 / Uvicorn 0.55 后直接运行本仓库代码。

已执行并通过：

1. **夹具生成**：`python scripts/init_fixtures.py` 成功；源链
   `source-disk.qcow2` 为 qcow2 v?、cluster 64 KiB、backing
   `source-base.raw`（相对引用）；四个输入镜像权限 `0444`。
2. **静态检查**：`python -m py_compile app/*.py scripts/*.py` 通过；
   页面内联 JS 抽取后 `node --check` 通过；`docker-compose.yml` 经
   PyYAML 解析通过（单服务 web，端口 8000，`./data:/data`，`DATA_DIR=/data`）。
3. **核心 E2E（对运行中的 uvicorn :8000，`scripts/e2e_check.py`）**：
   **43 项断言全部 PASS**，覆盖：健康检查、页面元素、两份底盘元数据与
   SHA 关系、非法输入 400/422；A/64MiB 成功（851,968 B、8 块、回读 SHA
   与源一致、backing 精确为 A）；**48 MiB 清零块在回读中确为全零而底盘该块
   非零**；A/1B 被 `rejected_limit` 且 last 仍是 A；B/5MiB 被拒（实测
   11,993,088 B > 5 MiB）且 last 仍为 A；把 `/download/last` 下载的 A 成品
   放到**全新临时接收目录**、只配 A 底盘用 qemu-img 独立回读，SHA 等于源；
   B/100MiB 成功并切换 last=B；下载的 B 成品同样在全新目录独立回读一致；
   A/2MiB 成功切回 A；历史含全部 5 次记录与两类拒绝。
4. **首次启动路径**：用空目录 `GSB_DATA_DIR=/tmp/gsb-fresh-data` 再起一个
   :8001 实例，FastAPI lifespan 自动生成整套夹具，对它再跑同一 E2E：
   **43/43 PASS**，哈希与体积和主实例完全一致（确定性）。
5. **浏览器交互（jsdom 24 + Node 22，加载真实页面与真实 API）**：
   自研 harness 模拟渲染、选 B 卡片、点 20 MiB 档位、点生成、等待结果、
   再选 A 填 1 字节生成，共 **20 项断言全部 PASS、无页面运行时错误**：
   两张底盘卡片与短 SHA 渲染、历史 5 行、健康徽标含 QEMU 版本、
   B/20MiB 成功面板显示 B 文件名与 11,993,088 字节和下载按钮、
   last 卡片切换为 B；A/1B 显示超限原因且 last 仍为 B；
   last 下载链接为 `/download/last`。
6. **下载响应头**：`curl -D -` 验证 `200`、
   `content-type: application/octet-stream`、
   `content-disposition: attachment; filename="migration-diff-chassis-sample-b.qcow2"`、
   `content-length: 11993088`，与 API 报告字节数一致，下载文件 SHA 与
   `artifacts/last/diff.qcow2` 相同。

测试后已停止两个临时 uvicorn 进程，清理了 `data/jobs|receive|artifacts|state`
与临时 DATA_DIR（保留 `data/bases`、`data/source` 夹具，共约 77 MB，
`data/` 已被 `.gitignore` 忽略）。

## 9. 已知限制 / 尚未完成

- **未能在本沙箱实际执行 `docker compose up --build`**：环境无 Docker/
  容器运行时且无 root（也无 newuidmap/rootless 条件）。Dockerfile 与
  compose 仅做了 YAML/语法级核对；容器内行为由「同版本 qemu-utils 二进制 +
  同版本 FastAPI/Uvicorn 直接运行」的等价测试覆盖，但镜像构建本身
  （apt/pip 网络层）未在本机跑过。在有 Docker 的主机上应可直接
  `docker compose up --build`；若构建有问题，按第 3 节本地方式可立即跑通。
- 样例数据集是**固定的 64 MiB 确定性夹具**（两份底盘 + 一条源链），
  用于把功能和两种底盘差异演示清楚；引擎本身按通用路径工作
  （换 `data/source` 源链与 `data/bases` 底盘清单即可用于真实镜像，
  块粒度固定 64 KiB 对齐），但没有接入真实大盘/真实模板的自动化测试。
- 迁移请求为**同步执行**并加全局锁；64 MiB 夹具单次约 1–3 秒。
  真实数十/数百 GiB 盘需要改为后台任务 + 进度轮询、分块并发与断点续传，
  当前未做。
- 服务无鉴权/多用户与审计登录，定位为可信内网/演示工作台；
  生产使用应置于反向代理与认证之后。
- 未做真实浏览器截图/可视化回归；前端用 `node --check` 与 jsdom
  交互 harness 验证（harness 放在 /tmp，不属于交付仓库）。
- 按惯例未自行 `git commit`；全部改动目前为工作区未跟踪文件
  （初始提交为空树），需要时可自行提交。

## 10. 设计上的安全/正确性约束

- 源 qcow2、源 RAW、两份样例底盘在夹具生成后均为 `0444`；服务对它们只执行
  `qemu-img info/convert/compare` 与读取哈希，绝不写入。
- 每次尝试的接收目录、作业目录相互隔离；只有通过回读+上限双判定的成品才会
  原子进入 `artifacts/last`；失败尝试只写 `jobs/<id>/meta.json`，
  不触碰上次成品。
- 底盘文件名经 `Path(name).name` 与目录归属校验，拒绝路径穿越。
- 页面所有动态文本经 HTML 转义后插入。
