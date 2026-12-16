"""Reading and writing ``~/.corra/config`` and ``~/.corra/credentials``.

Both are INI files. In the credentials file a profile is ``[name]``; in the config file it is
``[profile name]`` (``[default]`` for the default profile), as in the AWS CLI. A setting may
hold a nested block for one product::

    [default]
    region = ng
    datawarehouse =
        max_attempts = 8
        read_timeout = 120
"""
from __future__ import annotations

import configparser
import os
import stat
import tempfile
from pathlib import Path
from typing import Dict, Mapping, Optional

from ._logging import get_logger

logger = get_logger("corra.config")

DEFAULT_CONFIG_FILE = "~/.corra/config"
DEFAULT_CREDENTIALS_FILE = "~/.corra/credentials"


def config_file_path(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    return Path(os.path.expanduser(env.get("CORRA_CONFIG_FILE") or DEFAULT_CONFIG_FILE))


def credentials_file_path(env: Optional[Mapping[str, str]] = None) -> Path:
    env = os.environ if env is None else env
    return Path(os.path.expanduser(env.get("CORRA_SHARED_CREDENTIALS_FILE") or DEFAULT_CREDENTIALS_FILE))


def _parser() -> configparser.RawConfigParser:
    parser = configparser.RawConfigParser(default_section="__no_defaults__", interpolation=None)
    parser.optionxform = str  # type: ignore[assignment,method-assign]  # keep key case
    return parser


def _parse_nested(value: str) -> Optional[Dict[str, str]]:
    """A nested block (``\\n    key = value`` lines) as a dict, or None for a plain value."""
    if not value.startswith("\n") and "\n" not in value:
        return None
    nested: Dict[str, str] = {}
    for line in value.splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";")):
            continue
        key, sep, val = line.partition("=")
        if sep:
            nested[key.strip()] = val.strip()
    return nested


def load_ini(path: Path) -> Dict[str, Dict[str, object]]:
    """Sections of an INI file; missing or unreadable files are empty."""
    if not path.is_file():
        return {}
    parser = _parser()
    try:
        with open(path, encoding="utf-8") as fh:
            parser.read_file(fh)
    except (OSError, configparser.Error) as exc:
        from .exceptions import InvalidConfigError

        raise InvalidConfigError(error_msg=f"Unable to parse {path}: {exc.__class__.__name__}: {exc}") from None
    out: Dict[str, Dict[str, object]] = {}
    for section in parser.sections():
        values: Dict[str, object] = {}
        for key, raw in parser.items(section):
            nested = _parse_nested(raw)
            values[key] = nested if nested is not None else raw.strip()
        out[section] = values
    return out


def warn_if_exposed(path: Path) -> None:
    """Warn when a credentials file can be read by other users (POSIX only)."""
    if os.name != "posix" or not path.exists():
        return
    try:
        mode = path.stat().st_mode
    except OSError:  # pragma: no cover
        return
    if mode & (stat.S_IRWXG | stat.S_IRWXO):
        logger.warning("Credentials file %s can be read by other users (mode %o); run: chmod 600 %s",
                       path, stat.S_IMODE(mode), path)


def load_profiles(env: Optional[Mapping[str, str]] = None) -> Dict[str, Dict[str, Dict[str, object]]]:
    """``{"config": {profile: {...}}, "credentials": {profile: {...}}}``."""
    config_raw = load_ini(config_file_path(env))
    config: Dict[str, Dict[str, object]] = {}
    for section, values in config_raw.items():
        if section == "default":
            config["default"] = values
        elif section.startswith("profile "):
            config[section[len("profile "):].strip()] = values
        # Other sections (e.g. future [sso-session x]) are ignored.
    credentials = load_ini(credentials_file_path(env))
    return {"config": config, "credentials": credentials}


def write_profile(path: Path, section: str, values: Mapping[str, Optional[str]], *, secret: bool) -> None:
    """Set ``values`` in ``section`` of an INI file, keeping everything else; ``None`` removes a key.

    The file is written atomically; a credentials file (``secret=True``) is created ``0600``
    in a ``0700`` directory.
    """
    path = path.expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    if secret and os.name == "posix":
        try:
            os.chmod(path.parent, 0o700)
        except OSError:  # pragma: no cover - not our directory
            pass
    parser = _parser()
    if path.exists():
        with open(path, encoding="utf-8") as fh:
            parser.read_file(fh)
    if not parser.has_section(section):
        parser.add_section(section)
    for key, value in values.items():
        if value is None:
            parser.remove_option(section, key)
        else:
            parser.set(section, key, value)
    fd, tmp = tempfile.mkstemp(prefix=".corra-", dir=str(path.parent))
    try:
        if os.name == "posix":
            os.fchmod(fd, 0o600 if secret else 0o644)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            parser.write(fh)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
