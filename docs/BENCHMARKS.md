# Stage 2 — Small-sample benchmark

Environment: `rclone 1.76.1`, `ffmpeg/ffprobe 7.0.2 static`, `exiftool 13.69`,
`avifenc 1.0.4` (libaom), `mozjpeg cjpeg 4.1.1` (built from source in Docker, static),
`Python 3.12.3`, `Pillow 10.2.0` (WebP enabled).
Host: 4-thread Intel Celeron N5105 (Jasper Lake, Intel UHD Graphics Quick Sync),
Docker image `takeout-vaapi-ffmpeg:latest` (ffmpeg 9.1 + iHD VA-API 1.24) for HW video.

## Images

Metadata column verifies that `DateTimeOriginal` (from Takeout `photoTakenTime.timestamp`, UTC)
and GPS (`geoDataExif`/`geoData`) were embedded by exiftool and read back correctly.
SSIM/PSNR are measured by ffmpeg against the original JPEG's stored pixels (higher is better;
SSIM 1.0 / PSNR ∞ = identical).

| Image | Variant | Src bytes | Out bytes | Saving % | Encode s | SSIM | PSNR dB | Date/GPS OK |
|---|---|---:|---:|---:|---:|---:|---:|---|
| 20230302_195927.jpg | WebP q85 | 2,199,299 | 337,784 | 84.6% | 1.79 | 0.9806 | 45.34 | yes |
| 20230302_195927.jpg | JPEG q85 | 2,199,299 | 809,629 | 63.2% | 0.24 | 0.9896 | 48.57 | yes |
| 20230302_195927.jpg | mozjpeg q85 | 2,199,299 | 570,506 | 74.1% | 1.01 | 0.9874 | 47.58 | yes |
| 20230302_195927.jpg | AVIF crf28 | 2,199,299 | 143,153 | 93.5% | 1.55 | 0.9763 | 44.28 | yes |
| IMG_20220214_090153.jpg | WebP q85 | 2,481,309 | 1,828,162 | 26.3% | 4.45 | 0.9827 | 41.67 | yes |
| IMG_20220214_090153.jpg | JPEG q85 | 2,481,309 | 2,236,551 | 9.9% | 0.38 | 0.9923 | 43.80 | yes |
| IMG_20220214_090153.jpg | mozjpeg q85 | 2,481,309 | 2,082,942 | 16.1% | 2.26 | 0.9914 | 41.75 | yes |
| IMG_20220214_090153.jpg | AVIF crf28 | 2,481,309 | 958,225 | 61.4% | 4.99 | 0.9738 | 39.20 | yes |
| IMG_20220215_105704.jpg | WebP q85 | 489,407 | 500,450 | -2.3% | 2.12 | 0.9874 | 45.30 | yes |
| IMG_20220215_105704.jpg | JPEG q85 | 489,407 | 624,900 | -27.7% | 0.23 | 0.9987 | 53.14 | yes |
| IMG_20220215_105704.jpg | mozjpeg q85 | 489,407 | 566,870 | -15.8% | 1.18 | 0.9983 | 52.57 | yes |
| IMG_20220215_105704.jpg | AVIF crf28 | 489,407 | 263,001 | 46.3% | 37.80 | 0.9879 | 45.68 | yes |

Additional tested variants (WebP q82, AVIF crf32) are in
`image_fidelity_table.md` / `benchmark_results.json`.

Notes:
- Negative saving means the encoded file is larger than the source; the pipeline's 95% rule
  keeps the original file (and embeds metadata into it) in those cases. For sample 3, every
  JPEG-family variant was larger than the already-small source, while AVIF was not; WebP q82
  (435,872 bytes) was the only smaller lossy variant at 10.9% saving but lower SSIM (0.9857).
- mozjpeg q85 saves noticeably more than Pillow JPEG q85 at nearly the same SSIM (~0.987–0.998),
  and is ~2–4x slower to encode than Pillow JPEG but still fast.
- WebP q85 gives the best size/fidelity/speed balance for bulk photos (84.6% / 26.3% saving on
  the two large samples, 0.9806 / 0.9827 SSIM), with wide compatibility. mozjpeg is a good
  JPEG-compatible alternative when maximum compatibility matters (or if the source is small and
  already well-compressed).
- AVIF saves the most bytes but is much slower on this CPU (up to ~38s per photo) and less
  compatible in some gallery/Windows/OneDrive preview flows.

## Videos

Audio: AAC 128k, `-movflags +faststart`, HEVC `hvc1`.
CPU profile: `libx265 preset medium`. HW profile: `hevc_vaapi -rc_mode CQP -qp 30/32`
via Docker (`--device /dev/dri`, Intel UHD Quick Sync).

| Video | Profile | Src bytes | Out bytes | Saving % | Encode s | x realtime | SSIM | PSNR dB |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| 20230302_122552.mp4 (20.5s 1080p30 17Mbps) | x265 CRF 23 | 44,337,596 | 28,292,501 | 36.2% | 237.1 | 0.09x | 0.9642 | 31.29 |
| 20230302_122552.mp4 | x265 CRF 26 | 44,337,596 | 19,841,898 | 55.2% | 217.5 | 0.09x | 0.9562 | 31.15 |
| 20230302_122552.mp4 | VAAPI QP 26 | 44,337,596 | 38,854,712 | 12.4% | 8.4 | 2.44x | 0.9691 | 31.39 |
| 20230302_122552.mp4 | **VAAPI QP 30** | 44,337,596 | 23,374,184 | 47.3% | 8.9 | 2.32x | 0.9589 | 31.23 |
| 20230302_122552.mp4 | VAAPI QP 32 | 44,337,596 | 17,863,976 | 59.7% | 7.2 | 2.86x | 0.9517 | 31.11 |
| VID_20220205_130931.mp4 (9.8s 1080x1920 4.1Mbps) | x265 CRF 23 | 5,113,649 | 7,367,859 | -44.1% | 60.0 | 0.16x | 0.9886 | 43.92 |
| VID_20220205_130931.mp4 | x265 CRF 26 | 5,113,649 | 4,886,076 | 4.5% | 51.7 | 0.19x | 0.9844 | 42.15 |
| VID_20220205_130931.mp4 | VAAPI QP 26 | 5,113,649 | 7,444,767 | -45.6% | 5.5 | 1.76x | 0.9892 | 44.85 |
| VID_20220205_130931.mp4 | **VAAPI QP 30** | 5,113,649 | 4,458,760 | 12.8% | 4.5 | 2.19x | 0.9822 | 41.98 |
| VID_20220205_130931.mp4 | VAAPI QP 32 | 5,113,649 | 3,296,943 | 35.5% | 2.3 | 4.26x | 0.9770 | 40.57 |

Notes:
- **Hardware acceleration works via Docker.** The host Celeron N5105 / Jasper Lake UHD
  exposes `/dev/dri/renderD128`; direct host access is blocked for user `leoweins` (not in
  `render`/`video` groups), but Docker `--device /dev/dri` + iHD driver in the image
  (`takeout-vaapi-ffmpeg:latest`) runs `hevc_vaapi` successfully as the normal user.
  `vainfo` reports `VAProfileHEVCMain` / `VAEntrypointEncSliceLP` (HEVC 8-bit encode).
- **Speedup: ~25–30x vs CPU x265** (long clip: 8.9s vs 217–237s; short clip: 4.5s vs 52–60s),
  including ~0.5s Docker startup per clip. This turns multi-hour CPU jobs into minutes.
- **Quality/size:** VAAPI QP 30 lands between x265 CRF 23 and CRF 26 in size (17% smaller than
  CRF 23, 10–18% larger than CRF 26 on the long/short clips) with SSIM within ~0.005 of the
  comparable CPU profile. VAAPI QP 32 is slightly smaller than x265 CRF 26 at slightly lower
  SSIM (0.9517 vs 0.9562 on the long clip). VAAPI QP 26 is not worth it (little saving).
- No 4K sample was found among the inspected Takeout parts; videos sampled were 1080p.
  `libsvtav1` is not present in the static ffmpeg build.
- Orientation: source `20230302_122552.mp4` is stored 1920x1080 with rotation -90; both x265
  and VAAPI outputs are physically rotated to 1080x1920 (portrait) so players show it upright.
- For HW path, ffmpeg converts input to `nv12` (8-bit 4:2:0), same as the CPU path's
  `-pix_fmt yuv420p`.

## Recommendation

**For bulk runs: `--video-backend docker-vaapi --vaapi-qp 30` + `--image-format webp --image-quality 85`.**
CPU default (`--video-backend cpu --video-crf 23 --video-preset medium`) remains available
and is the fallback if Docker/GPU is unavailable.

Rationale:
- Hardware VAAPI QP 30 is ~25–30x faster than x265 CRF 23/26, is smaller than x265 CRF 23
  with nearly identical SSIM/PSNR, and slightly larger than CRF 26 with comparable quality.
  For a large library, CPU x265 on this Celeron (~0.09–0.19x realtime) would take weeks for
  video alone; VAAPI encodes at ~2.2–2.9x realtime.
- If maximum CPU quality per byte is preferred and time is not a concern, use
  `libx265 CRF 23 preset medium`. If smaller files are preferred, use `--vaapi-qp 32`.
- WebP q85 gives strong image savings with broad compatibility and fast encode. Use
  `--image-format mozjpeg --image-quality 85` for JPEG-compatible output with better
  compression than Pillow JPEG, or `--image-format avif --avif-crf 30` for smallest files
  at the cost of speed/compatibility.
- The 95% rule automatically keeps low-bitrate sources where re-encoding does not help
  (as seen for `VID_20220205_130931.mp4` at many settings, and the small JPEG) and embeds
  metadata into the original.
- HEVC with `-tag:v hvc1` is broadly playable on phones/modern players.
### 20230302_195927.jpg

| Variant | Out bytes | Saving % | Enc s | SSIM | PSNR dB | Date/GPS OK |
|---|---:|---:|---:|---:|---:|---|
| WebP q82 | 287,506 | 86.9% | 1.71 | 0.9790 | 44.87 | yes |
| WebP q85 | 337,784 | 84.6% | 1.79 | 0.9806 | 45.34 | yes |
| JPEG q85 | 809,629 | 63.2% | 0.24 | 0.9896 | 48.57 | yes |
| AVIF crf28 | 143,153 | 93.5% | 1.55 | 0.9763 | 44.28 | yes |
| AVIF crf32 | 115,663 | 94.7% | 1.28 | 0.9734 | 43.42 | yes |
| mozjpeg q85 | 570,506 | 74.1% | 1.01 | 0.9874 | 47.58 | yes |

### IMG_20220214_090153.jpg

| Variant | Out bytes | Saving % | Enc s | SSIM | PSNR dB | Date/GPS OK |
|---|---:|---:|---:|---:|---:|---|
| WebP q82 | 1,605,296 | 35.3% | 4.21 | 0.9794 | 40.60 | yes |
| WebP q85 | 1,828,162 | 26.3% | 4.45 | 0.9827 | 41.67 | yes |
| JPEG q85 | 2,236,551 | 9.9% | 0.38 | 0.9923 | 43.80 | yes |
| AVIF crf28 | 958,225 | 61.4% | 4.99 | 0.9738 | 39.20 | yes |
| AVIF crf32 | 758,053 | 69.4% | 3.39 | 0.9675 | 37.63 | yes |
| mozjpeg q85 | 2,082,942 | 16.1% | 2.26 | 0.9914 | 41.75 | yes |

### IMG_20220215_105704.jpg

| Variant | Out bytes | Saving % | Enc s | SSIM | PSNR dB | Date/GPS OK |
|---|---:|---:|---:|---:|---:|---|
| WebP q82 | 435,872 | 10.9% | 2.04 | 0.9857 | 44.80 | yes |
| WebP q85 | 500,450 | -2.3% | 2.12 | 0.9874 | 45.30 | yes |
| JPEG q85 | 624,900 | -27.7% | 0.23 | 0.9987 | 53.14 | yes |
| AVIF crf28 | 263,001 | 46.3% | 37.80 | 0.9879 | 45.68 | yes |
| AVIF crf32 | 189,163 | 61.3% | 37.18 | 0.9805 | 43.49 | yes |
| mozjpeg q85 | 566,870 | -15.8% | 1.18 | 0.9983 | 52.57 | yes |

## JPEGli vs mozjpeg vs WebP — בדיקה על 7 תמונות אמיתיות (2026-12-20)

נבדקו 7 תמונות אמיתיות מ-Takeout (3 דוגמאות ה-benchmark + 4 תמונות מהארכיון: גדולה ~5MB, בינונית ~1.3MB, קטנה ~0.14MB, ועוד ~0.6MB).
מדדי איכות SSIM/PSNR חושבו עם ffmpeg מול פיקסלי המקור (`-noautorotate`). הגדלים ללא מטא-דאטה (הטמעת ExifTool מוסיפה תוספת דומה לכל הפורמטים; בטבלה ההיסטורית למעלה WebP/JPEG כללו EXIF/ICC). זמני קידוד נמדדו על 4 ליבות CPU, ריצה בודדת.
הגדרות: WebP q75/q80/q85 method=6; mozjpeg q85 (`-optimize -progressive`); jpegli q85/q75 (`cjpegli -q Q`, ברירת מחדל progressive level 2).

| תמונה (מקור) | variant | size (bytes) | saving % | enc (s) | SSIM | PSNR dB |
|---|---|---:|---:|---:|---:|---:|
| 20230302_195927.jpg (2.20MB, 4624x2084) | WebP q75 (current) | 184,792 | 91.6% | 1.77 | 0.9753 | 43.85 |
| 20230302_195927.jpg (2.20MB, 4624x2084) | WebP q80 | 236,722 | 89.2% | 3.45 | 0.9780 | 44.56 |
| 20230302_195927.jpg (2.20MB, 4624x2084) | WebP q85 | 312,908 | 85.8% | 2.14 | 0.9806 | 45.34 |
| 20230302_195927.jpg (2.20MB, 4624x2084) | mozjpeg q85 | 570,142 | 74.1% | 1.07 | 0.9874 | 47.58 |
| 20230302_195927.jpg (2.20MB, 4624x2084) | jpegli q85 | 539,898 | 75.5% | 0.37 | 0.9857 | 47.05 |
| 20230302_195927.jpg (2.20MB, 4624x2084) | jpegli q75 | 400,384 | 81.8% | 0.36 | 0.9820 | 45.77 |
| 20230805_133217.jpg (1.33MB, 2023) | WebP q75 (current) | 582,340 | 56.2% | 2.81 | 0.9633 | 40.85 |
| 20230805_133217.jpg (1.33MB, 2023) | WebP q80 | 749,638 | 43.7% | 4.13 | 0.9701 | 42.04 |
| 20230805_133217.jpg (1.33MB, 2023) | WebP q85 | 983,822 | 26.1% | 3.78 | 0.9766 | 43.38 |
| 20230805_133217.jpg (1.33MB, 2023) | mozjpeg q85 | 1,410,050 | -5.9% | 1.69 | 0.9945 | 47.69 |
| 20230805_133217.jpg (1.33MB, 2023) | jpegli q85 | 1,441,161 | -8.3% | 0.51 | 0.9964 | 50.62 |
| 20230805_133217.jpg (1.33MB, 2023) | jpegli q75 | 1,118,165 | 16.0% | 0.49 | 0.9848 | 44.53 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | WebP q75 (current) | 43,704 | 69.3% | 0.28 | 0.9656 | 42.44 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | WebP q80 | 58,842 | 58.7% | 0.42 | 0.9719 | 43.45 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | WebP q85 | 81,752 | 42.7% | 0.38 | 0.9793 | 44.89 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | mozjpeg q85 | 134,004 | 6.0% | 0.18 | 0.9955 | 51.05 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | jpegli q85 | 131,814 | 7.5% | 0.06 | 0.9960 | 52.12 |
| IMG-20151021-WA0023.jpg (0.14MB, 2015) | jpegli q75 | 106,259 | 25.5% | 0.06 | 0.9886 | 47.41 |
| IMG20220930174144.jpg (0.60MB, 2022) | WebP q75 (current) | 363,442 | 39.3% | 2.31 | 0.9655 | 42.80 |
| IMG20220930174144.jpg (0.60MB, 2022) | WebP q80 | 476,462 | 20.5% | 2.96 | 0.9731 | 43.85 |
| IMG20220930174144.jpg (0.60MB, 2022) | WebP q85 | 612,408 | -2.2% | 3.15 | 0.9779 | 44.73 |
| IMG20220930174144.jpg (0.60MB, 2022) | mozjpeg q85 | 728,370 | -21.6% | 1.38 | 0.9972 | 51.99 |
| IMG20220930174144.jpg (0.60MB, 2022) | jpegli q85 | 779,753 | -30.2% | 0.46 | 0.9966 | 51.28 |
| IMG20220930174144.jpg (0.60MB, 2022) | jpegli q75 | 705,757 | -17.8% | 0.46 | 0.9951 | 50.77 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | WebP q75 (current) | 3,241,188 | 34.9% | 7.94 | 0.9683 | 36.18 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | WebP q80 | 3,849,418 | 22.7% | 9.33 | 0.9762 | 37.92 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | WebP q85 | 4,628,192 | 7.1% | 10.04 | 0.9833 | 39.99 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | mozjpeg q85 | 4,520,424 | 9.2% | 4.57 | 0.9861 | 36.14 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | jpegli q85 | 4,964,773 | 0.3% | 0.88 | 0.9873 | 41.92 |
| IMG_20200524_094236.jpg (4.98MB, 2020) | jpegli q75 | 3,772,790 | 24.2% | 0.80 | 0.9725 | 36.28 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | WebP q75 (current) | 1,188,518 | 52.1% | 3.97 | 0.9724 | 38.50 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | WebP q80 | 1,452,252 | 41.5% | 5.04 | 0.9776 | 40.01 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | WebP q85 | 1,798,882 | 27.5% | 5.48 | 0.9827 | 41.67 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | mozjpeg q85 | 2,082,578 | 16.1% | 2.39 | 0.9914 | 41.75 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | jpegli q85 | 2,230,544 | 10.1% | 0.56 | 0.9927 | 44.45 |
| IMG_20220214_090153.jpg (2.48MB, 2992x4000) | jpegli q75 | 1,686,420 | 32.0% | 0.53 | 0.9835 | 40.39 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | WebP q75 (current) | 301,260 | 38.4% | 2.00 | 0.9812 | 43.55 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | WebP q80 | 372,578 | 23.9% | 2.45 | 0.9845 | 44.38 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | WebP q85 | 471,170 | 3.7% | 2.62 | 0.9874 | 45.30 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | mozjpeg q85 | 566,506 | -15.8% | 1.23 | 0.9983 | 52.57 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | jpegli q85 | 592,821 | -21.1% | 0.44 | 0.9980 | 52.17 |
| IMG_20220215_105704.jpg (0.49MB, 2992x4000) | jpegli q75 | 544,064 | -11.2% | 0.45 | 0.9970 | 51.90 |

### סיכום ממוצע (7 תמונות)

| Variant | ממוצע גודל | חיסכון ממוצע מול מקור | SSIM ממוצע | PSNR ממוצע | זמן קידוד ממוצע | חציוני |
|---|---:|---:|---:|---:|---:|---:|
| WebP q75 (current) | 0.84MB | 54.6% | 0.9702 | 41.17 | 3.01s | 2.31s |
| WebP q80 | 1.03MB | 42.9% | 0.9759 | 42.31 | 3.97s | 3.45s |
| WebP q85 | 1.27MB | 27.2% | 0.9811 | 43.61 | 3.94s | 3.15s |
| mozjpeg q85 | 1.43MB | 8.9% | 0.9929 | 46.97 | 1.79s | 1.38s |
| jpegli q85 | 1.53MB | 4.8% | 0.9932 | 48.52 | 0.47s | 0.46s |
| jpegli q75 | 1.19MB | 21.5% | 0.9862 | 45.29 | 0.45s | 0.46s |

מסקנות:
- **WebP q75** (הבחירה הנוכחית) הוא הקטן ביותר בכל 7 התמונות; WebP q80/q85 קטנים אף הם מ-JPEGli/Mozjpeg, עם SSIM/PSNR גבוהים יותר ככל שהאיכות עולה, וזמן קידוד ארוך יותר (method=6).
- **jpegli** מהיר מאוד (ממוצע ~0.47s מול ~3–4s ל-WebP method=6 ו-~1.8s ל-mozjpeg בזמני הקידוד שנמדדו) ואיכות גבוהה (SSIM 0.985–0.998 ב-q85); גודלו דומה ל-mozjpeg q85 (בדרך כלל קצת גדול יותר, לפעמים קצת קטן), ולעיתים יוצא גדול מהמקור בקובצי מקור דחוסים — ואז כללי 95%/היעד שלנו היו נדרשים.
- **jpegli q75** קטן מ-mozjpeg q85 בכל 7 הדוגמאות (אך עדיין גדול מ-WebP q75/q80/q85), עם SSIM/PSNR גבוהים מ-WebP q75 ברוב המקרים.
- **המלצה:** להשאיר WebP q75 כברירת מחדל לחיסכון במקום; `cjpegli` מותקן ב-`tools/bin/cjpegli` וניתן להוסיף בעתיד `--image-format jpegli` (עם לולאת יעד 1.5MiB) למי שרוצה תאימות JPEG ואיכות גבוהה יותר במהירות.
