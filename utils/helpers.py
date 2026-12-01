# utils/helpers.py -- replace the existing _PATCH_HOOK_FILES /
# load_canned_patch_commands() block with this.

import os
import re
from pathlib import Path

# Section names match UpgradeEngine's hook stages exactly -- no
# translation layer needed between this file's keys and the engine's
# constructor args. These six are LIST sections -- each line is a
# separate command, in order.
_PATCH_SECTIONS = [
    "pre_commands",
    "config_patches",
    "after_radm_dependency",
    "after_radm_application",
    "post_commands",
    "after_radm_cluster",
]

# SCALAR sections hold exactly one value, not a list of commands -- the
# first non-comment line found wins; a second line under the same
# section is an error rather than silently ignored or appended.
_SCALAR_SECTIONS = [
    "expected_es_version",
    "expected_postgresql_status",
]

_ALL_SECTIONS = _PATCH_SECTIONS + _SCALAR_SECTIONS

_SECTION_RE = re.compile(r"^\[([a-z_]+)\]\s*$")


def resolve_owner_email(default: str = "") -> tuple:
    """Email for the `owner` tag of OCI VMs this framework launches.

    Returns (email, source). First match wins:
      1. TRIGGERED_BY_EMAIL     -- set by Rauto.jenkinsfile to the user who triggered the build
      2. BUILD_USER_EMAIL       -- Jenkins "build user vars" plugin, if present
      3. git config user.email  -- local runs: whoever is running the tests
      4. `default`              -- e.g. the owner tag in dev.yaml (last resort)
    """
    import subprocess
    for var in ("TRIGGERED_BY_EMAIL", "BUILD_USER_EMAIL"):
        value = os.environ.get(var, "").strip()
        if value:
            return value, var
    try:
        value = subprocess.run(["git", "config", "user.email"], capture_output=True,
                               text=True, timeout=5).stdout.strip()
        if value:
            return value, "git config user.email"
    except Exception:  # noqa: BLE001 -- git missing / not a repo: fall through
        pass
    return default, "dev.yaml owner tag"


def normalize_version(version: str) -> str:
    """
    Normalizes a version string to the dash-separated form used in hop
    filenames, regardless of whether Jenkins/versions.json passed it
    dotted or already dashed.

        "3.1.39"    -> "3.1-39"      (Jenkins/versions.json dotted form)
        "3.1.40-2"  -> "3.1-40-2"    (dotted form with patch suffix)
        "3.1-39"    -> "3.1-39"      (already dash form -- unchanged)
        "3.5"       -> "3.5"         (General series, 2 segments -- unchanged)

    Rule: keep the first two dot-separated segments joined by a dot
    (major.minor), join everything after that with dashes. Idempotent --
    safe to call on a value that's already in either form.
    """
    if not version:
        return version
    parts = version.split(".")
    if len(parts) >= 3:
        return ".".join(parts[:2]) + "-" + "-".join(parts[2:])
    return version


def _parse_patch_file(path: str) -> dict:
    """
    Parses a single [section]-delimited patch file into
    {"pre_commands": [...], ..., "expected_es_version": None or "x.y.z"}.

    The six _PATCH_SECTIONS are lists -- each line is a separate command,
    in order. The _SCALAR_SECTIONS (currently just expected_es_version)
    hold exactly one value -- a second line under the same scalar
    section raises ValueError rather than silently overwriting or
    appending.

    Comments (#) and blank lines are ignored everywhere. A line found
    before any [section] header, or a section name that isn't one of
    _ALL_SECTIONS, also raises ValueError -- fail loudly on a malformed
    file rather than silently dropping content.
    """
    result = {s: [] for s in _PATCH_SECTIONS}
    result.update({s: None for s in _SCALAR_SECTIONS})
    current = None
    with open(path) as f:
        for lineno, raw_line in enumerate(f, start=1):
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            m = _SECTION_RE.match(line)
            if m:
                name = m.group(1)
                if name not in _ALL_SECTIONS:
                    raise ValueError(
                        f"{path}:{lineno}: unknown section [{name}] -- "
                        f"expected one of {_ALL_SECTIONS}"
                    )
                current = name
                continue
            if current is None:
                raise ValueError(
                    f"{path}:{lineno}: content found before any [section] "
                    f"header: {line!r}"
                )
            if current in _SCALAR_SECTIONS:
                if result[current] is not None:
                    raise ValueError(
                        f"{path}:{lineno}: [{current}] already has a value "
                        f"({result[current]!r}) -- only one line allowed "
                        f"in a scalar section, found a second: {line!r}"
                    )
                result[current] = line
            else:
                result[current].append(line)
    return result


def load_canned_patch_commands(src_package_url: str, dst_package_url: str,
                                 src_version: str = None, dst_version: str = None,
                                 patches_root: str = None) -> dict:
    """
    Returns a dict with all six _PATCH_SECTIONS keys (each a list of
    command strings, possibly empty) plus all _SCALAR_SECTIONS keys
    (each a single string or None). Missing file -> all-empty/None
    dict, not an error -- most src->dst pairs won't need a canned
    patch at all.

    Lookup key preference:
      1. Explicit src_version/dst_version if given -- the normal path
         when Jenkins is driving (dropdown value passed straight
         through, never parsed). Produces clean filenames like
         "3.1-39__to__3.1-40-1.txt".
      2. Falls back to the package URL basename (extension stripped)
         when no explicit version is given -- keeps direct/manual
         pytest invocations (no Jenkins in front) working without
         requiring --src-version/--dst-version to be passed.
    """
    empty = {s: [] for s in _PATCH_SECTIONS}
    empty.update({s: None for s in _SCALAR_SECTIONS})
    if not src_package_url or not dst_package_url:
        return empty

    if patches_root is None:
        patches_root = str(Path(__file__).parent.parent / "config" / "hops")

    key_src = normalize_version(src_version) or src_package_url.split("?", 1)[0].rsplit("/", 1)[-1].replace(".tar.gz", "")
    key_dst = normalize_version(dst_version) or dst_package_url.split("?", 1)[0].rsplit("/", 1)[-1].replace(".tar.gz", "")
    patch_file = os.path.join(patches_root, f"{key_src}__to__{key_dst}.txt")

    if not os.path.isfile(patch_file):
        return empty

    return _parse_patch_file(patch_file)