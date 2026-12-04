# Rebuilds the Herdr sessions panel's registry entries that were lost (once, herdr-made.json came back
# unreadable after the PC went down and was saved empty; list.py now keeps copies in backup\). Run by hand:
#   python -X utf8 recover.py [--since DATE] [--until DATE] [--kind claude|codex] [--root outside] [--dry-run]
# --since: from that day (YYYY-MM-DD; default 30 days ago). --root outside: sessions from before this
# panel was installed, listed as made elsewhere: they join the Claude and Codex panels (derived.json),
# not this one.
# It finds what the registry would have had and writes herdr-made.import.json; the panel's next
# list.py run adds the ones it doesn't have (list.py is the registry's only writer).
#   Claude  interactive CLI sessions (entrypoint "cli") in every account's folder (.claude and each
#           claude*.cmd's), biggest copy of each; not ones a sub-agent task started (`<hc from=...>`)
#           or with no prompt.
#   Codex   threads the Codex TUI made (originator codex-tui) in every account's databases.
# A tab still open with only a shell in it (its terminal was lost) gets its session back when the
# tab's name is the session's title: list.py then lists that session as stopped, and the panel
# resumes it there.
import argparse
import glob
import importlib.util
import json
import os
import re
import sqlite3
import sys
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("herdr_list", os.path.join(HERE, "list.py"))
L = importlib.util.module_from_spec(spec)
spec.loader.exec_module(L)


def first_prompt(path):
    for line in L.head_lines(path):
        if '"type":"user"' not in line:
            continue
        try:
            c = json.loads(line).get("message", {}).get("content")
        except ValueError:
            continue
        text = c if isinstance(c, str) else " ".join(x.get("text", "") for x in c or [] if isinstance(x, dict) and x.get("type") == "text")
        text = " ".join(text.split())
        if text:
            return text
    return None


def transcript_cwd(path):
    for line in L.head_lines(path, 64 << 10):
        m = re.search(r'"cwd":"((?:[^"\\]|\\.)*)"', line)
        if m:
            try:
                return json.loads(f'"{m.group(1)}"')
            except ValueError:
                return None
    return None


def claude_sessions(since, reg):
    # A session with copies in several folders: the biggest (the most conversation; a copy reopened
    # once gets a few new records and is newer without being the real one), then the newest, then the
    # account listed first.
    accounts = L.claude_accounts()
    order = {a["name"]: i for i, a in enumerate(accounts)}
    best = {}
    for a in accounts:
        for p in glob.glob(os.path.join(a["config"], "projects", "*", "*.jsonl")):
            st = os.stat(p)
            if st.st_mtime * 1000 < since:
                continue
            sid = os.path.basename(p)[:-6]
            rank = (st.st_size, int(st.st_mtime), -order.get(a["name"], 9))
            if sid not in best or rank > best[sid][0]:
                best[sid] = (rank, a["name"], p, st)
    out = {}
    for sid, (_, account, path, st) in best.items():
        key = f"claude:{sid}"
        if key in reg:
            continue
        facts = L.claude_facts(path)
        first = first_prompt(path)
        if facts.get("origin") != "cli" or not first or first.startswith("<hc "):
            continue
        out[key] = {"kind": "claude", "account": account, "id": sid, "cwd": transcript_cwd(path), "started": None,
                    "first_seen": facts.get("created") or int(st.st_mtime * 1000), "last_seen": int(st.st_mtime * 1000),
                    "opened_with": account, "path": path, "recovered": L.NOW, "_title": facts.get("title") or facts.get("first") or ""}
    return out


def codex_sessions(since, reg):
    out = {}
    for a in L.codex_accounts():
        db = os.path.join(a["home"], "state_5.sqlite")
        if not os.path.isfile(db):
            continue
        try:
            con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=5)
            rows = con.execute("""select id, coalesce(nullif(name, ''), nullif(title, ''), preview), created_at_ms,
                                         coalesce(recency_at_ms, updated_at_ms)
                                  from threads where originator = 'codex-tui' and archived = 0
                                    and (thread_source is null or thread_source = 'user')
                                    and coalesce(recency_at_ms, updated_at_ms) >= ?""", (since,)).fetchall()
            con.close()
        except sqlite3.Error as e:
            print(f"  {a['name']}: can't read its database ({e})", file=sys.stderr)
            continue
        for tid, title, created, last in rows:
            key = f"codex:{tid}"
            if key in reg or key in out:
                continue
            out[key] = {"kind": "codex", "account": a["name"], "id": tid, "started": None, "first_seen": created or last,
                        "last_seen": last, "opened_with": a["name"], "recovered": L.NOW, "_title": " ".join((title or "").split())}
    return out


def bare_tabs():
    """Live Herdr terminals with only a shell in them: address -> (terminal, shell start, tab name)."""
    terms = L.herdr_terminals()
    procs = L.processes()
    out = {}
    for t in terms:
        root = t.get("pid") or 0
        kids = L.descendants(root, procs)
        if root and (t.get("foreground") or {}).get("pid") == root \
                and not any(procs.get(p, (0, ""))[1] in ("claude.exe", "codex.exe") for p in kids):
            where = (t.get("labels") or {}).get("where") or ""
            out[t["address"]] = (t, L.started_ms(root), where.split(" / ", 1)[-1].strip())
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default=None)
    ap.add_argument("--until", default=None)
    ap.add_argument("--kind", choices=["claude", "codex"], default=None)
    ap.add_argument("--root", choices=["outside"], default=None)
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()
    since = int(datetime.fromisoformat(args.since).timestamp() * 1000) if args.since else L.NOW - 30 * 86400_000
    until = int(datetime.fromisoformat(args.until).timestamp() * 1000) if args.until else None
    reg = L.load_registry()
    found = {**(claude_sessions(since, reg) if args.kind in (None, "claude") else {}),
             **(codex_sessions(since, reg) if args.kind in (None, "codex") else {})}
    if until:
        found = {k: e for k, e in found.items() if e["last_seen"] < until}
    if args.root:
        for e in found.values():
            e["root"] = args.root

    # tabs left with a bare shell: give each its session back by title (the newest one, seen before the shell started)
    tabs = bare_tabs()
    taken = {e.get("terminal") for e in reg.values()}
    for addr, (t, since_shell, name) in sorted(tabs.items()):
        if not name or addr in taken:
            continue
        hits = [(k, e) for k, e in found.items() if e["_title"] == name and (not since_shell or e["last_seen"] < since_shell)]
        if not hits:
            continue
        key, e = max(hits, key=lambda kv: kv[1]["last_seen"])
        labels = t.get("labels") or {}
        e.update({"terminal": addr, "space": labels.get("herdr.space"), "tab": labels.get("herdr.tab"), "where": labels.get("where") or ""})
        print(f"  tab {addr} ({name}) -> {key}")

    for k, e in sorted(found.items(), key=lambda kv: -kv[1]["last_seen"]):
        print(f"  {datetime.fromtimestamp(e['last_seen'] / 1000):%m-%d %H:%M}  {e['account']:8} {k[:15]}  {e['_title'][:50]}")
    print(f"{len(found)} sessions to add ({sum(1 for e in found.values() if e['kind'] == 'claude')} Claude, "
          f"{sum(1 for e in found.values() if e['kind'] == 'codex')} Codex)")
    if args.dry_run:
        return
    for e in found.values():
        e.pop("_title", None)
    L.write_durable(L.IMPORTS, json.dumps({"sessions": found}, ensure_ascii=False))
    print(f"wrote {L.IMPORTS}: the panel adds them on its next refresh")


if __name__ == "__main__":
    main()
