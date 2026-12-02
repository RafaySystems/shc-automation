"""
lib/controller/bringup.py

ControllerBringup — single function to bring up a Rafay airgapped controller.
Called as a pytest fixture before validation test classes run.

Flow:
    2.  setup_install_dir()    — mkdir /opt/rafay
    3.  fix_dns()              — ensure /etc/resolv.conf is valid
    4.  disable_firewall()     — ufw + iptables flush
    5.  install_download_tools() — apt install aria2 + pigz (NSG attached/detached)
    6.  download_package()     — aria2c -x 16 from S3
    7.  extract_package()      — tar -I pigz -xf to /opt/rafay
    8.  copy_radm_binary()     — cp radm /usr/bin/
    9.  create_config_yaml()   — patch size/ha/type/archive-dir/star-domain
                                 (+ signed cert, if use_signed_cert=True)
    10. setup_secondary_nodes()— HA only: repeat steps 3-9 on node2+node3,
                                 IN PARALLEL (ThreadPoolExecutor, one worker
                                 per secondary node)
    11. radm_init()            — radm init + kubeconfig + HA join
                                 (+ kubeconfig on each joined secondary node)
                                 → polls node Ready every 30s for 5 min
    12. radm_dependency()      — radm dependency
                                 → command timeout 1800s (30 min)
                                 → polls pods every 20s for 20 min
    13. radm_application()     — radm application
                                 → command timeout 2400s (40 min)
                                 → polls pods every 20s for 35 min
    14. radm_cluster()         — radm cluster (streaming output, 3-retry on 502)
                                 → command timeout 2400s (40 min)
                                 → polls pods every 20s for 15 min

All radm subcommands (init, join, dependency, application, cluster) get
--skip-preflight appended automatically when that subcommand's --help lists
it -- see _radm_flags(). radm 4.3+ otherwise aborts preflight in our
non-interactive SSH sessions.

Jenkins params:
    --controller-size   S | M | L | POC
    --package-name      rafay-airgapped-controller-v3.1-39.tar.gz
    --signed-cert       issue a Let's Encrypt wildcard cert via Route53 DNS-01
                        instead of the controller's self-signed default
"""

import time
import subprocess
import base64
import shlex
from typing import Optional, List

from lib.aws.s3_presign import presign_s3_url, redact_presigned
from lib.controller import pod_triage
from lib.controller import join_prefetch


# ── Retry wait policies per phase ─────────────────────────────────────────────
# NOTE: these govern the POST-command pod-polling step only. The command
# timeouts themselves (how long `radm dependency`/`application`/`cluster`
# are allowed to run before ssh_client.run() raises TimeoutError) are set
# individually in each phase method below.
PHASE_WAIT = {
    "radm_init":        {"interval": 30, "max_wait": 300,   "label": "nodes Ready"},
    "radm_dependency":  {"interval": 20, "max_wait": 600,  "label": "pods Running"},
    "radm_application": {"interval": 20, "max_wait": 1200,  "label": "pods Running"},
    "radm_cluster":     {"interval": 20, "max_wait": 800,  "label": "pods Running"},
}

# Kubeconfig setup from the manual bringup docs -- run on node1 after
# radm init, and on each secondary node after radm join.
KUBECONFIG_SETUP_CMD = (
    "mkdir -p $HOME/.kube && "
    "sudo cp -f /etc/kubernetes/admin.conf $HOME/.kube/config && "
    "sudo chown $(id -u):$(id -g) -R $HOME/.kube"
)


class BringupError(Exception):
    """Raised when a bringup phase fails after retries."""
    def __init__(self, phase: str, message: str):
        self.phase = phase
        super().__init__(f"[{phase}] {message}")


class ControllerBringup:
    """
    Drives the full controller install flow on an already-provisioned OCI VM.

    Usage (in conftest.py fixture):
        bringup = ControllerBringup(
            ssh_client=ssh,
            controller_profile=profile,
            package_profile=package,
            star_domain="shc-22.dev.rafay-edge.net",
            secondary_ips=["10.0.0.2", "10.0.0.3"],   # HA only
            secondary_instance_ids=["ocid1...", "ocid1..."],
            oci_profile=oci_profile,
            use_signed_cert=True,          # opt-in — see --signed-cert CLI flag
            cert_email="admin@rafay.co",
        )
        bringup.run()

    After run() completes, package_profile._actual_extract_dir is set
    so downstream pytest validation tests can find the install path.
    """

    def __init__(
        self,
        ssh_client,
        controller_profile,
        package_profile,
        star_domain:             str = "",
        secondary_ips:           Optional[List[str]] = None,
        secondary_instance_ids:  Optional[List[str]] = None,
        oci_profile=None,
        nsg_manager=None,
        use_signed_cert:         bool = False,
        cert_email:              str = "",
        build_no:                str = "",
        controller_ip:           str = "",
    ):
        self.ssh             = ssh_client
        self.profile         = controller_profile
        self.pkg             = package_profile
        self.star_domain     = star_domain
        self.secondary_ips   = secondary_ips or []
        self.secondary_ids   = secondary_instance_ids or []
        self.oci_profile     = oci_profile
        self.nsg             = nsg_manager
        self.use_signed_cert = use_signed_cert
        self.cert_email      = cert_email
        self.build_no        = build_no
        self.controller_ip   = controller_ip
        self.extract_dir     = None   # set after extraction

    # ── Public entry point ────────────────────────────────────────────────────

    def run(self):
        """
        Run the full bringup sequence.
        Raises BringupError on first phase that fails.
        """
        print("\n" + "═" * 60)
        print(f"[bringup] Starting controller bringup")
        print(f"[bringup]   size    : {self.profile.controller_size}")
        print(f"[bringup]   mode    : {self.profile.mode_label}")
        print(f"[bringup]   os      : {self.profile.os_type}")
        print(f"[bringup]   package : {self.pkg.name}")
        print(f"[bringup]   domain  : {self.star_domain or 'not set'}")
        print(f"[bringup]   cert    : {'signed (Lets Encrypt)' if self.use_signed_cert else 'self-signed'}")
        print("═" * 60 + "\n")

        self._phase("authorize_custom_ssh_key", self._authorize_custom_ssh_key)
        self._phase("setup_install_dir",    self._setup_install_dir)
        self._phase("fix_dns",              self._fix_dns)
        self._phase("disable_firewall",     self._disable_firewall)
        self._phase("install_download_tools", self._install_download_tools)
        self._phase("download_package",     self._download_package)
        if join_prefetch.copy_enabled():
            # Regression job only: let the background-prepared join nodes copy the
            # tarball from here instead of S3 (never fails the bringup).
            self._phase("share_package_with_join_nodes",
                        lambda: join_prefetch.share_controller_package(self.ssh, self.pkg))
        self._phase("extract_package",      self._extract_package)
        self._phase("copy_radm_binary",     self._copy_radm_binary)
        self._phase("create_config_yaml",   self._create_config_yaml)
        if self.profile.ha and self.secondary_ips:
            self._phase("setup_secondary_nodes", self._setup_secondary_nodes)
        self._phase("radm_init",            self._radm_init)
        self._phase("radm_dependency",      self._radm_dependency)
        self._phase("radm_application",     self._radm_application)
        self._capture_containerd_config("before radm_cluster")
        self._snapshot_health("before radm_cluster")
        self._start_iostat_capture("radm_cluster")
        self._phase("radm_cluster",         self._radm_cluster)
        self._stop_iostat_capture("radm_cluster")
        self._snapshot_health("after radm_cluster")
        self._deep_diagnostics("after radm_cluster")

        if self.build_no and self.controller_ip:
            self._phase("configure_dev_noc", self._configure_dev_noc)
        else:
            print("[bringup] build_no/controller_ip not provided — skipping dev-noc configuration")

        print("\n" + "═" * 60)
        print(f"[bringup] ✅ Controller bringup complete")
        print(f"[bringup]   extract_dir: {self.extract_dir}")
        print("═" * 60 + "\n")

    # ── Phase runner ──────────────────────────────────────────────────────────

    def _deep_diagnostics(self, label: str):
        """
        Extended diagnostics beyond _snapshot_health/iostat -- run once,
        right after radm_cluster, since these are heavier/more specific:
          1. PSI (Pressure Stall Information) -- quantified stall %, the
             modern replacement for eyeballing dmesg hung-task lines.
          2. Per-container I/O attribution -- which container is actually
             driving disk load, not just "disk is busy."
          3. Kubelet's own node conditions/events -- DiskPressure/
             MemoryPressure taints, straight from kubelet itself.
          4. CPU steal time -- rules out noisy-neighbor contention on the
             shared OCI host, distinct from our own OCPU count.
        Read-only, never raises.
        """
        print(f"\n[health][{label}] ══ deep diagnostics ═══════════════")

        try:
            out, _ = self.ssh.run(
                "echo '--- /proc/pressure/io ---' && cat /proc/pressure/io 2>/dev/null && "
                "echo '--- /proc/pressure/memory ---' && cat /proc/pressure/memory 2>/dev/null && "
                "echo '--- /proc/pressure/cpu ---' && cat /proc/pressure/cpu 2>/dev/null",
                timeout=15,
            )
            print(f"[health][{label}] PSI:\n{out}")
        except Exception as e:
            print(f"[health][{label}] PSI capture failed (non-fatal): {e}")

        try:
            out, _ = self.ssh.run(
                "(which pidstat >/dev/null 2>&1 || sudo apt-get install -y sysstat >/dev/null 2>&1 || true) && "
                "pidstat -d 1 3 2>/dev/null | tail -40",
                timeout=20,
            )
            print(f"[health][{label}] per-process disk I/O (pidstat):\n{out}")
        except Exception as e:
            print(f"[health][{label}] pidstat capture failed (non-fatal): {e}")

        try:
            out, _ = self.ssh.run(
                "sudo crictl stats --output json 2>/dev/null | head -150 || echo 'crictl unavailable'",
                timeout=20,
            )
            print(f"[health][{label}] per-container stats (crictl):\n{out}")
        except Exception as e:
            print(f"[health][{label}] crictl stats failed (non-fatal): {e}")

        try:
            out, _ = self.ssh.run(
                "echo '--- node conditions ---' && kubectl describe node 2>/dev/null | grep -A10 Conditions && "
                "echo '--- recent events ---' && kubectl get events -A --sort-by=.lastTimestamp 2>/dev/null | tail -40",
                timeout=20,
            )
            print(f"[health][{label}] kubelet conditions/events:\n{out}")
        except Exception as e:
            print(f"[health][{label}] kubelet conditions capture failed (non-fatal): {e}")

        try:
            out, _ = self.ssh.run("top -bn1 | head -5", timeout=15)
            print(f"[health][{label}] CPU (check %st steal):\n{out}")
        except Exception as e:
            print(f"[health][{label}] CPU steal capture failed (non-fatal): {e}")

        print(f"[health][{label}] ══ end deep diagnostics ═══════════════\n")

    def _phase(self, name: str, fn):
        """Run a phase, print header/footer, raise BringupError on failure."""
        print(f"\n[bringup] ── Phase: {name} " + "─" * max(0, 40 - len(name)))
        try:
            fn()
            print(f"[bringup] ✓ {name}")
        except BringupError:
            raise
        except Exception as e:
            raise BringupError(name, str(e)) from e

    # ── Diagnostics ───────────────────────────────────────────────────────────

    def _snapshot_health(self, label: str):
        """
        Capture live health telemetry into the Jenkins log so a stall/hang
        is diagnosable from the build output alone -- no serial console
        race required afterward. Cheap, read-only, never raises.
        """
        print(f"\n[health][{label}] ── snapshot ─────────────────────────")
        try:
            out, _ = self.ssh.run(
                "echo '--- uptime ---' && uptime && "
                "echo '--- free -h ---' && free -h && "
                "echo '--- df -h ---' && df -h / && "
                "echo '--- hung tasks / jbd2 (dmesg) ---' && "
                "(sudo dmesg 2>/dev/null | grep -iE 'blocked for more than|jbd2' | tail -20 || echo 'none') && "
                "echo '--- top 5 by CPU ---' && ps -eo pid,pcpu,pmem,comm --sort=-pcpu | head -6",
                timeout=30,
            )
            print(out)
        except Exception as e:
            print(f"[health][{label}] snapshot failed (non-fatal): {e}")
        print(f"[health][{label}] ── end snapshot ─────────────────────\n")

    def _capture_containerd_config(self, label: str):
        """Record containerd's actual running config for later diffing."""
        try:
            out, _ = self.ssh.run(
                "echo '--- containerd config.toml (root/snapshotter) ---' && "
                "sudo cat /etc/containerd/config.toml 2>/dev/null | grep -iE 'snapshotter|root =' && "
                "echo '--- containerd version ---' && containerd --version 2>/dev/null",
                timeout=15,
            )
            print(f"[health][{label}] containerd config:\n{out}")
        except Exception as e:
            print(f"[health][{label}] containerd config capture failed (non-fatal): {e}")

    def _start_iostat_capture(self, tag: str = "cluster") -> str:
        """
        Launch iostat in the background for the duration of a phase.
        Returns the PID-file path so the caller can stop it later.
        Cheap and non-blocking; never raises.
        """
        pidfile = f"/tmp/iostat_{tag}.pid"
        logfile = f"/tmp/iostat_{tag}.log"
        try:
            self.ssh.run(
                f"(which iostat >/dev/null 2>&1 || sudo apt-get install -y sysstat >/dev/null 2>&1 || true) && "
                f"nohup iostat -x -d -t 5 > {logfile} 2>&1 & echo $! > {pidfile}",
                timeout=20,
            )
            print(f"[health] iostat capture started (tag={tag})")
        except Exception as e:
            print(f"[health] iostat start failed (non-fatal): {e}")
        return pidfile

    def _stop_iostat_capture(self, tag: str = "cluster"):
        """Stop the background iostat and print whatever it captured."""
        pidfile = f"/tmp/iostat_{tag}.pid"
        logfile = f"/tmp/iostat_{tag}.log"
        try:
            self.ssh.run(f"kill $(cat {pidfile} 2>/dev/null) 2>/dev/null || true", timeout=10)
            out, _ = self.ssh.run(f"cat {logfile} 2>/dev/null | tail -200", timeout=15)
            print(f"\n[health] ── iostat during {tag} ─────────────────────")
            print(out or "(no iostat output captured)")
            print(f"[health] ── end iostat ─────────────────────\n")
        except Exception as e:
            print(f"[health] iostat stop/read failed (non-fatal): {e}")

    # ── Phase implementations ─────────────────────────────────────────────────

    def _authorize_custom_ssh_key(self):
        """Append the user-uploaded custom SSH public key (if any) to
        ~/.ssh/authorized_keys directly over the already-open SSH session,
        rather than relying solely on OCI instance metadata / cloud-init to
        apply it. Needed because some golden images have stale cloud-init
        state baked into them (a semaphore file captured at image-build time)
        that makes cloud-init skip re-applying ssh_authorized_keys metadata
        on every VM booted from that image -- confirmed on shc-126
        (`cloud-init status --long` showed `last_update: Thu, 01 Jan 1970
        00:00:21` -- an epoch-zero timestamp -- and authorized_keys only had
        the image's original 2021 key, not the freshly-attached metadata
        key). This runs over self.ssh, which only works because connecting
        at all already required the default key to be authorized some other
        way (baked into the image, in this case) -- it doesn't fix a VM
        that's unreachable by any key, only makes the custom key delivery
        itself independent of cloud-init once a connection exists."""
        if not (self.oci_profile and self.oci_profile.is_custom_ssh_key):
            return
        import base64
        extra_key = base64.b64decode(self.oci_profile.extra_ssh_public_key_b64).decode().strip()
        assert extra_key.startswith("ssh-"), "Decoded extra_ssh_public_key_b64 doesn't look like a public key"
        out, rc = self.ssh.run(
            "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
            f"grep -qxF '{extra_key}' ~/.ssh/authorized_keys 2>/dev/null || "
            f"echo '{extra_key}' >> ~/.ssh/authorized_keys && "
            "chmod 600 ~/.ssh/authorized_keys && echo OK"
        )
        assert rc == 0, f"Failed to authorize custom SSH key: {out[-300:]}"
        print("[authorize_custom_ssh_key] custom public key appended to authorized_keys ✓")

    def _setup_install_dir(self):
        out, rc = self.ssh.run(
            f"sudo mkdir -p {self.pkg.install_dir} && "
            f"sudo chmod 777 {self.pkg.install_dir} && echo OK"
        )
        assert rc == 0 and "OK" in out, f"mkdir failed: {out}"
        print(f"[setup_install_dir] {self.pkg.install_dir} ready")

    def _fix_dns(self):
        """Ensure /etc/resolv.conf exists with working nameservers."""
        check, _ = self.ssh.run("cat /etc/resolv.conf 2>/dev/null || echo MISSING")
        if "nameserver" in check:
            print("[fix_dns] resolv.conf already configured")
            return
        print("[fix_dns] resolv.conf missing — fixing ...")
        self.ssh.run("sudo systemctl start resolvconf 2>/dev/null || true && sleep 1", timeout=10)
        fix_out, _ = self.ssh.run(
            "test -f /run/resolvconf/resolv.conf && "
            "sudo ln -sf /run/resolvconf/resolv.conf /etc/resolv.conf && "
            "echo FIXED || echo MISSING"
        )
        if "MISSING" in fix_out:
            self.ssh.run("sudo systemctl start systemd-resolved 2>/dev/null || true && sleep 2", timeout=15)
            self.ssh.run(
                "test -f /run/systemd/resolve/resolv.conf && "
                "sudo ln -sf /run/systemd/resolve/resolv.conf /etc/resolv.conf || true",
                timeout=10
            )
        recheck, _ = self.ssh.run("cat /etc/resolv.conf 2>/dev/null || echo STILL_MISSING")
        if "nameserver" not in recheck:
            self.ssh.run(
                "sudo rm -f /etc/resolv.conf && "
                "printf 'nameserver 169.254.169.254\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n' "
                "| sudo tee /etc/resolv.conf > /dev/null",
                timeout=10
            )
        final, _ = self.ssh.run("cat /etc/resolv.conf 2>/dev/null || echo FAILED")
        assert "nameserver" in final, f"Could not fix resolv.conf: {final}"
        print("[fix_dns] resolv.conf fixed ✓")

    def _disable_firewall(self):
        """Disable ufw and flush iptables."""
        self.ssh.run(
            "sudo ufw disable 2>/dev/null || true && "
            "sudo systemctl stop ufw 2>/dev/null || true && "
            "sudo systemctl disable ufw 2>/dev/null || true && "
            "sudo iptables -F && sudo iptables -t nat -F && "
            "sudo iptables -t mangle -F && sudo iptables -X 2>/dev/null || true",
            timeout=15
        )
        print("[disable_firewall] ufw disabled + iptables flushed ✓")

    def _install_download_tools(self):
        """Install aria2c (parallel download) and pigz (parallel gzip, used by
        _extract_package's `tar -I pigz`). NSG attached for internet access,
        detached after. Renamed from _install_aria2c now that it installs both."""
        aria_out, aria_rc = self.ssh.run("which aria2c 2>/dev/null && aria2c --version 2>/dev/null | head -1")
        pigz_out, pigz_rc = self.ssh.run("which pigz 2>/dev/null")
        aria_ok = aria_rc == 0 and "aria2" in aria_out.lower()
        pigz_ok = pigz_rc == 0
        if aria_ok and pigz_ok:
            print(f"[install_download_tools] already installed: {aria_out.strip()}, {pigz_out.strip()}")
            return

        if self.nsg:
            self.nsg.attach()
            print("[install_download_tools] NSG attached — waiting 30s for rules to propagate ...")
            time.sleep(30)

        if self.profile.os_type == "ubuntu24":
            self._apt_install_tools(self.ssh, "install_download_tools")
        else:
            out, rc = self.ssh.run("sudo yum install -y aria2 pigz 2>&1 || sudo dnf install -y aria2 pigz 2>&1", timeout=180)
            assert rc == 0, f"aria2c/pigz install failed on RHEL:\n{out[-1500:]}"

        self.ssh.run(
            "sudo iptables -F && sudo iptables -t nat -F && "
            "sudo iptables -t mangle -F && sudo iptables -X 2>/dev/null || true",
            timeout=10
        )
        aria_verify, aria_verify_rc = self.ssh.run("which aria2c")
        pigz_verify, pigz_verify_rc = self.ssh.run("which pigz")
        assert aria_verify_rc == 0, "aria2c not found after install"
        assert pigz_verify_rc == 0, "pigz not found after install"
        print(f"[install_download_tools] installed at {aria_verify.strip()}, {pigz_verify.strip()} ✓")

    # Wait up to 5 min for the dpkg lock instead of failing at once -- on a
    # freshly booted VM, cloud-init / unattended-upgrades often hold it.
    APT_OPTS = "-o Acquire::ForceIPv4=true -o DPkg::Lock::Timeout=300"

    def _apt_install_tools(self, ssh, label: str, attempts: int = 3, wait: int = 30):
        """
        apt-get install aria2 + pigz on one Ubuntu node, with retries.

        Builds #277/#278 failed here with only "aria2c/pigz install failed":
        apt's own output was discarded, so a network/NSG problem, a mirror
        outage and a held apt lock all looked identical. Now:
          * waits for cloud-init to finish, and for the dpkg lock (APT_OPTS)
          * retries `attempts` times, `wait` seconds apart (rides out a slow
            NSG rule propagation or a short mirror blip)
          * on each failure prints the tail of apt's output plus a quick
            connectivity check of the configured mirrors, and raises with
            the last apt output so the real reason lands in the report.
        """
        last = ""
        for attempt in range(1, attempts + 1):
            ssh.run("sudo timeout 240 cloud-init status --wait >/dev/null 2>&1 || true", timeout=300)
            if attempt == 2:
                # Some images ship with universe disabled (aria2 lives there).
                ssh.run("sudo add-apt-repository universe -y 2>&1", timeout=120)
            out_u, rc_u = ssh.run(f"sudo apt-get {self.APT_OPTS} update -y 2>&1", timeout=420)
            out_i, rc_i = ssh.run(
                f"sudo DEBIAN_FRONTEND=noninteractive apt-get {self.APT_OPTS} install -y aria2 pigz 2>&1",
                timeout=480,
            )
            if rc_i == 0:
                if attempt > 1:
                    print(f"[{label}] aria2/pigz installed on attempt {attempt}/{attempts}")
                return

            last = (f"apt-get update (exit {rc_u}):\n{out_u.strip()[-1200:]}\n"
                    f"apt-get install (exit {rc_i}):\n{out_i.strip()[-1200:]}")
            print(f"[{label}] attempt {attempt}/{attempts} failed:\n{last}")
            probe, _ = ssh.run(
                "for h in $(grep -rhoE 'https?://[^/ ]+' /etc/apt/sources.list "
                "/etc/apt/sources.list.d/ 2>/dev/null | sort -u | head -4); do "
                "printf '%s -> ' \"$h\"; curl -s -o /dev/null -m 10 -w 'HTTP %{http_code}\\n' \"$h/\" "
                "|| echo 'UNREACHABLE'; done",
                timeout=60,
            )
            print(f"[{label}] mirror connectivity check:\n{probe.strip() or '(no mirrors found)'}")
            if attempt < attempts:
                time.sleep(wait)

        raise AssertionError(
            f"aria2c/pigz install failed after {attempts} attempts -- last apt output:\n{last}"
        )

    def _download_package(self):
        """Download controller package from S3 using aria2c."""
        tar_check, _ = self.ssh.run(
            f"test -f {self.pkg.tar_path} && "
            f"test ! -f {self.pkg.tar_path}.aria2 && echo COMPLETE || echo MISSING"
        )
        if "COMPLETE" in tar_check:
            size_out, _ = self.ssh.run(f"du -sh {self.pkg.tar_path} | awk '{{print $1}}'")
            print(f"[download_package] already downloaded ({size_out.strip()}) — skipping")
            if self.nsg:
                self.nsg.detach()
            return

        self.ssh.run(f"sudo rm -f {self.pkg.tar_path} {self.pkg.tar_path}.aria2 2>/dev/null || true")

        aria2c_bin_out, _ = self.ssh.run("which aria2c")
        aria2c_bin = aria2c_bin_out.strip() or "/usr/bin/aria2c"

        # Signed right before the download (node has no AWS credentials).
        # -o keeps the saved name identical to the plain URL's file name.
        dl_url = presign_s3_url(self.pkg.url)
        join_prefetch.assert_presigned_valid(dl_url, "download_package")
        print(f"[download_package] Downloading: {self.pkg.url}")
        out, rc = self.ssh.run(
            f"cd {self.pkg.install_dir} && "
            f"sudo {aria2c_bin} -x 16 -s 16 --max-tries=3 --retry-wait=10 "
            f"--connect-timeout=30 --log-level=notice "
            f"-o {shlex.quote(self.pkg.name)} {shlex.quote(dl_url)} 2>&1",
            timeout=1800
        )
        if self.nsg:
            self.nsg.detach()
            print("[download_package] NSG detached ✓")

        assert rc == 0, f"aria2c download failed (exit {rc}): {redact_presigned(out[-300:])}"

        size_out, verify_rc = self.ssh.run(
            f"test -s {self.pkg.tar_path} && du -sh {self.pkg.tar_path} | awk '{{print $1}}'"
        )
        assert verify_rc == 0, f"Downloaded file missing or empty: {self.pkg.tar_path}"
        print(f"[download_package] Downloaded {size_out.strip()} ✓")

    def _extract_package(self):
        """Extract tar.gz to install_dir. Skips if already extracted."""
        ls_out, _ = self.ssh.run(f"ls -1 {self.pkg.install_dir}/ 2>/dev/null")
        before = set(ls_out.strip().splitlines())
        already = [d for d in before if "rafay-airgapped-controller" in d and not d.endswith(".tar.gz")]
        if already:
            self.extract_dir = f"{self.pkg.install_dir}/{already[0]}"
            self.pkg._actual_extract_dir = self.extract_dir
            print(f"[extract_package] already extracted: {self.extract_dir}")
            return

        print(f"[extract_package] Extracting {self.pkg.tar_path} (pigz) ...")
        out, rc = self.ssh.run(
            f"sudo tar -I pigz -xf {self.pkg.tar_path} -C {self.pkg.install_dir} 2>&1 && echo EXTRACTED",
            timeout=3600
        )
        assert rc == 0 and "EXTRACTED" in out, f"tar extraction failed: {out[-300:]}"

        ls_after, _ = self.ssh.run(f"ls -1 {self.pkg.install_dir}/ 2>/dev/null")
        after = set(ls_after.strip().splitlines())
        new   = [e for e in (after - before) if not e.endswith(".tar.gz")]
        assert new, f"No new directory found after extraction"

        self.extract_dir = f"{self.pkg.install_dir}/{new[0]}"
        self.pkg._actual_extract_dir = self.extract_dir
        print(f"[extract_package] Extracted to {self.extract_dir} ✓")

    def _copy_radm_binary(self):
        out, rc = self.ssh.run(
            f"sudo cp {self.extract_dir}/radm /usr/bin/radm && "
            f"sudo chmod +x /usr/bin/radm && echo OK"
        )
        assert rc == 0 and "OK" in out, f"radm binary copy failed: {out}"
        print("[copy_radm_binary] radm → /usr/bin/radm ✓")

    def _create_config_yaml(self):
        """Copy template and patch all required fields."""
        config_path = f"{self.extract_dir}/config.yaml"
        tmpl_names  = ["config.yaml-airgap-tmpl", "config.yaml-tmpl", "config.yaml.tmpl"]
        tmpl_path   = None
        for name in tmpl_names:
            check, _ = self.ssh.run(f"test -f {self.extract_dir}/{name} && echo FOUND || echo MISSING")
            if "FOUND" in check:
                tmpl_path = f"{self.extract_dir}/{name}"
                break
        assert tmpl_path, f"No config template found in {self.extract_dir}"

        self.ssh.run(f"sudo cp {tmpl_path} {config_path}")

        size      = self.profile.controller_size
        ha        = "true" if self.profile.ha else "false"
        repo_path = self.extract_dir
        q         = '"'

        for patch in [
            f"sudo sed -i '/size:/s|:.*|: {q}{size}{q}|' {config_path}",
            f"sudo sed -i '/^[ ]*ha:/s|:.*|: {ha}|' {config_path}",
        ]:
            _, rc = self.ssh.run(patch)
            assert rc == 0

        self.ssh.run(f"sudo sed -i 's|^    type:.*|    type: TYPE_PLACEHOLDER|' {config_path}")
        _, rc = self.ssh.run(
            f"sudo sed -i " + "'" + r's|type: TYPE_PLACEHOLDER|type: "airgap"|' + "'" + f" {config_path}"
        )
        assert rc == 0

        self.ssh.run(f"sudo sed -i 's|archive-directory:.*|archive-directory: RAFAY_PLACEHOLDER|' {config_path}")
        _, rc = self.ssh.run(f"sudo sed -i 's|archive-directory: RAFAY_PLACEHOLDER|archive-directory: {repo_path}|' {config_path}")
        assert rc == 0

        if self.star_domain:
            self.ssh.run(f"sudo sed -i '/^[ ]*star-domain:/s|star-domain:.*|star-domain: STAR_PLACEHOLDER|' {config_path}")
            _, rc = self.ssh.run(f"sudo sed -i 's|star-domain: STAR_PLACEHOLDER|star-domain: {self.star_domain}|' {config_path}")
            assert rc == 0

        # ── Signed cert (opt-in, everything above is completely unchanged) ────
        if self.use_signed_cert:
            self._patch_signed_cert(config_path)

        print(f"[create_config_yaml] Patched: size={size} ha={ha} domain={self.star_domain} ✓")

    def _patch_signed_cert(self, config_path: str):
        """
        Replaces the controller's self-signed cert with a Let's Encrypt
        wildcard cert issued via Route53 DNS-01 (lib/certs/cert_manager.py).

        Only called when use_signed_cert=True. Does not touch config.yaml
        at all otherwise — self-signed behavior is fully preserved.
        """
        from lib.certs.cert_manager import generate_signed_cert, CertGenerationError

        assert self.star_domain, "star_domain is required to issue a signed cert"

        try:
            cert_b64, key_b64 = generate_signed_cert(
                star_domain=self.star_domain,
                email=self.cert_email,
            )
        except CertGenerationError as e:
            raise Exception(f"Signed cert generation failed: {e}") from e

        q = '"'

        # generate-self-signed-certs: false
        _, rc = self.ssh.run(
            f"sudo sed -i '/^[ ]*generate-self-signed-certs:/s|:.*|: false|' {config_path}"
        )
        assert rc == 0

        # certificate: "<base64 fullchain>"
        self.ssh.run(f"sudo sed -i '/^[ ]*certificate:/s|:.*|: CERT_PLACEHOLDER|' {config_path}")
        _, rc = self.ssh.run(f"sudo sed -i 's|CERT_PLACEHOLDER|{q}{cert_b64}{q}|' {config_path}")
        assert rc == 0

        # key: "<base64 privkey>"
        self.ssh.run(f"sudo sed -i '/^[ ]*key:/s|:.*|: KEY_PLACEHOLDER|' {config_path}")
        _, rc = self.ssh.run(f"sudo sed -i 's|KEY_PLACEHOLDER|{q}{key_b64}{q}|' {config_path}")
        assert rc == 0

        print(f"[create_config_yaml] Signed cert installed for *.{self.star_domain} ✓ "
              f"(generate-self-signed-certs=false)")

    def _setup_secondary_nodes(self):
        """HA: full setup on node2 + node3 (download, extract, config.yaml copy).
        Each node's SSH session/NSG are independent, so this runs all nodes
        concurrently via ThreadPoolExecutor instead of one-at-a-time -- cuts
        HA bringup time roughly by the number of secondary nodes. Unlike the
        old sequential loop (which stopped at the first failing node), every
        node is attempted here and failures are collected and raised together
        at the end, so one bad node no longer blocks setup on the others."""
        from concurrent.futures import ThreadPoolExecutor, as_completed

        config_path    = f"{self.extract_dir}/config.yaml"
        config_content, _ = self.ssh.run(f"sudo cat {config_path}")
        encoded_config = base64.b64encode(config_content.encode()).decode()
        padded_ids     = list(self.secondary_ids) + [""] * len(self.secondary_ips)
        nodes          = list(zip(self.secondary_ips, padded_ids))

        print(f"[setup_secondary_nodes] Setting up {len(nodes)} secondary node(s) in parallel ...")

        with ThreadPoolExecutor(max_workers=len(nodes)) as pool:
            futures = {
                pool.submit(self._setup_one_secondary_node, i, sec_ip, sec_id,
                            config_path, encoded_config): (i, sec_ip)
                for i, (sec_ip, sec_id) in enumerate(nodes, 2)
            }
            errors = []
            for future in as_completed(futures):
                i, sec_ip = futures[future]
                try:
                    future.result()
                except Exception as e:
                    errors.append(f"node{i} ({sec_ip}): {e}")

        if errors:
            raise AssertionError("Secondary node setup failed:\n" + "\n".join(errors))

    def _setup_one_secondary_node(self, i, sec_ip, sec_id, config_path, encoded_config, download_url=None):
        """Set up a single secondary node -- runs concurrently with its
        siblings, called from _setup_secondary_nodes via ThreadPoolExecutor.

        encoded_config=None (regression join-node prefetch only): do everything up to and
        including download + extract, but don't write config.yaml yet -- the controller's
        config.yaml doesn't exist until its own bringup gets there. A second call with
        the config later skips the download ("already extracted") and only writes it.

        download_url (regression job only): copy the tarball from this URL -- the
        controller's private package share -- with curl instead of downloading from S3."""
        from lib.oci.vm_manager import OCINSGManager
        from lib.ssh.ssh_client import SSHClient

        print(f"[setup_secondary_nodes] Setting up node{i} ({sec_ip}) ...")
        sec_nsg = OCINSGManager(self.oci_profile, sec_id) if (self.oci_profile and self.oci_profile.nsg_id and sec_id) else None
        sec_ssh = SSHClient(host=sec_ip, user=self.profile.user, key_path=self.profile.ssh_key)
        sec_ssh.connect()
        try:
            if self.oci_profile and self.oci_profile.is_custom_ssh_key:
                import base64
                extra_key = base64.b64decode(self.oci_profile.extra_ssh_public_key_b64).decode().strip()
                assert extra_key.startswith("ssh-"), "Decoded extra_ssh_public_key_b64 doesn't look like a public key"
                _, key_rc = sec_ssh.run(
                    "mkdir -p ~/.ssh && chmod 700 ~/.ssh && "
                    f"grep -qxF '{extra_key}' ~/.ssh/authorized_keys 2>/dev/null || "
                    f"echo '{extra_key}' >> ~/.ssh/authorized_keys && "
                    "chmod 600 ~/.ssh/authorized_keys && echo OK"
                )
                assert key_rc == 0, f"Failed to authorize custom SSH key on node{i}"
            sec_ssh.run(f"sudo mkdir -p {self.pkg.install_dir} && sudo chmod 777 {self.pkg.install_dir}")
            sec_ssh.run(
                "sudo ufw disable 2>/dev/null || true && sudo iptables -F && "
                "sudo iptables -t nat -F && sudo iptables -t mangle -F && "
                "sudo iptables -X 2>/dev/null || true",
                timeout=15
            )
            check_out, _ = sec_ssh.run(f"test -d {self.extract_dir} && echo EXISTS || echo MISSING")
            if "MISSING" in check_out:
                if sec_nsg:
                    sec_nsg.attach()
                    time.sleep(30)
                _, aria2c_rc = sec_ssh.run("which aria2c 2>/dev/null")
                _, pigz_rc   = sec_ssh.run("which pigz 2>/dev/null")
                if aria2c_rc != 0 or pigz_rc != 0:
                    if self.profile.os_type == "ubuntu24":
                        self._apt_install_tools(sec_ssh, f"setup_secondary_nodes node{i}")
                    else:
                        out, rc = sec_ssh.run("sudo yum install -y aria2 pigz 2>&1 || sudo dnf install -y aria2 pigz 2>&1", timeout=180)
                        assert rc == 0, f"aria2c/pigz install failed on node{i}:\n{out[-1500:]}"
                    sec_ssh.run("sudo iptables -F && sudo iptables -t nat -F && sudo iptables -t mangle -F 2>/dev/null || true", timeout=10)
                tar_check, _ = sec_ssh.run(
                    f"test -f {self.pkg.tar_path} && test ! -f {self.pkg.tar_path}.aria2 && echo COMPLETE || echo MISSING"
                )
                if "MISSING" in tar_check and download_url:
                    print(f"[setup_secondary_nodes] node{i}: copying package from the controller: {download_url}")
                    t0 = time.time()
                    cp_out, cp_rc = sec_ssh.run(
                        f"cd {self.pkg.install_dir} && sudo rm -f {shlex.quote(self.pkg.name)}.aria2 && "
                        f"sudo curl -fsS --retry 3 --retry-delay 10 --limit-rate {join_prefetch.SHARE_RATE_LIMIT} "
                        f"-o {shlex.quote(self.pkg.name)} {shlex.quote(download_url)} 2>&1",
                        timeout=3600
                    )
                    assert cp_rc == 0, f"Copy from controller failed on node{i} (rc={cp_rc}): {cp_out[-300:]}"
                    size_out, _ = sec_ssh.run(f"du -sh {self.pkg.tar_path} | awk '{{print $1}}'")
                    print(f"[setup_secondary_nodes] node{i}: copied {size_out.strip()} from the controller "
                          f"in {time.time() - t0:.0f}s (no S3)")
                    tar_check = "COMPLETE"
                if "MISSING" in tar_check:
                    aria2c_bin_out, _ = sec_ssh.run("which aria2c")
                    aria2c_bin = aria2c_bin_out.strip() or "/usr/bin/aria2c"
                    # Signed per node, right before its own download, so a
                    # slow sibling can't leave this node with a stale link.
                    dl_url = presign_s3_url(self.pkg.url)
                    join_prefetch.assert_presigned_valid(dl_url, f"setup_secondary_nodes node{i}")
                    print(f"[setup_secondary_nodes] node{i}: Downloading: {self.pkg.url}")
                    dl_out, dl_rc = sec_ssh.run(
                        f"cd {self.pkg.install_dir} && "
                        f"sudo {aria2c_bin} -x 16 -s 16 --max-tries=3 --connect-timeout=30 "
                        f"-o {shlex.quote(self.pkg.name)} {shlex.quote(dl_url)} 2>&1",
                        timeout=1800
                    )
                    assert dl_rc == 0, f"Download failed on node{i}: {redact_presigned(dl_out[-200:])}"
                if sec_nsg:
                    sec_nsg.detach()
                ext_out, ext_rc = sec_ssh.run(
                    f"sudo tar -I pigz -xf {self.pkg.tar_path} -C {self.pkg.install_dir} 2>&1 && echo EXTRACTED",
                    timeout=3600
                )
                assert ext_rc == 0 and "EXTRACTED" in ext_out, f"Extraction failed on node{i}"
            else:
                print(f"[setup_secondary_nodes] node{i}: already extracted — skipping")
                if sec_nsg:
                    try: sec_nsg.detach()
                    except: pass

            if encoded_config is None:
                print(f"[setup_secondary_nodes] node{i} ({sec_ip}) package downloaded + extracted ✓ "
                      f"(config.yaml written later)")
                return
            write_out, write_rc = sec_ssh.run(
                f"echo '{encoded_config}' | base64 -d | sudo tee {config_path} > /dev/null && echo OK"
            )
            assert write_rc == 0 and "OK" in write_out, f"config.yaml copy failed on node{i}"
            print(f"[setup_secondary_nodes] node{i} ({sec_ip}) ready ✓")
        finally:
            sec_ssh.disconnect()

    # radm flags that are passed to a subcommand ONLY if that subcommand's own
    # --help lists them. radm 4.3+ runs preflight by default and aborts in
    # non-interactive (no-TTY) sessions like ours; older builds either lack
    # the flag or default it to true, so they are unaffected.
    RADM_OPTIONAL_FLAGS = ("--skip-preflight",)

    def _radm_flags(self, subcommand: str) -> str:
        """
        Return the optional flags (RADM_OPTIONAL_FLAGS) supported by
        `radm <subcommand>` in this package, e.g. "--skip-preflight" or "".

        Detected from `radm <subcommand> --help` on node1 and cached per
        subcommand, so each help call runs once per bringup. Secondary nodes
        run the same radm binary (same package), so node1's answer applies
        to them too. Never raises -- on any error, returns "" (no extra flags).
        """
        cache = self.__dict__.setdefault("_radm_flag_cache", {})
        if subcommand in cache:
            return cache[subcommand]
        try:
            help_out, _ = self.ssh.run(
                f"cd {self.extract_dir} && sudo ./radm {subcommand} --help 2>&1", timeout=30
            )
        except Exception as e:
            print(f"[radm_flags] `radm {subcommand} --help` failed ({e}) — using no optional flags")
            help_out = ""
        supported = [f for f in self.RADM_OPTIONAL_FLAGS if f in help_out]
        cache[subcommand] = " ".join(supported)
        if supported:
            print(f"[radm_flags] WARNING: `radm {subcommand}` will run with {cache[subcommand]} "
                  f"(preflight checks skipped)")
        else:
            print(f"[radm_flags] `radm {subcommand}`: no optional flags supported — running as-is")
        return cache[subcommand]

    def _radm_init(self):
        """radm init on node1, kubeconfig setup, HA join on node2+3
        (each joined secondary node also gets kubeconfig setup)."""
        self.ssh.run("sudo systemctl stop consul kubelet 2>/dev/null || true && sleep 2", timeout=15)
        self.ssh.run("sudo kubeadm reset -f 2>/dev/null || true", timeout=30)
        self.ssh.run(
            "sudo rm -rf /etc/kubernetes /var/lib/kubelet /var/lib/etcd "
            "/var/run/kubernetes /tmp/rafay-infra /var/lib/consul "
            "/etc/consul.d/rafay*.hcl /etc/consul.d/rafay*.json 2>/dev/null || true",
            timeout=15
        )
        self.ssh.run(
            "sudo rm -rf /etc/containerd/certs.d/ && sudo rm -f /etc/containerd/config.toml 2>/dev/null || true",
            timeout=10
        )
        self.ssh.run("sudo systemctl restart containerd && sleep 5", timeout=30)

        init_flags = self._radm_flags("init")
        cmd = f"cd {self.extract_dir} && sudo ./radm init {init_flags} --config config.yaml 2>&1"
        print(f"[radm_init] Running radm init ...\n[radm_init] $ {cmd}")
        out, rc = self.ssh.run(cmd, timeout=1800)
        assert rc == 0, f"radm init failed (exit {rc}): {out[-500:]}"
        print("[radm_init] radm init complete ✓")

        _, krc = self.ssh.run(f"{KUBECONFIG_SETUP_CMD} && echo OK")
        assert krc == 0, "kubeconfig setup failed"

        if self.profile.ha and self.secondary_ips:
            self._ha_join(out)

        expected = 3 if (self.profile.ha and self.secondary_ips) else 1
        print(f"[radm_init] Polling {expected} node(s) Ready every 30s for 5 min ...")
        self._poll_nodes_ready(
            interval=PHASE_WAIT["radm_init"]["interval"],
            max_wait=PHASE_WAIT["radm_init"]["max_wait"],
            expected_count=expected,
        )

    @staticmethod
    def _parse_ha_join_from_output(output: str):
        """
        Extract (primary_ip, token, ca_hash, cert_key) from radm init's own
        printed control-plane join block, e.g.:

            radm join 10.0.0.240:6443 --token 6dcqo9.7ree7r8kxb0cfq39 \\
                --discovery-token-ca-cert-hash sha256:2602d27f... \\
                --control-plane --certificate-key dd4cfc16... --config config.yaml

        radm init also prints a second, worker-node join block further down
        that lacks --control-plane/--certificate-key. Requiring
        --control-plane immediately after the hash ensures we always match
        the control-plane block, never the worker one.
        """
        import re
        # Collapse "\" + newline shell continuations so line-wrapping
        # differences between radm/package versions don't break the match.
        flat = re.sub(r"\\\s*\n\s*", " ", output)

        m = re.search(
            r"radm join (\S+):6443\s+"
            r"--token (\S+)\s+"
            r"--discovery-token-ca-cert-hash sha256:(\S+)\s+"
            r"--control-plane\s+--certificate-key (\S+)",
            flat,
        )
        assert m, "Could not find control-plane join command in radm init output"

        pri_ip, token, ca_hash, cert_key = m.groups()
        print(f"[ha_join] pri_ip   : {pri_ip}")
        print(f"[ha_join] token    : {token}")
        print(f"[ha_join] ca_hash  : {ca_hash}")
        print(f"[ha_join] cert_key : {cert_key}")
        return pri_ip, token, ca_hash, cert_key

    def _ha_join(self, radm_init_output: str):
        """
        Build join command and run radm join on secondary nodes.

        token / ca_hash / pri_ip / cert_key are parsed directly out of radm
        init's own printed control-plane join command — NOT re-derived via
        kubeadm/openssl/`radm init phase infra upload-certs`. That subcommand
        isn't guaranteed to exist across package versions (confirmed missing
        entirely on v3.1.x-master-1-35 — build #31 RCA) and re-deriving
        values radm init already handed us was unnecessary scope creep.
        radm init is the single source of truth for these values.

        NOTE: an etcd-learner-never-promoted failure (radm join succeeds,
        but the new member is left stuck as a non-voting learner --
        confirmed on shc-127, fixable manually via `etcdctl member
        promote`) is NOT worked around here. Per the standing rule that
        automation must not add steps absent from the manual bringup
        documentation: if the documented manual process is just `radm
        init` + `radm join` with no etcd-learner check, then a real
        customer following those same docs would hit this exact failure
        too -- silently promoting the learner in automation would hide a
        genuine radm/kubeadm bug behind a green test run instead of
        surfacing it. This should be filed as a product bug against
        radm's join/promotion sequence, not patched around in test code.

        Each secondary node's join is still isolated in its own
        try/except -- confirmed on shc-127 that a failure on node2
        silently skipped node3 entirely (kubelet.service didn't even
        exist there). That part is a pure test-harness robustness fix
        (which nodes get ATTEMPTED), not a change to what runs ON any
        node, so it doesn't fall under the same rule -- errors are
        collected and raised together at the end so every node is always
        attempted, matching the pattern already used in
        _setup_secondary_nodes.

        After a node joins successfully, kubeconfig is set up on it via
        _setup_kubeconfig_on_secondary(). Skipped for a node whose join
        failed, so a join failure isn't followed by a misleading second
        kubeconfig error.
        """
        pri_ip, token, ca_hash, cert_key = self._parse_ha_join_from_output(radm_init_output)

        join_flags = self._radm_flags("join")
        join_cmd = (
            f"cd {self.extract_dir} && sudo ./radm join {join_flags} {pri_ip}:6443 "
            f"--token {token} --discovery-token-ca-cert-hash sha256:{ca_hash} "
            f"--control-plane --certificate-key {cert_key} --config config.yaml"
        )
        print(f"[ha_join] $ {join_cmd}")

        print("[ha_join] Waiting 60s for etcd to stabilize ...")
        time.sleep(60)

        errors = []
        for i, sec_ip in enumerate(self.secondary_ips, 2):
            try:
                prereq = [
                    "ssh", "-i", self.profile.ssh_key,
                    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "ConnectTimeout=30", f"{self.profile.user}@{sec_ip}",
                    f"sudo systemctl stop consul 2>/dev/null || true && "
                    f"sudo rm -rf /var/lib/consul /etc/consul.d/rafay*.hcl /etc/consul.d/rafay*.json 2>/dev/null || true && "
                    f"sudo mkdir -p /run/systemd/resolve && "
                    f"printf 'nameserver 169.254.169.254\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n' "
                    f"| sudo tee /run/systemd/resolve/resolv.conf > /dev/null && "
                    f"sudo rm -f /etc/resolv.conf && "
                    f"printf 'nameserver 169.254.169.254\nnameserver 8.8.8.8\nnameserver 8.8.4.4\n' "
                    f"| sudo tee /etc/resolv.conf > /dev/null && "
                    f"grep -q 'k8master.service.edgedc.consul' /etc/hosts || "
                    f"echo '{pri_ip} k8master.service.edgedc.consul' | sudo tee -a /etc/hosts && echo PREREQ_DONE"
                ]
                subprocess.run(prereq, capture_output=True, text=True, timeout=30)

                ssh_join = [
                    "ssh", "-i", self.profile.ssh_key,
                    "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
                    "-o", "ServerAliveInterval=30", "-o", "ServerAliveCountMax=60",
                    "-o", "ConnectTimeout=30", f"{self.profile.user}@{sec_ip}",
                    join_cmd
                ]
                join_rc  = 1
                join_out = ""
                for attempt in range(1, 4):
                    if attempt > 1:
                        print(f"[ha_join] node{i}: retry {attempt}/3 ...")
                        time.sleep(30)
                    result   = subprocess.run(ssh_join, capture_output=True, text=True, timeout=1800)
                    join_out = (result.stdout + result.stderr).strip()
                    join_rc  = result.returncode
                    if join_rc == 0:
                        break
                    # Full output printed here (not just a truncated tail)
                    # so the actual failed pre-flight check row is visible
                    # in console -- `radm join`'s own pre-flight table can
                    # run to several KB.
                    print(f"[ha_join] node{i} attempt {attempt}/3 failed (exit {join_rc}):\n{join_out}\n")
                    if "can only promote a learner" not in join_out and "FailedPrecondition" not in join_out:
                        break

                assert join_rc == 0, (
                    f"radm join failed on node{i} ({sec_ip}) after {attempt} attempt(s) -- "
                    f"see full output printed above"
                )
                print(f"[ha_join] node{i} ({sec_ip}) joined ✓")
                self._setup_kubeconfig_on_secondary(i, sec_ip)
            except Exception as e:
                errors.append(f"node{i} ({sec_ip}): {e}")

        if errors:
            raise AssertionError("HA join failed:\n" + "\n".join(errors))

    def _setup_kubeconfig_on_secondary(self, i: int, sec_ip: str):
        """
        Same kubeconfig step node1 gets in _radm_init, run on a joined
        secondary node. This is part of the documented manual HA bringup,
        so it doesn't violate the no-undocumented-steps rule in _ha_join.

        Uses subprocess + system ssh (same as the join) rather than
        paramiko. Retries because the node's own apiserver can take a few
        seconds to settle right after join, so the kubectl check may fail
        on the first try even though the copy succeeded.
        """
        ssh_cmd = [
            "ssh", "-i", self.profile.ssh_key,
            "-o", "StrictHostKeyChecking=no", "-o", "UserKnownHostsFile=/dev/null",
            "-o", "ConnectTimeout=30", f"{self.profile.user}@{sec_ip}",
            f"{KUBECONFIG_SETUP_CMD} && kubectl get nodes --no-headers >/dev/null && echo KUBECTL_OK",
        ]
        out = ""
        for attempt in range(1, 4):
            result = subprocess.run(ssh_cmd, capture_output=True, text=True, timeout=120)
            out = (result.stdout + result.stderr).strip()
            if result.returncode == 0 and "KUBECTL_OK" in out:
                print(f"[ha_join] node{i} ({sec_ip}) kubeconfig configured, kubectl works ✓")
                return
            print(f"[ha_join] node{i} kubeconfig attempt {attempt}/3 failed:\n{out}")
            if attempt < 3:
                time.sleep(15)
        raise AssertionError(f"kubeconfig setup failed on node{i} ({sec_ip}): {out[-300:]}")

    def _radm_dependency(self):
        """
        Run: sudo ./radm dependency --config config.yaml

        Installs cert-manager, istio, and elasticsearch (rafay-es) via Helm.
        Command timeout is 1800s (30 min) -- matches radm_init's timeout, since
        this phase does comparable Helm-install work and 10 minutes proved too
        tight under normal OCI resource contention / image pull latency (a run
        was observed still actively creating Helm resources for istio-services
        and rafay-es when a previous 600s timeout fired mid-apply).
        """
        dep_flags = self._radm_flags("dependency")
        cmd = f"cd {self.extract_dir} && sudo ./radm dependency {dep_flags} --config config.yaml 2>&1"
        print(f"[radm_dependency] Running radm dependency ...\n[radm_dependency] $ {cmd}")
        out, rc = self.ssh.run(cmd, timeout=1800)
        assert rc == 0, f"radm dependency failed (exit {rc}): {out[-300:]}"
        print("[radm_dependency] complete ✓ — polling pods ...")
        self._poll_pods_running(
            interval=PHASE_WAIT["radm_dependency"]["interval"],
            max_wait=PHASE_WAIT["radm_dependency"]["max_wait"],
            label="after radm dependency",
        )

    def _radm_application(self):
        app_flags = self._radm_flags("application")
        cmd = f"cd {self.extract_dir} && sudo ./radm application {app_flags} --config config.yaml 2>&1"
        print(f"[radm_application] Running radm application ...\n[radm_application] $ {cmd}")
        out, rc = self.ssh.run(cmd, timeout=2400)
        assert rc == 0, f"radm application failed (exit {rc}): {out[-300:]}"
        print("[radm_application] complete ✓ — polling pods ...")
        self._poll_pods_running(
            interval=PHASE_WAIT["radm_application"]["interval"],
            max_wait=PHASE_WAIT["radm_application"]["max_wait"],
            label="after radm application",
        )


    def _radm_cluster(self):
        """
        Run radm cluster with retry on 502 Bad Gateway errors.

        502 happens when the registry pod restarts mid-upload (large image
        sets — 300+ images — can trigger registry restarts under load).
        Retries from scratch after waiting for the registry to recover.
        """
        max_retries = 3
        retry_wait  = 60
        cluster_flags = self._radm_flags("cluster")
        cmd = f"cd {self.extract_dir} && sudo ./radm cluster {cluster_flags} --config config.yaml 2>&1"
        print(f"[radm_cluster] $ {cmd}")

        for attempt in range(1, max_retries + 1):
            print(f"[radm_cluster] attempt {attempt}/{max_retries} ...")
            out, rc = self.ssh.run_stream(
                cmd,
                timeout=2400,
                prefix="[radm cluster]",
            )

            if rc == 0:
                print("[radm_cluster] complete ✓ — polling pods ...")
                self._poll_pods_running(
                    interval=PHASE_WAIT["radm_cluster"]["interval"],
                    max_wait=PHASE_WAIT["radm_cluster"]["max_wait"],
                    label="after radm cluster",
                )
                return

            # 502 Bad Gateway — registry pod restarted mid-upload
            if "502" in out or "Bad Gateway" in out:
                if attempt < max_retries:
                    print(f"[radm_cluster] ⚠ 502 Bad Gateway — registry pod may have restarted")
                    print(f"[radm_cluster] Waiting {retry_wait}s for registry to recover ...")
                    time.sleep(retry_wait)

                    # Wait for ops-console pod to be ready before retrying
                    deadline = time.time() + 300
                    while time.time() < deadline:
                        pod_out, _ = self.ssh.run(
                            "kubectl get pods -n rafay-core -l app=ops-console "
                            "--no-headers 2>/dev/null | grep -c Running || echo 0"
                        )
                        if pod_out.strip() != "0":
                            print(f"[radm_cluster] ops-console ready — retrying ...")
                            break
                        print(f"[radm_cluster] ops-console not ready — waiting 15s ...")
                        time.sleep(15)
                else:
                    raise Exception(
                        f"radm cluster failed with 502 Bad Gateway after {max_retries} attempts.\n"
                        f"Registry pod keeps restarting under image upload load.\n"
                        f"Check ops-console pod logs:\n"
                        f"  kubectl logs -n rafay-core -l app=ops-console --tail=50\n"
                        f"Last output: {out[-300:]}"
                    )
            else:
                # Non-502 failure — fail immediately, don't retry
                raise Exception(f"radm cluster failed (exit {rc}): {out[-300:]}")

    def _configure_dev_noc(self):
        """
        Configure dev-noc so `ssh shc-<build_no>` reaches this controller,
        and a `shc-<build_no>` kubeconfig context is merged into dev-noc's
        shared kubeconfig. Runs once, after radm_cluster succeeds -- "as
        soon as the controller is fully up."

        Pulls the private key content from self.profile.ssh_key (the same
        file already used for every other SSH connection in this class)
        and /etc/kubernetes/admin.conf from this node (self.ssh, already
        connected) -- no new credentials/config needed beyond what
        bringup already has.

        Non-fatal by design: dev-noc access is a convenience for humans,
        not a correctness requirement for the controller itself. A failure
        here is logged loudly but does not fail the overall bringup --
        matches the intent of the whole feature (this should never be the
        reason a CI run goes red).
        """
        from lib.devnoc.devnoc_manager import DevNocManager, DevNocError

        try:
            with open(self.profile.ssh_key, "r") as f:
                ssh_key_content = f.read()
        except Exception as e:
            print(f"[configure_dev_noc] Could not read private key at {self.profile.ssh_key} ({e}) — skipping")
            return

        kubeconfig_out, kubeconfig_rc = self.ssh.run("sudo cat /etc/kubernetes/admin.conf")
        if kubeconfig_rc != 0 or not kubeconfig_out.strip():
            print(f"[configure_dev_noc] Could not read /etc/kubernetes/admin.conf (exit {kubeconfig_rc}) — skipping")
            return

        try:
            devnoc = DevNocManager()
            devnoc.configure(
                build_no=self.build_no,
                controller_ip=self.controller_ip,
                ssh_key_content=ssh_key_content,
                kubeconfig_content=kubeconfig_out,
                user=self.profile.user,
            )
            print(f"[configure_dev_noc] dev-noc configured — 'ssh shc-{self.build_no}' and "
                  f"kubectl context 'shc-{self.build_no}' should now work from dev-noc ✓")
        except DevNocError as e:
            print(f"[configure_dev_noc] WARNING — dev-noc configuration failed (non-fatal): {e}")

    def cleanup_dev_noc(self):
        """
        Remove this build's SSH alias + kubeconfig context from dev-noc.
        NOT wired into run() -- call this explicitly from wherever teardown
        already runs (the same place that decides run_cleanup / destroys
        the VM), since ControllerBringup itself has no teardown/destroy
        logic of its own to hook onto. Safe to call even if
        _configure_dev_noc never ran or failed -- DevNocManager.cleanup()
        is itself non-fatal on failure.
        """
        if not self.build_no:
            print("[cleanup_dev_noc] build_no not set — nothing to clean up")
            return
        from lib.devnoc.devnoc_manager import DevNocManager
        DevNocManager().cleanup(self.build_no)

    # ── Poll helpers ──────────────────────────────────────────────────────────

    def _poll_nodes_ready(self, interval: int, max_wait: int, expected_count: int = 1):
        """Poll kubectl get nodes every `interval` seconds until `expected_count` nodes Ready."""
        deadline = time.time() + max_wait
        attempt  = 0
        while time.time() < deadline:
            attempt += 1
            out, rc = self.ssh.run(
                "kubectl get nodes --no-headers 2>/dev/null || /usr/local/bin/kubectl get nodes --no-headers 2>&1"
            )
            lines = [l for l in out.splitlines() if l.strip()]
            ready = [l for l in lines if "Ready" in l and "NotReady" not in l]
            print(f"[poll_nodes] attempt {attempt}: {len(ready)}/{len(lines)} Ready (need {expected_count})")
            if len(ready) >= expected_count:
                print(f"[poll_nodes] {expected_count} node(s) Ready ✓")
                return
            time.sleep(interval)
        out, _ = self.ssh.run("kubectl get nodes 2>&1")
        print(f"[poll_nodes] Timeout after {max_wait}s — current state:\n{out}")

    def _poll_pods_running(self, interval: int, max_wait: int, label: str = ""):
        """Poll kubectl get pods -A every `interval` seconds until all Running/Completed.

        Self-hosted-controller-regression only (env vars, see lib/controller/pod_triage.py):
          * SHC_ALLOW_UNSCHEDULABLE_PODS -- allow-listed pods that are Pending with no
            node don't block; they're printed as a warning.
          * SHC_FAIL_FAST_UNSCHEDULABLE -- once every blocking pod is Pending with a
            FailedScheduling event for FAIL_FAST_GRACE_S, stop waiting (it can't fix itself).
          * Either way, Pending pods get a `kubectl describe` dump when we give up.
        Without those env vars this behaves exactly as before."""
        start        = time.time()
        deadline     = start + max_wait
        attempt      = 0
        stable_count = 0
        prev_total   = 0
        fail_fast    = pod_triage.fail_fast_enabled()
        allow        = pod_triage.allowed_prefixes()
        run          = lambda c, t: self.ssh.run(c, timeout=t)
        warned_allow = set()

        while time.time() < deadline:
            attempt += 1
            out, rc = self.ssh.run(
                "kubectl get pods -A --no-headers 2>/dev/null || /usr/local/bin/kubectl get pods -A --no-headers 2>&1"
            )
            if rc != 0:
                print(f"[poll_pods][{label}] kubectl not ready (attempt {attempt}) ...")
                stable_count = 0
                time.sleep(interval)
                continue

            lines     = [l for l in out.splitlines() if l.strip()]
            total     = len(lines)
            not_ready = [l for l in lines if "Running" not in l and "Completed" not in l]
            print(f"[poll_pods][{label}] attempt {attempt}: {total - len(not_ready)}/{total} Running")

            if (allow or fail_fast) and not_ready:
                blocking = []
                for l in not_ready:
                    cols = l.split() + ["", "", "", ""]
                    ns, pod, status = cols[0], cols[1], cols[3]
                    if allow and status == "Pending" and any(pod.startswith(p) for p in allow):
                        if pod not in warned_allow:
                            msg = pod_triage.failed_scheduling_message(run, ns, pod)
                            print(f"[poll_pods][{label}] ⚠ allow-listed unschedulable pod {ns}/{pod} -- not waiting for it"
                                  + (f" (scheduler: {msg})" if msg else ""))
                            warned_allow.add(pod)
                        continue
                    blocking.append((ns, pod, status))
                if not blocking:
                    not_ready = []
                elif fail_fast and time.time() - start >= pod_triage.FAIL_FAST_GRACE_S \
                        and all(st == "Pending" for _, _, st in blocking):
                    reasons = {f"{ns}/{pod}": pod_triage.failed_scheduling_message(run, ns, pod)
                               for ns, pod, _ in blocking}
                    if all(reasons.values()):
                        print(f"[poll_pods][{label}] ✗ giving up early after {time.time() - start:.0f}s "
                              f"(limit {max_wait}s): every blocking pod is unschedulable --")
                        for ns, pod, _ in blocking:
                            print(f"  {ns}/{pod}: {reasons[f'{ns}/{pod}']}")
                            print(pod_triage.describe_pod(run, ns, pod))
                        return

            if not not_ready and total > 0:
                stable_count = stable_count + 1 if total == prev_total else 0
                if stable_count >= 2:
                    print(f"[poll_pods][{label}] All {total} pods Running/Completed ✓")
                    return
            else:
                stable_count = 0

            prev_total = total
            time.sleep(interval)

        out, _ = self.ssh.run("kubectl get pods -A --no-headers 2>&1")
        lines     = [l for l in out.splitlines() if l.strip()]
        not_ready = [l for l in lines if "Running" not in l and "Completed" not in l]
        print(f"[poll_pods][{label}] Timeout after {max_wait}s — {len(not_ready)} pods not ready")
        print(out)
        if fail_fast or allow:
            for l in not_ready[:10]:
                cols = l.split()
                if len(cols) >= 4 and cols[3] == "Pending":
                    print(f"[poll_pods][{label}] describe {cols[0]}/{cols[1]}:")
                    print(pod_triage.describe_pod(run, cols[0], cols[1]))