"""A busy model provider: retried requests, a provider that stays down, and the run's time limit."""

import asyncio
import json

from pydantic_ai.exceptions import ModelRateLimitError
from pydantic_ai.messages import ModelMessage, ModelResponse, ToolCallPart
from pydantic_ai.models.function import AgentInfo, FunctionModel

from ai_newsletter import pipeline
from ai_newsletter.agents import triage_agent, verifier
from ai_newsletter.config import MODEL_RETRY_ATTEMPTS
from ai_newsletter.models import RunRecord
from tests.helpers import DEMO_DAY, DEMO_RUN, QUILLSTACK_EVENT, answer, verdict


def busy(times: int, output: dict, retry_after: float = 0) -> tuple[FunctionModel, list[int]]:
    """A fake model that answers 429 `times` times, then returns `output`."""
    calls: list[int] = []

    def respond(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        calls.append(1)
        if len(calls) <= times:
            raise ModelRateLimitError("fake", "temporarily rate-limited upstream", retry_after=retry_after)
        return ModelResponse(parts=[ToolCallPart(info.output_tools[0].name, json.dumps(output))])

    return FunctionModel(respond), calls


async def run(tmp_path, triage_model, verifier_model) -> RunRecord:
    with triage_agent.override(model=triage_model), verifier.override(model=verifier_model):
        folder = await pipeline.run_day(DEMO_DAY, tmp_path, replay_from=DEMO_RUN)
    return RunRecord.model_validate_json((folder / "run.json").read_text())


async def test_a_busy_provider_is_retried_and_the_run_goes_on(tmp_path):
    model, calls = busy(3, QUILLSTACK_EVENT)
    record = await run(tmp_path, model, answer(verdict()))
    assert len(calls) == 4
    assert record.status == "partial"  # the demo's OpenAI feed is down
    assert record.events[0].selected


async def test_a_provider_that_stays_busy_fails_the_run_with_the_reason(tmp_path):
    model, calls = busy(1000, QUILLSTACK_EVENT)
    record = await run(tmp_path, model, answer(verdict()))
    assert len(calls) == MODEL_RETRY_ATTEMPTS
    assert record.status == "failed"
    assert record.errors == ["ModelRateLimitError: temporarily rate-limited upstream"]


async def test_a_wait_longer_than_the_retry_window_fails_at_once(tmp_path):
    model, calls = busy(1000, QUILLSTACK_EVENT, retry_after=3600)
    record = await run(tmp_path, model, answer(verdict()))
    assert len(calls) == 1
    assert record.status == "failed"


async def test_the_run_time_limit_ends_model_steps_with_a_report(tmp_path, monkeypatch):
    monkeypatch.setattr(pipeline, "RUN_TIME_LIMIT_SECONDS", 0.2)

    async def stuck(messages: list[ModelMessage], info: AgentInfo) -> ModelResponse:
        await asyncio.sleep(5)
        raise AssertionError("the time limit should have stopped this run")

    record = await run(tmp_path, answer(QUILLSTACK_EVENT), FunctionModel(stuck))
    assert record.events[0].error.startswith("RunTimedOut")
    assert record.status == "failed"
    assert "Kontrola nebyla dokončena" in record.report
