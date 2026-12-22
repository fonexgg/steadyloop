"""Incident regressions: current-item references and observation-preserving repair."""

import copy
import json
import unittest
from unittest.mock import patch

import protocol
import lifecycle
import test_loop as base
from test_loop import finding, report


class ReportRecoveryTests(unittest.TestCase):
    def assessment(self):
        value = report(verdict='implement')
        value['phase'] = 'assess'
        value['assessment'] = dict(category='defect', risk='low', requirement='Required behavior',
            impact='Consumer receives an incorrect result', reproduction='A live probe reproduced the defect',
            duplicate_of='')
        value['coverage'][0].update(result='fail', finding_key='value-invariant')
        return value

    def expected(self):
        return protocol.schema('assess', 'run', 'P-00001', current_key='value-invariant')

    def test_assessment_can_reference_existing_item_without_filing_it_again(self):
        value = self.assessment()
        self.assertEqual(protocol.parse_report(json.dumps(value).encode(), self.expected()), value)

    def test_current_unknown_and_adjacent_failure_keep_their_separate_meanings(self):
        value = self.assessment()
        value['coverage'].append(dict(value['coverage'][0], result='unknown'))
        value['coverage'].append(dict(value['coverage'][0], scope='adjacent', finding_key='adjacent-defect'))
        value['findings'] = [finding(key='adjacent-defect')]
        self.assertEqual(protocol.parse_report(json.dumps(value).encode(), self.expected()), value)

    def test_current_item_reference_cannot_hide_an_adjacent_failure(self):
        value = self.assessment()
        value['coverage'][0]['scope'] = 'adjacent'
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(value).encode(), self.expected())

    def test_unknown_reference_is_not_accepted_as_current_item(self):
        value = self.assessment()
        value['coverage'][0]['finding_key'] = 'an-unrelated-key'
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(value).encode(), self.expected())

    def test_existing_item_reference_does_not_let_failed_verification_pass(self):
        value = self.assessment()
        value.pop('assessment')
        value.update(phase='verify', verdict='pass')
        expected = protocol.schema('verify', 'run', 'P-00001', current_key='value-invariant')
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(value).encode(), expected)
        value['coverage'][0]['result'] = 'unknown'
        with self.assertRaises(ValueError):
            protocol.parse_report(json.dumps(value).encode(), expected)
        value['coverage'][0]['result'] = 'pass'
        self.assertEqual(protocol.parse_report(json.dumps(value).encode(), expected), value)

    def test_current_passing_probe_can_reference_a_nonblocking_adjacent_finding(self):
        value = report(findings=[finding(key='adjacent-defect')])
        value['coverage'][0]['finding_key'] = 'adjacent-defect'
        self.assertEqual(protocol.parse_report(json.dumps(value).encode(), protocol.schema('verify','run','P-00001')), value)

    def patch(self, **changes):
        return dict(run_id='run', phase='assess', item_id='P-00001', **changes)

    def test_small_patch_corrects_a_link_without_rewriting_observations(self):
        original = self.assessment()
        original['coverage'][0]['finding_key'] = 'misspelled-key'
        correction = self.patch(coverage=[dict(index=0, finding_key='value-invariant')])
        result = protocol.parse_clarification(json.dumps(correction).encode(), self.expected(), original)
        self.assertEqual(result['evidence'], original['evidence'])
        self.assertEqual(result['assessment'], original['assessment'])
        self.assertEqual(original['coverage'][0]['finding_key'], 'misspelled-key')
        self.assertEqual(result['coverage'][0]['finding_key'], 'value-invariant')

    def test_clarification_preserves_valid_unicode_reports_within_the_byte_limit(self):
        original = self.assessment()
        original['evidence'] = ['ö'*1600]*24
        raw = json.dumps(original, ensure_ascii=False).encode()
        self.assertLess(len(raw), 131072)
        protocol.parse_report(raw, self.expected())
        self.assertEqual(protocol.parse_clarification(json.dumps(self.patch()).encode(), self.expected(), original), original)

    def test_scope_disagreement_can_be_fixed_by_acknowledging_a_blocker(self):
        original = self.assessment()
        original['findings'] = [finding(blocks_current=False)]
        correction = self.patch(findings=[dict(key='value-invariant', blocks_current=True)])
        result = protocol.parse_clarification(json.dumps(correction).encode(), self.expected(), original)
        self.assertTrue(result['findings'][0]['blocks_current'])
        self.assertEqual(result['coverage'], original['coverage'])
        self.assertEqual(result['findings'][0]['evidence'], original['findings'][0]['evidence'])

    def test_patch_cannot_rewrite_evidence_or_observed_results(self):
        original = self.assessment()
        for correction in (self.patch(evidence=['Rewritten probe']),
                           self.patch(coverage=[dict(index=0, result='pass')]),
                           self.patch(assessment=dict(category='invalid'))):
            with self.subTest(correction=correction), self.assertRaises(ValueError):
                protocol.parse_clarification(json.dumps(correction).encode(), self.expected(), original)

    def test_patch_cannot_demote_current_failure_or_erase_a_declared_blocker(self):
        original = self.assessment()
        original['findings'] = [finding(blocks_current=True)]
        for correction in (self.patch(coverage=[dict(index=0, scope='adjacent')]),
                           self.patch(findings=[dict(key='value-invariant', blocks_current=False)])):
            with self.subTest(correction=correction), self.assertRaises(ValueError):
                protocol.parse_clarification(json.dumps(correction).encode(), self.expected(), original)

    def test_repeated_patch_indices_and_identity_mismatch_are_rejected(self):
        original = self.assessment()
        for correction in (self.patch(coverage=[dict(index=0, scope='current')]*2),
                           dict(self.patch(), run_id='another-run')):
            with self.subTest(correction=correction), self.assertRaises(ValueError):
                protocol.parse_clarification(json.dumps(correction).encode(), self.expected(), original)

    def test_full_report_clarification_still_cannot_change_probe_evidence(self):
        original = self.assessment()
        replacement = copy.deepcopy(original)
        replacement['evidence'] = ['A different claim']
        with self.assertRaises(ValueError):
            protocol.validate_clarification(original, replacement)


class NotificationRecoveryTests(base.LoopFixture):
    def test_approval_notice_does_not_consume_the_separate_exit_watcher(self):
        identifier = self.seed()
        receipt = dict(token='incident-run', pid=1, started=base.engine.now())
        self.store.begin_run(receipt)
        with self.store.db:
            self.store.disposition(identifier, 'proposed', 'Operator decision required')
        with patch.object(lifecycle, 'active', return_value=receipt):
            attention = lifecycle.wait_for_exit(self.config, self.store, receipt['token'], attention=True)
        self.assertEqual(attention['outcome'], 'attention')
        def stop_after_wait(_):
            self.store.finish_run(receipt['token'], 'blocked', 'Actual adapter failure')
        with patch.object(lifecycle, 'active', side_effect=[receipt, None]), \
                patch.object(lifecycle.time, 'sleep', side_effect=stop_after_wait) as sleep:
            outcome = lifecycle.wait_for_exit(self.config, self.store, receipt['token'])
        sleep.assert_called_once()
        self.assertEqual(outcome['outcome'], 'blocked')
        self.assertEqual(outcome['detail'], 'Actual adapter failure')


if __name__ == '__main__':
    unittest.main()
