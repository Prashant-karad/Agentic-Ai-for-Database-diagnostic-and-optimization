# Agentic AI for Database Diagnostics and Optimization

An AI agent that **finds slow database queries, proves a fix on a copy of the database, and applies it only after a person approves.**

It comes with a simulated online shop, so you can break the database on purpose and watch the agent fix it live in a dashboard.

```
Shop traffic ──► Main database ──► Monitor ──► AI agent ──► You approve ──► Fix applied + report
                                  (finds slow   investigate → propose → test on a copy
                                   queries)            ▲                      │
                                                       └──── retry ───────────┘
```


---

## Quick start (about 5 minutes)

### What you need

- **Docker** (runs the two PostgreSQL databases)
- **Python 3.11 or newer**
- A free **Groq API key**: sign up at [console.groq.com](https://console.groq.com) → *API Keys* → *Create API Key*

GitHub Codespaces already has Docker and Python.

### 1. Get the code

```bash
git clone https://github.com/Prashant-karad/Agentic-Ai-for-Database-diagnostic-and-optimization.git
cd Agentic-Ai-for-Database-diagnostic-and-optimization
```

### 2. Install

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
```

### 3. Add your settings

```bash
cp .env.example .env
```

Open `.env` and replace `put-your-groq-key-here` with your Groq key. Leave everything else as it is.

> `.env` is never uploaded to GitHub, so your key stays private.

### 4. Start the databases

```bash
bash scripts/start.sh
```

**The first start takes about 2 minutes**, because it fills the shop with 2 million orders. Later starts take a few seconds.

### 5. Check that everything works

```bash
python scripts/check_db.py     # should print: Row counts: ... 'orders': 2000000
python scripts/check_llm.py    # should print an answer from the LLM
```

### 6. Open the dashboard

```bash
bash scripts/dashboard.sh
```

Then open **http://localhost:8501**. In Codespaces, click *Open in Browser* when the port 8501 pop-up appears.

---

## Running the demo

The dashboard walks you through six steps and always shows the **one button** for the next step.

| Step | What you do | What happens |
|---|---|---|
| 1. Start the shop | Click **Start the shop** | Simulated customers start shopping. Every page is fast. |
| 2. Break the database | Click **Break the database** | An index is dropped, a common real-world mistake. "My orders" becomes very slow. |
| 3. Detect | Wait about 10 seconds | The monitor confirms the slow query (two slow readings in a row, so one blip never raises an alert). |
| 4. Agent fixes | Nothing: it starts by itself | The agent reads the query plan, asks the LLM for an index, and **tests it on the sandbox copy**. |
| 5. Approve | Click **Approve and apply** (or Reject) | The index is built on the real database without locking the table. |
| 6. Recovered | Watch the chart drop | Customers are fast again. A report is saved in `reports/`. |

**Break it again** undoes the fix so you can show the whole loop once more. **Restart demo** in the sidebar goes back to step 1.

**Before presenting**, click **Run system check** in the sidebar. It checks both databases, the query statistics and the LLM.

### Sidebar controls

- **Simulated customers**: how many customers shop at the same time (6 to 8 works well on a small machine).
- **Flash sale traffic**: many more customers browsing.
- **Agent starts automatically**: turn it off to start the agent yourself with a button.

### Safety rules the agent follows

- It only **reads** the main database. It tries fixes on the **sandbox copy** only.
- Nothing changes in production until **a person approves**.
- Indexes are built with `CREATE INDEX CONCURRENTLY`, so the shop keeps running.
- Every fix comes with an undo command, written in the report.
- It never works on the same query twice in a row. After a fix, a rejection or a failure, it leaves that query alone for a while. It runs on its own at most once per incident.

---

## What's inside

| Part | Folder | Job |
|---|---|---|
| Simulated shop | `src/shopsim/` | Customers browsing, ordering and checking their orders, plus ways to break things |
| Telemetry | `src/dbagent/telemetry/` | Reads query statistics (`pg_stat_statements`), query plans (`EXPLAIN`) and table info |
| Detector and monitor | `src/dbagent/agents/query_optimizer/detector.py`, `monitor.py` | Simple rules that flag slow queries (no AI needed) |
| AI agent | `src/dbagent/agents/query_optimizer/agent.py` | LangGraph graph: investigate → propose → verify, retrying with feedback |
| Apply and report | `apply_fix.py`, `report.py` | Applies the approved fix safely and writes a Markdown report |
| Dashboard | `src/dashboard/` | The Streamlit app described above |
| Databases | `docker-compose.yml`, `db/init/` | `main-db` (port 5432) and `sandbox-db` (port 5433), PostgreSQL 16 |

**Built with:** PostgreSQL 16, Docker, Python, LangGraph, Streamlit, Altair, psycopg 3, and any OpenAI-compatible LLM (Groq by default).

The demo data has a planted problem: `orders.customer_id` has no index, so finding one customer's orders reads all 2 million rows.

---

## Command-line tools (optional)

These run without the dashboard. Activate the environment first (`source .venv/bin/activate`).
Put queries in **single quotes** so the shell leaves `$1` alone.

```bash
python scripts/generate_traffic.py --users 8          # send shop traffic (Ctrl+C to stop)
python scripts/watch_queries.py                       # top queries by database time
python scripts/detect_slow_queries.py                 # live slow-query alerts
python scripts/optimize_query.py                      # full flow in the terminal: detect → agent → approve → apply → report
python scripts/run_agent.py 'SELECT id FROM orders WHERE customer_id = $1 ORDER BY created_at DESC LIMIT $2'
```

Run the tests with:

```bash
pytest
```

---

## Troubleshooting

| Problem | Fix |
|---|---|
| `No module named 'dbagent'` | The environment is not active. Run `source .venv/bin/activate` (your prompt should start with `(.venv)`). |
| `Missing required setting ...` | You have no `.env` yet. Run `cp .env.example .env` and add your key. |
| `check_db.py`: *connection failed* right after the first start | The databases are still loading the 2 million orders. Wait 1 to 2 minutes and try again. |
| `check_llm.py`: *model does not exist* | Run `python scripts/check_llm.py --models` and put one of the listed names in `LLM_MODEL` in `.env`. |
| `check_llm.py`: *API key was rejected* | Check `LLM_API_KEY` in `.env`. |
| `start.sh` fails with a Docker *RWLayer* error (after a Codespace restart) | Run `bash scripts/start.sh` again. It removes the broken containers by itself and keeps your data. |
| The dashboard shows an error after you changed code | Stop it (Ctrl+C) and start it again with `bash scripts/dashboard.sh`. |
| Everything is slow, even before breaking anything | Only run **one** dashboard at a time, and lower *Simulated customers* in the sidebar. |
| You want to start over with fresh data | `docker compose down -v` then `bash scripts/start.sh`. This deletes the databases and reloads them, which takes about 2 minutes. |

### Stopping everything

```bash
# Ctrl+C in the dashboard terminal, then:
docker compose stop        # stops the databases and keeps the data
```
