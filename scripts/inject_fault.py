"""Create and push controlled Jenkins fault-injection branches.

The faults are listed in ``scripts/fault_catalog.py``. The branch is named ``change/<random>``, the commit carries an
ordinary message and only the faulted file, and which fault it was is written to ``results/fault_manifest.jsonl`` on
this machine, so the agents under evaluation cannot read the answer.

Usage:
    python scripts/inject_fault.py list
    python scripts/inject_fault.py tc03_dependency_regression
    python scripts/inject_fault.py revert change/<id>
    python scripts/inject_fault.py trigger change/<id>
"""

from __future__ import annotations

import argparse
import json
import logging
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from typing import NamedTuple
from urllib.parse import quote
from uuid import uuid4

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.fault_catalog import FAULTS  # noqa: E402


LOGGER = logging.getLogger("inject_fault")
REPO_ROOT = Path(__file__).resolve().parents[1]
TARGET_APP = Path("target_app")
SCENARIOS_DIR = Path("scenarios")
SUPPORTED_SCENARIOS = tuple(FAULTS)
BRANCH_PREFIXES = ("change/", "fault/")  # fault/ is what earlier runs pushed
COAUTHOR_TRAILER = "Co-authored-by: Copilot <223556219+Copilot@users.noreply.github.com>"


class FaultInfo(NamedTuple):
    file: str
    line: int
    expected_failure_type: str


class GitCommandError(RuntimeError):
    """A Git command failed without exposing its captured output."""


def _git(repo: Path, *args: str, check: bool = True) -> str:
    try:
        result = subprocess.run(
            ["git", "-C", str(repo), *args],
            check=False,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise GitCommandError(f"could not run git {args[0]}") from error
    if check and result.returncode != 0:
        raise GitCommandError(
            f"git {args[0]} failed with exit code {result.returncode}"
        )
    return result.stdout.strip()


def _validate_repository(repo: Path, *, allow_main: bool = False) -> str:
    root = Path(_git(repo, "rev-parse", "--show-toplevel")).resolve()
    if root != repo.resolve():
        raise RuntimeError("script must run from the root of its Git repository")
    branch = _git(repo, "branch", "--show-current")
    if not branch:
        raise RuntimeError("refusing to run from detached HEAD; check out a branch first")
    if branch == "main" and not allow_main:
        raise RuntimeError("refusing to run on main")
    return branch


def _require_clean_tree(repo: Path) -> None:
    if _git(repo, "status", "--porcelain", "--untracked-files=all"):
        raise RuntimeError("working tree must be clean before fault injection")


def _read_lines(path: Path) -> list[str]:
    return path.read_bytes().decode("utf-8").splitlines(keepends=True)


def _write_lines(path: Path, lines: list[str]) -> None:
    path.write_bytes("".join(lines).encode("utf-8"))


def _line_number(lines: list[str], expression: str) -> int:
    matches = [
        index + 1 for index, line in enumerate(lines)
        if re.search(expression, line)
    ]
    if len(matches) != 1:
        raise RuntimeError(
            f"expected exactly one changed line matching {expression!r}; found {len(matches)}"
        )
    return matches[0]


def _replace_idempotently(path: Path, original: str, faulted: str) -> int:
    lines = _read_lines(path)
    original_indexes = [i for i, line in enumerate(lines) if line.strip() == original]
    faulted_indexes = [i for i, line in enumerate(lines) if line.strip() == faulted]
    if len(faulted_indexes) == 1 and not original_indexes:
        return faulted_indexes[0] + 1
    if len(original_indexes) != 1 or faulted_indexes:
        raise RuntimeError(f"expected one clean, known source line in {path}")
    index = original_indexes[0]
    lines[index] = lines[index].replace(original, faulted, 1)
    _write_lines(path, lines)
    return index + 1


def apply_fault(repo: Path, scenario: str) -> FaultInfo:
    """Apply one catalogued fault, returning its ground-truth location. Applying it twice changes nothing."""
    if scenario not in SUPPORTED_SCENARIOS:
        raise ValueError(f"unsupported scenario: {scenario}")
    fault = FAULTS[scenario]
    relative_file = TARGET_APP / fault.file
    path = repo / relative_file
    raw = path.read_bytes().decode("utf-8")
    newline = "\r\n" if "\r\n" in raw else "\n"
    old, new = (text.replace("\n", newline) for text in (fault.old, fault.new))

    if not old:  # append
        marker = new.strip().splitlines()[-1]
        if marker not in raw:
            raw = raw.rstrip("\r\n") + newline + new
        offset = raw.index(marker)
    # new may be part of old (a truncated line), so its presence alone does not mean the fault is applied
    elif new and new in raw and (old in new or old not in raw):
        offset = raw.index(new)
    else:
        found = raw.count(old)
        if found != 1:
            # a removed line that is already gone counts as applied
            if not new and found == 0:
                return FaultInfo(relative_file.as_posix(), 1, fault.expected)
            raise RuntimeError(f"expected exactly one {fault.old!r} in {path}, found {found}")
        offset = raw.index(old)
        raw = raw.replace(old, new, 1)
    path.write_bytes(raw.encode("utf-8"))
    line = raw[:offset].count("\n") + 1
    return FaultInfo(relative_file.as_posix(), line, fault.expected)


def manifest_path(repo: Path) -> Path:
    """The answer key, in the main checkout even when injecting from a throwaway worktree. Never committed."""
    common = Path(_git(repo, "rev-parse", "--git-common-dir"))
    common = common if common.is_absolute() else repo / common
    return common.resolve().parent / "results" / "fault_manifest.jsonl"


def record_fault(repo: Path, branch: str, scenario: str, info: FaultInfo) -> Path:
    path = manifest_path(repo)
    path.parent.mkdir(parents=True, exist_ok=True)
    entry = {
        "branch": branch,
        "scenario": scenario,
        "file": info.file,
        "line": info.line,
        "expected_failure_type": info.expected_failure_type,
    }
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(entry, sort_keys=True) + "\n")
    return path


def _fault_branch_exists(repo: Path, branch: str) -> bool:
    local = _git(repo, "show-ref", "--verify", f"refs/heads/{branch}", check=False)
    if local:
        return True
    remote = _git(
        repo,
        "ls-remote",
        "--exit-code",
        "--heads",
        "origin",
        f"refs/heads/{branch}",
        check=False,
    )
    return bool(remote)


def create_fault_branch(repo: Path, scenario: str) -> str:
    if scenario not in SUPPORTED_SCENARIOS:
        raise ValueError(f"unsupported scenario: {scenario}")
    _validate_repository(repo)
    _require_clean_tree(repo)

    branch = f"change/{uuid4().hex[:12]}"
    if _fault_branch_exists(repo, branch):
        raise RuntimeError(f"branch already exists: {branch}")

    _git(repo, "switch", "-c", branch)
    info = apply_fault(repo, scenario)
    _git(repo, "add", "--", info.file)
    _git(
        repo,
        "commit",
        "-m",
        FAULTS[scenario].message,
        "-m",
        COAUTHOR_TRAILER,
    )
    _git(repo, "push", "--set-upstream", "origin", branch)

    jenkins_url = os.getenv("JENKINS_URL", "http://localhost:8080").rstrip("/")
    build_url = (
        f"{jenkins_url}/job/target-app/job/{quote(branch, safe='')}/"
    )
    LOGGER.info("Injected %s into %s:%d", scenario, info.file, info.line)
    LOGGER.info("Answer key: %s", record_fault(repo, branch, scenario, info))
    LOGGER.info("Jenkins build URL: %s", build_url)
    LOGGER.info("Pushed branch: %s", branch)
    return branch


def _multibranch_build_url(jenkins_url: str, branch: str, job_token: str | None = None) -> str:
    """Jenkins multibranch jobs are triggered at /job/target-app/job/<branch>/build."""
    encoded_branch = quote(branch, safe="").replace("%2F", "%252F")
    trigger_url = f"{jenkins_url.rstrip('/')}/job/target-app/job/{encoded_branch}/build"
    if job_token:
        trigger_url = f"{trigger_url}?token={quote(job_token, safe='')}"
    return trigger_url


def _parameterized_url(trigger_url: str) -> str:
    """The same job's ``/buildWithParameters`` (every parameter takes its default), keeping any ``?token=``.

    ``target_app/Jenkinsfile`` declares parameters (INCIDENT_ID, REMEDIATION_ATTEMPT), and Jenkins refuses a plain
    ``/build`` on a parameterized job with ``400 Nothing is submitted``.
    """
    path, _, query = trigger_url.partition("?")
    if path.endswith("/build"):
        path = path[: -len("/build")] + "/buildWithParameters"
    return f"{path}?{query}" if query else path


def trigger_multibranch_build(
    branch: str,
    *,
    runs: int = 8,
    jenkins_url: str | None = None,
    username: str | None = None,
    api_token: str | None = None,
    job_token: str | None = None,
    spacing_seconds: float = 7.0,
) -> list[str]:
    """Trigger ~8 builds of the multibranch job via the Jenkins HTTP POST API.

    Authentication uses ``JENKINS_USER`` / ``JENKINS_API_TOKEN`` (Basic auth).
    An optional job trigger token is sent as ``?token=`` (``JENKINS_JOB_TOKEN``).
    CSRF crumbs are fetched from ``/crumbIssuer/api/json`` when available.

    The runs are spaced ``spacing_seconds`` apart: Jenkins merges identical requests that arrive within its quiet period
    (5 seconds) into one queued build, so eight back-to-back requests used to start only two or three builds.
    """
    import base64
    import urllib.error
    import urllib.request

    url_base = (jenkins_url or os.getenv("JENKINS_URL", "http://localhost:8080")).rstrip("/")
    user = username or os.getenv("JENKINS_USER", "")
    token = api_token or os.getenv("JENKINS_API_TOKEN", "")
    remote_token = job_token if job_token is not None else os.getenv("JENKINS_JOB_TOKEN", "")

    trigger_url = _multibranch_build_url(url_base, branch, remote_token or None)
    LOGGER.info("Triggering %d builds on %s", runs, trigger_url)
    triggered: list[str] = []

    headers: dict[str, str] = {}
    if user and token:
        headers["Authorization"] = (
            "Basic " + base64.b64encode(f"{user}:{token}".encode("utf-8")).decode("ascii")
        )
    elif not remote_token:
        LOGGER.warning("No Jenkins credentials or job token set; POST /build may be rejected")

    try:
        crumb_req = urllib.request.Request(f"{url_base}/crumbIssuer/api/json")
        for header_name, header_value in headers.items():
            crumb_req.add_header(header_name, header_value)
        with urllib.request.urlopen(crumb_req, timeout=10) as crumb_resp:
            crumb_payload = json.loads(crumb_resp.read().decode("utf-8"))
        crumb_field = crumb_payload.get("crumbRequestField")
        crumb_value = crumb_payload.get("crumb")
        if crumb_field and crumb_value:
            headers[str(crumb_field)] = str(crumb_value)
    except Exception as exc:
        LOGGER.debug("Jenkins crumb not available (%s); continuing without it", exc)

    def post(url: str) -> tuple[str, int]:
        req = urllib.request.Request(url, data=b"", method="POST")
        for header_name, header_value in headers.items():
            req.add_header(header_name, header_value)
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.headers.get("Location", url), resp.status

    url = trigger_url
    for run_i in range(runs):
        try:
            try:
                loc, status = post(url)
            except urllib.error.HTTPError as http_err:
                if http_err.code != 400 or url != trigger_url:
                    raise
                # "Nothing is submitted": the job takes parameters, so /build is refused. Use /buildWithParameters from now on.
                url = _parameterized_url(trigger_url)
                LOGGER.info("The job takes parameters; triggering through %s", url.split("?")[0].rsplit("/", 1)[-1])
                loc, status = post(url)
            triggered.append(loc)
            LOGGER.info("Triggered run %d/%d (status %d)", run_i + 1, runs, status)
            if run_i + 1 < runs:
                time.sleep(spacing_seconds)
        except urllib.error.HTTPError as http_err:
            LOGGER.warning("Trigger run %d returned HTTP %d: %s", run_i + 1, http_err.code, http_err.reason)
        except Exception as exc:
            LOGGER.warning("Trigger run %d failed: %s", run_i + 1, exc)

    return triggered


def revert_fault_branch(repo: Path, branch: str) -> None:
    _validate_repository(repo, allow_main=True)
    if not branch.startswith(BRANCH_PREFIXES) or branch.count("/") != 1:
        raise ValueError("revert requires an exact change/<id> (or older fault/<name>) branch name")
    if _git(repo, "branch", "--show-current") == branch:
        raise RuntimeError("check out another branch before deleting the fault branch")

    remote = _git(
        repo,
        "ls-remote",
        "--exit-code",
        "--heads",
        "origin",
        f"refs/heads/{branch}",
        check=False,
    )
    if remote:
        _git(repo, "push", "origin", "--delete", branch)
    else:
        LOGGER.info("Remote branch does not exist: %s", branch)

    local = _git(repo, "show-ref", "--verify", f"refs/heads/{branch}", check=False)
    if local:
        _git(repo, "branch", "-D", branch)
    else:
        LOGGER.info("Local branch does not exist: %s", branch)
    LOGGER.info("Reverted fault branch: %s", branch)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=(*SUPPORTED_SCENARIOS, "list", "revert", "trigger"))
    parser.add_argument("branch", nargs="?", help="Exact fault branch name for revert or trigger")
    parser.add_argument(
        "--runs",
        type=int,
        default=8,
        help="Number of builds to trigger (default: 8)",
    )
    parser.add_argument(
        "--trigger",
        action="store_true",
        help="Trigger builds via Jenkins API after pushing",
    )
    args = parser.parse_args(argv)
    try:
        if args.command == "list":
            for name, fault in FAULTS.items():
                print(f"{name} {fault.expected}")
        elif args.command == "revert":
            if not args.branch:
                parser.error("revert requires an exact branch name, e.g. change/<id>")
            revert_fault_branch(REPO_ROOT, args.branch)
        elif args.command == "trigger":
            if not args.branch:
                parser.error("trigger requires a branch name, e.g. change/<id>")
            trigger_multibranch_build(args.branch, runs=args.runs)
        else:
            if args.branch:
                parser.error("scenario commands do not take a branch argument")
            created_branch = create_fault_branch(REPO_ROOT, args.command)
            if args.trigger or FAULTS[args.command].expected == "flaky_test":
                trigger_multibranch_build(created_branch, runs=args.runs)
    except (GitCommandError, OSError, RuntimeError, ValueError) as error:
        LOGGER.error("Fault injection failed: %s", error)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
