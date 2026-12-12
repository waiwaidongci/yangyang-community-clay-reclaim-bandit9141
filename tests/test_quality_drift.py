"""Acceptance tests for the per-bin quality-drift review.

These tests encode the operational guarantees from the task:

* every roster bin gets exactly one of continue / observe / stop;
* three consecutive returned receipts in one clay stop the bin and the next
  recommendation never selects it;
* the same bin drifting in two clays is stopped before the next cart;
* changing the greenware/grayware delivery mix cannot stop a stable bin;
* inspections are attributed to the rule epoch, clay and bin of the
  recommendation receipt; late arrivals after a switch stay old-version
  evidence and never rewrite the issued receipt;
* same physical readings in tenths of a gram yield identical verdicts,
  ranks and selection;
* repeated reviews are deterministic and create no inspections;
* small-sample clay cells remain visible next to large other-clay history;
* the station scale (8 bins / 240 receipts, 40 queries) stays fast.
"""
import json
import subprocess
import sys
import time
from http.client import HTTPConnection
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
import unittest

from service.application import Application
from service.codec import encode
from service.domain import drift, strategy, workflow
from service.errors import ServiceError
from service.http_api import ApiServer
from service.scenario import load_steps, play
from tests import FIXTURE_DIRECTORY


SCOPE = 'kiln-west'
REVIEW = 'quality-drift-review'
REVIEW_ALIAS = 'review-bin-quality-drift'


def bin_spec(key, clays=('greenware', 'grayware'), area='west', capacity=20000, priority=10):
    return {'key': key, 'label': f'{key} operator label', 'clays': list(clays),
            'area': area, 'capacity_g': capacity, 'open_priority': priority}


def edition_data(name='drift-edition', bins=None, ttl=86400, holdout_bp=0):
    bins = list(bins or [bin_spec('drift-bin')])
    if len(bins) < 2:
        # Staging always requires a baseline plus one additional candidate; the
        # extra bin lives in another kiln area and never enters west requests.
        bins.append(bin_spec('aux-east-bin', clays=('greenware',), area='east', priority=1))
    return {'name': name, 'baseline': bins[0]['key'], 'ttl': ttl,
            'budget': 180, 'min_sample': 1, 'scope_floor': 1,
            'holdout_bp': holdout_bp, 'entries': bins}


class DriftTestCase(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'drift.db'
        self.app = Application(self.path, workflow.configure, workflow.ACTIONS,
                               workflow.REPLAY_ACTIONS)

    def call(self, action, data):
        return self.app.dispatch(action, data)[0]

    def stage_publish(self, data=None, edition=1, epoch=0, at=80):
        self.call('stage-clay-reclaim-bins', data or edition_data())
        return self.call('activate-reclaim-bins',
                         {'edition': edition, 'epoch': epoch, 'at': at})

    def bind_frame(self, key, payload, schema=2, at=100, sequence=1,
                   generation=1, bind_at=90, scope=SCOPE, bind=True):
        if bind:
            self.call('bind-scale-controller',
                      {'scope': scope, 'key': key, 'expected_generation': generation - 1,
                       'at': bind_at})
        self.call('import-clay-weighing',
                  {'scope': scope, 'key': key, 'generation': generation,
                   'sequence': sequence, 'at': at, 'schema': schema, 'payload': payload})

    def decide(self, receipt, clay='greenware', at=110, area='west', scope=SCOPE,
               weight=800, travel=250):
        return self.call('recommend-reclaim-bin', {
            'scope': scope, 'at': at, 'receipt': receipt,
            'kiln_area': area, 'clay_body': clay,
            'weight_g': weight, 'max_reject_g': travel})

    def inspect(self, receipt, event, label, receipt_at, offset=1, received_offset=2):
        return self.call('record-clay-inspection', {
            'receipt': receipt, 'event': event, 'at': receipt_at + offset,
            'received': receipt_at + received_offset, 'label': label})

    def review(self, at=300, action=REVIEW, **extra):
        return self.call(action, {'scope': SCOPE, 'at': at, **extra})

    def bin_report(self, report, key):
        return next(b for b in report['bins'] if b['key'] == key)

    def outcome_count(self):
        with self.app.storage.connection() as db:
            return db.execute('SELECT count(*) FROM outcome').fetchone()[0]

    def receipt_count(self):
        with self.app.storage.connection() as db:
            return db.execute('SELECT count(*) FROM dispatch_receipt').fetchone()[0]


class VerdictRuleTests(DriftTestCase):
    def test_every_bin_gets_one_of_the_three_conclusions_with_version_and_window(self):
        self.stage_publish(edition_data(bins=[bin_spec('a-bin'), bin_spec('b-bin', area='east')]))
        report = self.review(at=100)
        self.assertEqual(report['rule_version'], drift.RULE_VERSION)
        self.assertEqual(report['rule_version_number'], 1)
        self.assertEqual((report['edition'], report['epoch']), (1, 1))
        self.assertEqual(report['window'], {'from': 100 - 86400, 'until': 100, 'seconds': 86400})
        self.assertEqual({b['verdict'] for b in report['bins']}, {'continue'})
        for bin_row in report['bins']:
            self.assertIn(bin_row['verdict'], ('continue', 'observe', 'stop'))
            self.assertEqual(bin_row['verdict_zh'],
                             {'continue': '继续', 'observe': '观察', 'stop': '停用'}[bin_row['verdict']])
        self.assertEqual(set(report['verdicts']), {'a-bin', 'b-bin'})
        self.assertEqual(report['stopped'], [])
        self.assertEqual(report['counts'], {'bins': 2, 'continue': 2, 'observe': 0, 'stop': 0})
        # The alias action reaches the same read model.
        alias = self.review(at=100, action=REVIEW_ALIAS)
        self.assertEqual(encode(alias), encode(report))

    def test_opening_story_twelve_good_then_ten_mixed_returns_stops_bucket(self):
        # The exact opening narrative: twelve earlier accepted slips, then ten
        # returned slips fired from greenware or grayware; the old screen kept
        # recommending the same bin until shift-end reconciliation.
        bins = [bin_spec('story-bin', clays=('greenware', 'grayware'), capacity=20000, priority=10),
                bin_spec('safe-bin', clays=('greenware',), capacity=20000, priority=1)]
        self.stage_publish(edition_data(name='opening-story', bins=bins, holdout_bp=0))
        # story-bin has more free capacity, so empty-history ranking picks it.
        self.bind_frame('story-bin', {'gross_g': 5100, 'tare_g': 1500, 'route_count': 4})
        self.bind_frame('safe-bin', {'gross_g': 5500, 'tare_g': 1500, 'route_count': 48})

        for i in range(12):
            t = 110 + i * 2
            self.assertEqual(self.decide(f'story-good-{i}', 'greenware', t)['selected'], 'story-bin')
        for i in range(10):
            clay = 'greenware' if i < 5 else 'grayware'
            t = 140 + i * 2
            self.assertEqual(self.decide(f'story-bad-{i}', clay, t)['selected'], 'story-bin')

        for i in range(12):
            self.inspect(f'story-good-{i}', f'story-good-ev-{i}',
                         strategy.LABELS[0], 110 + i * 2)
        for i in range(10):
            clay_t = 140 + i * 2
            self.inspect(f'story-bad-{i}', f'story-bad-ev-{i}',
                         strategy.LABELS[1], clay_t)

        report = self.review(at=200)
        row = self.bin_report(report, 'story-bin')
        self.assertEqual(row['verdict'], 'stop')
        self.assertEqual(report['stopped'], ['story-bin'])
        green_cell = row['current_rule']['segments']['greenware']
        self.assertEqual((green_cell['batch_accepted'], green_cell['foreign_matter'],
                          green_cell['streak_foreign_matter']), (12, 5, 5))
        gray_cell = row['current_rule']['segments']['grayware']
        self.assertEqual((gray_cell['batch_accepted'], gray_cell['foreign_matter'],
                          gray_cell['streak_foreign_matter']), (0, 5, 5))
        self.assertIn('two_clays_persistent_drift', row['reason_codes'])

        # The next green cart reroutes to the safe west bin; the next gray cart
        # has no admissible alternative and must not be forced onto story-bin.
        self.assertEqual(self.decide('story-next-green', 'greenware', 200)['selected'], 'safe-bin')
        gray_next = self.decide('story-next-gray', 'grayware', 200)
        self.assertIsNone(gray_next['selected'])
        self.assertEqual(gray_next['drift_stopped'], ['story-bin'])

        # The first receipt was issued before any label existed; its frozen
        # snapshot still says continue and carries zero returns.
        frozen = self.call('read-decision-receipt', {'receipt': 'story-good-0'})['receipt']
        frozen_row = self.bin_report(frozen['quality_drift'], 'story-bin')
        self.assertEqual(frozen_row['verdict'], 'continue')
        self.assertEqual(frozen_row['current_rule']['foreign_matter'], 0)
        self.assertEqual(self.outcome_count(), 22)

    def test_three_consecutive_returns_in_one_clay_stops_and_blocks_next_cart(self):
        bins = [bin_spec('drift-bin', clays=('greenware', 'grayware'), capacity=20000),
                bin_spec('safe-bin', clays=('greenware',), capacity=20000, priority=1)]
        # drift-bin has more free capacity, so empty-history ranking picks it.
        self.stage_publish(edition_data(bins=bins, holdout_bp=0))
        self.bind_frame('drift-bin', {'gross_g': 5100, 'tare_g': 1500, 'route_count': 4}, schema=1)
        self.bind_frame('safe-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                      'rejected_g': 200, 'route_count': 4}, schema=2)

        # Twelve earlier qualified slips, then three consecutive greenware returns.
        for i in range(12):
            t = 110 + i * 2
            self.assertEqual(self.decide(f'good-{i}', 'greenware', t)['selected'], 'drift-bin')
        for i in range(3):
            t = 140 + i * 2
            self.assertEqual(self.decide(f'bad-{i}', 'greenware', t)['selected'], 'drift-bin')
        for i in range(12):
            self.inspect(f'good-{i}', f'ev-good-{i}', strategy.LABELS[0], 110 + i * 2)
        for i in range(3):
            self.inspect(f'bad-{i}', f'ev-bad-{i}', strategy.LABELS[1], 140 + i * 2)

        report = self.review(at=200)
        row = self.bin_report(report, 'drift-bin')
        self.assertEqual(row['verdict'], 'stop')
        self.assertEqual(row['verdict_zh'], '停用')
        self.assertIn('single_clay_consecutive_returns', row['reason_codes'])
        green = row['current_rule']['segments']['greenware']
        self.assertEqual((green['batch_accepted'], green['foreign_matter'],
                          green['streak_foreign_matter']), (12, 3, 3))
        self.assertTrue(row['current_rule']['stop'])
        self.assertEqual(report['stopped'], ['drift-bin'])
        self.assertEqual(report['counts']['stop'], 1)
        self.assertEqual(self.bin_report(report, 'safe-bin')['verdict'], 'continue')

        # The next greenware cart must go to the safe bin, never the stopped one.
        nxt = self.decide('after-stop-green', 'greenware', 200)
        self.assertEqual(nxt['selected'], 'safe-bin')
        self.assertEqual(nxt['drift_stopped'], ['drift-bin'])
        self.assertEqual([r['key'] for r in nxt['results']], ['safe-bin'])
        self.assertEqual(nxt['quality_drift']['stopped'], ['drift-bin'])

    def test_live_sequence_blocks_the_cart_after_the_third_known_return(self):
        self.stage_publish(edition_data(bins=[bin_spec('live-bin', clays=('greenware',))]))
        self.bind_frame('live-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                      'rejected_g': 200, 'route_count': 4}, schema=2)

        # Six earlier clean slips keep the legacy aggregate pollution gate
        # (bad >= good) from firing before the drift streak threshold does.
        for i in range(6):
            t = 100 + i
            self.assertEqual(self.decide(f'live-seed-{i}', 'greenware', t)['selected'], 'live-bin')
            self.inspect(f'live-seed-{i}', f'live-seed-ev-{i}', strategy.LABELS[0], t)

        r1 = self.decide('live-r1', 'greenware', 110)
        self.assertEqual(r1['selected'], 'live-bin')
        frozen = self.call('read-decision-receipt', {'receipt': 'live-r1'})['receipt']
        self.assertEqual(
            self.bin_report(frozen['quality_drift'], 'live-bin')['verdict'], 'continue')
        self.inspect('live-r1', 'live-e1', strategy.LABELS[1], 110)

        r2 = self.decide('live-r2', 'greenware', 112)
        self.assertEqual(r2['selected'], 'live-bin')  # one streak -> observe, still routable
        self.assertEqual(self.bin_report(r2['quality_drift'], 'live-bin')['verdict'], 'observe')
        self.inspect('live-r2', 'live-e2', strategy.LABELS[1], 112)

        r3 = self.decide('live-r3', 'greenware', 114)
        self.assertEqual(r3['selected'], 'live-bin')  # two streak -> observe
        self.assertEqual(self.bin_report(r3['quality_drift'], 'live-bin')['verdict'], 'observe')
        self.inspect('live-r3', 'live-e3', strategy.LABELS[1], 114)

        r4 = self.decide('live-r4', 'greenware', 116)
        self.assertIsNone(r4['selected'])  # third consecutive return -> drift hard stop
        self.assertEqual(r4['drift_stopped'], ['live-bin'])
        self.assertEqual(self.review(at=116)['verdicts']['live-bin'], 'stop')

        # The issued receipt keeps its original continue conclusion; the later
        # returns do not rewrite it.
        reread = self.call('read-decision-receipt', {'receipt': 'live-r1'})
        self.assertTrue(reread['is_active_epoch'])
        frozen_row = self.bin_report(reread['receipt']['quality_drift'], 'live-bin')
        self.assertEqual(frozen_row['verdict'], 'continue')
        self.assertEqual(frozen_row['current_rule']['foreign_matter'], 0)
        self.assertEqual(frozen_row['current_rule']['batch_accepted'], 6)
        timeline = self.call('read-feedback-timeline', {'receipt': 'live-r1'})['timeline']
        self.assertEqual((timeline['clay'], timeline['label']), ('greenware', 'foreign_matter'))

    def test_same_bin_drifting_in_both_clays_is_stopped_before_next_cart(self):
        bins = [bin_spec('dual-bin', clays=('greenware', 'grayware')),
                bin_spec('east-bin', clays=('greenware',), area='east')]
        self.stage_publish(edition_data(bins=bins))
        self.bind_frame('dual-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                      'rejected_g': 200, 'route_count': 4}, schema=2)

        plan = [
            ('dg-g1', 110, 'greenware', strategy.LABELS[0]),
            ('dg-g2', 112, 'greenware', strategy.LABELS[0]),
            ('dg-g3', 114, 'greenware', strategy.LABELS[1]),
            ('dg-g4', 116, 'greenware', strategy.LABELS[1]),
            ('dg-y1', 120, 'grayware', strategy.LABELS[0]),
            ('dg-y2', 122, 'grayware', strategy.LABELS[0]),
            ('dg-y3', 124, 'grayware', strategy.LABELS[1]),
            ('dg-y4', 126, 'grayware', strategy.LABELS[1]),
        ]
        # Issue all exposures before labels so every slip is attributable.
        for rid, t, clay, _ in plan:
            self.assertEqual(self.decide(rid, clay, t)['selected'], 'dual-bin')
        for index, (rid, t, _, label) in enumerate(plan):
            self.inspect(rid, f'dual-ev-{index}', label, t)

        report = self.review(at=200)
        row = self.bin_report(report, 'dual-bin')
        self.assertEqual(row['verdict'], 'stop')
        self.assertIn('two_clays_persistent_drift', row['reason_codes'])
        dual_signal = next(s for s in row['reasons']
                           if s['code'] == 'two_clays_persistent_drift')
        self.assertEqual(dual_signal['clays'], ['grayware', 'greenware'])
        self.assertEqual(row['current_rule']['segments']['greenware']['streak_foreign_matter'], 2)
        self.assertEqual(row['current_rule']['segments']['grayware']['streak_foreign_matter'], 2)

        nxt_g = self.decide('dual-next-g', 'greenware', 200)
        nxt_y = self.decide('dual-next-y', 'grayware', 200)
        self.assertIsNone(nxt_g['selected'])
        self.assertIsNone(nxt_y['selected'])

    def test_mix_shift_with_stable_clay_levels_does_not_stop_bin(self):
        bins = [bin_spec('mix-bin', clays=('greenware', 'grayware')),
                bin_spec('east-bin', clays=('greenware',), area='east')]
        self.stage_publish(edition_data(bins=bins))
        self.bind_frame('mix-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                    'rejected_g': 200, 'route_count': 4}, schema=2)

        # Early shift: ~90% greenware.  Green cell keeps a stable 10% return
        # level with labels interleaved and ends on an accepted slip.
        plan = []
        green_labels = [strategy.LABELS[0]] * 9
        green_labels[4] = strategy.LABELS[1]  # one isolated return
        for i, label in enumerate(green_labels):
            plan.append((f'mix-g-early-{i}', 100 + i * 2, 'greenware', label))
        plan.append(('mix-y-early', 118, 'grayware', strategy.LABELS[0]))
        # Late shift: ~90% grayware; gray cell stays at a stable ~30% return
        # level, again ending on accepted slips (no trailing streak).
        plan.append(('mix-g-late', 120, 'greenware', strategy.LABELS[0]))
        gray_labels = [strategy.LABELS[1], strategy.LABELS[0], strategy.LABELS[1],
                       strategy.LABELS[0], strategy.LABELS[1], strategy.LABELS[0],
                       strategy.LABELS[0], strategy.LABELS[0], strategy.LABELS[0]]
        for i, label in enumerate(gray_labels):
            plan.append((f'mix-y-late-{i}', 122 + i * 2, 'grayware', label))

        for rid, t, clay, _ in plan:
            self.assertEqual(self.decide(rid, clay, t)['selected'], 'mix-bin')
        for index, (rid, t, _, label) in enumerate(plan):
            self.inspect(rid, f'mix-ev-{index}', label, t)

        report = self.review(at=300)
        row = self.bin_report(report, 'mix-bin')
        self.assertEqual(row['verdict'], 'continue', row['message'])
        self.assertEqual(row['reason_codes'], [])
        green = row['current_rule']['segments']['greenware']
        gray = row['current_rule']['segments']['grayware']
        self.assertEqual((green['labeled'], green['foreign_matter'], green['streak_foreign_matter']),
                         (10, 1, 0))
        self.assertEqual((gray['labeled'], gray['foreign_matter'], gray['streak_foreign_matter']),
                         (10, 3, 0))
        # The bin remains the recommended cart for both clay bodies.
        self.assertEqual(self.decide('mix-next-g', 'greenware', 300)['selected'], 'mix-bin')
        self.assertEqual(self.decide('mix-next-y', 'grayware', 300)['selected'], 'mix-bin')

    def test_equal_aggregate_returns_do_not_override_continue_verdict(self):
        bins = [bin_spec('ratio-bin', clays=('greenware',)),
                bin_spec('east-bin', clays=('greenware',), area='east')]
        self.stage_publish(edition_data(bins=bins))
        self.bind_frame('ratio-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                      'rejected_g': 200, 'route_count': 4}, schema=2)
        labels = [strategy.LABELS[1], strategy.LABELS[0]] * 6
        for index, _ in enumerate(labels):
            at = 100 + index
            self.assertEqual(self.decide(f'ratio-{index}', 'greenware', at)['selected'],
                             'ratio-bin')
        for index, label in enumerate(labels):
            at = 100 + index
            self.inspect(f'ratio-{index}', f'ratio-event-{index}', label, at)

        report = self.review(at=200)
        row = self.bin_report(report, 'ratio-bin')
        self.assertEqual(row['verdict'], 'continue')
        self.assertEqual((row['current_rule']['batch_accepted'],
                          row['current_rule']['foreign_matter']), (6, 6))
        self.assertEqual(self.decide('ratio-next', 'greenware', 200)['selected'],
                         'ratio-bin')

    def test_small_sample_clay_is_not_drowned_by_large_other_clay_history(self):
        # One isolated return in a rare clay next to twenty clean green slips:
        # the rare cell must still appear and raise an observe signal.
        bins = [bin_spec('rare-bin', clays=('greenware', 'rareware'))]
        self.stage_publish(edition_data(bins=bins))
        self.bind_frame('rare-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                      'rejected_g': 200, 'route_count': 4}, schema=2)
        for i in range(20):
            t = 100 + i
            self.decide(f'rare-g-{i}', 'greenware', t)
            self.inspect(f'rare-g-{i}', f'rare-ge-{i}', strategy.LABELS[0], t)
        self.decide('rare-y-1', 'rareware', 260)
        self.inspect('rare-y-1', 'rare-ye-1', strategy.LABELS[1], 260)

        row = self.bin_report(self.review(at=300), 'rare-bin')
        self.assertEqual(row['verdict'], 'observe')
        self.assertEqual(set(row['segments']), {'greenware', 'rareware'})
        self.assertEqual(row['segments']['greenware']['batch_accepted'], 20)
        rare = row['segments']['rareware']
        self.assertEqual((rare['labeled'], rare['foreign_matter'], rare['streak_foreign_matter']),
                         (1, 1, 1))
        self.assertIn('clay_return_watch', row['reason_codes'])

    def test_three_returns_in_small_clay_stop_despite_many_clean_other_clay(self):
        bins = [bin_spec('rare-stop-bin', clays=('greenware', 'rareware'))]
        self.stage_publish(edition_data(bins=bins))
        self.bind_frame('rare-stop-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                            'rejected_g': 200, 'route_count': 4}, schema=2)
        for i in range(20):
            t = 100 + i
            self.decide(f'rs-g-{i}', 'greenware', t)
            self.inspect(f'rs-g-{i}', f'rs-ge-{i}', strategy.LABELS[0], t)
        for i in range(3):
            t = 260 + i * 2
            self.decide(f'rs-y-{i}', 'rareware', t)
            self.inspect(f'rs-y-{i}', f'rs-ye-{i}', strategy.LABELS[1], t)

        report = self.review(at=320)
        row = self.bin_report(report, 'rare-stop-bin')
        self.assertEqual(row['verdict'], 'stop')
        signal = next(s for s in row['reasons'] if s['code'] == 'single_clay_consecutive_returns')
        self.assertEqual(signal['clay'], 'rareware')
        self.assertEqual(report['stopped'], ['rare-stop-bin'])
        self.assertIsNone(self.decide('rs-next', 'rareware', 320)['selected'])


class VersionAttributionTests(DriftTestCase):
    def test_late_record_after_switch_stays_old_evidence_and_keeps_receipt_snapshot(self):
        old_bins = [bin_spec('version-bin', clays=('greenware', 'grayware')),
                    bin_spec('east-bin', clays=('greenware',), area='east')]
        self.stage_publish(edition_data(name='old-rule-edition', bins=old_bins))
        self.bind_frame('version-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                         'rejected_g': 200, 'route_count': 4}, schema=2)

        # Three old-rule recommendations under epoch 1.
        old_receipts = [('old-r1', 110), ('old-r2', 112), ('old-r3', 114)]
        for rid, t in old_receipts:
            self.assertEqual(self.decide(rid, 'greenware', t)['selected'], 'version-bin')
        # Two labels arrive before the switch; the third is deliberately late.
        self.inspect('old-r2', 'old-e2', strategy.LABELS[1], 112)
        self.inspect('old-r3', 'old-e3', strategy.LABELS[1], 114)

        # Publish a new rule edition (epoch 2) at t=200.
        new_stage = edition_data(name='new-rule-edition', bins=old_bins)
        self.call('stage-clay-reclaim-bins', new_stage)
        self.call('activate-reclaim-bins', {'edition': 2, 'epoch': 1, 'at': 200})

        # The old receipt's inspection is received only after the switch.
        late = self.inspect('old-r1', 'old-e1-late', strategy.LABELS[1], 210,
                             received_offset=1)
        self.assertTrue(late['recorded'])
        timeline = self.call('read-feedback-timeline', {'receipt': 'old-r1'})['timeline']
        self.assertEqual((timeline['epoch'], timeline['clay'], timeline['label'],
                          timeline['event']),
                         (1, 'greenware', 'foreign_matter', 'old-e1-late'))

        # A fresh frame sequence under the same binding and one clean new-rule
        # slip under epoch 2.
        self.bind_frame('version-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                         'rejected_g': 200, 'route_count': 4},
                        schema=2, at=215, sequence=2, bind=False)
        self.assertEqual(self.decide('new-r1', 'grayware', 220)['selected'], 'version-bin')
        self.inspect('new-r1', 'new-e1', strategy.LABELS[0], 220)

        report = self.review(at=300)
        self.assertEqual((report['edition'], report['epoch']), (2, 2))
        row = self.bin_report(report, 'version-bin')
        # Old impurities are a risk hint only: the new version does not stop.
        self.assertEqual(row['verdict'], 'observe')
        self.assertFalse(row['current_rule']['stop'])
        self.assertEqual(row['current_rule']['foreign_matter'], 0)
        self.assertEqual(list(row['current_rule']['segments']), ['grayware'])
        self.assertEqual(row['current_rule']['segments']['grayware']['batch_accepted'], 1)
        self.assertEqual(row['legacy']['epochs'], [1])
        self.assertEqual(row['legacy']['foreign_matter'], 3)
        self.assertEqual(row['legacy']['segments']['greenware']
                         ['streak_foreign_matter'], 3)
        self.assertIn('legacy_impurity_risk', row['reason_codes'])
        self.assertEqual(report['stopped'], [])

        # The bin remains recommendable under the new rule with sparse clean evidence.
        nxt = self.decide('new-next', 'grayware', 300)
        self.assertEqual(nxt['selected'], 'version-bin')
        self.assertEqual(nxt['epoch'], 2)

        # The original recommendation receipt still carries its epoch-1 bucket,
        # rule version, evidence-at-issue and continue conclusion; the late
        # record never rewrote it.
        receipt = self.call('read-decision-receipt', {'receipt': 'old-r1'})
        self.assertFalse(receipt['is_active_epoch'])
        stored = receipt['receipt']
        self.assertEqual((stored['edition'], stored['epoch']), (1, 1))
        frozen_row = self.bin_report(stored['quality_drift'], 'version-bin')
        self.assertEqual((frozen_row['edition'], frozen_row['epoch']), (1, 1))
        self.assertEqual(frozen_row['verdict'], 'continue')
        self.assertEqual(frozen_row['current_rule']['foreign_matter'], 0)
        self.assertEqual(frozen_row['current_rule']['labeled'], 0)

    def test_review_can_scope_an_explicit_time_range(self):
        self.stage_publish(edition_data(bins=[bin_spec('range-bin')]))
        self.bind_frame('range-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                       'rejected_g': 200, 'route_count': 4}, schema=2)
        self.decide('range-r1', 'greenware', 100)
        self.inspect('range-r1', 'range-e1', strategy.LABELS[0], 100)
        self.decide('range-r2', 'greenware', 500)
        self.inspect('range-r2', 'range-e2', strategy.LABELS[1], 500)

        early = self.call(REVIEW, {'scope': SCOPE, 'from': 90, 'until': 200})
        row_early = self.bin_report(early, 'range-bin')
        self.assertEqual(row_early['current_rule']['labeled'], 1)
        self.assertEqual(row_early['current_rule']['batch_accepted'], 1)
        self.assertEqual(row_early['current_rule']['foreign_matter'], 0)
        self.assertEqual(early['window'], {'from': 90, 'until': 200, 'seconds': 110})

        late = self.call(REVIEW, {'scope': SCOPE, 'from': 400, 'until': 600})
        self.assertEqual(self.bin_report(late, 'range-bin')['current_rule']
                         ['foreign_matter'], 1)

        # ``window_seconds`` is an accepted alias for the look-back window.
        bounded = self.call(REVIEW, {'scope': SCOPE, 'at': 200, 'window_seconds': 110})
        self.assertEqual(bounded['window']['seconds'], 110)
        bounded_row = self.bin_report(bounded, 'range-bin')
        self.assertEqual(bounded_row['current_rule']['labeled'], 1)
        self.assertEqual(bounded_row['current_rule']['batch_accepted'], 1)

        with self.assertRaises(ServiceError) as raised:
            self.call(REVIEW, {'scope': SCOPE, 'from': 200, 'until': 100})
        self.assertEqual(raised.exception.status, 422)


class UnitInvarianceTests(unittest.TestCase):
    def _world(self, deci):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        app = Application(Path(tmp.name) / 'unit.db', workflow.configure,
                          workflow.ACTIONS, workflow.REPLAY_ACTIONS)
        bins = [bin_spec('coarse-bin', clays=('stoneware',), capacity=9000, priority=1),
                bin_spec('trial-bin', clays=('stoneware', 'grayware'), capacity=14000, priority=25)]
        app.dispatch('stage-clay-reclaim-bins',
                     edition_data(name='unit-edition', bins=bins, ttl=90, holdout_bp=10000))
        app.dispatch('activate-reclaim-bins', {'edition': 1, 'epoch': 0, 'at': 80})
        if deci:
            coarse = {'gross_dg': 55000, 'tare_dg': 15000, 'route_count': 48}
            trial = {'gross_dg': 58000, 'tare_dg': 14000, 'net_dg': 42000,
                     'rejected_dg': 2000, 'route_count': 4}
            coarse_schema, trial_schema = 3, 3
        else:
            coarse = {'gross_g': 5500, 'tare_g': 1500, 'route_count': 48}
            trial = {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                     'rejected_g': 200, 'route_count': 4}
            coarse_schema, trial_schema = 1, 2
        for key, payload, schema in (('coarse-bin', coarse, coarse_schema),
                                      ('trial-bin', trial, trial_schema)):
            app.dispatch('bind-scale-controller',
                         {'scope': SCOPE, 'key': key, 'expected_generation': 0, 'at': 90})
            app.dispatch('import-clay-weighing',
                         {'scope': SCOPE, 'key': key, 'generation': 1, 'sequence': 1,
                          'at': 100, 'schema': schema, 'payload': payload})
        # Identical historical accepted slip in both unit worlds.
        app.dispatch('recommend-reclaim-bin', {
            'scope': SCOPE, 'at': 110, 'receipt': 'unit-hist',
            'kiln_area': 'west', 'clay_body': 'stoneware',
            'weight_g': 800, 'max_reject_g': 250})
        app.dispatch('record-clay-inspection', {
            'receipt': 'unit-hist', 'event': 'unit-hist-ev', 'at': 112,
            'received': 113, 'label': strategy.LABELS[0]})
        return app

    def test_observation_normalizes_tenths_of_gram_to_same_masses(self):
        grams = strategy.observation(2, {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                          'rejected_g': 200, 'route_count': 4})
        deci_schema = strategy.observation(3, {'gross_dg': 58000, 'tare_dg': 14000,
                                                'net_dg': 42000, 'rejected_dg': 2000,
                                                'route_count': 4})
        marked = strategy.observation(2, {'gross_g': 58000, 'tare_g': 14000, 'net_g': 42000,
                                           'rejected_g': 2000, 'route_count': 4,
                                           'unit': '0.1g'})
        numeric = strategy.observation(2, {'gross_g': 58000, 'tare_g': 14000, 'net_g': 42000,
                                            'rejected_g': 2000, 'route_count': 4,
                                            'unit': 10})
        for values in (deci_schema, marked, numeric):
            self.assertEqual(
                {k: grams[k] for k in ('gross', 'tare', 'net', 'waste', 'trips')},
                {k: values[k] for k in ('gross', 'tare', 'net', 'waste', 'trips')})
        self.assertIsInstance(deci_schema['net'], int)

    def test_verdicts_ranks_and_selection_are_unit_invariant(self):
        gram_app = self._world(deci=False)
        deci_app = self._world(deci=True)
        review_gram = gram_app.dispatch(REVIEW, {'scope': SCOPE, 'at': 130})[0]
        review_deci = deci_app.dispatch(REVIEW, {'scope': SCOPE, 'at': 130})[0]
        self.assertEqual(encode(review_gram), encode(review_deci))

        request = {'scope': SCOPE, 'at': 130, 'receipt': 'unit-check',
                   'kiln_area': 'west', 'clay_body': 'stoneware',
                   'weight_g': 800, 'max_reject_g': 250}
        gram = gram_app.dispatch('recommend-reclaim-bin', request)[0]
        deci = deci_app.dispatch('recommend-reclaim-bin', {**request})[0]
        self.assertEqual(gram['selected'], deci['selected'])
        self.assertEqual([r['key'] for r in gram['results']],
                         [r['key'] for r in deci['results']])
        self.assertEqual([(r['key'], r['score'], r['reason'], r['free_g'],
                           r['clean_prior'], r['trip_count'], r['observations'])
                          for r in gram['results']],
                         [(r['key'], r['score'], r['reason'], r['free_g'],
                           r['clean_prior'], r['trip_count'], r['observations'])
                          for r in deci['results']])
        self.assertEqual(gram['selected'], 'trial-bin')


class ReadOnlyAndScaleTests(DriftTestCase):
    def _seed_small_world(self):
        self.stage_publish(edition_data(bins=[bin_spec('repeat-bin')]))
        self.bind_frame('repeat-bin', {'gross_g': 5800, 'tare_g': 1400, 'net_g': 4200,
                                        'rejected_g': 200, 'route_count': 4}, schema=2)
        plan = [(f'rep-{i}', 110 + i * 2, label)
                for i, label in enumerate((strategy.LABELS[0], strategy.LABELS[1],
                                           strategy.LABELS[0]))]
        # Issue exposures first, then reconcile labels (shift-end retries).
        for rid, t, _ in plan:
            self.assertEqual(self.decide(rid, 'greenware', t)['selected'], 'repeat-bin')
        for i, (rid, t, label) in enumerate(plan):
            self.inspect(rid, f'rep-ev-{i}', label, t)

    def test_repeated_review_is_consistent_and_creates_no_inspections(self):
        self._seed_small_world()
        before_outcomes = self.outcome_count()
        before_receipts = self.receipt_count()
        first = self.review(at=200)
        for _ in range(5):
            again = self.review(at=200)
            self.assertEqual(encode(again), encode(first))
        self.assertEqual(self.outcome_count(), before_outcomes)
        self.assertEqual(self.receipt_count(), before_receipts)
        # A retry with a different as-of clock naturally advances the view.
        later = self.review(at=201)
        self.assertEqual(later['at'], 201)

    def test_scale_eight_bins_240_receipts_40_queries_under_100ms(self):
        bins = [bin_spec(f'bin-{i}', clays=('greenware', 'grayware'),
                         capacity=20000, priority=i) for i in range(8)]
        self.stage_publish(edition_data(name='scale-edition', bins=bins))
        # Seed 240 attributed receipts + inspections directly; the behavioral
        # flow is covered by the other tests, this isolates query latency.
        with self.app.storage.connection() as db:
            for i in range(240):
                key = f'bin-{i % 8}'
                clay = 'greenware' if i % 2 == 0 else 'grayware'
                at = 1000 + i
                receipt = f'scale-r-{i:03d}'
                db.execute('''INSERT INTO dispatch_receipt(receipt,scope,segment,clay,epoch,
                        at,item,request_hash,result)
                        VALUES(?,?,?,?,1,?,?,?,?)''',
                           (receipt, SCOPE, 'west', clay, at, key, 'scale-hash', '{}'))
                db.execute('''INSERT INTO outcome(event,receipt,label,at,received)
                        VALUES(?,?,?,?,?)''',
                           (f'scale-e-{i:03d}', receipt,
                            strategy.LABELS[1] if i % 4 == 0 else strategy.LABELS[0],
                            at + 1, at + 2))

        durations = []
        reports = []
        # Warm the connection/page caches and JSON path; the measured window is
        # exactly the forty operator queries in the acceptance criterion.
        for _ in range(3):
            self.review(at=5000)
        for _ in range(40):  # two operators x twenty queries
            started = time.perf_counter()
            report = self.review(at=5000)
            durations.append((time.perf_counter() - started) * 1000)
            reports.append(report)
        fast = sum(duration < 100 for duration in durations)
        self.assertGreaterEqual(fast, 38, f'durations ms={[round(d, 2) for d in durations]}')
        self.assertEqual(len(reports[0]['bins']), 8)
        self.assertEqual(reports[0]['counts']['bins'], 8)
        for report in reports[1:]:
            self.assertEqual(encode(report), encode(reports[0]))
        # The seeded evidence is visible through the review without scans of
        # unrelated scopes.
        total_labeled = sum(b['current_rule']['labeled'] for b in reports[0]['bins'])
        self.assertEqual(total_labeled, 240)


class EntryPointTests(DriftTestCase):
    def test_cli_exposes_review_and_returns_structured_verdict(self):
        self.stage_publish(edition_data(bins=[bin_spec('cli-bin')]))
        payload = json.dumps({'scope': SCOPE, 'at': 100})
        for action in (REVIEW, REVIEW_ALIAS):
            proc = subprocess.run(
                [sys.executable, '-m', 'service', '--db', str(self.path),
                 action, '--json', payload],
                check=False, capture_output=True, text=True, timeout=20,
                cwd=str(FIXTURE_DIRECTORY.parent))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            body = json.loads(proc.stdout)
            result = body['result']
            self.assertEqual(result['rule_version'], drift.RULE_VERSION)
            self.assertIn('cli-bin', [b['key'] for b in result['bins']])
            self.assertEqual(self.bin_report(result, 'cli-bin')['verdict'], 'continue')

    def test_http_post_returns_review(self):
        self.stage_publish(edition_data(bins=[bin_spec('http-bin')]))
        server = ApiServer(('127.0.0.1', 0), self.app)
        self.addCleanup(server.server_close)
        worker = Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        worker.start()
        self.addCleanup(worker.join, 2)
        self.addCleanup(server.shutdown)
        conn = HTTPConnection(*server.server_address, timeout=5)
        self.addCleanup(conn.close)
        body = json.dumps({'scope': SCOPE, 'at': 100}).encode('utf-8')
        conn.request('POST', f'/v1/actions/{REVIEW}', body,
                     {'Content-Type': 'application/json', 'Content-Length': str(len(body))})
        response = conn.getresponse()
        self.assertEqual(response.status, 200)
        payload = json.loads(response.read())
        self.assertFalse(payload['replayed'])
        self.assertEqual(payload['result']['rule_version'], drift.RULE_VERSION)
        self.assertEqual(self.bin_report(payload['result'], 'http-bin')['verdict'], 'continue')

    def test_drift_scenario_fixture_plays_end_to_end(self):
        steps = load_steps(FIXTURE_DIRECTORY / 'drift-demo.json')
        result = play(self.app, steps)
        self.assertEqual(result['passed'], len(steps))
        review_step = steps[-2]
        self.assertEqual(review_step.action, REVIEW)
        self.assertEqual(review_step.expect['stopped'], ['drift-bin'])
        final = self.app.dispatch('read-decision-receipt',
                                  {'receipt': 'drift-next-cart'})[0]['receipt']
        self.assertEqual(final['selected'], 'safe-bin')
        self.assertEqual(final['quality_drift']['stopped'], ['drift-bin'])


if __name__ == '__main__':
    unittest.main()
