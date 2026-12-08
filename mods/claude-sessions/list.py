"""List Claude desktop/CLI sessions as JSON for the claude-sessions mod.

This is the POSIX counterpart of list.ps1.  It deliberately keeps the same
JSON shape so the JavaScript panel does not need platform-specific behavior.
"""

import glob
import json
import os
import re
import subprocess
import sys


HOME = os.path.expanduser("~")


def data_store():
    if os.environ.get("HERDR_SESSIONS_DIR"):
        return os.environ["HERDR_SESSIONS_DIR"]
    if sys.platform == "darwin":
        return os.path.join(HOME, "Library", "Caches", "herdr-sessions")
    return os.path.join(os.environ.get("XDG_DATA_HOME", os.path.join(HOME, ".local", "share")), "herdr-sessions")


STORE = data_store()
CACHE_FILE = os.path.join(STORE, "claude-cache.json")
ASSIGNMENT = r"^\s*(?:export\s+)?{name}\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s#;&]+))"


def read_json(path, default=None):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError, TypeError):
        return default


def assignment(path, name):
    """Read one literal shell/cmd assignment without executing the wrapper."""
    try:
        if os.path.getsize(path) > 256_000:
            return None
        with open(path, encoding="utf-8", errors="replace") as f:
            text = f.read()
    except OSError:
        return None
    match = re.search(ASSIGNMENT.format(name=re.escape(name)), text, re.M | re.I)
    if not match:
        # Windows .cmd commonly uses: set "NAME=value"
        match = re.search(r'^\s*@?(?:set\s+)?"?' + re.escape(name) + r"=([^\"\r\n]+)", text, re.M | re.I)
    if not match:
        return None
    raw = next((value for value in match.groups() if value is not None), "").strip()
    raw = raw.replace("%USERPROFILE%", HOME).replace("%HOME%", HOME)
    return os.path.normpath(os.path.expanduser(os.path.expandvars(raw))) if raw else None


def wrappers(prefix, variable):
    """Executable wrappers which actually select an account directory.

    Symlinks are followed: a link to a shell wrapper is useful, while links to
    the real binary and helper programs are skipped because they have no
    matching assignment.
    """
    pattern = os.path.join(HOME, ".local", "bin", prefix + ("*.cmd" if os.name == "nt" else "*"))
    found = []
    for path in sorted(glob.glob(pattern)):
        if os.name != "nt" and not os.access(path, os.X_OK):
            continue
        folder = assignment(path, variable)
        if not folder or not os.path.isdir(folder):
            continue
        name = os.path.basename(path)
        if name.lower().endswith(".cmd"):
            name = name[:-4]
        found.append((name, folder))
    return found


def roots():
    if sys.platform == "darwin":
        candidates = [os.path.join(HOME, "Library", "Application Support", "Claude", "claude-code-sessions")]
    else:
        candidates = [
            os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.join(HOME, ".config")), "Claude", "claude-code-sessions"),
            os.path.join(os.environ.get("XDG_CONFIG_HOME", os.path.join(HOME, ".config")), "claude", "claude-code-sessions"),
        ]
    return [path for path in candidates if os.path.isdir(path)]


def session_files(root):
    return glob.glob(os.path.join(root, "*", "*", "local_*.json"))


def cached_sessions(session_roots):
    old = read_json(CACHE_FILE, {}) or {}
    fresh = {}
    for root in session_roots:
        for path in session_files(root):
            try:
                stat = os.stat(path)
            except OSError:
                continue
            stamp = f"{stat.st_mtime_ns}-{stat.st_size}"
            hit = old.get(path)
            if isinstance(hit, dict) and hit.get("stamp") == stamp:
                fresh[path] = hit
                continue
            obj = read_json(path)
            if not isinstance(obj, dict):
                continue
            fresh[path] = {
                "stamp": stamp,
                "id": obj.get("sessionId"),
                "cli": obj.get("cliSessionId"),
                "title": obj.get("title"),
                "cwd": obj.get("cwd"),
                "last": obj.get("lastActivityAt"),
                "created": obj.get("createdAt"),
                "archived": bool(obj.get("isArchived")),
                "turns": obj.get("completedTurns"),
                "model": obj.get("model"),
                "effort": obj.get("effort"),
                "perm": obj.get("permissionMode"),
            }
    if fresh != old:
        os.makedirs(STORE, exist_ok=True)
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump(fresh, f, ensure_ascii=False)
    return fresh


def configs():
    """Every account's Claude folder: ~/.claude and each wrapper's CLAUDE_CONFIG_DIR."""
    out = [os.path.join(HOME, ".claude")] + [folder for _, folder in wrappers("claude", "CLAUDE_CONFIG_DIR")]
    seen, unique = set(), []
    for c in out:
        key = os.path.normcase(os.path.realpath(c))
        if key not in seen:
            seen.add(key)
            unique.append(c)
    return unique


FACTS_FILE = os.path.join(STORE, "transcripts.json")


def facts_of(path, cache, fresh):
    """The end of a transcript, as list.ps1 reads it: when Claude last answered (asst, ms), when someone last wrote
    to it (conv: the last prompt or answer) and the folder of its last record that names one (cwd). Records are
    parsed, not just searched. Reads 4 MB from the end, then 32, then 128 when no answer is in there. Cached by
    size and write time."""
    try:
        st = os.stat(path)
    except OSError:
        return None
    stamp = f"{st.st_mtime_ns}-{st.st_size}"
    hit = cache.get(path)
    if isinstance(hit, dict) and hit.get("stamp") == stamp:
        fresh[path] = hit
        return hit
    asst = conv = 0
    cwd = None
    for span in (4 << 20, 32 << 20, 128 << 20):
        start = max(0, st.st_size - span)
        try:
            with open(path, "rb") as f:
                f.seek(start)
                lines = f.read().decode("utf-8", "replace").split("\n")
        except OSError:
            return None
        for line in reversed(lines[1:] if start else lines):  # a cut first line is skipped
            if '"cwd":"' not in line and '"type":"assistant"' not in line and '"type":"user"' not in line:
                continue
            try:
                r = json.loads(line)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            if not cwd and r.get("cwd"):
                cwd = str(r["cwd"])
            kind = r.get("type")
            said = kind == "assistant"
            if kind == "user" and not r.get("isMeta"):
                c = (r.get("message") or {}).get("content") if isinstance(r.get("message"), dict) else None
                said = not (isinstance(c, list) and any(isinstance(x, dict) and x.get("type") == "tool_result" for x in c))
            if said:
                at = ms(r.get("timestamp"))
                conv = conv or at
                if kind == "assistant" and not asst:
                    asst = at
            if asst and cwd:
                break
        if asst or start == 0:
            break
    fresh[path] = {"stamp": stamp, "asst": asst, "conv": conv, "cwd": cwd}
    return fresh[path]


def ms(iso):
    from datetime import datetime
    try:
        return int(datetime.fromisoformat(str(iso).replace("Z", "+00:00")).timestamp() * 1000)
    except (TypeError, ValueError):
        return 0


class Transcripts:
    """Transcripts the CLI can resume, in every account's folder. One session can have several copies (folders
    copied between accounts); the copy to open has the latest answer, then is the biggest, then has its folder
    still there. A session's last activity is that answer, not the file's write time."""

    def __init__(self):
        self.copies = {}
        for c in configs():
            for path in glob.glob(os.path.join(c, "projects", "*", "*.jsonl")):
                self.copies.setdefault(os.path.splitext(os.path.basename(path))[0], []).append(path)
        self.cache = read_json(FACTS_FILE, {}) or {}
        self.fresh = {}

    def find(self, sid):
        """{path, last, cwd} of the copy to open, or None."""
        best, best_key = None, None
        for path in self.copies.get(sid, []):
            f = facts_of(path, self.cache, self.fresh)
            if not f:
                continue
            try:
                size = os.path.getsize(path)
            except OSError:
                size = 0
            key = (f["asst"] or 0, size, bool(f["cwd"]) and os.path.isdir(f["cwd"]))
            if best_key is None or key > best_key:
                best, best_key = {"path": path, "last": f["asst"] or f["conv"], "cwd": f["cwd"]}, key
        return best

    def save(self):
        if self.fresh != self.cache:
            os.makedirs(STORE, exist_ok=True)
            with open(FACTS_FILE, "w", encoding="utf-8") as f:
                json.dump(self.fresh, f, ensure_ascii=False)


def running_desktop_sessions():
    """CLI session ids currently hosted by the Claude desktop app."""
    try:
        proc = subprocess.run(["ps", "-axo", "command="], capture_output=True, text=True, encoding="utf-8", timeout=8)
    except (OSError, subprocess.SubprocessError):
        return set()
    found = set()
    for command in proc.stdout.splitlines():
        if "Claude" not in command and "claude-code-sessions" not in command and "Claude-Data" not in command:
            continue
        match = re.search(r'--resume(?:=|\s+)["\']?([0-9a-fA-F-]{36})', command)
        if match:
            found.add(match.group(1))
    return found


def linked_sessions(items, found):
    known = {item["cli"]: item for item in items}
    links = (read_json(os.path.join(STORE, "links.json"), {}) or {}).get("links", [])
    for link in links:
        claude = link.get("claude") or {}
        sid = claude.get("session")
        if not sid:
            continue
        pair = {"thread": (link.get("codex") or {}).get("thread"), "title": link.get("title")}
        if sid in known:
            known[sid]["link"] = pair
            continue
        t = found.find(sid)
        path = claude.get("path") if os.path.isfile(claude.get("path") or "") else (t or {}).get("path")
        if not path and claude.get("config"):
            hits = glob.glob(os.path.join(claude["config"], "projects", "*", sid + ".jsonl"))
            path = hits[0] if hits else None
        if not path:
            continue
        cwd = link.get("cwd")
        item = {
            "id": None, "cli": sid, "title": link.get("title"), "cwd": cwd,
            "last": t["last"] if t and t["path"] == path and t["last"] else int(os.path.getmtime(path) * 1000),
            "created": link.get("created"),
            "archived": False, "turns": None, "model": None, "effort": None, "perm": None,
            "path": path, "resumable": True, "folder": bool(cwd) and os.path.isdir(cwd),
            "desktop": False, "origin": "herdr", "link": pair,
        }
        items.append(item)
        known[sid] = item


def derived_sessions(items):
    """Sessions forked in Herdr tabs from the ones above, and CLI sessions made outside Herdr and reopened in a
    tab: herdr-sessions/list.py finds them and writes derived.json. Sessions started new in Herdr stay in the Herdr
    sessions panel."""
    known = {item["cli"] for item in items}
    for r in (read_json(os.path.join(STORE, "derived.json"), {}) or {}).get("derived") or []:
        sid = str(r.get("id") or "")
        if r.get("kind") != "claude" or not sid or sid in known or not os.path.isfile(r.get("path") or ""):
            continue
        cwd = r.get("cwd")
        items.append({
            "id": None, "cli": sid, "title": r.get("title"), "cwd": cwd, "last": r.get("last"),
            "created": r.get("first_seen"), "archived": False, "turns": None, "model": None, "effort": None,
            "perm": r.get("perm"), "path": r["path"], "resumable": True, "folder": bool(cwd) and os.path.isdir(cwd),
            "desktop": False, "origin": "derived", "how": r.get("how"), "parent": r.get("parent_title"),
            "account": r.get("account"), "terminal": r.get("terminal"), "current": bool(r.get("current")),
        })
        known.add(sid)


def email(path):
    obj = read_json(path, {}) or {}
    value = (obj.get("oauthAccount") or {}).get("emailAddress")
    return value if isinstance(value, str) else None


def model(folder):
    value = (read_json(os.path.join(folder, "settings.json"), {}) or {}).get("model")
    return value if isinstance(value, str) else ""


def accounts():
    main_folder = os.path.join(HOME, ".claude")
    out = [{"name": "claude", "cmd": "claude", "main": True, "email": email(os.path.join(HOME, ".claude.json")),
            "config": main_folder, "model": model(main_folder)}]
    seen = {os.path.normcase(os.path.realpath(main_folder))}
    for name, folder in wrappers("claude", "CLAUDE_CONFIG_DIR"):
        key = os.path.normcase(os.path.realpath(folder))
        if key in seen:
            continue
        seen.add(key)
        out.append({"name": name, "cmd": name, "main": False, "email": email(os.path.join(folder, ".claude.json")),
                    "config": folder, "model": model(folder)})
    return out


def main():
    session_roots = roots()
    fresh = cached_sessions(session_roots)
    found = Transcripts()
    desktop = running_desktop_sessions()
    items = []
    for session in fresh.values():
        if not session.get("cli"):
            continue
        item = {key: session.get(key) for key in ("id", "cli", "title", "cwd", "last", "created", "archived", "turns", "model", "effort", "perm")}
        t = found.find(session["cli"])
        item["path"] = t and t["path"]
        # carried on in a Herdr tab after the app last saw it
        if t and (t["last"] or 0) > (item.get("last") or 0):
            item["last"] = t["last"]
        item["resumable"] = item["path"] is not None
        item["folder"] = bool(session.get("cwd")) and os.path.isdir(session["cwd"])
        item["desktop"] = session["cli"] in desktop
        item["origin"] = "desktop"
        items.append(item)
    linked_sessions(items, found)
    derived_sessions(items)
    found.save()
    items.sort(key=lambda item: item.get("last") or 0, reverse=True)
    result = {"roots": session_roots, "accounts": accounts(), "sessions": items}
    text = json.dumps(result, ensure_ascii=False)
    os.makedirs(STORE, exist_ok=True)
    with open(os.path.join(STORE, "claude-list.json"), "w", encoding="utf-8") as f:
        f.write(text)
    sys.stdout.write(text)


if __name__ == "__main__":
    main()
