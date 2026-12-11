"""Open identification sheets for untagged samples, plan checks, and account for sample pieces.

A *ticket* is one possible firing record for the sample: a temperature, a phase and a
specific atmosphere.  A *reading* is what the vocabulary says for that ticket.  Tickets are
equally likely, so a sheet reports every reading with its ticket count.  When readings still
differ, the sheet exposes an adaptive check plan whose worst-case wait and worst-case number
of ground pieces are bounded.  Pieces of a retained sample are reserved per sheet so that a
sheet which has already started can finish on any branch while the rest stay available.
"""
from fractions import Fraction
from functools import lru_cache
import json

from ..codec import encode, payload_hash
from ..errors import ServiceError
from . import intake, projection, semantics


def setup(db):
    db.execute('''CREATE TABLE IF NOT EXISTS retained_lot(
        sample TEXT PRIMARY KEY, pieces INTEGER NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS identification_sheet(
        trace TEXT PRIMARY KEY REFERENCES reading_trace(trace),
        scope TEXT NOT NULL, generation INTEGER NOT NULL, term TEXT NOT NULL,
        tickets TEXT NOT NULL, checks TEXT NOT NULL, readings TEXT NOT NULL,
        budgets TEXT NOT NULL, remaining TEXT NOT NULL, used TEXT NOT NULL,
        plan TEXT, promised TEXT NOT NULL, status TEXT NOT NULL, verdict TEXT,
        reason TEXT, sample TEXT, created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS identification_observation(
        trace TEXT NOT NULL REFERENCES identification_sheet(trace), sequence INTEGER NOT NULL,
        check_id TEXT NOT NULL, marker TEXT NOT NULL, wait_minutes INTEGER NOT NULL,
        grind_pieces INTEGER NOT NULL, draw TEXT NOT NULL, details TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
        PRIMARY KEY(trace,sequence), UNIQUE(trace,check_id), UNIQUE(trace,draw)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS retained_hold(
        sample TEXT NOT NULL REFERENCES retained_lot(sample),
        trace TEXT NOT NULL REFERENCES identification_sheet(trace),
        reserved INTEGER NOT NULL DEFAULT 0, issued INTEGER NOT NULL DEFAULT 0,
        consumed INTEGER NOT NULL DEFAULT 0, PRIMARY KEY(sample,trace)
    ) WITHOUT ROWID''')
    db.execute('''CREATE TABLE IF NOT EXISTS retained_draw(
        sample TEXT NOT NULL REFERENCES retained_lot(sample),
        trace TEXT NOT NULL REFERENCES identification_sheet(trace),
        draw TEXT NOT NULL, pieces INTEGER NOT NULL, details TEXT NOT NULL,
        created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP, PRIMARY KEY(trace,draw)
    ) WITHOUT ROWID''')


# ---------------------------------------------------------------------------
# Input validation


_MISSING = object()


def _pick(data, names, default=_MISSING):
    for name in names:
        if name in data:
            return data[name]
    if default is _MISSING:
        raise ValueError(f"supply one of {', '.join(names)}")
    return default


def _token(value, field):
    return intake.text(value, field, 56)


def _marker(value):
    return intake.text(value, 'marker', 60)


def _ticket(raw, index, defaults=None):
    if not isinstance(raw, dict):
        raise ValueError('each ticket must be an object')
    defaults = defaults or {}
    identity = raw.get('id', raw.get('ticket', raw.get('name', f'ticket-{index}')))
    identity = _token(identity, 'ticket id')
    observed = _pick(raw, ('temperature', 'temp', 'temperature_c', 'temp_c'), None)
    if observed is None:
        raise ValueError('each ticket needs a temperature')
    unit = raw.get('unit', raw.get('temp_unit', defaults.get('unit', 'C')))
    measured = semantics.temperature(observed, unit)
    firing_phase = semantics.phase(raw.get('phase', raw.get('stage', defaults.get('phase'))))
    atmosphere = raw.get('atmosphere', raw.get('gas', raw.get('firing_atmosphere',
                                                            defaults.get('atmosphere'))))
    if atmosphere not in semantics.GASES[:-1]:
        raise ValueError('ticket atmosphere must be oxidation or reduction')
    return {'id': identity, 'temperature': str(observed), 'unit': unit,
            'temperature_c': str(measured), 'phase': firing_phase, 'atmosphere': atmosphere}


def _check_marks(raw, tickets, default):
    marks = _pick(raw, ('marks', 'markers', 'readings', 'observations'), default)
    if isinstance(marks, list):
        if len(marks) != len(tickets):
            raise ValueError('check marks must cover every ticket')
        if all(isinstance(value, dict) for value in marks):
            by_ticket = {}
            for position, entry in enumerate(marks, 1):
                identity = entry.get('ticket', entry.get('id', f'ticket-{position}'))
                if isinstance(identity, int) and not isinstance(identity, bool):
                    identity = tickets[identity - 1]['id'] if 1 <= identity <= len(tickets) else str(identity)
                by_ticket[str(identity)] = _marker(_pick(entry, ('marker', 'reading', 'mark')))
            values = []
            for ticket in tickets:
                if ticket['id'] not in by_ticket:
                    raise ValueError(f"check is missing the mark for ticket {ticket['id']}")
                values.append(by_ticket[ticket['id']])
        else:
            values = [_marker(value) for value in marks]
    elif isinstance(marks, dict):
        values = []
        for position, ticket in enumerate(tickets, 1):
            for key in (ticket['id'], str(position), f'ticket-{position}'):
                if key in marks:
                    values.append(_marker(marks[key]))
                    break
            else:
                raise ValueError(f"check is missing the mark for ticket {ticket['id']}")
    else:
        raise ValueError('check marks must be a list or an object')
    return {ticket['id']: value for ticket, value in zip(tickets, values)}


def _check(raw, index, tickets):
    if not isinstance(raw, dict):
        raise ValueError('each check must be an object')
    identity = _token(raw.get('id', raw.get('check', f'check-{index}')), 'check id')
    wait = intake.integer(_pick(raw, ('wait_minutes', 'wait', 'minutes', 'minutes_to_wait'), 0), 'wait_minutes')
    pieces = intake.integer(_pick(raw, ('grind_pieces', 'grind', 'pieces', 'pieces_to_grind'), 0), 'grind_pieces')
    return {'id': identity, 'wait_minutes': wait, 'grind_pieces': pieces,
            'marks': _check_marks(raw, tickets, _MISSING)}


def _limit(data, names, limits, nested, default=None):
    if isinstance(limits, dict):
        value = _pick(limits, (nested, *names), None)
        if value is not None:
            return intake.integer(value, names[0])
    value = _pick(data, names, None)
    if value is None:
        if default is None:
            raise ValueError(f'supply {names[0]}')
        return default
    return intake.integer(value, names[0])


def _sample_spec(data):
    raw = _pick(data, ('sample', 'lot', 'retained_sample'), None)
    if raw is None:
        identity = _pick(data, ('sample_id',), None)
        if identity is None:
            return None
        pieces = _pick(data, ('sample_pieces',), None)
        return {'id': intake.identifier(identity, 'sample'),
                'pieces': None if pieces is None else intake.integer(pieces, 'sample pieces')}
    if isinstance(raw, str):
        return {'id': intake.identifier(raw, 'sample'), 'pieces': None}
    if not isinstance(raw, dict):
        raise ValueError('sample must be an identifier or an object')
    identity = raw.get('id', raw.get('sample', raw.get('lot')))
    pieces = raw.get('pieces', raw.get('count', raw.get('total')))
    return {'id': intake.identifier(identity, 'sample'),
            'pieces': None if pieces is None else intake.integer(pieces, 'sample pieces')}


def normalise(data):
    scope = intake.identifier(data.get('scope'), 'scope')
    term = semantics.lexeme(data.get('term'))
    tickets = _pick(data, ('tickets', 'candidates'), None)
    if tickets is None:
        if data.get('temperature') is None:
            raise ValueError('supply the candidate kiln tickets')
        firing_phase = semantics.phase(data.get('phase'))
        gases = data.get('atmospheres', list(semantics.GASES[:-1]))
        if not isinstance(gases, list) or not gases:
            raise ValueError('atmospheres must be a nonempty list')
        tickets = [{'temperature': data['temperature'], 'unit': data.get('unit', 'C'),
                    'phase': firing_phase, 'atmosphere': gas} for gas in gases]
    if not isinstance(tickets, list) or not 1 <= len(tickets) <= 8:
        raise ValueError('tickets must contain 1–8 candidate firing records')
    defaults = {'phase': data.get('phase'), 'atmosphere': data.get('atmosphere')}
    tickets = [_ticket(raw, index, defaults) for index, raw in enumerate(tickets, 1)]
    if len({ticket['id'] for ticket in tickets}) != len(tickets):
        raise ValueError('ticket identifiers must be unique')
    checks = data.get('checks', [])
    if not isinstance(checks, list) or len(checks) > 6:
        raise ValueError('checks must contain at most 6 available checks')
    checks = [_check(raw, index, tickets) for index, raw in enumerate(checks, 1)]
    if len({check['id'] for check in checks}) != len(checks):
        raise ValueError('check identifiers must be unique')
    limits = data.get('limits')
    wait = _limit(data, ('max_wait_minutes', 'wait_minutes', 'wait_limit', 'max_wait'),
                  limits, 'wait_minutes', intake.MAX_REV)
    pieces = _limit(data, ('max_grind_pieces', 'pieces_limit', 'max_pieces', 'max_grind'),
                    limits, 'grind_pieces', intake.MAX_REV)
    preference = data.get('prefer', 'wait')
    if preference in ('grind', 'pieces', 'keeper', 'sample'):
        preference = 'pieces'
    elif preference not in ('wait', 'worker'):
        if preference != 'wait':
            raise ValueError('prefer must be wait or pieces')
    return {'scope': scope, 'term': term, 'tickets': tickets, 'checks': checks,
            'budgets': {'wait_minutes': wait, 'grind_pieces': pieces},
            'preference': preference, 'sample': _sample_spec(data)}


# ---------------------------------------------------------------------------
# Reading distribution


def _kind(outcome):
    return semantics.reading_kind(outcome)


def _key(reading):
    """Both 'outside' and 'unknown' read operationally as 'no action found'."""
    kind = _kind(reading['outcome'])
    if kind == 'action':
        return ('action', reading['meaning'], reading['action'])
    if kind == 'multiple':
        return ('multiple', tuple(reading['alternatives']))
    return ('no_action',)


def group(readings, tickets, indices):
    total = len(indices)
    grouped = {}
    for index in indices:
        reading = readings[index]
        key = _key(reading)
        entry = grouped.setdefault(key, {'outcome': reading['outcome'], 'kind': _kind(reading['outcome']),
                                         'meaning': reading['meaning'], 'action': reading['action'],
                                         'alternatives': list(reading['alternatives']),
                                         'tickets': [], 'count': 0})
        entry['tickets'].append(tickets[index]['id'])
        entry['count'] += 1
    result = sorted(grouped.values(), key=lambda item: (-item['count'], item['outcome'], item['alternatives']))
    for entry in result:
        entry['share'] = str(Fraction(entry['count'], total)) if total else '0'
    return result


def _still_ambiguous(readings, indices):
    return len({_key(readings[index]) for index in indices}) > 1


# ---------------------------------------------------------------------------
# Adaptive plan: minimise the worst-case wait and the worst-case ground pieces.


def _partition(state, check, tickets):
    groups = {}
    for index in state:
        groups.setdefault(check['marks'][tickets[index]['id']], []).append(index)
    return groups


def _pareto(entries):
    """Keep (wait, grind, plan) points not dominated in both used resources."""
    entries = sorted(entries, key=lambda item: (item[0], item[1]))
    kept, best_grind = [], None
    for wait, grind, node in entries:
        if best_grind is None or grind < best_grind:
            kept.append((wait, grind, node))
            best_grind = grind
    return kept


def _combine(parts):
    """Combine child frontiers, keeping the component-wise worst case."""
    combos = [(0, 0, {})]
    for marker, group, frontier in parts:
        merged = []
        for wait, grind, branches in combos:
            for child_wait, child_grind, node in frontier:
                merged.append((max(wait, child_wait), max(grind, child_grind),
                               {**branches, marker: node}))
        combos = _pareto(merged)
    return combos


def frontier(tickets, readings, checks, state=None):
    """Pareto frontier of decision trees; empty means no check plan can separate readings."""
    start = frozenset(range(len(tickets))) if state is None else frozenset(state)

    @lru_cache(maxsize=None)
    def solve(state):
        indices = sorted(state)
        if not _still_ambiguous(readings, indices):
            reading = readings[indices[0]]
            return ((0, 0, {'verdict': reading, 'tickets': [tickets[index]['id'] for index in indices]}),)
        candidates = []
        for check in checks:
            groups = _partition(indices, check, tickets)
            if len(groups) < 2:
                continue
            parts, impossible = [], False
            for marker in sorted(groups):
                child = solve(frozenset(groups[marker]))
                if not child:
                    impossible = True
                    break
                parts.append((marker, groups[marker], child))
            if impossible:
                continue
            for wait, grind, branches in _combine(parts):
                node = {'check': check['id'], 'wait_minutes': check['wait_minutes'],
                        'grind_pieces': check['grind_pieces'],
                        'branches': [{'marker': marker,
                                      'tickets': [tickets[index]['id'] for index in sorted(group)],
                                      'next': branches[marker]} for marker, group, _ in parts]}
                candidates.append((wait + check['wait_minutes'], grind + check['grind_pieces'], node))
        return _pareto(candidates)

    return solve(start)


def _point(entry):
    return {'wait_minutes': entry[0], 'grind_pieces': entry[1]}


def _choose(options, preference):
    if preference == 'pieces':
        return min(options, key=lambda entry: (entry[1], entry[0]))
    return min(options, key=lambda entry: (entry[0], entry[1]))


def _decide(tickets, readings, checks, budgets, capacity, preference, indices=None):
    if indices is None:
        indices = list(range(len(tickets)))
    if not _still_ambiguous(readings, indices):
        reading = readings[indices[0]]
        return {'status': 'decided', 'verdict': reading, 'plan': None,
                'promised': {'wait_minutes': 0, 'grind_pieces': 0}, 'reason': None,
                'achievable': []}
    options = frontier(tickets, readings, checks, frozenset(indices))
    if not options:
        return {'status': 'insufficient', 'verdict': None, 'plan': None,
                'promised': {'wait_minutes': 0, 'grind_pieces': 0},
                'reason': {'code': 'indistinguishable',
                           'message': 'This retained sample cannot distinguish every reading with the available checks'},
                'achievable': []}
    piece_cap = budgets['grind_pieces'] if capacity is None else min(budgets['grind_pieces'], capacity)
    feasible = [entry for entry in options
                if entry[0] <= budgets['wait_minutes'] and entry[1] <= piece_cap]
    if not feasible:
        return {'status': 'insufficient', 'verdict': None, 'plan': None,
                'promised': {'wait_minutes': 0, 'grind_pieces': 0},
                'reason': {'code': 'limits_exceeded',
                           'message': 'This retained sample cannot distinguish every reading within the stated limits',
                           'wait_limit': budgets['wait_minutes'], 'grind_limit': budgets['grind_pieces']},
                'achievable': [_point(entry) for entry in options[:20]]}
    chosen = _choose(feasible, preference)
    return {'status': 'open', 'verdict': None, 'plan': chosen[2],
            'promised': {'wait_minutes': chosen[0], 'grind_pieces': chosen[1]}, 'reason': None,
            'achievable': [_point(entry) for entry in feasible]}


# ---------------------------------------------------------------------------
# Retained sample inventory


def _lot(db, sample):
    row = db.execute('SELECT sample,pieces FROM retained_lot WHERE sample=?', (sample,)).fetchone()
    if row is None:
        raise ServiceError(404, 'sample_missing', 'Retained sample was not found')
    return row


def _committed(db, sample):
    return db.execute('SELECT COALESCE(SUM(reserved+issued),0) FROM retained_hold WHERE sample=?',
                      (sample,)).fetchone()[0]


def free_pieces(db, sample):
    return _lot(db, sample)['pieces'] - _committed(db, sample)


def _hold(db, sample, trace):
    row = db.execute('SELECT reserved,issued,consumed FROM retained_hold WHERE sample=? AND trace=?',
                     (sample, trace)).fetchone()
    if row is None:
        db.execute('INSERT INTO retained_hold(sample,trace,reserved,issued,consumed) VALUES(?,?,0,0,0)',
                   (sample, trace))
        return {'reserved': 0, 'issued': 0, 'consumed': 0}
    return dict(row)


def _hold_view(db, sample, trace):
    row = db.execute('SELECT reserved,issued,consumed FROM retained_hold WHERE sample=? AND trace=?',
                     (sample, trace)).fetchone()
    return {'reserved': 0, 'issued': 0, 'consumed': 0} if row is None else dict(row)


def _set_reserved(db, sample, trace, reserved):
    if reserved < 0:
        raise ServiceError(409, 'reservation_conflict', 'The retained sample has fewer pieces than the plan needs')
    db.execute('UPDATE retained_hold SET reserved=? WHERE sample=? AND trace=?', (reserved, sample, trace))


def _release(db, sample, trace, ground):
    """Hold exactly the worst-case remaining grind; return everything else to the lot."""
    hold = _hold(db, sample, trace)
    prepaid = hold['issued'] - hold['consumed']
    if prepaid > ground:
        returned = prepaid - ground
        db.execute('UPDATE retained_hold SET issued=issued-? WHERE sample=? AND trace=?',
                   (returned, sample, trace))
        prepaid = ground
    need = max(0, ground - prepaid)
    if need > hold['reserved']:
        extra = need - hold['reserved']
        if free_pieces(db, sample) < extra:
            raise ServiceError(409, 'sample_exhausted', 'Not enough retained pieces for every reading')
    _set_reserved(db, sample, trace, need)


def sample_view(db, sample, trace):
    total = _lot(db, sample)['pieces']
    hold = _hold_view(db, sample, trace)
    # Pieces reserved or issued to this sheet are no longer offerable to another sheet.
    available = free_pieces(db, sample)
    return {'id': sample, 'pieces': total,
            'ground_pieces': hold['consumed'],
            'issued_pieces': hold['issued'],
            'reserved_pieces': hold['reserved'],
            'reserved_for_sheet': hold['reserved'] + (hold['issued'] - hold['consumed']),
            'available_for_others': available}


# ---------------------------------------------------------------------------
# Sheets


def _register_sample(db, spec):
    if spec is None:
        return None
    row = db.execute('SELECT pieces FROM retained_lot WHERE sample=?', (spec['id'],)).fetchone()
    if row is not None:
        if spec['pieces'] is not None and spec['pieces'] != row['pieces']:
            raise ServiceError(409, 'sample_conflict', 'Retained sample already holds a different number of pieces')
        return spec['id']
    if spec['pieces'] is None:
        raise ValueError('a new retained sample needs a piece count')
    db.execute('INSERT INTO retained_lot(sample,pieces) VALUES(?,?)', (spec['id'], spec['pieces']))
    return spec['id']


def _reserve_open(db, sample, trace, ground):
    if sample is None:
        return
    if free_pieces(db, sample) < ground:
        raise ServiceError(409, 'sample_exhausted', 'Not enough retained pieces for every reading')
    hold = _hold(db, sample, trace)
    _set_reserved(db, sample, trace, max(0, ground - (hold['issued'] - hold['consumed'])))


def _row(db, trace):
    row = db.execute('SELECT * FROM identification_sheet WHERE trace=?', (trace,)).fetchone()
    if row is None:
        raise ServiceError(404, 'sheet_missing', 'Identification sheet was not found')
    return row


def _groups_from(row, ids):
    tickets = json.loads(row['tickets'])
    readings = json.loads(row['readings'])
    by_id = {ticket['id']: index for index, ticket in enumerate(tickets)}
    indices = [by_id[identity] for identity in ids]
    return group(readings, tickets, indices)


def _achievable(row):
    """Recover the Pareto points still reachable from the current state."""
    tickets = json.loads(row['tickets'])
    readings = json.loads(row['readings'])
    checks = json.loads(row['checks'])
    remaining = json.loads(row['remaining'])
    if row['status'] == 'decided':
        return []
    by_id = {ticket['id']: index for index, ticket in enumerate(tickets)}
    indices = [by_id[identity] for identity in remaining]
    budgets = json.loads(row['budgets'])
    used = json.loads(row['used'])
    options = frontier(tickets, readings, checks, frozenset(indices))
    if not options:
        return []
    feasible = [entry for entry in options
                if entry[0] <= budgets['wait_minutes'] - used['wait_minutes']
                and entry[1] <= budgets['grind_pieces'] - used['grind_pieces']]
    return [{'wait_minutes': entry[0], 'grind_pieces': entry[1]} for entry in (feasible or options)[:20]]


def _assemble(db, row, observations=None):
    tickets = json.loads(row['tickets'])
    checks = json.loads(row['checks'])
    readings = json.loads(row['readings'])
    budgets = json.loads(row['budgets'])
    remaining = json.loads(row['remaining'])
    used = json.loads(row['used'])
    all_indices = list(range(len(tickets)))
    by_id = {ticket['id']: index for index, ticket in enumerate(tickets)}
    remaining_indices = [by_id[identity] for identity in remaining]
    status = row['status']
    verdict = json.loads(row['verdict']) if row['verdict'] else None
    if status == 'decided':
        outcome = verdict['outcome']
    elif status == 'insufficient':
        outcome = 'identification_insufficient'
    else:
        outcome = 'identification_pending'
    if observations is None:
        observations = [dict(item) for item in db.execute(
            '''SELECT sequence,check_id,marker,wait_minutes,grind_pieces,draw,created_at
               FROM identification_observation WHERE trace=? ORDER BY sequence''', (row['trace'],))]
    sample = sample_view(db, row['sample'], row['trace']) if row['sample'] else None
    plan = json.loads(row['plan']) if row['plan'] else None
    return {
        'trace': row['trace'], 'scope': row['scope'], 'generation': row['generation'],
        'term': row['term'], 'status': status, 'decided': status == 'decided',
        'outcome': outcome, 'verdict': verdict,
        'total_tickets': len(tickets), 'remaining_count': len(remaining),
        'remaining_tickets': remaining,
        'interpretations': _groups_from(row, remaining),
        'initial_interpretations': group(readings, tickets, all_indices),
        'tickets': tickets, 'checks': checks,
        'plan': plan, 'promised': json.loads(row['promised']),
        'achievable': _achievable(row),
        'next_check': plan['check'] if plan else None,
        'limits': budgets, 'used': used,
        'remaining_limits': {'wait_minutes': budgets['wait_minutes'] - used['wait_minutes'],
                             'grind_pieces': budgets['grind_pieces'] - used['grind_pieces']},
        'reason': json.loads(row['reason']) if row['reason'] else None,
        'observations': observations, 'sample': sample,
    }


def sheet_view(db, trace):
    return _assemble(db, _row(db, trace))


def _trace(db, data):
    return intake.identifier(_pick(data, ('trace', 'sheet', 'id')), 'trace')


def keep_sheet(db, data):
    """Open (or idempotently re-open) a sheet.  Reuses the reading-trace identity."""
    prepared = normalise(data)
    trace = _pick(data, ('trace', 'sheet', 'id'), None)
    if trace is not None:
        trace = intake.identifier(trace, 'trace')
    else:
        trace = 'sheet-' + payload_hash({'scope': prepared['scope'], 'term': prepared['term'],
                                         'tickets': prepared['tickets'], 'checks': prepared['checks'],
                                         'budgets': prepared['budgets']})[:16]
    existing = db.execute('SELECT raw_request,result FROM reading_trace WHERE trace=?', (trace,)).fetchone()
    if existing:
        if json.loads(existing['raw_request']) != prepared:
            raise ServiceError(409, 'trace_conflict', 'Reading trace already records another inquiry')
        view = sheet_view(db, trace)
        return dict(view, created=False)
    generation = projection.generation(db)
    if generation == 0:
        raise ServiceError(409, 'no_publication', 'No source generation has been published')
    evidence = projection.view(db, generation, prepared['scope'])
    readings = [semantics.ticket_reading(evidence, prepared['term'], ticket) for ticket in prepared['tickets']]
    sample = _register_sample(db, prepared['sample'])
    capacity = free_pieces(db, sample) if sample is not None else None
    result = _decide(prepared['tickets'], readings, prepared['checks'], prepared['budgets'],
                     capacity, prepared['preference'])
    outcome = ('identification_insufficient' if result['status'] == 'insufficient'
               else result['verdict']['outcome'] if result['status'] == 'decided' else 'identification_pending')
    result = {**result, 'outcome': outcome, 'achievable': result.get('achievable', [])}
    remaining = [ticket['id'] for ticket in prepared['tickets']]
    stored_tickets = [dict(ticket) for ticket in prepared['tickets']]
    db.execute('''INSERT INTO reading_trace(trace,generation,scope,raw_request,result,digest)
        VALUES(?,?,?,?,?,?)''', (trace, generation, prepared['scope'], encode(prepared),
                                 encode(result), payload_hash(result)))
    db.execute('''INSERT INTO identification_sheet(trace,scope,generation,term,tickets,checks,readings,
                    budgets,remaining,used,plan,promised,status,verdict,reason,sample)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''',
               (trace, prepared['scope'], generation, prepared['term'], encode(stored_tickets),
                encode(prepared['checks']), encode(readings), encode(prepared['budgets']),
                encode(remaining), encode({'wait_minutes': 0, 'grind_pieces': 0}),
                encode(result['plan']) if result['plan'] is not None else None,
                encode(result['promised']), result['status'],
                encode(result['verdict']) if result['verdict'] is not None else None,
                encode(result['reason']) if result['reason'] is not None else None, sample))
    if sample is not None:
        _hold(db, sample, trace)
        _reserve_open(db, sample, trace, result['promised']['grind_pieces'])
    return dict(sheet_view(db, trace), created=True)


def record_check(db, data):
    trace = _trace(db, data)
    check_id = _token(_pick(data, ('check', 'check_id', 'id')), 'check')
    marker = _marker(_pick(data, ('marker', 'reading', 'observation')))
    draw = data.get('draw')
    if draw is not None:
        draw = intake.text(draw, 'draw', 128)
    row = _row(db, trace)
    preference = data.get('prefer', 'wait')
    preference = 'pieces' if preference in ('grind', 'pieces', 'keeper', 'sample') else 'wait'
    if draw is not None:
        prior = db.execute('SELECT * FROM identification_observation WHERE trace=? AND draw=?',
                           (trace, draw)).fetchone()
        if prior is not None:
            if (prior['check_id'], prior['marker']) != (check_id, marker):
                raise ServiceError(409, 'request_conflict', 'Draw identifier was used for another check')
            return sheet_view(db, trace)
    prior = db.execute('SELECT * FROM identification_observation WHERE trace=? AND check_id=?',
                       (trace, check_id)).fetchone()
    if prior is not None:
        if prior['marker'] != marker:
            raise ServiceError(409, 'check_conflict', 'This check already read another marker')
        return sheet_view(db, trace)
    if row['status'] != 'open':
        raise ServiceError(409, 'sheet_finished', 'This identification sheet is not waiting for another check')
    checks = json.loads(row['checks'])
    check = next((item for item in checks if item['id'] == check_id), None)
    if check is None:
        raise ServiceError(404, 'check_missing', 'This check is not available on the sheet')
    tickets = json.loads(row['tickets'])
    remaining = json.loads(row['remaining'])
    possible = {check['marks'][identity] for identity in remaining}
    if marker not in possible:
        raise ServiceError(409, 'unknown_marker', 'The marker is not possible for the remaining tickets')
    narrowed = [identity for identity in remaining if check['marks'][identity] == marker]
    if narrowed == remaining:
        raise ServiceError(409, 'no_progress', 'This check reads the same marker for every remaining ticket')
    if row['plan'] is not None:
        planned = json.loads(row['plan'])
        if planned.get('check') != check_id:
            raise ServiceError(409, 'check_out_of_order',
                               'Perform the check the sheet names before advancing to another')
    budgets = json.loads(row['budgets'])
    used = json.loads(row['used'])
    if used['wait_minutes'] + check['wait_minutes'] > budgets['wait_minutes']:
        raise ServiceError(409, 'wait_limit_exceeded', 'This check exceeds the waiting limit on the sheet')
    if used['grind_pieces'] + check['grind_pieces'] > budgets['grind_pieces']:
        raise ServiceError(409, 'grind_limit_exceeded', 'This check exceeds the grinding limit on the sheet')
    sample = row['sample']
    if sample is not None:
        hold = _hold(db, sample, trace)
        cost = check['grind_pieces']
        prepaid = hold['issued'] - hold['consumed']
        if cost > prepaid:
            deficit = cost - prepaid
            if hold['reserved'] < deficit:
                raise ServiceError(409, 'pieces_unavailable', 'The sheet has no reserved pieces for this check')
            _set_reserved(db, sample, trace, hold['reserved'] - deficit)
            db.execute('UPDATE retained_hold SET issued=issued+? WHERE sample=? AND trace=?',
                       (deficit, sample, trace))
        db.execute('UPDATE retained_hold SET consumed=consumed+? WHERE sample=? AND trace=?',
                   (cost, sample, trace))
    readings = json.loads(row['readings'])
    by_id_index = {ticket['id']: index for index, ticket in enumerate(tickets)}
    remaining_indices = [by_id_index[identity] for identity in narrowed]
    new_used = {'wait_minutes': used['wait_minutes'] + check['wait_minutes'],
                'grind_pieces': used['grind_pieces'] + check['grind_pieces']}
    remaining_budget = {'wait_minutes': budgets['wait_minutes'] - new_used['wait_minutes'],
                        'grind_pieces': budgets['grind_pieces'] - new_used['grind_pieces']}
    if sample is not None:
        hold = _hold(db, sample, trace)
        # A started sheet may only spend what it already holds, so every branch stays affordable.
        capacity = hold['reserved'] + (hold['issued'] - hold['consumed'])
    else:
        capacity = None
    if not _still_ambiguous(readings, remaining_indices):
        outcome = {'status': 'decided', 'verdict': readings[remaining_indices[0]], 'plan': None,
                   'promised': {'wait_minutes': 0, 'grind_pieces': 0}, 'reason': None, 'achievable': []}
    else:
        outcome = _decide(tickets, readings, checks, remaining_budget, capacity, preference,
                          indices=remaining_indices)
    plan = outcome['plan']
    db.execute('''UPDATE identification_sheet SET remaining=?,used=?,plan=?,status=?,verdict=?,reason=?,
        promised=?,updated_at=CURRENT_TIMESTAMP WHERE trace=?''',
               (encode(narrowed), encode(new_used), encode(plan) if plan is not None else None,
                outcome['status'], encode(outcome['verdict']) if outcome['verdict'] is not None else None,
                encode(outcome['reason']) if outcome['reason'] is not None else None,
                encode(json.loads(row['promised'])), trace))
    if sample is not None:
        _release(db, sample, trace, outcome['promised']['grind_pieces'])
    sequence = db.execute('SELECT COALESCE(MAX(sequence),0)+1 FROM identification_observation WHERE trace=?',
                          (trace,)).fetchone()[0]
    token = draw if draw is not None else check_id
    db.execute('''INSERT INTO identification_observation(trace,sequence,check_id,marker,wait_minutes,
        grind_pieces,draw,details) VALUES(?,?,?,?,?,?,?,?)''',
               (trace, sequence, check_id, marker, check['wait_minutes'], check['grind_pieces'], token, '{}'))
    view = sheet_view(db, trace)
    db.execute('UPDATE identification_observation SET details=? WHERE trace=? AND check_id=?',
               (encode(view), trace, check_id))
    return view


def issue_pieces(db, data):
    trace = _trace(db, data)
    pieces = intake.integer(_pick(data, ('pieces', 'count', 'draw_pieces')), 'pieces', 1)
    draw = intake.text(_pick(data, ('draw', 'issue', 'request')), 'draw', 128)
    row = _row(db, trace)
    prior = db.execute('SELECT * FROM retained_draw WHERE trace=? AND draw=?', (trace, draw)).fetchone()
    if prior is not None:
        if prior['pieces'] != pieces:
            raise ServiceError(409, 'request_conflict', 'Draw identifier was used for a different piece count')
        return json.loads(prior['details'])
    if row['sample'] is None:
        raise ServiceError(409, 'no_sample', 'This sheet does not draw from a retained sample')
    if row['status'] != 'open':
        raise ServiceError(409, 'sheet_finished', 'This identification sheet is not waiting for another check')
    hold = _hold(db, row['sample'], trace)
    # Reservation is the guarantee for the plan; uncommitted pieces may also be handed over.
    if pieces > hold['reserved'] + free_pieces(db, row['sample']):
        raise ServiceError(409, 'reservation_exceeded', 'Only pieces available to this sheet may be handed out')
    taken = min(pieces, hold['reserved'])
    _set_reserved(db, row['sample'], trace, hold['reserved'] - taken)
    db.execute('UPDATE retained_hold SET issued=issued+? WHERE sample=? AND trace=?',
               (pieces, row['sample'], trace))
    db.execute('INSERT INTO retained_draw(sample,trace,draw,pieces,details) VALUES(?,?,?,?,?)',
               (row['sample'], trace, draw, pieces, '{}'))
    view = sheet_view(db, trace)
    db.execute('UPDATE retained_draw SET details=? WHERE trace=? AND draw=?', (encode(view), trace, draw))
    return view


def stage_sample(db, data):
    identity = intake.identifier(_pick(data, ('sample', 'lot', 'id')), 'sample')
    pieces = intake.integer(_pick(data, ('pieces', 'count', 'total')), 'pieces')
    row = db.execute('SELECT pieces FROM retained_lot WHERE sample=?', (identity,)).fetchone()
    if row is not None:
        if row['pieces'] != pieces:
            raise ServiceError(409, 'sample_conflict', 'Retained sample already holds a different number of pieces')
        return {'sample': identity, 'pieces': pieces, 'available': free_pieces(db, identity), 'created': False}
    db.execute('INSERT INTO retained_lot(sample,pieces) VALUES(?,?)', (identity, pieces))
    return {'sample': identity, 'pieces': pieces, 'available': pieces, 'created': True}


def read_sample(db, data):
    identity = intake.identifier(_pick(data, ('sample', 'lot', 'id')), 'sample')
    total = _lot(db, identity)['pieces']
    committed = _committed(db, identity)
    return {'sample': identity, 'pieces': total, 'committed': committed,
            'available': total - committed,
            'sheets': [dict(item) for item in db.execute(
                '''SELECT trace,reserved,issued,consumed FROM retained_hold
                   WHERE sample=? ORDER BY trace''', (identity,))]}


def replay_sheet(db, data):
    trace = _trace(db, data)
    row = _row(db, trace)
    moment = projection.generation(db)
    evidence = projection.view(db, moment, row['scope'])
    tickets = json.loads(row['tickets'])
    term = row['term']
    readings = [semantics.ticket_reading(evidence, term, ticket) for ticket in tickets]
    prior = json.loads(row['readings'])
    now = json.loads(row['remaining'])
    all_indices = list(range(len(tickets)))
    before_all, after_all = group(prior, tickets, all_indices), group(readings, tickets, all_indices)
    by_id = {ticket['id']: index for index, ticket in enumerate(tickets)}
    before_now = group(prior, tickets, [by_id[identity] for identity in now])
    after_now = group(readings, tickets, [by_id[identity] for identity in now])
    revised = [ticket['id'] for ticket, first, second in zip(tickets, prior, readings)
               if _key(first) != _key(second)]
    status = row['status']
    outcome = ('identification_insufficient' if status == 'insufficient'
               else after_now[0]['outcome'] if status == 'decided' and len(after_now) == 1
               else 'identification_pending')
    return {'trace': trace, 'prior_generation': row['generation'], 'generation': moment,
            'prior_outcome': before_now[0]['outcome'] if status == 'decided' and len(before_now) == 1
            else 'identification_pending',
            'outcome': outcome, 'interpretations': after_now,
            'initial_interpretations': after_all, 'ticket_count': len(tickets),
            'changed': payload_hash(before_all) != payload_hash(after_all),
            'comparison': {'revised': revised, 'added': [], 'removed': []}}


# ---------------------------------------------------------------------------
# Action wrappers


def open_action(db, data):
    return keep_sheet(db, data)


def read_action(db, data):
    return sheet_view(db, _trace(db, data))
