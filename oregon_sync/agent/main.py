"""Command line of the Oregon sync agent (runs in the RDP session on the client machine, from the bundle folder).

    py -m oregon_sync.agent.main check --config agent_config.json      # PASS / FAIL <CODE> lines only; exit 0 = all pass
    pythonw -m oregon_sync.agent.main run --config agent_config.json   # long-poll SQS until %LOCALAPPDATA%\\oregon_sync\\STOP
    py -m oregon_sync.agent.main selfcheck --config agent_config.json  # SELFCHECK_OK <bundle folder>: imports + config + wiring
Options: --secrets FILE (default %LOCALAPPDATA%\\oregon_sync\\.env.config).

run logs to %LOCALAPPDATA%\\oregon_sync\\agent.log (size-rotated) and prints nothing; it refuses to start while the STOP
file exists (the operator deletes it before the next start) or while another agent holds agent.lock there (one agent per
user). Exit codes: 0 normal stop / all checks pass, 1 a check failed / STOP present / already running / the agent stopped on
an unexpected error, 2 config or secrets error or the runtime could not be wired (e.g. a package is missing), 3
(launcher.RESTART_EXIT) stopped after a successful update_agent so the launcher starts the new version (started without
the launcher, the agent starts the launcher itself before exiting). selfcheck is what update_agent runs on a new version
before switching to it; it connects to nothing.
build_runtime is the only place that builds AWS clients and database connections; python-tds and oracledb are imported
lazily (only when a connection is opened)."""
from __future__ import annotations

import argparse
import importlib.util
import logging
import os
import subprocess
import sys
import tempfile
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

from ehr_bridge import clinical_extract
from oregon_sync.agent import config as cfg
from oregon_sync.agent import encounter_batch, launcher, note_pdf, status_icon, tray
from oregon_sync.agent.config import AgentConfig, ConfigError, Secrets, load_document_roots
from oregon_sync.agent.handlers import REGISTRY, AgentContext
from oregon_sync.agent.journal import Journal
from oregon_sync.agent.loop import SqsQueue, run_forever
from oregon_sync.agent.query_packs import PackStore
from oregon_sync.agent.sources.ehr import EhrSource, EhrSourceError, load_user_pvids
from oregon_sync.agent.sources.pm import LOGIN_TIMEOUT_S, QUERY_TIMEOUT_S, PmSource, PmSourceError
from oregon_sync.agent.updater import BUNDLE_DIR, SELFCHECK_OK, Updater
from oregon_sync.agent.uploader import Uploader, UploadError
from oregon_sync.agent.version import AGENT_VERSION
from oregon_sync.common import query_pack

log = logging.getLogger("oregon_sync.agent")

AWS_TIMEOUTS = {"connect_timeout": 10, "read_timeout": 60, "retries": {"mode": "standard", "total_max_attempts": 3}}
LOG_BYTES = 5 * 1024 * 1024
LOG_BACKUPS = 3
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s %(message)s"
CONSOLE_FORMAT = "%(asctime)s %(levelname)-7s %(message)s"
READ_ONLY_CODES = ("PM_WRITE_PERMISSION", "PM_PERMISSION_UNVERIFIED")
CODED_ERRORS = (ConfigError, PmSourceError, EhrSourceError, UploadError)
CHECKS = ("command_queue", "result_queue", "pm_read_only", "ehr_read", "work_dir")


class AlreadyRunning(RuntimeError):
    """Another agent process of this user holds the lock file."""


def _lock(fh: Any) -> None:
    """Exclusive non-blocking lock on the first byte of an open file; OSError if another handle holds it."""
    if sys.platform == "win32":
        import msvcrt
        msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock(fh: Any) -> None:
    if sys.platform == "win32":
        import msvcrt
        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl
        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def single_instance(path: Path) -> Iterator[None]:
    """Held for the life of `run`, so a second agent (started by hand or by the task) cannot share the journal and log."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as fh:
        fh.seek(0)
        try:
            _lock(fh)
        except OSError:
            raise AlreadyRunning("agent.lock") from None
        try:
            yield
        finally:
            _unlock(fh)


def agent_running(path: Path) -> bool:
    """True while another process holds the agent lock (an agent is running); False when the lock is free or missing."""
    if not path.exists():
        return False
    with open(path, "a+b") as fh:
        fh.seek(0)
        try:
            _lock(fh)
        except OSError:
            return True
        _unlock(fh)
    return False


def _is_running() -> int:
    running = agent_running(cfg.local_app_dir() / "agent.lock")
    print("agent running" if running else "agent not running")
    return 0 if running else 1


@dataclass
class Runtime:
    ctx: AgentContext
    sqs: Any
    close: Callable[[], None]  # closes the EHR connection


def pm_connect(config: AgentConfig, password: str, tls: bool) -> Callable[[], Any]:
    """The PmSource connect callable: python-tds with login timeout 15 s and query timeout 3,600 s (pm.py contract)."""
    def connect() -> Any:
        import pytds  # lazy: only needed when a PM command runs
        common = {"dsn": config.pm_server, "database": config.pm_database, "port": config.pm_port,
                  "login_timeout": LOGIN_TIMEOUT_S, "timeout": QUERY_TIMEOUT_S, "autocommit": True,
                  "cafile": str(config.pm_cafile) if tls else None}
        if config.pm_windows_auth:   # the Windows account that runs the agent (SSPI: Kerberos or NTLM); no name, no password
            import pytds.login
            return pytds.connect(auth=pytds.login.SspiAuth(server_name=config.pm_server, port=config.pm_port), **common)
        return pytds.connect(user=config.pm_user, password=password, **common)
    return connect


def build_runtime(config: AgentConfig, secrets: Secrets, config_path: Path | None = None) -> Runtime:
    """Real AWS clients (access key from the secrets file, timeouts, standard retries), PM and EHR sources. Connects nothing
    yet: the EHR connection opens on first use and is closed by Runtime.close. With QUERY_PACK_KEY: the query pack store, and
    the updater when config_path (the running agent_config.json, copied into a new version) is given."""
    import boto3
    from botocore.config import Config

    tls = cfg.pm_tls(config, openssl_available=importlib.util.find_spec("OpenSSL") is not None)
    session = boto3.session.Session(aws_access_key_id=secrets.aws_access_key_id,
                                    aws_secret_access_key=secrets.aws_secret_access_key, region_name=config.region)
    sqs = session.client("sqs", config=Config(**AWS_TIMEOUTS))
    s3 = session.client("s3", config=Config(**AWS_TIMEOUTS))
    clinical_extract.st.TNS_ALIAS = config.ehr_tns_alias  # the runner's connect() reads the alias from this module constant
    db = clinical_extract.Db(secrets.ehr_password)
    key = query_pack.parse_key(secrets.query_pack_key) if secrets.query_pack_key else None
    ctx = AgentContext(
        client=config.client, pm=PmSource(pm_connect(config, secrets.pm_password, tls)),
        ehr=EhrSource(db, load_user_pvids()), document_roots=config.document_roots or load_document_roots(),
        attachments_root=config.attachments_root, manifest_file=config.manifest_file, uploader=Uploader(s3, config.bucket),
        config_bucket=config.bucket, uploader_for=lambda bucket: Uploader(s3, bucket),   # documents_bucket option (3.8.0)
        work_dir=config.work_dir, window=config.window, now=datetime.now, started=datetime.now(),
        packs=PackStore(s3, config.bucket, config.client, config.state_dir / "query-packs", key) if key else None,
        updater=Updater(s3, config.bucket, config.client, key, BUNDLE_DIR, config_path) if key and config_path else None,
        release=launcher.release_of(BUNDLE_DIR) or "root",
    )
    ctx.job = encounter_batch.build_job(ctx, config.state_dir)
    return Runtime(ctx, sqs, db.close)


def error_code(exc: BaseException) -> str:
    """A stable code for a PASS/FAIL line or log: our typed errors' code, the read-only verdict, else the class name."""
    if isinstance(exc, CODED_ERRORS):
        return exc.code
    if isinstance(exc, PermissionError) and len(exc.args) == 1 and exc.args[0] in READ_ONLY_CODES:
        return exc.args[0]
    return type(exc).__name__


def check_code(exc: BaseException) -> str:
    """error_code, plus what it is about: the config key / secret name / line number of a config error, or the underlying
    error class of a PM failure (LoginError, TimeoutError, ...). Never a value."""
    if isinstance(exc, ConfigError):
        return f"{exc.code} {exc.key}".rstrip()
    detail = exc.error if isinstance(exc, PmSourceError) else ""
    return f"{error_code(exc)} {detail}" if detail.isidentifier() else error_code(exc)


def _attempt(action: Callable[[], Any]) -> tuple[Any, str | None]:
    try:
        return action(), None
    except Exception as exc:  # noqa: BLE001 - every failure becomes a FAIL line with its code
        return None, check_code(exc)


def _report(name: str, code: str | None) -> bool:
    print(f"PASS {name}" if code is None else f"FAIL {name} {code}")
    return code is None


def _work_dir_writable(work_dir: Path) -> None:
    work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryFile(dir=work_dir) as probe:
        probe.write(b"ok")


def _check(config_path: Path, secrets_path: Path) -> int:
    config, config_error = _attempt(lambda: cfg.load_config(config_path))
    # Windows login: no PM password in the secrets file. Config unreadable: not known, so a missing one is not reported
    pm_password = config is not None and not config.pm_windows_auth
    secrets, secrets_error = _attempt(lambda: cfg.load_secrets(secrets_path, pm_password))
    ok = _report("config", config_error) & _report("secrets", secrets_error)
    if not ok:
        for name in CHECKS:
            _report(name, "SKIPPED")
        return 2
    runtime, runtime_error = _attempt(lambda: build_runtime(config, secrets))
    if runtime is None:
        for name in CHECKS:
            _report(name, runtime_error)
        return 1
    try:
        checks: dict[str, Callable[[], Any]] = {
            "command_queue": lambda: runtime.sqs.get_queue_attributes(QueueUrl=config.command_queue_url,
                                                                      AttributeNames=["QueueArn"]),
            "result_queue": lambda: runtime.sqs.get_queue_attributes(QueueUrl=config.result_queue_url,
                                                                     AttributeNames=["QueueArn"]),
            "pm_read_only": runtime.ctx.pm.assert_read_only,
            "ehr_read": runtime.ctx.ehr.server_time,
            "work_dir": lambda: _work_dir_writable(config.work_dir),
        }
        results = [_report(name, _attempt(checks[name])[1]) for name in CHECKS]
    finally:
        runtime.close()
    return 0 if all(results) else 1


def _selfcheck(config_path: Path, secrets_path: Path) -> int:
    """Run by update_agent on a new version (in its folder): every agent module imports, config and secrets load, the runtime
    wires up (packages present). Prints SELFCHECK_OK <bundle folder> or SELFCHECK_FAIL <code>; connects to nothing."""
    try:
        config = cfg.load_config(config_path)
        secrets = cfg.load_secrets(secrets_path, not config.pm_windows_auth)
    except ConfigError as exc:
        print(f"SELFCHECK_FAIL {exc.code}")
        return 2
    try:
        note_pdf.check_fonts()
    except note_pdf.FontsMissing:
        print("SELFCHECK_FAIL PDF_FONT_MISSING")
        return 1
    runtime, code = _attempt(lambda: build_runtime(config, secrets))
    if runtime is None:
        print(f"SELFCHECK_FAIL {code}")
        return 1
    runtime.close()
    print(f"{SELFCHECK_OK} {BUNDLE_DIR}")
    return 0


def _spawn_launcher(root: Path) -> None:
    """Start the launcher detached from this process (the agent was not started by it): it waits for agent.lock to be free,
    then starts the version the pointer names."""
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0
    subprocess.Popen([sys.executable, "-m", "oregon_sync.agent.launcher"], cwd=root, creationflags=flags, close_fds=True,
                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def _setup_logging(state_dir: Path) -> list[logging.Handler]:
    """agent.log always; the same lines on the console when there is one (started by hand in a terminal - the scheduled
    task runs pythonw, which has no console)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(state_dir / "agent.log", maxBytes=LOG_BYTES, backupCount=LOG_BACKUPS, encoding="utf-8")
    handler.setFormatter(logging.Formatter(LOG_FORMAT))
    handlers: list[logging.Handler] = [handler]
    if sys.stderr is not None and sys.stderr.isatty():
        console = logging.StreamHandler(sys.stderr)
        console.setFormatter(logging.Formatter(CONSOLE_FORMAT, "%H:%M:%S"))
        handlers.append(console)
    root = logging.getLogger()
    for item in handlers:
        root.addHandler(item)
    root.setLevel(logging.INFO)
    for noisy in ("botocore", "boto3", "urllib3", "pytds"):      # pytds logs SQL text at INFO
        logging.getLogger(noisy).setLevel(logging.WARNING)
    return handlers


def _run(config_path: Path, secrets_path: Path) -> int:
    try:
        config = cfg.load_config(config_path)
        secrets = cfg.load_secrets(secrets_path, not config.pm_windows_auth)
    except ConfigError as exc:
        print(f"Agent not started: {exc.code} {exc.key}".rstrip(), file=sys.stderr)
        return 2
    stop_file = config.state_dir / "STOP"
    if stop_file.exists():
        print(f"Agent not started: delete {stop_file} first (it was created by 4_stop.cmd).", file=sys.stderr)
        return 1
    try:
        with single_instance(config.state_dir / "agent.lock"):
            handlers = _setup_logging(config.state_dir)
            try:
                return _serve(config, secrets, stop_file, config_path)
            finally:
                for handler in handlers:
                    logging.getLogger().removeHandler(handler)
                    handler.close()
    except AlreadyRunning:
        print("Agent not started: another agent is already running for this user.", file=sys.stderr)
        return 1


def _serve(config: AgentConfig, secrets: Secrets, stop_file: Path, config_path: Path) -> int:
    try:
        runtime = build_runtime(config, secrets, config_path=config_path)
    except Exception as exc:  # noqa: BLE001 - e.g. ImportError for a missing package; class name / code only
        log.error("agent_not_started code=%s", error_code(exc))
        return 2
    log.info("agent_started client=%s bucket=%s pm=%s/%s pm_login=%s ehr=%s window=%s-%s version=%s release=%s",
             config.client, config.bucket, config.pm_server, config.pm_database,
             "windows" if config.pm_windows_auth else "sql", config.ehr_tns_alias, f"{config.window[0]:%H:%M}",
             f"{config.window[1]:%H:%M}", AGENT_VERSION, runtime.ctx.release)
    launch_id = os.environ.get(launcher.LAUNCH_ENV)
    if launch_id:                                   # tells the launcher this start succeeded (no rollback)
        launcher.write_started(config.state_dir, launch_id, runtime.ctx.release or "root")
    log.info("log_file=%s stop_with=4_stop.cmd", config.state_dir / "agent.log")
    status = tray.TrayStatus(AGENT_VERSION)
    icon = tray.start_tray(status, on_open_logs=lambda: os.startfile(config.state_dir),
                           on_stop=stop_file.touch)
    status_file = status_icon.StatusFile(status, config.state_dir / status_icon.STATUS_FILE).start()   # for 8_status_icon.cmd
    try:
        queue = tray.TrackedQueue(SqsQueue(runtime.sqs, config.command_queue_url, config.result_queue_url), status)
        run_forever(queue, Journal(config.state_dir / "journal.jsonl"), runtime.ctx, tray.tracked_registry(REGISTRY, status),
                    stop=lambda: stop_file.exists() or runtime.ctx.restart_requested,
                    background=runtime.ctx.job.step if runtime.ctx.job else lambda: False)
    except Exception as exc:  # noqa: BLE001 - logged by class name only (driver messages can quote data)
        log.error("agent_stopped code=%s", error_code(exc))
        return 1
    finally:
        status_file.close()
        icon.close()
        runtime.close()
    if not runtime.ctx.restart_requested:
        log.info("agent_stopped reason=STOP")
        return 0
    log.info("agent_stopped reason=UPDATE")         # the update_agent result is already sent, journaled and deleted
    if not os.environ.get(launcher.LAUNCH_ENV):
        _spawn_launcher(launcher.install_root(BUNDLE_DIR))
    return launcher.RESTART_EXIT


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="oregon_sync.agent.main", description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)
    for name, help_text in (("check", "test config, secrets, queues, PM, EHR and the work folder"),
                            ("run", "poll the command queue until the STOP file appears"),
                            ("selfcheck", "imports, config, secrets and runtime wiring only (run by update_agent)")):
        sub = commands.add_parser(name, help=help_text)
        sub.add_argument("--config", type=Path, default=Path("agent_config.json"))
        sub.add_argument("--secrets", type=Path, default=cfg.default_secrets_path())
    commands.add_parser("is-running", help="exit 0 while an agent of this user is running, 1 otherwise")
    args = parser.parse_args(argv)
    if args.command == "is-running":
        return _is_running()
    return {"check": _check, "run": _run, "selfcheck": _selfcheck}[args.command](args.config, args.secrets)


if __name__ == "__main__":
    sys.exit(main())
