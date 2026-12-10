"""Plain-Python helpers behind the dashboard buttons.

No Streamlit in this file, so everything here can be tested with pytest.
app.py only draws the screen and calls these functions.

The dashboard walks through one story, in six steps (see STEPS):
    start the shop -> break the database -> monitor detects -> agent fixes
    -> human approves -> recovered
DemoSession keeps track of where we are in that story. It is shared by every
browser tab, so a second screen shows the same demo.
"""

import statistics
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

from dbagent.agents.query_optimizer.agent import (
    build_agent,
    new_state,
    route_after_investigate,
    route_after_propose,
    route_after_verify,
)
from dbagent.agents.query_optimizer.apply_fix import (
    INDEX_BUILD_TIMEOUT_MS,
    ApplyError,
    apply_fix_to_main,
    rollback_sql,
)
from dbagent.agents.query_optimizer.detector import SlowQuery, worst_query
from dbagent.agents.query_optimizer.monitor import LiveMonitor, MonitorStatus
from dbagent.agents.query_optimizer.report import build_report, save_report
from dbagent.agents.query_optimizer.sandbox import fill_params, main_plan_step, measure_query_ms
from dbagent.agents.query_optimizer.tools import QueryOptimizerTools
from dbagent.core.config import PROJECT_ROOT, load_llm_settings, load_sandbox_db_url, load_settings
from dbagent.core.db import Database
from dbagent.core.llm import LLMClient
from shopsim import scenarios
from shopsim.database import ShopDatabase
from shopsim.settings import load_shop_db_url
from shopsim.stats import ActionSummary
from shopsim.traffic import TrafficGenerator

REPORTS_DIR = PROJECT_ROOT / "reports"

# Names customers would use for each shop action.
ACTION_LABELS = {
    "my_orders": "My orders",
    "product_page": "Product page",
    "browse_category": "Browse category",
    "customer_profile": "Customer profile",
    "place_order": "Checkout",
}


def action_label(name: str) -> str:
    return ACTION_LABELS.get(name, name.replace("_", " ").capitalize())


# ---------- latency history (for the chart) ----------

class LatencyHistory:
    """p95 of every shop action over time. Records at most once every `every_s` seconds."""

    def __init__(self, every_s: float = 2.0, keep: int = 300):
        self.every_s = every_s
        self._rows: deque = deque(maxlen=keep)
        self._last = 0.0
        self._lock = threading.Lock()

    def record(self, summaries: list[ActionSummary], now: float | None = None) -> None:
        now = time.time() if now is None else now
        with self._lock:
            if not summaries or now - self._last < self.every_s:
                return
            self._last = now
            self._rows.append({"time": now, **{s.name: s.p95_ms for s in summaries}})

    def rows(self) -> list[dict]:
        with self._lock:
            return list(self._rows)

    def clear(self) -> None:
        with self._lock:
            self._rows.clear()
            self._last = 0.0


# ---------- everything the dashboard needs, created once ----------

@dataclass
class DashboardContext:
    traffic: TrafficGenerator
    monitor: LiveMonitor
    shop_db: ShopDatabase
    main_db: Database
    tools: QueryOptimizerTools
    history: LatencyHistory


def create_context(monitor_interval_s: float = 5.0) -> DashboardContext:
    """Connect to everything and start the background monitor."""
    # Read ALL settings first, so a missing one fails before any thread is started.
    main_url = load_settings().main_db_url
    sandbox_url = load_sandbox_db_url()
    shop_url = load_shop_db_url()
    llm_settings = load_llm_settings()

    main_db = Database(main_url, name="main")
    tools = QueryOptimizerTools(
        main_db=main_db,
        sandbox_db=Database(sandbox_url, name="sandbox"),
        llm=LLMClient(llm_settings.base_url, llm_settings.api_key, llm_settings.model),
    )
    monitor = LiveMonitor(main_db, interval_s=monitor_interval_s)
    monitor.start()

    return DashboardContext(
        traffic=TrafficGenerator(shop_url),
        monitor=monitor,
        shop_db=ShopDatabase(shop_url),
        main_db=main_db,
        tools=tools,
        history=LatencyHistory(),
    )


# ---------- small helpers ----------

def shorten(sql: str, width: int = 80) -> str:
    one_line = " ".join(sql.split())
    return one_line if len(one_line) <= width else one_line[: width - 3] + "..."


def format_ms(ms: float | None) -> str:
    """127 ms, 4.2 ms, 0.06 ms: enough digits to read, never too many."""
    if ms is None:
        return "—"
    if ms >= 100:
        return f"{ms:,.0f} ms"
    if ms >= 1:
        return f"{ms:.1f} ms"
    return f"{ms:.2f} ms"


def format_seconds(seconds: float | None) -> str:
    if seconds is None:
        return "—"
    if seconds < 60:
        return f"{seconds:.0f} s"
    return f"{int(seconds // 60)} min {seconds % 60:.0f} s"


def pick_query_to_fix(status: MonitorStatus) -> str | None:
    """Confirmed slow queries first; if none, the ones still being watched. None if all is healthy."""
    worst = worst_query(status.confirmed) or worst_query(status.slow_queries)
    return worst.window.query if worst else None


# ---------- applying the fix and writing the report ----------

@dataclass(frozen=True)
class FixOutcome:
    """What happened after the DBA decided."""

    decision: str                 # applied / rejected / apply_failed / not_applicable
    message: str
    report_path: Path
    production_ms: float | None = None


def measure_on_main(main_db: Database, state: dict) -> tuple[float, str]:
    """Median query time and plan step on the MAIN database, using the agent's sample values."""
    measurements = [
        measure_query_ms(main_db, fill_params(state["query"], values), runs=3)
        for values in state["investigation"].samples
    ]
    return statistics.median(ms for ms, _ in measurements), main_plan_step(measurements[0][1])


def finish_run(main_db: Database, state: dict, approved: bool, reports_dir: Path = REPORTS_DIR) -> FixOutcome:
    """Apply the fix if it was approved (and proven), then always write the report."""
    applied_sql = production_ms = production_plan = None

    if state["status"] != "fixed":
        decision = "not_applicable"
        message = f"Agent finished with status '{state['status']}'. Nothing to apply."
    elif not approved:
        decision = "rejected"
        message = "Rejected. The main database was not changed."
    else:
        try:
            applied_sql = apply_fix_to_main(main_db, state["proposal"].sql)
        except ApplyError as error:
            decision = "apply_failed"
            message = f"Apply failed: {error}"
        else:
            decision = "applied"
            production_ms, production_plan = measure_on_main(main_db, state)
            message = f"Applied. The query now takes {production_ms:.2f} ms on main ({production_plan})."

    report = build_report(state, decision, applied_sql, production_ms, production_plan)
    path = save_report(report, reports_dir)
    return FixOutcome(decision=decision, message=message, report_path=path, production_ms=production_ms)


# ---------- running the agent step by step ----------

AGENT_STEPS = ("investigate", "propose", "verify")

_ROUTERS = {
    "investigate": route_after_investigate,
    "propose": route_after_propose,
    "verify": route_after_verify,
}


def next_step(finished_step: str, state: dict) -> str | None:
    """Which agent step runs after `finished_step` (None = the agent is done).

    Uses the agent's own routers, so the dashboard always agrees with the graph.
    """
    following = _ROUTERS[finished_step](state)
    return None if following == "end" else following


def stream_agent(
    tools,
    query: str,
    on_progress: Callable[[dict, str, str | None], None],
    max_attempts: int = 3,
) -> dict:
    """Run the agent and report after every step: on_progress(state, finished_step, next_step)."""
    state = dict(new_state(query, max_attempts))
    for chunk in build_agent(tools).stream(new_state(query, max_attempts), stream_mode="updates"):
        for step, update in chunk.items():
            state.update(update or {})
            on_progress(dict(state), step, next_step(step, state))
    return state


# ---------- the demo story ----------

# (title, one-line explanation). The index in this tuple is the stage number.
STEPS = (
    ("Start the shop", "Simulated customers use an online shop. Every page is fast."),
    ("Break the database", "An index is dropped: a common real-world mistake."),
    ("Detect", "The monitor sees a query slow down and confirms it is not a blip."),
    ("Agent fixes", "The AI agent investigates, proposes a fix and proves it on a copy."),
    ("Approve", "A person reviews the proven fix before production is touched."),
    ("Recovered", "The fix is live and customers are fast again."),
)
START, BREAK, DETECT, AGENT, APPROVE, RECOVERED = range(len(STEPS))

# After a fix, other queries may stay slow for a reading or two while the database
# calms down. Only slow queries seen this long after the fix count as a NEW problem.
SETTLE_S = 20.0

# While a run is in one of these phases, its query is being handled right now.
ACTIVE_PHASES = ("running", "awaiting_approval", "applying")


@dataclass(frozen=True)
class Event:
    """Something that happened, shown as a marker on the chart."""

    at: float
    label: str
    kind: str          # "break", "detect", "fix" or "info"


@dataclass
class Incident:
    """One 'something is slow' episode, from the cause to the fix.

    broken_at is None when the monitor found a problem nobody caused on purpose:
    then we know when it was detected, but not how long it went unnoticed.
    """

    broken_at: float | None
    detected_at: float | None = None
    fixed_at: float | None = None
    auto_started: bool = False     # the agent starts by itself at most ONCE per incident

    @property
    def time_to_detect(self) -> float | None:
        if self.broken_at is None or self.detected_at is None:
            return None
        return self.detected_at - self.broken_at

    @property
    def time_to_fix(self) -> float | None:
        if self.detected_at is None or self.fixed_at is None:
            return None
        return self.fixed_at - self.detected_at


@dataclass
class AgentRun:
    """One agent run, updated live while it works."""

    query: str
    started_at: float
    key: str = ""                    # query_key(query): identifies "the same query" over time
    automatic: bool = False          # started by the agent itself, not by a person
    state: dict = field(default_factory=dict)
    current_step: str | None = "investigate"     # the step running now; None when finished
    steps_done: set = field(default_factory=set)
    phase: str = "running"       # running -> awaiting_approval -> applying -> done
    finished_at: float | None = None
    outcome: FixOutcome | None = None
    error: str = ""

    @property
    def found_fix(self) -> bool:
        return self.state.get("status") == "fixed"

    @property
    def active(self) -> bool:
        return self.phase in ACTIVE_PHASES


def stage_of(traffic_running: bool, incident: Incident | None, run: AgentRun | None) -> int:
    """Which of the six STEPS the demo is in, from the facts."""
    if incident is None:
        return BREAK if traffic_running else START
    if incident.fixed_at is not None:
        return RECOVERED
    if run is not None and run.phase in ("awaiting_approval", "applying"):
        return APPROVE
    if run is not None or incident.detected_at is not None:
        return AGENT
    return DETECT


# ---------- never handle the same query twice ----------

# How long the agent leaves a query alone after each result, before it may try again by itself.
COOLDOWN_S = {
    "applied": 10 * 60,       # give the fix time to show its effect
    "rejected": 30 * 60,      # a person said no: respect that decision
    "no_fix": 10 * 60,        # the agent could not find a fix: don't burn LLM calls in a loop
    "failed": 10 * 60,        # something went wrong: same
}
BUSY_REASONS = {
    "running": "the agent is working on it",
    "awaiting_approval": "a fix is waiting for approval",
}
DONE_REASONS = {
    "applied": "fixed",
    "rejected": "a person rejected the fix",
    "no_fix": "the agent found no fix",
    "failed": "the last attempt failed",
}


def query_key(sql: str) -> str:
    """Identity of a query for "have we handled this already?".

    The normalized query TEXT, not the pg_stat_statements id: the same text can get a
    new id (e.g. once the agent EXPLAINs it with sample values), and the monitor groups
    its statistics by text too.
    """
    return " ".join(sql.split())


def _minutes(seconds: float) -> str:
    return f"{max(1, round(seconds / 60))} min"


class RunLedger:
    """Remembers what the agent did for each query (keyed by query_key).

    The monitor sees a slow query again every few seconds. The ledger makes sure
    that does not start the agent again and again for the same query.
    """

    def __init__(self, cooldown_s: dict[str, float] = COOLDOWN_S):
        self.cooldown_s = cooldown_s
        self._entries: dict[str, tuple[str, float]] = {}
        self._lock = threading.Lock()

    def record(self, key: str, outcome: str, now: float | None = None) -> None:
        with self._lock:
            self._entries[key] = (outcome, time.time() if now is None else now)

    def blocked_reason(self, key: str, now: float | None = None) -> str | None:
        """Why the agent must NOT start by itself for this query now (None = it may start)."""
        now = time.time() if now is None else now
        with self._lock:
            entry = self._entries.get(key)
        if entry is None:
            return None
        outcome, at = entry
        if outcome in BUSY_REASONS:
            return BUSY_REASONS[outcome]
        wait = self.cooldown_s.get(outcome, 0) - (now - at)
        if wait <= 0:
            return None
        return f"{DONE_REASONS.get(outcome, outcome)} {_minutes(now - at)} ago; the agent waits {_minutes(wait)} more"

    def forget(self, key: str | None = None) -> None:
        """Forget one query, or everything (key None)."""
        with self._lock:
            if key is None:
                self._entries.clear()
            else:
                self._entries.pop(key, None)


def worst_first(slow: list[SlowQuery]) -> list[SlowQuery]:
    return sorted(slow, key=lambda s: s.window.total_time_ms, reverse=True)


class DemoSession:
    """The state of the demo, shared by every browser tab. All methods are thread-safe."""

    def __init__(self, ctx: DashboardContext, reports_dir: Path = REPORTS_DIR):
        self.ctx = ctx
        self.reports_dir = reports_dir
        self.events: list[Event] = []
        self.incident: Incident | None = None
        self.run: AgentRun | None = None
        self.ledger = RunLedger()
        self.auto_start = True        # the agent starts by itself when a slow query is confirmed
        self.started_at = 0.0         # monitor readings older than this describe an earlier demo
        self._lock = threading.RLock()

    # ----- reading -----

    @property
    def stage(self) -> int:
        with self._lock:
            return stage_of(self.ctx.traffic.is_running, self.incident, self.run)

    def _event(self, label: str, kind: str) -> None:
        self.events.append(Event(time.time(), label, kind))

    def agent_note(self, query: str) -> str | None:
        """What the agent is doing (or did) about this query, for the screen."""
        key = query_key(query)
        with self._lock:
            run = self.run
        if run is not None and run.key == key and run.active:
            return BUSY_REASONS.get(run.phase, "the agent is handling it")
        reason = self.ledger.blocked_reason(key)
        return reason if reason not in BUSY_REASONS.values() else None

    def observe(self, status: MonitorStatus) -> None:
        """Called on every screen refresh: notice confirmed problems and, if allowed, start the agent."""
        with self._lock:
            if not status.confirmed or status.checked_at <= self.started_at:
                return
            incident = self.incident
            after_fix = (incident is not None and incident.fixed_at is not None
                         and status.checked_at > incident.fixed_at + SETTLE_S)
            if (incident is None or after_fix) and self.ctx.traffic.is_running:
                if not self._unhandled(status):
                    return                                # only queries the agent already handled
                # Slow, but nobody broke anything on purpose: the monitor found it by itself.
                self.incident = Incident(broken_at=None, detected_at=status.checked_at)
                self.run = None
                self._event("Slow query detected", "detect")
            elif (incident is not None and incident.detected_at is None
                  and incident.broken_at is not None and status.checked_at > incident.broken_at):
                incident.detected_at = status.checked_at
                self._event("Slow query detected", "detect")

            if self.auto_start and self.incident is not None and self.incident.detected_at is not None:
                self._auto_start(status)

    def _unhandled(self, status: MonitorStatus) -> list[SlowQuery]:
        """Confirmed slow queries the agent has not handled recently, worst first."""
        return [slow for slow in worst_first(status.confirmed)
                if self.ledger.blocked_reason(query_key(slow.window.query)) is None]

    def _auto_start(self, status: MonitorStatus) -> None:
        """Start the agent for the worst confirmed query it has not handled yet. Lock is held.

        At most one automatic run per incident: when one query hogs the database, other
        queries slow down too. Those are symptoms, so after the first run it is up to a
        person whether the agent should look at anything else.
        """
        if self.incident.auto_started or (self.run is not None and self.run.active):
            return
        candidates = self._unhandled(status)
        if candidates:
            self.incident.auto_started = True
            self._start(candidates[0], automatic=True)

    # ----- the story buttons -----

    def start_shop(self, users: int, mode: str = "normal") -> None:
        """Healthy starting point: the good index, fresh statistics, customers arriving."""
        with self._lock:
            ctx = self.ctx
            scenarios.reset(ctx.shop_db, ctx.traffic, users)
            ctx.traffic.set_mode(mode)
            ctx.traffic.start(users)
            ctx.monitor.forget_baselines()
            ctx.history.clear()
            self.events = []
            self.incident = None
            self.run = None
            self.ledger.forget()
            self.started_at = time.time()
            self._event("Shop started", "info")

    def break_database(self) -> str:
        with self._lock:
            message = scenarios.drop_indexes(self.ctx.shop_db)
            self.incident = Incident(broken_at=time.time())
            self.run = None
            self.ledger.forget()          # a new incident: earlier decisions no longer apply
            self._event("Index dropped", "break")
            return message

    def start_agent(self) -> str | None:
        """A person asks the agent to fix the worst slow query now (ignores the waiting times).

        Returns a message if the agent cannot start.
        """
        with self._lock:
            if self.run is not None and self.run.active:
                return "The agent is already working on a query."
            status = self.ctx.monitor.status()
            candidates = worst_first(status.confirmed) or worst_first(status.slow_queries)
            if not candidates:
                return "No slow query right now: there is nothing for the agent to fix."
            self._start(candidates[0], automatic=False)
            return None

    def _start(self, slow: SlowQuery, automatic: bool) -> None:
        """Lock is held."""
        run = AgentRun(query=slow.window.query, key=query_key(slow.window.query),
                       started_at=time.time(), automatic=automatic)
        self.run = run
        self.ledger.record(run.key, "running")
        self._launch(run)

    def _launch(self, run: AgentRun) -> None:
        threading.Thread(target=self._run_agent, args=(run,), daemon=True).start()

    def _run_agent(self, run: AgentRun) -> None:
        def progress(state: dict, finished: str, following: str | None) -> None:
            with self._lock:
                run.state = state
                run.steps_done.add(finished)
                run.current_step = following

        try:
            state = stream_agent(self.ctx.tools, run.query, progress)
        except Exception as error:  # anything unexpected: show it, never kill the dashboard
            with self._lock:
                run.error = str(error) or error.__class__.__name__
                run.current_step = None
                run.phase = "done"
                run.finished_at = time.time()
                self.ledger.record(run.key, "failed")
            return

        with self._lock:
            run.state = state
            run.current_step = None
            run.finished_at = time.time()
            run.phase = "awaiting_approval" if run.found_fix else "done"
            self.ledger.record(run.key, "awaiting_approval" if run.found_fix
                               else "failed" if state["status"] == "error" else "no_fix")
        if not run.found_fix:
            outcome = finish_run(self.ctx.main_db, state, approved=False, reports_dir=self.reports_dir)
            with self._lock:
                run.outcome = outcome

    def decide(self, approved: bool) -> None:
        """The person's decision on the proposed fix. Applying runs in the background."""
        with self._lock:
            run = self.run
            if run is None or run.phase != "awaiting_approval":
                return
            run.phase = "applying"
        threading.Thread(target=self._finish, args=(run, approved), daemon=True).start()

    def _finish(self, run: AgentRun, approved: bool) -> None:
        try:
            outcome = finish_run(self.ctx.main_db, run.state, approved, reports_dir=self.reports_dir)
        except Exception as error:
            with self._lock:
                run.error = f"Applying the fix failed: {error}"
                run.phase = "done"
                self.ledger.record(run.key, "failed")
            return
        with self._lock:
            run.outcome = outcome
            run.phase = "done"
            self.ledger.record(run.key, {"applied": "applied", "rejected": "rejected"}
                               .get(outcome.decision, "failed"))
            if outcome.decision == "applied":
                if self.incident is not None:
                    self.incident.fixed_at = time.time()
                self._event("Fix applied", "fix")

    def undo_fix(self) -> str:
        """Drop the index the agent created: the problem comes back (handy to show again)."""
        with self._lock:
            run = self.run
            if run is None or run.outcome is None or run.outcome.decision != "applied":
                return "There is no applied fix to undo."
            undo = rollback_sql(run.state["proposal"].sql)
            self.ctx.main_db.execute_autocommit(undo, timeout_ms=INDEX_BUILD_TIMEOUT_MS)
            self.incident = Incident(broken_at=time.time())
            self.ledger.forget(run.key)       # the fix is gone, so the agent may handle it again
            self.run = None
            self._event("Fix undone", "break")
            return f"Undone: {undo}"

    def retry(self) -> str | None:
        """A person asks for another try after a run that did not fix anything."""
        with self._lock:
            if self.run is not None and self.run.phase == "done":
                self.run = None
            return self.start_agent()

    def stop(self) -> None:
        """Stop the customers and go back to step 1."""
        with self._lock:
            self.ctx.traffic.stop()
            self.ctx.traffic.stats.reset()
            self.incident = None
            self.run = None
            self.events = []
            self.ledger.forget()
            self.ctx.history.clear()

    def set_users(self, users: int) -> None:
        if self.ctx.traffic.is_running:
            self.ctx.traffic.set_users(users)

    def set_mode(self, mode: str) -> None:
        self.ctx.traffic.set_mode(mode)


# ---------- pre-flight check before presenting ----------

@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def _check(name: str, action: Callable[[], str]) -> Check:
    try:
        return Check(name, True, action())
    except Exception as error:
        return Check(name, False, str(error).splitlines()[0] if str(error) else error.__class__.__name__)


def system_check(ctx: DashboardContext) -> list[Check]:
    """Everything the demo needs, checked for real. Takes a few seconds (one LLM call)."""
    def orders(db: Database) -> str:
        count = db.fetch_one("SELECT count(*) AS n FROM orders")["n"]
        if count == 0:
            raise RuntimeError("the orders table is empty (is the seed data still loading?)")
        return f"{count:,} orders"

    def stats() -> str:
        ctx.main_db.fetch_one("SELECT 1 FROM pg_stat_statements LIMIT 1")
        return "pg_stat_statements is on"

    def llm() -> str:
        ctx.tools.llm.ask("Reply with the single word OK.", "Are you there?")
        return f"model {ctx.tools.llm.model} answers"

    return [
        _check("Main database", lambda: orders(ctx.main_db)),
        _check("Sandbox database", lambda: orders(ctx.tools.sandbox_db)),
        _check("Query statistics", stats),
        _check("LLM", llm),
    ]
