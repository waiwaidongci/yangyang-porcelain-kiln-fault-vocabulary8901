import json
from pathlib import Path
from tempfile import TemporaryDirectory
from concurrent.futures import ThreadPoolExecutor
import unittest

from service.application import Application
from service.domain import identification, semantics, workflow
from service.errors import ServiceError


def clause(identity, **values):
    default = {'scope': 'north', 'term': 'white pepper', 'phase': 'soak', 'atmosphere': 'oxidation',
               'first_c': '950', 'last_c': '1100', 'meaning': 'pinhole', 'action': 'inspect-hold-profile',
               'reference': 'North kiln slab 31'}
    return dict(semantics.clean(default | values), id=identity)


class UnlabelledLookups(unittest.TestCase):
    def setUp(self):
        self.rows = [clause('oxidation'), clause('reduction', first_c='1200', last_c='1300')]

    def test_omitted_atmosphere_keeps_the_no_action_ticket(self):
        conditions = semantics.query({'scope': 'north', 'term': 'white pepper', 'phase': 'soak',
                                      'temperature': '980'})
        result = semantics.search(self.rows, conditions)
        self.assertEqual(result['outcome'], 'firing_context_needed')
        self.assertEqual(result['ticket_count'], 2)
        counts = sorted((item['outcome'], item['count']) for item in result['interpretations'])
        self.assertEqual(counts, [('fault_rewrite_confirmed', 1),
                                  ('outside_temperature_or_atmosphere', 1)])

    def test_reduction_ticket_alone_has_no_action(self):
        conditions = semantics.query({'scope': 'north', 'term': 'white pepper', 'phase': 'soak',
                                      'atmosphere': 'reduction', 'temperature': '980'})
        self.assertEqual(semantics.search(self.rows, conditions)['outcome'],
                         'outside_temperature_or_atmosphere')

    def test_equivalent_temperature_scale_reads_the_same(self):
        first = semantics.search(self.rows, semantics.query(
            {'scope': 'north', 'term': 'white pepper', 'phase': 'soak', 'temperature': '980'}))
        second = semantics.search(self.rows, semantics.query(
            {'scope': 'north', 'term': 'white pepper', 'phase': 'soak', 'temperature': '1796', 'unit': 'F'}))
        self.assertEqual(first['outcome'], second['outcome'])
        self.assertEqual(first['interpretations'], second['interpretations'])

    def test_working_ticket_alone_still_confirms(self):
        conditions = semantics.query({'scope': 'north', 'term': 'white pepper', 'phase': 'soak',
                                      'atmosphere': 'oxidation', 'temperature': '980'})
        self.assertEqual(semantics.search(self.rows, conditions)['outcome'], 'fault_rewrite_confirmed')


class IdentificationSheets(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'sheet.db', workflow.configure, workflow.ACTIONS)
        sample = json.loads(Path('fixtures/north-kiln-reference.json').read_text())
        self.app.dispatch('stage-kiln-fault-sheet', sample)
        self.app.dispatch('publish-kiln-vocabulary', {'edition': 'intake-one', 'expected_generation': 0})

    def open(self, **values):
        data = {'trace': 'lost-tag', 'scope': 'outbuilding-kiln', 'term': 'white pepper',
                'tickets': [
                    {'id': 'ox', 'temperature': '980', 'unit': 'C', 'phase': 'soak', 'atmosphere': 'oxidation'},
                    {'id': 'red', 'temperature': '1796', 'unit': 'F', 'phase': 'soak', 'atmosphere': 'reduction'}],
                'checks': [
                    {'id': 'surface', 'wait_minutes': 4, 'grind_pieces': 1, 'marks': {'ox': 'ring', 'red': 'none'}},
                    {'id': 'acid', 'wait_minutes': 3, 'grind_pieces': 2, 'marks': {'ox': 'ring', 'red': 'none'}}],
                'max_wait_minutes': 10, 'max_grind_pieces': 2,
                'sample': {'id': 'north-tray', 'pieces': 3}}
        return self.app.dispatch('open-identification-sheet', data | values)[0]

    def test_each_reading_reports_ticket_count_and_share(self):
        sheet = self.open()
        self.assertEqual(sheet['total_tickets'], 2)
        self.assertEqual(sorted((item['kind'], item['count'], item['share'])
                                for item in sheet['interpretations']),
                         [('action', 1, '1/2'), ('no_action', 1, '1/2')])
        self.assertEqual(sheet['status'], 'open')

    def test_opening_again_without_new_reading_is_stable(self):
        first = self.open()
        second = self.open()
        self.assertFalse(second['created'])
        self.assertEqual(first['interpretations'], second['interpretations'])

    def test_plan_promises_pareto_choice(self):
        sheet = self.open()
        self.assertIn(sheet['promised'], [{'wait_minutes': 3, 'grind_pieces': 2},
                                          {'wait_minutes': 4, 'grind_pieces': 1}])
        self.assertEqual(sheet['plan']['check'], 'acid')
        self.assertEqual(sheet['status'], 'open')

    def test_prefer_pieces_chooses_the_other_pareto_point(self):
        sheet = self.open(prefer='pieces')
        self.assertEqual(sheet['promised'], {'wait_minutes': 4, 'grind_pieces': 1})

    def test_recording_the_marker_decides_and_releases_pieces(self):
        self.open()
        result = self.app.dispatch('record-sample-check',
                                   {'trace': 'lost-tag', 'check': 'acid', 'marker': 'ring', 'draw': 'd1'})[0]
        self.assertTrue(result['decided'])
        self.assertEqual(result['verdict']['meaning'], 'pinhole')
        self.assertEqual(result['sample']['ground_pieces'], 2)
        self.assertEqual(result['sample']['reserved_for_sheet'], 0)
        self.assertEqual(result['sample']['available_for_others'], 1)

    def test_unknown_marker_is_rejected(self):
        self.open()
        with self.assertRaises(ServiceError) as caught:
            self.app.dispatch('record-sample-check',
                              {'trace': 'lost-tag', 'check': 'acid', 'marker': 'other'})
        self.assertEqual(caught.exception.code, 'unknown_marker')

    def test_repeating_a_check_does_not_charge_again(self):
        self.open()
        request = {'trace': 'lost-tag', 'check': 'acid', 'marker': 'ring', 'draw': 'd1'}
        first = self.app.dispatch('record-sample-check', request)[0]
        second = self.app.dispatch('record-sample-check', request)[0]
        self.assertEqual(first['sample'], second['sample'])
        self.assertEqual(len(second['observations']), 1)

    def test_no_plan_within_limits_is_reported(self):
        sheet = self.open(trace='tight', checks=[
            {'id': 'slow', 'wait_minutes': 50, 'grind_pieces': 0, 'marks': {'ox': 'ring', 'red': 'none'}}],
            max_wait_minutes=10)
        self.assertEqual(sheet['status'], 'insufficient')
        self.assertEqual(sheet['reason']['code'], 'limits_exceeded')
        self.assertEqual(sheet['outcome'], 'identification_insufficient')

    def test_tickets_that_share_every_marker_are_insufficient(self):
        sheet = self.open(trace='blind', checks=[
            {'id': 'same', 'wait_minutes': 1, 'grind_pieces': 0, 'marks': {'ox': 'same', 'red': 'same'}}])
        self.assertEqual(sheet['status'], 'insufficient')
        self.assertEqual(sheet['reason']['code'], 'indistinguishable')

    def test_sheet_can_be_resumed_by_number(self):
        self.open()
        self.app.dispatch('record-sample-check',
                          {'trace': 'lost-tag', 'check': 'acid', 'marker': 'none'})
        reopened = self.app.dispatch('read-identification-sheet', {'trace': 'lost-tag'})[0]
        self.assertTrue(reopened['decided'])
        self.assertEqual(reopened['observations'][0]['marker'], 'none')


class RetainedPieces(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.app = Application(Path(directory.name) / 'pieces.db', workflow.configure, workflow.ACTIONS)
        sample = json.loads(Path('fixtures/north-kiln-reference.json').read_text())
        self.app.dispatch('stage-kiln-fault-sheet', sample)
        self.app.dispatch('publish-kiln-vocabulary', {'edition': 'intake-one', 'expected_generation': 0})
        self.app.dispatch('stage-retained-sample', {'sample': 'north-tray', 'pieces': 4})

    def book(self, trace, check='acid', pieces=2):
        return {'trace': trace, 'scope': 'outbuilding-kiln', 'term': 'white pepper',
                'tickets': [
                    {'id': 'ox', 'temperature': '980', 'phase': 'soak', 'atmosphere': 'oxidation'},
                    {'id': 'red', 'temperature': '980', 'phase': 'soak', 'atmosphere': 'reduction'}],
                'checks': [{'id': check, 'wait_minutes': 3, 'grind_pieces': pieces,
                            'marks': {'ox': 'ring', 'red': 'none'}}],
                'max_wait_minutes': 10, 'max_grind_pieces': pieces, 'sample': 'north-tray'}

    def test_reservation_protects_a_started_sheet(self):
        first = self.app.dispatch('open-identification-sheet', self.book('one'))[0]
        second = self.app.dispatch('open-identification-sheet', self.book('two'))[0]
        self.assertEqual(first['sample']['available_for_others'], 2)
        self.assertEqual(second['sample']['available_for_others'], 0)
        third = self.app.dispatch('open-identification-sheet', self.book('three'))[0]
        self.assertEqual(third['status'], 'insufficient')

    def test_narrowing_returns_unused_pieces(self):
        self.app.dispatch('open-identification-sheet', self.book('one', pieces=2))
        result = self.app.dispatch('record-sample-check',
                                   {'trace': 'one', 'check': 'acid', 'marker': 'ring'})[0]
        self.assertEqual(result['sample']['ground_pieces'], 2)
        self.assertEqual(result['sample']['available_for_others'], 2)

    def test_issue_retry_does_not_deduct_twice(self):
        self.app.dispatch('open-identification-sheet', self.book('one'))
        first = self.app.dispatch('issue-sample-pieces',
                                  {'trace': 'one', 'pieces': 1, 'draw': 'issue-1'})[0]
        second = self.app.dispatch('issue-sample-pieces',
                                   {'trace': 'one', 'pieces': 1, 'draw': 'issue-1'})[0]
        self.assertEqual(first['sample']['issued_pieces'], second['sample']['issued_pieces'])
        self.assertEqual(second['sample']['issued_pieces'], 1)

    def test_concurrent_reservations_never_overcommit(self):
        def attempt(trace):
            try:
                return self.app.dispatch('open-identification-sheet', self.book(trace))[0]['status']
            except ServiceError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(attempt, ('a', 'b', 'c', 'd')))
        self.assertLessEqual(results.count('open') + results.count('insufficient'), 4)
        inventory = self.app.dispatch('read-retained-sample', {'sample': 'north-tray'})[0]
        self.assertGreaterEqual(inventory['available'], 0)
        self.assertEqual(inventory['committed'], 4)


if __name__ == '__main__':
    unittest.main()
