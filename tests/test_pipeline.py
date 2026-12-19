#!/usr/bin/env python3
"""Unit and local end-to-end tests for takeout_pipeline.py."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import takeout_pipeline as tp


def make_json_ref(base: Path, rel: str, title: str | None = None, ts: str = "1677779968") -> tp.JsonRef:
    p = base / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    obj = {
        "title": title if title is not None else PureName(rel),
        "photoTakenTime": {"timestamp": ts},
        "geoData": {"latitude": 32.0467987, "longitude": 34.808567},
        "geoDataExif": {"latitude": 32.0467987, "longitude": 34.808567},
    }
    p.write_text(json.dumps(obj, ensure_ascii=False), encoding="utf-8")
    return tp.JsonRef(rel_path=rel, size=p.stat().st_size, local_path=str(p))


def PureName(rel: str) -> str:
    return rel.rsplit("/", 1)[-1]


class JsonMatcherTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="tp_match_"))
        self.base = self.tmp / "json"
        self.base.mkdir()
        self.refs = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def add(self, rel: str, title: str | None = None):
        self.refs.append(make_json_ref(self.base, rel, title=title))

    def matcher(self):
        return tp.JsonMatcher(self.refs)

    def test_exact_variants_hebrew_and_special_chars(self):
        cases = [
            ("2022/IMG_20220214_090153.jpg", "2022/IMG_20220214_090153.jpg.supplemental-metadata.json"),
            ("2022/photo.jpg", "2022/photo.jpg.json"),
            ("2022/photo2.jpg", "2022/photo2.json"),
            ("תמונות משנת 2022/תמונה 1.jpg", "תמונות משנת 2022/תמונה 1.jpg.supplemental-metadata.json"),
            ("a b/c (1) & [x] #2.jpg", "a b/c (1) & [x] #2.jpg.json"),
        ]
        for media, js in cases:
            self.add(js)
        m = self.matcher()
        for media, js in cases:
            ref, reason, obj = m.find(media)
            self.assertIsNotNone(ref, f"failed to match {media} ({reason})")
            self.assertEqual(ref.rel_path, js)
            if obj is None:
                m.read_json(ref)

    def test_does_not_cross_match_similar_names(self):
        self.add("2022/IMG_20220214_090130.jpg.supplemental-metadata.json")
        m = self.matcher()
        ref, reason, _ = m.find("2022/IMG_20220214_090153.jpg")
        self.assertIsNone(ref, f"unexpected match: {reason}")

    def test_truncated_json_filename_confirmed_by_title(self):
        full_media = "long_media_name_0123456789_abcdefghijklmnopqrstuvwxyz.jpg"
        truncated_json = "long_media_name_0123456789_abc.supplemental-metadata.json"
        self.add("2022/" + truncated_json, title=full_media)
        m = self.matcher()
        ref, reason, _ = m.find("2022/" + full_media)
        self.assertIsNotNone(ref, reason)
        self.assertEqual(ref.rel_path, "2022/" + truncated_json)

    def test_truncated_media_name_confirmed_by_title(self):
        full_media = "very_long_filename_0123456789_abcdefghijklmnopqrstuvwxyz_full.jpg"
        truncated_media = "very_long_filename_0123456789_abcdefgh.jpg"
        full_json = full_media + ".supplemental-metadata.json"
        self.add("2022/" + full_json, title=full_media)
        m = self.matcher()
        ref, reason, _ = m.find("2022/" + truncated_media)
        self.assertIsNotNone(ref, reason)

    def test_truncated_media_short_json_name(self):
        full_media = "very_long_filename_0123456789_abcdefghijklmnopqrstuvwxyz.jpg"
        self.add("2022/very_long_filename_0123456789_abcdefghijklmnopqrstuvwxyz.jpg.supplemental-metadata.json",
                 title=full_media)
        m = self.matcher()
        ref, reason, _ = m.find("2022/very_long_filename_0123456789_abcd.jpg")
        self.assertIsNotNone(ref, reason)

    def test_long_shared_prefix_with_contradicting_title_is_rejected(self):
        base = "long_shared_prefix_0123456789_abcdefghijklmnopqrstuvwxyz_"
        media_a = base + "AAAA.jpg"
        media_b = base + "BBBB.jpg"
        self.add("2022/" + base + "AAA.supplemental-metadata.json", title=media_b)
        m = self.matcher()
        ref, reason, _ = m.find("2022/" + media_a)
        self.assertIsNone(ref, f"should reject contradicting title: {reason}")

    def test_similar_long_names_not_cross_matched(self):
        base = "long_shared_prefix_0123456789_abcdefghijklmnopqrstuvwxyz_"
        media_1 = base + "1.jpg"
        media_10 = base + "10.jpg"
        self.add("2022/" + media_1 + ".supplemental-metadata.json", title=media_1)
        m = self.matcher()
        # exact filename for media_1 matches
        ref, _, _ = m.find("2022/" + media_1)
        self.assertIsNotNone(ref)
        # media_10 has no sidecar; must not steal media_1's JSON
        ref2, reason, _ = m.find("2022/" + media_10)
        self.assertIsNone(ref2, f"unexpected cross match: {reason}")

    def test_geo_data_exif_fallback_and_zero_gps(self):
        data = {
            "photoTakenTime": {"timestamp": "1644822113"},
            "geoData": {"latitude": 32.1, "longitude": 34.8},
            "geoDataExif": {"latitude": 0.0, "longitude": 0.0},
        }
        meta = tp.extract_takeout_meta(data)
        self.assertEqual(meta["timestamp"], 1644822113)
        self.assertEqual(meta["datetime"], "2022:02:14 07:01:53")
        self.assertAlmostEqual(meta["lat"], 32.1)
        self.assertAlmostEqual(meta["lon"], 34.8)
        meta0 = tp.extract_takeout_meta({
            "photoTakenTime": {"timestamp": "1644822113"},
            "geoData": {"latitude": 0, "longitude": 0},
            "geoDataExif": {"latitude": 0, "longitude": 0},
        })
        self.assertIsNone(meta0["lat"])


class MetadataEmbedTests(unittest.TestCase):
    def test_gps_clears_stale_and_writes_quicktime_location(self):
        meta = {"datetime": "2022:02:05 11:09:31", "lat": 32.0467987, "lon": 34.808567}
        mp4_args = tp.build_exiftool_args(Path("/x/v.mp4"), meta, is_video=True)
        self.assertIn("-all:GPS*=", mp4_args)
        self.assertIn("-all:LocationInformation=", mp4_args)
        self.assertLess(mp4_args.index("-all:GPS*="), mp4_args.index("-GPSLatitude=32.0467987000"))
        self.assertTrue(any(a.startswith("-Keys:GPSCoordinates=") for a in mp4_args))
        self.assertTrue(any(a.startswith("-UserData:LocationInformation=") for a in mp4_args))
        # Non-QuickTime containers must not get QuickTime-only tags.
        mkv_args = tp.build_exiftool_args(Path("/x/v.mkv"), meta, is_video=True)
        self.assertFalse(any(a.startswith("-Keys:GPSCoordinates=") for a in mkv_args))
        self.assertFalse(any(a.startswith("-UserData:LocationInformation=") for a in mkv_args))
        # Images clear stale GPS but do not get QuickTime location tags.
        jpg_args = tp.build_exiftool_args(Path("/x/p.jpg"), meta, is_video=False)
        self.assertIn("-all:GPS*=", jpg_args)
        self.assertFalse(any(a.startswith("-Keys:") for a in jpg_args))

    def test_embed_replaces_conflicting_container_gps(self):
        sample = ROOT / "work" / "sample" / "VID_20220205_130931.mp4"
        if not sample.exists() or not tp.find_tool("exiftool"):
            self.skipTest("sample video or exiftool not available")
        tmp = Path(tempfile.mkdtemp(prefix="tp_meta_"))
        try:
            dst = tmp / "clip.mp4"
            shutil.copy2(sample, dst)
            meta = {"datetime": "2022:02:05 11:09:31", "lat": 32.0467987, "lon": 34.808567}
            tp.embed_metadata(dst, meta, is_video=True)
            ok, msg = tp.verify_embedded_metadata(dst, meta, is_video=True)
            self.assertTrue(ok, msg)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
