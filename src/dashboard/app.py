"""Dashboard: run the shop, break it, and watch the agent find and fix the problem.

Run (from the project folder):
    bash scripts/dashboard.sh

The page tells one story in six steps (see services.STEPS). At every step it
shows ONE main button, so the presenter never has to remember what comes next.
"""

import time
from html import escape

import altair as alt
import pandas as pd
import streamlit as st

from dashboard.services import (
    AGENT,
    AGENT_STEPS,
    APPROVE,
    BREAK,
    DETECT,
    RECOVERED,
    START,
    STEPS,
    AgentRun,
    DemoSession,
    action_label,
    create_context,
    format_ms,
    format_seconds,
    shorten,
    system_check,
)
from dbagent.agents.query_optimizer.apply_fix import rollback_sql
from dbagent.agents.query_optimizer.monitor import MonitorStatus
from dbagent.core.config import PROJECT_ROOT
from shopsim.stats import ActionSummary

st.set_page_config(page_title="Database Optimizer Agent", page_icon="⚡", layout="wide")

SLOW_THRESHOLD_MS = 50          # same limit the detector uses for "slow"
CHART_WINDOW_S = 300            # the chart shows the last 5 minutes

EVENT_COLORS = {"break": "#dc2626", "detect": "#d97706", "fix": "#16a34a", "info": "#64748b"}

CSS = """
<style>
.block-container {padding-top: 2.2rem; max-width: 1400px;}
[data-testid="stMetricValue"] {font-size: 1.9rem;}

.stepper {display: flex; gap: 0; margin: 0.3rem 0 1.2rem 0;}
.step {flex: 1; position: relative; text-align: center; padding: 0 4px;}
.step::before {content: ""; position: absolute; top: 15px; left: -50%; width: 100%;
               height: 2px; background: #e2e8f0; z-index: 0;}
.step:first-child::before {display: none;}
.step.done::before, .step.now::before {background: #16a34a;}
.dot {position: relative; z-index: 1; width: 32px; height: 32px; border-radius: 50%;
      margin: 0 auto 6px auto; display: flex; align-items: center; justify-content: center;
      font-weight: 600; font-size: 0.9rem; background: #f1f5f9; color: #94a3b8;
      border: 2px solid #e2e8f0;}
.step.done .dot {background: #16a34a; border-color: #16a34a; color: white;}
.step.now .dot {background: white; border-color: #2563eb; color: #2563eb;
                box-shadow: 0 0 0 4px #dbeafe;}
.step .name {font-size: 0.85rem; color: #94a3b8;}
.step.done .name {color: #334155;}
.step.now .name {color: #1d4ed8; font-weight: 600;}

.banner {border-radius: 10px; padding: 16px 20px; margin-bottom: 0.6rem;
         border-left: 6px solid; display: flex; flex-direction: column; gap: 2px;}
.banner .title {font-size: 1.25rem; font-weight: 650;}
.banner .text {font-size: 0.95rem; color: #475569;}
.banner.neutral {background: #f8fafc; border-color: #94a3b8;}
.banner.good {background: #f0fdf4; border-color: #16a34a;}
.banner.warn {background: #fffbeb; border-color: #d97706;}
.banner.bad {background: #fef2f2; border-color: #dc2626;}
.banner.info {background: #eff6ff; border-color: #2563eb;}

.pipeline {display: flex; align-items: stretch; gap: 10px; margin: 6px 0 14px 0;}
.pipe {flex: 1; border: 1px solid #e2e8f0; border-radius: 10px; padding: 12px 14px; background: #fff;}
.pipe .label {font-weight: 600; font-size: 0.98rem;}
.pipe .desc {font-size: 0.82rem; color: #64748b;}
.pipe .state {font-size: 0.78rem; margin-top: 6px; font-weight: 600; letter-spacing: .02em;}
.pipe.waiting .state {color: #94a3b8;}
.pipe.running {border-color: #2563eb; box-shadow: 0 0 0 3px #dbeafe;}
.pipe.running .state {color: #2563eb;}
.pipe.done {border-color: #86efac; background: #f0fdf4;}
.pipe.done .state {color: #16a34a;}
.arrow {display: flex; align-items: center; color: #94a3b8; font-size: 1.3rem;}

.qcard {border: 1px solid #e2e8f0; border-radius: 8px; padding: 10px 12px; margin-bottom: 8px;}
.qcard.bad {border-left: 4px solid #dc2626;}
.qcard.warn {border-left: 4px solid #d97706;}
.qcard code {font-size: 0.8rem; white-space: pre-wrap; word-break: break-word;}
.qcard .why {font-size: 0.8rem; color: #64748b; margin-top: 4px;}
.qcard .agentnote {font-size: 0.8rem; color: #1d4ed8; margin-top: 4px; font-weight: 500;}
.badge {display: inline-block; font-size: 0.72rem; font-weight: 700; padding: 2px 8px;
        border-radius: 999px; margin-bottom: 6px;}
.badge.bad {background: #fee2e2; color: #b91c1c;}
.badge.warn {background: #fef3c7; color: #b45309;}

.attempt {border: 1px solid #e2e8f0; border-radius: 8px; padding: 8px 12px; margin-bottom: 6px;
          font-size: 0.88rem;}
.attempt.ok {border-left: 4px solid #16a34a;}
.attempt.fail {border-left: 4px solid #dc2626;}
.attempt code {font-size: 0.8rem; white-space: pre-wrap; word-break: break-word;}
.attempt .result {color: #475569; margin-top: 2px;}
</style>
"""


# ---------- shared state ----------

@st.cache_resource
def get_session() -> DemoSession:
    """Created ONCE per server and shared by every browser tab, so traffic and monitor keep running."""
    return DemoSession(create_context())


# ---------- sidebar: presenter controls ----------

def sidebar(session: DemoSession) -> None:
    with st.sidebar:
        st.markdown("### Presenter controls")
        st.slider("Simulated customers", 1, 40, value=8, key="users",
                  on_change=lambda: session.set_users(st.session_state.users),
                  help="How many customers use the shop at the same time.")
        st.toggle("Flash sale traffic", key="flash_sale",
                  on_change=lambda: session.set_mode("flash_sale" if st.session_state.flash_sale else "normal"),
                  help="Many more customers browsing categories.")
        st.toggle("Agent starts automatically", value=session.auto_start, key="auto_start",
                  on_change=lambda: setattr(session, "auto_start", st.session_state.auto_start),
                  help="When a slow query is confirmed, the agent investigates and tests a fix "
                       "by itself. Applying it to production always needs your approval. "
                       "Each query is handled once: the agent never starts twice for the same one.")
        if st.button("Restart demo", width="stretch",
                     help="Stop the customers and go back to step 1."):
            session.stop()
            st.toast("Demo restarted.")

        st.divider()
        st.markdown("### Before you present")
        st.caption("Checks both databases, query statistics and the LLM.")
        if st.button("Run system check", width="stretch"):
            with st.spinner("Checking..."):
                st.session_state.checks = system_check(session.ctx)
        for check in st.session_state.get("checks", []):
            icon = "✅" if check.ok else "❌"
            st.markdown(f"{icon} **{check.name}**  \n<small>{escape(check.detail)}</small>",
                        unsafe_allow_html=True)

        st.divider()
        st.caption(f"LLM: `{session.ctx.tools.llm.model}`")


# ---------- header: progress and the one thing to do next ----------

def stepper(stage: int) -> None:
    parts = []
    for number, (title, _) in enumerate(STEPS):
        css = "done" if number < stage or stage == RECOVERED else "now" if number == stage else ""
        mark = "✓" if css == "done" else str(number + 1)
        parts.append(f'<div class="step {css}"><div class="dot">{mark}</div>'
                     f'<div class="name">{title}</div></div>')
    st.markdown(f'<div class="stepper">{"".join(parts)}</div>', unsafe_allow_html=True)


def banner(kind: str, title: str, text: str) -> None:
    st.markdown(f'<div class="banner {kind}"><div class="title">{escape(title)}</div>'
                f'<div class="text">{text}</div></div>', unsafe_allow_html=True)


def slowest(summaries: list[ActionSummary]) -> ActionSummary | None:
    return summaries[0] if summaries else None      # summaries come sorted, slowest first


def next_action(session: DemoSession, stage: int, summaries: list[ActionSummary]) -> None:
    """The status banner and the single button that moves the story forward."""
    worst = slowest(summaries)
    incident, run = session.incident, session.run
    text_col, button_col = st.columns([4, 1.3], vertical_alignment="center")

    with text_col:
        if stage == START:
            banner("neutral", "Ready when you are",
                   "Start the shop: simulated customers will begin browsing and ordering.")
        elif stage == BREAK:
            page = f"slowest page {format_ms(worst.p95_ms)}" if worst else "waiting for the first requests"
            banner("good", "Healthy: every page is fast",
                   f"Customers are shopping ({page}). Now break it the way it happens in real life: "
                   "someone drops an index.")
        elif stage == DETECT:
            waited = time.time() - incident.broken_at
            banner("warn", "Something is wrong. The monitor is checking...",
                   f"It needs two slow readings in a row before it raises an alert, so one blip "
                   f"never pages anyone. Waiting {waited:.0f} s (usually 10 to 15 s).")
        elif stage == AGENT and run is None:
            label = f"<b>{action_label(worst.name)}</b> takes {format_ms(worst.p95_ms)}" if worst else "Customers wait"
            then = "The agent is starting..." if session.auto_start else "Hand it to the AI agent."
            banner("bad", "Alert: slow query confirmed",
                   f"{label} for most customers (normally under 1 ms). {then}")
        elif stage == AGENT and run.phase == "running":
            who = "The alert started it automatically. " if run.automatic else ""
            banner("info", "The agent is working",
                   f"{who}It reads the query plan, asks the LLM for a fix, then proves the fix on a "
                   "copy of the database. Production is not touched.")
        elif stage == AGENT and run.outcome is not None and run.outcome.decision == "rejected":
            banner("warn", "Fix rejected. Production was not changed",
                   "Customers are still slow. Run the agent again, or restart the demo.")
        elif stage == AGENT and (run.error or (run.outcome and run.outcome.decision == "apply_failed")):
            banner("bad", "Something went wrong",
                   escape(run.error or run.outcome.message))
        elif stage == AGENT:
            banner("warn", "The agent did not find a safe fix",
                   escape(run.outcome.message if run.outcome else "No fix was proven."))
        elif stage == APPROVE and run.phase == "applying":
            banner("info", "Applying the fix to production...",
                   "Building the index without locking the table: customers keep shopping.")
        elif stage == APPROVE:
            result = run.state["result"]
            banner("info", "A proven fix is ready. Your approval is needed",
                   f"{result.speedup:,.0f}× faster on the test copy. Nothing changes in production "
                   "until you approve.")
        else:
            detected = (f"Detected in {format_seconds(incident.time_to_detect)}, fixed"
                        if incident.time_to_detect is not None else "Fixed")
            banner("good", "Recovered: customers are fast again",
                   f"{detected} {format_seconds(incident.time_to_fix)} after the alert, "
                   "with a person approving the change.")

    with button_col:
        if stage == START:
            if st.button("▶  Start the shop", type="primary", width="stretch"):
                with st.spinner("Preparing a healthy shop..."):
                    mode = "flash_sale" if st.session_state.get("flash_sale") else "normal"
                    session.start_shop(st.session_state.get("users", 8), mode)
                st.rerun(scope="fragment")
        elif stage == BREAK:
            if st.button("Break the database", type="primary", width="stretch",
                         help="Drops the index the 'My orders' page relies on."):
                st.toast(session.break_database())
                st.rerun(scope="fragment")
        elif stage == AGENT and run is None and not session.auto_start:
            if st.button("Let the agent fix it", type="primary", width="stretch"):
                message = session.start_agent()
                if message:
                    st.toast(message)
                st.rerun(scope="fragment")
        elif stage == AGENT and run.phase == "done":
            if st.button("Run the agent again", type="primary", width="stretch"):
                message = session.retry()
                if message:
                    st.toast(message)
                st.rerun(scope="fragment")
        elif stage == RECOVERED:
            if st.button("Break it again", width="stretch",
                         help="Undo the agent's index, to show the whole loop once more."):
                st.toast(session.undo_fix())
                st.rerun(scope="fragment")


# ---------- headline numbers ----------

def kpis(session: DemoSession, stage: int, summaries: list[ActionSummary], status: MonitorStatus) -> None:
    worst = slowest(summaries)
    incident, run = session.incident, session.run
    cols = st.columns(4)

    if worst:
        cols[0].metric("Slowest page (p95)", format_ms(worst.p95_ms),
                       delta=action_label(worst.name), delta_color="off",
                       help="95% of customers wait less than this, on the slowest page.")
    else:
        cols[0].metric("Slowest page (p95)", "—")

    users = session.ctx.traffic.running_users
    cols[1].metric("Customers online", users, delta=session.ctx.traffic.mode.replace("_", " "),
                   delta_color="off")

    if incident is None:
        detect = "—"
    elif incident.detected_at is None:
        detect = f"{time.time() - incident.broken_at:.0f} s …"
    else:
        detect = format_seconds(incident.time_to_detect)
    cols[2].metric("Time to detect", detect, help="From the index being dropped to a confirmed alert.")

    if incident is None or incident.detected_at is None:
        fix = "—"
    elif incident.fixed_at is None:
        fix = f"{time.time() - incident.detected_at:.0f} s …"
    else:
        fix = format_seconds(incident.time_to_fix)
    cols[3].metric("Time to fix", fix, help="From the alert to the fix running in production, "
                                            "including the person's approval.")


# ---------- the chart ----------

def latency_chart(session: DemoSession) -> None:
    rows = session.ctx.history.rows()
    if len(rows) < 2:
        st.info("The chart starts after a few seconds of traffic.", icon="⏳")
        return

    now = time.time()
    frame = pd.DataFrame([r for r in rows if r["time"] >= now - CHART_WINDOW_S])
    long = frame.melt(id_vars="time", var_name="page", value_name="p95").dropna()
    long["page"] = long["page"].map(action_label)
    long["when"] = pd.to_datetime(long["time"], unit="s", utc=True)

    y_max = max(SLOW_THRESHOLD_MS * 1.6, long["p95"].max() * 1.25)
    x = alt.X("when:T", title=None, axis=alt.Axis(format="%H:%M:%S", labelColor="#64748b"))
    y = alt.Y("p95:Q", title="Wait time, p95 (ms)", scale=alt.Scale(domain=[0, y_max]))

    lines = alt.Chart(long).mark_line(strokeWidth=2.5, interpolate="monotone").encode(
        x=x, y=y,
        color=alt.Color("page:N", title=None, legend=alt.Legend(orient="top")),
        tooltip=[alt.Tooltip("page:N", title="Page"), alt.Tooltip("p95:Q", title="p95 ms", format=".2f"),
                 alt.Tooltip("when:T", title="Time", format="%H:%M:%S")],
    )
    threshold = alt.Chart(pd.DataFrame({"y": [SLOW_THRESHOLD_MS]})).mark_rule(
        strokeDash=[6, 4], color="#94a3b8").encode(y="y:Q")
    threshold_label = alt.Chart(pd.DataFrame({"y": [SLOW_THRESHOLD_MS], "text": ["slow limit"]})).mark_text(
        align="left", dx=4, dy=-7, color="#94a3b8", fontSize=11).encode(
        y="y:Q", x=alt.value(0), text="text:N")
    layers = [lines, threshold, threshold_label]

    start = frame["time"].min()
    events = [e for e in session.events if e.at >= start and e.kind != "info"]
    if events:
        marks = pd.DataFrame({
            "when": pd.to_datetime([e.at for e in events], unit="s", utc=True),
            "label": [e.label for e in events],
            "color": [EVENT_COLORS[e.kind] for e in events],
        })
        layers.append(alt.Chart(marks).mark_rule(strokeWidth=2).encode(
            x="when:T", color=alt.Color("color:N", scale=None)))
        layers.append(alt.Chart(marks).mark_text(align="left", dx=5, y=8, fontSize=12, fontWeight="bold").encode(
            x="when:T", text="label:N", color=alt.Color("color:N", scale=None)))

    st.altair_chart(alt.layer(*layers).properties(height=330), width="stretch")


def health_panel(session: DemoSession, status: MonitorStatus) -> None:
    if status.error:
        st.error(f"The monitor cannot read the database: {status.error}")
    if status.checked_at == 0:
        st.info("The monitor is starting: it compares two readings, 5 seconds apart.", icon="⏳")
        return

    confirmed_ids = {s.window.queryid for s in status.confirmed}
    cards = []
    for slow in sorted(status.slow_queries, key=lambda s: s.window.queryid not in confirmed_ids):
        confirmed = slow.window.queryid in confirmed_ids
        css, badge = ("bad", "SLOW · CONFIRMED") if confirmed else ("warn", "WATCHING")
        note = session.agent_note(slow.window.query)
        note_html = f'<div class="agentnote">Agent: {escape(note)}</div>' if note else ""
        cards.append(
            f'<div class="qcard {css}"><span class="badge {css}">{badge}</span><br>'
            f'<code>{escape(shorten(slow.window.query, 110))}</code>'
            f'<div class="why">{escape("; ".join(slow.reasons))}</div>{note_html}</div>')
    if cards:
        st.markdown("".join(cards), unsafe_allow_html=True)
    else:
        st.success("All queries are healthy.", icon="✅")

    st.caption(f"Checked {time.time() - status.checked_at:.0f} s ago · "
               f"normal speed learned for {status.baselines_learned} queries")
    if status.windows:
        with st.expander("Busiest queries right now"):
            st.dataframe(pd.DataFrame([
                {"query": shorten(w.query, 70), "calls": w.calls, "avg ms": round(w.mean_time_ms, 2)}
                for w in status.windows[:6]
            ]), hide_index=True, width="stretch")


# ---------- the agent ----------

PIPELINE = (
    ("investigate", "1 · Investigate", "Reads the query plan and the table's indexes"),
    ("propose", "2 · Propose a fix", "The LLM suggests an index, checked for safety"),
    ("verify", "3 · Prove it on a copy", "Measures before and after on the sandbox database"),
)


def pipeline(run: AgentRun) -> None:
    boxes = []
    for step, label, desc in PIPELINE:
        if run.current_step == step:
            css, state = "running", "● WORKING…"
        elif step in run.steps_done:
            css, state = "done", "✓ DONE"
        else:
            css, state = "waiting", "WAITING"
        boxes.append(f'<div class="pipe {css}"><div class="label">{label}</div>'
                     f'<div class="desc">{desc}</div><div class="state">{state}</div></div>')
    st.markdown(f'<div class="pipeline">{"<div class=arrow>→</div>".join(boxes)}</div>',
                unsafe_allow_html=True)


def attempts(run: AgentRun) -> None:
    tries = run.state.get("attempts", [])
    if not tries:
        return
    st.markdown("**Fixes the agent tried**")
    rows = []
    for number, attempt in enumerate(tries, start=1):
        worked = attempt["outcome"].startswith("worked")
        css, mark = ("ok", "✓") if worked else ("fail", "✗")
        sql = escape(attempt["sql"] or "(the LLM's answer was rejected as unsafe or invalid)")
        rows.append(f'<div class="attempt {css}"><b>{mark} Attempt {number}</b> &nbsp;<code>{sql}</code>'
                    f'<div class="result">{escape(attempt["outcome"])}</div></div>')
    st.markdown("".join(rows), unsafe_allow_html=True)


def approval(session: DemoSession, run: AgentRun) -> None:
    proposal, result = run.state["proposal"], run.state["result"]
    with st.container(border=True):
        st.markdown("#### Review the fix")
        before, after, speed = st.columns(3)
        before.metric("Before (test copy)", format_ms(result.before_ms))
        after.metric("After (test copy)", format_ms(result.after_ms))
        speed.metric("Faster", f"{result.speedup:,.0f}×")

        st.markdown("**The change**")
        st.code(proposal.sql, language="sql")
        st.markdown(f"**Why:** {proposal.reason}")
        st.markdown(f"**How Postgres runs the query:** {result.plan_before} &nbsp;→&nbsp; "
                    f"**{result.plan_after}**")
        st.markdown(
            "**Safety**\n"
            "- Proven on a separate copy of the database first\n"
            "- Built with `CONCURRENTLY`: customers keep shopping while it builds\n"
            f"- One-step undo: `{rollback_sql(proposal.sql)}`"
        )
        if run.phase == "applying":
            st.info("Applying to production...", icon="⏳")
            return
        approve_col, reject_col, _ = st.columns([1.3, 1, 2])
        if approve_col.button("Approve and apply", type="primary", width="stretch"):
            session.decide(approved=True)
            st.rerun(scope="fragment")
        if reject_col.button("Reject", width="stretch"):
            session.decide(approved=False)
            st.rerun(scope="fragment")


def outcome(run: AgentRun) -> None:
    result = run.outcome
    if result is None:
        return
    if result.decision == "applied":
        sandbox = run.state["result"]
        st.success(f"**Applied to production.** The query went from {format_ms(sandbox.before_ms)} "
                   f"to {format_ms(result.production_ms)} on the live database.", icon="✅")
    elif result.decision == "rejected":
        st.warning("**Rejected.** Production was not changed. The report records the decision.", icon="✋")
    elif result.decision == "apply_failed":
        st.error(result.message)
    with st.expander(f"Full report · {result.report_path.relative_to(PROJECT_ROOT)}"):
        st.markdown(result.report_path.read_text(encoding="utf-8"))


def agent_section(session: DemoSession) -> None:
    run = session.run
    st.markdown("### AI agent")
    if run is None:
        st.caption("The agent starts by itself when a slow query is confirmed." if session.auto_start
                   else "Automatic start is off: hand the confirmed slow query to the agent.")
        return
    started = "automatically, when the alert was confirmed" if run.automatic else "by you"
    st.markdown(f"Working on this query · started {started}")
    st.code(run.query, language="sql")
    pipeline(run)
    attempts(run)
    if run.error:
        st.error(run.error)
    if run.phase in ("awaiting_approval", "applying"):
        approval(session, run)
    outcome(run)
    if run.state.get("log"):
        with st.expander("Agent log"):
            for line in run.state["log"]:
                st.markdown(f"- {escape(line)}")


# ---------- page ----------

@st.fragment(run_every=1.5)
def live(session: DemoSession) -> None:
    summaries = session.ctx.traffic.summary()
    session.ctx.history.record(summaries)
    status = session.ctx.monitor.status()
    session.observe(status)
    stage = session.stage

    stepper(stage)
    next_action(session, stage, summaries)
    st.write("")
    kpis(session, stage, summaries, status)

    chart_col, health_col = st.columns([2.2, 1], gap="large")
    with chart_col:
        st.markdown("### What customers feel")
        latency_chart(session)
    with health_col:
        st.markdown("### What the monitor sees")
        health_panel(session, status)

    if stage >= AGENT or session.run is not None:
        st.divider()
        agent_section(session)


def main() -> None:
    st.markdown(CSS, unsafe_allow_html=True)
    st.markdown("## ⚡ Database Optimizer Agent")
    st.caption("An AI agent that finds slow database queries, proves a fix on a copy, "
               "and applies it only after a person approves.")
    try:
        session = get_session()
    except Exception as error:  # databases down, .env missing, ...
        st.error(f"Could not start: {error}")
        st.info("Start the databases with `bash scripts/start.sh` and check that `.env` is filled in.")
        st.stop()

    sidebar(session)
    live(session)


main()
