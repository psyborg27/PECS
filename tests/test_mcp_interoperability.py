"""Wire/host-configuration regressions, independent of retrieval acceptance."""
import io
import hashlib
import json
import os
import re
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from integrations.pecs_mcp_server import (
    MCPSession, _dispatch, _public_error_message, SUPPORTED_PROTOCOLS,
)
from integrations.pecs_service_facade import (
    PECSServiceFacade,
    _candidate_path_roles,
    _contextual_operation_diverse_prefix,
    _ranked_locality_candidates,
)
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter
from integrations.pecs_mcp_config import (
    configurations,
    apply_configurations,
    registration_status,
    STATUS_CONFIGURED,
    STATUS_SKIPPED,
    STATUS_CONFLICT_PRESERVED,
    STATUS_FAILED,
)
from integrations.consumer_integration_core import run_external_consultations
from pecs_query.evidence_contract import explicit_symbols
from pecs_pro.daemon_authority import WorkspaceAuthority


def request(method, params=None, ident=1):
    return {'jsonrpc': '2.0', 'id': ident, 'method': method, 'params': params or {}}


class WireTests(unittest.TestCase):
    def test_dated_python_dump_snapshot_is_not_active_candidate(self):
        self.assertIn(
            "backup_path",
            _candidate_path_roles(
                "auto-toc-extras/Qt/auto_toc_dialog_rewrite-dump 20251218.py"
            ),
        )
        self.assertNotIn(
            "backup_path",
            _candidate_path_roles("src/dump_processor.py"),
        )
        for snapshot in (
            "Qt/main_app_UI_rewrite_working_20260505.py",
            "Qt/main_app_UI_rewrite_working_20260211.py",
            "Qt/bulk_page_mapping_dialog_flawed_but_working_state_20260330.py",
        ):
            with self.subTest(snapshot=snapshot):
                self.assertIn("backup_path", _candidate_path_roles(snapshot))

    def test_internal_test_build_directory_is_classified_by_exact_component(self):
        self.assertIn(
            "test_evidence",
            _candidate_path_roles(
                "internal_test_builds/run.app/Contents/Resources/Qt/dialog.py"
            ),
        )
        self.assertNotIn(
            "test_evidence",
            _candidate_path_roles(
                "internal_contest_builds/run.app/Contents/Resources/Qt/dialog.py"
            ),
        )

    def test_external_source_root_error_directs_to_matching_pinned_mcp(self):
        message = _public_error_message(ValueError(
            "source_workspace_root must be the pinned workspace or an existing nested child"
        ))
        self.assertIn("use a PECS MCP instance configured for the requested source workspace", message)
        self.assertIn("Nested child scopes are supported only beneath that instance's pinned root", message)
        self.assertNotIn("/Users/", message)

    def test_other_public_errors_keep_existing_redaction(self):
        message = _public_error_message(ValueError("invalid path /Users/secret/project"))
        self.assertNotIn("/Users/secret/project", message)
        self.assertNotIn("pinned root", message)

    def test_lifecycle_negotiation_and_ping(self):
        facade = Mock()
        session = MCPSession(facade)
        self.assertIn('error', session.dispatch(request('tools/list')))
        response = session.dispatch(request('initialize', {'protocolVersion': '2099-01-01'}))
        self.assertEqual(response['result']['protocolVersion'], SUPPORTED_PROTOCOLS[-1])
        self.assertIn('error', session.dispatch(request('tools/list')))
        self.assertIsNone(session.dispatch({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))
        self.assertEqual(session.dispatch(request('ping'))['result'], {})
        self.assertEqual(len(session.dispatch(request('tools/list'))['result']['tools']), 7)
        self.assertIn('error', session.dispatch(request('initialize')))
        facade.assert_not_called()

    def test_tool_result_and_surrender_are_data_not_agent_rejection(self):
        facade = Mock()
        results = [
            {
                'status': 'partial',
                'canonical_query': {'issue': 'do-not-replay-this-prompt'},
                'pecs_context_validation': {
                    'schema': 'pecs.context_validation.v1',
                    'accepted': False,
                    'final_state': 'surrendered',
                    'recovery_count': 2,
                    'max_recovery_runs': 2,
                    'surrender_reason': 'verbose diagnostic path /private/secret',
                    'runs': [{'checks': ['raw verbose check data']}],
                },
            },
            {
                'status': 'failed',
                'pecs_context_validation': {
                    'schema': 'pecs.context_validation.v1',
                    'accepted': False,
                    'final_state': 'surrendered',
                    'recovery_count': 2,
                    'max_recovery_runs': 2,
                },
            },
        ]
        facade.consult_validated.side_effect = results
        for expected_status in ('partial', 'failed'):
            response = _dispatch(request('tools/call', {
                'name': 'pecs_consult_validated',
                'arguments': {'query': 'Notes.'},
            }), facade)
            self.assertFalse(response['result']['isError'])
            text = response['result']['content'][0]['text']
            payload = json.loads(text)
            self.assertEqual(payload['response_view'], 'consumer_summary.v1')
            self.assertEqual(payload['status'], expected_status)
            self.assertEqual(payload['validation']['accepted'], False)
            self.assertEqual(payload['validation']['final_state'], 'surrendered')
            self.assertEqual(payload['validation']['recovery_count'], 2)
            self.assertNotIn('runs', payload['validation'])
            self.assertNotIn('do-not-replay-this-prompt', text)
            self.assertNotIn('raw verbose check data', text)
            self.assertNotIn('/private/secret', text)
            self.assertLessEqual(len(text.encode()), 3000)

    def test_mcp_records_locality_access_in_existing_chat_history(self):
        with tempfile.TemporaryDirectory() as root:
            workspace = Path(root).resolve()
            source_path = workspace / 'src' / 'view.py'
            source_path.parent.mkdir()
            source_path.write_text('class View:\n    def render(self):\n        return None\n', encoding='utf-8')
            source_hash = __import__('hashlib').sha256(source_path.read_bytes()).hexdigest()
            facade = PECSServiceFacade(str(workspace))
            arguments = {
                'source': 'vscode',
                'signal': 'ide_active_range',
                'file': 'src/view.py',
                'line_range': {'start': 2, 'end': 3},
                'source_sha256': source_hash,
                'source_event_id': 'vscode-open-42',
            }
            first = _dispatch(request('tools/call', {
                'name': 'pecs_record_locality_access', 'arguments': arguments,
            }), facade)
            second = _dispatch(request('tools/call', {
                'name': 'pecs_record_locality_access', 'arguments': arguments,
            }), facade)
            first_data = json.loads(first['result']['content'][0]['text'])
            second_data = json.loads(second['result']['content'][0]['text'])
            self.assertTrue(first_data['appended'])
            self.assertTrue(second_data['duplicate'])
            history = json.loads((workspace / '.pecs' / 'ai_chat_history.json').read_text(encoding='utf-8'))
            self.assertEqual(len(history), 1)
            self.assertEqual(history[0]['event_type'], 'locality_access')
            self.assertEqual(history[0]['locality_access']['path'], 'src/view.py')
            self.assertEqual(history[0]['locality_access']['file_mtime_ns'], source_path.stat().st_mtime_ns)

    def test_child_workspace_argument_reaches_only_consult_facade(self):
        facade = Mock()
        facade.consult.return_value = {'status': 'failed'}
        response = _dispatch(request('tools/call', {
            'name': 'pecs_consult',
            'arguments': {
                'query': 'Notes.',
                'source_workspace_root': '/parent/Beta 2',
            },
        }), facade)
        self.assertFalse(response['result']['isError'])
        facade.consult.assert_called_once_with(
            query='Notes.',
            profile='medium',
            source_workspace_root='/parent/Beta 2',
        )

    def test_locality_card_v1_is_opt_in_and_default_is_consumer_summary(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            projection_id = 'card-projection'
            pointer = {
                'thread_id': 'parent-thread', 'turn_id': 'parent-turn',
                'message_id': 'parent-message', 'text_sha256': 'a' * 64,
            }
            candidate = {
                'node_id': 'child-symbol-1',
                'candidate_id': 'child-symbol-1',
                'candidate_kind': 'nested_source_discovery',
                'file': 'app/feature.py', 'symbol_name': 'extract_grid',
                'line_range': {'start': 10, 'end': 22},
                'matched_query_terms': ['opencv', 'grid'],
                'matched_term_count': 2,
                'source_pointer': {
                    'workspace_root': str(Path(d) / 'Beta 2'),
                    'file': 'app/feature.py',
                    'line_range': {'start': 10, 'end': 22},
                    'node_id': 'child-symbol-1',
                    'source_sha256': 'b' * 64,
                },
                'topology_state': 'unknown_child_index_missing',
                'runtime_state': 'unknown',
                'history_state': 'candidate_link_not_established',
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'projection_id': projection_id,
                'canonical_query': {'issue': 'OpenCV grid extraction'},
                'status': 'partial',
                'validation_state': 'source_scan_fallback_not_validated',
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': None,
                    'threshold': None,
                    'confidence_semantics': 'no structural score',
                },
                'nested_source_candidates': [candidate],
                'workspace_evidence_scope': {
                    'service_workspace': d,
                    'source_workspace': str(Path(d) / 'Beta 2'),
                    'relationship': 'nested_child',
                    'source_role': 'branch_or_test_child',
                    'source_role_basis': 'explicit_parent_history_user_message',
                    'source_role_pointer': pointer,
                    'child_code': {
                        'workspace': str(Path(d) / 'Beta 2'),
                        'index': {'state': 'missing', 'missing_artifacts': ['locality_index.json']},
                        'source_scan': {
                            'state': 'available', 'source_file_count': 20,
                            'scanned_source_file_count': 20,
                            'indexed_source_file_count': 19,
                            'unavailable_source_file_count': 1,
                            'matched_candidate_count': 50,
                            'returned_candidate_count': 12,
                            'omitted_candidate_count': 38,
                            'query_terms': ['bulk', 'diagnostic', 'words'],
                            'score': 'not_computed',
                            'parent_graph_used': False,
                        },
                    },
                    'parent_history': {
                        'workspace': d, 'source_state': 'ingested',
                        'indexed_thread_count': 1, 'indexed_message_count': 8,
                        'matched_message_count': 4, 'returned_citation_count': 1,
                        'omitted_message_count': 3,
                        'association': 'query-matched conversation only; no child-code link',
                        'currentness': 'history_snapshot', 'citations': [pointer],
                        'decision_history': {
                            'state': 'available', 'episode_count': 5,
                            'qualifying_report_count': 1, 'returned_report_count': 1,
                            'causality': 'not_established',
                            'child_candidate_link': 'not_established',
                            'reports': [{
                                'episode_id': 'conv-regression',
                                'reported_outcome': 'regression_report',
                                'query_similarity': 0.4,
                                'claim_status': 'source_reported_not_independently_verified',
                                'implementation_causality': 'not_established',
                                'independent_verification': 'not_established',
                                'candidate_binding': 'unbound',
                                'source_pointers': [{
                                    'thread_id': 'parent-thread',
                                    'turn_id': 'parent-turn',
                                    'message_id': 'parent-message',
                                    'text_sha256': 'a' * 64,
                                    'role': 'user',
                                }],
                            }],
                        },
                    },
                },
            }
            encoded = json.dumps(ordinary)
            facade._projections[projection_id] = (encoded, len(encoded.encode()))
            facade._projection_bytes = len(encoded.encode())
            facade.consult = lambda **_kwargs: dict(ordinary)

            card_reply = _dispatch(request('tools/call', {
                'name': 'pecs_consult',
                'arguments': {
                    'query': 'OpenCV grid extraction',
                    'response_view': 'locality_card.v1',
                },
            }), facade)
            card = json.loads(card_reply['result']['content'][0]['text'])
            self.assertEqual(card['response_view'], 'locality_card.v1')
            self.assertIn('PECS LOCALITY PROJECTION', card['human_readable_projection'])
            self.assertIn('evidence=not computed', card['human_readable_projection'])
            self.assertNotIn('relevance=not computed diagnostic', card['human_readable_projection'])
            self.assertIn(
                'app/feature.py::',
                card['human_readable_projection'],
            )
            self.assertIn(
                'L10-22#sha256:bbbbbbbbbbbb',
                card['human_readable_projection'],
            )
            self.assertIn('hits=opencv,grid', card['human_readable_projection'])
            self.assertLessEqual(len(card['human_readable_projection'].splitlines()), 6)
            self.assertEqual(card['candidates'][0]['candidate_id'], 'child-symbol-1')
            self.assertIsNone(card['candidates'][0]['relevance_score'])
            self.assertEqual(card['candidates'][0]['source_sha256_prefix'], 'b' * 16)
            self.assertEqual(card['candidates'][0]['source_ref']['file'], 'app/feature.py')
            self.assertEqual(card['candidates'][0]['source_ref']['line_range'], {'start': 10, 'end': 22})
            history_report = card['workspace_evidence_scope']['parent_history']['decision_history']['reports'][0]
            self.assertEqual(history_report['outcome'], 'regression_report')
            self.assertEqual(history_report['citation']['message_id'], 'parent-message')
            self.assertEqual(history_report['citation']['turn_id'], 'parent-turn')
            self.assertEqual(history_report['citation']['text_sha256'], 'a' * 64)
            self.assertIn('user-reported/unverified', card['human_readable_projection'])
            self.assertIn(
                'episode=conv-regression',
                card['human_readable_projection'],
            )
            self.assertEqual(len(history_report['citation']['text_sha256']), 64)
            card_v2_reply = _dispatch(request('tools/call', {
                'name': 'pecs_consult',
                'arguments': {
                    'query': 'OpenCV grid extraction',
                    'response_view': 'locality_card.v2',
                },
            }), facade)
            card_v2 = json.loads(card_v2_reply['result']['content'][0]['text'])
            self.assertEqual(card_v2['response_view'], 'locality_card.v2')
            self.assertEqual(card_v2['status'], 'partial')
            self.assertEqual(card_v2['candidates'][0]['candidate_id'], 'child-symbol-1')
            self.assertIsNone(card_v2['candidates'][0]['evidence_score'])
            self.assertIn('app/feature.py:10-22#sha256:bbbbbbbbbbbb',
                          card_v2['human_readable_projection'])
            self.assertIn('matched here grid,opencv', card_v2['human_readable_projection'])
            self.assertEqual(
                card_v2['history_evidence']['episodes'][0]['episode_id'],
                'conv-regression',
            )
            self.assertIn('projection_id', card_v2)
            self.assertIn('cause unknown', card_v2['human_readable_projection'])
            self.assertEqual(
                card['workspace_evidence_scope']['source_scan']['retained_candidates'],
                1,
            )
            self.assertEqual(
                card['workspace_evidence_scope']['source_scan']['unretained_matches'],
                49,
            )
            self.assertEqual(
                card['workspace_evidence_scope']['parent_history']['decision_history']
                    ['reports'][0]['citation']['message_id'],
                'parent-message',
            )
            self.assertEqual(
                card['candidate_coverage']['pagination_scope'],
                'retained_candidate_pool',
            )
            self.assertNotIn('query_terms', card['workspace_evidence_scope']['source_scan'])
            self.assertLessEqual(len(json.dumps(card).encode()), 3500)
            ordinary_reply = _dispatch(request('tools/call', {
                'name': 'pecs_consult',
                'arguments': {'query': 'OpenCV grid extraction'},
            }), facade)
            ordinary_summary_text = ordinary_reply['result']['content'][0]['text']
            ordinary_summary = json.loads(ordinary_summary_text)
            self.assertEqual(ordinary_summary['response_view'], 'consumer_summary.v1')
            self.assertEqual(ordinary_summary['status'], 'partial')
            self.assertLessEqual(len(ordinary_summary_text.encode()), 3000)
            self.assertNotIn('query_terms', ordinary_summary_text)
            self.assertNotIn('OpenCV grid extraction', ordinary_summary_text)
            legacy_reply = _dispatch(request('tools/call', {
                'name': 'pecs_consult',
                'arguments': {'query': 'OpenCV grid extraction', 'response_view': 'compact_ordinary.v2'},
            }), facade)
            legacy = json.loads(legacy_reply['result']['content'][0]['text'])
            self.assertEqual(legacy['response_view'], 'compact_ordinary.v2')
            detail = facade.projection(projection_id, candidate_id='child-symbol-1')
            self.assertEqual(detail['candidate']['node_id'], 'child-symbol-1')

    def test_locality_card_uses_candidate_evidence_and_current_projection_hash(self):
        candidate = {
            'node_id': 'PECS_ID:src.notes.NotesPanel.add_annotation',
            'file': 'src/notes.py',
            'probable_class': 'NotesPanel',
            'probable_method': 'add_annotation',
            'line_range': {'start': 20, 'end': 28},
            'projection_source_sha256': 'a' * 64,
            'integrity': 'pass',
            'evidence_score': {
                'value': 5,
                'matched_terms': ['notes', 'annotation'],
                'supporting_sources': ['physical_identity', 'static_topology'],
            },
        }
        ordinary = {
            'canonical_query': {'issue': 'notes annotation behavior'},
            'status': 'success',
            'locality_assessment': {
                'state': 'candidate', 'acceptance_state': 'not_established',
            },
            'runtime_targets': [candidate],
            'source_index': {'matched_symbol_count': 0},
            'advisory_localities': [],
            'conversation_episode_evidence': {
                'episodes': [], 'episode_candidate_count': 0,
            },
        }

        card = PECSServiceFacade.compact_locality_card_v1(
            ordinary, 'projection-notes'
        )

        text = card['human_readable_projection']
        self.assertIn('L20-28#sha256:aaaaaaaaaaaa', text)
        self.assertIn('evidence=5', text)
        self.assertIn('source matches=1', text)
        self.assertIn('static-topology citations=1', text)
        self.assertIn('comparative scores=5', text)
        self.assertNotIn('exact-source scores not computed', text)

    def test_locality_card_v1_withholds_file_only_and_ranks_symbols_by_evidence(self):
        def candidate(node_id, name, node_type, score, start):
            return {
                'node_id': node_id,
                'candidate_kind': 'current_source',
                'file': 'app/feature.py',
                'node_type': node_type,
                'probable_method': name if node_type == 'function' else '',
                'line_range': {'start': start, 'end': start + 4},
                'integrity': 'pass',
                'source_sha256': 'a' * 64,
                'evidence_score': {'value': score, 'supporting_sources': ['physical_identity']},
            }

        ordinary = {
            'canonical_query': {'issue': 'feature behavior'},
            'locality_assessment': {'state': 'insufficient_locality'},
            'source_candidates': [
                candidate('file-only', '', 'module', 46, 1),
                candidate('function-low', 'read_state', 'function', 14, 20),
                candidate('function-high', 'write_state', 'function', 17, 10),
            ],
        }
        card = PECSServiceFacade.compact_locality_card_v1(ordinary, 'projection-rank')
        rendered = card['human_readable_projection']
        self.assertNotIn('file-level symbol', rendered)
        self.assertNotIn('L1-5', rendered)
        self.assertLess(rendered.index('write_state'), rendered.index('read_state'))
        self.assertEqual(
            [item['candidate_id'] for item in card['candidates']],
            ['function-high', 'function-low'],
        )

    def test_locality_card_v2_keeps_exact_identifier_ahead_of_generic_overlap(self):
        def candidate(node_id, symbol, score, terms, exact=None):
            line_range = {'start': 10, 'end': 12}
            file = f'Qt/{node_id}.py'
            return {
                'node_id': node_id,
                'candidate_kind': 'nested_source_discovery',
                'file': file,
                'symbol_name': symbol,
                'line_range': line_range,
                'source_currentness': 'observed_current_at_consultation',
                'source_pointer': {
                    'file': file, 'line_range': line_range,
                    'source_sha256': (node_id[0] * 64),
                },
                'source_sha256': node_id[0] * 64,
                'matched_query_terms': terms,
                'exact_symbol_matches': [exact] if exact else [],
                'evidence_score': {
                    'value': score,
                    'matched_terms': terms,
                    'matched_context_dimensions': ['file', 'class', 'function'],
                    'supporting_sources': ['physical_identity'],
                },
            }

        generic = candidate(
            'selection', 'SelectionService.clear_selection', 5, ['selection']
        )
        exact = candidate(
            'rail', 'HighlightNavigationRail', 2,
            ['highlight', 'navigation', 'rail'], 'HighlightNavigationRail',
        )
        generic_two = candidate(
            'generic-two', 'SelectionService.restore_selection', 1, ['selection']
        )
        generic_three = candidate(
            'generic-three', 'SelectionService.focus_selection', 1, ['selection']
        )
        ordinary = {
            'canonical_query': {'issue': 'HighlightNavigationRail after changing selection'},
            'status': 'partial',
            'locality_assessment': {'state': 'insufficient_locality'},
            'nested_source_candidates': [generic, exact, generic_two, generic_three],
            'workspace_evidence_scope': {
                'source_workspace': '/workspace/Beta 2',
                'source_role': 'branch_or_test_child',
                'child_code': {'index': {'state': 'missing'}},
            },
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'exact-priority-test'
        )

        self.assertEqual(card['candidates'][0]['candidate_id'], 'rail')
        self.assertEqual(card['candidates'][0]['evidence_score'], 2)
        self.assertEqual(
            card['candidates'][0]['exact_symbol_matches'], ['HighlightNavigationRail']
        )
        self.assertIn('Exact identifier match: HighlightNavigationRail',
                      card['human_readable_projection'])
        self.assertIn('evidence score 2 (comparative)',
                      card['human_readable_projection'])
        self.assertIn('Implementation candidates: 3 of 4 shown.',
                      card['human_readable_projection'])
        self.assertIn('Candidate page handle: offset 3; includes behavioral evidence.',
                      card['human_readable_projection'])
        self.assertEqual(card['candidate_coverage']['returned'], 3)
        self.assertEqual(card['candidate_coverage']['total'], 4)
        self.assertEqual(card['candidate_coverage']['next_offset'], 3)

    def test_locality_card_v2_exposes_recency_lanes_and_citations(self):
        access_citation = {
            'artifact': '.pecs/ai_chat_history.json',
            'event_id': 'access-17',
            'source': 'cursor',
            'signal': 'ide_active_range',
            'producer': 'cursor_adapter',
            'observed_at': '2026-11-20T10:00:00+00:00',
            'file': 'app/ocr.py',
            'line_range': {'start': 20, 'end': 28},
            'source_sha256': 'a' * 64,
            'age_days': 0.5,
            'attribution': 'ide_adapter_reported',
        }
        mtime_citation = {
            'artifact': 'filesystem_mtime',
            'file': 'app/ocr.py',
            'source_sha256': 'a' * 64,
            'file_mtime_ns': 123456789,
            'file_modified_at': '2026-11-19T00:00:00+00:00',
            'age_days': 1.3,
            'scope': 'file_only',
            'attribution': 'filesystem_metadata',
        }
        candidate = {
            'node_id': 'PECS_ID:app.ocr.OcrEngine.extract_table',
            'file': 'app/ocr.py',
            'probable_class': 'OcrEngine',
            'probable_method': 'extract_table',
            'node_type': 'function',
            'line_range': {'start': 20, 'end': 28},
            'source_pointer': {
                'file': 'app/ocr.py',
                'line_range': {'start': 20, 'end': 28},
                'source_sha256': 'a' * 64,
            },
            'evidence_score': {
                'value': 8,
                'matched_terms': ['ocr', 'table'],
                'supporting_sources': [
                    'physical_identity', 'recent_locality_access', 'recent_edit',
                ],
                'sources': {
                    'recent_locality_access': {
                        'state': 'supported',
                        'citations': [access_citation],
                    },
                    'recent_edit': {
                        'state': 'supported',
                        'scope': 'file_only',
                        'citations': [mtime_citation],
                    },
                },
            },
        }
        ordinary = {
            'canonical_query': {'issue': 'OCR table extraction'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [candidate],
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'recency-citation-test'
        )

        projected = card['candidates'][0]['recency_evidence']
        self.assertEqual(projected['access']['scope'], 'candidate_range')
        self.assertEqual(projected['access']['citations'][0]['event_id'], 'access-17')
        self.assertEqual(projected['edit']['scope'], 'file_only')
        self.assertEqual(
            projected['edit']['citations'][0]['artifact'], 'filesystem_mtime'
        )
        rendered = card['human_readable_projection']
        self.assertIn('access=candidate_range 0.5d [access-17]', rendered)
        self.assertIn('edit=file_only 1.3d [filesystem_mtime]', rendered)

    def test_locality_card_v2_does_not_render_class_name_as_method(self):
        ordinary = {
            'canonical_query': {'issue': 'OpenCV table grid extraction'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [{
                'node_id': 'PECS_ID:Qt.notes._TableGridCell',
                'node_type': 'class',
                'file': 'Qt/notes/notes_text_editor.py',
                'probable_class': '_TableGridCell',
                'probable_method': '',
                'method_name': '_TableGridCell',
                'line_range': {'start': 65, 'end': 77},
                'source_currentness': 'verified_current_source',
                'source_pointer': {
                    'file': 'Qt/notes/notes_text_editor.py',
                    'line_range': {'start': 65, 'end': 77},
                    'source_sha256': 'a' * 64,
                },
                'evidence_score': {
                    'value': 4,
                    'matched_terms': ['grid', 'table'],
                    'supporting_sources': ['physical_identity'],
                },
            }],
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'class-symbol-test'
        )

        self.assertIn('_TableGridCell', card['human_readable_projection'])
        self.assertNotIn('_TableGridCell._TableGridCell',
                         card['human_readable_projection'])
        self.assertIn('→ _TableGridCell;', card['human_readable_projection'])

    def test_exact_source_copy_ties_prefer_shallower_path_without_deduplicating(self):
        def candidate(node_id, file):
            line_range = {"start": 21, "end": 192}
            return {
                "node_id": node_id,
                "candidate_kind": "current_source",
                "file": file,
                "symbol_name": "HighlightNavigationRail",
                "line_range": line_range,
                "source_currentness": "observed_current_at_consultation",
                "source_pointer": {
                    "file": file, "line_range": line_range,
                    "source_sha256": "a" * 64,
                },
                "source_sha256": "a" * 64,
                "exact_symbol_matches": ["HighlightNavigationRail"],
                "evidence_score": {
                    "value": 2,
                    "supporting_sources": ["physical_identity"],
                },
            }

        ordinary = {
            "canonical_query": {"issue": "HighlightNavigationRail"},
            "status": "partial",
            "locality_assessment": {"state": "insufficient_locality"},
            "source_candidates": [
                candidate("backup", "Beta 2 backup 20261113/Qt/highlight_navigation_overlay.py"),
                candidate("branch", "Beta 2/Qt/highlight_navigation_overlay.py"),
                candidate("root", "Qt/highlight_navigation_overlay.py"),
            ],
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, "physical-copy-tie-test"
        )

        self.assertEqual(
            [item["candidate_id"] for item in card["candidates"]],
            ["root", "branch", "backup"],
        )
        self.assertEqual(card["candidate_coverage"]["total"], 3)

    def test_locality_card_v2_reports_parent_history_when_child_history_is_empty(self):
        pointer = {
            'thread_id': 'parent-thread', 'turn_id': 'turn-7',
            'message_id': 'message-7', 'text_sha256': 'd' * 64,
            'role': 'user',
        }
        ordinary = {
            'canonical_query': {'issue': 'OpenCV table grid extraction'},
            'status': 'partial',
            'locality_assessment': {'state': 'insufficient_locality'},
            'conversation_episode_evidence': {
                'source_state': 'no_conversations_ingested',
                'episodes': [], 'episode_candidates': 0,
            },
            'workspace_evidence_scope': {
                'source_workspace': '/workspace/Beta 2',
                'relationship': 'nested_child',
                'source_role': 'branch_or_test_child',
                'source_role_basis': 'explicit_parent_history_user_message',
                'source_role_pointer': pointer,
                'child_code': {'index': {'state': 'missing'}},
                'parent_history': {
                    'workspace': '/workspace/auto-toc',
                    'source_state': 'ingested',
                    'indexed_thread_count': 2,
                    'indexed_message_count': 10,
                    'association': 'query-matched conversation only; no child-code link',
                    'decision_history': {
                        'reports': [{
                            'episode_id': 'conv-parent-regression',
                            'reported_outcome': 'regression_report',
                            'citation': pointer,
                            'source_pointers': [pointer],
                            'candidate_binding': 'unbound',
                            'implementation_causality': 'not_established',
                        }],
                    },
                },
            },
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'parent-history-availability-test'
        )

        self.assertEqual(card['history_evidence']['source_state'], 'ingested')
        self.assertEqual(
            card['history_evidence']['source_scope'], 'parent_workspace'
        )
        self.assertEqual(
            card['workspace_evidence_scope']['parent_history']['workspace'],
            '/workspace/auto-toc',
        )
        self.assertIn('Parent history: user-reported',
                      card['human_readable_projection'])
        self.assertIn(
            'Scope: Beta 2 (branch_or_test_child); locality=insufficient_locality; '
            'role source parent-thread/turn-7/message-7.',
            card['human_readable_projection'],
        )
        self.assertEqual(
            card['history_evidence']['candidate_linkage'], 'not_established'
        )
        self.assertEqual(
            card['history_evidence']['episodes'][0]['episode_id'],
            'conv-parent-regression',
        )
        self.assertEqual(
            card['history_evidence']['detail_selector'],
            'pecs_projection episode_id',
        )
        self.assertEqual(
            card['history_evidence']['implementation_causality'],
            'not_established',
        )

    def test_locality_card_v2_surfaces_unclassified_exact_history_records(self):
        candidate_id = 'PECS_ID:app.notes.NotesPanel.refresh_notes'
        def record(turn, message, digest):
            return {
                'role': 'user',
                'source_reported_outcome': None,
                'independent_verification': 'not_established',
                'source_pointer': {
                    'thread_id': 'notes-thread', 'turn_id': turn,
                    'message_id': message, 'text_sha256': digest * 64,
                },
            }
        candidate = {
            'node_id': candidate_id,
            'candidate_kind': 'current_source',
            'file': 'app/notes_panel.py',
            'probable_class': 'NotesPanel',
            'probable_method': 'refresh_notes',
            'line_range': {'start': 10, 'end': 15},
            'integrity': 'pass',
            'source_currentness': 'observed_current_at_consultation',
            'source_sha256': 'a' * 64,
            'source_pointer': {
                'file': 'app/notes_panel.py',
                'line_range': {'start': 10, 'end': 15},
                'source_sha256': 'a' * 64,
            },
            'matched_query_terms': ['notes', 'refresh'],
            'evidence_score': {
                'value': 4, 'matched_terms': ['notes', 'refresh'],
                'supporting_sources': ['physical_identity'],
            },
            'candidate_bound_evidence': {
                'candidate_node_id': candidate_id,
                'evidence_coverage': {'static_topology': {'state': 'available'}},
                'historical_evidence': {
                    'state': 'available',
                    'records': [record('t0', 'm0', 'b'), record('t1', 'm1', 'c')],
                    'episodes': [],
                },
            },
        }
        ordinary = {
            'canonical_query': {'issue': 'notes refresh quality'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [candidate],
            'conversation_episode_evidence': {
                'source_state': 'ingested', 'episodes': [], 'episode_candidates': 0,
            },
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'unclassified-history-test'
        )

        self.assertIn('Candidate-linked history: 2 source message(s); outcome unclassified',
                      card['human_readable_projection'])
        citations = card['candidates'][0]['history_citations']
        self.assertEqual([item['source_pointer']['message_id'] for item in citations],
                         ['m0', 'm1'])
        self.assertTrue(all(item['role'] == 'user' for item in citations))
        self.assertTrue(all(item['verification'] == 'not_established'
                            for item in citations))

    def test_locality_card_v2_keeps_query_selected_unclassified_episode_with_rejection(self):
        ordinary = {
            'canonical_query': {'issue': 'OpenCV cell-bounds extraction'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'conversation_episode_evidence': {
                'source_state': 'ingested',
                'episodes': [
                    {
                        'episode_id': 'rejected-opencv-attempt',
                        'reported_outcome': 'user_reported_regression',
                        'causality_assessment': {
                            'state': 'user_reported_regression',
                            'reported_outcome': 'user_reported_regression',
                            'claim_status': 'source_reported_not_independently_verified',
                            'implementation_causality': 'not_established',
                        },
                        'pairing': {
                            'query_similarity': 0.2111,
                            'subject_transition': 'subject_shift_within_thread',
                        },
                        'candidate_binding': {
                            'state': 'unbound', 'object_ids': [],
                        },
                        'source_pointers': [{
                            'role': 'user', 'thread_id': 'opencv-thread',
                            'turn_id': 'turn-10', 'message_id': 'message-10',
                            'text_sha256': 'a' * 64,
                        }],
                    },
                    {
                        'episode_id': 'open-opencv-investigation',
                        'reported_outcome': 'none_classified',
                        'source_pointers': [{
                            'role': 'user', 'thread_id': 'opencv-thread',
                            'turn_id': 'turn-11', 'message_id': 'message-11',
                            'text_sha256': 'b' * 64,
                        }],
                    },
                ],
            },
        }

        card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'mixed-history-test'
        )

        episodes = card['history_evidence']['episodes']
        rejected = next(
            item for item in episodes
            if item['episode_id'] == 'rejected-opencv-attempt'
        )
        self.assertEqual(
            rejected['reported_outcome'], 'user_reported_regression'
        )
        self.assertTrue(any(
            item['episode_id'] == 'open-opencv-investigation'
            and item['reported_outcome'] == 'unclassified'
            for item in episodes
        ))
        self.assertIn('unclassified [open-opencv-investigation]',
                      card['human_readable_projection'])
        self.assertIn('user-reported regression [rejected-opencv-attempt]',
                      card['human_readable_projection'])
        self.assertIn('source opencv-thread/turn-10/message-10',
                      card['human_readable_projection'])
        self.assertIn('retrieval-only similarity=0.21',
                      card['human_readable_projection'])
        self.assertIn('subject shift within thread',
                      card['human_readable_projection'])
        self.assertIn('candidate unbound', card['human_readable_projection'])
        self.assertIn('cause unknown', card['human_readable_projection'])
        self.assertEqual(rejected['query_similarity'], 0.2111)
        self.assertEqual(
            rejected['source_pointer'],
            {
                'thread_id': 'opencv-thread',
                'turn_id': 'turn-10',
                'message_id': 'message-10',
                'text_sha256': 'a' * 64,
                'role': 'user',
            },
        )
        self.assertEqual(
            rejected['subject_transition'], 'subject_shift_within_thread'
        )

    def test_locality_card_v2_candidates_expose_physical_and_topology_citations(self):
        candidate_id = 'PECS_ID:app.grid.extract_cells'
        candidate = {
            'node_id': candidate_id,
            'candidate_kind': 'current_source',
            'file': 'app/grid.py',
            'probable_method': 'extract_cells',
            'line_range': {'start': 20, 'end': 34},
            'source_pointer': {
                'file': 'app/grid.py',
                'line_range': {'start': 20, 'end': 34},
                'source_sha256': 'a' * 64,
            },
            'integrity': 'pass',
            'evidence_score': {
                'value': 5,
                'matched_terms': ['grid', 'cells'],
                'supporting_sources': ['physical_identity', 'static_topology'],
                'sources': {
                    'static_topology': {
                        'state': 'supported',
                        'citations': [{'artifact': '.pecs/locality_index.json'}],
                    },
                },
            },
            'candidate_bound_evidence': {
                'clusters': [{
                    'cluster_id': 'cluster-grid-1',
                    'evidence_artifact_refs': ['.pecs/locality_index.json'],
                }],
                'evidence_coverage': {
                    'runtime_observation': {
                        'state': 'unknown',
                        'detail_ref': {
                            'artifact': '.pecs/runtime_topology_snapshots/latest_snapshot.json',
                        },
                    },
                },
            },
        }
        card = PECSServiceFacade.compact_locality_card_v2({
            'canonical_query': {'issue': 'OpenCV grid extraction'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [candidate],
        }, 'candidate-citations-test')

        projected = card['candidates'][0]
        self.assertIn(
            'app/grid.py:20-34#sha256:aaaaaaaaaaaa',
            card['human_readable_projection'],
        )
        self.assertEqual(projected['static_topology_citations'], [
            {'cluster_id': 'cluster-grid-1',
             'artifact': '.pecs/locality_index.json'},
        ])
        self.assertFalse(any(
            'runtime_topology' in citation.get('artifact', '')
            for citation in projected['static_topology_citations']
        ))

    def test_locality_card_v2_labels_test_functions_as_behavioral_evidence(self):
        candidate = {
            'node_id': 'PECS_SOURCE_ID:test_ocr.cancellation',
            'candidate_kind': 'nested_source_discovery',
            'file': 'tests/test_ocr_scope_cancel_integrity.py',
            'probable_class': 'TestCloseDuringOcr',
            'probable_method': 'test_slow_cancellation_is_reported_not_killed',
            'node_type': 'function',
            'line_range': {'start': 448, 'end': 459},
            'source_pointer': {
                'file': 'tests/test_ocr_scope_cancel_integrity.py',
                'line_range': {'start': 448, 'end': 459},
                'source_sha256': 'c' * 64,
            },
            'evidence_score': {'value': 8, 'matched_terms': ['ocr', 'reported']},
        }
        projection = {
            'canonical_query': {'issue': 'OCR cancellation is reported'},
            'status': 'partial',
            'locality_assessment': {'state': 'insufficient_locality'},
            'nested_source_candidates': [candidate],
        }
        v1_card = PECSServiceFacade.compact_locality_card_v1(projection, 'test-evidence-v1')
        card = PECSServiceFacade.compact_locality_card_v2(projection, 'test-evidence-label')

        self.assertEqual(len(v1_card['candidates']), 1)
        self.assertEqual(card['candidates'], [])
        self.assertEqual(
            card['implementation_candidate_state'], 'none_supported'
        )
        self.assertEqual(
            card['behavioral_evidence'][0]['candidate_role'], 'test_evidence'
        )
        self.assertIn(
            'No supported implementation candidate identified',
            card['human_readable_projection'],
        )
        self.assertIn(
            'behavioral evidence, not an implementation candidate.',
            card['human_readable_projection'],
        )
        self.assertIn('test_ocr_scope_cancel_integrity.py:448-459',
                      card['human_readable_projection'])

    def test_locality_card_v2_labels_backup_and_nested_paths_without_assigning_role(self):
        backup = {
            'node_id': 'PECS_SOURCE_ID:backup.grid_extract',
            'file': 'Beta 2 backup 20261113/grid_overlay_manager.py',
            'probable_method': 'extract_grid',
            'line_range': {'start': 10, 'end': 20},
            'evidence_score': {'value': 3, 'matched_terms': ['grid']},
        }
        child = {
            'node_id': 'PECS_SOURCE_ID:beta2.grid_overlay',
            'file': 'Beta 2/grid_overlay_manager.py',
            'probable_method': 'set_lines',
            'line_range': {'start': 30, 'end': 40},
            'evidence_score': {'value': 2, 'matched_terms': ['grid']},
        }
        card = PECSServiceFacade.compact_locality_card_v2({
            'canonical_query': {'issue': 'grid extraction'},
            'status': 'success',
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [backup, child],
        }, 'path-scope-test')

        self.assertEqual(
            card['candidates'][0]['source_scope'],
            'backup/archive path; active authority unverified',
        )
        self.assertEqual(
            card['candidates'][1]['source_scope'],
            'Beta 2 subfolder; possible branch/test copy by path label; role/version unverified',
        )
        self.assertIn(
            'backup/archive path; active authority unverified',
            card['human_readable_projection'],
        )
        self.assertIn('Beta 2 subfolder; possible branch/test copy by path label; role/version unverified',
                      card['human_readable_projection'])

    def test_compact_ordinary_v2_exposes_backup_history_and_next_path_roles(self):
        def source(node_id, file_path, rank, score):
            return {
                'node_id': node_id,
                'candidate_kind': 'current_source',
                'file': file_path,
                'probable_class': 'Candidate',
                'probable_method': 'run',
                'line_range': {'start': rank, 'end': rank + 1},
                'evidence_rank': rank,
                'evidence_score': {'value': score, 'matched_terms': ['annotation']},
                'source_currentness': 'verified_current_source',
            }

        ordinary = {
            'canonical_query': {'issue': 'annotation behavior'},
            'status': 'partial',
            'locality_assessment': {'state': 'insufficient_locality'},
            'source_candidates': [
                source('backup-test', 'Beta 2 backup 20261113/tests/test_opacity.py', 3, 9),
                source('history-copy', 'History/13f3e9c6/2rye.py', 2, 7),
                source('next-copy', 'src/notes_next.py', 1, 4),
            ],
        }

        compact = PECSServiceFacade.compact_ordinary_response_v2(
            ordinary, 'path-role-contract-test'
        )

        self.assertEqual(
            [item['candidate_id'] for item in compact['candidates']],
            ['history-copy', 'next-copy', 'backup-test'],
        )
        self.assertEqual(
            compact['candidates'][0]['candidate_roles'],
            ['history_snapshot_path'],
        )
        self.assertEqual(
            compact['candidates'][1]['candidate_roles'], ['next_variant_path']
        )
        self.assertEqual(
            compact['candidates'][2]['candidate_roles'],
            ['test_evidence', 'backup_path'],
        )
        self.assertEqual(
            [item['evidence_score']['value'] for item in compact['candidates']],
            [7, 4, 9],
        )

        payload = json.dumps(ordinary, separators=(',', ':'))
        facade = PECSServiceFacade(str(Path.cwd()))
        facade._projections['path-role-detail-test'] = (
            payload, len(payload.encode('utf-8'))
        )
        facade._projection_bytes = len(payload.encode('utf-8'))
        page = facade.projection(
            'path-role-detail-test', candidate_offset=0, candidate_limit=3
        )
        self.assertEqual(
            [item['node_id'] for item in page['candidates']],
            [item['candidate_id'] for item in compact['candidates']],
        )
        self.assertEqual(
            [item['candidate_roles'] for item in page['candidates']],
            [
                ['history_snapshot_path'],
                ['next_variant_path'],
                ['test_evidence', 'backup_path'],
            ],
        )
        detail = facade.projection(
            'path-role-detail-test', candidate_id='backup-test'
        )
        self.assertEqual(
            detail['candidate']['candidate_roles'],
            ['test_evidence', 'backup_path'],
        )

    def test_nested_parent_history_feedback_is_attributed_and_never_causal(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            history_adapter = Mock()
            history_adapter.conversation_history_index = {
                'threads': {
                    'history-thread': {
                        'title': 'OpenCV grid extraction',
                        'events': [
                            {
                                'role': 'assistant', 'turn_id': 'paired-turn',
                                'message_id': 'assistant-message',
                                'text': 'I changed the OpenCV grid extraction.',
                                'thread_complete': True,
                            },
                            {
                                'role': 'user', 'turn_id': 'paired-turn',
                                'message_id': 'user-message',
                                'text': 'The OpenCV grid extraction broke again.',
                                'sha256': hashlib.sha256(
                                    b'The OpenCV grid extraction broke again.'
                                ).hexdigest(),
                                'thread_complete': True,
                            },
                        ],
                    },
                },
            }
            with patch(
                'integrations.pecs_pro_query_adapter.PECSProQueryAdapter',
                return_value=history_adapter,
            ):
                result = facade._parent_history_decision_reports('OpenCV grid extraction')
            self.assertEqual(result['returned_report_count'], 1)
            report = result['reports'][0]
            self.assertEqual(report['reported_outcome'], 'regression_report')
            self.assertEqual(report['candidate_binding'], 'unbound')
            self.assertEqual(report['implementation_causality'], 'not_established')
            self.assertEqual(report['independent_verification'], 'not_established')
            self.assertEqual(
                {pointer['role'] for pointer in report['source_pointers']},
                {'assistant', 'user'},
            )
            self.assertEqual(report['episode_detail']['episode_id'], report['episode_id'])

    def test_nested_parent_history_omits_low_similarity_unbound_but_keeps_exact_binding(self):
        query = 'The HighlightNavigationRail appears in the wrong place after changing a selection.'
        low_text = (
            'Bug report 2: in notes module, the table text is broken. In Main App PDF Viewer, '
            'the icons are wrong and the left dock appears in the wrong place after selection.'
        )
        bound_text = 'The HighlightNavigationRail broke after changing a selection.'
        episodes = []
        threads = {}
        for label, text, binding in (
            ('unbound-low', low_text, {'state': 'unbound', 'object_ids': []}),
            ('bound-low', bound_text, {
                'state': 'exact_object_ids_present', 'object_ids': ['object:HighlightNavigationRail'],
            }),
        ):
            digest = hashlib.sha256(text.encode()).hexdigest()
            thread_id = 'thread-' + label
            turn_id = 'turn-' + label
            message_id = 'message-' + label
            threads[thread_id] = {'events': [{
                'role': 'user', 'turn_id': turn_id, 'message_id': message_id,
                'text': text, 'sha256': digest, 'thread_complete': True,
            }]}
            episodes.append({
                'episode_id': 'conv-' + label,
                'causality_assessment': {'reported_outcome': 'regression_report'},
                'reaction_signals': [{'type': 'regression_report'}],
                'pairing': {'query_similarity': 0.0577, 'basis': 'explicit_reply_or_same_turn'},
                'candidate_binding': binding,
                'events': [{
                    'role': 'user',
                    'source_pointer': {
                        'thread_id': thread_id, 'turn_id': turn_id,
                        'message_id': message_id, 'text_sha256': digest,
                    },
                }],
            })
        adapter = Mock()
        adapter.conversation_history_index = {'threads': threads}
        with patch(
            'integrations.pecs_pro_query_adapter.PECSProQueryAdapter',
            return_value=adapter,
        ), patch(
            'integrations.conversation_episodes.build_conversation_episodes',
            return_value={'episodes': episodes},
        ):
            result = PECSServiceFacade('/')._parent_history_decision_reports(query)
        self.assertEqual(result['low_relevance_unbound_omitted'], 1)
        self.assertEqual(
            [report['episode_id'] for report in result['reports']],
            ['conv-bound-low'],
        )
        self.assertLess(
            result['reports'][0]['query_similarity'], 0.10,
            'candidate-bound history remains available below the unbound threshold',
        )

    def test_unbound_below_threshold_is_card_omitted_but_history_selector_retrieves_it(self):
        query = "The HighlightNavigationRail appears in the wrong place after changing a selection."
        report = {
            "episode_id": "notes-pdf-low-relevance",
            "reported_outcome": "regression_report",
            "query_similarity": 0.0577,
            "candidate_binding": "unbound",
            "reaction_signals": [{"type": "regression_report", "source_reported": True}],
            "source_pointers": [{
                "role": "user", "thread_id": "thread-notes-pdf",
                "turn_id": "turn-notes-pdf", "message_id": "message-notes-pdf",
                "text_sha256": "a" * 64,
            }],
        }
        episode_detail = {
            "episode_id": report["episode_id"],
            "events": [{"role": "user", "source_pointer": {
                "thread_id": "thread-notes-pdf", "turn_id": "turn-notes-pdf",
                "message_id": "message-notes-pdf", "text_sha256": "a" * 64,
            }}],
        }
        report["episode_detail"] = episode_detail
        episode_detail["pairing"] = {"query_similarity": 0.0577}
        unreported_episode_id = "notes-pdf-unreported-low-relevance"
        unreported_pointer = {
            "role": "user", "thread_id": "thread-notes-pdf",
            "turn_id": "turn-notes-pdf", "message_id": "message-notes-pdf-2",
            "text_sha256": "b" * 64,
        }
        unreported_episode = {
            "episode_id": unreported_episode_id,
            "pairing": {"query_similarity": 0.04},
            "candidate_binding": {"state": "unbound"},
            "user_source_pointer": unreported_pointer,
        }
        with tempfile.TemporaryDirectory() as workspace_dir:
            ordinary = {
                "canonical_query": {"issue": query},
                "workspace_root": workspace_dir,
                "locality_assessment": {"state": "insufficient_locality", "acceptance_state": "not_established"},
                "workspace_evidence_scope": {"source_workspace": workspace_dir, "source_role": "parent_workspace",
                    "parent_history": {"source_state": "ingested", "decision_history": {
                        "reports": [report], "low_relevance_unbound_omitted": 1,
                    }}},
                "conversation_episode_evidence": {
                    "episodes": [episode_detail, unreported_episode],
                },
            }
            facade = PECSServiceFacade(workspace_dir)
            projection_id = "history-filter-test"
            encoded = json.dumps(ordinary)
            facade._projections[projection_id] = (encoded, len(encoded.encode("utf-8")))
            v2 = facade.compact_locality_card_v2(ordinary, projection_id)
            v3 = facade.compact_locality_card_v3(ordinary, projection_id, workspace_dir)
            self.assertNotIn(report["episode_id"], v2["human_readable_projection"])
            self.assertIn("History: ingested", v2["human_readable_projection"])
            self.assertNotIn(report["episode_id"], v3["human_readable_projection"])
            self.assertIn(
                report["episode_id"],
            [item["episode_id"] for item in v3["history_evidence"]["detail_selectors"]],
            )
            unreported_selector = next(
                item for item in v3["history_evidence"]["detail_selectors"]
                if item["episode_id"] == unreported_episode_id
            )
            self.assertEqual(
                unreported_selector["availability"], "drill_down_only_low_relevance",
            )
            self.assertEqual(
                unreported_selector["source_pointer"]["message_id"],
                unreported_pointer["message_id"],
            )
            detail = facade.projection(projection_id, episode_id=report["episode_id"])
            self.assertEqual(detail["episodes"][0]["episode"]["episode_id"], report["episode_id"])

    def test_unbound_history_cutoff_is_strict_and_keeps_candidate_bound_reports(self):
        query = "HighlightNavigationRail page position"
        episodes = []
        events = []
        for label, relevance, binding in (
            ("below", 0.0999, {"state": "unbound", "object_ids": []}),
            ("boundary", 0.10, {"state": "unbound", "object_ids": []}),
            ("bound", 0.0577, {"state": "exact_object_ids_present", "object_ids": ["rail-id"]}),
        ):
            text = f"The HighlightNavigationRail {label} selection report broke."
            digest = hashlib.sha256(text.encode()).hexdigest()
            message_id = f"message-{label}"
            events.append({"role": "user", "turn_id": label, "message_id": message_id,
                           "text": text, "sha256": digest})
            episodes.append({
                "episode_id": f"episode-{label}",
                "causality_assessment": {"reported_outcome": "regression_report"},
                "reaction_signals": [{"type": "regression_report"}],
                "pairing": {"query_similarity": relevance},
                "candidate_binding": binding,
                "events": [{"role": "user", "source_pointer": {
                    "thread_id": "thread-cutoff", "turn_id": label,
                    "message_id": message_id, "text_sha256": digest,
                }}],
            })
        with tempfile.TemporaryDirectory() as workspace:
            facade = PECSServiceFacade(workspace)
            with patch("integrations.pecs_pro_query_adapter.PECSProQueryAdapter") as adapter, patch(
                "integrations.conversation_episodes.build_conversation_episodes",
                return_value={"episodes": episodes},
            ):
                adapter.return_value.conversation_history_index = {"threads": {
                    "thread-cutoff": {"events": events},
                }}
                result = facade._parent_history_decision_reports(query)
        self.assertEqual(result["low_relevance_unbound_omitted"], 1)
        self.assertEqual(
            {item["episode_id"] for item in result["reports"]},
            {"episode-bound", "episode-boundary"},
        )

    def test_nested_parent_history_prefers_cited_packaging_instruction_to_other_reactions(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            adapter = Mock()
            threads = {}
            for label, user_text in (
                ("selection", "The PDF viewer selection broke when opening the .atwp."),
                ("notes", "The portfolio Notes view works now."),
                ("package", "Project assets should be saved in the outer .atwp package instead."),
            ):
                threads[label] = {"title": "Workspace changes", "events": [
                    {"role": "user", "turn_id": "1", "message_id": label, "text": user_text,
                     "sha256": hashlib.sha256(user_text.encode()).hexdigest()},
                    {"role": "assistant", "turn_id": "1", "message_id": label + "-reply",
                     "text": "Inspect the project package, Notes and PDF viewer selection."},
                ]}
            adapter.conversation_history_index = {"threads": threads}
            with patch("integrations.pecs_pro_query_adapter.PECSProQueryAdapter", return_value=adapter):
                result = facade._parent_history_decision_reports(
                    "Where does Workspace Save Project write the outer .atwp package?",
                )
            self.assertEqual(len(result["reports"]), 1)
            report = result["reports"][0]
            self.assertEqual(report["source_pointers"][0]["message_id"], "package")
            self.assertEqual(report["source_match"], ["project package write"])
            self.assertEqual(report["implementation_causality"], "not_established")

    def test_parent_history_episode_detail_is_selectively_retrievable(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            projection_id = 'nested-history-projection'
            episode = {
                'episode_id': 'parent-episode-1',
                'causality_assessment': {
                    'reported_outcome': 'regression_report',
                    'implementation_causality': 'not_established',
                },
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'projection_id': projection_id,
                'status': 'partial',
                'locality_assessment': {'state': 'insufficient_locality'},
                'workspace_evidence_scope': {
                    'parent_history': {
                        'decision_history': {
                            'reports': [{
                                'episode_id': 'parent-episode-1',
                                'reported_outcome': 'regression_report',
                                'episode_detail': episode,
                            }],
                        },
                    },
                },
            }
            encoded = json.dumps(ordinary)
            facade._projections[projection_id] = (encoded, len(encoded.encode()))
            facade._projection_bytes = len(encoded.encode())

            compact = facade.compact_ordinary_response_v2(ordinary, projection_id)
            compact_report = compact['workspace_evidence_scope']['parent_history']['decision_history']['reports'][0]
            self.assertNotIn('episode_detail', compact_report)
            detail = facade.projection(projection_id, episode_id='parent-episode-1')
            self.assertEqual(detail['episodes'][0]['episode'], episode)


    def test_validated_child_workspace_argument_reaches_facade(self):
        facade = Mock()
        facade.consult_validated.return_value = {'status': 'failed'}
        response = _dispatch(request('tools/call', {
            'name': 'pecs_consult_validated',
            'arguments': {
                'query': 'Notes.',
                'source_workspace_root': '/parent/Beta 2',
            },
        }), facade)
        self.assertFalse(response['result']['isError'])
        facade.consult_validated.assert_called_once_with(
            query='Notes.',
            profile='medium',
            acceptance_threshold=0.70,
            source_workspace_root='/parent/Beta 2',
        )

    def test_selective_projection_arguments_reach_the_facade(self):
        facade = Mock()
        result = {'schema': 'pecs.projection_detail.v1', 'candidate': {'node_id': 'node-a'}}
        facade.projection.return_value = result
        response = _dispatch(request('tools/call', {
            'name': 'pecs_projection',
            'arguments': {'projection_id': 'projection-1', 'candidate_id': 'node-a'},
        }), facade)
        self.assertFalse(response['result']['isError'])
        self.assertEqual(json.loads(response['result']['content'][0]['text']), result)
        facade.projection.assert_called_once_with(
            projection_id='projection-1',
            candidate_id='node-a',
            episode_id='',
            source_thread_id='',
            source_turn_id='',
            source_message_id='',
            source_sha256='',
        )

    def test_ordinary_history_relevance_keeps_boundary_and_candidate_binding(self):
        from integrations.pecs_service_facade import _ordinary_history_relevance

        self.assertFalse(_ordinary_history_relevance({
            "candidate_binding": "unbound", "query_similarity": 0.0999,
        }))
        self.assertTrue(_ordinary_history_relevance({
            "candidate_binding": "unbound", "query_similarity": 0.10,
        }))
        self.assertTrue(_ordinary_history_relevance({
            "candidate_binding": {"state": "exact_object_ids_present", "object_ids": ["rail-id"]},
            "query_similarity": 0.0577,
        }))

    def test_candidate_page_arguments_reach_the_facade(self):
        facade = Mock()
        facade.projection.return_value = {'schema': 'pecs.projection_detail.v1'}
        reply = _dispatch(request('tools/call', {
            'name': 'pecs_projection',
            'arguments': {
                'projection_id': 'projection-1',
                'candidate_offset': 3,
                'candidate_limit': 3,
            },
        }), facade)
        self.assertFalse(reply['result']['isError'])
        facade.projection.assert_called_once_with(
            projection_id='projection-1',
            candidate_offset=3,
            candidate_limit=3,
            candidate_id='',
            episode_id='',
            source_thread_id='',
            source_turn_id='',
            source_message_id='',
            source_sha256='',
        )

    def test_invalid_arguments_do_not_invoke_engine(self):
        facade = Mock()
        for arguments in ({}, {'query': ''}, {'query': 7}, {'query': 'Notes', 'profile': 'invalid'},
                          {'query': 'Notes', 'workspace_root': '/elsewhere'},
                          {'query': 'Notes', 'acceptance_threshold': True},
                          {'query': 'Notes', 'acceptance_threshold': float('nan')},
                          {'query': 'Notes', 'acceptance_threshold': 1.01}):
            with self.subTest(arguments=arguments):
                reply = _dispatch(request('tools/call', {'name': 'pecs_consult_validated', 'arguments': arguments}), facade)
                self.assertEqual(reply['error']['code'], -32602)
        self.assertEqual(facade.mock_calls, [])

    def test_real_stdio_startup_parse_error_and_clean_eof(self):
        with tempfile.TemporaryDirectory(prefix='PECS MCP space ') as d:
            messages = [request('initialize', {'protocolVersion': '2024-11-05'}),
                        {'jsonrpc': '2.0', 'method': 'notifications/initialized'},
                        request('ping', ident=2), request('tools/list', ident=3),
                        request('tools/call', {'name': 'pecs_health'}, ident=4)]
            data = '{invalid}\n' + '\n'.join(json.dumps(m) for m in messages) + '\n'
            result = subprocess.run([sys.executable, '-B', '-m', 'integrations.pecs_mcp_server', d],
                                    input=data, text=True, capture_output=True, timeout=20)
            self.assertEqual(result.returncode, 0, result.stderr)
            replies = [json.loads(line) for line in result.stdout.splitlines()]
            self.assertEqual([v['id'] for v in replies], [None, 1, 2, 3, 4])
            self.assertEqual(replies[0]['error']['code'], -32700)
            health = json.loads(replies[-1]['result']['content'][0]['text'])
            self.assertEqual(health['workspace'], str(Path(d).resolve()))
            self.assertFalse(health['daemon_running'])

    def test_downstream_stdout_is_not_protocol_output(self):
        from integrations.pecs_mcp_server import main
        facade = Mock()
        def noisy():
            print('diagnostic noise')
            return {'ok': True}
        facade.health.side_effect = noisy
        messages = [request('initialize'), {'jsonrpc':'2.0','method':'notifications/initialized'},
                    request('tools/call', {'name':'pecs_health'}, 2)]
        out, err = io.StringIO(), io.StringIO()
        with patch('integrations.pecs_mcp_server.PECSServiceFacade', return_value=facade), \
             patch.object(sys, 'argv', ['pecs-mcp']), patch.object(sys, 'stdin', io.StringIO('\n'.join(map(json.dumps,messages)))), \
             patch.object(sys, 'stdout', out), patch.object(sys, 'stderr', err):
            main()
        self.assertIn('diagnostic noise', err.getvalue())
        self.assertEqual([json.loads(x)['id'] for x in out.getvalue().splitlines()], [1,2])


class FacadeTests(unittest.TestCase):
    def test_v3_candidate_prefix_covers_distinct_requested_operations_before_copies(self):
        candidates = [
            {"candidate_id": "copy-a", "term_coverage": {
                "operation_hits": ["printed page value mapping"],
            }},
            {"candidate_id": "copy-b", "term_coverage": {
                "operation_hits": ["printed page value mapping"],
            }},
            {"candidate_id": "return-mapping", "term_coverage": {
                "operation_hits": ["return selected page mappings"],
            }},
            {"candidate_id": "copy-c", "term_coverage": {
                "operation_hits": ["printed page value mapping"],
            }},
        ]
        selected = _contextual_operation_diverse_prefix(
            candidates,
            {
                "printed page value mapping": ({"copy"}, {"printed"}),
                "return selected page mappings": ({"get"}, {"mapping"}),
            },
            3,
        )
        self.assertEqual(
            [item["candidate_id"] for item in selected],
            ["copy-a", "return-mapping", "copy-b"],
        )

    def test_callable_action_query_excludes_class_only_candidate(self):
        class_candidate = {
            "node_id": "notes-class", "node_type": "class",
            "file": "Qt/notes_drag_bridge.py", "probable_class": "AnnotationTableDragFilter",
            "probable_method": "", "line_range": {"start": 10, "end": 20},
            "evidence_score": {"value": 4},
        }
        method_candidate = {
            "node_id": "notes-method", "node_type": "method",
            "file": "Qt/notes_module.py", "probable_class": "NotesPanel",
            "probable_method": "add_annotation", "line_range": {"start": 30, "end": 36},
            "evidence_score": {"value": 3},
        }
        projection = {
            "canonical_query": {"issue": "find the function that adds an annotation"},
            "source_candidates": [class_candidate, method_candidate],
        }

        ranked = _ranked_locality_candidates(projection)
        self.assertEqual([item[1] for item in ranked], ["notes-method"])

        projection["canonical_query"]["issue"] = "Notes annotation class"
        ranked = _ranked_locality_candidates(projection)
        self.assertEqual({item[1] for item in ranked}, {"notes-class", "notes-method"})

    def test_specific_callable_concept_precedes_broader_context_score(self):
        projection = {
            "canonical_query": {
                "issue": "In the Notes module, find the function that adds an annotation"
            },
            "runtime_targets": [{
                "node_id": "generic-notes-add", "node_type": "method",
                "file": "Qt/notes/models.py", "probable_class": "NoteEntry",
                "probable_method": "add_page", "line_range": {"start": 10, "end": 15},
                "evidence_score": {"value": 8},
                "candidate_bound_evidence": {"matched_query_terms": ["add", "notes"]},
            }],
            "source_candidates": [{
                "node_id": "annotation-add", "node_type": "method",
                "file": "Beta 2/annotation_manager.py", "probable_class": "AnnotationManager",
                "probable_method": "add_annotation", "line_range": {"start": 30, "end": 40},
                "evidence_score": {"value": 7},
                "candidate_bound_evidence": {
                    "matched_query_terms": ["add", "annotation"],
                },
            }],
        }

        ranked = _ranked_locality_candidates(projection)
        self.assertEqual([item[1] for item in ranked], ["annotation-add", "generic-notes-add"])

    def test_compact_candidate_exposes_uncertain_inferred_chat_link_with_citation(self):
        facade = PECSServiceFacade(tempfile.gettempdir())
        candidate_id = "node-pdf-annotation"
        message_pointer = {
            "thread_id": "thread-annotation", "turn_id": "turn-4",
            "message_id": "message-4", "text_sha256": "e" * 64,
        }
        ordinary = {
            "schema": "pecs_lite.runtime_projection.locality_authority.v3",
            "canonical_query": {"issue": "PDF annotation adds to Notes"},
            "status": "partial",
            "locality_assessment": {
                "state": "insufficient_locality", "best_relevance_score": 0.2,
                "threshold": 0.7,
                "confidence_semantics": "structural_query_relevance_not_probability",
            },
            "runtime_targets": [{
                "node_id": candidate_id,
                "file": "Qt/pdf_canvas_viewer.py",
                "probable_class": "PDFCanvasViewer",
                "probable_method": "add_selected_annotation_to_notes",
                "line_range": {"start": 10, "end": 25},
                "source_sha256": "f" * 64,
                "relevance_score": 0.2,
                "evidence_score": {"value": 5, "matched_terms": ["pdf", "annotation"]},
                "candidate_bound_evidence": {
                    "evidence_coverage": {
                        "physical_identity": {"state": "supported"},
                        "static_topology": {"state": "unknown"},
                        "runtime_observation": {"state": "unknown"},
                    },
                    "source_provenance": {"source_objects": {
                        candidate_id: {
                            "source_range": {"start": 10, "end": 25},
                            "source_currentness": "matches_indexed_source",
                            "current_source_sha256": "f" * 64,
                            "indexed_source_sha256": "f" * 64,
                        },
                    }},
                    "historical_evidence": {
                        "state": "unknown", "total_record_count": 0,
                        "episode_count": 0, "records": [], "episodes": [],
                        "inferred_episode_association_state": "inferred_available",
                        "inferred_episode_association_count": 1,
                        "inferred_episode_associations": [{
                            "episode_id": "episode-annotation",
                            "association_type": "inferred_language_match",
                            "association_state": "inferred_uncertain",
                            "matched_candidate_anchors": ["pdf", "annotation"],
                            "matched_query_anchors": ["pdf", "annotation"],
                            "source_pointers": [message_pointer],
                            "implementation_causality": "not_established",
                            "independent_verification": "not_established",
                            "uncertainty": "Language association only.",
                        }],
                    },
                },
            }],
            "conversation_episode_evidence": {
                "source_state": "ingested", "thread_count": 1,
                "message_count": 2, "episodes": [],
            },
        }
        payload = json.dumps(ordinary)
        facade._projections["inferred-history-test"] = (
            payload, len(payload.encode("utf-8"))
        )
        facade._projection_bytes = len(payload.encode("utf-8"))

        compact = facade.compact_ordinary_response_v2(
            ordinary, "inferred-history-test"
        )
        candidate = compact["candidates"][0]
        self.assertEqual(candidate["history_findings"]["inferred_association_count"], 1)
        self.assertEqual(candidate["evidence_axes"]["text_history"],
                         "inferred_candidate_association")
        self.assertEqual(candidate["evidence_score"]["value"], 5)
        self.assertIn(message_pointer, candidate["citations"])
        self.assertEqual(
            candidate["history_findings"]["inferred_associations"][0]
            ["implementation_causality"],
            "not_established",
        )

    def _seed_projection(self, facade, projection_id='projection-1'):
        full = {
            'runtime_targets': [
                {
                    'node_id': 'node-a',
                    'candidate_bound_evidence': {
                        'historical_evidence': {
                            'episodes': [{
                                'episode_id': 'episode-a',
                                'events': [{'source_pointer': {
                                    'thread_id': 'thread-a',
                                    'turn_id': 'turn-a',
                                    'message_id': 'message-a',
                                    'text_sha256': 'a' * 64,
                                }}],
                            }],
                        },
                    },
                },
                {'node_id': 'node-b'},
            ],
            'locality_assessment': {'state': 'insufficient_locality'},
            'conversation_episode_evidence': {
                'episodes': [{'episode_id': 'episode-a', 'body_omitted': True}],
            },
            'conversation_event_chain': {
                'truncated': True,
                'edges': [
                    {'from_episode_id': 'episode-a', 'to_episode_id': 'episode-b',
                     'edge_type': 'semantic_episode_association'},
                    {'from_episode_id': 'episode-c', 'to_episode_id': 'episode-d',
                     'edge_type': 'semantic_episode_association'},
                ],
            },
        }
        encoded = json.dumps(full)
        facade._projections[projection_id] = (encoded, len(encoded.encode('utf-8')))
        facade._projection_bytes += len(encoded.encode('utf-8'))
        return full

    def test_primary_workspace_card_projects_history_without_false_child_gap(self):
        facade = PECSServiceFacade(tempfile.gettempdir())
        sources = [
            {
                "candidate_id": f"PECS_SOURCE_ID:source{index}",
                "candidate_kind": "current_source",
                "authority_type": "source_current",
                "file": relative,
                "symbol_name": "HighlightNavigationRail",
                "line_range": {"start": 21, "end": 192},
                "source_pointer": {
                    "workspace_root": "/workspace/auto-toc",
                    "file": relative,
                    "line_range": {"start": 21, "end": 192},
                    "source_sha256": "a" * 64,
                },
                "validation_checks": {"current_source_identity": "pass"},
            }
            for index, relative in enumerate((
                "Beta 2 backup/Qt/highlight_navigation_overlay.py",
                "Beta 2/Qt/highlight_navigation_overlay.py",
                "Qt/highlight_navigation_overlay.py",
            ), 1)
        ]
        advisory = [
            {"node_id": f"PECS_ID:controller{i}", "authority_type": "advisory",
             "file": f"Qt/controller{i}.py", "line_range": {"start": 100, "end": 110},
             "relevance_score": score}
            for i, score in enumerate((0.116129, 0.116129, 0.103226), 1)
        ]
        episodes = [
            {
                "episode_id": "conv-regression",
                "causality_assessment": {
                    "reported_outcome": "regression_report",
                    "claim_status": "source_reported_not_independently_verified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
                "source_pointers": [{
                    "thread_id": "thread-a", "turn_id": "turn-a",
                    "message_id": "message-a", "event_id": None,
                    "text_sha256": "b" * 64, "role": "user",
                }],
            },
            {
                "episode_id": "conv-correction",
                "causality_assessment": {
                    "reported_outcome": "correction_or_direction",
                    "claim_status": "source_reported_not_independently_verified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
                "source_pointers": [{
                    "thread_id": "thread-a", "turn_id": "turn-b",
                    "message_id": "message-b", "event_id": None,
                    "text_sha256": "c" * 64, "role": "user",
                }],
            },
        ]
        for index in range(3):
            episodes.append({
                "episode_id": f"conv-regression-{index}",
                "causality_assessment": {
                    "reported_outcome": "regression_report",
                    "claim_status": "source_reported_not_independently_verified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
                "source_pointers": [{
                    "thread_id": "thread-a", "turn_id": f"turn-regression-{index}",
                    "message_id": f"message-regression-{index}", "role": "user",
                }],
            })
        for index in range(3):
            episodes.append({
                "episode_id": f"conv-correction-{index}",
                "causality_assessment": {
                    "reported_outcome": "correction_or_direction",
                    "claim_status": "source_reported_not_independently_verified",
                    "implementation_causality": "not_established",
                    "independent_verification": "not_established",
                },
                "source_pointers": [{
                    "thread_id": "thread-a", "turn_id": f"turn-correction-{index}",
                    "message_id": f"message-correction-{index}", "role": "user",
                }],
            })
        ordinary = {
            "status": "source_only",
            "canonical_query": {"issue": "HighlightNavigationRail wrong location"},
            "locality_assessment": {"state": "insufficient_locality", "best_relevance_score": 0.0},
            "source_index": {"state": "matched", "matched_symbol_count": 3},
            "source_candidates": sources,
            "runtime_targets": [],
            "advisory_localities": advisory,
            "conversation_episode_evidence": {
                "source_state": "ingested", "thread_count": 7,
                "message_count": 2077, "full_episode_candidate_count": 497,
                "returned_episode_count": 8, "episodes_truncated": True,
                "episodes": episodes,
            },
        }
        card = facade.compact_locality_card_v1(ordinary, "projection-parent")
        prose = card["human_readable_projection"]

        self.assertIn("auto-toc", prose)
        self.assertNotIn("child index missing", prose)
        self.assertNotIn("0 threads/0 messages", prose)
        self.assertIn("source matches=3", prose)
        self.assertIn("topology advisory=3", prose)
        self.assertIn("static-topology citations=0", prose)
        self.assertIn("runtime=unknown", prose)
        self.assertIn("candidate link=not_established", prose)
        self.assertIn("4 correction_or_direction, 4 regression_report", prose)
        self.assertIn("conv-regression", prose)
        self.assertLessEqual(len(prose.splitlines()), 7)
        self.assertEqual(card["candidate_coverage"]["total"], 3)
        self.assertEqual(card["candidate_coverage"]["returned"], 3)
        self.assertEqual(card["candidates"][0]["evidence"], {
            "physical_identity": "verified_current",
            "static_topology": "not_established",
            "runtime_observation": "unknown",
            "historical_evidence": "unbound",
            "independent_verification": "not_established",
            "contradictions": "unknown",
            "causality": "not_established",
        })
        history = card["conversation_evidence"]
        self.assertEqual(history["candidate_linkage"], "not_established")
        self.assertEqual(history["indexed_messages"], 2077)
        self.assertEqual(history["episodes_returned"], 8)
        self.assertEqual(history["episode_summaries_shown"], 3)
        self.assertEqual(history["episode_summaries_omitted"], 5)
        self.assertEqual(
            history["episodes"][0]["source_pointers"][0]["text_sha256"], "b" * 64
        )
        self.assertEqual(
            card["workspace_evidence_scope"]["relationship"], "primary_workspace"
        )

    def test_nested_card_preserves_mixed_parent_reactions_without_linking_them(self):
        facade = PECSServiceFacade(tempfile.gettempdir())
        source_hash = "a" * 64
        user_pointer = {
            "role": "user",
            "thread_id": "parent-thread",
            "turn_id": "user-turn",
            "message_id": "user-message",
            "text_sha256": "b" * 64,
        }
        signals = [
            {"type": "regression_report", "source_reported": True},
            {"type": "acceptance_report", "source_reported": True},
            {"type": "correction_or_direction", "source_reported": True},
        ]
        report = {
            "episode_id": "episode-mixed",
            "reported_outcome": "regression_report",
            "query_similarity": 0.13,
            "source_pointers": [user_pointer],
            "reaction_signals": signals[:2],
            "episode_detail": {
                "reaction_signals": signals,
                "reaction_dimensions": {"mixed_feedback": True},
                "candidate_binding": {"state": "unbound"},
            },
        }
        ordinary = {
            "status": "partial",
            "canonical_query": {"issue": "HighlightNavigationRail wrong position"},
            "locality_assessment": {"state": "insufficient_locality"},
            "nested_source_candidates": [{
                "node_id": "PECS_SOURCE_ID:child-candidate",
                "candidate_kind": "nested_source_discovery",
                "file": "Qt/highlight_navigation_overlay.py",
                "symbol_name": "HighlightNavigationRail",
                "line_range": {"start": 21, "end": 192},
                "matched_query_terms": ["highlight", "navigation", "rail"],
                "source_pointer": {
                    "workspace_root": "/workspace/auto-toc/Beta 2",
                    "file": "Qt/highlight_navigation_overlay.py",
                    "line_range": {"start": 21, "end": 192},
                    "source_sha256": source_hash,
                },
            }],
            "workspace_evidence_scope": {
                "source_workspace": "/workspace/auto-toc/Beta 2",
                "relationship": "nested_child",
                "source_role": "branch_or_test_child",
                "child_code": {
                    "index": {"state": "missing"},
                    "source_scan": {
                        "matched_candidate_count": 3,
                        "parent_graph_used": False,
                    },
                },
                "parent_history": {
                    "source_state": "ingested",
                    "indexed_thread_count": 7,
                    "indexed_message_count": 2077,
                    "matched_message_count": 5,
                    "currentness": "history_snapshot",
                    "decision_history": {
                        "episode_count": 497,
                        "qualifying_report_count": 1,
                        "reports": [report],
                    },
                },
            },
        }

        card = facade.compact_locality_card_v1(ordinary, "projection-mixed")
        prose = card["human_readable_projection"]
        projected_report = card["workspace_evidence_scope"]["parent_history"][
            "decision_history"
        ]["reports"][0]

        self.assertIn(
            "mixed reported feedback (regression, acceptance, correction/direction)",
            prose,
        )
        self.assertIn("user-reported/unverified, no child link", prose)
        self.assertIn("thread_id", projected_report["citation"])
        self.assertEqual(
            projected_report["reported_signals"],
            ["regression", "acceptance", "correction/direction"],
        )
        self.assertTrue(projected_report["mixed_feedback"])
        self.assertEqual(
            card["candidates"][0]["evidence"]["historical_evidence"], "unbound"
        )
        self.assertEqual(
            card["candidates"][0]["evidence"]["causality"], "not_established"
        )

    def test_candidate_and_episode_selectors_return_only_selected_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            self._seed_projection(facade)

            candidate = facade.projection('projection-1', candidate_id='node-a')
            self.assertEqual(candidate['selection']['kind'], 'candidate')
            self.assertEqual(candidate['candidate']['node_id'], 'node-a')
            self.assertEqual(candidate['locality_assessment']['state'], 'insufficient_locality')
            self.assertNotIn('runtime_targets', candidate)
            self.assertNotIn('conversation_event_chain', candidate)

            episode = facade.projection('projection-1', episode_id='episode-a')
            self.assertEqual(len(episode['episodes']), 1)
            self.assertEqual(episode['episodes'][0]['candidate_id'], 'node-a')
            self.assertEqual(len(episode['edges']), 1)
            self.assertTrue(episode['edge_slice_truncated'])
            self.assertNotIn('runtime_targets', episode)

    def test_candidate_page_returns_omitted_candidates_with_full_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            targets = [
                {
                    'node_id': f'node-{i}',
                    'file': f'src/module_{i}.py',
                    'probable_method': f'run_{i}',
                    'line_range': {'start': i + 1, 'end': i + 2},
                    'candidate_bound_evidence': {'index': i},
                }
                for i in range(5)
            ]
            encoded = json.dumps({'runtime_targets': targets})
            facade._projections['projection-1'] = (encoded, len(encoded.encode()))
            facade._projection_bytes += len(encoded.encode())

            page = facade.projection(
                'projection-1', candidate_offset=3, candidate_limit=3
            )
            self.assertEqual(page['total_candidates'], 5)
            self.assertEqual([item['node_id'] for item in page['candidates']],
                             ['node-3', 'node-4'])
            self.assertEqual(page['candidates'][0]['candidate_bound_evidence'],
                             {'index': 3})
            self.assertIsNone(page['next_offset'])

    def test_locality_v3_candidate_page_never_pages_raw_source_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            raw = {
                'workspace_root': d,
                'canonical_query': {'issue': 'PDF viewer render pages'},
                'source_candidate_manifest': [
                    {'candidate_id': f'raw-copy-{i}', 'file': f'archive/copy_{i}.py'}
                    for i in range(100)
                ],
                'source_candidates': [
                    {'node_id': f'raw-copy-{i}', 'file': f'archive/copy_{i}.py'}
                    for i in range(100)
                ],
            }
            encoded = json.dumps(raw)
            facade._projections['v3-no-wired-recommendations'] = (
                encoded, len(encoded.encode())
            )
            facade._projection_bytes += len(encoded.encode())
            facade._projection_response_views['v3-no-wired-recommendations'] = 'locality_card.v3'
            card = {
                'candidates': [],
                'candidate_routes': {},
                'candidate_coverage': {
                    'total': 17, 'returned': 0, 'advisory': 17,
                },
                'advisory_matches': {'count': 17, 'reasons': [
                    {'reason': 'wiring_not_established', 'count': 17},
                ]},
            }
            with patch.object(PECSServiceFacade, 'compact_locality_card_v3',
                              return_value=card):
                page = facade.projection(
                    'v3-no-wired-recommendations', candidate_offset=0,
                    candidate_limit=10,
                )
            self.assertEqual(page['selection']['candidate_scope'],
                             'locality_card_recommendations_only')
            self.assertEqual(page['total_candidates'], 0)
            self.assertEqual(page['candidates'], [])
            self.assertEqual(page['advisory_matches']['count'], 17)

    def test_locality_v3_candidate_page_rejects_mismatched_source_workspace(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d)
            child = parent / 'Beta 2'
            child.mkdir()
            facade = PECSServiceFacade(str(parent))
            raw = {
                'workspace_root': str(parent),
                'workspace_evidence_scope': {
                    'relationship': 'nested_child',
                    'source_workspace': str(child),
                },
            }
            encoded = json.dumps(raw)
            facade._projections['v3-child-scope'] = (encoded, len(encoded.encode()))
            facade._projection_bytes += len(encoded.encode())
            facade._projection_response_views['v3-child-scope'] = 'locality_card.v3'
            with patch.object(PECSServiceFacade, 'compact_locality_card_v3', return_value={
                'candidates': [], 'candidate_routes': {},
                'candidate_coverage': {'total': 0, 'returned': 0, 'advisory': 0},
                'advisory_matches': {'count': 0},
            }):
                with self.assertRaisesRegex(
                    LookupError, 'does not match the cached projection scope'
                ):
                    facade.projection(
                        'v3-child-scope', candidate_offset=0, candidate_limit=3,
                        source_workspace_root=str(parent),
                    )

    def test_locality_v3_candidate_page_fails_closed_when_child_scope_disappears(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d)
            child = parent / 'Beta 2'
            child.mkdir()
            facade = PECSServiceFacade(str(parent))
            raw = {
                'workspace_root': str(parent),
                'workspace_evidence_scope': {
                    'relationship': 'nested_child',
                    'source_workspace': str(child),
                },
            }
            encoded = json.dumps(raw)
            facade._projections['v3-missing-child-scope'] = (
                encoded, len(encoded.encode())
            )
            facade._projection_bytes += len(encoded.encode())
            facade._projection_response_views['v3-missing-child-scope'] = 'locality_card.v3'
            child.rmdir()
            with self.assertRaisesRegex(LookupError, 'Cached projection scope is unavailable'):
                facade.projection(
                    'v3-missing-child-scope', candidate_offset=0,
                    candidate_limit=3,
                )

    def test_candidate_pages_follow_v2_card_order_and_candidate_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            targets = [
                {
                    'node_id': 'shallow-rank-10',
                    'file': 'app/module.py',
                    'probable_method': 'run_primary',
                    'line_range': {'start': 10, 'end': 12},
                    'exact_symbol_matches': ['run_primary'],
                    'evidence_score': {'value': 6},
                    'evidence_rank': 10,
                    'candidate_bound_evidence': {'marker': 'a'},
                },
                {
                    'node_id': 'deep-rank-1',
                    'file': 'app/features/module.py',
                    'probable_method': 'run_secondary',
                    'line_range': {'start': 20, 'end': 22},
                    'exact_symbol_matches': ['run_secondary'],
                    'evidence_score': {'value': 6},
                    'evidence_rank': 1,
                    'candidate_bound_evidence': {'marker': 'b'},
                },
                {
                    'node_id': 'backup-rank-0',
                    'file': 'backup/module.py',
                    'probable_method': 'run_backup',
                    'line_range': {'start': 30, 'end': 32},
                    'exact_symbol_matches': ['run_backup'],
                    'evidence_score': {'value': 6},
                    'evidence_rank': 0,
                    'candidate_bound_evidence': {'marker': 'c'},
                },
                {
                    'node_id': 'file-only',
                    'file': 'app/unresolved.py',
                    'line_range': {'start': 1, 'end': 4},
                },
            ]
            ordinary = {
                'canonical_query': {'issue': 'primary locality'},
                'runtime_targets': targets,
                'locality_assessment': {'state': 'insufficient_locality'},
            }
            encoded = json.dumps(ordinary)
            facade._projections['projection-order'] = (
                encoded, len(encoded.encode())
            )
            facade._projection_bytes += len(encoded.encode())

            card = facade.compact_locality_card_v1(ordinary, 'projection-order')
            shown = [item['candidate_id'] for item in card['candidates']]
            self.assertEqual(shown, [
                'shallow-rank-10', 'deep-rank-1', 'backup-rank-0'
            ])
            compact = facade.compact_ordinary_response_v2(
                ordinary, 'projection-order'
            )
            self.assertEqual(
                [item['candidate_id'] for item in compact['candidates']], shown
            )
            self.assertEqual(compact['candidate_coverage']['total'], 3)
            self.assertNotIn(
                'file-only',
                [item['candidate_id'] for item in compact['candidates']],
            )
            card_v2 = facade.compact_locality_card_v2(
                ordinary, 'projection-order'
            )
            self.assertEqual(
                [item['candidate_id'] for item in card_v2['candidates']], shown
            )
            first_page = facade.projection(
                'projection-order', candidate_offset=0, candidate_limit=3
            )
            self.assertEqual(first_page['total_candidates'], 3)
            self.assertEqual(
                [item['node_id'] for item in first_page['candidates']], shown
            )
            next_page = facade.projection(
                'projection-order', candidate_offset=3, candidate_limit=3
            )
            self.assertEqual(next_page['candidates'], [])
            self.assertIsNone(next_page['next_offset'])

    def test_mcp_ordinary_view_is_bounded_and_preserves_candidate_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            scores = [0.2, 0.5, 0.1, 0.4, 0.3]
            targets = [
                {
                    'node_id': f'node-{i}',
                    'file': f'src/module_{i}.py',
                    'probable_class': f'Module{i}',
                    'probable_method': f'run_{i}',
                    'line_range': {'start': i + 1, 'end': i + 4},
                    'relevance_score': scores[i],
                    'candidate_bound_evidence': {
                        'historical_evidence': {
                            'state': 'unknown',
                            'total_record_count': 0,
                            'episode_count': 0,
                            'reason': 'No exact object-linked records were found.',
                        },
                        'evidence_coverage': {
                            'physical_identity': {'state': 'available'},
                            'static_topology': {'state': 'available'},
                        },
                    },
                }
                for i in range(5)
            ]
            full = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'projection_id': 'projection-compact',
                'status': 'failed',
                'validation_state': 'read_only',
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.4,
                    'threshold': 0.7,
                    'confidence_semantics': 'structural_query_relevance_not_probability',
                    'reason': 'No candidate meets the existing relevance threshold.',
                },
                'runtime_targets': targets,
                'pecs_context_validation': {'runs': [{'checks': ['verbose']}]},
                'query_pipeline': {'selected_edges': {'verbose': 'diagnostics'}},
                'conversation_history_evidence': {
                    'source_state': 'ingested',
                    'indexed_thread_count': 7,
                    'indexed_message_count': 2077,
                    'events': [{'body': 'raw source record'}],
                },
            }
            encoded = json.dumps(full)
            facade._projections['projection-compact'] = (
                encoded, len(encoded.encode())
            )
            facade._projection_bytes += len(encoded.encode())
            facade.consult = lambda **_kwargs: dict(full)
            reply = _dispatch(request('tools/call', {
                'name': 'pecs_consult',
                'arguments': {'query': 'small query', 'response_view': 'compact_ordinary.v2'},
            }), facade)
            payload = json.loads(reply['result']['content'][0]['text'])

            self.assertEqual(payload['response_view'], 'compact_ordinary.v2')
            self.assertEqual(payload['locality_assessment']['state'], 'insufficient_locality')
            self.assertEqual(payload['status'], 'failed')
            self.assertEqual(len(payload['candidates']), 3)
            self.assertTrue(all(item['advisory_only'] for item in payload['candidates']))
            self.assertEqual(payload['candidate_coverage']['omitted'], 2)
            self.assertEqual(payload['candidate_coverage']['next_offset'], 3)
            self.assertEqual(payload['candidates'][0]['candidate_id'], 'node-1')
            self.assertEqual(payload['candidates'][0]['probable_class'], 'Module1')
            self.assertEqual(payload['candidate_page_handle']['selector'],
                             'candidate_offset')
            self.assertIn('line_range', payload['candidates'][0])
            self.assertIn('history_findings', payload['candidates'][0])
            self.assertEqual(
                payload['candidates'][0]['evidence_state']['physical_identity'],
                'uncited',
            )
            self.assertEqual(
                payload['candidates'][0]['evidence_state']['static_topology'],
                'uncited',
            )
            self.assertNotIn('candidate_bound_evidence', payload['candidates'][0])
            self.assertNotIn('query_pipeline', payload)
            self.assertNotIn('pecs_context_validation', payload)
            self.assertLessEqual(len(json.dumps(reply, separators=(',', ':')).encode()), 2800)

            page = facade.projection(
                'projection-compact', candidate_offset=3, candidate_limit=3
            )
            self.assertEqual([item['node_id'] for item in page['candidates']],
                             ['node-0', 'node-2'])

    def test_evidence_forward_view_separates_score_identity_feedback_and_verification(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            source_pointer = {
                'thread_id': 'thread-evidence',
                'turn_id': 'turn-evidence',
                'message_id': 'message-evidence',
                'text_sha256': 'b' * 64,
            }
            exact = {
                'node_id': 'low-supported',
                'file': 'src/supported.py',
                'probable_class': 'Supported',
                'probable_method': 'run',
                'line_range': {'start': 12, 'end': 24},
                'source_sha256': 'c' * 64,
                'relevance_score': 0.12,
                'evidence_rank': 1,
                'evidence_score': {
                    'value': 5,
                    'query_match_points': 2,
                    'context_match_points': 1,
                    'corroboration_points': 2,
                    'matched_terms': ['notes', 'annotation'],
                    'matched_context_dimensions': ['file', 'function'],
                    'supporting_sources': ['physical_identity', 'static_topology'],
                    'semantics': 'comparative evidence count, not probability or acceptance',
                },
                'candidate_bound_evidence': {
                    'historical_evidence': {
                        'state': 'available',
                        'total_record_count': 1,
                        'episode_count': 0,
                        'records': [{
                            'candidate_node_id': 'low-supported',
                            'source_reported_outcome': 'regression',
                            'independent_verification': 'not_established',
                            'source_pointer': source_pointer,
                        }],
                    },
                    'matched_query_terms': ['notes', 'annotation'],
                    'unmatched_query_terms': ['OpenCV'],
                    'evidence_coverage': {
                        'physical_identity': {'state': 'available'},
                        'static_topology': {
                            'state': 'available', 'contribution_count': 1,
                        },
                    },
                    'source_provenance': {
                        'source_objects': {
                            'low-supported': {
                                'source_currentness': 'matches_indexed_source',
                            },
                        },
                    },
                    'contradictions': {
                        'state': 'available',
                        'observed': [{
                            'kind': 'conflicting_source_reported_outcomes',
                            'source_pointer': source_pointer,
                        }],
                    },
                },
            }
            high_unbacked = {
                'node_id': 'high-unbacked',
                'file': 'src/unbacked.py',
                'probable_class': 'Unbacked',
                'probable_method': 'run',
                'line_range': {'start': 1, 'end': 8},
                'relevance_score': 0.94,
                'evidence_rank': 2,
                'candidate_bound_evidence': {
                    'historical_evidence': {
                        'state': 'unknown',
                        'reason': 'No explicit candidate-correlated history record is available.',
                        'total_record_count': 0,
                        'episode_count': 0,
                        'records': [],
                        'episodes': [],
                    },
                    'contradictions': {'state': 'none_observed', 'observed': []},
                },
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.94,
                    'threshold': 0.7,
                    'confidence_semantics': 'structural_query_relevance_not_probability',
                },
                'runtime_targets': [high_unbacked, exact],
            }
            encoded = json.dumps(ordinary)
            facade._projections['evidence-view'] = (encoded, len(encoded.encode()))
            facade._projection_bytes += len(encoded.encode())
            response = facade.compact_ordinary_response_v2(ordinary, 'evidence-view')
            low, high = response['candidates']
            defaults = dict(zip(
                response['evidence_axis_order'], response['evidence_axis_defaults']
            ))
            low_axes = {**defaults, **low['evidence_axes']}
            high_axes = {**defaults, **high['evidence_axes']}

            self.assertEqual(low['file'], 'src/supported.py')
            self.assertEqual(low['candidate_id'], 'low-supported')
            self.assertEqual(low['relevance_score'], 0.12)
            self.assertEqual(low['evidence_rank'], 1)
            self.assertEqual(low['evidence_score']['value'], 5)
            self.assertEqual(low['evidence_score']['matched_terms'], ['notes', 'annotation'])
            self.assertEqual(low['evidence_score']['supporting_sources'],
                             ['physical_identity', 'static_topology'])
            self.assertEqual(
                low['candidate_term_coverage'],
                {
                    'matched': ['annotation', 'notes'],
                    'unmatched': ['opencv'],
                    'basis': 'candidate_bound_evidence',
                },
            )
            self.assertTrue(low['advisory_only'])
            self.assertTrue(low['evidence_backed_advisory'])
            self.assertEqual(response['acceptance_status'], 'not_established')
            self.assertEqual(low_axes['code'], 'source_backed')
            self.assertEqual(low_axes['object_history'], 'linked')
            self.assertEqual(low_axes['feedback'], 'reported')
            self.assertEqual(low_axes['verification'], 'not_established')
            self.assertEqual(low['history_findings']['source_reported_outcomes'], ['regression'])
            self.assertEqual(low['citations'][0]['text_sha256'], 'b' * 64)
            self.assertEqual(low_axes['contradictions'], 'available')
            detailed = facade.projection(
                'evidence-view', candidate_offset=0, candidate_limit=1
            )
            self.assertEqual(detailed['candidates'][0]['node_id'], 'low-supported')
            self.assertEqual(
                detailed['candidates'][0]['source_sha256'], 'c' * 64
            )
            selected = facade.projection(
                'evidence-view', candidate_id=low['candidate_id']
            )
            self.assertEqual(selected['candidate']['node_id'], 'low-supported')

            self.assertEqual(high['file'], 'src/unbacked.py')
            self.assertTrue(high['advisory_only'])
            self.assertFalse(high.get('evidence_backed_advisory', False))
            self.assertEqual(high_axes['code'], 'range_only')
            self.assertEqual(high_axes['object_history'], 'unlinked')
            self.assertEqual(high_axes['text_history'], 'unlinked')
            self.assertEqual(high_axes['temporal_edit'], 'unlinked')
            self.assertEqual(high_axes['semantic_episode'], 'unlinked')
            self.assertEqual(high_axes['verification'], 'not_established')
            self.assertEqual(high_axes['contradictions'], 'none_observed')
            self.assertNotIn('code_object_link', high)

    def test_projection_prefers_hash_current_ast_range_over_whole_file_span(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            node_id = 'PECS_ID:module._extract_with_opencv_grid._nested'
            source_hash = 'f' * 64
            exact_range = {'start': 1145, 'end': 1171}
            whole_file_range = {'start': 1, 'end': 5254}
            target = {
                'node_id': node_id,
                'file': 'module.py',
                'probable_method': '_nested',
                'node_type': 'function',
                'integrity': 'pass',
                'line_range': whole_file_range,
                'source_sha256': source_hash,
                'projection_source_sha256': source_hash,
                'source_pointer': {
                    'file': 'module.py',
                    'source_sha256': source_hash,
                },
                'matched_query_terms': ['camlt', 'extract', 'opencv'],
                'relevance_score': 0.4,
                'evidence_rank': 1,
                'evidence_score': {
                    'value': 4,
                    'matched_terms': ['nested'],
                    'supporting_sources': ['physical_identity', 'static_topology'],
                },
                'candidate_bound_evidence': {
                    'source_provenance': {
                        'source_objects': {
                            node_id: {
                                'source_currentness': 'matches_indexed_source',
                                'source_range': exact_range,
                                'current_source_sha256': source_hash,
                                'indexed_source_sha256': source_hash,
                            },
                        },
                    },
                    'evidence_coverage': {
                        'physical_identity': {'state': 'available'},
                        'static_topology': {
                            'state': 'available', 'contribution_count': 1,
                        },
                    },
                    'clusters': [{
                        'cluster_id': 'cluster-nested',
                        'contribution_count': 1,
                        'evidence_artifact_refs': ['.pecs/locality_index.json'],
                    }],
                    'historical_evidence': {
                        'state': 'unknown', 'records': [], 'episodes': [],
                    },
                },
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'canonical_query': {'issue': 'CAMLT extraction OpenCV'},
                'status': 'success',
                'locality_assessment': {'state': 'candidate'},
                'runtime_targets': [target],
            }

            scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(scored)
            score = scored['runtime_targets'][0]['evidence_score']
            self.assertGreater(score['query_match_points'], 0)
            self.assertEqual(score['matched_specific_concepts'], ['opencv'])
            self.assertEqual(score['specific_concept_points'], 2)
            self.assertIn('physical_identity', score['supporting_sources'])
            self.assertIn('static_topology', score['supporting_sources'])
            self.assertEqual(score['source_point_contributions'], {
                'physical_identity': 1,
                'static_topology': 1,
                'runtime_observation': 0,
                'recent_locality_access': 0,
                'recent_edit': 0,
            })
            self.assertEqual(score['weighted_source_points'], 2)
            self.assertEqual(score['corroboration_points'], 2)

            runtime_scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            runtime_scored['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['runtime_evidence'] = {
                'state': 'confirmed',
                'records': [{
                    'state': 'confirmed',
                    'source_pointer': {
                        'artifact': '.pecs/continuity/active_topology.json',
                        'observation_id': 'runtime-observation-1',
                    },
                }],
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(runtime_scored)
            runtime_score = runtime_scored['runtime_targets'][0]['evidence_score']
            self.assertEqual(
                runtime_score['value'], score['value'] + 3
            )
            self.assertEqual(
                runtime_score['source_point_contributions']['runtime_observation'],
                3,
            )
            self.assertEqual(runtime_score['corroboration_points'], 3)

            access_scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            access_scored['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['locality_access'] = {
                'state': 'candidate_range_supported',
                'file_record_count': 0,
                'records': [{
                    'attribution': 'caller_reported',
                    'source_sha256': source_hash,
                    'artifact': '.pecs/ai_chat_history.json',
                    'event_id': 'access-event-1',
                    'file': 'module.py',
                    'line_range': {'start': 1145, 'end': 1147},
                    'source': 'vscode',
                    'signal': 'ide_active_range',
                    'age_days': 0.1,
                }],
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(access_scored)
            access_score = access_scored['runtime_targets'][0]['evidence_score']
            self.assertEqual(access_score['value'], score['value'] + 1)
            self.assertEqual(
                access_score['source_point_contributions']['recent_locality_access'],
                1,
            )
            self.assertIn(
                'recent_locality_access', access_score['supporting_sources']
            )

            edit_scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            edit_scored['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['edit_recency'] = {
                'state': 'candidate_symbol_edit_supported',
                'records': [{
                    'scope': 'candidate_symbol',
                    'source_sha256': source_hash,
                    'file': 'module.py',
                    'line_range': exact_range,
                    'age_days': 0.1,
                    'artifact': '.pecs/continuity/edit_journal.jsonl',
                    'event_id': 'edit-event-1',
                    'before_sha256': 'a' * 64,
                    'after_sha256': source_hash,
                }],
                'file_mtime': None,
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(edit_scored)
            edit_score = edit_scored['runtime_targets'][0]['evidence_score']
            self.assertEqual(edit_score['value'], score['value'] + 1)
            self.assertEqual(
                edit_score['source_point_contributions']['recent_edit'], 1
            )

            baseline_unknown = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            baseline_unknown['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['edit_recency'] = json.loads(json.dumps(
                edit_scored['runtime_targets'][0]['candidate_bound_evidence']['edit_recency']
            ))
            baseline_unknown['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['edit_recency']['records'][0]['before_sha256'] = None
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(baseline_unknown)
            baseline_unknown_score = baseline_unknown['runtime_targets'][0]['evidence_score']
            self.assertEqual(
                baseline_unknown_score['source_point_contributions']['recent_edit'], 0
            )
            self.assertNotIn('recent_edit', baseline_unknown_score['supporting_sources'])

            mtime_scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            mtime_scored['runtime_targets'][0][
                'candidate_bound_evidence'
            ]['edit_recency'] = {
                'state': 'file_level_recent',
                'records': [],
                'file_mtime': {
                    'artifact': 'filesystem_mtime',
                    'file': 'module.py',
                    'source_sha256': source_hash,
                    'file_mtime_ns': 123456789,
                    'file_modified_at': '2026-11-21T00:00:00+00:00',
                    'age_days': 0.1,
                    'scope': 'file_only',
                    'attribution': 'filesystem_metadata',
                },
            }
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(mtime_scored)
            mtime_score = mtime_scored['runtime_targets'][0]['evidence_score']
            self.assertEqual(mtime_score['value'], score['value'] + 1)
            recent_edit_source = mtime_score['sources']['recent_edit']
            self.assertEqual(recent_edit_source['scope'], 'file_only')

            combined_scored = {
                'canonical_query': ordinary['canonical_query'],
                'runtime_targets': [json.loads(json.dumps(target))],
            }
            combined_target = combined_scored['runtime_targets'][0]
            combined_target['candidate_bound_evidence']['locality_access'] = (
                json.loads(json.dumps(
                    access_scored['runtime_targets'][0]
                    ['candidate_bound_evidence']['locality_access']
                ))
            )
            combined_target['candidate_bound_evidence']['edit_recency'] = (
                json.loads(json.dumps(
                    mtime_scored['runtime_targets'][0]
                    ['candidate_bound_evidence']['edit_recency']
                ))
            )
            PECSLiteRuntimeAdapter._apply_candidate_evidence_scores(combined_scored)
            combined_score = combined_scored['runtime_targets'][0]['evidence_score']
            self.assertEqual(combined_score['value'], score['value'] + 2)
            self.assertEqual(
                combined_score['source_point_contributions']['recent_locality_access'],
                1,
            )
            self.assertEqual(
                combined_score['source_point_contributions']['recent_edit'], 1
            )

            encoded = json.dumps(ordinary)
            facade._projections['range-provenance'] = (
                encoded, len(encoded.encode())
            )
            facade._projection_bytes += len(encoded.encode())

            compact = facade.compact_ordinary_response_v2(
                ordinary, 'range-provenance'
            )
            card = facade.compact_locality_card_v2(
                ordinary, 'range-provenance'
            )
            page = facade.projection(
                'range-provenance', candidate_offset=0, candidate_limit=1
            )
            detail = facade.projection(
                'range-provenance', candidate_id=node_id
            )

            self.assertEqual(compact['candidates'][0]['line_range'], exact_range)
            self.assertIn('module.py:1145-1171', card['human_readable_projection'])
            self.assertNotIn('module.py:1-5254', card['human_readable_projection'])
            self.assertEqual(page['candidates'][0]['line_range'], exact_range)
            self.assertEqual(detail['candidate']['line_range'], exact_range)

    def test_compact_candidate_term_coverage_collapses_camelcase_aliases(self):
        candidate = {
            'node_id': 'opencv-candidate',
            'file': 'src/opencv.py',
            'probable_class': 'OpenCVGrid',
            'probable_method': 'extract',
            'line_range': {'start': 5, 'end': 12},
            'candidate_bound_evidence': {
                'matched_query_terms': ['cv', 'open', 'opencv'],
                'unmatched_query_terms': [
                    'grid', 'table', 'extraction', 'cv', 'open', 'opencv',
                ],
            },
            'evidence_score': {
                'value': 3,
                'matched_terms': ['opencv'],
                'supporting_sources': ['physical_identity', 'static_topology'],
            },
        }
        ordinary = {
            'canonical_query': {'issue': 'OpenCV table grid extraction'},
            'locality_assessment': {'state': 'candidate'},
            'runtime_targets': [candidate],
        }

        compact = PECSServiceFacade.compact_ordinary_response_v2(
            ordinary, 'opencv-term-coverage'
        )
        locality_card = PECSServiceFacade.compact_locality_card_v2(
            ordinary, 'opencv-term-coverage'
        )
        self.assertEqual(
            locality_card['candidates'][0]['candidate_term_coverage']['matched'],
            ['opencv'],
        )
        self.assertEqual(
            locality_card['candidates'][0]['candidate_term_coverage']['unmatched'],
            ['extraction', 'grid', 'table'],
        )
        self.assertIn('not evidenced here', locality_card['human_readable_projection'])
        self.assertIn('not proof of workspace absence',
                      locality_card['human_readable_projection'])

        coverage = compact['candidates'][0]['candidate_term_coverage']
        self.assertEqual(coverage['matched'], ['opencv'])
        self.assertEqual(coverage['unmatched'], ['extraction', 'grid', 'table'])

    def test_high_static_score_without_candidate_evidence_is_advisory(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            target = {
                'node_id': 'unbacked-high-score',
                'file': 'src/unverified.py',
                'probable_class': 'Unverified',
                'probable_method': 'run',
                'line_range': {'start': 3, 'end': 9},
                'relevance_score': 0.98,
                'candidate_bound_evidence': {
                    'historical_evidence': {
                        'state': 'unknown',
                        'records': [],
                        'episodes': [],
                    },
                },
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'locality_assessment': {
                    'state': 'sufficient_locality',
                    'best_relevance_score': 0.98,
                    'threshold': 0.7,
                    'confidence_semantics': 'structural_query_relevance_not_probability',
                },
                'runtime_targets': [target],
            }

            response = facade.compact_ordinary_response_v2(
                ordinary, 'unbacked-high-score'
            )

            candidate = response['candidates'][0]
            self.assertEqual(candidate['relevance_score'], 0.98)
            self.assertTrue(candidate['advisory_only'])
            self.assertNotIn('evidence_backed_advisory', candidate)
            self.assertEqual(response['acceptance_status'], 'not_established')

    def test_text_and_semantic_history_are_not_promoted_to_object_identity(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            pointer = {
                'thread_id': 'thread-related',
                'turn_id': 'turn-related',
                'message_id': 'message-related',
                'text_sha256': 'e' * 64,
            }
            target = {
                'node_id': 'current-node',
                'file': 'src/current.py',
                'probable_class': 'Current',
                'probable_method': 'run',
                'line_range': {'start': 7, 'end': 15},
                'source_sha256': 'f' * 64,
                'relevance_score': 0.11,
                'candidate_bound_evidence': {
                    'historical_evidence': {
                        'state': 'available',
                        'records': [{
                            'association_type': 'text_mentioned',
                            'source_reported_outcome': 'regression',
                            'independent_verification': 'not_established',
                            'source_pointer': pointer,
                        }],
                        'episodes': [{
                            'association_type': 'semantic_episode_association',
                            'relationship': 'semantic_relatedness_only',
                            'candidate_binding': {
                                'state': 'unbound',
                                'object_ids': [],
                            },
                            'source_pointers': [pointer],
                        }],
                    },
                    'evidence_coverage': {
                        'physical_identity': {'state': 'available'},
                        'static_topology': {'state': 'available'},
                    },
                    'source_provenance': {
                        'source_objects': {
                            'current-node': {
                                'source_file': 'src/current.py',
                                'source_range': {'start': 7, 'end': 15},
                                'current_source_sha256': 'f' * 64,
                                'indexed_source_sha256': 'f' * 64,
                                'source_currentness': 'matches_indexed_source',
                            },
                        },
                    },
                    'clusters': [{
                        'cluster_id': 'cluster-current',
                        'contributions': [{
                            'evidence_artifact_refs': ['continuity/graph_index.json'],
                        }],
                    }],
                },
            }
            ordinary = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.11,
                    'threshold': 0.7,
                },
                'runtime_targets': [target],
            }
            encoded = json.dumps(ordinary)
            facade._projections['related-history'] = (encoded, len(encoded.encode()))
            facade._projection_bytes += len(encoded.encode())

            response = facade.compact_ordinary_response_v2(ordinary, 'related-history')
            candidate = response['candidates'][0]
            axes = dict(zip(
                response['evidence_axis_order'], response['evidence_axis_defaults']
            ))
            axes.update(candidate['evidence_axes'])
            self.assertTrue(candidate['advisory_only'])
            self.assertTrue(candidate['evidence_backed_advisory'])
            self.assertEqual(candidate['relevance_score'], 0.11)
            self.assertEqual(axes['object_history'], 'unlinked')
            self.assertEqual(axes['text_history'], 'mentioned')
            self.assertEqual(axes['semantic_episode'], 'related')
            self.assertEqual(candidate['citations'][0]['text_sha256'], 'e' * 64)
            self.assertEqual(
                candidate['evidence_citations']['physical_identity'],
                'source_provenance',
            )
            self.assertEqual(
                candidate['evidence_citations']['static_topology'],
                ['cluster-current'],
            )
            self.assertEqual(
                candidate['history_findings']['source_reported_outcomes'],
                ['regression'],
            )
            self.assertEqual(
                candidate['history_findings']['independent_verification'],
                ['not_established'],
            )

            compact_detail = PECSLiteRuntimeAdapter._compact_candidate_bound_evidence(
                target['candidate_bound_evidence'], 'current-node'
            )
            detailed_history = compact_detail['historical_evidence']
            self.assertEqual(
                detailed_history['records'][0]['source_reported_outcome'],
                'regression',
            )
            self.assertEqual(
                detailed_history['records'][0]['independent_verification'],
                'not_established',
            )
            self.assertEqual(
                detailed_history['episodes'][0]['relationship'],
                'semantic_relatedness_only',
            )
            self.assertEqual(
                detailed_history['episodes'][0]['candidate_binding']['state'],
                'unbound',
            )
            detail_evidence = compact_detail
            self.assertEqual(
                detail_evidence['source_provenance']['source_objects']
                ['current-node']['current_source_sha256'],
                'f' * 64,
            )
            self.assertEqual(
                detail_evidence['source_provenance']['source_objects']
                ['current-node']['source_range'],
                {'start': 7, 'end': 15},
            )
            self.assertEqual(
                detail_evidence['clusters'][0]['evidence_artifact_refs'],
                ['continuity/graph_index.json'],
            )

    def test_source_selector_pages_exact_pointer_and_verifies_hash(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            self._seed_projection(facade)
            facade.history_audit = Mock(side_effect=[
                {
                    'source_state': 'ingested',
                    'requested_thread_coverage': {'thread-a': 'partial'},
                    'matched_message_count': 101,
                    'next_offset': 100,
                    'events': [{'thread_id': 'thread-a', 'message_id': 'other'}],
                },
                {
                    'source_state': 'ingested',
                    'requested_thread_coverage': {'thread-a': 'partial'},
                    'matched_message_count': 101,
                    'next_offset': None,
                    'events': [{
                        'thread_id': 'thread-a',
                        'turn_id': 'turn-a',
                        'message_id': 'message-a',
                        'sha256': 'a' * 64,
                        'text': 'selected message',
                    }],
                },
            ])

            detail = facade.projection(
                'projection-1',
                source_thread_id='thread-a',
                source_turn_id='turn-a',
                source_message_id='message-a',
                source_sha256='a' * 64,
            )
            self.assertEqual(detail['selection']['kind'], 'source')
            self.assertEqual(detail['source_event']['message_id'], 'message-a')
            self.assertTrue(detail['hash_verified'])
            self.assertEqual(detail['history_paging']['pages_scanned'], 2)
            self.assertNotIn('runtime_targets', detail)
            self.assertEqual(facade.history_audit.call_count, 2)

    def test_exact_query_cache_eviction_and_session_isolation(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            adapter = Mock()
            adapter.build_projection_safe.return_value = {'runtime_targets': [], 'query': 'unchanged'}
            with patch.object(facade, '_resolve_adapter', return_value=adapter):
                result = facade.consult('  Notes.\n')
                self.assertEqual(adapter.build_projection_safe.call_args.kwargs['query'], '  Notes.\n')
                ident = result['projection_id']
                result['query'] = 'caller mutation'
                self.assertEqual(facade.projection(ident)['query'], 'unchanged')
                with self.assertRaises(LookupError):
                    PECSServiceFacade(d).projection(ident)
                with self.assertRaises(LookupError):
                    facade.projection('missing')
                self.assertEqual(adapter.build_projection_safe.call_count, 1)
                for _ in range(16): facade.consult('Notes')
                self.assertEqual(len(facade._projections), 16)
                with self.assertRaises(LookupError): facade.projection(ident)

    def test_blank_query_never_substitutes_query(self):
        with tempfile.TemporaryDirectory() as d:
            facade = PECSServiceFacade(d)
            with patch.object(facade, '_resolve_adapter') as adapter:
                for query in ('', '  ', None):
                    with self.assertRaises(ValueError): facade.consult(query)
                adapter.assert_not_called()

    def test_nested_workspace_scope_is_contained_and_keeps_parent_history_unlinked(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'parent'
            child = parent / 'Beta 2'
            external = Path(d) / 'external'
            child.mkdir(parents=True)
            external.mkdir()
            facade = PECSServiceFacade(str(parent))

            self.assertEqual(
                facade._resolve_source_workspace_root(str(parent)),
                (parent.resolve(), 'service_workspace'),
            )
            self.assertEqual(
                facade._resolve_source_workspace_root(str(child)),
                (child.resolve(), 'nested_child'),
            )
            with self.assertRaisesRegex(ValueError, 'nested child'):
                facade._resolve_source_workspace_root(str(external))

            parent_pointer = {
                'thread_id': 'parent-thread',
                'turn_id': 'parent-turn',
                'message_id': 'parent-message',
                'sha256': 'd' * 64,
                'text': 'Parent history mention; not a child code link.',
            }
            facade.history_audit = Mock(return_value={
                'evidence_class': 'historical_conversation',
                'source_state': 'ingested',
                'indexed_thread_count': 1,
                'indexed_message_count': 1,
                'matched_message_count': 1,
                'events': [parent_pointer],
            })
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'status': 'failed',
                'locality_assessment': {'state': 'insufficient_locality'},
                'runtime_targets': [{
                    'node_id': 'child-node',
                    'file': 'src/child.py',
                    'line_range': {'start': 4, 'end': 8},
                    'candidate_bound_evidence': {'historical_evidence': {'state': 'unknown'}},
                }],
            }
            indexed_health = {
                # The healthy daemon serves a valid current graph/registry
                # without requiring these optional JSON snapshot files.
                'workspace_graph_artifact_present': False,
                'workspace_registry_artifact_present': False,
                'locality_index_artifact_present': True,
                'topology_artifact_present': True,
                'source_symbol_index_artifact_present': True,
                'workspace_graph_valid': True,
                'workspace_registry_valid': True,
                'topology_ready': True,
                'source_symbol_index_valid': True,
                'locality_entry_count': 1,
            }
            with patch.object(PECSServiceFacade, 'health', return_value=indexed_health):
                with patch.object(facade, '_resolve_adapter', return_value=adapter):
                    result = facade.consult(
                        'child behavior', source_workspace_root=str(child), no_write=True
                    )

            self.assertEqual(
                adapter.build_projection_safe.call_args.kwargs['workspace_root'],
                str(child.resolve()),
            )
            self.assertTrue(
                adapter.build_projection_safe.call_args.kwargs['materialize_source_candidates']
            )
            self.assertEqual(
                adapter.build_projection_safe.call_args.kwargs['source_manifest_limit'],
                12,
            )
            scope = result['workspace_evidence_scope']
            self.assertEqual(scope['service_workspace'], str(parent.resolve()))
            self.assertEqual(scope['source_workspace'], str(child.resolve()))
            self.assertEqual(scope['relationship'], 'nested_child')
            self.assertEqual(scope['source_role'], 'possible_beta_or_test_child')
            self.assertEqual(scope['source_role_basis'], 'workspace_path_label_only')
            self.assertEqual(scope['cross_workspace_code_link'], 'not_established')
            self.assertEqual(scope['child_code']['index']['state'], 'ready')
            self.assertEqual(
                scope['child_code']['index']['optional_artifacts_missing'],
                ['workspace_graph.json', 'workspace_registry.json'],
            )
            self.assertEqual(scope['parent_history']['association'],
                             'query-matched conversation only; no child-code link')
            self.assertEqual(scope['parent_history']['citations'][0]['text_sha256'], 'd' * 64)
            self.assertNotIn(
                'parent_history',
                result['runtime_targets'][0]['candidate_bound_evidence'],
            )
            compact = facade.compact_ordinary_response_v2(result, result['projection_id'])
            self.assertEqual(compact['workspace_evidence_scope'], scope)
            citation = scope['parent_history']['citations'][0]
            source_detail = facade.projection(
                result['projection_id'],
                source_thread_id=citation['thread_id'],
                source_turn_id=citation['turn_id'],
                source_message_id=citation['message_id'],
                source_sha256=citation['text_sha256'],
            )
            self.assertTrue(source_detail['hash_verified'])
            self.assertEqual(source_detail['source_event']['thread_id'], 'parent-thread')
            self.assertFalse((child / '.pecs').exists())

    def test_selected_current_source_route_is_attached_without_runtime_claim(self):
        from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            source_path = root / "auto_toc_camlt.py"
            source = (
                "def _extract_with_opencv_grid():\n"
                "    def _validate_page_sequence():\n"
                "        return True\n"
                "    return _validate_page_sequence()\n"
            )
            source_path.write_text(source, encoding="utf-8")
            digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
            graph = build_static_workspace_graph_data(
                str(root), {"auto_toc_camlt.py": source.encode("utf-8")},
            )
            graph_id, node = next(
                (node_id, value)
                for node_id, value in graph.runtime_locality_payload.items()
                if value.get("method") == "_validate_page_sequence"
            )
            target = {
                "node_id": graph_id,
                "candidate_id": graph_id,
                "file": "auto_toc_camlt.py",
                "probable_file": "auto_toc_camlt.py",
                "probable_method": "_validate_page_sequence",
                "probable_class": "",
                "node_type": "function",
                "line_range": {"start": 1, "end": 4},
                "projection_source_sha256": digest,
                "integrity": "pass",
                "candidate_bound_evidence": {"runtime_observation": "unknown"},
            }
            projection = {"runtime_targets": [target], "source_candidates": []}

            attached = PECSServiceFacade._attach_selected_current_source_routes(
                projection, root,
            )

        self.assertEqual(attached, 1)
        self.assertEqual(target["line_range"], node["line_range"])
        self.assertEqual(target["source_pointer"]["line_range"], node["line_range"])
        evidence = target["candidate_bound_evidence"]
        self.assertEqual(
            evidence["static_graph_evidence"]["state"],
            "available_static_possible_wiring",
        )
        wiring = evidence["candidate_wiring"]
        self.assertEqual(wiring["runtime_observation"], "unknown")
        self.assertTrue(any(
            edge.get("metadata", {}).get("line") == 4
            for route in wiring["incoming_edge_fallback"]["paths"]
            for edge in route.get("edges", [])
        ))
        self.assertEqual(
            PECSServiceFacade._attach_selected_current_source_routes(
                {"runtime_targets": [{**target, "integrity": "unknown"}]}, root,
            ),
            0,
        )
        self.assertEqual(
            PECSServiceFacade._attach_selected_current_source_routes(
                {"runtime_targets": [{**target, "workspace_root": str(root / "other")}]}, root,
            ),
            0,
        )

    def test_nested_static_graph_keeps_bound_signal_slot_as_possible_route(self):
        from runtime.workspace.static_workspace_graph import build_static_workspace_graph_data

        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            source_path = child / 'Qt' / 'auto_toc_dialog_rewrite.py'
            source_path.parent.mkdir(parents=True)
            source = (
                'class _OcrExtractionWorker:\n'
                '    def run(self):\n'
                '        return True\n'
                'class AutoTOCDialog:\n'
                '    def start_ocr(self):\n'
                '        worker = _OcrExtractionWorker()\n'
                '        thread = QThread()\n'
                '        thread.started.connect(worker.run)\n'
            )
            source_path.write_text(source, encoding='utf-8')
            root = child.resolve()
            graph_data = build_static_workspace_graph_data(
                str(root), {'Qt/auto_toc_dialog_rewrite.py': source.encode()},
            )
            graph_id, node = next(
                (node_id, value)
                for node_id, value in graph_data.runtime_locality_payload.items()
                if value.get('method') == 'run'
            )
            span = node['line_range']
            digest = node['source_sha256']
            candidate = {
                'candidate_id': graph_id,
                'workspace_root': str(root),
                'file': node['file'],
                'line_range': span,
                'source_sha256': digest,
                'probable_class': node['class'],
                'probable_method': node['method'],
                'node_type': 'method',
                'source_pointer': {
                    'workspace_root': str(root), 'line_range': span,
                    'source_sha256': digest,
                },
            }
            summary, by_candidate = PECSServiceFacade._nested_static_graph_evidence(
                root, [candidate], source_paths=[source_path],
            )

        self.assertEqual(summary['scope'], 'nested_child_exact_source_snapshots_only')
        self.assertFalse(summary['parent_graph_used'])
        self.assertEqual(summary['runtime_observation'], 'unknown')
        wiring = by_candidate[graph_id]
        self.assertTrue(wiring['has_verified_path'])
        self.assertTrue(any(
            edge.get('edge_type') == 'signal_slot'
            or edge.get('type') == 'signal_slot'
            for path in wiring['paths']
            for edge in path.get('edges', [])
        ))

    def test_auto_toc_opencv_query_projects_contextual_child_candidates(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            (child / 'app').mkdir(parents=True)
            (child / 'app' / 'opencv_grid_extractor.py').write_text(
                'class TableGridExtractor:\n'
                '    def extract_with_opencv_grid(self):\n'
                '        return True\n',
                encoding='utf-8',
            )
            (child / 'app' / 'pdf_reader.py').write_text(
                'class PdfReader:\n'
                '    def extract_with_opencv_grid(self):\n'
                '        return True\n',
                encoding='utf-8',
            )
            facade = PECSServiceFacade(str(parent))
            facade.history_audit = Mock(return_value={
                'evidence_class': 'historical_conversation',
                'source_state': 'ingested',
                'indexed_thread_count': 1,
                'indexed_message_count': 1,
                'matched_message_count': 1,
                'events': [{
                    'thread_id': 'campaign', 'turn_id': 'turn-1',
                    'message_id': 'branch-role', 'sha256': 'c' * 64,
                    'role': 'user',
                    'text': 'Beta 2 is the temporary test branch for Auto-Toc.',
                }],
            })
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'status': 'failed',
                'validation_state': 'integrity_failed',
                'validated_confidence': 0.01,
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.0,
                    'threshold': 0.7,
                },
                'runtime_targets': [],
                'source_candidates': [],
                'advisory_localities': [],
            }
            with patch.object(facade, '_resolve_adapter', return_value=adapter):
                result = facade.consult(
                    'OpenCV table grid extraction',
                    source_workspace_root=str(child),
                    no_write=True,
                )

            candidates = result['nested_source_candidates']
            self.assertGreaterEqual(len(candidates), 2)
            primary = candidates[0]
            self.assertEqual(primary['file'], 'app/opencv_grid_extractor.py')
            self.assertEqual(primary['symbol_name'],
                             'TableGridExtractor.extract_with_opencv_grid')
            self.assertEqual(primary['evidence_score']['value'], 10)
            self.assertIn('table', primary['evidence_score']['matched_terms'])
            self.assertEqual(primary['evidence_score']['matched_context_dimensions'],
                             ['file', 'class', 'function'])
            self.assertEqual(primary['evidence_score']['supporting_sources'],
                             ['physical_identity'])
            self.assertEqual(primary['acceptance_state'], 'not_established')
            self.assertEqual(primary['source_pointer']['file'], primary['file'])
            self.assertTrue(primary['source_pointer']['source_sha256'])
            self.assertEqual(result['locality_assessment']['state'],
                             'insufficient_locality')
            self.assertEqual(
                result['workspace_evidence_scope']['parent_history']['association'],
                'query-matched conversation only; no child-code link',
            )
            self.assertIn('evidence=10', result['human_readable_projection'])
            self.assertIn('fields=file,class,function',
                          result['human_readable_projection'])

            compact = facade.compact_ordinary_response_v2(
                result, result['projection_id']
            )
            compact_primary = next(
                item for item in compact['candidates']
                if item.get('candidate_id') == primary['candidate_id']
            )
            self.assertEqual(compact_primary['evidence_score']['value'], 10)
            self.assertEqual(
                compact_primary['candidate_id'],
                primary['candidate_id'],
            )
            term_coverage = compact_primary['candidate_term_coverage']
            self.assertEqual(term_coverage['basis'], 'current_source_ast')
            self.assertIn('opencv', term_coverage['matched'])
            self.assertNotIn('open', term_coverage['matched'])
            self.assertNotIn('cv', term_coverage['matched'])
            self.assertEqual(
                compact_primary['evidence_score']['matched_context_dimensions'],
                ['file', 'class', 'function'],
            )
            selected = facade.projection(
                result['projection_id'],
                candidate_id=compact_primary['candidate_id'],
            )
            self.assertEqual(
                selected['candidate']['candidate_id'],
                compact_primary['candidate_id'],
            )
            card = facade.compact_locality_card_v1(result, result['projection_id'])
            self.assertIn('evidence=10', card['human_readable_projection'])
            self.assertIn('Beta 2', card['human_readable_projection'])
            self.assertEqual(card['response_view'], 'locality_card.v1')
            card_v2 = facade.compact_locality_card_v2(result, result['projection_id'])
            self.assertEqual(card_v2['response_view'], 'locality_card.v2')
            self.assertIn('Evidence sources: physical current; topology unknown', card_v2['human_readable_projection'])
            self.assertIn('app/opencv_grid_extractor.py',
                          card_v2['human_readable_projection'])
            self.assertTrue(all(
                'exact_symbol_matches' not in candidate
                for candidate in card_v2['candidates']
            ))
            self.assertEqual(
                card_v2['candidate_term_coverage_basis'], 'current_source_ast'
            )
            self.assertNotIn('artifact_citations', card_v2)
            self.assertLessEqual(len(json.dumps(card_v2).encode('utf-8')), 3500)
            self.assertFalse((child / '.pecs').exists())

    def test_nested_missing_index_uses_child_source_and_separate_parent_history(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            (child / 'app').mkdir(parents=True)
            (child / 'app' / 'notes_panel.py').write_text(
                'class NotesPanel:\n'
                '    def refresh_notes(self):\n'
                '        return True\n',
                encoding='utf-8',
            )
            facade = PECSServiceFacade(str(parent))
            facade.history_audit = Mock(return_value={
                'evidence_class': 'historical_conversation',
                'source_state': 'ingested',
                'indexed_thread_count': 2,
                'indexed_message_count': 14,
                'matched_message_count': 2,
                'events': [{
                    'thread_id': 'campaign-thread', 'turn_id': 'turn-5',
                    'message_id': 'reaction-message', 'sha256': 'a' * 64,
                    'role': 'user',
                    'text': 'Beta 2 is the temporary test branch for Auto-Toc.',
                }],
            })
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'status': 'failed',
                'validation_state': 'integrity_failed',
                'validated_confidence': 0.01,
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.0,
                    'threshold': 0.7,
                },
                'runtime_targets': [],
                'source_candidates': [],
                'advisory_localities': [],
            }
            with patch.object(facade, '_resolve_adapter', return_value=adapter):
                with patch.object(
                    facade, '_nested_source_discovery',
                    wraps=facade._nested_source_discovery,
                ) as source_discovery:
                    with patch.object(
                        facade, '_nested_static_graph_evidence',
                        wraps=facade._nested_static_graph_evidence,
                    ) as child_graph:
                        result = facade.consult(
                            'notes panel refresh behavior',
                            source_workspace_root=str(child),
                            no_write=True,
                        )

            adapter.build_projection_safe.assert_not_called()
            source_discovery.assert_called_once()
            child_graph.assert_called_once()

            self.assertEqual(result['status'], 'partial')
            self.assertEqual(result['validation_state'], 'source_scan_fallback_not_validated')
            self.assertIsNone(result['validated_confidence'])
            self.assertIsNone(result['locality_assessment']['best_relevance_score'])
            self.assertEqual(result['locality_assessment']['state'], 'insufficient_locality')
            scope = result['workspace_evidence_scope']
            self.assertEqual(scope['source_role'], 'branch_or_test_child')
            self.assertEqual(scope['source_role_basis'], 'explicit_parent_history_user_message')
            self.assertEqual(scope['source_role_pointer']['message_id'], 'reaction-message')
            self.assertEqual(scope['child_code']['index']['state'], 'missing')
            self.assertFalse(scope['child_code']['source_scan']['parent_graph_used'])
            self.assertFalse(scope['child_code']['source_scan']['persisted'])
            self.assertEqual(scope['parent_history']['indexed_message_count'], 14)
            self.assertEqual(scope['parent_history']['citations'][0]['message_id'], 'reaction-message')
            self.assertEqual(result['forensic_diagnostic']['persisted'], False)
            self.assertEqual(result['forensic_diagnostic']['suppressed'], True)
            self.assertEqual(result['forensic_diagnostic']['reason'], 'strict_no_write')

            candidate = result['advisory_localities'][0]
            self.assertEqual(candidate['candidate_kind'], 'nested_source_discovery')
            self.assertEqual(candidate['file'], 'app/notes_panel.py')
            self.assertEqual(candidate['probable_class'], 'NotesPanel')
            self.assertEqual(candidate['probable_method'], 'refresh_notes')
            self.assertEqual(candidate['line_range'], {'start': 2, 'end': 3})
            self.assertEqual(candidate['topology_state'], 'unknown_child_index_missing')
            self.assertEqual(candidate['runtime_state'], 'unknown')
            self.assertEqual(candidate['history_state'], 'candidate_link_not_established')
            self.assertEqual(candidate['evidence_score']['value'], 7)
            self.assertEqual(candidate['evidence_score']['matched_context_dimensions'],
                             ['file', 'class', 'function'])
            self.assertEqual(candidate['evidence_score']['supporting_sources'],
                             ['physical_identity'])
            self.assertEqual(candidate['acceptance_state'], 'not_established')
            self.assertIn('evidence=7', result['human_readable_projection'])
            self.assertIn('fields=file,class,function', result['human_readable_projection'])
            self.assertIn('Parent history:', result['human_readable_projection'])
            self.assertIn('no parent topology used', result['human_readable_projection'])
            self.assertLessEqual(len(result['human_readable_projection']), 1200)
            self.assertLessEqual(len(result['human_readable_projection'].splitlines()), 12)
            self.assertFalse((child / '.pecs').exists())

            compact = facade.compact_ordinary_response_v2(result, result['projection_id'])
            self.assertEqual(compact['candidate_coverage']['total'],
                             len(result['nested_source_candidates']))
            self.assertEqual(
                compact['candidates'][0]['candidate_kind'],
                'nested_source_discovery',
            )
            self.assertEqual(compact['candidates'][0]['evidence_score']['value'], 7)
            page = facade.projection(
                result['projection_id'], candidate_offset=0, candidate_limit=3
            )
            self.assertEqual(page['candidates'][0]['node_id'], candidate['node_id'])

    def test_nested_role_ignores_generic_testing_and_release_checklist_language(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            child.mkdir(parents=True)
            facade = PECSServiceFacade(str(parent))
            facade.history_audit = Mock(return_value={
                'events': [{
                    'role': 'user',
                    'thread_id': 'release-thread',
                    'turn_id': 'turn-2',
                    'message_id': 'release-message',
                    'text_sha256': 'e' * 64,
                    'text': (
                        'once ocr is done check the history on the bugs i reported '
                        'in the annotation manager and implimentations such as send '
                        'to note etc and the progress, we can start from where that '
                        'was left off as we are currently only working on the notes '
                        'and ocr modules. if ocr is done (which. it is mostly done '
                        'except for minor quirks which can only be fixed after '
                        'proper testing), we can continue with the bug fixes for '
                        'issues already found and reported so we can polish the app '
                        'enough for beta 2 git commit, win_build and mac_builds'
                    ),
                }, {
                    'role': 'user',
                    'thread_id': 'release-thread',
                    'turn_id': 'turn-3',
                    'message_id': 'unrelated-branch-message',
                    'text_sha256': 'f' * 64,
                    'text': (
                        'Beta 2 is the release target; the main branch remains '
                        'unchanged.'
                    ),
                }],
            })

            role, basis, pointer = facade._nested_source_role(
                child, 'notes panel refresh behavior'
            )

        self.assertEqual(role, 'possible_beta_or_test_child')
        self.assertEqual(basis, 'workspace_path_label_only')
        self.assertIsNone(pointer)

    def test_consumer_authored_query_cannot_establish_nested_workspace_role(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            child.mkdir(parents=True)
            facade = PECSServiceFacade(str(parent))
            facade.history_audit = Mock(return_value={
                'events': [],
                'source_state': 'ingested',
            })

            role, basis, pointer = facade._nested_source_role(
                child,
                'Beta 2 is the temporary test branch for the reported PDF viewer task',
            )

        self.assertEqual(role, 'possible_beta_or_test_child')
        self.assertEqual(basis, 'workspace_path_label_only')
        self.assertIsNone(pointer)
        facade.history_audit.assert_called_once_with(
            query='Beta 2', limit=25, offset=0, full_text=True
        )

    def test_empty_nested_source_match_is_not_presented_as_cited_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'auto-toc'
            child = parent / 'Beta 2'
            child.mkdir(parents=True)
            (child / 'unrelated.py').write_text(
                'def unrelated():\n    return True\n', encoding='utf-8'
            )
            facade = PECSServiceFacade(str(parent))
            facade.history_audit = Mock(return_value={
                'evidence_class': 'historical_conversation',
                'source_state': 'no_conversations_ingested',
                'indexed_thread_count': 0,
                'indexed_message_count': 0,
                'matched_message_count': 0,
                'events': [],
            })
            adapter = Mock()
            adapter.build_projection_safe.return_value = {
                'schema': 'pecs_lite.runtime_projection.locality_authority.v3',
                'status': 'failed',
                'locality_assessment': {
                    'state': 'insufficient_locality',
                    'best_relevance_score': 0.0,
                    'threshold': 0.7,
                },
                'runtime_targets': [],
                'source_candidates': [],
                'advisory_localities': [],
            }
            with patch.object(facade, '_resolve_adapter', return_value=adapter):
                result = facade.consult(
                    'HighlightNavigationRail',
                    source_workspace_root=str(child),
                    no_write=True,
                )
            card = facade.compact_locality_card_v1(
                result, result['projection_id']
            )
            prose = card['human_readable_projection']

            self.assertEqual(card['candidates'], [])
            self.assertIn('no current child-source candidate matched', prose)
            self.assertNotIn('current child source cited', prose)
            self.assertIn('topology/runtime unknown', prose)
            self.assertFalse((child / '.pecs').exists())

    def test_dead_pid_is_not_a_running_daemon(self):
        if os.name == 'nt': self.skipTest('POSIX probe test')
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'.pecs').mkdir();(root/'.pecs/daemon.pid').write_text('12345')
            with patch('os.kill', side_effect=ProcessLookupError):
                health=PECSServiceFacade(d).health()
            self.assertTrue(health['daemon_pid_file_present'])
            self.assertFalse(health['daemon_running'])
            self.assertFalse(health['daemon_identity_verified'])
            self.assertEqual(health['daemon_status'], 'stopped')

    def test_stale_healthy_artifact_is_not_reported_as_live_daemon(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            pecs = root / '.pecs'
            pecs.mkdir()
            (pecs / 'daemon.pid').write_text('12345')
            (pecs / 'daemon_health.json').write_text(json.dumps({
                'status': 'healthy',
                'workspace_root': str(root.resolve()),
                'pid': 12345,
                'topology_ready': True,
                'retrieval_ready': True,
                'continuity_ready': True,
            }))
            with patch('os.kill', side_effect=ProcessLookupError):
                health = PECSServiceFacade(d).health()
            self.assertFalse(health['daemon_running'])
            self.assertFalse(health['daemon_identity_verified'])
            self.assertEqual(health['daemon_status'], 'stopped')
            self.assertEqual(health['daemon_reported_status'], 'healthy')

    def test_authoritative_daemon_lease_overrides_inaccessible_pid_probe(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d).resolve()
            authority = WorkspaceAuthority(root, root, 'daemon')
            self.assertTrue(authority.acquire('test-producer'))
            try:
                (root / '.pecs' / 'daemon.pid').write_text(str(authority.record['pid']))
                health_record = {
                    'status': 'healthy',
                    'workspace_root': str(root),
                    'pid': authority.record['pid'],
                    'authority_current': True,
                    'workspace_authority': authority.record,
                    'producer_currentness': {'current': True},
                    'last_health_update': authority.record['acquired_at_ns'] / 1_000_000_000 + 1,
                }
                (root / '.pecs' / 'daemon_health.json').write_text(json.dumps(health_record))
                with patch('os.kill', side_effect=PermissionError):
                    health = PECSServiceFacade(root).health()
                self.assertTrue(health['daemon_running'])
                self.assertTrue(health['daemon_identity_verified'])
                self.assertEqual(health['daemon_status'], 'healthy')
            finally:
                authority.release()


class ConfigurationTests(unittest.TestCase):
    def test_six_clients_five_files_preserve_backups_and_idempotence(self):
        with tempfile.TemporaryDirectory(prefix='PECS client space ') as d:
            root=Path(d);(root/'.vscode').mkdir();(root/'.codex').mkdir()
            before=b'{"servers":{"other":{"command":"other"}},"inputs":[]}'
            (root/'.vscode/mcp.json').write_bytes(before)
            (root/'.codex/config.toml').write_text('model = "existing"\n')
            configs=configurations(root, sys.executable)
            self.assertEqual(len(configs),5)
            result=apply_configurations(root, configs)
            self.assertEqual((Path(result['backup'])/'.vscode/mcp.json').read_bytes(),before)
            merged=json.loads((root/'.vscode/mcp.json').read_text())
            self.assertIn('other',merged['servers']);self.assertEqual(merged['inputs'],[])
            self.assertEqual(merged['servers']['pecs']['args'][-1], str(root.resolve()))
            self.assertEqual(apply_configurations(root,configs)['changed'],[])
            for rel in ('.mcp.json','.cursor/mcp.json','.continue/mcpServers/pecs.json'):
                self.assertEqual(json.loads((root/rel).read_text())['mcpServers']['pecs']['type'],'stdio')

    def test_nested_workspace_can_pin_ancestor_for_project_history(self):
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'Auto-Toc'
            child = parent / 'Beta 2'
            child.mkdir(parents=True)
            (child / '.vscode').mkdir()
            original = {
                'servers': {
                    'pecs': {'type': 'stdio', 'command': 'old-service', 'args': []},
                    'other': {'type': 'stdio', 'command': 'keep-me'},
                }
            }
            (child / '.vscode/mcp.json').write_text(json.dumps(original))
            configs = configurations(child, sys.executable, ['vscode'], service_root=parent)
            self.assertEqual(
                json.loads(configs['.vscode/mcp.json'])['servers']['pecs']['args'][-1],
                str(parent.resolve()),
            )
            report = registration_status(child, sys.executable, ['vscode'], service_root=parent)
            self.assertEqual(report['status'], STATUS_CONFIGURED)
            saved = json.loads((child / '.vscode/mcp.json').read_text())
            self.assertEqual(saved['servers']['pecs']['args'][-1], str(parent.resolve()))
            self.assertEqual(saved['servers']['other'], original['servers']['other'])
            self.assertTrue(report['clients']['vscode']['changed'])
            backup_manifests = list((child / '.pecs/backups').glob('pecs-mcp-*/manifest.json'))
            self.assertEqual(len(backup_manifests), 1)
            self.assertEqual(json.loads(backup_manifests[0].read_text())['.vscode/mcp.json']['before_sha256'],
                             hashlib.sha256(json.dumps(original).encode()).hexdigest())

    def test_mcp_service_root_must_be_an_ancestor(self):
        with tempfile.TemporaryDirectory() as d:
            child = Path(d) / 'child'
            unrelated = Path(d) / 'elsewhere'
            child.mkdir(); unrelated.mkdir()
            with self.assertRaisesRegex(ValueError, 'ancestor'):
                configurations(child, sys.executable, service_root=unrelated)

    def test_conflict_preflight_writes_nothing(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);(root/'.mcp.json').write_text('{"mcpServers":{"pecs":{"command":"existing"}}}')
            before=(root/'.mcp.json').read_bytes()
            with self.assertRaises(ValueError):apply_configurations(root,configurations(root,sys.executable))
            self.assertEqual((root/'.mcp.json').read_bytes(),before)
            self.assertFalse((root/'.codex').exists());self.assertFalse((root/'backups').exists())

    def test_write_failure_restores_full_original_config(self):
        from integrations import pecs_mcp_config as config
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            before = b'{"mcpServers":{"other":{"command":"other"}}}'
            (root/'.mcp.json').write_bytes(before)
            real_write = config._atomic_write
            calls = []
            def fail_second(path, data):
                calls.append(path)
                if len(calls) == 2:
                    raise OSError('simulated second-file write failure')
                real_write(path, data)
            with patch.object(config, '_atomic_write', side_effect=fail_second):
                with self.assertRaises(OSError):
                    apply_configurations(root, configurations(root, sys.executable, ['claude','cursor']))
            self.assertEqual((root/'.mcp.json').read_bytes(), before)
            self.assertFalse((root/'.cursor/mcp.json').exists())

    def test_existing_toml_mcp_is_not_rewritten(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d); (root/'.codex').mkdir()
            before = b'[mcp_servers.other]\ncommand = "other"\n'
            (root/'.codex/config.toml').write_bytes(before)
            with self.assertRaises(ValueError):
                apply_configurations(root, configurations(root, sys.executable, ['codex']))
            self.assertEqual((root/'.codex/config.toml').read_bytes(), before)

    def test_symlink_escape_refused(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as outside:
            root=Path(d);(root/'.vscode').symlink_to(outside,target_is_directory=True)
            with self.assertRaises(ValueError):apply_configurations(root,configurations(root,sys.executable,['vscode']))
            self.assertEqual(list(Path(outside).iterdir()),[])


class CorrectnessTests(unittest.TestCase):
    def test_user_prose_full_stops_are_not_symbols(self):
        query='check how far that has been done in terms of designing, coding, integration and testing. research if necessary and then plan the architecture.'
        self.assertEqual(explicit_symbols(query),[])
        self.assertEqual(explicit_symbols('NotesModuleWindow. annotation_manager.py AnnotationManager.select_item.'),
                         ['NotesModuleWindow','AnnotationManager.select_item'])

    def test_exhausted_gate_is_not_run_three_times(self):
        payload={'pecs_context_validation': {'schema':'pecs.context_validation.v1', 'accepted':False,
                 'final_state':'surrendered', 'max_recovery_runs':2, 'recovery_count':2,
                 'runs':[{'attempt':'initial'},{'attempt':'recovery_1'},{'attempt':'recovery_2'}]}}
        consult=Mock(return_value=payload)
        result=run_external_consultations(consult,'Notes.')
        self.assertEqual(consult.call_count,1)
        self.assertEqual(result['external_consultation']['consultation_count'],1)
        self.assertEqual(result['external_consultation']['original_query'],'Notes.')
        self.assertFalse(result['pecs_context_validation']['accepted'])


class RegistrationStatusTests(unittest.TestCase):
    """Explicit, non-fatal MCP registration status (never silently hidden)."""

    def test_applicable_client_is_configured(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.vscode').mkdir()
            report = registration_status(root, sys.executable)
            self.assertEqual(report['status'], STATUS_CONFIGURED)
            self.assertEqual(report['clients']['vscode']['status'], STATUS_CONFIGURED)
            self.assertTrue((root / '.vscode/mcp.json').is_file())

    def test_absent_clients_are_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            report = registration_status(Path(d), sys.executable)
            self.assertEqual(report['status'], STATUS_SKIPPED)
            self.assertTrue(all(c['status'] == STATUS_SKIPPED
                                for c in report['clients'].values()))
            self.assertEqual(report['clients']['commandcode']['reason'],
                             'client not present in workspace')

    def test_unresolvable_interpreter_is_failed_not_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.vscode').mkdir()
            report = registration_status(root, '/definitely/not/a/python')
            self.assertEqual(report['status'], STATUS_FAILED)
            self.assertEqual(report['clients']['vscode']['status'], STATUS_FAILED)
            self.assertNotEqual(report['clients']['vscode']['status'], STATUS_SKIPPED)

    def test_unresolvable_server_module_is_failed_not_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.vscode').mkdir()
            with patch('integrations.pecs_mcp_config._mcp_server_resolvable', return_value=False):
                report = registration_status(root, sys.executable)
            self.assertEqual(report['status'], STATUS_FAILED)
            self.assertEqual(report['clients']['vscode']['status'], STATUS_FAILED)

    def test_existing_conflict_is_preserved(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / '.vscode').mkdir()
            before = b'{"servers":{"pecs":{"command":"existing-interpreter"}}}'
            (root / '.vscode/mcp.json').write_bytes(before)
            report = registration_status(root, sys.executable)
            self.assertEqual(report['status'], STATUS_CONFLICT_PRESERVED)
            self.assertEqual(report['clients']['vscode']['status'], STATUS_CONFLICT_PRESERVED)
            self.assertEqual((root / '.vscode/mcp.json').read_bytes(), before)


class InstallerRegistrationWiringTests(unittest.TestCase):
    def test_register_mcp_consumers_returns_status(self):
        from install_workspace_integration import register_mcp_consumers
        with tempfile.TemporaryDirectory() as d:
            report = register_mcp_consumers(Path(d))
            self.assertIn('status', report)
            self.assertIn(report['status'],
                          {STATUS_CONFIGURED, STATUS_SKIPPED, STATUS_CONFLICT_PRESERVED, STATUS_FAILED})

    def test_explicit_service_root_is_forwarded(self):
        from install_workspace_integration import register_mcp_consumers
        with tempfile.TemporaryDirectory() as d:
            parent = Path(d) / 'parent'; child = parent / 'child'
            child.mkdir(parents=True)
            with patch('integrations.pecs_mcp_config.registration_status', return_value={'status': STATUS_CONFIGURED}) as register:
                report = register_mcp_consumers(child, parent)
            self.assertEqual(report['status'], STATUS_CONFIGURED)
            register.assert_called_once_with(child, sys.executable, service_root=parent)


class PrePlanInvariantWordingTests(unittest.TestCase):
    def test_instruction_assets_require_consult_completion_before_plan(self):
        assets = Path(__file__).resolve().parents[1] / 'workspace_assets'
        files = [
            assets / '.pecs/PECS_CONSUMER_PROTOCOL.md',
            assets / '.commandcode/instructions.md',
            assets / '.github/copilot-instructions.md',
            assets / '.kimi/instructions.md',
            assets / '.continue/rules/PECS_CONTEXT_RULE.md',
        ]
        for path in files:
            with self.subTest(file=path.name):
                text = re.sub(r'\s+', ' ', path.read_text(encoding='utf-8'))
                self.assertIn('COMPLETE', text)
                self.assertIn('entering plan mode', text)
        protocol = re.sub(
            r'\s+', ' ',
            (assets / '.pecs/PECS_CONSUMER_PROTOCOL.md').read_text(encoding='utf-8'),
        )
        self.assertIn("consumer's understanding of what must be located in code", protocol)
        self.assertIn('omit broad neighboring concepts', protocol)


if __name__ == '__main__': unittest.main()
