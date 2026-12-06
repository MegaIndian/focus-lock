"""Focus Lock: blocks distracting sites and apps while you should be working.

Runs as a background service (SYSTEM on Windows, root on macOS) and, while a
focus block is on:
  - points the sites in config.json at 0.0.0.0 in the hosts file (every browser),
  - adds them to Chrome's and Edge's URLBlocklist policy (Windows; blocks at once
    in open Chrome windows, shows Chrome's "blocked" page),
  - closes the apps in config.json every few seconds.
Focus blocks come from the weekly schedule in config.json or from "Focus now".
Stopping early takes a typed sentence and a wait (stop_wait_minutes).

  python focus_lock.py install      copy to this computer and start the service (asks for admin)
                                    (the window's Update button reruns this from the same folder)
  python focus_lock.py uninstall    remove everything and unblock (asks for admin)
  python focus_lock.py ui           the small window: status, Focus now, Stop early
  python focus_lock.py start 50     focus for 50 minutes
  python focus_lock.py start 2h --mode Editing   focus mode: opens its app, keeps it in front
  python focus_lock.py guard        the per-user part that keeps a mode's app in front
  python focus_lock.py stop         ask to stop (unlocks after the wait)
  python focus_lock.py status       print status
  FocusLock.exe update              install the newest release now (the service also does it by itself)
  python focus_lock.py selftest     run the blocking logic on a scratch hosts file
  python focus_lock.py daemon       the service loop (the scheduled task runs this)

Standard library only. Python 3.8+.
"""
import csv
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

IS_WIN = os.name == "nt"
IS_MAC = sys.platform == "darwin"
# Packaged app (PyInstaller): FocusLock.exe runs every part (window, service, guard); bundled files sit in _MEIPASS.
FROZEN = bool(getattr(sys, "frozen", False))
HERE = Path(getattr(sys, "_MEIPASS", None) or Path(__file__).resolve().parent)
__version__ = "1.0.0"
RELEASES_URL = "https://github.com/MegaIndian/focus-lock/releases/latest"
RELEASES_API = "https://api.github.com/repos/MegaIndian/focus-lock/releases/latest"
DOWNLOAD_PREFIX = "https://github.com/MegaIndian/focus-lock/releases/download/"
SETUP_NAME = "FocusLockSetup.exe"
UPDATE_TASK = "Focus Lock Update"
UPDATE_EVERY = 3600  # the service looks for a new release this often, 2 minutes after it starts,
CHECK_ON_OPEN = 300  # and when the window opens if its last look is older than this (seconds)
TASK_NAME = "Focus Lock"
MAC_LABEL = "com.focuslock.daemon"
MARK_BEGIN = "# >>> Focus Lock (managed, do not edit) >>>"
MARK_END = "# <<< Focus Lock <<<"
LOOP_SECONDS = 5
WAKE_SECONDS = 0.1  # how often the service looks for a click from the window between full passes
POLICY_KEYS = [r"SOFTWARE\Policies\Google\Chrome\URLBlocklist",
               r"SOFTWARE\Policies\Microsoft\Edge\URLBlocklist"]
DAYS = ["mon", "tue", "wed", "thu", "fri", "sat", "sun"]


# ---------------------------------------------------------------- paths

def home_dir():
    if IS_WIN:
        return Path(os.environ.get("ProgramData", r"C:\ProgramData")) / "FocusLock"
    if IS_MAC:
        return Path("/Library/Application Support/FocusLock")
    return Path("/var/lib/focuslock")


def hosts_path():
    if IS_WIN:
        return Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "drivers" / "etc" / "hosts"
    return Path("/etc/hosts")


HOME = home_dir()
CONFIG = HOME / "config.json"
UPDATE_DIR = HOME / "update"


def src_config(folder=None):
    """The config next to this script (or in `folder`): your config.json, else the shipped config.example.json."""
    folder = Path(folder) if folder else HERE
    mine = folder / "config.json"
    return mine if mine.exists() else folder / "config.example.json"


# ---------------------------------------------------------------- updates: the window's Update button

def installed_info_path():
    return HOME / "installed.json"  # written by install: where it came from and what was copied


def file_sha(path):
    import hashlib
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def update_check(source=None):
    """('new' | 'same' | 'nosource' | 'offline', source folder). Reads the folder Focus Lock was installed from."""
    info = read_json(installed_info_path(), {})
    src = Path(source) if source else (Path(info["source"]) if info.get("source") else None)
    if not src:
        return "nosource", None
    try:
        new = file_sha(src / "focus_lock.py")
        cfg = src_config(src)
        new_cfg = file_sha(cfg) if cfg.exists() else None
    except OSError:
        return "offline", src
    same = new == info.get("sha") and new_cfg == info.get("cfg_sha")
    return ("same" if same else "new"), src


def ver_tuple(v):
    return tuple(int(x) for x in str(v).lstrip("vV").split(".") if x.isdigit())


def latest_release(timeout=15):
    """(version, setup asset or None) of the newest GitHub release."""
    import urllib.request
    req = urllib.request.Request(RELEASES_API, headers={"Accept": "application/vnd.github+json",
                                                        "User-Agent": "FocusLock"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        rel = json.loads(r.read().decode("utf-8"))
    asset = next((a for a in rel.get("assets", []) if a.get("name") == SETUP_NAME), None)
    return rel.get("tag_name", "").lstrip("vV"), asset


def release_check():
    """Packaged app: ('new' | 'same' | 'offline', None) against the newest GitHub release tag."""
    try:
        latest, _ = latest_release(timeout=8)
        return ("new" if ver_tuple(latest) > ver_tuple(__version__) else "same"), None
    except Exception:  # noqa: BLE001  (offline)
        return "offline", None


# ---------------------------------------------------------------- auto-update (packaged app, Windows)
# The SYSTEM service downloads the newest FocusLockSetup.exe from this repo's GitHub releases, checks its size
# and SHA-256 against the release, and runs it silently from its own one-shot task (the installer stops the
# service and the window, so it can't be their child). The new service then restarts the guard and, if the
# window was open, the guard reopens it. Sites stay blocked throughout (hosts file); a session carries on.

def download_setup(asset):
    import hashlib
    import urllib.request
    url = asset.get("browser_download_url", "")
    if not url.startswith(DOWNLOAD_PREFIX):
        raise ValueError(f"unexpected download address {url}")
    UPDATE_DIR.mkdir(parents=True, exist_ok=True)
    dest, part = UPDATE_DIR / SETUP_NAME, UPDATE_DIR / (SETUP_NAME + ".part")
    h, n = hashlib.sha256(), 0
    req = urllib.request.Request(url, headers={"User-Agent": "FocusLock"})
    with urllib.request.urlopen(req, timeout=60) as r, open(part, "wb") as f:
        while True:
            chunk = r.read(1 << 16)
            if not chunk:
                break
            h.update(chunk)
            n += len(chunk)
            f.write(chunk)
    want = (asset.get("digest") or "").lower()
    if n != asset.get("size") or (want.startswith("sha256:") and want[7:] != h.hexdigest()) \
            or part.read_bytes()[:2] != b"MZ":
        part.unlink()
        raise ValueError("the download didn't match the release (size or checksum)")
    os.replace(part, dest)
    return dest


def run_setup(dest, version, reopen_ui):
    """Start the installer from a one-shot SYSTEM task, outside the service's own task."""
    write_json(UPDATE_DIR / "pending.json", {"version": version, "from": __version__,
                                            "reopen_ui": reopen_ui, "at": iso(now())})
    xml = UPDATE_XML.format(cmd=xml_escape(str(dest)),
                            args=xml_escape(f'/VERYSILENT /SUPPRESSMSGBOXES /NORESTART /LOG="{UPDATE_DIR / "setup.log"}"'),
                            wd=xml_escape(str(UPDATE_DIR)))
    xf = UPDATE_DIR / "update-task.xml"
    xf.write_text(xml, encoding="utf-16")
    r = run(["schtasks", "/Create", "/TN", UPDATE_TASK, "/XML", str(xf), "/F"])
    if r.returncode or run(["schtasks", "/Run", "/TN", UPDATE_TASK]).returncode:
        (UPDATE_DIR / "pending.json").unlink()
        raise RuntimeError("could not start the installer: " + (r.stderr or r.stdout or "").strip())


def finish_update(upd):
    """Service start: an update just ran (or a pending one is stuck). Tidy up, restart the guard, reopen the window."""
    pf = UPDATE_DIR / "pending.json"
    p = read_json(pf, None)
    if not p:
        return
    done = ver_tuple(__version__) >= ver_tuple(p.get("version"))
    age = (now() - parse(p["at"])).total_seconds() if p.get("at") else 1e9
    if not done and age < 600:
        return  # the installer is still on its way (it stops this service soon)
    try:
        pf.unlink()
    except OSError:
        pass
    run(["schtasks", "/Delete", "/TN", UPDATE_TASK, "/F"])
    for f in (SETUP_NAME, "update-task.xml"):
        try:
            (UPDATE_DIR / f).unlink()
        except OSError:
            pass
    if done:
        upd.update(state=None, error=None, latest=__version__)
        if p.get("reopen_ui"):
            try:
                (REQUESTS / REOPEN_FLAG).write_text(iso(now()), encoding="utf-8")
            except OSError:
                pass
        run(["schtasks", "/Run", "/TN", GUARD_TASK])  # the installer stopped it; it reopens the window too
    else:
        tail = ""
        try:
            tail = (UPDATE_DIR / "setup.log").read_text(encoding="utf-8", errors="replace").strip().splitlines()[-1]
        except (OSError, IndexError):
            pass
        upd.update(state="failed", error=f"The installer for {p.get('version')} didn't finish. {tail}".strip())
        note_error("update: " + upd["error"])


def auto_update(upd, status, forced, check=False):
    """Service loop, every pass: start a check or an install in the background when it's time."""
    if not (FROZEN and IS_WIN) or "-" in __version__ or upd.get("thread") and upd["thread"].is_alive():
        return  # (a dev build from CI never replaces itself)
    if upd.get("state") == "installing":
        finish_update(upd)  # still here 10 minutes later: the installer failed
        return
    newer = upd.get("latest") and ver_tuple(upd["latest"]) > ver_tuple(__version__)
    due = time.time() - upd.get("checked", 0) > (CHECK_ON_OPEN if check else UPDATE_EVERY)
    install_now = newer and (forced or not status.get("active")) and upd.get("state") != "failed"
    if not (forced or due or install_now):
        return

    def work():
        try:
            if forced or due or not upd.get("asset"):
                upd["state"] = "checking" if forced else upd.get("state")
                upd["latest"], upd["asset"] = latest_release()
                upd["checked"] = time.time()
                upd["state"] = None
            if not (upd["asset"] and ver_tuple(upd["latest"]) > ver_tuple(__version__)):
                return
            if status.get("active") and not forced:
                return  # never in the middle of a session unless he clicked Update
            upd["state"] = "downloading"
            dest = download_setup(upd["asset"])
            ui_open = not beat_quiet(UI_BEAT, 15)
            upd["state"] = "installing"
            run_setup(dest, upd["latest"], ui_open)
            upd["error"] = None
        except Exception as e:  # noqa: BLE001  (offline: try again next time)
            upd["state"] = "failed" if forced or upd.get("state") in ("downloading", "installing") else None
            upd["error"] = str(e) or repr(e)
            upd["checked"] = time.time()
    import threading
    upd["thread"] = threading.Thread(target=work, daemon=True)
    upd["thread"].start()

STATE = HOME / "state.json"
STATUS = HOME / "status.json"
REQUESTS = HOME / "requests"
LOG = HOME / "sessions.csv"
ERRLOG = HOME / "errors.log"


# ---------------------------------------------------------------- small helpers

def now():
    return dt.datetime.now()


def iso(t):
    return t.isoformat(timespec="seconds") if t else None


def parse(s):
    return dt.datetime.fromisoformat(s) if s else None


def read_json(path, default):
    for _ in range(5):
        try:
            return json.loads(Path(path).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return default
        except (PermissionError, json.JSONDecodeError):
            time.sleep(0.1)
    return default


def write_json(path, data):
    path = Path(path)
    tmp = path.with_name(path.name + "." + uuid.uuid4().hex[:6] + ".tmp")
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    for _ in range(20):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            time.sleep(0.05)
    tmp.unlink(missing_ok=True)


def note_error(msg):
    try:
        with open(ERRLOG, "a", encoding="utf-8") as f:
            f.write(f"{iso(now())} {msg}\n")
    except OSError:
        pass


def run(cmd, **kw):
    flags = 0x08000000 if IS_WIN else 0  # CREATE_NO_WINDOW
    return subprocess.run(cmd, capture_output=True, text=True, creationflags=flags, **kw)


def hm(t):
    """'3:05 PM', not '03:05 PM'."""
    return t.strftime("%I:%M %p").lstrip("0")


def fmt_minutes(seconds):
    m = max(0, int(round(seconds / 60)))
    return f"{m // 60} h {m % 60:02d} min" if m >= 60 else f"{m} min"


# ---------------------------------------------------------------- config and schedule

KNOWN_GROUPS = [
    ("YouTube", ["youtube.com", "youtu.be"], []),
    ("TikTok", ["tiktok.com", "vm.tiktok.com"], []),
    ("Instagram", ["instagram.com"], []),
    ("Reddit", ["reddit.com", "old.reddit.com"], []),
    ("X / Twitter", ["x.com", "twitter.com"], []),
    ("Twitch", ["twitch.tv"], []),
    ("Netflix", ["netflix.com"], []),
    ("9gag", ["9gag.com"], []),
    ("Discord", ["discord.com", "discordapp.com"], ["Discord.exe"]),
    ("Steam", ["steampowered.com", "store.steampowered.com", "steamcommunity.com"], ["steam.exe", "steamwebhelper.exe"]),
    ("Epic Games", ["epicgames.com"], ["EpicGamesLauncher.exe"]),
]


def groups_from_lists(sites, apps):
    """Old configs had flat sites/apps lists: turn them into tickable groups."""
    sites, apps = [x for x in sites if x and not x.startswith("#")], list(apps)
    out = []
    for name, gs, ga in KNOWN_GROUPS:
        if any(x in sites for x in gs) or any(a.lower() in [y.lower() for y in apps] for a in ga):
            out.append({"name": name, "sites": gs, "apps": ga, "on": True})
            sites = [x for x in sites if x not in gs]
            apps = [a for a in apps if a.lower() not in [y.lower() for y in ga]]
    out += [{"name": x, "sites": [x], "apps": [], "on": True} for x in sites]
    out += [{"name": a, "sites": [], "apps": [a], "on": True} for a in apps]
    return out


def default_presets(groups):
    names = [g["name"] for g in groups]
    return {"Deep work": names, "Light": [n for n in names if n != "Discord"]}


def matching_preset(cfg_or_status):
    on = sorted(g["name"] for g in cfg_or_status.get("groups", []) if g.get("on", True))
    for name, names in (cfg_or_status.get("presets") or {}).items():
        known = {g["name"] for g in cfg_or_status.get("groups", [])}
        if sorted(n for n in names if n in known) == on:
            return name
    return None


def derive(cfg):
    """sites/apps = what the ticked groups block."""
    on = [g for g in cfg["groups"] if g.get("on", True)]
    cfg["sites"] = [x for g in on for x in g.get("sites", [])]
    cfg["apps"] = [x for g in on for x in g.get("apps", [])]
    return cfg


def load_config(path=None):
    cfg = read_json(path or CONFIG, None)
    if cfg is None:
        cfg = read_json(src_config(), {})
    if "groups" not in cfg:
        cfg["groups"] = groups_from_lists(cfg.get("sites", []), cfg.get("apps", []))
    if not cfg.get("presets"):
        cfg["presets"] = default_presets(cfg["groups"])
    derive(cfg)
    cfg.setdefault("schedule", [])
    cfg.setdefault("stop_wait_minutes", 10)
    cfg.setdefault("stop_phrase", "I am choosing to stop focusing")
    cfg.setdefault("max_focus_minutes", 720)
    cfg.setdefault("modes", [])
    cfg.setdefault("never_block", list(NEVER_BLOCK_DEFAULT))
    cfg["pomodoro"] = pomo_clean(cfg.get("pomodoro"), int(cfg["max_focus_minutes"]))
    return cfg


def find_mode(cfg, name):
    return next((m for m in cfg.get("modes", []) if m.get("name") == name), None) if name else None


# ---------------------------------------------------------------- pomodoro: focus, break, repeat

# Sahil, 2026-12-06: "25 minutes on, 5 minutes off ... or the person can decide."
POMO_DEFAULT = {"work": 25, "short_break": 5, "long_break": 15, "long_every": 4, "rounds": 4,
                "free_breaks": False}
POMO_LIMITS = {"work": (1, 180), "short_break": (1, 60), "long_break": (1, 120), "long_every": (1, 12),
               "rounds": (1, 24)}


def pomo_clean(p, max_minutes=720):
    """Whole numbers inside the limits; rounds cut so the whole run fits in max_focus_minutes."""
    out = dict(POMO_DEFAULT)
    for k, (lo, hi) in POMO_LIMITS.items():
        try:
            out[k] = max(lo, min(hi, int((p or {}).get(k, out[k]))))
        except (TypeError, ValueError):
            pass
    out["free_breaks"] = bool((p or {}).get("free_breaks", out["free_breaks"]))
    while out["rounds"] > 1 and pomo_total(out) > max_minutes:
        out["rounds"] -= 1
    return out


def pomo_plan(p):
    """[(phase, minutes, round)] from the first focus to the last: no break after the last round."""
    segs = []
    for r in range(1, p["rounds"] + 1):
        segs.append(("focus", p["work"], r))
        if r < p["rounds"]:
            segs.append(("break", p["long_break"] if r % p["long_every"] == 0 else p["short_break"], r))
    return segs


def pomo_total(p):
    return sum(m for _, m, _ in pomo_plan(p))


def pomo_phase(p, t):
    """Where a running pomodoro (p has 'start') is at time t: phase, round, rounds, phase_end, long."""
    at = parse(p.get("start"))
    if not at:
        return None
    for phase, mins, r in pomo_plan(p):
        end = at + dt.timedelta(minutes=mins)
        if t < end:
            return {"phase": phase, "round": r, "rounds": p["rounds"], "phase_end": iso(end),
                    "long": phase == "break" and mins == p["long_break"] and r % p["long_every"] == 0,
                    "free_breaks": p.get("free_breaks", False)}
        at = end
    return None  # past the last round: plain focus (the session was made longer)


def pomo_label(p):
    return f"pomodoro {p['rounds']}x{p['work']}/{p['short_break']}"


def domains(cfg):
    out = []
    for s in cfg["sites"]:
        s = s.strip().lower()
        if not s or s.startswith("#"):
            continue
        out.append(s)
        if s.count(".") == 1:  # bare domain: also www. and m.
            out += ["www." + s, "m." + s]
    seen, result = set(), []
    for d in out:
        if d not in seen:
            seen.add(d)
            result.append(d)
    return result


def day_set(spec):
    spec = spec.strip().lower()
    if spec in ("daily", "every day", "all"):
        return set(range(7))
    if spec in ("weekdays",):
        return set(range(5))
    if spec in ("weekends",):
        return {5, 6}
    result = set()
    for part in spec.split(","):
        part = part.strip()[:7]
        if "-" in part:
            a, b = [p.strip()[:3] for p in part.split("-", 1)]
            i, j = DAYS.index(a), DAYS.index(b)
            k = i
            while True:
                result.add(k)
                if k == j:
                    break
                k = (k + 1) % 7
        elif part:
            result.add(DAYS.index(part[:3]))
    return result


def scheduled_block(cfg, t):
    """(start, end) of the schedule block covering time t, or None."""
    for b in cfg["schedule"]:
        if b.get("off"):
            continue
        if t.weekday() not in day_set(b.get("days", "daily")):
            continue
        h1, m1 = map(int, b["from"].split(":"))
        h2, m2 = map(int, b["to"].split(":"))
        start = t.replace(hour=h1, minute=m1, second=0, microsecond=0)
        end = t.replace(hour=h2, minute=m2, second=0, microsecond=0)
        if end <= start:
            end += dt.timedelta(days=1)
        if start <= t < end:
            return start, end
    return None


def next_block(cfg, t):
    for i in range(0, 8 * 24 * 4):
        probe = (t + dt.timedelta(minutes=15 * i)).replace(second=0, microsecond=0)
        blk = scheduled_block(cfg, probe)
        if blk and blk[0] > t:
            return blk
    return None


# ---------------------------------------------------------------- decision

def decide(cfg, st, t):
    """Apply pending stop and work out whether focus is on. Mutates st."""
    stop_at = parse(st.get("stop_at"))
    if stop_at and t >= stop_at:
        st["manual_until"] = None
        blk = scheduled_block(cfg, t)
        st["skip_until"] = iso(blk[1]) if blk else st.get("skip_until")
        st["stop_at"] = None
        st["ended_early"] = True
    manual_until = parse(st.get("manual_until"))
    if manual_until and manual_until <= t:
        st["manual_until"] = manual_until = None
    skip_until = parse(st.get("skip_until"))
    blk = scheduled_block(cfg, t)
    if blk and skip_until and skip_until >= blk[1]:
        blk = None
    ends = []
    kind = []
    if manual_until:
        ends.append(manual_until)
        kind.append("focus now")
    if blk:
        ends.append(blk[1])
        kind.append("schedule")
    if not ends:
        st["stop_at"] = None  # a stop asked for a block that already ended
    return (bool(ends), max(ends) if ends else None, " + ".join(kind))


def handle_requests(cfg, st, t):
    if not REQUESTS.is_dir():
        return
    for f in sorted(REQUESTS.glob("*.json")):
        req = read_json(f, {})
        try:
            f.unlink()
        except OSError:
            pass
        act = req.get("action")
        if act == "update_now":
            st["update_now"] = True
        elif act == "check_update":
            st["check_update"] = True  # the window just opened: look at GitHub if the last look is old
        elif act == "start" and req.get("pomodoro") is not None:
            cur = parse(st.get("manual_until"))
            if (cur and cur > t) or st.get("session_start"):
                st["refused"] = "A Pomodoro can start once this focus session ends"
                continue
            p = pomo_clean(req["pomodoro"], int(cfg["max_focus_minutes"]))
            cfg["pomodoro"] = dict(p)  # remembered for next time
            st["config_dirty"] = True
            st["pomo"] = {**p, "start": iso(t)}
            st["manual_until"] = iso(t + dt.timedelta(minutes=pomo_total(p)))
            st["stop_at"] = None
            want = req.get("mode")
            st["mode"] = want if want and find_mode(cfg, want) else None
        elif act == "start":
            mins = max(1, min(int(req.get("minutes", 25)), int(cfg["max_focus_minutes"])))
            until = t + dt.timedelta(minutes=mins)
            cur = parse(st.get("manual_until"))
            st["manual_until"] = iso(max(until, cur) if cur and cur > t else until)
            st["stop_at"] = None
            want = req.get("mode")
            if want and find_mode(cfg, want):
                if st.get("mode") and st["mode"] != want:
                    st["refused"] = f"Still in {st['mode']} until this session ends"
                else:
                    st["mode"] = want
        elif act == "add_mode":
            name = (req.get("name") or "").strip()[:40]
            path = (req.get("path") or "").strip()
            if not name or not path:
                continue
            m = find_mode(cfg, name)
            if m and st.get("session_start") and st.get("mode") == name:
                st["refused"] = f"{name} can't change during its own session"
                continue
            if not m:
                m = {"name": name, "allow": ["explorer.exe", "Finder"]}
                cfg["modes"].append(m)
            m["windows" if IS_WIN else "mac"] = path
            m["app_name"] = req.get("app_name") or m.get("app_name") or app_label(path)
            st["config_dirty"] = True
        elif act == "remove_mode":
            m = find_mode(cfg, req.get("name"))
            if not m:
                continue
            if st.get("mode") == m["name"]:
                st["refused"] = f"{m['name']} is on until this session ends"
                continue
            cfg["modes"].remove(m)
            st["config_dirty"] = True
        elif act == "never_add":
            name = app_label((req.get("name") or "").strip())[:60]
            if not name:
                continue
            if st.get("session_start"):
                st["refused"] = f"{name} can be added to Never blocked once this focus session ends"
                continue
            if app_key(name) not in {app_key(x) for x in cfg["never_block"]}:
                cfg["never_block"].append(name)
                st["config_dirty"] = True
        elif act == "never_remove":
            k = app_key(req.get("name") or "")
            keep = [x for x in cfg["never_block"] if app_key(x) != k]
            if len(keep) != len(cfg["never_block"]):
                cfg["never_block"] = keep
                st["config_dirty"] = True
        elif act == "stop":
            if req.get("phrase", "").strip().lower() != cfg["stop_phrase"].strip().lower():
                continue
            if not st.get("stop_at"):
                st["stop_at"] = iso(t + dt.timedelta(minutes=int(cfg["stop_wait_minutes"])))
                st["stops_asked"] = st.get("stops_asked", 0) + 1
        elif act == "cancel_stop":
            st["stop_at"] = None
        elif act == "add_site":
            site = clean_site(req.get("site", ""))
            if not site:
                continue
            g = next((g for g in cfg["groups"] if site in g.get("sites", []) or g["name"] == site), None)
            if g:
                g["on"] = True
            else:
                cfg["groups"].append({"name": site, "sites": [site], "apps": [], "on": True})
                for names in cfg["presets"].values():  # a new distraction belongs in every set
                    names.append(site)
            st["config_dirty"] = True
        elif act in ("toggle", "remove", "remove_site"):
            name = req.get("name") or clean_site(req.get("site", ""))
            g = next((g for g in cfg["groups"] if g["name"] == name or name in g.get("sites", [])), None)
            if not g:
                continue
            loosen = act != "toggle" or not req.get("on")
            if loosen and st.get("session_start") and g.get("on", True):
                st["refused"] = f"{g['name']} stays blocked until this focus session ends"
                continue
            if act == "toggle":
                g["on"] = bool(req.get("on"))
            else:
                cfg["groups"].remove(g)
                for names in cfg["presets"].values():
                    if g["name"] in names:
                        names.remove(g["name"])
            st["config_dirty"] = True
        elif act == "apply_preset":
            names = cfg["presets"].get(req.get("name"))
            if names is None:
                continue
            kept = []
            for g in cfg["groups"]:
                want = g["name"] in names
                if not want and g.get("on", True) and st.get("session_start"):
                    kept.append(g["name"])  # can only add blocks mid-session
                    continue
                g["on"] = want
            if kept:
                st["refused"] = ", ".join(kept) + " stay blocked until this focus session ends"
            st["config_dirty"] = True
        elif act == "save_preset":
            name = " ".join(str(req.get("name", "")).split())[:30]
            if not name:
                continue
            cfg["presets"][name] = [g["name"] for g in cfg["groups"] if g.get("on", True)]
            st["config_dirty"] = True
        elif act == "delete_preset":
            if cfg["presets"].pop(req.get("name"), None) is not None:
                st["config_dirty"] = True
        derive(cfg)


def clean_site(s):
    """'https://www.YouTube.com/watch?v=1' -> 'youtube.com'."""
    s = s.strip().lower()
    if "://" in s:
        s = s.split("://", 1)[1]
    s = s.split("/", 1)[0].split("?", 1)[0].split(":", 1)[0]
    for pre in ("www.", "m.", "mobile."):
        if s.startswith(pre) and s.count(".") >= 2:
            s = s[len(pre):]
    if "." not in s or any(c not in "abcdefghijklmnopqrstuvwxyz0123456789.-" for c in s):
        return ""
    return s


# ---------------------------------------------------------------- blocking: hosts

def hosts_block(names):
    lines = [MARK_BEGIN]
    for d in names:
        lines.append(f"0.0.0.0 {d}")
        lines.append(f":: {d}")
    lines.append(MARK_END)
    return lines


def strip_section(text):
    out, inside = [], False
    for line in text.splitlines():
        if line.strip() == MARK_BEGIN:
            inside = True
            continue
        if line.strip() == MARK_END:
            inside = False
            continue
        if not inside:
            out.append(line)
    while out and not out[-1].strip():
        out.pop()
    return out


def set_hosts(names, path=None):
    """Make the hosts file hold exactly our block for names (none = removed). True if changed."""
    path = Path(path or hosts_path())
    raw = path.read_bytes() if path.exists() else b""
    text = raw.decode("utf-8", errors="replace")
    nl = "\r\n" if "\r\n" in text or (IS_WIN and not text) else "\n"
    lines = strip_section(text)
    if names:
        lines += [""] + hosts_block(names)
    new = nl.join(lines) + nl
    if new == text:
        return False
    try:
        os.chmod(path, 0o644) if not IS_WIN else None
    except OSError:
        pass
    if IS_WIN:
        run(["attrib", "-R", str(path)])
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(new)
    return True


def flush_dns():
    if IS_WIN:
        run(["ipconfig", "/flushdns"])
    elif IS_MAC:
        run(["dscacheutil", "-flushcache"])
        run(["killall", "-HUP", "mDNSResponder"])


# ---------------------------------------------------------------- blocking: browser policy (Windows)

def set_policy(names, st):
    """Chrome and Edge URLBlocklist. Keeps any entries someone else put there."""
    if not IS_WIN:
        return False
    import winreg
    ours_all = st.setdefault("policy_ours", {})
    want = [d for d in names if not d.startswith(("www.", "m."))]
    changed = False
    for keypath in POLICY_KEYS:
        ours = set(ours_all.get(keypath, []))
        try:
            key = winreg.CreateKeyEx(winreg.HKEY_LOCAL_MACHINE, keypath, 0,
                                     winreg.KEY_READ | winreg.KEY_WRITE | winreg.KEY_WOW64_64KEY)
        except OSError as e:
            note_error(f"policy open {keypath}: {e}")
            continue
        with key:
            vals, i = {}, 0
            while True:
                try:
                    n, v, _ = winreg.EnumValue(key, i)
                except OSError:
                    break
                vals[n] = v
                i += 1
            current = [vals[k] for k in sorted((k for k in vals if k.isdigit()), key=int)]
            foreign = [v for v in current if v not in ours]
            desired = foreign + [d for d in want if d not in foreign]
            if desired != current:
                for k in vals:
                    if k.isdigit():
                        winreg.DeleteValue(key, k)
                for n, v in enumerate(desired, 1):
                    winreg.SetValueEx(key, str(n), 0, winreg.REG_SZ, v)
                changed = True
        ours_all[keypath] = [d for d in want if d not in foreign]
        if not desired:
            try:
                winreg.DeleteKeyEx(winreg.HKEY_LOCAL_MACHINE, keypath, winreg.KEY_WOW64_64KEY, 0)
            except OSError:
                pass
            ours_all.pop(keypath, None)
    return changed


# ---------------------------------------------------------------- blocking: apps

def running_processes():
    if IS_WIN:
        r = run(["tasklist", "/FO", "CSV", "/NH"])
        return {row[0].lower() for row in csv.reader(r.stdout.splitlines()) if row}
    r = run(["ps", "-axo", "comm="])
    return {Path(line.strip()).name.lower() for line in r.stdout.splitlines() if line.strip()}


def close_apps(apps, never=()):
    keep = {app_key(x) for x in never}
    apps = [a for a in apps if app_key(a) not in keep]
    if not apps:
        return []
    running = running_processes()
    closed = []
    for a in apps:
        if a.lower() in running:
            if IS_WIN:
                run(["taskkill", "/F", "/T", "/IM", a])
            else:
                run(["pkill", "-x", a])
            closed.append(a)
    return closed


# ---------------------------------------------------------------- session log

def log_session(start, end, kind, ended_early):
    new = not LOG.exists()
    try:
        with open(LOG, "a", newline="", encoding="utf-8") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["date", "start", "end", "minutes", "kind", "ended_early"])
            w.writerow([start.date().isoformat(), start.strftime("%H:%M"), end.strftime("%H:%M"),
                        int((end - start).total_seconds() // 60), kind, "yes" if ended_early else "no"])
    except OSError as e:
        note_error(f"log: {e}")


# ---------------------------------------------------------------- service loop

def tick(cfg, st, t, hosts_file=None, do_policy=True, do_apps=True, cfg_path=None):
    handle_requests(cfg, st, t)
    if st.pop("config_dirty", False):
        try:
            write_json(cfg_path or CONFIG, {k: v for k, v in cfg.items() if k not in ("sites", "apps")})
        except OSError as e:
            note_error(f"config save: {e}")
    active, until, kind = decide(cfg, st, t)
    if not st.get("manual_until"):
        st["mode"] = None  # a mode lasts as long as the session that started it
        st["pomo"] = None  # so does a pomodoro
    pomo = pomo_phase(st["pomo"], t) if active and st.get("pomo") else None
    if st.get("pomo"):
        kind = kind.replace("focus now", pomo_label(st["pomo"]))
    on_break = bool(pomo and pomo["phase"] == "break")
    mode = find_mode(cfg, st.get("mode")) if active else None
    if mode:
        kind = f"{kind}: {mode['name']}"
    if on_break:
        mode = None  # the guard lets go on a break; the mode's app comes back with the next round
    blocking = active and not (on_break and pomo["free_breaks"])
    names = domains(cfg) if blocking else []
    changed = False
    try:
        changed |= set_hosts(names, hosts_file)
    except OSError as e:
        note_error(f"hosts: {e}")
    if do_policy:
        try:
            changed |= set_policy(names, st)
        except Exception as e:  # noqa: BLE001
            note_error(f"policy: {e}")
    if changed and not hosts_file:
        flush_dns()
    closed = close_apps(cfg["apps"], cfg["never_block"]) if blocking and do_apps else []
    # session bookkeeping
    if active and not st.get("session_start"):
        st["session_start"], st["session_kind"], st["ended_early"] = iso(t), kind, False
    if not active and st.get("session_start"):
        log_session(parse(st["session_start"]), t, st.get("session_kind", ""), st.get("ended_early"))
        st["session_start"] = None
        st["ended_early"] = False
    nb = None if active else next_block(cfg, t)
    status = {
        "updated": iso(t), "active": active, "until": iso(until), "kind": kind,
        "stop_at": st.get("stop_at"), "closed_apps": closed,
        "next_block": iso(nb[0]) if nb else None,
        "stop_phrase": cfg["stop_phrase"], "stop_wait_minutes": cfg["stop_wait_minutes"],
        "max_focus_minutes": cfg["max_focus_minutes"],
        "sites": cfg["sites"],
        "apps": cfg["apps"],
        "groups": cfg["groups"],
        "presets": cfg["presets"],
        "modes": cfg["modes"],
        "never_block": cfg["never_block"],
        "mode": mode,
        "pomodoro": pomo,
        "session_mode": st.get("mode") if active else None,
        "pomodoro_settings": cfg["pomodoro"],
        "session_start": st.get("session_start"),
        "note": st.pop("refused", None),
    }
    return status


# ---------------------------------------------------------------- focus modes: keep one app in front

GUARD_TASK = "Focus Lock Guard"
UI_BEAT = "ui.beat"  # the window is open
REOPEN_FLAG = "reopen-ui.flag"  # after an update: the guard reopens the window
GUARD_BEAT = "guard.beat"  # in REQUESTS (users may write there); not .json so the service ignores it
# Never pushed back: Windows' own screens, Start/search, Task Manager (to end a frozen app), Focus Lock itself.
ALWAYS_OK = {"shellexperiencehost.exe", "startmenuexperiencehost.exe", "searchhost.exe", "searchapp.exe",
             "lockapp.exe", "consent.exe", "logonui.exe", "taskmgr.exe", "pythonw.exe", "python.exe", "focuslock.exe",
             "credentialuibroker.exe", "loginwindow", "python", "python3", "dock", "systemuiserver"}
# Never blocked (Sahil, 2026-12-06): apps no mode pushes back and no tick box closes. Edited in the window.
NEVER_BLOCK_DEFAULT = ["T3 Code"]
DESKTOP_CLASSES = {"progman", "workerw"}
TASKBAR_CLASSES = {"shell_traywnd", "shell_secondarytraywnd"}


def app_label(path):
    """'C:\\...\\Resolve.exe' -> 'Resolve'; '/Applications/DaVinci Resolve.app' -> 'DaVinci Resolve'."""
    import ntpath
    name = ntpath.basename(path.rstrip("\\/")) if "\\" in path else Path(path.rstrip("/")).name
    for ext in (".exe", ".app", ".lnk"):
        if name.lower().endswith(ext):
            name = name[: -len(ext)]
    return name


def app_key(name):
    """One name per app on both computers: 'T3 Code (Beta).exe', 't3 code (beta)', 'T3 Code' -> 't3 code'."""
    k = app_label(name or "").strip().lower()
    if k.endswith(")") and " (" in k:
        k = k[: k.rindex(" (")]
    return k.strip()


def mode_target(mode, win=None):
    """(what to launch, the process/app name to keep in front, lowercased) on this computer."""
    import ntpath
    win = IS_WIN if win is None else win
    if win:
        path = mode.get("windows") or ""
        return path, ntpath.basename(path).lower()
    app = mode.get("mac") or ""
    return app, app_label(app).lower()


def guard_action(fg_name, fg_class, target, allow, never=()):
    """What to do about the window in front: 'ok', 'front' (bring the app back) or 'push' (minimise it too)."""
    if not fg_name:
        return "ok"
    fg = fg_name.lower()
    if fg == target or fg in ALWAYS_OK or app_key(fg) in {app_key(x) for x in never}:
        return "ok"
    cls = (fg_class or "").lower()
    if fg == "explorer.exe" and cls in DESKTOP_CLASSES:
        return "front"  # Win+D / show desktop
    if fg == "explorer.exe" and cls in TASKBAR_CLASSES:
        return "ok"  # clicking the taskbar; whatever opens next gets checked
    if fg in {a.lower() for a in allow}:
        return "ok"
    return "push"


class WinDesk:
    """The few user32/kernel32 calls the guard needs (ctypes, nothing to install)."""

    def __init__(self):
        import ctypes
        from ctypes import wintypes as w
        self.c, self.w = ctypes, w
        u = self.u = ctypes.WinDLL("user32", use_last_error=True)
        k = self.k = ctypes.WinDLL("kernel32", use_last_error=True)
        u.GetForegroundWindow.restype = w.HWND
        u.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
        u.ShowWindow.argtypes = [w.HWND, ctypes.c_int]
        u.SetForegroundWindow.argtypes = [w.HWND]
        u.BringWindowToTop.argtypes = [w.HWND]
        u.IsWindowVisible.argtypes = [w.HWND]
        u.IsIconic.argtypes = [w.HWND]
        u.GetWindow.argtypes = [w.HWND, w.UINT]
        u.GetWindow.restype = w.HWND
        u.GetClassNameW.argtypes = [w.HWND, w.LPWSTR, ctypes.c_int]
        u.GetWindowTextLengthW.argtypes = [w.HWND]
        u.keybd_event.argtypes = [w.BYTE, w.BYTE, w.DWORD, ctypes.c_void_p]
        self.EnumProc = ctypes.WINFUNCTYPE(w.BOOL, w.HWND, w.LPARAM)
        u.EnumWindows.argtypes = [self.EnumProc, w.LPARAM]
        k.OpenProcess.restype = w.HANDLE
        k.OpenProcess.argtypes = [w.DWORD, w.BOOL, w.DWORD]
        k.QueryFullProcessImageNameW.argtypes = [w.HANDLE, w.DWORD, w.LPWSTR, ctypes.POINTER(w.DWORD)]
        k.CloseHandle.argtypes = [w.HANDLE]
        self.names = {}

    def exe(self, hwnd):
        pid = self.w.DWORD()
        self.u.GetWindowThreadProcessId(hwnd, self.c.byref(pid))
        pid = pid.value
        if pid in self.names:
            return self.names[pid]
        name = None
        h = self.k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if h:
            buf, size = self.c.create_unicode_buffer(1024), self.w.DWORD(1024)
            if self.k.QueryFullProcessImageNameW(h, 0, buf, self.c.byref(size)):
                name = buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            self.k.CloseHandle(h)
        self.names[pid] = name
        return name

    def cls(self, hwnd):
        buf = self.c.create_unicode_buffer(256)
        self.u.GetClassNameW(hwnd, buf, 256)
        return buf.value

    def foreground(self):
        h = self.u.GetForegroundWindow()
        return (h, self.exe(h), self.cls(h)) if h else (None, None, None)

    def windows_of(self, exe):
        found = []

        def cb(h, _):
            if (self.u.IsWindowVisible(h) and not self.u.GetWindow(h, 4)  # GW_OWNER: top-level only
                    and self.u.GetWindowTextLengthW(h) > 0 and self.exe(h) == exe):
                found.append(h)
            return True
        self.names = {}  # process ids get reused; look them up afresh each round
        self.u.EnumWindows(self.EnumProc(cb), 0)
        return found

    def push_back(self, hwnd):
        self.u.ShowWindow(hwnd, 6)  # SW_MINIMIZE

    def bring(self, hwnd):
        if self.u.IsIconic(hwnd):
            self.u.ShowWindow(hwnd, 9)  # SW_RESTORE
        if not self.u.SetForegroundWindow(hwnd):
            self.u.keybd_event(0x12, 0, 0, None)  # a tap of Alt lets a background app take the front
            self.u.keybd_event(0x12, 0, 2, None)
            self.u.SetForegroundWindow(hwnd)
        self.u.BringWindowToTop(hwnd)

    def launch(self, path):
        os.startfile(path)  # noqa: S606 (his own app, from his own config)


class MacDesk:
    """Front app by name through lsappinfo (no permission prompt); open -a brings an app back."""

    def foreground(self):
        asn = run(["lsappinfo", "front"]).stdout.strip()
        out = run(["lsappinfo", "info", "-only", "name", asn]).stdout if asn else ""
        name = out.split("=", 1)[1].strip().strip('"') if "=" in out else None
        return None, (name.lower() if name else None), ""

    def windows_of(self, name):
        out = run(["lsappinfo", "find", f"name={name}"]).stdout.strip()
        return [name] if out else []

    def push_back(self, _):
        pass  # bringing the app back is enough on a Mac

    def bring(self, name):
        run(["open", "-a", name])

    def launch(self, app):
        run(["open", "-a", app])


def single_instance():
    """True if this is the only guard running for this user."""
    if IS_WIN:
        import ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        k.CreateMutexW.restype = ctypes.c_void_p
        single_instance.handle = k.CreateMutexW(None, False, "Local\\FocusLockGuard")
        return ctypes.get_last_error() != 183  # ERROR_ALREADY_EXISTS
    import fcntl
    single_instance.fh = open(Path(tempfile.gettempdir()) / f"focuslock-guard-{os.getuid()}.lock", "w")
    try:
        fcntl.flock(single_instance.fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return True
    except OSError:
        return False


def guard():
    """Runs as the signed-in user. While a focus mode is on: opens its app and keeps it in front."""
    if not single_instance():
        return
    desk = WinDesk() if IS_WIN else MacDesk()
    session, launched, last_beat, last_bring = None, 0.0, 0.0, 0.0
    pomo_seen = "?"  # first look: say nothing about a phase that was already running
    while True:
        if not REQUESTS.is_dir():
            return  # uninstalled
        if time.time() - last_beat > 5:
            try:
                (REQUESTS / GUARD_BEAT).write_text(iso(now()), encoding="utf-8")
            except OSError:
                pass
            last_beat = time.time()
        flag = REQUESTS / REOPEN_FLAG
        if flag.exists():  # an update just installed and the window was open: bring it back
            try:
                flag.unlink()
                if FROZEN:
                    subprocess.Popen([sys.executable, "ui"], close_fds=True,
                                     creationflags=0x00000008 | 0x00000200 if IS_WIN else 0)
            except OSError:
                pass
        s = read_json(STATUS, {})
        fresh = s.get("updated") and (now() - parse(s["updated"])).total_seconds() < 60
        pomo_seen = pomo_announce(s, pomo_seen, bool(fresh))
        mode = s.get("mode") if fresh and s.get("active") else None
        if not mode:
            session = None
            time.sleep(1.5)
            continue
        try:
            if s.get("session_start") != session:
                session, launched = s.get("session_start"), 0.0
            launch, target = mode_target(mode)
            mine = desk.windows_of(target)
            if not mine and launch and time.time() - launched > 60:
                desk.launch(launch)
                launched = time.time()
            h, fg, cls = desk.foreground()
            act = guard_action(fg, cls, target, mode.get("allow", []), s.get("never_block", NEVER_BLOCK_DEFAULT))
            if act == "push" and h:
                desk.push_back(h)
            if act != "ok" and mine and (IS_WIN or time.time() - last_bring > 1.5):
                desk.bring(mine[0])
                last_bring = time.time()
        except Exception as e:  # noqa: BLE001
            try:
                with open(REQUESTS / "guard-errors.log", "a", encoding="utf-8") as f:
                    f.write(f"{iso(now())} {e!r}\n")
            except OSError:
                pass
            time.sleep(2)
        time.sleep(0.4)


def pomo_key(s):
    p = s.get("pomodoro") if s.get("active") else None
    return f"{s.get('session_start')}|{p['round']}|{p['phase']}" if p else None


def pomo_message(s):
    """(title, line) for the phase that just began, from a status dict."""
    p = s.get("pomodoro")
    if not p:
        if s.get("active"):
            return "Pomodoro done", f"All rounds done. Focus stays on until {hm(parse(s['until']))}."
        return "Pomodoro over", "Sites are unblocked."
    end = parse(p["phase_end"])
    mins = fmt_minutes((end - now()).total_seconds())
    if p["phase"] == "break":
        what = "Long break" if p.get("long") else "Break"
        free = "Sites are unblocked." if p.get("free_breaks") else "Stand up, look away, get water."
        return f"{what}: {mins}", f"Round {p['round']} of {p['rounds']} done. {free} Back at {hm(end)}."
    return f"Round {p['round']} of {p['rounds']}: focus", f"Focus for {mins}, until {hm(end)}."


def pomo_announce(s, seen, fresh=True):
    """Guard side: chime and pop up when a pomodoro goes from focus to break or back. Returns the new key."""
    if not fresh:
        return seen  # the service went quiet: say nothing until it answers again
    key = pomo_key(s)
    if seen != "?" and key != seen:
        try:
            notify(*pomo_message(s))
        except Exception as e:  # noqa: BLE001
            try:
                with open(REQUESTS / "guard-errors.log", "a", encoding="utf-8") as f:
                    f.write(f"{iso(now())} notify {e!r}\n")
            except OSError:
                pass
    return key


def notify(title, line):
    """A chime and a small always-on-top note for a few seconds (its own process, so the guard never waits)."""
    if FROZEN:
        cmd = [sys.executable, "notify", title, line]
    else:
        script = HOME / "focus_lock.py" if (HOME / "focus_lock.py").exists() else Path(__file__)
        cmd = [pythonw() if IS_WIN else sys.executable, str(script), "notify", title, line]
    kw = {"creationflags": 0x00000008 | 0x00000200} if IS_WIN else {"start_new_session": True}
    subprocess.Popen(cmd, close_fds=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **kw)


def toast(title, line, seconds=15):
    """The note itself: bottom right, on top of everything, closes on click or after `seconds`."""
    try:
        if IS_WIN:
            import winsound
            winsound.MessageBeep(0x40)  # MB_ICONASTERISK
        elif IS_MAC:
            subprocess.Popen(["afplay", "/System/Library/Sounds/Glass.aiff"])
    except Exception:  # noqa: BLE001
        pass
    import tkinter as tk
    root = tk.Tk()
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg="#242424")
    body = tk.Frame(root, bg="#111111", padx=18, pady=14)
    body.pack(padx=1, pady=1)
    tk.Label(body, text="FOCUS LOCK", font=("Segoe UI", 8, "bold"), bg="#111111", fg="#6b6b6b").pack(anchor="w")
    tk.Label(body, text=title, font=("Segoe UI", 14, "bold"), bg="#111111", fg="#34d399").pack(anchor="w")
    tk.Label(body, text=line, font=("Segoe UI", 10), bg="#111111", fg="#f1f3f7", wraplength=320,
             justify="left").pack(anchor="w", pady=(4, 0))
    root.update_idletasks()
    w, h = root.winfo_reqwidth(), root.winfo_reqheight()
    root.geometry(f"+{root.winfo_screenwidth() - w - 24}+{root.winfo_screenheight() - h - 72}")
    for wdg in [root, body] + list(body.winfo_children()):
        wdg.bind("<Button-1>", lambda e: root.destroy())
    root.after(seconds * 1000, root.destroy)
    root.mainloop()


def start_guard():
    """Start the guard as this user (the window calls this; a second copy exits by itself)."""
    if FROZEN:
        kw = {"creationflags": 0x00000008 | 0x00000200} if IS_WIN else {"start_new_session": True}
        subprocess.Popen([sys.executable, "guard"], close_fds=True, **kw)
        return
    script = HOME / "focus_lock.py" if (HOME / "focus_lock.py").exists() else Path(__file__)
    if IS_WIN:
        subprocess.Popen([pythonw(), str(script), "guard"], cwd=str(script.parent),
                         creationflags=0x00000008 | 0x00000200, close_fds=True)
    else:
        subprocess.Popen([sys.executable, str(script), "guard"], start_new_session=True,
                         stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def guard_quiet(seconds=20):
    return beat_quiet(GUARD_BEAT, seconds)


def beat_quiet(name, seconds):
    beat = REQUESTS / name
    try:
        return time.time() - beat.stat().st_mtime > seconds
    except OSError:
        return True


def kick_guard(status, last_kick):
    """Service side: a mode is on but the guard went quiet (closed or killed): start it again."""
    if not ((status.get("mode") or status.get("pomodoro")) and IS_WIN):
        return last_kick
    if guard_quiet() and time.time() - last_kick > 30:
        run(["schtasks", "/Run", "/TN", GUARD_TASK])
        return time.time()
    return last_kick


def daemon():
    HOME.mkdir(parents=True, exist_ok=True)
    REQUESTS.mkdir(exist_ok=True)
    if not IS_WIN:
        os.chmod(REQUESTS, 0o1777)
    last_kick = 0.0
    woken = False
    upd = {"checked": time.time() - UPDATE_EVERY + 120}  # first look 2 minutes after start
    if FROZEN and IS_WIN:
        try:
            finish_update(upd)
        except Exception as e:  # noqa: BLE001
            note_error(f"finish update: {e!r}")
    while True:
        try:
            cfg = load_config()
            st = read_json(STATE, {})
            # a click from the window: answer it at once; the app sweep (tasklist, slowest part) waits for the full pass
            status = tick(cfg, st, now(), do_apps=not woken)
            auto_update(upd, status, bool(st.pop("update_now", False)), bool(st.pop("check_update", False)))
            status["update"] = {"version": __version__, "latest": upd.get("latest"),
                                "state": upd.get("state"), "error": upd.get("error")}
            write_json(STATE, st)
            write_json(STATUS, status)
            last_kick = kick_guard(status, last_kick)
        except Exception as e:  # noqa: BLE001
            note_error(f"loop: {e!r}")
        woken = wait_for_request(LOOP_SECONDS)


def wait_for_request(seconds):
    """Sleep up to `seconds`, waking within WAKE_SECONDS when the window drops a request. True if woken."""
    end = time.time() + seconds
    while time.time() < end:
        try:
            if any(REQUESTS.glob("*.json")):
                return True
        except OSError:
            pass
        time.sleep(WAKE_SECONDS)
    return False


# ---------------------------------------------------------------- client side

def send(action, **kw):
    if not REQUESTS.is_dir():
        sys.exit("Focus Lock is not installed on this computer (run: python focus_lock.py install).")
    req = {"action": action, "at": iso(now()), **kw}
    (REQUESTS / f"{int(time.time() * 1000)}-{uuid.uuid4().hex[:6]}.json").write_text(json.dumps(req), encoding="utf-8")


def read_status():
    s = read_json(STATUS, None)
    if not s:
        return None, "Focus Lock is not running."
    age = (now() - parse(s["updated"])).total_seconds()
    if age > 60:
        return s, "Focus Lock service has stopped (last seen %s)." % s["updated"]
    return s, None


def status_text(s, err):
    if err and not s:
        return err
    t = now()
    p = s.get("pomodoro") if s["active"] else None
    if p:
        left = fmt_minutes((parse(p["phase_end"]) - t).total_seconds())
        if p["phase"] == "break":
            what = "Long break" if p.get("long") else "Break"
            line = f"{what}: {left} left"
            sub = (f"Round {p['round'] + 1} of {p['rounds']} at {hm(parse(p['phase_end']))}, "
                   f"done {hm(parse(s['until']))}")
        else:
            line = f"Round {p['round']} of {p['rounds']}: {left} left"
            sub = f"Break at {hm(parse(p['phase_end']))}, done {hm(parse(s['until']))}"
        line += "\n" + sub
        if s.get("stop_at"):
            line += f"\nStopping in {fmt_minutes((parse(s['stop_at']) - t).total_seconds())}"
    elif s["active"]:
        left = (parse(s["until"]) - t).total_seconds()
        line = f"FOCUS ON ({s['kind']}): {fmt_minutes(left)} left, until {hm(parse(s['until']))}"
        if s.get("stop_at"):
            line += f"\nStopping in {fmt_minutes((parse(s['stop_at']) - t).total_seconds())}"
    else:
        line = "Not blocking. Pick a time to start."
        if s.get("next_block"):
            line += f" Next scheduled block {parse(s['next_block']):%a} {hm(parse(s['next_block']))}."
    return (err + "\n" if err else "") + line


def status_stamp():
    try:
        return STATUS.stat().st_mtime_ns
    except OSError:
        return None


def wait_for_update(prev, seconds=12):
    end = time.time() + seconds
    while time.time() < end:
        s = read_json(STATUS, {})
        if s.get("updated") != prev:
            return
        time.sleep(0.5)


def parse_length(text, t=None):
    """'45' or '45m' -> 45; '1h30' / '1:30h' -> 90; '3:30 pm' / '15:30' -> minutes until then."""
    t = t or now()
    x = text.strip().lower().replace(" ", "")
    if not x:
        return None
    if x.endswith(("am", "pm")) or (":" in x and not x.endswith("h")):
        ampm = x[-2:] if x.endswith(("am", "pm")) else ""
        x2 = x[:-2] if ampm else x
        h, _, m = x2.partition(":")
        if not h.isdigit() or (m and not m.isdigit()):
            return None
        h, m = int(h), int(m or 0)
        if ampm == "pm" and h < 12:
            h += 12
        if ampm == "am" and h == 12:
            h = 0
        if h > 23 or m > 59:
            return None
        end = t.replace(hour=h, minute=m, second=0, microsecond=0)
        if not ampm and end <= t and h < 12:
            end += dt.timedelta(hours=12)  # '3:30' after 3:30 AM means PM
        if end <= t:
            end += dt.timedelta(days=1)
        return max(1, int(round((end - t).total_seconds() / 60)))
    if "h" in x:
        h, _, m = x.partition("h")
        h = h.rstrip(":")
        m = m.rstrip("m").lstrip(":")
        if not h.replace(".", "", 1).isdigit() or (m and not m.isdigit()):
            return None
        return int(float(h) * 60) + int(m or 0)
    x = x.rstrip("min").rstrip("m")
    return int(x) if x.isdigit() and int(x) > 0 else None


def ui():
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import simpledialog, messagebox, ttk

    # T3 Code dark palette (taken from the T3 Code app's own stylesheet, 2026-12-06)
    C = {
        "bg": "#000000", "card": "#111111", "border": "#242424", "input": "#0a0a0a", "input_line": "#2e2e2e",
        "hover": "#191a1d", "row_hover": "#161616", "fg": "#f1f3f7", "muted": "#a3a3a3", "faint": "#6b6b6b",
        "primary": "#346bf1", "primary_hover": "#4a7cf3", "primary_soft": "#101b36", "primary_text": "#c9d7ff",
        "on": "#34d399", "warn": "#fbbf24", "danger": "#f87171", "secondary": "#1a1a1a",
    }
    bg, fg, muted = C["bg"], C["fg"], C["muted"]

    root = tk.Tk()
    root.title("Focus Lock")
    root.geometry("540x960")
    root.minsize(440, 640)
    root.configure(bg=bg)

    if IS_WIN:  # dark title bar, like T3 Code's window
        try:
            import ctypes
            root.update_idletasks()
            hwnd = ctypes.windll.user32.GetParent(root.winfo_id())
            val = ctypes.c_int(1)
            for attr in (20, 19):
                if ctypes.windll.dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(val), ctypes.sizeof(val)) == 0:
                    break
        except Exception:
            pass

    fams = set(tkfont.families(root))
    fam = next((f for f in ("Inter", "Inter Variable", "Segoe UI Variable Text", "Segoe UI", "SF Pro Text",
                            "Helvetica Neue") if f in fams), "TkDefaultFont")
    font = (fam, 10)
    small = (fam, 9)
    strong = (fam, 10, "bold")
    big_font = (fam, 16, "bold")

    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except tk.TclError:
        pass
    st.layout("T3.Vertical.TScrollbar",
              [("Vertical.Scrollbar.trough", {"children": [("Vertical.Scrollbar.thumb",
                                                             {"expand": "1", "sticky": "nswe"})], "sticky": "ns"})])
    st.configure("T3.Vertical.TScrollbar", background="#2a2a2a", troughcolor=C["card"], bordercolor=C["card"],
                 lightcolor="#2a2a2a", darkcolor="#2a2a2a", gripcount=0, arrowsize=6, relief="flat")
    st.map("T3.Vertical.TScrollbar", background=[("active", "#3a3a3a")])

    def round_rect(cv, x1, y1, x2, y2, r, **kw):
        r = max(0, min(r, (x2 - x1) / 2, (y2 - y1) / 2))
        pts = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2,
               x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return cv.create_polygon(pts, smooth=True, **kw)

    class Btn(tk.Canvas):
        """Rounded T3-style button. kind: primary, secondary, ghost, chip, chip_on, danger."""

        def __init__(self, parent, text, command=None, kind="secondary", size="md", minwidth=0, state="normal"):
            self._bg = parent.cget("bg")
            super().__init__(parent, bg=self._bg, highlightthickness=0, borderwidth=0, cursor="hand2")
            self._text, self._cmd, self._kind, self._state = text, command, kind, state
            self._font = small if size == "sm" else font
            self._h = 26 if size == "sm" else 32
            self._minw, self._hot, self._down = minwidth, False, False
            self.bind("<Enter>", lambda e: self._set(hot=True))
            self.bind("<Leave>", lambda e: self._set(hot=False, down=False))
            self.bind("<ButtonPress-1>", lambda e: self._set(down=True))
            self.bind("<ButtonRelease-1>", self._release)
            self._draw()

        def _set(self, hot=None, down=None):
            if hot is not None:
                self._hot = hot
            if down is not None:
                self._down = down
            self._draw()

        def _release(self, e):
            fire = self._down and self._hot and self._state != "disabled"
            self._set(down=False)
            if fire and self._cmd:
                self._cmd()

        def set_bg(self, color):
            self._bg = color
            super().configure(bg=color)
            self._draw()

        def _colors(self):
            k, hot, off = self._kind, self._hot, self._state == "disabled"
            if off:
                fill = {"primary": "#1c2a4f", "ghost": "", "chip_on": C["primary_soft"]}.get(k, C["secondary"])
                return fill, (C["border"] if k not in ("ghost", "primary") else fill), C["faint"]
            if k == "primary":
                f = C["primary_hover"] if hot else C["primary"]
                return f, f, "#ffffff"
            if k == "ghost":
                return (C["hover"] if hot else ""), (C["hover"] if hot else ""), (fg if hot else muted)
            if k == "chip_on":
                return C["primary_soft"], C["primary"], C["primary_text"]
            if k == "danger":
                return (C["hover"] if hot else C["secondary"]), "#5a2a2a", C["danger"]
            return (C["hover"] if hot else C["secondary"]), (C["input_line"] if hot else C["border"]), fg

        def _draw(self):
            self.delete("all")
            f = tkfont.Font(root=self, font=self._font)
            pad = 10 if self._h < 30 else 14
            w = max(self._minw, f.measure(self._text) + pad * 2)
            super().configure(width=w, height=self._h)
            fill, line, tc = self._colors()
            if fill or line:
                round_rect(self, 1, 1, w - 1, self._h - 1, 8, fill=fill or self._bg, outline=line or fill or self._bg)
            y = self._h / 2 + (1 if self._down and self._state != "disabled" else 0)
            self.create_text(w / 2, y, text=self._text, fill=tc, font=self._font)
            super().configure(cursor="arrow" if self._state == "disabled" else "hand2")

        def configure(self, cnf=None, **kw):
            for key, attr in (("text", "_text"), ("command", "_cmd"), ("state", "_state"), ("kind", "_kind")):
                if key in kw:
                    setattr(self, attr, kw.pop(key))
            if cnf or kw:
                super().configure(cnf, **kw)
            self._draw()

        config = configure

    class Tick(tk.Canvas):
        """Check box (IntVar) or radio dot (StringVar + value), drawn to match T3 Code's controls."""

        def __init__(self, parent, var, value=None, command=None, state="normal"):
            super().__init__(parent, width=18, height=18, bg=parent.cget("bg"), highlightthickness=0, borderwidth=0,
                             cursor="hand2")
            self.var, self.value, self.command, self.state, self.hot = var, value, command, state, False
            self._trace = var.trace_add("write", lambda *a: self._safe_draw())
            self.bind("<Destroy>", self._untrace)
            self.bind("<Enter>", lambda e: self._hover(True))
            self.bind("<Leave>", lambda e: self._hover(False))
            self.bind("<Button-1>", lambda e: self.click())
            self._draw()

        def _untrace(self, e):
            try:
                self.var.trace_remove("write", self._trace)
            except (tk.TclError, ValueError):
                pass

        def _hover(self, h):
            self.hot = h
            self._safe_draw()

        def _safe_draw(self):
            try:
                self._draw()
            except tk.TclError:
                pass

        def is_on(self):
            return self.var.get() == self.value if self.value is not None else bool(self.var.get())

        def click(self):
            if self.state == "disabled":
                return
            if self.value is not None:
                self.var.set(self.value)
            else:
                self.var.set(0 if self.var.get() else 1)
            if self.command:
                self.command()

        def set_bg(self, color):
            super().configure(bg=color)

        def _draw(self):
            self.delete("all")
            on, off = self.is_on(), self.state == "disabled"
            line = C["primary"] if on else (C["muted"] if self.hot and not off else C["input_line"])
            if off:
                line = "#1f3a7a" if on else C["border"]
            if self.value is not None:
                self.create_oval(2, 2, 16, 16, outline=line, width=1.5, fill=C["input"])
                if on:
                    self.create_oval(6, 6, 12, 12, outline="", fill=C["primary"] if not off else "#1f3a7a")
            else:
                round_rect(self, 2, 2, 16, 16, 4, fill=(line if on else C["input"]), outline=line)
                if on:
                    self.create_line(5.5, 9.5, 8, 12, 12.8, 6.2, fill="#ffffff" if not off else C["muted"],
                                     width=2, capstyle="round", joinstyle="round")

    class Card(tk.Canvas):
        """Rounded #111 panel with a hairline border; put widgets in .body."""

        def __init__(self, parent, title=None, hint=None, expand=False):
            super().__init__(parent, bg=bg, highlightthickness=0, borderwidth=0, height=10)
            self.expand = expand
            self.body = tk.Frame(self, bg=C["card"])
            self._win = self.create_window(14, 12, window=self.body, anchor="nw")
            if title:
                head = tk.Frame(self.body, bg=C["card"])
                head.pack(fill="x", pady=(0, 8))
                tk.Label(head, text=title, font=strong, bg=C["card"], fg=fg).pack(side="left")
                if hint:
                    tk.Label(head, text=hint, font=small, bg=C["card"], fg=C["faint"]).pack(side="left", padx=(8, 0))
            self.body.bind("<Configure>", self._fit)
            self.bind("<Configure>", self._redraw)
            # Tk does not map a canvas window lying outside the canvas, so the body's <Configure> alone never
            # grows a short card; also follow its requested height (rows are rebuilt on refresh).
            self.after_idle(self._watch)

        def _watch(self):
            try:
                self._fit()
                self.after(250, self._watch)
            except tk.TclError:
                pass

        def _fit(self, e=None):
            if not self.expand:
                h = self.body.winfo_reqheight() + 24
                if int(float(self.cget("height"))) != h:
                    super().configure(height=h)

        def _redraw(self, e):
            self.delete("bgrect")
            round_rect(self, 1, 1, e.width - 1, e.height - 1, 12, fill=C["card"], outline=C["border"], tags="bgrect")
            self.tag_lower("bgrect")
            self.itemconfigure(self._win, width=max(10, e.width - 28))
            if self.expand:
                self.itemconfigure(self._win, height=max(10, e.height - 24))

    def entry(parent, width, size=10):
        e = tk.Entry(parent, font=(fam, size), width=width, bg=C["input"], fg=fg, insertbackground=fg,
                     relief="flat", highlightthickness=1, highlightbackground=C["input_line"],
                     highlightcolor=C["primary"], selectbackground=C["primary"], selectforeground="#ffffff",
                     disabledbackground=C["input"], disabledforeground=C["faint"])
        return e

    def paint(widget, color):
        """Row hover: recolour a row and everything in it."""
        for w in [widget] + list(widget.winfo_children()):
            if isinstance(w, (Btn, Tick)):
                w.set_bg(color)
            else:
                try:
                    w.configure(bg=color)
                except tk.TclError:
                    pass

    def hoverable(row):
        def enter(e):
            paint(row, C["row_hover"])

        def leave(e):
            under = row.winfo_containing(e.x_root, e.y_root)
            if under is None or not str(under).startswith(str(row)):
                paint(row, C["card"])
        for w in [row] + list(row.winfo_children()):
            w.bind("<Enter>", enter, add="+")
            w.bind("<Leave>", leave, add="+")

    page = tk.Frame(root, bg=bg)
    page.pack(fill="both", expand=True, padx=16, pady=16)

    # ---- status
    status_card = Card(page)
    status_card.pack(fill="x")
    srow0 = tk.Frame(status_card.body, bg=C["card"])
    srow0.pack(fill="x")
    dot = tk.Canvas(srow0, width=12, height=12, bg=C["card"], highlightthickness=0)
    dot.pack(side="left", padx=(0, 10), pady=(8, 0), anchor="n")
    dot_id = dot.create_oval(2, 2, 11, 11, fill=C["faint"], outline="")
    stext = tk.Frame(srow0, bg=C["card"])
    stext.pack(side="left", fill="x", expand=True)
    tk.Label(stext, text="FOCUS LOCK", font=(fam, 8, "bold"), bg=C["card"], fg=C["faint"]).pack(anchor="w")
    big = tk.Label(stext, text="", font=big_font, bg=C["card"], fg=fg, wraplength=420, justify="left")
    big.pack(anchor="w")
    note = tk.Label(stext, text="", font=small, bg=C["card"], fg=C["warn"], wraplength=420, justify="left")
    note.pack(anchor="w")
    upd = {"state": None, "src": None, "busy": False, "checking": False}
    update_btn = Btn(srow0, "Update", kind="ghost", size="sm")
    update_btn.pack(side="right", anchor="n")

    def rewrap(e):
        w = max(200, e.width - 80)
        big.configure(wraplength=w)
        note.configure(wraplength=w)
    page.bind("<Configure>", rewrap, add="+")

    # ---- what to focus on: a mode opens its app and keeps it in front
    mode_card = Card(page, "What are you focusing on?")
    mode_card.pack(fill="x", pady=(12, 0))
    mrow = tk.Frame(mode_card.body, bg=C["card"])
    mrow.pack(fill="x")
    mode_var = tk.StringVar(value="")
    modes_now = {"list": [], "key": None}

    def mode_app(m):
        launch, _ = mode_target(m)
        return m.get("app_name") or app_label(launch)

    def add_mode():
        from tkinter import filedialog
        if IS_WIN:
            path = filedialog.askopenfilename(title="Pick the app to lock to",
                                              filetypes=[("Programs", "*.exe"), ("Shortcuts", "*.lnk")],
                                              initialdir=os.environ.get("ProgramFiles", "C:\\Program Files"))
        else:
            path = filedialog.askdirectory(title="Pick the app (in Applications)", initialdir="/Applications")
        if not path:
            return
        name = simpledialog.askstring("Name this focus", "What is it for? (Editing, Coding, Taxes...)",
                                      initialvalue=app_label(path), parent=root)
        if name and name.strip():
            send("add_mode", name=name.strip(), path=path.replace("/", "\\") if IS_WIN else path,
                 app_name=app_label(path))
            mode_var.set(name.strip())
            soon()

    def remove_mode():
        name = mode_var.get()
        if name and messagebox.askyesno("Focus Lock", f"Take {name} off the list?"):
            send("remove_mode", name=name)
            mode_var.set("")
            soon()

    def draw_modes(modes, active, current):
        for w in mrow.winfo_children():
            w.destroy()
        if active:
            mode_var.set(current or "")
        state = "disabled" if active else "normal"
        opts = [("", "Anything", "just block sites")] + [(m["name"], m["name"], f"opens {mode_app(m)}") for m in modes]
        for value, text, sub in opts:
            r = tk.Frame(mrow, bg=C["card"])
            r.pack(fill="x", pady=1)
            t = Tick(r, mode_var, value=value, state=state)
            t.pack(side="left", padx=(6, 8), pady=5)
            a = tk.Label(r, text=text, font=font, bg=C["card"], fg=fg if not active else muted)
            a.pack(side="left")
            b = tk.Label(r, text=sub, font=small, bg=C["card"], fg=C["faint"])
            b.pack(side="left", padx=(8, 0))
            for w in (r, a, b):
                w.bind("<Button-1>", lambda e, t=t: t.click())
            if not active:
                hoverable(r)
        brow = tk.Frame(mrow, bg=C["card"])
        brow.pack(anchor="w", pady=(6, 0))
        Btn(brow, "+ Add app...", command=add_mode, kind="ghost", size="sm", state=state).pack(side="left")
        Btn(brow, "Remove picked", command=remove_mode, kind="ghost", size="sm", state=state).pack(side="left",
                                                                                                   padx=(4, 0))

    # ---- never blocked: apps every mode leaves alone and no tick box closes (T3 Code by default)
    never_card = Card(page, "Never blocked", "works in every mode")
    never_card.pack(fill="x", pady=(12, 0))
    nrow = tk.Frame(never_card.body, bg=C["card"])
    nrow.pack(fill="x")
    never_now = {"key": None}

    def never_add():
        from tkinter import filedialog
        if IS_WIN:
            path = filedialog.askopenfilename(title="Pick the app that is never blocked",
                                              filetypes=[("Programs", "*.exe"), ("Shortcuts", "*.lnk")],
                                              initialdir=os.environ.get("ProgramFiles", "C:\\Program Files"))
        else:
            path = filedialog.askdirectory(title="Pick the app (in Applications)", initialdir="/Applications")
        if path:
            send("never_add", name=app_label(path))
            soon()

    def never_remove(name):
        if messagebox.askyesno("Focus Lock", f"Take {name} off Never blocked? Focus modes will push it back again."):
            send("never_remove", name=name)
            soon()

    def draw_never(names, active):
        for w in nrow.winfo_children():
            w.destroy()
        if not names:
            tk.Label(nrow, text="None. Every app except the mode's own is pushed back.", font=small,
                     bg=C["card"], fg=C["faint"]).pack(side="left", padx=(0, 8))
        for name in names:
            chip = tk.Frame(nrow, bg=C["card"])
            chip.pack(side="left", padx=(0, 6))
            Btn(chip, "\u2713 " + name, kind="chip_on", size="sm").pack(side="left")
            Btn(chip, "\u00d7", kind="ghost", size="sm", command=lambda n=name: never_remove(n)).pack(side="left")
        Btn(nrow, "+ Add app...", command=never_add, kind="ghost", size="sm",
            state="disabled" if active else "normal").pack(side="left")

    # ---- set a time: two tabs, Timer (how long / until when) and Pomodoro (focus, break, repeat)
    time_card = Card(page)
    time_card.pack(fill="x", pady=(12, 0))
    thead = tk.Frame(time_card.body, bg=C["card"])
    thead.pack(fill="x", pady=(0, 10))
    tab = {"cur": "timer", "btns": {}}
    timer_panel = tk.Frame(time_card.body, bg=C["card"])
    pomo_panel = tk.Frame(time_card.body, bg=C["card"])

    def show_tab(name):
        tab["cur"] = name
        for k, b in tab["btns"].items():
            b.configure(kind="chip_on" if k == name else "ghost")
        timer_panel.pack_forget()
        pomo_panel.pack_forget()
        (timer_panel if name == "timer" else pomo_panel).pack(fill="x")

    for key, label in (("timer", "Timer"), ("pomo", "Pomodoro")):
        b = Btn(thead, label, kind="ghost", size="sm", command=lambda k=key: show_tab(k))
        b.pack(side="left", padx=(0, 4))
        tab["btns"][key] = b
    stop_btn = Btn(thead, "Stop early...", kind="danger", size="sm", state="disabled")
    stop_btn.pack(side="right")

    row = tk.Frame(timer_panel, bg=C["card"])
    row.pack(fill="x")
    length = entry(row, 14, 12)
    length.pack(side="left", ipady=5, ipadx=6)
    length.insert(0, "50")
    start_btn = Btn(row, "Start focus", kind="primary", minwidth=120)
    start_btn.pack(side="left", padx=(8, 0))
    tk.Label(timer_panel, text="How long or until when: 45   1h30   3:30 pm", font=small, bg=C["card"],
             fg=C["faint"]).pack(anchor="w", pady=(6, 0))
    quick = tk.Frame(timer_panel, bg=C["card"])
    quick.pack(fill="x", pady=(10, 0))

    def picked_mode():
        """(the mode picked or None, the confirm text about it); (False, '') if its app can't be found."""
        m = next((x for x in modes_now["list"] if x["name"] == mode_var.get()), None)
        if not m:
            return None, ""
        launch, _ = mode_target(m)
        if not launch:
            messagebox.showinfo("Focus Lock", f"{m['name']} has no app set on this computer. Use Add app... "
                                              f"with the same name to pick it.")
            return False, ""
        if IS_WIN and not Path(launch).exists():
            messagebox.showinfo("Focus Lock", f"{mode_app(m)} was not found at\n{launch}\n\n"
                                              f"Use Add app... with the name {m['name']} to point at it.")
            return False, ""
        others = ", ".join(a for a in m.get("allow", []) if a.lower().endswith(".exe") == IS_WIN)
        never = ", ".join((last["s"] or {}).get("never_block", NEVER_BLOCK_DEFAULT))
        others = ", ".join(x for x in (others, never) if x)
        return m, (f"\n\n{mode_app(m)} opens and stays in front. Any other app you switch to is "
                   f"minimised and {mode_app(m)} comes back" + (f" (allowed too: {others})." if others else "."))

    def start_with(text):
        mins = parse_length(text)
        if not mins:
            messagebox.showinfo("Focus Lock", "Type minutes (45), hours (1h30) or an end time (3:30 pm).")
            return
        until = now() + dt.timedelta(minutes=mins)
        msg = f"Block sites until {hm(until)} ({fmt_minutes(mins * 60)})?"
        m, extra = picked_mode()
        if m is False:
            return
        if not messagebox.askyesno("Focus Lock", msg + extra):
            return
        send("start", minutes=mins, mode=m["name"] if m else None)
        if m:
            start_guard()
        soon()

    start_btn.configure(command=lambda: start_with(length.get()))
    length.bind("<Return>", lambda e: start_with(length.get()))
    for m in (25, 50, 90):
        Btn(quick, f"{m} min", command=lambda m=m: start_with(str(m)), minwidth=70).pack(side="left", padx=(0, 6))

    # ---- pomodoro: focus, break, repeat (Sahil, 2026-12-06)
    pb = pomo_panel
    pomo_in = {}
    pomo_free = tk.IntVar(value=0)
    pomo_state = {"loaded": False, "active": None}

    def pomo_field(parent, key, label, unit, first=False):
        tk.Label(parent, text=label, font=small, bg=C["card"], fg=muted).pack(side="left", padx=(0 if first else 12, 6))
        e = entry(parent, 4)
        e.pack(side="left", ipady=3, ipadx=4)
        e.bind("<KeyRelease>", lambda ev: pomo_sum())
        pomo_in[key] = e
        if unit:
            tk.Label(parent, text=unit, font=small, bg=C["card"], fg=C["faint"]).pack(side="left", padx=(4, 0))

    def pomo_fill(p):
        for k, e in pomo_in.items():
            st_ = e.cget("state")
            e.configure(state="normal")
            e.delete(0, "end")
            e.insert(0, str(p.get(k, POMO_DEFAULT[k])))
            e.configure(state=st_)
        pomo_free.set(1 if p.get("free_breaks") else 0)
        pomo_sum()

    def pomo_read():
        raw = {k: e.get().strip() for k, e in pomo_in.items()}
        if any(not v.isdigit() or int(v) < 1 for v in raw.values()):
            return None
        return pomo_clean({**raw, "free_breaks": bool(pomo_free.get())},
                          int((last["s"] or {}).get("max_focus_minutes") or 720))

    pr1 = tk.Frame(pb, bg=C["card"])
    pr1.pack(fill="x")
    pomo_field(pr1, "work", "Focus", "min", first=True)
    pomo_field(pr1, "short_break", "Break", "min")
    pomo_field(pr1, "rounds", "Rounds", "")
    pr2 = tk.Frame(pb, bg=C["card"])
    pr2.pack(fill="x", pady=(8, 0))
    pomo_field(pr2, "long_break", "Long break", "min", first=True)
    pomo_field(pr2, "long_every", "every", "rounds")
    pr3 = tk.Frame(pb, bg=C["card"])
    pr3.pack(fill="x", pady=(10, 0))
    for label, vals in (("25 / 5", {"work": 25, "short_break": 5, "long_break": 15, "long_every": 4, "rounds": 4}),
                        ("50 / 10", {"work": 50, "short_break": 10, "long_break": 30, "long_every": 3, "rounds": 3})):
        Btn(pr3, label, size="sm", command=lambda v=vals: pomo_fill({**v, "free_breaks": bool(pomo_free.get())})
            ).pack(side="left", padx=(0, 6))
    free_tick = Tick(pr3, pomo_free, command=lambda: pomo_sum())
    free_tick.pack(side="left", padx=(8, 6))
    free_lbl = tk.Label(pr3, text="Sites free on breaks", font=small, bg=C["card"], fg=fg)
    free_lbl.pack(side="left")
    free_lbl.bind("<Button-1>", lambda e: free_tick.click())
    pomo_btn = Btn(pr3, "Start Pomodoro", kind="primary")
    pomo_btn.pack(side="right")
    pomo_note = tk.Label(pb, text="", font=small, bg=C["card"], fg=C["faint"], justify="left", wraplength=440)
    pomo_note.pack(anchor="w", pady=(8, 0))
    page.bind("<Configure>", lambda e: pomo_note.configure(wraplength=max(200, e.width - 40)), add="+")
    show_tab("timer")

    def pomo_sum():
        s = last["s"] or {}
        if s.get("active"):
            run = s.get("pomodoro")
            pomo_note.configure(fg=C["faint"], text=(
                f"Running: round {run['round']} of {run['rounds']}, the last round ends {hm(parse(s['until']))}."
                if run else "A Pomodoro can start once this focus session ends."))
            return
        p = pomo_read()
        if not p:
            pomo_note.configure(text="Type whole minutes in every box.", fg=C["warn"])
            return
        total = pomo_total(p)
        longs = sum(1 for ph, mins, r in pomo_plan(p) if ph == "break" and r % p["long_every"] == 0)
        txt = (f"{p['rounds']} x {p['work']} min focus, {p['short_break']} min breaks"
               + (f", {longs} long break{'s' if longs > 1 else ''} of {p['long_break']} min" if longs else "")
               + f". {fmt_minutes(total * 60)} in all, ends {hm(now() + dt.timedelta(minutes=total))}.")
        pomo_note.configure(text=txt, fg=C["faint"])

    def start_pomodoro():
        p = pomo_read()
        if not p:
            messagebox.showinfo("Focus Lock", "Type whole minutes in every Pomodoro box.")
            return
        s = last["s"] or {}
        if s.get("active"):
            messagebox.showinfo("Focus Lock", "A Pomodoro can start once this focus session ends.")
            return
        total = pomo_total(p)
        m, extra = picked_mode()
        if m is False:
            return
        brk = ("Sites unblock on breaks and block again when the next round starts."
               if p["free_breaks"] else "Sites stay blocked on breaks too.")
        if m:
            extra += f" On breaks {mode_app(m)} lets go; it comes back when the next round starts."
        msg = (f"Start a Pomodoro: {p['rounds']} rounds of {p['work']} min with {p['short_break']} min breaks, "
               f"until {hm(now() + dt.timedelta(minutes=total))} ({fmt_minutes(total * 60)})?\n\n{brk} "
               f"A chime and a note pop up at each switch. Stopping early still takes the sentence.")
        if not messagebox.askyesno("Focus Lock", msg + extra):
            return
        send("start", minutes=total, pomodoro=p, mode=m["name"] if m else None)
        start_guard()  # it keeps the mode's app in front and rings at each switch
        soon()

    pomo_btn.configure(command=start_pomodoro)

    def draw_pomo(s):
        if not pomo_state["loaded"] and s.get("pomodoro_settings"):
            pomo_state["loaded"] = True
            pomo_fill(s["pomodoro_settings"])
        active = bool(s.get("active"))
        if active != pomo_state["active"]:
            pomo_state["active"] = active
            for e in pomo_in.values():
                e.configure(state="disabled" if active else "normal")
            free_tick.state = "disabled" if active else "normal"
            free_tick._safe_draw()
            pomo_btn.configure(state="disabled" if active else "normal")
            if active and s.get("pomodoro") and tab["cur"] != "pomo":
                show_tab("pomo")  # a running pomodoro shows its own tab
        pomo_sum()  # keeps "ends at" current

    # ---- what to block: one tick box per thing
    block_card = Card(page, "Block during focus", "tick what you want", expand=True)
    block_card.pack(fill="both", expand=True, pady=(12, 0))
    prow = tk.Frame(block_card.body, bg=C["card"])
    prow.pack(fill="x", pady=(0, 8))
    srow = tk.Frame(block_card.body, bg=C["card"])
    srow.pack(side="bottom", fill="x", pady=(10, 0))
    box = tk.Frame(block_card.body, bg=C["card"], highlightthickness=1, highlightbackground=C["border"])
    box.pack(fill="both", expand=True)
    canvas = tk.Canvas(box, bg=C["card"], highlightthickness=0, borderwidth=0)
    bar = ttk.Scrollbar(box, orient="vertical", command=canvas.yview, style="T3.Vertical.TScrollbar")
    rows = tk.Frame(canvas, bg=C["card"])
    rows.bind("<Configure>", lambda e: canvas.configure(scrollregion=canvas.bbox("all")))
    rows_win = canvas.create_window((0, 0), window=rows, anchor="nw")
    canvas.bind("<Configure>", lambda e: canvas.itemconfigure(rows_win, width=e.width))
    canvas.configure(yscrollcommand=bar.set)
    canvas.pack(side="left", fill="both", expand=True)
    bar.pack(side="right", fill="y", padx=(0, 2), pady=4)
    canvas.bind_all("<MouseWheel>", lambda e: canvas.yview_scroll(int(-e.delta / 120), "units"))
    site_in = entry(srow, 24)
    site_in.pack(side="left", fill="x", expand=True, ipady=5, ipadx=6)
    add_btn = Btn(srow, "Add website")
    add_btn.pack(side="left", padx=(8, 0))
    shown = {"key": None, "active": None}
    tick_vars = {}

    def describe(g):
        parts = []
        if g.get("apps"):
            parts.append("Windows app")
        if g.get("sites"):
            parts.append("website" if len(g["sites"]) == 1 or g["apps"] else "websites")
        return " + ".join(parts)

    def toggle(name):
        want = bool(tick_vars[name].get())
        s, _ = read_status()
        if s and s.get("active") and not want:
            tick_vars[name].set(1)
            messagebox.showinfo("Focus Lock", f"{name} stays blocked until this focus session ends.")
            return
        send("toggle", name=name, on=want)
        soon()

    def remove(name):
        s, _ = read_status()
        if s and s.get("active"):
            messagebox.showinfo("Focus Lock", f"{name} stays blocked until this focus session ends.")
            return
        if messagebox.askyesno("Focus Lock", f"Take {name} off the list?"):
            send("remove", name=name)
            soon()

    def draw(groups, active):
        for w in rows.winfo_children():
            w.destroy()
        tick_vars.clear()
        for i, g in enumerate(groups):
            if i:
                tk.Frame(rows, bg=C["border"], height=1).pack(fill="x", padx=10)
            r = tk.Frame(rows, bg=C["card"])
            r.pack(fill="x")
            v = tk.IntVar(value=1 if g.get("on", True) else 0)
            tick_vars[g["name"]] = v
            t = Tick(r, v, command=lambda n=g["name"]: toggle(n))
            t.pack(side="left", padx=(10, 10), pady=8)
            a = tk.Label(r, text=g["name"], font=font, bg=C["card"], fg=fg)
            a.pack(side="left")
            b = tk.Label(r, text=describe(g), font=small, bg=C["card"], fg=C["faint"])
            b.pack(side="left", padx=(8, 0))
            for w in (r, a, b):
                w.bind("<Button-1>", lambda e, t=t: t.click())
            Btn(r, "\u00d7", kind="ghost", size="sm", state="disabled" if active else "normal",
                command=lambda n=g["name"]: remove(n)).pack(side="right", padx=(0, 6))
            hoverable(r)

    def add_site():
        site = clean_site(site_in.get())
        if not site:
            messagebox.showinfo("Focus Lock", "Type a website, like youtube.com or a link to it.")
            return
        send("add_site", site=site)
        site_in.delete(0, "end")
        soon()

    add_btn.configure(command=add_site)
    site_in.bind("<Return>", lambda e: add_site())

    # ---- saved sets of ticks
    def use_preset(name):
        send("apply_preset", name=name)
        # show it now; the service confirms a moment later (mid-session a set only adds blocks, same as the service)
        s = last["s"] or {}
        names = (s.get("presets") or {}).get(name)
        if names is not None and tick_vars:
            active = bool(s.get("active"))
            for n, v in tick_vars.items():
                want = n in names
                if want or not (active and v.get()):
                    v.set(1 if want else 0)
            groups = [{"name": n, "on": bool(v.get())} for n, v in tick_vars.items()]
            draw_presets(s.get("presets") or {}, matching_preset({"groups": groups, "presets": s.get("presets") or {}}))
        soon()

    def save_preset():
        name = simpledialog.askstring("Save set", "Name for the boxes ticked now (an existing name is replaced):",
                                      parent=root)
        if name and name.strip():
            send("save_preset", name=name.strip())
            soon()

    def delete_preset():
        s, _ = read_status()
        names = list((s or {}).get("presets") or {})
        if not names:
            return
        name = simpledialog.askstring("Delete set", "Type the set to delete:\n" + "\n".join(names), parent=root)
        if name and name.strip() in names:
            send("delete_preset", name=name.strip())
            soon()

    def draw_presets(presets, current):
        for w in prow.winfo_children():
            w.destroy()
        tk.Label(prow, text="Sets", font=small, bg=C["card"], fg=C["faint"]).pack(side="left", padx=(0, 4))
        for name in presets:
            Btn(prow, ("\u2713 " if name == current else "") + name, kind="chip_on" if name == current else "secondary",
                size="sm", command=lambda n=name: use_preset(n)).pack(side="left", padx=(4, 0))
        Btn(prow, "Delete...", kind="ghost", size="sm", command=delete_preset).pack(side="right")
        Btn(prow, "Save as set...", kind="ghost", size="sm", command=save_preset).pack(side="right", padx=(0, 2))

    def stop():
        s, _ = read_status()
        if not s:
            return
        if s.get("stop_at"):
            if messagebox.askyesno("Focus Lock", "Cancel stopping and keep focusing?"):
                send("cancel_stop")
            return
        phrase = s["stop_phrase"]
        typed = simpledialog.askstring(
            "Stop early",
            f"Type this exactly to stop. Sites unblock {s['stop_wait_minutes']} minutes after.\n\n{phrase}",
            parent=root)
        if typed is None:
            return
        if typed.strip().lower() != phrase.strip().lower():
            messagebox.showinfo("Focus Lock", "That does not match, so focus stays on.")
            return
        send("stop", phrase=typed)
        soon()

    stop_btn.configure(command=stop)

    last = {"s": None}

    def refresh():
        s, err = read_status()
        last["s"] = s
        is_on = bool(s and s.get("active"))
        big.configure(text=status_text(s, err), fg=C["on"] if is_on else fg)
        dot.itemconfigure(dot_id, fill=C["on"] if is_on else (C["danger"] if err else C["faint"]))
        note.configure(text=(s or {}).get("note") or "")
        if not s:
            return
        active = s["active"]
        stop_btn.configure(state="normal" if active else "disabled",
                           text="Cancel stopping" if s.get("stop_at") else "Stop early...")
        start_btn.configure(text="Focus longer" if active else "Start focus")
        modes = s.get("modes") or []
        cur = (s.get("mode") or {}).get("name") or s.get("session_mode")
        draw_pomo(s)
        mkey = json.dumps([modes, active, cur], sort_keys=True)
        if mkey != modes_now["key"]:
            modes_now["list"], modes_now["key"] = modes, mkey
            draw_modes(modes, active, cur)
        never = s.get("never_block", NEVER_BLOCK_DEFAULT)
        nkey = json.dumps([never, active])
        if nkey != never_now["key"]:
            never_now["key"] = nkey
            draw_never(never, active)
        if (cur or s.get("pomodoro")) and active and guard_quiet():
            start_guard()  # it was closed; a second copy would exit at once anyway
        groups = s.get("groups") or groups_from_lists(s.get("sites", []), s.get("apps", []))
        presets = s.get("presets") or {}
        key = json.dumps([groups, presets], sort_keys=True)
        if key != shown["key"] or active != shown["active"]:
            shown["key"], shown["active"] = key, active
            draw(groups, active)
            draw_presets(presets, matching_preset({"groups": groups, "presets": presets}))

    def soon(tries=40):
        """After a click: redraw the moment the service has answered (it wakes within 0.1 s), checking every 50 ms."""
        stamp = status_stamp()

        def check(left):
            if status_stamp() != stamp or left <= 0:
                refresh()
            else:
                root.after(50, check, left - 1)
        root.after(50, check, tries)

    # ---- Update button: pull the newer focus_lock.py (and config) from the folder it was installed from
    def svc_update():
        """The service's update info (packaged app), or None from an older service."""
        return read_json(STATUS, {}).get("update") if FROZEN else None

    def show_update():
        su = svc_update()
        if su is not None:
            newer = su.get("latest") and ver_tuple(su["latest"]) > ver_tuple(__version__)
            if su.get("state") in ("checking", "downloading", "installing") or upd["busy"]:
                text = {"checking": "Checking...", "downloading": "Downloading..."}.get(su.get("state"), "Updating...")
                update_btn.configure(text=text, kind="ghost", state="disabled")
            elif su.get("state") == "failed":
                update_btn.configure(text="Retry update", kind="primary", state="normal")
            elif newer:
                update_btn.configure(text="Update available", kind="primary", state="normal")
            elif su.get("latest"):
                update_btn.configure(text="Latest version", kind="ghost", state="disabled")
            else:
                update_btn.configure(text="Update", kind="ghost", state="normal")
            return
        st = upd["state"]
        if upd["busy"]:
            update_btn.configure(text="Updating...", kind="ghost", state="disabled")
        elif st == "new":
            update_btn.configure(text="Update available", kind="primary", state="normal")
        elif st == "same":
            update_btn.configure(text="Latest version", kind="ghost", state="disabled")
        else:
            update_btn.configure(text="Update", kind="ghost", state="normal")

    def check_update_bg():
        """Look at the source folder off the main thread (a sleeping share can take seconds to answer)."""
        if svc_update() is not None:
            return  # the service checks GitHub itself and installs on its own
        if upd["checking"]:
            return
        upd["checking"] = True

        def work():
            try:
                upd["state"], upd["src"] = release_check() if FROZEN else update_check()
            except Exception:  # noqa: BLE001
                upd["state"] = "offline"
            upd["checking"] = False
        import threading
        threading.Thread(target=work, daemon=True).start()

    def do_update():
        su = svc_update()
        if su is not None:  # the service downloads and installs it; this window closes and reopens on the new one
            if su.get("state") == "failed" and su.get("error"):
                if not messagebox.askyesno("Focus Lock", f"The last update didn't work:\n{su['error']}\n\nTry again?"):
                    return
            send("update_now")
            upd["busy"] = True
            show_update()
            root.after(20000, lambda: (upd.update(busy=False), show_update()))  # the service's state takes over
            return
        if FROZEN:
            if upd["state"] == "same":
                return
            import webbrowser
            messagebox.showinfo("Focus Lock", f"You have version {__version__}.\n\nThe download page opens next: "
                                              "run the newest FocusLockSetup.exe to update. Your sites, sets and "
                                              "modes are kept, and a running session keeps going.")
            webbrowser.open(RELEASES_URL)
            return
        if upd["busy"]:
            return
        state, src = update_check()
        if state == "same":  # nothing newer: the button just says so
            upd["state"] = "same"
            show_update()
            return
        if state == "nosource":
            from tkinter import filedialog
            messagebox.showinfo("Focus Lock", "Pick the Focus Lock folder to update from once "
                                              "(the one with focus_lock.py). It is remembered after this.")
            picked = filedialog.askdirectory(parent=root, title="Focus Lock folder")
            if not picked:
                return
            if not (Path(picked) / "focus_lock.py").exists():
                messagebox.showinfo("Focus Lock", "That folder has no focus_lock.py.")
                return
            state, src = "new", Path(picked)
        if state == "offline":
            messagebox.showinfo("Focus Lock", f"Can't reach the update folder:\n{src}\n\n"
                                              "Check the server share is connected, then try again.")
            return
        if not messagebox.askyesno(
                "Focus Lock", f"Install the new version from\n{src}?\n\nWindows asks for permission once. "
                              "A running focus session keeps going, and this window reopens on the new version."):
            return
        if not IS_WIN:
            messagebox.showinfo("Focus Lock", f"On a Mac run:\nsudo python3 '{src / 'focus_lock.py'}' install")
            return
        before = read_json(installed_info_path(), {}).get("at")
        try:
            ok = relaunch_elevated(["install"], source=src, pause="--pause-on-error", quiet=True)
        except OSError as e:
            messagebox.showinfo("Focus Lock", f"Could not copy the new version: {e}")
            return
        if not ok:
            messagebox.showinfo("Focus Lock", "Update cancelled (the Windows permission box was declined).")
            return
        upd["busy"] = True
        show_update()

        def wait(left):
            if read_json(installed_info_path(), {}).get("at") != before:
                script = HOME / "focus_lock.py"
                subprocess.Popen([pythonw(), str(script), "ui"], cwd=str(HOME),
                                 creationflags=0x00000008 | 0x00000200, close_fds=True)
                root.destroy()  # the new window takes over
                return
            if left <= 0:
                upd["busy"] = False
                show_update()
                messagebox.showinfo("Focus Lock", "The update didn't finish. If a black window is open, "
                                                  "it shows why.")
                return
            root.after(500, wait, left - 1)
        root.after(500, wait, 240)  # up to 2 minutes for the permission click and install

    update_btn.configure(command=do_update)
    if svc_update() is not None:
        try:
            send("check_update")  # a release made since the service's last look shows within seconds
        except (SystemExit, OSError):
            pass
    ticks = {"n": 0}

    def loop():
        try:  # lets the service know to reopen this window after an update
            (REQUESTS / UI_BEAT).write_text(iso(now()), encoding="utf-8")
        except OSError:
            pass
        refresh()
        if ticks["n"] % 20 == 0:  # look for a newer version at open and every minute
            check_update_bg()
        ticks["n"] += 1
        show_update()
        root.after(3000, loop)

    loop()
    root.mainloop()


# ---------------------------------------------------------------- install / uninstall

def is_admin():
    if IS_WIN:
        import ctypes
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:  # noqa: BLE001
            return False
    return os.geteuid() == 0


def relaunch_elevated(args, source=None, pause="--pause", quiet=False):
    """Windows: copy the source folder's files somewhere local (an elevated process may not see the share)
    and rerun as admin. Returns False if the permission box was declined."""
    import ctypes
    if FROZEN:  # the app is already on this computer: just ask Windows to run it as admin
        rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", sys.executable, " ".join(args),
                                                 str(Path(sys.executable).parent), 1)
        if rc <= 32 and not quiet:
            sys.exit("Windows did not give admin rights (the permission box was declined).")
        return rc > 32
    src = Path(source) if source else HERE
    tmp = Path(tempfile.gettempdir()) / "FocusLock-setup"
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)  # no config left over from an older copy
    tmp.mkdir(exist_ok=True)
    shutil.copy2(src / "focus_lock.py", tmp / "focus_lock.py")
    cfg = src_config(src)
    if cfg.exists():
        shutil.copy2(cfg, tmp / cfg.name)
    params = f'"{tmp / "focus_lock.py"}" ' + " ".join(args) + f' --source "{src}" {pause}'
    exe = sys.executable
    if Path(exe).name.lower() == "pythonw.exe":  # the window runs under pythonw; the installer wants a console
        exe = str(Path(exe).with_name("python.exe"))
    rc = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, str(tmp), 1)
    if rc <= 32:
        if quiet:
            return False
        sys.exit("Windows did not give admin rights (the permission box was declined).")
    if not quiet:
        print("A permission window opened; the install finishes in that window.")
    return True


def self_cmd(*args):
    """(program, arguments) that run this Focus Lock with `args`: the installed .exe, or pythonw + the copied script."""
    if FROZEN:
        return sys.executable, " ".join(args)
    return pythonw(), f'"{HOME / "focus_lock.py"}" ' + " ".join(args)


def pythonw():
    p = Path(sys.executable)
    w = p.with_name("pythonw.exe")
    return str(w if w.exists() else p)


TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo><Description>Blocks distracting sites and apps during focus time. Remove from Settings, Apps (or: focus_lock.py uninstall)</Description></RegistrationInfo>
  <Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>
  <Principals><Principal id="Author"><UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel></Principal></Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <IdleSettings><StopOnIdleEnd>false</StopOnIdleEnd><RestartOnIdle>false</RestartOnIdle></IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <ExecutionTimeLimit>PT0S</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>
  </Settings>
  <Actions Context="Author"><Exec><Command>{cmd}</Command><Arguments>{args}</Arguments><WorkingDirectory>{wd}</WorkingDirectory></Exec></Actions>
</Task>
"""


# Runs at sign-in as whoever signs in (BUILTIN\\Users), in their desktop session.
GUARD_XML = TASK_XML.replace(
    "<Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>",
    "<Triggers><LogonTrigger><Enabled>true</Enabled></LogonTrigger></Triggers>").replace(
    "<UserId>S-1-5-18</UserId><RunLevel>HighestAvailable</RunLevel>",
    "<GroupId>S-1-5-32-545</GroupId><RunLevel>LeastPrivilege</RunLevel>").replace(
    "Blocks distracting sites and apps during focus time.",
    "Keeps the focus mode's app in front during a Focus Lock session.")


# The one-shot installer run (SYSTEM, no trigger: the service starts it).
UPDATE_XML = TASK_XML.replace(
    "<Triggers><BootTrigger><Enabled>true</Enabled></BootTrigger></Triggers>", "").replace(
    "<ExecutionTimeLimit>PT0S</ExecutionTimeLimit>", "<ExecutionTimeLimit>PT30M</ExecutionTimeLimit>").replace(
    "<RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure>", "").replace(
    "Blocks distracting sites and apps during focus time. Remove from Settings, Apps (or: focus_lock.py uninstall)",
    "Installs a Focus Lock update (the service starts it; removed afterwards).")


def xml_escape(s):
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")


def install(source=None):
    HOME.mkdir(parents=True, exist_ok=True)
    REQUESTS.mkdir(exist_ok=True)
    src_cfg = src_config()
    if not FROZEN:  # the packaged app stays where the installer put it; nothing to copy
        shutil.copy2(__file__, HOME / "focus_lock.py")
    try:  # the Update button compares this with the source folder later
        if FROZEN:
            info = {"source": "app", "version": __version__, "exe": sys.executable, "at": iso(now())}
        else:
            info = {"source": str(source or HERE), "sha": file_sha(HOME / "focus_lock.py"),
                    "cfg_sha": file_sha(src_cfg) if src_cfg.exists() else None, "at": iso(now())}
        write_json(installed_info_path(), info)
    except OSError as e:
        print(f"Could not record the install source (Update button): {e}")
    if src_cfg.exists() and src_cfg.resolve() != CONFIG.resolve():
        new_cfg = read_json(src_cfg, {})
        old = read_json(CONFIG, None)
        if old:  # keep what was added and ticked in the window
            og = old.get("groups") or groups_from_lists(old.get("sites", []), old.get("apps", []))
            names = {g["name"] for g in og}
            new_cfg["groups"] = og + [g for g in new_cfg.get("groups", []) if g["name"] not in names]
            if old.get("presets"):  # keep his saved sets
                new_cfg["presets"] = {**new_cfg.get("presets", {}), **old["presets"]}
            if old.get("modes"):  # keep focus apps added in the window
                mine = {m["name"] for m in old["modes"]}
                new_cfg["modes"] = old["modes"] + [m for m in new_cfg.get("modes", []) if m["name"] not in mine]
        new_cfg.pop("sites", None)
        new_cfg.pop("apps", None)
        write_json(CONFIG, new_cfg)
    load_config(CONFIG)  # fail early on a broken config
    if IS_WIN:
        # Users may drop request files; only admins can change the program or config.
        run(["icacls", str(REQUESTS), "/grant", "*S-1-5-32-545:(OI)(CI)M"])
        run(["schtasks", "/End", "/TN", TASK_NAME])
        exe, a = self_cmd("daemon")
        xml = TASK_XML.format(cmd=xml_escape(exe), args=xml_escape(a),
                              wd=xml_escape(str(HOME)))
        xml_file = HOME / "task.xml"
        xml_file.write_text(xml, encoding="utf-16")
        r = run(["schtasks", "/Create", "/TN", TASK_NAME, "/XML", str(xml_file), "/F"])
        if r.returncode:
            sys.exit("Could not create the scheduled task: " + (r.stderr or r.stdout))
        run(["schtasks", "/Run", "/TN", TASK_NAME])
        # The guard (keeps a focus mode's app in front) must run as the signed-in user, not SYSTEM.
        exe, a = self_cmd("guard")
        gxml = GUARD_XML.format(cmd=xml_escape(exe), args=xml_escape(a),
                                wd=xml_escape(str(HOME)))
        gfile = HOME / "guard-task.xml"
        gfile.write_text(gxml, encoding="utf-16")
        r = run(["schtasks", "/Create", "/TN", GUARD_TASK, "/XML", str(gfile), "/F"])
        if r.returncode:
            print("Could not create the guard task (focus modes still work from the window): " + (r.stderr or r.stdout))
        public = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop" / "Focus Lock.lnk"
        if FROZEN:  # the installer makes the Start menu and desktop shortcuts (replacing the Python one)
            print(f"Installed Focus Lock {__version__}. Service: Task Scheduler '{TASK_NAME}' (SYSTEM).")
        ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('{lnk}');"
              "$s.TargetPath='{exe}';$s.Arguments='\"{py}\" ui';$s.WorkingDirectory='{wd}';"
              "$s.IconLocation='%SystemRoot%\\System32\\imageres.dll,77';$s.Save()").format(
            lnk=public, exe=pythonw(), py=HOME / "focus_lock.py", wd=HOME)
        if not FROZEN:
            run(["powershell", "-NoProfile", "-Command", ps])
            print(f"Installed. Service: Task Scheduler '{TASK_NAME}' (SYSTEM). Shortcut: {public}")
    elif IS_MAC:
        os.chmod(REQUESTS, 0o1777)
        plist = Path(f"/Library/LaunchDaemons/{MAC_LABEL}.plist")
        plist.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{MAC_LABEL}</string>
<key>ProgramArguments</key><array><string>{sys.executable}</string><string>{HOME / 'focus_lock.py'}</string><string>daemon</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
""")
        run(["launchctl", "bootout", "system", str(plist)])
        run(["launchctl", "bootstrap", "system", str(plist)])
        agent = Path(f"/Library/LaunchAgents/{MAC_LABEL}.guard.plist")
        agent.write_text(f"""<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0"><dict>
<key>Label</key><string>{MAC_LABEL}.guard</string>
<key>ProgramArguments</key><array><string>{sys.executable}</string><string>{HOME / 'focus_lock.py'}</string><string>guard</string></array>
<key>RunAtLoad</key><true/><key>KeepAlive</key><true/>
</dict></plist>
""")
        print(f"Installed. Service: {plist}. Window: python3 '{HOME / 'focus_lock.py'}' ui")
    else:
        sys.exit("Windows and macOS only.")
    wait_for_update(None, 15)
    s, err = read_status()
    print(status_text(s, err))


def uninstall():
    if IS_WIN:
        run(["schtasks", "/End", "/TN", TASK_NAME])
        run(["schtasks", "/Delete", "/TN", TASK_NAME, "/F"])
        run(["schtasks", "/End", "/TN", GUARD_TASK])
        run(["schtasks", "/Delete", "/TN", GUARD_TASK, "/F"])
        run(["schtasks", "/Delete", "/TN", UPDATE_TASK, "/F"])
        lnk = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop" / "Focus Lock.lnk"
        lnk.unlink(missing_ok=True)
    elif IS_MAC:
        plist = Path(f"/Library/LaunchDaemons/{MAC_LABEL}.plist")
        run(["launchctl", "bootout", "system", str(plist)])
        plist.unlink(missing_ok=True)
        Path(f"/Library/LaunchAgents/{MAC_LABEL}.guard.plist").unlink(missing_ok=True)
    time.sleep(1)
    st = read_json(STATE, {})
    set_hosts([])
    set_policy([], st)
    flush_dns()
    if st.get("session_start"):
        log_session(parse(st["session_start"]), now(), st.get("session_kind", ""), True)
    for p in [STATE, STATUS, HOME / "task.xml", HOME / "guard-task.xml", HOME / "focus_lock.py"]:
        Path(p).unlink(missing_ok=True)
    shutil.rmtree(REQUESTS, ignore_errors=True)
    shutil.rmtree(UPDATE_DIR, ignore_errors=True)
    print(f"Removed. Sites unblocked. Session log kept at {LOG}.")


# ---------------------------------------------------------------- self test

def selftest():
    cfg = load_config(src_config())
    assert not [b for b in cfg["schedule"] if not b.get("off")], "config should have no schedule"
    cfg["schedule"] = [{"days": "Mon-Fri", "from": "10:00", "to": "12:30"}]  # the feature still works if turned on
    tmpd = Path(tempfile.mkdtemp())
    hosts = tmpd / "hosts"
    hosts.write_text("127.0.0.1 localhost\n# my line\n", encoding="utf-8")
    st = {}
    globals()["LOG"], globals()["ERRLOG"] = tmpd / "sessions.csv", tmpd / "errors.log"
    tue10 = dt.datetime(2026, 12, 8, 10, 30)  # a Tuesday
    sat = dt.datetime(2026, 12, 5, 15, 0)

    s = tick(cfg, st, sat, hosts, do_policy=False, do_apps=False)
    assert not s["active"] and MARK_BEGIN not in hosts.read_text(), "Saturday should be free"
    s = tick(cfg, st, tue10, hosts, do_policy=False, do_apps=False)
    body = hosts.read_text()
    assert s["active"] and "0.0.0.0 www.youtube.com" in body and "# my line" in body, body
    tick(cfg, st, tue10, hosts, do_policy=False, do_apps=False)
    assert hosts.read_text().count(MARK_BEGIN) == 1, "block must not repeat"
    # stop early with the wrong phrase: nothing happens
    st["stop_at"] = None
    global REQUESTS, LOG, ERRLOG
    saved = REQUESTS
    REQUESTS = tmpd / "req"
    LOG, ERRLOG = tmpd / "sessions.csv", tmpd / "errors.log"  # never touch the real log
    REQUESTS.mkdir()
    (REQUESTS / "1.json").write_text(json.dumps({"action": "stop", "phrase": "nope"}))
    tick(cfg, st, tue10, hosts, do_policy=False, do_apps=False)
    assert not st.get("stop_at")
    (REQUESTS / "2.json").write_text(json.dumps({"action": "stop", "phrase": cfg["stop_phrase"]}))
    s = tick(cfg, st, tue10, hosts, do_policy=False, do_apps=False)
    assert st.get("stop_at") and s["active"], "stop waits"
    later = tue10 + dt.timedelta(minutes=int(cfg["stop_wait_minutes"]) + 1)
    s = tick(cfg, st, later, hosts, do_policy=False, do_apps=False)
    assert not s["active"] and MARK_BEGIN not in hosts.read_text(), "block lifted after wait"
    # focus now on a Saturday
    (REQUESTS / "3.json").write_text(json.dumps({"action": "start", "minutes": 25}))
    s = tick(cfg, st, sat, hosts, do_policy=False, do_apps=False)
    assert s["active"] and s["kind"] == "focus now"
    s = tick(cfg, st, sat + dt.timedelta(minutes=26), hosts, do_policy=False, do_apps=False)
    assert not s["active"]
    # sites: add any time, remove only while free
    cfgp = tmpd / "config.json"
    (REQUESTS / "4.json").write_text(json.dumps({"action": "add_site", "site": "https://www.Facebook.com/watch"}))
    tick(cfg, st, sat, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    saved_cfg = json.loads(cfgp.read_text())
    assert any(g["name"] == "facebook.com" for g in saved_cfg["groups"]) and "sites" not in saved_cfg
    (REQUESTS / "5.json").write_text(json.dumps({"action": "start", "minutes": 30}))
    tick(cfg, st, sat, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "0.0.0.0 www.facebook.com" in hosts.read_text()
    (REQUESTS / "6.json").write_text(json.dumps({"action": "remove_site", "site": "youtube.com"}))
    s = tick(cfg, st, sat, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "youtube.com" in cfg["sites"] and s["note"], "no removing while focused"
    later = sat + dt.timedelta(minutes=31)
    tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    (REQUESTS / "7.json").write_text(json.dumps({"action": "remove_site", "site": "facebook.com"}))
    tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "facebook.com" not in cfg["sites"]
    # tick boxes: Discord off = no discord.com, no Discord.exe; can't untick mid-session
    (REQUESTS / "8.json").write_text(json.dumps({"action": "toggle", "name": "Discord", "on": False}))
    tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "discord.com" not in cfg["sites"] and "Discord.exe" not in cfg["apps"], cfg["apps"]
    assert "steam.exe" in cfg["apps"]
    (REQUESTS / "9.json").write_text(json.dumps({"action": "start", "minutes": 20}))
    tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "discord.com" not in hosts.read_text() and "0.0.0.0 youtube.com" in hosts.read_text()
    (REQUESTS / "a.json").write_text(json.dumps({"action": "toggle", "name": "Steam", "on": False}))
    s = tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "steam.exe" in cfg["apps"] and s["note"], "no unticking mid-session"
    (REQUESTS / "b.json").write_text(json.dumps({"action": "toggle", "name": "Discord", "on": True}))
    tick(cfg, st, later, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "0.0.0.0 discord.com" in hosts.read_text() and "Discord.exe" in cfg["apps"], "ticking on works mid-session"
    # saved sets: Light = all but Discord; mid-session a set can only add blocks
    assert set(cfg["presets"]) >= {"Deep work", "Light"} and "Discord" not in cfg["presets"]["Light"]
    s = tick(cfg, st, later + dt.timedelta(minutes=30), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not s["active"]
    (REQUESTS / "c.json").write_text(json.dumps({"action": "apply_preset", "name": "Light"}))
    tick(cfg, st, later + dt.timedelta(minutes=30), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "Discord.exe" not in cfg["apps"] and "steam.exe" in cfg["apps"]
    assert matching_preset(cfg) == "Light"
    (REQUESTS / "d.json").write_text(json.dumps({"action": "toggle", "name": "Netflix", "on": False}))
    (REQUESTS / "e.json").write_text(json.dumps({"action": "save_preset", "name": "  Study   time "}))
    tick(cfg, st, later + dt.timedelta(minutes=30), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "Study time" in cfg["presets"] and "Netflix" not in cfg["presets"]["Study time"]
    assert matching_preset(cfg) == "Study time"
    assert "Study time" in json.loads(cfgp.read_text())["presets"]
    t2 = later + dt.timedelta(minutes=31)
    (REQUESTS / "f.json").write_text(json.dumps({"action": "start", "minutes": 10}))
    (REQUESTS / "g.json").write_text(json.dumps({"action": "apply_preset", "name": "Deep work"}))
    tick(cfg, st, t2, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "Discord.exe" in cfg["apps"] and "0.0.0.0 netflix.com" in hosts.read_text(), "adding mid-session ok"
    (REQUESTS / "h.json").write_text(json.dumps({"action": "apply_preset", "name": "Study time"}))
    s = tick(cfg, st, t2, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "netflix.com" in cfg["sites"] and "Netflix" in s["note"], "no loosening mid-session"
    (REQUESTS / "i.json").write_text(json.dumps({"action": "delete_preset", "name": "Study time"}))
    tick(cfg, st, t2, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "Study time" not in cfg["presets"]
    # focus modes: Editing opens Resolve and keeps it in front, for that session only
    t3 = t2 + dt.timedelta(minutes=11)
    s = tick(cfg, st, t3, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not s["active"] and s["mode"] is None
    ed = find_mode(cfg, "Editing")
    assert ed and mode_target(ed, win=True) == (ed["windows"], "resolve.exe")
    assert mode_target(ed, win=False)[1] == "davinci resolve"
    (REQUESTS / "j.json").write_text(json.dumps({"action": "start", "minutes": 60, "mode": "Editing"}))
    s = tick(cfg, st, t3, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["mode"]["name"] == "Editing" and s["kind"] == "focus now: Editing", s["kind"]
    (REQUESTS / "k.json").write_text(json.dumps({"action": "start", "minutes": 90, "mode": "Nope"}))
    s = tick(cfg, st, t3, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["mode"]["name"] == "Editing", "unknown mode ignored, session made longer"
    (REQUESTS / "l.json").write_text(json.dumps({"action": "remove_mode", "name": "Editing"}))
    s = tick(cfg, st, t3, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert find_mode(cfg, "Editing") and s["note"], "no removing the mode in use"
    (REQUESTS / "m.json").write_text(json.dumps({"action": "add_mode", "name": "Coding",
                                                  "path": "C:\\Code\\Code.exe", "app_name": "VS Code"}))
    (REQUESTS / "n.json").write_text(json.dumps({"action": "start", "minutes": 5, "mode": "Coding"}))
    s = tick(cfg, st, t3, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert find_mode(cfg, "Coding") and s["mode"]["name"] == "Editing" and s["note"], "no switching mode mid-session"
    assert any(m["name"] == "Coding" for m in json.loads(cfgp.read_text())["modes"])
    s = tick(cfg, st, t3 + dt.timedelta(minutes=91), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not s["active"] and s["mode"] is None and st["mode"] is None, "mode ends with the session"
    (REQUESTS / "o.json").write_text(json.dumps({"action": "start", "minutes": 5}))
    s = tick(cfg, st, t3 + dt.timedelta(minutes=92), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["mode"] is None, "plain session has no mode"
    (REQUESTS / "p.json").write_text(json.dumps({"action": "remove_mode", "name": "Coding"}))
    tick(cfg, st, t3 + dt.timedelta(minutes=92), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not find_mode(cfg, "Coding")
    allow = ed["allow"]
    for fg, cls, want in [("Resolve.exe", "Qt5QWindowIcon", "ok"), ("chrome.exe", "Chrome_WidgetWin_1", "push"),
                          ("explorer.exe", "CabinetWClass", "ok"), ("explorer.exe", "WorkerW", "front"),
                          ("explorer.exe", "Shell_TrayWnd", "ok"), ("Discord.exe", "", "push"),
                          ("Taskmgr.exe", "", "ok"), ("pythonw.exe", "TkTopLevel", "ok"), (None, None, "ok"),
                          ("ApplicationFrameHost.exe", "", "push")]:
        assert guard_action(fg, cls, "resolve.exe", allow) == want, (fg, cls)
    assert guard_action("finder", "", "davinci resolve", allow) == "ok"
    # never blocked: T3 Code by default, any spelling, on both computers, in every mode; tick boxes don't close it
    assert cfg["never_block"] == ["T3 Code"], cfg["never_block"]
    for fg in ("T3 Code.exe", "t3 code (beta).exe", "t3 code (beta)", "t3 code"):
        assert guard_action(fg, "Chrome_WidgetWin_1", "resolve.exe", allow, cfg["never_block"]) == "ok", fg
    assert guard_action("T3 Code.exe", "", "resolve.exe", allow, []) == "push"
    assert app_key("C:\\Users\\x\\AppData\\Local\\Programs\\T3 Code\\T3 Code (Beta).exe") == "t3 code"
    assert close_apps(["T3 Code (Beta).exe"], ["T3 Code"]) == []
    t4 = t3 + dt.timedelta(minutes=92)
    (REQUESTS / "n1.json").write_text(json.dumps({"action": "never_add", "name": "C:\\Apps\\Obsidian.exe"}))
    s = tick(cfg, st, t4, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and "Obsidian" not in cfg["never_block"] and "focus session ends" in (s["note"] or ""), s["note"]
    (REQUESTS / "n2.json").write_text(json.dumps({"action": "never_remove", "name": "t3 code (beta)"}))
    s = tick(cfg, st, t4, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert cfg["never_block"] == [] and s["never_block"] == [], "removing is always allowed"
    cfg["never_block"] = ["T3 Code"]
    assert guard_action("google chrome", "", "davinci resolve", allow) == "push"
    assert app_label("C:\\Program Files\\Blackmagic Design\\DaVinci Resolve\\Resolve.exe") == "Resolve"
    assert app_label("/Applications/DaVinci Resolve.app") == "DaVinci Resolve"
    assert "<GroupId>S-1-5-32-545</GroupId>" in GUARD_XML and "<LogonTrigger>" in GUARD_XML
    # pomodoro: 25/5 x4 with a 15 min long break after round 4 never happens (no break after the last round)
    REQUESTS.mkdir(exist_ok=True)
    pst, pt = {}, dt.datetime(2026, 12, 12, 9, 0)  # a Saturday, nothing scheduled
    p = pomo_clean({"work": 25, "short_break": 5, "long_break": 15, "long_every": 2, "rounds": 4})
    assert [x[:2] for x in pomo_plan(p)] == [("focus", 25), ("break", 5), ("focus", 25), ("break", 15),
                                             ("focus", 25), ("break", 5), ("focus", 25)], pomo_plan(p)
    assert pomo_total(p) == 125
    assert pomo_clean({"work": 180, "short_break": 60, "rounds": 24}, 720)["rounds"] == 3, "fits max_focus_minutes"
    assert pomo_clean({"work": "x", "rounds": 0})["work"] == 25 and pomo_clean({"rounds": 0})["rounds"] == 1
    (REQUESTS / "p1.json").write_text(json.dumps({"action": "start", "pomodoro": p, "mode": "Editing"}))
    s = tick(cfg, pst, pt, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["pomodoro"]["phase"] == "focus" and s["pomodoro"]["round"] == 1, s["pomodoro"]
    assert s["mode"] and s["mode"]["name"] == "Editing" and "pomodoro 4x25/5" in s["kind"], s["kind"]
    assert "0.0.0.0 www.youtube.com" in hosts.read_text() and cfg["pomodoro"]["long_every"] == 2
    assert "Round 1 of 4" in status_text(s, None) and "Break at 9:25 AM" in status_text(s, None), status_text(s, None)
    s = tick(cfg, pst, pt + dt.timedelta(minutes=27), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["pomodoro"]["phase"] == "break" and not s["pomodoro"]["long"], s["pomodoro"]
    assert s["mode"] is None and s["session_mode"] == "Editing", "the guard lets go on a break"
    assert "0.0.0.0 www.youtube.com" in hosts.read_text(), "sites stay blocked on breaks unless free_breaks"
    s = tick(cfg, pst, pt + dt.timedelta(minutes=57), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["pomodoro"]["phase"] == "break" and s["pomodoro"]["long"] and s["pomodoro"]["round"] == 2, s["pomodoro"]
    assert pomo_message(s)[0].startswith("Long break")
    s = tick(cfg, pst, pt + dt.timedelta(minutes=71), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["pomodoro"]["phase"] == "focus" and s["pomodoro"]["round"] == 3 and s["mode"]["name"] == "Editing"
    (REQUESTS / "p2.json").write_text(json.dumps({"action": "start", "pomodoro": p}))
    s = tick(cfg, pst, pt + dt.timedelta(minutes=72), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert "once this focus session ends" in (s["note"] or "") and s["pomodoro"]["round"] == 3
    s = tick(cfg, pst, pt + dt.timedelta(minutes=125), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not s["active"] and not pst.get("pomo") and not pst.get("mode") and s["pomodoro"] is None
    assert MARK_BEGIN not in hosts.read_text()
    assert "pomodoro 4x25/5: Editing" in LOG.read_text(), LOG.read_text()
    # free breaks: sites lift on the break and come back for the next round
    (REQUESTS / "p3.json").write_text(json.dumps({"action": "start", "pomodoro": {**p, "free_breaks": True}}))
    pt2 = pt + dt.timedelta(hours=3)
    s = tick(cfg, pst, pt2, hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and "0.0.0.0 www.youtube.com" in hosts.read_text() and s["mode"] is None
    s = tick(cfg, pst, pt2 + dt.timedelta(minutes=26), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["pomodoro"]["phase"] == "break" and MARK_BEGIN not in hosts.read_text()
    assert pomo_key(s) and pomo_announce(s, pomo_key(s)) == pomo_key(s), "same phase: no note"
    s = tick(cfg, pst, pt2 + dt.timedelta(minutes=31), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["pomodoro"]["round"] == 2 and "0.0.0.0 www.youtube.com" in hosts.read_text()
    # "Focus longer" during a pomodoro: the rounds run, then plain focus to the new end
    (REQUESTS / "p4.json").write_text(json.dumps({"action": "start", "minutes": 300}))
    s = tick(cfg, pst, pt2 + dt.timedelta(minutes=32), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    s = tick(cfg, pst, pt2 + dt.timedelta(minutes=200), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert s["active"] and s["pomodoro"] is None and pomo_message(s)[0] == "Pomodoro done"
    s = tick(cfg, pst, pt2 + dt.timedelta(minutes=400), hosts, do_policy=False, do_apps=False, cfg_path=cfgp)
    assert not s["active"] and MARK_BEGIN not in hosts.read_text()
    cfg["pomodoro"] = pomo_clean(None)
    # old flat config converts to groups
    g = groups_from_lists(["youtube.com", "youtu.be", "example.org"], ["steam.exe", "foo.exe"])
    assert [x["name"] for x in g] == ["YouTube", "Steam", "example.org", "foo.exe"], g
    # typed lengths
    t0 = dt.datetime(2026, 12, 7, 14, 0)
    for text, want in [("45", 45), ("45m", 45), ("1h30", 90), ("2h", 120), ("3:30 pm", 90),
                       ("15:30", 90), ("3:30", 90), ("9 am", 19 * 60), ("9:00 am", 19 * 60), ("abc", None)]:
        got = parse_length(text, t0)
        assert got == want, (text, got, want)
    REQUESTS = saved
    assert hosts.read_text().startswith("127.0.0.1 localhost")
    shutil.rmtree(tmpd)
    print("selftest ok:", len(domains(cfg)), "host names;", "schedule:",
          "; ".join(f"{b['days']} {b['from']}-{b['to']}" for b in cfg["schedule"] if not b.get("off")))


# ---------------------------------------------------------------- main

def main():
    args = [a for a in sys.argv[1:] if a not in ("--pause", "--pause-on-error")]
    pause = "--pause" in sys.argv
    pause_on_error = "--pause-on-error" in sys.argv
    source = None
    if "--source" in args:
        i = args.index("--source")
        source = args[i + 1] if i + 1 < len(args) else None
        args = args[:i] + args[i + 2:]
    failed = True
    cmd = args[0] if args else "ui"
    try:
        if cmd in ("install", "uninstall"):
            if not is_admin():
                if IS_WIN:
                    relaunch_elevated([cmd], source=source)
                    failed = False
                    return
                sys.exit(f"Run with sudo: sudo python3 {__file__} {cmd}")
            install(source) if cmd == "install" else uninstall()
        elif cmd == "daemon":
            daemon()
        elif cmd == "ui":
            ui()
        elif cmd == "guard":
            guard()
        elif cmd == "notify":
            toast(*(args[1:3] + ["", ""])[:2])
        elif cmd == "pomodoro":
            rest, mode = args[1:], None
            if "--mode" in rest:
                i = rest.index("--mode")
                mode, rest = " ".join(rest[i + 1:]), rest[:i]
            p = dict(read_json(STATUS, {}).get("pomodoro_settings") or POMO_DEFAULT)
            nums = [int(x) for x in " ".join(rest).replace("/", " ").replace("x", " ").split() if x.isdigit()]
            for k, v in zip(("work", "short_break", "rounds", "long_break", "long_every"), nums):
                p[k] = v
            send("start", minutes=pomo_total(pomo_clean(p)), pomodoro=p, mode=mode)
            start_guard()
            prev = read_json(STATUS, {}).get("updated")
            wait_for_update(prev)
            print(status_text(*read_status()))
        elif cmd == "start":
            rest, mode = args[1:], None
            if "--mode" in rest:
                i = rest.index("--mode")
                mode, rest = " ".join(rest[i + 1:]), rest[:i]
            send("start", minutes=parse_length(" ".join(rest) or "50") or 50, mode=mode)
            if mode:
                start_guard()
            prev = read_json(STATUS, {}).get("updated")
            wait_for_update(prev)
            print(status_text(*read_status()))
        elif cmd == "stop":
            s, _ = read_status()
            phrase = s["stop_phrase"] if s else load_config()["stop_phrase"]
            typed = input(f'Type "{phrase}" to stop: ')
            send("stop", phrase=typed)
            prev = read_json(STATUS, {}).get("updated")
            wait_for_update(prev)
            print(status_text(*read_status()))
        elif cmd == "status":
            print(status_text(*read_status()))
        elif cmd == "update":
            send("update_now")
            print("Asked the service to update now (packaged app). It installs and restarts by itself.")
        elif cmd == "selftest":
            selftest()
        else:
            print(__doc__)
        failed = False
    finally:
        if IS_WIN and sys.stdin and (pause or (pause_on_error and failed)):
            input("\nPress Enter to close.")


if __name__ == "__main__":
    main()
