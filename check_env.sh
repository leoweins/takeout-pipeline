#!/usr/bin/env bash
# Safe environment check for takeout-pipeline (never prints rclone config/tokens).
set -uo pipefail
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PATH="$ROOT/tools/bin:$PATH"
export LD_LIBRARY_PATH="$ROOT/tools/local/usr/lib/x86_64-linux-gnu${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"

echo "=== tool versions ==="
for t in rclone ffmpeg ffprobe exiftool python3 cwebp avifenc magick convert vips sqlite3; do
  printf '%-10s ' "$t"
  if command -v "$t" >/dev/null 2>&1; then
    case "$t" in
      python3) "$t" --version 2>&1 | head -n 1 ;;
      exiftool) echo "exiftool $("$t" -ver 2>&1 | head -n 1)" ;;
      avifenc) "$t" --version 2>&1 | head -n 1 ;;
      rclone) "$t" version 2>&1 | head -n 1 ;;
      *) "$t" -version 2>&1 | head -n 1 ;;
    esac
  else
    echo "NOT FOUND"
  fi
done

echo
echo "=== Python/Pillow ==="
python3 - <<'PY'
import sys
try:
    import PIL
    from PIL import features
    print("python:", sys.version.split()[0])
    print("Pillow:", PIL.__version__, "webp:", features.check("webp"), "jpg:", features.check("jpg"))
except Exception as e:
    print("Pillow error:", e)
PY

echo
echo "=== rclone remotes (names only) ==="
if command -v rclone >/dev/null 2>&1; then
  rclone listremotes 2>&1 || true
else
  echo "rclone NOT FOUND"
fi

echo
echo "=== ffmpeg relevant encoders ==="
if command -v ffmpeg >/dev/null 2>&1; then
  ffmpeg -hide_banner -encoders 2>/dev/null | grep -Ei 'libx265|libsvtav1|libaom|libx264| hevc| av1| aac|vaapi|nvenc|qsv|v4l2' || true
  echo "--- hwaccels ---"
  ffmpeg -hide_banner -hwaccels 2>/dev/null || true
else
  echo "ffmpeg NOT FOUND"
fi

echo
echo "=== hardware ==="
echo "CPU: $(nproc) threads; $(lscpu 2>/dev/null | awk -F: '/Model name/{gsub(/^ +/,"",$2); print $2; exit}')"
free -h 2>/dev/null | sed -n '1,2p'
ls -la /dev/dri 2>/dev/null || echo "/dev/dri: absent"
if [ -e /dev/dri/renderD128 ]; then
  echo "renderD128 ACL/perms:"
  getfacl -p /dev/dri/renderD128 2>/dev/null | grep -E 'owner|group|user:|other' || true
fi
if command -v nvidia-smi >/dev/null 2>&1; then
  nvidia-smi --query-gpu=name,memory.total --format=csv,noheader 2>/dev/null || true
else
  echo "nvidia-smi: NOT FOUND"
fi
