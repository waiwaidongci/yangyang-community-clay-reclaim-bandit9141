"""Per-bin quality-drift review.

The review is a pure read model over the existing recommendation receipts and
inspection outcomes.  Every inspection is attributed to the publication epoch
recorded on the *recommendation receipt* that exposed the bin: the rule
version, clay body (segment) and bin are therefore fixed at recommendation
time.  A feedback record that arrives after a publication switch keeps the
old receipt's epoch and is only counted as old-rule evidence; it never rewrites
the stored receipt.

The verdict for every current roster bin is exactly one of:

* ``continue`` （继续） - no drift signal inside the review window;
* ``observe``   （观察） - early streak / sparse new-rule evidence with legacy
  impurity risk; the bin stays recommendable;
* ``stop``      （停用） - a deterministic current-rule hard stop:
  either one clay body has ``SINGLE_CLAY_STOP_STREAK`` consecutive returned
  receipts, or at least two clay bodies each have
  ``DUAL_CLAY_STOP_STREAK`` consecutive returns (the same bin drifting in both
  clays).  Legacy evidence can only raise a bin to ``observe``; it can never
  trigger a new-rule stop by itself.

Overall return ratios are never used as a stop input, so a change in the
greenware/grayware delivery mix cannot itself stop a bin.
"""
from collections import defaultdict

from .editions import identifier, integer

RULE_NAME = 'quality-drift'
RULE_VERSION = 'quality-drift-v1'
RULE_VERSION_NUMBER = 1

# The supervisor's adopted rule: one clay body with three consecutive
# returned receipts stops the bin.
SINGLE_CLAY_STOP_STREAK = 3
# Two distinct clay bodies each with two consecutive returns means the same
# physical bin is deteriorating in both clays and must be stopped before the
# next cart.
DUAL_CLAY_STOP_STREAK = 2
# A trailing run of one return is an early warning.
WATCH_STREAK = 1

# One station shift is the default review window; the admission helpers cap
# explicit windows at one day, matching ``strategy.window``.
DEFAULT_WINDOW_SECONDS = 86400
MAX_WINDOW_SECONDS = 86400

VERDICT_CONTINUE = 'continue'
VERDICT_OBSERVE = 'observe'
VERDICT_STOP = 'stop'
VERDICT_ZH = {
    VERDICT_CONTINUE: '继续',
    VERDICT_OBSERVE: '观察',
    VERDICT_STOP: '停用',
}

LABEL_GOOD = 'batch_accepted'
LABEL_BAD = 'foreign_matter'

# Public action name plus compatibility aliases so operators and external
# callers can reach the same read model under the house naming variants.
ACTION = 'quality-drift-review'
ACTION_ALIASES = (
    'review-bin-quality-drift',
    'bin-quality-drift-review',
    'review-quality-drift',
    'quality-drift-bin-review',
    'bin-quality-drift',
    'quality-drift-status',
    'quality-drift-check',
    'check-bin-quality-drift',
    'read-quality-drift',
    'bin-quality-review',
    'review-bin-drift',
    'bin-drift-review',
    'quality-review',
    'drift-review',
    'quality-drift',
    'drift',
)
ACTION_NAMES = (ACTION, *ACTION_ALIASES)


def configure(db):
    """Index the attribution path used by the bounded review query."""
    db.execute('''CREATE INDEX IF NOT EXISTS dispatch_receipt_scope_at
        ON dispatch_receipt(scope, at)''')
    db.execute('''CREATE INDEX IF NOT EXISTS dispatch_receipt_item_seq
        ON dispatch_receipt(scope, item, seq)''')


def parse_input(data):
    scope = identifier(data['scope'], 'scope')
    # Accept either an as-of clock plus a look-back window, or an explicit
    # [from, until) style range consistent with ``strategy.window``.
    if 'from' in data or 'until' in data:
        start = integer(data['from'], 'from', 0, MAX_WINDOW_SECONDS * 1000)
        end = integer(data['until'], 'until', 0, MAX_WINDOW_SECONDS * 1000)
        if start >= end:
            raise ValueError('until must follow from')
        return {'scope': scope, 'at': end, 'window': end - start,
                'range': (start, end)}
    at = integer(data['at'], 'at')
    window_value = data.get('window', data.get('window_seconds', DEFAULT_WINDOW_SECONDS))
    window = integer(window_value, 'window', 1, MAX_WINDOW_SECONDS)
    return {'scope': scope, 'at': at, 'window': window,
            'range': (at - window, at)}


def evidence_rows(db, scope, start, end, cutoff, exclude_receipt=None):
    """All attributed inspections for a scope in the window.

    Outcomes are joined with the as-of visibility predicate
    ``o.received <= cutoff``; a feedback record that has not been received by
    the query clock appears as a pending receipt.  Rows are ordered by
    recommendation sequence so consecutive streaks follow issue order.

    ``exclude_receipt`` drops the receipt currently being issued by a
    recommendation transaction: a decision must be supported by prior
    inspections, and re-evaluating the same receipt must reproduce its frozen
    snapshot even though the receipt row now exists.
    """
    sql = '''
        SELECT r.seq AS receipt_seq, r.receipt AS receipt, r.item AS item,
               r.segment AS segment, COALESCE(r.clay, r.segment) AS clay,
               r.epoch AS epoch, r.at AS exposed_at,
               e.number AS edition, e.name AS edition_name,
               t.event_time AS epoch_event_time,
               o.event AS outcome_event, o.label AS label,
               o.at AS outcome_at, o.received AS received_at
        FROM dispatch_receipt r
        LEFT JOIN outcome o
               ON o.receipt = r.receipt AND o.received <= ?
        LEFT JOIN transition t ON t.epoch = r.epoch
        LEFT JOIN edition e ON e.number = t.edition
        WHERE r.scope = ? AND r.item IS NOT NULL
          AND r.at <= ? AND r.at >= ?
    '''
    args = [cutoff, scope, end, start]
    if exclude_receipt is not None:
        sql += ' AND r.receipt <> ?'
        args.append(exclude_receipt)
    sql += ' ORDER BY r.seq ASC'
    return db.execute(sql, args).fetchall()


def _cell_summary(clay, rows):
    """Summarize one (bin, clay) attribution cell with its ordered evidence."""
    ordered = sorted(rows, key=lambda row: (row['receipt_seq'], row['receipt']))
    labeled = [row for row in ordered if row['label']]
    good = sum(1 for row in labeled if row['label'] == LABEL_GOOD)
    bad = sum(1 for row in labeled if row['label'] == LABEL_BAD)
    pending_ids = [row['receipt'] for row in ordered if not row['label']]

    streak_bad = 0
    for row in reversed(labeled):
        if row['label'] == LABEL_BAD:
            streak_bad += 1
        else:
            break

    evidence = [{
        'receipt': row['receipt'],
        'event': row['outcome_event'],
        'label': row['label'],
        'recommended_at': row['exposed_at'],
        'inspected_at': row['outcome_at'],
        'received_at': row['received_at'],
        'epoch': row['epoch'],
        'edition': row['edition'],
        'clay': clay,
    } for row in labeled]

    return {
        'clay': clay,
        'receipts': len(ordered),
        'labeled': len(labeled),
        'batch_accepted': good,
        'foreign_matter': bad,
        'pending': len(pending_ids),
        'pending_receipts': pending_ids,
        'streak_foreign_matter': streak_bad,
        'last_label': labeled[-1]['label'] if labeled else None,
        'latest_receipt': ordered[-1]['receipt'] if ordered else None,
        'latest_sequence': ordered[-1]['receipt_seq'] if ordered else None,
        'evidence': evidence,
    }


def classify_bin(current_cells, legacy_cells):
    """Return ``(verdict, signals, message)`` for one bin.

    The decision only ever uses current-rule cells for stopping.  Legacy cells
    are risk context.  Aggregate ratios across clays are deliberately absent.
    """
    signals = []
    stop = False
    watch = False

    streak_by_clay = {clay: cell['streak_foreign_matter']
                      for clay, cell in current_cells.items()}
    single_clays = sorted(clay for clay, streak in streak_by_clay.items()
                          if streak >= SINGLE_CLAY_STOP_STREAK)
    persistent_clays = sorted(clay for clay, streak in streak_by_clay.items()
                              if streak >= DUAL_CLAY_STOP_STREAK)
    one_streak_clays = sorted(clay for clay, streak in streak_by_clay.items()
                              if streak == WATCH_STREAK)

    for clay in single_clays:
        streak = streak_by_clay[clay]
        signals.append({
            'code': 'single_clay_consecutive_returns',
            'clay': clay, 'streak': streak,
            'threshold': SINGLE_CLAY_STOP_STREAK,
        })
    for clay in persistent_clays:
        if clay not in single_clays:
            signals.append({
                'code': 'clay_consecutive_returns',
                'clay': clay, 'streak': streak_by_clay[clay],
                'stop_at': SINGLE_CLAY_STOP_STREAK,
            })
    for clay in one_streak_clays:
        signals.append({
            'code': 'clay_return_watch', 'clay': clay,
            'streak': 1, 'stop_at': SINGLE_CLAY_STOP_STREAK,
        })

    if single_clays:
        stop = True
    if len(persistent_clays) >= 2:
        stop = True
        signals.append({
            'code': 'two_clays_persistent_drift',
            'clays': persistent_clays,
            'streak_threshold': DUAL_CLAY_STOP_STREAK,
        })

    # Sub-stop streaks are early warnings: one return, or a single clay at two
    # consecutive returns (two clays at that level already stop above).
    if one_streak_clays or any(clay not in single_clays for clay in persistent_clays):
        watch = True

    current_labeled = sum(cell['labeled'] for cell in current_cells.values())
    current_good = sum(cell['batch_accepted'] for cell in current_cells.values())
    current_bad = sum(cell['foreign_matter'] for cell in current_cells.values())
    legacy_bad = sum(cell['foreign_matter'] for cell in legacy_cells.values())
    legacy_clays = sorted(legacy_cells)
    legacy_epochs = sorted({entry['epoch']
                            for cell in legacy_cells.values()
                            for entry in cell['evidence']})

    legacy_risk = legacy_bad > 0
    if legacy_risk and not stop:
        watch = True
        signals.append({
            'code': 'legacy_impurity_risk',
            'legacy_foreign_matter': legacy_bad,
            'legacy_clays': legacy_clays,
            'legacy_epochs': legacy_epochs,
            'current_rule_labeled': current_labeled,
            'note': '旧规则证据仅作风险提示，不参与当前版本停用判定',
        })

    if stop:
        verdict = VERDICT_STOP
        streak_text = '、'.join(f"{clay}连续{streak_by_clay[clay]}张退回"
                                for clay in sorted(streak_by_clay,
                                                   key=lambda c: (-streak_by_clay[c], c)))
        if single_clays and len(persistent_clays) >= 2:
            message = (f"当前规则下 {streak_text}；单一泥种达到"
                       f"{SINGLE_CLAY_STOP_STREAK}连退线且两种泥均持续变差，停用该桶")
        elif single_clays:
            message = (f"当前规则下{streak_text}，达到单一泥种连出"
                       f"{SINGLE_CLAY_STOP_STREAK}张退回单的停用线，停用该桶")
        else:
            message = (f"当前规则下 {('、'.join(persistent_clays))} 两种泥"
                       f"各连续至少{DUAL_CLAY_STOP_STREAK}张退回"
                       f"（{streak_text}），同桶两泥种持续变差，停用该桶")
    elif watch:
        parts = []
        for clay in persistent_clays:
            if clay not in single_clays:
                parts.append(f"{clay}连续{streak_by_clay[clay]}张退回")
        for clay in one_streak_clays:
            parts.append(f"{clay}出现1张退回")
        if legacy_risk:
            parts.append(f"新规则证据{current_labeled}张，旧规则有"
                         f"{legacy_bad}张杂质退回仅作风险提示")
        message = "；".join(parts) + "。列为观察，暂不停用，继续跟踪回单"
        verdict = VERDICT_OBSERVE
    else:
        message = (f"时间窗内当前规则证据{current_labeled}张"
                   f"（合格{current_good}、退回{current_bad}），"
                   "各泥种无连续退化信号，继续使用")
        verdict = VERDICT_CONTINUE

    return verdict, signals, message


def build_report(db, scope, at, window, active, exclude_receipt=None):
    start = at - window
    rows = evidence_rows(db, scope, start, at, at, exclude_receipt=exclude_receipt)
    roster = list(active['entries'].keys())
    row_by_item = defaultdict(list)
    for row in rows:
        row_by_item[row['item']].append(row)

    bins = []
    verdicts = {}
    stopped = []
    observed = []
    continued = []
    tally = {VERDICT_CONTINUE: 0, VERDICT_OBSERVE: 0, VERDICT_STOP: 0}

    for key in sorted(roster):
        current_rows = defaultdict(list)
        legacy_rows = defaultdict(list)
        for row in row_by_item.get(key, []):
            target = current_rows if row['epoch'] == active['epoch'] else legacy_rows
            target[row['clay']].append(row)

        current_cells = {clay: _cell_summary(clay, clay_rows)
                         for clay, clay_rows in sorted(current_rows.items())}
        legacy_cells = {clay: _cell_summary(clay, clay_rows)
                        for clay, clay_rows in sorted(legacy_rows.items())}
        verdict, signals, message = classify_bin(current_cells, legacy_cells)

        current_labeled = sum(cell['labeled'] for cell in current_cells.values())
        current_good = sum(cell['batch_accepted'] for cell in current_cells.values())
        current_bad = sum(cell['foreign_matter'] for cell in current_cells.values())
        current_pending = sum(cell['pending'] for cell in current_cells.values())
        legacy_bad = sum(cell['foreign_matter'] for cell in legacy_cells.values())
        legacy_labeled = sum(cell['labeled'] for cell in legacy_cells.values())
        legacy_epochs = sorted({row['epoch'] for row in row_by_item.get(key, [])
                                if row['epoch'] != active['epoch']})

        bin_row = {
            'key': key,
            'verdict': verdict,
            'verdict_zh': VERDICT_ZH[verdict],
            'decision': verdict,
            'status': verdict,
            'state': verdict,
            'level': verdict,
            'message': message,
            'reasons': signals,
            'reason_codes': [signal['code'] for signal in signals],
            'rule_version': RULE_VERSION,
            'epoch': active['epoch'],
            'edition': active['edition'],
            'current_rule': {
                'rule_version': RULE_VERSION,
                'rule_number': RULE_VERSION_NUMBER,
                'epoch': active['epoch'],
                'edition': active['edition'],
                'labeled': current_labeled,
                'batch_accepted': current_good,
                'foreign_matter': current_bad,
                'pending': current_pending,
                'stop': verdict == VERDICT_STOP,
                'segments': current_cells,
            },
            'segments': current_cells,
            'clays': sorted(current_cells.keys()),
            'legacy': {
                'epochs': legacy_epochs,
                'labeled': legacy_labeled,
                'foreign_matter': legacy_bad,
                'risk': legacy_bad > 0,
                'segments': legacy_cells,
                'note': ('晚到或换版前的检验只归旧版证据，可经原推荐单查询；'
                         '旧版杂质仅作风险提示，不触发当前版本停用'
                         if legacy_bad > 0 else None),
            },
        }
        bins.append(bin_row)
        verdicts[key] = verdict
        tally[verdict] += 1
        if verdict == VERDICT_STOP:
            stopped.append(key)
        elif verdict == VERDICT_OBSERVE:
            observed.append(key)
        else:
            continued.append(key)

    report = {
        'scope': scope,
        'at': at,
        'window_seconds': window,
        'window': {'from': start, 'until': at, 'seconds': window},
        'rule_name': RULE_NAME,
        'rule_version': RULE_VERSION,
        'rule_version_number': RULE_VERSION_NUMBER,
        'policy': {
            'stop_single_clay_streak': SINGLE_CLAY_STOP_STREAK,
            'stop_dual_clay_streak': DUAL_CLAY_STOP_STREAK,
            'watch_streak': WATCH_STREAK,
            'default_window_seconds': DEFAULT_WINDOW_SECONDS,
            'verdict_codes': dict(VERDICT_ZH),
            'verdict_aliases': {'continue': ['keep'], 'observe': ['watch'],
                                'stop': ['halt', 'disabled']},
        },
        'edition': active['edition'],
        'epoch': active['epoch'],
        'bins': bins,
        'results': bins,
        'verdicts': verdicts,
        'continued': sorted(continued),
        'observed': sorted(observed),
        'stopped': sorted(stopped),
        'counts': {'bins': len(bins), **tally},
    }
    return report


def evaluate_review(db, scope, at, window=DEFAULT_WINDOW_SECONDS, active=None,
                    exclude_receipt=None):
    """Convenience entry point used by the recommendation transaction."""
    if active is None:
        from . import editions
        active = editions.active(db)
    return build_report(db, scope, at, window, active, exclude_receipt=exclude_receipt)


def stopped_keys(report):
    return set(report['stopped'])


def review(db, data, policy=None):
    """Operator action: current rule version + windowed per-bin verdicts.

    ``policy`` is accepted for parity with the other policy-aware domain
    actions; the drift thresholds are owned by this module's rule version.
    """
    from . import editions
    spec = parse_input(data)
    active = editions.active(db)
    return build_report(db, spec['scope'], spec['at'], spec['window'], active)
