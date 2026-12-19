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
    p = subprocess.run(["tmux", "has-session", "-t", session], capture_output=True)
    return p.returncode == 0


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
    alive = proc_alive(r"python3 -u takeout_pipeline.py")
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
    lines.append(f"{icon} תהליך: {'רץ' if alive else 'לא רץ'} | tmux: {'✓' if tmux_on else '✗'} | rclone rcd={'✓' if rcd else '✗'} serve={'✓' if serve else '✗'}")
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
        alerts.append("⚠️ התהליך אינו רץ אך נותרו פריטים — נדרשת הפעלה מחדש של tmux takeout-full")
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


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Takeout pipeline progress monitor")
    ap.add_argument("--ntfy", action="store_true", help="Also send the report to ntfy")
    ap.add_argument("--json", action="store_true", help="Print JSON data instead of text report")
    ap.add_argument("--no-onedrive", action="store_true", help="Skip rclone about onedrive query")
    args = ap.parse_args(argv)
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
