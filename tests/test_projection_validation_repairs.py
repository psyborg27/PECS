"""Independent regressions for projection/validation evidence boundaries.

Source fixtures are deliberately small and executable Python. Expected ownership
comes from their explicit definitions and edges, never the validator's output.
"""
from __future__ import annotations
import hashlib
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch
from types import SimpleNamespace

from pecs_query.evidence_contract import source_symbols, source_snapshot, identity
from pecs_query.query_parser import QueryParser
from pecs_query.pipeline import PECSQueryPipeline
from integrations.pecs_context_validation import ContextValidityChecker, ProjectionRecoveryController
from integrations.pecs_context_validation import ProjectionEvidence
from runtime.runtime_activation_logger import RuntimeActivationLogger
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.consumer_integration_core import run_external_consultations
from navigation_builder.builders.navigation_graph_builder import NavigationGraphBuilder
from execution_graph.graph.workspace_graph import Graph, Node, NodeType


class EvidenceBoundaryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.sources = {'notes.py': 'class NotesWindow:\n    def edit(self):\n        pass\n',
                        'viewer.py': 'class PdfViewer:\n    def select(self):\n        pass\n'}
        self.locality = {}
        for file, code in self.sources.items():
            (self.root / file).write_text(code)
            snapshot = source_snapshot(self.root, file)
            self.locality['PECS_ID:' + file[:-3]] = {
                'file': file, 'class': snapshot['symbols'][0]['name'],
                'symbols': snapshot['symbols'], 'source_sha256': snapshot['source_sha256'],
                'runtime_zone': 'notes_pipeline'}
        self.write('locality_index.json', self.locality)
        self.write('topology_compact.json', {
            'entrypoints': ['PECS_ID:notes'],
            'edges': [{'from': 'PECS_ID:notes', 'to': 'PECS_ID:viewer', 'type': 'import'}],
            'workspace_metadata': {'workspace_root': str(self.root)}})
        self.write('continuity/active_topology.json', {'active_runtime_zones': ['locality', 'topology']})

    def write(self, file, obj):
        path = self.root / '.pecs' / file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(obj))

    def projection(self, files=('notes.py',), confidence=.1):
        return {'runtime_targets': [{'file': f, 'node_id': 'PECS_ID:'+f[:-3], 'confidence': confidence}
                                    for f in files],
                'pecs_lite_status': {'authority_confidence': confidence}}

    def checks(self, query='notes.py NotesWindow', projection=None):
        checker = ContextValidityChecker(self.root, query=query)
        good, checks = checker.validated(projection or self.projection())
        return good, {c.code: c for c in checks}, checker

    def test_source_identity_survives_incompatible_runtime_zones(self):
        good, checks, checker = self.checks()
        self.assertTrue(good)
        self.assertEqual(checks['runtime_authority_correspondence'].outcome.value, 'inconclusive')
        self.assertTrue(checker.classify_targets(self.projection())[0]['evidence_basis'].startswith('integrity_'))

    def test_execution_request_runtime_absent_is_unknown_not_failure(self):
        good, checks, checker = self.checks('live notes.py NotesWindow')
        # A live/observed request without a typed observation is UNKNOWN, not a
        # failure: the candidate is delivered as advisory.
        self.assertTrue(good)
        self.assertEqual(checks['runtime_authority_correspondence'].outcome.value, 'inconclusive')
        self.assertEqual(
            checker.classify_targets(self.projection())[0]['optional_authority']['runtime'],
            'unavailable',
        )

    def runtime_record(self):
        now = datetime.now(timezone.utc)
        return {'file': 'notes.py', 'domain': 'application_runtime', 'workspace_root': str(self.root),
                'node_id': 'PECS_ID:notes',
                'source_sha256': self.locality['PECS_ID:notes']['source_sha256'], 'confirmed': True,
                'observed_at': (now-timedelta(seconds=5)).isoformat(),
                'valid_until': (now+timedelta(minutes=1)).isoformat()}

    def test_current_runtime_evidence_confirms_when_versioned(self):
        record = self.runtime_record()
        self.write('continuity/active_topology.json', {'runtime_evidence': [record]})
        good, checks, _ = self.checks('live notes.py NotesWindow')
        self.assertEqual(checks['runtime_authority_correspondence'].outcome.value, 'pass')
        self.assertTrue(good)
        for key, value in [('domain', 'pecs_infrastructure'), ('workspace_root', '/different'),
                           ('source_sha256', 'old'), ('valid_until', '2000-01-01T00:00:00+00:00'),
                           ('observed_at', '2100-01-01T00:00:00+00:00'), ('confirmed', False),
                           ('node_id', 'PECS_ID:notes.other'), ('node_id', ''),
                           ('observed_at', '2026-01-01T00:00:00')]:
            with self.subTest(key=key):
                self.write('continuity/active_topology.json', {'runtime_evidence': [{**record, key: value}]})
                good, checks, _ = self.checks('live notes.py NotesWindow')
                # A non-qualifying observation is UNKNOWN (advisory), never negative.
                self.assertEqual(checks['runtime_authority_correspondence'].outcome.value, 'inconclusive')
                self.assertTrue(good)

    def test_runtime_confirmation_is_not_shared_between_methods_in_one_file(self):
        record = self.runtime_record()
        record['node_id'] = 'PECS_ID:notes.NotesWindow.edit'
        self.write('continuity/active_topology.json', {'runtime_evidence': [record]})
        source_hash = self.locality['PECS_ID:notes']['source_sha256']
        projection = {
            'runtime_targets': [
                {
                    'file': 'notes.py',
                    'node_id': 'PECS_ID:notes.NotesWindow.edit',
                    'probable_class': 'NotesWindow',
                    'probable_method': 'edit',
                    'line_range': {'start': 2, 'end': 3},
                    'projection_source_sha256': source_hash,
                },
                {
                    'file': 'notes.py',
                    'node_id': 'PECS_ID:notes.NotesWindow.save',
                    'probable_class': 'NotesWindow',
                    'probable_method': 'save',
                    'line_range': {'start': 5, 'end': 6},
                    'projection_source_sha256': source_hash,
                },
            ],
        }
        checker = ContextValidityChecker(self.root, query='live notes.py NotesWindow')
        states = checker.classify_targets(projection)
        self.assertEqual(len(states), 2)
        self.assertEqual(states[0]['checks']['runtime_authority_correspondence'], 'pass')
        self.assertEqual(states[1]['checks']['runtime_authority_correspondence'], 'inconclusive')
        self.assertEqual(states[1]['optional_authority']['runtime'], 'unavailable')

    def test_activation_context_is_exactly_attributed_and_not_app_confirmation(self):
        logger = RuntimeActivationLogger(self.root / ".pecs")
        logger.append_event({
            "event": "signal_slot_activation",
            "source": "PECS_ID:notes.NotesWindow.edit",
            "target": "PECS_ID:viewer.PdfViewer.select",
            "runtime_zone": "viewer_pipeline",
            "ts": 100,
            "metadata": {"signal": "refresh"},
        })
        logger.append_event({
            "event": "topology_touch",
            "source": "PECS_ID:notes.other",
            "target": "",
            "runtime_zone": "viewer_pipeline",
            "ts": 101,
            "metadata": {},
        })
        evidence = ProjectionEvidence(self.root)
        matched = evidence.runtime_activation_context_for_target(
            {"node_id": "PECS_ID:notes.NotesWindow.edit"})
        unrelated = evidence.runtime_activation_context_for_target(
            {"node_id": "PECS_ID:notes.NotesWindow.save"})
        self.assertEqual(matched["state"], "available")
        self.assertEqual(matched["record_count"], 1)
        self.assertEqual(matched["records"][0]["event"], "signal_slot_activation")
        self.assertEqual(matched["records"][0]["source_pointer"]["line"], 1)
        self.assertEqual(matched["application_runtime_confirmation"], "not_established")
        self.assertEqual(unrelated["state"], "unknown")
        self.assertEqual(unrelated["records"], [])

    def rejection(self):
        return {'outcome_source': 'user', 'query': 'notes.py NotesWindow',
                'source_hashes': {'notes.py': self.locality['PECS_ID:notes']['source_sha256']},
                'rejected_locality': ['notes.py'], 'continuity_outcome': 'rejected'}

    def test_same_task_rejection_is_advisory_not_invalidation(self):
        record = self.rejection()
        self.write('continuity/engineering_continuity_state.json', {'active_engineering_chains': [record]})
        good, checks, checker = self.checks()
        # A prior failure/rejection is experience about the locality, not a
        # universal rejection: it is advisory and does not fail the target.
        self.assertTrue(good)
        self.assertEqual(checks['historical_continuity_validity'].outcome.value, 'pass')
        self.assertIn(
            'advisory',
            checker.classify_targets(self.projection())[0]['reasons']['historical_continuity_validity'],
        )

    def test_unversioned_legacy_rejection_does_not_poison_current_source(self):
        self.write('continuity/engineering_continuity_state.json', {'active_engineering_chains': [
            {'rejected_locality': ['notes.py'], 'continuity_outcome': 'rejected', 'continuity_confidence': 1.0}]})
        self.assertTrue(self.checks()[0])

    def test_proven_source_change_fails_integrity(self):
        (self.root/'notes.py').write_text(self.sources['notes.py']+'\n# changed\n')
        good, checks, checker = self.checks()
        # A recorded hash differing from current is a PROVEN currentness
        # contradiction -> integrity failure (not inconclusive).
        self.assertEqual(checks['topology_correspondence'].outcome.value, 'fail')
        self.assertEqual(checker.classify_targets(self.projection())[0]['integrity'], 'fail')
        self.assertFalse(good)

    def test_unresolvable_explicit_symbol_is_not_accepted(self):
        self.assertFalse(self.checks('notes.py Missing_Window')[0])

    def test_source_candidate_validation_accepts_nominal_action_aliases(self):
        code = "def _extract_with_opencv_grid():\n    return None\n"
        (self.root / "extractor.py").write_text(code, encoding="utf-8")
        snapshot = source_snapshot(self.root, "extractor.py")
        symbol = next(
            item for item in snapshot["symbols"]
            if item.get("name") == "_extract_with_opencv_grid"
        )
        node_id = "PECS_SOURCE_ID:extractor.py::_extract_with_opencv_grid"
        line_range = {"start": symbol["line"], "end": symbol["end_line"]}
        candidate = {
            "candidate_id": node_id,
            "node_id": node_id,
            "candidate_kind": "current_source",
            "authority_type": "advisory",
            "advisory": True,
            "source_match_type": "query_term_overlap",
            "runtime_status": "not_established",
            "file": "extractor.py",
            "probable_file": "extractor.py",
            "probable_method": "_extract_with_opencv_grid",
            "symbol_name": "_extract_with_opencv_grid",
            "node_type": "function",
            "line_range": line_range,
            "source_sha256": snapshot["source_sha256"],
            "matched_query_terms": ["extract", "opencv", "grid"],
            "matched_file_terms": [],
            "matched_class_terms": [],
            "matched_function_terms": ["extract", "opencv", "grid"],
            "source_pointer": {
                "workspace_root": str(self.root),
                "file": "extractor.py",
                "line_range": line_range,
                "node_id": node_id,
                "source_sha256": snapshot["source_sha256"],
            },
        }
        checker = ContextValidityChecker(
            self.root, query="graphical table OpenCV grid extraction"
        )

        state = checker.classify_source_candidates({"source_candidates": [candidate]})[0]
        self.assertEqual(state["integrity"], "pass", state["reasons"])

    def test_unrelated_projection_is_advisory_not_validated(self):
        good, checks, _ = self.checks('photosynthesis chlorophyll')
        # No resolved identity -> code/file correspondence is inconclusive; the
        # candidate remains an advisory (integrity-unknown) result.
        self.assertEqual(checks['code_file_correspondence'].outcome.value, 'inconclusive')
        self.assertTrue(good)

    def test_missing_endpoint_is_diagnostic_not_blocking(self):
        good, checks, checker = self.checks('Trace notes.py to viewer.py')
        self.assertEqual(checks['locality_sufficient'].evidence['missing_requirements'], ['viewer.py'])
        # A missing topology endpoint is a coverage diagnostic; it does not
        # manufacture nor block integrity-based advisory delivery.
        self.assertEqual(checker.classify_targets(self.projection())[0]['integrity'], 'pass')
        self.assertTrue(self.checks('Trace notes.py to viewer.py', self.projection(('notes.py','viewer.py')))[0])

    def test_ambiguous_ownership_remains_diagnostic(self):
        other = {**self.locality['PECS_ID:notes'], 'file': 'old_notes.py'}
        (self.root/'old_notes.py').write_text(self.sources['notes.py'])
        self.write('locality_index.json', {**self.locality, 'PECS_ID:old_notes': other})
        good, checks, _ = self.checks('notes')
        coverage = checks['locality_sufficient'].evidence
        # Bare vocabulary ('notes') is a supporting concept, not an identity, so
        # it creates no coverage obligation and stays diagnostic.
        self.assertEqual(coverage['authoritative_requirements'], {})
        self.assertIn('notes', coverage['supporting_concepts'])
        self.assertTrue(good)

    def test_missing_target_cannot_borrow_a_passing_target(self):
        good, _, checker = self.checks(projection=self.projection(('notes.py','missing.py')))
        self.assertFalse(good)
        states = {s['file']: s['integrity'] for s in checker.classify_targets(self.projection(('notes.py','missing.py')))}
        self.assertEqual(states, {'notes.py':'pass', 'missing.py':'fail'})

    def test_quarantine_applies_before_ranking_and_budget(self):
        result = PECSQueryPipeline(self.root).query(['notes', 'viewer'], max_nodes=1,
                    quarantine=['notes.py'], query_text='notes viewer')
        self.assertNotIn('PECS_ID:notes', result['forensic_trace']['candidate_universe']['items'])
        self.assertTrue(all(n['file_path'] == 'viewer.py' for n in result['navigation_graph']['nodes'].values()))

    def test_evidence_changed_between_projection_and_validation_blocks_acceptance(self):
        projection = self.projection()
        projection['projection_provenance'] = {'locality_index.json': {'sha256':'earlier-snapshot'}}
        good, checks, _ = self.checks(projection=projection)
        self.assertFalse(good)
        self.assertEqual(checks['locality_sufficient'].evidence['changed_artifacts'], ['locality_index.json'])

    def test_source_changed_after_projection_fails_integrity(self):
        projection = self.projection()
        projection['runtime_targets'][0]['projection_source_sha256'] = 'earlier-source'
        good, checks, checker = self.checks(projection=projection)
        self.assertEqual(checks['topology_correspondence'].outcome.value, 'fail')
        self.assertEqual(checker.classify_targets(projection)[0]['integrity'], 'fail')
        self.assertFalse(good)


    def test_selected_run_confidence_and_provenance(self):
        # Run 1 fails integrity (missing file); run 2 is a valid advisory result.
        sequence = [self.projection(('missing.py',), .4), self.projection(confidence=.6)]
        controller = ProjectionRecoveryController(lambda **kw: sequence.pop(0), self.root,
            query='notes.py NotesWindow', max_recovery_runs=99)
        result = controller.execute()
        self.assertEqual(result['pecs_context_validation']['status'], 'success')
        self.assertEqual(result['pecs_context_validation']['selected_run_index'], 2)
        self.assertEqual(result['runtime_targets'][0]['file'], 'notes.py')
        self.assertIn('source_sha256', result['runtime_targets'][0])
        self.assertIn('integrity', result['runtime_targets'][0])

    def test_rejection_is_not_quarantined(self):
        self.write('continuity/engineering_continuity_state.json', {'active_engineering_chains': [self.rejection()]})
        calls = []
        def runner(**kwargs):
            calls.append(kwargs)
            return self.projection(confidence=1.0)
        result = ProjectionRecoveryController(runner, self.root, query='notes.py NotesWindow').execute()
        # Historical rejection is advisory, so the target stays integrity-valid,
        # no recovery runs occur, and nothing is quarantined.
        self.assertEqual(len(calls), 1)
        self.assertEqual(result['pecs_context_validation']['quarantined_evidence'], [])
        for run in result['pecs_context_validation']['runs']:
            self.assertIn('raw_projection_targets', run)


class RetrievalBoundaryTests(unittest.TestCase):
    def test_domain_words_survive_parser(self):
        self.assertTrue({'notes','manager'} <= set(QueryParser.parse('Notes Annotation Manager').terms))

    def test_scoped_symbols_do_not_pair_unrelated_definitions(self):
        symbols = source_symbols('def helper():\n    pass\nclass Window:\n    def edit(self):\n        def nested():\n            pass\n')
        by_name = {s['name']:s for s in symbols}
        self.assertEqual(by_name['helper']['class'], '')
        self.assertEqual(by_name['Window.edit']['class'], 'Window')
        self.assertEqual(by_name['Window.edit.nested']['class'], '')
        self.assertNotIn('Window.helper', by_name)

    def test_conditional_and_nested_symbols_keep_scope(self):
        symbols = source_symbols("if True:\n    class A:\n        def m(self):\n            pass\ntry:\n    pass\nexcept Exception:\n    def fallback():\n        pass\n")
        names = {s['name']: s['class'] for s in symbols}
        self.assertEqual(names['A.m'], 'A')
        self.assertEqual(names['fallback'], '')

    def test_producer_indexes_real_scoped_definitions_and_source_hash(self):
        from runtime.daemon.workspace_continuity_daemon import WorkspaceContinuityDaemon
        from run_pecs_pro import PECSProRuntime
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            source = root / 'main_app.py'
            source.write_text('def helper():\n    pass\nclass Window:\n    def edit(self):\n        pass\n')
            parts = PECSProRuntime(workspace_root=root).initialize()
            daemon = WorkspaceContinuityDaemon(workspace_root=root,
                runtime_session=parts['runtime_session'], compact_builder=parts['compact_builder'])
            daemon._populate_runtime_indexes({source})
            nodes = daemon.runtime_locality_payload
            edit = nodes['PECS_ID:main_app.Window.edit']
            self.assertEqual((edit['class'], edit['method']), ('Window', 'edit'))
            self.assertEqual(edit['source_sha256'], hashlib.sha256(source.read_bytes()).hexdigest())
            self.assertEqual(nodes['PECS_ID:main_app.helper']['class'], '')
            self.assertNotIn('PECS_ID:main_app.Window.helper', nodes)

    def test_explicit_symbol_range_uses_current_definition(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            (root/'notes.py').write_text('class Other:\n    pass\n\nclass NotesWindow:\n    pass\n')
            graph = Graph()
            graph.register_node(Node(node_id='PECS_ID:notes', node_type=NodeType.MODULE,
                canonical_name='notes', source_file='notes.py', class_name='Other'))
            module_cluster = SimpleNamespace(
                node_correlation_scores={'PECS_ID:notes':.1},
                graph_nodes=['PECS_ID:notes'],
            )
            module_nav = NavigationGraphBuilder(root, graph).build(
                [module_cluster], ['notes.py','noteswindow'],
            )
            module = module_nav.nodes['PECS_ID:notes']
            self.assertEqual(module.node_type, 'module')
            self.assertEqual(module.line_range.to_dict(), {'start': 1, 'end': 5})
            self.assertIsNone(module.metadata['resolved_symbol'])

            class_id = 'PECS_ID:notes.NotesWindow'
            graph.register_node(Node(
                node_id=class_id,
                node_type=NodeType.CLASS,
                canonical_name='NotesWindow',
                source_file='notes.py',
            ))
            class_cluster = SimpleNamespace(
                node_correlation_scores={class_id:.1},
                graph_nodes=[class_id],
            )
            nav = NavigationGraphBuilder(root, graph).build(
                [class_cluster], ['notes.py','noteswindow'],
            )
            candidate = nav.nodes[class_id]
            self.assertEqual(candidate.node_type, 'class')
            self.assertEqual(candidate.metadata['canonical_name'], 'NotesWindow')
            self.assertEqual(candidate.line_range.to_dict(), {'start': 4, 'end': 5})
            self.assertEqual(candidate.metadata['resolved_symbol'], 'NotesWindow')

            pipeline_result = {
                'query_terms': ['notes.py', 'noteswindow'],
                'query_requirements': {},
                'navigation_graph': nav.to_dict(),
            }
            identity = {
                'model_name': 'test', 'model_source': 'test', 'provider': 'test',
                'profile_class': 'medium', 'local_vs_frontier': 'local',
                'reasoning_capability_class': 'medium',
            }
            with patch('pecs_query.pipeline.PECSQueryPipeline') as pipeline:
                pipeline.return_value.query.return_value = pipeline_result
                projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline(
                    str(root), 'notes.py NotesWindow', identity, 'test',
                    {'projection_profile': {'profile': 'medium_local'}}, True,
                )
            target = projection['runtime_targets'][0]
            self.assertEqual(target['node_id'], class_id)
            self.assertEqual(target['node_type'], 'class')
            self.assertEqual(target['probable_class'], 'NotesWindow')
            self.assertEqual(target['line_range'], {'start': 4, 'end': 5})


    def test_rank_before_budget_and_deduplicate_files(self):
        graph = Graph()
        scores = {'PECS_ID:a': .1, 'PECS_ID:z': .9, 'PECS_ID:z.callback': .8}
        for key in scores:
            graph.register_node(Node(node_id=key, node_type=NodeType.MODULE, canonical_name=key,
                                     source_file='z.py' if ':z' in key else 'a.py'))
        cluster = SimpleNamespace(node_correlation_scores=scores, graph_nodes=list(scores))
        with tempfile.TemporaryDirectory() as folder:
            nav = NavigationGraphBuilder(Path(folder), graph, max_nodes=1).build([cluster], ['query'])
        self.assertEqual(list(nav.nodes), ['PECS_ID:z'])

    def test_unscored_neighbors_do_not_inherit_structural_confidence(self):
        fake = {'query_terms':['notes'], 'navigation_graph':{'nodes': {
            'PECS_ID:notes': {'file_path':'notes.py','metadata':{'correlation_score':.2,'confidence':1.0}},
            'PECS_ID:other': {'file_path':'other.py','metadata':{'confidence':1.0}}}}}
        with patch('pecs_query.pipeline.PECSQueryPipeline') as pipeline:
            pipeline.return_value.query.return_value = fake
            projection = PECSLiteRuntimeAdapter._build_projection_from_pipeline('.', 'notes',
                {'model_name':'test','model_source':'test','provider':'test','profile_class':'medium',
                 'local_vs_frontier':'local','reasoning_capability_class':'medium'}, 'test',
                {'projection_profile':{'profile':'medium_local'}}, True)
        self.assertEqual([t['file'] for t in projection['runtime_targets']], ['notes.py'])
        self.assertEqual(projection['pecs_lite_status']['authority_confidence'], .2)
        self.assertFalse(projection['pecs_lite_status']['runtime_observability_used'])

    def test_external_consultation_issues_one_exact_query(self):
        calls = []
        query = '  Explain photosynthesis and write a haiku about chlorophyll\n'
        def consult(**kwargs):
            calls.append(kwargs['query'])
            return {'runtime_targets': [], 'pecs_context_validation': {
                'status': 'failed', 'validation_state': 'read_only', 'evidence_validation': {}}}
        result = run_external_consultations(consult, query)
        # One consultation; the query is preserved exactly and never reformulated.
        self.assertEqual(calls, [query])
        self.assertEqual(result['runtime_targets'], [])
        self.assertEqual(result['external_consultation']['consultation_count'], 1)


if __name__ == '__main__':
    unittest.main()
