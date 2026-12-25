#!/usr/bin/env python3
"""Shared READ-ONLY Working Directory resolver for the skill CLIs -- the ONLY cross-import exception, parity-locked with dir-whip/config.py.

READ-ONLY by design: never writes to HERMES_HOME (no persisted state, no rebuild, no hermes_cli import); resolves the current profile's Working Directory via the layered chain (spec 4.4): dir-whip-config.yaml working_dir_root (authoritative) -> HERMES_SESSION_PROFILE profile config.yaml terminal.cwd -> profile enumeration + TERMINAL_CWD candidate roots + path matching -> fail-open None + exactly ONE concise stderr WARNING. Self-contained stdlib only: the line parser below is the SINGLE script-side config parser (scripts stay backend-independent); it duplicates the structured allowlist mapping ``{files, dirs}`` with root-relative entries (no import) to keep parity with dir-whip/allowlist.py (spec v2.7; legacy v2.6 flat tagged lists ignored fail-closed).

Layer: skill-subprocess
Refs: spec 4.4, spec v2.6, spec v2.7, spec v2.26, spec v2.28, spec v2.29
Contract: the `_ws_*` allowlist predicates below are consumed across
module by audit_workspace.py / search_workspace.py (sibling contract,
not a private implementation detail).
Key exports:
  - hermes_home -- Hermes home (HERMES_HOME override first; Windows LOCALAPPDATA/hermes, POSIX ~/.hermes).
  - normalize_path -- exact-match normalization (MSYS mapping, drive inheritance, normpath; POSIX normpath identity).
  - is_session_name -- session-directory name check (SESSION_NAME_RE + real-timestamp strptime validation); the single copy consumed by all three scripts.
  - parse_terminal_cwd -- minimal terminal.cwd parser for config.yaml, mirroring config.py parse_terminal_cwd.
  - allowlist_state -- structured allowlist {files, dirs, legacy}; STRICT empty when absent (spec v2.7 parity). The audit consumes the files subset from here.
  - resolve_working_dir_root -- 4-step chain (spec 4.4); fail-open None after exactly ONE stderr WARNING.
  - validate_workspace -- boundary validation of an explicit --workspace (spec 4.4).

Size: the READ-ONLY resolver and the parity-locked allowlist/name
helpers stay one self-contained stdlib file (the single cross-import
exception).
"""

import datetime
import json
import os
import posixpath
import re
import sys

# Never crash on a non-UTF-8 console/pipe (e.g. cp936 with
# non-ASCII paths) -- encode errors degrade to replacement characters
# instead of raising UnicodeEncodeError. errors= only; encoding itself is
# untouched, and the hasattr guard covers non-standard streams.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(errors="replace")

GUARD_SUBDIR = "dir-whip"
CONFIG_FILE = "dir-whip-config.yaml"

# Fail-open warning (spec 4.4 step 4): exactly ONE concise stderr line,
# never pollutes stdout.
UNRESOLVED_WARNING_WORKSPACE = (
    "[dir-whip] Working Directory unresolved, using the provided --workspace\n"
)
UNRESOLVED_WARNING_CWD = (
    "[dir-whip] Working Directory unresolved, using the current directory\n"
)

WORKSPACE_MISMATCH_MESSAGE = (
    "--workspace does not match the resolved Working Directory"
)

_MSYS_DRIVE_RE = re.compile(r"^//?([a-zA-Z])(?:/(.*))?$")
_CYGWIN_DRIVE_RE = re.compile(r"^/cygdrive/([a-zA-Z])(?:/(.*))?$")
_DRIVE_ROOTED_RE = re.compile(r"^[A-Za-z]:[\\/]")

MAX_FILENAME_LEN = 255
MAX_DIR_LEN = 4096


def hermes_home(env=None):
    """Return the Hermes home directory path.

    HERMES_HOME environment variable wins when set (Hermes' canonical
    override, used by tests to isolate from any real installation);
    otherwise Windows: LOCALAPPDATA/hermes -- with a user-home fallback
    when LOCALAPPDATA is unset/empty so the home is NEVER a relative path
    resolvable against the CWD --, POSIX: ~/.hermes. `env`
    overrides os.environ (test isolation).
    """
    if env is None:
        env = os.environ
    env_home = (env.get("HERMES_HOME") or "").strip()
    if env_home:
        return env_home
    if os.name == "nt":
        local_app_data = (env.get("LOCALAPPDATA") or "").strip()
        if local_app_data:
            return os.path.join(local_app_data, "hermes")
        return os.path.join(os.path.expanduser("~"), "hermes")
    return os.path.join(os.path.expanduser("~"), ".hermes")


def _msys_drive(path):
    """Map an MSYS-style forward-slash path to a drive-letter form.

    Handles /c/, //c/ and /cygdrive/c/ (any drive-letter case, output
    uppercased). Returns None when the path is not an MSYS form.
    """
    m = _MSYS_DRIVE_RE.match(path)
    if m:
        return "{}:/{}".format(m.group(1).upper(), m.group(2) or "")
    m = _CYGWIN_DRIVE_RE.match(path)
    if m:
        return "{}:/{}".format(m.group(1).upper(), m.group(2) or "")
    return None


def normalize_path(path):
    """Normalize a path for exact matching.

    Windows branch: MSYS mapping, then normpath; rooted-no-drive paths
    inherit the CWD drive; forward slashes + casefold (case-insensitive
    filesystem). POSIX branch: normpath identity (forward slashes).

    MSYS mapping caveat (current semantics, consistent with paths.py's
    legacy regex): /<letter>... and //<letter>... map to a drive
    letter, so forward-slash forms are NOT reliably UNC-safe -- a
    single-letter "server" such as //s/share is misread as drive S:
    (S:/share). Multi-letter server names (//server/share) do not match
    the regex (it requires a slash right after the letter) and pass
    through unchanged. Only BACKSLASH UNC paths (\\\\server\\share) are
    guaranteed unaffected -- they never match the MSYS forms. A
    coordinated regex change is tracked separately (out of scope here).
    """
    path = os.fspath(path)
    if os.name == "nt":
        mapped = _msys_drive(path)
        if mapped is not None:
            path = mapped
        norm = os.path.normpath(path)
        if not os.path.splitdrive(norm)[0] and os.path.isabs(norm):
            drive = os.path.splitdrive(os.getcwd())[0]
            if drive:
                norm = drive + norm
        return norm.replace("\\", "/").casefold()
    return os.path.normpath(path).replace("\\", "/")


# Session-directory name pattern: YYYYMMDD_HHMMSS with an optional
# _TaskName suffix; the timestamp must parse as a real datetime.
SESSION_NAME_RE = re.compile(r"^\d{8}_\d{6}(?:_\S.*)?\Z")


def is_session_name(name):
    """True if name is YYYYMMDD_HHMMSS[_TaskName] with a real timestamp."""
    if not isinstance(name, str) or not SESSION_NAME_RE.match(name):
        return False
    try:
        datetime.datetime.strptime(name[:15].replace("_", ""), "%Y%m%d%H%M%S")
    except ValueError:
        return False
    return True


def _strip_yaml_comment(line):
    """Strip a YAML line comment, quote-aware.

    A '#' starts a comment only OUTSIDE quotes and at line start or after
    whitespace: ``a#b`` stays intact and a '#' inside a quoted scalar is
    preserved.
    """
    quote = None
    idx = 0
    length = len(line)
    while idx < length:
        char = line[idx]
        if quote == '"':
            if char == "\\":
                idx += 2
                continue
            if char == '"':
                quote = None
        elif quote == "'":
            if char == "'":
                if idx + 1 < length and line[idx + 1] == "'":
                    idx += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
        elif char == "#" and (idx == 0 or line[idx - 1] in (" ", "\t")):
            return line[:idx]
        idx += 1
    return line


_YAML11_BOOL_VALUES = frozenset(
    "y Y yes Yes YES n N no No NO true True TRUE false False FALSE "
    "on On ON off Off OFF".split()
)
_YAML11_NULL_VALUES = frozenset(("~", "null", "Null", "NULL"))
_YAML11_INT_RE = re.compile(
    r"^[-+]?(?:"
    r"0b[0-1_]+|"
    r"0[0-7_]+|"
    r"(?:0|[1-9][0-9_]*)|"
    r"0x[0-9a-fA-F_]+|"
    r"[1-9][0-9_]*(?::[0-5]?[0-9])+"
    r")$"
)
_YAML11_FLOAT_RE = re.compile(
    r"^[-+]?(?:"
    r"[0-9][0-9_]*\.[0-9_]*(?:[eE][-+][0-9]+)?|"
    r"\.[0-9_]+(?:[eE][-+][0-9]+)?|"
    r"[1-9][0-9_]*(?::[0-5]?[0-9])+\.[0-9_]*|"
    r"\.(?:inf|Inf|INF)"
    r")$|^\.(?:nan|NaN|NAN)$"
)
_YAML11_DATE_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")


def _decode_yaml_scalar(value):
    """Decode one YAML scalar body (comments already stripped).

    Quoted values always decode to strings (double quotes via JSON
    escapes, single quotes via doubled-quote unescaping). An UNQUOTED
    YAML 1.1 bool / null / int / float / date scalar decodes to None so
    the script agrees with the core layer's non-string filtering (a
    config ``[yes, no]`` must not allowlist files named yes/no). Out of
    scope: timestamps carrying a time of day stay text here (documented
    parity-domain gap; allowlist validation rejects their ':' anyway).
    """
    value = value.strip()
    if not value:
        return ""
    if value.startswith('"'):
        try:
            decoded = json.loads(value)
        except Exception:
            decoded = None
        if isinstance(decoded, str):
            return decoded
        return value
    if value.startswith("'"):
        if len(value) >= 2 and value.endswith("'"):
            return value[1:-1].replace("''", "'")
        return value
    if value in _YAML11_BOOL_VALUES or value in _YAML11_NULL_VALUES:
        return None
    if (
        _YAML11_INT_RE.match(value)
        or _YAML11_FLOAT_RE.match(value)
        or _YAML11_DATE_RE.match(value)
    ):
        return None
    return value


def _split_flow_scalars(body):
    """Quote-aware comma split of a flow-list body (brackets removed)."""
    parts = []
    buf = []
    quote = None
    idx = 0
    length = len(body)
    while idx < length:
        char = body[idx]
        if quote == '"':
            buf.append(char)
            if char == "\\" and idx + 1 < length:
                buf.append(body[idx + 1])
                idx += 2
                continue
            if char == '"':
                quote = None
        elif quote == "'":
            buf.append(char)
            if char == "'":
                if idx + 1 < length and body[idx + 1] == "'":
                    buf.append("'")
                    idx += 2
                    continue
                quote = None
        elif char in ("'", '"'):
            quote = char
            buf.append(char)
        elif char == ",":
            item = _decode_yaml_scalar("".join(buf))
            if item:
                parts.append(item)
            buf = []
        else:
            buf.append(char)
        idx += 1
    item = _decode_yaml_scalar("".join(buf))
    if item:
        parts.append(item)
    return parts


def _split_flow_list(rest):
    """Parse a YAML flow list body ``[a, b]`` / ``a, b`` into strings.

    Bracketed bodies decode through JSON first (quoted commas and
    escapes); a quote-aware comma scan is the fallback for YAML-only
    scalars such as single-quoted entries.
    """
    text = _strip_yaml_comment(rest).strip()
    if not text:
        return []
    if text.startswith("["):
        if not text.endswith("]"):
            return []
        inner = text[1:-1].strip()
        if not inner:
            return []
        try:
            loaded = json.loads(text)
        except Exception:
            loaded = None
        if isinstance(loaded, list):
            return [
                item.strip()
                for item in loaded
                if isinstance(item, str) and item.strip()
            ]
        return _split_flow_scalars(inner)
    return _split_flow_scalars(text)


def parse_terminal_cwd(config_path):
    """Parse terminal.cwd from a Hermes config.yaml (minimal parser).

    Mirrors dir-whip/config.py parse_terminal_cwd: the `terminal:` block
    starts at column 0, `cwd:` is read inside it; line comments are
    stripped outside quotes and quoted values are decoded; empty /
    placeholder value -> None; missing/unreadable file -> None. The
    flow-mapping form ``terminal: {cwd: ...}`` is outside this line
    parser's domain (spec v2.28 parity scope).
    """
    try:
        with open(config_path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    in_terminal = False
    for line in lines:
        stripped = _strip_yaml_comment(line).strip()
        if not stripped:
            continue
        if stripped == "terminal:":
            in_terminal = True
            continue
        if in_terminal:
            if stripped.startswith("cwd:"):
                value = _decode_yaml_scalar(stripped[4:].strip())
                return value if value else None
            if not line.startswith(" ") and not line.startswith("\t"):
                in_terminal = False
    return None


def _parse_yaml_scalar(path, key):
    """Minimal line-based parser for a top-level scalar YAML key.

    The key must start at column 0 (indented keys are skipped); line
    comments are stripped outside quotes and quoted values are decoded;
    empty/missing -> None.
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return None
    prefix = key + ":"
    for line in lines:
        if line.startswith(prefix):
            value = _decode_yaml_scalar(
                _strip_yaml_comment(line[len(prefix):])
            )
            return value if value else None
    return None


def _profile_config_paths(hh):
    """Yield (name, config_path) for the default and named profiles."""
    default_cfg = os.path.join(hh, "config.yaml")
    if os.path.isfile(default_cfg):
        yield "default", default_cfg
    profiles_dir = os.path.join(hh, "profiles")
    try:
        names = sorted(os.listdir(profiles_dir))
    except Exception:
        return
    for name in names:
        cfg = os.path.join(profiles_dir, name, "config.yaml")
        if os.path.isfile(cfg):
            yield name, cfg


def _candidate_roots(hh, env=None):
    """Candidate roots R: every profile's terminal.cwd + TERMINAL_CWD.

    TERMINAL_CWD joins as a candidate root ONLY (spec 4.4 step 3) -- it
    is never a config-source step. Empty/placeholder cwd values are
    skipped; duplicates are deduped after normalization.
    """
    if env is None:
        env = os.environ
    roots = []
    for _name, cfg in _profile_config_paths(hh):
        cwd = parse_terminal_cwd(cfg)
        if cwd:
            roots.append(cwd)
    terminal_cwd = (env.get("TERMINAL_CWD") or "").strip()
    if terminal_cwd:
        roots.append(terminal_cwd)
    seen = set()
    out = []
    for root in roots:
        norm = normalize_path(root)
        if norm not in seen:
            seen.add(norm)
            out.append(root)
    return out


def _is_within(child, root):
    """True iff normalized child equals or nests inside normalized root."""
    rel = posixpath.relpath(normalize_path(child), normalize_path(root))
    return rel != ".." and not rel.startswith("../")


def _profile_config_path(hh, profile):
    """Profile config path aware of both home layouts.

    At runtime Hermes sets HERMES_HOME to the PROFILE DIRECTORY itself for
    non-default profiles (e.g. HERMES_HOME=.../profiles/learn); tests keep
    HERMES_HOME at the root with named profiles under profiles/<name>/.
    Detect the layout by path shape: when hh already IS the profile dir
    (basename == profile, parent basename == "profiles"), the profile
    config is hh/config.yaml. The reverse case: a "default" session
    while hh is a NAMED profile's dir -> the default home is TWO levels up
    (dirname(dirname(hh))/config.yaml).
    """
    if not profile or profile == "default":
        norm = os.path.normpath(str(hh))
        if os.path.basename(os.path.dirname(norm)) == "profiles":
            return os.path.join(
                os.path.dirname(os.path.dirname(norm)), "config.yaml"
            )
        return os.path.join(hh, "config.yaml")
    norm = os.path.normpath(str(hh))
    if (os.path.basename(norm) == profile
            and os.path.basename(os.path.dirname(norm)) == "profiles"):
        return os.path.join(hh, "config.yaml")
    return os.path.join(hh, "profiles", profile, "config.yaml")


def resolve_working_dir_root(workspace=None, hh=None, env=None):
    """Resolve the Working Directory via the v0.2.0 layered chain (spec 4.4).

    Chain order:
      1. dir-whip-config.yaml working_dir_root (authoritative when set)
      2. HERMES_SESSION_PROFILE -> HERMES_HOME/(config.yaml for "default"
         | profiles/<name>/config.yaml) terminal.cwd
      3. Profile enumeration + path matching: candidate roots R =
         {every profile's terminal.cwd} + {TERMINAL_CWD if set}. An
         explicit `workspace` matches by normalized equality against R;
         otherwise the CWD matches by containment (equals a root /
         contained in exactly one root / longest root when nested).
      4. Fail-open: None + exactly ONE concise stderr WARNING.

    Return contract:
      - resolved -> the root (str), stderr untouched (warning-free success);
      - explicit `workspace` with candidates present but NO match -> None
        with NO stderr output (boundary failure, caller-side exit 2);
      - chain entirely unresolvable (no override, no session-profile
        result, AND empty candidate set) -> None after ONE warning
        (fail-open, caller-side fallback).
    """
    if env is None:
        env = os.environ
    if hh is None:
        hh = hermes_home(env)

    # Step 1: dir-whip-config working_dir_root (authoritative when set).
    guard_cfg = os.path.join(hh, GUARD_SUBDIR, CONFIG_FILE)
    root = _parse_yaml_scalar(guard_cfg, "working_dir_root")
    if root:
        return root

    # Step 2: HERMES_SESSION_PROFILE -> profile config terminal.cwd.
    profile = (env.get("HERMES_SESSION_PROFILE") or "").strip()
    if profile:
        profile_cfg = _profile_config_path(hh, profile)
        root = parse_terminal_cwd(profile_cfg)
        if root:
            return root

    # Step 3: candidate roots + path matching.
    candidates = _candidate_roots(hh, env)
    if workspace is not None:
        if not candidates:
            # Step 4 fail-open: boundary entirely unresolvable.
            sys.stderr.write(UNRESOLVED_WARNING_WORKSPACE)
            return None
        target_norm = normalize_path(workspace)
        for root in candidates:
            if normalize_path(root) == target_norm:
                return root
        # Candidates exist but --workspace matches none: boundary failure
        # (caller exits 2). NO warning -- stderr stays clean.
        return None
    if not candidates:
        # Step 4 fail-open: boundary entirely unresolvable.
        sys.stderr.write(UNRESOLVED_WARNING_CWD)
        return None
    cwd = os.getcwd()
    containing = [r for r in candidates if _is_within(cwd, r)]
    if containing:
        return max(containing, key=lambda r: len(normalize_path(r)))
    # CWD not contained in any candidate root: fail-open.
    sys.stderr.write(UNRESOLVED_WARNING_CWD)
    return None


# ---------------------------------------------------------------- Structured allowlist parity (spec v2.7, duplicated from allowlist.py)

def _ws_is_absolute_any(target):
    """Rooted on local OS, Windows-drive-rooted, or backslash-rooted (parity)."""
    if os.path.isabs(target):
        return True
    if _DRIVE_ROOTED_RE.match(target):
        return True
    return target.startswith("\\") and not target.startswith("\\\\")


def _ws_validate_file(name):
    if not isinstance(name, str):
        return False, "filename must be a string"
    stripped = name.strip()
    if not stripped:
        return False, "filename must not be empty"
    if len(stripped) > MAX_FILENAME_LEN:
        return False, "filename too long (max %d)" % MAX_FILENAME_LEN
    if "/" in stripped or "\\" in stripped:
        return False, "filename must not contain path separators"
    if stripped in (".", ".."):
        return False, "filename must not be '.' or '..'"
    if ".." in stripped:
        return False, "filename must not contain '..'"
    if ":" in stripped:
        return False, "filename must not contain ':'"
    if os.path.basename(stripped) != stripped:
        return False, "filename must be basename only"
    return True, ""


def _ws_validate_dir_rel(path):
    """Relative-dir validation (parity duplicate of allowlist._validate_dir_rel).

    Valid dir entry: non-empty string RELATIVE to working_dir_root (no
    drive/absolute forms, no ':'), no '.'/'..'/empty segments,
    length <= MAX_DIR_LEN. Multi-level allowed.
    """
    if not isinstance(path, str):
        return False, "dir entry must be a string"
    stripped = path.strip()
    if not stripped:
        return False, "dir entry must not be empty"
    if len(stripped) > MAX_DIR_LEN:
        return False, "dir entry too long (max %d)" % MAX_DIR_LEN
    if stripped in (".", ".."):
        return False, "dir entry must not be '.' or '..'"
    if _ws_is_absolute_any(stripped):
        return False, "dir entry must be relative to the Working Directory root"
    if ":" in stripped:
        return False, "dir entry must not contain ':'"
    normalized = stripped.replace("\\", "/")
    if normalized.startswith("/"):
        return False, "dir entry must be relative to the Working Directory root"
    for part in normalized.split("/"):
        if part in ("", ".", ".."):
            return False, "dir entry must not contain '.', '..' or empty segments"
    return True, ""


def _ws_normalize_dir_rel(path):
    """Normalize a validated dir entry: forward slashes, trailing slash
    stripped, duplicate slashes collapsed (storage normalization)."""
    if not isinstance(path, str):
        return ""
    s = path.strip().replace("\\", "/")
    s = re.sub(r"/{2,}", "/", s)
    return s.rstrip("/")


def _ws_parse_allowlist(raw):
    """Parity duplicate of allowlist.parse_allowlist (spec v2.7, stdlib only).

    Expected MAPPING ``{"files": [...], "dirs": [...]}`` with root-relative
    entries. A legacy FLAT value (the v2.6 list of ``file:``/``prefix:``
    tagged strings) or any non-dict input is IGNORED fail-closed -> empty
    sets (clean break); the caller surfaces the legacy count as a hint.
    """
    if not isinstance(raw, dict):
        return {"files": set(), "dirs": set()}
    files = set()
    raw_files = raw.get("files")
    if isinstance(raw_files, (list, tuple, set)):
        for item in raw_files:
            ok, _ = _ws_validate_file(item)
            if ok:
                files.add(item.strip())
    dirs = set()
    raw_dirs = raw.get("dirs")
    if isinstance(raw_dirs, (list, tuple, set)):
        for item in raw_dirs:
            ok, _ = _ws_validate_dir_rel(item)
            if ok:
                dirs.add(_ws_normalize_dir_rel(item))
    return {"files": files, "dirs": dirs}


def _ws_is_allowlist_file(name, parsed):
    if not isinstance(name, str):
        return False
    base = os.path.basename(name.strip().replace("\\", "/"))
    if not base:
        base = name.strip()
    files = (parsed or {}).get("files") or set()
    if os.name == "nt":
        base_cf = base.casefold()
        for f in files:
            if isinstance(f, str) and f.casefold() == base_cf:
                return True
        return False
    else:
        return base in files


def _ws_is_allowlist_dir_name(name, dirs_entries):
    """Guard-homologous dirs matching for a ROOT-LEVEL entry name (spec v2.26).

    The guard's dirs semantics ("a target equals or is under
    <root>/<entry>") reduce to name EQUALITY in the root-level
    single-segment domain: a single-segment name contains no "/", so the
    "under" arm (`rel.startswith(entry + "/")`) can never hold and only
    `rel == entry` remains. A multi-level entry such as ``projects/foo``
    therefore does NOT exempt its parent ``projects``. Entries are
    normalized (backslashes -> slashes, duplicate slashes collapsed,
    trailing slash stripped); the comparison is casefolded on Windows
    only (spec 4.6 ruling). Non-string / empty names and
    entries never match. The former path-level twin
    ``_ws_is_allowlist_dir`` was retired (it was never
    wired; the script call sites only ever pass root-level names).
    """
    if not isinstance(name, str) or not name.strip():
        return False
    name_norm = _ws_normalize_dir_rel(name)
    if not name_norm or "/" in name_norm:
        return False
    name_cmp = name_norm.casefold() if os.name == "nt" else name_norm
    for entry in dirs_entries or ():
        if not isinstance(entry, str) or not entry.strip():
            continue
        entry_norm = _ws_normalize_dir_rel(entry)
        if not entry_norm:
            continue
        entry_cmp = entry_norm.casefold() if os.name == "nt" else entry_norm
        if entry_cmp == name_cmp:
            return True
    return False


def _apply_allowlist_inline(rest, raw_map, legacy_items):
    """Inline allowlist body: mapping {...} -> sub-key scan; flat [...] ->
    legacy entries (counted, ignored fail-closed)."""
    text = _strip_yaml_comment(rest).strip()
    if text.startswith("{"):
        body = text[1:]
        if body.endswith("}"):
            body = body[:-1]
        # minimal inline-mapping scan: files:[...], dirs:[...]
        for key in ("files", "dirs"):
            match = re.search(
                r"\b" + key + r"\s*:\s*\[([^\]]*)\]", body
            )
            if match:
                raw_map[key].extend(_split_flow_list(match.group(1)))
    elif text.startswith("["):
        legacy_items.extend(_split_flow_list(text))


def _apply_allowlist_subkey(stripped, raw_map, in_sub):
    """One indented line inside the allowlist block: a files:/dirs: flow or
    block-list head, or a ``- item`` continuation; returns the new in_sub."""
    for key in ("files", "dirs"):
        prefix = key + ":"
        if stripped.startswith(prefix):
            rest = stripped[len(prefix):].strip()
            if rest.startswith("["):
                raw_map[key].extend(_split_flow_list(rest))
                return None
            return key
    if in_sub and stripped.startswith("- "):
        value = _decode_yaml_scalar(stripped[2:])
        if value:
            raw_map[in_sub].append(value)
        return in_sub
    return None


def _parse_allowlist_lines(path):
    """Line-based structured allowlist parser (the single script parser).

    Handles the mapping block form::

        allowlist:
          files: ["a.txt", "b.txt"]
          dirs: ["proj/sub"]

    and the inline mapping ``allowlist: {files: [...], dirs: [...]}``.
    Line comments are stripped outside quotes; quoted scalars are decoded
    (quoted commas / '#' stay inside a single entry). A legacy FLAT value
    (inline ``["file:a", ...]`` or a ``- item`` block) is IGNORED
    fail-closed and counted for the clean-break hint.
    Returns {"files": [...], "dirs": [...], "legacy": N}.
    """
    result = {"files": [], "dirs": [], "legacy": 0}
    try:
        with open(path, "r", encoding="utf-8") as f:
            lines = f.readlines()
    except Exception:
        return result
    in_map = False       # inside an allowlist: block
    in_sub = None        # "files" | "dirs" while reading its flow/block list
    raw_map = {"files": [], "dirs": []}
    legacy_items = []
    for line in lines:
        stripped = _strip_yaml_comment(line).strip()
        if not stripped:
            continue
        indented = line[:1] in (" ", "\t")
        if stripped.startswith("allowlist:"):
            rest = stripped[len("allowlist:"):].strip()
            in_map = True
            in_sub = None
            if rest:
                _apply_allowlist_inline(rest, raw_map, legacy_items)
                in_map = False
            continue
        if in_map:
            if not indented:
                in_map = False
                in_sub = None
            elif stripped.startswith("- ") and in_sub is None:
                # Legacy flat block list entries are counted, not parsed.
                value = _decode_yaml_scalar(stripped[2:])
                if value:
                    legacy_items.append(value)
            else:
                in_sub = _apply_allowlist_subkey(stripped, raw_map, in_sub)
    parsed = _ws_parse_allowlist({
        "files": raw_map["files"],
        "dirs": raw_map["dirs"],
    })
    return {
        "files": sorted(parsed.get("files") or []),
        "dirs": sorted(parsed.get("dirs") or []),
        "legacy": len(legacy_items),
    }


def allowlist_state(hh=None):
    """Structured allowlist state from dir-whip-config.yaml (spec v2.7).

    Reads the ``allowlist`` mapping from <HERMES_HOME>/dir-whip/
    dir-whip-config.yaml through the line parser -- the SINGLE script-side
    read path (the line parser is the single script-side parser). Returns {"files": [sorted
    basenames], "dirs": [sorted relative paths], "legacy": N} where N
    counts ignored legacy flat entries (clean-break hint). STRICT fallback:
    missing config/key -> empty state (fail-closed, matching the plugin
    guard so guard and audit never disagree).
    """
    if hh is None:
        hh = hermes_home()
    path = os.path.join(hh, GUARD_SUBDIR, CONFIG_FILE)
    return _parse_allowlist_lines(path)


def validate_workspace(path, hh=None, env=None):
    """Boundary validation of an explicit --workspace (spec 4.4).

    Existence check FIRST; then normalized equality against the resolved
    Working Directory. Returns (bool, reason):

      - (True, None) when usable, including the fail-open fallback when
        the boundary is entirely unresolvable (the ONE stderr WARNING is
        emitted by resolve_working_dir_root);
      - (False, reason) on boundary failure: non-existent directory, or
        the explicit --workspace does not equal the resolved root / any
        candidate root (stderr stays clean).

    Exit-code mapping is caller-side.
    """
    if not os.path.isdir(path):
        return False, "directory does not exist"
    if hh is None:
        if env is None:
            env = os.environ
        hh = hermes_home(env)
    root = resolve_working_dir_root(workspace=path, hh=hh, env=env)
    if root is None:
        if _candidate_roots(hh, env):
            # Candidates exist but --workspace matched none: boundary
            # failure, no warning (resolve already kept stderr clean).
            return False, WORKSPACE_MISMATCH_MESSAGE
        return True, None
    if normalize_path(path) == normalize_path(root):
        return True, None
    return False, WORKSPACE_MISMATCH_MESSAGE
