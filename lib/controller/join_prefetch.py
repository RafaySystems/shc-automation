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


# ── Copy the package from the controller instead of S3 ──────────────────────
#   SHC_COPY_PACKAGE_FROM_CONTROLLER=1  (set only by the Self-hosted-controller-regression job)
# The controller downloads the 61 GB package from S3 once. Right after that, it serves
# the tarball on its PRIVATE IP (plain HTTP, OCI-internal traffic, no AWS egress) and
# the prefetched join nodes pull it from there. Each S3 download is ~61 GB of AWS
# internet egress, so this cuts a regression run from 3 downloads to 1.
# Only the tarball is exposed: a hard link in a dedicated folder, never /opt/rafay
# itself (config.yaml etc. stay private). The server stops on its own after
# SHARE_TTL_S, and regression_nodes stops it as soon as both nodes have their copy.
# Any failure on this path falls back to the normal S3 download.

SHARE_PORT = 8099
SHARE_TTL_S = 3 * 3600
SHARE_RATE_LIMIT = "300M"       # per join node, so the copies don't starve the controller's own install
PACKAGE_READY = threading.Event()


def copy_enabled() -> bool:
    return enabled() and os.environ.get("SHC_COPY_PACKAGE_FROM_CONTROLLER", "").strip().lower() in ("1", "true", "yes")


def share_controller_package(ssh, pkg) -> None:
    """Called by the controller bringup right after download_package. Never raises:
    on any problem the join nodes simply fall back to S3."""
    try:
        ip_out, _ = ssh.run("ip -4 route get 1.1.1.1 2>/dev/null | "
                            "awk '{for(i=1;i<=NF;i++) if($i==\"src\") print $(i+1)}'")
        private_ip = ip_out.strip().splitlines()[0] if ip_out.strip() else ""
        assert private_ip, "could not determine the controller's private IP"
        share_dir = f"{pkg.install_dir}/.pkgshare"
        out, rc = ssh.run(
            f"sudo mkdir -p {share_dir} && sudo ln -f {pkg.tar_path} {share_dir}/{pkg.name} && "
            f"sudo chmod 755 {share_dir} && sudo chmod 644 {share_dir}/{pkg.name} && "
            f"cd {share_dir} && (nohup timeout {SHARE_TTL_S} python3 -m http.server {SHARE_PORT} "
            f"--bind {private_ip} > /tmp/pkgshare-http.log 2>&1 & echo $! > /tmp/pkgshare-http.pid) && "
            f"sleep 2 && curl -sfI http://{private_ip}:{SHARE_PORT}/{pkg.name} | head -1", timeout=60)
        assert rc == 0 and " 200" in out, f"package share did not come up: {out[-300:]}"
        REGISTRY["package_source"] = f"http://{private_ip}:{SHARE_PORT}/{pkg.name}"
        print(f"[share_package] join nodes will copy the package from the controller: "
              f"{REGISTRY['package_source']} (private network, no S3)")
    except Exception as e:  # noqa: BLE001
        REGISTRY["package_source"] = None
        print(f"[share_package] WARNING: could not share the package ({e}) -- join nodes will use S3")
    finally:
        PACKAGE_READY.set()


def stop_controller_share(run) -> None:
    """run(cmd, timeout) on the controller. Best effort."""
    try:
        run("test -f /tmp/pkgshare-http.pid && kill $(cat /tmp/pkgshare-http.pid) 2>/dev/null; "
            "rm -f /tmp/pkgshare-http.pid; true", 30)
        print("[share_package] controller package share stopped")
    except Exception:  # noqa: BLE001
        pass


def wait_for_controller_package(timeout_s: int = 2700):
    """Background thread: wait until the controller has the package (or gave up).
    Returns the private URL, or None (=> use S3)."""
    if not PACKAGE_READY.wait(timeout_s):
        print(f"[prefetch] controller package not shared after {timeout_s}s -- falling back to S3")
        return None
    return REGISTRY.get("package_source")
