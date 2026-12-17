# Copyright 2026 EPAM Systems, Inc. (“EPAM”)
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Tests for the Sovara observability provider. The callback handler is faked: sovara-langchain is optional."""

from __future__ import annotations

import asyncio
import sys
import types
from unittest.mock import Mock, patch

from types import SimpleNamespace

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.runnables import RunnableLambda

from codemie.enterprise.observability import sovara_provider
from codemie.enterprise.observability.sovara_provider import (
    PROJECT,
    SUBTRACE,
    TRACE_ID,
    TRACE_NAME,
    TURN_INPUT,
    USER_ID,
    SovaraObservabilityProvider,
)


class RecordingHandler(BaseCallbackHandler):
    """Stands in for SovaraCallbackHandler and keeps the tool events it receives."""

    def __init__(self):
        self.events = []
        self.flush = Mock(return_value=True)

    def on_tool_start(self, serialized, input_str, *, run_id, parent_run_id=None, inputs=None, **kwargs):
        self.events.append(("start", serialized["name"], inputs, parent_run_id))

    def on_tool_end(self, output, *, run_id, **kwargs):
        self.events.append(("end", output))

    def on_tool_error(self, error, *, run_id, **kwargs):
        self.events.append(("error", type(error).__name__))


@pytest.fixture
def handler():
    return RecordingHandler()


@pytest.fixture
def provider(handler):
    provider = SovaraObservabilityProvider()
    provider._handler = handler
    return provider


class TestLifecycle:
    def test_initialize_creates_one_handler_with_the_configured_server(self, monkeypatch):
        fake = types.ModuleType("sovara_langchain")
        fake.SovaraCallbackHandler = Mock()
        monkeypatch.setitem(sys.modules, "sovara_langchain", fake)
        monkeypatch.setattr(sovara_provider.config, "SOVARA_API_KEY", "test-organization-key")
        monkeypatch.setattr(sovara_provider.config, "SOVARA_SERVER_URL", "https://sovara.example")
        provider = SovaraObservabilityProvider()

        provider.initialize()

        kwargs = fake.SovaraCallbackHandler.call_args.kwargs
        assert (kwargs["api_key"], kwargs["base_url"]) == ("test-organization-key", "https://sovara.example")
        assert kwargs["http_client"] is provider._http  # One connection pool for every project.
        assert provider.is_enabled()
        assert provider.get_callback_handler() is fake.SovaraCallbackHandler.return_value

        provider.shutdown()

        assert provider._http.is_closed

    def test_initialize_failure_leaves_the_provider_disabled(self, monkeypatch):
        fake = types.ModuleType("sovara_langchain")
        fake.SovaraCallbackHandler = Mock(side_effect=ValueError("bad settings"))
        monkeypatch.setitem(sys.modules, "sovara_langchain", fake)
        provider = SovaraObservabilityProvider()

        with patch.object(sovara_provider, "logger") as logger:
            provider.initialize()

        assert not provider.is_enabled() and provider.get_callback_handler() is None
        assert "error_type=ValueError" in logger.warning.call_args[0][0]
        assert provider.should_trace_request(None) is False
        assert provider.create_workflow_trace_context("exec-1", None, "W", None) is None

    def test_shutdown_flushes_queued_runs(self, provider, handler):
        provider._http = Mock()

        provider.shutdown()

        handler.flush.assert_called_once_with()
        provider._http.close.assert_called_once_with()

    @pytest.mark.parametrize(
        ("override", "recorded"),
        [(None, True), (True, True), ("true", True), (False, False), ("false", False), ("False", False), (0, False)],
    )
    def test_per_request_override_decides_recording(self, provider, override, recorded):
        metadata = {} if override is None else {"observability_traces_enabled": override}

        assert provider.should_trace_request(metadata) is recorded


class TestMetadata:
    def test_chat_agent_names_its_conversation_trace_and_project(self, provider):
        metadata = {
            **provider.build_agent_metadata("Helper", "conv-1", "gpt-5", username="ada"),
            **provider.build_run_metadata(project=" payments ", user_input="hello"),
        }

        assert metadata == {
            TRACE_ID: "codemie:chat:conv-1",
            TRACE_NAME: "Helper",
            USER_ID: "ada",
            SUBTRACE: "Helper",
            PROJECT: "payments",
            TURN_INPUT: "hello",
        }

    def test_workflow_trace_names_the_execution_and_agent_nodes_join_it(self, provider):
        trace = provider.create_workflow_trace_context("exec-1", "wf-1", "Release notes", "ada")

        assert trace.metadata == {
            "run_name": "Release notes",
            TRACE_ID: "codemie:workflow:exec-1",
            TRACE_NAME: "Release notes",
            USER_ID: "ada",
        }
        assert provider.get_workflow_trace_context("exec-1") is trace
        assert provider.build_agent_metadata("Writer", "conv-9", "gpt-5", trace_context=trace) == {
            TRACE_ID: "codemie:workflow:exec-1",
            TRACE_NAME: "Release notes",
            SUBTRACE: "Writer",
        }
        assert provider.clear_workflow_trace_context("exec-1") is True
        assert provider.get_workflow_trace_context("exec-1") is None

    @pytest.mark.parametrize("project", [None, "", "   "])
    def test_missing_project_is_left_out(self, provider, project):
        assert provider.build_run_metadata(project=project) == {}


class TestObserve:
    def test_call_inside_a_run_is_a_tool_step_of_it(self, provider, handler):
        observe = provider.make_observe_decorator()

        @observe(name="search")
        def search(query):
            return f"results for {query}"

        parents = []

        def node(_):
            parents.append(sovara_provider._current_run_id())
            return search(query="ci")

        assert RunnableLambda(node).invoke(None, {"callbacks": [handler]}) == "results for ci"
        assert handler.events == [("start", "search", {"query": "ci"}, parents[0]), ("end", "results for ci")]

    def test_errors_are_recorded_and_propagate_and_capture_flags_hide_values(self, provider, handler):
        observe = provider.make_observe_decorator()

        @observe(name="fails")
        def fails():
            raise ValueError("boom")

        @observe(name="private", capture_input=False, capture_output=False)
        async def private(secret):
            return secret

        def node(_):
            with pytest.raises(ValueError, match="boom"):
                fails()
            return asyncio.run(private(secret="token"))

        assert RunnableLambda(node).invoke(None, {"callbacks": [handler]}) == "token"
        assert [event[:3] if event[0] == "start" else event for event in handler.events] == [
            ("start", "fails", {}),
            ("error", "ValueError"),
            ("start", "private", {}),
            ("end", None),
        ]

    def test_calls_outside_a_run_or_before_initialization_run_unrecorded(self, handler):
        provider = SovaraObservabilityProvider()
        observe = provider.make_observe_decorator()

        @observe(name="search")
        def search():
            return "results"

        assert search() == "results"  # Not initialized.
        provider._handler = handler
        assert search() == "results"  # Initialized, outside a LangChain run.
        assert handler.events == []


class TestWorkflowConfig:
    @staticmethod
    def _graph_config(provider, user):
        from codemie.workflows.workflow import WorkflowExecutor

        workflow = Mock()
        workflow.workflow_config.recursion_limit = 10
        workflow.workflow_config.get_max_concurrency.return_value = 1
        workflow.workflow_config.id, workflow.workflow_config.name = "wf-1", "Release notes"
        workflow.workflow_config.project = "payments"
        workflow.execution_id, workflow.user_input, workflow.user = "exec-1", "v2", user
        with patch("codemie.workflows.workflow.get_observability_provider", return_value=provider):
            return WorkflowExecutor._build_graph_config(workflow)

    def test_workflow_run_config_carries_the_handler_and_the_sovara_trace(self, provider, handler):
        member = SimpleNamespace(id="user-1", project_names=["payments"], admin_project_names=[])

        config = self._graph_config(provider, member)

        assert config["callbacks"] == [handler]
        assert config["run_name"] == "Release notes"
        assert config["metadata"] == {
            "run_name": "Release notes",
            TRACE_ID: "codemie:workflow:exec-1",
            TRACE_NAME: "Release notes",
            USER_ID: "user-1",
            PROJECT: "payments",
            TURN_INPUT: "v2",
        }

    def test_a_shared_workflow_run_by_a_non_member_is_not_filed_under_its_project(self, provider):
        outsider = SimpleNamespace(id="user-2", project_names=["other"], admin_project_names=[])

        assert PROJECT not in self._graph_config(provider, outsider)["metadata"]
