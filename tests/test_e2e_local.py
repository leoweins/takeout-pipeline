#!/usr/bin/env python3
"""Local end-to-end tests for takeout_pipeline.py (no Google Drive / OneDrive calls)."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import takeout_pipeline as tp

TOOLS_BIN = ROOT / "tools" / "bin"
TOOLS_LIB = ROOT / "tools" / "local" / "usr" / "lib" / "x86_64-linux-gnu"


def have_pil() -> bool:
    return importlib.util.find_spec("PIL") is not None


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def exif(path: Path, *tags: str) -> dict:
    cmd = [str(TOOLS_BIN / "exiftool"), "-j", "-G1", "-m", *[f"-{t}" for t in tags], str(path)]
    p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env())
    if p.returncode != 0:
        raise RuntimeError(p.stderr)
    arr = json.loads(p.stdout)
    return arr[0] if arr else {}


def make_meta(title: str, ts: int, lat: float, lon: float) -> dict:
    return {
        "title": title,
        "photoTakenTime": {"timestamp": str(ts)},
        "geoData": {"latitude": lat, "longitude": lon},
        "geoDataExif": {"latitude": lat, "longitude": lon},
    }


@unittest.skipUnless(have_pil() and (TOOLS_BIN / "ffmpeg").exists() and (TOOLS_BIN / "exiftool").exists(),
                     "PIL/ffmpeg/exiftool required for e2e test")
class LocalEndToEndTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="tp_e2e_"))
        cls.src = cls.tmp / "src"
        cls.dst = cls.tmp / "dst"
        cls.work = cls.tmp / "work"
        cls.src.mkdir()
        cls.dst.mkdir()
        cls.work.mkdir()
        from PIL import Image, ImageDraw

        # 1) Normal photo with Hebrew/special chars in folder + JSON
        hebrew_dir = cls.src / "תמונות משנת 2022"
        hebrew_dir.mkdir()
        img_path = hebrew_dir / "תמונה (1) & מיוחד #2.jpg"
        im = Image.new("RGB", (1200, 900))
        px = im.load()
        for y in range(900):
            for x in range(1200):
                px[x, y] = ((x * 3 + y) % 256, (x + y * 2) % 256, (x * y) % 256)
        draw = ImageDraw.Draw(im)
        draw.rectangle((100, 100, 600, 500), fill=(200, 80, 40))
        im.save(img_path, "JPEG", quality=96)
        ts1 = 1677779968
        (hebrew_dir / (img_path.name + ".supplemental-metadata.json")).write_text(
            json.dumps(make_meta(img_path.name, ts1, -33.8688, 151.2093), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

        # 2) Photo where WebP q85 is >=95% of source -> must keep original,
        #    still embed metadata and set mtime.
        keep_path = cls.src / "small_keep.jpg"
        real_sample = ROOT / "work" / "sample" / "IMG_20220215_105704.jpg"
        if real_sample.exists():
            shutil.copyfile(real_sample, keep_path)
        else:
            # Fallback fixture: small noisy JPEG that WebP q85 cannot shrink below 95%.
            import random
            random.seed(3)
            small = Image.new("RGB", (64, 64))
            small.putdata([(random.randrange(256), random.randrange(256), random.randrange(256))
                           for _ in range(64 * 64)])
            small.save(keep_path, "JPEG", quality=30)
        ts2 = 1644915424
        (cls.src / "small_keep.jpg.json").write_text(
            json.dumps(make_meta("small_keep.jpg", ts2, 32.0467987, 34.808567)), encoding="utf-8"
        )

        # 3) Corrupt image (error + fallback to original), pipeline must continue
        (cls.src / "corrupt.jpg").write_bytes(b"not a real jpeg at all " * 100)

        # 4) Tiny synthetic video with sidecar JSON
        vid_path = cls.src / "clip.mp4"
        cmd = [
            str(TOOLS_BIN / "ffmpeg"), "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=size=320x240:rate=15:duration=2",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2",
            "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "1200k", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(vid_path),
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env())
        if p.returncode != 0:
            raise RuntimeError(p.stderr)
        ts3 = 1700000000
        (cls.src / "clip.mp4.supplemental-metadata.json").write_text(
            json.dumps(make_meta("clip.mp4", ts3, 48.8566, 2.3522)), encoding="utf-8"
        )

        cls.src_hashes_before = {
            str(p.relative_to(cls.src)): sha256(p) for p in cls.src.rglob("*") if p.is_file()
        }

    @classmethod
    def tearDownClass(cls):
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def run_pipeline(self, *extra: str) -> subprocess.CompletedProcess:
        cmd = [
            sys.executable, str(ROOT / "takeout_pipeline.py"),
            "--src", str(self.src), "--dst", str(self.dst),
            "--work-dir", str(self.work),
            "--state", str(self.work / "state.sqlite"),
            "--log-dir", str(self.work / "logs"),
            "--image-format", "webp", "--image-quality", "85",
            "--video-codec", "libx265", "--video-crf", "26", "--video-preset", "ultrafast",
            *extra,
        ]
        return subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=600)

    def test_end_to_end_and_idempotency(self):
        p = self.run_pipeline()
        self.assertEqual(p.returncode, 0, p.stdout + "\n" + p.stderr)
        self.assertIn("TAKEOUT PIPELINE SUMMARY", p.stdout)

        # 1) Hebrew special file compressed to webp with metadata + mtime; JSON sidecar is not uploaded by default
        out_webp = self.dst / "תמונות משנת 2022" / "תמונה (1) & מיוחד #2.webp"
        self.assertTrue(out_webp.exists(), list(self.dst.rglob("*")))
        self.assertLessEqual(out_webp.stat().st_size, 0.95 * (self.src / "תמונות משנת 2022" / "תמונה (1) & מיוחד #2.jpg").stat().st_size)
        info = exif(out_webp, "DateTimeOriginal", "GPSLatitude", "GPSLongitude")
        self.assertEqual(info.get("ExifIFD:DateTimeOriginal"), "2023:03:02 17:59:28")
        lat = tp._parse_deg(info.get("Composite:GPSLatitude"))
        lon = tp._parse_deg(info.get("Composite:GPSLongitude"))
        self.assertAlmostEqual(lat, -33.8688, places=3)
        self.assertAlmostEqual(lon, 151.2093, places=3)
        self.assertEqual(int(out_webp.stat().st_mtime), 1677779968)
        json_out = self.dst / "תמונות משנת 2022" / ("תמונה (1) & מיוחד #2.jpg.supplemental-metadata.json")
        self.assertFalse(json_out.exists(), "JSON sidecars should not be uploaded by default")
        self.assertEqual(list(self.dst.rglob("*.json")), [])

        # 2) Safety rule: keep original when WebP > 95%, still embed metadata and set mtime
        kept = self.dst / "small_keep.jpg"
        self.assertTrue(kept.exists(), "original should be kept, not replaced")
        self.assertFalse((self.dst / "small_keep.webp").exists())
        info2 = exif(kept, "DateTimeOriginal", "GPSLatitude", "GPSLongitude")
        self.assertEqual(info2.get("ExifIFD:DateTimeOriginal"), "2022:02:15 08:57:04")
        self.assertAlmostEqual(tp._parse_deg(info2.get("Composite:GPSLatitude")), 32.0467987, places=3)
        self.assertAlmostEqual(tp._parse_deg(info2.get("Composite:GPSLongitude")), 34.808567, places=3)
        self.assertEqual(int(kept.stat().st_mtime), 1644915424)

        # 3) Corrupt image fell back to original, error was logged, run continued
        self.assertTrue((self.dst / "corrupt.jpg").exists())
        errors_log = (self.work / "logs" / "errors.log").read_text(encoding="utf-8")
        self.assertIn("corrupt.jpg", errors_log)
        self.assertIn("compress-fallback", errors_log)

        # 4) Video compressed, metadata embedded, mtime set
        video_out = self.dst / "clip.mp4"
        self.assertTrue(video_out.exists())
        src_video = self.src / "clip.mp4"
        self.assertLessEqual(video_out.stat().st_size, 0.95 * src_video.stat().st_size)
        probe = subprocess.run(
            [str(TOOLS_BIN / "ffprobe"), "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=codec_name", "-of", "default=nw=1:nk=1", str(video_out)],
            capture_output=True, text=True, env=tp.tool_env(),
        )
        self.assertEqual(probe.stdout.strip(), "hevc")
        vinfo = exif(video_out, "DateTimeOriginal", "GPSLatitude", "GPSLongitude", "GPSPosition")
        self.assertEqual(vinfo.get("XMP-exif:DateTimeOriginal"), "2023:11:14 22:13:20")
        vlat = vinfo.get("Composite:GPSLatitude") or vinfo.get("XMP-exif:GPSLatitude")
        vlon = vinfo.get("Composite:GPSLongitude") or vinfo.get("XMP-exif:GPSLongitude")
        self.assertAlmostEqual(tp._parse_deg(vlat), 48.8566, places=3)
        self.assertAlmostEqual(tp._parse_deg(vlon), 2.3522, places=3)
        self.assertEqual(int(video_out.stat().st_mtime), 1700000000)

        # 5) Source untouched: no files removed or changed
        src_hashes_after = {
            str(pp.relative_to(self.src)): sha256(pp) for pp in self.src.rglob("*") if pp.is_file()
        }
        self.assertEqual(self.src_hashes_before, src_hashes_after)

        # 6) State has done items; second run skips everything and changes nothing
        conn = sqlite3.connect(self.work / "state.sqlite")
        rows = conn.execute("SELECT src_path, action, status, out_size, dst_path FROM items ORDER BY src_path").fetchall()
        conn.close()
        by_src = {r[0]: r for r in rows}
        self.assertEqual(by_src["small_keep.jpg"][1], "kept_original_oversize")
        self.assertEqual(by_src["corrupt.jpg"][1], "kept_original_encode_error")
        self.assertEqual(by_src["clip.mp4"][1], "compressed")
        self.assertTrue(all(r[2] == "done" for r in rows))

        summary1 = json.loads((self.work / "logs" / "last_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary1["processed"], 4)
        self.assertEqual(summary1["skipped_done"], 0)
        self.assertEqual(summary1["failed"], 0)
        self.assertEqual(summary1["compressed"], 2)
        self.assertEqual(summary1["kept_original"], 2)
        self.assertEqual(summary1["missing_json"], 1)  # corrupt.jpg

        mtimes_before = {str(pp.relative_to(self.dst)): pp.stat().st_mtime_ns for pp in self.dst.rglob("*") if pp.is_file()}
        p2 = self.run_pipeline()
        self.assertEqual(p2.returncode, 0, p2.stdout + p2.stderr)
        self.assertEqual(p2.stdout.count("[skip "), 4)
        summary2 = json.loads((self.work / "logs" / "last_summary.json").read_text(encoding="utf-8"))
        self.assertEqual(summary2["processed"], 0)
        self.assertEqual(summary2["skipped_done"], 4)
        self.assertEqual(summary2["failed"], 0)
        mtimes_after = {str(pp.relative_to(self.dst)): pp.stat().st_mtime_ns for pp in self.dst.rglob("*") if pp.is_file()}
        self.assertEqual(mtimes_before, mtimes_after)

    def test_dry_run_makes_no_changes(self):
        work2 = self.tmp / "work_dry"
        dst2 = self.tmp / "dst_dry"
        cmd = [
            sys.executable, str(ROOT / "takeout_pipeline.py"),
            "--src", str(self.src), "--dst", str(dst2),
            "--work-dir", str(work2), "--state", str(work2 / "state.sqlite"),
            "--dry-run", "--limit", "2",
        ]
        p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=120)
        self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
        self.assertIn("DRY-RUN", p.stdout)
        self.assertFalse(dst2.exists())
        self.assertFalse((work2 / "state.sqlite").exists())
        self.assertFalse((work2 / "logs").exists())


@unittest.skipUnless(have_pil() and (TOOLS_BIN / "exiftool").exists(),
                     "PIL/exiftool required for zip e2e test")
class CrossZipJsonTests(unittest.TestCase):
    def test_media_and_json_in_different_zip_parts(self):
        tmp = Path(tempfile.mkdtemp(prefix="tp_zip_"))
        try:
            src = tmp / "Takeout"
            dst = tmp / "out"
            work = tmp / "work"
            src.mkdir()
            build = tmp / "build"
            media_dir = build / "Takeout" / "Google Photos" / "תמונות 2022"
            media_dir.mkdir(parents=True)
            from PIL import Image
            import random
            random.seed(7)
            im = Image.new("RGB", (640, 480))
            im.putdata([(random.randrange(256), random.randrange(256), random.randrange(256))
                        for _ in range(640 * 480)])
            media_name = "IMG_20220101_120000.jpg"
            im.save(media_dir / media_name, "JPEG", quality=92)
            meta = make_meta(media_name, 1641038400, 31.7683, 35.2137)

            # ZIP part 1: media only.  ZIP part 2: matching JSON only.
            with zipfile.ZipFile(src / "takeout-part-001.zip", "w", zipfile.ZIP_DEFLATED) as z:
                z.write(media_dir / media_name,
                        "Takeout/Google Photos/תמונות 2022/" + media_name)
            json_dir = build / "js"
            json_dir.mkdir(parents=True)
            json_name = media_name + ".supplemental-metadata.json"
            (json_dir / json_name).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
            with zipfile.ZipFile(src / "takeout-part-002.zip", "w", zipfile.ZIP_DEFLATED) as z:
                z.write(json_dir / json_name,
                        "Takeout/Google Photos/תמונות 2022/" + json_name)

            cmd = [
                sys.executable, str(ROOT / "takeout_pipeline.py"),
                "--src", str(src), "--dst", str(dst),
                "--work-dir", str(work), "--state", str(work / "state.sqlite"),
                "--log-dir", str(work / "logs"), "--limit", "1",
                "--image-format", "webp", "--image-quality", "85",
                "--upload-json-sidecars",
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=180)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out_webp = dst / "Takeout" / "Google Photos" / "תמונות 2022" / "IMG_20220101_120000.webp"
            out_json = dst / "Takeout" / "Google Photos" / "תמונות 2022" / json_name
            self.assertTrue(out_webp.exists(), list(dst.rglob("*")))
            self.assertTrue(out_json.exists(), list(dst.rglob("*")))
            info = exif(out_webp, "DateTimeOriginal", "GPSLatitude", "GPSLongitude")
            self.assertEqual(info.get("ExifIFD:DateTimeOriginal"), "2022:01:01 12:00:00")
            self.assertAlmostEqual(tp._parse_deg(info.get("Composite:GPSLatitude")), 31.7683, places=3)
            self.assertAlmostEqual(tp._parse_deg(info.get("Composite:GPSLongitude")), 35.2137, places=3)
            summary = json.loads((work / "logs" / "last_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["processed"], 1)
            self.assertEqual(summary["missing_json"], 0)
            self.assertEqual(summary["compressed"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(have_pil() and (TOOLS_BIN / "exiftool").exists(),
                     "PIL/exiftool required for dedupe e2e test")
class DedupeTests(unittest.TestCase):
    def test_identical_content_processed_once(self):
        tmp = Path(tempfile.mkdtemp(prefix="tp_dedupe_"))
        try:
            src = tmp / "src"
            dst = tmp / "dst"
            work = tmp / "work"
            (src / "a").mkdir(parents=True)
            (src / "b").mkdir(parents=True)
            from PIL import Image
            import random
            random.seed(11)
            im = Image.new("RGB", (320, 240))
            im.putdata([(random.randrange(256), random.randrange(256), random.randrange(256))
                        for _ in range(320 * 240)])
            im.save(src / "a" / "dup.jpg", "JPEG", quality=90)
            (src / "b" / "dup.jpg").write_bytes((src / "a" / "dup.jpg").read_bytes())
            meta = make_meta("dup.jpg", 1650000000, 32.0853, 34.7818)
            (src / "a" / "dup.jpg.supplemental-metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            (src / "b" / "dup.jpg.supplemental-metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            cmd = [
                sys.executable, str(ROOT / "takeout_pipeline.py"),
                "--src", str(src), "--dst", str(dst),
                "--work-dir", str(work), "--state", str(work / "state.sqlite"),
                "--log-dir", str(work / "logs"),
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=180)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            self.assertTrue((dst / "a" / "dup.jpg").exists() or (dst / "a" / "dup.webp").exists())
            self.assertFalse((dst / "b" / "dup.jpg").exists())
            self.assertFalse((dst / "b" / "dup.webp").exists())
            conn = sqlite3.connect(work / "state.sqlite")
            rows = {r[0]: r[1] for r in conn.execute("SELECT src_path, status FROM items").fetchall()}
            conn.close()
            self.assertEqual(rows.get("a/dup.jpg"), "done")
            self.assertEqual(rows.get("b/dup.jpg"), "duplicate_skipped")
            summary = json.loads((work / "logs" / "last_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["processed"], 1)
            self.assertEqual(summary["duplicates_skipped"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(have_pil() and (TOOLS_BIN / "exiftool").exists(),
                     "PIL/exiftool required for mislabeled HEIC test")
class MislabeledHeicTests(unittest.TestCase):
    def test_jpeg_content_named_heic(self):
        tmp = Path(tempfile.mkdtemp(prefix="tp_heic_"))
        try:
            src = tmp / "src"
            dst = tmp / "dst"
            work = tmp / "work"
            src.mkdir()
            from PIL import Image
            im = Image.new("RGB", (640, 480))
            px = im.load()
            for y in range(480):
                for x in range(640):
                    px[x, y] = ((x * 255) // 640, (y * 255) // 480, ((x + y) * 255) // 1120)
            im.save(src / "fake.heic", "JPEG", quality=95)
            meta = make_meta("fake.heic", 1693749332, 32.0853, 34.7818)
            (src / "fake.heic.supplemental-metadata.json").write_text(json.dumps(meta), encoding="utf-8")
            cmd = [
                sys.executable, str(ROOT / "takeout_pipeline.py"),
                "--src", str(src), "--dst", str(dst),
                "--work-dir", str(work), "--state", str(work / "state.sqlite"),
                "--log-dir", str(work / "logs"),
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=180)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out_webp = dst / "fake.webp"
            self.assertTrue(out_webp.exists(), list(dst.rglob("*")))
            info = exif(out_webp, "DateTimeOriginal", "GPSLatitude", "GPSLongitude")
            self.assertEqual(info.get("ExifIFD:DateTimeOriginal"), "2023:09:03 13:55:32")
            self.assertAlmostEqual(tp._parse_deg(info.get("Composite:GPSLatitude")), 32.0853, places=3)
            summary = json.loads((work / "logs" / "last_summary.json").read_text(encoding="utf-8"))
            self.assertEqual(summary["processed"], 1)
            self.assertEqual(summary["failed"], 0)
            self.assertEqual(summary["compressed"], 1)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


@unittest.skipUnless(have_pil() and (TOOLS_BIN / "exiftool").exists(),
                     "PIL/exiftool required for target-size test")
class TargetSizeTests(unittest.TestCase):
    def test_image_over_target_is_reduced(self):
        tmp = Path(tempfile.mkdtemp(prefix="tp_target_"))
        try:
            src = tmp / "src"
            dst = tmp / "dst"
            work = tmp / "work"
            src.mkdir()
            from PIL import Image
            import random
            random.seed(21)
            im = Image.new("RGB", (1600, 1200))
            # Noisy photo-like image -> large JPEG that needs downscaling/quality reduction.
            px = im.load()
            for y in range(1200):
                for x in range(1600):
                    px[x, y] = ((x * 7 + random.randrange(60)) % 256,
                                (y * 5 + random.randrange(60)) % 256,
                                ((x + y) * 3 + random.randrange(60)) % 256)
            im.save(src / "big.jpg", "JPEG", quality=98)
            self.assertGreater((src / "big.jpg").stat().st_size, 400_000)
            (src / "big.jpg.supplemental-metadata.json").write_text(
                json.dumps(make_meta("big.jpg", 1650000000, 32.0853, 34.7818)), encoding="utf-8"
            )
            cmd = [
                sys.executable, str(ROOT / "takeout_pipeline.py"),
                "--src", str(src), "--dst", str(dst),
                "--work-dir", str(work), "--state", str(work / "state.sqlite"),
                "--log-dir", str(work / "logs"),
                "--max-image-bytes", "300000",
            ]
            p = subprocess.run(cmd, capture_output=True, text=True, env=tp.tool_env(), timeout=300)
            self.assertEqual(p.returncode, 0, p.stdout + p.stderr)
            out_webp = dst / "big.webp"
            self.assertTrue(out_webp.exists(), list(dst.rglob("*")))
            self.assertLessEqual(out_webp.stat().st_size, 300000)
            info = exif(out_webp, "DateTimeOriginal", "GPSLatitude", "GPSLongitude")
            self.assertEqual(info.get("ExifIFD:DateTimeOriginal"), "2022:04:15 05:20:00")
            self.assertAlmostEqual(tp._parse_deg(info.get("Composite:GPSLatitude")), 32.0853, places=3)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
