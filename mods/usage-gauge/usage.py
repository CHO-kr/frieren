# Reads plan usage (5-hour and weekly windows) for every Claude and Codex account on this PC and
# prints it as JSON for the usage-gauge mod.
#   Claude: the endpoint Claude Code's /usage reads, with each account's own login. The token is
#           sent only to Anthropic and never printed or stored; it is never refreshed here.
#   Codex:  each account's app-server (account/rateLimits/read), as the Codex app asks it.
# A failed read keeps the last good numbers, marked stale.
#   python usage.py --accounts   lists the logins and the codex program it finds, reading nothing online.
import base64
import concurrent.futures
import datetime
import glob
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

HOME = os.path.expanduser("~")


def data_store():
    """Where the sessions mods keep their files: %LOCALAPPDATA%, ~/Library/Caches or $XDG_DATA_HOME."""
    if os.environ.get("HERDR_SESSIONS_DIR"):
        return os.environ["HERDR_SESSIONS_DIR"]
    if os.name == "nt":
        return os.path.join(os.environ.get("LOCALAPPDATA", HOME), "herdr-sessions")
    if sys.platform == "darwin":
        return os.path.join(HOME, "Library", "Caches", "herdr-sessions")
    return os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(HOME, ".local", "share")), "herdr-sessions")


CACHE = os.path.join(data_store(), "usage.json")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
previous = {}
now = 0


def ms(value):
    """Epoch milliseconds from an ISO time or epoch seconds."""
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return int(value * 1000 if value < 10**12 else value)
    return int(datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp() * 1000)


def read_json(path):
    with open(path, encoding="utf-8") as f:
        return json.load(f)


class Accounts:
    """Account names and folders, each folder once. A folder that turns up again later (a wrapper and the
    ~/.claude-* scan both find ~/.claude-2) keeps its first name."""

    def __init__(self):
        self.found, self.folders, self.names = [], set(), set()

    def add(self, name, folder, *rest):
        key = os.path.normcase(os.path.abspath(folder))
        if key not in self.folders and name not in self.names:
            self.folders.add(key)
            self.names.add(name)
            self.found.append((name, folder, *rest))


def extra_folders(prefix, login):
    """~/.<prefix>-<name> folders that hold a login file, as (name, folder): ~/.claude-work → claude-work."""
    try:
        names = sorted(os.listdir(HOME))
    except OSError:
        return []
    return [(n[1:], os.path.join(HOME, n)) for n in names
            if n.lower().startswith((f".{prefix}-", f".{prefix}_")) and os.path.isfile(os.path.join(HOME, n, login))]


def wrappers(prefix, variable):
    """The account wrappers in ~/.local/bin as (name, folder): claude2.cmd / codex-work.cmd on Windows, executable
    shell scripts (claude2, codex-work) elsewhere, each setting `variable` (CLAUDE_CONFIG_DIR or CODEX_HOME)."""
    pattern = os.path.join(HOME, ".local", "bin", prefix + ("*.cmd" if os.name == "nt" else "*"))
    found = []
    for wrapper in sorted(glob.glob(pattern)):
        if os.name != "nt" and not os.access(wrapper, os.X_OK):
            continue
        try:
            if os.path.getsize(wrapper) > 256_000:
                continue
            with open(wrapper, encoding="utf-8", errors="replace") as f:
                text = f.read()
        except OSError:
            continue
        m = re.search(r'^\s*(?:export\s+)?' + re.escape(variable) + r'\s*=\s*(?:"([^"]*)"|\'([^\']*)\'|([^\s#;&]+))', text, re.M | re.I)
        if not m:
            m = re.search(re.escape(variable) + r'=([^"\r\n]+)', text)
        if not m:
            continue
        raw = next((v for v in m.groups() if v is not None), "").strip()
        raw = raw.replace("%USERPROFILE%", HOME).replace("%HOME%", HOME).replace("${HOME}", HOME)
        found.append((re.sub(r"\.cmd$", "", os.path.basename(wrapper), flags=re.I),
                      os.path.normpath(os.path.expanduser(os.path.expandvars(raw)))))
    return found


def has_wrapper(name):
    """Whether ~/.local/bin has this account's own command (claude2.cmd on Windows, claude2 elsewhere)."""
    return os.path.isfile(os.path.join(HOME, ".local", "bin", name + (".cmd" if os.name == "nt" else "")))


def claude_signed_in(folder):
    """A login file, or on macOS a config folder (Claude Code keeps the login in the Keychain there)."""
    return os.path.isfile(os.path.join(folder, ".credentials.json")) or (
        sys.platform == "darwin" and os.path.isfile(os.path.join(folder, ".claude.json")))


def claude_accounts():
    """Each Claude Code login as (name, config folder, profile file): ~/.claude, each ~/.local/bin/claude* wrapper's
    CLAUDE_CONFIG_DIR (claude2 → ~/.claude-2), and any other ~/.claude-<name> folder. ~/.claude and the
    ~/.claude-<name> folders count once they hold a login; a wrapper's folder always counts (its chip then asks
    for a login)."""
    found = Accounts()
    default = os.path.join(HOME, ".claude")
    if claude_signed_in(default) or (sys.platform == "darwin" and os.path.isfile(os.path.join(HOME, ".claude.json"))):
        found.add("claude", default, os.path.join(HOME, ".claude.json"))
    for name, folder in wrappers("claude", "CLAUDE_CONFIG_DIR"):
        found.add(name, folder, os.path.join(folder, ".claude.json"))
    for name, folder in extra_folders("claude", ".claude.json" if sys.platform == "darwin" else ".credentials.json"):
        found.add(name, folder, os.path.join(folder, ".claude.json"))
    return found.found


def claude_oauth(name, folder):
    """OAuth record from the portable file or the account's macOS Keychain item."""
    try:
        return read_json(os.path.join(folder, ".credentials.json"))["claudeAiOauth"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    if sys.platform != "darwin":
        raise RuntimeError("Claude credentials were not found.")
    plain = "Claude Code-credentials"
    services = [plain] if name == "claude" else [plain + "-" + hashlib.sha256(folder.encode()).hexdigest()[:8], plain]
    for service in services:
        try:
            result = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL, text=True, encoding="utf-8", timeout=10)
            if result.returncode == 0:
                return json.loads(result.stdout)["claudeAiOauth"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            pass
    # Never include keychain output or credential content in this error.
    raise RuntimeError("Claude credentials were not found in the config directory or macOS Keychain.")


class Wait(RuntimeError):
    """The server asked to come back later (429 with Retry-After)."""

    def __init__(self, message, seconds):
        super().__init__(message)
        self.seconds = seconds


class LoggedOut(RuntimeError):
    """No login, or an expired one: the chip says "login" instead of showing old numbers."""


def claude_login(name, token, recorded):
    """Which account a login really is (the profile record can lag behind a /login elsewhere).
    Asked once per token, not every reading."""
    fp = hashlib.sha256(token.encode()).hexdigest()[:16]
    last = previous.get(("claude", name)) or {}
    login = last.get("login") if last.get("token_fp") == fp else None
    if not login:
        try:
            req = urllib.request.Request("https://api.anthropic.com/api/oauth/profile",
                                         headers={"Authorization": "Bearer " + token, "anthropic-beta": "oauth-2025-04-20"})
            with urllib.request.urlopen(req, timeout=15) as r:
                login = (json.load(r).get("account") or {}).get("email")
        except (urllib.error.URLError, ValueError):
            pass
    warning = f"Actually logged in as {login} (the profile says {recorded})." if login and recorded and login != recorded else None
    return {"token_fp": fp, "login": login, "warning": warning}


def claude_usage(name, folder, profile):
    out = {"agent": "claude", "name": name, "email": None}
    try:
        out["email"] = read_json(profile).get("oauthAccount", {}).get("emailAddress")
    except (OSError, ValueError):
        pass
    try:
        oauth = claude_oauth(name, folder)
    except RuntimeError:
        raise LoggedOut(f"Not logged in. Run `{name}` in a terminal and log in once.")
    out.update(claude_login(name, oauth["accessToken"], out["email"]))
    req = urllib.request.Request("https://api.anthropic.com/api/oauth/usage",
                                 headers={"Authorization": "Bearer " + oauth["accessToken"], "anthropic-beta": "oauth-2025-04-20"})
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            data = json.load(r)
    except urllib.error.HTTPError as e:
        if e.code == 429:
            # Claude Code's own sessions read this endpoint too; asking again before the
            # server's Retry-After only keeps the account limited longer.
            seconds = int(e.headers.get("retry-after") or 600)
            raise Wait(f"Usage reads for this account are rate-limited. Reading again in {round(seconds / 60)} min.", seconds)
        if e.code == 401:
            raise LoggedOut("Login expired. Open Claude Code once with this account to renew it.")
        raise RuntimeError(f"HTTP {e.code}")
    # minutes: the window's length, for the pace tick (how much of its time has gone).
    windows = [("5h", data.get("five_hour"), 5 * 60), ("weekly", data.get("seven_day"), 7 * 24 * 60)]
    out["windows"] = [{"label": label, "used": round(w["utilization"]), "resets": ms(w.get("resets_at")), "minutes": minutes}
                      for label, w, minutes in windows if w and w.get("utilization") is not None]
    return out


def span(minutes):
    """A window's name from its length: Codex plans differ (5 hours and a week, or a week, or 30 days)."""
    if not minutes:
        return "limit"
    if minutes <= 6 * 60:
        return f"{round(minutes / 60)}h"
    if minutes <= 8 * 24 * 60:
        return "weekly"
    return f"{round(minutes / 1440)}d"


def codex_program():
    """The codex program to start an app-server with: the Codex app's own copy, else the Codex CLI on PATH.
    npm's codex.cmd starts node, which starts a codex.exe inside the package; that codex.exe is used when it's
    there, so stopping it ends the app-server."""
    if os.name == "nt":
        exes = sorted(glob.glob(os.path.expandvars(r"%LOCALAPPDATA%\OpenAI\Codex\bin\*\codex.exe")), key=os.path.getmtime, reverse=True)
        if exes:
            return exes[0]
    found = shutil.which("codex")
    if found and found.lower().endswith((".cmd", ".bat")):
        package = os.path.join(os.path.dirname(found), "node_modules", "@openai", "codex")
        inner = sorted(glob.glob(os.path.join(package, "**", "codex.exe"), recursive=True), key=os.path.getmtime, reverse=True)
        if inner:
            return inner[0]
    if found and not found.lower().endswith(".ps1"):
        return found
    raise RuntimeError("Codex not found. Install the Codex app, or the Codex CLI (npm install -g @openai/codex).")


def codex_accounts():
    """Each Codex login as (name, CODEX_HOME): ~/.codex (or $CODEX_HOME), each ~/.local/share/codex-accounts/<name>
    with its ~/.local/bin/<name>.cmd, each other ~/.local/bin/codex* wrapper's CODEX_HOME, and any other ~/.codex-<name> folder. ~/.codex and the ~/.codex-<name>
    folders count once they hold a login (auth.json); a wrapper's folder always counts."""
    found = Accounts()
    default = os.environ.get("CODEX_HOME") or os.path.join(HOME, ".codex")
    if os.path.isfile(os.path.join(default, "auth.json")):
        found.add("codex", default)
    others = os.path.join(HOME, ".local", "share", "codex-accounts")
    for name in sorted(os.listdir(others)) if os.path.isdir(others) else []:
        if has_wrapper(name):
            found.add(name, os.path.join(others, name))
    for name, folder in wrappers("codex", "CODEX_HOME"):
        found.add(name, folder)
    for name, folder in extra_folders("codex", "auth.json"):
        found.add(name, folder)
    return found.found


def app_server(home):
    """A Codex app-server for this account's CODEX_HOME, answering JSON lines on stdin/stdout."""
    program = codex_program()
    return subprocess.Popen([program, "app-server", "--listen", "stdio://"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, encoding="utf-8", env={**os.environ, "CODEX_HOME": home},
                            creationflags=NO_WINDOW)


def stop(proc):
    """Ends an app-server. Started through a .cmd, the codex.exe under it goes too."""
    if proc.poll() is not None:
        return
    if os.name == "nt" and str(proc.args[0]).lower().endswith((".cmd", ".bat")):
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True, creationflags=NO_WINDOW)
    else:
        proc.kill()


def codex_usage(name, home):
    out = {"agent": "codex", "name": name, "email": None}
    try:
        token = read_json(os.path.join(home, "auth.json"))["tokens"]["id_token"].split(".")[1]
        out["email"] = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))).get("email")
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    proc = app_server(home)
    watchdog = threading.Timer(40, stop, [proc])
    watchdog.daemon = True
    watchdog.start()

    def send(msg):
        proc.stdin.write(json.dumps(msg) + "\n")
        proc.stdin.flush()

    def answer(want):
        for line in proc.stdout:
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if msg.get("id") == want:
                if "error" in msg:
                    raise RuntimeError(msg["error"].get("message", "app-server error"))
                return msg["result"]
        raise RuntimeError("app-server didn't answer.")

    try:
        send({"id": 1, "method": "initialize", "params": {"clientInfo": {"name": "herdr-usage", "version": "0.1"}}})
        answer(1)
        send({"method": "initialized"})
        send({"id": 2, "method": "account/rateLimits/read"})
        result = answer(2)
        limits = result["rateLimits"]
    finally:
        watchdog.cancel()
        stop(proc)
    found = [w for w in (limits.get("primary"), limits.get("secondary")) if w]
    found.sort(key=lambda w: w.get("windowDurationMins") or 0)
    out["plan"] = limits.get("planType")
    # Credits left, and the free "Full reset" passes that clear the limit at once.
    credits = limits.get("credits") or {}
    try:
        balance = float(credits.get("balance")) if credits.get("balance") is not None else None
    except ValueError:
        balance = None
    out["credits"] = {"balance": balance, "unlimited": bool(credits.get("unlimited")), "has": bool(credits.get("hasCredits"))}
    passes = [c for c in ((result.get("rateLimitResetCredits") or {}).get("credits") or []) if c.get("status") == "available"]
    out["resets"] = {"count": (result.get("rateLimitResetCredits") or {}).get("availableCount", len(passes)),
                     "expires": min((ms(c["expiresAt"]) for c in passes if c.get("expiresAt")), default=None)}
    out["windows"] = [{"label": span(w.get("windowDurationMins")), "used": w.get("usedPercent"), "resets": ms(w.get("resetsAt")),
                       "minutes": w.get("windowDurationMins")} for w in found]
    return out


def waiting(agent, args):
    """The last row of an account the server told us to leave alone for now. A new Claude login
    is another account (or a fresh token), so it doesn't inherit the wait."""
    row = previous.get((agent, args[0]))
    if not row or (row.get("retry_at") or 0) <= now:
        return None
    if agent == "claude":
        try:
            token = claude_oauth(args[0], args[1])["accessToken"]
            if hashlib.sha256(token.encode()).hexdigest()[:16] != row.get("token_fp"):
                return None
        except (OSError, ValueError, KeyError, RuntimeError):
            pass
    return row


def claude_login_hint(name, folder, email):
    """How to sign this Claude folder in again as `email`: its own command (claude, or a claude2.cmd wrapper), else
    claude with its CLAUDE_CONFIG_DIR."""
    login = f"auth login --email {email}"
    if name == "claude" or has_wrapper(name):
        return f"To fix: run `{name} {login}` in a terminal (older Claude Code: start `{name}`, type /login) and sign in as {email}."
    return f"To fix: set CLAUDE_CONFIG_DIR={folder}, run `claude {login}` and sign in as {email}."


def same_logins(accounts, folders):
    """A Claude folder signed in to another listed account while its profile names a different one (a /login that
    picked the browser's current claude.ai account): its numbers are that account's, so it shows "login" with how to
    sign it in again, not a copy of the other chip (2026-12-06: ~/.claude held claude3's login and showed its 4%)."""
    claude = [a for a in accounts if a.get("agent") == "claude"]
    for a in claude:
        login, recorded = a.get("login"), a.get("email")
        if not login or not recorded or login == recorded:
            continue
        other = next((b for b in claude if b is not a and (b.get("login") or b.get("email")) == login
                      and (b.get("login") or login) == (b.get("email") or login)), None)
        if other:
            a.update(same_as=other["name"], windows=[], login_needed=True,
                     warning=f"Signed in as {login}, the same account as {other['name']}, not {recorded}: its numbers would be "
                             f"{other['name']}'s, so none are shown. {claude_login_hint(a['name'], folders.get(a['name'], ''), recorded)}")


def codex_login_hint(name, home):
    """How to log this Codex account in again: its wrapper (codex2 login), else codex with its CODEX_HOME."""
    if name == "codex" or has_wrapper(name):
        return f"Run `{name} login` in a terminal to log in again."
    return f"Set CODEX_HOME={home} and run `codex login` to log in again."


def show_accounts():
    """--accounts: what a reading would ask, and nothing online."""
    try:
        program = codex_program()
    except RuntimeError as e:
        program = str(e)
    print(json.dumps({"claude": [{"name": n, "folder": f} for n, f, _ in claude_accounts()],
                      "codex": [{"name": n, "folder": f} for n, f in codex_accounts()],
                      "codex_program": program}, ensure_ascii=False, indent=1))


def main():
    global previous, now
    if "--accounts" in sys.argv[1:]:
        return show_accounts()
    try:
        previous = {(a["agent"], a["name"]): a for a in read_json(CACHE)["accounts"]}
    except (OSError, ValueError, KeyError):
        previous = {}
    now = int(time.time() * 1000)

    jobs = [(claude_usage, a) for a in claude_accounts()] + [(codex_usage, a) for a in codex_accounts()]
    accounts = []
    # No login at all gives no jobs (a pool needs at least one worker).
    with concurrent.futures.ThreadPoolExecutor(max_workers=max(1, len(jobs))) as pool:
        futures = [(fn, args, None if waiting("claude" if fn is claude_usage else "codex", args) else pool.submit(fn, *args))
                   for fn, args in jobs]
        for fn, args, future in futures:
            agent = "claude" if fn is claude_usage else "codex"
            if future is None:
                row = dict(waiting(agent, args))
                row["error"] = f"Usage reads for this account are rate-limited. Reading again in {max(1, round((row['retry_at'] - now) / 60000))} min."
                if agent == "claude":
                    # The login check is another endpoint, so it still runs while usage waits.
                    try:
                        token = claude_oauth(args[0], args[1])["accessToken"]
                        row.update(claude_login(args[0], token, row.get("email")))
                    except (OSError, ValueError, KeyError, RuntimeError):
                        pass
                accounts.append(row)
                continue
            try:
                row = future.result()
                row.update(checked=now, stale=False, error=None, retry_at=None, login_needed=None)
            except Exception as e:
                row = dict(previous.get((agent, args[0])) or {"agent": agent, "name": args[0], "windows": []})
                error = str(e) or type(e).__name__
                # Logged out (Codex: no auth.json, app-server says "authentication required";
                # Claude: no .credentials.json, or 401). The chip says so instead of showing the last numbers as if current.
                login_needed = isinstance(e, LoggedOut) or "authentication required" in error
                if login_needed and agent == "codex":
                    error = f"Logged out, so usage can't be read. {codex_login_hint(*args)}"
                row.update(stale=True, error=error, login_needed=login_needed or None,
                           retry_at=now + e.seconds * 1000 if isinstance(e, Wait) else None)
            accounts.append(row)
    same_logins(accounts, {args[0]: args[1] for fn, args in jobs if fn is claude_usage})

    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    with open(CACHE, "w", encoding="utf-8") as f:
        json.dump({"at": now, "accounts": accounts}, f, ensure_ascii=False)
    print(json.dumps({"at": now, "accounts": accounts}, ensure_ascii=False))


if __name__ == "__main__":
    main()
