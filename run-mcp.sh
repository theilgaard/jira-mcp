#!/bin/sh
# Wrapper that launches the Jira MCP server with credentials.
# The API token is read from the macOS login keychain at launch time
# (stored via: security add-generic-password -a <email> -s jira-mcp-api-token -w <token>)
# so it never lives in plaintext in ~/.claude.json.

set -e

export JIRA_URL="https://festinafinance.atlassian.net"
export JIRA_EMAIL="kth@festinafinance.com"
JIRA_API_TOKEN="$(security find-generic-password -a "$JIRA_EMAIL" -s "jira-mcp-api-token" -w)"
export JIRA_API_TOKEN

exec /Users/kth/code/jira-mcp/.venv/bin/python /Users/kth/code/jira-mcp/server.py
