# 事务演练功能交付说明

## 一、需求与实现对照

| 需求 | 实现 |
|---|---|
| 老师从节点回看页开一场选课事务演练 | 回看页新增「从此节点开事务演练」按钮；`POST /api/branches/<bid>/drills/<seq>` 复制该节点快照为独立练习库 `data/practice/<演练id>.sqlite3` |
| A、B 各用一个真实 SQLite 连接访问同一个练习库，起点取自该节点 | `app/drill.py` 的 `DrillSession` 持有两个独立 `sqlite3.connect` 连接，均指向练习库文件；起点来自节点快照（backup API 一致性复制） |
| A 开事务后逐条执行 INSERT/UPDATE/DELETE，再提交或回滚 | A 用 `BEGIN IMMEDIATE` 开写事务，`a_execute` 逐条执行，`COMMIT`/`ROLLBACK` 显式结束；语句级约束错误只回滚该语句、事务保持开启 |
| B 可单条 SELECT，也可在读事务里反复查 | B 支持自动提交单条 SELECT 与 `BEGIN`/`COMMIT` 读事务；另提供「一键查看选课名单」 |
| A 未提交时 B 查到提交前名单 | WAL 快照隔离：未提交内容对其他连接不可见（测试 `test_uncommitted_write_invisible_to_b`） |
| A 已提交，B 在原读事务里仍看到第一次查询的名单，结束后重查才看到新名单 | WAL 读事务持快照（测试 `test_read_transaction_keeps_snapshot_after_commit_then_refresh`） |
| A 回滚后，B 结束读事务再查看到最后提交的名单 | 测试 `test_rollback_then_fresh_read_sees_last_committed_roster` |
| 老师可切回原分支续写，再回演练继续，练习改动只入练习库 | 练习库与分支工作库是不同文件；测试 `test_practice_changes_never_touch_origin_branch` 验证双向互不影响 |
| 点结束即释放练习库 | `finish_drill` 关闭连接并删除 `.sqlite3/-wal/-shm`，元数据与操作记录保留 |
| 用原卷重启后，已提交的分支步骤可回看、续写 | 分支快照本就落盘；测试 `test_committed_branch_steps_reviewable_after_restart` |
| 未结束的演练可恢复当时进度，也可提示已中断并从原节点重开 | 启动时 `_recover_drills` 把 active 演练标记中断；工作台提供「恢复进度」（重开连接，已提交保留、未提交已被 SQLite 回滚）与「从原节点重开」（重新复制起点快照） |
| Docker Compose 启动网页 | 沿用既有 `docker-compose.yml`（命名卷 sqldemo-data 挂 `/data`，gunicorn 单 worker 多线程）；演练库在卷内，重启不丢 |

## 二、改动文件清单

- 新增 `app/drill.py`：`DrillSession`（A/B 两个长连接、会话锁、事务与查询动作）。
- 新增 `app/templates/drills.html`、`app/templates/drill.html`、`app/static/drill.js`：
  演练列表、工作台（A/B 双面板、练习库最新已提交状态、动作时间线、中断恢复弹窗）。
- 新增 `tests/test_drill.py`：13 个端到端测试。
- 修改 `app/constants.py`：`PRACTICE_DIR` 目录常量。
- 修改 `app/database.py`：`connect(cross_thread=...)` 支持跨线程长连接；
  新增 `validate_writer_sql` / `validate_reader_sql` / `run_select`；
  授权器改为统一返回 `SQLITE_DENY` 并在执行处包装成受控 `SQLError`
  （解决 sqlite3 把授权器回调内 Python 异常重包成原生 DatabaseError 的问题）。
- 修改 `app/store.py`：新增 `drills`、`drill_actions` 两张元数据表，
  演练创建/恢复/重开/结束、A/B 动作落账、启动中断恢复、`shutdown()`、工作台聚合。
- 修改 `app/app.py`：14 个演练 API + 2 个页面路由 + `dt` 时间过滤器。
- 修改 `app/templates/base.html`、`review.html`、`stats.html`、`app/static/style.css`：
  导航入口、开演练弹窗、DRILL 统计行与样式。
- 修改 `README.md`：新增第六节（事务演练）并更新测试/目录/限制说明。

## 三、实测结果

### 3.1 自动化测试（本机 Python 3.11 + Flask 3.1.3）

```
$ python3 -m pytest tests/ -q
......................             （22 passed）
```

- 基线 9 个测试全部保持通过（授权器改造未破坏既有安全边界）。
- 演练 13 个测试覆盖：练习库独立性、未提交不可见、读事务快照冻结、
  提交后刷新、回滚语义、语句失败后续写、A/B 角色边界、练习库不污染原分支、
  结束释放文件、重启中断/恢复/重开、练习库缺失降级、非法 JSON 字段受控报错、
  完整交错课堂脚本。
- 交付过程中额外修复：授权器回调异常被 sqlite3 重包成原生 DatabaseError 的问题
  （统一 DENY + 执行处包装）；JSON 字段非字符串时 `.strip()` 导致 500 的健壮性问题
  （入口统一类型收敛，非法输入返回 400）。

### 3.2 gunicorn（Docker CMD 同款启动方式）HTTP 实测

`gunicorn --workers 1 --threads 4 run:app` 下用真实 HTTP 请求验证：

- 交错读写脚本（`/tmp/iso_check/http_check.sh`）：
  未提交时 B 看到 9 行 → A 提交后读事务内仍 9 行 → 结束读事务后 10 行 →
  回滚后回到 10 行 → 结束演练后 `practice/` 目录清空，全部断言通过。
- 未提交时强杀进程再启动：演练被标记中断、未提交行（S004/C03）确认已回滚、
  已提交行（S003/C01）保留；「恢复进度」后可继续提交新行；
  「从原节点重开」后练习库回到起点 9 行；结束并再次重启后记录仍可回看（15 条动作）。
- 并发压测：8 线程对同一场演练混发 40 个请求（A 写/B 查/状态查询），
  无 500，仅 4 个预期内的主键冲突 400，事务状态保持一致（会话锁生效）。
- 隔离语义预研脚本 `/tmp/iso_check/check.py`：5 个场景断言全部通过。

## 四、待补项 / 已知限制

1. 本机无 Docker 守护进程，镜像未实际构建；compose 字段与 gunicorn 启动路径已校验，
   首次 `docker compose up --build` 需在有 Docker 的机器上复跑一次。
2. 演练长连接存于进程内存，部署必须保持单 worker（已写入 Dockerfile 注释与 README）；
   多 worker 横向扩展需另行设计（外部连接代理或每请求短事务）。
3. 无鉴权（沿用基线定位：课堂内网工具）。
4. 动作时间线中的查询结果随元数据落盘，超大结果（接近 500 行上限）会增加
   meta.sqlite3 体积；当前课堂规模无影响，后续可加压缩/只存摘要。
