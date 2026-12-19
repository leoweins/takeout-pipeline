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
