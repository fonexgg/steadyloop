"""Behavioral regressions for admission, external work and operator decisions."""

import json
import argparse
import concurrent.futures
import contextlib
import sqlite3
import threading
from unittest.mock import patch

import test_loop as base
import runner as engine
import workspace
import lifecycle
from protocol import parse_report, schema


def assessment(decision, category='defect', **changes):
    value = base.report(phase='verify', verdict=decision)
    value['phase'] = 'assess'
    value['assessment'] = dict(category=category, risk='low', requirement='Existing fixture contract',
        impact='Fixture consumer result', reproduction='Inspected fixture behavior', duplicate_of='')
    value['assessment'].update(changes)
    if decision == 'implement':
        value['findings'] = [base.finding(blocks_current=True)]
        value['coverage'][0].update(result='fail', finding_key='value-invariant')
    parse_report(json.dumps(value).encode(), schema('assess', 'run', 'P-00001'))
    return value


class RedesignTests(base.LoopFixture):
    def test_discovered_low_risk_work_waits_for_assessment(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding())
        self.assertEqual(self.store.item(identifier)['status'], 'candidate')
        self.assertEqual(self.step(), 'assess')
        self.assertEqual((self.root / 'src/value.txt').read_text(), 'broken')

    def test_blocking_review_findings_stay_on_current_item(self):
        identifier = self.seed()
        report = base.report(verdict='fail', findings=[base.finding(
            key='new-wording-same-repair', blocks_current=True)])
        with self.store.db:
            self.controller.merge_findings(report, identifier)
        self.assertEqual(len(self.store.items()), 1)

    def test_externally_fixed_item_is_verified_without_implementation(self):
        self.init_git()
        identifier = self.seed()
        (self.root / 'src/value.txt').write_text('fixed')
        self.git('commit', '-qam', 'Operator repaired the behavior')
        self.run_loop(max_items=1)
        item = self.store.item(identifier)
        self.assertEqual(item['attempts'], 0)
        self.assertEqual(item['status'], 'done')
        receipt = json.loads(item['resolution'])
        self.assertEqual(receipt['origin'], 'existing')
        self.assertEqual(receipt['revision'], self.git('rev-parse', 'HEAD'))
        self.assertTrue(receipt['coverage'])

    def test_external_disjoint_commit_invalidates_checks_without_losing_work(self):
        self.init_git()
        self.seed()
        self.step()
        self.step()
        self.step()
        (self.root / 'notes.txt').write_text('Operator documentation')
        self.git('add', 'notes.txt')
        self.git('commit', '-qm', 'Unrelated operator edit')
        self.assertEqual(self.step(), 'workspace_updated')
        self.assertEqual(self.store.get('current')['stage'], 'checks')
        self.assertEqual((self.root / 'src/value.txt').read_text(), 'fixed')
        self.run_loop(max_items=1)

    def test_external_commit_of_worker_file_requires_explicit_reconciliation(self):
        self.init_git()
        self.seed()
        self.step()
        self.step()
        self.git('commit', '-qam', 'Operator included worker file')
        with self.assertRaisesRegex(engine.Blocked, 'overlap'):
            self.step()

    def test_unchanged_watch_does_not_repeat_an_exhausted_audit(self):
        for _ in engine.LENSES:
            self.step()
        self.assertEqual(self.step(), 'idle')
        with patch.object(self.controller, 'worker', side_effect=AssertionError('repeated audit')):
            self.assertEqual(self.step(), 'idle')
        (self.root / 'src/value.txt').write_text('external change')
        self.assertEqual(self.step(), 'audited')

    def test_rejected_and_duplicate_are_not_verified_completions(self):
        first = self.seed()
        second = self.seed(key='different-wording')
        with self.store.db:
            self.store.disposition(second, 'duplicate', 'Same acceptance requirement', first)
        self.assertEqual(self.store.item(second)['status'], 'duplicate')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completions').fetchone()[0], 0)
        self.store.render()
        self.assertNotIn('verified; no commit', (self.home / 'problems.md').read_text())

    def test_legacy_done_without_receipt_is_not_rendered_as_verified(self):
        identifier = self.seed()
        with self.store.db:
            self.store.status(identifier, 'done')
        self.store.render()
        text = (self.home / 'problems.md').read_text()
        self.assertIn('evidence not recorded', text)
        self.assertNotIn('verified; no commit', text)

    def test_uncertain_claim_cannot_be_dismissed(self):
        with self.assertRaisesRegex(ValueError, 'uncertainty'):
            assessment('dismiss', 'uncertain')

    def test_operator_task_cannot_be_dismissed_by_assessor(self):
        identifier = self.seed()
        with patch.object(self.controller, 'worker', return_value=assessment('dismiss','maintenance')):
            self.step()
        self.assertEqual(self.store.item(identifier)['status'], 'deferred')
        self.assertEqual(self.store.item(identifier)['attempts'], 0)

    def test_assessor_can_raise_risk_before_implementation(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding())
        with patch.object(self.controller, 'worker', return_value=assessment('implement', risk='high')):
            self.step()
        self.assertEqual(self.store.get('current')['stage'], 'implement')
        self.assertEqual(self.store.item(identifier)['risk'], 'high')

    def test_contradictory_low_risk_assessment_cannot_override_high_risk_finding(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding())
        result = assessment('implement')
        result['findings'][0]['risk'] = 'high'
        with patch.object(self.controller,'worker',return_value=result):
            self.step()
        self.assertEqual(self.store.get('current')['stage'], 'implement')
        self.assertEqual(self.store.item(identifier)['risk'], 'high')

    def test_failed_existing_fix_verification_returns_to_assess_for_repair(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding(risk='high'))
        with patch.object(self.controller, 'worker', return_value=assessment('resolved', risk='high')):
            self.step()
        self.step()
        self.assertEqual(self.store.item(identifier)['status'], 'working')
        self.assertEqual(self.store.get('current')['stage'], 'assess')
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)['status'], 'done')
        self.assertEqual((self.root/'src/value.txt').read_text(), 'fixed')

    def test_raised_patch_risk_commits_after_checks_and_review(self):
        self.init_git()
        self.config.data['commit_on_pass'] = True
        with self.store.db:
            identifier, _ = self.store.add(base.finding())
        for _ in range(4):
            self.step()
        before = self.git('rev-parse','HEAD')
        with self.store.db:
            self.store.db.execute('UPDATE items SET risk=? WHERE id=?',('high',identifier))
        self.run_loop(max_items=1)
        self.assertNotEqual(self.git('rev-parse','HEAD'), before)
        self.assertEqual(self.store.item(identifier)['status'], 'done')
        self.assertIsNone(self.store.get('current'))

    def test_duplicate_closed_item_cannot_hide_a_regression(self):
        first = self.seed()
        with self.store.db:
            self.store.status(first, 'done')
            second, _ = self.store.add(base.finding(key='regression'))
        result = assessment('duplicate', duplicate_of=self.store.item(first)['label'])
        with patch.object(self.controller, 'worker', return_value=result):
            self.step()
        self.assertEqual(self.store.item(second)['status'], 'deferred')

    def test_cosmetic_candidates_do_not_keep_discovery_alive(self):
        discoveries = []
        def worker(state, phase):
            if phase == 'assess':
                return assessment('dismiss', 'maintenance')
            self.assertEqual(phase, 'discover')
            discoveries.append(phase)
            self.assertLessEqual(len(discoveries), len(engine.LENSES))
            return base.report('discover', findings=[base.finding(key='style-' + str(len(discoveries)))])
        with patch.object(self.controller, 'worker', side_effect=worker):
            self.run_loop()
        self.assertEqual(len(discoveries), len(engine.LENSES))
        self.assertTrue(all(x['status'] == 'dismissed' for x in self.store.items()))
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM completions').fetchone()[0], 0)

    def test_noop_fixes_cannot_keep_an_unchanged_tree_in_endless_audits(self):
        (self.root/'src/value.txt').write_text('fixed')
        discoveries=[]
        def worker(state,phase):
            if phase == 'assess':
                return assessment('implement')
            if phase == 'discover':
                discoveries.append(phase)
                self.assertLessEqual(len(discoveries),len(engine.LENSES))
                return base.report('discover',findings=[base.finding(key='stale-'+str(len(discoveries)))])
            return base.report(phase)
        with patch.object(self.controller,'worker',side_effect=worker):
            self.run_loop()
        self.assertEqual(len(discoveries),len(engine.LENSES))
        self.assertTrue(all(json.loads(x['resolution'])['origin']=='existing' for x in self.store.items()))

    def test_resolve_claim_that_fails_checks_proceeds_to_repair(self):
        identifier = self.seed()
        with self.store.db:
            self.store.db.execute('UPDATE items SET resolution_request=? WHERE id=?', ('operator claim',identifier))
        with patch.object(self.controller, 'worker', return_value=assessment('resolved')):
            self.step()
        self.step()
        self.assertEqual(self.store.item(identifier)['status'], 'working')
        self.assertEqual(self.store.get('current')['stage'], 'assess')
        self.run_loop(max_items=1)
        self.assertEqual(self.store.item(identifier)['status'], 'done')
        self.assertEqual((self.root/'src/value.txt').read_text(), 'fixed')

    def test_external_disjoint_commit_during_worker_preserves_partial_result(self):
        self.init_git()
        self.seed()
        self.step()
        original = self.controller.execute
        def execute(*args, **kwargs):
            result = original(*args, **kwargs)
            (self.root/'notes.txt').write_text('Operator change during worker')
            self.git('add','notes.txt')
            self.git('commit','-qm','Operator notes')
            return result
        with patch.object(self.controller, 'execute', side_effect=execute):
            self.assertEqual(self.step(), 'workspace_updated')
        self.run_loop(max_items=1)
        self.assertEqual(self.store.items()[0]['attempts'], 1)

    def test_disposition_rejects_active_item_and_survives_reopen(self):
        identifier = self.seed()
        self.step()
        args = argparse.Namespace(action='dismiss',id=self.store.item(identifier)['label'],reason='Operator reason')
        with self.assertRaisesRegex(ValueError, 'active item'):
            engine.queue_action(args,self.store)

    def test_schema_upgrade_keeps_legacy_items_and_does_not_fabricate_receipts(self):
        identifier = self.seed()
        self.store.close()
        path = self.config.runtime/'state.sqlite3'
        with contextlib.closing(sqlite3.connect(path)) as conn:
            with conn:
                conn.execute('PRAGMA user_version=2')
        self.store = engine.Store(self.config)
        self.controller.store = self.store
        self.assertEqual(self.store.item(identifier)['title'], 'Repair value invariant')
        self.assertEqual(self.store.item(identifier)['resolution'], '')
        self.assertEqual(self.store.db.execute('PRAGMA user_version').fetchone()[0], 4)

    def isolated(self):
        self.init_git()
        self.config.data['commit_on_pass'] = True
        return workspace.create(self.controller, engine.atomic_write)

    def test_worktree_changes_are_not_applied_until_verified_integration(self):
        info = self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        self.assertEqual((self.root/'src/value.txt').read_text(),'broken')
        self.assertEqual((self.config.root/'src/value.txt').read_text(),'fixed')
        result = workspace.integrate(self.controller, info['base'])
        self.assertEqual((self.root/'src/value.txt').read_text(),'fixed')
        self.assertEqual(result['integrated'], self.git('rev-parse','HEAD'))

    def test_worktree_external_changes_require_combined_verification(self):
        info = self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        (self.root/'operator.txt').write_text('Unrelated change')
        self.git('add','operator.txt')
        self.git('commit','-qm','Operator change')
        with self.assertRaisesRegex(ValueError, 'HEAD changed'):
            workspace.integrate(self.controller, info['base'])
        combined = workspace.sync(self.controller)
        self.assertIsNone(combined['verified'])
        with self.assertRaisesRegex(ValueError, 'receipt'):
            workspace.integrate(self.controller, combined['base'])
        self.run_loop(max_items=1)
        workspace.integrate(self.controller, combined['base'])
        self.assertEqual((self.root/'operator.txt').read_text(), 'Unrelated change')

    def test_worktree_dirty_operator_changes_are_preserved(self):
        info = self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        (self.root/'src/value.txt').write_text('Operator unfinished work')
        with self.assertRaisesRegex(ValueError, 'uncommitted'):
            workspace.integrate(self.controller, info['base'])
        self.assertEqual((self.root/'src/value.txt').read_text(), 'Operator unfinished work')

    def test_worktree_conflict_preserves_operator_tree_and_invalidates_receipt(self):
        self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        (self.root/'src/value.txt').write_text('Conflicting operator fix')
        self.git('commit','-qam','Conflicting operator fix')
        with self.assertRaisesRegex(ValueError, 'merge failed'):
            workspace.sync(self.controller)
        self.assertIsNone(self.store.get('workspace_verified'))
        self.assertEqual((self.root/'src/value.txt').read_text(), 'Conflicting operator fix')

    def test_worktree_creation_recovers_after_git_succeeded_before_config_write(self):
        self.init_git()
        def interrupted_write(*args):
            raise base.Crash()
        with self.assertRaises(base.Crash):
            workspace.create(self.controller, interrupted_write)
        self.assertIsNotNone(self.store.get('workspace_create'))
        with self.assertRaisesRegex(engine.Blocked, 'incomplete workspace create'):
            self.run_loop()
        info = workspace.create(self.controller, engine.atomic_write)
        self.assertEqual(str(self.config.root), info['path'])
        self.assertIsNone(self.store.get('workspace_create'))

    def test_integration_crash_recovers_without_duplicate_commit_or_lost_receipt(self):
        info = self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        original = workspace.git
        def crash(root, *args):
            result = original(root, *args)
            if args[:2] == ('merge','--ff-only'):
                raise base.Crash()
            return result
        with patch.object(workspace,'git',side_effect=crash), self.assertRaises(base.Crash):
            workspace.integrate(self.controller, info['base'])
        head = self.git('rev-parse','HEAD')
        with self.assertRaisesRegex(engine.Blocked, 'incomplete workspace integrate'):
            self.run_loop()
        result = workspace.integrate(self.controller, info['base'])
        self.assertEqual(result['integrated'], head)
        self.assertEqual(self.git('rev-parse','HEAD'), head)
        self.assertIsNone(self.store.get('workspace_integrate'))

    def test_sync_crash_invalidates_old_proof_and_retains_original_comparison(self):
        self.isolated()
        self.seed()
        self.run_loop(max_items=1)
        before = self.controller.head()
        (self.root/'notes.txt').write_text('Operator update')
        self.git('add','notes.txt')
        self.git('commit','-qm','Operator update')
        original = workspace.git
        def crash(root, *args):
            result = original(root, *args)
            if args[:2] == ('merge','--no-edit'):
                raise base.Crash()
            return result
        with patch.object(workspace,'git',side_effect=crash), self.assertRaises(base.Crash):
            workspace.sync(self.controller)
        self.assertIsNone(self.store.get('workspace_verified'))
        workspace.sync(self.controller)
        item = self.store.item(self.store.get('workspace')['pending_review'])
        self.assertEqual(json.loads(item['resolution_request'])['worker_parent'], before)

    def test_attention_event_is_run_bound_and_cursor_can_skip_a_delivered_notice(self):
        identifier = self.seed()
        receipt = {'token':'fixture-run','pid':1,'started':engine.now()}
        self.store.begin_run(receipt)
        with self.store.db:
            self.store.disposition(identifier,'proposed','Operator decision required')
        with patch.object(lifecycle,'active',return_value=receipt):
            result = lifecycle.wait_for_exit(self.config,self.store,receipt['token'],True,0)
        self.assertEqual(result['outcome'],'attention')
        self.assertEqual(result['events'][0]['item_id'],identifier)
        self.store.finish_run(receipt['token'],'stopped','Fixture stopped')
        with patch.object(lifecycle,'active',return_value=None):
            end = lifecycle.wait_for_exit(self.config,self.store,receipt['token'],True,result['after_event'])
        self.assertEqual(end['outcome'],'stopped')
        self.assertEqual(end['pending_approvals'][0]['id'], identifier)

    def test_correcting_a_label_never_changes_a_failed_observation(self):
        value = base.report(verdict='fail',next_hypothesis='Check the failed outcome',
                            findings=[base.finding(blocks_current=True)])
        with self.assertRaisesRegex(ValueError,'blocking finding requires'):
            parse_report(json.dumps(value).encode(),schema('verify','run','P-00001'))
        value['coverage'][0].update(result='fail',finding_key='value-invariant')
        parse_report(json.dumps(value).encode(),schema('verify','run','P-00001'))

    def test_completed_item_receipt_survives_bounded_feed_pruning(self):
        identifier = self.seed()
        self.run_loop(max_items=1)
        with self.store.db:
            self.store.db.execute('DELETE FROM completions')
        self.assertTrue(json.loads(self.store.item(identifier)['resolution'])['coverage'])

    def test_retry_after_assessor_configuration_change_cannot_skip_admission(self):
        with self.store.db:
            identifier, _ = self.store.add(base.finding(risk='high'))
        self.controller.new_state(self.store.item(identifier))
        self.data['agent']['timeout_seconds'] = 10
        self.write_config()
        self.controller.retry('Assessor configuration repaired')
        self.assertEqual(self.store.get('current')['stage'], 'assess')

    def test_legacy_time_normalization_cannot_overwrite_a_concurrent_checkpoint(self):
        with self.store.db:
            self.store.put('current', {'stage':'old', 'stamp':'1790000000000'})
        captured = threading.Event()
        writing = threading.Event()
        committed = threading.Event()
        original = engine.Store._epochs
        def delayed(instance, value):
            if isinstance(value,dict) and value.get('stage') == 'old':
                captured.set()
                self.assertTrue(writing.wait(3))
                committed.wait(0.15)
            return original(instance,value)
        def reader():
            handle = engine.Store(self.config)
            handle.close()
        def writer():
            self.assertTrue(captured.wait(3))
            handle = sqlite3.connect(self.config.runtime/'state.sqlite3',timeout=3)
            writing.set()
            with handle:
                handle.execute('UPDATE meta SET value=? WHERE key=?',
                               (json.dumps({'stage':'new', 'stamp':engine.now()}),'current'))
            handle.close()
            committed.set()
        with patch.object(engine.Store,'_epochs',autospec=True,side_effect=delayed):
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                futures=[pool.submit(reader),pool.submit(writer)]
                for future in futures:
                    future.result(timeout=5)
        self.assertEqual(self.store.get('current')['stage'],'new')

    def test_legacy_table_rebuild_rolls_back_if_interrupted_after_create(self):
        identifier = self.seed()
        self.store.close()
        path = self.config.runtime/'state.sqlite3'
        with contextlib.closing(sqlite3.connect(path)) as handle:
            with handle:
                ddl = handle.execute("SELECT sql FROM sqlite_master WHERE name='items'").fetchone()[0]
                ddl = ddl.replace('CREATE TABLE items','CREATE TABLE legacy_items',1)
                ddl = ddl.replace('created INTEGER','created TEXT').replace('updated INTEGER','updated TEXT')
                handle.execute(ddl)
                handle.execute('INSERT INTO legacy_items SELECT * FROM items')
                handle.execute('DROP TABLE items')
                handle.execute('ALTER TABLE legacy_items RENAME TO items')
                handle.execute('PRAGMA user_version=2')
        original = sqlite3.connect
        connections=[]
        class InterruptedConnection(sqlite3.Connection):
            def execute(self, sql, *args):
                result = super().execute(sql,*args)
                if sql.startswith('CREATE TABLE items__rebuild'):
                    raise base.Crash()
                return result
        def interrupted(*args, **kwargs):
            connection=original(*args,**kwargs,factory=InterruptedConnection)
            connections.append(connection)
            return connection
        try:
            with patch.object(engine.sqlite3,'connect',side_effect=interrupted), self.assertRaises(base.Crash):
                engine.Store(self.config)
        finally:
            for connection in connections:
                connection.close()
            self.store=engine.Store(self.config)
            self.controller.store=self.store
        self.assertEqual(self.store.item(identifier)['status'],'ready')
        self.assertIsNone(self.store.db.execute("SELECT name FROM sqlite_master WHERE name='items__rebuild'").fetchone())
        self.assertEqual(self.store.db.execute('SELECT typeof(created) FROM items').fetchone()[0],'integer')

    def test_disjoint_scoped_operator_commit_is_excluded_from_the_worker_commit(self):
        (self.root/'src/other.txt').write_text('Original operator file')
        self.init_git()
        self.config.data['commit_on_pass'] = True
        self.seed()
        self.step()
        self.step()
        (self.root/'src/other.txt').write_text('Operator edited during the loop')
        self.git('add','src/other.txt')
        self.git('commit','-qm','Operator change within configured scope')
        self.assertEqual(self.step(),'workspace_updated')
        self.run_loop(max_items=1)
        self.assertEqual(self.git('show','--format=','--name-only','HEAD'),'src/value.txt')
        self.assertEqual((self.root/'src/other.txt').read_text(),'Operator edited during the loop')
