"""
tests/regression/test_controller_regression.py

Controller regression -- node lifecycle on a live SHC controller.

Runs in the SAME pytest session as bringup (same pattern as backup-restore /
SKU loading): marked controller_regression and skipped by default, selected
only with --run-controller-regression (Jenkins: run_controller_regression).

Tests run top-to-bottom, order matters:
  01 list nodes                   07 memory pressure -> eviction
  02 describe every node          08 CPU pressure -> throttled, no eviction
  03 join a master + a worker     09 OCI stop  -> NotReady
  04 both Ready after join        10 OCI start -> Ready
     (master: control-plane pods, 11 reboot    -> Ready (new bootID)
      voting etcd member)         12 OCI resize -> capacity updated, pods Running
  05 periodic health              13 remove both (master: + etcd member remove)
  06 kubelet stop -> NotReady

Joined nodes (03/04/13, and preferred targets of 06-12):
  * one master (sized like the existing control-plane nodes) and one worker
    (WORKER_* below), launched in parallel without a data volume
  * prepared with ControllerBringup._setup_one_secondary_node() -- the exact
    download/extract/config.yaml steps HA secondaries get -- plus the same
    pre-join prerequisites _ha_join() runs
  * joined with the command `radm token create --print-join-command` prints on
    node1 (fresh token; master: + --control-plane), so it also works with --skip-bringup
  * master: _ha_join()'s learner retry and kubeconfig step; a member stuck as
    etcd learner is reported, not promoted (same rule as _ha_join)
  * teardown leaves the controller as found: drain, remove any etcd member the
    suite added (even after a half-finished join), terminate. With --keep-vm,
    nodes that are still joined are kept.

Targets of disruptive tests:
  06      a RANDOM reachable node (API node included -- stopping kubelet does not
          stop its running apiserver/etcd); reproducible via REGRESSION_SEED=<seed>
  07      the joined WORKER only; skipped on control-plane nodes (default 100Mi
          eviction threshold is below the point a busy control-plane node thrashes)
  08-12   joined worker > joined master > another original control-plane node (HA)
          > the API node (POC); anything that would take down the node kubectl
          runs on is skipped there
Every disruptive test first requires its target to be Ready, so an already
unhealthy cluster fails fast instead of producing a misleading result.

Typical run against an existing controller:
  pytest tests/regression/test_controller_regression.py --run-controller-regression \
    --skip-bringup --controller-ip <node1-ip> --ssh-key <key> \
    --package-url <URL of the package the controller runs> \
    --secondary-ips <node2-ip>,<node3-ip> --build-no <n> -s
"""

import base64
import contextlib
import dataclasses
import datetime
import json
import os
import random
import re
import threading
import time
from typing import Callable, Optional

import pytest

pytestmark = [pytest.mark.order(3), pytest.mark.controller_regression]


# ── Tunables ──────────────────────────────────────────────────────────────────

MASTER_OCPUS = 16.0             # joined control-plane node; memory still matches the controller's
WORKER_OCPUS = 16.0
WORKER_MEMORY_GB = 32.0
RESIZE_OCPU_STEP = 1.0           # test_12 grows the target by this much, then restores
RESIZE_MEMORY_STEP_GB = 8.0

NODE_READY_TIMEOUT = 600
NODE_NOTREADY_TIMEOUT = 240      # node-monitor-grace-period is 40-50s; generous margin
JOB_POD_PENDING_GRACE_S = 300     # a new Job/CronJob pod may sit Pending briefly (image pull, scheduling)
PREFLIGHT_TIMEOUT = 600          # fix 1: how long the start-of-run health check waits for the cluster to settle
GATE_NODE_SETTLE_TIMEOUT = 600   # fix 3: before a disruptive test, wait this long for node-level health
GATE_POD_SETTLE_TIMEOUT = 300    # fix 2/3: ...then this long for pods, before baselining what is still unhealthy
# fix 3: tests that disturb the cluster and therefore need a healthy cluster to start from.
# test_10 continues test_09 (its node is stopped on purpose); test_13 is cleanup -- neither is gated.
GATED_TESTS = ("test_06", "test_07", "test_08", "test_09", "test_11", "test_12")
# Pods stuck pulling images don't heal by waiting PODS_SETTLE_TIMEOUT (build #5: 25 min on
# haproxy-ingress/node-exporter/postgres "not found" on the new nodes). After this long the
# wait stops and the registry behind the image is diagnosed instead.
IMAGE_PULL_FAIL_FAST_S = 180
IMAGE_PULL_REASONS = ("ImagePullBackOff", "ErrImagePull", "InvalidImageName", "ErrImageNeverPull")
PODS_SETTLE_TIMEOUT = 1500       # 25 min: stuck Jiva mount + nexus-mount-watchdog (every 5 min) needs ~18 min
# test_07: kubelet's default evictionHard memory.available=100Mi sits BELOW the point a
# node stalls (observed: worker froze at 113-146Mi available, SSH dead, then 08-12 waited
# on it). On the disposable joined worker only, the threshold is raised for the test and
# the fill never goes below EVICTION_TEST_THRESHOLD - 256Mi, so the node keeps ~768Mi.
EVICTION_TEST_THRESHOLD = "1Gi"
EVICTION_TEST_MARGIN_KB = 256 * 1024
# test_07 steers the fill by kubelet's OWN signal (stats/summary node.memory.availableBytes
# = the memory.available that evictionHard is compared against). In build #5 the fill held
# Linux MemAvailable at ~770Mi -- below the 1Gi threshold -- yet kubelet, which counts memory
# differently, never reported MemoryPressure. MemAvailable is still watched as a hard floor
# so the node itself is never starved.
MEMAVAILABLE_SAFETY_FLOOR_KB = 512 * 1024
PRESSURE_RELEASE_TIMEOUT = 420   # kubelet evictionPressureTransitionPeriod defaults to 5m
CPU_BURN_MIN_BUSY_PCT = 90        # test_08: whole-node CPU busy % that proves the burn is real

VICTIM_POD = "regress-evict-victim"
VICTIM_PRIORITY = "regress-lowest"
VICTIM_NS = "default"
PRESSURE_CONDITIONS = ("MemoryPressure", "DiskPressure", "PIDPressure")

# Same prerequisites _ha_join() (lib/controller/bringup.py) runs on every
# secondary before `radm join` -- kept identical on purpose.
JOIN_PREREQ_CMD = (
    "sudo systemctl stop consul 2>/dev/null || true && "
    "sudo rm -rf /var/lib/consul /etc/consul.d/rafay*.hcl /etc/consul.d/rafay*.json 2>/dev/null || true && "
    "sudo mkdir -p /run/systemd/resolve && "
    "printf 'nameserver 169.254.169.254\\nnameserver 8.8.8.8\\nnameserver 8.8.4.4\\n' "
    "| sudo tee /run/systemd/resolve/resolv.conf > /dev/null && "
    "sudo rm -f /etc/resolv.conf && "
    "printf 'nameserver 169.254.169.254\\nnameserver 8.8.8.8\\nnameserver 8.8.4.4\\n' "
    "| sudo tee /etc/resolv.conf > /dev/null && "
    "grep -q 'k8master.service.edgedc.consul' /etc/hosts || "
    "echo '{pri_ip} k8master.service.edgedc.consul' | sudo tee -a /etc/hosts && echo PREREQ_DONE"
)

# Shared between ordered tests: api_node, worker, worker_node, target, shutdown
STATE: dict = {}


# ── Report / polling helpers ──────────────────────────────────────────────────

# ── Logging: Allure steps, per-test command transcript, failure snapshot ──────
# Everything a test does should be readable in the Allure report, not only in the
# Jenkins console:
#   * step(...)          -- a timed Allure step (also printed); every wait_until() is one
#   * attach_output(...) -- text attached to Allure AND the pytest-html report
#   * every command the suite runs (controller or node, kubectl or shell) is recorded
#     and attached to the test as "commands run" (repeated polls collapsed)
#   * a FAILED test also gets a "failure snapshot": nodes, unhealthy pods, warning
#     events, and from the test's target node the kubelet log, memory/load, dmesg.

_TRANSCRIPT: list = []
TRANSCRIPT_MAX_ENTRIES = 600
TRANSCRIPT_OUTPUT_CHARS = 1500


def _allure():
    try:
        import allure
        return allure
    except Exception:  # noqa: BLE001
        return None


def _main_thread() -> bool:
    # Allure's step/attach bookkeeping belongs to the test thread; background
    # threads (join-node prep, parallel node setup) only print.
    return threading.current_thread() is threading.main_thread()


@contextlib.contextmanager
def step(title: str):
    a = _allure() if _main_thread() else None
    t0 = time.time()
    print(f"[step] > {title}")
    with (a.step(title) if a else contextlib.nullcontext()):
        try:
            yield
        except BaseException as e:  # incl. pytest skip/fail outcomes
            print(f"[step] x {title} -- {type(e).__name__} after {time.time() - t0:.0f}s")
            raise
    print(f"[step] ok {title} ({time.time() - t0:.0f}s)")


def attach_output(extras, label: str, content: str):
    content = content if isinstance(content, str) else str(content)
    a = _allure()
    if a and _main_thread():
        try:
            a.attach(content, name=label, attachment_type=a.attachment_type.TEXT)
        except Exception:  # noqa: BLE001
            pass
    if extras is None:
        return
    try:
        import pytest_html
        block = f"<pre style='font-size:12px;white-space:pre-wrap'>{content}</pre>"
        item = pytest_html.extras.html(f"<b>{label}</b>{block}")
        if hasattr(extras, "append"):
            extras.append(item)
        else:
            extras.extend([item])
    except Exception:  # noqa: BLE001
        pass


def _record_command(host: str, cmd: str, rc, seconds: float, out: str):
    if not _main_thread():
        return
    if cmd.rstrip().endswith("-o json 2>/dev/null") or out.lstrip().startswith("{"):
        out = f"<{len(out)} bytes of JSON>"
    elif len(out) > TRANSCRIPT_OUTPUT_CHARS:
        out = f"...<{len(out) - TRANSCRIPT_OUTPUT_CHARS} chars cut>...\n" + out[-TRANSCRIPT_OUTPUT_CHARS:]
    last = _TRANSCRIPT[-1] if _TRANSCRIPT else None
    if last and last["cmd"] == cmd and last["host"] == host and last["rc"] == rc and last["out"] == out:
        last["repeats"] += 1
        last["seconds"] += seconds
        return
    _TRANSCRIPT.append({"t": time.strftime("%H:%M:%S"), "host": host, "cmd": cmd, "rc": rc,
                        "seconds": seconds, "out": out, "repeats": 1})
    del _TRANSCRIPT[:-TRANSCRIPT_MAX_ENTRIES]


def _format_transcript() -> str:
    lines = []
    for e in _TRANSCRIPT:
        rep = f", repeated x{e['repeats']}" if e["repeats"] > 1 else ""
        lines.append(f"[{e['t']}] {e['host']} $ {e['cmd'][:400]}\n"
                     f"    -> rc={e['rc']} ({e['seconds']:.1f}s{rep})")
        if e["out"].strip():
            lines.append("    " + e["out"].strip().replace("\n", "\n    "))
    return "\n".join(lines)


def _attach_failure_snapshot(kube: "Kube"):
    """Cluster + target-node state at the moment a test failed. Never raises."""
    parts = []

    def grab(title, fn):
        try:
            out = fn()
        except Exception as e:  # noqa: BLE001
            out = f"(could not collect: {type(e).__name__}: {e})"
        parts.append(f"===== {title} =====\n{(out or '').strip()}\n")

    grab("kubectl get nodes -o wide", lambda: kube.k("get nodes -o wide", timeout=60)[0])
    grab("pods not Running/Completed",
         lambda: kube.run("kubectl get pods -A -o wide --no-headers 2>&1 | "
                          "grep -vE ' (Running|Completed) ' | head -60", 60)[0] or "(none)")
    grab("warning events (latest 40)",
         lambda: kube.run("kubectl get events -A --field-selector type=Warning "
                          "--sort-by=.lastTimestamp 2>&1 | tail -40", 60)[0])
    t = STATE.get("last_target")
    if t is not None and getattr(t, "public_ip", None):
        try:
            sh = kube.shell(t.public_ip)
            sh.run("true", timeout=20)
        except Exception as e:  # noqa: BLE001
            parts.append(f"===== target {t.name} =====\nunreachable over SSH: {e}\n")
        else:
            grab(f"{t.name}: kubelet log (last 80 lines)",
                 lambda: sh.run("sudo journalctl -u kubelet --no-pager -n 80 2>&1", timeout=45)[0])
            grab(f"{t.name}: memory / load", lambda: sh.run("free -m; uptime", timeout=30)[0])
            grab(f"{t.name}: kernel log (last 30 lines)", lambda: sh.run("sudo dmesg -T 2>&1 | tail -30", timeout=30)[0])
    attach_output(None, "failure snapshot (cluster + target node)", "\n".join(parts))


def wait_until(fn: Callable, timeout: int, interval: int = 10, desc: str = ""):
    """Poll fn() until truthy. Exceptions count as 'not yet' (API/SSH down during reboot).
    Shows up in Allure as a timed step "wait <=Ns: <desc>"."""
    with step(f"wait <={timeout}s: {desc}"):
        start = time.time()
        deadline = start + timeout
        last_err = None
        while True:
            try:
                result = fn()
                if result:
                    print(f"[wait] {desc}: done after {time.time() - start:.0f}s (limit {timeout}s)")
                    return result
            except Exception as e:  # noqa: BLE001
                last_err = e
            if time.time() >= deadline:
                raise TimeoutError(f"Timed out after {timeout}s waiting for: {desc}"
                                   + (f" (last error: {last_err})" if last_err else ""))
            time.sleep(interval)


# ── Node object helpers ───────────────────────────────────────────────────────

def cond(node: dict, ctype: str) -> str:
    for c in node["status"].get("conditions", []):
        if c["type"] == ctype:
            return c["status"]
    return "Unknown"


def is_ready(node: dict) -> bool:
    return cond(node, "Ready") == "True"


def internal_ip(node: dict) -> Optional[str]:
    for a in node["status"].get("addresses", []):
        if a["type"] == "InternalIP":
            return a["address"]
    return None


def is_control_plane(node: dict) -> bool:
    labels = node["metadata"].get("labels", {})
    return ("node-role.kubernetes.io/control-plane" in labels
            or "node-role.kubernetes.io/master" in labels)


def boot_id(node: dict) -> str:
    return node["status"]["nodeInfo"]["bootID"]


def parse_qty_kb(value: str, total_kb: int = 0) -> int:
    """Kubernetes quantity ('100Mi', '5%', '16314932Ki', '1G') -> KiB."""
    v = value.strip()
    if v.endswith("%"):
        return int(total_kb * float(v[:-1]) / 100)
    units = {"Ki": 1, "Mi": 1024, "Gi": 1024 ** 2, "Ti": 1024 ** 3,
             "K": 1000 / 1024, "M": 1000 ** 2 / 1024, "G": 1000 ** 3 / 1024}
    for u in sorted(units, key=len, reverse=True):
        if v.endswith(u):
            return int(float(v[: -len(u)]) * units[u])
    return int(int(v) / 1024)


# ── SSH / kubectl ─────────────────────────────────────────────────────────────

def _ensure_connected(client, retries: int = 2, retry_interval: int = 10):
    """Reconnect an SSHClient whose transport died (node rebooted / resized)."""
    t = client._client.get_transport() if client._client else None
    if t is None or not t.is_active():
        client.disconnect()
        client.connect(retries=retries, retry_interval=retry_interval)
        t = client._client.get_transport()
    # Keepalives stop NAT/firewalls silently dropping a session that sits idle while
    # another node does long work (e.g. a 10+ min `radm join`) -- seen as Errno 60 later.
    t.set_keepalive(30)
    return client


def _run_to_eof(client, cmd: str, timeout: int = 180) -> tuple:
    """_run_to_eof_raw() + record the command and its result in the test's transcript."""
    t0 = time.time()
    try:
        out, rc = _run_to_eof_raw(client, cmd, timeout)
    except Exception as e:  # noqa: BLE001
        _record_command(getattr(client, "host", "?"), cmd, f"{type(e).__name__}", time.time() - t0, str(e))
        raise
    _record_command(getattr(client, "host", "?"), cmd, rc, time.time() - t0, out)
    return out, rc


def _run_to_eof_raw(client, cmd: str, timeout: int = 180) -> tuple:
    """Run a command and read its output until the channel reports END OF OUTPUT.

    lib/ssh/ssh_client.SSHClient.run() stops reading once the exit status has
    arrived and recv_ready() is momentarily False, which silently truncates large
    outputs (e.g. `kubectl get pods -A -o json`, `crictl images -o json`). Reading
    until recv() returns b"" avoids that. Output is decoded once (no split UTF-8).
    Returns (combined stdout+stderr stripped, exit_code) like SSHClient.run()."""
    import socket
    try:
        channel = client._client.get_transport().open_session(timeout=30)
    except Exception as e:  # noqa: BLE001 -- dead session: the command has not started, so retrying is safe
        print(f"[regression] SSH session to {client.host} is dead ({type(e).__name__}: {e}) -- reconnecting")
        client.disconnect()
        client.connect(retries=3, retry_interval=10)
        client._client.get_transport().set_keepalive(30)
        channel = client._client.get_transport().open_session(timeout=30)
    channel.set_combine_stderr(True)
    channel.exec_command(cmd)
    deadline = time.time() + timeout
    buf = bytearray()
    try:
        while True:
            remaining = deadline - time.time()
            if remaining <= 0:
                raise TimeoutError(f"Command timed out after {timeout}s on {client.host}.\n"
                                   f"Command: {cmd[:200]}")
            channel.settimeout(remaining)
            try:
                data = channel.recv(65536)
            except socket.timeout:
                raise TimeoutError(f"Command timed out after {timeout}s on {client.host}.\n"
                                   f"Command: {cmd[:200]}")
            if not data:          # EOF: everything the command printed has been received
                break
            buf += data
        rc = channel.recv_exit_status()
    finally:
        channel.close()
    return buf.decode("utf-8", errors="replace").strip(), rc


class _Shell:
    """SSHClient whose run() reads to EOF (see _run_to_eof); everything else
    (run_stream, host, ...) is the underlying SSHClient."""

    def __init__(self, client):
        self._c = client

    def run(self, cmd: str, timeout: int = 180):
        return _run_to_eof(self._c, cmd, timeout)

    def __getattr__(self, name):
        return getattr(self._c, name)


@dataclasses.dataclass
class NodeRef:
    name: str
    private_ip: str
    public_ip: str
    is_api: bool
    is_control_plane: bool


class Kube:
    """kubectl on the primary controller via the session ssh_client (same as the
    rest of the suite), plus per-node SSH shells by public IP."""

    def __init__(self, ssh_client, user: str, key_path: str):
        self.ssh = ssh_client
        self.user = user
        self.key_path = key_path
        self._shells: dict = {}
        self.failed_job_pods: set = set()
        self.allowed_unschedulable: set = set()   # SHC_ALLOW_UNSCHEDULABLE_PODS matches (warned, not counted)
        self.pod_keys: dict = {}       # unhealthy-pod entry -> stable key (survives pod re-creation)
        self.baseline: dict = {}       # fix 2: key -> entry of pods already unhealthy before the disruption

    def run(self, cmd: str, timeout: int = 180):
        return _run_to_eof(_ensure_connected(self.ssh), cmd, timeout)

    def k(self, args: str, timeout: int = 180):
        return self.run(f"kubectl {args} 2>&1", timeout)

    def kjson(self, args: str, timeout: int = 180):
        out, rc = self.run(f"kubectl {args} -o json 2>/dev/null", timeout)
        if rc != 0:
            raise RuntimeError(f"kubectl {args} failed (rc={rc}): {out[-300:]}")
        return json.loads(out) if out.strip() else None

    def shell(self, public_ip: str):
        if public_ip == self.ssh.host:
            return _Shell(_ensure_connected(self.ssh))
        from lib.ssh.ssh_client import SSHClient
        client = self._shells.get(public_ip)
        if client is None:
            client = SSHClient(host=public_ip, user=self.user, key_path=self.key_path)
            self._shells[public_ip] = client
        return _Shell(_ensure_connected(client, retries=4, retry_interval=15))

    def drop_connections(self):
        """After a reboot/stop: force fresh SSH sessions on next use."""
        for c in self._shells.values():
            c.disconnect()
        self._shells.clear()
        self.ssh.disconnect()

    def close_shells(self):
        for c in self._shells.values():
            c.disconnect()
        self._shells.clear()

    # nodes / pods
    def nodes(self) -> list:
        return self.kjson("get nodes")["items"]

    def node(self, name: str) -> dict:
        return self.kjson(f"get node {name}")

    def node_exists(self, name: str) -> bool:
        return self.k(f"get node {name}")[1] == 0

    def wait_ready(self, name: str, ready: bool = True, timeout: Optional[int] = None) -> dict:
        timeout = timeout or (NODE_READY_TIMEOUT if ready else NODE_NOTREADY_TIMEOUT)

        def check():
            n = self.node(name)
            return n if is_ready(n) == ready else None

        return wait_until(check, timeout, desc=f"node {name} -> {'Ready' if ready else 'NotReady'}")

    def pods_on_node(self, name: str) -> list:
        return self.kjson(f"get pods -A --field-selector spec.nodeName={name}")["items"]

    def unhealthy_pods(self, name: Optional[str]) -> list:
        """Pods not Running+ready on node `name`, or cluster-wide when name is None."""
        bad = []
        pods = self.pods_on_node(name) if name else self.kjson("get pods -A")["items"]
        for p in pods:
            phase = p["status"].get("phase")
            ns, pn = p["metadata"]["namespace"], p["metadata"]["name"]
            if phase == "Succeeded" or pn.startswith("regress-"):
                continue
            if phase == "Failed" and p["status"].get("reason") == "Evicted":
                continue
            if (phase == "Pending" and any(o.get("kind") == "Job" for o in p["metadata"].get("ownerReferences", []))
                    and time.time() - _epoch(p["metadata"]["creationTimestamp"]) < JOB_POD_PENDING_GRACE_S):
                continue   # a fresh Job/CronJob pod is briefly Pending (same rule as test_05)
            if phase == "Failed" and any(o.get("kind") == "Job"
                                         for o in p["metadata"].get("ownerReferences", [])):
                # A finished Job attempt (e.g. a VolSync backup that failed while a dependency
                # was down). It never turns Running again; the Job retries with new pods.
                # Reported in diagnostics/warnings, not counted as an unhealthy node pod.
                self.failed_job_pods.add(f"{ns}/{pn}")
                continue
            from lib.controller import pod_triage
            if pod_triage.is_allowed_unschedulable(pn, phase, p["spec"].get("nodeName")):
                # Self-hosted-controller-regression: known pod the single node can't schedule
                # (SHC_ALLOW_UNSCHEDULABLE_PODS) -- reported once, never counted as unhealthy.
                if f"{ns}/{pn}" not in self.allowed_unschedulable:
                    print(f"[regression] WARNING: allow-listed unschedulable pod {ns}/{pn} -- not counted")
                self.allowed_unschedulable.add(f"{ns}/{pn}")
                continue
            statuses = p["status"].get("containerStatuses", [])
            if phase != "Running" or not all(c.get("ready") for c in statuses):
                where = "" if name else f", node={p['spec'].get('nodeName') or '<unscheduled>'}"
                entry = f"{ns}/{pn} (phase={phase}{where})"
                bad.append(entry)
                self.pod_keys[entry] = pod_key(p)
        return bad

    def snapshot_unhealthy(self) -> dict:
        """fix 2: cluster-wide unhealthy pods right now, as {stable key: entry}."""
        return {self.pod_keys[e]: e for e in self.unhealthy_pods(None)}

    def wait_pods_healthy(self, name: str, timeout: int = PODS_SETTLE_TIMEOUT):
        last: list = []

        pre_existing: list = []

        def check():
            nonlocal last, pre_existing
            bad = self.unhealthy_pods(name)
            # fix 2: only pods that were NOT already unhealthy before the disruption count
            pre_existing = [e for e in bad if self.pod_keys.get(e) in self.baseline]
            last = [e for e in bad if e not in pre_existing]
            if last:
                print(f"[regression]   waiting on {len(last)} pod(s) on {name}: {last[:5]}"
                      + (f" (+{len(pre_existing)} pre-existing, not counted)" if pre_existing else ""))
            return not last

        self.failed_job_pods.clear()
        start = time.time()
        pull_failures: dict = {}
        plain_check = check

        def check():  # noqa: F811 -- wraps the check above with the image-pull fail-fast
            nonlocal pull_failures
            healthy = plain_check()
            if not healthy and time.time() - start >= IMAGE_PULL_FAIL_FAST_S:
                waiting_on = {e.split(" ", 1)[0] for e in last}
                pull_failures = {k: v for k, v in self.image_pull_failures(name).items() if k in waiting_on}
                if pull_failures:
                    return True   # stop waiting: an image that isn't in the registry won't appear by itself
            return healthy

        try:
            wait_until(check, timeout, interval=15, desc=f"all pods Running on {name}")
            if pull_failures:
                report = self.registry_diagnosis(pull_failures)
                attach_output(None, f"image pull failures on {name} -- registry diagnosis", report)
                print(f"[regression] image pull failures on {name}:\n{report}")
                summary = "; ".join(f"{pod}: {', '.join(sorted({c[1] for c in cs}))}" for pod, cs in pull_failures.items())
                raise AssertionError(
                    f"Pods on {name} cannot pull their images (stopped waiting after {IMAGE_PULL_FAIL_FAST_S}s "
                    f"instead of {timeout}s): {summary}. Registry diagnosis attached -- first lines:\n"
                    + "\n".join(report.splitlines()[:12]))
            print(f"[regression] pods healthy on {name} after {time.time() - start:.0f}s "
                  f"(limit {timeout}s)")
            if pre_existing:
                print(f"[regression] WARNING: pre-existing unhealthy pods on {name} (unhealthy before this "
                      f"test disturbed the cluster, not counted): {pre_existing}")
            if self.failed_job_pods:
                print(f"[regression] WARNING: failed Job pods (ignored for node health): "
                      f"{sorted(self.failed_job_pods)}")
        except TimeoutError:
            self.collect_pod_diagnostics(name, last + pre_existing)
            raise AssertionError(f"Pods not healthy on {name} after {timeout}s: {last}"
                                 + (f" (also pre-existing, not counted: {pre_existing})" if pre_existing else ""))

    def collect_pod_diagnostics(self, name: str, bad: list, max_pods: int = 15, tail: int = 100):
        """On pod-settle timeout: dump node state, node events, and per unhealthy pod
        its describe (tail, incl. Events), current logs and previous-container logs.
        Printed to stdout and attached to Allure. Never raises -- diagnostics only."""
        sections = []

        def grab(title: str, cmd: str, timeout: int = 60):
            try:
                out, rc = self.run(f"{cmd} 2>&1", timeout)
            except Exception as e:  # noqa: BLE001
                out, rc = f"<failed: {e}>", -1
            sections.append(f"===== {title} (rc={rc}) =====\n$ {cmd}\n{out or '<no output>'}\n")

        grab("nodes", "kubectl get nodes -o wide")
        grab(f"events on node {name}",
             f"kubectl get events -A --field-selector involvedObject.kind=Node,involvedObject.name={name} "
             f"--sort-by=.lastTimestamp | tail -30")
        try:
            cluster_bad = self.unhealthy_pods(None)
        except Exception as e:  # noqa: BLE001
            cluster_bad = []
            sections.append(f"===== cluster-wide unhealthy pods =====\n<failed: {e}>\n")
        on_node = {e.split(" ", 1)[0] for e in bad}
        elsewhere = [e for e in cluster_bad if e.split(" ", 1)[0] not in on_node]
        sections.append(f"===== unhealthy pods on {name}: {len(bad)} =====\n" + "\n".join(bad) + "\n")
        sections.append(f"===== unhealthy pods on other nodes: {len(elsewhere)} =====\n"
                        + ("\n".join(elsewhere) or "<none>") + "\n")
        sections.append(f"===== failed Job pods (ignored for node health): {len(self.failed_job_pods)} =====\n"
                        + ("\n".join(sorted(self.failed_job_pods)) or "<none>") + "\n")
        targets = bad[:max_pods] + elsewhere[:max(0, max_pods - len(bad[:max_pods]))]
        if len(bad) + len(elsewhere) > len(targets):
            sections.append(f"(detailed describe/logs for {len(targets)} of {len(bad) + len(elsewhere)} "
                            f"unhealthy pods; node {name} first)\n")
        for entry in targets:
            ns, pod = entry.split(" ", 1)[0].split("/", 1)
            grab(f"describe {ns}/{pod}", f"kubectl describe pod -n {ns} {pod} | tail -60")
            grab(f"logs {ns}/{pod}", f"kubectl logs -n {ns} {pod} --all-containers --prefix --tail={tail}")
            grab(f"previous logs {ns}/{pod}",
                 f"kubectl logs -n {ns} {pod} --all-containers --prefix --previous --tail={tail}")

        report = "\n".join(sections)
        print(f"\n[regression] ---- diagnostics for unhealthy pods on {name} ----\n{report}"
              f"[regression] ---- end diagnostics ----")
        try:
            import allure
            allure.attach(report, name=f"unhealthy-pods-{name}",
                          attachment_type=allure.attachment_type.TEXT)
        except Exception:  # noqa: BLE001
            pass

    def image_pull_failures(self, name: str) -> dict:
        """{'ns/pod': [(container, image, reason, message), ...]} for containers on node
        `name` waiting on an image pull failure."""
        out = {}
        for p in self.pods_on_node(name):
            key = f'{p["metadata"]["namespace"]}/{p["metadata"]["name"]}'
            st = p.get("status", {})
            for cs in (st.get("initContainerStatuses") or []) + (st.get("containerStatuses") or []):
                w = (cs.get("state") or {}).get("waiting") or {}
                if w.get("reason") in IMAGE_PULL_REASONS:
                    out.setdefault(key, []).append((cs["name"], cs.get("image", "?"), w["reason"],
                                                    (w.get("message") or "")[-300:]))
        return out

    def registry_diagnosis(self, failures: dict) -> str:
        """For every image that fails to pull: which IPs the registry name resolves to
        (consul, from the controller), and whether each one has the image's manifest.
        'present on some, missing on others' = the registries behind the name disagree."""
        node_by_ip = {internal_ip(n): n["metadata"]["name"] for n in self.nodes()}
        accept = ("application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,"
                  "application/vnd.docker.distribution.manifest.v2+json,application/vnd.oci.image.manifest.v1+json")
        lines, images = [], sorted({c[1] for cs in failures.values() for c in cs})
        for pod, cs in failures.items():
            for container, image, reason, msg in cs:
                lines.append(f"{pod} [{container}] {reason}: {image}\n    {msg}")
        lines.append("")
        for image in images:
            m = re.match(r"^([^/]+)/(.+?)(?:@(sha256:[0-9a-f]+)|:([^:/@]+))?$", image)
            if not m:
                lines.append(f"{image}: cannot parse image reference")
                continue
            host, repo, digest, tag = m.groups()
            ref = digest or tag or "latest"
            hostname, _, port = host.partition(":")
            ips_out, _ = self.run(f"getent ahostsv4 {hostname} | awk '{{print $1}}' | sort -u", 30)
            ips = [ip for ip in ips_out.split() if re.match(r"^\d+\.\d+\.\d+\.\d+$", ip)]
            lines.append(f"{image}\n  {hostname} resolves to: "
                         + (", ".join(f"{ip} ({node_by_ip.get(ip, '?')})" for ip in ips) or "NOTHING"))
            have, missing = [], []
            for ip in ips:
                code, _ = self.run(f"curl -s -o /dev/null -m 15 -w '%{{http_code}}' -H 'Accept: {accept}' "
                                   f"http://{ip}:{port or '80'}/v2/{repo}/manifests/{ref}", 30)
                (have if code.strip() == "200" else missing).append(f"{ip} ({node_by_ip.get(ip, '?')}) -> HTTP {code.strip()}")
            lines += [f"    has it:     {h}" for h in have] + [f"    MISSING it: {x}" for x in missing]
            if have and missing:
                lines.append("    => the registries behind this name DISAGREE: pulls routed to the endpoints "
                             "above that miss the image fail with 'not found'")
            elif missing and not have:
                lines.append("    => no registry endpoint has this image")
        return "\n".join(lines)

    def evicted_pods(self, name: str) -> set:
        return {f'{p["metadata"]["namespace"]}/{p["metadata"]["name"]}'
                for p in self.pods_on_node(name) if p["status"].get("reason") == "Evicted"}

    def apply(self, obj: dict):
        payload = base64.b64encode(json.dumps(obj).encode()).decode()
        out, rc = self.run(f"echo '{payload}' | base64 -d | kubectl apply -f - 2>&1")
        assert rc == 0, f"kubectl apply failed: {out}"


def pod_key(p: dict) -> str:
    """Stable identity for a pod across re-creation: Deployment pods get new names, so
    key them by ReplicaSet; DaemonSet pods by DaemonSet + node; others (StatefulSet,
    bare pods) by name."""
    ns, pn = p["metadata"]["namespace"], p["metadata"]["name"]
    owner = next((o for o in p["metadata"].get("ownerReferences", []) if o.get("controller")), None)
    if owner and owner.get("kind") == "ReplicaSet":
        return f"{ns}/rs:{owner['name']}"
    if owner and owner.get("kind") == "DaemonSet":
        return f"{ns}/ds:{owner['name']}@{p['spec'].get('nodeName')}"
    return f"{ns}/{pn}"


def node_level_problems(kube: "Kube") -> list:
    """Cluster problems that make a disruptive test meaningless: a node not Ready,
    unhealthy etcd endpoints, a sealed OpenBao pod. Pods are checked separately."""
    problems = []
    quarantined = STATE.get("quarantined", set())
    not_ready = [n["metadata"]["name"] for n in kube.nodes()
                 if not is_ready(n) and n["metadata"]["name"] not in quarantined]
    if not_ready:
        problems.append(f"nodes not Ready: {not_ready}")
    try:
        bad_etcd = etcd_unhealthy_endpoints(kube)
        if bad_etcd:
            problems.append(f"unhealthy etcd endpoints: {bad_etcd}")
    except Exception as e:  # noqa: BLE001 -- tooling problem, not a cluster verdict
        print(f"[regression] WARNING: could not check etcd health: {e}")
    try:
        pods = kube.kjson("get pods -A -l app.kubernetes.io/name=openbao")["items"]
    except Exception:  # noqa: BLE001
        pods = []
    for p in pods:
        if p["status"].get("phase") != "Running":
            continue   # not running -> already reported by the pod check
        ns, pn = p["metadata"]["namespace"], p["metadata"]["name"]
        out, _ = kube.run(f"kubectl exec -n {ns} {pn} -c openbao -- bao status 2>&1", timeout=60)
        if re.search(r"^Sealed\s+true", out, re.M):
            problems.append(f"OpenBao {ns}/{pn} is sealed")
    return problems


def wait_cluster_health(kube: "Kube", node_timeout: int, pod_timeout: int, label: str) -> tuple:
    """Wait up to node_timeout for node-level health, then up to pod_timeout for all pods.
    Returns (node_problems, unhealthy_pods {key: entry}) still present at the end."""
    node_probs: list = []

    def nodes_ok():
        nonlocal node_probs
        node_probs = node_level_problems(kube)
        if node_probs:
            print(f"[regression] {label}: waiting for cluster -- {'; '.join(node_probs)}")
        return not node_probs

    try:
        wait_until(nodes_ok, node_timeout, interval=30, desc=f"{label}: node-level health")
    except TimeoutError:
        return node_probs, kube.snapshot_unhealthy()
    bad: dict = {}
    from lib.controller import pod_triage
    fail_fast = pod_triage.fail_fast_enabled()
    pods_start = time.time()

    def pods_ok():
        nonlocal bad
        bad = kube.snapshot_unhealthy()
        if bad:
            print(f"[regression] {label}: waiting on {len(bad)} unhealthy pod(s): {list(bad.values())[:5]}")
        # SHC_FAIL_FAST_UNSCHEDULABLE: every remaining pod is Pending with no node and the
        # scheduler already rejected it -> waiting the full pod_timeout can't change that.
        if (bad and fail_fast and time.time() - pods_start >= pod_triage.FAIL_FAST_GRACE_S
                and all("phase=Pending" in e and "<unscheduled>" in e for e in bad.values())):
            reasons = {e: pod_triage.failed_scheduling_message(kube.run, *e.split(" ", 1)[0].split("/", 1))
                       for e in bad.values()}
            if all(reasons.values()):
                print(f"[regression] {label}: giving up early after {time.time() - pods_start:.0f}s "
                      f"(limit {pod_timeout}s) -- every unhealthy pod is unschedulable:")
                for e, m in reasons.items():
                    print(f"  {e}: {m}")
                STATE.setdefault("unschedulable_reasons", {}).update(reasons)
                return True
        return not bad

    try:
        wait_until(pods_ok, pod_timeout, interval=30, desc=f"{label}: pods healthy")
    except TimeoutError:
        pass
    return [], bad


def resolve_nodes(kube: Kube, public_ips: list) -> dict:
    """Map node name -> NodeRef by SSHing to each public IP and matching `hostname -I`
    against the nodes' InternalIPs (nodes register with their private IP)."""
    by_private = {internal_ip(n): n for n in kube.nodes()}
    refs = {}
    for pub in dict.fromkeys(ip for ip in public_ips if ip):
        try:
            out, _ = kube.shell(pub).run("hostname -I")
        except Exception as e:  # noqa: BLE001
            print(f"[regression] could not reach {pub}: {e}")
            continue
        for ip in out.split():
            n = by_private.get(ip)
            if n:
                name = n["metadata"]["name"]
                refs[name] = NodeRef(name, ip, pub, pub == kube.ssh.host, is_control_plane(n))
                break
    return refs


def pick_target(kube: Kube, secondary_ips: list) -> NodeRef:
    """Disruptive-test target: joined worker > joined master > another original
    control-plane node (HA) > the API node (POC)."""
    quarantined = STATE.get("quarantined", set())
    if "target" in STATE and STATE["target"].name not in quarantined:
        STATE["last_target"] = STATE["target"]
        return STATE["target"]
    refs = resolve_nodes(kube, [kube.ssh.host, *secondary_ips, *_joined_public_ips()])
    refs = {k: v for k, v in refs.items() if k not in quarantined}
    target = (refs.get(STATE.get("worker_node"))
              or refs.get(STATE.get("master_node"))
              or next((r for r in refs.values() if r.is_control_plane and not r.is_api), None)
              or refs[STATE["api_node"]])
    print(f"[regression] disruptive-test target: {target}")
    STATE["target"] = STATE["last_target"] = target
    return target


def pick_random_target(kube: Kube, secondary_ips: list, request, include_api: bool = True,
                       control_plane_only: bool = False) -> NodeRef:
    """A random node among all nodes this suite can SSH to (original nodes from
    --controller-ip/--secondary-ips plus any joined nodes). Not cached: each test
    that uses it draws its own node.

    Reproducible without any CLI option: the draw is seeded with the optional
    REGRESSION_SEED environment variable (random if unset) plus the test name, and
    the seed is logged -- re-run with REGRESSION_SEED=<seed> to get the same node.
    Nodes without an SSH address are listed, not silently skipped.
    """
    refs = resolve_nodes(kube, [kube.ssh.host, *secondary_ips, *_joined_public_ips()])
    quarantined = STATE.get("quarantined", set())
    candidates = sorted(name for name, r in refs.items()
                        if (include_api or not r.is_api) and (r.is_control_plane or not control_plane_only)
                        and name not in quarantined)
    unreachable = sorted(n["metadata"]["name"] for n in kube.nodes() if n["metadata"]["name"] not in refs)
    if unreachable:
        print(f"[regression] WARNING: not eligible for random pick (no SSH address -- add their public IPs "
              f"to --secondary-ips): {unreachable}")
    assert candidates, "No node is reachable over SSH to use as a target"
    seed = os.environ.get("REGRESSION_SEED", "").strip() or str(random.SystemRandom().randrange(1_000_000))
    choice = random.Random(f"{seed}:{request.node.name}").choice(candidates)
    print(f"[regression] random target: {choice} from {candidates} "
          f"(seed={seed}; re-run with REGRESSION_SEED={seed} to pick the same node)")
    STATE["last_target"] = refs[choice]
    return refs[choice]


def cpu_busy_pct(shell, seconds: int = 5) -> float:
    """Actual CPU utilisation (all cores) over `seconds`, from /proc/stat.
    Unlike load1 (a ~60s moving average) this reflects reality within seconds."""
    out, _ = shell.run(f"head -1 /proc/stat; sleep {seconds}; head -1 /proc/stat", timeout=seconds + 30)
    a, b = [list(map(int, line.split()[1:])) for line in out.splitlines()[:2]]
    idle = (b[3] + b[4]) - (a[3] + a[4])          # idle + iowait
    total = sum(b) - sum(a)
    return 100.0 * (1 - idle / total) if total else 0.0


def require_healthy_target(kube: Kube, t: NodeRef):
    """Precondition for disruptive tests (06-12): the target must be Ready before we
    disturb it, otherwise 'goes NotReady' passes trivially and 'comes back Ready'
    measures an existing outage, not the test's own disruption."""
    n = kube.node(t.name)
    if not is_ready(n):
        lease = None
        try:
            lease = kube.kjson(f"get lease {t.name} -n kube-node-lease")["spec"].get("renewTime")
        except Exception:  # noqa: BLE001
            pass
        pytest.fail(f"Precondition failed: target {t.name} is already {cond(n, 'Ready')!r} "
                    f"(last heartbeat {lease}) before the test disturbed it -- fix the cluster first; "
                    f"`kubectl get nodes` should show every node Ready.", pytrace=False)


def instance_ocid(shell) -> str:
    """OCI instance metadata service -- no IP->OCID lookup needed."""
    out, _ = shell.run("curl -sf -H 'Authorization: Bearer Oracle' "
                       "http://169.254.169.254/opc/v2/instance/id")
    ocid = out.strip()
    assert ocid.startswith("ocid1.instance"), f"Could not read instance OCID: {ocid!r}"
    return ocid


DISK_USAGE_LIMIT_PCT = 85        # kubelet image GC starts at 85% by default
LEASE_MAX_AGE_S = 60             # kubelet renews its lease every ~10s; 40s = node-monitor-grace-period
HEALTH_TAINT_PREFIX = "node.kubernetes.io/"   # not-ready, unreachable, *-pressure, unschedulable

# One SSH round-trip per node per sample: services, kubelet's own health endpoint, disk.
NODE_OS_PROBE = (
    "echo KUBELET=$(systemctl is-active kubelet); "
    "echo CONTAINERD=$(systemctl is-active containerd); "
    "echo HEALTHZ=$(curl -s -m 5 http://127.0.0.1:10248/healthz || echo unreachable); "
    "df -P / /var/lib/containerd /var/lib/kubelet 2>/dev/null | awk 'NR>1 {print \"DF=\" $6 \"=\" $5}'"
)


def _epoch(ts: str) -> int:
    from datetime import datetime
    return int(datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp())


def _probe_node_os(shell) -> tuple:
    """Returns (values dict, {mount: used_pct})."""
    out, _ = shell.run(NODE_OS_PROBE, timeout=30)
    values, disks = {}, {}
    for line in out.splitlines():
        if line.startswith("DF="):
            _, mount, pct = line.split("=", 2)
            disks[mount] = int(pct.rstrip("%"))
        elif "=" in line:
            k, v = line.split("=", 1)
            values[k.strip()] = v.strip()
    return values, disks


def collect_health(kube: Kube, refs: dict, prev_restarts: dict, ignore_pods: frozenset = frozenset()) -> tuple:
    """
    One health sample across the whole cluster. Returns (problems, restarts, rows).

    Per node (Kubernetes view):
      Ready=True; no Memory/Disk/PID pressure; NetworkUnavailable not True;
      no node.kubernetes.io/* health taints; not cordoned;
      node lease renewed within LEASE_MAX_AGE_S (kubelet heartbeat is alive);
      every pod on the node Running with all containers ready.
    Per node (inside the VM, over SSH):
      kubelet and containerd services active; kubelet /healthz = ok;
      /, /var/lib/containerd, /var/lib/kubelet under DISK_USAGE_LIMIT_PCT.
    Cluster:
      no unscheduled Pending pods; no container restarted since the previous
      sample; apiserver /readyz and /livez pass every sub-check (etcd included).
    """
    problems, rows, restarts, bad_pods_by_node = [], [], {}, {}
    now = int(kube.run("date -u +%s")[0].strip())   # controller clock, not the runner's

    for p in kube.kjson("get pods -A")["items"]:
        ns, pn = p["metadata"]["namespace"], p["metadata"]["name"]
        phase, node = p["status"].get("phase"), p["spec"].get("nodeName")
        if phase == "Succeeded" or (phase == "Failed" and p["status"].get("reason") == "Evicted"):
            continue
        if f"{ns}/{pn}" in ignore_pods:
            continue   # unhealthy before test_05 started -- reported there, not counted per sample
        if any(o.get("kind") == "Job" for o in p["metadata"].get("ownerReferences", [])):
            # Job/CronJob pods (VolSync backups, nexus-mount-watchdog): a Failed attempt is
            # history (the Job retries with a new pod), and a freshly created one is briefly
            # Pending. Only a Job pod stuck Pending > JOB_POD_PENDING_GRACE_S is a node problem.
            if phase == "Failed":
                continue
            if phase == "Pending" and now - _epoch(p["metadata"]["creationTimestamp"]) < JOB_POD_PENDING_GRACE_S:
                continue
        if not node:
            if phase == "Pending":
                problems.append(f"pod {ns}/{pn} Pending and not scheduled")
            continue
        statuses = p["status"].get("containerStatuses", [])
        if phase != "Running" or not all(c.get("ready") for c in statuses):
            bad_pods_by_node.setdefault(node, []).append(f"{ns}/{pn}({phase})")
        for c in statuses:
            key = f"{ns}/{pn}/{c['name']}"
            restarts[key] = c.get("restartCount", 0)
            if key in prev_restarts and restarts[key] > prev_restarts[key]:
                problems.append(f"container {key} restarted ({prev_restarts[key]} -> {restarts[key]})")

    leases = {l["metadata"]["name"]: l for l in kube.kjson("get leases -n kube-node-lease")["items"]}

    for n in kube.nodes():
        name = n["metadata"]["name"]
        issues, row = [], {"node": name, "Ready": cond(n, "Ready")}

        if row["Ready"] != "True":
            issues.append(f"Ready={row['Ready']}")
        for c in (*PRESSURE_CONDITIONS, "NetworkUnavailable"):
            if cond(n, c) == "True":
                issues.append(f"{c}=True")
        taints = [t["key"] for t in n["spec"].get("taints", []) if t["key"].startswith(HEALTH_TAINT_PREFIX)]
        if taints:
            issues.append(f"health taints {taints}")
        if n["spec"].get("unschedulable"):
            issues.append("cordoned")

        lease = leases.get(name)
        if not lease or not lease["spec"].get("renewTime"):
            issues.append("no node lease")
            row["lease"] = "none"
        else:
            age = now - _epoch(lease["spec"]["renewTime"])
            row["lease"] = f"{age}s"
            if age > LEASE_MAX_AGE_S:
                issues.append(f"kubelet heartbeat stale ({age}s)")

        bad_pods = bad_pods_by_node.get(name, [])
        row["pods_not_ready"] = len(bad_pods)
        if bad_pods:
            issues.append(f"{len(bad_pods)} pod(s) not ready: {', '.join(bad_pods[:5])}"
                          + (" ..." if len(bad_pods) > 5 else ""))

        ref = refs.get(name)
        if ref:
            try:
                values, disks = _probe_node_os(kube.shell(ref.public_ip))
                row.update(kubelet=values.get("KUBELET"), containerd=values.get("CONTAINERD"),
                           healthz=values.get("HEALTHZ"),
                           disk=" ".join(f"{m}={pct}%" for m, pct in disks.items()))
                for svc in ("KUBELET", "CONTAINERD"):
                    if values.get(svc) != "active":
                        issues.append(f"{svc.lower()} service {values.get(svc)}")
                if values.get("HEALTHZ") != "ok":
                    issues.append(f"kubelet /healthz={values.get('HEALTHZ')}")
                for mount, pct in disks.items():
                    if pct >= DISK_USAGE_LIMIT_PCT:
                        issues.append(f"disk {mount} at {pct}% (limit {DISK_USAGE_LIMIT_PCT}%)")
            except Exception as e:  # noqa: BLE001
                issues.append(f"SSH probe failed: {e}")
        else:
            row["os_checks"] = "skipped (no SSH address for this node)"

        row["issues"] = issues
        problems += [f"{name}: {i}" for i in issues]
        rows.append(row)

    for endpoint in ("readyz", "livez"):
        out, rc = kube.k(f"get --raw '/{endpoint}?verbose'")
        if rc != 0 or f"{endpoint} check passed" not in out:
            failed = [l.strip() for l in out.splitlines() if l.strip().startswith("[-]")]
            problems.append(f"apiserver /{endpoint} failing: {failed or out.strip()[-200:]}")

    return problems, restarts, rows


def format_health_row(r: dict) -> str:
    parts = [f"{r['node']:<28}", f"Ready={r['Ready']}", f"lease={r.get('lease')}",
             f"pods_not_ready={r['pods_not_ready']}"]
    if "os_checks" in r:
        parts.append(f"os={r['os_checks']}")
    else:
        parts += [f"kubelet={r.get('kubelet')}", f"containerd={r.get('containerd')}",
                  f"healthz={r.get('healthz')}", f"disk[{r.get('disk')}]"]
    parts.append("OK" if not r["issues"] else "ISSUES")
    return "  ".join(parts)


# ── Node recovery after OCI stop/start ───────────────────────────────────────

NODE_RECOVERY_CMDS = [
    "sudo systemctl daemon-reload",
    "sudo systemctl stop consul containerd kubelet && sudo iptables -F",
    "sudo systemctl start consul containerd kubelet",
]


def recover_node_services(kube: "Kube", name: str, public_ip: str, ssh_timeout: int = 600):
    """After an OCI start, the node needs consul/containerd/kubelet restarted with
    iptables flushed before it rejoins cleanly. Waits for SSH (node is still booting)."""
    kube.close_shells()   # any shell to this node from before the stop is dead
    print(f"[regression] waiting for SSH on {name} ({public_ip}) ...")
    wait_until(lambda: kube.shell(public_ip).run("true", timeout=30)[1] == 0,
               ssh_timeout, interval=15, desc=f"SSH on {name} ({public_ip})")
    shell = kube.shell(public_ip)
    for cmd in NODE_RECOVERY_CMDS:
        print(f"[regression]   {name}$ {cmd}")
        out, rc = shell.run(cmd, timeout=300)
        assert rc == 0, f"'{cmd}' failed on {name} (rc={rc}): {out[-500:]}"
    print(f"[regression] {name}: consul/containerd/kubelet restarted, iptables flushed")


# ── OCI helpers ───────────────────────────────────────────────────────────────

def oci_wait_state(vm, ocid: str, state: str, timeout: int = 1200):
    wait_until(lambda: vm.get_instance_state(ocid) == state, timeout, interval=15,
               desc=f"OCI instance ...{ocid[-8:]} -> {state}")


def oci_resize(vm, ocid: str, ocpus: float, mem_gb: float):
    import oci
    vm.compute_client.update_instance(ocid, oci.core.models.UpdateInstanceDetails(
        shape_config=oci.core.models.UpdateInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=mem_gb)))

    def applied():
        i = vm.compute_client.get_instance(ocid).data
        ok = (i.lifecycle_state == "RUNNING"
              and float(i.shape_config.ocpus) == float(ocpus)
              and float(i.shape_config.memory_in_gbs) == float(mem_gb))
        return i if ok else None

    return wait_until(applied, 1800, interval=20, desc=f"OCI shape -> {ocpus} OCPU / {mem_gb} GB")


def _extract_dir(kube: Kube, package_profile) -> str:
    """The extracted package folder on the controller that actually contains radm.

    Mirrors ControllerBringup._extract_package(): the folder name is whatever the
    tar produced, which need not match the tarball name. With --skip-bringup we
    discover it: every <install_dir>/*/ holding an executable radm, preferring
    the one matching --package-url, else the most recently modified (the one an
    upgrade left in use)."""
    known = getattr(package_profile, "_actual_extract_dir", None)
    if known:
        return known
    install_dir = package_profile.install_dir
    out, _ = kube.run(f"for d in $(ls -td {install_dir}/*/ 2>/dev/null); do "
                      f"[ -x \"$d/radm\" ] && echo \"${{d%/}}\"; done")
    candidates = [line.strip() for line in out.splitlines() if line.strip().startswith(install_dir)]
    assert candidates, (f"No extracted package with an executable radm under {install_dir} on the controller "
                        f"-- cannot prepare/join a worker")
    wanted = package_profile.extract_dir
    chosen = wanted if wanted in candidates else candidates[0]
    print(f"[regression] radm folders on controller: {candidates} -> using {chosen}")
    package_profile._actual_extract_dir = chosen
    return chosen


JOIN_ROLES = ("master", "worker")     # join order: etcd membership changes before the worker joins
RADM_JOIN_RE = re.compile(r"^\s*radm join\s+(.+)$", re.M)
LEARNER_RETRY_MARKERS = ("can only promote a learner", "FailedPrecondition")   # same as _ha_join()


TOKEN_RE = re.compile(r"\b([a-z0-9]{6}\.[a-z0-9]{16})\b")
HEX64_RE = re.compile(r"\b([0-9a-f]{64})\b")
# Standard kubeadm discovery hash: SHA-256 of the cluster CA's public key (read-only).
CA_HASH_CMD = ("sudo openssl x509 -pubkey -noout -in /etc/kubernetes/pki/ca.crt | "
               "openssl pkey -pubin -outform der 2>/dev/null | openssl dgst -sha256 -hex | sed 's/^.* //'")


def _join_command(kube: Kube, bringup, extract_dir: str, role: str) -> str:
    """The `radm join` command for a master or worker, with a fresh token.

    Primary (as used manually on the controller):
        radm token create --ttl 2h --print-join-command
        radm join <ip>:6443 --token ... --discovery-token-ca-cert-hash sha256:... --config config.yaml
      worker: used as printed
      master: the same command + --control-plane
      An empty host (`radm join :6443 ...`, seen on shc-228) is filled with node1's IP.
    radm is tried from the package the cluster runs (extract_dir) first, then from PATH.

    Fallbacks, in order, for radm builds without --print-join-command:
      --print-join-master-command / --print-join-worker-command (newer radm), then
      assembling the command from its parts (_assemble_join_args).
    Only bringup's join flags (_radm_flags("join"), e.g. --skip-preflight) are added.
    """
    endpoint = f"{internal_ip(kube.node(STATE['api_node']))}:6443"
    args, source, tried = None, None, []

    for radm in (f"cd {extract_dir} && sudo ./radm", "sudo radm"):
        out, rc = kube.run(f"{radm} token create --ttl 2h --print-join-command 2>&1")
        m = RADM_JOIN_RE.search(out)
        if rc == 0 and m:
            args, source = " ".join(m.group(1).split()), f"`{radm.split('&& ')[-1]} token create --print-join-command`"
            break
        tried.append(f"{radm.split('&& ')[-1]} --print-join-command: rc={rc} {out.strip()[-160:]}")

    if args is None:
        flag = "--print-join-master-command" if role == "master" else "--print-join-worker-command"
        out, rc = kube.run(f"cd {extract_dir} && sudo ./radm token create --ttl 2h {flag} 2>&1")
        m = RADM_JOIN_RE.search(out)
        if rc == 0 and m:
            args, source = " ".join(m.group(1).split()), f"radm {flag}"
        elif "unknown flag" in out:
            args, source = _assemble_join_args(kube, extract_dir, role), "assembled from parts"
        else:
            tried.append(f"radm {flag}: rc={rc} {out.strip()[-160:]}")
            raise AssertionError("Could not get a join command from radm:\n  " + "\n  ".join(tried))

    # `radm join :6443 ...` -> fill the missing host with node1's IP
    first, _, rest = args.partition(" ")
    if first.startswith(":"):
        print(f"[regression] radm printed no host ({first}) -- using {endpoint}")
        args = f"{endpoint} {rest}"

    if role == "master":
        # A control-plane node must share the cluster's CA/sa/front-proxy/etcd certs; without
        # --certificate-key it generates its own CA and the join fails (x509 unknown authority).
        # Documented form: radm join <ip>:6443 --token .. --discovery-token-ca-cert-hash ..
        #                  --control-plane --certificate-key <key> --config config.yaml
        if "--certificate-key" not in args:
            key = _certificate_key(kube, extract_dir)
            args = args.replace(" --config config.yaml", "")
            args += f" --control-plane --certificate-key {key} --config config.yaml"
        elif "--control-plane" not in args:
            args += " --control-plane"
        assert "--control-plane" in args and "--certificate-key" in args, f"incomplete control-plane join: {args}"
    else:
        assert "--control-plane" not in args and "--certificate-key" not in args, \
            f"control-plane join produced for worker: {args}"
    print(f"[regression] {role} join command from {source}")
    return f"cd {extract_dir} && sudo ./radm join {bringup._radm_flags('join')} {args} 2>&1"


def _assemble_join_args(kube: Kube, extract_dir: str, role: str) -> str:
    """For radm without --print-join-*-command: build exactly what newer radm prints.
      endpoint   node1 InternalIP:6443 (the form radm init / newer radm print)
      token      `radm token create --ttl 2h`
      CA hash    sha256 of the cluster CA public key (standard kubeadm method)
      master: --control-plane --certificate-key are added by _join_command()
    """
    out, rc = kube.run(f"cd {extract_dir} && sudo ./radm token create --ttl 2h 2>&1")
    m = TOKEN_RE.search(out)
    assert rc == 0 and m, f"`radm token create --ttl 2h` printed no token:\n{out[-500:]}"
    ca_hash, _ = kube.run(CA_HASH_CMD)
    ca_hash = ca_hash.strip()
    assert re.fullmatch(r"[0-9a-f]{64}", ca_hash), f"could not compute the CA public-key hash: {ca_hash[-200:]!r}"
    endpoint = f"{internal_ip(kube.node(STATE['api_node']))}:6443"
    args = f"{endpoint} --token {m.group(1)} --discovery-token-ca-cert-hash sha256:{ca_hash}"
    return args + " --config config.yaml"   # master: --control-plane/--certificate-key added by caller


CERT_KEY_RE = re.compile(r"--certificate-key\s+([0-9a-f]{64})")


def _certificate_key(kube: Kube, extract_dir: str) -> str:
    """Certificate key for a control-plane join (uploads the cluster's shared certs as the
    encrypted kubeadm-certs Secret, valid 2h). Tried in order:
      1. radm token create --print-join-master-command -- the cluster's radm (extract_dir)
         first, then any other radm on node1 (PATH, other /opt/rafay/* packages). A newer
         radm is used ONLY to issue the token+key; the join itself still runs with the
         cluster's radm. The issuing radm and its version are logged.
      2. kubeadm init phase upload-certs --upload-certs -- only with a kubeadm whose version
         equals the cluster's.
    Never runs any `radm init ...` on node1."""
    install_dir = os.path.dirname(extract_dir.rstrip("/"))
    found, _ = kube.run(f"ls -d {install_dir}/*/radm 2>/dev/null; command -v radm")
    radms = list(dict.fromkeys([f"{extract_dir}/radm", *found.split()]))
    attempts = []
    for radm in radms:
        cmd = f"cd {os.path.dirname(radm)} && sudo ./radm" if radm.startswith(install_dir) else f"sudo {radm}"
        out, rc = kube.run(f"{cmd} token create --ttl 2h --print-join-master-command 2>&1", timeout=120)
        m = CERT_KEY_RE.search(out)
        if rc == 0 and m:
            version, _ = kube.run(f"{cmd} version 2>/dev/null | head -1")
            note = "" if radm == f"{extract_dir}/radm" else " (used only to issue the token/key; join uses the cluster's radm)"
            print(f"[regression] control-plane certificate key from {radm} [{version.strip() or 'version ?'}]{note}")
            return m.group(1)
        attempts.append(f"{radm}: rc={rc} {out.strip().splitlines()[-1][:160] if out.strip() else ''}")

    want = kube.node(STATE["api_node"])["status"]["nodeInfo"]["kubeletVersion"]
    found, _ = kube.run(f"(command -v kubeadm; sudo find {extract_dir} /usr/local/bin /usr/bin -maxdepth 4 "
                        f"-type f -name kubeadm 2>/dev/null) | sort -u")
    for binary in found.split():
        version, _ = kube.run(f"sudo {binary} version -o short 2>/dev/null")
        version = version.strip()
        if version != want:
            attempts.append(f"{binary}: version {version or 'unknown'} != cluster {want} -- not used")
            continue
        out, rc = kube.run(f"sudo {binary} init phase upload-certs --upload-certs 2>&1", timeout=120)
        m = HEX64_RE.search(out)
        if rc == 0 and m:
            print(f"[regression] control-plane certificate key from {binary} ({version})")
            return m.group(1)
        attempts.append(f"{binary}: rc={rc} {out.strip()[-160:]}")
    raise AssertionError("Could not obtain a control-plane certificate key for the master join:\n  "
                         + "\n  ".join(attempts or ["no radm/kubeadm candidates found on the API node"]))


# ── etcd access on the API node ─────────────────────────────────────────────
# Discovered, not assumed: the first method whose `member list` succeeds wins.
#   1. host etcdctl + the exact etcd endpoints/certs kube-apiserver itself uses
#      (from its static-pod manifest) -- works for stacked and external etcd
#   2. etcdctl inside the etcd static pod, kubeadm cert layout
#   3. etcdctl inside the running etcd container via crictl on the host -- for when
#      kubelet has lost track of the container and `kubectl exec` fails with
#      'container not found ("etcd")' although etcd itself is serving

POD_ETCD_CERTS = (
    ("/etc/kubernetes/pki/etcd/healthcheck-client.crt", "/etc/kubernetes/pki/etcd/healthcheck-client.key"),
    ("/etc/kubernetes/pki/etcd/server.crt", "/etc/kubernetes/pki/etcd/server.key"),
)


def _etcdctl_candidates(kube: Kube) -> list:
    candidates = []
    out, _ = kube.run("sudo grep -hoE -- '--etcd-(servers|cafile|certfile|keyfile)=\\S+' "
                      "/etc/kubernetes/manifests/kube-apiserver.yaml 2>/dev/null")
    flags = dict(re.findall(r"--etcd-(servers|cafile|certfile|keyfile)=(\S+)", out))
    found, _ = kube.run("command -v etcdctl || sudo find /usr/local/bin /usr/bin /opt/rafay "
                        "-maxdepth 4 -type f -name etcdctl 2>/dev/null | head -1")
    binary = found.strip().splitlines()[0] if found.strip() else ""
    if binary and len(flags) == 4:
        candidates.append((
            f"host {binary} with kube-apiserver's etcd flags",
            f"sudo ETCDCTL_API=3 {binary} --endpoints={flags['servers']} --cacert={flags['cafile']} "
            f"--cert={flags['certfile']} --key={flags['keyfile']}",
        ))
    try:
        pods = kube.kjson(f"get pods -n kube-system -l component=etcd "
                          f"--field-selector spec.nodeName={STATE['api_node']}")["items"]
    except Exception:  # noqa: BLE001
        pods = []
    for pod in (p["metadata"]["name"] for p in pods):
        for cert, key in POD_ETCD_CERTS:
            candidates.append((
                f"kubectl exec {pod} ({os.path.basename(cert)})",
                f"kubectl -n kube-system exec {pod} -- etcdctl --endpoints=https://127.0.0.1:2379 "
                f"--cacert=/etc/kubernetes/pki/etcd/ca.crt --cert={cert} --key={key}",
            ))
    ctr_out, _ = kube.run("sudo crictl ps --name '^etcd$' --state Running -q 2>/dev/null | head -1")
    container = ctr_out.strip()
    if container:
        for cert, key in POD_ETCD_CERTS:
            candidates.append((
                f"crictl exec {container[:13]} ({os.path.basename(cert)})",
                f"sudo crictl exec {container} etcdctl --endpoints=https://127.0.0.1:2379 "
                f"--cacert=/etc/kubernetes/pki/etcd/ca.crt --cert={cert} --key={key}",
            ))
    if not candidates:
        candidates.append(("(nothing found)", ""))
    STATE["etcd_discovery"] = (f"apiserver etcd flags={flags or 'none'}; host etcdctl={binary or 'none'}; "
                               f"etcd pods on {STATE['api_node']}={[p['metadata']['name'] for p in pods] or 'none'}; "
                               f"running etcd container (crictl)={container[:13] or 'none'}")
    return candidates


def _etcdctl_prefix(kube: Kube) -> str:
    if STATE.get("etcdctl"):
        return STATE["etcdctl"]
    attempts = []
    for label, prefix in _etcdctl_candidates(kube):
        if not prefix:
            continue
        out, rc = kube.run(f"{prefix} member list 2>&1", timeout=60)
        if rc == 0:
            STATE["etcdctl"] = prefix
            print(f"[regression] etcd access: {label}")
            return prefix
        attempts.append(f"{label}: rc={rc} {out.strip()[-250:]}")
    raise RuntimeError(
        f"No working etcdctl access on {STATE['api_node']}.\n  found: {STATE.get('etcd_discovery')}\n  tried:\n    "
        + ("\n    ".join(attempts) or "nothing usable"))


def etcdctl(kube: Kube, args: str, json_out: bool = False) -> tuple:
    redirect = "2>/dev/null" if json_out else "2>&1"
    return kube.run(f"{_etcdctl_prefix(kube)} {args} {redirect}", timeout=60)


def etcd_members(kube: Kube) -> list:
    out, rc = etcdctl(kube, "member list -w json", json_out=True)
    if rc != 0 or not out.strip():
        err, _ = etcdctl(kube, "member list")
        raise RuntimeError(f"etcdctl member list failed (rc={rc}): {err[-300:]}")
    return json.loads(out).get("members", [])


def etcd_unhealthy_endpoints(kube: Kube) -> list:
    out, rc = etcdctl(kube, "endpoint health --cluster -w json", json_out=True)
    try:
        return [e.get("endpoint") for e in json.loads(out) if not e.get("health")]
    except ValueError:
        return [f"endpoint health failed (rc={rc}): {out[-200:]}"]


def _remove_etcd_members(kube: Kube, name: Optional[str], private_ips: set) -> list:
    """Remove the etcd member(s) belonging to a node this suite joined -- matched by
    node name or peer IP (catches a member that was added but never started).
    Never touches a member that was there before the suite ran."""
    baseline = STATE.get("etcd_baseline") or set()
    removed = []
    for m in etcd_members(kube):
        mname = m.get("name", "")
        if mname and mname in baseline:
            continue
        peer_hit = any(f"//{ip}:" in url for ip in private_ips for url in m.get("peerURLs", []))
        if (name and mname == name) or peer_hit:
            out, rc = etcdctl(kube, f"member remove {m['ID']:x}")
            assert rc == 0, f"etcdctl member remove {m['ID']:x} ({mname or 'unstarted'}) failed: {out[-300:]}"
            removed.append(mname or f"{m['ID']:x} (unstarted)")
    return removed


def _public_key_file_for(private_key_path: str) -> str:
    """Write the public half of the private key the suite connects with, so the
    worker is authorized for exactly that key (dev.yaml's ssh_public_key may
    belong to a different key pair)."""
    import tempfile
    import paramiko
    last_err = None
    for key_cls in (paramiko.RSAKey, paramiko.Ed25519Key, paramiko.ECDSAKey):
        try:
            key = key_cls.from_private_key_file(private_key_path)
            break
        except Exception as e:  # noqa: BLE001
            last_err = e
    else:
        raise ValueError(f"Cannot load private key {private_key_path}: {last_err}")
    fd, path = tempfile.mkstemp(prefix="regress-worker-", suffix=".pub")
    with os.fdopen(fd, "w") as f:
        f.write(f"{key.get_name()} {key.get_base64()} controller-regression\n")
    return path


def _launch_node(vm, worker: dict):
    """Same launch as OCIVMManager.create_instance() minus the data volume
    (bringup never mounts it, and create_volume may not be permitted).
    Records the instance id in `worker` immediately so teardown can always
    terminate it, even if waiting for RUNNING fails."""
    import oci
    p = vm.profile
    p.validate()
    shape_config = None
    if "flex" in p.shape.lower():
        shape_config = oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=p.ocpus, memory_in_gbs=p.memory_gb)
    details = oci.core.models.LaunchInstanceDetails(
        compartment_id=p.compartment_id,
        availability_domain=p.availability_domain,
        display_name=p.display_name,
        image_id=p.image_id,
        shape=p.shape,
        shape_config=shape_config,
        source_details=oci.core.models.InstanceSourceViaImageDetails(
            image_id=p.image_id, boot_volume_size_in_gbs=p.boot_volume_gb),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=p.subnet_id, assign_public_ip=True),
        metadata={"ssh_authorized_keys": vm._read_public_key()},
        freeform_tags=p.tags or {},
    )
    worker["instance_id"] = vm.compute_client.launch_instance(details).data.id
    print(f"[regression] launched {p.display_name} ({worker['instance_id']})")
    vm._wait_for_running(worker["instance_id"])
    worker["public_ip"] = vm._get_public_ip(worker["instance_id"])
    print(f"[regression] {p.display_name} RUNNING -- public IP {worker['public_ip']}")


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def kube(ssh_client, controller_profile):
    k = Kube(ssh_client, controller_profile.user, controller_profile.ssh_key)
    yield k
    k.close_shells()
    try:  # leave the session ssh_client usable for whatever runs after this module
        _ensure_connected(ssh_client, retries=4, retry_interval=15)
    except Exception as e:  # noqa: BLE001
        print(f"[regression] WARNING: could not re-establish controller SSH: {e}")


@pytest.fixture(scope="module", autouse=True)
def _api_node(kube):
    """The node kubectl runs on -- never drained, deleted or shut down."""
    refs = resolve_nodes(kube, [kube.ssh.host])
    if not refs:
        pytest.fail(f"Could not map controller {kube.ssh.host} to a Kubernetes node")
    STATE["api_node"] = next(iter(refs))


@pytest.fixture(scope="module", autouse=True)
def _preflight_health(kube, _api_node):
    """fix 1: refuse to start a 2-hour run on a cluster that is already unhealthy.
    Waits up to PREFLIGHT_TIMEOUT for it to settle, then stops the run with the list.
    Bypass (e.g. to reproduce on a known-bad cluster): REGRESSION_SKIP_PREFLIGHT=1."""
    if os.environ.get("REGRESSION_SKIP_PREFLIGHT") == "1":
        print("[regression] preflight: SKIPPED (REGRESSION_SKIP_PREFLIGHT=1)")
        return
    try:
        STATE["controller_ocid"] = instance_ocid(kube.shell(kube.ssh.host))
    except Exception as e:  # noqa: BLE001 -- only needed for evidence if the controller dies later
        print(f"[regression] WARNING: could not read the controller's OCI instance id ({e})")
    print("[regression] preflight: checking nodes, etcd, OpenBao and all pods ...")
    node_probs, bad_pods = wait_cluster_health(kube, PREFLIGHT_TIMEOUT, PREFLIGHT_TIMEOUT, "preflight")
    from lib.controller import pod_triage
    reasons = STATE.get("unschedulable_reasons", {})
    problems = node_probs + [f"pod not healthy: {e}" + (f" -- scheduler: {reasons[e]}" if reasons.get(e) else "")
                             for e in bad_pods.values()]
    STATE["preflight_allowed"] = sorted(kube.allowed_unschedulable)
    if problems:
        # Reported by test_00_preflight as a FAILED test (with this text), and every other
        # test skips with a pointer to it -- instead of pytest.exit(), which showed the suite
        # as "Skipped, 0s" in Allure and swallowed the session's FAILURES section.
        details = []
        for e in list(bad_pods.values())[:10]:
            if "phase=Pending" in e:
                ns, pn = e.split(" ", 1)[0].split("/", 1)
                details.append(f"── {ns}/{pn} ──\n{pod_triage.describe_pod(kube.run, ns, pn)}")
        STATE["preflight_details"] = "\n\n".join(details)
        msg = ("PREFLIGHT FAILED -- the cluster was unhealthy before any test ran, so results would be "
               "misleading. Fix these (or set REGRESSION_SKIP_PREFLIGHT=1 to run anyway):\n  - "
               + "\n  - ".join(problems))
        STATE["preflight_problems"] = msg
        print(f"[regression] {msg}")
        if STATE["preflight_details"]:
            print(STATE["preflight_details"])
        return
    print("[regression] preflight: OK -- all nodes Ready, etcd healthy, OpenBao unsealed, all pods healthy")


@pytest.fixture(autouse=True)
def _test_logging(request, kube):
    """Per test: start a fresh command transcript; afterwards attach it to Allure,
    plus a failure snapshot if the test failed (conftest records rep_call)."""
    _TRANSCRIPT.clear()
    STATE.pop("last_target", None)
    if STATE.get("controller_down"):
        pytest.skip(STATE["controller_down"])
    yield
    rep = getattr(request.node, "rep_call", None)
    if _TRANSCRIPT:
        attach_output(None, f"commands run ({len(_TRANSCRIPT)})", _format_transcript())
    if rep is not None and rep.failed:
        _check_controller(request, kube, request.node.name)
        if not STATE.get("controller_down"):
            _attach_failure_snapshot(kube)


CONTROLLER_PROBE_ATTEMPTS = 3          # x ~20s: a dead controller is declared after ~1 min, not 4 x 11 min
CONSOLE_HISTORY_BYTES = 200_000


def _controller_alive(kube: "Kube") -> bool:
    """Fast, independent probe: fresh TCP+SSH connection and a trivial command."""
    from lib.ssh.ssh_client import SSHClient
    for attempt in range(1, CONTROLLER_PROBE_ATTEMPTS + 1):
        probe = SSHClient(host=kube.ssh.host, user=kube.user, key_path=kube.key_path)
        try:
            probe.connect(retries=1, retry_interval=0)
            out, rc = _run_to_eof_raw(probe, "echo alive", 20)
            if rc == 0 and "alive" in out:
                return True
        except Exception as e:  # noqa: BLE001
            print(f"[regression] controller probe {attempt}/{CONTROLLER_PROBE_ATTEMPTS}: {type(e).__name__}: {e}")
        finally:
            try:
                probe.disconnect()
            except Exception:  # noqa: BLE001
                pass
        time.sleep(10)
    return False


def _capture_controller_evidence(request, kube: "Kube", when: str):
    """The controller stopped answering: save what OCI can still tell us (the VM's
    serial console log, its lifecycle state, CPU/memory metrics for the last hour)
    before teardown destroys it. Never raises."""
    import oci
    parts = [f"controller {kube.ssh.host} stopped answering SSH {when}"]
    ocid = STATE.get("controller_ocid")
    if not ocid:
        parts.append("controller OCID unknown (recorded at preflight) -- no OCI evidence collected")
        attach_output(None, "controller unreachable -- evidence", "\n".join(parts))
        return
    try:
        vm = request.getfixturevalue("oci_vm")
    except Exception as e:  # noqa: BLE001
        parts.append(f"no OCI client ({e})")
        attach_output(None, "controller unreachable -- evidence", "\n".join(parts))
        return
    try:
        parts.append(f"OCI lifecycle state: {vm.compute_client.get_instance(ocid).data.lifecycle_state}")
    except Exception as e:  # noqa: BLE001
        parts.append(f"OCI lifecycle state: could not read ({e})")
    try:
        hist = vm.compute_client.capture_console_history(
            oci.core.models.CaptureConsoleHistoryDetails(instance_id=ocid)).data
        wait_until(lambda: vm.compute_client.get_console_history(hist.id).data.lifecycle_state == "SUCCEEDED",
                   180, interval=10, desc="OCI console history captured")
        content = vm.compute_client.get_console_history_content(hist.id, length=CONSOLE_HISTORY_BYTES).data
        content = content.decode("utf-8", "replace") if isinstance(content, bytes) else str(content)
        attach_output(None, "controller serial console (OCI console history)", content)
        parts.append(f"serial console: attached ({len(content)} chars) -- look for 'Out of memory', "
                     f"'hung_task', 'soft lockup', 'blocked for more than'")
    except Exception as e:  # noqa: BLE001
        parts.append(f"serial console: could not capture ({type(e).__name__}: {e})")
    try:
        mon = oci.monitoring.MonitoringClient(getattr(vm, "_oci_config", None) or oci.config.from_file())
        end = datetime.datetime.now(datetime.timezone.utc)
        for metric in ("CpuUtilization", "MemoryUtilization", "NetworksBytesIn"):
            data = mon.summarize_metrics_data(
                compartment_id=vm.profile.compartment_id,
                summarize_metrics_data_details=oci.monitoring.models.SummarizeMetricsDataDetails(
                    namespace="oci_computeagent", query=f'{metric}[1m]{{resourceId = "{ocid}"}}.mean()',
                    start_time=end - datetime.timedelta(hours=1), end_time=end)).data
            points = [f"{p.timestamp:%H:%M} {p.value:.1f}" for d in data for p in d.aggregated_datapoints][-20:]
            parts.append(f"{metric} (last 20 min): " + (", ".join(points) or "no data"))
    except Exception as e:  # noqa: BLE001
        parts.append(f"OCI metrics: could not read ({type(e).__name__}: {e})")
    attach_output(None, "controller unreachable -- evidence", "\n".join(parts))
    print("[regression] " + "\n[regression] ".join(parts))


def _check_controller(request, kube: "Kube", test: str):
    """After a failed test: is the controller itself gone? If so, record it once,
    capture evidence, and (optionally) keep the VM for debugging. Later tests skip."""
    if STATE.get("controller_down") or _controller_alive(kube):
        return
    STATE["controller_down"] = f"controller {kube.ssh.host} unreachable since {test} ({time.strftime('%H:%M:%S')})"
    print(f"[regression] !!! {STATE['controller_down']} -- skipping the remaining tests")
    _capture_controller_evidence(request, kube, f"during {test}")
    if os.environ.get("SHC_KEEP_DEAD_CONTROLLER", "").strip().lower() in ("1", "true", "yes"):
        request.session._keep_vm = True   # conftest's ssh_client teardown then skips DNS delete + terraform destroy
        print(f"[regression] SHC_KEEP_DEAD_CONTROLLER: controller VM kept for debugging -- destroy it by hand")


def _joined_node_by_name(name: str) -> Optional[dict]:
    for role in JOIN_ROLES:
        node = STATE.get(role)
        if node and node.get("instance_id") and STATE.get(f"{role}_node") == name:
            return node
    return None


def _rescue_or_quarantine(kube: "Kube", t: "NodeRef", test: str):
    """A failed disruptive test left its target NotReady. If the target is a node this
    suite joined (disposable), hard-reset it through OCI and bring it back. If that
    fails -- or it's an original node, which is never reset -- quarantine it: later
    tests ignore it instead of each waiting GATE_NODE_SETTLE_TIMEOUT for it and skipping."""
    try:
        if is_ready(kube.node(t.name)):
            return
    except Exception:  # noqa: BLE001
        pass
    joined = _joined_node_by_name(t.name)
    if joined:
        try:
            with step(f"rescue {t.name}: OCI hard reset (left NotReady by {test})"):
                joined["vm"].compute_client.instance_action(joined["instance_id"], "RESET")
                oci_wait_state(joined["vm"], joined["instance_id"], "RUNNING")
                kube.drop_connections()
                recover_node_services(kube, t.name, t.public_ip)
                pending = STATE.get("pending_kubelet_restore", {}).pop(t.name, None)
                if pending:
                    cfg, bak = pending
                    kube.shell(t.public_ip).run(f"sudo cp -p {bak} {cfg} && sudo systemctl restart kubelet", timeout=120)
                    print(f"[regression] {t.name}: original kubelet config restored after reset")
                kube.wait_ready(t.name)
            print(f"[regression] {t.name} recovered by OCI reset after {test}")
            return
        except Exception as e:  # noqa: BLE001
            print(f"[regression] rescue of {t.name} failed: {type(e).__name__}: {e}")
    else:
        print(f"[regression] {t.name} is an original controller node -- not resetting it")
    STATE.setdefault("quarantined", set()).add(t.name)
    print(f"[regression] {t.name} QUARANTINED after {test}: later tests ignore it instead of waiting for it")


@pytest.fixture(autouse=True)
def _disruption_guard(request, kube, _test_logging):
    """fix 3 + fix 2, around every disruptive test:
      - before: wait for node-level health; if the cluster is still broken, SKIP and name
        the test that left it that way (instead of failing for someone else's damage)
      - pods still unhealthy after a short settle become this test's baseline: reported
        as pre-existing and not counted against it (test_10 reuses test_09's baseline)."""
    test = request.node.name.split("[")[0]
    prefix = test[:7]
    if STATE.get("preflight_problems") and prefix != "test_00":
        pytest.skip("preflight failed -- see test_00_preflight for the reason")
    kube.baseline = {}
    if prefix == "test_10":
        kube.baseline = STATE.get("baseline_test_09", {})
    elif prefix in GATED_TESTS:
        last = STATE.get("last_disruptive")
        culprit = f"after {last}" if last else "before the first disruptive test"
        if not _controller_alive(kube):
            _check_controller(request, kube, f"before {test}")
            pytest.skip(STATE.get("controller_down") or "controller unreachable")
        node_probs, bad = wait_cluster_health(kube, GATE_NODE_SETTLE_TIMEOUT, GATE_POD_SETTLE_TIMEOUT, test)
        if node_probs:
            pytest.skip(f"cluster left unhealthy {culprit} -- not running {test} on a broken cluster: "
                        + "; ".join(node_probs))
        if bad:
            print(f"[regression] {test}: {len(bad)} pod(s) already unhealthy {culprit} -- baselined, "
                  f"reported as pre-existing and not counted against this test: {list(bad.values())}")
        kube.baseline = bad
        if prefix == "test_09":
            STATE["baseline_test_09"] = bad
    yield
    if prefix in GATED_TESTS or prefix == "test_10":
        STATE["last_disruptive"] = test
        rep = getattr(request.node, "rep_call", None)
        t = STATE.get("last_target")
        if rep is not None and rep.failed and t is not None:
            _check_controller(request, kube, test)
            if not STATE.get("controller_down"):   # rescuing a node needs a working controller
                _rescue_or_quarantine(kube, t, test)
    kube.baseline = {}


@pytest.fixture(scope="module")
def oci_vm(oci_profile_fixture):
    if not oci_profile_fixture:
        pytest.skip("No OCI profile (dev.yaml oci section) -- OCI-console tests need it")
    from lib.oci.vm_manager import OCIVMManager
    return OCIVMManager(oci_profile_fixture)


def _join_node_profile(role: str, oci_profile, controller_profile, build_no) -> "dataclasses.dataclass":
    """OCI profile for a join node: master MASTER_OCPUS with the controller's memory,
    worker WORKER_*; owner tag + names as before."""
    tags = dict(oci_profile.tags or {})
    if os.environ.get("TRIGGERED_BY_EMAIL"):
        tags["owner"] = os.environ["TRIGGERED_BY_EMAIL"]
    ocpus, mem = ((MASTER_OCPUS, float(controller_profile.memory_gb)) if role == "master"
                  else (WORKER_OCPUS, WORKER_MEMORY_GB))
    return dataclasses.replace(oci_profile, ocpus=ocpus, memory_gb=mem, tags=tags,
                               display_name=f"{oci_profile.resolve_display_name(build_no)}-regress-{role}",
                               ssh_public_key=_public_key_file_for(controller_profile.ssh_key))


def prefetch_join_nodes(controller_profile, package_profile, oci_profile, build_no) -> None:
    """SHC_PREFETCH_JOIN_NODES: runs in a background thread from session start (see
    conftest._join_node_prefetch and lib/controller/join_prefetch.py). Launches the
    master + worker join VMs and downloads + extracts the package on them while the
    controller installs, so the presigned URL is still valid and test_03 doesn't
    wait for a 61 GB download. config.yaml is written later by regression_nodes.
    Node dicts go into join_prefetch.REGISTRY["nodes"] as soon as they exist, so
    the session teardown can always terminate what was launched."""
    from concurrent.futures import ThreadPoolExecutor
    from lib.oci.vm_manager import OCIVMManager
    from lib.controller.bringup import ControllerBringup
    from lib.controller import join_prefetch

    print(f"[prefetch] preparing join nodes in the background "
          f"(package URL {join_prefetch.describe_expiry(package_profile.url)})")
    bringup = ControllerBringup(ssh_client=None, controller_profile=controller_profile,
                                package_profile=package_profile, oci_profile=oci_profile)
    bringup.extract_dir = package_profile.extract_dir
    nodes = join_prefetch.REGISTRY["nodes"]
    for role in JOIN_ROLES:
        nodes[role] = {"role": role, "vm": OCIVMManager(_join_node_profile(role, oci_profile, controller_profile, build_no)),
                       "instance_id": None, "public_ip": None, "private_ips": set(), "prefetched": True}

    def prepare(node):
        start = time.time()
        try:
            _launch_node(node["vm"], node)
            source = None
            if join_prefetch.copy_enabled():
                # SHC_COPY_PACKAGE_FROM_CONTROLLER: wait for the controller's own S3 download,
                # then copy over the private network (one S3 download per run instead of three).
                source = join_prefetch.wait_for_controller_package()
            if source:
                try:
                    bringup._setup_one_secondary_node(f"-{node['role']}", node["public_ip"], node["instance_id"],
                                                      None, None, download_url=source)
                except Exception as e:  # noqa: BLE001
                    print(f"[prefetch] {node['role']}: copy from the controller failed ({e}) -- falling back to S3")
                    source = None
            if not source:
                bringup._setup_one_secondary_node(f"-{node['role']}", node["public_ip"], node["instance_id"],
                                                  None, None)
            print(f"[prefetch] {node['role']} ready for join in {time.time() - start:.0f}s")
        except Exception as e:  # noqa: BLE001 -- regression_nodes retries / reports it
            node["prefetch_error"] = f"{type(e).__name__}: {e}"
            print(f"[prefetch] {node['role']} preparation FAILED (test_03 will retry): {node['prefetch_error']}")

    with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
        list(pool.map(prepare, nodes.values()))


@pytest.fixture(scope="module")
def regression_nodes(request, kube, oci_vm, oci_profile_fixture, controller_profile, package_profile):
    """
    One master (control-plane) and one worker VM, launched and prepared IN PARALLEL
    exactly like HA secondaries (_setup_one_secondary_node), ready for `radm join`.
    Yields {"master": {...}, "worker": {...}}; a node whose preparation failed has
    an "error" key instead of failing the whole fixture (same attempt-every-node
    pattern as _setup_secondary_nodes).

    Master uses MASTER_OCPUS with the controller's memory; worker uses WORKER_* above.
    """
    if STATE.get("preflight_problems"):
        pytest.skip("preflight failed -- see test_00_preflight for the reason (no VMs launched)")
    from concurrent.futures import ThreadPoolExecutor
    from lib.oci.vm_manager import OCIVMManager
    from lib.controller.bringup import ControllerBringup

    # Everything that can fail on the controller side is checked before launching VMs.
    extract_dir = _extract_dir(kube, package_profile)
    config_path = f"{extract_dir}/config.yaml"
    config_content, rc = kube.run(f"sudo cat {config_path}")
    assert rc == 0, f"Could not read {config_path} on the controller: {config_content[-200:]}"
    # A master is only joined if etcd is reachable: without a baseline member list the
    # suite could not verify the join or guarantee cleanup on this controller.
    roles = list(JOIN_ROLES)
    etcd_error = None
    try:
        STATE["etcd_baseline"] = {m.get("name") for m in etcd_members(kube)}
        print(f"[regression] etcd members before join: {sorted(STATE['etcd_baseline'])}")
    except RuntimeError as e:
        etcd_error = str(e)
        roles.remove("master")
        print(f"[regression] master join SKIPPED -- etcd not reachable:\n{etcd_error}")

    build_no = request.config.getoption("--build-no") or os.environ.get("BUILD_NUMBER") or "local"
    from lib.controller import join_prefetch
    prefetched = join_prefetch.wait() if join_prefetch.enabled() else {}
    if join_prefetch.REGISTRY.get("error"):
        print(f"[regression] background preparation crashed ({join_prefetch.REGISTRY['error']}) "
              f"-- preparing join nodes now instead")

    bringup = ControllerBringup(
        ssh_client=kube.ssh,
        controller_profile=controller_profile,
        package_profile=package_profile,
        oci_profile=oci_profile_fixture,
    )
    bringup.extract_dir = extract_dir
    encoded_config = base64.b64encode(config_content.encode()).decode()

    nodes = {}
    if etcd_error:
        # A master the background job already launched is kept in `nodes` so the
        # teardown below terminates it.
        nodes["master"] = STATE["master"] = dict(prefetched.get("master") or {"role": "master", "instance_id": None,
                                                                              "public_ip": None})
        nodes["master"]["error"] = (f"not joined -- etcd not reachable, cannot verify or safely clean up a "
                                    f"control-plane join:\n{etcd_error}")
        if prefetched.get("master"):
            prefetched["master"]["owned_by_suite"] = True
    for role in roles:
        node = prefetched.get(role)
        if node is None:
            node = {"role": role, "vm": OCIVMManager(_join_node_profile(role, oci_profile_fixture,
                                                                        controller_profile, build_no)),
                    "instance_id": None, "public_ip": None, "private_ips": set()}
        node.update(bringup=bringup, extract_dir=extract_dir, owned_by_suite=True)
        nodes[role] = STATE[role] = node

    def prepare(node):
        if node.get("prefetch_error"):
            print(f"[regression] {node['role']}: background preparation had failed "
                  f"({node['prefetch_error']}) -- retrying here")
        if not node.get("instance_id"):
            _launch_node(node["vm"], node)
        elif not node.get("public_ip"):
            raise AssertionError(f"{node['role']} VM {node['instance_id']} was launched in the background "
                                 f"but never reached RUNNING: {node.get('prefetch_error')}")
        # Prefetched node: package already extracted, so this only writes config.yaml.
        bringup._setup_one_secondary_node(f"-{node['role']}", node["public_ip"], node["instance_id"],
                                          config_path, encoded_config)

    try:
        with ThreadPoolExecutor(max_workers=len(roles)) as pool:
            futures = {role: pool.submit(prepare, nodes[role]) for role in roles}
        if join_prefetch.copy_enabled():
            join_prefetch.stop_controller_share(kube.run)   # both nodes have their copy (or used S3)
        for role, future in futures.items():
            if future.exception():
                nodes[role]["error"] = f"{type(future.exception()).__name__}: {future.exception()}"
                print(f"[regression] {role} preparation FAILED: {nodes[role]['error']}")
        yield nodes
    finally:
        for node in nodes.values():
            _teardown_joined_node(request, kube, node)


def _teardown_joined_node(request, kube: Kube, node: dict):
    """Leave the controller exactly as found: drain, remove any etcd member this
    suite added (even after a half-finished join), terminate, delete the Node."""
    import oci
    if not node.get("instance_id") or node.get("torn_down"):
        return
    role, vm = node["role"], node["vm"]
    name = STATE.get(f"{role}_node")
    if name and request.config.getoption("--keep-vm"):
        node["torn_down"] = True   # kept on purpose: the session finalizer must not terminate it either
        print(f"[regression] --keep-vm: leaving {role} {name} ({node['public_ip']}) joined")
        return

    # 1) Cluster side (needs the controller) -- best effort. A dead controller must
    #    never stop step 2: build #5 leaked both join VMs exactly that way.
    if STATE.get("controller_down"):
        print(f"[regression] controller unreachable -- skipping drain/etcd cleanup for {role}, terminating the VM")
    else:
        try:
            if name and kube.node_exists(name):
                kube.k(f"drain {name} --ignore-daemonsets --delete-emptydir-data --force --timeout=300s", timeout=360)
            if role == "master":
                removed = _remove_etcd_members(kube, name, node.get("private_ips") or set())
                if removed:
                    print(f"[regression] teardown removed etcd member(s): {removed}")
        except Exception as e:  # noqa: BLE001
            print(f"[regression] WARNING: {role} cluster-side cleanup incomplete ({e}) -- check "
                  f"`kubectl get nodes` / `etcdctl member list` on the controller; terminating the VM anyway")

    # 2) The VM -- ALWAYS, independent of the controller.
    volume_ids = []
    try:
        attachments = oci.pagination.list_call_get_all_results(
            vm.compute_client.list_volume_attachments,
            compartment_id=vm.profile.compartment_id, instance_id=node["instance_id"],
        ).data
        volume_ids = [a.volume_id for a in attachments if a.lifecycle_state in ("ATTACHING", "ATTACHED")]
    except Exception as e:  # noqa: BLE001
        print(f"[regression] WARNING: could not list volumes of {node['instance_id']} ({e})")
    try:
        vm.terminate_instance(node["instance_id"], wait=True)
        node["torn_down"] = True   # only now: otherwise conftest's session finalizer retries the terminate
        print(f"[regression] {role} VM {node['instance_id']} terminated")
    except Exception as e:  # noqa: BLE001
        print(f"[regression] ERROR: {role} VM NOT terminated ({e}) -- the session finalizer retries; "
              f"if it is still there afterwards, terminate {node['instance_id']} in OCI")
        return

    # 3) Leftovers -- best effort.
    if name and not STATE.get("controller_down"):
        try:
            if kube.node_exists(name):
                kube.k(f"delete node {name}")
        except Exception as e:  # noqa: BLE001
            print(f"[regression] WARNING: could not delete Node {name} ({e})")
    for vol in volume_ids:
        try:
            wait_until(lambda: vm.blockstorage_client.delete_volume(vol) or True, 300, interval=20,
                       desc=f"delete data volume {vol}")
        except TimeoutError as e:
            print(f"[regression] WARNING: {e} -- delete it manually")


def _join_node(kube: Kube, node: dict, pri_ip: str, extras) -> str:
    """Prereqs + `radm join` (master: with _ha_join()'s learner retry, then kubeconfig
    like _setup_kubeconfig_on_secondary). Returns the registered node name."""
    role = node["role"]
    shell = kube.shell(node["public_ip"])
    node["private_ips"] = set(shell.run("hostname -I")[0].split())

    out, _ = shell.run(JOIN_PREREQ_CMD.format(pri_ip=pri_ip), timeout=60)
    assert "PREREQ_DONE" in out, f"join prerequisites failed: {out[-300:]}"

    join_cmd = _join_command(kube, node["bringup"], node["extract_dir"], role)
    print(f"[regression] {role} $ {join_cmd}")
    attempts = 3 if role == "master" else 1
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            print(f"[regression] {role}: etcd learner not ready, retry {attempt}/{attempts} in 30s ...")
            time.sleep(30)
        out, rc = kube.shell(node["public_ip"]).run_stream(join_cmd, timeout=1800, prefix=f"[radm join {role}]")
        if rc == 0 or not any(marker in out for marker in LEARNER_RETRY_MARKERS):
            break
    attach_output(extras, f"radm join ({role})", out[-20000:])
    assert rc == 0, f"radm join failed (attempt {attempt}/{attempts}) -- see output above"
    # fix 4: record the join the moment radm succeeds, so a later problem (kubeconfig,
    # registration wait, controller SSH) cannot hide this node from test_04/test_13/teardown.
    # kubeadm registers the Node under the hostname; replaced by the real name below.
    hostname = shell.run("hostname")[0].strip().lower()
    node["name"] = STATE[f"{role}_node"] = hostname
    print(f"[regression] {role}: radm join succeeded -- recorded as {hostname}")

    if role == "master":
        node["bringup"]._setup_kubeconfig_on_secondary(f"-{role}", node["public_ip"])

    joined = wait_until(lambda: next((n for n in kube.nodes() if internal_ip(n) in node["private_ips"]), None),
                        600, desc=f"{role} Node object to register")
    node["name"] = STATE[f"{role}_node"] = joined["metadata"]["name"]
    print(f"[regression] {role} joined as {node['name']}")
    return node["name"]


def _join_config_problems(kube: Kube, role: str, name: str) -> list:
    """Joined node must run the same stack as the control plane and have the right role."""
    api = kube.node(STATE["api_node"])
    n = kube.node(name)
    problems = []
    ref, info = api["status"]["nodeInfo"], n["status"]["nodeInfo"]
    for k in ("kubeletVersion", "containerRuntimeVersion", "architecture", "operatingSystem", "osImage"):
        if info.get(k) != ref.get(k):
            problems.append(f"{k}={info.get(k)!r}, control plane has {ref.get(k)!r}")
    if role == "master":
        if not is_control_plane(n):
            problems.append("not labelled as control-plane")
        role_taints = lambda node: {t["key"] for t in node["spec"].get("taints", [])  # noqa: E731
                                    if not t["key"].startswith(HEALTH_TAINT_PREFIX)}
        if role_taints(n) != role_taints(api):
            problems.append(f"taints {sorted(role_taints(n))} differ from {STATE['api_node']}'s "
                            f"{sorted(role_taints(api))}")
    elif is_control_plane(n):
        problems.append("joined as control-plane, expected worker")
    return [f"{role} {name}: {p}" for p in problems]


def _control_plane_problems(kube: Kube, name: str) -> list:
    """New master runs every control-plane static pod node1 runs, and is a healthy
    VOTING etcd member. A member stuck as learner is reported, not promoted: same
    rule as _ha_join() -- it is a radm product bug (seen on shc-127), not test code
    to work around."""
    problems = []
    api = STATE["api_node"]
    cp_pods = kube.kjson(f"get pods -n kube-system -l tier=control-plane --field-selector spec.nodeName={api}")["items"]
    components = sorted({p["metadata"]["labels"].get("component") for p in cp_pods} - {None}) or \
        ["etcd", "kube-apiserver", "kube-controller-manager", "kube-scheduler"]

    not_running: list = []

    def static_pods_running():
        nonlocal not_running
        not_running = []
        for comp in components:
            p = kube.kjson(f"get pod {comp}-{name} -n kube-system --ignore-not-found")
            ok = bool(p) and p["status"].get("phase") == "Running" and \
                all(c.get("ready") for c in p["status"].get("containerStatuses", []))
            if not ok:
                not_running.append(f"{comp}-{name}")
        return not not_running

    try:
        wait_until(static_pods_running, 600, interval=15, desc=f"control-plane pods {components} Running on {name}")
    except TimeoutError:
        problems.append(f"control-plane pods not Running/ready: {not_running or components}")

    if "etcd" in components:
        def member():
            return next((m for m in etcd_members(kube) if m.get("name") == name), None)
        try:
            m = wait_until(lambda: (x := member()) and not x.get("isLearner") and x, 300, interval=15,
                           desc=f"etcd member {name} promoted to voter")
        except TimeoutError:
            m = member()
            problems.append(
                f"etcd member for {name} is {'stuck as learner (not promoted -- known radm bug, see shc-127)' if m else 'missing'}")
        if m:
            names = {x.get("name") for x in etcd_members(kube)}
            expected = (STATE.get("etcd_baseline") or set()) | {name}
            if names != expected:
                problems.append(f"etcd members {sorted(names)}, expected {sorted(expected)}")
            unhealthy = etcd_unhealthy_endpoints(kube)
            if unhealthy:
                problems.append(f"unhealthy etcd endpoints: {unhealthy}")
    return [f"master {name}: {p}" for p in problems]


def _joined() -> dict:
    """{role: node name} for the nodes this run joined and has not removed yet."""
    return {role: STATE[f"{role}_node"] for role in JOIN_ROLES if STATE.get(f"{role}_node")}


def _joined_public_ips() -> list:
    """fix 4: only VMs that actually joined -- a VM whose preparation/join failed is not
    a valid target for health checks or disruptive tests."""
    return [STATE[role]["public_ip"] for role in JOIN_ROLES
            if STATE.get(role) and STATE.get(f"{role}_node") and STATE[role].get("public_ip")]


# ── Tests ─────────────────────────────────────────────────────────────────────

def _pdb_blockers_on_node(kube: "Kube", node_name: str) -> list:
    """PodDisruptionBudgets with 0 allowed disruptions that select a pod on node_name
    (matchLabels selectors). Those make `kubectl drain` wait until its timeout."""
    blockers = []
    try:
        pods = kube.pods_on_node(node_name)
        for pdb in kube.kjson("get pdb -A")["items"]:
            if pdb.get("status", {}).get("disruptionsAllowed", 1) != 0:
                continue
            ns = pdb["metadata"]["namespace"]
            sel = (pdb["spec"].get("selector") or {}).get("matchLabels") or {}
            hit = [p["metadata"]["name"] for p in pods if p["metadata"]["namespace"] == ns and sel
                   and all(p["metadata"].get("labels", {}).get(k) == v for k, v in sel.items())]
            if hit:
                spec = pdb["spec"]
                rule = (f"minAvailable={spec['minAvailable']}" if "minAvailable" in spec
                        else f"maxUnavailable={spec.get('maxUnavailable')}")
                blockers.append(f"{ns}/{pdb['metadata']['name']} ({rule}, currentHealthy="
                                f"{pdb.get('status', {}).get('currentHealthy')}) -> pods {hit}")
    except Exception as e:  # noqa: BLE001 -- the drain itself will still report the problem
        print(f"[regression] WARNING: could not check PodDisruptionBudgets: {e}")
    return blockers


def _kubelet_config_path(shell) -> str:
    out, _ = shell.run("sudo cat /proc/$(pgrep -xo kubelet)/cmdline 2>/dev/null | tr '\\0' '\\n' | "
                       "sed -n 's/^--config=//p' | head -1")
    return out.strip() or "/var/lib/kubelet/config.yaml"


def _set_eviction_hard(kube: "Kube", shell, t: "NodeRef", eviction_hard: dict) -> tuple:
    """Write evictionHard into the node's kubelet config (full map: setting only one
    signal would drop the others' defaults), restart kubelet, wait until configz shows
    it. Returns (config_path, backup_path) for _restore_kubelet_config()."""
    cfg = _kubelet_config_path(shell)
    bak = f"{cfg}.regress-bak"
    payload = base64.b64encode(json.dumps(eviction_hard).encode()).decode()
    script = ("import yaml,json,base64,sys; p=sys.argv[1]; c=yaml.safe_load(open(p)) or {}; "
              f"c['evictionHard']=json.loads(base64.b64decode('{payload}')); "
              "open(p,'w').write(yaml.safe_dump(c, default_flow_style=False))")
    out, rc = shell.run(f"sudo cp -p {cfg} {bak} && sudo python3 -c \"{script}\" {cfg} && "
                        f"sudo systemctl restart kubelet && echo DONE", timeout=120)
    assert rc == 0 and "DONE" in out, f"could not update kubelet config {cfg} on {t.name}: {out[-300:]}"
    want = eviction_hard.get("memory.available")

    def applied():
        cz = json.loads(kube.run(f"kubectl get --raw /api/v1/nodes/{t.name}/proxy/configz 2>/dev/null")[0])
        return cz["kubeletconfig"].get("evictionHard", {}).get("memory.available") == want

    wait_until(applied, 180, interval=10, desc=f"kubelet on {t.name} reports evictionHard memory.available={want}")
    kube.wait_ready(t.name)
    return cfg, bak


def _restore_kubelet_config(kube: "Kube", t: "NodeRef", cfg: str, bak: str):
    out, rc = kube.shell(t.public_ip).run(f"sudo cp -p {bak} {cfg} && sudo rm -f {bak} && "
                                          f"sudo systemctl restart kubelet && echo DONE", timeout=120)
    assert rc == 0 and "DONE" in out, f"could not restore kubelet config on {t.name}: {out[-300:]}"
    kube.wait_ready(t.name)
    print(f"[regression] {t.name}: original kubelet config restored")


class TestControllerRegression:

    def test_00_preflight(self, kube, extras):
        """Start-of-run cluster health (nodes, etcd, OpenBao, all pods) -- checked once by the
        _preflight_health fixture. Fails with the list of problems; every later test then skips."""
        allowed = STATE.get("preflight_allowed")
        if allowed:
            attach_output(extras, "allow-listed unschedulable pods (warned, not counted)", "\n".join(allowed))
        if STATE.get("preflight_details"):
            attach_output(extras, "unhealthy pod details (kubectl describe)", STATE["preflight_details"])
        problems = STATE.get("preflight_problems")
        assert not problems, problems

    def test_01_list_nodes(self, kube, extras):
        out, rc = kube.k("get nodes -o wide")
        attach_output(extras, "kubectl get nodes -o wide", out)
        assert rc == 0, f"kubectl get nodes failed: {out}"
        nodes = kube.nodes()
        assert nodes, "No nodes returned by the controller"
        for n in nodes:
            assert internal_ip(n), f"Node {n['metadata']['name']} has no InternalIP"
        not_ready = [n["metadata"]["name"] for n in nodes if not is_ready(n)]
        assert not not_ready, f"Nodes not Ready at start of suite: {not_ready}"

    def test_02_describe_node(self, kube, extras):
        """Describe every node; check each output is complete. All nodes are checked
        before failing, so one bad node doesn't hide problems on the others."""
        sections = ("Roles:", "Conditions:", "Addresses:", "Capacity:", "Allocatable:",
                    "System Info:", "Non-terminated Pods:")
        names = [n["metadata"]["name"] for n in kube.nodes()]
        failures = []
        for name in names:
            out, rc = kube.k(f"describe node {name}")
            attach_output(extras, f"kubectl describe node {name}", out)
            if rc != 0:
                failures.append(f"{name}: describe failed (rc={rc}): {out[-300:]}")
                continue
            if not re.search(rf"^Name:\s+{re.escape(name)}\s*$", out, re.M):
                failures.append(f"{name}: describe output is not for this node")
            missing = [s for s in sections if s not in out]
            if missing:
                failures.append(f"{name}: missing sections {missing}")
        print(f"[regression] described {len(names)} node(s): {', '.join(names)}")
        assert not failures, "describe node problems:\n" + "\n".join(failures)

    def test_03_join_master_and_worker_nodes(self, kube, regression_nodes, extras):
        """
        Join one control-plane (master) node and one worker node with the command
        `radm token create --print-join-command` prints (master: + --control-plane).
        Master joins first so the etcd membership change settles before the worker.
        Both are always attempted; failures are reported together.
        """
        pri_ip = internal_ip(kube.node(STATE["api_node"]))
        problems = []
        for role in JOIN_ROLES:
            node = regression_nodes[role]
            if node.get("error"):
                problems.append(f"{role}: VM preparation failed -- {node['error']}")
                continue
            try:
                _join_node(kube, node, pri_ip, extras)   # sets STATE[f"{role}_node"] as soon as radm succeeds
                problems += _join_config_problems(kube, role, STATE[f"{role}_node"])
            except Exception as e:  # noqa: BLE001
                problems.append(f"{role}: {type(e).__name__}: {e}")
        STATE.pop("target", None)   # re-pick: joined nodes are now the preferred targets
        try:   # diagnostics only -- must never turn a join result into a crash
            attach_output(extras, "nodes after join", kube.k("get nodes -o wide")[0])
        except Exception as e:  # noqa: BLE001
            print(f"[regression] WARNING: could not list nodes after join: {e}")
        assert not problems, "join problems:\n" + "\n".join(problems)

    def test_04_node_ready_after_join(self, kube):
        joined = _joined()
        if not joined:
            pytest.skip("No node was joined")
        problems = []
        for role, name in joined.items():
            try:
                n = kube.wait_ready(name)
                pressure = {c: cond(n, c) for c in PRESSURE_CONDITIONS if cond(n, c) != "False"}
                if pressure:
                    problems.append(f"{role} {name}: pressure conditions {pressure}")
                health_taints = [t["key"] for t in n["spec"].get("taints", [])
                                 if t["key"].startswith(HEALTH_TAINT_PREFIX)]
                if health_taints:
                    problems.append(f"{role} {name}: health taints {health_taints}")
                if n["spec"].get("unschedulable"):
                    problems.append(f"{role} {name}: joined cordoned")
                if role == "master":
                    problems += _control_plane_problems(kube, name)
                kube.wait_pods_healthy(name)
            except (AssertionError, TimeoutError, RuntimeError) as e:
                problems.append(f"{role} {name}: {e}")
        assert not problems, "post-join problems:\n" + "\n".join(problems)

    def test_05_node_health_periodic(self, request, kube, secondary_ips, extras):
        """
        Sample cluster health every --regression-health-interval seconds,
        --regression-health-samples times. See collect_health() for every check.
        The first sample sets the restart-count baseline; any container restart
        after that fails the sample.
        """
        samples = request.config.getoption("--regression-health-samples")
        interval = request.config.getoption("--regression-health-interval")
        refs = resolve_nodes(kube, [kube.ssh.host, *secondary_ips, *_joined_public_ips()])
        print(f"[regression] health: OS-level checks on {sorted(refs)}")

        # Pods already unhealthy before sampling starts (e.g. a dgraph replica that never
        # came up, failed VolSync Job pods) are a separate, pre-existing problem: reported
        # and attached here, not counted against every sample.
        pre_existing = sorted(e.split(" ", 1)[0] for e in kube.snapshot_unhealthy().values())
        if pre_existing:
            print(f"[regression] health: {len(pre_existing)} pod(s) already unhealthy before sampling "
                  f"(reported, not counted): {pre_existing}")
            attach_output(extras, "pods unhealthy before test_05 started (not counted)", "\n".join(pre_existing))
        ignore = frozenset(pre_existing)

        log, failures, prev_restarts = [], [], {}
        for i in range(1, samples + 1):
            ts = time.strftime("%H:%M:%S")
            try:
                with step(f"health sample {i}/{samples}"):
                    problems, prev_restarts, rows = collect_health(kube, refs, prev_restarts, ignore)
            except Exception as e:  # noqa: BLE001
                problems, rows = [f"health check error: {e}"], []
            status = "OK" if not problems else f"{len(problems)} problem(s)"
            lines = [f"[{ts}] sample {i}/{samples}: {status}"]
            lines += [f"    {format_health_row(r)}" for r in rows]
            lines += [f"    x {p}" for p in problems]
            print("\n".join(lines))
            log.extend(lines)
            if problems:
                failures.append(f"[{ts}] sample {i}: " + "; ".join(problems))
            if i < samples:
                time.sleep(interval)

        attach_output(extras, f"node health, {samples} samples every {interval}s", "\n".join(log))
        assert not failures, f"{len(failures)}/{samples} health samples failed:\n" + "\n".join(failures)

    def test_06_kubelet_stop_makes_node_notready(self, request, kube, secondary_ips):
        """
        Stop kubelet on a RANDOM node -> it must go NotReady; start kubelet -> it
        must come back Ready with its pods healthy. Both transitions are timed.
        kubelet is always started again (finally), even if the NotReady step fails.

        Any node is a valid pick, including the API node: stopping kubelet does not
        stop the node's running apiserver/etcd containers, so the cluster stays usable.
        """
        t = pick_random_target(kube, secondary_ips, request)
        require_healthy_target(kube, t)
        shell = kube.shell(t.public_ip)
        try:
            shell.run("sudo systemctl stop kubelet")
            state, _ = shell.run("systemctl is-active kubelet")
            assert state.strip() != "active", f"kubelet still active on {t.name} after stop"
            stopped_at = time.time()
            n = kube.wait_ready(t.name, ready=False)
            print(f"[regression] {t.name} NotReady (Ready={cond(n, 'Ready')}) "
                  f"{time.time() - stopped_at:.0f}s after kubelet stop")
        finally:
            kube.shell(t.public_ip).run("sudo systemctl start kubelet")

        # Recovery: kubelet running again, node Ready again, pods healthy again
        state, _ = kube.shell(t.public_ip).run("systemctl is-active kubelet")
        assert state.strip() == "active", f"kubelet did not start again on {t.name}: {state.strip()}"
        started_at = time.time()
        n = kube.wait_ready(t.name)
        print(f"[regression] {t.name} Ready again (Ready={cond(n, 'Ready')}) "
              f"{time.time() - started_at:.0f}s after kubelet start")
        kube.wait_pods_healthy(t.name)
        print(f"[regression] {t.name}: all pods Running/ready after recovery")

    def test_07_memory_pressure_evicts_pod(self, kube, secondary_ips, extras):
        """
        Fill memory until kubelet's memory.available eviction threshold is breached
        and verify our lowest-priority victim pod is evicted.

        The memory is written into the victim's memory-backed emptyDir, so evicting
        the victim releases it -- kubelet stops after one eviction instead of working
        through the node's real workloads.

        WORKER NODES ONLY (the joined worker). Not run on control-plane nodes: with
        kubelet's default evictionHard memory.available=100Mi, a busy control-plane
        node thrashes and stalls (etcd/apiserver included) well before kubelet's
        threshold is reached -- observed on shc-228-node2 at ~950Mi available.
        """
        t = pick_target(kube, secondary_ips)
        if t.is_control_plane:
            pytest.skip(f"memory-pressure test needs a worker node; {t.name} is control-plane, where the "
                        f"default 100Mi eviction threshold is below the point the node starts thrashing. "
                        f"Run it together with the join: -k 'test_03 or test_04 or test_07 or test_13'")
        require_healthy_target(kube, t)
        shell = kube.shell(t.public_ip)

        def meminfo_kb(key):
            return int(shell.run(f"awk '/^{key}:/ {{print $2}}' /proc/meminfo")[0].strip())

        total_kb = meminfo_kb("MemTotal")
        try:
            cfgz = json.loads(kube.run(f"kubectl get --raw /api/v1/nodes/{t.name}/proxy/configz 2>/dev/null")[0])
            eviction_hard = dict(cfgz["kubeletconfig"].get("evictionHard") or {})
        except Exception:  # noqa: BLE001
            eviction_hard = {}
        hard = eviction_hard.get("memory.available", "100Mi")
        kubelet_cfg = None
        if parse_qty_kb(hard, total_kb) < parse_qty_kb(EVICTION_TEST_THRESHOLD, total_kb):
            # Disposable joined worker only (see EVICTION_TEST_THRESHOLD): at the default 100Mi the
            # node stalls before kubelet ever evicts. Restored in `finally` (or after an OCI reset).
            eviction_hard = {**eviction_hard, "memory.available": EVICTION_TEST_THRESHOLD}
            with step(f"raise kubelet evictionHard memory.available {hard} -> {EVICTION_TEST_THRESHOLD} "
                      f"on {t.name} (test-only, restored afterwards)"):
                kubelet_cfg = _set_eviction_hard(kube, shell, t, eviction_hard)
            STATE.setdefault("pending_kubelet_restore", {})[t.name] = kubelet_cfg
            hard = EVICTION_TEST_THRESHOLD
        threshold_kb = parse_qty_kb(hard, total_kb)
        floor_kb = max(threshold_kb - EVICTION_TEST_MARGIN_KB, min(64 * 1024, threshold_kb // 2))
        print(f"[regression] {t.name} (worker): "
              f"MemTotal={total_kb // 1024}Mi evictionHard memory.available={hard} "
              f"-> never below MemAvailable={floor_kb // 1024}Mi")

        # Airgapped: use the pause image that is guaranteed to be cached on every node
        images_out, _ = shell.run("sudo crictl images -o json 2>/dev/null || "
                                  "sudo ctr -n k8s.io images ls -q 2>/dev/null")
        try:
            tags = [tg for img in json.loads(images_out).get("images", []) for tg in (img.get("repoTags") or [])]
        except ValueError:
            tags = images_out.split()
        pause = next((tg for tg in tags if "pause:" in tg), None)
        if not pause:
            pytest.skip(f"No pause image cached on {t.name}")
        print(f"[regression] victim image (cached on node): {pause}")

        kube.apply({"apiVersion": "scheduling.k8s.io/v1", "kind": "PriorityClass",
                    "metadata": {"name": VICTIM_PRIORITY}, "value": -1000000, "globalDefault": False,
                    "description": "controller regression eviction victim"})
        kube.apply({
            "apiVersion": "v1", "kind": "Pod",
            "metadata": {"name": VICTIM_POD, "namespace": VICTIM_NS, "labels": {"app": "controller-regression"}},
            "spec": {
                "nodeName": t.name, "priorityClassName": VICTIM_PRIORITY, "restartPolicy": "Never",
                "tolerations": [{"operator": "Exists"}],
                # The volume must be mounted by a container: kubelet only sets up volumes
                # that some container mounts, and skips declared-but-unused ones entirely.
                "containers": [{"name": "victim", "image": pause, "imagePullPolicy": "Never",
                                "volumeMounts": [{"name": "hog", "mountPath": "/hog"}]}],
                "volumes": [{"name": "hog", "emptyDir": {"medium": "Memory", "sizeLimit": f"{total_kb}Ki"}}],
            },
        })

        def victim():
            return kube.kjson(f"get pod {VICTIM_POD} -n {VICTIM_NS} --ignore-not-found")

        def victim_evicted():
            p = victim()
            return bool(p and p["status"].get("reason") == "Evicted")

        pressure_seen = False
        vol = ""
        try:
            try:
                pod = wait_until(lambda: (p := victim()) and p["status"].get("phase") == "Running" and p,
                                 180, desc="victim pod Running")
            except TimeoutError:
                p = victim() or {}
                states = [c.get("state") for c in p.get("status", {}).get("containerStatuses", [])]
                raise AssertionError(f"victim pod never reached Running on {t.name}: "
                                     f"phase={p.get('status', {}).get('phase')} "
                                     f"conditions={p.get('status', {}).get('conditions')} states={states}")
            uid = pod["metadata"]["uid"]
            print(f"[regression] victim {VICTIM_POD} Running on {t.name} (uid {uid})")

            # Locate the victim's memory-backed volume from the node's actual tmpfs mounts:
            # kubelet's root dir is not always /var/lib/kubelet (e.g. moved under /data).
            mounts, _ = shell.run(f"findmnt -rn -t tmpfs -o TARGET | grep '/pods/{uid}/volumes/"
                                  f"kubernetes.io~empty-dir/hog$'")
            vol = mounts.strip().splitlines()[0] if mounts.strip() else ""
            assert vol, (f"memory-backed volume of {VICTIM_POD} (uid {uid}) is not mounted as tmpfs on {t.name} "
                         f"-- `findmnt -t tmpfs | grep {uid}` on the node should show it")
            print(f"[regression] victim memory volume: {vol}")
            shell.run(f"sudo mount -o remount,size={total_kb}k {vol}")   # in case tmpfs got a small default

            def kubelet_available_kb():
                summary = json.loads(kube.run(f"kubectl get --raw /api/v1/nodes/{t.name}/proxy/stats/summary "
                                              f"2>/dev/null", 60)[0])
                return int(summary["node"]["memory"]["availableBytes"]) // 1024

            def memory_view():
                linux = meminfo_kb("MemAvailable")
                try:
                    kubelet = kubelet_available_kb()
                except Exception as e:  # noqa: BLE001 -- fall back to Linux's view
                    print(f"[regression]   kubelet stats unavailable ({type(e).__name__}) -- using MemAvailable")
                    kubelet = linux
                return kubelet, linux

            chunks, filled_kb, at_floor_since = 0, 0, None
            deadline = time.time() + 1200
            while time.time() < deadline:
                if cond(kube.node(t.name), "MemoryPressure") == "True":
                    pressure_seen = True
                if pressure_seen or victim_evicted():
                    break
                kubelet_kb, linux_kb = memory_view()
                # Fill until KUBELET sees less than the floor (below its threshold), but never
                # let Linux MemAvailable drop under the safety floor.
                gap_kb = min(kubelet_kb - floor_kb, linux_kb - MEMAVAILABLE_SAFETY_FLOOR_KB)
                if gap_kb > 8 * 1024:
                    # big strides while far from the floor, 256Mi steps close to it, then
                    # exactly down to the floor (which sits below kubelet's threshold)
                    if gap_kb > 2 * 1024 * 1024:
                        chunk = min(gap_kb // 2, 4 * 1024 * 1024)
                    else:
                        chunk = min(256 * 1024, gap_kb)
                    chunks += 1
                    try:
                        out, rc = shell.run(f"sudo timeout 60 fallocate -l {chunk}K {vol}/fill-{chunks} 2>&1",
                                            timeout=90)
                    except TimeoutError:
                        out, rc = "write did not return within 90s (node stalling under memory pressure)", 124
                    assert rc == 0, f"could not fill memory on {t.name} ({vol}/fill-{chunks}): {out.strip()[-300:]}"
                    filled_kb += chunk
                    kubelet_kb, linux_kb = memory_view()
                    print(f"[regression]   +{chunk // 1024}Mi (total {filled_kb // 1024}Mi) -> "
                          f"kubelet memory.available {kubelet_kb // 1024}Mi (threshold {hard}), "
                          f"Linux MemAvailable {linux_kb // 1024}Mi")
                    at_floor_since = None
                else:
                    # At the safety floor: give kubelet's 10s eviction loop time, never fill further
                    at_floor_since = at_floor_since or time.time()
                    if time.time() - at_floor_since > 90:
                        break
                time.sleep(5)
            print(f"[regression] filled {filled_kb // 1024}Mi in {chunks} chunk(s); "
                  f"MemoryPressure observed={pressure_seen}")
            kubelet_kb, linux_kb = memory_view()
            assert pressure_seen or victim_evicted(), (
                f"kubelet reported no MemoryPressure after 90s at the fill limit on {t.name}: "
                f"kubelet memory.available={kubelet_kb // 1024}Mi (threshold {hard}, target below "
                f"{floor_kb // 1024}Mi), Linux MemAvailable={linux_kb // 1024}Mi (safety floor "
                f"{MEMAVAILABLE_SAFETY_FLOOR_KB // 1024}Mi) -- not filling further")

            def evicted_watch():
                nonlocal pressure_seen
                if cond(kube.node(t.name), "MemoryPressure") == "True":
                    pressure_seen = True
                return victim_evicted()

            wait_until(evicted_watch, 300, interval=5, desc=f"kubelet evicts {VICTIM_POD}")
            msg = victim()["status"].get("message", "")
            attach_output(extras, "eviction", f"node={t.name}\nthreshold={hard}\n{msg}")
            assert pressure_seen, "Pod was evicted but the node never reported MemoryPressure=True"
        finally:
            # Release the memory directly first -- deleting the pod relies on kubelet,
            # which is itself starved if the node is under heavy pressure.
            if vol:
                try:
                    kube.shell(t.public_ip).run(f"sudo pkill -9 -x fallocate; sudo rm -f {vol}/fill-*", timeout=120)
                except Exception as e:  # noqa: BLE001
                    print(f"[regression] WARNING: could not release memory on {t.name} directly ({e}) -- "
                          f"run `sudo rm -f {vol}/fill-*` on the node")
            kube.k(f"delete pod {VICTIM_POD} -n {VICTIM_NS} --ignore-not-found --timeout=180s", timeout=240)
            kube.k(f"delete priorityclass {VICTIM_PRIORITY} --ignore-not-found")
            if kubelet_cfg:
                try:
                    with step(f"restore original kubelet config on {t.name}"):
                        _restore_kubelet_config(kube, t, *kubelet_cfg)
                    STATE.get("pending_kubelet_restore", {}).pop(t.name, None)
                except Exception as e:  # noqa: BLE001 -- the OCI-reset rescue restores it later
                    print(f"[regression] WARNING: kubelet config not restored on {t.name} yet ({e}) "
                          f"-- will be restored after the node is recovered")

        wait_until(lambda: cond(kube.node(t.name), "MemoryPressure") == "False",
                   PRESSURE_RELEASE_TIMEOUT, interval=15, desc=f"MemoryPressure cleared on {t.name}")
        kube.wait_ready(t.name)
        kube.wait_pods_healthy(t.name)
        readyz, _ = kube.k("get --raw '/readyz?verbose'")
        assert "readyz check passed" in readyz, \
            f"apiserver not healthy after memory pressure on {t.name}: " \
            f"{[l for l in readyz.splitlines() if l.strip().startswith('[-]')] or readyz[-300:]}"
        print(f"[regression] {t.name} recovered: MemoryPressure cleared, Ready, pods healthy, apiserver/etcd ok")

    def test_08_cpu_pressure_does_not_evict(self, kube, secondary_ips):
        """
        Kubernetes has no CPU eviction signal: CPU is compressible, pods get throttled,
        not evicted. Saturate every core; the node must stay Ready and evict nothing.
        """
        t = pick_target(kube, secondary_ips)
        require_healthy_target(kube, t)
        shell = kube.shell(t.public_ip)
        evicted_before = kube.evicted_pods(t.name)
        burn = 120
        nproc = int(shell.run("nproc")[0].strip())
        try:
            shell.run(f"nohup sh -c 'for i in $(seq {nproc}); do timeout {burn} yes >/dev/null & done; wait' "
                      f">/dev/null 2>&1 &", timeout=15)
            time.sleep(5)
            busy = cpu_busy_pct(shell)
            print(f"[regression] {t.name}: {nproc} cores, CPU busy {busy:.0f}% (burn running)")
            assert busy >= CPU_BURN_MIN_BUSY_PCT, \
                f"CPU burn did not take effect: CPU busy {busy:.0f}% < {CPU_BURN_MIN_BUSY_PCT}% on {t.name}"
            end = time.time() + burn - 20
            while time.time() < end:
                n = kube.node(t.name)
                assert is_ready(n), f"{t.name} went NotReady under CPU saturation"
                print(f"[regression]   {t.name}: Ready, CPU busy {cpu_busy_pct(shell):.0f}%")
                time.sleep(10)
        finally:
            shell.run("pkill -x yes || true")
        new_evictions = kube.evicted_pods(t.name) - evicted_before
        assert not new_evictions, f"Pods evicted under CPU pressure (unexpected): {new_evictions}"
        kube.wait_pods_healthy(t.name)

    def test_09_oci_shutdown_node_goes_notready(self, kube, oci_vm, secondary_ips, request):
        # Random control-plane node, never the API node (kubectl runs there, so nothing
        # would be left to observe NotReady from). REGRESSION_SEED=<seed> repeats a pick.
        try:
            t = pick_random_target(kube, secondary_ips, request,
                                   include_api=False, control_plane_only=True)
        except AssertionError:
            pytest.skip("No non-API control-plane node reachable over SSH (POC / single node?)")
        require_healthy_target(kube, t)
        ocid = instance_ocid(kube.shell(t.public_ip))
        STATE["shutdown"] = (t.name, ocid, t.public_ip)   # set first so test_10 always powers it back on
        print(f"[regression] stopping {t.name} ({ocid}) from OCI")
        oci_vm.compute_client.instance_action(ocid, "SOFTSTOP")
        oci_wait_state(oci_vm, ocid, "STOPPED")
        kube.close_shells()
        n = kube.wait_ready(t.name, ready=False)
        print(f"[regression] {t.name} NotReady (Ready={cond(n, 'Ready')}) after OCI stop")

    def test_10_oci_start_node_back_to_ready(self, kube, oci_vm):
        if "shutdown" not in STATE:
            pytest.skip("No node was shut down")
        name, ocid, public_ip = STATE.pop("shutdown")
        if oci_vm.get_instance_state(ocid) != "RUNNING":
            oci_vm.compute_client.instance_action(ocid, "START")
        oci_wait_state(oci_vm, ocid, "RUNNING")
        recover_node_services(kube, name, public_ip)
        kube.wait_ready(name)
        kube.wait_pods_healthy(name)

    def test_11_reboot_node_returns_ready(self, kube, secondary_ips, request):
        t = pick_random_target(kube, secondary_ips, request, include_api=False, control_plane_only=True)
        require_healthy_target(kube, t)
        before = boot_id(kube.node(t.name))
        kube.shell(t.public_ip).run("sudo nohup sh -c 'sleep 3; systemctl reboot' >/dev/null 2>&1 &", timeout=15)
        time.sleep(30)
        kube.drop_connections()
        recover_node_services(kube, t.name, t.public_ip)

        def rebooted_and_ready():
            n = kube.node(t.name)
            return n if boot_id(n) != before and is_ready(n) else None

        wait_until(rebooted_and_ready, NODE_READY_TIMEOUT + 300, interval=15,
                   desc=f"{t.name} rebooted (new bootID) and Ready")
        kube.wait_pods_healthy(t.name)

    def test_12_oci_resize_node_pods_running(self, kube, oci_vm, secondary_ips, request):
        t = pick_random_target(kube, secondary_ips, request, include_api=False, control_plane_only=True)
        require_healthy_target(kube, t)
        ocid = instance_ocid(kube.shell(t.public_ip))
        inst = oci_vm.compute_client.get_instance(ocid).data
        if not inst.shape.endswith(".Flex"):
            pytest.skip(f"{t.name} uses fixed shape {inst.shape}; only Flex shapes can be resized")
        orig = (float(inst.shape_config.ocpus), float(inst.shape_config.memory_in_gbs))
        grown = (orig[0] + RESIZE_OCPU_STEP, orig[1] + RESIZE_MEMORY_STEP_GB)

        def resize_and_verify(ocpus, mem_gb):
            print(f"[regression] resizing {t.name} -> {ocpus} OCPU / {mem_gb} GB")
            new_inst = oci_resize(oci_vm, ocid, ocpus, mem_gb)
            kube.drop_connections()
            recover_node_services(kube, t.name, t.public_ip)
            vcpus = int(new_inst.shape_config.vcpus)

            def capacity_applied():
                n = kube.node(t.name)
                return n if is_ready(n) and int(n["status"]["capacity"]["cpu"]) == vcpus else None

            n = wait_until(capacity_applied, NODE_READY_TIMEOUT + 300, interval=15,
                           desc=f"{t.name} Ready with cpu capacity {vcpus}")
            mem_kb = parse_qty_kb(n["status"]["capacity"]["memory"])
            assert mem_kb >= mem_gb * 1024 ** 2 * 0.9, \
                f"{t.name} memory capacity {mem_kb // 1024}Mi does not reflect {mem_gb} GB"
            kube.wait_pods_healthy(t.name)

        try:
            resize_and_verify(*grown)
        finally:
            resize_and_verify(*orig)

    def test_13_node_removal_drain_and_delete(self, kube, extras):
        """
        Remove every node this run joined: worker first, master last.
          worker: drain -> stop kubelet -> delete Node
          master: drain -> etcdctl member remove (etcd back to its original
                  members, all healthy) -> stop kubelet + containerd -> delete Node
        kubelet is stopped before the delete, otherwise it re-registers the Node.
        """
        joined = _joined()
        if not joined:
            pytest.skip("No node was joined")
        problems = []
        for role in ("worker", "master"):
            name = joined.get(role)
            if not name:
                continue
            try:
                self._remove_node(kube, role, name, extras)
                STATE.pop(f"{role}_node", None)
            except (AssertionError, TimeoutError, RuntimeError) as e:
                problems.append(f"{role} {name}: {e}")
        STATE.pop("target", None)
        attach_output(extras, "nodes after removal", kube.k("get nodes -o wide")[0])
        assert not problems, "removal problems:\n" + "\n".join(problems)

    @staticmethod
    def _remove_node(kube: Kube, role: str, name: str, extras):
        assert name != STATE["api_node"], "Refusing to remove the API node"
        node = STATE[role]
        # Leftover from test_07 that can't terminate on a stalled node and would block the drain.
        kube.k(f"delete pod {VICTIM_POD} -n {VICTIM_NS} --ignore-not-found --grace-period=0 --force", timeout=60)

        if name in STATE.get("quarantined", set()):
            print(f"[regression] {name} is quarantined (unreachable) -- skipping drain, removing it directly")
        else:
            blockers = _pdb_blockers_on_node(kube, name)
            assert not blockers, (
                f"drain of {name} would hang: these PodDisruptionBudgets allow 0 disruptions and cover pods "
                f"on the node (a single-replica workload with minAvailable>=1 can never be evicted):\n  "
                + "\n  ".join(blockers))
            with step(f"drain {name} ({role})"):
                out, rc = kube.k(f"drain {name} --ignore-daemonsets --delete-emptydir-data --force --timeout=600s",
                                 timeout=700)
            attach_output(extras, f"kubectl drain {name} ({role})", out)
            assert rc == 0, f"drain failed: {out[-500:]}"
            assert kube.node(name)["spec"].get("unschedulable") is True, "not cordoned after drain"
            leftover = [
                f'{p["metadata"]["namespace"]}/{p["metadata"]["name"]}'
                for p in kube.pods_on_node(name)
                if p["status"].get("phase") not in ("Succeeded", "Failed")
                and not any(o["kind"] in ("DaemonSet", "Node") for o in p["metadata"].get("ownerReferences", []))
            ]
            assert not leftover, f"workload pods still on the node after drain: {leftover}"

        services = "kubelet"
        if role == "master":
            removed = _remove_etcd_members(kube, name, node.get("private_ips") or set())
            assert removed, f"no etcd member found for {name}"
            baseline = STATE.get("etcd_baseline") or set()
            wait_until(lambda: {m.get("name") for m in etcd_members(kube)} == baseline, 120, interval=10,
                       desc=f"etcd members back to {sorted(baseline)}")
            unhealthy = etcd_unhealthy_endpoints(kube)
            assert not unhealthy, f"etcd unhealthy after member remove: {unhealthy}"
            out, _ = etcdctl(kube, "member list -w table")
            attach_output(extras, "etcd members after removal", out)
            services = "kubelet containerd"   # stops this node's apiserver/etcd containers too

        if name not in STATE.get("quarantined", set()):
            kube.shell(node["public_ip"]).run(f"sudo systemctl disable --now kubelet && sudo systemctl stop {services}")
        out, rc = kube.k(f"delete node {name} --timeout=180s", timeout=240)
        assert rc == 0, f"delete node failed: {out}"
        wait_until(lambda: not kube.node_exists(name), 180, desc=f"{name} removed")
        time.sleep(60)
        assert not kube.node_exists(name), "Node re-registered after delete"
