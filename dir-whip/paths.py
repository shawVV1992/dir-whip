"""Path normalization / resolution / containment under working_dir_root -- pure functions.

Normalizes targets (MSYS/Cygwin drive mapping, drive inheritance,
cross-platform Windows-style handling), resolves relative targets, and
decides containment; unclassifiable Windows paths fail open (warn +
treat as external, never raise). Pure functions plus ONE state-reading
helper: config_file_path() (profile-aware, fail-open guarded).

Layer: core
Refs: spec 5.3, spec 5.5, spec 5.9
Key exports:
  - normalize_target -- normalize a target path before classification (chain step 0; idempotent, incl. forward-slash UNC roots).
  - within_working_dir -- containment of target under working_dir_root (spec 5.3 step 6).
  - relativize_target -- privacy relativization; external paths -> ``h:<sha256-prefix>``.
  - is_absolute_any -- rooted on the local OS, Windows-drive-rooted, or backslash-rooted.
  - is_inside_session_dir -- True when the path sits under working_dir_root/<session_dir>/... (spec 5.9).
  - dirwhip_home / config_file_path -- profile-aware dir-whip home + dir-whip-config.yaml location.
  - get_hermes_home / profile_home / paths_equal -- home resolution + path equality helpers.
  - to_fwd -- forward-slash conversion single point (None -> "").
"""

import datetime
import hashlib
import logging
import ntpath
import os
import re
from functools import lru_cache
from pathlib import Path

from . import state

logger = logging.getLogger("dir-whip")

# MSYS drive forms /c/..., //c/... (single drive letter; UNC unaffected).
_MSYS_DRIVE_RE = re.compile(r"^//?([a-zA-Z])(?:/(.*))?$")
_CYGWIN_DRIVE_RE = re.compile(r"^/cygdrive/([a-zA-Z])(?:/(.*))?$")

_DRIVE_ROOTED_RE = re.compile(r"^[A-Za-z]:[\\/]")

# Session-directory name pattern (spec 5.9; session dirs exist only at the
# Working Directory root).
SESSION_DIR_RE = re.compile(r"^\d{8}_\d{6}(?:_\S.*)?\Z")


@lru_cache(maxsize=256)
def _is_session_dir_name(name):
    if not SESSION_DIR_RE.match(name):
        return False
    try:
        datetime.datetime.strptime(name[:15].replace("_", ""), "%Y%m%d%H%M%S")
        return True
    except ValueError:
        return False


def is_inside_session_dir_rel(rel):
    """True when a root-relative path's first segment is a valid session dir."""
    parts = to_fwd(rel).split("/")
    return bool(parts and _is_session_dir_name(parts[0]))


def is_inside_session_dir(path, working_dir_root):
    """Check if path is under working_dir_root/<session_dir>/... (spec 5.9)."""
    try:
        rel = os.path.relpath(path, working_dir_root)
    except ValueError:
        return False
    return is_inside_session_dir_rel(rel)


def get_hermes_home():
    """Return the Hermes home directory path.

    HERMES_HOME environment override FIRST, then the platform default:
    Windows LOCALAPPDATA/hermes (Path.home()/"hermes" fallback when
    LOCALAPPDATA is unset/blank, so the home is NEVER a relative path
    resolvable against the CWD), POSIX ~/.hermes.
    """
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        return Path(env_home)
    if os.name == "nt":
        local_app_data = (os.environ.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            return Path(local_app_data) / "hermes"
        return Path.home() / "hermes"   # unset/blank fallback
    return Path.home() / ".hermes"


def profile_home(hermes_home, profile):
    """The profile's home directory, aware of both layouts.

    profile default: home-shaped (parent named "profiles", i.e. HERMES_HOME
    IS a named profile's dir) -> hermes_home.parent.parent (the default
    home is two levels up); otherwise hermes_home. profile named: home IS
    the profile dir -> hermes_home; otherwise hermes_home/profiles/<name>.
    """
    hermes_home = Path(hermes_home)
    if not profile or profile == "default":
        if hermes_home.parent.name == "profiles":
            return hermes_home.parent.parent
        return hermes_home
    if hermes_home.name == profile and hermes_home.parent.name == "profiles":
        return hermes_home
    return hermes_home / "profiles" / profile


def is_absolute_any(target):
    """Rooted on the local OS, Windows-drive-rooted, or backslash-rooted.

    On POSIX, posixpath.isabs() returns False for Windows-style paths like
    ``E:/ws/x.txt`` or ``\\evil\\file.txt``; joining such a target onto the
    base would double-prefix it (``E:/ws/E:/ws/x.txt``). Rooted targets
    resolve as-is and the classifier then decides external vs in-workspace
    via the normalized root.
    """
    if os.path.isabs(target):
        return True
    if _DRIVE_ROOTED_RE.match(target):
        return True
    return target.startswith("\\") and not target.startswith("\\\\")


# ---------------------------------------------------------------- Path normalization

def _normalize_windows(path, working_dir_root):
    """Normalize a target path on Windows (MSYS mapping + drive inheritance).

    Map MSYS forms (/c/..., //c/..., /cygdrive/c/...) to drive-qualified
    paths (UNC //server/share does not match), run os.path.normpath, then
    inherit the working_dir_root drive for rooted paths that still lack
    one. Fail-open: a path STILL drive-less after inheritance is
    unclassifiable -- warn and return it unchanged (never raise; the
    caller classifies it as external and allows).
    """
    match = _MSYS_DRIVE_RE.match(path)
    if match:
        drive, rest = match.group(1), match.group(2)
        path = "%s:/%s" % (drive.upper(), rest or "")
    else:
        match = _CYGWIN_DRIVE_RE.match(path)
        if match:
            drive, rest = match.group(1), match.group(2)
            path = "%s:/%s" % (drive.upper(), rest or "")

    path = os.path.normpath(path)

    drive, _ = ntpath.splitdrive(path)
    if not drive and working_dir_root:
        root_drive, _ = ntpath.splitdrive(working_dir_root)
        if root_drive:
            # Canonicalize a forward-slash UNC drive (//server/share)
            # before concatenation so the result stays stable on a second
            # normalize pass (idempotent).
            root_drive = root_drive.replace("/", "\\")
            path = os.path.normpath(root_drive + path)

    drive, _ = ntpath.splitdrive(path)
    if not drive:
        logger.warning(
            "dir-whip: target %r unclassifiable after "
            "normalization (no drive); treating as external "
            "(fail-open)",
            path,
        )

    return path


def _normalize_posix(path):
    """Normalize a target path on POSIX hosts (normpath identity)."""
    return os.path.normpath(path)


def _looks_windowsy(path):
    """Windows-style target on ANY host.

    MSYS/Cygwin forms, drive-rooted paths, and single-backslash-rooted
    paths follow Windows normalization even on POSIX hosts (a WSL/Git-Bash
    session can carry Windows-style roots and targets).
    """
    return bool(
        _DRIVE_ROOTED_RE.match(path)
        or _MSYS_DRIVE_RE.match(path)
        or _CYGWIN_DRIVE_RE.match(path)
        or (path.startswith("\\") and not path.startswith("\\\\"))
    )


def normalize_target(path, working_dir_root):
    """Normalize a target path before classification (chain step 0)."""
    if os.name == "nt" or _looks_windowsy(path):
        return _normalize_windows(path, working_dir_root)
    return _normalize_posix(path)


def to_fwd(path):
    """Forward-slash form of a path (single conversion point).

    None -> "" (the normalized-empty sentinel used by the allowlist
    matchers); any other value str()s before the conversion. Every
    package-side backslash-to-slash conversion goes through here.
    """
    if path is None:
        return ""
    return str(path).replace("\\", "/")


# ---------------------------------------------------------------- Containment (spec 5.3 step 6)

def within_working_dir(target, working_dir_root):
    """Containment of target under working_dir_root (5.3 step 6).

    Windows-style (drive-rooted) pairs are compared case-insensitively on
    ANY host (a WSL session can carry a Windows-style root); native paths
    use os.path.relpath (case-sensitive on POSIX).
    """
    target_fwd = to_fwd(target)
    root_fwd = to_fwd(working_dir_root)
    # Drive-rooted pairs only; allowlist.is_allowlist_dir and
    # report.relativize_input use paths.casefold_pair's nt-or-both-rooted
    # basis (a deliberately wider lexical domain).
    if _DRIVE_ROOTED_RE.match(target_fwd) and _DRIVE_ROOTED_RE.match(root_fwd):
        target_cf = target_fwd.casefold()
        root_cf = root_fwd.casefold()
        if target_cf == root_cf:
            return True
        prefix = root_cf.rstrip("/") + "/"
        return target_cf.startswith(prefix)
    try:
        rel = os.path.relpath(target, working_dir_root)
    except ValueError:
        # Different drive on Windows: cannot relate -> external.
        return False
    # Only a proper parent or a climb-out is outside (a ".." name prefix stays inside).
    return rel != os.pardir and not rel.startswith(os.pardir + os.sep)


def casefold_basis(a, b):
    """True when a/b path comparisons casefold: always on Windows, and
    for two rooted (drive/MSYS/backslash) forms on any host."""
    return os.name == "nt" or (is_absolute_any(a) and is_absolute_any(b))


def casefold_pair(a, b):
    """Comparison forms of two paths (folding per paths.casefold_basis)."""
    if casefold_basis(a, b):
        return a.casefold(), b.casefold()
    return a, b


# ---------------------------------------------------------------- Privacy relativization (spec 5.13)

def _hash_prefix(value):
    """Deterministic privacy-preserving prefix for external paths."""
    return "h:" + hashlib.sha256(value.encode("utf-8")).hexdigest()[:16]


def relativize_target(target, working_dir_root):
    """Privacy: target relative to working_dir_root; external -> hash prefix.

    None target stays None (omitted). External paths (outside the root,
    different drive, or unrelatable) become a 'h:<sha256-prefix>' hash so
    no absolute external path ever lands in stats.jsonl (privacy).
    """
    if target is None:
        return None
    target = str(target)
    if working_dir_root is None:
        return _hash_prefix(target)
    try:
        rel = os.path.relpath(target, str(working_dir_root))
    except ValueError:  # different drive on Windows -> cannot relate
        return _hash_prefix(target)
    if os.path.isabs(rel) or rel == os.pardir or rel.startswith(".." + os.sep):
        return _hash_prefix(target)
    return to_fwd(rel)


def paths_equal(a, b):
    """Forward-slash path equality; case-insensitive on Windows."""
    a = to_fwd(a)
    b = to_fwd(b)
    if os.name == "nt":
        return a.casefold() == b.casefold()
    return a == b


def dirwhip_home(profile=None):
    """The profile-aware dir-whip home directory.

    Pure function: profile comes from the caller (usually
    state.session.session_profile); None -> HERMES_HOME directly
    (register-time / no session profile). Returns <home>/dir-whip --
    the stats.jsonl / dir-whip.log / audit-quarantine family home.
    """
    home = get_hermes_home()
    if profile:
        home = profile_home(home, profile)
    return Path(home) / "dir-whip"


def config_file_path():
    """The profile-aware dir-whip-config.yaml location.

    Resolution chain: state.session.session_profile ->
    registered_ctx.profile_name. Falls back to HERMES_HOME/dir-whip/...
    when no profile is findable (default tests). Built on dirwhip_home();
    fail-open on any state read error.
    """
    profile = None
    try:
        if getattr(state.session, "session_profile", None):
            profile = state.session.session_profile
    except Exception:
        profile = None
    if not profile:
        try:
            ctx = getattr(state.session, "registered_ctx", None)
            if ctx is not None and getattr(ctx, "profile_name", None):
                profile = ctx.profile_name
        except Exception:
            pass
    return dirwhip_home(profile) / "dir-whip-config.yaml"


__all__ = [
    "normalize_target",
    "relativize_target",
    "within_working_dir",
    "casefold_basis",
    "casefold_pair",
    "is_absolute_any",
    "to_fwd",
    "is_inside_session_dir",
    "is_inside_session_dir_rel",
    "SESSION_DIR_RE",
    "get_hermes_home",
    "profile_home",
    "paths_equal",
    "dirwhip_home",
    "config_file_path",
]
