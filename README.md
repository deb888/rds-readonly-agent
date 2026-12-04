# Agent — Read-only RDS (direct connection)

Ask questions about your RDS database in plain English. The agent connects
DIRECTLY to RDS with the host, port and password you enter once — no AWS
CLI, no SSO, no tunnel. It only ever runs SELECT queries, and the server
rejects anything else before it reaches the database.

## Files in this folder

| File | What it is |
| --- | --- |
| `setup.sh` | **You run this once.** Asks for RDS host, port, database, user, password and writes them to `.env` (600 permissions, never printed, never committed). |
| `server.py` | The agent itself: a minimal MCP server (pure Python stdlib + one DB driver). 7 tools: `ask`, `list_tables`, `describe_table`, `running_queries`, `locks`, `slow_queries`, `explain_query`. |
| `test_connection.py` | Proves the connection works: connects read-only, runs `SELECT 1`, lists tables. Prints PASS/FAIL, never shows the password. |
| `claude-agent.md` | Agent definition / system prompt. Copy into Claude Code (`--agent` / `.claude/agents/`) or your Claude setup. |
| `mcp-config.json` | MCP config example. Replace `/path/to/rds-readonly-agent/server.py` with the real path, then point Claude at it. |

## Step 0 — make a read-only DB user (strongly recommended)

Do NOT use your admin/master login for the agent. Make a dedicated
read-only user on RDS first (run once, as admin, in psql/mysql):

**Postgres:**
```sql
CREATE USER agent_ro WITH PASSWORD 'a-strong-password-here';
GRANT CONNECT ON DATABASE your_database TO agent_ro;
GRANT USAGE ON SCHEMA public TO agent_ro;
GRANT SELECT ON ALL TABLES IN SCHEMA public TO agent_ro;
ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT SELECT ON TABLES TO agent_ro;
-- so the agent can see slow queries too (optional, needs admin):
GRANT pg_monitor TO agent_ro;
```

**MySQL:**
```sql
CREATE USER 'agent_ro'@'%' IDENTIFIED BY 'a-strong-password-here';
GRANT SELECT, SHOW VIEW ON your_database.* TO 'agent_ro'@'%';
GRANT SELECT ON performance_schema.* TO 'agent_ro'@'%';
GRANT PROCESS ON *.* TO 'agent_ro'@'%';  -- to see other users' queries
FLUSH PRIVILEGES;
```

Then use `agent_ro` in `setup.sh`. Even if something went wrong, this
user physically cannot write anything.

## Quick start

```
1. ./setup.sh
   Enter: DB type (postgres/mysql), RDS host, port, database,
   user (agent_ro), password (typed hidden), SSL (require).
2. Install the driver for your engine:
   Postgres:  python3 -m pip install psycopg2-binary
   MySQL:     python3 -m pip install pymysql
3. python3 test_connection.py
   You want: PASS — connected, SELECT 1 returned: [{'ok': 1}]
4. Edit mcp-config.json: put the real path to server.py.
   The server reads .env from its own folder — no secrets in the config.
5. Start Claude with this MCP server + paste claude-agent.md as the
   agent instructions.
6. Ask a question (see examples below).
```

## Example questions you can ask

- "What tables are in this database, and which are biggest?"
- "Show me the slowest queries in the last hour."
- "Is anything locked right now? Who is blocking whom?"
- "Why is this query slow? SELECT ... FROM orders WHERE ..." (the agent
  runs EXPLAIN for you — never ANALYZE)
- "What happened in the orders table between 2pm and 3pm today?"
- "Show me the 10 most recent rows in users, just id, email, created_at."

## Read-only rules (built in, not just promised)

- `ask` / `explain_query` validate every SQL string first: it must be a
  single SELECT/WITH statement. INSERT, UPDATE, DELETE, DROP, ALTER,
  CREATE, TRUNCATE, GRANT, CALL, COPY and more are rejected before
  anything touches the database.
- Connections are read-only at the database level: Postgres
  `default_transaction_read_only=on` + `BEGIN READ ONLY`; MySQL
  `SET SESSION TRANSACTION READ ONLY` plus the read-only user above.
- 60-second statement timeout, 100-row cap on every result.
- No tool can write, kill, cancel, restart or change anything.

## Test without RDS

```bash
python3 -m py_compile server.py test_connection.py && echo OK
printf '%s\n' \
 '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
 '{"jsonrpc":"2.0","method":"notifications/initialized"}' \
 '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
 | python3 server.py
```

`tools/list` must show all 7 tools. Any tool call without a `.env`
returns a clean error ("RDS connection details are missing — run
./setup.sh") — the server must not crash.

## Troubleshooting

| Problem | Fix |
| --- | --- |
| `could not connect / timeout` | The RDS **security group** must allow your machine's IP on the DB port (5432/3306). In the AWS console: RDS → your instance → Security group → add an inbound rule for your public IP. Also check the RDS instance is **publicly accessible** if you connect from outside the VPC. |
| `password authentication failed` | Wrong password, or wrong user. Re-run `./setup.sh` and re-type it (it is hidden while typing — that is normal). Check the user exists on that database. |
| `FATAL: database "x" does not exist` | The database name in `.env` (RDS_DB) is wrong — it is the database inside the instance, not the instance identifier. |
| `SSL connection is required` / `sslmode` error | RDS with `rds.force_ssl=1` needs SSL. Keep `RDS_SSL=require` in `.env`. For MySQL, the driver uses the default CA bundle. |
| `psycopg2 / pymysql is not installed` | Install the driver for your engine (step 2 above). |
| `pg_stat_statements not available` | `slow_queries` falls back to currently-running queries. To enable real history on Postgres: set `shared_preload_libraries = 'pg_stat_statements'` in the RDS parameter group and restart the instance. |
| `permission denied for relation ...` | The `agent_ro` user has no SELECT on that table/schema. Re-run the GRANTs in step 0 for the right schema/database. |
