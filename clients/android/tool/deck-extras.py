#!/usr/bin/env python3
"""Extras for the agents deck tablet: Claude usage and this Mac's load.

GET /v1/extras on :7342, TLS with the deck listener's own certificate and
only for clients whose certificate the deck's CA signed (the paired tablet),
the same trust as agentctl's device listener on :7341.

- ai: the week and the per-model weeks (Fable on Max) from the usage endpoint
  Claude Code's /usage reads, with the login Claude Code refreshed last (the
  one in use). The token is read from the Keychain each time, never logged,
  never refreshed here.
- mac: CPU (whole machine, last sample and a short history), memory, free
  disk space, and the time Claude worked today (agents running a turn, from
  the session transcripts).

GET /v1/projects lists the folders in ~/projetos (most recently changed
first); POST /v1/new {"name": "<folder>"} starts a Claude agent in one of them
(agentctl new <folder> -d) and answers {"id": "..."}. Only a direct child of
~/projetos, never a path; {"create": true} makes a new folder first.

GET /v1/sessions lists Claude's conversations on this Mac (newest first),
GET /v1/sessions/<id> one with its last prompt and reply,
GET /v1/search?q=<words>[&folder=<name>] the conversations whose title or
what was said (you or Claude) has those words, accents and case aside, each
with the spot it was said (the newest), and
POST /v1/resume {"id": "<session>"} continues one (agentctl resume <id> -d).
POST /v1/focus {"id": "<agent>"} brings its terminal up, or opens one.
GET  /v1/chat/<agent>?from=N | ?before=N  an agent's conversation (its
     transcript as messages), the latest chunk; from: only what came after
     byte N (polling), before: the chunk before byte N (scrolling up).
POST /v1/prompt {"id", "text"} sends the agent a message: typed in now when
     it is free, else queued until its turn ends.
POST /v1/rename {"id", "name"} renames an agent through Claude's /rename, and
     checks it took (typed into a Claude still starting up, it is lost): up
     to 3 tries.
POST /v1/stop {"id": "<agent>"} stops an agent: the tablet's Stop button
(the deck's dismiss wants admin; the tablet only has act).

Agents started or continued from here open in iTerm, beside the last one
(like cmd-D, up to 4 per tab). Closing that pane only stops showing the agent,
as in agents deck itself: it keeps running, and one that ended stays on the
deck to resume until you stop it.

Run by the LaunchAgent dev.raiget.agentsdeck-extras.
"""

import datetime
import glob
import hashlib
import http.client
import json
import os
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from socketserver import ThreadingUnixStreamServer

PORT = 7342
DECK = os.path.expanduser(os.environ.get("AGENTSTERM_HOME") or "~/.local/share/agents-terminal")
AGENTCTL = "/Applications/agents deck.app/Contents/MacOS/agentctl"
SOCK = os.path.join(DECK, "agentd.sock")


def _settings():
    """~/.config/agentsdeck-extras.json, optional: {"projects": "~/code"}."""
    try:
        with open(os.path.expanduser("~/.config/agentsdeck-extras.json")) as f:
            v = json.load(f)
        return v if isinstance(v, dict) else {}
    except (OSError, ValueError):
        return {}


def _projects_dir():
    """The folder whose subfolders "new agent" lists: the setting, else the
    first of the usual ones that exists."""
    want = _settings().get("projects") or os.environ.get("AGENTSDECK_PROJECTS")
    if isinstance(want, str) and want:
        return os.path.expanduser(want)
    for d in ("~/projetos", "~/Projects", "~/projects", "~/Developer", "~/dev", "~/code", "~/src"):
        if os.path.isdir(os.path.expanduser(d)):
            return os.path.expanduser(d)
    return os.path.expanduser("~/Projects")


def _claude_projects():
    """Where Claude keeps transcripts: each account agents deck knows
    (config.json), $CLAUDE_CONFIG_DIR and ~/.claude."""
    dirs = []
    try:
        with open(os.path.join(DECK, "config.json")) as f:
            for a in json.load(f).get("accounts") or []:
                if isinstance(a, dict) and isinstance(a.get("dir"), str):
                    dirs.append(os.path.expanduser(a["dir"]))
    except (OSError, ValueError, AttributeError):
        pass
    if os.environ.get("CLAUDE_CONFIG_DIR"):
        dirs.append(os.path.expanduser(os.environ["CLAUDE_CONFIG_DIR"]))
    dirs.append(os.path.expanduser("~/.claude"))
    out = []
    for d in dirs:
        p = os.path.join(d, "projects")
        if os.path.isdir(p) and p not in out:
            out.append(p)
    return out or [os.path.expanduser("~/.claude/projects")]


PROJECTS = _projects_dir()
# Where the Claude accounts agents run in keep their transcripts.
CLAUDE_PROJECTS = _claude_projects()
USAGE_URL = "https://api.anthropic.com/api/oauth/usage"
AI_EVERY = 90  # seconds between usage checks
CPU_HISTORY = 90  # samples kept (one every ~4 s: about 6 minutes)


state = {"ai": None, "mac": {"cpu": None, "cpuHistory": []}}
lock = threading.Lock()


def log(msg):
    print(time.strftime("%F %T"), msg, flush=True)


# --- Claude usage ---------------------------------------------------------


def _keychain_names(folder):
    """The Keychain items Claude Code keeps a config folder's login in: its
    name ends with the folder's hash; ~/.claude (no CLAUDE_CONFIG_DIR) has
    the plain one too."""
    folder = os.path.abspath(os.path.expanduser(folder)).rstrip("/")
    names = ["Claude Code-credentials-" + hashlib.sha256(folder.encode()).hexdigest()[:8]]
    if folder == os.path.expanduser("~/.claude"):
        names.append("Claude Code-credentials")
    return names


def login_of(folder):
    """(token, plan, expires, known) of the Claude login kept for a config
    folder: token is None once it expired (Claude Code renews it while it
    runs in that account); known says there is a login at all."""
    best, known = None, False
    for name in _keychain_names(folder):
        raw = subprocess.run(
            ["security", "find-generic-password", "-s", name, "-w"],
            capture_output=True,
            text=True,
        ).stdout
        try:
            o = json.loads(raw).get("claudeAiOauth") or {}
        except ValueError:
            continue
        if not o.get("accessToken"):
            continue
        known = True
        exp = (o.get("expiresAt") or 0) / 1000
        if best is None or exp > best[2]:
            best = (o["accessToken"], o.get("subscriptionType") or "", exp)
    if best is None:
        return None, None, 0, False
    token = best[0] if best[2] > time.time() else None
    return token, best[1], best[2], known


def fetch_usage(token, plan):
    req = urllib.request.Request(
        USAGE_URL,
        headers={
            "Authorization": "Bearer " + token,
            "anthropic-beta": "oauth-2025-04-20",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.load(r)
    week = None
    models = []
    for lim in d.get("limits") or []:
        kind = str(lim.get("kind") or "")
        if lim.get("group") != "weekly":
            continue
        item = {"percent": lim.get("percent"), "resetsAt": lim.get("resets_at")}
        if kind == "weekly_all":
            week = item
        else:
            scope = lim.get("scope")
            name = scope if isinstance(scope, str) and scope else kind.replace("weekly_", "")
            models.append({"name": str(name), **item})
    if week is None and isinstance(d.get("seven_day"), dict):
        sd = d["seven_day"]
        week = {"percent": sd.get("utilization"), "resetsAt": sd.get("resets_at")}
    return {"kind": "claude", "plan": plan, "week": week, "models": models, "asOf": time.time()}


DAY_FILE = os.path.expanduser("~/.local/share/agentsdeck-extras/usage-day.json")


def today_usage(ai, key):
    """Today, for the week and for Fable's week: how much went (the rise of
    its % since midnight, kept across restarts) and the day's goal (what was
    left this morning, spread over the days until it resets, so the week ends
    at 100%)."""
    today = time.strftime("%F")
    path = os.path.join(os.path.dirname(DAY_FILE), f"usage-day-{re.sub(r'[^A-Za-z0-9_-]', '_', key)}.json")
    if not os.path.exists(path) and key.startswith("claude:") and os.path.exists(DAY_FILE):
        os.replace(DAY_FILE, path)  # before accounts: the one login's day
    try:
        with open(path) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    if "keys" not in d and "prev" in d:  # the first version kept only the week
        d["keys"] = {"week": {"used": d.pop("used", 0), "prev": d.pop("prev")}}
    if d.get("plan") != ai.get("plan"):  # another login (Pro -> Max): start over
        d = {"plan": ai.get("plan")}
    keys = d.setdefault("keys", {})
    if d.get("date") != today:
        d["date"] = today
        for k in keys.values():
            k["used"] = 0
    day0 = datetime.datetime.combine(datetime.date.today(), datetime.time()).timestamp()

    def track(key, window):
        pct = (window or {}).get("percent")
        if pct is None:
            return None
        k = keys.setdefault(key, {"used": 0})
        prev = k.get("prev")
        if prev is not None:
            k["used"] += pct - prev if pct >= prev else pct  # below: it reset
        k["prev"] = pct
        goal = None
        if window.get("resetsAt"):
            days = (_ts(window["resetsAt"]) - day0) / 86400
            goal = round(max(100 - (pct - k["used"]), 0) / max(days, 1))
        return {"percent": k["used"], "goal": goal}

    fable = next((m for m in ai.get("models") or [] if "fable" in m.get("name", "").lower()), None)
    out = {"week": track("week", ai.get("week")), "fable": track("fable", fable)}
    os.makedirs(os.path.dirname(DAY_FILE), mode=0o700, exist_ok=True)
    with open(path + ".tmp", "w") as f:
        json.dump(d, f)
    os.replace(path + ".tmp", path)
    return out


USAGE_CACHE = os.path.expanduser("~/Library/Caches/agentsdeck-extras-usage.json")
TOOL_FILE = os.path.expanduser("~/.local/share/agentsdeck-extras/tool.json")
CODEX_HOME = os.path.expanduser(os.environ.get("CODEX_HOME") or "~/.codex")
CODEX = shutil.which("codex", path="/opt/homebrew/bin:/usr/local/bin") or \
    "/Applications/ChatGPT.app/Contents/Resources/codex-cli/bin/codex"
CLAUDE = shutil.which("claude", path=os.path.expanduser("~/.local/bin") + ":/opt/homebrew/bin:/usr/local/bin") or "claude"
COLOURS = ["teal", "yellow", "green", "purple", "pink", "blue", "sky"]
usage_by = {}  # account id -> its last usage (the panel's numbers)
ai_wake = threading.Event()


def deck_accounts():
    """([{name, dir, color}], the default's name): agentctl's Claude
    accounts (config.json); none registered is ~/.claude alone."""
    try:
        with open(os.path.join(DECK, "config.json")) as f:
            d = json.load(f)
    except (OSError, ValueError):
        d = {}
    out = [
        {"name": a["name"], "dir": os.path.expanduser(a["dir"]), "color": a.get("color") or "ink"}
        for a in d.get("accounts") or []
        if isinstance(a, dict) and isinstance(a.get("name"), str) and isinstance(a.get("dir"), str)
    ]
    if not out:
        return [{"name": "claude", "dir": os.path.expanduser("~/.claude"), "color": "ink"}], "claude"
    default = d.get("account")
    if default not in [a["name"] for a in out]:
        default = out[0]["name"]
    return out, default


def tool():
    """What new agents run: "claude" (in agentctl's default account) or
    "codex" (the deck's account switch)."""
    try:
        with open(TOOL_FILE) as f:
            t = json.load(f).get("tool")
        return t if t in ("claude", "codex") else "claude"
    except (OSError, ValueError, AttributeError):
        return "claude"


def set_tool(t):
    os.makedirs(os.path.dirname(TOOL_FILE), mode=0o700, exist_ok=True)
    with open(TOOL_FILE + ".tmp", "w") as f:
        json.dump({"tool": t}, f)
    os.replace(TOOL_FILE + ".tmp", TOOL_FILE)


def codex_logged_in():
    return os.path.exists(os.path.join(CODEX_HOME, "auth.json"))


def _iso(ts):
    return datetime.datetime.fromtimestamp(ts, datetime.timezone.utc).isoformat()


def codex_usage():
    """Codex's limits as its last turn saw them (the session logs carry
    them): the 5-hour window and the week, ChatGPT's plan."""
    files = glob.glob(os.path.join(CODEX_HOME, "sessions", "*", "*", "*", "rollout-*.jsonl"))
    for path in sorted(files, key=os.path.getmtime, reverse=True)[:8]:
        try:
            with open(path, "rb") as f:
                f.seek(max(os.path.getsize(path) - 400_000, 0))
                lines = f.read().decode("utf-8", "replace").splitlines()
        except OSError:
            continue
        for line in reversed(lines):
            if '"rate_limits"' not in line:
                continue
            try:
                o = json.loads(line)
            except ValueError:
                continue
            rl = (o.get("payload") or {}).get("rate_limits") or o.get("rate_limits")
            if not isinstance(rl, dict):
                continue

            def window(w):
                if not isinstance(w, dict) or w.get("used_percent") is None:
                    return None
                reset = w.get("resets_at")
                pct = w["used_percent"]
                if isinstance(reset, (int, float)) and reset < time.time():
                    pct = 0  # it reset since
                return {"percent": pct, "resetsAt": _iso(reset) if isinstance(reset, (int, float)) else None}

            return {
                "kind": "codex",
                "plan": rl.get("plan_type") or "",
                "week": window(rl.get("secondary")),
                "session": window(rl.get("primary")),
                "models": [],
                "asOf": os.path.getmtime(path),
            }
    return None


def accounts_now():
    """The panel's account switch: each Claude account, then Codex; which
    one is on (new agents run in it, the panel shows its usage)."""
    claude, default = deck_accounts()
    on = "codex" if tool() == "codex" and codex_logged_in() else f"claude:{default}"
    out = []
    for a in claude:
        token, plan, _, known = login_of(a["dir"])
        out.append({
            "id": f"claude:{a['name']}", "kind": "claude", "name": a["name"],
            "color": a["color"], "dir": a["dir"], "plan": plan or "",
            "login": "ok" if token else "expired" if known else "none",
            "token": token,
        })
    out.append({
        "id": "codex", "kind": "codex", "name": "codex", "color": "ink", "plan": "",
        "login": "ok" if codex_logged_in() else "none", "token": None,
    })
    for a in out:
        a["active"] = a["id"] == on
    return out, on


def _publish(accounts, on):
    """state["accounts"] (no tokens) and state["ai"]: the active account's
    usage."""
    view = []
    for a in accounts:
        u = usage_by.get(a["id"]) or {}
        view.append({
            "id": a["id"], "kind": a["kind"], "name": a["name"], "color": a["color"],
            "plan": a["plan"] or u.get("plan") or "", "login": a["login"], "active": a["active"],
            "week": (u.get("week") or {}).get("percent"),
        })
    with lock:
        state["accounts"] = view
        state["active"] = on
        ai = usage_by.get(on)
        state["ai"] = dict(ai) if ai else None


def ai_loop():
    # The last numbers, until the first check answers: a restart doesn't
    # blank the panel (and the usage endpoint answers 429 to quick retries).
    try:
        with open(USAGE_CACHE) as f:
            for k, v in json.load(f).items():
                usage_by[k] = {**v, "stale": True}
    except (OSError, ValueError, AttributeError):
        try:  # before accounts: the one login's numbers
            with open(os.path.expanduser("~/Library/Caches/agentsdeck-extras-ai.json")) as f:
                usage_by[f"claude:{deck_accounts()[1]}"] = {**json.load(f), "kind": "claude", "stale": True}
        except (OSError, ValueError, TypeError):
            pass
    while True:
        accounts, on = accounts_now()
        _publish(accounts, on)
        for a in accounts:
            try:
                if a["kind"] == "codex":
                    ai = codex_usage() if a["login"] == "ok" else None
                elif a["token"]:
                    ai = fetch_usage(a["token"], a["plan"])
                else:
                    ai = None
                if ai:
                    t = today_usage(ai, a["id"])
                    ai["today"], ai["fableToday"] = t["week"], t["fable"]
                    usage_by[a["id"]] = ai
                elif a["id"] in usage_by:
                    usage_by[a["id"]]["stale"] = True
            except Exception as e:  # network, 401 (token expired meanwhile), ...
                log(f"usage of {a['id']}: {type(e).__name__}: {e}")
                if a["id"] in usage_by:
                    usage_by[a["id"]]["stale"] = True
        try:
            with open(USAGE_CACHE, "w") as f:
                json.dump(usage_by, f)
        except OSError:
            pass
        _publish(accounts, on)
        ai_wake.wait(AI_EVERY)
        ai_wake.clear()


def use_account(aid):
    """(status, body): the account new agents run in and the panel shows."""
    accounts, _ = accounts_now()
    a = next((x for x in accounts if x["id"] == aid), None)
    if a is None:
        return 404, {"error": "no such account"}
    if a["login"] == "none":
        return 409, {"error": f"{a['name']} isn't logged in: hold it to log in"}
    if a["kind"] == "codex":
        set_tool("codex")
    else:
        if len(deck_accounts()[0]) > 1 or a["name"] != deck_accounts()[1]:
            try:
                r = run_agentctl(["account", "default", a["name"]], timeout=15)
            except (OSError, subprocess.TimeoutExpired) as e:
                return 500, {"error": str(e)}
            if r.returncode != 0:
                msg = (r.stderr or r.stdout).strip().splitlines()
                return 500, {"error": msg[-1] if msg else "agentctl failed"}
        set_tool("claude")
    log(f"new agents run in {aid}")
    accounts, on = accounts_now()
    _publish(accounts, on)
    ai_wake.set()
    return 200, {"id": aid}


def _iterm_run(cmd, title):
    """A new iTerm tab running cmd (a login), brought to the front."""
    esc = lambda v: v.replace("\\", "\\\\").replace('"', '\\"')
    _iterm_to_front(_agent_ttys(), _last_pane()[1])
    script = f"""
tell application "iTerm2"
  activate
  if (count of windows) = 0 then
    set w to (create window with default profile)
  else
    set w to current window
    tell w to create tab with default profile
  end if
  tell current session of w
    write text "{esc(cmd)}"
    set name to "{esc(title)}"
  end tell
  activate
end tell
"""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log(f"iTerm: {r.stderr.strip()}")
        return r.returncode == 0
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"iTerm: {e}")
        return False


def _new_account_dir():
    """~/.claude-2, ~/.claude-3, ...: the first not in use (no login, not an
    account yet), with the default account's settings and CLAUDE.md."""
    used = {a["dir"] for a in deck_accounts()[0]}
    for n in range(2, 50):
        d = os.path.expanduser(f"~/.claude-{n}")
        if d in used or login_of(d)[3]:
            continue
        os.makedirs(d, mode=0o700, exist_ok=True)
        claude, default = deck_accounts()
        src = next((a["dir"] for a in claude if a["name"] == default), None)
        for f in ("settings.json", "CLAUDE.md"):
            if src and os.path.exists(os.path.join(src, f)) and not os.path.exists(os.path.join(d, f)):
                shutil.copy2(os.path.join(src, f), os.path.join(d, f))
        return d
    return None


def _account_name(folder):
    """A name for a new account: its email's first part."""
    try:
        with open(os.path.join(folder, ".claude.json")) as f:
            email = (json.load(f).get("oauthAccount") or {}).get("emailAddress") or ""
    except (OSError, ValueError, AttributeError):
        email = ""
    base = re.sub(r"[^a-z0-9-]", "", email.split("@")[0].lower())[:16] or "claude"
    taken = {a["name"] for a in deck_accounts()[0]}
    name, n = base, 2
    while name in taken:
        name, n = f"{base}{n}", n + 1
    return name


def _after_login(aid, folder, since, deadline):
    """Waits for the login started in iTerm, then makes that account the
    active one (a new one is added to agentctl's accounts first)."""
    while time.time() < deadline:
        time.sleep(3)
        if aid == "codex":
            try:
                if os.path.getmtime(os.path.join(CODEX_HOME, "auth.json")) > since:
                    time.sleep(1)
                    use_account("codex")
                    return
            except OSError:
                pass
            continue
        token, _, exp, _ = login_of(folder)
        if not token or exp <= since:
            continue
        if aid is None:  # a new account
            time.sleep(2)  # .claude.json gets the email after the token
            name = _account_name(folder)
            used = {a["color"] for a in deck_accounts()[0]}
            colour = next((c for c in COLOURS if c not in used), "ink")
            r = run_agentctl(["account", "add", name, folder, colour], timeout=15)
            if r.returncode != 0:
                log(f"account add {name}: {(r.stderr or r.stdout).strip()}")
                return
            CLAUDE_PROJECTS[:] = _claude_projects()
            aid = f"claude:{name}"
            log(f"added the Claude account {name} ({folder})")
        use_account(aid)
        return
    log(f"login of {aid or 'a new account'}: gave up waiting")


def login_account(aid):
    """(status, body): logs an account in, in an iTerm tab on the Mac (the
    browser opens there); once it's in, it becomes the active one. No id: a
    new Claude account (a new config folder)."""
    since = time.time()
    if aid == "codex":
        cmd, title, folder = f"'{CODEX}' login", "codex login", None
    elif aid is None:
        folder = _new_account_dir()
        if not folder:
            return 500, {"error": "no free ~/.claude-N folder"}
        cmd, title = f"CLAUDE_CONFIG_DIR='{folder}' '{CLAUDE}' auth login", "claude login"
    else:
        a = next((x for x in deck_accounts()[0] if f"claude:{x['name']}" == aid), None)
        if a is None:
            return 404, {"error": "no such account"}
        folder = a["dir"]
        cmd, title = f"CLAUDE_CONFIG_DIR='{folder}' '{CLAUDE}' auth login", f"claude login · {a['name']}"
    if not _iterm_run(cmd, title):
        return 500, {"error": "couldn't open iTerm"}
    threading.Thread(target=_after_login, args=(aid, folder, since, since + 15 * 60), daemon=True).start()
    log(f"login of {aid or 'a new account'} in iTerm")
    return 200, {"id": aid or ""}


# --- This Mac -------------------------------------------------------------

MEM_TOTAL = int(subprocess.run(["sysctl", "-n", "hw.memsize"], capture_output=True, text=True).stdout)


def memory():
    out = subprocess.run(["vm_stat"], capture_output=True, text=True).stdout
    page = int(re.search(r"page size of (\d+)", out).group(1))

    def pages(label):
        m = re.search(label + r":\s+(\d+)", out)
        return int(m.group(1)) if m else 0

    # As Activity Monitor counts "Memory Used": app memory + wired + compressed.
    used = (
        pages("Anonymous pages")
        - pages("Pages purgeable")
        + pages("Pages wired down")
        + pages("Pages occupied by compressor")
    ) * page
    pressure = None
    mp = subprocess.run(["memory_pressure", "-Q"], capture_output=True, text=True).stdout
    m = re.search(r"free percentage:\s*(\d+)%", mp)
    if m:
        pressure = 100 - int(m.group(1))
    return {"used": used, "total": MEM_TOTAL, "pressure": pressure}


def disk():
    st = os.statvfs("/System/Volumes/Data")  # the APFS container's data volume
    return {"free": st.f_bavail * st.f_frsize, "total": st.f_blocks * st.f_frsize}


def _ts(s):
    return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp()


# path -> {"off": bytes read, "events": [(time, "prompt"|"step", turn_ended)]}
MAX_GAP = 20 * 60  # longer without a step is not "running"
_transcripts = {}


def _read_new(path, info):
    """Reads the lines appended since the last call (whole lines only)."""
    with open(path, "rb") as f:
        f.seek(info["off"])
        data = f.read()
    end = data.rfind(b"\n")
    if end < 0:
        return
    info["off"] += end + 1
    for line in data[: end + 1].splitlines():
        if b'"timestamp"' not in line:
            continue
        try:
            e = json.loads(line)
        except ValueError:
            continue
        typ, ts = e.get("type"), e.get("timestamp")
        if typ not in ("user", "assistant") or not isinstance(ts, str):
            continue
        msg = e.get("message") or {}
        if typ == "user":
            c = msg.get("content")
            result = isinstance(c, list) and any(
                isinstance(x, dict) and x.get("type") == "tool_result" for x in c
            )
            kind = "step" if result or e.get("isMeta") else "prompt"
            info["events"].append((_ts(ts), kind, False))
        else:
            info["events"].append((_ts(ts), "step", msg.get("stop_reason") == "end_turn"))


def ai_worked_today():
    """Time today with at least one Claude agent running, from the transcripts
    of every Claude account (~/.claude*/projects): a turn from its prompt to
    its answer; overlapping sessions count once."""
    now = time.time()
    day0 = datetime.datetime.combine(datetime.date.today(), datetime.time()).timestamp()
    spans, sessions = [], 0
    for path in glob.glob(os.path.expanduser("~/.claude*/projects/**/*.jsonl"), recursive=True):
        if os.path.islink(path):
            continue  # the same conversation, counted at its real file
        try:
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime < day0:
            continue
        info = _transcripts.setdefault(path, {"off": 0, "events": []})
        if st.st_size < info["off"]:  # rewritten: read it again
            info.update(off=0, events=[])
        _read_new(path, info)
        info["events"] = [x for x in info["events"] if x[0] >= day0 - 6 * 3600]
        # Running: from each event to the next, unless the first one ended a
        # turn (the answer was given) or nothing happened for MAX_GAP
        # (idle, asleep, or a session left open overnight).
        mine = []
        prev = None  # (time, ended a turn)
        for t, kind, fin in info["events"]:
            if prev and not prev[1] and t - prev[0] <= MAX_GAP:
                mine.append((prev[0], t))
            prev = (t, fin)
        if prev and not prev[1] and now - prev[0] <= MAX_GAP:
            mine.append((prev[0], now))  # a turn still going
        mine = [(max(a, day0), min(b, now)) for a, b in mine if b > day0 and b > a]
        if mine:
            sessions += 1 if "/subagents/" not in path else 0
            spans += mine
    total, first, cur = 0.0, None, None
    for a, b in sorted(spans):
        first = a if first is None else first
        if cur and a <= cur[1]:
            cur[1] = max(cur[1], b)
        else:
            if cur:
                total += cur[1] - cur[0]
            cur = [a, b]
    if cur:
        total += cur[1] - cur[0]
    return {"seconds": int(total), "first": first, "sessions": sessions}


def worked_loop():
    while True:
        try:
            w = ai_worked_today()
            with lock:
                state["mac"]["worked"] = w
        except Exception as e:
            log(f"worked: {type(e).__name__}: {e}")
        time.sleep(20)


def cpu_loop():
    while True:
        try:
            out = subprocess.run(
                ["top", "-l", "2", "-n", "0", "-s", "2"], capture_output=True, text=True
            ).stdout
            idle = re.findall(r"CPU usage:.*?([\d.]+)% idle", out)
            cpu = round(100 - float(idle[-1]), 1) if idle else None
            mem = memory()
            with lock:
                mac = state["mac"]
                mac["cpu"] = cpu
                if cpu is not None:
                    mac["cpuHistory"] = (mac["cpuHistory"] + [cpu])[-CPU_HISTORY:]
                mac["mem"] = mem
                mac["disk"] = disk()
                mac["asOf"] = time.time()
        except Exception as e:
            log(f"mac: {type(e).__name__}: {e}")
            time.sleep(2)


# --- Projects: start an agent in a folder ---------------------------------


def projects():
    out = []
    try:
        entries = list(os.scandir(PROJECTS))
    except OSError:
        return out
    for e in entries:
        if e.name.startswith(".") or not e.is_dir(follow_symlinks=False):
            continue
        p = e.path
        # When the folder was last worked in: the folder itself, or its git
        # index (commits, checkouts) when that is newer.
        t = e.stat(follow_symlinks=False).st_mtime
        try:
            t = max(t, os.stat(os.path.join(p, ".git", "index")).st_mtime)
        except OSError:
            pass
        out.append({"name": e.name, "git": os.path.isdir(os.path.join(p, ".git")), "changed": t})
    counts = session_counts()
    for x in out:
        n, last = counts.get(x["name"], (0, 0))
        x["sessions"], x["lastSession"] = n, last or None
    out.sort(key=lambda x: -x["changed"])
    return out


def run_agentctl(args, cwd=None, timeout=30):
    env = dict(os.environ)
    env["PATH"] = "/opt/homebrew/bin:/usr/local/bin:" + env.get("PATH", "/usr/bin:/bin")
    return subprocess.run(
        [AGENTCTL, *args], capture_output=True, text=True, timeout=timeout, env=env,
        cwd=cwd or os.path.expanduser("~"),
    )


class _UnixHTTP(http.client.HTTPConnection):
    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(10)
        self.sock.connect(SOCK)


def local(method, path, body=None):
    """(status, json) from agentctl's own socket."""
    c = _UnixHTTP("localhost")
    try:
        data = json.dumps(body).encode() if body is not None else None
        c.request(method, path, body=data, headers={"Content-Type": "application/json"} if data else {})
        r = c.getresponse()
        raw = r.read()
        try:
            return r.status, json.loads(raw) if raw else None
        except ValueError:
            return r.status, None
    finally:
        c.close()


def stop_agent(aid):
    """(status, body): dismisses an agent of the deck (stops it if alive)."""
    if not isinstance(aid, str) or not aid or "/" in aid:
        return 400, {"error": "which agent?"}
    try:
        _, st = local("GET", "/v1/state")
        agent = next((a for a in (st or {}).get("agents", []) if a.get("id") == aid), None)
        if agent is None:
            return 404, {"error": "no such agent on the deck"}
        code, out = local("POST", f"/v1/agents/{aid}/dismiss")
    except OSError as e:
        return 502, {"error": f"agentctl: {e}"}
    if code != 200:
        err = out.get("error") if isinstance(out, dict) else None
        return 502, {"error": err or f"agentctl said {code}"}
    with watched_lock:
        if aid in watched:
            watched.pop(aid)
            _save_watched()
    log(f"stopped {aid} from the tablet")
    if not agent.get("external"):
        threading.Thread(target=_drop_ghost, args=(agent, time.time()), daemon=True).start()
    return 200, {"id": aid}


def _drop_ghost(agent, since):
    """With `sessions auto`, the daemon can catch the stopped Claude's session
    while it is still shutting down and put it back as a watched session (it
    keeps the stale answer afterwards). For a little while after a Stop, take
    such a ghost off the deck: same folder, external, joined after the Stop,
    no turns."""
    cwd = agent.get("cwd")
    end = since + 25
    while time.time() < end:
        time.sleep(2)
        try:
            _, st = local("GET", "/v1/state")
        except OSError:
            continue
        for a in (st or {}).get("agents", []):
            if not (a.get("external") and a.get("cwd") == cwd and not a.get("turns")):
                continue
            started = a.get("startedAt") or ""
            try:
                t = datetime.datetime.fromisoformat(started.replace("Z", "+00:00")).timestamp()
            except ValueError:
                continue
            if t >= since - 1:
                local("POST", f"/v1/agents/{a['id']}/dismiss")
                log(f"took the ghost of {agent.get('title')} off the deck ({a['id']})")
                return


NEW_FOLDER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._ -]{0,63}$")


def start_agent(name, create=False):
    """(status, body): starts Claude in ~/projetos/<name>; with create, makes
    that folder first (a new project; it must not exist yet)."""
    if not isinstance(name, str) or not name or "/" in name or name.startswith("."):
        return 400, {"error": "pick a folder of ~/projetos"}
    path = os.path.join(PROJECTS, name)
    if create:
        name = name.strip()
        if not NEW_FOLDER.match(name):
            return 400, {"error": "letters, digits, . _ - and spaces"}
        path = os.path.join(PROJECTS, name)
        try:
            os.mkdir(path)
        except FileExistsError:
            return 409, {"error": f"{name} already exists in ~/projetos"}
        except OSError as e:
            return 500, {"error": str(e)}
        log(f"made the folder {name} in ~/projetos")
    if not os.path.isdir(path) or os.path.islink(path):
        return 404, {"error": f"no folder {name} in ~/projetos"}
    try:
        r = run_agentctl(["new", path, "-d", "-c", tool()], cwd=path, timeout=20)
    except (OSError, subprocess.TimeoutExpired) as e:
        return 500, {"error": str(e)}
    if r.returncode != 0:
        msg = (r.stderr or r.stdout).strip().splitlines()
        return 500, {"error": msg[-1] if msg else f"agentctl exited {r.returncode}"}
    log(f"started an agent in {name}")
    agent = r.stdout.strip().splitlines()[-1] if r.stdout.strip() else ""
    if agent:
        open_terminal(agent, name)
    return 200, {"id": agent}


# --- Session history: continue a conversation ------------------------------

UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_scan_cache = {}  # path -> (mtime, size, info)


def _one_line(t, n):
    t = " ".join(str(t).split())
    return t if len(t) <= n else t[: n - 1] + "…"


def _text_of(content):
    """The words of a message: a string, or its text blocks (no tool calls,
    no tool results)."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            b.get("text", "") for b in content if isinstance(b, dict) and b.get("type") == "text"
        )
    return ""


def _read_session(path, sid, full=False):
    st = os.stat(path)
    key = (st.st_mtime, st.st_size, full)
    hit = _scan_cache.get(path)
    if hit and hit[0] == key:
        return hit[1]
    info = {"id": sid, "cwd": "", "branch": "", "aiTitle": "", "custom": "", "lastPrompt": "",
            "modified": st.st_mtime, "prompt": "", "reply": "", "fullPrompt": ""}
    with open(path, "rb") as f:
        head = f.read(64 << 10)
        tail = b""
        if st.st_size > len(head):
            f.seek(max(len(head), st.st_size - (512 << 10)))
            tail = f.read()
            if b"\n" in tail:
                tail = tail.split(b"\n", 1)[1]
    for chunk, is_head in ((head, True), (tail, False)):
        if not is_head and tail:
            # The tail is the newer part: its messages, not the head's.
            info["prompt"] = info["reply"] = ""
        for line in chunk.splitlines():
            if not full and not any(k in line for k in (b'"cwd"', b'"aiTitle"', b'"customTitle"', b'"lastPrompt"')):
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not isinstance(m, dict):
                continue
            if m.get("cwd") and (not info["cwd"] or not is_head):
                info["cwd"] = m["cwd"]
            if m.get("gitBranch"):
                info["branch"] = m["gitBranch"]
            t = m.get("type")
            if t == "ai-title" and m.get("aiTitle"):
                info["aiTitle"] = m["aiTitle"]
            elif t == "custom-title":
                info["custom"] = m.get("customTitle") or ""
            elif t == "last-prompt" and m.get("lastPrompt"):
                info["lastPrompt"] = _one_line(m["lastPrompt"], 200)
                info["fullPrompt"] = str(m["lastPrompt"])
            elif full and t in ("user", "assistant") and not m.get("isMeta") and not m.get("isSidechain"):
                text = _text_of((m.get("message") or {}).get("content")).strip()
                if not text or text.startswith(("<", "[Request interrupted", "[Image")):
                    continue  # tool results, slash-command echoes, interruptions
                info["prompt" if t == "user" else "reply"] = text
    if not info["cwd"]:
        info = None
    _scan_cache[path] = (key, info)
    return info


def _title(i):
    base = os.path.basename(i["cwd"].rstrip("/"))
    if i["custom"] and i["custom"] != base:
        return i["custom"]
    return i["aiTitle"] or base


def _folder(cwd):
    home = os.path.expanduser("~")
    if cwd.startswith(PROJECTS + "/"):
        return cwd[len(PROJECTS) + 1 :]
    if cwd.startswith(home):
        return "~" + cwd[len(home) :]
    return cwd


def _session_files():
    for d in CLAUDE_PROJECTS:
        for f in glob.glob(os.path.join(d, "*", "*.jsonl")):
            sid = os.path.basename(f)[:-6]
            # Links point agentctl at a conversation kept in another folder's
            # files: the real file is listed already.
            if UUID.match(sid) and not os.path.islink(f):
                yield f, sid


def _on_deck():
    """session id -> agent on the deck (not exited)."""
    try:
        code, rows = local("GET", "/local/agents")
    except OSError:
        return {}
    out = {}
    for r in rows or []:
        a = r.get("agent") or {}
        if r.get("sessionId") and a.get("status") != "exited":
            out[r["sessionId"]] = a
    return out


def _row(i, deck):
    a = deck.get(i["id"])
    return {
        "id": i["id"],
        "title": _title(i),
        "folder": _folder(i["cwd"]),
        "branch": i["branch"],
        "lastPrompt": i["lastPrompt"],
        "modified": i["modified"],
        "agent": a.get("id") if a else None,
        # Written to in the last 2 minutes: maybe still open somewhere.
        "open": a is None and time.time() - i["modified"] < 120,
    }


def project_of(cwd):
    """The folder of ~/projetos a session ran in (its first part), or None."""
    if not cwd.startswith(PROJECTS + "/"):
        return None
    return cwd[len(PROJECTS) + 1 :].split("/", 1)[0] or None


def sessions(limit=80, project=None):
    found = []
    for f, sid in _session_files():
        try:
            found.append((os.stat(f).st_mtime, f, sid))
        except OSError:
            pass
    found.sort(reverse=True)
    deck = _on_deck()
    out = []
    for _, f, sid in found:
        try:
            i = _read_session(f, sid)
        except OSError:
            continue
        if i and (project is None or project_of(i["cwd"]) == project):
            out.append(_row(i, deck))
        if limit and len(out) >= limit:
            break
    return out


def session_counts():
    """folder of ~/projetos -> (how many sessions, the newest one's time)."""
    counts = {}
    for f, sid in _session_files():
        try:
            i = _read_session(f, sid)
        except OSError:
            continue
        name = project_of(i["cwd"]) if i else None
        if name:
            n, t = counts.get(name, (0, 0))
            counts[name] = (n + 1, max(t, i["modified"]))
    return counts


def session(sid):
    if not UUID.match(sid):
        return None
    for f, s in _session_files():
        if s == sid:
            i = _read_session(f, sid, full=True)
            if not i:
                return None
            row = _row(i, _on_deck())
            row["prompt"] = (i["prompt"] or i["fullPrompt"])[-2000:]
            row["reply"] = i["reply"][-3000:]
            return row
    return None


# Search: what was said in each conversation (your prompts and Claude's
# replies, no tool output), kept in memory and read on from where it stopped
# as the files grow. 66 transcripts of 4 GB hold ~7 MB of it.
_said = {}  # path -> {"off": bytes read, "msgs": [(role, text)]}
_said_lock = threading.Lock()


def _said_in(path):
    """The file's messages, reading only what was added since last time."""
    size = os.path.getsize(path)
    e = _said.get(path)
    if e is None or size < e["off"]:
        e = _said[path] = {"off": 0, "msgs": []}
    if size == e["off"]:
        return e["msgs"]
    with open(path, "rb") as f:
        f.seek(e["off"])
        for line in f:
            if not line.endswith(b"\n"):
                break  # still being written: next time
            e["off"] += len(line)
            if b'"type":"user"' not in line and b'"type":"assistant"' not in line:
                continue
            if b'"type":"text"' not in line and b'"content":"' not in line:
                continue
            try:
                m = json.loads(line)
            except ValueError:
                continue
            if not isinstance(m, dict) or m.get("isMeta") or m.get("isSidechain"):
                continue
            if m.get("type") not in ("user", "assistant"):
                continue
            text = _text_of((m.get("message") or {}).get("content")).strip()
            if not text or text.startswith(("<", "[Request interrupted", "[Image")):
                continue
            e["msgs"].append((m["type"], text))
    return e["msgs"]


def said_loop():
    """Reads everything once at start, so the first search is quick."""
    for f, _ in list(_session_files()):
        try:
            with _said_lock:
                _said_in(f)
        except OSError:
            pass


_FOLD = {"a": "aáàâãäå", "e": "eéèêë", "i": "iíìîï", "o": "oóòôõöø", "u": "uúùûü",
         "c": "cç", "n": "nñ", "y": "yýÿ"}


def _pattern(q):
    """formulario, Formulário, FORMULÁRIO: one regex for all of them."""
    q = unicodedata.normalize("NFKD", q)
    q = "".join(ch for ch in q if not unicodedata.combining(ch)).lower()
    out = []
    for ch in " ".join(q.split()):
        if ch == " ":
            out.append(r"\s+")
        elif ch in _FOLD:
            out.append("[" + _FOLD[ch] + "]")
        else:
            out.append(re.escape(ch))
    return re.compile("".join(out), re.IGNORECASE)


def _parts(text, m, before=70, after=150):
    """[before, the match, after] around it, on one line, cut at words."""
    a, b = m.start(), m.end()
    pre, post = text[max(0, a - before) : a], text[b : b + after]
    if a > before:
        pre = "…" + (pre.split(None, 1)[1] if " " in pre.strip() else pre).lstrip()
    if b + after < len(text):
        post = (post.rsplit(None, 1)[0] if " " in post.strip() else post) + "…"
    flat = lambda t: re.sub(r"\s+", " ", t)
    return [flat(pre), flat(text[a:b]), flat(post)]


def search(q, project=None, limit=40):
    """Conversations matching q: the title first, then what was said; the
    title matches on top, then the newest."""
    rx = _pattern(q)
    deck = _on_deck()
    found = []
    for f, sid in list(_session_files()):
        try:
            i = _read_session(f, sid)
            if not i or (project and project_of(i["cwd"]) != project):
                continue
            with _said_lock:
                msgs = list(_said_in(f))
        except OSError:
            continue
        title = _title(i)
        tm = rx.search(title)
        count, last = 0, None
        for role, text in msgs:
            ms = list(rx.finditer(text))
            if ms:
                count += len(ms)
                last = (role, text, ms[-1])
        if not tm and not count:
            continue
        row = _row(i, deck)
        if tm:
            a, b = tm.span()
            row["titleHit"] = [title[:a], title[a:b], title[b:]]
        if last:
            role, text, m = last
            row["hit"] = {"who": "you" if role == "user" else "claude", "parts": _parts(text, m)}
        row["hits"] = count
        found.append((1 if tm else 0, i["modified"], row))
    found.sort(key=lambda x: (x[0], x[1]), reverse=True)
    return [x[2] for x in found[:limit]], len(found)


def resume_session(sid):
    """(status, body): continues a conversation as an agent, or brings up the
    one already on the deck."""
    if not isinstance(sid, str) or not UUID.match(sid):
        return 400, {"error": "pick a session"}
    info = session(sid)
    if info is None:
        return 404, {"error": "no such session"}
    if info["agent"]:
        return focus_agent(info["agent"])
    # An ended agent of the deck: agentctl knows it by its agent id, not by
    # the session's (it lists only sessions no agent has).
    ref = sid
    try:
        _, rows = local("GET", "/local/agents")
        ref = next((r["agent"]["id"] for r in rows or []
                    if r.get("sessionId") == sid and (r.get("agent") or {}).get("id")), sid)
    except (OSError, KeyError, TypeError):
        pass
    try:
        r = run_agentctl(["resume", ref, "-d", "--force"])
    except (OSError, subprocess.TimeoutExpired) as e:
        return 500, {"error": str(e)}
    out = (r.stdout or "").strip().splitlines()
    if r.returncode != 0 or not out:
        msg = (r.stderr or r.stdout).strip().splitlines()
        return 500, {"error": msg[-1] if msg else f"agentctl exited {r.returncode}"}
    parts = out[-1].split()  # "<what>  <agent id>  <name>"
    agent = parts[1] if len(parts) > 1 else ""
    log(f"continued {info['title']}")
    if agent:
        open_terminal(agent, info["title"])
    return 200, {"id": agent}


# --- Closing the tab ends the agent -----------------------------------------

# Agents with a tab opened here: id -> when it was last seen detached (None
# while a terminal shows it, 0 until one first does).
watched = {}
watched_lock = threading.Lock()
# Kept on disk: a restart of this service doesn't forget them.
WATCHED_FILE = os.path.expanduser("~/Library/Caches/agentsdeck-extras-watched.json")


def _save_watched():
    try:
        with open(WATCHED_FILE, "w") as f:
            json.dump(sorted(watched), f)
    except OSError:
        pass


def _load_watched():
    try:
        with open(WATCHED_FILE) as f:
            ids = json.load(f)
    except (OSError, ValueError):
        return
    with watched_lock:
        for aid in ids:
            if isinstance(aid, str):
                # Seen in a terminal before: closing it again ends the agent.
                watched.setdefault(aid, None)


def close_loop():
    """An agent whose iTerm tab was closed keeps running in tmux, unseen: stop
    it and take it off the deck once no terminal has shown it for a few
    seconds. Only agents a terminal showed at least once."""
    _load_watched()
    while True:
        time.sleep(3)
        with watched_lock:
            ids = dict(watched)
        if not ids:
            continue
        try:
            _, st = local("GET", "/v1/state")
        except OSError:
            continue
        agents = {a["id"]: a for a in (st or {}).get("agents", [])}
        now = time.time()
        for aid, since in ids.items():
            a = agents.get(aid)
            if a is None or a.get("status") == "exited":
                with watched_lock:
                    watched.pop(aid, None)
                    _save_watched()
                continue
            if a.get("attached"):
                since = None
            elif since is None:
                since = now
            elif since and now - since > 6:
                local("POST", f"/v1/agents/{aid}/dismiss")
                log(f"tab closed: stopped {a.get('title', aid)}")
                threading.Thread(target=_drop_ghost, args=(a, time.time()), daemon=True).start()
                with watched_lock:
                    watched.pop(aid, None)
                    _save_watched()
                continue
            with watched_lock:
                if aid in watched:
                    watched[aid] = since


PANES_PER_TAB = 4
LAST_PANE_FILE = os.path.expanduser("~/Library/Caches/agentsdeck-extras-pane.txt")
TMUX = next(
    (t for t in ("/opt/homebrew/bin/tmux", "/usr/local/bin/tmux", shutil.which("tmux") or "")
     if t and os.path.exists(t)),
    "tmux",
)


def _last_pane():
    """(session id, tty) of the last pane opened here, or (None, None)."""
    try:
        with open(LAST_PANE_FILE) as f:
            sid, _, tty = f.read().strip().partition("|")
            return sid or None, tty or None
    except OSError:
        return None, None


def _last_pane_set(sid, tty=""):
    try:
        with open(LAST_PANE_FILE, "w") as f:
            f.write(f"{sid or ''}|{tty or ''}")
    except OSError:
        pass


def _iterm_to_front(ttys, last_tty):
    """Brings iTerm up before its tabs are touched: with the panel full
    screen in its own Space, iTerm's AppleScript stalls (a split, a new tab)
    until its window is on screen again. iTerm's StealFocus escape, written
    to a tab showing an agent, switches to that window's Space; with none,
    LaunchServices opens iTerm."""
    for tty in ([last_tty] if last_tty in ttys else []) + ttys:
        try:
            with open(tty, "w") as f:
                f.write("\x1b]1337;StealFocus\x07")
            time.sleep(0.6)  # the Space switch
            return
        except OSError:
            continue
    try:
        subprocess.run(["open", "-a", "iTerm"], capture_output=True, timeout=10)
        time.sleep(0.6)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _agent_ttys():
    """The terminals showing one of the deck's agents now (tmux clients of
    agentctl's server): where to put the next one beside."""
    try:
        r = subprocess.run([TMUX, "-L", "agentsterm", "list-clients", "-F", "#{client_tty}"],
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return []
    return [t for t in r.stdout.split() if re.fullmatch(r"/dev/ttys\d+", t)]


def open_terminal(agent, title):
    """Shows the agent in iTerm (agentctl attach) and brings it to the front:
    as a new column next to the last agent opened here (like cmd-D), up to
    PANES_PER_TAB per tab, then in a new tab; a new window when there is
    none. Focus terminal on the deck has a terminal to bring up later."""
    if not re.fullmatch(r"[a-z0-9]{3,16}", agent):
        return False
    esc = lambda v: v.replace("\\", "\\\\").replace('"', '\\"')
    # A plain shell that then becomes the agent (exec: the pane closes when
    # you detach). Not `... with default profile command`: iTerm keeps that
    # command in the pane's profile and every cmd-D would attach the same agent.
    cmd = f"exec '{AGENTCTL}' attach {agent}"
    last_id, last_tty = _last_pane()
    last = esc(last_id or "")
    agent_ttys = _agent_ttys()
    ttys = "{" + ", ".join(f'"{t}"' for t in agent_ttys) + "}"
    _iterm_to_front(agent_ttys, last_tty)
    script = f"""
tell application "iTerm2"
  activate
  set s to missing value
  set lastId to "{last}"
  set agentTtys to {ttys}
  -- The tab of the last agent opened from here; else any tab already
  -- showing one of the deck's agents.
  set target to missing value
  set targetWin to missing value
  repeat with w in windows
    repeat with t in tabs of w
      if lastId is not "" and (count of (sessions of t whose id is lastId)) > 0 then
        set target to t
        set targetWin to w
        exit repeat
      end if
    end repeat
    if target is not missing value then exit repeat
  end repeat
  if target is missing value and (count of agentTtys) > 0 then
    repeat with w in windows
      repeat with t in tabs of w
        repeat with x in sessions of t
          if agentTtys contains (tty of x) then
            set target to t
            set targetWin to w
          end if
        end repeat
      end repeat
    end repeat
  end if
  -- Beside it, like cmd-D, up to {PANES_PER_TAB} per tab; then a new tab.
  if target is not missing value then
    if (count of sessions of target) < {PANES_PER_TAB} then
      tell (last session of target) to set s to (split vertically with default profile)
    else
      tell targetWin to set nt to (create tab with default profile)
      set s to current session of nt
    end if
    select targetWin
  end if
  if s is missing value then
    if (count of windows) = 0 then
      set w to (create window with default profile)
      set s to current session of w
    else
      tell current window
        set nt to (create tab with default profile)
        set s to current session of nt
      end tell
    end if
  end if
  tell s to write text "{esc(cmd)}"
  set name of s to "{esc(title)}"
  tell s to select
  activate
  return (id of s) & "|" & (tty of s)
end tell
"""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log(f"iTerm: {r.stderr.strip()}")
            return False
        sid, _, tty = r.stdout.strip().partition("|")
        _last_pane_set(sid, tty)
        with watched_lock:
            watched[agent] = 0
            _save_watched()
        return True
    except subprocess.TimeoutExpired:
        log("iTerm: no answer in 30s (opening a tab)")
        return False
    except (OSError, subprocess.TimeoutExpired) as e:
        log(f"iTerm: {e}")
        return False


def _agent(aid):
    _, st = local("GET", "/v1/state")
    return next((a for a in (st or {}).get("agents", []) if a.get("id") == aid), None)


CHAT_CHUNK = 1_500_000  # bytes of transcript per page of the chat


def _transcript_of(aid):
    """The transcript agentctl keeps for one of its agents (agents.json)."""
    try:
        with open(os.path.join(DECK, "agents.json")) as f:
            entries = json.load(f)
    except (OSError, ValueError):
        return None
    for e in entries if isinstance(entries, list) else []:
        if isinstance(e, dict) and (e.get("agent") or {}).get("id") == aid:
            t = e.get("transcript")
            if isinstance(t, str) and os.path.isfile(t):
                return t
            # agentctl guesses the file from the folder the agent runs in; a
            # conversation that began in another folder (cd'd since) stays in
            # that folder's file: find it by its session id.
            sid = e.get("sessionId")
            if isinstance(sid, str) and re.fullmatch(r"[0-9a-f-]{36}", sid):
                for base in CLAUDE_PROJECTS:
                    found = glob.glob(os.path.join(base, "*", sid + ".jsonl"))
                    if found:
                        return max(found, key=os.path.getmtime)
            return None
    # A session the deck only watches (started by hand in a terminal): not
    # in agents.json; agentctl knows its session id.
    sid = _session_id(aid)
    if sid:
        for base in CLAUDE_PROJECTS:
            found = glob.glob(os.path.join(base, "*", sid + ".jsonl"))
            if found:
                return max(found, key=os.path.getmtime)
    return None


def _session_id(aid):
    try:
        _, rows = local("GET", "/local/agents")
    except OSError:
        return None
    for r in rows or []:
        if (r.get("agent") or {}).get("id") == aid:
            sid = r.get("sessionId")
            if isinstance(sid, str) and re.fullmatch(r"[0-9a-f-]{36}", sid):
                return sid
    return None


def _session_tty(sid):
    """The terminal a hand-started Claude session runs in: Claude Code keeps
    sessions/<pid>.json (with the session id) beside projects/."""
    for base in CLAUDE_PROJECTS:
        for f in glob.glob(os.path.join(os.path.dirname(base), "sessions", "*.json")):
            try:
                with open(f) as fh:
                    j = json.load(fh)
            except (OSError, ValueError):
                continue
            if j.get("sessionId") != sid or not isinstance(j.get("pid"), int):
                continue
            try:
                tty = subprocess.run(["ps", "-o", "tty=", "-p", str(j["pid"])],
                                     capture_output=True, text=True, timeout=5).stdout.strip()
            except (OSError, subprocess.TimeoutExpired):
                continue
            if re.fullmatch(r"ttys\d+", tty):
                return "/dev/" + tty
    return None


def _type_in_iterm(tty, text):
    """Types a message into the iTerm tab on `tty` (a bracketed paste, then
    Enter): how the chat reaches a session started by hand in a terminal,
    which agentctl can only watch."""
    esc = lambda v: v.replace("\\", "\\\\").replace('"', '\\"')
    script = f"""
tell application "iTerm2"
  repeat with w in windows
    repeat with t in tabs of w
      repeat with x in sessions of t
        if tty of x is "{tty}" then
          tell x to write text ((ASCII character 27) & "[200~" & "{esc(text)}" & (ASCII character 27) & "[201~") newline no
          delay 0.3
          tell x to write text ""
          return "ok"
        end if
      end repeat
    end repeat
  end repeat
  return "none"
end tell
"""
    try:
        r = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.stdout.strip() == "ok"


def link_loop():
    """agentctl guesses an agent's transcript from the folder it runs in; a
    conversation that began elsewhere (and cd'd since) keeps writing to that
    first folder's file, so agentctl reads nothing: no title (/rename), no
    status, no context. Every 30 s, point the path it expects at the real file
    (a symlink; listings here skip links)."""
    while True:
        try:
            with open(os.path.join(DECK, "agents.json")) as f:
                entries = json.load(f)
        except (OSError, ValueError):
            entries = []
        for e in entries if isinstance(entries, list) else []:
            t, sid = (e.get("transcript"), e.get("sessionId")) if isinstance(e, dict) else (None, None)
            if not (isinstance(t, str) and isinstance(sid, str)) or os.path.lexists(t):
                continue
            if not re.fullmatch(r"[0-9a-f-]{36}", sid) or not t.endswith(sid + ".jsonl"):
                continue
            if not any(t.startswith(base + os.sep) for base in CLAUDE_PROJECTS):
                continue
            real = [f for base in CLAUDE_PROJECTS
                    for f in glob.glob(os.path.join(base, "*", sid + ".jsonl")) if not os.path.islink(f)]
            if len(real) != 1:
                continue
            try:
                os.makedirs(os.path.dirname(t), exist_ok=True)
                os.symlink(real[0], t)
                log(f"linked {(e.get('agent') or {}).get('title')}: {t} -> {real[0]}")
            except OSError as err:
                log(f"link {t}: {err}")
        time.sleep(30)


def _tool_line(name, inp):
    """A tool call in one line: what it ran or touched."""
    inp = inp if isinstance(inp, dict) else {}
    for k in ("command", "file_path", "path", "pattern", "url", "query", "description", "prompt", "skill"):
        v = inp.get(k)
        if isinstance(v, str) and v.strip():
            return f"{name}  {' '.join(v.split())[:200]}"
    return name


def _chat_messages(raw):
    """Transcript lines -> [{role, text, ts}]: your prompts, Claude's replies
    and its tool calls (one line each); tool output, meta and command
    wrappers left out."""
    out = []
    for line in raw.splitlines():
        try:
            j = json.loads(line)
        except ValueError:
            continue
        t = j.get("type")
        if t not in ("user", "assistant") or j.get("isMeta") or j.get("isSidechain"):
            continue
        content = (j.get("message") or {}).get("content")
        ts = j.get("timestamp")
        if t == "user":
            texts = [content] if isinstance(content, str) else [
                c.get("text", "") for c in content or [] if isinstance(c, dict) and c.get("type") == "text"
            ]
            for x in texts:
                x = (x or "").strip()
                if not x or x.startswith("<") or x.startswith("[Request interrupted"):
                    continue
                out.append({"role": "user", "text": x[:20000], "ts": ts})
            continue
        for c in content or []:
            if not isinstance(c, dict):
                continue
            if c.get("type") == "text" and (c.get("text") or "").strip():
                x = c["text"].strip()
                if out and out[-1]["role"] == "assistant":
                    out[-1]["text"] += "\n\n" + x
                else:
                    out.append({"role": "assistant", "text": x[:20000], "ts": ts})
            elif c.get("type") == "tool_use":
                out.append({"role": "tool", "text": _tool_line(c.get("name") or "tool", c.get("input")), "ts": ts})
    return out


def chat(aid, start=None, before=None):
    """(status, body) for GET /v1/chat/<agent>."""
    if not re.fullmatch(r"[a-z0-9]{3,16}", aid or ""):
        return 400, {"error": "which agent?"}
    path = _transcript_of(aid)
    if path is None:
        return 404, {"error": "no conversation for this agent"}
    size = os.path.getsize(path)
    if start is not None:  # what came after byte `start`
        lo, hi = min(max(start, 0), size), size
    else:  # the chunk that ends at `before` (or at the end)
        hi = size if before is None else min(max(before, 0), size)
        lo = max(0, hi - CHAT_CHUNK)
    with open(path, "rb") as f:
        f.seek(lo)
        data = f.read(hi - lo)
    if start is None and lo > 0:  # begin at a whole line
        cut = data.find(b"\n")
        lo, data = (lo + cut + 1, data[cut + 1:]) if cut >= 0 else (hi, b"")
    if not data.endswith(b"\n"):  # a line still being written
        cut = data.rfind(b"\n")
        hi, data = (lo + cut + 1, data[: cut + 1]) if cut >= 0 else (lo, b"")
    msgs = _chat_messages(data.decode("utf-8", "replace"))
    return 200, {"messages": msgs, "start": lo, "end": hi, "more": lo > 0}


def send_prompt(aid, text):
    """(status, body): types `text` into the agent now, or queues it until
    its turn ends when it is busy."""
    if not isinstance(aid, str) or not re.fullmatch(r"[a-z0-9]{3,16}", aid):
        return 400, {"error": "which agent?"}
    if not isinstance(text, str) or not text.strip():
        return 400, {"error": "empty message"}
    try:
        a = _agent(aid)
        if a is None:
            return 404, {"error": "no such agent on the deck"}
        if a.get("external") and a.get("tool") == "claude":
            # Started by hand in iTerm: typed into its tab (Claude queues a
            # message typed while it works).
            sid = _session_id(aid)
            tty = _session_tty(sid) if sid else None
            if tty and _type_in_iterm(tty, text):
                return 200, {"id": aid, "mode": "now"}
            return 502, {"error": "couldn't find its iTerm tab"}
        mode = "queue" if a.get("status") in ("running", "starting", "waiting") else "now"
        code, out = local("POST", f"/v1/agents/{aid}/prompt", {"text": text, "mode": mode})
    except OSError as e:
        return 502, {"error": f"agentctl: {e}"}
    if code not in (200, 202, 204):
        err = out.get("error") if isinstance(out, dict) else None
        return 502, {"error": err or f"agentctl said {code}"}
    return 200, {"id": aid, "mode": mode}


def _renamed_in(path, start, name):
    """Whether Claude wrote the custom title `name` after byte `start`."""
    want = json.dumps({"customTitle": name}, ensure_ascii=False, separators=(",", ":"))[1:-1].encode()
    try:
        with open(path, "rb") as f:
            f.seek(start)
            return want in f.read()
    except OSError:
        return False


def _append_title(path, title):
    """A custom-title line, as Claude writes for /rename, at the end of the
    transcript (one small append: safe beside Claude's own appends)."""
    sid = os.path.basename(os.path.realpath(path))[:-6]
    line = json.dumps({"type": "custom-title", "customTitle": title, "sessionId": sid},
                      ensure_ascii=False, separators=(",", ":")) + "\n"
    with open(os.path.realpath(path), "a", encoding="utf-8") as f:
        f.write(line)


def rename_agent(aid, name):
    """(status, body): `/rename <name>` into the agent, until Claude takes it."""
    if not isinstance(name, str):
        return 400, {"error": "which name?"}
    name = " ".join(name.split())[:80]
    if not name:
        return 400, {"error": "which name?"}
    try:
        a = _agent(aid) if isinstance(aid, str) else None
    except OSError:
        a = None
    # agents deck ignores a /rename equal to the folder name (older launches
    # used it as the title). Claude trims spaces and agentctl won't press
    # Enter on text it can't see typed, so: rename as asked, then add a title
    # line with a zero-width space at the end (looks the same, agents deck
    # takes it).
    same_as_folder = bool(a) and name == a.get("folder")
    path = _transcript_of(aid if isinstance(aid, str) else "")
    for attempt in range(3):
        start = os.path.getsize(path) if path else 0
        code, out = send_prompt(aid, f"/rename {name}")
        if code != 200 or out.get("mode") == "queue" or not path:
            return code, out  # an error, or busy: it goes in when the turn ends
        for _ in range(16):
            time.sleep(0.5)
            if _renamed_in(path, start, name):
                if same_as_folder:
                    _append_title(path, name + "\u200b")
                return 200, {"id": aid, "name": name}
        log(f"rename {aid}: Claude didn't take it (try {attempt + 1})")
        time.sleep(2)
    return 502, {"error": "Claude didn't take the new name: try again in a moment"}


def focus_agent(aid):
    """(status, body): brings an agent's terminal to the front; one no
    terminal shows gets a new iTerm tab (agentctl attach) instead of the
    deck's "not open in any terminal"."""
    if not isinstance(aid, str) or not re.fullmatch(r"[a-z0-9]{3,16}", aid):
        return 400, {"error": "which agent?"}
    try:
        a = _agent(aid)
        if a is None:
            return 404, {"error": "no such agent on the deck"}
        if a.get("attached") or a.get("external"):
            code, out = local("POST", f"/v1/agents/{aid}/focus")
            if code in (200, 204):
                return 200, {"id": aid}
            if a.get("external"):
                err = out.get("error") if isinstance(out, dict) else None
                return 502, {"error": err or f"agentctl said {code}"}
    except OSError as e:
        return 502, {"error": f"agentctl: {e}"}
    if open_terminal(aid, a.get("title") or aid):
        return 200, {"id": aid}
    return 500, {"error": "couldn't open a terminal for it"}


# --- Server ---------------------------------------------------------------


def paired(der, scopes=None):
    """True when this client certificate is a device the deck still trusts
    (in devices.json and not revoked), with one of [scopes] when given."""
    import hashlib

    fp = "sha256:" + ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
    try:
        with open(f"{DECK}/devices.json") as f:
            devices = json.load(f)
    except (OSError, ValueError):
        return False
    ok = any(
        d.get("certFingerprint", "").lower() == fp.lower()
        and not d.get("revoked")
        and (scopes is None or d.get("scope") in scopes)
        for d in devices
    )
    if not ok:
        log(f"refused: {fp[:23]}… not a paired device")
    return ok


class Handler(BaseHTTPRequestHandler):
    def _allowed(self, scopes=None):
        """The panel on this Mac (unix socket, only this user can open it), or
        a paired device presenting its certificate."""
        if getattr(self.server, "local", False):
            return True
        return paired(self.request.getpeercert(binary_form=True) or b"", scopes=scopes)

    timeout = 10

    def setup(self):
        # The TLS handshake here, in this request's thread, not in accept().
        self.request.settimeout(self.timeout)
        if hasattr(self.request, "do_handshake"):  # not on the local socket
            self.request.do_handshake()
        super().setup()

    def _json(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if not self._allowed():
            self.send_error(403)
            return
        url = urllib.parse.urlsplit(self.path)
        query = urllib.parse.parse_qs(url.query)
        if url.path == "/v1/extras":
            with lock:
                snap = json.loads(json.dumps(state))
            self._json(200, snap)
        elif url.path == "/v1/projects":
            self._json(200, {"root": PROJECTS, "projects": projects()})
        elif url.path == "/v1/sessions":
            # ?folder=<name>: only that folder of ~/projetos, all of them.
            folder = (query.get("folder") or [None])[0]
            if folder:
                self._json(200, {"sessions": sessions(limit=0, project=folder)})
            else:
                self._json(200, {"sessions": sessions()})
        elif url.path == "/v1/search":
            q = ((query.get("q") or [""])[0]).strip()[:200]
            folder = (query.get("folder") or [None])[0]
            if len(q) < 2:
                self._json(200, {"q": q, "sessions": [], "total": 0})
            else:
                rows, total = search(q, project=folder)
                self._json(200, {"q": q, "sessions": rows, "total": total})
        elif url.path.startswith("/v1/chat/"):
            num = lambda k: int(query[k][0]) if (query.get(k) or [""])[0].isdigit() else None
            code, out = chat(url.path.rsplit("/", 1)[1], start=num("from"), before=num("before"))
            self._json(code, out)
        elif url.path.startswith("/v1/sessions/"):
            info = session(url.path.rsplit("/", 1)[1])
            if info is None:
                self._json(404, {"error": "no such session"})
            else:
                self._json(200, info)
        else:
            self.send_error(404)

    def _body(self, limit=4096):
        """The request body, sent with Content-Length or chunked."""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            out = b""
            while len(out) <= limit:
                size = int(self.rfile.readline().split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline()
                    break
                out += self.rfile.read(size)
                self.rfile.readline()
            return out[:limit]
        n = min(int(self.headers.get("Content-Length") or 0), limit)
        return self.rfile.read(n)

    def do_POST(self):
        if not self._allowed(scopes=("act", "admin")):
            self.send_error(403)
            return
        if self.path not in ("/v1/new", "/v1/resume", "/v1/stop", "/v1/focus", "/v1/prompt", "/v1/rename",
                             "/v1/accounts/use", "/v1/accounts/login"):
            self.send_error(404)
            return
        try:
            body = json.loads(self._body(limit=65536) or b"{}")
        except ValueError:
            self._json(400, {"error": "bad json"})
            return
        if not isinstance(body, dict):
            body = {}
        if self.path == "/v1/new":
            code, out = start_agent(body.get("name"), create=body.get("create") is True)
        elif self.path == "/v1/stop":
            code, out = stop_agent(body.get("id"))
        elif self.path == "/v1/focus":
            code, out = focus_agent(body.get("id"))
        elif self.path == "/v1/prompt":
            code, out = send_prompt(body.get("id"), body.get("text"))
        elif self.path == "/v1/rename":
            code, out = rename_agent(body.get("id"), body.get("name"))
        elif self.path == "/v1/accounts/use":
            code, out = use_account(body.get("id"))
        elif self.path == "/v1/accounts/login":
            aid = body.get("id")
            code, out = login_account(aid if isinstance(aid, str) and aid else None)
        else:
            code, out = resume_session(body.get("id"))
        self._json(code, out)

    def log_message(self, *args):
        pass


def tls_context():
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    ctx.load_cert_chain(f"{DECK}/server-cert.pem", f"{DECK}/server-key.pem")
    ctx.verify_mode = ssl.CERT_REQUIRED
    ctx.load_verify_locations(cafile=f"{DECK}/ca.pem")
    return ctx


class Server(ThreadingHTTPServer):
    daemon_threads = True

    def handle_error(self, request, client_address):
        pass  # failed handshakes (unpaired clients, port scans): nothing to log


class LocalServer(ThreadingUnixStreamServer):
    """The same API on a unix socket next to agentctl's, for the panel app on
    this Mac: no TLS, no certificate; the socket is only this user's."""
    daemon_threads = True
    local = True

    def handle_error(self, request, client_address):
        pass


LOCAL_SOCK = os.path.join(DECK, "extras.sock")


def serve_local():
    try:
        os.unlink(LOCAL_SOCK)
    except FileNotFoundError:
        pass
    old = os.umask(0o077)
    try:
        srv = LocalServer(LOCAL_SOCK, Handler)
    finally:
        os.umask(old)
    os.chmod(LOCAL_SOCK, 0o600)
    log(f"serving on {LOCAL_SOCK}")
    srv.serve_forever()


def main():
    threading.Thread(target=ai_loop, daemon=True).start()
    threading.Thread(target=cpu_loop, daemon=True).start()
    threading.Thread(target=worked_loop, daemon=True).start()
    # close_loop (closing an agent's tab took it off the deck) is off: as in
    # agents deck itself, a closed tab only stops showing the agent; it keeps
    # running, and an ended one stays on the deck to resume until you stop it.
    threading.Thread(target=serve_local, daemon=True).start()
    threading.Thread(target=link_loop, daemon=True).start()
    threading.Thread(target=said_loop, daemon=True).start()
    if not os.path.exists(os.path.join(DECK, "server-cert.pem")):
        # No paired devices (no tablet): the Mac's panel only needs the
        # local socket.
        log(f"projects in {PROJECTS}; transcripts in {', '.join(CLAUDE_PROJECTS)}")
        log("no device listener certificate: serving on the local socket only")
        while True:
            time.sleep(3600)
    srv = Server(("0.0.0.0", PORT), Handler)
    srv.socket = tls_context().wrap_socket(
        srv.socket, server_side=True, do_handshake_on_connect=False
    )
    log(f"serving on :{PORT}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
