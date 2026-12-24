#!/usr/bin/env python3
"""Progress monitor for takeout_pipeline.py.

Collects state from SQLite, the latest run log, processes, disk and OneDrive,
prints a concise Hebrew status report, and optionally sends it via ntfy.

ntfy configuration (never printed):
  ~/.config/takeout-pipeline/ntfy.env  or  ~/takeout-pipeline/work/ntfy.env
  Key=Value lines, chmod 600 recommended:
    NTFY_TOPIC=my-topic
    NTFY_SERVER=https://ntfy.sh      # optional
    # or NTFY_URL=https://ntfy.sh/my-topic
    NTFY_TOKEN=tk_...                # optional
Environment variables with the same names override files.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
WORK = SCRIPT_DIR / "work"
LOGS = WORK / "logs"
STATE = WORK / "state.sqlite"
ERRORS = LOGS / "errors.log"
ISRAEL = ZoneInfo("Asia/Jerusalem")
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".wmv", ".flv"}


def parse_ts(line: str) -> dt.datetime | None:
    try:
        return dt.datetime.strptime(line[:23], "%Y-%m-%d %H:%M:%S,%f")
    except Exception:
        return None


def latest_log() -> Path | None:
    pointer = WORK / "last_run_log.txt"
    if pointer.exists():
        p = Path(pointer.read_text(encoding="utf-8").strip())
        if not p.is_absolute():
            p = SCRIPT_DIR / p
        if p.exists():
            return p
    cands = sorted(LOGS.glob("run_full_*.log"), key=lambda p: p.stat().st_mtime)
    return cands[-1] if cands else (LOGS / "pipeline.log")


def dir_size(path: Path) -> int:
    total = 0
    if not path.exists():
        return 0
    for root, _dirs, files in os.walk(path):
        for fn in files:
            try:
                total += (Path(root) / fn).stat().st_size
            except OSError:
                pass
    return total


def human(n: float | None) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f}{unit}"
        n /= 1024
    return f"{n:.1f}TB"


def proc_alive(pattern: str) -> bool:
    p = subprocess.run(["pgrep", "-f", pattern], capture_output=True)
    return p.returncode == 0


def tmux_alive(session: str = "takeout-full") -> bool:
    # Pipeline runs in its own tmux server socket (-L takeout) so restarts of the
    # default tmux server / claude session do not kill it.
    for args in (["tmux", "-L", "takeout", "has-session", "-t", session],
                 ["tmux", "has-session", "-t", session]):
        p = subprocess.run(args, capture_output=True)
        if p.returncode == 0:
            return True
    return False


def onedrive_free() -> tuple[str, int | None]:
    try:
        p = subprocess.run(["rclone", "about", "onedrive:"], capture_output=True, text=True, timeout=40)
        if p.returncode != 0:
            return "?", None
        m = re.search(r"Free:\s+([0-9.]+\s*[KMGTP]?i?B)", p.stdout)
        if not m:
            return "?", None
        s = m.group(1).replace(" ", "")
        mult = {"B": 1, "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4,
                "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4}
        mm = re.match(r"([0-9.]+)([KMGTP]?i?B)", s)
        if not mm:
            return s, None
        return s, int(float(mm.group(1)) * mult.get(mm.group(2), 1))
    except Exception:
        return "?", None


def read_state(run_start_utc: dt.datetime | None = None) -> dict:
    out = {"done": 0, "failed": 0, "duplicate_skipped": 0, "other": 0,
           "bytes_in": 0, "bytes_out": 0, "done_json": 0, "recent_failed": 0, "last_update": None}
    if not STATE.exists():
        return out
    try:
        con = sqlite3.connect(f"file:{STATE}?mode=ro", uri=True, timeout=10)
        rows = con.execute("SELECT status, COUNT(*) FROM items GROUP BY status").fetchall()
        for st, cnt in rows:
            if st in out:
                out[st] = cnt
            else:
                out["other"] += cnt
        out["bytes_in"], out["bytes_out"] = con.execute(
            "SELECT COALESCE(SUM(src_size),0), COALESCE(SUM(out_size),0) FROM items WHERE status='done'"
        ).fetchone()
        out["done_json"] = con.execute(
            "SELECT COUNT(*) FROM items WHERE status='done' AND json_src IS NOT NULL AND json_src != ''"
        ).fetchone()[0]
        cutoff_dt = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=1)
        if run_start_utc is not None and run_start_utc > cutoff_dt:
            cutoff_dt = run_start_utc
        cutoff = cutoff_dt.isoformat()
        out["recent_failed"] = con.execute(
            "SELECT COUNT(*) FROM items WHERE status='failed' AND updated_at >= ?", (cutoff,)
        ).fetchone()[0]
        out["last_update"] = con.execute("SELECT MAX(updated_at) FROM items").fetchone()[0]
        con.close()
    except Exception as e:
        out["state_error"] = str(e)
    return out


def read_log_info() -> dict:
    info = {
        "log_path": "", "last_item": None, "pending_total": None,
        "done_lines": 0, "recent_done": 0, "recent_video": 0, "recent_image": 0,
        "eta_hours": None, "finished": False, "last_line": "", "last_ts": None,
        "summary_status": None, "run_start_utc": None,
    }
    log = latest_log()
    if log is None or not log.exists():
        return info
    info["log_path"] = str(log)
    try:
        lines = log.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return info
    if not lines:
        return info
    info["last_line"] = lines[-1]
    info["last_ts"] = parse_ts(lines[-1])
    first_ts = parse_ts(lines[0])
    if first_ts is not None:
        try:
            info["run_start_utc"] = first_ts.replace(tzinfo=ISRAEL).astimezone(dt.timezone.utc)
        except Exception:
            info["run_start_utc"] = None
    for line in reversed(lines[-5000:]):
        m = re.search(r"\[item (\d+)/(\d+)\]", line)
        if m:
            info["last_item"] = int(m.group(1))
            info["pending_total"] = int(m.group(2))
            break
    if "TAKEOUT PIPELINE SUMMARY" in "\n".join(lines[-40:]):
        info["finished"] = True
        for line in lines[-35:]:
            m = re.search(r"status:\s*(\S+)", line)
            if m:
                info["summary_status"] = m.group(1)
    done_lines = [l for l in lines if "[done]" in l]
    info["done_lines"] = len(done_lines)
    now_ts = parse_ts(lines[-1]) or dt.datetime.now()
    recent = []
    for l in done_lines[-3000:]:
        t = parse_ts(l)
        if t is None:
            continue
        if (now_ts - t).total_seconds() <= 3600:
            recent.append(l)
    info["recent_done"] = len(recent)
    for l in recent:
        # "[done] <src> -> <dst> (..."
        m = re.search(r"\[done\]\s+(.+?)\s+->", l)
        if not m:
            continue
        src = m.group(1).lower()
        ext = os.path.splitext(src)[1]
        if ext in VIDEO_EXTS:
            info["recent_video"] += 1
        else:
            info["recent_image"] += 1
    if recent and info["last_item"] and info["pending_total"]:
        first_t = parse_ts(recent[0])
        last_t = parse_ts(recent[-1])
        if first_t and last_t:
            span_h = max((last_t - first_t).total_seconds() / 3600.0, 1e-6)
            rate_per_h = len(recent) / span_h
            remaining = max(0, info["pending_total"] - info["last_item"])
            if rate_per_h > 0:
                info["eta_hours"] = remaining / rate_per_h
    return info


def is_benign_fallback(line: str) -> bool:
    if "stage=compress-fallback" not in line:
        return False
    return ("unsupported image type" in line or "animated image" in line)


def read_errors(hours: int = 1, run_start_utc: dt.datetime | None = None) -> dict:
    out = {"total": 0, "recent": 0, "serious": 0, "benign": 0, "last": "", "last_serious": ""}
    if not ERRORS.exists():
        return out
    try:
        lines = ERRORS.read_text(encoding="utf-8", errors="replace").splitlines()
    except Exception:
        return out
    out["total"] = len(lines)
    cutoff = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=hours)
    if run_start_utc is not None and run_start_utc > cutoff:
        cutoff = run_start_utc
    recent = []
    for l in lines:
        try:
            t = dt.datetime.fromisoformat(l.split(" ", 1)[0])
            if t >= cutoff:
                recent.append(l)
        except Exception:
            pass
    out["recent"] = len(recent)
    for l in recent:
        if is_benign_fallback(l):
            out["benign"] += 1
        else:
            out["serious"] += 1
            out["last_serious"] = l
    if lines:
        out["last"] = lines[-1]
    return out


def build_report(*, include_onedrive: bool = True) -> tuple[str, dict]:
    local_now = dt.datetime.now(ISRAEL)
    ts = local_now.strftime("%d/%m %H:%M")
    lg = read_log_info()
    st = read_state(lg.get("run_start_utc"))
    err = read_errors(1, lg.get("run_start_utc"))
    alive = proc_alive(r"^python3 -u takeout_pipeline\.py")
    tmux_on = tmux_alive("takeout-full")
    rcd = proc_alive(r"rclone rcd --rc-addr 127\.0\.0\.1")
    serve = proc_alive(r"rclone serve http ")
    free_disk = shutil.disk_usage(SCRIPT_DIR).free
    zip_size = dir_size(WORK / "zipcache")
    tmp_size = dir_size(WORK / "tmp")
    od_str, od_bytes = onedrive_free() if include_onedrive else ("?", None)

    remaining_in_run = None
    if lg["last_item"] is not None and lg["pending_total"]:
        remaining_in_run = max(0, int(lg["pending_total"]) - int(lg["last_item"]))

    lines = []
    lines.append(f"📊 Takeout Pipeline — {ts} (IL)")
    icon = "🟢" if alive else "🔴"
    lines.append(f"{icon} תהליך: {'רץ' if alive else 'לא רץ'} ({'מנותק' if alive and not tmux_on else ('tmux ✓' if tmux_on else '✗')}) | rclone rcd={'✓' if rcd else '✗'} serve={'✓' if serve else '✗'}")
    if lg["last_item"] and lg["pending_total"]:
        lines.append(f"📦 בריצה: {lg['last_item']}/{lg['pending_total']} נרשמו | הושלמו סה״כ: {st['done']:,} | כפולים שדולגו: {st['duplicate_skipped']:,} | נכשלו: {st['failed']:,}")
    else:
        lines.append(f"📦 הושלמו סה״כ: {st['done']:,} | כפולים: {st['duplicate_skipped']:,} | נכשלו: {st['failed']:,}")
    if lg["recent_done"]:
        lines.append(
            f"⏱️ בשעה האחרונה: {lg['recent_done']} פריטים (תמונות {lg['recent_image']}, וידאו {lg['recent_video']})"
            + (f" | ETA גס: ~{lg['eta_hours']/24:.1f} ימים" if lg["eta_hours"] is not None else "")
        )
    else:
        lines.append("⏱️ בשעה האחרונה: לא הושלמו פריטים (אולי בהורדת ZIP או בקידוד וידאו ארוך)")
    lines.append(
        f"❌ שגיאות בשעה האחרונה: {err['recent']} (חמורות: {err['serious']}, fallback-benign: {err['benign']}) "
        f"| סה״כ errors.log: {err['total']} | כשלים חדשים ב-state: {st['recent_failed']}"
    )
    lines.append(f"💾 דיסק: {human(free_disk)} פנוי | zipcache: {human(zip_size)} | tmp: {human(tmp_size)}")
    lines.append(f"☁️ OneDrive פנוי: {od_str}")
    lines.append(f"📤 נפח שהועלה (done): {human(st['bytes_out'])} מתוך מקור {human(st['bytes_in'])}")
    if lg["finished"]:
        lines.append(f"🏁 הריצה הסתיימה: {lg['summary_status'] or 'ראו סיכום בלוג'}")
    if lg["last_ts"]:
        age_min = (dt.datetime.now() - lg["last_ts"]).total_seconds() / 60
        if alive and age_min > 30 and not lg["finished"]:
            lines.append(f"⚠️ הלוג לא התעדכן {age_min:.0f} דקות — ייתכן תור הורדת ZIP/קידוד ארוך או תקיעה")

    alerts = []
    if not alive and not lg["finished"] and (remaining_in_run is None or remaining_in_run > 0):
        alerts.append("⚠️ התהליך אינו רץ אך נותרו פריטים — ה-watchdog יפעיל מחדש אוטומטית")
    if free_disk < 5 * 1024**3:
        alerts.append(f"⚠️ מקום דיסק נמוך: {human(free_disk)} פנוי")
    if err["serious"] > 0:
        alerts.append(f"⚠️ יש {err['serious']} שגיאות חדשות חמורות ב-errors.log (ראו tail errors.log)")
    if st.get("recent_failed", 0) > 0:
        alerts.append(f"⚠️ יש {st['recent_failed']} פריטים שנכשלו בריצה הנוכחית")
    if st.get("done_json"):
        alerts.append(f"⚠️ קיימים {st['done_json']} קובצי JSON ב-state (אמורים להיות 0)")
    if alerts:
        lines.append("")
        lines.extend(alerts)
        lines.append("פעולות מומלצות: לבדוק את סוף הלוג/errors.log; אם התהליך מת — להפעיל מחדש את tmux; לדווח למשתמש אם נדרשת התערבות.")
    elif alive:
        lines.append("✅ מצב תקין — אין פעולה נדרשת")

    report = "\n".join(lines)
    data = {
        "time_il": local_now.isoformat(), "alive": alive, "tmux": tmux_on, "rcd": rcd, "serve": serve,
        "state": st, "log": {k: (str(v) if isinstance(v, Path) else v) for k, v in lg.items()},
        "errors": err, "disk_free": free_disk, "zipcache": zip_size, "tmp": tmp_size,
        "onedrive_free": od_bytes, "alerts": alerts,
    }
    return report, data


def load_ntfy_config() -> dict:
    cfg: dict[str, str] = {}
    for path in (WORK / "ntfy.env", Path.home() / ".config" / "takeout-pipeline" / "ntfy.env"):
        if path.exists():
            try:
                for raw in path.read_text(encoding="utf-8").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, v = line.split("=", 1)
                    cfg[k.strip()] = v.strip().strip('"').strip("'")
            except Exception:
                pass
    for k in ("NTFY_URL", "NTFY_TOPIC", "NTFY_SERVER", "NTFY_TOKEN"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


def send_ntfy(text: str, cfg: dict | None = None) -> tuple[bool, str]:
    cfg = cfg if cfg is not None else load_ntfy_config()
    url = cfg.get("NTFY_URL", "").strip()
    if not url and cfg.get("NTFY_TOPIC"):
        server = cfg.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
        url = f"{server}/{urllib.parse.quote(cfg['NTFY_TOPIC'].strip())}"
    if not url:
        return False, "ntfy not configured (missing NTFY_TOPIC/NTFY_URL)"
    if not re.match(r"^https?://", url):
        url = "https://" + url
    headers = {
        "Title": "Takeout Pipeline Status",
        "Tags": "bar_chart",
        "Priority": "default",
        "Content-Type": "text/plain; charset=utf-8",
    }
    token = cfg.get("NTFY_TOKEN", "").strip()
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = text.encode("utf-8")[:3800]
    try:
        req = urllib.request.Request(url, data=data, headers=headers, method="POST")
        with urllib.request.urlopen(req, timeout=20) as resp:
            resp.read(1024)
            return True, f"sent ({resp.status})"
    except Exception as e:
        return False, f"send failed: {type(e).__name__}: {e}"


# ---------------------------------------------------------------------------
# Merged machine-level watchdog (cron every 10 min) + hourly ntfy status
# ---------------------------------------------------------------------------

WATCHDOG_STATE = WORK / "watchdog_state.json"
LLM_LOG = LOGS / "watchdog_llm.log"
DEFAULT_LLM_SESSION = "ses_d74345d64ffd63nbJo1YnEo2KI"


def load_wd_state(path: Path) -> dict:
    state = {"errors_offset": ERRORS.stat().st_size if ERRORS.exists() else 0}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                state.update(data)
        except Exception:
            pass
    return state


def save_wd_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def parse_iso_utc(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        t = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc)
    except Exception:
        return None


def cooldown_ok(last_iso: str | None, now: dt.datetime, minutes: int) -> bool:
    last = parse_iso_utc(last_iso)
    if last is None:
        return True
    return (now - last).total_seconds() >= minutes * 60


def spawn_llm_alert(prompt_text: str, args) -> tuple[bool, str]:
    if args.no_llm:
        return False, "llm disabled"
    opencode = os.environ.get("OPENCODE_BIN") or str(Path.home() / ".opencode" / "bin" / "opencode")
    if not Path(opencode).exists():
        found = shutil.which("opencode")
        opencode = found or ""
    if not opencode:
        return False, "opencode binary not found"
    session = args.llm_session or os.environ.get("TAKEOUT_LLM_SESSION") or DEFAULT_LLM_SESSION
    cmd = [opencode, "run", "--session", session, "--auto", prompt_text]
    env = os.environ.copy()
    env["HOME"] = str(Path.home())
    env["PATH"] = f"{Path.home() / '.opencode' / 'bin'}:{Path.home() / '.local' / 'bin'}:{env.get('PATH', '')}"
    try:
        LOGS.mkdir(parents=True, exist_ok=True)
        with LLM_LOG.open("a", encoding="utf-8") as logf:
            logf.write(f"\n=== {dt.datetime.now(ISRAEL).isoformat()} LLM alert ===\n")
            logf.flush()
            subprocess.Popen(
                cmd, stdout=logf, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                start_new_session=True, env=env,
            )
        return True, f"spawned opencode run (session={session})"
    except Exception as e:
        return False, f"spawn failed: {type(e).__name__}: {e}"


def quota_probe(remote_path: str) -> bool:
    """Return True if a tiny range read from Google Drive succeeds (quota reset)."""
    candidates = [str(Path.home() / ".local" / "bin" / "rclone"), shutil.which("rclone") or ""]
    rclone = next((c for c in candidates if c and Path(c).exists()), "")
    if not rclone:
        return False
    try:
        p = subprocess.run(
            [rclone, "cat", remote_path, "--offset", "0", "--count", "16"],
            capture_output=True, timeout=45,
        )
        return p.returncode == 0 and len(p.stdout) >= 4 and p.stdout[:2] == b"PK"
    except Exception:
        return False


def restart_pipeline_from_cron() -> tuple[bool, str]:
    if proc_alive(r"^python3 -u takeout_pipeline\.py"):
        return True, "already running"
    ts = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    log_rel = f"work/logs/run_full_{ts}.log"
    log_path = SCRIPT_DIR / log_rel
    log_path.parent.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["HOME"] = str(Path.home())
    env["PATH"] = f"{Path.home() / '.local' / 'bin'}:/usr/local/bin:/usr/bin:/bin:{env.get('PATH', '')}"
    python = "/usr/bin/python3" if Path("/usr/bin/python3").exists() else sys.executable
    try:
        with log_path.open("ab") as logf:
            p = subprocess.Popen(
                [
                    python, "-u", "takeout_pipeline.py",
                    "--src", "gdrive:Takeout", "--dst", "onedrive:Media_Archive",
                    "--video-backend", "docker-vaapi", "--vaapi-qp", "30",
                ],
                cwd=str(SCRIPT_DIR), stdin=subprocess.DEVNULL, stdout=logf,
                stderr=subprocess.STDOUT, start_new_session=True, env=env,
            )
        (WORK / "last_run_log.txt").write_text(log_rel + "\n", encoding="utf-8")
        (WORK / "run.pid").write_text(str(p.pid) + "\n", encoding="utf-8")
        return True, log_rel
    except Exception as e:
        return False, f"restart failed: {type(e).__name__}: {e}"


def handle_quota_pause(args, now: dt.datetime) -> bool:
    """If work/quota_pause.json exists: stay silent while paused, or test & resume.

    Returns True when cron should stop this cycle (paused/resumed), False to run normally.
    """
    pause_path = WORK / "quota_pause.json"
    if not pause_path.exists():
        return False
    try:
        pdata = json.loads(pause_path.read_text(encoding="utf-8"))
    except Exception:
        pause_path.unlink(missing_ok=True)
        return False
    if proc_alive(r"^python3 -u takeout_pipeline\.py"):
        # Pipeline is already running (manual restart); clear stale pause marker.
        pause_path.unlink(missing_ok=True)
        return False
    resume_at = parse_iso_utc(pdata.get("resume_at"))
    now_il = now.astimezone(ISRAEL)
    if resume_at is not None and now < resume_at:
        # Keep errors offset current so old quota failures don't retrigger an alert later.
        state_path = Path(args.state_file)
        state = load_wd_state(state_path)
        if ERRORS.exists():
            state["errors_offset"] = ERRORS.stat().st_size
        # Still send the hourly status (10-22) while paused, marked as paused.
        slot = now_il.strftime("%Y-%m-%d-%H")
        if (
            not args.no_hourly
            and not args.no_notify
            and 10 <= now_il.hour <= 22
            and state.get("last_hourly_slot") != slot
        ):
            report, _data = build_report(include_onedrive=False)
            note = (
                f"⏸️ Takeout Pipeline מושהה זמנית ({pdata.get('reason', 'quota')}) — "
                f"הפעלה מחדש אוטומטית מתוכננת ל-{resume_at.astimezone(ISRAEL).strftime('%d/%m %H:%M')} IL.\n\n"
            )
            ok, msg = send_ntfy(note + report)
            state["last_hourly_slot"] = slot
            print(f"[{now_il.strftime('%d/%m %H:%M')}] paused hourly status {msg}")
        save_wd_state(state_path, state)
        print(f"[{now_il.strftime('%d/%m %H:%M')}] paused ({pdata.get('reason', 'quota')}) "
              f"until {resume_at.astimezone(ISRAEL).strftime('%d/%m %H:%M')}")
        return True
    probe = pdata.get("probe_remote") or "gdrive:Takeout/takeout-20261217T183413Z-1-081.zip"
    if quota_probe(probe):
        ok, msg = restart_pipeline_from_cron()
        if ok:
            pause_path.unlink(missing_ok=True)
            if not args.no_notify:
                send_ntfy(
                    f"✅ מכסת Google Drive התאפסה — Takeout pipeline הופעל מחדש אוטומטית "
                    f"({now_il.strftime('%d/%m %H:%M')} IL). לוג: {msg}"
                )
            print(f"[{now_il.strftime('%d/%m %H:%M')}] QUOTA RESET -> restarted pipeline ({msg})")
            return True
        print(f"[{now_il.strftime('%d/%m %H:%M')}] quota reset but restart failed: {msg}")
        return True
    # Still blocked: push retry by 30 minutes (and notify at most every 3 hours).
    new_resume = now + dt.timedelta(minutes=30)
    pdata["resume_at"] = new_resume.isoformat()
    pdata["attempts"] = int(pdata.get("attempts", 0)) + 1
    if cooldown_ok(pdata.get("last_notify"), now, 180):
        if not args.no_notify:
            send_ntfy(
                f"⏳ מכסת Google Drive עדיין מוגבלת ל-Takeout pipeline; ננסה שוב ב-"
                f"{new_resume.astimezone(ISRAEL).strftime('%d/%m %H:%M')} IL."
            )
        pdata["last_notify"] = now.isoformat()
    pause_path.write_text(json.dumps(pdata, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"[{now_il.strftime('%d/%m %H:%M')}] quota still blocked; retry at "
          f"{new_resume.astimezone(ISRAEL).strftime('%d/%m %H:%M')}")
    return True


def run_cron(args) -> int:
    state_path = Path(args.state_file)
    state = load_wd_state(state_path)
    now = dt.datetime.now(dt.timezone.utc)
    if handle_quota_pause(args, now):
        return 0
    now_il = now.astimezone(ISRAEL)
    alive = proc_alive(r"^python3 -u takeout_pipeline\.py")
    lg = read_log_info()
    st = read_state(lg.get("run_start_utc"))
    alerts: list[tuple[str, str, bool]] = []  # (title, body, triggers_llm)

    # 1) New serious errors since last check (incremental via byte offset).
    if ERRORS.exists():
        try:
            size = ERRORS.stat().st_size
            offset = int(state.get("errors_offset", 0))
            if size < offset:
                offset = 0
            with ERRORS.open("rb") as fh:
                fh.seek(offset)
                new_raw = fh.read().decode("utf-8", errors="replace")
            state["errors_offset"] = size
            serious = [
                l for l in new_raw.splitlines()
                if l.strip()
                and re.match(r"^\d{4}-\d{2}-\d{2}T", l)
                and not is_benign_fallback(l)
            ]
            if serious and cooldown_ok(state.get("last_error_alert"), now, args.alert_cooldown_minutes):
                alerts.append((
                    f"❌ שגיאות חדשות: {len(serious)}",
                    serious[-1][:300],
                    True,
                ))
                state["last_error_alert"] = now.isoformat()
        except Exception as e:
            alerts.append(("⚠️ watchdog", f"failed reading errors.log: {type(e).__name__}: {e}", False))

    # 2) Process dead with work remaining.
    remaining = None
    if lg.get("last_item") is not None and lg.get("pending_total"):
        remaining = max(0, int(lg["pending_total"]) - int(lg["last_item"]))
    if not alive and not lg.get("finished"):
        if remaining is None or remaining > 0:
            if cooldown_ok(state.get("last_dead_alert"), now, args.alert_cooldown_minutes):
                alerts.append((
                    "🛑 תהליך Takeout pipeline אינו רץ",
                    f"נותרו כ-{remaining if remaining is not None else '?'} פריטים לפי הלוג. "
                    "כדאי לבדוק errors.log ולהפעיל מחדש את tmux takeout-full.",
                    True,
                ))
                state["last_dead_alert"] = now.isoformat()
        state["last_noprogress_alert"] = None
    else:
        state["last_dead_alert"] = None

    # 3) Alive but no progress for too long.
    if alive and not lg.get("finished"):
        last_upd = parse_iso_utc(st.get("last_update"))
        if last_upd is None and lg.get("last_ts") is not None:
            try:
                last_upd = lg["last_ts"].replace(tzinfo=ISRAEL).astimezone(dt.timezone.utc)
            except Exception:
                last_upd = None
        if last_upd is not None:
            age_min = (now - last_upd).total_seconds() / 60.0
            if age_min > args.no_progress_minutes:
                if cooldown_ok(state.get("last_noprogress_alert"), now, args.alert_cooldown_minutes):
                    alerts.append((
                        "⏳ אין התקדמות ב-Takeout pipeline",
                        f"התהליך חי אך לא הושלם/נכשל אף פריט מזה {age_min:.0f} דקות. "
                        "ייתכן תקיעה בהורדת ZIP, קידוד וידאו ארוך או שגיאה.",
                        True,
                    ))
                    state["last_noprogress_alert"] = now.isoformat()
            else:
                state["last_noprogress_alert"] = None

    # 4) Low disk space.
    try:
        free = shutil.disk_usage(SCRIPT_DIR).free
        if free < args.disk_min_gb * 1024**3:
            if cooldown_ok(state.get("last_disk_alert"), now, args.alert_cooldown_minutes):
                alerts.append((
                    "💾 מקום דיסק נמוך",
                    f"פנויים רק {human(free)} בדיסק של takeout-pipeline.",
                    False,
                ))
                state["last_disk_alert"] = now.isoformat()
        else:
            state["last_disk_alert"] = None
    except Exception:
        pass

    # 5) Completion summary once (also works outside 10-22 hours).
    if lg.get("finished") and not alive and not state.get("finished_notified"):
        summary_txt = ""
        sum_path = LOGS / "last_summary.txt"
        if sum_path.exists():
            try:
                summary_txt = sum_path.read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                summary_txt = ""
        if not summary_txt:
            report, _data = build_report(include_onedrive=False)
            summary_txt = report
        alerts.append(("🏁 Takeout pipeline הסתיים", summary_txt[:3300], True))
        state["finished_notified"] = True
        state["finished_at"] = now.isoformat()

    # 6) Hourly full status (10:00-22:00 Israel time), once per hour slot.
    hourly_due = False
    report_txt = ""
    slot = now_il.strftime("%Y-%m-%d-%H")
    if (
        not args.no_hourly
        and 10 <= now_il.hour <= 22
        and state.get("last_hourly_slot") != slot
        and not (lg.get("finished") and not alive)
    ):
        report_txt, _data = build_report(include_onedrive=True)
        hourly_due = True
        state["last_hourly_slot"] = slot

    # 7) Compose & send notifications.
    stamp = now_il.strftime("%d/%m %H:%M")
    sent_msg = "n/a"
    if alerts or hourly_due:
        parts = []
        if alerts:
            parts.append(f"🚨 Takeout Pipeline Watchdog — {stamp} (IL)")
            for title, body, _ in alerts:
                parts.append(f"\n{title}\n{body}")
        if hourly_due:
            if parts:
                parts.append("\n──────────────\n")
            parts.append(report_txt)
        msg = "\n".join(parts)[:3900]
        if args.no_notify:
            sent_msg = "not sent (--no-notify)"
        else:
            ok, sent_msg = send_ntfy(msg)
        print(f"[{stamp}] sent={sent_msg} alerts={len(alerts)} hourly={hourly_due}")
        for title, body, _ in alerts:
            print(f"  ALERT {title}: {body[:200]}")
    else:
        print(f"[{stamp}] ok alive={alive} remaining={remaining}")

    # 8) Call the LLM agent only for real problem alerts (rate-limited).
    problem_alerts = [a for a in alerts if a[2]]
    if problem_alerts and not args.no_llm:
        cooldown_min = args.llm_cooldown_minutes
        if cooldown_ok(state.get("last_llm_call"), now, cooldown_min):
            alert_summary = "\n".join(f"- {t}: {b}" for t, b, _ in problem_alerts)[:1200]
            prompt_text = (
                "התראת watchdog אוטומטית מ-cron עבור Takeout pipeline.\n"
                f"{alert_summary}\n\n"
                "הרץ: cd /home/leoweins/takeout-pipeline && python3 monitor_status.py --no-onedrive "
                "כדי לראות את המצב המלא. אם התהליך אינו רץ ונותרו פריטים — הפעל מחדש את הריצה ב-tmux session "
                "בשם takeout-full עם הפקודה: python3 -u takeout_pipeline.py --src gdrive:Takeout "
                "--dst onedrive:Media_Archive --video-backend docker-vaapi --vaapi-qp 30, כשהפלט נכתב לקובץ "
                "work/logs/run_full_<UTC>.log ועדכן את work/last_run_log.txt. אם יש שגיאות חמורות חדשות — "
                "בדוק את סוף work/logs/errors.log והלוג וטפל בזהירות בלי למחוק או לשנות קבצים במקור (Google Drive) "
                "ובלי לשנות פרופיל/איכות ללא אישור המשתמש. אל תחשוף טוקנים או פרטי rclone config. "
                "תמיד שלח דוח קצר גם כאן בשיחה. אם הריצה הסתיימה בהצלחה — שלח כאן הודעה חגיגית ומפורטת (כמה פריטים, נפח מקור/פלט/חיסכון, משך, מצב OneDrive, קבצים שנשמרו מקורית), אשר שהסיכום נשלח ב-ntfy, והסר את שורת ה-cron של monitor_status.py --cron אם הריצה הסתיימה."
            )
            ok, msg = spawn_llm_alert(prompt_text, args)
            state["last_llm_call"] = now.isoformat()
            print(f"  LLM: {msg}")

    save_wd_state(state_path, state)
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Takeout pipeline progress monitor + merged watchdog")
    ap.add_argument("--ntfy", action="store_true", help="Also send the (full) report to ntfy")
    ap.add_argument("--json", action="store_true", help="Print JSON data instead of text report")
    ap.add_argument("--no-onedrive", action="store_true", help="Skip rclone about onedrive query")
    ap.add_argument("--cron", action="store_true", help="Merged cron mode: 10-min checks + hourly status 10-22 + alerts")
    ap.add_argument("--state-file", default=str(WATCHDOG_STATE))
    ap.add_argument("--no-progress-minutes", type=int, default=45)
    ap.add_argument("--alert-cooldown-minutes", type=int, default=60)
    ap.add_argument("--disk-min-gb", type=float, default=3.0)
    ap.add_argument("--llm-session", default=DEFAULT_LLM_SESSION)
    ap.add_argument("--llm-cooldown-minutes", type=int, default=30)
    ap.add_argument("--no-llm", action="store_true", help="Do not spawn the LLM agent on problem alerts")
    ap.add_argument("--no-notify", action="store_true", help="Cron mode: skip ntfy (for testing)")
    ap.add_argument("--no-hourly", action="store_true", help="Cron mode: skip hourly full status")
    ap.add_argument("--test-ntfy", action="store_true", help="Send a test ntfy message and exit")
    args = ap.parse_args(argv)
    if args.test_ntfy:
        ok, msg = send_ntfy("✅ Takeout Pipeline Monitor/Watchdog הותקן ופועל (בדיקת ntfy).")
        print(f"[ntfy-test] {msg}")
        return 0 if ok else 1
    if args.cron:
        return run_cron(args)
    report, data = build_report(include_onedrive=not args.no_onedrive)
    if args.ntfy:
        ok, msg = send_ntfy(report)
        data["ntfy"] = {"ok": ok, "message": msg}
    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        print(report)
        if args.ntfy:
            print(f"[ntfy] {data['ntfy']['message']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
