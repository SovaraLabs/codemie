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

"""Sovara observability provider: records CodeMie runs in Sovara, one Sovara project per CodeMie project.

The provider only observes. ``get_callback_handler`` returns ``sovara_langchain.SovaraCallbackHandler``,
which records model and tool calls from LangChain callback events and sends each finished run from a
background thread, so CodeMie never waits for Sovara and runs unrecorded when Sovara is unavailable.

- A conversation is a trace (``codemie:chat:<conversation_id>``); each message is a turn.
- A workflow execution is a trace (``codemie:workflow:<execution_id>``); each run or resume is a turn,
  and each agent node is a subtrace named after its assistant.
- An assistant that another assistant delegates to is recorded in the calling assistant's turn.

Runs are filed under the Sovara project whose key is the CodeMie project name; projects are provisioned
outside CodeMie. A chat or workflow run is filed under its project only when the user running it is a member.
``sovara-langchain`` comes with the CodeMie Enterprise package, not with core: the factory selects this
provider only when it is installed, and it is imported here only then.
"""

# ruff: noqa: ARG002, PLR0913, PLR0917 - ObservabilityProvider fixes these signatures; Sovara ignores
# the arguments it does not record.

from __future__ import annotations

import inspect
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import wraps
from typing import Any

from codemie.configs import config, logger

from .base import ObservabilityProvider

# Memory bounds: each step holds its call's input until the run is sent. Runs past them are not
# recorded (open runs, queued runs) or are truncated (steps).
_MAX_OPEN_RUNS = 200
_MAX_STEPS_PER_RUN = 500
_MAX_QUEUED_RUNS = 20

# Run metadata keys read by sovara_langchain.SovaraCallbackHandler.
PROJECT = "sovara_project"
TRACE_ID = "sovara_trace_id"
TRACE_NAME = "sovara_trace_name"
TURN_INPUT = "sovara_turn_input"
USER_ID = "sovara_user_id"
SUBTRACE = "sovara_subtrace"


@dataclass(frozen=True)
class SovaraWorkflowTrace:
    """Trace context of a workflow execution; ``metadata`` goes into the workflow's run config."""

    execution_id: str
    workflow_id: str | None
    metadata: dict[str, Any] = field(default_factory=dict)


def _present(values: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in values.items() if value is not None and value != ""}


def _current_run_id() -> uuid.UUID | None:
    """Return the LangChain run the caller executes in, or None outside one."""
    from langchain_core.runnables.config import ensure_config  # noqa: PLC0415 - imported where used, like sovara

    return getattr(ensure_config().get("callbacks"), "parent_run_id", None)


class SovaraObservabilityProvider(ObservabilityProvider):
    """Records agent runs and workflow executions in Sovara from LangChain callbacks."""

    def __init__(self) -> None:
        self._handler: Any | None = None
        self._http: Any | None = None
        self._workflows: dict[str, SovaraWorkflowTrace] = {}
        self._lock = threading.Lock()

    def initialize(self) -> None:
        try:
            import httpx  # noqa: PLC0415 - imported with the optional package
            from sovara_langchain import SovaraCallbackHandler  # noqa: PLC0415 - optional package

            # One connection pool for every project's client; the handler otherwise opens one per project.
            self._http = httpx.Client(timeout=30.0, limits=httpx.Limits(max_connections=20, keepalive_expiry=4.0))
            self._handler = SovaraCallbackHandler(
                api_key=config.SOVARA_API_KEY,
                base_url=config.SOVARA_SERVER_URL,
                http_client=self._http,
                max_open_runs=_MAX_OPEN_RUNS,
                max_steps_per_run=_MAX_STEPS_PER_RUN,
                max_queued_runs=_MAX_QUEUED_RUNS,
            )
            logger.info("Sovara observability provider initialized")
        except Exception as exc:
            logger.warning(f"Sovara observability provider disabled. error_type={type(exc).__name__}")

    def shutdown(self) -> None:
        if self._handler is None:
            return
        try:
            if not self._handler.flush():
                logger.warning("Sovara flush on shutdown timed out; unsent runs were not recorded")
            self._http.close()
        except Exception as exc:
            logger.warning(f"Sovara flush on shutdown failed. error_type={type(exc).__name__}")

    def is_enabled(self) -> bool:
        return self._handler is not None

    def get_callback_handler(self) -> Any | None:
        return self._handler

    def should_trace_request(self, request_metadata: dict | None) -> bool:
        if self._handler is None:
            return False
        override = (request_metadata or {}).get("observability_traces_enabled")
        if override is None:
            return True
        if isinstance(override, str):
            return override.strip().lower() == "true"
        return override is True

    def build_run_metadata(self, *, project: str | None = None, user_input: str | None = None) -> dict:
        return _present({PROJECT: (project or "").strip(), TURN_INPUT: user_input})

    def build_agent_metadata(
        self,
        agent_name: str,
        conversation_id: str,
        llm_model: str,
        username: str | None = None,
        tags: list[str] | None = None,
        trace_context: Any | None = None,
    ) -> dict:
        # The trace keys apply when the agent run is a top-level run; the subtrace name when it runs
        # inside another recorded run, such as a workflow or a calling assistant.
        if isinstance(trace_context, SovaraWorkflowTrace):
            run = {key: trace_context.metadata.get(key) for key in (TRACE_ID, TRACE_NAME)}
        else:
            run = {TRACE_ID: f"codemie:chat:{conversation_id}", TRACE_NAME: agent_name}
        return _present({**run, USER_ID: username, SUBTRACE: agent_name})

    def create_workflow_trace_context(
        self,
        execution_id: str,
        workflow_id: str | None,
        workflow_name: str,
        user_id: str | None,
        session_id: str | None = None,
        tags: list[str] | None = None,
    ) -> Any | None:
        if self._handler is None:
            return None
        metadata = _present(
            {
                "run_name": workflow_name,
                TRACE_ID: f"codemie:workflow:{execution_id}",
                TRACE_NAME: workflow_name,
                USER_ID: user_id,
            }
        )
        trace = SovaraWorkflowTrace(execution_id=execution_id, workflow_id=workflow_id, metadata=metadata)
        with self._lock:
            self._workflows[execution_id] = trace
        return trace

    def get_workflow_trace_context(self, execution_id: str) -> Any | None:
        with self._lock:
            return self._workflows.get(execution_id)

    def clear_workflow_trace_context(self, execution_id: str) -> bool:
        with self._lock:
            return self._workflows.pop(execution_id, None) is not None

    def make_observe_decorator(self) -> Any:
        """Return ``observe(name=...)``, which records the decorated call as a tool step of the current run.

        Calls outside a LangChain run, or before the provider is initialized, run unrecorded.
        ``capture_input=False`` and ``capture_output=False`` leave out the arguments and the result.
        The call itself, its result and its exceptions are unchanged.
        """

        def observe(name: str | None = None, *, capture_input: bool = True, capture_output: bool = True, **_: Any):
            def decorate(fn: Callable[..., Any]) -> Callable[..., Any]:
                label = name or getattr(fn, "__name__", "observed")
                step = _ObservedStep(self, label, capture_input, capture_output)

                if inspect.iscoroutinefunction(fn):

                    @wraps(fn)
                    async def arun(*args: Any, **kwargs: Any) -> Any:
                        run_id = step.start(args, kwargs)
                        try:
                            result = await fn(*args, **kwargs)
                        except BaseException as exc:
                            step.fail(run_id, exc)
                            raise
                        step.end(run_id, result)
                        return result

                    return arun

                @wraps(fn)
                def run(*args: Any, **kwargs: Any) -> Any:
                    run_id = step.start(args, kwargs)
                    try:
                        result = fn(*args, **kwargs)
                    except BaseException as exc:
                        step.fail(run_id, exc)
                        raise
                    step.end(run_id, result)
                    return result

                return run

            return decorate

        return observe


class _ObservedStep:
    """Reports an observed call to the provider's callback handler; never raises."""

    def __init__(self, provider: SovaraObservabilityProvider, name: str, capture_input: bool, capture_output: bool):
        self._provider = provider
        self._name = name
        self._capture_input = capture_input
        self._capture_output = capture_output

    def start(self, args: tuple, kwargs: dict) -> uuid.UUID | None:
        handler = self._provider.get_callback_handler()
        if handler is None:
            return None
        try:
            parent = _current_run_id()
            if parent is None:
                return None
            run_id = uuid.uuid4()
            inputs = ({**kwargs, "args": list(args)} if args else dict(kwargs)) if self._capture_input else {}
            handler.on_tool_start({"name": self._name}, "", run_id=run_id, parent_run_id=parent, inputs=inputs)
            return run_id
        except Exception as exc:
            logger.warning(f"Sovara could not record an observed call. error_type={type(exc).__name__}")
            return None

    def end(self, run_id: uuid.UUID | None, result: Any) -> None:
        if run_id is not None:
            self._provider.get_callback_handler().on_tool_end(result if self._capture_output else None, run_id=run_id)

    def fail(self, run_id: uuid.UUID | None, exc: BaseException) -> None:
        if run_id is not None:
            self._provider.get_callback_handler().on_tool_error(exc, run_id=run_id)
