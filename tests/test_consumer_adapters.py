import unittest
from pathlib import Path
from unittest.mock import patch

from integrations.commandcode_adapter import CommandCodeAdapter
from integrations.continue_adapter import ContinueAdapter
from integrations.copilot_adapter import CopilotAdapter
from integrations.kimi_adapter import KimiAdapter
from integrations.consumer_integration_core import ConsultationPolicy, ConsumerIntegrationConfig
from integrations.pecs_lite_runtime_adapter import PECSLiteRuntimeAdapter


class DummyTopologyRetriever:
    def build_minimal_context(self, object_id):
        return {"object_id": object_id}


class ConsumerAdapterIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.workspace_root = Path.cwd()
        self.topology_retriever = DummyTopologyRetriever()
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

    def assert_consumer_query(self, result, consumer, query):
        canonical_query = result["canonical_query"]
        self.assertEqual(canonical_query["consumer"], consumer)
        self.assertEqual(canonical_query["issue"], query)
        self.assertEqual(canonical_query["metadata"]["query_source"], consumer)
        self.assertEqual(self.projection_call.call_args.kwargs["query"], query)
        self.assertEqual(self.projection_call.call_args.kwargs["query_source"], consumer)

    def test_copilot_adapter_uses_pecs_lite_query_source(self):
        adapter = CopilotAdapter(
            topology_retriever=self.topology_retriever,
            workspace_root=self.workspace_root,
        )
        result = adapter.build_copilot_context(
            object_id="copilot-object",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            profile_class="frontier",
            local_vs_frontier="frontier",
            reasoning_capability_class="very_high",
        )

        self.assert_consumer_query(result, "copilot", "copilot-object")
        self.assertEqual(result.get("adapter"), "copilot")

    def test_continue_adapter_uses_pecs_lite_query_source(self):
        adapter = ContinueAdapter(
            topology_retriever=self.topology_retriever,
            workspace_root=self.workspace_root,
        )
        result = adapter.build_continue_context(
            object_id="continue-object",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            profile_class="frontier",
            local_vs_frontier="frontier",
            reasoning_capability_class="very_high",
        )

        self.assert_consumer_query(result, "continue", "continue-object")
        self.assertEqual(result.get("adapter"), "continue")

    def test_kimi_adapter_uses_pecs_lite_query_source(self):
        adapter = KimiAdapter(
            topology_retriever=self.topology_retriever,
            workspace_root=self.workspace_root,
        )
        result = adapter.build_kimi_context(
            object_id="kimi-object",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            profile_class="frontier",
            local_vs_frontier="frontier",
            reasoning_capability_class="very_high",
        )

        self.assert_consumer_query(result, "kimi", "kimi-object")
        self.assertEqual(result.get("adapter"), "kimi")

    def test_commandcode_adapter_uses_pecs_lite_query_source(self):
        adapter = CommandCodeAdapter(
            topology_retriever=self.topology_retriever,
            workspace_root=self.workspace_root,
        )
        result = adapter.build_commandcode_context(
            object_id="commandcode-object",
            model_name="gpt-4o",
            model_source="openai",
            context_window=250000,
            model_size="large",
            provider="openai",
            profile_class="frontier",
            local_vs_frontier="frontier",
            reasoning_capability_class="very_high",
        )

        self.assert_consumer_query(result, "commandcode", "commandcode-object")
        self.assertEqual(result.get("adapter"), "commandcode")


if __name__ == "__main__":
    unittest.main()
