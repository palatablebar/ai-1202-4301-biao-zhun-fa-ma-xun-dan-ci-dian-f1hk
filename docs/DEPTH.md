# 标准砝码询单词典业务模块与运行约束

领域 AI/ML · 搜索与推荐

## 功能模块

| 序号 | 模块 | 职责 | 实现 | 测试 |
|---|---|---|---|---|
| M1 | 来源登记 | 按来源编号和修订号记录提交，隔离格式异常及同版冲突。 | `src/massmatch/certificate_feed/service.py`、`src/massmatch/certificate_feed/manifest.py` | `tests/test_intake.py` |
| M2 | 在线发布 | 事务提交当前索引、词典与授权指纹。撤回与收紧授权跨回滚保留。 | `src/massmatch/mass_editions/service.py`、`src/massmatch/mass_editions/reconcile.py` | `tests/test_edition.py` |
| M3 | 查询理解 | 按生效窗口解读词典，以原文字符区间提供改写证据。 | `src/massmatch/weight_lexicon/service.py`、`src/massmatch/weight_lexicon/rewrite.py` | `tests/test_query.py` |
| M4 | 多路检索 | 先检验可见范围，再融合文本倒排与第二条检索路径。 | `src/massmatch/bench_lookup/service.py`、`src/massmatch/bench_lookup/postings.py` | `tests/test_recall.py` |
| M5 | 业务裁决 | 把候选裁决为可接受或排除，记录业务依据和必要的数值。 | `src/massmatch/tolerance_gate/service.py`、`src/massmatch/tolerance_gate/gate_rules.py` | `tests/test_policy.py` |
| M6 | 线上事件 | 把停用、授权、观测和预约事件绑定在对象修订与生效时刻上。 | `src/massmatch/certificate_events/service.py`、`src/massmatch/certificate_events/fold.py` | `tests/test_events.py` |
| M7 | 响应记录 | 记载查询序号与裁决，产生可对账的结果及操作证据；同号复核追加归档并做锚定稳定合并。 | `src/massmatch/replacement_slip/service.py`、`src/massmatch/replacement_slip/present.py`、`src/massmatch/replacement_slip/recheck.py` | `tests/test_receipt.py`、`tests/test_recheck_merge.py` |

## 运行约束与回归验证

| 编号 | 边界情形 | 处理 | 实现 | 测试 |
|---|---|---|---|---|
| TRAP-14 | 来源键和修订号一致但内容冲突 | 这组记录隔离并保留行号 | `src/massmatch/certificate_feed/manifest.py` | `tests/test_intake.py::TestIntake::test_conflicting_source_revision` |
| TRAP-23 | 服务到期时刻重复计算 | 按半开区间剔除已过期记录 | `src/massmatch/bench_lookup/contracts.py` | `tests/test_recall.py::TestRecall::test_expiry_is_half_open` |
| TRAP-26 | 两次发布争用在线版号 | 比较当前版号后拒绝过期提交 | `src/massmatch/mass_editions/service.py` | `tests/test_edition.py::TestEdition::test_stale_release_rejected` |
| TRAP-35 | 当前用户整批候选均被屏蔽 | 安全返回空结果和有效计数 | `src/massmatch/bench_lookup/service.py` | `tests/test_recall.py::TestRecall::test_all_masked_returns_empty` |
| TRAP-42 | 较新的观测值提前进入历史请求 | 仍以请求时间过滤特征事件 | `src/massmatch/certificate_events/fold.py` | `tests/test_events.py::TestLiveSignals::test_future_reading_cannot_reach_earlier_lookup` |
| TRAP-43 | 没有正向检索证据 | 返回证据不足，覆盖率为零 | `src/massmatch/replacement_slip/present.py` | `tests/test_receipt.py::TestReceipt::test_empty_result_has_zero_coverage_and_a_named_outcome` |
| TRAP-45 | 兼容字符改变归一化长度 | 改写位置可回到原文字符区间 | `src/massmatch/weight_lexicon/contracts.py` | `tests/test_query.py::TestQuery::test_original_offsets_survive_unicode_expansion` |
| TRAP-50 | 两条召回路径分数级差过大 | 采用秩融合，缩放后排序一致 | `src/massmatch/bench_lookup/postings.py` | `tests/test_recall.py::TestRecall::test_rank_fusion_is_invariant_under_channel_scaling` |
| TRAP-53 | 同批次其余请求有不同长度 | 按请求独立构造和裁决候选 | `src/massmatch/replacement_slip/service.py` | `tests/test_receipt.py::TestReceipt::test_mixed_batch_matches_single_request` |
| TRAP-54 | 词典更新时旧检索条目被复用 | 联动更新各阶段版本与输入指纹 | `src/massmatch/mass_editions/service.py` | `tests/test_receipt.py::TestReceipt::test_revision_invalidates_every_stage_and_returns_from_new_process` |
| TRAP-55 | 目录补进更合适砝码：沿用旧排位漏新件，整单重排打乱旧件次序 | 归档骨架保持旧件相对次序，新合格件按当前裁决位次锚定插入 | `src/massmatch/replacement_slip/recheck.py` | `tests/test_recheck_merge.py::TestRecheckSlip::test_added_better_weights_join_list_and_old_order_is_preserved` |
| TRAP-56 | 换版或回退后同号重试覆盖原归档回执 | 回执台账按 attempt 只追加，attempt=1 原回执永不改写 | `src/massmatch/replacement_slip/service.py`、`src/massmatch/schema.sql` | `tests/test_recheck_merge.py::TestRecheckSlip::test_rollback_then_same_number_retry_keeps_every_archive_attempt` |
| TRAP-57 | 原单砝码停用、撤回或收权后重试仍被放行并占用推荐槽位 | 复核合并前剔除失效旧件，不进合并序列、不占 limit 槽，合格新件补位 | `src/massmatch/replacement_slip/recheck.py` | `tests/test_recheck_merge.py::TestRecheckSlip::test_disabled_archived_weight_is_excluded_and_frees_its_slot`、`test_withdrawn_archived_weight_is_not_released`、`test_authority_revoked_archived_weight_is_masked` |
| TRAP-58 | 目录、事件和询单时点不变时同号重试排位与倒排召回计数漂移 | 无实质变化时合并退化为标准次序，响应与首次签发逐字一致 | `src/massmatch/replacement_slip/service.py` | `tests/test_recheck_merge.py::TestRecheckSlip::test_unchanged_same_number_retry_is_identical_ranking_and_recall_counts` |

变动的完整示例在 `sample_data/certificate-feed.json`。依次执行登记、发布、正常查询、线上事件、退化查询、增量发布及回滚，由 `demo` 在独立台账重放。同号复核的完整场景（补件合并、停用/撤回/收权、换版回退后归档不改写、不变性）由 `tests/test_recheck_merge.py` 覆盖，也可用 `massmatch recheck --input` 或 `POST /api/recheck` 从现有询单入口复现。
