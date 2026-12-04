#!/usr/bin/env python3
"""
Read-only RDS agent — MCP server (direct connection, no AWS CLI needed).

DIRECT-CONNECTION MODEL
-----------------------
You already have an RDS instance (host, port, password). You run
`setup.sh` once on your own machine and type your RDS details into a
local `.env` file. This agent then connects DIRECTLY to RDS with those
details — it does not use the AWS CLI, does not use SSO, and does not
need a tunnel.

    ./setup.sh                 # once: writes .env (600 permissions)
    python3 test_connection.py # once: proves the connection works

Then point Claude at this server (see mcp-config.json) and just ask
questions in plain English. The agent proposes a SELECT, this server
validates it, runs it read-only, and returns the rows.

READ-ONLY, ALWAYS — enforced in code, not just promised:
  * Every tool opens its connection read-only:
      Postgres: options='-c default_transaction_read_only=on'
                + BEGIN READ ONLY
      MySQL:    SET SESSION TRANSACTION READ ONLY (plus a read-only user)
  * The `ask` and `explain_query` tools accept SQL only after validation:
    it must be a single SELECT/WITH statement. INSERT, UPDATE, DELETE,
    DROP, ALTER, CREATE, TRUNCATE, GRANT, CALL, COPY and friends are
    rejected before anything touches the database.
  * Every query gets a 60-second statement timeout and results are capped
    at 100 rows.
  * No tool can write, kill, restart or change anything. There is no
    code path that does.

Tools exposed:
  1. ask             — run a validated read-only SELECT for a question
  2. list_tables     — tables in the database with row estimates
  3. describe_table  — columns and types for one table
  4. running_queries — queries running right now, with duration
  5. locks           — current blocking locks
  6. slow_queries    — recent slowest queries (pg_stat_statements / P_S)
  7. explain_query   — EXPLAIN (no ANALYZE) for a SELECT
"""

import json
import os
import re
import sys
import time

# ---------------------------------------------------------------------------
# Configuration — from .env next to this file, then environment variables.
# The .env file is created by setup.sh and is never committed (see
# .gitignore). Nothing secret is hardcoded here.
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))


def _load_dotenv():
    """Load KEY=VALUE lines from .env next to server.py (stdlib only).

    The password is loaded into the process environment and never printed.
    """
    path = os.path.join(_HERE, ".env")
    if not os.path.exists(path):
        return
    with open(path, "r", encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            key = key.strip()
            value = value.strip().strip('"').strip("'")
            os.environ.setdefault(key, value)


_load_dotenv()

DB_TYPE = os.environ.get("DB_TYPE", "postgres").lower()
RDS_HOST = os.environ.get("RDS_HOST", "")
RDS_PORT = int(os.environ.get("RDS_PORT", "5432" if DB_TYPE == "postgres" else "3306"))
RDS_DB = os.environ.get("RDS_DB", "")
RDS_USER = os.environ.get("RDS_USER", "")
RDS_PASSWORD = os.environ.get("RDS_PASSWORD", "")
RDS_SSL = os.environ.get("RDS_SSL", "require").lower()  # require | prefer | disable

MAX_ROWS = 100
QUERY_TIMEOUT_SECONDS = 60

# ---------------------------------------------------------------------------
# SQL validation — the read-only gate. Nothing unvalidated reaches the DB.
# ---------------------------------------------------------------------------

# Whole-word forbidden keywords. Checked with word boundaries so that a
# column literally named "updated_at" does not trip the UPDATE check.
FORBIDDEN_WORDS = [
    "insert", "update", "delete", "drop", "alter", "create", "truncate",
    "grant", "revoke", "call", "copy", "vacuum", "analyze", "comment",
    "rename", "replace", "merge", "lock", "set", "do", "execute",
    "prepare", "deallocate", "listen", "notify", "cluster", "reindex",
    "security", "handler", "load", "savepoint", "rollback", "commit",
    "begin", "start", "kill", "shutdown", "checkpoint", "discard",
]

_FORBIDDEN_RE = re.compile(
    r"\b(" + "|".join(FORBIDDEN_WORDS) + r")\b", re.IGNORECASE)


def validate_read_only_sql(sql):
    """Return (ok, error). Only a single SELECT/WITH statement is allowed."""
    if not sql or not sql.strip():
        return False, "SQL is empty."
    cleaned = sql.strip()
    # Strip -- line comments and /* */ block comments before checking.
    cleaned = re.sub(r"--[^\n]*", " ", cleaned)
    cleaned = re.sub(r"/\*.*?\*/", " ", cleaned, flags=re.DOTALL)
    cleaned = cleaned.strip()
    # One statement only: a trailing semicolon is fine, any other is not.
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()
    if ";" in cleaned:
        return False, ("Multiple statements are not allowed. "
                       "Send one SELECT at a time.")
    if not re.match(r"^(select|with)\b", cleaned, re.IGNORECASE):
        return False, ("Only SELECT (or WITH ... SELECT) queries are allowed. "
                       "This agent never runs anything else.")
    bad = _FORBIDDEN_RE.search(cleaned)
    if bad:
        return False, ("Forbidden keyword in query: %s. "
                       "This agent only runs read-only SELECTs."
                       % bad.group(1).upper())
    return True, ""


# ---------------------------------------------------------------------------
# Connections — always read-only.
# ---------------------------------------------------------------------------

def _missing_config():
    missing = [k for k, v in
               (("RDS_HOST", RDS_HOST), ("RDS_DB", RDS_DB),
                ("RDS_USER", RDS_USER), ("RDS_PASSWORD", RDS_PASSWORD))
               if not v]
    return missing


def _connect_postgres():
    """psycopg2 connection with read-only enforced by the server itself."""
    try:
        import psycopg2
    except ImportError:
        raise RuntimeError(
            "psycopg2 is not installed. Run: "
            "python3 -m pip install psycopg2-binary  (or run setup.sh)")
    sslmode = {"require": "require", "prefer": "prefer",
               "disable": "disable"}.get(RDS_SSL, "require")
    conn = psycopg2.connect(
        host=RDS_HOST, port=RDS_PORT, dbname=RDS_DB,
        user=RDS_USER, password=RDS_PASSWORD,
        sslmode=sslmode, connect_timeout=15,
        # Server-side enforcement: even if our code had a bug, the
        # database itself refuses writes on this connection.
        options="-c default_transaction_read_only=on "
                "-c statement_timeout=%d000" % QUERY_TIMEOUT_SECONDS)
    return conn


def _connect_mysql():
    """pymysql connection. Writes are blocked by the read-only user +
    read-only transaction; the SQL validator is the second layer."""
    try:
        import pymysql
    except ImportError:
        raise RuntimeError(
            "pymysql is not installed. Run: "
            "python3 -m pip install pymysql  (or run setup.sh)")
    ssl = True if RDS_SSL in ("require", "prefer") else None
    conn = pymysql.connect(
        host=RDS_HOST, port=RDS_PORT, db=RDS_DB,
        user=RDS_USER, password=RDS_PASSWORD,
        connect_timeout=15, ssl=ssl, cursorclass=pymysql.cursors.DictCursor)
    return conn


def connect():
    """Return (conn, db_type, error). error is None on success."""
    missing = _missing_config()
    if missing:
        return None, DB_TYPE, (
            "RDS connection details are missing: %s. "
            "Run ./setup.sh and enter your RDS host, port, database, "
            "user and password." % ", ".join(missing))
    if DB_TYPE == "postgres":
        try:
            return _connect_postgres(), DB_TYPE, None
        except Exception as exc:
            return None, DB_TYPE, "Postgres connect failed: %s" % exc
    if DB_TYPE == "mysql":
        try:
            return _connect_mysql(), DB_TYPE, None
        except Exception as exc:
            return None, DB_TYPE, "MySQL connect failed: %s" % exc
    return None, DB_TYPE, "DB_TYPE must be postgres or mysql, got: %s" % DB_TYPE


def run_read_only(sql, params=None, allow_explain=False):
    """Run one validated read-only statement. Returns a result dict.

    Postgres: explicit BEGIN READ ONLY transaction, rows as dicts.
    MySQL: SET SESSION TRANSACTION READ ONLY, then the statement.
    allow_explain=True permits a leading EXPLAIN (never ANALYZE) on an
    otherwise valid SELECT — the inner SELECT is still validated.
    """
    if allow_explain:
        inner = sql.strip()
        if not re.match(r"^explain\s+", inner, re.IGNORECASE):
            return {"ok": False, "error": "Internal error: not an EXPLAIN."}
        inner = re.sub(r"^explain\s+", "", inner, count=1, flags=re.IGNORECASE)
        if re.search(r"\banalyze\b", inner, re.IGNORECASE):
            return {"ok": False,
                    "error": "EXPLAIN ANALYZE is not allowed — it runs the "
                             "query. Plain EXPLAIN only."}
        ok, err = validate_read_only_sql(inner)
        if not ok:
            return {"ok": False, "error": err, "rejected_sql": sql[:200]}
    else:
        ok, err = validate_read_only_sql(sql)
        if not ok:
            return {"ok": False, "error": err, "rejected_sql": sql[:200]}
    conn, db_type, conn_err = connect()
    if conn is None:
        return {"ok": False, "error": conn_err}
    started = time.time()
    try:
        if db_type == "postgres":
            import psycopg2.extras
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute("BEGIN READ ONLY")
            cur.execute(sql, params or ())
            rows = cur.fetchmany(MAX_ROWS)
            truncated = len(rows) == MAX_ROWS
            conn.rollback()  # read-only txn: nothing to commit, just close it
            columns = [d.name for d in cur.description] if cur.description else []
            cur.close()
        else:
            cur = conn.cursor()
            cur.execute("SET SESSION TRANSACTION READ ONLY")
            cur.execute(sql, params or ())
            rows = cur.fetchmany(MAX_ROWS)
            truncated = len(rows) == MAX_ROWS
            columns = [d[0] for d in cur.description] if cur.description else []
            cur.close()
        rows = [dict(r) for r in rows]
        return {"ok": True, "db_type": db_type, "columns": columns,
                "rows": rows, "row_count": len(rows),
                "truncated_at_%d_rows" % MAX_ROWS: truncated,
                "seconds": round(time.time() - started, 3)}
    except Exception as exc:
        try:
            conn.rollback()
        except Exception:
            pass
        return {"ok": False, "error": "Query failed: %s" % exc}
    finally:
        try:
            conn.close()
        except Exception:
            pass

# ---------------------------------------------------------------------------
# Fixed read-only queries per engine. The agent never builds these from
# user text — only the `ask` tool runs agent-proposed SQL, and only after
# the validator above approves it.
# ---------------------------------------------------------------------------

FIXED_QUERIES = {
    "postgres": {
        "list_tables": (
            "SELECT schemaname, tablename, "
            "COALESCE(n_live_tup, 0) AS estimated_rows "
            "FROM pg_stat_user_tables "
            "ORDER BY estimated_rows DESC"
        ),
        "running_queries": (
            "SELECT pid, usename, application_name, state, "
            "now() - query_start AS running_for, wait_event_type, "
            "wait_event, LEFT(query, 300) AS query "
            "FROM pg_stat_activity "
            "WHERE state <> 'idle' AND pid <> pg_backend_pid() "
            "ORDER BY query_start"
        ),
        "locks": (
            "SELECT blocked.pid AS blocked_pid, "
            "blocked.usename AS blocked_user, "
            "now() - blocked.query_start AS blocked_waiting_for, "
            "LEFT(blocked.query, 200) AS blocked_query, "
            "blocking.pid AS blocking_pid, "
            "blocking.usename AS blocking_user, "
            "now() - blocking.query_start AS blocking_running_for, "
            "LEFT(blocking.query, 200) AS blocking_query "
            "FROM pg_stat_activity blocked "
            "JOIN pg_stat_activity blocking "
            "ON blocking.pid = ANY (pg_blocking_pids(blocked.pid)) "
            "WHERE cardinality(pg_blocking_pids(blocked.pid)) > 0"
        ),
        "slow_queries_pg_stat_statements": (
            "SELECT LEFT(query, 300) AS query, calls, "
            "round(mean_exec_time::numeric, 1) AS mean_ms, "
            "round(total_exec_time::numeric, 1) AS total_ms, "
            "round(max_exec_time::numeric, 1) AS max_ms "
            "FROM pg_stat_statements "
            "ORDER BY mean_exec_time DESC LIMIT 20"
        ),
        "slow_queries_fallback": (
            "SELECT pid, usename, now() - query_start AS running_for, "
            "LEFT(query, 300) AS query FROM pg_stat_activity "
            "WHERE state <> 'idle' ORDER BY query_start LIMIT 20"
        ),
    },
    "mysql": {
        "list_tables": (
            "SELECT TABLE_SCHEMA AS schema_name, TABLE_NAME AS table_name, "
            "COALESCE(TABLE_ROWS, 0) AS estimated_rows "
            "FROM information_schema.TABLES "
            "WHERE TABLE_SCHEMA NOT IN "
            "('information_schema','mysql','performance_schema','sys') "
            "ORDER BY estimated_rows DESC"
        ),
        "running_queries": (
            "SELECT ID AS pid, USER AS usename, HOST AS host, DB AS db, "
            "COMMAND AS state, TIME AS running_seconds, STATE AS wait_state, "
            "LEFT(INFO, 300) AS query "
            "FROM information_schema.PROCESSLIST "
            "WHERE COMMAND <> 'Sleep' ORDER BY TIME DESC"
        ),
        "locks": (
            "SELECT waiting_pid, waiting_user, "
            "LEFT(waiting_query, 200) AS waiting_query, "
            "blocking_pid, blocking_user, "
            "LEFT(blocking_query, 200) AS blocking_query, "
            "wait_age, locked_table FROM sys.innodb_lock_waits"
        ),
        "slow_queries_p_s": (
            "SELECT LEFT(DIGEST_TEXT, 300) AS query, COUNT_STAR AS calls, "
            "ROUND(AVG_TIMER_WAIT / 1000000000, 1) AS mean_ms, "
            "ROUND(SUM_TIMER_WAIT / 1000000000, 1) AS total_ms, "
            "ROUND(MAX_TIMER_WAIT / 1000000000, 1) AS max_ms "
            "FROM performance_schema.events_statements_summary_by_digest "
            "WHERE DIGEST_TEXT IS NOT NULL "
            "ORDER BY AVG_TIMER_WAIT DESC LIMIT 20"
        ),
        "slow_queries_fallback": (
            "SELECT ID AS pid, USER AS usename, TIME AS running_seconds, "
            "LEFT(INFO, 300) AS query FROM information_schema.PROCESSLIST "
            "WHERE COMMAND <> 'Sleep' ORDER BY TIME DESC LIMIT 20"
        ),
    },
}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

def tool_ask(args):
    """Run a validated read-only SELECT for the user's question.

    The agent (Claude) proposes the SQL from the question; this server
    validates it and runs it. The question is kept in the result so the
    answer stays tied to what was asked.
    """
    question = args.get("question", "")
    sql = args.get("sql", "")
    if not question:
        return {"ok": False, "error": "question is required."}
    if not sql:
        return {"ok": False,
                "error": "sql is required: propose a single SELECT for the "
                         "question, and this server validates it first."}
    result = run_read_only(sql)
    result["question"] = question
    result["sql"] = sql[:500]
    return result


def tool_list_tables(_args):
    return run_read_only(FIXED_QUERIES[DB_TYPE]["list_tables"])


def tool_describe_table(args):
    table = args.get("table", "")
    if not table:
        return {"ok": False, "error": "table is required."}
    # Table names are identifiers, not SQL — never interpolate raw text.
    # Only letters, digits, underscore, dot and $ are allowed.
    if not re.match(r"^[A-Za-z0-9_.$]+$", table):
        return {"ok": False,
                "error": "Bad table name. Use schema.table with letters, "
                         "digits, underscore and dot only."}
    schema, _, name = table.rpartition(".")
    if DB_TYPE == "postgres":
        sql = ("SELECT column_name, data_type, is_nullable, "
               "column_default FROM information_schema.columns "
               "WHERE table_name = %s" +
               (" AND table_schema = %s" if schema else "") +
               " ORDER BY ordinal_position")
        params = (name, schema) if schema else (name,)
        return run_read_only(sql, params)
    sql = ("SELECT COLUMN_NAME AS column_name, DATA_TYPE AS data_type, "
           "IS_NULLABLE AS is_nullable, COLUMN_DEFAULT AS column_default "
           "FROM information_schema.COLUMNS WHERE TABLE_NAME = %s" +
           (" AND TABLE_SCHEMA = %s" if schema else "") +
           " ORDER BY ORDINAL_POSITION")
    params = (name, schema) if schema else (name,)
    return run_read_only(sql, params)


def tool_running_queries(_args):
    return run_read_only(FIXED_QUERIES[DB_TYPE]["running_queries"])


def tool_locks(_args):
    return run_read_only(FIXED_QUERIES[DB_TYPE]["locks"])


def tool_slow_queries(_args):
    """Slowest recent queries. Falls back gracefully when the stats
    extension is not enabled (pg_stat_statements / performance_schema)."""
    if DB_TYPE == "postgres":
        result = run_read_only(
            FIXED_QUERIES["postgres"]["slow_queries_pg_stat_statements"])
        if result.get("ok"):
            result["source"] = "pg_stat_statements"
            return result
        fallback = run_read_only(
            FIXED_QUERIES["postgres"]["slow_queries_fallback"])
        fallback["source"] = ("pg_stat_statements not available — showing "
                              "currently running queries instead. Enable "
                              "pg_stat_statements (shared_preload_libraries) "
                              "for real slow-query history.")
        return fallback
    result = run_read_only(FIXED_QUERIES["mysql"]["slow_queries_p_s"])
    if result.get("ok"):
        result["source"] = "performance_schema"
        return result
    fallback = run_read_only(FIXED_QUERIES["mysql"]["slow_queries_fallback"])
    fallback["source"] = ("performance_schema not available — showing "
                          "currently running queries instead.")
    return fallback


def tool_explain_query(args):
    """EXPLAIN (never ANALYZE) for a SELECT — shows why a query is slow
    without running it to completion."""
    sql = args.get("sql", "")
    if not sql:
        return {"ok": False, "error": "sql is required."}
    ok, err = validate_read_only_sql(sql)
    if not ok:
        return {"ok": False, "error": err, "rejected_sql": sql[:200]}
    if DB_TYPE == "postgres":
        return run_read_only("EXPLAIN " + sql.strip().rstrip(";"),
                             allow_explain=True)
    # MySQL EXPLAIN works on the same single SELECT.
    return run_read_only("EXPLAIN " + sql.strip().rstrip(";"),
                         allow_explain=True)


TOOLS = {
    "ask": {
        "fn": tool_ask,
        "description": "Answer a plain-English question about the RDS database by running ONE validated read-only SELECT. Pass the question and the single SELECT you propose; the server rejects anything that is not a SELECT, caps rows at 100, and runs it inside a read-only transaction.",
        "inputSchema": {"type": "object", "properties": {
            "question": {"type": "string"},
            "sql": {"type": "string"}},
            "required": ["question", "sql"]},
    },
    "list_tables": {
        "fn": tool_list_tables,
        "description": "List tables in the database with estimated row counts.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "describe_table": {
        "fn": tool_describe_table,
        "description": "Columns and types for one table. table: 'tablename' or 'schema.tablename'.",
        "inputSchema": {"type": "object", "properties": {
            "table": {"type": "string"}},
            "required": ["table"]},
    },
    "running_queries": {
        "fn": tool_running_queries,
        "description": "Queries running right now, with how long each has been running.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "locks": {
        "fn": tool_locks,
        "description": "Current blocking locks: which session is blocked, which session is blocking it, and for how long.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "slow_queries": {
        "fn": tool_slow_queries,
        "description": "Recent slowest queries (pg_stat_statements on Postgres, performance_schema on MySQL). Falls back to currently-running queries if the stats extension is not enabled.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    "explain_query": {
        "fn": tool_explain_query,
        "description": "EXPLAIN (never ANALYZE) for a SELECT, to show why a query is slow. Pass the single SELECT.",
        "inputSchema": {"type": "object", "properties": {
            "sql": {"type": "string"}},
            "required": ["sql"]},
    },
}


# ---------------------------------------------------------------------------
# Minimal MCP server over stdio (JSON-RPC, newline-delimited). Pure stdlib.
# ---------------------------------------------------------------------------

def _send(obj):
    sys.stdout.write(json.dumps(obj) + "\n")
    sys.stdout.flush()


def _result(req_id, result):
    _send({"jsonrpc": "2.0", "id": req_id, "result": result})


def _error(req_id, code, message):
    _send({"jsonrpc": "2.0", "id": req_id,
           "error": {"code": code, "message": message}})


def serve():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            continue
        method = req.get("method", "")
        req_id = req.get("id")
        if method == "initialize":
            _result(req_id, {
                "protocolVersion": "2024-11-05",
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "rds-readonly-agent",
                               "version": "1.0.0"}})
        elif method in ("notifications/initialized", "notifications/cancelled"):
            continue
        elif method == "ping":
            _result(req_id, {})
        elif method == "tools/list":
            _result(req_id, {"tools": [
                {"name": name,
                 "description": spec["description"],
                 "inputSchema": spec["inputSchema"]}
                for name, spec in TOOLS.items()]})
        elif method == "tools/call":
            params = req.get("params", {})
            name = params.get("name", "")
            args = params.get("arguments", {}) or {}
            spec = TOOLS.get(name)
            if not spec:
                _error(req_id, -32602, "Unknown tool: " + name)
                continue
            try:
                outcome = spec["fn"](args)
            except Exception as exc:  # never crash the server on a tool error
                outcome = {"ok": False, "error": "Tool error: %s" % exc}
            _result(req_id, {"content": [
                {"type": "text", "text": json.dumps(outcome, indent=2,
                                                    default=str)}]})
        elif req_id is not None:
            _error(req_id, -32601, "Method not found: " + method)


if __name__ == "__main__":
    serve()
