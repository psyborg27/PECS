import unittest
from pecs_query.evidence_contract import source_symbols

class SourceBindingIdentityTests(unittest.TestCase):
    def test_sequential_duplicate_same_scope_marks_later_effective(self):
        rows = source_symbols('def f():\n    return 1\ndef f():\n    return 2\n')
        self.assertEqual([row['source_binding']['state'] for row in rows], ['shadowed', 'effective'])
        self.assertEqual(rows[0]['source_binding']['shadowed_by']['line'], 3)

    def test_conditional_decorated_and_registered_bindings_are_uncertain(self):
        for source in (
            'if FLAG:\n    def f():\n        pass\ndef f():\n    pass\n',
            '@decorate\ndef f():\n    pass\ndef f():\n    pass\n',
            'def f():\n    pass\ndef f():\n    pass\nregistry.register(f)\n',
        ):
            rows = source_symbols(source)
            self.assertTrue(all(row['source_binding']['state'] == 'uncertain' for row in rows))

    def test_annotation_only_assignment_does_not_break_source_snapshot(self):
        rows = source_symbols(
            'def f():\n    pass\nvalue: object\ndef f():\n    pass\n'
        )
        self.assertEqual([row['source_binding']['state'] for row in rows], ['shadowed', 'effective'])

    def test_earlier_binding_alias_is_recorded(self):
        rows = source_symbols('def f():\n    return 1\nprevious = f\ndef f():\n    return 2\n')
        self.assertEqual(rows[0]['source_binding']['prior_binding_reference_state'], 'established_alias_before_rebinding')

    def test_nested_scope_duplicates_are_separate(self):
        rows = source_symbols('def outer():\n    def f():\n        pass\n    def f():\n        pass\ndef f():\n    pass\n')
        self.assertEqual([row['source_binding']['state'] for row in rows], ['single_definition', 'shadowed', 'effective', 'single_definition'])

if __name__ == '__main__':
    unittest.main()
