"""Builds and compiles the consent agent's LangGraph StateGraph (docs/architecture §E).

Uses a Postgres-backed checkpointer so a human-review pause survives a process
restart — the whole point of using LangGraph here instead of a hand-rolled state
machine. `langgraph-checkpoint-postgres`'s exact setup call has moved between minor
versions; confirm `AsyncPostgresSaver.from_conn_string()` + `.setup()` against the
version pinned in pyproject.toml on first run (see docs/architecture §P).
"""

import asyncio
import logging
from contextlib import AsyncExitStack

from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.graph import END, StateGraph

from app.ml_five_page.agents.consent_agent.nodes.audit import write_audit_log
from app.ml_five_page.agents.consent_agent.nodes.classify_rules import classify_rules
from app.ml_five_page.agents.consent_agent.nodes.create_findings import create_findings
from app.ml_five_page.agents.consent_agent.nodes.create_rule_findings import create_rule_findings
from app.ml_five_page.agents.consent_agent.nodes.human_review_gate import human_review_gate
from app.ml_five_page.agents.consent_agent.nodes.llm_reasoning import llm_reasoning
from app.ml_five_page.agents.consent_agent.nodes.normalize import normalize
from app.ml_five_page.agents.consent_agent.nodes.retrieve_rag import retrieve_rag
from app.ml_five_page.agents.consent_agent.nodes.validate_output import validate_output
from app.ml_five_page.agents.consent_agent.state import AgentState
from app.config import get_settings

# `failed` used to go straight to write_audit_log, which skipped findings creation
# entirely -- so an analysis timeout produced a scan with zero findings even when the
# rules engine had already matched. Measured on a real hubspot.com scan: three rules
# matched (including post-reject tracking, the finding this product exists to make),
# the model timed out after nine minutes, and the customer saw nothing at all.
#
# It now routes to a node that persists the rule matches as findings without a
# narrative, every one flagged for human review. Losing the model should cost the
# explanation, not the finding.
_VALIDATION_ROUTES = {
    "valid": "create_findings",
    "retry": "llm_reasoning",
    "failed": "create_rule_findings",
}


def _route_after_validation(state: AgentState) -> str:
    return _VALIDATION_ROUTES[state.validation_status]


def _route_after_retrieval(state: AgentState) -> str:
    """A failed retrieval skips the model: with no provisions to cite, the deterministic findings are the
    honest output (same fallback as a failed analysis)."""
    return "create_rule_findings" if state.rag_failed else "llm_reasoning"


def build_graph() -> StateGraph:
    graph = StateGraph(AgentState)

    graph.add_node("normalize", normalize)
    graph.add_node("classify_rules", classify_rules)
    graph.add_node("retrieve_rag", retrieve_rag)
    graph.add_node("llm_reasoning", llm_reasoning)
    graph.add_node("validate_output", validate_output)
    graph.add_node("create_findings", create_findings)
    graph.add_node("create_rule_findings", create_rule_findings)
    graph.add_node("human_review_gate", human_review_gate)
    graph.add_node("write_audit_log", write_audit_log)

    graph.set_entry_point("normalize")
    graph.add_edge("normalize", "classify_rules")
    graph.add_edge("classify_rules", "retrieve_rag")
    graph.add_conditional_edges("retrieve_rag", _route_after_retrieval)
    graph.add_edge("llm_reasoning", "validate_output")
    graph.add_conditional_edges("validate_output", _route_after_validation)
    graph.add_edge("create_findings", "human_review_gate")
    # Through the SAME review gate as a normal finding. A rule-derived finding with no
    # narrative needs a person more than an explained one does, not less.
    graph.add_edge("create_rule_findings", "human_review_gate")
    graph.add_edge("human_review_gate", "write_audit_log")
    graph.add_edge("write_audit_log", END)

    return graph


logger = logging.getLogger(__name__)

_exit_stack: AsyncExitStack | None = None
_compiled_graph = None
# Serialises the first build. The worker runs several jobs concurrently and nothing
# builds the graph at startup, so without this two analyze jobs starting together
# both passed the `is not None` check, each opened a checkpointer pool, and the
# second overwrote `_exit_stack` -- leaking the first pool for the process lifetime.
# Created lazily and keyed to the running loop: an asyncio.Lock is bound to the loop
# it is first contended on, and tests (and a restarted lifespan) use fresh loops.
_build_lock: asyncio.Lock | None = None
_build_lock_loop: asyncio.AbstractEventLoop | None = None


def _get_build_lock() -> asyncio.Lock:
    global _build_lock, _build_lock_loop
    loop = asyncio.get_running_loop()
    if _build_lock is None or _build_lock_loop is not loop:
        _build_lock = asyncio.Lock()
        _build_lock_loop = loop
    return _build_lock


async def get_compiled_graph():
    """Lazily builds the checkpointer + compiled graph once per process. Call
    `close_graph_resources()` from the FastAPI lifespan shutdown to release the pool."""
    global _exit_stack, _compiled_graph
    if _compiled_graph is not None:
        return _compiled_graph

    async with _get_build_lock():
        # Re-checked under the lock: a caller that waited here finds the graph the
        # first one built, rather than building its own.
        if _compiled_graph is not None:
            return _compiled_graph

        settings = get_settings()
        stack = AsyncExitStack()
        try:
            checkpointer = await stack.enter_async_context(
                AsyncPostgresSaver.from_conn_string(settings.psycopg_database_url)
            )
            await _ensure_checkpoint_tables(checkpointer)
            graph = build_graph().compile(checkpointer=checkpointer)
        except BaseException:
            # A failed build must not leave an open pool behind with nothing
            # referencing it.
            await stack.aclose()
            raise

        # Published only once complete, so no caller ever sees a half-built graph.
        _exit_stack = stack
        _compiled_graph = graph
        return _compiled_graph


async def _ensure_checkpoint_tables(checkpointer) -> None:
    """Create the checkpoint tables, or confirm somebody already did.

    `setup()` issues DDL, which the application's database role is not guaranteed to
    have: running the API as a least-privilege user (migration 0018) is the whole
    point of row-level security, and such a role cannot CREATE TABLE. On those
    deployments the tables are created by the owner -- by migrate.py, or by a first
    boot that ran privileged -- and this call is the only thing that needed DDL.

    So a permission error is tolerated ONLY after confirming the tables are actually
    there. Starting up without a working checkpointer would mean a human-review pause
    silently failing to survive a restart, which is worse than refusing to start.
    """
    try:
        await checkpointer.setup()
        return
    except Exception as exc:
        if not _is_permission_error(exc):
            raise
        logger.info(
            "No DDL rights for the checkpointer; assuming its tables already exist "
            "and verifying before continuing."
        )

    try:
        await checkpointer.aget_tuple({"configurable": {"thread_id": "__startup_probe__"}})
    except Exception as exc:
        raise RuntimeError(
            "The LangGraph checkpoint tables are missing and this database role "
            "cannot create them. Run migrations as the owner, or grant the role "
            "CREATE on the schema."
        ) from exc


def _is_permission_error(exc: BaseException) -> bool:
    """psycopg raises InsufficientPrivilege; match on the SQLSTATE rather than the
    class, so this keeps working across driver versions."""
    seen: list[BaseException] = []
    err: BaseException | None = exc
    while err is not None and err not in seen:
        seen.append(err)
        if getattr(err, "sqlstate", None) == "42501":
            return True
        err = err.__cause__
    return "permission denied" in str(exc).lower()


async def close_graph_resources() -> None:
    global _exit_stack, _compiled_graph
    if _exit_stack is not None:
        await _exit_stack.aclose()
    _exit_stack = None
    _compiled_graph = None
