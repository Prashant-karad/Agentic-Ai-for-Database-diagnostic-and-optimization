"""Tests for the dashboard's demo story and live agent progress (no Streamlit, no database)."""

from dashboard.services import (
    AGENT,
    APPROVE,
    BREAK,
    DETECT,
    RECOVERED,
    START,
    AgentRun,
    DemoSession,
    Incident,
    format_ms,
    stage_of,
    stream_agent,
)
from dbagent.agents.query_optimizer.monitor import MonitorStatus
from test_agent import BAD_FIX, GOOD_FIX, QUERY, MockTools, index_fix
from test_dashboard_services import slow


# ---------- stage_of ----------

def test_stages_follow_the_story():
    assert stage_of(False, None, None) == START
    assert stage_of(True, None, None) == BREAK
    assert stage_of(True, Incident(broken_at=1.0), None) == DETECT
    assert stage_of(True, Incident(broken_at=1.0, detected_at=2.0), None) == AGENT

    run = AgentRun(query=QUERY, started_at=3.0)
    assert stage_of(True, Incident(broken_at=1.0, detected_at=2.0), run) == AGENT
    run.phase = "awaiting_approval"
    assert stage_of(True, Incident(broken_at=1.0, detected_at=2.0), run) == APPROVE
    assert stage_of(True, Incident(broken_at=1.0, detected_at=2.0, fixed_at=9.0), run) == RECOVERED


def test_incident_timings():
    incident = Incident(broken_at=100.0, detected_at=112.0, fixed_at=140.0)

    assert incident.time_to_detect == 12.0
    assert incident.time_to_fix == 28.0
    assert Incident(broken_at=100.0).time_to_fix is None


# ---------- stream_agent ----------

def test_stream_reports_every_step_and_what_comes_next():
    tools = MockTools([index_fix(BAD_FIX), index_fix(GOOD_FIX)])
    seen = []

    state = stream_agent(tools, QUERY, lambda s, done, nxt: seen.append((done, nxt)))

    assert state["status"] == "fixed"
    assert seen == [
        ("investigate", "propose"),
        ("propose", "verify"),
        ("verify", "propose"),      # first fix did not help: try again
        ("propose", "verify"),
        ("verify", None),           # fixed: done
    ]


# ---------- DemoSession.observe ----------

class FakeTraffic:
    is_running = True


class FakeContext:
    traffic = FakeTraffic()


def test_detection_only_counts_checks_made_after_the_break():
    session = DemoSession(FakeContext())
    session.incident = Incident(broken_at=100.0)
    confirmed = slow(1, QUERY, total_ms=1000)

    session.observe(MonitorStatus(checked_at=99.0, confirmed=[confirmed]))     # an old check
    assert session.incident.detected_at is None

    session.observe(MonitorStatus(checked_at=110.0, confirmed=[confirmed]))
    assert session.incident.detected_at == 110.0
    assert [e.kind for e in session.events] == ["detect"]
    assert session.stage == AGENT


def test_format_ms():
    assert format_ms(127.26) == "127 ms"
    assert format_ms(4.21) == "4.2 ms"
    assert format_ms(0.061) == "0.06 ms"
    assert format_ms(None) == "—"


# ---------- never start twice for the same query ----------

from dashboard.services import RunLedger


def test_ledger_blocks_a_query_while_it_is_being_handled():
    ledger = RunLedger()
    assert ledger.blocked_reason("SELECT 7") is None

    ledger.record("SELECT 7", "running")
    assert "working on it" in ledger.blocked_reason("SELECT 7")
    ledger.record("SELECT 7", "awaiting_approval")
    assert "waiting for approval" in ledger.blocked_reason("SELECT 7")
    assert ledger.blocked_reason("SELECT 8") is None          # other queries are not affected


def test_ledger_waits_after_a_result_then_allows_again():
    ledger = RunLedger(cooldown_s={"rejected": 1800, "no_fix": 600})

    ledger.record("SELECT 7", "rejected", now=1000.0)
    assert "rejected" in ledger.blocked_reason("SELECT 7", now=1000.0 + 60)
    assert ledger.blocked_reason("SELECT 7", now=1000.0 + 1801) is None

    ledger.record("SELECT 8", "no_fix", now=1000.0)
    assert ledger.blocked_reason("SELECT 8", now=1000.0 + 599) is not None
    assert ledger.blocked_reason("SELECT 8", now=1000.0 + 601) is None


def test_ledger_forget():
    ledger = RunLedger()
    ledger.record("SELECT 7", "rejected")
    ledger.record("SELECT 8", "rejected")

    ledger.forget("SELECT 7")
    assert ledger.blocked_reason("SELECT 7") is None and ledger.blocked_reason("SELECT 8") is not None
    ledger.forget()
    assert ledger.blocked_reason("SELECT 8") is None


class LaunchRecorder(DemoSession):
    """A DemoSession that records agent starts instead of running the agent."""

    def __init__(self):
        super().__init__(FakeContext())
        self.launched = []

    def _launch(self, run):
        self.launched.append(run.key)


def confirmed_status(*queries, checked_at=110.0):
    found = [slow(qid, f"SELECT {qid}", total_ms=ms) for qid, ms in queries]
    return MonitorStatus(checked_at=checked_at, confirmed=found, slow_queries=found)


def test_same_slow_query_seen_many_times_starts_the_agent_once():
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0)

    for second in range(10):                        # the monitor reports it again and again
        session.observe(confirmed_status((1, 1000), checked_at=110.0 + second))

    assert session.launched == ["SELECT 1"]


def test_query_is_not_retried_after_a_rejection_even_when_the_run_is_over():
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0)
    session.observe(confirmed_status((1, 1000)))
    session.run.phase = "done"                      # the person rejected the fix
    session.ledger.record("SELECT 1", "rejected")

    session.observe(confirmed_status((1, 1000), checked_at=120.0))

    assert session.launched == ["SELECT 1"]
    assert "rejected" in session.agent_note("SELECT 1")


def test_next_unhandled_query_is_picked_when_the_worst_one_was_handled():
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0, detected_at=105.0)
    session.ledger.record("SELECT 1", "rejected")

    session.observe(confirmed_status((1, 5000), (2, 1000)))

    assert session.launched == ["SELECT 2"]


def test_nothing_starts_automatically_when_auto_start_is_off():
    session = LaunchRecorder()
    session.auto_start = False
    session.incident = Incident(broken_at=100.0)

    session.observe(confirmed_status((1, 1000)))

    assert session.launched == []
    assert session.incident.detected_at == 110.0     # still detected, just not auto-fixed


def test_a_person_can_retry_even_while_the_query_waits():
    session = LaunchRecorder()
    session.ctx.monitor = type("M", (), {"status": lambda self: confirmed_status((1, 1000))})()
    session.incident = Incident(broken_at=100.0, detected_at=105.0)
    session.ledger.record("SELECT 1", "no_fix")

    assert session.start_agent() is None
    assert session.launched == ["SELECT 1"]
    assert session.start_agent() == "The agent is already working on a query."
    assert session.launched == ["SELECT 1"]


def test_problem_found_without_a_deliberate_break_opens_an_incident():
    session = LaunchRecorder()

    session.observe(confirmed_status((1, 1000)))

    assert session.incident.broken_at is None
    assert session.incident.time_to_detect is None
    assert session.launched == ["SELECT 1"]


def test_readings_from_before_the_shop_started_are_ignored():
    session = LaunchRecorder()
    session.started_at = 200.0

    session.observe(confirmed_status((1, 1000), checked_at=150.0))   # left over from an earlier demo

    assert session.incident is None
    assert session.launched == []


def test_same_text_with_a_new_query_id_is_still_the_same_query():
    """pg_stat_statements can give the same query text a new id: it must not start a second run."""
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0)
    session.observe(confirmed_status((1, 1000)))
    session.run.phase = "done"
    session.ledger.record("SELECT 1", "rejected")

    renamed = slow(99, "SELECT   1", total_ms=1000)          # new id, same query (extra spaces too)
    session.observe(MonitorStatus(checked_at=130.0, confirmed=[renamed], slow_queries=[renamed]))

    assert session.launched == ["SELECT 1"]


def test_only_one_automatic_run_per_incident():
    """Other queries slowed down by the same problem must not start more runs by themselves."""
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0)
    session.observe(confirmed_status((1, 5000), (2, 900)))      # 2 is collateral damage
    session.run.phase = "done"
    session.ledger.record("SELECT 1", "rejected")

    session.observe(confirmed_status((1, 5000), (2, 900), checked_at=130.0))

    assert session.launched == ["SELECT 1"]


def test_a_new_problem_after_a_fix_starts_the_agent_again_once_things_settle():
    session = LaunchRecorder()
    session.incident = Incident(broken_at=100.0, detected_at=110.0, fixed_at=200.0, auto_started=True)
    session.ledger.record("SELECT 1", "applied")              # just now: still in its waiting time

    session.observe(confirmed_status((2, 900), checked_at=210.0))   # still settling: ignored
    assert session.launched == []

    session.observe(confirmed_status((1, 900), checked_at=230.0))   # the fixed query: already handled
    assert session.launched == []

    session.observe(confirmed_status((2, 900), checked_at=230.0))   # a genuinely new problem
    assert session.launched == ["SELECT 2"]
    assert session.incident.broken_at is None and session.incident.detected_at == 230.0
