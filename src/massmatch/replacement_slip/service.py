from collections import Counter
from dataclasses import dataclass
from dataclasses import replace
from time import time

from .present import render
from .recheck import build_plan as build_recheck_plan
from .recheck import merge_keys as stable_merge
from ..primitives import Problem, decode, fingerprint, stable


@dataclass(frozen=True)
class Receipt:
    edition: int
    settings_stamp: str
    signal_head: int
    request: str
    response: dict

    def summary(self):
        return {
            'edition': self.edition,
            'settings_stamp': self.settings_stamp,
            'signal_head': self.signal_head,
            'request': self.request,
            **self.response,
        }


def stored(connection, owner, request):
    trace = connection.execute('''SELECT edition,signal_head,question,input_stamp,response FROM served_requests
        WHERE owner=:owner AND request_id=:request''',{'owner':owner,'request':request}).fetchone()
    if trace:
        out = dict(trace)
        out['result'] = decode(out.pop('response'))
        return out
    return None


def guard(connection, owner, request, message):
    current = fingerprint(message)
    note = stored(connection,owner,request)
    if not note or note['input_stamp'] == current:
        return note,current
    raise Problem('REQUEST_ID_CONFLICT','request',409)


def next_attempt(connection, owner, request):
    row = connection.execute('''SELECT COALESCE(MAX(attempt),0) AS last
        FROM served_receipts WHERE owner=? AND request_id=?''',(owner,request)).fetchone()
    return int(row['last']) + 1


def receipt_history(connection, owner, request):
    """Return every archived receipt attempt for one identity/request number."""
    rows = connection.execute('''SELECT attempt,edition,signal_head,question,response,trace,written_at
        FROM served_receipts WHERE owner=? AND request_id=? ORDER BY attempt''',(owner,request)).fetchall()
    history = []
    for row in rows:
        item = dict(row)
        item['response'] = decode(item.pop('response'))
        item['trace'] = decode(item['trace']) if item.get('trace') else None
        history.append(item)
    return history


def archived_receipt(connection, owner, request):
    """The original issued receipt (attempt 1), never rewritten by retries."""
    row = connection.execute('''SELECT response FROM served_receipts
        WHERE owner=? AND request_id=? AND attempt=1''',(owner,request)).fetchone()
    return decode(row['response']) if row else None


def latest_trace(connection, owner, request):
    row = connection.execute('''SELECT trace FROM served_receipts
        WHERE owner=? AND request_id=? ORDER BY attempt DESC LIMIT 1''',(owner,request)).fetchone()
    return decode(row['trace']) if row and row['trace'] else None


def issue(connection, original, owner, stamp, frame, terms, retrieval, policy, catalog=None, live=None):
    archived = original['result'] if original is not None else None
    attempt = 1 if original is None else next_attempt(connection, owner, frame.request)
    plan = None
    effective_policy = policy
    if archived is not None:
        plan = build_recheck_plan(archived, policy, frame, catalog, live, attempt)
        if plan is not None and plan.trace.changed:
            # 仅在合并确实改变排位/构成时才用合并次序替换裁决次序；
            # 状态不变的同号重试退化为标准次序，响应与首次签发逐字一致。
            effective_policy = replace(policy, allowed=plan.allowed)

    response = render(frame,terms,retrieval,effective_policy).summary()
    trace_document = plan.trace.as_dict() if plan is not None else None
    # 合并证据随每次复核追加归档；只有合并实际改变排位/构成时才把
    # recheck 注记放进响应，保证状态不变的同号重试与首次响应逐字一致。
    trace_text = stable(trace_document) if trace_document is not None else None
    if trace_document is not None and plan.trace.changed:
        response['recheck'] = trace_document
    response_text = stable(response)

    if original is None:
        connection.execute('''INSERT INTO served_requests(owner,request_id,input_stamp,edition,signal_head,question,response)
            VALUES (?,?,?,?,?,?,?)''',(owner,frame.request,stamp,policy.edition,policy.signal_head,terms.original,response_text))
    else:
        # served_requests 只保存该请求号的最新当前回执，供幂等守卫与运营
        # 对账使用；不可变归档在 served_receipts 中逐次追加。
        connection.execute('UPDATE served_requests SET edition=?,signal_head=?,question=?,response=? WHERE owner=? AND request_id=?',
                           (terms.edition,policy.signal_head,terms.original,response_text,owner,frame.request))
    connection.execute('''INSERT INTO served_receipts
            (owner,request_id,attempt,input_stamp,edition,signal_head,question,response,trace,written_at)
        VALUES (?,?,?,?,?,?,?,?,?,?)''',
        (owner,frame.request,attempt,stamp,terms.edition,policy.signal_head,terms.original,
         response_text,trace_text,int(time())))
    return response


def previous(connection, actor, follows):
    if follows:
        entry = connection.execute('SELECT question,edition FROM served_requests WHERE request_id=? AND owner=?',(follows,actor)).fetchone()
        if entry:
            return dict(entry)
    return None


def reconcile(connection, capacity=150):
    recent = connection.execute("SELECT response FROM served_requests ORDER BY rowid DESC LIMIT ?",(capacity,))
    receipts = tuple(decode(row[0]) for row in recent)
    reasons = Counter()
    for receipt in receipts:
        counts = receipt['metrics']
        if counts['considered'] != counts['eligible'] + counts['withheld']:
            raise RuntimeError('stored disposition does not reconcile')
        reasons.update(receipt['filters'])
    ledger = connection.execute('''SELECT COUNT(*) AS total,
        SUM(CASE WHEN attempt>1 THEN 1 ELSE 0 END) AS rechecks FROM served_receipts''').fetchone()
    return {'recent_receipts':len(receipts),'outcomes':dict(Counter(r['status'] for r in receipts)),
            'by_edition':dict(Counter(str(r['edition']) for r in receipts)),
            'observed_signal_head':max((r['signal_head'] for r in receipts),default=0),
            'uncovered':sum(not r['metrics']['query_coverage'] for r in receipts),
            'reason_totals':dict(reasons),'certificate_freshness':inspect_certificates(receipts),
            'archived_receipts':int(ledger['total'] or 0),'recheck_attempts':int(ledger['rechecks'] or 0)}


def inspect_certificates(recent):
    from decimal import Decimal

    marks, expiry, denied = {}, {}, 0
    for verdict in recent:
        denied += verdict['filters'].get('TOLERANCE_UNPROVEN', 0)
        for replacement in verdict['rows']:
            proof = replacement['details']
            group = str(proof['nominal_mg']) + '/' + proof['certified_grade']
            bound = Decimal(proof['upper_error_mg'])
            marks[group] = min(marks.get(group, bound), bound)
            certificate = replacement['key']
            expires = proof['certificate_valid_until']
            expiry[certificate] = min(expiry.get(certificate, expires), expires)
    return {'best_uncertainty_by_mass_grade': {key: str(limit) for key,limit in sorted(marks.items())},
            'certificates_by_expiry': sorted(expiry.items(), key=lambda item: (item[1],item[0])),
            'tolerance_rejections': denied}
