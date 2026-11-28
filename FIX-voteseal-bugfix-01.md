# 修复说明 · voteseal-bugfix-01

- **缺陷标题**：快照冻结漏写冻结时刻
- **案签**：冻结漏时刻埋雷案
- **类目**：其它垂类行业 · web3 链上治理
- **账户登录**：保持不变

---

## 一、现象

快照被冻结后 `status='frozen'`，但 `frozen_at` 仍为空。由此派生三处后果：

1. 历史时间线无法证明封存时刻，争议时票权对不上。
2. 总览把「无时刻冻结」计入已封存，形成齐套假绿。
3. 双会话抢同一快照冻结时两侧都能写成正式冻结（无锁双成）。

埋雷点：`freeze_snapshot` 分支改 `status` 却跳过 `frozen_at` 赋值，UPDATE 语句直接把 `frozen_at` 写成 `None`。

## 二、正确性口径（当班钉死）

**只走甲路径**：缺冻结时刻则**整笔回滚**，快照正式态**不得**为 `frozen`。

未采用乙路径（冻结意图进影子快照草案），也未做甲乙混用或折中双清。本修只谈冻结缺时刻，
不改动任何其他升级路径的语义。

## 三、修复内容

| 文件 | 改动 |
| --- | --- |
| `backend/snapshots_svc.py` | 冻结时刻取自单一来源；缺时刻整笔回滚；状态与时刻同一事务双写；冻结前做跨表账实校验；争用败方只写争用痕 |
| `backend/locks.py` | 取锁改为原子写入并立即提交，跨会话可见，消除双会话同时进临界区 |
| `backend/db.py` | 审计编号抗并发碰撞，保证争用痕与正式记录可在同毫秒落库 |
| `backend/policies.py` | 新增「正式引用须状态与时刻齐套」闸：`frozen` 但 `frozen_at` 为空禁止正式引用 |
| `backend/proposals_svc.py` | 公示引用快照改走上述齐套闸 |
| `backend/dashboard_svc.py` | 已封存只计「状态 frozen 且时刻非空」；缺时刻单独计数 |
| `backend/history_svc.py` | 时间线新增快照封存条目，携带 `frozen_at` / `sealed` / `integrity` |
| `frontend/js/views/snapshots_view.js` | 增加「冻结时刻」列；缺时刻显式告警，不用色点糊弄 |
| `frontend/js/views/history_view.js` | 快照条目显示「已封存 · 冻结时刻齐套」或「未封存 · 缺冻结时刻」 |
| `frontend/js/views/dashboard_view.js` | 拆出「已封存快照」与「缺时刻冻结」两个计数 |
| `frontend/css/app.css` | 时间线缺时刻节点使用告警色 |

### 回滚口径（写入修复说明，当班钉死）

冻结入口在写入前先取冻结时刻：

- 取得时刻 → 状态与时刻**同一事务**双写，审计记录携带 `frozen_at`。
- 取不到时刻 → `rollback()` 整笔回滚，抛 409，**不写**正式 `frozen`、**不写** `frozen_at`、**不写**正式冻结审计。
- 跨表账实不符（`snapshot_rows` 算力合计 ≠ `total_power`）→ 同样整笔回滚，抛 409。
- 争用未取到锁 → 只写一条 `snapshot.freeze.conflict` 争用痕，状态与时刻零改。

失败路径捕获异常后统一 `rollback()`；`finally` 释放互斥锁。回滚后状态与时刻同票可对：
两者同时停留在冻结前的值。

## 四、并发位：冻结时刻互斥

- 互斥位：`snapshot:<id>`。
- 持有者粒度：`用户名#会话令牌前缀`——同一用户的两个会话不共享同一把锁。
- 胜方：写正式冻结（状态 + 时刻 + 审计）。
- 败方：只留 `snapshot.freeze.conflict` 争用痕，**不得伪造成功**。

争用（锁位落败）与取舍（锁位之后被状态闸拒绝）分开记录，不混为一句。
压测脚本 `scripts/duel_snap_frozen_at.py` 专门制造纯锁争用：胜方持锁等待，
其余会话全部撞锁后才放行，确保败方全部是锁位落败而非状态拒绝。

## 五、复现夹具（先红后修）

三份源码，先见红再改服务：

| 文件 | 盯点 | 修复前 |
| --- | --- | --- |
| `tests/bug_snap_ts_red.py` | 正式 frozen 而冻结时刻为空；缺时刻须整笔回滚；无时刻快照禁止正式引用 | 3 红 |
| `tests/bug_snap_ts_fake.py` | 时间线把无时刻冻结当已封存齐套假绿；总览假绿 | 3 红 |
| `tests/bug_snap_ts_race.py` | 双会话抢「冻结时刻互斥」无锁双成；败方伪造正式 | 2 红 |

修复后 8 项全绿。竞用用例连跑 8 次稳定。

## 六、交班

- **时刻字段**：`power_snapshots.frozen_at`（REAL，可空；正式冻结后必须非空）。
- **回滚证据**：`tests/bug_snap_ts_red.py::test_missing_timestamp_rolls_back_whole_freeze`
  ——注入「时刻不可得」后断言状态仍为 `draft`、`frozen_at` 仍为空、无正式冻结审计、
  且锁已释放、时刻恢复后同一快照仍可正式冻结。
- **快照号与时刻空缺**：历史遗留的 `frozen` 且 `frozen_at IS NULL` 记录记为
  `integrity=missing_frozen_at`，总览计入「缺时刻冻结」，时间线标「未封存」。
  此类记录不做静默补齐，也不冒充已封存；如需处理，按快照号逐笔核对后重走冻结。

## 七、验收

```bash
python -m pytest            # 17 passed
python scripts/duel_snap_frozen_at.py --attempts 8   # OK 冻结时刻互斥
```

五页实地浏览：总览、法定人数、投票快照、时间线、提案。
快照页与时间线页对缺时刻均显式标注，总览拆出缺时刻计数。
