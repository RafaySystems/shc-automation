"""Root conftest — CLI options, session fixtures, controller profile injection."""

import os
import base64
import pytest
from utils.config_loader import (
    load_controller_profile,
    load_config,
    load_package_profile,
)
from utils.helpers import load_canned_patch_commands

# NOTE: SSMManager / BackupRestoreManager are deliberately NOT imported
# here at module level. They're imported lazily inside the ssm_manager
# and br_manager fixtures below instead -- that way a controller-upgrade
# or bringup-only run never touches lib.aws / lib.backup_restore at all,
# and pytest collection can't fail over those modules regardless of
# whether they're present in this checkout. Backup-restore work is being
# picked back up later; this keeps it fully decoupled from upgrade
# qualification in the meantime.

def decode_commands(b64_str: str) -> list:
    """
    Decodes a base64-encoded multi-line string (from a Jenkins textarea)
    into a list of commands, one per non-blank line. Returns [] for
    None/empty input -- callers can pass the result straight to
    UpgradeEngine's pre_commands / after_radm_dependency_commands /
    after_radm_application_commands with no further checking.
    """
    if not b64_str:
        return []
    try:
        text = base64.b64decode(b64_str).decode("utf-8")
    except Exception as e:
        print(f"[conftest] WARNING: could not decode patch commands ({e}) — treating as empty")
        return []
    return [line.strip() for line in text.splitlines() if line.strip()]


# Populated as tests run (test_create_org_and_user, _attach_qr_and_secret,
# wherever OCIProfile/build info is available) and printed once, at the very
# end of console output, by pytest_terminal_summary below. Single conftest.py
# in this repo -- other test files can safely `from conftest import
# CONTROLLER_SUMMARY` without the multi-conftest import-identity risk that
# would otherwise apply.
CONTROLLER_SUMMARY = {}


def _add_ssh_key_info(config):
    """
    Build the SSH key entries here rather than in a test, so a failed
    login/MFA test can't hide them. Uses only values known at startup.
    setdefault() keeps anything a test already set.
    """
    if config.getoption("--extra-ssh-public-key-b64"):
        CONTROLLER_SUMMARY.setdefault(
            "Custom SSH Key",
            "No private key can be generated for user custom public key",
        )
        return

    build_url = os.environ.get("BUILD_URL", "")
    if build_url:
        CONTROLLER_SUMMARY.setdefault(
            "SSH Key Download", f"{build_url.rstrip('/')}/artifact/keys/oci.key"
        )
    else:
        local_key = os.environ.get("RAUTO_OCI_SSH_KEY") or config.getoption("--ssh-key")
        if local_key:
            CONTROLLER_SUMMARY.setdefault("SSH Key (local)", local_key)


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    _add_ssh_key_info(config)
    if not CONTROLLER_SUMMARY:
        return
    terminalreporter.write_sep("=", "Controller Info")
    for key, value in CONTROLLER_SUMMARY.items():
        terminalreporter.write_line(f"{key:20s}: {value}")

def pytest_addoption(parser):
    parser.addoption("--env",             default="dev",  help="Config env: dev | staging")
    parser.addoption("--controller-ip",   default=None,   help="Override controller IP (skips provisioning)")
    parser.addoption("--provision",       action="store_true", default=False,
                     help="Force fresh VM provisioning via Terraform, overriding dev.yaml's controller.provision value")
    parser.addoption("--ssh-key",         default=None,   help="Path to SSH private key (.pem)")
    parser.addoption("--ssh-user",        default=None,   help="SSH username (default: ubuntu)")
    parser.addoption("--controller-size", default=None,   help="S | M | L | POC")
    parser.addoption("--ha",              default=None,   help="true | false")
    parser.addoption("--os-type",         default=None,   help="ubuntu24 | rhel8 | rhel9 | rhel10")
    parser.addoption("--build-no",        default=None,   help="Build number -> VM display name e.g. 42")
    parser.addoption("--keep-vm",         action="store_true", default=False,
                     help="Skip terraform destroy after session")
    parser.addoption("--extra-ssh-public-key-b64", default=None,
                     help="Base64-encoded additional SSH public key to authorize on the new controller VM(s), alongside the default automation key")

    # ── Bringup package -- URL only, no name-based derivation ────────────────
    # UPDATED per team design review (2026-07-22): --package-name and the
    # is_dev-checkbox/RC-heuristic bucket-guessing were dropped entirely.
    # Jenkins always passes a full, exact URL now -- nothing here parses
    # the filename for meaning.
    parser.addoption("--package-url",     default=None,   help="Full URL for the bringup install package")

    parser.addoption("--secondary-ips",   default=None,   help="Comma-separated IPs of secondary nodes e.g. 1.2.3.4,5.6.7.8")
    parser.addoption("--secondary-ids",   default=None,   help="Comma-separated OCI instance IDs of secondary nodes")
    parser.addoption("--controller-instance-id", default=None, help="OCI instance ID of primary node (for NSG in static IP mode)")
    parser.addoption("--skip-bringup",    action="store_true", default=False,
                     help="Skip controller bringup — run validation tests only against existing install")

    # ── Upgrade flags ──────────────────────────────────────────────────────────
    # UPDATED per team design review (2026-07-22): no more hop chains, no
    # controller_type, no src-version/dst-version. Always a direct upgrade
    # from --package-url straight to --dst-package-url -- both full URLs,
    # zero parsing. See lib/upgrade/upgrade_engine.py's UpgradeEngine: version
    # strings are now purely cosmetic log labels with no control-flow
    # depending on them.
    parser.addoption("--dst-package-url", default=None,
                     help="Full URL for the destination (upgrade target) package")
    parser.addoption("--skip-upgrade",    action="store_true", default=False,
                     help="Skip upgrade — run validation only")

    # ── Backup-restore -- runs in the SAME pytest session as bringup/upgrade,
    # not a separate job. Tests are marked @pytest.mark.backup_restore and
    # skipped by default (see pytest_collection_modifyitems below) -- this
    # flag is the single on/off switch for including them in this run.
    parser.addoption("--run-backup-restore", action="store_true", default=False,
                     help="Also run backup-restore tests (marked backup_restore) in this session")
    parser.addoption("--src-version", default=None,
                     help="Plain src version label from Jenkins (e.g. '3.1-39'). "
                          "Optional -- omit when invoking pytest directly.")
    parser.addoption("--dst-version", default=None,
                     help="Plain dst version label from Jenkins (e.g. '3.1-40-1'). "
                          "Optional -- omit when invoking pytest directly.")

    # ── Ad-hoc patch commands -- from the three Jenkins checkbox+textarea
    # pairs. Base64-encoded to survive the trip through a Groovy sh step
    # without newline/quoting corruption (same pattern already used for
    # transferring config.yaml content to secondary nodes). These commands
    # come straight from a Jenkins textbox with no code review --
    # UpgradeEngine's _run_commands() deliberately warns-and-continues on
    # failure rather than aborting the whole upgrade over one bad line.
    parser.addoption("--pre-dependency-commands-b64",    default=None,
                     help="Base64-encoded commands to run before radm dependency (using new tar)")
    parser.addoption("--after-dependency-commands-b64",  default=None,
                     help="Base64-encoded commands to run after radm dependency")
    parser.addoption("--after-application-commands-b64", default=None,
                     help="Base64-encoded commands to run after radm application")

    # ── Backup & restore flags ──────────────────────────────────────────────
    parser.addoption("--aws-profile",     default=None,   help="AWS profile name from ~/.aws/credentials (e.g. dev-noc)")
    parser.addoption("--instance-id",     default="i-0e38286eeff640732", help="SSM instance ID of dev-noc")
    parser.addoption("--region",          default="us-west-1", help="AWS region for SSM")
    parser.addoption("--s3-region",       default="us-west-2", help="AWS region for the S3 bucket")
    parser.addoption("--br-poll-interval", action="store", type=int, default=10, help="Seconds between log polls")
    parser.addoption("--br-max-wait",     action="store", type=int, default=7200, help="Max seconds to wait for the full backup-restore run")

    # ── Signed cert (Let's Encrypt via Route53 DNS-01) ────────────────────────
    parser.addoption("--signed-cert",     action="store_true", default=False,
                     help="Issue a Let's Encrypt wildcard cert via Route53 DNS-01 "
                          "instead of the controller's self-signed default")

    # ── SKU loading -- runs in the SAME pytest session, right after
    # signup/login succeeds. Same on/off-switch pattern as
    # --run-backup-restore above: test is marked @pytest.mark.sku_load and
    # skipped by default (see pytest_collection_modifyitems below).
    # --sku-tarball-url is deliberately checked TWICE (once in
    # Rauto.jenkinsfile before this flag is even passed, again here) --
    # belt and suspenders against a stale/leftover value ever silently
    # triggering a load when --load-skus wasn't actually set, whether
    # that's from a Jenkins parameter carrying forward or a direct pytest
    # invocation that passes --sku-tarball-url without --load-skus.
    parser.addoption("--load-skus",       action="store_true", default=False,
                     help="Load SKUs onto the controller after signup/login succeeds (marked sku_load)")
    parser.addoption("--sku-tarball-url", default=None,
                     help="Full URL to the version-specific ncp-templates tarball. "
                          "Only read when --load-skus is also set.")

    # ── Controller regression (node lifecycle) -- same on/off-switch pattern
    # as --run-backup-restore / --load-skus: tests in
    # tests/regression/test_controller_regression.py are marked
    # @pytest.mark.controller_regression and skipped unless this is set.
    parser.addoption("--run-controller-regression", action="store_true", default=False,
                     help="Also run the controller node-lifecycle regression (marked controller_regression)")
    parser.addoption("--regression-health-interval", type=int, default=30,
                     help="Seconds between node health samples in the controller regression")
    parser.addoption("--regression-health-samples", type=int, default=10,
                     help="Number of node health samples in the controller regression")


def pytest_collection_modifyitems(config, items):
    """
    Backup-restore tests (tests/test_backup_restore.py, marked
    @pytest.mark.backup_restore) run in the SAME session as bringup/
    upgrade -- not a separate Jenkins job -- but are SKIPPED by default
    so a normal bringup/upgrade run never pays the extra time/risk of
    exercising SSM + backup-restore unless explicitly asked for via
    --run-backup-restore (wired to a Jenkins checkbox).

    This only affects test SELECTION, not the ssm_manager/br_manager
    fixtures themselves -- those still lazy-import lib.aws/lib.backup_restore
    only when a selected test actually requests them, so a skipped
    backup_restore test never triggers that import at all.
    """
    if not config.getoption("--run-backup-restore"):
        skip_br = pytest.mark.skip(reason="need --run-backup-restore to run backup-restore tests")
        for item in items:
            if "backup_restore" in item.keywords:
                item.add_marker(skip_br)

    # SKU loading -- same pattern, separate flag. Deliberately a second,
    # independent if-block (not sharing the early-return the original
    # backup_restore-only version of this function used) so backup-restore
    # and SKU loading can each be toggled without affecting the other --
    # an early return here would have skipped this entire block whenever
    # --run-backup-restore was set, regardless of --load-skus.
    if not config.getoption("--load-skus"):
        skip_sku = pytest.mark.skip(reason="need --load-skus to run SKU loading")
        for item in items:
            if "sku_load" in item.keywords:
                item.add_marker(skip_sku)

    # Controller regression -- third independent block, same pattern.
    if not config.getoption("--run-controller-regression"):
        skip_cr = pytest.mark.skip(reason="need --run-controller-regression to run controller regression")
        for item in items:
            if "controller_regression" in item.keywords:
                item.add_marker(skip_cr)


@pytest.fixture(scope="session", autouse=True)
def _write_controller_info_for_downstream(request, controller_profile, raw_config):
    """
    Writes controller_info.properties to the workspace root at session
    end -- NOT for anything inside this repo, purely so the Jenkinsfile's
    "Trigger Cluster Sanity" stage can read it back via Groovy (same
    readFile + split('\n') pattern already used for resolved.properties)
    and pass it as parameters to the downstream Rauto sanity/regression
    job (airgapped-controller-testing/master).

    Org/username/password preference order:
      1. request.session._test_org_name / _test_username / _test_password
         -- set by TestOrgAndUser.test_create_org_and_user
         (test_console_login.py) AFTER signup actually succeeds. This is
         the real source of truth: it reflects what was actually created
         on the controller this run, not just what config intended.
      2. raw_config["console"]["test_org"] as a fallback, ONLY if signup
         didn't run this session (e.g. --skip-bringup against an existing
         controller where TestOrgAndUser was skipped). NOTE the actual
         key names in that dict are "name"/"email"/"password" -- NOT
         "org_name"/"username". An earlier version of this fixture used
         the wrong key names and silently wrote empty strings every time
         this fallback path was hit; fixed here.

    Runs regardless of test outcome (finalizer always executes), but the
    Jenkinsfile only triggers the downstream job if THIS session's pytest
    command itself exited 0.
    """
    yield
    ip = (
        getattr(request.session, "_tf_ip", None)
        or getattr(controller_profile, "controller_ip", None)
        or request.config.getoption("--controller-ip")
        or ""
    )
    fqdn = (
        getattr(request.session, "_tf_fqdn", None)
        or getattr(request.session, "_star_domain", None)
        or ""
    )

    test_org_cfg = raw_config.get("console", {}).get("test_org", {})

    org_name = (
        getattr(request.session, "_test_org_name", None)
        or test_org_cfg.get("name", "")
    )
    username = (
        getattr(request.session, "_test_username", None)
        or test_org_cfg.get("email", "")
    )
    password = (
        getattr(request.session, "_test_password", None)
        or test_org_cfg.get("password", "")
    )

    try:
        with open("controller_info.properties", "w") as f:
            f.write(f"CONTROLLER_IP={ip}\n")
            f.write(f"CONTROLLER_FQDN={fqdn}\n")
            f.write(f"ORG_NAME={org_name}\n")
            f.write(f"USERNAME={username}\n")
            f.write(f"PASSWORD={password}\n")
        print(f"[conftest] wrote controller_info.properties: CONTROLLER_IP={ip} CONTROLLER_FQDN={fqdn} "
              f"ORG_NAME={org_name} USERNAME={username} PASSWORD={'*' * len(password) if password else ''}")
        if not org_name or not username:
            print("[conftest] ⚠ ORG_NAME or USERNAME empty -- neither request.session._test_org_name/"
                  "_test_username (post-signup) nor raw_config['console']['test_org']['name'/'email'] "
                  "(dev.yaml fallback) resolved to a value. Check dev.yaml's console.test_org section, "
                  "or whether TestOrgAndUser ran this session.")
    except Exception as e:
        print(f"[conftest] ⚠ failed to write controller_info.properties: {e} -- "
              f"downstream sanity trigger (if enabled) won't have controller/login info")


@pytest.fixture(scope="session")
def raw_config(request):
    cfg = load_config(request.config.getoption("--env"))
    request.session._raw_config = cfg
    return cfg


@pytest.fixture(scope="session")
def controller_profile(request, raw_config):
    ha_raw = request.config.getoption("--ha")
    ha_override = None
    if ha_raw is not None:
        ha_override = ha_raw.lower() in ("true", "1", "yes")

    env_pubkey = os.environ.get("RAUTO_OCI_SSH_PUBLIC_KEY")
    print(f"[conftest] RAUTO_OCI_SSH_PUBLIC_KEY from env = {env_pubkey!r}")

    profile = load_controller_profile(
        env=request.config.getoption("--env"),
        controller_ip=request.config.getoption("--controller-ip"),
        ssh_key=request.config.getoption("--ssh-key") or os.environ.get("RAUTO_OCI_SSH_KEY"),
        ssh_public_key=env_pubkey,
        ssh_user=request.config.getoption("--ssh-user"),
        controller_size=request.config.getoption("--controller-size"),
        ha=ha_override,
        os_type=request.config.getoption("--os-type"),
    )
    print(f"[conftest] Resolved profile.ssh_public_key = {profile.ssh_public_key!r}")
    print(f"\n[conftest] {profile.summary()}")
    return profile


@pytest.fixture(scope="session")
def ssh_client(request, raw_config, controller_profile):
    from lib.ssh.ssh_client import SSHClient

    cli_ip    = request.config.getoption("--controller-ip")
    provision = (
        request.config.getoption("--provision")
        or raw_config.get("controller", {}).get("provision", False)
    )

    if cli_ip:
        print(f"\n[ssh_client] Using --controller-ip: {cli_ip}")
        ip = cli_ip

    elif provision:
        from lib.oci.vm_manager import load_oci_profile, OCINSGManager
        from lib.terraform.tf_manager import TerraformManager

        oci_profile = load_oci_profile(
            raw_config,
            extra_ssh_public_key_b64=request.config.getoption("--extra-ssh-public-key-b64"),
        )
        dns_cfg     = raw_config.get("dns", {})
        tf_manager  = TerraformManager(oci_profile)
        build_no    = request.config.getoption("--build-no") or os.environ.get("BUILD_NUMBER")

        print("\n[ssh_client] Provisioning VM(s) via Terraform ...")
        instance_ids, public_ips, _ = tf_manager.apply(
            build_no=build_no,
            dns_cfg=dns_cfg,
            controller_profile=controller_profile,
        )
        instance_id = instance_ids[0]
        ip          = public_ips[0]
        print(f"[ssh_client] VM ready — id={instance_id}  ip={ip}")

        dns_mgr = None
        fqdn    = ""
        if dns_cfg.get("hosted_zone_id"):
            from lib.dns.route53_manager import Route53Manager
            display_name = oci_profile.resolve_display_name(build_no)
            dns_mgr = Route53Manager(dns_cfg, display_name)
            dns_mgr.create_record(ip)
            fqdn = dns_mgr.fqdn
            print(f"[ssh_client] DNS ready — {fqdn} → {ip}")
        else:
            print(f"[ssh_client] No dns.hosted_zone_id in dev.yaml — skipping DNS")

        nsg_mgr = None
        if oci_profile.nsg_id:
            print(f"[ssh_client] Attaching NSG to primary node ...")
            nsg_mgr = OCINSGManager(oci_profile, instance_id)
            nsg_mgr.attach()
            for sec_id in instance_ids[1:]:
                try:
                    sec_nsg = OCINSGManager(oci_profile, sec_id)
                    sec_nsg.attach()
                    print(f"[ssh_client] NSG attached to secondary node: {sec_id}")
                except Exception as e:
                    print(f"[ssh_client] NSG attach warning for {sec_id}: {e}")

        request.session._tf_instance_id  = instance_id
        request.session._tf_instance_ids = instance_ids
        request.session._tf_public_ip    = ip
        request.session._tf_public_ips   = public_ips
        request.session._tf_fqdn         = fqdn
        request.session._tf_manager      = tf_manager
        request.session._dns_manager     = dns_mgr
        request.session._nsg_manager     = nsg_mgr
        request.session._keep_vm         = request.config.getoption("--keep-vm")

    else:
        ip = controller_profile.ip
        if not ip:
            raise ValueError(
                "No IP available.\n"
                "Set controller.provision: true, controller.ip, or --controller-ip."
            )
        print(f"\n[ssh_client] Using static IP: {ip}")

    client = SSHClient(host=ip, user=controller_profile.user, key_path=controller_profile.ssh_key)
    client.connect()
    yield client

    # ── Teardown ──────────────────────────────────────────────────────────────
    client.disconnect()

    if provision and not cli_ip:
        nsg = getattr(request.session, "_nsg_manager", None)
        if nsg:
            try: nsg.detach()
            except Exception as e: print(f"[ssh_client] NSG detach warning: {e}")

        # Read _keep_vm once, up front, so DNS deletion respects the SAME
        # flag terraform destroy already did. Previously, dns.delete_record(ip)
        # ran unconditionally regardless of --keep-vm, while only
        # tf.destroy() below checked it -- meaning --keep-vm kept the VM
        # alive but the Route53 record pointing a domain at it still got
        # deleted, breaking any downstream consumer (e.g. a triggered
        # regression run) that needs console_url/ops_console_url to keep
        # resolving. nsg.detach() above is intentionally left unconditional
        # -- it's a temporary security-hardening step used only around the
        # package download (see OCINSGManager's own docstring), unrelated
        # to whether the VM/DNS survive.
        keep = getattr(request.session, "_keep_vm", False)

        if keep:
            print(f"[ssh_client] --keep-vm set — skipping DNS record delete and terraform destroy")
        else:
            dns = getattr(request.session, "_dns_manager", None)
            ip  = getattr(request.session, "_tf_public_ip", "")
            if dns and ip:
                try: dns.delete_record(ip)
                except Exception as e: print(f"[ssh_client] DNS delete warning: {e}")

            tf = getattr(request.session, "_tf_manager", None)
            if tf:
                print(f"[ssh_client] Running terraform destroy ...")
                tf.destroy()


@pytest.fixture(scope="session")
def secondary_ips(request, raw_config):
    cli_ips = request.config.getoption("--secondary-ips", default=None)
    if cli_ips:
        return [ip.strip() for ip in cli_ips.split(",") if ip.strip()]
    yaml_ips = raw_config.get("controller", {}).get("secondary_ips", [])
    yaml_ips_clean = [ip.strip() for ip in (yaml_ips or []) if ip and ip.strip()]
    if yaml_ips_clean:
        return yaml_ips_clean
    all_ips = getattr(request.session, "_tf_public_ips", [])
    return all_ips[1:] if len(all_ips) > 1 else []


@pytest.fixture(scope="session")
def secondary_instance_ids(request, raw_config):
    cli_ids = request.config.getoption("--secondary-ids", default=None)
    if cli_ids:
        return [i.strip() for i in cli_ids.split(",") if i.strip()]

    yaml_ids = raw_config.get("controller", {}).get("secondary_ids", [])
    yaml_ids_clean = [i.strip() for i in (yaml_ids or []) if i and i.strip()]
    if yaml_ids_clean:
        return yaml_ids_clean

    all_ids = getattr(request.session, "_tf_instance_ids", [])
    if len(all_ids) > 1:
        return all_ids[1:]

    provision = raw_config.get("controller", {}).get("provision", False)
    if not provision:
        try:
            from lib.oci.vm_manager import load_oci_profile
            from lib.terraform.tf_manager import TerraformManager
            oci_profile = load_oci_profile(raw_config)
            tf_manager  = TerraformManager(oci_profile)
            all_ids, _, _ = tf_manager.read_state()
            if len(all_ids) > 1:
                print(f"[secondary_instance_ids] read_state: found {len(all_ids)-1} secondary ID(s)")
                return all_ids[1:]
        except Exception as e:
            print(f"[secondary_instance_ids] read_state failed ({e}) — NSG skipped for secondary nodes")

    return []


@pytest.fixture(scope="session")
def oci_profile_fixture(request, raw_config):
    from lib.oci.vm_manager import load_oci_profile
    try:
        return load_oci_profile(
            raw_config,
            extra_ssh_public_key_b64=request.config.getoption("--extra-ssh-public-key-b64"),
        )
    except Exception:
        return None


@pytest.fixture(scope="session")
def nsg_manager(request, raw_config):
    instance_id = getattr(request.session, "_tf_instance_id", None)
    if not instance_id:
        instance_id = request.config.getoption("--controller-instance-id", default=None)
    if not instance_id:
        instance_id = raw_config.get("controller", {}).get("instance_id", "") or None

    if instance_id and raw_config.get("oci", {}).get("nsg_id"):
        from lib.oci.vm_manager import OCINSGManager, load_oci_profile
        try:
            oci_profile = load_oci_profile(raw_config)
            mgr = OCINSGManager(oci_profile, instance_id)
            request.session._nsg_manager = mgr
            yield mgr
            return
        except Exception as e:
            print(f"[nsg_manager] Could not create NSG manager: {e}")

    yield getattr(request.session, "_nsg_manager", None)


@pytest.fixture(scope="session")
def _nsg_manager_orig(request):
    return getattr(request.session, "_nsg_manager", None)


@pytest.fixture(scope="session")
def controller_fqdn(request):
    return getattr(request.session, "_tf_fqdn", "")


@pytest.fixture(scope="session")
def package_profile(request, raw_config):
    """
    Bringup install package -- always a full URL now (--package-url).
    UPDATED per team design review (2026-07-22): no --package-name /
    --src-package fallback, no name-based derivation of anything. Fails
    loudly and immediately if --package-url isn't set, rather than
    silently falling back to guessing a name/URL from partial input.
    """
    package_url = request.config.getoption("--package-url")
    if not package_url:
        raise ValueError(
            "--package-url is required.\n"
            "Pass the full URL of the package to install, e.g.:\n"
            "  --package-url=https://.../rafay-airgapped-controller-v3.1-39.tar.gz"
        )

    profile = load_package_profile(cfg=raw_config, package_url=package_url)
    print(f"\n[conftest] {profile.summary()}")
    return profile


# ── controller_bringup fixture ────────────────────────────────────────────────
@pytest.fixture(scope="session")
def _join_node_prefetch(request, controller_profile, package_profile, oci_profile_fixture):
    """Self-hosted-controller-regression only (SHC_PREFETCH_JOIN_NODES=1 + --run-controller-regression):
    start preparing the regression suite's join nodes in the background BEFORE the controller
    bringup starts (controller_bringup depends on this fixture, which guarantees the order).
    See lib/controller/join_prefetch.py. Without both switches this does nothing.

    Teardown: terminates every VM the background job launched that the regression suite didn't
    already tear down (e.g. bringup failed, or preflight failed so test_03 never ran)."""
    from lib.controller import join_prefetch
    wanted = (join_prefetch.enabled() and request.config.getoption("--run-controller-regression")
              and not request.config.getoption("--skip-bringup") and oci_profile_fixture is not None)
    if not wanted:
        yield
        return
    from tests.regression.test_controller_regression import prefetch_join_nodes
    build_no = request.config.getoption("--build-no") or os.environ.get("BUILD_NUMBER") or "local"
    join_prefetch.start(prefetch_join_nodes, controller_profile, package_profile, oci_profile_fixture, build_no)
    yield
    if request.config.getoption("--keep-vm"):
        return
    for node in list(join_prefetch.REGISTRY.get("nodes", {}).values()):
        if node.get("instance_id") and not node.get("torn_down"):
            try:
                print(f"[prefetch] terminating unused join node {node['role']} ({node['instance_id']})")
                node["vm"].terminate_instance(node["instance_id"], wait=False)
                node["torn_down"] = True
            except Exception as e:  # noqa: BLE001
                print(f"[prefetch] WARNING: could not terminate {node['instance_id']} ({e}) -- delete it in OCI")


@pytest.fixture(scope="session", autouse=True)
def controller_bringup(
    _join_node_prefetch,
    request,
    ssh_client,
    controller_profile,
    package_profile,
    controller_fqdn,
    secondary_ips,
    secondary_instance_ids,
    oci_profile_fixture,
    nsg_manager,
    raw_config,
):
    from lib.controller.bringup import ControllerBringup, BringupError

    if request.config.getoption("--skip-bringup"):
        print("[conftest] --skip-bringup — skipping install, running validation only")
        yield
        return

    if controller_fqdn:
        star_domain = controller_fqdn.lstrip("*.")
    else:
        base_domain  = raw_config.get("dns", {}).get("base_domain", "")
        build_no_val = request.config.getoption("--build-no") or ""
        star_domain  = f"shc-{build_no_val}.{base_domain}" if base_domain and build_no_val else ""

    bringup = ControllerBringup(
        ssh_client=ssh_client,
        controller_profile=controller_profile,
        package_profile=package_profile,
        star_domain=star_domain,
        secondary_ips=secondary_ips,
        secondary_instance_ids=secondary_instance_ids,
        oci_profile=oci_profile_fixture,
        nsg_manager=nsg_manager,
        use_signed_cert=request.config.getoption("--signed-cert"),
        cert_email=raw_config.get("certs", {}).get("email", ""),
        build_no=request.config.getoption("--build-no") or "",
        controller_ip=getattr(request.session, "_tf_public_ip", ""),
    )

    try:
        bringup.run()
    except BringupError as e:
        pytest.fail(f"Controller bringup failed at phase [{e.phase}]: {e}")

    yield

    # dev-noc cleanup on teardown, gated the same way VM destroy already is
    # (run_cleanup) -- request.session._keep_vm (set above) already tracks
    # this same decision. Non-fatal: DevNocManager.cleanup() itself never
    # raises. NOTE: this fires whenever this fixture tears down, which
    # includes normal end-of-session teardown -- if teardown ALSO destroys
    # the VM somewhere else in this codebase gated by --keep-vm, that's the
    # right place this call should live alongside; wiring it in here since
    # this fixture is what constructed `bringup` and is the only thing with
    # a reference to it, but flagging in case the actual destroy call lives
    # in a different fixture/teardown path than this one.
    if not getattr(request.session, "_keep_vm", False):
        bringup.cleanup_dev_noc()


# ── controller_upgrade fixture ────────────────────────────────────────────────
#
# NOTE: deliberately NOT autouse (see original comment history on this) --
# only fires when a test explicitly requests it, which
# TestUpgradeExecution.test_upgrade_completes in test_controller_upgrade.py
# does. Session-scoped, so it still only ever runs once and is cached
# after that. controller_bringup remains autouse=True, so bringup still
# always happens first, unconditionally.
#
# UPDATED per team design review (2026-07-22): no more hop chains, no
# controller_type, no src-version/dst-version. Always a direct upgrade
# from --package-url straight to --dst-package-url -- both full URLs,
# zero parsing. lib/upgrade/hops/ is no longer imported anywhere (confirmed
# via repo-wide grep -- its only caller was UpgradeEngine.run(), which no
# longer calls get_hop() at all).
@pytest.fixture(scope="session")
def controller_upgrade(
    request,
    ssh_client,
    package_profile,
    controller_fqdn,
    nsg_manager,
    raw_config,
    controller_bringup,   # ensures bringup runs first
):
    dst_package_url = request.config.getoption("--dst-package-url", default=None)

    # Skip if no dst-package-url — bringup only run. Deliberately checked
    # BEFORE importing lib.upgrade.upgrade_engine: an import error inside
    # the upgrade module must not be able to break a plain bringup-only
    # run just because it happens to sit above this check.
    if not dst_package_url:
        print("[conftest] --dst-package-url not set — skipping upgrade")
        yield
        return

    if request.config.getoption("--skip-upgrade"):
        print("[conftest] --skip-upgrade — skipping upgrade")
        yield
        return

    from lib.upgrade.upgrade_engine import UpgradeEngine

    # Canned commands (config/hops/<src>__to__<dst>.txt -- ONE file per
    # version pair, section-delimited, see utils/helpers.py) run first at
    # each hook; whatever Jenkins passed in the textbox runs after, as an
    # additive extra rather than a replacement. Three stages
    # (config_patches, post_commands, after_radm_cluster) have no Jenkins
    # textbox at all -- canned is the only source for those.
    canned = load_canned_patch_commands(
        src_package_url=package_profile.url,
        dst_package_url=dst_package_url,
        src_version=request.config.getoption("--src-version"),
        dst_version=request.config.getoption("--dst-version"),
    )

    pre_commands = canned["pre_commands"] + decode_commands(request.config.getoption("--pre-dependency-commands-b64"))
    after_dependency_commands = canned["after_radm_dependency"] + decode_commands(request.config.getoption("--after-dependency-commands-b64"))
    after_application_commands = canned["after_radm_application"] + decode_commands(request.config.getoption("--after-application-commands-b64"))

    config_patches = canned["config_patches"]
    post_commands = canned["post_commands"]
    after_radm_cluster_commands = canned["after_radm_cluster"]
    expected_es_version = canned["expected_es_version"]
    expected_postgresql_status = canned["expected_postgresql_status"]

    if expected_es_version:
        print(f"[conftest] expected_es_version={expected_es_version} loaded from config/hops/ -- "
              f"wait_elasticsearch will gate on this exact version")
    if expected_postgresql_status:
        print(f"[conftest] expected_postgresql_status={expected_postgresql_status} loaded from config/hops/ -- "
              f"wait_postgresql will gate on this exact status")

    for key, label in [
        ("pre_commands", "pre-dependency"), ("config_patches", "config_patches"),
        ("after_radm_dependency", "after-dependency"), ("after_radm_application", "after-application"),
        ("post_commands", "post"), ("after_radm_cluster", "after-radm-cluster"),
    ]:
        if canned[key]:
            print(f"[conftest] {len(canned[key])} canned {label} command(s) loaded from config/hops/")

    if pre_commands:
        print(f"[conftest] {len(pre_commands)} total pre-dependency command(s) (canned + Jenkins)")
    if after_dependency_commands:
        print(f"[conftest] {len(after_dependency_commands)} total after-dependency command(s) (canned + Jenkins)")
    if after_application_commands:
        print(f"[conftest] {len(after_application_commands)} total after-application command(s) (canned + Jenkins)")

    # Resolve star_domain
    if controller_fqdn:
        star_domain = controller_fqdn.lstrip("*.")
    else:
        base_domain  = raw_config.get("dns", {}).get("base_domain", "")
        build_no_val = request.config.getoption("--build-no") or ""
        star_domain  = f"shc-{build_no_val}.{base_domain}" if base_domain and build_no_val else ""

    engine = UpgradeEngine(
        ssh_client=ssh_client,
        src_package_url=package_profile.url,
        dst_package_url=dst_package_url,
        install_dir=raw_config.get("package", {}).get("install_dir", "/opt/rafay"),
        star_domain=star_domain,
        nsg_manager=nsg_manager,
        pre_commands=pre_commands,
        after_radm_dependency_commands=after_dependency_commands,
        after_radm_application_commands=after_application_commands,
        config_patches=config_patches,
        post_commands=post_commands,
        after_radm_cluster_commands=after_radm_cluster_commands,
        expected_es_version=expected_es_version,
        expected_postgresql_status=expected_postgresql_status,
    )

    try:
        engine.run()
    except Exception as e:
        pytest.fail(f"Controller upgrade failed: {e}")

    # Point package_profile at the NEW (dst) extract dir now that the
    # upgrade succeeded. Without this, every downstream test that reads
    # package_profile._actual_extract_dir (test_config_yaml_present,
    # test_config_ha_matches_profile, test_config_domain_set, etc. in
    # TestRadmInstall/TestPackageSetup) would keep validating against the
    # OLD (src) version's config.yaml/extract dir -- set once by bringup's
    # _extract_package() and never updated -- even though the upgrade has
    # moved the controller onto the new version.
    package_profile._actual_extract_dir = engine.dst_extract_dir
    print(f"[conftest] package_profile._actual_extract_dir updated -> {engine.dst_extract_dir}")

    yield

@pytest.fixture
def extras(extra):
    """
    pytest-html extras fixture — attach HTML/images/text to test report.
    Works with both old (extra) and new (extras) pytest-html APIs.
    """
    return extra

@pytest.fixture(scope="session")
def aws_creds(request):
    access_key = os.environ.get("AWS_ACCESS_KEY_ID") or os.environ.get("AWS_ACCESS_KEY")
    secret_key = os.environ.get("AWS_SECRET_ACCESS_KEY") or os.environ.get("AWS_SECRET_KEY")
    profile = request.config.getoption("--aws-profile")
    if not profile and (not access_key or not secret_key):
        pytest.skip("No AWS credentials: set --aws-profile or "
                     "AWS_ACCESS_KEY_ID / AWS_SECRET_ACCESS_KEY")
    return {"access_key": access_key, "secret_key": secret_key, "profile": profile}


@pytest.fixture(scope="session")
def ssm_manager(request, aws_creds):
    from lib.aws.ssm_manager import SSMManager  # lazy -- see NOTE near top of file
    return SSMManager(
        region=request.config.getoption("--region"),
        profile=aws_creds["profile"],
        access_key=aws_creds["access_key"],
        secret_key=aws_creds["secret_key"],
    )


@pytest.fixture(scope="session")
def br_manager(request, ssm_manager):
    from lib.backup_restore.br_manager import BackupRestoreManager  # lazy -- see NOTE near top of file
    instance_id = request.config.getoption("--instance-id")
    ssm_manager.check_instance_online(instance_id)
    return BackupRestoreManager(ssm_manager, instance_id)


@pytest.fixture(scope="session")
def build_no(request):
    val = request.config.getoption("--build-no")
    if not val:
        pytest.skip("--build-no not provided")
    return val

@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    """Record each phase's report on the test item (item.rep_setup / rep_call /
    rep_teardown) so fixtures can tell after `yield` whether the test failed -- used
    by the regression suite's failure snapshot and OCI-reset rescue."""
    outcome = yield
    rep = outcome.get_result()
    setattr(item, f"rep_{rep.when}", rep)
