"""
Pod triage helpers for the Self-hosted-controller-regression pipeline.

Everything here is OFF unless the pipeline sets these environment variables
(only the Self-hosted-controller-regression Jenkins job does):

  SHC_FAIL_FAST_UNSCHEDULABLE=1
      Stop waiting for pods once every pod still blocking is Pending AND the
      scheduler has already said it can't place it (a FailedScheduling event),
      after a short grace period (FAIL_FAST_GRACE_S). Waiting longer can't help:
      a pod the scheduler rejected on a single node stays Pending.

  SHC_ALLOW_UNSCHEDULABLE_PODS=gaap-controller-aisrv[,other-prefix]
      Pods whose name starts with one of these prefixes AND that are Pending
      with no node are reported as a warning, not counted as unhealthy.
      Narrow on purpose: the same pod crashing on a node still counts.

  SHC_FAST_RECHECK=1
      Skip redundant re-work in install re-checks (NSG re-attach + 30s wait
      when bringup already installed aria2c and downloaded the package).

Helpers take a `run(cmd, timeout) -> (out, rc)` callable so bringup.py and the
regression suite can both use them with their own SSH wrappers.
"""
import os
import shlex

FAIL_FAST_GRACE_S = 180


def env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes")


def fail_fast_enabled() -> bool:
    return env_flag("SHC_FAIL_FAST_UNSCHEDULABLE")


def fast_recheck_enabled() -> bool:
    return env_flag("SHC_FAST_RECHECK")


def allowed_prefixes() -> list:
    raw = os.environ.get("SHC_ALLOW_UNSCHEDULABLE_PODS", "")
    return [p.strip() for p in raw.split(",") if p.strip()]


def is_allowed_unschedulable(pod_name: str, phase: str, node_name: str) -> bool:
    """True for an allow-listed pod that is Pending with no node assigned."""
    if phase != "Pending" or node_name:
        return False
    return any(pod_name.startswith(p) for p in allowed_prefixes())


def failed_scheduling_message(run, ns: str, pod: str) -> str:
    """Latest FailedScheduling event message for the pod, or '' if none."""
    cmd = (f"kubectl get events -n {shlex.quote(ns)} "
           f"--field-selector involvedObject.name={shlex.quote(pod)},reason=FailedScheduling "
           f"-o jsonpath='{{.items[-1:].message}}' 2>/dev/null")
    try:
        out, rc = run(cmd, 30)
    except Exception:  # noqa: BLE001 -- diagnostics only
        return ""
    return out.strip() if rc == 0 else ""


def describe_pod(run, ns: str, pod: str, tail: int = 30) -> str:
    """Tail of `kubectl describe pod` (includes the Events section)."""
    cmd = f"kubectl describe pod -n {shlex.quote(ns)} {shlex.quote(pod)} 2>&1 | tail -n {int(tail)}"
    try:
        out, _ = run(cmd, 60)
    except Exception as e:  # noqa: BLE001
        out = f"(describe failed: {e})"
    return out
