"""preflight.py - READ-ONLY readiness check for the EHR extract worker on ONA0067. Changes nothing, installs nothing.

Proves each link the outbound worker needs, so it can be shown to the client before anything is built or installed:
  1. Python      version, pip, admin rights (for running as a background service)
  2. Network     DNS + HTTPS (443) to AWS SQS/S3 and pypi, proxy, TLS inspection (a rewritten certificate breaks AWS calls)
  3. AWS APIs    SQS and S3 answer over HTTPS (an "access denied" reply is the expected PASS - it proves the API is reachable)
  4. Packages    boto3 / oracledb have a ready-made build for this Python (nothing is downloaded or installed)
  5. Oracle      tnsping of the EHR alias, sqlplus present
  6. Database    connects with the read-only login and tries a 1-row read of each table we need (Y/N per table)
                 and counts the login's write privileges. Prints NO patient data - only Y/N, counts and codes.

Run on ONA0067 (password is prompted, never on the command line):
    python \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\ehr_bridge\\preflight.py
    python preflight.py --skip-db                 # everything except the database part
    python preflight.py --out \\\\tsclient\\C\\Users\\lovin\\Akhil\\Jobs\\Oregano\\Exports
The report (same text as the screen) is written to %TEMP% or --out. Exit code 1 if any check FAILs.
"""
from __future__ import annotations

import argparse
import ctypes
import datetime
import getpass
import json
import os
import platform
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import urllib.error
import urllib.request
from dataclasses import dataclass

TNS_ALIAS = "cpoemr.world"
DB_USER = "ONASMARTLINKS"
TABLES = ("PERSON", "EXTID", "EXTIDSPACE", "DOCUMENT", "DOCDATA", "DOCTYPES", "USR", "LOCREG", "PROBLEM", "MEDICATE",
          "PRESCRIB", "ALLERGY", "OBS", "OBSHEAD", "ORDERS", "IMMUNIZATION", "APPT", "APPTDEF")
HOSTS = ("sqs.us-east-1.amazonaws.com", "s3.us-east-1.amazonaws.com", "pypi.org", "files.pythonhosted.org")
API_URLS = {"SQS": "https://sqs.us-east-1.amazonaws.com/", "S3": "https://s3.us-east-1.amazonaws.com/"}
PACKAGES = ("boto3", "oracledb")
PUBLIC_CA_HINTS = ("amazon", "digicert", "let's encrypt", "globalsign", "sectigo", "google trust", "starfield", "entrust",
                   "baltimore", "isrg", "usertrust", "comodo", "godaddy")
TIMEOUT = 10

PASS, WARN, FAIL, INFO = "PASS", "WARN", "FAIL", "INFO"


@dataclass
class Result:
    area: str
    check: str
    status: str
    detail: str = ""


# ---------- pure helpers (unit tested) ----------

def is_public_issuer(issuer_org: str) -> bool:
    """True when a TLS certificate issuer looks like a public CA, i.e. no corporate TLS inspection in between."""
    name = (issuer_org or "").lower()
    return any(h in name for h in PUBLIC_CA_HINTS)


def wheel_matches(filename: str, py_tag: str, platform_tag: str = "win_amd64") -> bool:
    """True when a wheel file installs on this interpreter without compiling (pure, abi3 or exact cpXY build)."""
    if not filename.endswith(".whl"):
        return False
    parts = filename[:-4].split("-")
    if len(parts) < 5:
        return False
    py, abi, plat = parts[-3], parts[-2], parts[-1]
    if plat == "any" and ("py3" in py.split(".") or py_tag in py.split(".")):
        return True
    if plat != platform_tag:
        return False
    if py_tag in py.split("."):
        return True
    if abi == "abi3":  # e.g. cp39-abi3 installs on any CPython >= 3.9
        try:
            return int(py.replace("cp3", "")) <= int(py_tag.replace("cp3", ""))
        except ValueError:
            return False
    return False


def scrub(text: str, secret: str) -> str:
    """Remove a secret from tool output before it is printed or saved."""
    return text.replace(secret, "********") if secret else text


def build_db_script(user: str, password: str, alias: str, tables: tuple[str, ...]) -> str:
    """sqlplus stdin script: connect, 1-row read per table (Y/N), count write privileges. Read-only, no patient values."""
    if '"' in password:
        raise ValueError("password contains a double quote; sqlplus cannot take it in a CONNECT line")
    names = ",".join(f"'{t}'" for t in tables)  # fixed constants, not user input
    return f"""WHENEVER SQLERROR EXIT 9
CONNECT {user}/"{password}"@{alias}
WHENEVER SQLERROR CONTINUE
SET PAGESIZE 0 FEEDBACK OFF HEADING OFF LINESIZE 300 TRIMSPOOL ON SERVEROUTPUT ON
SELECT 'SESSION|' || USER || '|' || SYS_CONTEXT('USERENV', 'DB_NAME') FROM DUAL;
DECLARE n NUMBER;
BEGIN
  FOR t IN (SELECT COLUMN_VALUE tbl FROM TABLE(sys.odcivarchar2list({names}))) LOOP
    BEGIN
      EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM ML.' || t.tbl || ' WHERE ROWNUM <= 1' INTO n;
      DBMS_OUTPUT.PUT_LINE('TABLE|' || t.tbl || '|Y|');
    EXCEPTION WHEN OTHERS THEN
      DBMS_OUTPUT.PUT_LINE('TABLE|' || t.tbl || '|N|ORA' || SQLCODE);
    END;
  END LOOP;
END;
/
SELECT 'WRITEPRIVS|' || COUNT(*) FROM USER_TAB_PRIVS WHERE PRIVILEGE IN ('INSERT', 'UPDATE', 'DELETE', 'ALTER');
SELECT 'ANYPRIVS|' || COUNT(*) FROM SESSION_PRIVS
 WHERE PRIVILEGE LIKE '%ANY%' AND PRIVILEGE NOT LIKE 'SELECT%' AND PRIVILEGE NOT LIKE 'READ%';
EXIT
"""


def parse_db_output(text: str) -> list[Result]:
    """Turn the tagged sqlplus lines into results. Untagged lines (banners, blanks) are ignored."""
    out: list[Result] = []
    for line in text.splitlines():
        f = line.strip().split("|")
        if f[0] == "SESSION" and len(f) >= 3:
            out.append(Result("Database", "connected", PASS, f"user {f[1]}, database {f[2]}"))
        elif f[0] == "TABLE" and len(f) >= 3:
            ok = f[2] == "Y"
            out.append(Result("Database", f"read ML.{f[1]}", PASS if ok else FAIL,
                              "" if ok else f"not granted ({f[3] if len(f) > 3 else ''}) - add to the SELECT grant request"))
        elif f[0] == "WRITEPRIVS" and len(f) >= 2:
            n = int(f[1]) if f[1].isdigit() else -1
            out.append(Result("Database", "login has no write grants", PASS if n == 0 else WARN, f"{n} write grant(s)"))
        elif f[0] == "ANYPRIVS" and len(f) >= 2:
            n = int(f[1]) if f[1].isdigit() else -1
            out.append(Result("Database", "login has no system-wide change rights", PASS if n == 0 else WARN,
                              f"{n} '... ANY' privilege(s)"))
    return out


# ---------- checks (talk to the machine / network) ----------

def check_python() -> list[Result]:
    res = [Result("Python", "version", INFO, f"{platform.python_version()} at {sys.executable}")]
    pip = subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True, text=True, timeout=60)
    res.append(Result("Python", "pip available", PASS if pip.returncode == 0 else WARN,
                      pip.stdout.strip().split(" from ")[0] if pip.returncode == 0 else "pip not usable"))
    try:
        admin = bool(ctypes.windll.shell32.IsUserAnAdmin())
    except (AttributeError, OSError):
        admin = False
    res.append(Result("Python", "admin rights (service install)", INFO,
                      "yes" if admin else "no - the client's IT installs the background service"))
    proxies = urllib.request.getproxies()
    res.append(Result("Network", "proxy settings", INFO, json.dumps(proxies) if proxies else "none (direct)"))
    return res


def check_host(host: str) -> list[Result]:
    try:
        ip = socket.gethostbyname(host)
    except OSError as e:
        return [Result("Network", f"{host} DNS", FAIL, str(e))]
    try:
        ctx = ssl.create_default_context()
        with socket.create_connection((host, 443), timeout=TIMEOUT) as raw, ctx.wrap_socket(raw, server_hostname=host) as s:
            issuer = dict(x[0] for x in s.getpeercert().get("issuer", ()))
    except ssl.SSLCertVerificationError as e:
        return [Result("Network", f"{host}:443", WARN, f"reachable, certificate not trusted ({e.verify_message}) - TLS inspection?")]
    except OSError as e:
        return [Result("Network", f"{host}:443", FAIL, f"{ip}: {e}")]
    org = issuer.get("organizationName", issuer.get("commonName", "?"))
    if is_public_issuer(org):
        return [Result("Network", f"{host}:443", PASS, f"{ip}, certificate by {org}")]
    return [Result("Network", f"{host}:443", WARN,
                   f"{ip}, certificate by '{org}' - looks like TLS inspection; worker must use the client's CA bundle "
                   "or they exclude this host")]


def check_api(name: str, url: str) -> Result:
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=TIMEOUT) as r:
            return Result("AWS API", f"{name} answers", PASS, f"HTTP {r.status}")
    except urllib.error.HTTPError as e:  # 400/403 without credentials = the API itself replied
        return Result("AWS API", f"{name} answers", PASS if e.code < 500 else WARN, f"HTTP {e.code} (expected without a key)")
    except (urllib.error.URLError, OSError) as e:
        return Result("AWS API", f"{name} answers", FAIL, str(getattr(e, "reason", e)))


def check_package(pkg: str) -> Result:
    py_tag = f"cp{sys.version_info.major}{sys.version_info.minor}"
    try:
        with urllib.request.urlopen(f"https://pypi.org/pypi/{pkg}/json", timeout=TIMEOUT) as r:
            data = json.load(r)
    except (urllib.error.URLError, OSError, ValueError) as e:
        return Result("Packages", pkg, WARN, f"pypi not readable ({getattr(e, 'reason', e)}) - fallback: copy files / stdlib")
    version = data["info"]["version"]
    if any(wheel_matches(f["filename"], py_tag) for f in data.get("urls", [])):
        return Result("Packages", pkg, PASS, f"{version} has a ready build for {py_tag} win_amd64")
    return Result("Packages", pkg, WARN, f"{version} has no ready build for {py_tag} - fallback: sqlplus / stdlib client")


def check_oracle_tools() -> list[Result]:
    res = []
    for tool in ("sqlplus", "tnsping"):
        path = shutil.which(tool)
        res.append(Result("Oracle", f"{tool} present", PASS if path else FAIL, path or "not on PATH"))
    if shutil.which("tnsping"):
        p = subprocess.run(["tnsping", TNS_ALIAS], capture_output=True, text=True, timeout=60)
        ok = p.returncode == 0 and "OK" in p.stdout
        res.append(Result("Oracle", f"tnsping {TNS_ALIAS}", PASS if ok else FAIL, p.stdout.strip().splitlines()[-1] if p.stdout else ""))
    return res


def check_database(user: str) -> list[Result]:
    if not shutil.which("sqlplus"):
        return [Result("Database", "connect", FAIL, "sqlplus not found")]
    password = getpass.getpass(f"Read-only password for {user}@{TNS_ALIAS} (not shown, not saved): ")
    try:
        script = build_db_script(user, password, TNS_ALIAS, TABLES)
    except ValueError as e:
        return [Result("Database", "connect", FAIL, str(e))]
    p = subprocess.run(["sqlplus", "-S", "-L", "/nolog"], input=script, capture_output=True, text=True, timeout=300)
    out = scrub(p.stdout + p.stderr, password)
    results = parse_db_output(out)
    if not results:
        err = next((ln.strip() for ln in out.splitlines() if ln.strip().startswith(("ORA-", "SP2-"))), f"exit {p.returncode}")
        return [Result("Database", "connect", FAIL, err)]
    return results


# ---------- report ----------

def render(results: list[Result]) -> str:
    lines = [f"ONA0067 worker preflight  {datetime.datetime.now():%Y-%m-%d %H:%M}  host {socket.gethostname()}", ""]
    area = None
    for r in results:
        if r.area != area:
            lines.append(f"== {r.area}")
            area = r.area
        lines.append(f"  [{r.status}] {r.check:<42} {r.detail}")
    counts = {s: sum(r.status == s for r in results) for s in (PASS, WARN, FAIL)}
    lines += ["", f"Summary: {counts[PASS]} pass, {counts[WARN]} warn, {counts[FAIL]} fail"]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Read-only readiness check for the EHR extract worker.")
    ap.add_argument("--skip-db", action="store_true", help="skip the database part (no password prompt)")
    ap.add_argument("--user", default=DB_USER, help=f"read-only database login (default {DB_USER})")
    ap.add_argument("--out", default=tempfile.gettempdir(), help="folder for the report file")
    args = ap.parse_args(argv)

    results = check_python()
    for host in HOSTS:
        results += check_host(host)
    results += [check_api(n, u) for n, u in API_URLS.items()]
    results += [check_package(p) for p in PACKAGES]
    results += check_oracle_tools()
    if not args.skip_db:
        results += check_database(args.user)

    report = render(results)
    print("\n" + report)
    path = os.path.join(args.out, f"ona0067_preflight_{datetime.datetime.now():%Y%m%d_%H%M%S}.txt")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(report + "\n")
        print(f"\nReport saved: {path}  (no patient data - safe to share)")
    except OSError as e:
        print(f"\nReport not saved ({e}); copy the text above.")
    return 1 if any(r.status == FAIL for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
