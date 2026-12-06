# Focus Lock

A distraction blocker for Windows (and, more simply, macOS) that you start yourself: pick how long, pick what to block, and it stays on until the time is up. Quitting early takes a typed sentence and a 10-minute wait, so the decision to stop isn't a single click.

One Python file, standard library only (Python 3.8+). The window uses a dark design modelled on T3 Code.

## What it does

- **Set a time.** Type how long or until when (`45`, `1h30`, `3:30 pm`), or press 25 / 50 / 90 min. Starting again while on only ever makes the session longer.
- **Tick what to block.** One row per thing: YouTube, TikTok, Instagram, Reddit, X / Twitter, Twitch, Netflix, 9gag, Discord, Steam, Epic Games. Rows can cover websites and Windows apps (Discord, Steam and Epic are closed every 5 s while on). **Add website** adds your own. Ticking works any time; unticking only between sessions.
- **Sets.** Save the boxes ticked now under a name (ships with *Deep work* and *Light*). Mid-session a set can only add blocks.
- **Focus modes.** "What are you focusing on?" *Editing* opens DaVinci Resolve and keeps it in front for the whole session: any other app brought forward is minimised and the mode's app comes back within half a second. File Explorer, Task Manager and Start stay usable. **Add app...** makes your own mode for any program.
- **Never blocked.** Apps you list here (T3 Code to start with) stay usable in every focus mode and are never closed, even mid-session. Adding one waits until no session is running; removing one works any time.
- **Pomodoro.** Focus, break, repeat: 25 min on and 5 off for 4 rounds, a long break after every N rounds, or your own numbers (the 25 / 5 and 50 / 10 buttons fill them in). On a break the focus mode's app lets go; sites stay blocked unless you tick *Sites free on breaks* (Pomodoro tab next to Timer). A chime and a small note pop up at every switch. Your last numbers are remembered.
- **Stop early.** Type the sentence in `stop_phrase`; sites unblock `stop_wait_minutes` later.
- **Session log.** Every session goes in `sessions.csv` (date, start, end, minutes, kind, ended early).

## How it blocks

- Sites go to `0.0.0.0` in the hosts file (every browser and app); hand edits are undone within 5 s.
- Chrome and Edge also get them in their `URLBlocklist` policy (Windows), so open tabs show Chrome's "blocked" page at once.
- A background service (Task Scheduler task **Focus Lock**, runs as SYSTEM) does the blocking and does nothing until a session starts.
- A per-user **guard** (task **Focus Lock Guard**) keeps a focus mode's app in front; the service restarts it if it is killed.

## Install

**Windows: download [FocusLockSetup.exe](https://github.com/MegaIndian/focus-lock/releases/latest) and run it.** That's everything: Python is bundled, and the installer sets up the app, the background service, the guard and the Start menu and desktop shortcuts, then opens the window.

- Windows asks for admin permission once (the service edits the hosts file).
- The download isn't code-signed yet, so SmartScreen may say "Windows protected your PC": click **More info**, then **Run anyway**.
- **Updating:** run a newer FocusLockSetup.exe over the old one (the window's **Update** button opens the download page). Your sites, sets, modes and session log are kept, and a running focus session keeps going.
- **Removing:** Settings, Apps, Focus Lock, Uninstall. Sites unblock at once; the session log and config stay in `C:\ProgramData\FocusLock`.

### From source (Windows or macOS)

1. Install Python 3 from python.org.
2. Copy `config.example.json` to `config.json` and edit it if you like (sites, sets, modes, stop sentence). Without a `config.json` the example is used.
3. Windows: double-click **Install Focus Lock.bat** and approve the admin prompt. macOS: `sudo python3 focus_lock.py install` (a LaunchDaemon; hosts file only, no browser policy).

When installed from a folder, the window's **Update** button checks that folder every minute and turns blue (*Update available*) when `focus_lock.py` or `config.json` there has changed; click it, approve the Windows permission box, and the window reopens on the new version. **Remove Focus Lock.bat** removes the tasks, shortcut, hosts lines and browser policy (the session log is kept).

### Building the installer

Every push runs `.github/workflows/build.yml` on Windows: self-test, PyInstaller app (`FocusLock.exe`, one exe that is the window, the service and the guard), Inno Setup installer (`packaging/FocusLock.iss`), then a real install, block, unblock and uninstall on the runner. Pushing a `v1.2.3` tag publishes the installer as a release.

## Commands

```
python focus_lock.py ui                         the window
python focus_lock.py start 50                   focus for 50 minutes (or: start 3:30 pm)
python focus_lock.py start 2h --mode Editing    focus mode
python focus_lock.py pomodoro 25/5 x4           Pomodoro: focus/break minutes, rounds (--mode works too)
python focus_lock.py stop                       ask to stop (unlocks after the wait)
python focus_lock.py status
python focus_lock.py selftest                   blocking logic on a scratch hosts file; safe anywhere
python focus_lock.py install | uninstall
```

## Config

| Key | What |
|---|---|
| `groups` | Tick-box rows: `name`, `sites`, `apps` (process names), `on` |
| `presets` | Named sets: lists of group names |
| `modes` | Focus modes: `name`, `app_name`, `windows` (path to the .exe), `mac` (app name), `allow` (other apps allowed in front) |
| `pomodoro` | Last Pomodoro numbers: `work`, `short_break`, `long_break`, `long_every`, `rounds`, `free_breaks` |
| `never_block` | Apps no focus mode pushes back and no tick box closes (default `["T3 Code"]`; case, `.exe` and a trailing `(...)` ignored) |
| `stop_phrase`, `stop_wait_minutes` | What to type to stop early, and the wait after |
| `max_focus_minutes` | Longest session allowed |
| `schedule` | Optional automatic blocks, e.g. `[{"days": "Mon-Fri", "from": "10:00", "to": "12:30"}]`; empty = only when you start it |

## Limits

- A video already playing may keep buffering a minute or two after focus starts; a reload is blocked.
- Phones aren't covered.
- An admin can always remove it. The friction is the point, not a cage.
- Apps running as admin can't be minimised by the guard (a Windows rule).

## License

MIT, see `LICENSE`.
