# HandleProof — 世代句柄表的 Lean 形式化证明

本目录用 **Lean 4（v4.36.0，仅 prelude / core tactics，无 Mathlib，可离线构建）**
证明设备代理句柄表的核心安全性：

> **句柄有效性蕴含对象仍属于该世代。**
> 槽位释放并被重新占用后，持有旧世代句柄的客户端必然解析失败，
> 永远不会别名（alias）到新占用者。

## 构建

```bash
lake build        # 全量检查所有定理，零 sorry / admit
lake exe handleproof   # 打印已验证保证的清单
```

## 形式化模型

### 单槽状态机（`HandleProof/Slot.lean`）

```lean
abbrev ObjectId := Nat

structure Handle where
  slot       : Nat
  generation : Nat

inductive SlotState where
  | slotFree     : Nat → SlotState            -- 记住“下一次发放的世代”
  | slotOccupied : Nat → ObjectId → SlotState -- (世代, 对象)
  | slotTomb     : SlotState                  -- 世代字段耗尽，永久退役
```

关键设计：释放一个世代为 `g` 的占用槽时，槽位回到 `slotFree (g+1)`
而不是清零。下次分配只能发放严格更大的世代，因此历史上出现过的世代
永远不会被再次签发——这是杜绝 ABA 的根本机制。世代达到上限时槽位
变为 `slotTomb`，不再参与分配。

### 表级模型（`HandleProof/Table.lean`）

```lean
abbrev Table := List SlotState
```

表是槽状态的有限列表，配上首空闲槽线性搜索（`findFree`）、按下标读写
（`getOption` / `setSlot`）以及 `tableAllocate` / `tableRelease` /
`tableResolve` / `tableValid`。

## 定理与需求的对应关系

### 1. 头条性质：有效性 ⇒ 对象属于该世代

| 定理 | 陈述（要点） |
|---|---|
| `slotResolve_some_iff` | `slotResolve s g = some o ↔ s = slotOccupied g o`：解析成功当且仅当槽位恰以世代 `g` 占用对象 `o` |
| `slotValid_implies_occupied` | 布尔形式的有效性蕴含存在一个属于世代 `g` 的占用对象 |
| `resolve_returns_owning_object` | 解析返回值必定是匹配世代的属主对象 |
| **`tableValid_implies_owner`** | **表级头条定理**：`tableResolve t h = some o` 蕴含 `getOption t h.slot = some s ∧ s = slotOccupied h.generation o` |
| `tableValid_implies_exists` | 同上的布尔/存在形式，直接对应需求原文 |

即：只要句柄 `h` 在表中有效，`h.slot` 处的槽就必须处于
`slotOccupied h.generation o` 状态——对象确实仍属于句柄携带的那个世代。

### 2. 不签发空世代句柄

| 定理 | 陈述 |
|---|---|
| `slotAllocate_generation_positive` | 任何成功分配都产生 `0 < g` 的占用槽 |
| `null_generation_never_resolves` | 世代 0（空句柄）在任何可达槽状态上都解析为 `none` |

### 3. 释放/重用周期的 ABA 防护（旧句柄必过期）

| 定理 | 陈述 |
|---|---|
| `slotRelease_advances_generation` | `g < genMax` 时释放得到 `slotFree (g+1)`，预留且仅预留下一世代 |
| `slotAllocate_keeps_reserved_generation` | 在非全新空闲槽上分配保留预留世代，不会回退 |
| `old_generation_does_not_resolve` | 新占用为世代 `g+1` 时，世代 `g` 的解析结果为 `none` |
| `release_reuse_invalidates_old_handle` | 端到端：释放后再分配，新槽为 `slotOccupied (g+1) o'` **且** 旧句柄解析为 `none` |
| **`table_release_reuse_stale`** | **表级版本**：重用后 `tableResolve t2 ⟨i, g⟩ = none` |

### 4. 表级结构性质

| 定理 | 陈述 |
|---|---|
| `findFree_is_free` / `non_free_not_found` | 空闲搜索返回的下标确实是空闲槽；占用/墓碑槽必被跳过 |
| `getOption_set_same` / `getOption_set_other` | 写入只影响目标下标，其余槽位不变 |
| `allocate_target_was_free` | 新分配的槽在分配前必为空闲（不会双重占用） |
| `allocate_preserves_other_slots` | 分配保持所有非目标槽位不变 |

## 与 Python 实现的一致性

证明中的状态机与 `device_agent/handles.py` 的运行时行为一一对应：

| 证明模型 | 运行时实现 |
|---|---|
| `slotFree next`（保留下一世代） | 释放时 `_gen[slot] = current + 1` 且 `STATUS_FREE` |
| `slotOccupied g o` | `STATUS_OCCUPIED` + `_gen` / `_obj` 数组 |
| `slotTomb` | 世代达到 `GEN_MAX` 后 `STATUS_TOMBSTONED`，槽位退出自由链 |
| `tableResolve` 的 `none`（旧世代） | `StaleHandleError` → HTTP 410 `STALE_HANDLE` |
| `tableResolve` 的 `none`（空槽/墓碑/越界） | `InvalidHandleError` → HTTP 404 `INVALID_HANDLE` |

测试 `tests/test_generation_limit.py`、`tests/test_concurrency.py`、
`tests/test_free_slots.py`、`tests/test_snapshot.py` 在可执行层面覆盖了
同一组性质（世代上限、并发释放、空槽查找、快照恢复）。

## 证明工程说明

- 仅使用 `simp`、`cases`（`Decidable` 分裂）、`rw`、`injection`、`omega`、
  `induction` 等 core 战术，不依赖 Mathlib，适配气隙环境。
- 归纳类型的字段使用位置式参数，并以 `slotFree` / `slotOccupied` 等
  带前缀的构造子名避开 prelude 命名冲突。
- 所有列表访问引理（`getOption_set_same` 等）均基于 prelude 的
  `List.getElem?_set_self` / `List.getElem?_set_ne` 自行组装，未使用
  `sorry`、`admit` 或 `opaque` 占位。
