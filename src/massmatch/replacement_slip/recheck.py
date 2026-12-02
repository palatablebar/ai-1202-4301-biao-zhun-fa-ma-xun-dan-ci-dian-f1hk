"""同号复核（recheck）的排位合并。

库管从现有询单入口用同一个请求号复核已签发的单子时，系统会在当前
词典、目录与事件上重跑全链路。直接沿用归档排位只会复核旧槽位，目录
补进的新件永远进不了推荐清单；把整单按当前分数重排又会打乱仍合格旧
件之间已经签发的相对次序。

这里采用“锚定骨架 + 按当前业务位次插入”的稳定合并：

* 归档回执里仍当前合格的旧件，严格保持归档时的相对顺序，作为骨架；
* 原单中停用（block）、撤回（tombstone）、收权（access/audience）
  或已不满足窗口/裁决的旧件先被剔除，不进入合并序列，也不占用
  ``limit`` 推荐槽位；
* 当前新召回且裁决合格的候选，按本轮业务裁决的优劣次序，逐件插入
  到“第一个比它位次更差的骨架旧件”之前；比所有骨架都优的新件落到
  队首，因此更合适的新件不会被旧排位漏掉；
* 合并是当前全部合格候选的一个排列，计数口径（considered /
  eligible / withheld 与倒排各路召回数）仍由检索与裁决阶段给出。

目录、事件与询单时点都不变时，重跑得到的合格次序与归档一致，合并
结果退化为当前标准次序，同号重试的排位与召回计数逐字节保持一致。
"""

from dataclasses import dataclass
from typing import Any, Mapping, Sequence


@dataclass(frozen=True)
class RecheckTrace:
    """一次同号复核相对原归档回执的合并证据。"""

    attempt: int
    archived_edition: int | None
    order: tuple[str, ...]
    carried: tuple[str, ...]
    dropped: tuple[dict[str, Any], ...]
    inserted: tuple[str, ...]
    changed: bool

    def as_dict(self) -> dict[str, Any]:
        return {
            'mode': 'anchor-stable-merge',
            'attempt': self.attempt,
            'archived_edition': self.archived_edition,
            'order': list(self.order),
            'carried': list(self.carried),
            'dropped': list(self.dropped),
            'inserted': list(self.inserted),
            'changed': self.changed,
        }


def merge_keys(archived_keys: Sequence[str], fresh_keys: Sequence[str]):
    """把归档排位与当前合格次序做锚定稳定合并。

    返回 ``(merged, carried, dropped, inserted)``：

    - ``merged``：合并后的全量键序列（是 ``fresh_keys`` 的一个排列）；
    - ``carried``：归档中仍合格的键，保持归档相对顺序；
    - ``dropped``：归档中已不合格的键（保持归档顺序）；
    - ``inserted``：不在归档里、本轮新进入合并序列的键（按合并后顺序）。
    """
    archived = tuple(archived_keys)
    fresh = tuple(fresh_keys)
    merit = {key: index for index, key in enumerate(fresh)}
    archived_set = set(archived)
    fresh_set = set(fresh)

    carried = tuple(key for key in archived if key in merit)
    carried_set = set(carried)
    dropped = tuple(key for key in archived if key not in fresh_set)
    newcomers = tuple(key for key in fresh if key not in archived_set)
    newcomer_set = set(newcomers)

    merged: list[str] = list(carried)
    # newcomers 已按当前业务裁决的优劣次序排列；逐件插入到第一个
    # 位次比它更差的骨架锚点之前。
    for key in newcomers:
        rank = merit[key]
        spot = len(merged)
        for position, anchor in enumerate(merged):
            if anchor in carried_set and merit[anchor] > rank:
                spot = position
                break
        merged.insert(spot, key)

    inserted = tuple(key for key in merged if key in newcomer_set)
    return tuple(merged), carried, dropped, inserted


def drop_reason(key: str, policy, frame, catalog, live) -> str:
    """判定原单旧件在本轮重试中被放行/剔除的具体处置原因。"""
    for decision in getattr(policy, 'withheld', ()):
        if decision.hit.row['key'] == key:
            return decision.reason
    signal = live.states.get(key) if live is not None else None
    if signal is not None:
        if signal.blocked:
            return 'WEIGHT_DISABLED'
        if signal.audience is not None and not frame.actor.permits(signal.audience):
            return 'AUTHORITY_REVOKED'
    row = catalog.rows.get(key) if catalog is not None else None
    if row is None:
        # 增量撤单或回退后保留的持续撤回标记使该键不在当前业务目录中。
        return 'RECORD_WITHDRAWN'
    if row.get('market') != frame.actor.market or not row['opens'] <= frame.at < row['closes']:
        return 'RECORD_OUT_OF_WINDOW'
    audience = row.get('audience') or ()
    if not audience or not frame.actor.permits(audience):
        return 'CATALOG_SCOPE_REVOKED'
    if signal is not None and signal.audience is not None:
        return 'AUTHORITY_REVOKED'
    return 'NO_LONGER_RETRIEVED'


@dataclass(frozen=True)
class RecheckPlan:
    allowed: tuple
    trace: RecheckTrace


def build_plan(archived: Mapping[str, Any], policy, frame, catalog, live, attempt: int) -> RecheckPlan | None:
    """根据归档回执与本轮裁决构造复核合并计划。

    没有归档行（首次签发或原单即为空结果）时返回 ``None``，调用方沿用
    标准渲染路径，保证首次响应契约不变。
    """
    archived_rows = archived.get('rows') or ()
    if not archived_rows:
        return None
    archived_keys = [row['key'] for row in archived_rows]
    fresh_allowed = tuple(policy.allowed)
    fresh_keys = tuple(decision.hit.row['key'] for decision in fresh_allowed)
    decisions = {decision.hit.row['key']: decision for decision in fresh_allowed}

    merged_keys, carried, dropped_keys, inserted = merge_keys(archived_keys, fresh_keys)

    archived_by_key = {row['key']: row for row in archived_rows}
    dropped = tuple(
        {
            'key': key,
            'revision': archived_by_key.get(key, {}).get('revision'),
            'reason': drop_reason(key, policy, frame, catalog, live),
        }
        for key in dropped_keys
    )
    changed = bool(dropped) or merged_keys != fresh_keys
    trace = RecheckTrace(
        attempt=attempt,
        archived_edition=archived.get('edition'),
        order=merged_keys,
        carried=carried,
        dropped=dropped,
        inserted=inserted,
        changed=changed,
    )
    ordered_allowed = tuple(decisions[key] for key in merged_keys)
    return RecheckPlan(allowed=ordered_allowed, trace=trace)


# 语义别名：同一套“归档骨架 + 当前位次插入”的稳定合并。
stable_merge = merge_keys
merge_ranking = merge_keys
recheck_merge = merge_keys
