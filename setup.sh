#!/usr/bin/env bash
# Setup for the read-only RDS agent.
# Run once on your own machine: it asks for your RDS details and writes
# them to a local .env file (600 permissions, never committed).
# The password is typed hidden and is NEVER printed back.
set -euo pipefail
cd "$(dirname "$0")"

echo "=== Read-only RDS agent — setup ==="
echo "Your RDS details stay on this machine in .env (never uploaded)."
echo

read -r -p "DB type (postgres/mysql) [postgres]: " DB_TYPE
DB_TYPE="${DB_TYPE:-postgres}"
read -r -p "RDS host (endpoint, e.g. mydb.abc123.ap-southeast-2.rds.amazonaws.com): " RDS_HOST
read -r -p "RDS port [5432]: " RDS_PORT
RDS_PORT="${RDS_PORT:-5432}"
read -r -p "Database name: " RDS_DB
read -r -p "DB user [agent_ro — use a read-only user, see README step 0]: " RDS_USER
RDS_USER="${RDS_USER:-agent_ro}"
read -r -s -p "DB password (hidden, will not be shown): " RDS_PASSWORD
echo
read -r -p "SSL (require/prefer/disable) [require]: " RDS_SSL
RDS_SSL="${RDS_SSL:-require}"

if [ -z "$RDS_HOST" ] || [ -z "$RDS_DB" ] || [ -z "$RDS_USER" ] || [ -z "$RDS_PASSWORD" ]; then
  echo "ERROR: host, database, user and password are all required." >&2
  exit 1
fi

# Write .env — 600 so only you can read it.
umask 077
cat > .env <<EOF
DB_TYPE=$DB_TYPE
RDS_HOST=$RDS_HOST
RDS_PORT=$RDS_PORT
RDS_DB=$RDS_DB
RDS_USER=$RDS_USER
RDS_PASSWORD=$RDS_PASSWORD
RDS_SSL=$RDS_SSL
EOF
chmod 600 .env

# Keep secrets out of git, even by accident.
if [ ! -f .gitignore ]; then
  printf '.env\n__pycache__/\n.venv/\n' > .gitignore
elif ! grep -q '^\.env$' .gitignore; then
  printf '.env\n' >> .gitignore
fi

echo
echo "Saved .env (only you can read it)."
echo
echo "Next: install the database driver, then test the connection:"
if [ "$DB_TYPE" = "mysql" ]; then
  echo "  python3 -m pip install pymysql"
else
  echo "  python3 -m pip install psycopg2-binary"
fi
echo "  python3 test_connection.py"
echo
echo "Then add the server to Claude with mcp-config.json (see README)."
