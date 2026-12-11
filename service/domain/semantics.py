"""Rewrite studio fault terms against phase, temperature, and atmosphere clauses."""
from collections import defaultdict
from decimal import Decimal
from fractions import Fraction
import unicodedata

INVARIANT = 'kiln_rewrite_regions_do_not_prescribe_conflicting_actions'
PHASES = ('heat', 'soak', 'cool')
GASES = ('oxidation', 'reduction', 'any')


def scope(data):
    return data['scope']


def lexeme(value):
    from .intake import text
    raw = unicodedata.normalize('NFKC', text(value, 'fault term', 75)).casefold()
    terms = raw.replace('-', ' ').split()
    if not 1 <= len(terms) <= 5 or any(not token.isalpha() for token in terms):
        raise ValueError('fault term must contain 1–5 words')
    return ' '.join(terms)


def phase(value):
    if value not in PHASES:
        raise ValueError('phase must be heat, soak or cool')
    return value


def temperature(value, unit):
    from .intake import text
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        raw = str(value)
    else:
        raw = text(value, 'temperature', 10)
    if not raw.isascii() or not raw.replace('.', '', 1).isdigit():
        raise ValueError('temperature must be a positive decimal label')
    measured = Fraction(Decimal(raw))
    if unit == 'F':
        measured = (measured - 32) * Fraction(5, 9)
    elif unit != 'C':
        raise ValueError('temperature unit must be C or F')
    if not 0 <= measured <= 1550:
        raise ValueError('converted temperature outside the recording scale')
    return measured


def clean(data):
    from .intake import identifier, text
    atmosphere = data.get('atmosphere', 'any')
    if atmosphere not in GASES:
        raise ValueError('unknown firing atmosphere')
    first = temperature(data.get('first_c'), 'C')
    last = temperature(data.get('last_c'), 'C')
    if first >= last:
        raise ValueError('thermal interval is reversed or empty')
    return {'scope': identifier(data.get('scope'), 'kiln family'), 'term': lexeme(data.get('term')),
            'phase': phase(data.get('phase')), 'atmosphere': atmosphere, 'first_c': str(first), 'last_c': str(last),
            'meaning': identifier(data.get('meaning'), 'canonical defect'), 'action': identifier(data.get('action'), 'review action'),
            'reference': text(data.get('reference'), 'studio reference')}


def query(data):
    from .intake import identifier
    state = data.get('phase')
    atmosphere = data.get('atmosphere')
    if atmosphere is not None and atmosphere not in GASES[:-1]:
        raise ValueError('supply a specific observed atmosphere or omit it')
    return {'scope': identifier(data.get('scope'), 'kiln family'), 'term': lexeme(data.get('term')),
            'phase': phase(state) if state is not None else None, 'atmosphere': atmosphere,
            'temp': temperature(data['temperature'], data.get('unit', 'C')) if data.get('temperature') is not None else None}


def _hits(rows, term, phase, observed, atmosphere):
    direct = [row for row in rows if row['term'] == term and row['phase'] == phase]
    hits = [row for row in direct if (observed is None or Fraction(row['first_c']) <= observed < Fraction(row['last_c']))
            and row['atmosphere'] in ('any', atmosphere)]
    return direct, hits


def interpret(direct, hits):
    """Turn the clauses that survive one fully-specified firing context into a reading."""
    meanings = sorted({(row['meaning'], row['action']) for row in hits})
    if not hits:
        return {'outcome': 'outside_temperature_or_atmosphere' if direct else 'kiln_term_unknown',
                'meaning': None, 'action': None, 'alternatives': []}
    if len(meanings) == 1:
        meaning, action = meanings[0]
        return {'outcome': 'fault_rewrite_confirmed', 'meaning': meaning, 'action': action,
                'alternatives': [f'{meaning}/{action}']}
    return {'outcome': 'conflicting_fault_rewrites', 'meaning': None, 'action': None,
            'alternatives': [f'{meaning}/{action}' for meaning, action in meanings]}


def reading_key(reading):
    """Identity used to group tickets that would be read the same way.

    Both 'outside the recorded range' and 'unknown term' mean no action was found, so they
    form one reading on an identification sheet.
    """
    if reading['outcome'] == 'fault_rewrite_confirmed':
        return ('action', reading['meaning'], reading['action'])
    if reading['outcome'] == 'conflicting_fault_rewrites':
        return ('multiple', tuple(reading.get('alternatives', ())))
    return ('no_action',)


def reading_kind(outcome):
    if outcome == 'fault_rewrite_confirmed':
        return 'action'
    if outcome == 'conflicting_fault_rewrites':
        return 'multiple'
    return 'no_action'


def ticket_reading(rows, term, ticket):
    """Resolve one candidate kiln ticket (temperature, phase and atmosphere are all known)."""
    observed = ticket.get('temp', ticket.get('temperature_c'))
    if observed is None:
        raise ValueError('ticket needs a temperature')
    if not isinstance(observed, Fraction):
        observed = Fraction(observed)
    direct, hits = _hits(rows, term, ticket['phase'], observed, ticket['atmosphere'])
    return interpret(direct, hits)


def _contexts(q):
    phases = (q['phase'],) if q['phase'] is not None else PHASES
    gases = (q['atmosphere'],) if q['atmosphere'] is not None else GASES[:-1]
    return [(state, gas) for state in phases for gas in gases]


def search(rows, q):
    observed = q['temp']
    contexts, union, seen, any_direct, active = [], [], set(), False, set()
    for firing_phase, atmosphere in _contexts(q):
        direct, hits = _hits(rows, q['term'], firing_phase, observed, atmosphere)
        any_direct = any_direct or bool(direct)
        if hits:
            active.add(firing_phase)
        contexts.append({'phase': firing_phase, 'atmosphere': atmosphere, **interpret(direct, hits)})
        for row in hits:
            if row['id'] not in seen:
                seen.add(row['id'])
                union.append(row)
    keys = [reading_key(item) for item in contexts]
    by_phase = {}
    for item in contexts:
        if item['phase'] in active:
            by_phase.setdefault(item['phase'], []).append(reading_key(item))
    phase_differs = len({tuple(sorted(value)) for value in by_phase.values()}) > 1
    atmosphere_differs = any(len(set(value)) > 1 for value in by_phase.values())

    if not union:
        state = 'outside_temperature_or_atmosphere' if any_direct else 'kiln_term_unknown'
    elif len(set(keys)) == 1:
        state = contexts[0]['outcome']
        if state == 'conflicting_fault_rewrites' and observed is None:
            state = 'firing_context_needed'
    elif q['phase'] is None and phase_differs:
        state = 'phase_context_needed'
    elif q['atmosphere'] is None and atmosphere_differs:
        state = 'firing_context_needed'
    elif observed is None:
        state = 'firing_context_needed'
    else:
        state = 'conflicting_fault_rewrites'

    groups = {}
    for item in contexts:
        key = reading_key(item)
        group = groups.setdefault(key, {'outcome': item['outcome'], 'meaning': item['meaning'],
                                        'action': item['action'], 'alternatives': item['alternatives'],
                                        'contexts': [], 'count': 0})
        group['contexts'].append({'phase': item['phase'], 'atmosphere': item['atmosphere']})
        group['count'] += 1
    interpretations = sorted(groups.values(),
                             key=lambda item: (-item['count'], item['outcome'], item['alternatives']))
    return {'outcome': state, 'matches': union, 'phases': sorted({row['phase'] for row in union}),
            'normalized_term': q['term'], 'temperature_c': str(observed) if observed is not None else None,
            'interpretations': interpretations, 'ticket_count': len(contexts)}


def diagnose(rows):
    clauses = defaultdict(list)
    for row in rows:
        clauses[row['term'], row['phase']].append(row)
    problems, checked = [], 0
    for (term, state), entries in sorted(clauses.items()):
        for gas in GASES[:-1]:
            selected = [row for row in entries if row['atmosphere'] in ('any', gas)]
            boundaries = sorted({Fraction(row[key]) for row in selected for key in ('first_c', 'last_c')})
            for first, last in zip(boundaries, boundaries[1:]):
                live = [row for row in selected if Fraction(row['first_c']) <= first < Fraction(row['last_c'])]
                if not live:
                    continue
                checked += 1
                alternatives = sorted({f"{row['meaning']}/{row['action']}" for row in live})
                if len(alternatives) > 1:
                    problems.append({'location': f'{term}/{state}/{gas}/{first}', 'term': term, 'phase': state,
                                     'atmosphere': gas, 'from_c': str(first), 'until_c': str(last), 'alternatives': alternatives,
                                     'ids': [row['id'] for row in live], 'suspected_cause': 'overlapping_rewrite_clauses'})
    return checked, problems


def phase_vocabulary(db, data):
    from .projection import generation, view
    criteria = query(data)
    version = generation(db, data.get('generation'))
    entries = [row for row in view(db, version, criteria['scope']) if row['term'] == criteria['term']]
    grouped = defaultdict(list)
    for row in entries:
        grouped[row['phase']].append({'range_c': [row['first_c'], row['last_c']], 'atmosphere': row['atmosphere'],
                                      'canonical': row['meaning'], 'id': row['id']})
    return {'generation': version, 'term': criteria['term'], 'clauses': dict(sorted(grouped.items()))}


def thermo_clause_preview(db, data):
    from .projection import generation, view
    q = query(data)
    version = generation(db, data.get('generation'))
    rows = view(db, version, q['scope'])
    if q['temp'] is None:
        raise ValueError('supply temperature to compare firing context')
    alternatives = []
    for firing_phase in PHASES:
        for atmosphere in GASES[:-1]:
            observed = search(rows, dict(q, phase=firing_phase, atmosphere=atmosphere))
            identifiers = sorted({(value['meaning'], value['action']) for value in observed['matches']})
            if identifiers:
                alternatives.append({'phase': firing_phase, 'atmosphere': atmosphere, 'status': observed['outcome'],
                                     'readings': [{'fault': meaning, 'review_action': step} for meaning, step in identifiers]})
    return {'generation': version, 'temperature_c': str(q['temp']), 'readings_by_context': alternatives}
