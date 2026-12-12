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

# Mass recordings may arrive in whole grams (schemas 1/2, ``*_g`` fields) or in
# tenths of a gram (schema 3 / ``*_dg`` fields / an explicit deci-gram unit
# marker).  Everything is normalized to grams before the conservation check and
# ranking so the same physical readings produce identical conclusions, ranks
# and selections regardless of the recording unit.
DECI_GRAM_MARKERS = frozenset({
    'dg', 'deci', 'decigram', 'decigrams', 'decigramgram',
    '0.1g', '0.1gram', 'tenthgram', 'tenthsgram', 'tenths_of_a_gram'.replace('_', ''),
})


def _unit_is_deci_gram(data):
    for key in ('mass_unit', 'weight_unit', 'unit', 'reading_unit', 'scale_unit'):
        value = data.get(key)
        if isinstance(value, str):
            normalized = unicodedata.normalize('NFKC', value).strip().casefold()
            normalized = ''.join(ch for ch in normalized if not ch.isspace() and ch not in '_-')
            if normalized in DECI_GRAM_MARKERS:
                return True
        elif type(value) in (int, float) and not isinstance(value, bool) and value in (10, 0.1):
            # Numeric scale markers: readings are expressed in tenths of a gram
            # (raw count is 10x grams, or the raw-to-gram factor is 0.1).
            return True
    return any(isinstance(key, str) and key.endswith('_dg') for key in data)


def _deci_to_grams(raw):
    # Whole-decigram readings that came from whole-gram originals stay integers,
    # keeping downstream JSON values and scores exactly unit-invariant.
    if raw % 10 == 0:
        return raw // 10
    return raw / 10


def _mass_reading(data, gram_key, deci_key, gram_max, minimum, deci_mode):
    if deci_key in data:
        raw = integer(data[deci_key], deci_key, minimum, gram_max * 10)
        return _deci_to_grams(raw)
    raw = integer(data[gram_key], gram_key, minimum, gram_max * 10 if deci_mode else gram_max)
    return _deci_to_grams(raw) if deci_mode else raw


def option(data):
    return {**key_and_label(data), 'clays': identifiers(data['clays'], 'clays'),
            'area': identifier(data['area'], 'area'), 'capacity': integer_field(data, 'capacity_g', 20000, 1),
            'priority': integer_field(data, 'open_priority', 30)}


def observation(schema, data):
    if schema not in (1, 2, 3):
        raise ValueError('Unsupported scale controller version')
    deci_mode = schema == 3 or _unit_is_deci_gram(data)
    # Schema 1 carries gross/tare only and derives net; schemas 2/3 carry
    # explicit net and rejected (impurity) mass.  Schema 3 is the deci-gram
    # protocol and accepts either ``*_dg`` fields or unit-scaled ``*_g`` ones.
    total = _mass_reading(data, 'gross_g', 'gross_dg', 60000, 1, deci_mode)
    empty = _mass_reading(data, 'tare_g', 'tare_dg', 40000, 0, deci_mode)
    if schema == 1 and not deci_mode:
        waste = 0
        net = total - empty
    else:
        waste = _mass_reading(data, 'rejected_g', 'rejected_dg', 20000, 0, deci_mode) \
            if ('rejected_g' in data or 'rejected_dg' in data) else 0
        net = _mass_reading(data, 'net_g', 'net_dg', 20000, 0, deci_mode) \
            if ('net_g' in data or 'net_dg' in data) else total - empty
    return {'gross': total, 'tare': empty, 'waste': waste,
            'net': net, 'trips': integer_field(data, 'route_count', 10000),
            'mass_unit': 'dg' if deci_mode else 'g'}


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


def select(active, ask, sources, history, bucket, blocked=None):
    output = []
    blocked = set(blocked or ())
    for key, row in active['entries'].items():
        if key in blocked:
            # The quality-drift review issued a hard stop; the next cart must
            # never be routed to this bin.
            continue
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
