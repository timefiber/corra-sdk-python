"""The ``corra`` command.

::

    corra configure [list | get KEY | set KEY VALUE] [--profile NAME]
    corra dw upload FOLDER FILE [--file-name NAME] [--wait] [--resume] [--max-concurrency N]
    corra dw uploads list [--folder FOLDER] [--status STATUS] [--max-items N]
    corra SERVICE OPERATION [--param value ...] [--cli-input-json JSON | file://PATH]
    corra SERVICE help

Global options (anywhere): ``--profile``, ``--region``, ``--endpoint-url``, ``--debug``,
``--no-paginate``, ``--version``. Services: ``datawarehouse`` (``dw``), ``intelligence``
(``ai``), ``dbaas`` (``db``). Operations are the API's, in kebab case (``get-upload``).

Exit codes, as the AWS CLI: 0 success, 252 a usage error, 254 Corra refused the request,
255 any other failure, 130 interrupted.
"""
from __future__ import annotations

import argparse
import getpass
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Sequence, TextIO

from .. import __version__
from .._logging import set_stream_logger, short_key_id
from ..config import Config
from ..configloader import config_file_path, credentials_file_path, load_profiles, write_profile
from ..credentials import ACCESS_KEY_ID_PATTERN
from ..exceptions import ClientError, CorraError, ProfileNotFoundError, WaiterError
from ..model import Member, OperationModel, ServiceModel, available_services, load_service_model
from ..objects import CorraObject, to_plain
from ..session import Session

ALIASES = {"dw": "datawarehouse", "ai": "intelligence", "db": "dbaas", "data-warehouse": "datawarehouse"}
EXIT_USAGE, EXIT_SERVICE, EXIT_OTHER = 252, 254, 255
GLOBAL_VALUE_OPTIONS = ("--profile", "--region", "--endpoint-url")
GLOBAL_FLAGS = ("--debug", "--no-paginate")


class UsageError(Exception):
    pass


class _Parser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise UsageError(f"{self.prog}: {message}")


def kebab(name: str) -> str:
    return re.sub(r"(?<=[a-z0-9])([A-Z])", r"-\1", name).replace("_", "-").lower()


def split_globals(argv: Sequence[str]) -> tuple:
    opts: Dict[str, Any] = {"profile": None, "region": None, "endpoint_url": None, "debug": False,
                            "no_paginate": False, "version": False}
    rest: List[str] = []
    i = 0
    while i < len(argv):
        arg = argv[i]
        name, eq, value = arg.partition("=")
        if name in GLOBAL_VALUE_OPTIONS:
            if not eq:
                if i + 1 >= len(argv):
                    raise UsageError(f"{name} needs a value")
                value = argv[i + 1]
                i += 1
            opts[name[2:].replace("-", "_")] = value
        elif arg in GLOBAL_FLAGS:
            opts[arg[2:].replace("-", "_")] = True
        elif arg == "--version":
            opts["version"] = True
        else:
            rest.append(arg)
        i += 1
    return opts, rest


def emit(value: Any, out: TextIO) -> None:
    plain = to_plain(value) if isinstance(value, (CorraObject, list, dict)) else value
    if isinstance(plain, bytes):
        out.write(plain.decode("utf-8", errors="replace"))
        return
    json.dump(plain, out, indent=2, ensure_ascii=False, sort_keys=False, default=str)
    out.write("\n")


# ── configure ──────────────────────────────────────────────────────────────────────────────

def _masked(value: Optional[str]) -> str:
    if not value:
        return "None"
    return "*" * 16 + value[-4:]


def cmd_configure(args: List[str], opts: Dict[str, Any], out: TextIO, err: TextIO) -> int:
    profile = opts["profile"] or os.environ.get("CORRA_PROFILE") or "default"
    cred_path = credentials_file_path()
    conf_path = config_file_path()
    conf_section = "default" if profile == "default" else f"profile {profile}"
    profiles = load_profiles()
    creds = dict(profiles["credentials"].get(profile, {}))
    conf = dict(profiles["config"].get(profile, {}))
    sub = args[0] if args else None
    if sub == "list":
        try:
            session = Session(profile_name=profile)
        except ProfileNotFoundError:
            session = Session(profile_name=None, env={k: v for k, v in os.environ.items() if k != "CORRA_PROFILE"})
        try:
            credentials = session.get_credentials()
            key, where = short_key_id(credentials.access_key_id), credentials.method
        except CorraError:
            key, where = "<not set>", "-"
        rows = [("profile", profile, "--profile/CORRA_PROFILE" if opts["profile"] or os.environ.get("CORRA_PROFILE")
                 else "default"),
                ("access_key", key, where),
                ("secret_key", "****" if key != "<not set>" else "<not set>", where),
                ("region", session.region_name or "<not set>", "env" if os.environ.get("CORRA_REGION") else
                 ("config-file" if conf.get("region") else "-"))]
        out.write(f"{'Name':<12}{'Value':<26}{'Source'}\n")
        for name, value, source in rows:
            out.write(f"{name:<12}{value:<26}{source}\n")
        return 0
    if sub == "get":
        if len(args) != 2:
            raise UsageError("usage: corra configure get KEY")
        key = args[1]
        if key in ("corra_secret_access_key",):
            raise UsageError("corra configure get does not print secrets")
        value = creds.get(key) if key == "corra_access_key_id" else conf.get(key)
        if value is None:
            return 1
        out.write(f"{value}\n")
        return 0
    if sub == "set":
        if len(args) != 3:
            raise UsageError("usage: corra configure set KEY VALUE")
        key, value = args[1], args[2]
        if key in ("corra_access_key_id", "corra_secret_access_key"):
            write_profile(cred_path, profile, {key: value}, secret=True)
        else:
            write_profile(conf_path, conf_section, {key: value}, secret=False)
        return 0
    if sub is not None:
        raise UsageError(f"unknown configure command {sub!r} (list, get, set)")

    def ask(prompt: str, current: Optional[str], secret: bool = False) -> Optional[str]:
        shown = _masked(current) if secret else (current or "None")
        text = f"{prompt} [{shown}]: "
        answer = getpass.getpass(text) if secret else input(text)
        answer = answer.strip()
        return answer or None

    key_id = ask("Corra Access Key ID", str(creds.get("corra_access_key_id") or "") or None)
    if key_id and not ACCESS_KEY_ID_PATTERN.match(key_id):
        err.write("Warning: access key IDs start CAK and have 20 characters; check you copied the whole ID.\n")
    secret = ask("Corra Secret Access Key", str(creds.get("corra_secret_access_key") or "") or None, secret=True)
    region = ask("Default region (Corra cell, e.g. ng)", str(conf.get("region") or "") or None)
    if key_id or secret:
        write_profile(cred_path, profile, {"corra_access_key_id": key_id or str(creds.get("corra_access_key_id") or "") or None,
                                           "corra_secret_access_key": secret or str(creds.get("corra_secret_access_key") or "") or None},
                      secret=True)
    if region:
        write_profile(conf_path, conf_section, {"region": region}, secret=False)
    return 0


# ── generic operations ─────────────────────────────────────────────────────────────────────

def _kind(model: ServiceModel, member: Member) -> str:
    ref = member.ref
    if "shape" in ref:
        shape = model.shapes.get(ref["shape"], {})
        return "json" if shape.get("type") in ("structure", "alias") else shape.get("type", "json")
    kind = ref.get("type", "any")
    if kind == "list":
        inner = ref.get("member") or {}
        if "shape" not in inner and inner.get("type") in ("string", "integer", "number", "boolean"):
            return "list:" + inner["type"]
        return "json"
    if kind in ("map", "any"):
        return "json"
    return kind


def _json_arg(text: str) -> Any:
    if text.startswith("file://"):
        text = Path(text[7:]).expanduser().read_text(encoding="utf-8")
    try:
        return json.loads(text)
    except ValueError:
        raise UsageError(f"not valid JSON: {text[:60]!r}") from None


def _blob_arg(text: str) -> bytes:
    if text.startswith("fileb://"):
        return Path(text[8:]).expanduser().read_bytes()
    return text.encode("utf-8")


def operation_parser(model: ServiceModel, op: OperationModel, prog: str) -> argparse.ArgumentParser:
    parser = _Parser(prog=prog, description=(op.documentation or op.name),
                     epilog=("Planned: not yet available to access keys." if op.planned else None))
    convert: Dict[str, Callable[[str], Any]] = {"integer": int, "number": float, "string": str, "blob": _blob_arg, "json": _json_arg}
    for member in op.members:
        if member.auto == "content_sha256":
            continue
        flag = "--" + kebab(member.python_name)
        kind = _kind(model, member)
        help_text = (member.documentation or "").split("\n")[0][:200] or None
        if kind == "boolean":
            parser.add_argument(flag, dest=member.python_name, action=argparse.BooleanOptionalAction,
                                default=None, help=help_text)
        elif kind.startswith("list:"):
            inner = kind.split(":", 1)[1]
            parser.add_argument(flag, dest=member.python_name, nargs="+", default=None, help=help_text,
                                type=convert.get(inner, str) if inner != "boolean" else
                                (lambda v: v.lower() in ("1", "true", "yes")))
        else:
            parser.add_argument(flag, dest=member.python_name, default=None, help=help_text,
                                type=convert.get(kind, _json_arg if kind not in convert else str))
    parser.add_argument("--cli-input-json", dest="_cli_input_json", default=None,
                        help="the parameters as JSON (snake_case names), or file://PATH")
    parser.add_argument("--max-items", dest="_max_items", type=int, default=None,
                        help="for list operations: stop after this many items")
    return parser


def run_operation(client: Any, model: ServiceModel, op: OperationModel, argv: List[str], opts: Dict[str, Any],
                  prog: str, out: TextIO) -> int:
    parser = operation_parser(model, op, prog)
    ns = parser.parse_args(argv)
    params: Dict[str, Any] = {}
    if ns._cli_input_json:
        loaded = _json_arg(ns._cli_input_json)
        if not isinstance(loaded, dict):
            raise UsageError("--cli-input-json must be a JSON object")
        params.update(loaded)
    for member in op.members:
        value = getattr(ns, member.python_name, None)
        if value is not None:
            params[member.python_name] = value
    missing = [m.python_name for m in op.members if m.required and m.auto is None and m.python_name not in params]
    if missing:
        raise UsageError(f"{prog}: missing required argument(s): "
                         + ", ".join("--" + kebab(m) for m in missing))
    pag_name = next((n for n, p in model.paginators.items() if p["operation"] == op.name), None)
    if pag_name and not opts["no_paginate"]:
        config = {"max_items": ns._max_items} if ns._max_items else {}
        result = client.get_paginator(pag_name).paginate(pagination_config=config, **params).build_full_result()
    else:
        result = client._make_api_call(op.name, params)
    emit(result, out)
    return 0


def service_help(model: ServiceModel, out: TextIO) -> int:
    out.write(f"{model.product_name} (corra {model.service_name}), API {model.api_version}\n\n")
    width = max(len(kebab(op.name)) for op in model.operations())
    for op in sorted(model.operations(), key=lambda o: kebab(o.name)):
        flag = " [planned]" if op.planned else ""
        out.write(f"  {kebab(op.name):<{width}}  {op.documentation}{flag}\n")
    if model.service_name == "datawarehouse":
        out.write("\nHigh-level commands:\n  upload FOLDER FILE   upload a CSV file (multipart, parallel)\n"
                  "  uploads list         list uploads\n")
    return 0


# ── dw upload / uploads list ───────────────────────────────────────────────────────────────

class _ProgressBar:
    def __init__(self, total: int, stream: TextIO) -> None:
        self.total = max(total, 1)
        self.sent = 0
        self.stream = stream

    def __call__(self, amount: int) -> None:
        self.sent += amount
        pct = min(100.0, 100.0 * self.sent / self.total)
        self.stream.write(f"\r  {self.sent / 1048576:8.1f} MiB of {self.total / 1048576:.1f} MiB ({pct:5.1f}%)")
        self.stream.flush()
        if self.sent >= self.total:
            self.stream.write("\n")


def cmd_dw(client: Any, args: List[str], opts: Dict[str, Any], out: TextIO, err: TextIO) -> Optional[int]:
    if args and args[0] == "upload":
        p = _Parser(prog="corra dw upload", description="Upload a CSV file into a secure file drop folder.")
        p.add_argument("folder")
        p.add_argument("file")
        p.add_argument("--file-name", default=None, help="the name to keep it under (default: the file's)")
        p.add_argument("--max-concurrency", type=int, default=4, help="parts sent at once (default 4)")
        p.add_argument("--resume", action="store_true", help="keep a failed upload open and resume it next time")
        p.add_argument("--wait", action="store_true", help="wait until Corra Data Warehouse has loaded the file")
        p.add_argument("--max-wait-seconds", type=float, default=3600)
        p.add_argument("--no-progress", action="store_true")
        ns = p.parse_args(args[1:])
        from ..transfer import TransferConfig

        size = Path(ns.file).expanduser().stat().st_size if Path(ns.file).expanduser().is_file() else 0
        progress = None if ns.no_progress or not err.isatty() else _ProgressBar(size, err)
        upload = client.upload_file(ns.file, ns.folder, file_name=ns.file_name, callback=progress,
                                    config=TransferConfig(max_concurrency=ns.max_concurrency, resume=ns.resume))
        if ns.wait:
            try:
                upload = client.get_waiter("upload_loaded").wait(upload_id=upload.upload_id,
                                                                 max_wait_seconds=ns.max_wait_seconds)
            except WaiterError as exc:
                last = getattr(exc, "last_response", None)
                if last is None or isinstance(last, BaseException):
                    raise
                # Held (its columns changed; a person decides) or failed: show the upload.
                emit(last, out)
                err.write(f"{last.file_name}: {last.load.status} ({last.load.status_label})\n")
                return 1
        emit(upload, out)
        return 0
    if len(args) >= 2 and args[0] == "uploads" and args[1] == "list":
        p = _Parser(prog="corra dw uploads list", description="Uploads into this key's folders, newest first.")
        p.add_argument("--folder", default=None)
        p.add_argument("--status", default=None, choices=["uploading", "uploaded", "aborted", "expired"])
        p.add_argument("--max-items", type=int, default=None)
        ns = p.parse_args(args[2:])
        params = {k: v for k, v in (("folder", ns.folder), ("status", ns.status)) if v}
        config = {"max_items": ns.max_items} if ns.max_items else {}
        emit(client.get_paginator("list_uploads").paginate(pagination_config=config, **params).build_full_result(),
             out)
        return 0
    return None


# ── entry point ────────────────────────────────────────────────────────────────────────────

def usage(out: TextIO) -> None:
    out.write((__doc__ or "").split("\n\n", 1)[1].split("Exit codes")[0].rstrip() + "\n")


def main(argv: Optional[Sequence[str]] = None, out: TextIO = sys.stdout, err: TextIO = sys.stderr) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        opts, rest = split_globals(argv)
        if opts["version"]:
            out.write(f"corra-sdk-python/{__version__}\n")
            return 0
        if opts["debug"]:
            set_stream_logger("corra", logging.DEBUG)
        if not rest or rest[0] in ("-h", "--help", "help"):
            usage(out)
            return 0 if rest else EXIT_USAGE
        command, args = rest[0], rest[1:]
        if command == "configure":
            return cmd_configure(args, opts, out, err)
        service = ALIASES.get(command, command)
        if service not in available_services():
            raise UsageError(f"unknown command {command!r}; services: {', '.join(available_services())} "
                             "(dw, ai, db), or configure")
        model = load_service_model(service)
        if not args or args[0] in ("help", "-h", "--help"):
            return service_help(model, out)
        session = Session(profile_name=opts["profile"], region_name=opts["region"])
        client = session.client(service, endpoint_url=opts["endpoint_url"],
                                config=Config(user_agent_extra=f"cli/{__version__}"))
        try:
            if service == "datawarehouse":
                handled = cmd_dw(client, args, opts, out, err)
                if handled is not None:
                    return handled
            name = args[0]
            op = next((o for o in model.operations() if kebab(o.name) == name or o.python_name == name), None)
            if op is None:
                raise UsageError(f"unknown operation {name!r} for {service}; run: corra {command} help")
            return run_operation(client, model, op, args[1:], opts, f"corra {command} {kebab(op.name)}", out)
        finally:
            client.close()
    except UsageError as exc:
        err.write(f"{exc}\n")
        return EXIT_USAGE
    except ClientError as exc:
        err.write(f"\n{exc}\n")
        return EXIT_SERVICE
    except WaiterError as exc:
        err.write(f"\n{exc}\n")
        return EXIT_OTHER
    except CorraError as exc:
        err.write(f"\n{exc}\n")
        return EXIT_OTHER
    except KeyboardInterrupt:
        err.write("\ninterrupted\n")
        return 130


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
