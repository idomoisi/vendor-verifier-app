"""Batch GitHub PR creation for the Coralogix vendor pipeline.

Mirrors vendor-verifier-app/github_pr.py but applies many vendors/aliases in one branch.

Batch-only policy: the pipeline never opens a PR for a single vendor. A batch needs at
least ``MIN_BATCH_SIZE`` rows (>= 2); smaller batches stay pending for a later run.
Single-vendor PRs remain the interactive Device Labeler path only.
"""

from __future__ import annotations

import ast
import base64
import datetime
import json
import logging
import re
import time
from dataclasses import dataclass
from typing import Callable

import requests

from vendor_verifier_jira import link_pr_to_jira

logger = logging.getLogger(__name__)

GITHUB_API = "https://api.github.com"
REPO = "medigateio/medigator"
BASE_BRANCH = "staging"
DEVICE_PY_PATH = "medigator/common/domain_model/xiot/device.py"
TYPES_PY_PATH = "medigator/common/domain_model/intels/vulnerabilities/types.py"
SECRET_SCOPE = "vendor-validation-app"

# Smallest batch the pipeline is allowed to open a PR for. A batch of one is a
# single-vendor PR, which this pipeline must never produce.
MIN_BATCH_SIZE = 2


@dataclass(frozen=True)
class BatchPrRow:
    vendor_name_raw: str
    jira_ticket: str
    status: str
    verdict: str | None
    confidence_score: str | None
    official_name: str | None
    enum_name: str | None
    duplicate_of: str | None
    should_add_alias: bool
    website: str | None
    hardware_evidence: str | None
    supported_protocols: str | None


def _get_secret(get_secret: Callable[[str, str], str], key: str) -> str:
    return get_secret(SECRET_SCOPE, key)


def _resolve_github_auth(get_secret: Callable[[str, str], str]) -> tuple[str, str]:
    """Return (token, mode)."""
    try:
        import jwt as pyjwt

        app_id = _get_secret(get_secret, "github_app_id").strip()
        private_key = _get_secret(get_secret, "github_app_private_key")
        installation_id = _get_secret(get_secret, "github_app_installation_id").strip()
        if app_id and private_key and installation_id:
            now = int(time.time())
            app_jwt = pyjwt.encode(
                {"iat": now - 60, "exp": now + 600, "iss": str(app_id)},
                private_key,
                algorithm="RS256",
            )
            resp = requests.post(
                f"{GITHUB_API}/app/installations/{installation_id}/access_tokens",
                headers={
                    "Authorization": f"Bearer {app_jwt}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                },
                timeout=15,
            )
            if resp.status_code == 201:
                token = resp.json().get("token", "")
                if token:
                    return token, "github-app"
    except Exception:
        logger.exception("GitHub App auth failed")

    pat = _get_secret(get_secret, "github_token")
    if pat:
        return pat, "secret-pat"
    return "", "none"


def _gh_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }


def _get_staging_sha(token: str) -> str:
    resp = requests.get(
        f"{GITHUB_API}/repos/{REPO}/git/ref/heads/{BASE_BRANCH}",
        headers=_gh_headers(token),
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["object"]["sha"]


def _create_branch(token: str, branch_name: str, sha: str) -> None:
    resp = requests.post(
        f"{GITHUB_API}/repos/{REPO}/git/refs",
        headers=_gh_headers(token),
        json={"ref": f"refs/heads/{branch_name}", "sha": sha},
        timeout=15,
    )
    if resp.status_code not in (201, 422):
        resp.raise_for_status()


def _get_file(token: str, path: str) -> tuple[str, str]:
    resp = requests.get(
        f"{GITHUB_API}/repos/{REPO}/contents/{path}",
        headers=_gh_headers(token),
        params={"ref": BASE_BRANCH},
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    content = base64.b64decode(data["content"]).decode()
    return content, data["sha"]


def _push_file(
    token: str, path: str, content: str, sha: str, branch: str, message: str
) -> None:
    resp = requests.put(
        f"{GITHUB_API}/repos/{REPO}/contents/{path}",
        headers=_gh_headers(token),
        json={
            "message": message,
            "content": base64.b64encode(content.encode()).decode(),
            "sha": sha,
            "branch": branch,
        },
        timeout=30,
    )
    resp.raise_for_status()


def _open_pr(token: str, title: str, body: str, head: str) -> str:
    resp = requests.post(
        f"{GITHUB_API}/repos/{REPO}/pulls",
        headers=_gh_headers(token),
        json={"title": title, "body": body, "head": head, "base": BASE_BRANCH},
        timeout=15,
    )
    resp.raise_for_status()
    return resp.json()["html_url"]


def _edit_device_py(content: str, enum_name: str, display_name: str) -> str:
    anchor = "\n\n    # Vendors from manuf file #"
    new_line = f'    {enum_name} = "{display_name}"'
    if f'{enum_name} = "{display_name}"' in content:
        raise ValueError(f"{enum_name} already exists in device.py")
    if anchor not in content:
        raise ValueError("Could not find insertion anchor in device.py")
    return content.replace(anchor, f"\n{new_line}{anchor}", 1)


def _edit_types_py(content: str, enum_name: str, display_name: str) -> str:
    enum_line = f'    {enum_name} = "{display_name}"\n'
    set_line = f"    VulnerabilityRelevanceSource.{enum_name},\n"
    if f"    {enum_name} = " in content:
        raise ValueError(f"{enum_name} already exists in types.py")
    enum_anchor = "\n\n    def get_description("
    if enum_anchor not in content:
        raise ValueError("Could not find get_description anchor in types.py")
    content = content.replace(enum_anchor, "\n" + enum_line + "\n    def get_description(", 1)
    set_anchor = "}\n\n\nVULNERABILITY_SOURCE_STR_TO_TYPE"
    if set_anchor not in content:
        raise ValueError("Could not find manufacturer_sources closing brace in types.py")
    return content.replace(set_anchor, set_line + set_anchor, 1)


def _quote_py_string(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _find_matching_close(content: str, open_idx: int) -> int:
    """Index of the bracket closing the one at open_idx, skipping strings and comments."""
    closers = {"(": ")", "{": "}", "[": "]"}
    stack: list[str] = []
    i, n = open_idx, len(content)
    while i < n:
        ch = content[i]
        if ch == "#":
            newline = content.find("\n", i)
            i = n if newline == -1 else newline
            continue
        if ch in "\"'":
            i += 1
            while i < n and content[i] != ch:
                i += 2 if content[i] == "\\" else 1
            i += 1
            continue
        if ch in closers:
            stack.append(closers[ch])
        elif ch in ")}]":
            if not stack or stack.pop() != ch:
                raise ValueError("Unbalanced brackets in device.py")
            if not stack:
                return i
        i += 1
    raise ValueError("Unbalanced brackets in device.py")


def _vendor_aliases_span(content: str) -> tuple[int, int]:
    """(open, close) indexes of the VENDOR_ALIASES dict braces."""
    match = re.search(r"^VENDOR_ALIASES\b[^\n=]*=\s*\{", content, re.MULTILINE)
    if not match:
        raise ValueError("Could not find VENDOR_ALIASES in device.py")
    open_idx = match.end() - 1
    return open_idx, _find_matching_close(content, open_idx)


def _vendor_alias_entries(content: str) -> list[tuple[str, ast.expr]]:
    for node in ast.parse(content).body:
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        if any(isinstance(t, ast.Name) and t.id == "VENDOR_ALIASES" for t in targets) and isinstance(
            node.value, ast.Dict
        ):
            return [
                (ast.unparse(key), value)
                for key, value in zip(node.value.keys, node.value.values)
                if key is not None
            ]
    raise ValueError("Could not find VENDOR_ALIASES in device.py")


def _verify_alias_edit(before: str, after: str, existing_enum: str, alias_name: str) -> None:
    """Fail unless alias_name is now in Vendor.existing_enum's tuple and nothing else changed."""
    target_key = f"Vendor.{existing_enum}"
    try:
        before_entries = _vendor_alias_entries(before)
        after_entries = _vendor_alias_entries(after)
    except SyntaxError as exc:
        raise ValueError(f"Alias edit produced invalid Python: {exc}") from exc

    def others(entries: list[tuple[str, ast.expr]]) -> list[tuple[str, str]]:
        return [(key, ast.dump(value)) for key, value in entries if key != target_key]

    def target_values(entries: list[tuple[str, ast.expr]]) -> list[list[str]]:
        return [list(ast.literal_eval(value)) for key, value in entries if key == target_key]

    if others(before_entries) != others(after_entries):
        raise ValueError(
            f'Alias edit for "{alias_name}" changed a VENDOR_ALIASES entry other than {target_key}'
        )
    before_target = target_values(before_entries)
    expected = [before_target[0] + [alias_name]] if before_target else [[alias_name]]
    if target_values(after_entries) != expected:
        raise ValueError(f'Alias "{alias_name}" did not land in the {target_key} tuple')


def _edit_device_py_alias(content: str, existing_enum: str, alias_name: str) -> str:
    """Add alias_name to the VENDOR_ALIASES tuple of Vendor.existing_enum in device.py.

    The entry is located inside the VENDOR_ALIASES dict and its tuple is found by
    bracket matching, so single-line and multi-line tuples both work. The result is
    re-parsed to confirm the alias landed on the target and no other entry changed.
    """
    if f'"{alias_name}"' in content:
        return content

    quoted = _quote_py_string(alias_name)
    dict_open, dict_close = _vendor_aliases_span(content)
    key_matches = list(
        re.finditer(
            rf"^([ \t]*)Vendor\.{re.escape(existing_enum)}[ \t]*:[ \t]*\(",
            content[dict_open:dict_close],
            re.MULTILINE,
        )
    )
    if len(key_matches) > 1:
        raise ValueError(f"Vendor.{existing_enum} appears more than once in VENDOR_ALIASES")

    if not key_matches:
        line_start = content.rfind("\n", 0, dict_close) + 1
        new_entry = f"    Vendor.{existing_enum}: (\n        {quoted},\n    ),\n"
        if content[line_start:dict_close].strip():
            edited = content[:dict_close] + "\n" + new_entry + content[dict_close:]
        else:
            edited = content[:line_start] + new_entry + content[line_start:]
        _verify_alias_edit(content, edited, existing_enum, alias_name)
        return edited

    match = key_matches[0]
    key_indent = match.group(1)
    tuple_open = dict_open + match.end() - 1
    tuple_close = _find_matching_close(content, tuple_open)
    inner = content[tuple_open + 1 : tuple_close]

    close_line_start = content.rfind("\n", 0, tuple_close) + 1
    closes_on_own_line = "\n" in inner and not content[close_line_start:tuple_close].strip()

    if closes_on_own_line:
        body = inner.rstrip()
        item_indent = key_indent + "    "
        for line in reversed(body.splitlines()):
            if line.strip() and not line.strip().startswith("#"):
                item_indent = line[: len(line) - len(line.lstrip())]
                break
        if body.strip() and not body.endswith((",", "(")):
            body += ","
        edited = (
            content[: tuple_open + 1] + body + f"\n{item_indent}{quoted},\n"
            + content[close_line_start:]
        )
    else:
        text = inner.strip().rstrip(",").rstrip()
        edited = (
            content[: tuple_open + 1] + (f"{text}, {quoted}" if text else quoted)
            + content[tuple_close:]
        )
        line_start = content.rfind("\n", 0, tuple_open) + 1
        line_end = edited.find("\n", tuple_open)
        if len(edited[line_start : line_end if line_end != -1 else None]) > 88:
            try:
                existing = list(ast.literal_eval(content[tuple_open : tuple_close + 1]))
            except (ValueError, SyntaxError):
                existing = None
            if existing is not None and all(isinstance(item, str) for item in existing):
                item_indent = key_indent + "    "
                items = "".join(f"{item_indent}{_quote_py_string(s)},\n" for s in [*existing, alias_name])
                edited = (
                    content[: tuple_open + 1] + "\n" + items + key_indent
                    + content[tuple_close:]
                )

    _verify_alias_edit(content, edited, existing_enum, alias_name)
    return edited


def resolve_vendor_enum_key(device_py: str, canonical_display: str) -> str | None:
    pattern = re.compile(
        rf'^\s+(\w+)\s*=\s*"{re.escape(canonical_display)}"',
        re.MULTILINE,
    )
    match = pattern.search(device_py)
    return match.group(1) if match else None


def _distinct_tickets(rows: list[BatchPrRow]) -> list[str]:
    """Batch tickets in row order, de-duplicated (all rows of one run share a ticket)."""
    seen: list[str] = []
    for row in rows:
        if row.jira_ticket and row.jira_ticket not in seen:
            seen.append(row.jira_ticket)
    return seen


def _build_batch_pr_body(rows: list[BatchPrRow], pr_mode: str, run_id: str) -> str:
    tickets = _distinct_tickets(rows)
    ticket_links = ", ".join(
        f"[{key}](https://team82.atlassian.net/browse/{key})" for key in tickets
    )
    lines = [
        f"## Vendor Verifier batch PR (`{pr_mode}`)",
        "",
        f"**Run ID:** `{run_id}`",
        f"**Batch ticket(s):** {ticket_links or 'N/A'}",
        f"**Changes:** {len(rows)} vendor lead(s)",
        "",
        "| Jira | Case | Raw log string | Official / target |",
        "|------|------|----------------|-------------------|",
    ]
    for row in rows:
        if row.status == "DUPLICATE":
            case = "alias"
            target = row.duplicate_of or "?"
        else:
            case = "new vendor"
            if row.should_add_alias:
                case = "new vendor + alias"
            target = row.official_name or row.vendor_name_raw
        lines.append(
            f"| [{row.jira_ticket}](https://team82.atlassian.net/browse/{row.jira_ticket}) "
            f"| {case} | `{row.vendor_name_raw}` | {target} |"
        )
    lines += ["", "*Created automatically by Vendor Verifier Coralogix pipeline*"]
    return "\n".join(lines)


def apply_batch_edits(device_content: str, types_content: str, rows: list[BatchPrRow]) -> tuple[str, str]:
    new_rows = [r for r in rows if r.status == "COMPLETED"]
    alias_rows = [r for r in rows if r.status == "DUPLICATE" and r.should_add_alias]

    for row in new_rows:
        enum_name = row.enum_name or ""
        official = row.official_name or row.vendor_name_raw
        if not enum_name:
            raise ValueError(f"Missing enum_name for new vendor row {row.vendor_name_raw!r}")
        device_content = _edit_device_py(device_content, enum_name, official)
        types_content = _edit_types_py(types_content, enum_name, official)
        if row.should_add_alias and row.vendor_name_raw.strip() != official.strip():
            device_content = _edit_device_py_alias(device_content, enum_name, row.vendor_name_raw)

    for row in alias_rows:
        canonical = row.duplicate_of or row.official_name or ""
        enum_key = resolve_vendor_enum_key(device_content, canonical)
        if not enum_key:
            raise ValueError(
                f"Could not resolve enum key for alias target {canonical!r} "
                f"(raw={row.vendor_name_raw!r})"
            )
        device_content = _edit_device_py_alias(device_content, enum_key, row.vendor_name_raw)

    return device_content, types_content


def create_batch_pr(
    rows: list[BatchPrRow],
    *,
    pr_mode: str,
    run_id: str,
    get_secret: Callable[[str, str], str],
    link_jira: bool = True,
    min_batch_size: int = MIN_BATCH_SIZE,
) -> str | None:
    if not rows:
        return None
    if min_batch_size < MIN_BATCH_SIZE:
        raise ValueError(
            f"min_batch_size={min_batch_size} is below the batch-only floor {MIN_BATCH_SIZE}"
        )
    if len(rows) < min_batch_size:
        raise ValueError(
            f"Refusing to open a PR for {len(rows)} row(s): the pipeline is batch-only "
            f"(min_batch_size={min_batch_size}). Single-vendor PRs go through Device Labeler."
        )

    token, auth_mode = _resolve_github_auth(get_secret)
    if not token:
        raise RuntimeError("GitHub auth failed — no token available")

    date_suffix = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%d")
    tickets = _distinct_tickets(rows)
    if not tickets:
        raise ValueError("Batch rows carry no Jira ticket — run CREATE_TICKETS first")
    lead_ticket = tickets[0]
    branch_name = f"{lead_ticket}-wip/vendor-verifier/batch-{date_suffix}"
    commit_message = f"{lead_ticket}: [Vendor Verifier] Batch {pr_mode} — {len(rows)} changes"
    pr_title = f"{lead_ticket}: [Vendor Verifier] Batch PR ({pr_mode}) — {len(rows)} changes"

    staging_sha = _get_staging_sha(token)
    _create_branch(token, branch_name, staging_sha)

    device_content, device_sha = _get_file(token, DEVICE_PY_PATH)
    types_content, types_sha = _get_file(token, TYPES_PY_PATH)
    device_content, types_content = apply_batch_edits(device_content, types_content, rows)

    _push_file(token, DEVICE_PY_PATH, device_content, device_sha, branch_name, commit_message)
    _push_file(token, TYPES_PY_PATH, types_content, types_sha, branch_name, commit_message)

    pr_url = _open_pr(
        token,
        pr_title,
        _build_batch_pr_body(rows, pr_mode, run_id),
        branch_name,
    )
    if auth_mode != "github-app":
        logger.warning("Batch PR created with auth mode=%s", auth_mode)

    if link_jira:
        email = get_secret(SECRET_SCOPE, "jira_email")
        jira_token = get_secret(SECRET_SCOPE, "jira_api_token")
        if email and jira_token:
            for ticket in tickets:
                try:
                    link_pr_to_jira(ticket, pr_url, email=email, token=jira_token)
                except Exception:
                    logger.exception("Failed linking PR to %s", ticket)

    return pr_url


def _esc_sql(value: str) -> str:
    return str(value or "").replace("\\", "\\\\").replace("'", "\\'")


def create_batch_pr_from_spark(
    spark,
    candidates_table: str,
    run_id: str,
    pr_mode: str,
    *,
    auto_pr_confidences: set[str],
    get_secret: Callable[[str, str], str],
    min_batch_size: int = MIN_BATCH_SIZE,
) -> str | None:
    """Query qualifying Delta rows, open one batch PR, write pr_url + pr_batch_id.

    Returns None when fewer than ``min_batch_size`` rows qualify — those rows keep an
    empty ``pr_url`` and roll into the next run's batch.
    """
    conf_list = ", ".join(f"'{c}'" for c in sorted(auto_pr_confidences))
    pending = spark.sql(
        f"""
        SELECT
            vendor_name_raw, jira_ticket, status, verdict, confidence_score,
            official_name, enum_name, duplicate_of, should_add_alias,
            website, hardware_evidence, supported_protocols
        FROM {candidates_table}
        WHERE jira_ticket IS NOT NULL
          AND (pr_url IS NULL OR TRIM(pr_url) = '')
          AND (
                (status = 'COMPLETED' AND verdict = 'LEGIT'
                 AND confidence_score IN ({conf_list})
                 AND COALESCE(distinct_companies_found, 1) = 1
                 AND (is_original_manufacturer IS NULL OR is_original_manufacturer = true))
             OR (status = 'DUPLICATE' AND should_add_alias = true)
          )
        ORDER BY orgs_count DESC NULLS LAST, vendor_name_raw
        """
    ).collect()

    if not pending:
        print("  No rows qualify for batch PR.")
        return None

    if len(pending) < min_batch_size:
        print(
            f"  Held back: {len(pending)} row(s) qualify but the pipeline is batch-only "
            f"(min_batch_size={min_batch_size}). They stay pending for the next run."
        )
        return None

    rows = [
        BatchPrRow(
            vendor_name_raw=r.vendor_name_raw,
            jira_ticket=r.jira_ticket,
            status=r.status,
            verdict=r.verdict,
            confidence_score=r.confidence_score,
            official_name=r.official_name,
            enum_name=r.enum_name,
            duplicate_of=r.duplicate_of,
            should_add_alias=bool(r.should_add_alias),
            website=r.website,
            hardware_evidence=r.hardware_evidence,
            supported_protocols=r.supported_protocols,
        )
        for r in pending
    ]
    print(f"  Opening batch PR for {len(rows)} row(s)...")
    pr_url = create_batch_pr(
        rows,
        pr_mode=pr_mode,
        run_id=run_id,
        get_secret=get_secret,
        min_batch_size=min_batch_size,
    )
    if not pr_url:
        return None

    tickets_sql = ", ".join(f"'{_esc_sql(r.vendor_name_raw)}'" for r in rows)
    spark.sql(
        f"""
        UPDATE {candidates_table}
        SET pr_url = '{_esc_sql(pr_url)}',
            pr_batch_id = '{_esc_sql(run_id)}',
            last_seen = current_timestamp()
        WHERE vendor_name_raw IN ({tickets_sql})
        """
    )
    print(f"  Batch PR: {pr_url}")
    return pr_url
