"""One run for one day, start to finish. Read this file first: it is the whole flow.

    collect (code) -> triage (model) -> verify each event (model + read tool) -> select (code)
    -> render the report (code) -> save the run (code)

The run always ends with a truthful status:
    complete  every source was read and every chosen event verified
    partial   the report exists, but a source or a verification is missing (the report says which)
    failed    no usable result; the report says so and history keeps the last good run
"""

import time
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from pydantic_ai.exceptions import AgentRunError, UsageLimitExceeded
from pydantic_ai.usage import RunUsage, UsageLimits

from ai_newsletter import days, report, store
from ai_newsletter.agents import FETCH_TOOL, VerifyDeps, triage_agent, triage_prompt, verifier, verify_prompt
from ai_newsletter.config import (
    MAX_EVENTS_TO_VERIFY,
    MAX_ITEMS,
    MAX_REQUESTS_PER_RUN,
    MODEL,
    RUN_COST_LIMIT_USD,
    RUN_TIME_LIMIT_SECONDS,
)
from ai_newsletter.models import Candidate, EventPlan, EventResult, HistoryItem, Rejection, RunRecord, Skip, Usage
from ai_newsletter.sources import collect
from ai_newsletter.web import Web

PREFETCH_PER_EVENT = 3  # the event's own links, read before the model starts
# For the whole run. The cost limit needs the provider to report cost (OpenRouter does); the request
# cap is a safety net in case it does not.
LIMITS = UsageLimits(cost_limit=Decimal(str(RUN_COST_LIMIT_USD)), request_limit=MAX_REQUESTS_PER_RUN)


BUDGET_SPENT = "run usage limit reached"
OVER_LIMIT = "over the verification limit"


class RunFailed(Exception):
    pass


async def run_day(day: date, data_dir: Path, replay_from: Path | None = None, agentic: bool = True) -> Path:
    """Run the whole pipeline for `day` and return the folder with report.md and run.json.

    replay_from: a previous run folder; its saved pages are used instead of the live web.
    agentic: False gives the single-pass baseline, which may not read any extra page.
    """
    web = Web(store.load_snapshot(replay_from) if replay_from else None)
    start, end = days.window(day)
    record = RunRecord(
        day=day,
        window_start=start,
        window_end=end,
        started_at=datetime.now(UTC),
        mode="replay" if replay_from else "live",
        variant="agentic" if agentic else "single_pass",
        model=MODEL,
    )
    usage = RunUsage()
    deadline = time.monotonic() + RUN_TIME_LIMIT_SECONDS
    try:
        history, rejected = store.load_history(data_dir, day), store.load_rejections(data_dir, day)
        await _run(record, web, history, rejected, usage, agentic, deadline)
        if record.events and all(event.error for event in record.events):
            raise RunFailed("no event could be verified")
        problems = any(not c.ok for c in record.coverage) or any(e.error for e in record.events)
        record.status = "partial" if problems else "complete"
    except (RunFailed, AgentRunError) as error:
        record.status = "failed"
        record.errors.append(f"{type(error).__name__}: {error}")
    record.finished_at = datetime.now(UTC)
    record.usage = Usage(
        requests=usage.requests,
        input_tokens=usage.input_tokens,
        output_tokens=usage.output_tokens,
        cost_usd=usage.cost or Decimal(0),
    )
    record.report = report.render(record)
    return store.save(data_dir, record, web.pages)


async def _run(
    record: RunRecord,
    web: Web,
    history: list[HistoryItem],
    rejected: dict[str, Rejection],
    usage: RunUsage,
    agentic: bool,
    deadline: float,
) -> None:
    record.candidates, record.coverage = await collect(web, record.day)
    if not any(source.ok for source in record.coverage):
        raise RunFailed("no source could be read")
    web.allow_hosts_of([candidate.url for candidate in record.candidates])

    if not record.candidates:
        return
    by_id = {candidate.id: candidate for candidate in record.candidates}
    triage = await triage_agent.run(
        triage_prompt(record.day, record.candidates, history, rejected),
        deps=set(by_id),
        usage=usage,
        usage_limits=LIMITS,
        timeout=_time_left(deadline),
    )
    plans = triage.output.events
    record.skipped = triage.output.skipped
    record.skipped += [Skip(candidate_ids=p.candidate_ids, reason=OVER_LIMIT) for p in plans[MAX_EVENTS_TO_VERIFY:]]

    for plan in plans[:MAX_EVENTS_TO_VERIFY]:
        if any(event.error and event.error.startswith(BUDGET_SPENT) for event in record.events):
            record.events.append(EventResult(plan=plan, error=f"{BUDGET_SPENT} before this event"))
            continue
        candidates = [by_id[candidate_id] for candidate_id in plan.candidate_ids]
        record.events.append(await verify_event(plan, candidates, record.day, web, history, usage, agentic, deadline))
    select(record.events, record.day, history)
    record.rejected = rejections(record)


async def verify_event(
    plan: EventPlan,
    candidates: list[Candidate],
    day: date,
    web: Web,
    history: list[HistoryItem],
    usage: RunUsage,
    agentic: bool,
    deadline: float | None = None,
) -> EventResult:
    result = EventResult(plan=plan)
    deps = VerifyDeps(web)
    for candidate in candidates[:PREFETCH_PER_EVENT]:
        deps.pages[candidate.url] = await web.get(candidate.url)
    deps.summaries = {candidate.url: candidate.summary for candidate in candidates if candidate.summary}
    prompt = verify_prompt(day, plan, candidates, deps, history)
    try:
        run = await verifier.run(
            prompt,
            deps=deps,
            toolsets=[FETCH_TOOL] if agentic else [],
            usage=usage,
            usage_limits=LIMITS,
            timeout=_time_left(deadline),
        )
        result.verdict = run.output
    except UsageLimitExceeded as error:
        result.error = f"{BUDGET_SPENT}: {error}"
    except AgentRunError as error:
        result.error = f"{type(error).__name__}: {error}"
    result.pages_read = [url for url, page in deps.pages.items() if page.ok]
    result.refused_urls = deps.refused
    return result


def _time_left(deadline: float | None) -> float | None:
    return None if deadline is None else max(deadline - time.monotonic(), 0.001)


def select(events: list[EventResult], day: date, history: list[HistoryItem]) -> None:
    """Drop what is not new, already reported or weak, keep the top MAX_ITEMS."""
    reported = {item.source_url for item in history}
    keep, kept_sources = [], set()
    for event in events:
        verdict = event.verdict
        if verdict is None:
            event.drop_reason = "not verified"
        elif not verdict.include:
            event.drop_reason = f"verifier excluded it: {verdict.reason}"
        elif verdict.kind in ("old_news", "unconfirmed"):
            event.drop_reason = f"kind is {verdict.kind}"
        elif verdict.source_url in reported:
            event.drop_reason = "already reported in an earlier digest"
        elif verdict.source_url in kept_sources:
            event.drop_reason = "same source as another item in this report"
        # Vendors date posts in US time, so the day before still counts; a repeat is caught by history.
        elif (
            verdict.kind != "discovery" and verdict.released_on and not day - timedelta(1) <= verdict.released_on <= day
        ):
            event.drop_reason = f"released on {verdict.released_on}, not on the target day"
        else:
            keep.append(event)
            kept_sources.add(verdict.source_url)
    keep.sort(key=lambda event: (event.verdict.kind == "discovery", -event.verdict.impact))
    for rank, event in enumerate(keep):
        event.selected = rank < MAX_ITEMS
        event.drop_reason = None if event.selected else f"not in the top {MAX_ITEMS}"


def rejections(record: RunRecord) -> list[Rejection]:
    """Links turned down on their content (by triage or by the verifier), to remember for later runs.

    Not remembered: events that could not be verified, or lost only to the item limit; they were never judged.
    """
    decisions = [(skip.candidate_ids, skip.reason) for skip in record.skipped if skip.reason != OVER_LIMIT]
    decisions += [
        (event.plan.candidate_ids, event.verdict.reason)
        for event in record.events
        if event.verdict and (not event.verdict.include or event.verdict.kind in ("old_news", "unconfirmed"))
    ]
    urls = {candidate.id: candidate.url for candidate in record.candidates}
    return [
        Rejection(day=record.day, url=urls[candidate_id], reason=reason[:300])
        for candidate_ids, reason in decisions
        for candidate_id in candidate_ids
        if candidate_id in urls
    ]
