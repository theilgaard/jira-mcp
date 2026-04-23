"""Jira MCP server — Jira Cloud REST API v2 CRUD over stdio transport."""

from __future__ import annotations

import os
import sys
from typing import Any

import httpx
from mcp.server.fastmcp import FastMCP

# ---------------------------------------------------------------------------
# Config — read from environment (injected by VS Code via mcp.json)
# ---------------------------------------------------------------------------

_JIRA_URL = os.environ.get("JIRA_URL", "").rstrip("/")
_JIRA_EMAIL = os.environ.get("JIRA_EMAIL", "")
_JIRA_API_TOKEN = os.environ.get("JIRA_API_TOKEN", "")

if not all([_JIRA_URL, _JIRA_EMAIL, _JIRA_API_TOKEN]):
    print(
        "ERROR: JIRA_URL, JIRA_EMAIL, and JIRA_API_TOKEN must all be set.",
        file=sys.stderr,
    )
    sys.exit(1)

_API_BASE = f"{_JIRA_URL}/rest/api/2"
_API_BASE_V3 = f"{_JIRA_URL}/rest/api/3"
_AUTH = (_JIRA_EMAIL, _JIRA_API_TOKEN)
_HEADERS = {"Accept": "application/json", "Content-Type": "application/json"}

# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------


def _client() -> httpx.Client:
    return httpx.Client(auth=_AUTH, headers=_HEADERS, timeout=30.0)


def _raise(response: httpx.Response) -> None:
    """Raise a descriptive error on non-2xx responses."""
    if not response.is_success:
        try:
            body = response.json()
        except Exception:
            body = response.text
        raise RuntimeError(
            f"Jira API error {response.status_code}: {body}"
        )


def _text_to_adf(text: str) -> dict[str, Any]:
    """Convert a plain-text string to a minimal ADF document.

    Blank-line-separated chunks become separate paragraph nodes.
    Single newlines within a chunk become hardBreak inline nodes.
    """
    paragraphs = [chunk for chunk in text.split("\n\n") if chunk]
    content: list[dict[str, Any]] = []
    for para in paragraphs:
        inline: list[dict[str, Any]] = []
        lines = para.split("\n")
        for i, line in enumerate(lines):
            if line:
                inline.append({"type": "text", "text": line})
            if i < len(lines) - 1:
                inline.append({"type": "hardBreak"})
        if inline:
            content.append({"type": "paragraph", "content": inline})
    return {"version": 1, "type": "doc", "content": content}


def _resolve_description(
    description: str | None,
    description_adf: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return an ADF dict for the description field, or None if neither is provided.

    ``description_adf`` takes precedence over ``description``.
    """
    if description_adf is not None:
        return description_adf
    if description is not None:
        return _text_to_adf(description)
    return None


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("jira")


@mcp.tool()
def get_issue(issue_key: str) -> dict[str, Any]:
    """Retrieve a Jira issue by its key (e.g. APD-123).

    Args:
        issue_key: The Jira issue key, e.g. APD-42
    """
    with _client() as client:
        r = client.get(f"{_API_BASE}/issue/{issue_key}")
        _raise(r)
        data = r.json()

    return {
        "key": data["key"],
        "summary": data["fields"]["summary"],
        "status": data["fields"]["status"]["name"],
        "issue_type": data["fields"]["issuetype"]["name"],
        "assignee": (
            data["fields"]["assignee"]["displayName"]
            if data["fields"].get("assignee")
            else None
        ),
        "reporter": (
            data["fields"]["reporter"]["displayName"]
            if data["fields"].get("reporter")
            else None
        ),
        "description": data["fields"].get("description"),
        "priority": (
            data["fields"]["priority"]["name"]
            if data["fields"].get("priority")
            else None
        ),
        "created": data["fields"].get("created"),
        "updated": data["fields"].get("updated"),
        "url": f"{_JIRA_URL}/browse/{data['key']}",
    }


@mcp.tool()
def create_issue(
    project_key: str,
    summary: str,
    issue_type: str = "Task",
    description: str | None = None,
    description_adf: dict[str, Any] | None = None,
    priority: str | None = None,
    parent_key: str | None = None,
    epic_link: str | None = None,
) -> dict[str, Any]:
    """Create a new Jira issue, including subtasks and epics.

    Args:
        project_key: The project key, e.g. APD
        summary: The issue summary / title
        issue_type: Issue type name, e.g. Task, Story, Bug, Epic, Sub-task
            (default: Task). Use "Epic" to create an epic.
        description: Optional plain-text description (auto-converted to ADF).
            Separate paragraphs with a blank line; line breaks within a paragraph
            are preserved as hard breaks.
        description_adf: Optional description as a raw Atlassian Document Format
            (ADF) object, e.g. {"version": 1, "type": "doc", "content": [...]}.
            Takes precedence over ``description`` when both are provided.
        priority: Optional priority name, e.g. High, Medium, Low
        parent_key: Key of the parent issue (optional). Required when creating a
            subtask (issue_type="Sub-task"). Also used in team-managed
            (next-gen) projects to nest a Story or Task under an Epic.
        epic_link: Key of the epic to link this issue to (optional). Used in
            classic Jira projects via the customfield_10014 epic-link field.
            For team-managed projects use ``parent_key`` instead.
    """
    fields: dict[str, Any] = {
        "project": {"key": project_key},
        "summary": summary,
        "issuetype": {"name": issue_type},
    }
    adf = _resolve_description(description, description_adf)
    if adf is not None:
        fields["description"] = adf
    if priority:
        fields["priority"] = {"name": priority}
    if parent_key is not None:
        fields["parent"] = {"key": parent_key}
    if epic_link is not None:
        fields["customfield_10014"] = epic_link

    with _client() as client:
        r = client.post(f"{_API_BASE_V3}/issue", json={"fields": fields})
        _raise(r)
        data = r.json()

    return {
        "key": data["key"],
        "id": data["id"],
        "url": f"{_JIRA_URL}/browse/{data['key']}",
    }


@mcp.tool()
def update_issue(
    issue_key: str,
    summary: str | None = None,
    description: str | None = None,
    description_adf: dict[str, Any] | None = None,
    priority: str | None = None,
    assignee_account_id: str | None = None,
) -> dict[str, Any]:
    """Update fields on an existing Jira issue.

    Args:
        issue_key: The Jira issue key, e.g. APD-42
        summary: New summary text (optional)
        description: New plain-text description (auto-converted to ADF, optional).
            Separate paragraphs with a blank line; line breaks within a paragraph
            are preserved as hard breaks.
        description_adf: New description as a raw Atlassian Document Format (ADF)
            object (optional). Takes precedence over ``description`` when both are
            provided.
        priority: New priority name, e.g. High, Medium, Low (optional)
        assignee_account_id: Atlassian account ID of the new assignee (optional)
    """
    fields: dict[str, Any] = {}
    if summary is not None:
        fields["summary"] = summary
    adf = _resolve_description(description, description_adf)
    if adf is not None:
        fields["description"] = adf
    if priority is not None:
        fields["priority"] = {"name": priority}
    if assignee_account_id is not None:
        fields["assignee"] = {"accountId": assignee_account_id}

    if not fields:
        return {"key": issue_key, "updated": False, "reason": "No fields provided"}

    with _client() as client:
        r = client.put(f"{_API_BASE_V3}/issue/{issue_key}", json={"fields": fields})
        _raise(r)

    return {"key": issue_key, "updated": True}


@mcp.tool()
def delete_issue(issue_key: str, delete_subtasks: bool = False) -> dict[str, Any]:
    """Delete a Jira issue. Subtasks must be explicitly opted into.

    Args:
        issue_key: The Jira issue key, e.g. APD-42
        delete_subtasks: Set to true to also delete any subtasks (default: false)
    """
    params = {"deleteSubtasks": "true" if delete_subtasks else "false"}
    with _client() as client:
        r = client.delete(f"{_API_BASE}/issue/{issue_key}", params=params)
        _raise(r)

    return {"key": issue_key, "deleted": True}


@mcp.tool()
def search_issues(
    jql: str,
    max_results: int = 25,
    start_at: int = 0,
) -> dict[str, Any]:
    """Search for Jira issues using JQL (Jira Query Language).

    Args:
        jql: A JQL query string, e.g. 'project = APD AND status = "In Progress"'
        max_results: Maximum number of issues to return (default: 25, max: 100)
        start_at: Zero-based index of the first result for pagination (default: 0)
    """
    max_results = min(max_results, 100)
    payload = {
        "jql": jql,
        "maxResults": max_results,
        "startAt": start_at,
        "fields": [
            "summary",
            "status",
            "issuetype",
            "assignee",
            "priority",
            "created",
            "updated",
        ],
    }

    with _client() as client:
        r = client.post(f"{_API_BASE}/issue/search", json=payload)
        _raise(r)
        data = r.json()

    issues = []
    for item in data.get("issues", []):
        f = item["fields"]
        issues.append(
            {
                "key": item["key"],
                "summary": f["summary"],
                "status": f["status"]["name"],
                "issue_type": f["issuetype"]["name"],
                "assignee": f["assignee"]["displayName"] if f.get("assignee") else None,
                "priority": f["priority"]["name"] if f.get("priority") else None,
                "updated": f.get("updated"),
                "url": f"{_JIRA_URL}/browse/{item['key']}",
            }
        )

    return {
        "total": data.get("total", 0),
        "start_at": data.get("startAt", 0),
        "max_results": data.get("maxResults", max_results),
        "issues": issues,
    }


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
