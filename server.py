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
# Field resolution and value coercion
# ---------------------------------------------------------------------------

# Field ids are stable for the lifetime of the process; the list is ~200 entries.
_FIELD_CACHE: list[dict[str, Any]] | None = None

# Schema types whose JSON shape is {"name": ...} rather than {"value": ...}.
_NAMED_TYPES = frozenset(
    {"priority", "issuetype", "resolution", "component", "version", "project"}
)


def _all_fields(client: httpx.Client) -> list[dict[str, Any]]:
    global _FIELD_CACHE
    if _FIELD_CACHE is None:
        r = client.get(f"{_API_BASE_V3}/field")
        _raise(r)
        _FIELD_CACHE = r.json()
    return _FIELD_CACHE


def _resolve_field_id(client: httpx.Client, name_or_id: str) -> str:
    """Map a human field name (e.g. "Advisor Team") to its id (e.g. customfield_10063)."""
    fields = _all_fields(client)
    if any(f["id"] == name_or_id for f in fields):
        return name_or_id

    wanted = name_or_id.casefold()
    ids = sorted({f["id"] for f in fields if f.get("name", "").casefold() == wanted})
    if not ids:
        raise RuntimeError(
            f"Unknown Jira field {name_or_id!r}. Use list_fields to find the exact name."
        )
    if len(ids) > 1:
        raise RuntimeError(
            f"Field name {name_or_id!r} is ambiguous across {ids}. Pass the field id instead."
        )
    return ids[0]


def _field_schema(client: httpx.Client, field_id: str) -> dict[str, Any]:
    for f in _all_fields(client):
        if f["id"] == field_id:
            return f.get("schema") or {}
    return {}


def _match_allowed(value: Any, allowed: list[dict[str, Any]]) -> dict[str, Any] | None:
    wanted = str(value).casefold()
    for option in allowed:
        for key in ("value", "name", "id"):
            candidate = option.get(key)
            if candidate is not None and str(candidate).casefold() == wanted:
                if "id" in option:
                    return {"id": option["id"]}
                return {k: option[k] for k in ("value", "name") if k in option}
    return None


def _allowed_labels(allowed: list[dict[str, Any]]) -> list[str]:
    return [
        str(o.get("value") or o.get("name") or o.get("id"))
        for o in allowed
    ]


def _coerce_scalar(
    value: Any,
    type_name: str | None,
    allowed: list[dict[str, Any]],
    field_label: str,
) -> Any:
    if isinstance(value, dict):
        return value
    if allowed:
        match = _match_allowed(value, allowed)
        if match is None:
            raise RuntimeError(
                f"{value!r} is not an allowed value for field {field_label!r}. "
                f"Allowed: {_allowed_labels(allowed)}"
            )
        return match
    if type_name == "user":
        return {"accountId": value}
    if type_name == "option":
        return {"value": value}
    if type_name in _NAMED_TYPES:
        return {"name": value}
    return value


def _coerce_field_value(
    value: Any,
    schema: dict[str, Any],
    allowed: list[dict[str, Any]],
    field_label: str,
) -> Any:
    """Turn a plain value into the JSON shape Jira expects for that field.

    A dict or list value is passed through untouched, so callers who already know
    the exact shape are never second-guessed.
    """
    if value is None or isinstance(value, dict):
        return value

    if schema.get("type") == "array":
        items = value if isinstance(value, list) else [value]
        return [
            _coerce_scalar(v, schema.get("items"), allowed, field_label) for v in items
        ]

    if isinstance(value, list):
        return value
    return _coerce_scalar(value, schema.get("type"), allowed, field_label)


def _edit_meta(client: httpx.Client, issue_key: str) -> dict[str, dict[str, Any]]:
    """Per-issue field metadata, which carries the allowedValues a global lookup lacks."""
    r = client.get(f"{_API_BASE_V3}/issue/{issue_key}/editmeta")
    if not r.is_success:
        return {}
    return r.json().get("fields", {})


def _build_fields(
    client: httpx.Client,
    extra: dict[str, Any],
    meta: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve a {field name or id: value} mapping into a Jira ``fields`` payload."""
    meta = meta or {}
    resolved: dict[str, Any] = {}
    for name, value in extra.items():
        field_id = _resolve_field_id(client, name)
        field_meta = meta.get(field_id, {})
        schema = field_meta.get("schema") or _field_schema(client, field_id)
        allowed = field_meta.get("allowedValues") or []
        resolved[field_id] = _coerce_field_value(value, schema, allowed, name)
    return resolved


# ---------------------------------------------------------------------------
# MCP server
# ---------------------------------------------------------------------------

mcp = FastMCP("jira")


@mcp.tool()
def whoami() -> dict[str, Any]:
    """Return the Atlassian account the configured credentials authenticate as.

    Useful for diagnosing permission issues: if this returns an unexpected
    account (or fails), the JIRA_EMAIL / JIRA_API_TOKEN are wrong or belong to
    an account without access to the expected projects.
    """
    with _client() as client:
        r = client.get(f"{_API_BASE_V3}/myself")
        _raise(r)
        data = r.json()

    return {
        "account_id": data.get("accountId"),
        "display_name": data.get("displayName"),
        "email": data.get("emailAddress"),
        "active": data.get("active"),
        "site": _JIRA_URL,
    }


@mcp.tool()
def list_fields(name_contains: str | None = None) -> dict[str, Any]:
    """List Jira fields and their ids, to find the exact name of a custom field.

    Args:
        name_contains: Optional case-insensitive substring filter on the field name,
            e.g. "team" to find "Advisor Team"
    """
    with _client() as client:
        fields = _all_fields(client)

    needle = (name_contains or "").casefold()
    matches = [
        {
            "id": f["id"],
            "name": f.get("name"),
            "custom": f.get("custom", False),
            "type": (f.get("schema") or {}).get("type"),
        }
        for f in fields
        if not needle or needle in f.get("name", "").casefold()
    ]
    return {"total": len(matches), "fields": matches}


@mcp.tool()
def get_issue(
    issue_key: str,
    include_fields: list[str] | None = None,
) -> dict[str, Any]:
    """Retrieve a Jira issue by its key (e.g. APD-123).

    Args:
        issue_key: The Jira issue key, e.g. APD-42
        include_fields: Optional extra field names or ids to return, e.g.
            ["Advisor Team"]. Returned raw under a "custom_fields" key.
    """
    with _client() as client:
        r = client.get(f"{_API_BASE}/issue/{issue_key}")
        _raise(r)
        data = r.json()

        extra: dict[str, Any] = {}
        for name in include_fields or []:
            extra[name] = data["fields"].get(_resolve_field_id(client, name))

    result = {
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
    if extra:
        result["custom_fields"] = extra
    return result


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
    fields: dict[str, Any] | None = None,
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
        fields: Optional extra fields keyed by name or id, e.g.
            {"Advisor Team": "Platform"}. Plain values are coerced to the shape
            Jira expects from the field's schema; pass a dict or list to bypass that.
    """
    payload: dict[str, Any] = {
        "project": {"key": project_key},
        "summary": summary,
        "issuetype": {"name": issue_type},
    }
    adf = _resolve_description(description, description_adf)
    if adf is not None:
        payload["description"] = adf
    if priority:
        payload["priority"] = {"name": priority}
    if parent_key is not None:
        payload["parent"] = {"key": parent_key}
    if epic_link is not None:
        payload["customfield_10014"] = epic_link

    with _client() as client:
        if fields:
            payload.update(_build_fields(client, fields))
        r = client.post(f"{_API_BASE_V3}/issue", json={"fields": payload})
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
    fields: dict[str, Any] | None = None,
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
        fields: Optional extra fields keyed by name or id, e.g.
            {"Advisor Team": "Platform"}. Plain values are coerced to the shape
            Jira expects, and are validated against the field's allowed values;
            pass a dict or list to bypass that.
    """
    payload: dict[str, Any] = {}
    if summary is not None:
        payload["summary"] = summary
    adf = _resolve_description(description, description_adf)
    if adf is not None:
        payload["description"] = adf
    if priority is not None:
        payload["priority"] = {"name": priority}
    if assignee_account_id is not None:
        payload["assignee"] = {"accountId": assignee_account_id}

    if not payload and not fields:
        return {"key": issue_key, "updated": False, "reason": "No fields provided"}

    with _client() as client:
        if fields:
            payload.update(_build_fields(client, fields, _edit_meta(client, issue_key)))
        r = client.put(f"{_API_BASE_V3}/issue/{issue_key}", json={"fields": payload})
        _raise(r)

    return {"key": issue_key, "updated": True, "fields": sorted(payload)}


@mcp.tool()
def list_transitions(issue_key: str) -> dict[str, Any]:
    """List the workflow transitions currently available on an issue.

    Only transitions valid from the issue's present status are returned, so an
    empty or short list means the workflow, not the tool, is the constraint.

    Args:
        issue_key: The Jira issue key, e.g. APD-42
    """
    with _client() as client:
        r = client.get(f"{_API_BASE_V3}/issue/{issue_key}/transitions")
        _raise(r)
        data = r.json()

    return {
        "key": issue_key,
        "transitions": [
            {
                "id": t["id"],
                "name": t["name"],
                "to_status": t.get("to", {}).get("name"),
            }
            for t in data.get("transitions", [])
        ],
    }


@mcp.tool()
def transition_issue(
    issue_key: str,
    to_status: str,
    fields: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Move an issue through its workflow to a target status.

    Args:
        issue_key: The Jira issue key, e.g. APD-42
        to_status: The target status name, e.g. "Kanban.implement.active". The
            transition's own name is accepted too. Matching is case-insensitive.
        fields: Optional fields to set as part of the transition, keyed by name
            or id, for transitions whose screen requires them.
    """
    with _client() as client:
        r = client.get(
            f"{_API_BASE_V3}/issue/{issue_key}/transitions",
            params={"expand": "transitions.fields"},
        )
        _raise(r)
        available = r.json().get("transitions", [])

        wanted = to_status.casefold()
        match = next(
            (t for t in available if t.get("to", {}).get("name", "").casefold() == wanted),
            None,
        ) or next((t for t in available if t["name"].casefold() == wanted), None)

        if match is None:
            reachable = [
                f"{t.get('to', {}).get('name')} (via {t['name']})" for t in available
            ]
            raise RuntimeError(
                f"No transition from the current status of {issue_key} reaches "
                f"{to_status!r}. Available: {reachable}"
            )

        body: dict[str, Any] = {"transition": {"id": match["id"]}}
        if fields:
            body["fields"] = _build_fields(client, fields, match.get("fields") or {})

        r = client.post(f"{_API_BASE_V3}/issue/{issue_key}/transitions", json=body)
        _raise(r)

    return {
        "key": issue_key,
        "transitioned": True,
        "transition": match["name"],
        "status": match.get("to", {}).get("name"),
    }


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
        # Enhanced Jira Cloud endpoint (CHANGE-2046).
        # Use GET /search/jql to avoid payload-shape incompatibilities across tenants.
        enhanced_params = {
            "jql": jql,
            "maxResults": max_results,
            "fields": payload["fields"],
        }
        r = client.get(f"{_API_BASE_V3}/search/jql", params=enhanced_params)

        # Compatibility fallback for older endpoint behavior, including startAt support.
        # Only fall back on endpoint/method issues; keep true validation errors as 400.
        if r.status_code in (404, 405, 410):
            r = client.post(f"{_API_BASE_V3}/search", json=payload)
        if r.status_code in (404, 405, 410):
            r = client.post(f"{_API_BASE}/search", json=payload)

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
