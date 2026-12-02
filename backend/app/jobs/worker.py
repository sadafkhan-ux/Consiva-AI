"""Polling worker for the agent_jobs queue (docs/architecture §B/§N step 9). Run as a
separate process from the API: `python -m app.jobs.worker`.

Scales two ways, both resting on `SELECT ... FOR UPDATE SKIP LOCKED` in jobs/queue.py:
WORKER_CONCURRENCY slots inside one process, and more than one process against the
same queue. Concurrency lives here rather than in the job bodies because on Linux the
scan path is already a plain coroutine -- run_scan_isolated() only shells out to a
child process on Windows -- so N scans in one event loop really do overlap.

Two independent loops run here, and keeping them apart is the point:

  * the job pump claims work and runs it in up to N slots;
  * the maintenance loop reaps stale jobs, dispatches due monitoring schedules and
    runs the two SLA sweeps.

These used to be one loop, with the job processed inline. That meant a long job
blocked every periodic duty for its whole duration -- including reap_stale_jobs, the
one mechanism that recovers a hung job, so a wedged job prevented its own recovery and
nothing else ran either (scanner/crawler.py's run_scan_isolated carries the live
incident: one job held the only worker 15+ minutes and five later scans never started).
"""

import asyncio
import contextlib
import logging
import os
import signal
import socket
import sys
import time
import uuid
from pathlib import Path

from dotenv import load_dotenv

# Must also run before app.db.session is imported, because that module builds the
# engine at import time.
#
# The worker is deliberately CROSS-TENANT: the SLA sweeps walk every organisation's
# rows and the monitoring dispatcher walks every schedule, and there is no single
# org_id to scope them to. Once the API moves to the least-privilege role that
# migration 0018 creates, row-level security would correctly show this process
# nothing -- and the sweeps would stop silently, which is the worst way for them to
# stop. So the worker takes its own connection string when one is given.
#
# The .env load below is not redundant. This block runs BEFORE app.config is imported,
# and app.config is what reads .env -- so without this, a WORKER_DATABASE_URL that
# lives in the file rather than in the real environment was invisible here, and the
# worker quietly ran on the restricted role with every sweep returning nothing. That
# is the exact silent failure the paragraph above warns about, reintroduced by the
# order of two imports. `override=False` keeps a real environment variable (compose,
# systemd) winning over the file.
load_dotenv(Path(__file__).resolve().parents[2] / ".env", override=False)

if os.getenv("WORKER_DATABASE_URL"):
    os.environ["DATABASE_URL"] = os.environ["WORKER_DATABASE_URL"]

# Must run before any event loop is created (see scanner/run_single_scan.py for the
# full explanation): the LangGraph checkpointer's psycopg needs SelectorEventLoop on
# Windows; Playwright needs Proactor. This process handles "analyze" jobs (checkpointer,
# needs Selector) directly, and dispatches "scan" jobs (Playwright) to an isolated child
# process via scanner/crawler.py's run_scan_isolated(), which sidesteps the conflict
# with plain (non-asyncio) subprocess.run rather than needing Proactor itself.
if sys.platform == "win32":
    asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

from app.agents.breach.services import sla_service as incident_sla_service
from app.agents.dsr.services import sla_service as dsr_sla_service
from app.agents.regwatch.services import action_sla_service as regwatch_action_sla_service
from app.config import get_settings
from app.core import versions
from app.db.models import AgentJob
from app.db.repositories import ropa_repository, stage_repository
from app.db.session import async_session_factory
from app.jobs import capacity, queue
from app.services import (
    analysis_service,
    consent_api_chain_service,
    dsr_run_service,
    incident_run_service,
    monitoring_service,
    regwatch_run_service,
    report_cache_service,
    ropa_run_service,
    scan_service,
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# How long an idle worker waits before looking for queued work again. This is the floor on the hand-off between
# the steps of one scan (the console enqueues the analysis the moment the crawl is seen to finish, and nothing
# runs it until the next poll). Measured on scan ac537cef: ~2.1s from crawl-complete to analysis start. 0.5s costs
# the database two trivially cheap indexed SELECTs per second per idle worker (status, run_after index).
POLL_INTERVAL_SECONDS = 0.5
# The maintenance loop's own cadence, now that it no longer shares the job loop. 2s was
# never a requirement of the work -- a DSR deadline is measured in days and a monitoring
# interval in hours -- it was just whatever the job poll happened to be. 30s also keeps
# three cross-tenant queries off the database 15x less often, which matters more now
# that several workers may each be running them.
MAINTENANCE_INTERVAL_SECONDS = 30
# How often the worker logs what it is doing about capacity (running, CPU, memory, why it is holding), so an operator can see why jobs are waiting.
CAPACITY_REPORT_SECONDS = 30
WORKER_ID = f"{socket.gethostname()}-{uuid.uuid4().hex[:8]}"


async def _process_one(job: AgentJob) -> None:
    if job.job_type == "scan":
        scan_id = uuid.UUID(job.payload["scan_id"])
        await scan_service.execute_scan_and_persist(scan_id, job.payload["url"])
        # Continuous Monitoring (Build Plan Component 9): a no-op for a manually-
        # requested scan (nothing references it as schedule-triggered); for a
        # scheduled one, diffs against baseline and re-enters analysis on material
        # change. Runs only after a SUCCESSFUL scan -- execute_scan_and_persist raises
        # on failure, which skips this line entirely, same as any other job failure.
        await monitoring_service.maybe_run_diff_after_scan(scan_id)
    elif job.job_type == "consent_api_chain":
        # One API-requested scan, end to end: crawl, analyse, notify. The console's
        # two-step flow still uses the separate "scan" and "analyze" types above and is
        # untouched -- see services/consent_api_chain_service for why an integrator
        # needs the phases joined and a person does not.
        await consent_api_chain_service.run(
            uuid.UUID(job.payload["scan_id"]),
            uuid.UUID(job.payload["org_id"]),
            uuid.UUID(job.payload["user_id"]),
        )
    elif job.job_type == "consent_webhook":
        await consent_api_chain_service.deliver_webhook(job.payload)
    elif job.job_type == "analyze":
        await analysis_service.run_analysis(
            uuid.UUID(job.payload["agent_run_id"]),
            uuid.UUID(job.payload["scan_id"]),
            uuid.UUID(job.payload["org_id"]),
        )
    elif job.job_type == "render_reports":
        # Pre-generation: print and keep a finished scan's reports so the first download is already waiting (services/report_cache_service.py).
        await report_cache_service.prewarm(uuid.UUID(job.payload["scan_id"]))
    elif job.job_type == "ropa_discovery":
        # Agent 2 (Data Discovery / ROPA) connector run: connects to the
        # customer's database and reads its schema, which can take as long as
        # the slowest table -- exactly the kind of work that must not run
        # inside a request (ropa_run_service.run_discovery_for_source creates
        # the run and enqueues this; this is the only place that actually
        # calls discover_and_analyze). Uses this same agent_jobs queue rather
        # than a second job framework.
        await ropa_run_service.execute_queued_discovery(
            uuid.UUID(job.payload["run_id"]),
            uuid.UUID(job.payload["org_id"]),
        )
    elif job.job_type == "ropa_evidence_analysis":
        # Agent 2 evidence-push: the adapter already handed us its data, but
        # analysis now also calls the LLM for enrichment of ambiguous columns
        # -- a real network call that can hang or retry for minutes against a
        # slow/unavailable model (an incident proved exactly this). That's the
        # same "must not run inside a request" condition ropa_discovery is
        # queued for above, so this queues too (ropa_run_service.
        # ingest_pushed_evidence creates the run and enqueues this; this is the
        # only place that actually calls run_pipeline_enriched for a push).
        await ropa_run_service.execute_queued_evidence_analysis(
            uuid.UUID(job.payload["run_id"]),
            uuid.UUID(job.payload["org_id"]),
            job.payload["evidence"],
        )
    elif job.job_type == "dsr_search":
        # Agent 3 (DSR Fulfillment) subject search across authorized sources. Uses
        # this same agent_jobs queue rather than a third job framework -- a DSR
        # search can take as long as the slowest source, which is exactly the kind
        # of work that must not run inside a request.
        await dsr_run_service.execute_queued_search(
            uuid.UUID(job.payload["request_id"]),
            uuid.UUID(job.payload["org_id"]),
            job_id=job.id,
        )
    elif job.job_type == "dsr_execute":
        # Executes the APPROVED actions on a DSR case. Safe to retry: every action
        # claims an idempotency key before it does anything, so a job that dies
        # mid-flight and is retried returns the previous outcome for work already
        # done rather than performing a deletion twice (§25).
        await dsr_run_service.execute_queued_actions(
            uuid.UUID(job.payload["request_id"]),
            uuid.UUID(job.payload["org_id"]),
            job_id=job.id,
        )
    elif job.job_type == "incident_analysis":
        # Agent 4 (Breach Response) analysis: derive the affected-data map from ROPA,
        # seed the timeline from evidence, assess risk. Queued because it reads schema
        # baselines and iterates evidence, which should not sit inside a request.
        #
        # Containment is deliberately NOT a job type. A person performs a tracked
        # action and attests to it; a queued "disable account" job would be exactly the
        # fake execution the build forbids.
        await incident_run_service.run_analysis(
            uuid.UUID(job.payload["incident_id"]),
            uuid.UUID(job.payload["org_id"]),
            job_id=job.id,
        )
    elif job.job_type == "regwatch_collect":
        # Agent 5 (Regulatory Watch): fetch one approved source, compare it against
        # the accepted baseline, and raise a finding if anything moved -- including
        # when the fetch FAILED, which is a finding in its own right.
        await regwatch_run_service.run_collection(
            uuid.UUID(job.payload["source_id"]),
            uuid.UUID(job.payload["org_id"]),
            job_id=job.id,
        )
    elif job.job_type == "regwatch_assess":
        # Relevance, priority and impact are deterministic and always run; the
        # interpretation step is optional and its failure leaves an open question on
        # the finding rather than failing the job.
        await regwatch_run_service.run_assessment(
            uuid.UUID(job.payload["finding_id"]),
            uuid.UUID(job.payload["org_id"]),
            job_id=job.id,
        )
    elif job.job_type == "enterprise_scan":
        # The Enterprise full-site crawl (app/enterprise): resumable, so a job re-run after a crash continues rather than starts over.
        from app.enterprise.jobs import run_enterprise_scan

        # An Enterprise scan runs for as long as the site needs (a 150-page site took 28 minutes), far past the reaper's threshold, which is sized for the 5-page
        # scan. Without a heartbeat the reaper took the job back while it was still running and this same worker started it a second time: two runs of one scan,
        # which deadlocked on ent_frontier (swaransoft.com, 27 Nov 2026; 8 of 21 Enterprise jobs had been reaped). The lease is renewed while the scan runs, so a
        # live scan is never reaped and a dead worker's scan is still recovered after the usual threshold.
        heartbeat = asyncio.create_task(_renew_lease_while_running(job.id))
        try:
            await run_enterprise_scan(job.payload)
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
    elif (job.job_type == "mlfive_scan" or job.job_type == "mlfive_analyze" or job.job_type == "mlfive_render_reports"
          or job.job_type == "mlfive_consent_webhook" or job.job_type == "mlfive_consent_api_chain"):
        # ML Five-Page Scan (app/ml_five_page): its own copy of the 5-page agent, run exactly as the original jobs above are. Imported here, so the worker
        # loads the copy only when an ML job arrives. No Continuous Monitoring diff: that belongs to the original agent.
        from app.ml_five_page.jobs import run_mlfive_job

        await run_mlfive_job(job.job_type, job.payload)
    else:
        raise ValueError(f"Unknown job_type: {job.job_type}")


LEASE_RENEW_SECONDS = 60


async def _renew_lease_while_running(job_id: uuid.UUID) -> None:
    """Renews a running job's lease every LEASE_RENEW_SECONDS until cancelled. A failed renewal is logged and retried on the next beat; it never stops the job."""
    while True:
        await asyncio.sleep(LEASE_RENEW_SECONDS)
        try:
            async with async_session_factory() as db:
                await queue.renew_lease(db, job_id, worker_id=WORKER_ID)
                await db.commit()
        except Exception:
            logger.warning("Could not renew the lease of job %s; will try again", job_id, exc_info=True)


async def _sleep_or_stop(stopping: asyncio.Event, seconds: float) -> None:
    """Sleep, but wake the moment shutdown is requested, so SIGTERM doesn't have to
    wait out a full interval before anything responds to it."""
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(stopping.wait(), timeout=seconds)


async def _run_job(job: AgentJob) -> None:
    """One job start to finish, including recording its own outcome.

    Every exception is handled in here. This runs as a detached task, so anything that
    escaped would surface only as an "exception was never retrieved" warning at garbage
    collection time, and the job row would sit at status="running" until the reaper
    noticed it ten minutes later.
    """
    logger.info("Processing job %s (%s)", job.id, job.job_type)
    try:
        await _process_one(job)
    except Exception as exc:  # a bad job must not kill the worker loop
        logger.exception("Job %s (%s) failed", job.id, job.job_type)
        try:
            from app.monitoring import events as error_events      # the error monitor: records the failure and, when it matters, emails an administrator
            await error_events.record_job_failure(job.job_type, job.payload if isinstance(job.payload, dict) else None, exc)
        except Exception:
            logger.exception("Could not record the job failure as an error event")
        async with async_session_factory() as db:
            # A failure that running the job again cannot cure (ScanNotPossible) is not retried.
            await queue.mark_failed(db, job.id, str(exc), retryable=getattr(exc, "retryable", True))
            await db.commit()
    else:
        async with async_session_factory() as db:
            await queue.mark_done(db, job.id)
            await db.commit()


async def _maintenance_loop(stopping: asyncio.Event) -> None:
    """Stale-job reaping, the monitoring dispatcher and the two SLA sweeps.

    Every step is wrapped. On the old shared loop, reaping and dispatch were bare, so a
    failure there killed the process and `restart: unless-stopped` brought it back --
    crude, but it did not fail silently. On a dedicated task an unhandled exception
    would instead kill just this task and leave the pump running happily, which is
    exactly the silent stop the DSR sweep's own comment warns about. So each step
    catches, logs and continues, and the loop itself is the only thing that can end.
    """
    while not stopping.is_set():
        try:
            async with async_session_factory() as db:
                reaped = await queue.reap_stale_jobs(db)
                await db.commit()
            if reaped:
                logger.warning("Reaped %d stale job(s) whose worker never released them", reaped)
        except Exception:
            logger.exception("Stale-job reaping failed; continuing with the other duties")

        # A ROPA run whose queue job has permanently failed would otherwise stay
        # "pending"/"analyzing" forever; close it with the job's real error.
        try:
            async with async_session_factory() as db:
                closed = await ropa_repository.fail_runs_with_dead_jobs(db)
                await db.commit()
            if closed:
                logger.warning("ROPA: closed %d run(s) whose processing job had failed", closed)
        except Exception:
            logger.exception("ROPA stuck-run reconciliation failed; continuing with the other duties")

        # A stage left "running" after its scan finished (its worker was stopped mid-stage) would show a finished scan with a stage still spinning.
        try:
            async with async_session_factory() as db:
                orphans = await stage_repository.close_orphan_stages(db)
                await db.commit()
            if orphans:
                logger.warning("Closed %d stage(s) left running by a finished scan", orphans)
        except Exception:
            logger.exception("Orphan-stage sweep failed; continuing with the other duties")

        try:
            async with async_session_factory() as db:
                dispatched = await monitoring_service.dispatch_due_schedules(db)
            if dispatched:
                logger.info("Monitoring: dispatched %d due scheduled re-scan(s)", dispatched)
        except Exception:
            logger.exception("Monitoring dispatch failed; continuing with the other duties")

        # Agent 3 SLA sweep (§36). Rides this loop rather than adding a scheduler: a
        # DSR deadline is measured in days, so once every maintenance tick is far more
        # often than it needs to be. Best-effort -- a DB hiccup while flagging an SLA
        # must not stop the worker from processing jobs.
        try:
            async with async_session_factory() as db:
                breached = await dsr_sla_service.sweep_overdue(db)
                await db.commit()
            if breached:
                logger.warning("DSR: %d case(s) newly past their SLA", breached)
        except Exception:
            logger.exception("DSR SLA sweep failed; continuing with job processing")

        # Agent 4 incident sweep. Rides the same loop for the same reason, and flags
        # the organisation's own internal response target -- NOT a statutory deadline.
        # Whether a notification obligation applies is a decision for a person against
        # approved guidance, never a timer.
        try:
            async with async_session_factory() as db:
                overdue = await incident_sla_service.sweep_overdue(db)
                await db.commit()
            if overdue:
                logger.warning(
                    "Incidents: %d newly past their internal response target", overdue
                )
        except Exception:
            logger.exception("Incident sweep failed; continuing with job processing")

        # Agent 5 action sweep. Flags work whose own target date has passed -- the
        # organisation's date, never a statutory one, which every row it writes says
        # explicitly. Marks once per action and never again, because this loop runs
        # every tick and the audit log is append-only.
        try:
            async with async_session_factory() as db:
                overdue = await regwatch_action_sla_service.sweep_overdue(db)
                await db.commit()
            if overdue:
                logger.warning(
                    "Regulatory watch: %d action(s) newly past their target date", overdue
                )
        except Exception:
            logger.exception("Regulatory action sweep failed; continuing with job processing")

        # Agent 5 due-source sweep. Enqueues rather than collecting inline, so one
        # slow regulator cannot hold up every other organisation's watch. A source
        # whose interval has elapsed and which is NOT collected is the failure mode
        # this agent exists to make visible, so a failure here is logged loudly.
        try:
            enqueued = await regwatch_run_service.sweep_due_sources()
            if enqueued:
                logger.info("Regulatory watch: %d source collection(s) enqueued", enqueued)
        except Exception:
            logger.exception(
                "Regulatory watch sweep failed; due sources were NOT enqueued this tick"
            )

        # System monitoring: a round of automatic checks (Claude key, database, stuck jobs, failing AI calls) and the alert emails. A no-op until a round is due.
        try:
            # Imported under its own name: `monitoring_service` is already the Continuous Monitoring service (imported at the top of this file and used above).
            from app.monitoring import service as system_monitor_service

            await system_monitor_service.run_round()
        except Exception:
            logger.exception("System monitoring round failed; continuing")

        await _sleep_or_stop(stopping, MAINTENANCE_INTERVAL_SECONDS)


async def _job_pump(stopping: asyncio.Event, governor: capacity.Governor) -> None:
    """Keep as many jobs running as the machine can take right now (app/jobs/capacity.py), and never await one inline."""
    if isinstance(governor, int):
        governor = capacity.FixedSlots(governor)
    in_flight: set[asyncio.Task] = set()
    last_report = 0.0

    while not stopping.is_set():
        claimed: list[AgentJob] = []
        free = governor.claimable(len(in_flight))
        if time.monotonic() - last_report >= CAPACITY_REPORT_SECONDS:
            last_report = time.monotonic()
            cpu, mem = governor.load.cpu_busy_percent(), governor.load.memory_available_mb()
            logger.info("Capacity: %d of up to %d jobs running; CPU %s, memory available %s; %s", len(in_flight), governor.slots,
                        f"{cpu:.0f}%" if cpu is not None else "unknown", f"{mem:.0f} MB" if mem is not None else "unknown", governor.last_reason)
        if free > 0:
            try:
                async with async_session_factory() as db:
                    claimed = await queue.dequeue_batch(db, worker_id=WORKER_ID, limit=free)
                    # Commit before running anything: the claim has to be durable, not
                    # just row-locked, before this transaction's connection goes back
                    # to the pool. See dequeue_batch's docstring.
                    await db.commit()
            except Exception:
                logger.exception("Could not claim jobs; retrying after the poll interval")

        for job in claimed:
            task = asyncio.create_task(_run_job(job), name=f"job-{job.id}")
            in_flight.add(task)
            # discard, not remove: the shutdown drain below may already have taken it.
            task.add_done_callback(in_flight.discard)

        if claimed:
            continue  # slots may still be free, and more work may be queued -- refill now

        if in_flight:
            # Every slot is busy. Wake on the first completion rather than sleeping a
            # fixed interval, so a freed slot is refilled immediately; the timeout is
            # what still bounds the wait when nothing finishes.
            await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED, timeout=POLL_INTERVAL_SECONDS)
        else:
            await _sleep_or_stop(stopping, POLL_INTERVAL_SECONDS)

    if in_flight:
        # Shutting down: stop claiming, but let what is already running finish and
        # record its own outcome. Anything still going when the container's
        # stop_grace_period expires is SIGKILLed and recovered by reap_stale_jobs --
        # correct, but ten minutes later, so the grace period is set in
        # docker-compose.prod.yml to cover a realistic scan instead.
        logger.info("Shutting down: waiting for %d in-flight job(s)", len(in_flight))
        await asyncio.gather(*in_flight, return_exceptions=True)


async def run_forever() -> None:
    settings = get_settings()
    logger.info("Worker code: %s", versions.describe())
    governor = capacity.governor_for(settings)
    logger.info("Worker %s starting: up to %d jobs at once (%s), taking more only while CPU is under %d%% and memory remains", WORKER_ID, governor.slots,
                "set by WORKER_CONCURRENCY" if settings.worker_concurrency > 0 else "from the CPU count", settings.worker_target_cpu_percent)

    stopping = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        # Not available on Windows' ProactorEventLoop; there the process is stopped
        # the blunt way and reap_stale_jobs cleans up, same as before.
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stopping.set)

    tasks = {
        asyncio.create_task(_maintenance_loop(stopping), name="maintenance"),
        asyncio.create_task(_job_pump(stopping, governor), name="job-pump"),
    }

    # If either loop ends -- shutdown signal, or a bug that got past its own handlers
    # -- bring the other down too and let the process exit, so the restart policy is
    # what decides what happens next. A worker running with half its duties silently
    # missing is the failure mode worth avoiding.
    done, _pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    stopping.set()
    for task in done:
        # .exception() re-raises on a cancelled task, so a Ctrl-C landing between the
        # wait and this line must not turn shutdown reporting into its own crash.
        if task.cancelled():
            continue
        if (exc := task.exception()) is not None:
            logger.error("Worker loop %r exited with an exception", task.get_name(), exc_info=exc)
    await asyncio.gather(*tasks, return_exceptions=True)
    logger.info("Worker %s stopped", WORKER_ID)


if __name__ == "__main__":
    asyncio.run(run_forever())
