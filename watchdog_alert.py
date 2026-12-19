#!/usr/bin/env python3
"""Machine-level watchdog for takeout_pipeline.py.

Runs from cron/systemd independently of OpenCode. Sends ntfy alerts when:
  - the pipeline process is not running and work remains,
  - the process looks alive but no item completed/failed for too long,
  - new serious errors appear in work/logs/errors.log,
  - local disk space is critically low,
  - the run has finished (sends the final summary once).

State (last error offset, alert cooldowns, finished-notified) is kept in
work/watchdog_state.json. Secrets are read via monitor_status.load_ntfy_config
and never printed.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import shutil
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))
import monitor_status as ms  # noqa: E402

WORK = SCRIPT_DIR / "work"
STATE_PATH = WORK / "watchdog_state.json"


def load_state(path: Path) -> dict:
    default = {"errors_offset": ms.ERRORS.stat().st_size if ms.ERRORS.exists() else 0}
    if path.exists():
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                default.update(data)
                return default
        except Exception:
            pass
    return default


def save_state(path: Path, state: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(path)


def parse_iso_utc(value: str | None) -> dt.datetime | None:
    if not value:
        return None
    try:
        s = value.replace("Z", "+00:00")
        t = dt.datetime.fromisoformat(s)
        if t.tzinfo is None:
            t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc)
    except Exception:
        return None


def cooldown_ok(last_iso: str | None, now: dt.datetime, minutes: int) -> bool:
    if not last_iso:
        return True
    last = parse_iso_utc(last_iso)
    if last is None:
        return True
    return (now - last).total_seconds() >= minutes * 60


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Takeout pipeline machine-level watchdog")
    ap.add_argument("--ntfy", action="store_true", help="Send alerts via ntfy")
    ap.add_argument("--state-file", default=str(STATE_PATH))
    ap.add_argument("--no-progress-minutes", type=int, default=45,
                    help="Alert if the process is alive but no item finished for this many minutes")
    ap.add_argument("--alert-cooldown-minutes", type=int, default=60,
                    help="Minimum minutes between repeated alerts of the same kind")
    ap.add_argument("--disk-min-gb", type=float, default=3.0)
    ap.add_argument("--test-ntfy", action="store_true", help="Send a test ntfy message and exit")
    args = ap.parse_args(argv)

    if args.test_ntfy:
        ok, msg = ms.send_ntfy("✅ Takeout Pipeline Watchdog הותקן ופועל (בדיקת ntfy).")
        print(f"[{dt.datetime.now(ms.ISRAEL).strftime('%Y-%m-%d %H:%M:%S')}] [ntfy-test] {msg}")
        return 0 if ok else 1

    state_path = Path(args.state_file)
    state = load_state(state_path)
    # Backward/rotation safety: never replay the whole errors.log on first run.
    if "errors_offset" not in state:
        state["errors_offset"] = ms.ERRORS.stat().st_size if ms.ERRORS.exists() else 0

    now = dt.datetime.now(dt.timezone.utc)
    now_il = now.astimezone(ms.ISRAEL)
    alive = ms.proc_alive(r"python3 -u takeout_pipeline.py")
    lg = ms.read_log_info()
    st = ms.read_state(lg.get("run_start_utc"))
    alerts: list[tuple[str, str]] = []

    # 1) New serious errors since last check.
    if ms.ERRORS.exists():
        try:
            size = ms.ERRORS.stat().st_size
            offset = int(state.get("errors_offset", 0))
            if size < offset:
                offset = 0
            with ms.ERRORS.open("rb") as fh:
                fh.seek(offset)
                new_raw = fh.read().decode("utf-8", errors="replace")
            state["errors_offset"] = size
            serious = []
            for line in new_raw.splitlines():
                if not line.strip():
                    continue
                if ms.is_benign_fallback(line):
                    continue
                serious.append(line)
            if serious:
                if cooldown_ok(state.get("last_error_alert"), now, args.alert_cooldown_minutes):
                    sample = serious[-1][:300]
                    alerts.append((
                        f"❌ שגיאות חדשות: {len(serious)}",
                        sample,
                    ))
                    state["last_error_alert"] = now.isoformat()
                # Keep offset updated even when cooldown suppresses this alert.
        except Exception as e:
            alerts.append(("⚠️ watchdog", f"failed reading errors.log: {type(e).__name__}: {e}"))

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
                ))
                state["last_dead_alert"] = now.isoformat()
        state["last_noprogress_alert"] = None
    else:
        state["last_dead_alert"] = None

    # 3) Alive but no progress for too long.
    if alive and not lg.get("finished"):
        last_upd = parse_iso_utc(st.get("last_update"))
        if last_upd is None and lg.get("last_ts") is not None:
            # log timestamps are local Israel time (naive)
            try:
                last_upd = lg["last_ts"].replace(tzinfo=ms.ISRAEL).astimezone(dt.timezone.utc)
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
                    f"פנויים רק {ms.human(free)} בדיסק של takeout-pipeline.",
                ))
                state["last_disk_alert"] = now.isoformat()
        else:
            state["last_disk_alert"] = None
    except Exception:
        pass

    # 5) Completion summary once.
    if lg.get("finished") and not alive and not state.get("finished_notified"):
        summary_txt = ""
        sum_path = ms.LOGS / "last_summary.txt"
        if sum_path.exists():
            try:
                summary_txt = sum_path.read_text(encoding="utf-8", errors="replace").strip()
            except Exception:
                summary_txt = ""
        if not summary_txt:
            report, _data = ms.build_report(include_onedrive=False)
            summary_txt = report
        alerts.append(("🏁 Takeout pipeline הסתיים", summary_txt[:3400]))
        state["finished_notified"] = True
        state["finished_at"] = now.isoformat()

    sent_msg = ""
    if alerts:
        stamp = now_il.strftime("%d/%m %H:%M")
        parts = [f"🚨 Takeout Pipeline Watchdog — {stamp} (IL)"]
        for title, body in alerts:
            parts.append(f"\n{title}\n{body}")
        msg = "\n".join(parts)[:3900]
        if args.ntfy:
            ok, sent_msg = ms.send_ntfy(msg)
        else:
            sent_msg = "not sent (--ntfy off)"
        print(f"[{stamp}] ALERTS={len(alerts)} ntfy={sent_msg}")
        for title, body in alerts:
            print(f"  - {title}: {body[:180]}")
    else:
        print(f"[{now_il.strftime('%d/%m %H:%M')}] OK alive={alive} finished={bool(lg.get('finished'))} remaining={remaining}")

    save_state(state_path, state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
