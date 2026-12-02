"""
Self-hosted-controller-regression helpers: presigned-URL expiry checks and the
background preparation of the regression suite's join nodes.

  SHC_PREFETCH_JOIN_NODES=1  (set only by the Self-hosted-controller-regression job)
      At session start, launch the master + worker VMs that test_03 joins and
      download + extract the package on them IN THE BACKGROUND, while the
      controller installs. test_03 then only writes config.yaml and joins.
      Why: the package URL is presigned with a short lifetime (1 h). Downloading
      on the join nodes an hour later, when test_03 runs, fails with an expired
      link -- and the download/extract itself is 10-15 min that now overlaps
      the controller install instead of adding to it.

The expiry check runs whenever a presigned URL is about to be downloaded, so an
expired link fails with a clear message instead of an aria2 "(ERR)".
"""
import threading
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import parse_qs, urlparse

import os

# Filled by conftest's _join_node_prefetch fixture, read by the regression suite.
#   nodes  : {"master": {...}, "worker": {...}}  (same dicts regression_nodes uses)
#   thread : the background threading.Thread
#   error  : set if the background job itself crashed
REGISTRY: dict = {"nodes": {}, "thread": None, "error": None}

EXPIRY_WARN_S = 600   # warn when less than 10 min of validity is left at download time


def enabled() -> bool:
    return os.environ.get("SHC_PREFETCH_JOIN_NODES", "").strip().lower() in ("1", "true", "yes")


def presigned_expiry(url: str) -> Optional[datetime]:
    """Expiry time of an S3 SigV4 presigned URL (X-Amz-Date + X-Amz-Expires), or None."""
    try:
        q = parse_qs(urlparse(url).query)
        signed = q.get("X-Amz-Date", [None])[0]
        lifetime = q.get("X-Amz-Expires", [None])[0]
        if not signed or not lifetime:
            return None
        start = datetime.strptime(signed, "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        return start + timedelta(seconds=int(lifetime))
    except (ValueError, TypeError):
        return None


def assert_presigned_valid(url: str, where: str) -> None:
    """Fail clearly if a presigned URL has already expired; warn if it's about to.
    A URL that isn't presigned (no X-Amz-Date/X-Amz-Expires) passes untouched."""
    exp = presigned_expiry(url)
    if exp is None:
        return
    left = (exp - datetime.now(timezone.utc)).total_seconds()
    if left <= 0:
        raise AssertionError(
            f"{where}: the presigned package URL EXPIRED at {exp:%Y-%m-%d %H:%M:%S} UTC "
            f"({-left / 60:.0f} min ago) -- S3 will refuse the download. Generate a new presigned "
            f"URL (with a longer expiry if the ops job allows it) and re-run.")
    if left < EXPIRY_WARN_S:
        print(f"[{where}] WARNING: presigned package URL expires in {left / 60:.1f} min "
              f"(at {exp:%H:%M:%S} UTC) -- a long download may fail part-way")


def describe_expiry(url: str) -> str:
    exp = presigned_expiry(url)
    if exp is None:
        return "not a presigned URL (no expiry)"
    left = (exp - datetime.now(timezone.utc)).total_seconds()
    return f"expires {exp:%H:%M:%S} UTC ({left / 60:.0f} min from now)"


def start(target, *args) -> None:
    """Run target(*args) in a daemon thread (never blocks interpreter exit)."""
    def runner():
        try:
            target(*args)
        except Exception as e:  # noqa: BLE001 -- reported by the suite, never raised here
            REGISTRY["error"] = f"{type(e).__name__}: {e}"
            print(f"[prefetch] background join-node preparation crashed: {REGISTRY['error']}")
    t = threading.Thread(target=runner, name="join-node-prefetch", daemon=True)
    REGISTRY["thread"] = t
    t.start()


def wait(timeout_s: int = 3600) -> dict:
    """Wait for the background preparation (if any) and return its nodes."""
    t = REGISTRY.get("thread")
    if t is not None and t.is_alive():
        print(f"[prefetch] waiting for background join-node preparation to finish ...")
        t.join(timeout_s)
        if t.is_alive():
            print(f"[prefetch] WARNING: still running after {timeout_s}s -- using whatever is ready")
    return REGISTRY.get("nodes") or {}
