import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.commandcode_adapter import CommandCodeAdapter
from integrations.consumer_integration_core import ConsultationPolicy, ConsumerIntegrationConfig
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


class DummyTopologyRetriever:
    def build_minimal_context(self, object_id):
        return {"object_id": object_id}


class CommandCodeAdapterTests(unittest.TestCase):
    def setUp(self):
        self.policy_patch = patch.object(
            ConsumerIntegrationConfig,
            "load",
            return_value=ConsultationPolicy(global_enabled=True),
        )
        self.policy_patch.start()
        self.addCleanup(self.policy_patch.stop)
        self.projection_patch = patch.object(
            PECSLiteRuntimeAdapter,
            "build_projection_safe",
            side_effect=lambda **kwargs: {
                "canonical_query": {
                    "consumer": kwargs["query_source"],
                    "issue": kwargs["query"],
                    "metadata": {"query_source": kwargs["query_source"]},
                },
                "runtime_targets": [],
            },
        )
        self.projection_call = self.projection_patch.start()
        self.addCleanup(self.projection_patch.stop)

    def test_commandcode_adapter_queries_pecs_lite_with_commandcode_source(self):
        adapter = CommandCodeAdapter(
            topology_retriever=DummyTopologyRetriever(),
            workspace_root=Path.cwd(),
        )
        result = adapter.build_commandcode_context(
            object_id="test-object",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            profile_class="frontier",
            local_vs_frontier="frontier",
            reasoning_capability_class="very_high",
        )

        canonical_query = result["canonical_query"]
        self.assertEqual(
            canonical_query.get("consumer"),
            "commandcode",
            "CommandCode adapter must identify the consumer in the canonical query payload",
        )
        self.assertEqual(canonical_query["issue"], "test-object")
        self.assertEqual(canonical_query["metadata"]["query_source"], "commandcode")
        self.assertEqual(self.projection_call.call_args.kwargs["query"], "test-object")
        self.assertEqual(self.projection_call.call_args.kwargs["query_source"], "commandcode")
        self.assertEqual(
            result.get("adapter"),
            "commandcode",
            "CommandCode adapter result must identify the adapter",
        )
        self.assertEqual(
            result.get("continuity_context", {}),
            {"object_id": "test-object"},
            "CommandCode adapter should preserve the injected continuity context shape",
        )


if __name__ == "__main__":
    unittest.main()
