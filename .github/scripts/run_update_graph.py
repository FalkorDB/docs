"""Send the docs diff to GraphRAG-UI and wait for the graph update to finish.

Invoked from .github/workflows/update-graph.yml after a push to main.

An update is not request-shaped: ingesting a large diff takes minutes to
hours, and the platform in front of GraphRAG-UI closes a held-open request
long before that (CI saw ``502`` after about 65 seconds). So this starts the
run with ``?wait=false``, which answers ``202`` with a job id, and polls
``/api/admin/update-graph/jobs/{job_id}`` until the job is complete or failed.

The diff is computed from the commit the live graph actually holds
(``last_ingested_sha`` from ``/api/admin/update-graph/state``), not from the
push event's ``before``. When a run fails, ``before`` moves on anyway and the
files that run carried are never sent again; diffing from what landed picks
them up on the next push.

Env:
  GRAPHRAG_UI_URL      base URL, e.g. https://graphrag.falkordb.com
  UPDATE_GRAPH_TOKEN   shared-secret bearer token
  GRAPH_ID             graph to update (default docs_benchmark)
  BEFORE_SHA           the push event's ``before`` (fallback diff base)
  HEAD_SHA             the pushed commit
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import build_diff_payload as bdp

# How often to ask for the job's status.
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "30"))
# One deadline for the whole run, busy waits and polling together. A 190-file
# diff once took 2h23m. Keep this below the workflow's timeout-minutes (270),
# so the script reports a timeout itself instead of Actions killing it.
TOTAL_SECONDS = int(os.environ.get("TOTAL_SECONDS", str(255 * 60)))
# A 409 means another update for this graph holds the lease. Its result moves
# the base this diff should start from, so wait, then rebuild the diff.
BUSY_RETRY_SECONDS = int(os.environ.get("BUSY_RETRY_SECONDS", "60"))
# The job statuses the server ends a run with; anything else is still going.
TERMINAL_STATUSES = ("complete", "failed")
# Polls that fail at the network or the proxy (a 502 while the server is busy)
# are retried; this many in a row means the server is really gone.
MAX_POLL_ERRORS = int(os.environ.get("MAX_POLL_ERRORS", "10"))
# Reads of the published commit get the same patience before the run gives up.
STATE_ATTEMPTS = int(os.environ.get("STATE_ATTEMPTS", "5"))
REQUEST_TIMEOUT = 120


class HttpResult:
    def __init__(self, status: int, body: dict | None, text: str) -> None:
        self.status = status
        self.body = body or {}
        self.text = text


def _request(method: str, path: str, payload: dict | None = None) -> HttpResult:
    """One HTTP call to GraphRAG-UI. Network failures come back as status 0."""
    url = os.environ["GRAPHRAG_UI_URL"].rstrip("/") + path
    data = json.dumps(payload).encode() if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", f"Bearer {os.environ['UPDATE_GRAPH_TOKEN']}")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=REQUEST_TIMEOUT) as resp:
            status, raw = resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        status, raw = exc.code, exc.read().decode("utf-8", "replace")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return HttpResult(0, None, f"{type(exc).__name__}: {exc}")
    try:
        body = json.loads(raw) if raw else None
    except json.JSONDecodeError:
        body = None
    return HttpResult(status, body if isinstance(body, dict) else None, raw[:500])


def _commit_exists(sha: str) -> bool:
    """True when ``sha`` names a commit this clone has."""
    return subprocess.run(
        ["git", "cat-file", "-e", f"{sha}^{{commit}}"], capture_output=True,
    ).returncode == 0


def _is_ancestor(sha: str, head: str) -> bool:
    return subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, head], capture_output=True,
    ).returncode == 0


class StateUnreadable(Exception):
    """The published commit could not be read, so no safe diff base is known."""


class DeadlinePassed(Exception):
    """The run's overall deadline passed before it could finish."""


def _read_state(graph_id: str, deadline: float) -> HttpResult:
    """GET the publish state, retrying network and server errors."""
    q = urllib.parse.urlencode({"graph_id": graph_id})
    for attempt in range(1, STATE_ATTEMPTS + 1):
        if time.monotonic() >= deadline:
            raise DeadlinePassed("the deadline passed while reading the published commit")
        state = _request("GET", f"/api/admin/update-graph/state?{q}")
        if state.status and state.status < 500:
            return state
        print(f"::warning::Reading the published commit failed "
              f"(HTTP {state.status or 'error'}, attempt {attempt}/{STATE_ATTEMPTS})")
        if attempt < STATE_ATTEMPTS:
            time.sleep(POLL_SECONDS)
    return state


def choose_base(graph_id: str, before: str, head: str, deadline: float) -> str:
    """The commit the live graph holds, else the push event's ``before``.

    ``before`` is only safe when the server says, explicitly, that nothing was
    published by commit yet (``last_ingested_sha: null``). After a failed run
    ``before`` is ahead of what the graph holds, so guessing it would leave that
    run's files out, and a successful publish would then move the checkpoint
    past them for good. Anything that does not establish the published commit
    (an error, a malformed body, a commit this clone does not have) fails the
    run instead.
    """
    state = _read_state(graph_id, deadline)
    if state.status != 200:
        raise StateUnreadable(
            f"could not read the published commit (HTTP {state.status or 'error'}): "
            f"{state.text}"
        )
    if "last_ingested_sha" not in state.body:
        raise StateUnreadable(f"the state response has no last_ingested_sha: {state.text}")
    published = state.body["last_ingested_sha"]
    if published is None:
        return before
    if not isinstance(published, str) or not published.strip():
        raise StateUnreadable(f"the state response has an invalid last_ingested_sha: "
                              f"{published!r}")
    if not _commit_exists(published):
        raise StateUnreadable(
            f"the graph holds commit {published[:12]}, which is not in this repository's "
            f"history (was main rewritten?); the graph needs a manual resync"
        )
    # A published commit off main's history (main was rewritten but the old
    # commit is still reachable) is still the right base: the diff from it to
    # head is exactly what the graph lacks.
    if not _is_ancestor(published, head):
        print(f"::warning::Published commit {published[:12]} is not an ancestor of "
              f"{head[:12]}; diffing from it anyway")
    if published != before:
        print(f"::notice::Diffing from the published commit {published[:12]} "
              f"instead of the push's before {before[:12]}")
    return published


def build_payload(graph_id: str, base: str, head: str) -> dict | None:
    """The request body for this diff, or None when no .mdx file changed."""
    if set(base) == {"0"}:
        base = bdp.EMPTY_TREE_SHA
    diff = bdp._git_diff_name_status(base, head)
    added, modified, deleted = bdp._collect_md_changes(diff, head)
    if not (added or modified or deleted):
        return None
    print(f"::notice::Diff {base[:12]}..{head[:12]}: "
          f"+{len(added)} ~{len(modified)} -{len(deleted)} files")
    return {
        "graph_id": graph_id,
        "head_sha": head,
        "files": {"added": added, "modified": modified, "deleted": deleted},
    }


def wait_for_job(job_id: str, deadline: float) -> dict | None:
    """Poll the job until it completes or fails. None when it never finished."""
    errors, phase = 0, None
    while time.monotonic() < deadline:
        r = _request("GET", f"/api/admin/update-graph/jobs/{urllib.parse.quote(job_id)}")
        if r.status == 200:
            errors = 0
            if r.body.get("phase") != phase:
                phase = r.body.get("phase")
                print(f"Job {job_id}: {r.body.get('status')} ({phase})", flush=True)
            if r.body.get("status") in TERMINAL_STATUSES:
                return r.body
        elif r.status == 404:
            print(f"::error::Job {job_id} is unknown to the server: {r.text}")
            return None
        else:
            errors += 1
            print(f"::warning::Polling job {job_id} failed "
                  f"(HTTP {r.status or 'error'}, {errors}/{MAX_POLL_ERRORS}): {r.text}")
            if errors >= MAX_POLL_ERRORS:
                return None
        time.sleep(POLL_SECONDS)
    print(f"::error::Job {job_id} had not finished when the run's "
          f"{TOTAL_SECONDS}s deadline passed; it may still publish on the server")
    return None


def report(result: dict | None) -> int:
    """Print a run's outcome; 0 only for a successful publish."""
    if not result or not result.get("success"):
        print(f"::error::The graph update did not publish: {json.dumps(result)}")
        return 1
    print(f"::notice::Published {result.get('promoted_graph')}: "
          f"+{result.get('added_count', 0)} ~{result.get('modified_count', 0)} "
          f"-{result.get('deleted_count', 0)}")
    for key in ("missing_documents", "unresolved_documents", "unverified_markers"):
        if result.get(key):
            print(f"::warning::{key}: {', '.join(result[key])}")
    if result.get("sha_withheld"):
        print("::warning::The published commit was withheld; the next push re-sends "
              "the unresolved documents")
    return 0


def main() -> int:
    graph_id = os.environ.get("GRAPH_ID", "docs_benchmark")
    before, head = os.environ["BEFORE_SHA"], os.environ["HEAD_SHA"]
    deadline = time.monotonic() + TOTAL_SECONDS

    while True:
        try:
            base = choose_base(graph_id, before, head, deadline)
        except (StateUnreadable, DeadlinePassed) as exc:
            print(f"::error::{exc}")
            return 1
        payload = build_payload(graph_id, base, head)
        if payload is None:
            print("::notice::No .mdx changes since the published commit; nothing to do.")
            return 0

        if time.monotonic() >= deadline:
            print("::error::The run's deadline passed before the update could be sent")
            return 1
        r = _request("POST", "/api/admin/update-graph?wait=false", payload)
        if r.status == 200:  # replayed: this exact diff was already published
            return report(r.body)
        if r.status == 202:
            job_id = r.body["job_id"]
            print(f"Started job {job_id}" + (" (attached to a run in flight)"
                                             if r.body.get("attached") else ""))
            job = wait_for_job(job_id, deadline)
            if job is None:
                return 1
            if job.get("status") == "failed":
                print(f"::error::Job {job_id} failed in phase {job.get('phase')}: "
                      f"{job.get('error')}")
                return 1
            return report(job.get("result"))
        if r.status == 409 and time.monotonic() + BUSY_RETRY_SECONDS < deadline:
            print(f"::notice::Another update holds the graph; retrying in "
                  f"{BUSY_RETRY_SECONDS}s. {r.body.get('detail', '')}")
            time.sleep(BUSY_RETRY_SECONDS)
            continue
        print(f"::error::update-graph answered HTTP {r.status or 'error'}: {r.text}")
        return 1


if __name__ == "__main__":
    sys.exit(main())
