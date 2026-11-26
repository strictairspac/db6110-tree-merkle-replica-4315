# 青徊园护·行道树副本点验

巡养终端回网后先比较整段摘要，仅展开存在差异的树号区间。签核后选定副侧记录生成核查单，现场点验通过即整单写回本片区巡养主账。

## 业务流程

1. 巡护交班
2. 双侧养护快照
3. 分段点验
4. 补录核查单
5. 现场补录（点验、整单写回、撤销）

共享主键边界的稀疏 Merkle 树，按区间展开缺行、孤立行和不同版本。

青徊园护的 12 人组用离线终端记录行道树养护。人工点验需要下载两份全量清单，逆序导出会干扰简单文本比较，终端记录较旧时也很难区分业务冲突与滞后修订。上游为主账和同一截止时点的终端快照，下游为负责补录和人工追查的核对员。

08:40 导出 ST-XH-1124 的主侧 48 条、终端 48 条；08:43 核对截止时点；08:45 设置每叶 16 个树号；08:47 比较根与分支摘要；08:50 定位 1234、1259、1260、1281；08:55 人工确认同代冲突；09:00 下载补录核查单；09:15 重跑仅顺序不同的东城对照。

每个叶区间由固定键域推导，输入顺序不影响摘要。叶以按树号排序的规范 JSON 计算 SHA-256，两个子摘要带类型前缀合并为父摘要。只对摘要不同的叶逐键比较。构树会读完双方输入，比较摘要的计数仅表示已建树后的递归比对开销。演练使用同一应用中提供的两份快照，MySQL 保存记录与证据，不连真实主从，也不自动修复终端数据。

## 启动

```sh
cp -n .env.example .env
docker compose config --quiet
docker compose up -d --build --wait
```

打开 <http://localhost:18311>。OpenAPI 在 <http://localhost:19311/docs>，数据库映射到本机 17811。所有暴露端口只绑定回环地址。Compose 启动 frontend、backend、worker、db、redis，各自通过健康探针检查。数据库、Redis 和共享产物目录各有命名卷；任务状态及导出内容以数据库中的证据为准。

首次启动时幂等载入演示数据。手动载入可运行 `docker compose exec -T backend python -m scripts.seed_demo`。常规停止可用 `docker compose down`。验收环境清理才加 `-v`，它会删除本项目的数据卷。

## 角色与交接

演示账号共用口令 `Demo-DbWorkbench-2026`。

| 登录名 | 角色 | 可执行操作 |
|---|---|---|
| operator | 资料操作员 | 登记业务资料、设置「每个叶区间包含的树号数（1–65536）」、提交、查看和下载结果、整单写回主账、整单撤销、批量运行入账 |
| reviewer | 业务复核员 | 查看执行证据、签署单次复核并选定补录树号生成核查单、现场点验与点验修正、下载交接单 |
| viewer | 只读观察员 | 查看资料、执行结果、核查单、主账流水及审计，下载证据 |

选用「ST-XH-1124 / 西河片区」对应的演示资料，保存一份复演资料，再以默认参数 16 提交。worker 保存结果摘要、业务明细和 SHA-256。复核员登录后在「补录核查单」勾选要补录的副侧树号并签署，系统在同一事务生成核查单。随后在「现场补录」逐树点验，由操作员整单写回。

### 现场补录规则

- **整单原子**：一张核查单要么整单入账、要么整单不入账，不存在半张单。
- **点验后改动即暂缓**：入账前先逐树点验；点验之后任一行被修正（哪怕改回原样）都粘滞为脏，整单暂缓、主账不写，重新整单点验后才可入账。
- **细粒度树锁**：按 (片区, 树号) 排序加锁。两张单树号不重叠时互不等候、都能入账；树号重叠时串行，两单都不丢写。
- **断线重试不重复**：入账请求带 `Idempotency-Key`，同键重试直接取回首次回执，主账与流水只写一次。
- **撤销边界**：只恢复本单写过的树（新增的删除、覆盖的按入账前像恢复）；若本单写过的任一棵树事后被别的单据动过，整单不退。
- **三类运行结果**：待入账（含暂缓）、已入账、已撤销。已撤销单不物理删除，旧单照样查，主账与流水长期留痕。

## 开发说明

| 部分 | 实现 |
|---|---|
| 前端 | 原生 HTML、CSS、JavaScript ES Modules、Nginx |
| 后端 | Python 3.11、FastAPI、SQLAlchemy、JWT |
| 数据库 | MySQL 8.0 |
| 后台执行 | Redis 通知、数据库持久任务队列和行锁、Python worker |

从 `backend/src/domain/scenario.py` 修改业务入口和演示口径，运行 `docker compose up -d --build --wait` 查看变更。数据库表结构在 `backend/src/models` 和 `backend/migrations`，输入模型在 `backend/src/schemas`。业务页和请求接口在 `frontend/src/pages`、`frontend/src/api`。资料、执行、复核三个工作流实体各有独立表和 API；场景输入及结果保留在所属资料和批次中。

角色枚举在 `backend/src/constants/roles.py`、`frontend/src/constants/roles.js`，用于服务端访问控制、账号初始化、前端导航与签署。批次状态在 `backend/src/constants/job_state.py`、`frontend/src/constants/states.js`，核查单状态在 `backend/src/constants/backfill_state.py`，用于队列、状态 API、状态标记与轮询。登记、提交、完成、签署、建单、点验、修正、入账、撤销和批量运行事件写入审计表。

现场补录的纯业务规则在 `backend/src/domain/backfill.py`（建单、点验、改动粘滞、整单暂缓、撤销冲突）与 `backend/src/domain/posting.py`（树锁、幂等、整单写回、撤销编排），不依赖数据库与 HTTP。持久化在 `backend/src/models/backfill.py` 的六张表：核查单、核查单明细、片区主账、主账流水、树锁、幂等回执，由 `migrations/v002_backfill.py` 追加建表。测试在 `backend/tests`：领域与并发用内存存储，HTTP 链路用内存 SQLite（`DATABASE_URL=sqlite+pysqlite:///:memory:` 时 `resources` 自动启用静态连接池），运行 `python -m unittest discover -s backend/tests`。

`COMPOSE_PROJECT_NAME` 设置栈名，`FRONTEND_PORT`、`BACKEND_PORT`、`DB_PORT` 设置端口。通过 `DB_PASSWORD`、`JWT_SECRET`、`DEMO_PASSWORD` 配置本地凭据。设置 `SEED_DEMO=false` 可关闭演示数据载入，此时数据库初始没有演示账号。数据库密码调整后，已有数据卷需在数据库内同步修改用户密码。

## 验收范围

比较同一截止时点的两组快照。差异交接单由下游人员处理。 当前界面用 JSON 编辑业务资料，以 JSON 下载证据。过程和截图保存在批次的 [验收记录](../../test-artifacts/gb-6110/TESTING.md)。

[MIT License](LICENSE)
