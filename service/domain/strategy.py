"""Decision inputs, operator previews, and the service-specific policy."""
import unicodedata
from math import sqrt
from .editions import identifier, identifiers, integer, switch


def text(value, label, limit=120):
    if not isinstance(value, str):
        raise ValueError(f'{label} must be text')
    clean = ' '.join(unicodedata.normalize('NFKC', value).strip().casefold().split())
    if not 1 <= len(clean) <= limit:
        raise ValueError(f'{label} must contain 1–{limit} characters')
    return clean


def integer_field(record, key, maximum, minimum=0):
    return integer(record[key], key, minimum, maximum)


def window(data):
    start = integer_field(data, 'from', 86400)
    end = integer_field(data, 'until', 86400)
    if start >= end:
        raise ValueError('until must follow from')
    return start, end


def settings(data):
    return {'holdout_bp': integer(data.get('holdout_bp', 0), 'holdout_bp', 0, 10000),
            'min_sample': integer(data.get('min_sample', 3), 'min_sample', 1, 500),
            'budget': integer(data.get('budget', 180), 'budget', 1, 3600),
            'scope_floor': integer(data.get('scope_floor', 2), 'scope_floor', 1, 30)}


def assignment_key(request):
    ctx = request['input']
    return request['scope'] + ':' + ctx.get('subject', request['receipt'])


def segment(request):
    return request['segment']


def lease(request, assignment, current):
    return None


def choice(key, score, reason, **details):
    return {'key': key, 'score': round(score, 5), 'reason': reason, **details}


def score_order(options):
    return sorted(options, key=lambda row: (-row['score'], row['key']))


def key_and_label(data):
    return {'key': identifier(data['key'], 'key'), 'label': text(data['label'], 'label')}


def preview(data):
    """Compare inputs without recording real exposures or traffic leases."""
    context_values = context(data['context'])
    options = data['entries']
    if not isinstance(options, list) or not 1 <= len(options) <= 40:
        raise ValueError('entries must contain 1–40 candidate objects')
    candidates, observation_states = {}, {}
    for item in options:
        if not isinstance(item, dict):
            raise ValueError('Each entry must be an object')
        normalized = option(item)
        key = normalized['key']
        if key in candidates:
            raise ValueError('Candidate key is duplicated')
        candidates[key] = normalized
        proposed = item.get('frame')
        if proposed is None:
            observation_states[key] = {'state': 'missing', 'values': {}}
            continue
        if not isinstance(proposed, dict) or not isinstance(proposed.get('payload'), dict):
            raise ValueError('A frame needs a schema version and payload')
        schema = integer(proposed['schema'], 'schema', 1, 99)
        try:
            values = observation(schema, proposed['payload'])
        except (KeyError, TypeError, ValueError):
            observation_states[key] = {'state': 'invalid', 'values': {}}
        else:
            observation_states[key] = {'state': 'fresh', 'values': values, 'schema': schema}
    baseline = identifier(data['baseline'], 'baseline')
    if baseline not in candidates:
        raise ValueError('baseline must identify a candidate')
    config = {'settings': settings(data), 'baseline': baseline, 'entries': candidates}
    order = select(config, context_values, observation_states, {}, integer(data.get('bucket', 0), 'bucket', 0, 9999))
    return {'results': order, 'missing': sorted(set(candidates) - {item['key'] for item in order}),
            'states': {key: frame['state'] for key, frame in observation_states.items()}}


LABELS = ('batch_accepted', 'foreign_matter')
WINDOW = 720
SHADOW = False
ACTIONS = dict(stage='stage-clay-reclaim-bins', publish='activate-reclaim-bins', bind='bind-scale-controller',
               observe='import-clay-weighing', decide='recommend-reclaim-bin', feedback='record-clay-inspection')


def option(data):
    return {**key_and_label(data), 'clays': identifiers(data['clays'], 'clays'),
            'area': identifier(data['area'], 'area'), 'capacity': integer_field(data, 'capacity_g', 20000, 1),
            'priority': integer_field(data, 'open_priority', 30)}


def observation(schema, data):
    if schema not in (1, 2):
        raise ValueError('Unsupported scale controller version')
    total = integer_field(data, 'gross_g', 60000, 1)
    empty = integer_field(data, 'tare_g', 40000)
    waste = integer_field(data, 'rejected_g', 20000) if schema == 2 else 0
    return {'gross': total, 'tare': empty, 'waste': waste,
            'net': integer_field(data, 'net_g', 20000) if schema == 2 else total - empty,
            'trips': integer_field(data, 'route_count', 10000)}


def context(data):
    return {'segment': identifier(data['kiln_area'], 'kiln_area'), 'clay': identifier(data['clay_body'], 'clay_body'),
            'weight': integer_field(data, 'weight_g', 20000, 1), 'travel': integer_field(data, 'max_reject_g', 20000)}


def invariant(row, frame, query):
    if frame['state'] != 'fresh':
        return ['scale_missing']
    values = frame['values']
    if values['net'] < 0 or abs(values['gross'] - values['tare'] - values['net'] - values['waste']) > 5:
        return ['tared_clay_mass_balance']
    if values['net'] > row['capacity']:
        return ['net_exceeds_bin_limit']
    return []


def select(active, ask, sources, history, bucket):
    output = []
    for key, row in active['entries'].items():
        feed = sources[key]
        if row['area'] != ask['segment'] or ask['clay'] not in row['clays'] or invariant(row, feed, ask):
            continue
        value = feed['values']
        free = row['capacity'] - value['net']
        counts = history.get(key, {}).get('all', {})
        failures = counts.get('foreign_matter', 0)
        good = counts.get('batch_accepted', 0)
        if free < ask['weight'] or value['waste'] > ask['travel'] or failures and failures >= good:
            continue
        quality = (good + 3) / (good + failures + 4)
        explore = row['priority'] / sqrt(1 + value['trips'] + good + failures) if bucket < active['settings']['holdout_bp'] else 0
        output.append(choice(key, 40 * quality + free / 2000 + explore, 'explore_clean_bin' if explore else 'reclaim_safely',
                             free_g=free, clean_prior=round(quality, 5), trip_count=value['trips'],
                             capacity_after_intake=free - ask['weight'],
                             contamination_headroom=ask['travel'] - value['waste'], observations=good + failures))
    return score_order(output)
