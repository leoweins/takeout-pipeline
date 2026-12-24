#!/usr/bin/env python3
"""
takeout_pipeline.py — safe Google Takeout media compression pipeline.

What it does
------------
* Enumerates media (images/videos) from a local directory or an rclone remote
  directory (including Google Takeout ZIP parts, read with ranged rclone calls
  so whole archives are never downloaded).
* Matches Google Takeout sidecar JSON metadata (`.jpg.json`,
  `.jpg.supplemental-metadata.json`, truncated names, Hebrew/special chars,
  including sidecars stored in a different Takeout ZIP part).
* Compresses images to WebP (or JPEG/AVIF) and videos to HEVC/x265 MP4.
* Embeds photoTakenTime + GPS from the JSON with exiftool, and sets file mtime.
* Safety rule: a compressed file is used only when it is <= 95% of the source
  size; otherwise the original bytes are kept and metadata is embedded in them.
* Uploads results (plus original matched JSON sidecars) to the destination with
  `rclone copyto` (or a local directory for tests).  It NEVER deletes, moves or
  syncs anything on the source and never runs a destructive rclone command.
* Resumable: SQLite state (`./work/state.sqlite`) skips already uploaded items.
  Errors are appended to `./work/logs/errors.log` and the run continues.
* Prints and saves a summary; can optionally POST it to a webhook and/or email
  it via SMTP if configured through environment variables.

Examples
--------
  ./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive --dry-run --limit 5
  ./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive
  ./takeout_pipeline.py --src ./local_takeout --dst ./out --limit 3
"""
from __future__ import annotations

import argparse
import hashlib
import http.client
import json
import logging
import os
import re
import shutil
import smtplib
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, as_completed, wait
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.message import EmailMessage
from pathlib import Path, PurePosixPath
from typing import Any, Iterable, Optional

SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_WORK = Path("./work")
TOOLS_BIN = SCRIPT_DIR / "tools" / "bin"
TOOLS_LIB = SCRIPT_DIR / "tools" / "local" / "usr" / "lib" / "x86_64-linux-gnu"
MAX_OUTPUT_RATIO = 0.95  # compressed output must be <= 95% of source
STATE_SCHEMA_VERSION = 1
ZIP_CACHE_VERSION = 2

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff", ".gif", ".heic", ".heif", ".avif"}
VIDEO_EXTS = {".mp4", ".mov", ".m4v", ".3gp", ".3g2", ".mkv", ".avi", ".webm", ".mts", ".m2ts", ".ts", ".wmv", ".flv"}
MEDIA_EXTS = IMAGE_EXTS | VIDEO_EXTS
PIL_COMPRESSIBLE = {".jpg", ".jpeg", ".png", ".webp", ".bmp", ".tif", ".tiff"}


# ---------------------------------------------------------------------------
# Small utilities
# ---------------------------------------------------------------------------

def tool_env(extra_lib: bool = False) -> dict[str, str]:
    env = os.environ.copy()
    if TOOLS_BIN.exists():
        env["PATH"] = f"{TOOLS_BIN}:{env.get('PATH', '')}"
    if extra_lib and TOOLS_LIB.exists():
        env["LD_LIBRARY_PATH"] = f"{TOOLS_LIB}:{env.get('LD_LIBRARY_PATH', '')}"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    return env


def find_tool(name: str) -> Optional[str]:
    local = TOOLS_BIN / name
    if local.exists() and os.access(local, os.X_OK):
        return str(local)
    return shutil.which(name, path=tool_env().get("PATH"))


def run_cmd(
    cmd: list[str],
    *,
    timeout: Optional[float] = None,
    extra_lib: bool = False,
    stdin_text: Optional[str] = None,
) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=tool_env(extra_lib=extra_lib),
        input=stdin_text,
    )


def is_remote(path: str) -> bool:
    # rclone remote syntax: "remote:path" / "remote:" (local absolute paths have no leading colon pattern)
    return bool(re.match(r"^[A-Za-z0-9_.\-]+:", path or ""))


def remote_name(path: str) -> str:
    return path.split(":", 1)[0]


def remote_join(base: str, rel: str) -> str:
    rel = rel.lstrip("/")
    if base.endswith(":"):
        return base + rel
    return base.rstrip("/") + "/" + rel


def norm_rel(path: str) -> str:
    """Normalize an archive-relative POSIX path safely (no absolute/.. traversal)."""
    path = unicodedata.normalize("NFC", str(path).replace("\\", "/"))
    parts = []
    for part in PurePosixPath(path).parts:
        if part in ("", ".", "/"):
            continue
        if part == "..":
            parts.append("_")
        else:
            parts.append(part)
    return "/".join(parts)


def norm_unicode(s: str) -> str:
    return unicodedata.normalize("NFC", s or "")


def path_parts(rel: str) -> tuple[str, str]:
    p = PurePosixPath(norm_rel(rel))
    parent = "" if str(p.parent) == "." else p.parent.as_posix()
    return parent, p.name


def sha256_text(s: str) -> str:
    return hashlib.sha256(s.encode("utf-8", "surrogatepass")).hexdigest()


def parse_rclone_time(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    if not s:
        return None
    # rclone uses RFC3339 with fractional seconds, e.g. 2026-12-18T05:11:54.932Z
    try:
        s2 = s[:-1] + "+00:00" if s.endswith("Z") else s
        return datetime.fromisoformat(s2).timestamp()
    except Exception:
        try:
            return datetime.strptime(s[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except Exception:
            return None


def human_bytes(n: Optional[float]) -> str:
    if n is None:
        return "?"
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(n) < 1024 or unit == "TB":
            return f"{n:.1f}{unit}" if unit != "B" else f"{int(n)}B"
        n /= 1024
    return f"{n:.1f}TB"


def load_json_bytes(data: bytes) -> dict:
    obj = json.loads(data.decode("utf-8-sig"))
    if not isinstance(obj, dict):
        raise ValueError("JSON root is not an object")
    return obj


def safe_error_text(text: str, limit: int = 4000) -> str:
    s = (text or "").strip()
    s = re.sub(r"(?i)(token|authorization|password|secret)\s*[=:]\s*\S+", r"\1=[REDACTED]", s)
    return s[-limit:]


# ---------------------------------------------------------------------------
# ZIP readers (local and remote via rclone range reads)
# ---------------------------------------------------------------------------

@dataclass
class ZipEntry:
    name: str
    method: int
    crc: int
    csize: int
    usize: int
    offset: int
    mtime: Optional[float] = None
    index: Optional[int] = None

    def to_cache(self) -> dict:
        return {
            "name": self.name, "method": self.method, "crc": self.crc,
            "csize": self.csize, "usize": self.usize, "offset": self.offset,
            "mtime": self.mtime, "index": self.index,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ZipEntry":
        return cls(
            name=d["name"], method=int(d["method"]), crc=int(d["crc"]),
            csize=int(d["csize"]), usize=int(d["usize"]), offset=int(d["offset"]),
            mtime=d.get("mtime"), index=d.get("index"),
        )


class BaseZip:
    display: str
    identity: str
    entries: dict[str, ZipEntry]

    def extract_to(self, entry: ZipEntry, dest: Path) -> None:
        raise NotImplementedError

    def read_bytes(self, entry: ZipEntry) -> bytes:
        raise NotImplementedError


class LocalZip(BaseZip):
    def __init__(self, path: Path):
        self.path = path
        st = path.stat()
        self.display = str(path)
        self.identity = f"localzip|{path.resolve()}|{st.st_size}|{st.st_mtime_ns}"
        self.entries: dict[str, ZipEntry] = {}
        with zipfile.ZipFile(path) as zf:
            for idx, info in enumerate(zf.infolist()):
                if info.is_dir():
                    continue
                name = norm_rel(info.filename)
                try:
                    mt = datetime(*info.date_time, tzinfo=timezone.utc).timestamp()
                except Exception:
                    mt = None
                self.entries[name] = ZipEntry(
                    name=name, method=info.compress_type, crc=info.CRC,
                    csize=info.compress_size, usize=info.file_size,
                    offset=info.header_offset, mtime=mt, index=idx,
                )

    def extract_to(self, entry: ZipEntry, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        with zipfile.ZipFile(self.path) as zf:
            try:
                info = zf.getinfo(entry.name)
            except KeyError:
                infos = zf.infolist()
                info = infos[entry.index] if entry.index is not None else None
                if info is None:
                    raise RuntimeError(f"ZIP entry not found: {entry.name}")
            with zf.open(info) as src, dest.open("wb") as out:
                shutil.copyfileobj(src, out, length=1024 * 1024)

    def read_bytes(self, entry: ZipEntry) -> bytes:
        with zipfile.ZipFile(self.path) as zf:
            try:
                info = zf.getinfo(entry.name)
            except KeyError:
                infos = zf.infolist()
                info = infos[entry.index] if entry.index is not None else None
                if info is None:
                    raise RuntimeError(f"ZIP entry not found: {entry.name}")
            return zf.read(info)


class RemoteZip(BaseZip):
    def __init__(
        self,
        remote: str,
        rclone: str,
        size: int,
        mtime: Optional[float] = None,
        cached_entries: Optional[list[dict]] = None,
        http_reader: Optional["HttpRangeReader"] = None,
    ):
        self.remote = remote
        self.rclone = rclone
        self.size = size
        self.mtime = mtime
        self.http_reader = http_reader
        self.local_zip: Optional[LocalZip] = None
        self.display = remote
        self.identity = f"remotezip|{remote}|{size}|{mtime}"
        self.entries: dict[str, ZipEntry] = {}
        if cached_entries is not None:
            for d in cached_entries:
                e = ZipEntry.from_dict(d)
                self.entries[e.name] = e
            self.entries = {norm_rel(e.name): e for e in self.entries.values()}
        else:
            self._load_directory()

    def materialize(self, local_path: Path) -> None:
        """Make ranged reads/extractions use a verified local ZIP download."""
        z = LocalZip(local_path)
        if z.identity != self.identity:
            # Identity is intentionally unchanged to preserve resumable item keys.
            z.identity = self.identity
        self.local_zip = z

    def read_range(self, offset: int, count: int) -> bytes:
        if self.http_reader is not None:
            real_off = max(0, self.size + offset) if offset < 0 else offset
            real_count = min(count, max(0, self.size - real_off))
            return self.http_reader.read_range(self.remote, real_off, real_count)
        if offset < 0:
            cmd = [self.rclone, "cat", self.remote, "--tail", str(count)]
        else:
            cmd = [self.rclone, "cat", self.remote, "--offset", str(offset), "--count", str(count)]
        p = subprocess.run(cmd, capture_output=True, env=tool_env())
        if p.returncode != 0:
            raise RuntimeError(
                f"rclone cat range failed for {self.remote} @{offset}+{count}: "
                f"{safe_error_text(p.stderr.decode('utf-8', 'replace'), 600)}"
            )
        return p.stdout

    def _load_directory(self) -> None:
        tail = self.read_range(-65557, 65557)
        pos = tail.rfind(b"PK\x05\x06")
        if pos < 0:
            raise RuntimeError(f"ZIP EOCD not found in {self.remote}")
        _, _, _, _, n_total, cd_size, cd_off, _ = struct.unpack_from("<4sHHHHIIH", tail, pos)
        if n_total == 0xFFFF or cd_size == 0xFFFFFFFF or cd_off == 0xFFFFFFFF:
            loc = tail.rfind(b"PK\x06\x07", 0, pos)
            if loc < 0:
                raise RuntimeError(f"ZIP64 locator not found in {self.remote}")
            _, _, z64_off, _ = struct.unpack_from("<4sIQI", tail, loc)
            z = self.read_range(z64_off, 56)
            sig, _, _, _, _, _, n_total, cd_size, cd_off = struct.unpack("<4sQHHIIQQQ", z)
            if sig != b"PK\x06\x06":
                raise RuntimeError(f"Bad ZIP64 EOCD in {self.remote}")
        cd = self.read_range(cd_off, cd_size)
        i = 0
        while i + 46 <= len(cd) and cd[i:i + 4] == b"PK\x01\x02":
            vals = struct.unpack_from("<4sHHHHHHIIIHHHHHII", cd, i)
            flag, method, crc, csize, usize = vals[3], vals[4], vals[7], vals[8], vals[9]
            fnl, efl, cml, lho = vals[10], vals[11], vals[12], vals[16]
            raw = cd[i + 46:i + 46 + fnl]
            if flag & 0x800:
                name = raw.decode("utf-8", "replace")
            else:
                try:
                    name = raw.decode("utf-8")
                except UnicodeDecodeError:
                    name = raw.decode("cp437", "replace")
            name = norm_rel(name)
            if name and not name.endswith("/"):
                self.entries[name] = ZipEntry(
                    name=name, method=method, crc=crc, csize=csize,
                    usize=usize, offset=lho,
                )
            i += 46 + fnl + efl + cml

    def _data_start(self, entry: ZipEntry) -> int:
        hdr = self.read_range(entry.offset, 30)
        if len(hdr) < 30 or hdr[:4] != b"PK\x03\x04":
            raise RuntimeError(f"Bad local ZIP header: {self.remote}::{entry.name}")
        fnl, efl = struct.unpack_from("<HH", hdr, 26)
        return entry.offset + 30 + fnl + efl

    def extract_to(self, entry: ZipEntry, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if self.local_zip is not None:
            self.local_zip.extract_to(entry, dest)
            return
        start = self._data_start(entry)
        if entry.method == 0:
            if self.http_reader is not None:
                with dest.open("wb") as fh:
                    for chunk in self.http_reader.iter_range(self.remote, start, entry.csize):
                        fh.write(chunk)
            else:
                cmd = [self.rclone, "cat", self.remote, "--offset", str(start), "--count", str(entry.csize)]
                with dest.open("wb") as fh:
                    p = subprocess.Popen(cmd, stdout=fh, stderr=subprocess.PIPE, env=tool_env())
                    _, err = p.communicate()
                    if p.returncode != 0:
                        raise RuntimeError(f"rclone cat failed ({p.returncode}): {safe_error_text(err.decode('utf-8', 'replace'), 600)}")
            if dest.stat().st_size != entry.usize:
                raise RuntimeError(f"ZIP size mismatch for {entry.name}")
        elif entry.method == 8:
            dec = zlib.decompressobj(-15)
            crc = 0
            total = 0
            with dest.open("wb") as fh:
                if self.http_reader is not None:
                    for chunk in self.http_reader.iter_range(self.remote, start, entry.csize):
                        out = dec.decompress(chunk)
                        if out:
                            fh.write(out)
                            crc = zlib.crc32(out, crc)
                            total += len(out)
                    rc = 0
                    err = b""
                else:
                    cmd = [self.rclone, "cat", self.remote, "--offset", str(start), "--count", str(entry.csize)]
                    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_env())
                    assert p.stdout is not None
                    while True:
                        chunk = p.stdout.read(1024 * 1024)
                        if not chunk:
                            break
                        out = dec.decompress(chunk)
                        if out:
                            fh.write(out)
                            crc = zlib.crc32(out, crc)
                            total += len(out)
                    err = p.stderr.read() if p.stderr else b""
                    rc = p.wait()
                tail = dec.flush()
                if tail:
                    fh.write(tail)
                    crc = zlib.crc32(tail, crc)
                    total += len(tail)
            if rc != 0:
                raise RuntimeError(f"rclone cat failed ({rc}): {safe_error_text(err.decode('utf-8', 'replace'), 600)}")
            if total != entry.usize or (crc & 0xFFFFFFFF) != entry.crc:
                raise RuntimeError(
                    f"ZIP CRC/size mismatch for {entry.name}: {total}/{entry.usize} "
                    f"crc={crc & 0xffffffff:x}/{entry.crc:x}"
                )
        else:
            raise RuntimeError(f"Unsupported ZIP method {entry.method} for {entry.name}")

    def read_bytes(self, entry: ZipEntry) -> bytes:
        if self.local_zip is not None:
            return self.local_zip.read_bytes(entry)
        start = self._data_start(entry)
        data = self.read_range(start, entry.csize)
        if len(data) != entry.csize:
            raise RuntimeError(f"Short read for {entry.name}")
        if entry.method == 0:
            out = data
        elif entry.method == 8:
            out = zlib.decompress(data, -15)
        else:
            raise RuntimeError(f"Unsupported ZIP method {entry.method} for {entry.name}")
        if len(out) != entry.usize or (zlib.crc32(out) & 0xFFFFFFFF) != entry.crc:
            raise RuntimeError(f"ZIP CRC/size mismatch for {entry.name}")
        return out


def _pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_local_port(port: int, proc: subprocess.Popen, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last_err: Optional[Exception] = None
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError(f"background rclone exited early with code {proc.returncode}")
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.0):
                return
        except OSError as e:
            last_err = e
            time.sleep(0.15)
    raise RuntimeError(f"background rclone did not listen on 127.0.0.1:{port}: {last_err}")


class HttpRangeReader:
    """Local-only HTTP range reader backed by a read-only `rclone serve http`.

    Keeps one persistent connection per worker thread. This removes the rclone
    process startup/auth overhead for every ZIP sidecar read while staying
    read-only and never exposing the remote publicly.
    """

    def __init__(self, rclone: str, serve_root: str, *, logger: Optional[logging.Logger] = None):
        self.rclone = rclone
        self.serve_root = serve_root.rstrip("/")
        self.logger = logger
        self.port = _pick_free_port()
        self._proc: Optional[subprocess.Popen] = None
        self._tl = threading.local()
        self._start_lock = threading.Lock()
        self._broken_remotes: set[str] = set()
        self._broken_lock = threading.Lock()
        self._start()

    def _start(self) -> None:
        cmd = [
            self.rclone, "serve", "http", self.serve_root,
            "--addr", f"127.0.0.1:{self.port}",
            "--read-only", "--log-level", "ERROR",
            # Small read chunks: small JSON/header range reads should not make
            # rclone download 128MB chunks from Google Drive (that exhausts the
            # account daily download quota very quickly).
            "--vfs-read-chunk-size", "1M",
            "--vfs-read-chunk-size-limit", "4M",
        ]
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=tool_env(),
            start_new_session=True,
        )
        try:
            _wait_local_port(self.port, self._proc)
        except Exception:
            self.stop()
            raise

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass

    def _url_path(self, remote: str) -> str:
        root = self.serve_root
        if remote == root:
            rel = ""
        elif remote.startswith(root + "/"):
            rel = remote[len(root) + 1:]
        elif root.endswith(":") and remote.startswith(root):
            rel = remote[len(root):].lstrip("/")
        else:
            raise RuntimeError(f"remote is outside served HTTP root: {remote}")
        return "/" + urllib.parse.quote(rel, safe="/")

    def _conn(self) -> http.client.HTTPConnection:
        conn = getattr(self._tl, "conn", None)
        if conn is None:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=180)
            self._tl.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._tl, "conn", None)
        self._tl.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def _ensure_running(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        with self._start_lock:
            if self._proc is None or self._proc.poll() is not None:
                if self.logger:
                    self.logger.warning("[http] rclone serve http exited; restarting")
                self._start()

    def _is_broken(self, remote: str) -> bool:
        with self._broken_lock:
            return remote in self._broken_remotes

    def _mark_broken(self, remote: str, reason: Exception) -> None:
        with self._broken_lock:
            first = remote not in self._broken_remotes
            self._broken_remotes.add(remote)
        if first and self.logger:
            self.logger.warning(
                f"[http] range reader failed for {PurePosixPath(remote).name} "
                f"({safe_error_text(str(reason), 200)}); falling back to rclone cat ranged reads"
            )

    def _cat_range_bytes(self, remote: str, offset: int, count: int, *, timeout: float = 300.0) -> bytes:
        p = subprocess.run(
            [
                self.rclone, "cat", remote, "--offset", str(offset), "--count", str(count),
                "--retries", "3", "--low-level-retries", "5", "--contimeout", "30s", "--timeout", "5m",
            ],
            capture_output=True, env=tool_env(), timeout=timeout,
        )
        if p.returncode != 0:
            raise RuntimeError(
                f"rclone cat range failed for {remote} @{offset}+{count}: "
                f"{safe_error_text(p.stderr.decode('utf-8', 'replace'), 600)}"
            )
        if len(p.stdout) != count:
            raise RuntimeError(
                f"short rclone cat range for {remote} @{offset}+{count}: got {len(p.stdout)}"
            )
        return p.stdout

    def _iter_cat_range(self, remote: str, offset: int, count: int, chunk_size: int = 1024 * 1024):
        cmd = [
            self.rclone, "cat", remote, "--offset", str(offset), "--count", str(count),
            "--retries", "3", "--low-level-retries", "5", "--contimeout", "30s", "--timeout", "5m",
        ]
        p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=tool_env())
        assert p.stdout is not None
        total = 0
        try:
            while True:
                chunk = p.stdout.read(chunk_size)
                if not chunk:
                    break
                total += len(chunk)
                yield chunk
            err = p.stderr.read() if p.stderr else b""
            rc = p.wait()
        finally:
            if p.poll() is None:
                p.kill()
                try:
                    p.wait(timeout=5)
                except Exception:
                    pass
        if rc != 0:
            raise RuntimeError(
                f"rclone cat stream failed for {remote} @{offset}+{count}: "
                f"{safe_error_text(err.decode('utf-8', 'replace'), 600)}"
            )
        if total != count:
            raise RuntimeError(f"short rclone cat stream for {remote} @{offset}+{count}: got {total}")

    def read_range(self, remote: str, offset: int, count: int, *, timeout: float = 180.0) -> bytes:
        if count <= 0:
            return b""
        if self._is_broken(remote):
            return self._cat_range_bytes(remote, offset, count)
        headers = {"Range": f"bytes={offset}-{offset + count - 1}", "Connection": "keep-alive"}
        last_err: Optional[Exception] = None
        for attempt in range(3):
            self._ensure_running()
            try:
                conn = self._conn()
                conn.timeout = timeout
                conn.request("GET", self._url_path(remote), headers=headers)
                resp = conn.getresponse()
                if resp.status not in (200, 206):
                    body = resp.read(300)
                    self._reset_conn()
                    raise RuntimeError(
                        f"HTTP range failed ({resp.status}) for {remote}: "
                        f"{safe_error_text(body.decode('utf-8', 'replace'), 300)}"
                    )
                data = resp.read(count)
                if len(data) != count:
                    self._reset_conn()
                    raise RuntimeError(f"short HTTP range for {remote} @{offset}+{count}: got {len(data)}")
                return data
            except Exception as e:
                last_err = e
                self._reset_conn()
                if attempt < 2:
                    time.sleep(0.4 * (attempt + 1))
        self._mark_broken(remote, last_err or RuntimeError("unknown"))
        try:
            return self._cat_range_bytes(remote, offset, count)
        except Exception as fallback_err:
            raise RuntimeError(
                f"HTTP range read failed for {remote} @{offset}+{count}: {last_err}; "
                f"fallback rclone cat failed: {fallback_err}"
            )

    def iter_range(self, remote: str, offset: int, count: int, chunk_size: int = 1024 * 1024):
        if count <= 0:
            return
        if self._is_broken(remote):
            yield from self._iter_cat_range(remote, offset, count, chunk_size)
            return
        headers = {"Range": f"bytes={offset}-{offset + count - 1}", "Connection": "keep-alive"}
        self._ensure_running()
        conn = self._conn()
        conn.request("GET", self._url_path(remote), headers=headers)
        resp = conn.getresponse()
        if resp.status not in (200, 206):
            body = resp.read(300)
            self._reset_conn()
            err = RuntimeError(
                f"HTTP range stream failed ({resp.status}) for {remote}: "
                f"{safe_error_text(body.decode('utf-8', 'replace'), 300)}"
            )
            self._mark_broken(remote, err)
            yield from self._iter_cat_range(remote, offset, count, chunk_size)
            return
        remaining = count
        clean = True
        yielded = False
        try:
            while remaining > 0:
                chunk = resp.read(min(chunk_size, remaining))
                if not chunk:
                    clean = False
                    raise RuntimeError(f"short HTTP range stream for {remote} @{offset}+{count}: {remaining} left")
                remaining -= len(chunk)
                yielded = True
                yield chunk
        except Exception as e:
            clean = False
            self._reset_conn()
            if yielded:
                raise
            self._mark_broken(remote, e)
            yield from self._iter_cat_range(remote, offset, count, chunk_size)
        finally:
            if not clean:
                self._reset_conn()


class RcloneRcdClient:
    """Persistent local rclone RC server for parallel uploads using operations/copyfile."""

    def __init__(self, rclone: str, *, logger: Optional[logging.Logger] = None):
        self.rclone = rclone
        self.logger = logger
        self.port = _pick_free_port()
        self._proc: Optional[subprocess.Popen] = None
        self._tl = threading.local()
        self._dir_lock = threading.Lock()
        self._dir_events: dict[str, threading.Event] = {}
        self._dir_errors: dict[str, str] = {}
        self._start()

    def _start(self) -> None:
        cmd = [
            self.rclone, "rcd", "--rc-addr", f"127.0.0.1:{self.port}",
            "--rc-no-auth", "--log-level", "ERROR",
        ]
        self._proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, env=tool_env(),
            start_new_session=True,
        )
        _wait_local_port(self.port, self._proc)

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is not None and proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=5)
            except Exception:
                proc.kill()
                try:
                    proc.wait(timeout=5)
                except Exception:
                    pass

    def _conn(self) -> http.client.HTTPConnection:
        conn = getattr(self._tl, "conn", None)
        if conn is None:
            conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=3600)
            self._tl.conn = conn
        return conn

    def _reset_conn(self) -> None:
        conn = getattr(self._tl, "conn", None)
        self._tl.conn = None
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def post(self, method: str, payload: dict, *, timeout: float = 3600.0) -> dict:
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        last_err: Optional[Exception] = None
        for attempt in range(4):
            try:
                conn = self._conn()
                conn.timeout = timeout
                conn.request(
                    "POST", f"/{method}", body=data,
                    headers={"Content-Type": "application/json", "Connection": "keep-alive"},
                )
                resp = conn.getresponse()
                raw = resp.read()
                if resp.status >= 400:
                    self._reset_conn()
                    raise RuntimeError(
                        f"rclone rc {method} HTTP {resp.status}: "
                        f"{safe_error_text(raw.decode('utf-8', 'replace'), 800)}"
                    )
                try:
                    out = json.loads(raw.decode("utf-8") or "{}")
                except Exception:
                    out = {}
                if isinstance(out, dict) and out.get("error"):
                    raise RuntimeError(f"rclone rc {method}: {safe_error_text(str(out['error']), 800)}")
                return out if isinstance(out, dict) else {}
            except Exception as e:
                last_err = e
                self._reset_conn()
                if attempt < 3:
                    time.sleep(0.5 * (2 ** attempt))
        raise RuntimeError(f"rclone rc {method} failed after retries: {last_err}")

    def ensure_dir(self, remote: str, path: str) -> None:
        parent = PurePosixPath(norm_rel(path)).parent.as_posix()
        if not parent or parent == ".":
            return
        key = f"{remote}:{parent}"
        with self._dir_lock:
            ev = self._dir_events.get(key)
            if ev is not None and ev.is_set():
                if key in self._dir_errors:
                    raise RuntimeError(self._dir_errors[key])
                return
            owner = ev is None
            if ev is None:
                ev = threading.Event()
                self._dir_events[key] = ev
        if not owner:
            ev.wait(timeout=180)
            with self._dir_lock:
                err = self._dir_errors.get(key)
            if err:
                raise RuntimeError(err)
            return
        err_text = ""
        try:
            self.post("operations/mkdir", {"fs": remote + ":", "remote": parent}, timeout=300)
        except Exception as e:
            err_text = f"{type(e).__name__}: {e}"
            raise
        finally:
            with self._dir_lock:
                if err_text:
                    self._dir_errors[key] = err_text
                ev.set()

    def copy_file(self, local_path: Path, dst_full: str) -> None:
        remote, rel = _split_remote_path(dst_full)
        self.ensure_dir(remote, rel)
        self.post(
            "operations/copyfile",
            {
                "srcFs": "/",
                "srcRemote": str(local_path.resolve()),
                "dstFs": remote + ":",
                "dstRemote": norm_rel(rel),
            },
            timeout=14400,
        )


def _split_remote_path(full: str) -> tuple[str, str]:
    if ":" not in full:
        raise RuntimeError(f"not a remote path: {full}")
    remote, rel = full.split(":", 1)
    return remote, rel.lstrip("/")


class DiskSpaceGuard:
    """Thread-safe free-space reservation shared by item workers and ZIP cache."""

    def __init__(self, path: Path):
        self.path = path
        self._cond = threading.Condition()
        self._reserved = 0

    @property
    def reserved(self) -> int:
        with self._cond:
            return self._reserved

    def acquire(self, need: int, *, timeout: float = 1800.0) -> int:
        deadline = time.time() + timeout
        with self._cond:
            while True:
                free = shutil.disk_usage(self.path).free
                if free - self._reserved >= need:
                    self._reserved += need
                    return need
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise RuntimeError(
                        f"insufficient free disk space: {human_bytes(free)} free, "
                        f"need ~{human_bytes(need)} (reserved {human_bytes(self._reserved)})"
                    )
                self._cond.wait(timeout=min(remaining, 5.0))

    def try_acquire(self, need: int) -> bool:
        with self._cond:
            free = shutil.disk_usage(self.path).free
            if free - self._reserved < need:
                return False
            self._reserved += need
            return True

    def release(self, need: int) -> None:
        with self._cond:
            self._reserved = max(0, self._reserved - need)
            self._cond.notify_all()


class ZipCacheManager:
    """Download the current remote ZIP part once, extract locally, then delete it."""

    def __init__(
        self,
        root: Path,
        rclone: str,
        logger: logging.Logger,
        *,
        min_items: int = 3,
        enabled: bool = True,
        disk_guard: Optional[DiskSpaceGuard] = None,
    ):
        self.root = root
        self.rclone = rclone
        self.logger = logger
        self.min_items = max(1, int(min_items))
        self.enabled = enabled
        self.disk_guard = disk_guard
        self._ex = ThreadPoolExecutor(max_workers=1, thread_name_prefix="zipcache")
        # ident -> (path, future, reserved_bytes)
        self._items: dict[str, tuple[Path, Future, int]] = {}
        self._lock = threading.Lock()

    def start(self, archive: RemoteZip, pending_items: int) -> Optional[Future]:
        if not self.enabled or pending_items < self.min_items:
            return None
        ident = archive.identity
        with self._lock:
            existing = self._items.get(ident)
            if existing is not None:
                return existing[1]
            name = PurePosixPath(archive.remote).name
            tag = hashlib.sha256(ident.encode("utf-8")).hexdigest()[:10]
            path = self.root / f"{tag}_{name}"
            need = archive.size + 256 * 1024 * 1024
            if self.disk_guard is not None:
                if not self.disk_guard.try_acquire(need):
                    self.logger.warning(
                        f"[zip-cache] skipping download for {name}: not enough free disk "
                        f"({human_bytes(shutil.disk_usage(self.root).free)} free, reserved "
                        f"{human_bytes(self.disk_guard.reserved)})"
                    )
                    return None
            else:
                free = shutil.disk_usage(self.root).free
                if free < archive.size + 2 * 1024 * 1024 * 1024:
                    self.logger.warning(
                        f"[zip-cache] skipping download for {name}: only {human_bytes(free)} free"
                    )
                    return None
            fut = self._ex.submit(self._download, archive, path)
            self._items[ident] = (path, fut, need)
            return fut

    def _release_reservation(self, ident: str) -> None:
        """Release the download-time disk reservation once bytes are on disk (or failed).

        The actual downloaded file already reduces disk free space; keeping the full
        reservation would double-count the ZIP size and starve item workers.
        """
        with self._lock:
            entry = self._items.get(ident)
            if entry is None:
                return
            path, fut, need = entry
            if not need:
                return
            self._items[ident] = (path, fut, 0)
        if self.disk_guard is not None:
            self.disk_guard.release(need)

    def _download(self, archive: RemoteZip, path: Path) -> Path:
        tmp = path.with_suffix(path.suffix + ".part")
        try:
            if tmp.exists():
                tmp.unlink()
            self.logger.info(f"[zip-cache] downloading {PurePosixPath(archive.remote).name} ({human_bytes(archive.size)}) -> local ZIP cache")
            t0 = time.time()
            p = run_cmd(
                [
                    self.rclone, "copyto", "--retries", "3", "--low-level-retries", "5",
                    "--contimeout", "30s", "--timeout", "30m",
                    archive.remote, str(tmp),
                ],
                timeout=6 * 3600,
            )
            if p.returncode != 0:
                raise RuntimeError(f"rclone download failed: {safe_error_text(p.stderr, 800)}")
            if not tmp.exists() or tmp.stat().st_size != archive.size:
                got = tmp.stat().st_size if tmp.exists() else -1
                raise RuntimeError(f"ZIP download size mismatch: expected {archive.size}, got {got}")
            os.replace(tmp, path)
            self._release_reservation(archive.identity)
            archive.materialize(path)
            self.logger.info(
                f"[zip-cache] ready {PurePosixPath(archive.remote).name} in {time.time()-t0:.1f}s"
            )
            return path
        except Exception:
            try:
                if tmp.exists():
                    tmp.unlink()
            except OSError:
                pass
            self._release_reservation(archive.identity)
            raise

    def release(self, archive: RemoteZip) -> None:
        ident = archive.identity
        with self._lock:
            entry = self._items.pop(ident, None)
        if entry is None:
            return
        path, fut, need = entry
        try:
            if fut.done():
                fut.result()
        except Exception:
            pass
        archive.local_zip = None
        try:
            path.unlink(missing_ok=True)
            path.with_suffix(path.suffix + ".part").unlink(missing_ok=True)
        except OSError:
            pass
        if self.disk_guard is not None:
            self.disk_guard.release(need)

    def close(self) -> None:
        self._ex.shutdown(wait=False, cancel_futures=True)
        with self._lock:
            entries = list(self._items.values())
            self._items.clear()
        for path, fut, need in entries:
            try:
                if not fut.cancel():
                    fut.result(timeout=1)
            except Exception:
                pass
            try:
                path.unlink(missing_ok=True)
                path.with_suffix(path.suffix + ".part").unlink(missing_ok=True)
            except OSError:
                pass
            if self.disk_guard is not None:
                self.disk_guard.release(need)
        shutil.rmtree(self.root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Source index & JSON sidecar matching
# ---------------------------------------------------------------------------

@dataclass
class MediaItem:
    rel_path: str
    size: int
    crc: Optional[int]
    mtime: Optional[float]
    src_kind: str  # zip | local | remote
    archive: Optional[BaseZip] = None
    entry: Optional[ZipEntry] = None
    local_path: Optional[str] = None
    remote_path: Optional[str] = None

    @property
    def is_image(self) -> bool:
        return PurePosixPath(self.rel_path).suffix.lower() in IMAGE_EXTS

    @property
    def is_video(self) -> bool:
        return PurePosixPath(self.rel_path).suffix.lower() in VIDEO_EXTS

    @property
    def source_identity(self) -> str:
        if self.archive is not None:
            return f"{self.archive.identity}::{self.rel_path}"
        if self.local_path is not None:
            return f"local|{self.local_path}"
        return f"remote|{self.remote_path}"

    @property
    def item_key(self) -> str:
        crc_part = f"{self.crc}" if self.crc is not None else f"{self.mtime}"
        return sha256_text(f"v1|{self.source_identity}|{self.size}|{crc_part}")

    def local_bytes_for_key(self) -> str:
        return self.source_identity


@dataclass
class JsonRef:
    rel_path: str
    size: int
    archive: Optional[BaseZip] = None
    entry: Optional[ZipEntry] = None
    local_path: Optional[str] = None
    remote_path: Optional[str] = None
    mtime: Optional[float] = None

    @property
    def key(self) -> str:
        if self.archive is not None and self.entry is not None:
            return f"{self.archive.identity}::{self.rel_path}"
        return f"{self.local_path or self.remote_path}"

    def read_bytes(self) -> bytes:
        if self.archive is not None and self.entry is not None:
            return self.archive.read_bytes(self.entry)
        if self.local_path is not None:
            return Path(self.local_path).read_bytes()
        if self.remote_path is not None:
            p = subprocess.run(
                [find_tool("rclone") or "rclone", "cat", self.remote_path],
                capture_output=True, env=tool_env(), timeout=120,
            )
            if p.returncode != 0:
                raise RuntimeError(
                    f"rclone cat JSON failed: {safe_error_text(p.stderr.decode('utf-8', 'replace'), 600)}"
                )
            return p.stdout
        raise RuntimeError("Invalid JSON reference")


def clean_json_stem(filename: str) -> str:
    """foo.jpg.supplemental-metadata.json -> foo.jpg; foo.jpg.json -> foo.jpg."""
    s = norm_unicode(filename)
    low = s.casefold()
    for suffix in (".supplemental-metadata.json", ".supplemental-metadata", ".json"):
        if low.endswith(suffix):
            s = s[: -len(suffix)]
            low = s.casefold()
            break
    return s


def _prefix_relation(a: str, b: str) -> bool:
    return bool(a and b and (a.startswith(b) or b.startswith(a)))


class JsonMatcher:
    METADATA_KEYS = {
        "title", "description", "imageViews", "creationTime", "photoTakenTime",
        "geoData", "geoDataExif", "people", "url", "googlePhotosOrigin", "favorited",
        "archived", "trashed", "fromPartnerSharing", "sharedAlbumComments",
    }

    def __init__(self, refs: Iterable[JsonRef]):
        self.by_dir: dict[str, list[JsonRef]] = {}
        self.by_dir_exact: dict[str, dict[str, list[JsonRef]]] = {}
        self._content_cache: dict[str, dict] = {}
        self._bytes_cache: dict[str, bytes] = {}
        self._cache_lock = threading.RLock()
        for ref in refs:
            if ref.rel_path.casefold().endswith(".json"):
                d, b = path_parts(ref.rel_path)
                dk = d.casefold()
                self.by_dir.setdefault(dk, []).append(ref)
                clean = clean_json_stem(b).casefold()
                self.by_dir_exact.setdefault(dk, {}).setdefault(clean, []).append(ref)

    def count(self) -> int:
        return sum(len(v) for v in self.by_dir.values())

    def read_json_pair(self, ref: JsonRef) -> tuple[dict, bytes]:
        k = ref.key
        with self._cache_lock:
            obj = self._content_cache.get(k)
            raw = self._bytes_cache.get(k)
            if obj is not None and raw is not None:
                return obj, raw
        if raw is None:
            raw = ref.read_bytes()
        obj = load_json_bytes(raw)
        with self._cache_lock:
            self._bytes_cache[k] = raw
            self._content_cache[k] = obj
        return obj, raw

    def read_json(self, ref: JsonRef) -> dict:
        return self.read_json_pair(ref)[0]

    def cached_bytes(self, ref: JsonRef) -> Optional[bytes]:
        with self._cache_lock:
            return self._bytes_cache.get(ref.key)

    def _title_base(self, obj: dict) -> str:
        t = norm_unicode(str(obj.get("title") or ""))
        if not t:
            return ""
        t = t.replace("\\", "/")
        return PurePosixPath(t).name.casefold()

    def _score_name(self, media_base: str, json_base: str) -> float:
        mb = norm_unicode(media_base).casefold()
        ms = PurePosixPath(mb).stem
        me = PurePosixPath(mb).suffix
        clean = clean_json_stem(json_base).casefold()
        if not clean:
            return 0.0
        if clean == mb:
            return 100.0
        cs = PurePosixPath(clean).stem
        ce = PurePosixPath(clean).suffix
        if clean == ms:
            return 94.0
        if cs == ms and (ce == "" or ce == me):
            return 92.0
        if cs == ms:
            return 80.0
        # Truncated / shortened sidecar filenames (Takeout sometimes cuts at ~51 chars).
        # Keep these scores below 90 so a title check is always required for fuzzy matches.
        if _prefix_relation(clean, mb):
            shorter = min(len(clean), len(mb))
            if shorter >= 12:
                return min(85.0, 55.0 + shorter * 0.5)
        if _prefix_relation(cs, ms) and (ce == "" or ce == me):
            shorter = min(len(cs), len(ms))
            if shorter >= 8:
                return min(84.0, 50.0 + shorter * 0.5)
        return 0.0

    def find(self, media_rel: str) -> tuple[Optional[JsonRef], str, Optional[dict]]:
        media_rel = norm_rel(media_rel)
        d, media_base = path_parts(media_rel)
        dk = d.casefold()
        candidates = self.by_dir.get(dk, [])
        if not candidates:
            return None, "no json in folder", None

        scored: list[tuple[float, JsonRef, str]] = []
        for ref in candidates:
            _, jb = path_parts(ref.rel_path)
            sc = self._score_name(media_base, jb)
            if sc > 0:
                scored.append((sc, ref, clean_json_stem(jb)))
        if not scored:
            return None, "no matching json", None
        scored.sort(key=lambda x: (-x[0], x[1].rel_path))

        mb = norm_unicode(media_base).casefold()
        ms = PurePosixPath(mb).stem
        me = PurePosixPath(mb).suffix

        def title_bonus(title: str) -> float:
            if not title:
                return 0.0
            ts = PurePosixPath(title).stem
            te = PurePosixPath(title).suffix
            if title == mb:
                return 45.0
            if ts == ms and te in (me, ""):
                return 40.0
            # Truncated filename: only accept a long shared prefix with a
            # non-trivial length difference (Takeout cuts long names near ~51
            # chars).  This prevents long similar names like "..._1" vs "..._10"
            # from cross-matching.
            if (_prefix_relation(ts, ms) and te in (me, "") and min(len(ts), len(ms)) >= 25
                    and abs(len(ts) - len(ms)) >= 4):
                return 28.0
            if (_prefix_relation(title, mb) and min(len(title), len(mb)) >= 25
                    and abs(len(title) - len(mb)) >= 4):
                return 32.0
            return 0.0

        def safe_obj(ref: JsonRef) -> tuple[Optional[dict], str]:
            try:
                obj = self.read_json(ref)
            except Exception:
                return None, ""
            return obj, self._title_base(obj)

        # Strong exact-filename matches: if multiple, prefer a title-confirmed one.
        strong = [x for x in scored if x[0] >= 90.0]
        if strong:
            if len(strong) == 1:
                ref = strong[0][1]
                obj = self._content_cache.get(ref.key)
                return ref, "exact filename", obj
            best = None
            for sc, ref, clean in strong:
                obj, title = safe_obj(ref)
                bonus = title_bonus(title)
                val = sc + bonus
                if best is None or val > best[0]:
                    best = (val, ref, "exact filename (title check)", obj)
            assert best is not None
            return best[1], best[2], best[3]

        # Fuzzy/truncated matches: require JSON title confirmation when title exists.
        best = None
        for sc, ref, clean in scored:
            obj, title = safe_obj(ref)
            if title:
                bonus = title_bonus(title)
                if bonus <= 0.0:
                    continue  # explicit title does not match this media file
                val = sc + bonus
                reason = "truncated filename (title confirmed)"
            elif sc >= 70.0 and min(len(clean), len(mb)) >= 35:
                # No usable title field: allow only a very long unambiguous prefix.
                val = sc
                reason = "long truncated prefix"
            else:
                continue
            if best is None or val > best[0]:
                best = (val, ref, reason, obj)
        if best is not None:
            return best[1], best[2], best[3]
        return None, "no confident json match", None


@dataclass
class SourceIndex:
    media: list[MediaItem]
    json_refs: list[JsonRef]
    zip_count: int
    loose_count: int


class ZipIndexCache:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, list[dict]] = {}
        self.dirty = False
        if path.exists():
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                if raw.get("version") == ZIP_CACHE_VERSION and isinstance(raw.get("zips"), dict):
                    self.data = raw["zips"]
            except Exception:
                self.data = {}

    def get(self, identity: str) -> Optional[list[dict]]:
        return self.data.get(identity)

    def put(self, identity: str, entries: list[ZipEntry]) -> None:
        if identity not in self.data:
            self.dirty = True
        self.data[identity] = [e.to_cache() for e in entries]

    def save(self) -> None:
        if not self.dirty:
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(
            json.dumps({"version": ZIP_CACHE_VERSION, "zips": self.data}, ensure_ascii=False),
            encoding="utf-8",
        )
        os.replace(tmp, self.path)


class SourceIndexer:
    def __init__(
        self,
        src: str,
        work_dir: Path,
        *,
        workers: int = 8,
        save_cache: bool = True,
        logger: Optional[logging.Logger] = None,
        http_reader: Optional[HttpRangeReader] = None,
    ):
        self.src = src
        self.work_dir = work_dir
        self.workers = max(1, workers)
        self.logger = logger or logging.getLogger("takeout")
        self.rclone = find_tool("rclone") or "rclone"
        self.cache = ZipIndexCache(work_dir / "zip_index_cache.json")
        self.save_cache = save_cache
        self.http_reader = http_reader

    def _log(self, msg: str) -> None:
        self.logger.info(msg)

    def build(self) -> SourceIndex:
        media: list[MediaItem] = []
        json_refs: list[JsonRef] = []
        zip_specs: list[dict] = []
        loose_count = 0
        src = self.src

        if is_remote(src):
            if src.rstrip("/").lower().endswith(".zip"):
                info = self._rclone_stat_file(src)
                zip_specs.append({
                    "kind": "remote", "remote": src, "size": int(info.get("Size", 0)),
                    "mtime": parse_rclone_time(info.get("ModTime")),
                    "entries_prefix": "",
                })
            else:
                listing = self._rclone_lsjson(src)
                for it in listing:
                    if it.get("IsDir"):
                        continue
                    rel = norm_rel(it.get("Path") or it.get("Name") or "")
                    if not rel:
                        continue
                    size = int(it.get("Size") or 0)
                    mtime = parse_rclone_time(it.get("ModTime"))
                    low = rel.casefold()
                    if low.endswith(".zip"):
                        zip_specs.append({
                            "kind": "remote",
                            "remote": remote_join(src, rel),
                            "size": size, "mtime": mtime,
                            "zip_rel": rel,
                        })
                    elif PurePosixPath(low).suffix in MEDIA_EXTS:
                        media.append(MediaItem(
                            rel_path=rel, size=size, crc=None, mtime=mtime,
                            src_kind="remote", remote_path=remote_join(src, rel),
                        ))
                        loose_count += 1
                    elif low.endswith(".json"):
                        json_refs.append(JsonRef(
                            rel_path=rel, size=size, remote_path=remote_join(src, rel), mtime=mtime,
                        ))
        else:
            p = Path(src).expanduser()
            if not p.exists():
                raise FileNotFoundError(f"Source does not exist: {src}")
            if p.is_file() and p.suffix.lower() == ".zip":
                st = p.stat()
                zip_specs.append({
                    "kind": "local", "path": p, "size": st.st_size,
                    "mtime": st.st_mtime, "zip_rel": "",
                })
            elif p.is_dir():
                for root, dirs, files in os.walk(p):
                    dirs[:] = sorted(d for d in dirs if d not in ("__MACOSX", ".git"))
                    for fn in sorted(files):
                        fp = Path(root) / fn
                        try:
                            st = fp.stat()
                        except OSError:
                            continue
                        rel = norm_rel(fp.relative_to(p).as_posix())
                        low = rel.casefold()
                        if low.endswith(".zip"):
                            zip_specs.append({
                                "kind": "local", "path": fp, "size": st.st_size,
                                "mtime": st.st_mtime, "zip_rel": rel,
                            })
                        elif PurePosixPath(low).suffix in MEDIA_EXTS:
                            media.append(MediaItem(
                                rel_path=rel, size=st.st_size, crc=None, mtime=st.st_mtime,
                                src_kind="local", local_path=str(fp),
                            ))
                            loose_count += 1
                        elif low.endswith(".json"):
                            json_refs.append(JsonRef(
                                rel_path=rel, size=st.st_size, local_path=str(fp), mtime=st.st_mtime,
                            ))
            elif p.is_file():
                st = p.stat()
                rel = norm_unicode(p.name)
                if rel.casefold().endswith(".json"):
                    json_refs.append(JsonRef(rel_path=rel, size=st.st_size, local_path=str(p), mtime=st.st_mtime))
                elif PurePosixPath(rel.casefold()).suffix in MEDIA_EXTS:
                    media.append(MediaItem(
                        rel_path=rel, size=st.st_size, crc=None, mtime=st.st_mtime,
                        src_kind="local", local_path=str(p),
                    ))
                    loose_count += 1
                else:
                    raise ValueError(f"Unsupported single source file: {src}")
            else:
                raise ValueError(f"Unsupported source: {src}")

        if zip_specs:
            self._log(f"[scan] indexing {len(zip_specs)} ZIP archive(s)...")
            t0 = time.time()
            zips_results = self._scan_zips(zip_specs)
            for spec, archive in zips_results:
                if archive is None:
                    continue
                prefix = spec.get("zip_rel")
                # For nested zips, namespace entries by zip path to avoid collisions.
                prefix_dir = PurePosixPath(prefix).parent.as_posix() if prefix else ""
                for entry in archive.entries.values():
                    low = entry.name.casefold()
                    rel = entry.name
                    if prefix_dir and prefix_dir != "." and not rel.startswith(prefix_dir + "/"):
                        rel = f"{prefix_dir}/{rel}"
                    if low.endswith(".json"):
                        json_refs.append(JsonRef(
                            rel_path=rel, size=entry.usize, archive=archive, entry=entry, mtime=entry.mtime,
                        ))
                    elif PurePosixPath(low).suffix in MEDIA_EXTS:
                        media.append(MediaItem(
                            rel_path=rel, size=entry.usize, crc=entry.crc, mtime=entry.mtime,
                            src_kind="zip", archive=archive, entry=entry,
                        ))
            self._log(
                f"[scan] done: {len(zip_specs)} ZIP(s), {len(media)} media, "
                f"{len(json_refs)} JSON sidecars, {loose_count} loose media, {time.time()-t0:.1f}s"
            )
        else:
            self._log(f"[scan] {len(media)} media, {len(json_refs)} JSON sidecars (no ZIP archives)")

        # Deterministic order; keep first occurrence for identical rel paths from duplicate sources
        media.sort(key=lambda m: (m.rel_path.casefold(), m.rel_path, m.source_identity))
        json_refs.sort(key=lambda j: (j.rel_path.casefold(), j.rel_path, j.key))
        if self.save_cache:
            self.cache.save()
        return SourceIndex(media=media, json_refs=json_refs, zip_count=len(zip_specs), loose_count=loose_count)

    def _rclone_lsjson(self, remote: str) -> list[dict]:
        p = run_cmd(
            [self.rclone, "lsjson", remote, "-R", "--files-only", "--no-mimetype"],
            timeout=600,
        )
        if p.returncode != 0:
            raise RuntimeError(f"rclone lsjson failed for {remote}: {safe_error_text(p.stderr, 1000)}")
        try:
            data = json.loads(p.stdout or "[]")
        except Exception as e:
            raise RuntimeError(f"Bad rclone lsjson output for {remote}: {e}")
        if not isinstance(data, list):
            raise RuntimeError(f"Unexpected rclone lsjson output for {remote}")
        return data

    def _rclone_stat_file(self, remote: str) -> dict:
        p = run_cmd([self.rclone, "lsjson", remote, "--no-mimetype"], timeout=120)
        if p.returncode != 0:
            raise RuntimeError(f"rclone lsjson failed for {remote}: {safe_error_text(p.stderr, 1000)}")
        data = json.loads(p.stdout or "[]")
        if isinstance(data, list) and data:
            return data[0]
        if isinstance(data, dict):
            return data
        raise RuntimeError(f"Remote ZIP not found: {remote}")

    def _scan_one_zip(self, spec: dict) -> tuple[dict, Optional[BaseZip]]:
        try:
            if spec["kind"] == "local":
                p: Path = spec["path"]
                # Local zips are fast; still cache by identity to keep restarts quick.
                probe = LocalZip.__new__(LocalZip)  # avoid double read for cache key
                st = p.stat()
                identity = f"localzip|{p.resolve()}|{st.st_size}|{st.st_mtime_ns}"
                cached = self.cache.get(identity)
                if cached is not None:
                    z = LocalZip.__new__(LocalZip)
                    z.path = p
                    z.display = str(p)
                    z.identity = identity
                    z.entries = {e.name: e for e in (ZipEntry.from_dict(d) for d in cached)}
                    return spec, z
                z = LocalZip(p)
                # keep only media+json in cache to reduce size
                keep = [e for e in z.entries.values() if e.name.casefold().endswith(".json") or PurePosixPath(e.name.casefold()).suffix in MEDIA_EXTS]
                self.cache.put(z.identity, keep)
                return spec, z
            remote = spec["remote"]
            size = spec["size"]
            mtime = spec.get("mtime")
            identity = f"remotezip|{remote}|{size}|{mtime}"
            cached = self.cache.get(identity)
            if cached is not None:
                return spec, RemoteZip(remote, self.rclone, size, mtime, cached_entries=cached, http_reader=self.http_reader)
            z = RemoteZip(remote, self.rclone, size, mtime, http_reader=self.http_reader)
            keep = [e for e in z.entries.values() if e.name.casefold().endswith(".json") or PurePosixPath(e.name.casefold()).suffix in MEDIA_EXTS]
            self.cache.put(z.identity, keep)
            return spec, z
        except Exception as e:
            self._log(f"[scan][warn] failed to index {spec.get('remote') or spec.get('path')}: {e}")
            return spec, None

    def _scan_zips(self, specs: list[dict]) -> list[tuple[dict, Optional[BaseZip]]]:
        results: list[tuple[dict, Optional[BaseZip]]] = []
        done = 0
        with ThreadPoolExecutor(max_workers=self.workers) as ex:
            futs = {ex.submit(self._scan_one_zip, s): s for s in specs}
            for fut in as_completed(futs):
                spec = futs[fut]
                try:
                    results.append(fut.result())
                except Exception as e:
                    self._log(f"[scan][warn] {spec.get('remote') or spec.get('path')}: {e}")
                    results.append((spec, None))
                done += 1
                if done % 25 == 0 or done == len(specs):
                    self._log(f"[scan] {done}/{len(specs)} ZIP archives indexed")
        order = {id(s): i for i, s in enumerate(specs)}
        results.sort(key=lambda r: order.get(id(r[0]), 0))
        return results


# ---------------------------------------------------------------------------
# Google Takeout JSON metadata helpers & exiftool
# ---------------------------------------------------------------------------

def extract_takeout_meta(data: Optional[dict], timezone_mode: str = "utc") -> dict:
    if not data:
        return {"timestamp": None, "datetime": None, "lat": None, "lon": None, "title": ""}
    ts_raw = (data.get("photoTakenTime") or {}).get("timestamp")
    ts: Optional[int] = None
    try:
        if ts_raw is not None:
            v = int(float(ts_raw))
            if v > 0:
                ts = v
    except (TypeError, ValueError):
        ts = None
    dt_str: Optional[str] = None
    if ts is not None:
        try:
            if timezone_mode == "local":
                dt = datetime.fromtimestamp(ts)
            else:
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            dt_str = dt.strftime("%Y:%m:%d %H:%M:%S")
        except (OverflowError, OSError, ValueError):
            dt_str = None

    lat = lon = None
    for key in ("geoDataExif", "geoData"):
        g = data.get(key) or {}
        try:
            la = float(g.get("latitude"))
            lo = float(g.get("longitude"))
        except (TypeError, ValueError):
            continue
        if abs(la) <= 1e-12 and abs(lo) <= 1e-12:
            continue  # 0,0 means no GPS in Takeout
        if -90.0 <= la <= 90.0 and -180.0 <= lo <= 180.0:
            lat, lon = la, lo
            break
    return {
        "timestamp": ts,
        "datetime": dt_str,
        "lat": lat,
        "lon": lon,
        "title": norm_unicode(str(data.get("title") or "")),
    }


def build_exiftool_args(
    path: Path,
    meta: dict,
    *,
    is_video: bool,
    orientation_normal: bool = False,
    tags_from: Optional[Path] = None,
) -> list[str]:
    args = [find_tool("exiftool") or "exiftool", "-overwrite_original", "-m"]
    if tags_from is not None:
        # Preserve every original tag (EXIF/XMP/IPTC/ICC/etc.) in the same
        # exiftool invocation that writes the Takeout JSON values below.
        args += ["-TagsFromFile", str(tags_from), "-All:All", "-unsafe"]
    lat, lon = meta.get("lat"), meta.get("lon")
    # Remove stale GPS/location tags first (e.g. camera container GPS that differs
    # from Takeout JSON, or tags inherited from the source during transcoding),
    # otherwise old values can remain alongside the JSON values we are about to write.
    if lat is not None and lon is not None:
        args.append("-all:GPS*=")
        if is_video:
            args += ["-all:LocationInformation=", "-all:GPSCoordinates="]
    dt = meta.get("datetime")
    if dt:
        args += [f"-DateTimeOriginal={dt}", f"-CreateDate={dt}"]
        if is_video:
            args += [
                f"-MediaCreateDate={dt}",
                f"-TrackCreateDate={dt}",
                f"-ContentCreateDate={dt}",
            ]
    if lat is not None and lon is not None:
        args += [
            f"-GPSLatitude={abs(float(lat)):.10f}",
            f"-GPSLatitudeRef={'N' if lat >= 0 else 'S'}",
            f"-GPSLongitude={abs(float(lon)):.10f}",
            f"-GPSLongitudeRef={'E' if lon >= 0 else 'W'}",
            f"-GPSPosition={float(lat):.10f} {float(lon):.10f}",
        ]
        if is_video and path.suffix.lower() in {".mp4", ".mov", ".m4v", ".3gp", ".3g2"}:
            # Also write QuickTime-native location so players/phones see the GPS
            # (XMP-only GPS is ignored by some clients).
            args += [
                f"-Keys:GPSCoordinates={float(lat):.10f}, {float(lon):.10f}",
                f"-UserData:LocationInformation=(none) Role=shooting "
                f"Lat={float(lat):.10f} Lon={float(lon):.10f} Alt=0.00 Body=earth Notes=",
            ]
    if orientation_normal:
        args.append("-Orientation#=1")
    args.append(str(path))
    return args


def _parse_deg(value: Any) -> Optional[float]:
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    s = str(value).strip()
    m = re.match(r"^\s*(\d+(?:\.\d+)?)\s*deg\s+(\d+(?:\.\d+)?)'\s*(\d+(?:\.\d+)?)\"?\s*([NSEW])?", s, re.I)
    if m:
        deg = float(m.group(1)) + float(m.group(2)) / 60.0 + float(m.group(3)) / 3600.0
        if m.group(4) and m.group(4).upper() in ("S", "W"):
            deg = -deg
        return deg
    try:
        return float(s.split()[0])
    except Exception:
        return None


def verify_embedded_metadata(path: Path, meta: dict, *, is_video: bool) -> tuple[bool, str]:
    want_dt = meta.get("datetime")
    want_lat, want_lon = meta.get("lat"), meta.get("lon")
    if not want_dt and want_lat is None:
        return True, "no metadata requested"
    cmd = [
        find_tool("exiftool") or "exiftool", "-j", "-G1", "-m",
        "-DateTimeOriginal", "-CreateDate", "-GPSLatitude", "-GPSLongitude", "-GPSPosition",
        str(path),
    ]
    p = run_cmd(cmd, timeout=60)
    if p.returncode != 0:
        return False, f"exiftool readback failed: {safe_error_text(p.stderr or p.stdout, 500)}"
    try:
        arr = json.loads(p.stdout or "[]")
        info = arr[0] if arr else {}
    except Exception as e:
        return False, f"bad exiftool readback JSON: {e}"

    def get_any(suffix: str) -> Any:
        for k, v in info.items():
            if k.endswith(":" + suffix):
                return v
        return None

    problems = []
    if want_dt:
        got_dt = get_any("DateTimeOriginal")
        # ExifTool may return timezone suffix for some video tags; compare the first 19 chars.
        if not got_dt or str(got_dt)[:19] != want_dt[:19]:
            problems.append(f"DateTimeOriginal={got_dt!r} expected {want_dt!r}")
    if want_lat is not None and want_lon is not None:
        # Composite tags are preferred; fall back to raw ones.
        lat_raw = info.get("Composite:GPSLatitude") or get_any("GPSLatitude")
        lon_raw = info.get("Composite:GPSLongitude") or get_any("GPSLongitude")
        got_lat, got_lon = _parse_deg(lat_raw), _parse_deg(lon_raw)
        if got_lat is None or got_lon is None or abs(got_lat - want_lat) > 1e-4 or abs(got_lon - want_lon) > 1e-4:
            problems.append(f"GPS=({got_lat},{got_lon}) expected ({want_lat},{want_lon})")
    if problems:
        return False, "; ".join(problems)
    return True, "ok"


def strip_all_metadata(path: Path) -> None:
    """Remove all embedded metadata from a media file (used to recover corrupted EXIF)."""
    cmd = [find_tool("exiftool") or "exiftool", "-overwrite_original", "-m", "-all=", str(path)]
    p = run_cmd(cmd, timeout=120)
    if p.returncode != 0:
        raise RuntimeError(
            f"exiftool strip failed for {path.name}: "
            f"{safe_error_text((p.stderr or '') + (p.stdout or ''), 800)}"
        )


def embed_metadata(
    path: Path,
    meta: dict,
    *,
    is_video: bool,
    orientation_normal: bool = False,
    tags_from: Optional[Path] = None,
) -> None:
    has_any = bool(meta.get("datetime") or meta.get("lat") is not None or orientation_normal or tags_from is not None)
    if not has_any:
        return
    cmd = build_exiftool_args(
        path, meta, is_video=is_video, orientation_normal=orientation_normal, tags_from=tags_from,
    )
    p = run_cmd(cmd, timeout=180)
    if p.returncode != 0:
        raise RuntimeError(f"exiftool failed for {path.name}: {safe_error_text((p.stderr or '') + (p.stdout or ''), 800)}")
    ok, msg = verify_embedded_metadata(path, meta, is_video=is_video)
    if not ok:
        raise RuntimeError(f"metadata verification failed for {path.name}: {msg}")


def copy_all_tags_from(src: Path, dst: Path) -> None:
    """Best-effort copy of all existing EXIF/XMP/IPTC/ICC metadata from source to output."""
    cmd = [
        find_tool("exiftool") or "exiftool", "-overwrite_original", "-m",
        "-TagsFromFile", str(src), "-All:All", "-unsafe", str(dst),
    ]
    p = run_cmd(cmd, timeout=180)
    if p.returncode != 0:
        # Not fatal: JSON metadata will still be embedded; log caller handles warning.
        raise RuntimeError(f"exiftool tag copy failed: {safe_error_text((p.stderr or '') + (p.stdout or ''), 600)}")


# ---------------------------------------------------------------------------
# Media compression
# ---------------------------------------------------------------------------

class CompressionError(RuntimeError):
    pass


def sniff_image_ext(path: Path) -> Optional[str]:
    """Detect actual image container from magic bytes (Takeout sometimes mislabels JPEG as .heic)."""
    try:
        with path.open("rb") as fh:
            head = fh.read(16)
    except OSError:
        return None
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if len(head) >= 12 and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        return ".webp"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if len(head) >= 12 and head[4:8] == b"ftyp":
        brand = head[8:12]
        if brand in (b"heic", b"heix", b"hevc", b"hevx", b"mif1", b"msf1"):
            return ".heic"
        if brand in (b"avif", b"avis"):
            return ".avif"
    return None


def compress_image(
    src: Path,
    scratch: Path,
    *,
    fmt: str,
    quality: int,
    avif_crf: int,
    avifenc: Optional[str],
    cjpeg: Optional[str] = None,
    max_bytes: Optional[int] = None,
) -> tuple[Path, str, bool]:
    """Return (output_path, output_ext, transposed). Raises CompressionError.

    If max_bytes is set, the output must be <= max_bytes: quality is reduced
    first and, if needed, resolution is scaled down while preserving aspect
    ratio (only as much as necessary, trying to keep the best quality).
    """
    from PIL import Image, ImageOps, UnidentifiedImageError

    fmt = fmt.lower()
    if fmt == "avif":
        if not avifenc:
            raise CompressionError("avifenc is not available")
        out = scratch / "out.avif"

        def run_avif(crf: int) -> int:
            p = run_cmd(
                [
                    avifenc, "-c", "aom", "--min", str(crf), "--max", str(crf),
                    "--speed", "6", "--jobs", "all", "-y", "420",
                    str(src), str(out),
                ],
                timeout=900, extra_lib=True,
            )
            if p.returncode != 0 or not out.exists():
                raise CompressionError(f"avifenc failed: {safe_error_text((p.stderr or '') + (p.stdout or ''), 800)}")
            return out.stat().st_size

        crf = int(avif_crf)
        size = run_avif(crf)
        if max_bytes is not None and size > max_bytes:
            for crf2 in range(min(60, crf + 8), 64, 8):
                size = run_avif(crf2)
                if size <= max_bytes:
                    break
        return out, ".avif", False

    try:
        with Image.open(src) as im:
            im.load()
            orig_format = (im.format or "").upper()
            if getattr(im, "is_animated", False) and getattr(im, "n_frames", 1) > 1:
                raise CompressionError("animated image; keeping original")
            exif_bytes = im.info.get("exif")
            icc = im.info.get("icc_profile")
            xmp = im.info.get("xmp")
            orientation = None
            try:
                orientation = im.getexif().get(274)
            except Exception:
                orientation = None
            transposed = orientation in (2, 3, 4, 5, 6, 7, 8)
            img = ImageOps.exif_transpose(im) if transposed else im
            if transposed:
                # After pixel rotation, orientation must be normal (1); JSON tags are written later.
                img.info.pop("exif", None)
                exif_bytes = None
            if fmt not in ("webp", "jpg", "jpeg", "mozjpeg"):
                raise CompressionError(f"unsupported image format {orig_format or src.suffix}")

            if fmt == "webp":
                out = scratch / "out.webp"
                out_ext = ".webp"
                work = img
                if work.mode not in ("RGB", "RGBA"):
                    work = work.convert("RGBA" if "A" in work.getbands() or "transparency" in work.info else "RGB")

                def encode(im_variant, q: int) -> int:
                    kw: dict[str, Any] = {"quality": int(q), "method": 6}
                    if exif_bytes:
                        kw["exif"] = exif_bytes
                    if icc:
                        kw["icc_profile"] = icc
                    if xmp:
                        kw["xmp"] = xmp
                    im_variant.save(out, "WEBP", **kw)
                    return out.stat().st_size
            else:
                out = scratch / "out.jpg"
                out_ext = ".jpg"
                work = img
                if work.mode in ("RGBA", "LA") or (work.mode == "P" and "transparency" in work.info):
                    rgba = work.convert("RGBA")
                    bg = Image.new("RGB", rgba.size, (255, 255, 255))
                    bg.paste(rgba, mask=rgba.split()[-1])
                    work = bg
                elif work.mode != "RGB":
                    work = work.convert("RGB")

                if fmt == "mozjpeg":
                    if not cjpeg:
                        raise CompressionError("mozjpeg cjpeg is not available")
                    ppm = scratch / "in.ppm"

                    def encode(im_variant, q: int) -> int:
                        im_variant.save(ppm, "PPM")
                        p = run_cmd(
                            [
                                cjpeg, "-quality", str(int(q)), "-optimize", "-progressive",
                                "-outfile", str(out), str(ppm),
                            ],
                            timeout=300,
                        )
                        if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
                            raise CompressionError(
                                "mozjpeg cjpeg failed: "
                                + safe_error_text((p.stderr or "") + (p.stdout or ""), 800)
                            )
                        return out.stat().st_size
                else:
                    def encode(im_variant, q: int) -> int:
                        kw: dict[str, Any] = {"quality": int(q), "optimize": True, "progressive": True}
                        if exif_bytes:
                            kw["exif"] = exif_bytes
                        if icc:
                            kw["icc_profile"] = icc
                        im_variant.save(out, "JPEG", **kw)
                        return out.stat().st_size

            size = encode(work, quality)
            if max_bytes is None or size <= max_bytes:
                return out, out_ext, transposed

            # Step 1: reduce quality at full resolution (respecting a floor).
            tried = {int(quality)}
            for q in (int(quality) - 10, int(quality) - 20, int(quality) - 30):
                q = max(45, q)
                if q in tried:
                    continue
                tried.add(q)
                size = encode(work, q)
                if size <= max_bytes:
                    return out, out_ext, transposed

            # Step 2: scale down gradually, keeping a good quality setting.
            base = work
            cur_w, cur_h = work.size
            cur_quality = max(45, min(int(quality), 78))
            attempts = 0
            while attempts < 12 and max(cur_w, cur_h) > 480:
                attempts += 1
                ratio = (max_bytes / max(size, 1)) ** 0.5 * 0.97
                ratio = max(0.5, min(0.92, ratio))
                nw = max(1, int(cur_w * ratio))
                nh = max(1, int(cur_h * ratio))
                base = work.resize((nw, nh), Image.LANCZOS)
                cur_w, cur_h = nw, nh
                size = encode(base, cur_quality)
                if size <= max_bytes:
                    return out, out_ext, transposed
                if size <= max_bytes * 1.35 and cur_quality > 50:
                    q2 = max(45, cur_quality - 12)
                    size = encode(base, q2)
                    if size <= max_bytes:
                        return out, out_ext, transposed

            # Step 3: last-resort lower quality at the smallest reached resolution.
            for q in (50, 40, 30):
                size = encode(base, q)
                if size <= max_bytes:
                    return out, out_ext, transposed
            raise CompressionError(
                f"could not compress below target {max_bytes} bytes "
                f"(best {size} bytes at {cur_w}x{cur_h})"
            )
    except CompressionError:
        raise
    except (UnidentifiedImageError, OSError, ValueError) as e:
        raise CompressionError(f"cannot decode image: {e}")


def _device_supplementary_gids() -> list[int]:
    """Host gids that can access /dev/dri nodes, for docker --group-add."""
    import grp
    gids: list[int] = []
    for name in ("render", "video"):
        try:
            gids.append(grp.getgrnam(name).gr_gid)
        except KeyError:
            pass
    return sorted(set(gids))


def compress_video(
    src: Path,
    scratch: Path,
    *,
    ffmpeg: str,
    codec: str,
    crf: int,
    preset: str,
    audio_bitrate: str,
    timeout: Optional[float] = None,
    backend: str = "cpu",
    vaapi_qp: int = 30,
    vaapi_device: str = "/dev/dri/renderD128",
    docker_image: str = "takeout-vaapi-ffmpeg:latest",
    mount_dir: Optional[Path] = None,
    docker: Optional[str] = None,
) -> tuple[Path, str]:
    out = scratch / "out.mp4"
    if backend == "docker-vaapi":
        docker = docker or find_tool("docker")
        if not docker:
            raise CompressionError("docker is not available")
        if mount_dir is None:
            raise CompressionError("docker-vaapi requires mount_dir (work-dir)")
        src_abs = src.resolve()
        out_abs = out.resolve()
        mount_abs = Path(mount_dir).resolve()
        if not (src_abs.is_relative_to(mount_abs) and out_abs.is_relative_to(mount_abs)):
            raise CompressionError("docker-vaapi input/output must be inside work-dir")
        name = f"takeout-vaapi-{os.urandom(5).hex()}"
        cmd = [
            docker, "run", "--rm", "--name", name,
            "--device", vaapi_device,
            "--user", f"{os.getuid()}:{os.getgid()}",
        ]
        for gid in _device_supplementary_gids():
            cmd += ["--group-add", str(gid)]
        cmd += [
            "-e", "HOME=/tmp",
            "-v", f"{mount_abs}:{mount_abs}",
            "--entrypoint", "ffmpeg",
            docker_image,
            "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-init_hw_device", f"vaapi=va:{vaapi_device}",
            "-filter_hw_device", "va",
            "-i", str(src_abs),
            "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-map_chapters", "0",
            "-vf", "format=nv12,hwupload",
            "-c:v", "hevc_vaapi", "-rc_mode", "CQP", "-qp", str(int(vaapi_qp)),
            "-tag:v", "hvc1",
            "-c:a", "aac", "-b:a", audio_bitrate,
            "-movflags", "+faststart",
            str(out_abs),
        ]
        try:
            p = run_cmd(cmd, timeout=timeout)
        except subprocess.TimeoutExpired:
            subprocess.run([docker, "rm", "-f", name], capture_output=True, timeout=30)
            raise CompressionError(f"ffmpeg (docker-vaapi) timed out after {timeout}s")
        if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
            raise CompressionError(
                f"ffmpeg (docker-vaapi) failed: {safe_error_text((p.stderr or '') + (p.stdout or ''), 1000)}"
            )
        return out, ".mp4"

    if codec not in ("libx265", "libx264"):
        raise CompressionError(f"unsupported video codec: {codec}")
    cmd = [
        ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-map", "0:v:0", "-map", "0:a?", "-map_metadata", "0", "-map_chapters", "0",
        "-c:v", codec, "-preset", preset, "-crf", str(crf),
        "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-b:a", audio_bitrate,
        "-movflags", "+faststart",
        str(out),
    ]
    if codec == "libx265":
        # hvc1 improves QuickTime / Apple / OneDrive client compatibility.
        cmd[cmd.index("-c:a"):cmd.index("-c:a")] = ["-tag:v", "hvc1"]
    try:
        p = run_cmd(cmd, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise CompressionError(f"ffmpeg timed out after {timeout}s")
    if p.returncode != 0 or not out.exists() or out.stat().st_size == 0:
        raise CompressionError(f"ffmpeg failed: {safe_error_text((p.stderr or '') + (p.stdout or ''), 1000)}")
    return out, ".mp4"


# ---------------------------------------------------------------------------
# State, logging, notification
# ---------------------------------------------------------------------------

class StateStore:
    def __init__(self, path: Path):
        self.path = path
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self.conn = sqlite3.connect(str(path), check_same_thread=False)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self.conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS items (
                    item_key TEXT PRIMARY KEY,
                    src_path TEXT NOT NULL,
                    src_identity TEXT,
                    src_size INTEGER,
                    dst_path TEXT,
                    json_src TEXT,
                    action TEXT,
                    out_size INTEGER,
                    status TEXT NOT NULL,
                    error TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    run_id TEXT,
                    created_at TEXT,
                    updated_at TEXT,
                    output_profile TEXT
                );
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT
                );
                CREATE INDEX IF NOT EXISTS idx_items_dst ON items(dst_path);
                CREATE INDEX IF NOT EXISTS idx_items_status ON items(status);
                """
            )
            cols = {row[1] for row in self.conn.execute("PRAGMA table_info(items)").fetchall()}
            if "output_profile" not in cols:
                self.conn.execute("ALTER TABLE items ADD COLUMN output_profile TEXT")
            self.conn.execute(
                "INSERT OR IGNORE INTO meta(key, value) VALUES('schema_version', ?)",
                (str(STATE_SCHEMA_VERSION),),
            )
            self.conn.commit()

    def get(self, item_key: str) -> Optional[dict]:
        with self._lock:
            cur = self.conn.execute("SELECT * FROM items WHERE item_key=?", (item_key,))
            row = cur.fetchone()
            if not row:
                return None
            cols = [d[0] for d in cur.description]
            return dict(zip(cols, row))

    def dst_owner(self, dst_path: str) -> Optional[str]:
        with self._lock:
            cur = self.conn.execute(
                "SELECT item_key FROM items WHERE dst_path=? AND status='done' LIMIT 1",
                (dst_path,),
            )
            row = cur.fetchone()
            return row[0] if row else None

    def mark_done(
        self, item: MediaItem, dst_path: str, json_src: Optional[str], action: str,
        out_size: int, run_id: str, prior_attempts: int = 0,
        output_profile: Optional[str] = None,
    ) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO items(item_key, src_path, src_identity, src_size, dst_path, json_src,
                                  action, out_size, status, error, attempts, run_id, created_at, updated_at,
                                  output_profile)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(item_key) DO UPDATE SET
                    dst_path=excluded.dst_path, json_src=excluded.json_src, action=excluded.action,
                    out_size=excluded.out_size, status='done', error=NULL,
                    attempts=excluded.attempts, run_id=excluded.run_id, updated_at=excluded.updated_at,
                    output_profile=excluded.output_profile
                """,
                (
                    item.item_key, item.rel_path, item.source_identity, item.size, dst_path, json_src,
                    action, out_size, "done", None, prior_attempts + 1, run_id, now, now,
                    output_profile,
                ),
            )
            self.conn.commit()

    def mark_duplicate(self, item: MediaItem, canonical_src: str, run_id: str, prior_attempts: int = 0) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO items(item_key, src_path, src_identity, src_size, status, error,
                                  action, out_size, attempts, run_id, created_at, updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(item_key) DO UPDATE SET
                    status='duplicate_skipped', action='duplicate_skipped', out_size=0,
                    dst_path=NULL, json_src=NULL, error=excluded.error,
                    attempts=excluded.attempts, run_id=excluded.run_id, updated_at=excluded.updated_at
                """,
                (
                    item.item_key, item.rel_path, item.source_identity, item.size,
                    "duplicate_skipped", f"duplicate of {canonical_src}", "duplicate_skipped", 0,
                    prior_attempts + 1, run_id, now, now,
                ),
            )
            self.conn.commit()

    def mark_failed(self, item: MediaItem, error: str, run_id: str, prior_attempts: int = 0) -> None:
        now = datetime.now(timezone.utc).isoformat()
        with self._lock:
            self.conn.execute(
                """
                INSERT INTO items(item_key, src_path, src_identity, src_size, status, error,
                                  attempts, run_id, created_at, updated_at)
                VALUES(?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(item_key) DO UPDATE SET
                    status='failed', error=excluded.error,
                    attempts=excluded.attempts, run_id=excluded.run_id, updated_at=excluded.updated_at
                """,
                (
                    item.item_key, item.rel_path, item.source_identity, item.size, "failed",
                    error[:4000], prior_attempts + 1, run_id, now, now,
                ),
            )
            self.conn.commit()

    def stats(self) -> dict:
        with self._lock:
            cur = self.conn.execute("SELECT status, COUNT(*) FROM items GROUP BY status")
            return {row[0]: row[1] for row in cur.fetchall()}

    def close(self) -> None:
        with self._lock:
            self.conn.close()


class RunLogger:
    def __init__(self, logs_dir: Path, run_id: str, dry_run: bool = False):
        self.logs_dir = logs_dir
        self.run_id = run_id
        self.dry_run = dry_run
        self._err_lock = threading.Lock()
        if not dry_run:
            logs_dir.mkdir(parents=True, exist_ok=True)
        self.logger = logging.getLogger(f"takeout.{run_id}")
        self.logger.setLevel(logging.INFO)
        self.logger.propagate = False
        self.logger.handlers.clear()
        fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        self.logger.addHandler(sh)
        if not dry_run:
            fh = logging.FileHandler(logs_dir / "pipeline.log", encoding="utf-8")
            fh.setFormatter(fmt)
            self.logger.addHandler(fh)

    def info(self, msg: str) -> None:
        self.logger.info(msg)

    def warning(self, msg: str) -> None:
        self.logger.warning(msg)

    def error(self, msg: str, *, src: str = "", stage: str = "") -> None:
        self.logger.error(msg)
        if self.dry_run:
            return
        self.logs_dir.mkdir(parents=True, exist_ok=True)
        err_one_line = safe_error_text(msg, 4000).replace("\r", " ").replace("\n", " ")
        line = (
            f"{datetime.now(timezone.utc).isoformat()} run={self.run_id} stage={stage or '-'} "
            f"src={src or '-'} error={err_one_line}\n"
        )
        with self._err_lock:
            with (self.logs_dir / "errors.log").open("a", encoding="utf-8") as fh:
                fh.write(line)


def notify_summary(summary: dict, logs_dir: Path, *, dry_run: bool, webhook: Optional[str], logger: logging.Logger) -> None:
    text = format_summary(summary)
    if dry_run:
        print("\n" + text)
        return
    logs_dir.mkdir(parents=True, exist_ok=True)
    (logs_dir / "last_summary.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    (logs_dir / "last_summary.txt").write_text(text + "\n", encoding="utf-8")
    print("\n" + text)

    url = webhook or os.environ.get("PIPELINE_WEBHOOK_URL")
    if url:
        try:
            data = json.dumps(
                {"text": text, "summary": summary},
                ensure_ascii=False,
            ).encode("utf-8")
            headers = {"Content-Type": "application/json"}
            token = os.environ.get("PIPELINE_WEBHOOK_TOKEN")
            if token:
                headers["Authorization"] = f"Bearer {token}"
            req = urllib.request.Request(url, data=data, headers=headers, method="POST")
            with urllib.request.urlopen(req, timeout=15) as resp:
                resp.read(1024)
            logger.info("[notify] webhook summary sent")
        except Exception as e:
            logger.warning(f"[notify] webhook failed: {e}")

    # Optional email notification via environment variables:
    # PIPELINE_SMTP_HOST, PIPELINE_SMTP_PORT(587), PIPELINE_SMTP_USER, PIPELINE_SMTP_PASS,
    # PIPELINE_EMAIL_FROM, PIPELINE_EMAIL_TO (comma separated), PIPELINE_SMTP_STARTTLS(1/0)
    smtp_host = os.environ.get("PIPELINE_SMTP_HOST")
    email_to = os.environ.get("PIPELINE_EMAIL_TO")
    if smtp_host and email_to:
        try:
            port = int(os.environ.get("PIPELINE_SMTP_PORT", "587"))
            user = os.environ.get("PIPELINE_SMTP_USER", "")
            password = os.environ.get("PIPELINE_SMTP_PASS", "")
            sender = os.environ.get("PIPELINE_EMAIL_FROM", user or "takeout-pipeline@localhost")
            msg = EmailMessage()
            msg["Subject"] = f"Takeout pipeline summary: {summary.get('status', '?')} ({summary.get('run_id')})"
            msg["From"] = sender
            msg["To"] = email_to
            msg.set_content(text)
            with smtplib.SMTP(smtp_host, port, timeout=20) as s:
                if os.environ.get("PIPELINE_SMTP_STARTTLS", "1") != "0":
                    s.starttls()
                if user:
                    s.login(user, password)
                s.send_message(msg)
            logger.info("[notify] email summary sent")
        except Exception as e:
            logger.warning(f"[notify] email failed: {e}")


def format_summary(s: dict) -> str:
    lines = [
        "================ TAKEOUT PIPELINE SUMMARY ================",
        f"run_id: {s.get('run_id')}  mode: {'DRY-RUN' if s.get('dry_run') else 'RUN'}  status: {s.get('status')}",
        f"src: {s.get('src')}",
        f"dst: {s.get('dst')}",
        f"elapsed: {s.get('elapsed_sec', 0):.1f}s",
        f"media scanned: {s.get('media_total', 0)}  selected: {s.get('selected', 0)}  limit: {s.get('limit')}",
        f"zips indexed: {s.get('zip_count', 0)}  json sidecars indexed: {s.get('json_count', 0)}",
        f"processed: {s.get('processed', 0)}  skipped_done: {s.get('skipped_done', 0)}  "
        f"duplicates_skipped: {s.get('duplicates_skipped', 0)}  failed: {s.get('failed', 0)}",
        f"compressed: {s.get('compressed', 0)}  kept_original: {s.get('kept_original', 0)}  missing_json: {s.get('missing_json', 0)}",
        f"bytes in (processed media): {human_bytes(s.get('bytes_in', 0))}  "
        f"bytes out: {human_bytes(s.get('bytes_out', 0))}  saved: {human_bytes(s.get('bytes_saved', 0))} "
        f"({s.get('saving_pct', 0):.1f}%)",
        f"errors logged: {s.get('errors', 0)}",
    ]
    if s.get("by_type"):
        for typ, d in s["by_type"].items():
            lines.append(
                f"  {typ}: processed={d.get('processed',0)} compressed={d.get('compressed',0)} "
                f"kept_original={d.get('kept_original',0)} failed={d.get('failed',0)} "
                f"in={human_bytes(d.get('bytes_in',0))} out={human_bytes(d.get('bytes_out',0))}"
            )
    if s.get("failures"):
        lines.append("failed items (first 20):")
        for f in s["failures"][:20]:
            lines.append(f"  - {f.get('src')}: {f.get('error')}")
    lines.append("==========================================================")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Pipeline
# ---------------------------------------------------------------------------

@dataclass
class Config:
    src: str
    dst: str
    dry_run: bool = False
    limit: Optional[int] = None
    video_backend: str = "cpu"
    video_codec: str = "libx265"
    video_crf: int = 23
    video_preset: str = "medium"
    vaapi_qp: int = 30
    vaapi_device: str = "/dev/dri/renderD128"
    docker_image: str = "takeout-vaapi-ffmpeg:latest"
    audio_bitrate: str = "128k"
    image_format: str = "webp"
    image_quality: int = 75
    max_image_bytes: int = int(1.5 * 1024 * 1024)
    avif_crf: int = 30
    timezone_mode: str = "utc"
    state_path: Path = field(default_factory=lambda: DEFAULT_WORK / "state.sqlite")
    work_dir: Path = field(default_factory=lambda: DEFAULT_WORK)
    logs_dir: Path = field(default_factory=lambda: DEFAULT_WORK / "logs")
    workers: int = 8
    process_workers: int = 4
    json_workers: int = 16
    upload_workers: int = 16
    zip_cache_enabled: bool = True
    zip_cache_min_items: int = 3
    upload_json_sidecars: bool = False
    dedupe: bool = True
    keep_temp: bool = False
    notify_webhook: Optional[str] = None
    video_timeout: Optional[float] = None
    allow_missing_tools: bool = False


class Pipeline:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.run_id = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + os.urandom(3).hex()
        self.rlog = RunLogger(cfg.logs_dir, self.run_id, dry_run=cfg.dry_run)
        self.log = self.rlog.logger
        self.rclone = find_tool("rclone")
        self.ffmpeg = find_tool("ffmpeg")
        self.ffprobe = find_tool("ffprobe")
        self.exiftool = find_tool("exiftool")
        self.avifenc = find_tool("avifenc")
        self.cjpeg = find_tool("cjpeg")
        self.state: Optional[StateStore] = None if cfg.dry_run else StateStore(cfg.state_path)
        self.tmp_root = cfg.work_dir / "tmp"
        self.http_reader: Optional[HttpRangeReader] = None
        self.disk_guard = DiskSpaceGuard(cfg.work_dir)
        self.rcd: Optional[RcloneRcdClient] = None
        self._upload_pool: Optional[ThreadPoolExecutor] = None
        self._zip_manager: Optional[ZipCacheManager] = None
        self._dst_lock = threading.Lock()
        self._reserved_dst: dict[str, str] = {}

    def preflight(self) -> None:
        versions = {
            "python3": sys.version.split()[0],
            "rclone": self._tool_version("rclone", ["version"]),
            "ffmpeg": self._tool_version("ffmpeg", ["-hide_banner", "-version"]),
            "ffprobe": self._tool_version("ffprobe", ["-hide_banner", "-version"]),
            "exiftool": self._tool_version("exiftool", ["-ver"]),
            "avifenc": self._tool_version("avifenc", ["--version"]),
        }
        self.rlog.info("=== environment / tools ===")
        for k, v in versions.items():
            self.rlog.info(f"  {k}: {v}")

        missing = []
        if (is_remote(self.cfg.src) or is_remote(self.cfg.dst)) and not self.rclone:
            missing.append("rclone")
        if not self.cfg.dry_run:
            if not self.exiftool:
                missing.append("exiftool")
            if not self.ffmpeg:
                missing.append("ffmpeg")
            try:
                import PIL  # noqa: F401
            except Exception:
                missing.append("python3-Pillow")
            if self.cfg.image_format == "mozjpeg" and not self.cjpeg:
                missing.append("mozjpeg-cjpeg")
        if missing and not self.cfg.allow_missing_tools:
            raise RuntimeError("Missing required tools: " + ", ".join(missing))
        if missing:
            self.rlog.warning("[preflight] missing tools (allowed by flag): " + ", ".join(missing))

        if self.rclone:
            p = run_cmd([self.rclone, "listremotes"], timeout=30)
            if p.returncode == 0:
                remotes = [x.strip() for x in p.stdout.splitlines() if x.strip()]
                self.rlog.info(f"  rclone remotes ({len(remotes)}): " + ", ".join(remotes))
                for path in (self.cfg.src, self.cfg.dst):
                    if is_remote(path):
                        rn = remote_name(path) + ":"
                        if rn not in remotes:
                            raise RuntimeError(f"rclone remote not configured: {rn}")
            else:
                self.rlog.warning(f"  rclone listremotes failed: {safe_error_text(p.stderr, 300)}")

        if self.cfg.video_backend == "docker-vaapi":
            docker = find_tool("docker")
            if not docker:
                raise RuntimeError("--video-backend docker-vaapi requires docker")
            if not Path(self.cfg.vaapi_device).exists():
                raise RuntimeError(f"VAAPI device not found: {self.cfg.vaapi_device}")
            p = run_cmd([docker, "image", "inspect", self.cfg.docker_image], timeout=30)
            if p.returncode != 0:
                raise RuntimeError(
                    f"Docker image not found: {self.cfg.docker_image} "
                    "(create/tag it or pass --docker-image)"
                )
            probe = [
                docker, "run", "--rm", "--device", self.cfg.vaapi_device,
                "--user", f"{os.getuid()}:{os.getgid()}",
            ]
            for gid in _device_supplementary_gids():
                probe += ["--group-add", str(gid)]
            probe += [
                "--entrypoint", "sh", self.cfg.docker_image, "-c",
                f"test -r {self.cfg.vaapi_device}",
            ]
            pr = run_cmd(probe, timeout=60)
            if pr.returncode != 0:
                raise RuntimeError(
                    "Docker VAAPI device probe failed: "
                    + safe_error_text((pr.stderr or "") + (pr.stdout or ""), 500)
                )
            self.rlog.info(
                f"  video backend: docker-vaapi (image={self.cfg.docker_image}, "
                f"device={self.cfg.vaapi_device}, qp={self.cfg.vaapi_qp})"
            )
        else:
            self.rlog.info(f"  video backend: cpu ({self.cfg.video_codec} CRF{self.cfg.video_crf} {self.cfg.video_preset})")

    def _tool_version(self, name: str, args: list[str]) -> str:
        path = find_tool(name)
        if not path:
            return "NOT FOUND"
        try:
            p = run_cmd([path] + args, timeout=20, extra_lib=(name == "avifenc"))
            out = (p.stdout or p.stderr or "").strip().splitlines()
            return out[0] if out else f"(exit {p.returncode})"
        except Exception as e:
            return f"error: {e}"

    # -- fetching -----------------------------------------------------------
    def fetch_media_to(self, item: MediaItem, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if item.archive is not None and item.entry is not None:
            item.archive.extract_to(item.entry, dest)
        elif item.local_path is not None:
            shutil.copyfile(item.local_path, dest)
            try:
                st = os.stat(item.local_path)
                os.utime(dest, (st.st_atime, st.st_mtime))
            except OSError:
                pass
        elif item.remote_path is not None:
            p = run_cmd(
                [self.rclone or "rclone", "copyto", "--retries", "3", "--low-level-retries", "5",
                 "--contimeout", "30s", "--timeout", "10m", item.remote_path, str(dest)],
                timeout=7200,
            )
            if p.returncode != 0:
                raise RuntimeError(f"rclone download failed: {safe_error_text(p.stderr, 800)}")
        else:
            raise RuntimeError("invalid media source reference")
        if not dest.exists() or dest.stat().st_size == 0:
            raise RuntimeError("downloaded/read source is missing or empty")
        if dest.stat().st_size != item.size:
            self.rlog.warning(
                f"[warn] size mismatch for {item.rel_path}: expected {item.size}, got {dest.stat().st_size}"
            )

    def fetch_json_to(self, ref: JsonRef, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        if ref.archive is not None and ref.entry is not None:
            dest.write_bytes(ref.archive.read_bytes(ref.entry))
        elif ref.local_path is not None:
            shutil.copyfile(ref.local_path, dest)
        elif ref.remote_path is not None:
            p = run_cmd(
                [self.rclone or "rclone", "copyto", "--retries", "3", ref.remote_path, str(dest)],
                timeout=300,
            )
            if p.returncode != 0:
                raise RuntimeError(f"rclone JSON download failed: {safe_error_text(p.stderr, 600)}")
        else:
            raise RuntimeError("invalid JSON source reference")
        if ref.mtime:
            try:
                os.utime(dest, (ref.mtime, ref.mtime))
            except OSError:
                pass

    # -- upload -------------------------------------------------------------
    def upload_file(self, local_path: Path, dst_rel: str) -> str:
        dst_rel = norm_rel(dst_rel)
        if not dst_rel:
            raise RuntimeError("empty destination relative path")
        if is_remote(self.cfg.dst):
            dst_full = remote_join(self.cfg.dst, dst_rel)
            if self.rcd is not None:
                self.rcd.copy_file(local_path, dst_full)
                return dst_full
            p = run_cmd(
                [self.rclone or "rclone", "copyto", "--retries", "3", "--low-level-retries", "5",
                 "--contimeout", "30s", "--timeout", "15m", str(local_path), dst_full],
                timeout=14400,
            )
            if p.returncode != 0:
                raise RuntimeError(f"rclone upload failed: {safe_error_text(p.stderr, 800)}")
            return dst_full
        else:
            base = Path(self.cfg.dst).expanduser()
            out = base / Path(dst_rel)
            out.parent.mkdir(parents=True, exist_ok=True)
            tmp = out.with_name(out.name + ".part")
            shutil.copy2(local_path, tmp)
            os.replace(tmp, out)
            return str(out)

    def _image_profile(self) -> str:
        return (
            f"image:{self.cfg.image_format}:q{self.cfg.image_quality}:"
            f"crf{self.cfg.avif_crf}:max{self.cfg.max_image_bytes}"
        )

    def delete_destination(self, dst_full: str) -> None:
        """Delete a pipeline-created destination file (used only when replacing a reprocessed output)."""
        if not dst_full:
            return
        if is_remote(dst_full):
            base = self.cfg.dst.rstrip("/")
            if not (dst_full == base or dst_full.startswith(base + "/")):
                raise RuntimeError(f"refusing to delete path outside --dst: {dst_full}")
            if self.rcd is not None:
                try:
                    remote, rel = _split_remote_path(dst_full)
                    self.rcd.post(
                        "operations/deletefile",
                        {"fs": remote + ":", "remote": norm_rel(rel)},
                        timeout=300,
                    )
                    return
                except Exception:
                    pass
            p = run_cmd(
                [self.rclone or "rclone", "deletefile", dst_full, "--retries", "3"],
                timeout=300,
            )
            if p.returncode != 0:
                raise RuntimeError(f"rclone deletefile failed: {safe_error_text(p.stderr, 600)}")
        else:
            base = str(Path(self.cfg.dst).expanduser())
            if not str(Path(dst_full).resolve()).startswith(str(Path(base).resolve())):
                raise RuntimeError(f"refusing to delete path outside --dst: {dst_full}")
            Path(dst_full).unlink(missing_ok=True)

    def _resolve_dst_collision(self, item: MediaItem, candidate: str) -> str:
        candidate = norm_rel(candidate)
        if self.state is None:
            return candidate
        src_ext = PurePosixPath(item.rel_path).suffix.lstrip(".") or "src"
        with self._dst_lock:
            cur = candidate
            p = PurePosixPath(candidate)
            ext = p.suffix
            base_stem = p.name[: -len(ext)] if ext else p.name
            for attempt in range(1000):
                state_owner = self.state.dst_owner(cur)
                res_owner = self._reserved_dst.get(cur)
                owner = state_owner or res_owner
                if owner is None or owner == item.item_key:
                    self._reserved_dst[cur] = item.item_key
                    return cur
                if attempt == 0:
                    cur = norm_rel(str(p.with_name(f"{base_stem}_{src_ext}_{item.item_key[:8]}{ext}")))
                else:
                    cur = norm_rel(str(p.with_name(f"{base_stem}_{src_ext}_{item.item_key[:8]}_{attempt}{ext}")))
            raise RuntimeError(f"could not resolve destination collision for {candidate}")

    def _release_dst_reservation(self, dst_rel: str, item_key: str) -> None:
        with self._dst_lock:
            if self._reserved_dst.get(dst_rel) == item_key:
                self._reserved_dst.pop(dst_rel, None)

    def _output_rel_for(self, item: MediaItem, out_ext: Optional[str]) -> str:
        if out_ext is None:
            return norm_rel(item.rel_path)
        p = PurePosixPath(norm_rel(item.rel_path))
        if p.suffix:
            new_name = p.name[: -len(p.suffix)] + out_ext
        else:
            new_name = p.name + out_ext
        return norm_rel(str(p.with_name(new_name)))

    # -- item processing ----------------------------------------------------
    def process_item(
        self,
        item: MediaItem,
        json_ref: Optional[JsonRef],
        meta: dict,
        prior: Optional[dict],
        json_bytes: Optional[bytes] = None,
    ) -> dict:
        assert self.state is not None
        prior_attempts = int(prior.get("attempts", 0)) if prior else 0
        tmp_dir = self.tmp_root / self.run_id / item.item_key[:16]
        if tmp_dir.exists():
            shutil.rmtree(tmp_dir, ignore_errors=True)
        tmp_dir.mkdir(parents=True, exist_ok=True)
        src_ext = PurePosixPath(item.rel_path).suffix.lower()
        is_video = src_ext in VIDEO_EXTS
        is_image = src_ext in IMAGE_EXTS
        action = "kept_original"
        out_ext: Optional[str] = None
        out_size = item.size
        had_error = False
        reserved_dst: Optional[str] = None
        tags_from_orig: Optional[Path] = None
        disk_need = max(item.size * 2 + 100 * 1024 * 1024, 256 * 1024 * 1024)
        disk_acquired = False
        image_max_bytes: Optional[int] = None
        if is_image and self.cfg.max_image_bytes > 0 and item.size > self.cfg.max_image_bytes:
            # Hard target for large images, while still requiring <=95% of source.
            image_max_bytes = min(self.cfg.max_image_bytes, int(item.size * MAX_OUTPUT_RATIO))
        # Only set when an already-done item is being reprocessed (e.g. image
        # larger than --max-image-bytes); used to remove the superseded output.
        old_dst_full = prior.get("dst_path") if (prior and prior.get("status") == "done") else None
        try:
            # Disk-space guard shared by all concurrent item workers: temp needs
            # source + output + headroom, and ZIP cache downloads reserve too.
            self.disk_guard.acquire(disk_need)
            disk_acquired = True

            orig = tmp_dir / ("source" + (src_ext or ".bin"))
            self.fetch_media_to(item, orig)

            # Google Photos Takeout sometimes labels plain JPEG files as .heic
            # (e.g. edited photos). Detect actual content so Pillow/exiftool use
            # the right container instead of failing "Not a valid HEIC".
            real_ext = src_ext
            if is_image:
                sniffed = sniff_image_ext(orig)
                if sniffed in (".jpg", ".png", ".webp", ".gif", ".avif", ".heic") and sniffed != src_ext:
                    real_ext = sniffed
                    new_orig = tmp_dir / ("source" + real_ext)
                    os.replace(orig, new_orig)
                    orig = new_orig
                    if not (src_ext in (".jpg", ".jpeg") and sniffed == ".jpg"):
                        self.rlog.info(
                            f"[sniff] {item.rel_path}: content is {real_ext[1:].upper()}, not {src_ext[1:].upper()}"
                        )

            # Optional compression attempt
            if is_video:
                try:
                    if not self.ffmpeg:
                        raise CompressionError("ffmpeg missing")
                    cand, cand_ext = compress_video(
                        orig, tmp_dir,
                        ffmpeg=self.ffmpeg,
                        codec=self.cfg.video_codec,
                        crf=self.cfg.video_crf,
                        preset=self.cfg.video_preset,
                        audio_bitrate=self.cfg.audio_bitrate,
                        timeout=self.cfg.video_timeout,
                        backend=self.cfg.video_backend,
                        vaapi_qp=self.cfg.vaapi_qp,
                        vaapi_device=self.cfg.vaapi_device,
                        docker_image=self.cfg.docker_image,
                        mount_dir=self.cfg.work_dir,
                        docker=find_tool("docker"),
                    )
                    cand_size = cand.stat().st_size
                    if cand_size <= MAX_OUTPUT_RATIO * item.size and cand_size < item.size:
                        final = cand
                        out_ext = cand_ext
                        action = "compressed"
                        out_size = cand_size
                    else:
                        action = "kept_original_oversize"
                        final = orig
                        out_ext = None
                        out_size = orig.stat().st_size
                        self.rlog.info(
                            f"[keep-original] video {item.rel_path}: compressed {cand_size} "
                            f"> 95% of {item.size} ({cand_size/item.size*100:.1f}%)"
                        )
                except CompressionError as e:
                    # Safety net: never lose the file; upload original with metadata and log.
                    self.rlog.error(
                        f"video compression failed, keeping original: {e}",
                        src=item.rel_path, stage="compress-fallback",
                    )
                    action = "kept_original_encode_error"
                    final = orig
                    out_ext = None
                    out_size = orig.stat().st_size
                    had_error = True
            elif is_image:
                try:
                    final_candidate = None
                    transposed = False
                    if real_ext not in PIL_COMPRESSIBLE and self.cfg.image_format != "avif":
                        raise CompressionError(f"unsupported image type {real_ext} (keeping original)")
                    cand, cand_ext, transposed = compress_image(
                        orig, tmp_dir,
                        fmt=self.cfg.image_format,
                        quality=self.cfg.image_quality,
                        avif_crf=self.cfg.avif_crf,
                        avifenc=self.avifenc,
                        cjpeg=self.cjpeg,
                        max_bytes=image_max_bytes,
                    )
                    final_candidate = (cand, cand_ext, transposed)
                    cand_size = cand.stat().st_size
                    if (
                        cand_size <= MAX_OUTPUT_RATIO * item.size
                        and cand_size < item.size
                        and (image_max_bytes is None or cand_size <= image_max_bytes)
                    ):
                        final, out_ext, transposed = final_candidate
                        action = "compressed"
                        out_size = cand_size
                        # Preserve all original metadata (EXIF/XMP/ICC/etc.) on the
                        # converted file in the same exiftool call as JSON metadata.
                        tags_from_orig = orig
                    else:
                        action = "kept_original_oversize"
                        final = orig
                        out_ext = None
                        out_size = orig.stat().st_size
                        transposed = False
                        target_note = (
                            f", target {human_bytes(image_max_bytes)}" if image_max_bytes is not None else ""
                        )
                        self.rlog.info(
                            f"[keep-original] image {item.rel_path}: compressed {cand_size} "
                            f"> 95% of {item.size} ({cand_size/item.size*100:.1f}%{target_note})"
                        )
                except CompressionError as e:
                    self.rlog.error(
                        f"image compression failed, keeping original: {e}",
                        src=item.rel_path, stage="compress-fallback",
                    )
                    action = "kept_original_encode_error"
                    final = orig
                    out_ext = None
                    out_size = orig.stat().st_size
                    transposed = False
                    had_error = True
            else:
                raise RuntimeError(f"unsupported media type: {item.rel_path}")

            # Embed metadata from Takeout JSON into the chosen output file.
            orient_normal = bool(is_image and action == "compressed" and locals().get("transposed"))

            def _handle_embed_failure(exc: Exception) -> None:
                nonlocal had_error
                if is_image:
                    self.rlog.warning(
                        f"[warn] metadata embed failed for {item.rel_path}: {exc}; "
                        "stripping corrupted metadata from output and retrying"
                    )
                    try:
                        strip_all_metadata(final)
                        embed_metadata(
                            final, meta, is_video=False, orientation_normal=orient_normal,
                            tags_from=None,
                        )
                        return
                    except Exception as e3:
                        exc = e3
                if action.startswith("kept_original"):
                    # File may not be valid media at all (e.g. Takeout placeholder/text);
                    # preserve the original bytes unchanged instead of failing forever.
                    self.rlog.warning(
                        f"[warn] metadata embed failed for original file {item.rel_path}: "
                        f"{safe_error_text(str(exc), 400)}; uploading original without metadata"
                    )
                    had_error = True
                    return
                raise exc

            try:
                embed_metadata(
                    final, meta, is_video=is_video, orientation_normal=orient_normal,
                    tags_from=tags_from_orig,
                )
            except Exception as e:
                # Some old Takeout JPEGs have malformed EXIF; copying all source
                # tags via exiftool fails. Fall back to embedding only the
                # Takeout date/GPS so the media is still preserved.
                if tags_from_orig is not None:
                    self.rlog.warning(
                        f"[warn] source tag copy failed for {item.rel_path}: {e}; "
                        "retrying with Takeout metadata only"
                    )
                    try:
                        embed_metadata(
                            final, meta, is_video=is_video, orientation_normal=orient_normal,
                            tags_from=None,
                        )
                    except Exception as e2:
                        _handle_embed_failure(e2)
                else:
                    _handle_embed_failure(e)

            # Update mtime from photoTakenTime.timestamp (or keep source mtime fallback).
            if meta.get("timestamp"):
                ts = float(meta["timestamp"])
                os.utime(final, (ts, ts))
            elif item.mtime:
                try:
                    os.utime(final, (float(item.mtime), float(item.mtime)))
                except OSError:
                    pass
            out_size = final.stat().st_size

            dst_rel = self._resolve_dst_collision(item, self._output_rel_for(item, out_ext))
            reserved_dst = dst_rel

            # Metadata is embedded above; by default original Takeout JSON sidecars
            # are NOT uploaded separately (saves space/clutter, ~110MB for archive).
            jtmp: Optional[Path] = None
            if self.cfg.upload_json_sidecars and json_ref is not None:
                jtmp = tmp_dir / "sidecar.json"
                if json_bytes is not None:
                    jtmp.write_bytes(json_bytes)
                    if json_ref.mtime:
                        try:
                            os.utime(jtmp, (json_ref.mtime, json_ref.mtime))
                        except OSError:
                            pass
                else:
                    self.fetch_json_to(json_ref, jtmp)

            json_dst: Optional[str] = None
            if self._upload_pool is not None:
                # Upload media (and optionally sidecar) on the persistent RC client.
                fut_media = self._upload_pool.submit(self.upload_file, final, dst_rel)
                fut_json = (
                    self._upload_pool.submit(self.upload_file, jtmp, norm_rel(json_ref.rel_path))
                    if (self.cfg.upload_json_sidecars and json_ref is not None and jtmp is not None) else None
                )
                dst_full = fut_media.result()
                if fut_json is not None:
                    json_dst = fut_json.result()
            else:
                dst_full = self.upload_file(final, dst_rel)
                if self.cfg.upload_json_sidecars and json_ref is not None and jtmp is not None:
                    json_dst = self.upload_file(jtmp, norm_rel(json_ref.rel_path))

            self.state.mark_done(
                item, dst_full, json_dst,
                action, out_size, self.run_id, prior_attempts,
                output_profile=self._image_profile() if is_image else None,
            )
            if old_dst_full and old_dst_full != dst_full:
                try:
                    self.delete_destination(old_dst_full)
                    self.rlog.info(
                        f"[reprocess] removed old larger destination {old_dst_full} "
                        f"(replaced by {dst_rel})"
                    )
                except Exception as e:
                    self.rlog.warning(
                        f"[warn] could not remove old destination {old_dst_full} after reprocess: {e}"
                    )
            with self._dst_lock:
                if self._reserved_dst.get(dst_rel) == item.item_key:
                    self._reserved_dst.pop(dst_rel, None)
            reserved_dst = None
            self.rlog.info(
                f"[done] {item.rel_path} -> {dst_rel} ({action}, {human_bytes(item.size)} -> "
                f"{human_bytes(out_size)}, json={'yes' if json_ref else 'no'})"
            )
            return {
                "ok": True, "action": action, "src": item.rel_path, "dst": dst_rel,
                "src_size": item.size, "out_size": out_size, "type": "video" if is_video else "image",
                "has_json": json_ref is not None, "had_error": had_error,
            }
        except Exception as e:
            err = f"{type(e).__name__}: {e}"
            self.rlog.error(err, src=item.rel_path, stage="process")
            self.state.mark_failed(item, err, self.run_id, prior_attempts)
            if reserved_dst:
                self._release_dst_reservation(reserved_dst, item.item_key)
            return {
                "ok": False, "action": "failed", "src": item.rel_path, "error": err,
                "src_size": item.size, "type": "video" if is_video else "image",
                "has_json": json_ref is not None,
            }
        finally:
            if self.cfg.keep_temp:
                self.rlog.info(f"[keep-temp] {tmp_dir}")
            else:
                shutil.rmtree(tmp_dir, ignore_errors=True)
            if disk_acquired:
                self.disk_guard.release(disk_need)

    # -- main run -----------------------------------------------------------
    def run(self) -> int:
        t0 = time.time()
        self.cfg.work_dir.mkdir(parents=True, exist_ok=True)
        if not self.cfg.dry_run:
            self.cfg.logs_dir.mkdir(parents=True, exist_ok=True)
        self.preflight()
        if is_remote(self.cfg.src) and self.rclone:
            try:
                src_remote, src_path = _split_remote_path(self.cfg.src)
                if self.cfg.src.rstrip("/").lower().endswith(".zip"):
                    parent = PurePosixPath(src_path).parent.as_posix()
                    serve_root = f"{src_remote}:{'' if parent in ('', '.') else parent}"
                else:
                    serve_root = self.cfg.src.rstrip("/")
                self.http_reader = HttpRangeReader(self.rclone, serve_root, logger=self.log)
                self.rlog.info("[runtime] local read-only HTTP range reader started")
            except Exception as e:
                self.http_reader = None
                self.rlog.warning(f"[runtime] HTTP range reader unavailable ({e}); using slower rclone cat reads")
        indexer = SourceIndexer(
            self.cfg.src, self.cfg.work_dir,
            workers=self.cfg.workers,
            save_cache=not self.cfg.dry_run,
            logger=self.log,
            http_reader=self.http_reader,
        )
        idx = indexer.build()
        matcher = JsonMatcher(idx.json_refs)
        media = idx.media
        if self.cfg.limit is not None:
            media = media[: self.cfg.limit]

        summary: dict[str, Any] = {
            "run_id": self.run_id,
            "dry_run": self.cfg.dry_run,
            "src": self.cfg.src,
            "dst": self.cfg.dst,
            "limit": self.cfg.limit,
            "media_total": len(idx.media),
            "selected": len(media),
            "zip_count": idx.zip_count,
            "json_count": matcher.count(),
            "processed": 0,
            "skipped_done": 0,
            "duplicates_skipped": 0,
            "failed": 0,
            "compressed": 0,
            "kept_original": 0,
            "missing_json": 0,
            "errors": 0,
            "bytes_in": 0,
            "bytes_out": 0,
            "bytes_saved": 0,
            "saving_pct": 0.0,
            "by_type": {},
            "failures": [],
            "status": "running",
        }

        if self.cfg.dry_run:
            self.rlog.info(f"[dry-run] would process up to {len(media)}/{len(idx.media)} media items")
            for i, item in enumerate(media, 1):
                try:
                    jref, reason, obj = matcher.find(item.rel_path)
                    meta = extract_takeout_meta(obj if obj is not None else None, self.cfg.timezone_mode)
                    if obj is None and jref is not None:
                        meta = extract_takeout_meta(matcher.read_json(jref), self.cfg.timezone_mode)
                    typ = "video" if item.is_video else "image"
                    if typ == "video":
                        planned = self._output_rel_for(item, ".mp4")
                        if self.cfg.video_backend == "docker-vaapi":
                            profile = f"docker-vaapi hevc_vaapi QP{self.cfg.vaapi_qp}, AAC {self.cfg.audio_bitrate}, faststart"
                        else:
                            profile = f"{self.cfg.video_codec} CRF{self.cfg.video_crf} preset {self.cfg.video_preset}, AAC {self.cfg.audio_bitrate}, faststart"
                    else:
                        planned_ext = ".jpg" if self.cfg.image_format in ("jpg", "jpeg", "mozjpeg") else f".{self.cfg.image_format}"
                        planned = self._output_rel_for(item, planned_ext)
                        profile = f"{self.cfg.image_format} q{self.cfg.image_quality}" + (f" crf{self.cfg.avif_crf}" if self.cfg.image_format == "avif" else "")
                    meta_bits = []
                    if meta.get("datetime"):
                        meta_bits.append(f"DateTimeOriginal={meta['datetime']}")
                    if meta.get("lat") is not None:
                        meta_bits.append(f"GPS={meta['lat']:.6f},{meta['lon']:.6f}")
                    meta_s = ", ".join(meta_bits) if meta_bits else "no JSON metadata"
                    json_s = jref.rel_path if jref else "NO JSON"
                    self.rlog.info(
                        f"[dry-run {i}/{len(media)}] {typ} WOULD compress {item.rel_path} "
                        f"({human_bytes(item.size)}) -> {planned} using {profile}; "
                        f"apply <=95% safety rule; json={json_s} ({reason}); {meta_s}; "
                        f"WOULD upload to {remote_join(self.cfg.dst, norm_rel(planned)) if is_remote(self.cfg.dst) else str(Path(self.cfg.dst)/planned)}"
                    )
                    summary["processed"] += 1
                    summary["bytes_in"] += item.size
                    if jref is None:
                        summary["missing_json"] += 1
                    d = summary["by_type"].setdefault(typ, {"processed": 0, "compressed": 0, "kept_original": 0, "failed": 0, "bytes_in": 0, "bytes_out": 0})
                    d["processed"] += 1
                    d["bytes_in"] += item.size
                except Exception as e:
                    summary["failed"] += 1
                    summary["errors"] += 1
                    self.rlog.error(f"{type(e).__name__}: {e}", src=item.rel_path, stage="dry-run")
                    summary["failures"].append({"src": item.rel_path, "error": str(e)})
            summary["status"] = "dry-run-ok" if summary["failed"] == 0 else "dry-run-with-errors"
            summary["elapsed_sec"] = time.time() - t0
            notify_summary(summary, self.cfg.logs_dir, dry_run=True, webhook=self.cfg.notify_webhook, logger=self.log)
            return 0 if summary["failed"] == 0 else 1

        assert self.state is not None
        vprof = (
            f"docker-vaapi/qp{self.cfg.vaapi_qp}"
            if self.cfg.video_backend == "docker-vaapi"
            else f"{self.cfg.video_codec}/crf{self.cfg.video_crf}/{self.cfg.video_preset}"
        )
        self.rlog.info(f"[run] state={self.cfg.state_path} profiles: video={vprof}; image={self.cfg.image_format}/q{self.cfg.image_quality}")
        self.rlog.info(f"[run] processing {len(media)}/{len(idx.media)} media items (limit={self.cfg.limit})")
        self.rlog.info(
            f"[run] optimized IO: item_workers={self.cfg.process_workers}, "
            f"json_workers={self.cfg.json_workers}, upload_workers={self.cfg.upload_workers}, "
            f"zip_cache={'on' if self.cfg.zip_cache_enabled else 'off'} (min_items={self.cfg.zip_cache_min_items})"
        )

        if is_remote(self.cfg.dst):
            if self.rclone:
                try:
                    self.rcd = RcloneRcdClient(self.rclone, logger=self.log)
                    self.rlog.info("[runtime] persistent rclone RC uploader started")
                except Exception as e:
                    self.rcd = None
                    self.rlog.warning(f"[runtime] rclone RC unavailable ({e}); using slower rclone copyto uploads")
            self._upload_pool = ThreadPoolExecutor(
                max_workers=max(1, self.cfg.upload_workers), thread_name_prefix="upload",
            )

        # Content dedupe: identical ZIP entries (same uncompressed size + CRC32)
        # are processed once (canonical = first in deterministic sorted order);
        # other paths are recorded as duplicate_skipped and not uploaded.
        dup_map: dict[str, MediaItem] = {}
        if self.cfg.dedupe:
            first_by_content: dict[tuple[Any, ...], MediaItem] = {}

            def content_key(it: MediaItem) -> Optional[tuple[Any, ...]]:
                if it.crc is not None:
                    return ("crc", it.size, int(it.crc))
                # Local/loose files (not from ZIP central directory) get a SHA-256 key.
                if it.local_path:
                    try:
                        h = hashlib.sha256()
                        with open(it.local_path, "rb") as fh:
                            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                                h.update(chunk)
                        return ("sha256", it.size, h.hexdigest())
                    except OSError:
                        return None
                return None

            by_content: dict[tuple[Any, ...], list[MediaItem]] = {}
            for item in media:
                ckey = content_key(item)
                if ckey is None:
                    continue
                by_content.setdefault(ckey, []).append(item)
            for group_items in by_content.values():
                if len(group_items) < 2:
                    continue
                # Prefer an already-uploaded item as canonical so we never
                # duplicate/delete work done by earlier runs.
                canon: Optional[MediaItem] = None
                for it in group_items:
                    st = self.state.get(it.item_key)
                    if st and st.get("status") == "done":
                        canon = it
                        break
                if canon is None:
                    canon = group_items[0]
                for it in group_items:
                    if it.item_key != canon.item_key:
                        dup_map[it.item_key] = canon

        # Collect pending items; skip already-done items before ordering work.
        pending_raw: list[tuple[MediaItem, Optional[dict]]] = []
        duplicate_items: list[tuple[MediaItem, MediaItem]] = []
        for n, item in enumerate(media, 1):
            prior = self.state.get(item.item_key)
            canon = dup_map.get(item.item_key)
            if canon is not None:
                duplicate_items.append((item, canon))
                continue
            if prior and prior.get("status") == "done":
                if (
                    item.is_image
                    and PurePosixPath(item.rel_path).suffix.lower() in PIL_COMPRESSIBLE
                    and (
                        prior.get("output_profile") != self._image_profile()
                        or (
                            self.cfg.max_image_bytes > 0
                            and int(prior.get("out_size") or 0) > self.cfg.max_image_bytes
                        )
                    )
                ):
                    reason = (
                        f"profile {prior.get('output_profile') or 'old'} -> {self._image_profile()}"
                        if prior.get("output_profile") != self._image_profile()
                        else f"over {human_bytes(self.cfg.max_image_bytes)}"
                    )
                    self.rlog.info(
                        f"[reprocess {n}/{len(media)}] image ({reason}): "
                        f"{item.rel_path} ({human_bytes(prior.get('out_size'))})"
                    )
                    pending_raw.append((item, prior))
                    continue
                summary["skipped_done"] += 1
                self.rlog.info(f"[skip {n}/{len(media)}] already done: {item.rel_path} -> {prior.get('dst_path')}")
                continue
            pending_raw.append((item, prior))

        # Group by source ZIP so each remote ZIP part is fetched once and reused
        # locally for all media entries inside it. JSON sidecars are prefetched
        # concurrently because Takeout stores them in unrelated ZIP parts.
        grouped: dict[str, dict[str, Any]] = {}
        for item, prior in pending_raw:
            arch = item.archive
            if isinstance(arch, RemoteZip):
                key = "zip:" + arch.identity
            elif isinstance(arch, LocalZip):
                key = "localzip:" + arch.identity
            else:
                key = "loose"
            g = grouped.get(key)
            if g is None:
                g = {"archive": arch, "items": []}
                grouped[key] = g
            g["items"].append((item, prior))
        group_list = sorted(
            grouped.values(),
            key=lambda g: (-len(g["items"]), g["items"][0][0].rel_path.casefold()),
        )
        pending: list[tuple[MediaItem, Optional[dict]]] = []
        run_groups: list[dict[str, Any]] = []
        for g in group_list:
            start = len(pending)
            pending.extend(g["items"])
            run_groups.append({"archive": g["archive"], "start": start, "end": len(pending)})

        zip_root = self.cfg.work_dir / "zipcache" / self.run_id
        shutil.rmtree(self.cfg.work_dir / "zipcache", ignore_errors=True)
        zip_root.mkdir(parents=True, exist_ok=True)
        self._zip_manager = ZipCacheManager(
            zip_root, self.rclone or "rclone", self.log,
            min_items=self.cfg.zip_cache_min_items, enabled=self.cfg.zip_cache_enabled,
            disk_guard=self.disk_guard,
        )
        json_pool = ThreadPoolExecutor(max_workers=max(1, self.cfg.json_workers), thread_name_prefix="json")
        item_pool = ThreadPoolExecutor(max_workers=max(1, self.cfg.process_workers), thread_name_prefix="item")
        json_futs: list[Optional[Future]] = [None] * len(pending)
        json_submitted = 0
        json_window = max(256, self.cfg.json_workers * 64)

        def resolve_item_json(item: MediaItem) -> tuple[Optional[JsonRef], str, dict, Optional[bytes], Optional[str]]:
            try:
                jref, reason, obj = matcher.find(item.rel_path)
                raw: Optional[bytes] = None
                if jref is not None:
                    if obj is None:
                        try:
                            obj, raw = matcher.read_json_pair(jref)
                        except Exception as e:
                            return (
                                None, reason, extract_takeout_meta(None, self.cfg.timezone_mode), None,
                                f"[warn] could not read matched JSON {jref.rel_path} for {item.rel_path}: {e}",
                            )
                    else:
                        raw = matcher.cached_bytes(jref)
                meta = extract_takeout_meta(obj, self.cfg.timezone_mode)
                return jref, reason, meta, raw, None
            except Exception as e:
                return (
                    None, "match error", extract_takeout_meta(None, self.cfg.timezone_mode), None,
                    f"[warn] JSON matching failed for {item.rel_path}: {e}",
                )

        def ensure_json_submitted(upto: int) -> None:
            nonlocal json_submitted
            target = min(len(pending), upto)
            while json_submitted < target:
                i = json_submitted
                item_i = pending[i][0]
                json_futs[i] = json_pool.submit(resolve_item_json, item_i)
                json_submitted += 1

        def account_result(item_i: MediaItem, res: dict) -> None:
            summary["processed"] += 1
            if res.get("missing_json"):
                summary["missing_json"] += 1
            typ = res.get("type", "unknown")
            d = summary["by_type"].setdefault(
                typ, {"processed": 0, "compressed": 0, "kept_original": 0, "failed": 0,
                      "bytes_in": 0, "bytes_out": 0},
            )
            d["processed"] += 1
            if res.get("ok"):
                out_size = int(res.get("out_size") or 0)
                summary["bytes_in"] += item_i.size
                summary["bytes_out"] += out_size
                d["bytes_in"] += item_i.size
                d["bytes_out"] += out_size
                if res["action"] == "compressed":
                    summary["compressed"] += 1
                    d["compressed"] += 1
                else:
                    summary["kept_original"] += 1
                    d["kept_original"] += 1
                if res.get("had_error"):
                    summary["errors"] += 1
            else:
                summary["failed"] += 1
                summary["errors"] += 1
                d["failed"] += 1
                summary["failures"].append({"src": res["src"], "error": res.get("error", "")})

        def process_one(idx: int, item: MediaItem, prior: Optional[dict]) -> tuple[MediaItem, dict]:
            fut = json_futs[idx]
            assert fut is not None
            jref, reason, meta, raw, warn = fut.result()
            if warn:
                self.rlog.warning(warn)
            if jref is None:
                self.rlog.warning(
                    f"[warn] no Takeout JSON matched for {item.rel_path} ({reason}); processing without JSON metadata"
                )
            self.rlog.info(
                f"[item {idx + 1}/{len(pending)}] {item.rel_path} ({human_bytes(item.size)}) "
                f"json={jref.rel_path if jref else 'none'}"
            )
            res = self.process_item(item, jref, meta, prior, json_bytes=raw)
            res["missing_json"] = jref is None
            return item, res

        try:
            # Keep JSON sidecar prefetch busy from the very start (including while
            # the first ZIP part is being downloaded).
            if run_groups:
                ensure_json_submitted(run_groups[0]["end"] + json_window)

            next_gi = 0
            active_item_futs: dict[Future, tuple[int, int, MediaItem, Optional[dict]]] = {}
            group_states: dict[int, dict[str, Any]] = {}
            active_zip_slots = 0

            def finish_group(gi: int) -> None:
                nonlocal active_zip_slots
                gs = group_states.pop(gi, None)
                if gs is None:
                    return
                arch = gs.get("archive")
                if gs.get("zip_slot") and isinstance(arch, RemoteZip) and self._zip_manager is not None:
                    self._zip_manager.release(arch)
                    active_zip_slots -= 1

            def submit_group(gi: int, grp: dict[str, Any], zip_slot: bool, zfut: Optional[Future] = None) -> None:
                ensure_json_submitted(grp["end"] + json_window)
                count = grp["end"] - grp["start"]
                group_states[gi] = {
                    "archive": grp["archive"], "remaining": count, "zip_slot": zip_slot,
                    "zip_future": zfut, "submitted": True,
                }
                for idx in range(grp["start"], grp["end"]):
                    item_i, prior_i = pending[idx]
                    fut = item_pool.submit(process_one, idx, item_i, prior_i)
                    active_item_futs[fut] = (gi, idx, item_i, prior_i)

            while next_gi < len(run_groups) or active_item_futs:
                progressed = True
                while progressed and next_gi < len(run_groups):
                    progressed = False
                    grp = run_groups[next_gi]
                    arch = grp["archive"]
                    count = grp["end"] - grp["start"]
                    will_cache = (
                        isinstance(arch, RemoteZip) and self._zip_manager is not None
                        and self.cfg.zip_cache_enabled and count >= self.cfg.zip_cache_min_items
                    )
                    if not will_cache:
                        submit_group(next_gi, grp, zip_slot=False)
                        next_gi += 1
                        progressed = True
                        continue
                    gs = group_states.get(next_gi)
                    if gs is None:
                        max_zip_slots = 2
                        # Under tight local disk, avoid prefetching a second 2GB ZIP
                        # while the current one is cached; keep room for item temp files.
                        try:
                            if shutil.disk_usage(self.cfg.work_dir).free < 12 * 1024**3:
                                max_zip_slots = 1
                        except OSError:
                            pass
                        if active_zip_slots >= max_zip_slots:
                            break
                        zfut = self._zip_manager.start(arch, count)
                        if zfut is None:
                            submit_group(next_gi, grp, zip_slot=False)
                            next_gi += 1
                            progressed = True
                            continue
                        active_zip_slots += 1
                        group_states[next_gi] = {
                            "archive": arch, "remaining": count, "zip_slot": True,
                            "zip_future": zfut, "submitted": False,
                        }
                        break
                    zfut = gs.get("zip_future")
                    if zfut is not None and not zfut.done():
                        break
                    if zfut is not None:
                        try:
                            zfut.result()
                        except Exception as e:
                            self.rlog.warning(
                                f"[zip-cache] download failed for {PurePosixPath(arch.remote).name} "
                                f"({e}); using ranged reads"
                            )
                    submit_group(next_gi, grp, zip_slot=bool(gs.get("zip_slot")), zfut=zfut)
                    next_gi += 1
                    progressed = True

                done: set[Future] = set()
                if active_item_futs:
                    done, _ = wait(
                        list(active_item_futs.keys()), timeout=0.2, return_when=FIRST_COMPLETED,
                    )
                else:
                    if next_gi < len(run_groups):
                        gs = group_states.get(next_gi)
                        zf = gs.get("zip_future") if gs else None
                        if zf is not None and not zf.done():
                            wait([zf], timeout=0.2)
                        else:
                            time.sleep(0.05)
                    else:
                        break

                for fut in done:
                    gi, idx, item_i, prior_i = active_item_futs.pop(fut)
                    json_futs[idx] = None
                    try:
                        item_res, res = fut.result()
                    except Exception as e:
                        err = f"{type(e).__name__}: {e}"
                        self.rlog.error(err, src=item_i.rel_path, stage="process")
                        self.state.mark_failed(item_i, err, self.run_id, int(prior_i.get("attempts", 0)) if prior_i else 0)
                        res = {
                            "ok": False, "action": "failed", "src": item_i.rel_path, "error": err,
                            "src_size": item_i.size, "type": "video" if item_i.is_video else "image",
                            "has_json": False, "missing_json": False,
                        }
                    account_result(item_i, res)
                    gs = group_states.get(gi)
                    if gs is not None:
                        gs["remaining"] -= 1
                        if gs["remaining"] <= 0:
                            finish_group(gi)

            # Resolve duplicates: mark them skipped if the canonical copy is done;
            # if the canonical failed, promote the first duplicate as fallback.
            if duplicate_items:
                dup_groups: dict[str, list[tuple[MediaItem, MediaItem]]] = {}
                for d_item, canon in duplicate_items:
                    dup_groups.setdefault(canon.item_key, []).append((d_item, canon))
                for ckey, pairs in dup_groups.items():
                    canon = pairs[0][1]
                    cstate = self.state.get(canon.item_key)
                    primary: Optional[MediaItem] = None
                    if cstate and cstate.get("status") == "done":
                        primary = canon
                    else:
                        for d_item, _ in pairs:
                            dstate = self.state.get(d_item.item_key)
                            if dstate and dstate.get("status") == "done":
                                primary = d_item
                                break
                        if primary is None:
                            for d_item, _ in pairs:
                                dprev = self.state.get(d_item.item_key)
                                jref, reason, meta, raw, warn = resolve_item_json(d_item)
                                if warn:
                                    self.rlog.warning(warn)
                                if jref is None:
                                    self.rlog.warning(
                                        f"[warn] no Takeout JSON matched for {d_item.rel_path} ({reason}); "
                                        "processing without JSON metadata"
                                    )
                                self.rlog.info(
                                    f"[dup-fallback] {d_item.rel_path} ({human_bytes(d_item.size)}) "
                                    f"json={jref.rel_path if jref else 'none'}"
                                )
                                res = self.process_item(d_item, jref, meta, dprev, json_bytes=raw)
                                res["missing_json"] = jref is None
                                account_result(d_item, res)
                                if res.get("ok"):
                                    primary = d_item
                                    break
                    if primary is not None:
                        for d_item, _ in pairs:
                            if d_item.item_key == primary.item_key:
                                continue
                            dprev = self.state.get(d_item.item_key)
                            self.state.mark_duplicate(
                                d_item, primary.rel_path, self.run_id,
                                int(dprev.get("attempts", 0)) if dprev else 0,
                            )
                            summary["duplicates_skipped"] += 1
                        if summary["duplicates_skipped"] <= 5 or len(pairs) > 1:
                            self.rlog.info(
                                f"[dup] {len(pairs)} identical copy(ies) skipped; keeping {primary.rel_path}"
                            )
                    else:
                        self.rlog.warning(
                            f"[dup][warn] canonical and duplicates all failed for {canon.rel_path}; will retry next run"
                        )
        finally:
            item_pool.shutdown(wait=True, cancel_futures=True)
            json_pool.shutdown(wait=False, cancel_futures=True)
            if self._upload_pool is not None:
                self._upload_pool.shutdown(wait=True)
                self._upload_pool = None
            if self._zip_manager is not None:
                self._zip_manager.close()
                self._zip_manager = None

        summary["bytes_saved"] = max(0, summary["bytes_in"] - summary["bytes_out"])
        summary["saving_pct"] = (summary["bytes_saved"] / summary["bytes_in"] * 100.0) if summary["bytes_in"] else 0.0
        summary["elapsed_sec"] = time.time() - t0
        summary["status"] = "ok" if summary["failed"] == 0 else "completed-with-errors"
        summary["state_stats"] = self.state.stats()
        notify_summary(summary, self.cfg.logs_dir, dry_run=False, webhook=self.cfg.notify_webhook, logger=self.log)
        return 0 if summary["failed"] == 0 else 1

    def close(self) -> None:
        if self._upload_pool is not None:
            self._upload_pool.shutdown(wait=False, cancel_futures=True)
            self._upload_pool = None
        if self._zip_manager is not None:
            self._zip_manager.close()
            self._zip_manager = None
        if self.rcd is not None:
            self.rcd.stop()
            self.rcd = None
        if self.http_reader is not None:
            self.http_reader.stop()
            self.http_reader = None
        if self.state is not None:
            self.state.close()
            self.state = None


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Compress Google Takeout media with metadata preservation and upload via rclone.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--src", required=True, help="Source rclone remote/path (e.g. gdrive:Takeout) or local directory/zip")
    p.add_argument("--dst", required=True, help="Destination rclone remote/path (e.g. onedrive:Media_Archive) or local directory")
    p.add_argument("--dry-run", action="store_true", help="Show what would be done without changing/uploading anything")
    p.add_argument("--limit", type=int, default=None, help="Process at most N media files (for testing)")
    p.add_argument("--video-backend", default="cpu", choices=["cpu", "docker-vaapi"],
                   help="cpu = libx265/libx264 via local ffmpeg; docker-vaapi = Intel Quick Sync HEVC via Docker")
    p.add_argument("--video-codec", default="libx265", choices=["libx265", "libx264"])
    p.add_argument("--video-crf", type=int, default=23)
    p.add_argument("--video-preset", default="medium")
    p.add_argument("--vaapi-qp", type=int, default=30,
                   help="hevc_vaapi CQP value (lower = better quality/larger; 30~x265 CRF26, 32=smaller)")
    p.add_argument("--vaapi-device", default="/dev/dri/renderD128")
    p.add_argument("--docker-image", default="takeout-vaapi-ffmpeg:latest")
    p.add_argument("--audio-bitrate", default="128k")
    p.add_argument("--image-format", default="webp", choices=["webp", "jpg", "jpeg", "mozjpeg", "avif"])
    p.add_argument("--image-quality", type=int, default=75)
    p.add_argument("--max-image-bytes", type=int, default=int(1.5 * 1024 * 1024),
                   help="Target maximum output size for images in bytes (default 1.5 MiB; 0 disables). "
                        "Images larger than this are re-encoded/resized until they fit.")
    p.add_argument("--avif-crf", type=int, default=30)
    p.add_argument("--timestamp-timezone", choices=["utc", "local"], default="utc",
                   help="Timezone used when formatting photoTakenTime.timestamp for EXIF (mtime is always epoch)")
    p.add_argument("--state", default=str(DEFAULT_WORK / "state.sqlite"))
    p.add_argument("--work-dir", default=str(DEFAULT_WORK))
    p.add_argument("--log-dir", default=None, help="Defaults to <work-dir>/logs")
    p.add_argument("--workers", type=int, default=8, help="Parallelism for ZIP central-directory indexing")
    p.add_argument("--process-workers", type=int, default=4, help="Concurrent media items being fetched/compressed/embedded")
    p.add_argument("--json-workers", type=int, default=16, help="Parallel JSON sidecar prefetch workers")
    p.add_argument("--upload-workers", type=int, default=16, help="Parallel upload workers on the persistent rclone RC client")
    p.add_argument("--no-zip-cache", action="store_true", help="Do not download whole remote ZIP parts locally; use HTTP ranged reads")
    p.add_argument("--zip-cache-min-items", type=int, default=3, help="Download a remote ZIP part locally only if it contains at least this many pending media items")
    p.add_argument("--upload-json-sidecars", action="store_true", help="Also upload original Takeout JSON sidecars to destination (default: metadata embedded only, no JSON upload)")
    p.add_argument("--no-dedupe", action="store_true", help="Disable content deduplication (keep every identical ZIP entry separately); dedupe is on by default")
    p.add_argument("--keep-temp", action="store_true", help="Keep per-item temp directories for debugging")
    p.add_argument("--notify-webhook", default=None,
                   help="Webhook URL for run summary (or env PIPELINE_WEBHOOK_URL)")
    p.add_argument("--video-timeout", type=float, default=None, help="Optional ffmpeg timeout in seconds")
    p.add_argument("--allow-missing-tools", action="store_true")
    return p


def main(argv: Optional[list[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.limit is not None and args.limit < 1:
        print("--limit must be >= 1", file=sys.stderr)
        return 2
    work_dir = Path(args.work_dir).expanduser()
    cfg = Config(
        src=args.src,
        dst=args.dst,
        dry_run=args.dry_run,
        limit=args.limit,
        video_backend=args.video_backend,
        video_codec=args.video_codec,
        video_crf=args.video_crf,
        video_preset=args.video_preset,
        vaapi_qp=args.vaapi_qp,
        vaapi_device=args.vaapi_device,
        docker_image=args.docker_image,
        audio_bitrate=args.audio_bitrate,
        image_format=args.image_format,
        image_quality=args.image_quality,
        max_image_bytes=max(0, args.max_image_bytes),
        avif_crf=args.avif_crf,
        timezone_mode=args.timestamp_timezone,
        state_path=Path(args.state).expanduser(),
        work_dir=work_dir,
        logs_dir=Path(args.log_dir).expanduser() if args.log_dir else work_dir / "logs",
        workers=max(1, args.workers),
        process_workers=max(1, args.process_workers),
        json_workers=max(1, args.json_workers),
        upload_workers=max(1, args.upload_workers),
        zip_cache_enabled=not args.no_zip_cache,
        zip_cache_min_items=max(1, args.zip_cache_min_items),
        upload_json_sidecars=args.upload_json_sidecars,
        dedupe=not args.no_dedupe,
        keep_temp=args.keep_temp,
        notify_webhook=args.notify_webhook,
        video_timeout=args.video_timeout,
        allow_missing_tools=args.allow_missing_tools,
    )
    pipeline = Pipeline(cfg)
    try:
        return pipeline.run()
    except KeyboardInterrupt:
        pipeline.rlog.warning("[interrupted] stopped by user; state already committed per item")
        return 130
    except Exception as e:
        pipeline.rlog.error(f"{type(e).__name__}: {e}", stage="fatal")
        return 1
    finally:
        pipeline.close()


if __name__ == "__main__":
    sys.exit(main())
