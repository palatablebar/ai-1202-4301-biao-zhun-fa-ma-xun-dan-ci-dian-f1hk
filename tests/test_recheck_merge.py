"""同号复核（recheck）的回归验证。

对应业务约束：

* 库管从现有询单入口用同一请求号复核已签发单子，拿到当前可替换清单；
* 目录补进更合适的砝码时，新件必须进入清单，仍合格旧件保持归档相对次序；
* 换版或回退后同号重试只追加复核记录，不改写原归档回执；
* 原单砝码停用、撤回、收权后重试不放行，也不占用推荐槽位；
* 目录、事件、询单时点不变时，同号重试的排位与倒排召回计数逐字一致。
"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from massmatch.replacement_slip.recheck import merge_keys
from massmatch.replacement_slip.service import stored
from massmatch.http_api import dispatch
from tests import Workspace


AT = 1796176800
REPO_ROOT = Path(__file__).resolve().parents[1]


def weight(key, error_mg, *, grade='F1', material='inox', revision=1, label=None,
           audience=('reader', 'reviewer'), cert_end=1796205600, group='bench',
           tags=('不锈钢砝码',)):
    """构造一条通过来源登记校验、对 normal 查询合格的 10g 不锈钢砝码。

    error_mg 为 |bias| + uncertainty，决定裁决裕量（0.2 - error）与旧件位次。
    """
    return {
        'key': key,
        'revision': revision,
        'label': label or f'{grade}级10克{key}',
        'body': '砝码 10克，证书列示修正量和扩展不确定度。工作面为抛光不锈钢。',
        'market': 'station',
        'group': group,
        'opens': 1796173200,
        'closes': 1796300000,
        'audience': list(audience),
        'tags': list(tags),
        'fields': {
            'bias_mg': 0.0,
            'cert_end': cert_end,
            'grade': grade,
            'material': material,
            'nominal_mg': 10000,
            'uncertainty_mg': error_mg,
        },
    }


def inquiry(request, *, limit=6, at=AT):
    return {
        'at': at,
        'request': request,
        'query': '配 镜面码',
        'facts': {
            'nominal_g': '10',
            'grade': 'F2',
            'max_error_mg': 0.2,
            'materials': ['inox', 'brass'],
        },
        'limit': limit,
    }


class TestStableMergePure(Workspace):
    def test_new_best_inserted_ahead_while_old_relative_order_holds(self):
        merged, carried, dropped, inserted = merge_keys(
            ['old-c', 'old-b', 'old-a'],
            ['new-d', 'old-c', 'new-e', 'old-b', 'old-a'])
        self.assertEqual(list(merged), ['new-d', 'old-c', 'new-e', 'old-b', 'old-a'])
        self.assertEqual(carried, ('old-c', 'old-b', 'old-a'))
        self.assertEqual(dropped, ())
        self.assertEqual(inserted, ('new-d', 'new-e'))
        old = [key for key in merged if key.startswith('old-')]
        self.assertEqual(old, ['old-c', 'old-b', 'old-a'])

    def test_dead_anchor_is_removed_and_never_slotted(self):
        merged, carried, dropped, inserted = merge_keys(
            ['dead', 'keep1', 'keep2'], ['keep1', 'keep2', 'wait'])
        self.assertEqual(list(merged), ['keep1', 'keep2', 'wait'])
        self.assertEqual(dropped, ('dead',))
        self.assertEqual(carried, ('keep1', 'keep2'))
        self.assertEqual(inserted, ('wait',))
        self.assertNotIn('dead', merged)

    def test_unchanged_world_merge_is_the_standard_order(self):
        archived = ['a', 'b']
        fresh = ['a', 'b', 'c']  # c 原本在 limit 之外
        merged, _, _, _ = merge_keys(archived, fresh)
        self.assertEqual(tuple(merged), tuple(fresh))

    def test_archive_order_is_a_hard_partial_order_even_when_merit_crosses(self):
        # 当前位次中 old-a 优于 old-z，但归档骨架次序是 z 在 a 前；
        # 合并不得重排旧件，新的最优件 new-n 插到队首。
        merged, carried, _, _ = merge_keys(['old-z', 'old-a'],
                                           ['new-n', 'old-a', 'old-z'])
        self.assertEqual(carried, ('old-z', 'old-a'))
        self.assertEqual([k for k in merged if k.startswith('old-')], ['old-z', 'old-a'])
        self.assertEqual(list(merged), ['new-n', 'old-z', 'old-a'])
        self.assertEqual(merged[0], 'new-n')


class TestRecheckSlip(Workspace):
    def release_rows(self, rows, batch, *, expected=0, at=AT + 50):
        staged = self.desk.stage({'batch': batch, 'rows': rows})
        return self.desk.release({'expected': expected, 'batch': batch,
                                  'aliases': self.case['aliases'], 'at': at})

    def install_three_old_weights(self, batch='recheck-old'):
        # 裁决裕量：c(0.12) > b(0.10) > a(0.08)，首次签发次序为 c,b,a。
        rows = [weight('rc-old-a', 0.12),
                weight('rc-old-b', 0.10),
                weight('rc-old-c', 0.08)]
        self.release_rows(rows, batch)
        return rows

    def owner(self):
        return ':'.join((self.reader.market, self.reader.role, self.reader.name))

    def test_added_better_weights_join_list_and_old_order_is_preserved(self):
        self.install_three_old_weights()
        payload = inquiry('rc-merge')
        first = self.desk.lookup(payload, self.reader)
        self.assertEqual([row['key'] for row in first['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])

        additions = [weight('rc-new-d', 0.03, label='F1级10克新增优件'),
                     weight('rc-new-e', 0.09, label='F1级10克新增中件')]
        self.release_rows(additions, 'recheck-additions', expected=1, at=AT + 100)

        retry = self.desk.lookup(payload, self.reader)
        keys = [row['key'] for row in retry['rows']]
        # 当前业务位次：d(裕量.17) > c(.12) > e(.11) > b(.10) > a(.08)；
        # 合并把新件插入骨架，旧件 c,b,a 的归档相对次序不变。
        self.assertEqual(keys, ['rc-new-d', 'rc-old-c', 'rc-new-e', 'rc-old-b', 'rc-old-a'])
        old_positions = [keys.index(k) for k in ('rc-old-c', 'rc-old-b', 'rc-old-a')]
        self.assertEqual(old_positions, sorted(old_positions))
        self.assertEqual(retry['versions']['receipt'], 2)

        history = self.desk.receipt_history('rc-merge', self.reader)
        self.assertEqual([item['attempt'] for item in history], [1, 2])
        trace = history[1]['trace']
        self.assertEqual(trace['carried'], ['rc-old-c', 'rc-old-b', 'rc-old-a'])
        self.assertEqual(trace['inserted'], ['rc-new-d', 'rc-new-e'])
        self.assertEqual(trace['dropped'], [])
        self.assertEqual(trace['order'], keys)
        self.assertEqual(trace['archived_edition'], 1)

        # 原归档回执仍是 edition 1 的首次签发，未被同号重试改写。
        original = self.desk.archived_receipt('rc-merge', self.reader)
        self.assertEqual(original['edition'], 1)
        self.assertEqual([row['key'] for row in original['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])
        self.assertEqual(history[0]['response'], original)
        with self.desk.store.transaction() as conn:
            current = stored(conn, self.owner(), 'rc-merge')
        self.assertEqual(current['edition'], 2)
        self.assertEqual([row['key'] for row in current['result']['rows']], keys)

    def test_unchanged_same_number_retry_is_identical_ranking_and_recall_counts(self):
        self.install_three_old_weights()
        payload = inquiry('rc-stable', limit=6)
        first = self.desk.lookup(payload, self.reader)
        again = self.desk.lookup(payload, self.reader)

        self.assertEqual(again, first)
        self.assertEqual([row['key'] for row in again['rows']],
                         [row['key'] for row in first['rows']])
        self.assertEqual(again['metrics'], first['metrics'])
        self.assertEqual(again['retrieval_paths'], first['retrieval_paths'])
        self.assertEqual(again['query'], first['query'])

        history = self.desk.receipt_history('rc-stable', self.reader)
        self.assertEqual(len(history), 2)
        self.assertFalse(history[1]['trace']['changed'])
        self.assertEqual(self.desk.archived_receipt('rc-stable', self.reader), first)

    def test_disabled_archived_weight_is_excluded_and_frees_its_slot(self):
        rows = [weight('rc-blocked', 0.05),
                weight('rc-keep1', 0.09),
                weight('rc-keep2', 0.10),
                weight('rc-wait', 0.11)]
        self.release_rows(rows, 'recheck-slots')
        payload = inquiry('rc-slots', limit=3)
        first = self.desk.lookup(payload, self.reader)
        self.assertEqual([row['key'] for row in first['rows']],
                         ['rc-blocked', 'rc-keep1', 'rc-keep2'])

        self.desk.update({'event': 'block-rc-slots', 'kind': 'block',
                          'target': 'rc-blocked', 'revision': 1,
                          'at': AT + 10, 'data': {}})

        retry = self.desk.lookup(payload, self.reader)
        keys = [row['key'] for row in retry['rows']]
        self.assertEqual(keys, ['rc-keep1', 'rc-keep2', 'rc-wait'])
        self.assertNotIn('rc-blocked', keys)
        self.assertEqual(retry['metrics']['rendered'], 3)
        self.assertEqual(retry['metrics']['eligible'], 3)
        self.assertEqual(retry['metrics']['considered'], 3)
        self.assertTrue(retry['recheck']['changed'])

        trace = self.desk.receipt_history('rc-slots', self.reader)[1]['trace']
        self.assertEqual(trace['dropped'],
                         [{'key': 'rc-blocked', 'revision': 1, 'reason': 'WEIGHT_DISABLED'}])
        self.assertEqual(trace['carried'], ['rc-keep1', 'rc-keep2'])
        self.assertEqual(trace['inserted'], ['rc-wait'])

        # 归档回执保留当时已签发的排位（停用件仍在原单首位）。
        original = self.desk.archived_receipt('rc-slots', self.reader)
        self.assertEqual(original['rows'][0]['key'], 'rc-blocked')
        self.assertEqual(original['edition'], 1)

        # 运营对账在追加复核台账后仍自洽。
        traffic = self.desk.inspect()['traffic']
        self.assertEqual(traffic['recent_receipts'], 1)
        self.assertEqual(traffic['archived_receipts'], 2)
        self.assertEqual(traffic['recheck_attempts'], 1)
        self.assertEqual(traffic['by_edition'], {'1': 1})

    def test_withdrawn_archived_weight_is_not_released(self):
        rows = [weight('rc-withdrawn', 0.05),
                weight('rc-keep1', 0.09),
                weight('rc-keep2', 0.10),
                weight('rc-wait', 0.11)]
        self.release_rows(rows, 'recheck-withdraw-base')
        payload = inquiry('rc-withdraw', limit=3)
        first = self.desk.lookup(payload, self.reader)
        self.assertEqual(first['rows'][0]['key'], 'rc-withdrawn')

        self.release_rows([{'key': 'rc-withdrawn', 'revision': 2, 'withdraw': True}],
                          'recheck-withdraw-delta', expected=1, at=AT + 120)

        retry = self.desk.lookup(payload, self.reader)
        keys = [row['key'] for row in retry['rows']]
        self.assertEqual(keys, ['rc-keep1', 'rc-keep2', 'rc-wait'])
        self.assertNotIn('rc-withdrawn', keys)
        trace = self.desk.receipt_history('rc-withdraw', self.reader)[1]['trace']
        self.assertEqual(trace['dropped'],
                         [{'key': 'rc-withdrawn', 'revision': 1, 'reason': 'RECORD_WITHDRAWN'}])
        self.assertEqual(self.desk.archived_receipt('rc-withdraw', self.reader)['rows'][0]['key'],
                         'rc-withdrawn')

    def test_authority_revoked_archived_weight_is_masked(self):
        rows = [weight('rc-access', 0.05, audience=('reader', 'reviewer')),
                weight('rc-keep1', 0.09),
                weight('rc-keep2', 0.10)]
        self.release_rows(rows, 'recheck-access-base')
        payload = inquiry('rc-access', limit=3)
        first = self.desk.lookup(payload, self.reader)
        self.assertEqual(first['rows'][0]['key'], 'rc-access')

        self.desk.update({'event': 'access-narrow-rc', 'kind': 'access',
                          'target': 'rc-access', 'revision': 1,
                          'at': AT + 10, 'data': {'roles': ['reviewer']}})

        retry = self.desk.lookup(payload, self.reader)
        keys = [row['key'] for row in retry['rows']]
        self.assertNotIn('rc-access', keys)
        self.assertEqual(keys, ['rc-keep1', 'rc-keep2'])
        trace = self.desk.receipt_history('rc-access', self.reader)[1]['trace']
        self.assertEqual(trace['dropped'][0]['key'], 'rc-access')
        self.assertEqual(trace['dropped'][0]['reason'], 'AUTHORITY_REVOKED')
        self.assertEqual(self.desk.archived_receipt('rc-access', self.reader)['rows'][0]['key'],
                         'rc-access')

    def test_rollback_then_same_number_retry_keeps_every_archive_attempt(self):
        self.install_three_old_weights()
        payload = inquiry('rc-rollback')
        first = self.desk.lookup(payload, self.reader)
        self.assertEqual([r['key'] for r in first['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])

        self.release_rows([weight('rc-new-d', 0.03), weight('rc-new-e', 0.09)],
                          'recheck-rb-add', expected=1, at=AT + 100)
        updated = self.desk.lookup(payload, self.reader)
        self.assertEqual(updated['versions']['receipt'], 2)
        self.assertEqual([r['key'] for r in updated['rows']],
                         ['rc-new-d', 'rc-old-c', 'rc-new-e', 'rc-old-b', 'rc-old-a'])

        recovery = self.desk.restore({'expected': 2, 'target': 1, 'at': AT + 220})
        self.assertEqual(recovery['edition'], 3)

        restored_retry = self.desk.lookup(payload, self.reader)
        self.assertEqual(restored_retry['versions']['receipt'], 3)
        self.assertEqual([r['key'] for r in restored_retry['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])
        trace3 = self.desk.receipt_history('rc-rollback', self.reader)[2]['trace']
        self.assertEqual({item['key'] for item in trace3['dropped']},
                         {'rc-new-d', 'rc-new-e'})
        self.assertTrue(all(item['reason'] == 'RECORD_WITHDRAWN' for item in trace3['dropped']))
        self.assertEqual(trace3['carried'], ['rc-old-c', 'rc-old-b', 'rc-old-a'])

        history = self.desk.receipt_history('rc-rollback', self.reader)
        self.assertEqual([item['attempt'] for item in history], [1, 2, 3])
        self.assertEqual(history[0]['edition'], 1)
        self.assertEqual([r['key'] for r in history[0]['response']['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])
        self.assertEqual(history[1]['edition'], 2)
        self.assertEqual(history[1]['response']['rows'][0]['key'], 'rc-new-d')
        self.assertEqual(history[2]['edition'], 3)
        # 原归档回执对象与首次返回完全一致，未被换版/回退重试改写。
        self.assertEqual(self.desk.archived_receipt('rc-rollback', self.reader), first)

    def test_recheck_http_entry_uses_same_inquiry_contract(self):
        self.install_three_old_weights()
        status, answer = dispatch(self.desk, 'POST', '/api/recheck', inquiry('rc-http'))
        self.assertEqual(status, 200)
        self.assertEqual(answer['status'], 'matched')
        self.assertEqual([row['key'] for row in answer['rows']],
                         ['rc-old-c', 'rc-old-b', 'rc-old-a'])
        status, routes = dispatch(self.desk, 'GET', '/routes')
        self.assertEqual(status, 200)
        self.assertIn('POST /api/recheck', routes['reads'])

    def test_cli_recheck_command_replays_same_number(self):
        with tempfile.TemporaryDirectory(prefix='rc-cli-') as folder:
            db = Path(folder) / 'cli.sqlite3'
            env = {**os.environ, 'PYTHONPATH': str(REPO_ROOT / 'src'),
                   'PYTHONDONTWRITEBYTECODE': '1'}
            bootstrap = subprocess.run(
                [sys.executable, '-m', 'massmatch', '--db', str(db), 'bootstrap'],
                cwd=REPO_ROOT, env=env, capture_output=True, text=True, check=True)
            self.assertIn('initial-shipment', bootstrap.stdout)
            request = json.dumps(self.case['normal'])
            first = subprocess.run(
                [sys.executable, '-m', 'massmatch', '--db', str(db),
                 'match-weights', '--input', '-'],
                cwd=REPO_ROOT, env=env, input=request, capture_output=True, text=True, check=True)
            retry = subprocess.run(
                [sys.executable, '-m', 'massmatch', '--db', str(db),
                 'recheck', '--input', '-'],
                cwd=REPO_ROOT, env=env, input=request, capture_output=True, text=True, check=True)
            first_doc = json.loads(first.stdout)
            retry_doc = json.loads(retry.stdout)
            self.assertEqual(retry_doc, first_doc)
            self.assertEqual([row['key'] for row in retry_doc['rows']], ['desk-a'])
