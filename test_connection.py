#!/usr/bin/env python3
"""Test the RDS connection from .env — no Claude needed.

Connects read-only, runs SELECT 1, lists the tables, prints a clear
PASS / FAIL. The password is never printed. Run: python3 test_connection.py
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import server  # noqa: E402  (loads .env itself)


def main():
    print("DB type : %s" % server.DB_TYPE)
    print("Host    : %s:%s" % (server.RDS_HOST, server.RDS_PORT))
    print("Database: %s" % server.RDS_DB)
    print("User    : %s" % server.RDS_USER)
    print("Password: %s" % ("(set, hidden)" if server.RDS_PASSWORD else "(MISSING)"))
    print()

    conn, db_type, err = server.connect()
    if conn is None:
        print("FAIL — could not connect: %s" % err)
        print("Check setup.sh values, and that the RDS security group "
              "allows your machine (see README troubleshooting).")
        return 1
    try:
        result = server.run_read_only("SELECT 1 AS ok")
        if not result.get("ok"):
            print("FAIL — SELECT 1 failed: %s" % result.get("error"))
            return 1
        print("PASS — connected, SELECT 1 returned: %s" % result["rows"])
        tables = server.tool_list_tables({})
        if tables.get("ok"):
            print("PASS — found %d tables:" % tables["row_count"])
            for row in tables["rows"][:20]:
                name = row.get("tablename") or row.get("table_name")
                print("  - %s (%s rows est.)"
                      % (name, row.get("estimated_rows")))
        else:
            print("NOTE — could not list tables: %s" % tables.get("error"))
        print()
        print("Connection works. Add the server to Claude (mcp-config.json).")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
