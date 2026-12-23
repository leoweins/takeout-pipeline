# takeout-pipeline

פייפליין בטוח, אידמפוטנטי וניתן להמשכה לדחיסת מדיה מ-**Google Takeout** (דרך `rclone` מ-Google Drive)
לשמירה/העלאה ל-**OneDrive**, תוך שמירה והטמעה של מטא-דאטה, דדופ תוכן, אופטימיזציית IO, ניטור התקדמות
והתראות.

הפרויקט נבנה לעבודה על ארכיוני Takeout גדולים (מאות ZIP-ים, מאות אלפי קבצים, מאות GB/TB), שבהם
פעולות `rclone` פר-קובץ הופכות לצוואר־בקבוק, קיימים כפולים רבים בין אלבומים, וחלק מהקבצים מסומנים
בסיומת שגויה (למשל JPEG בשם `.heic`).

---

## תוכן עניינים

- [תכונות עיקריות](#תכונות-עיקריות)
- [בטיחות ואמינות](#בטיחות-ואמינות)
- [ארכיטקטורה וזרימת עבודה](#ארכיטקטורה-וזרימת-עבודה)
- [דרישות והתקנה](#דרישות-והתקנה)
- [שימוש מהיר](#שימוש-מהיר)
- [דגלי CLI](#דגלי-cli)
- [איך זה עובד](#איך-זה-עובד)
- [ביצועים ובנצ'מרקים](#ביצועים-ובנצמרקים)
- [ניטור, ntfy והתראות](#ניטור-ntfy-והתראות)
- [בדיקות](#בדיקות)
- [מבנה הפרויקט](#מבנה-הפרויקט)
- [פתרון תקלות ומגבלות](#פתרון-תקלות-ומגבלות)
- [החלטות תכנון ולקחים](#החלטות-תכנון-ולקחים)

---

## תכונות עיקריות

- **מקור גמיש:** תיקיית `rclone` מרוחקת (Takeout ZIP-ים + קבצים רופפים), קובץ ZIP בודד, או תיקייה/קובץ מקומיים.
- **קריאת ZIP חכמה:** אינדקס central-directory באמצעות HTTP range מקומי (ללא הורדת כל ZIP לכל קובץ),
  ומטמון ZIP מקומי מלא לקבוצות עבודה גדולות (ההורדה פעם אחת, חילוץ מהיר מקומית, מחיקה בסוף הקבוצה).
- **התאמת JSON של Takeout:** תומך ב-`.jpg.json`, `.jpg.supplemental-metadata.json`, `.json`, שמות מקוצרים,
  שמות עם תווים מיוחדים/עברית, ושמות כפולים-סיומת; JSON יכול להיות ב-ZIP אחר מזה של המדיה.
- **הטמעת מטא-דאטה:** `photoTakenTime.timestamp` ו-GPS (`geoDataExif`/`geoData`) מוטמעים עם ExifTool,
  כולל ניקוי GPS ישן/סותר ואימות קריאה חוזרת; `mtime` נקבע ל-`photoTakenTime.timestamp`.
- **דחיסת תמונות:** WebP (ברירת מחדל q75), JPEG, mozjpeg (cjpeg), AVIF; תיקון אוריינטציה; העתקת כל
  התגיות המקוריות (EXIF/XMP/IPTC/ICC) באותה קריאת ExifTool; שמירת המקור אם התוצאה לא קטנה מ-95%.
- **יעד גודל לתמונות (ברירת מחדל 1.5MiB):** תמונה שמקורה גדול מ-`--max-image-bytes` (ברירת מחדל
  1,572,864 בתים) נדחסת תוך הורדת איכות הדרגתית והקטנת רזולוציה רק במידת הצורך עד שהיא נכנסת ביעד,
  תוך שמירה על האיכות המקסימלית האפשרית. תמונות שכבר הועלו וגדולות מהיעד (מסוגים נתמכים) מעובדות
  מחדש אוטומטית בריצה הבאה והפלט הקודם שלהן מוחלף (הקובץ הישן ב-OneDrive נמחק לאחר הצלחת ההעלאה).
- **דחיסת וידאו:** HEVC (`hvc1`) + AAC + `faststart`; CPU (`libx265`/`libx264`) או האצת חומרה
  `hevc_vaapi` דרך Docker (`--video-backend docker-vaapi`), עם נפילה בטוחה למקור בעת כשל.
- **כלל 95%:** קובץ דחוס נשמר רק אם `size <= 95%` מהמקור וגם קטן ממנו; אחרת נשמר המקור עם מטא-דאטה.
- **דדופ תוכן (ברירת מחדל):** כפילויות זהות לפי `(size, CRC32)` (או SHA-256 לקבצים מקומיים) מעובדות
  פעם אחת; נתיבים כפולים מסומנים `duplicate_skipped` ולא מועלים.
- **JSON sidecars:** כברירת מחדל המטא-דאטה מוטמע במדיה בלבד וקובצי JSON אינם מועלים; `--upload-json-sidecars`
  מחזיר העלאה שלהם.
- **אידמפוטנטיות ו-resume:** SQLite state (`work/state.sqlite`) עם WAL; דילוג על `done`; ניסיון חוזר על
  `failed`; שמירה על מצב גם לאחר עצירה/קריסה.
- **ביצועים:** `rclone rcd` מקומי להעלאות מקביליות, HTTP keep-alive לקריאות JSON מרובות, מטמון ZIP
  עם prefetch, ניהול תקציב דיסק משותף בין העובדים.
- **ניטור והתראות:** `monitor_status.py` מדווח התקדמות/קצב/ETA/דיסק/OneDrive/שגיאות, עם ntfy אופציונלי;
  הפייפליין תומך גם ב-webhook/SMTP לסיכום ריצה.
- **בדיקות:** 15 בדיקות יחידה ו-E2E מקומיות (ללא רשת), כולל מקרי קצה של JSON, GPS, כפילויות ו-HEIC שגוי.

---

## בטיחות ואמינות

- **אין פעולות הרסניות על המקור.** הפייפליין קורא מ-Google Drive בלבד (`lsjson`, `cat`, `copyto` להורדה)
  ואינו מריץ `delete`, `move`, `sync`, `purge` או כל פעולה שמשנה/מוחקת פריטי מקור.
- **אין אובדן קובץ בעת כשל:** אם דחיסה נכשלת, הקובץ המקורי מועלה עם מטא-דאטה ונרשמת שגיאה; הריצה ממשיכה.
- **עבודה בטמפרטורות זמניות:** כל פריט מעובד תחת `work/tmp/<run>/<key>/` ומנוקה ב-`finally` (אלא אם
  `--keep-temp`). קבצי ZIP זמניים תחת `work/zipcache/<run>/` ומשוחררים בסוף כל קבוצת ZIP.
- **תקציב דיסק משותף:** `DiskSpaceGuard` מזמין מקום מראש לכל פריט ולכל ZIP במטמון, ומונע מרוץ בין
  עובדים מקבילים שדורשים מקום (כולל סרטונים גדולים).
- **אימות מטא-דאטה:** אחרי כל כתיבת ExifTool מתבצע readback (`-j -G1`) של תאריך/GPS; כשל מפיל את הפריט
  (לא מעלים קובץ עם מטא-דאטה שגוי).
- **העלאה אטומית:** ב-OneDrive דרך `rclone`; ביעד מקומי נכתב קובץ `.part` ואז `os.replace`.

---

## ארכיטקטורה וזרימת עבודה

```
                 ┌──────────────────────────┐
                 │ SourceIndexer            │
                 │  - rclone lsjson         │
                 │  - HTTP range / rclone   │
                 │    cat ל-central dir     │
                 │  - zip_index_cache.json  │
                 └────────────┬─────────────┘
                              │ MediaItem / JsonRef
                              ▼
                 ┌──────────────────────────┐
                 │ JsonMatcher              │
                 │  - אינדקס לפי תיקייה    │
                 │  - ניקוד שם + title      │
                 │  - prefetch מקבילי (16) │
                 └────────────┬─────────────┘
                              │ meta (date/GPS/title)
                              ▼
┌──────────────┐   ┌──────────────────────────┐   ┌─────────────────────┐
│ ZipCache     │──▶│ Item workers (ברירת 4)  │──▶│ Upload pool (16)    │
│ (2GB/ZIP,    │   │  fetch → compress →      │   │  rclone rcd         │
│  prefetch)   │   │  embed metadata → upload │   │  operations/copyfile│
└──────────────┘   └────────────┬─────────────┘   └──────────┬──────────┘
                                │                             │
                                ▼                             ▼
                       ┌─────────────────┐           ┌──────────────────┐
                       │ StateStore      │           │ OneDrive / מקומי │
                       │ SQLite WAL      │           └──────────────────┘
                       └─────────────────┘
```

הזרימה הראשית:
1. סריקת המקור ובניית אינדקס (ZIP central directories + קבצים רופפים).
2. חישוב קבוצות תוכן זהות (דדופ) ובחירת עותק קנוני (מעדיף `done` קיים, אחרת הנתיב הראשון במיון).
3. קיבוץ פריטים ממתינים לפי ZIP מקור; הורדת ZIP לקבוצה גדולה (≥ `--zip-cache-min-items`), ו-prefetch
   של ה-ZIP הבא במקביל לעיבוד הנוכחי.
4. prefetch של קובצי JSON ב-16 threads נפרדים (גם עבור ZIP-ים אחרים).
5. עיבוד פריטים במקביל: חילוץ/הורדה → דחיסה → הטמעת מטא-דאטה → העלאה ל-`rclone rcd`.
6. סימון `done`/`failed`/`duplicate_skipped` ב-SQLite; סיכום ריצה ודוח.

---

## דרישות והתקנה

### תוכנה

| רכיב | גרסה שנבדקה | הערות |
|---|---|---|
| Python | 3.12.3 | `zoneinfo`, `concurrent.futures`, Pillow |
| Pillow | 10.2.0 | עם תמיכה ב-WebP; משמש לדחיסת תמונות |
| rclone | 1.76.1 | נדרש לחיבור `gdrive:`/`onedrive:` והעלאות RC |
| ExifTool | 13.69 | כתיבת/אימות מטא-דאטה |
| ffmpeg / ffprobe | 7.0.2 static | קידוד וידאו; CPU x265/x264 |
| avifenc | 1.0.4 (אופציונלי) | נדרש רק ל-`--image-format avif` |
| mozjpeg `cjpeg` | 4.1.1 (אופציונלי) | נדרש רק ל-`--image-format mozjpeg` |
| Docker | פעיל (אופציונלי) | נדרש ל-`--video-backend docker-vaapi` |
| תמונת Docker | `takeout-vaapi-ffmpeg:latest` | ffmpeg + iHD VA-API; דורשת `/dev/dri` |

### כלים מקומיים ללא sudo

בפרויקט זה הותקנו הכלים תחת `tools/` (לא נשמר ב-git):

```
tools/bin/ffmpeg, tools/bin/ffprobe
tools/bin/exiftool
tools/bin/avifenc   (דורש LD_LIBRARY_PATH ל-tools/local/usr/lib/x86_64-linux-gnu)
tools/bin/cjpeg     -> tools/local/mozjpeg/cjpeg
tools/bin/cjpegli   -> tools/local/jpegli/cjpegli   (jpegli סטטי, נבנה מ-google/jpegli; לבדיקות/תמיכה עתידית)
```

`tool_env()` שבתוך `takeout_pipeline.py` מוסיף את `tools/bin` ל-`PATH` ואת ספריית `avifenc` ל-`LD_LIBRARY_PATH`,
כך שאין צורך בהתקנה גלובלית. לבדיקת סביבה:

```bash
chmod +x check_env.sh
./check_env.sh
```

### rclone

יש להגדיר שני remotes (השמות בדוגמאות; ניתן לבחור אחרים):

```bash
rclone config          # ליצור gdrive: ו-onedrive:
rclone lsd gdrive:Takeout
rclone lsd onedrive:Media_Archive
```

הסקריפטים אינם קוראים או מדפיסים את `~/.config/rclone/rclone.conf` או טוקנים. אל תעלו קבצי קונפיג ל-git.

### תמונת Docker ל-VAAPI (אופציונלי)

```bash
docker build -t takeout-vaapi-ffmpeg:latest - <<'EOF'
# דוגמה: ffmpeg 9.x + iHD VA-API driver
FROM intel/oneapi-basekit:latest   # או כל בסיס עם ffmpeg/iHD
# ... התקנת ffmpeg עם hevc_vaapi ו-iHD ...
EOF
```

בסביבה שנבדקה, קידוד HEVC עובד עם:

```bash
--video-backend docker-vaapi --vaapi-device /dev/dri/renderD128 --vaapi-qp 30
```

`vainfo` בתוך המכולה צריך להציג `VAProfileHEVCMain` / `VAEntrypointEncSliceLP` (או דגם מקביל).
אין צורך להוסיף את המשתמש לקבוצות `render`/`video` במארח; `--device /dev/dri` + `--group-add` מסודרים
על ידי הפייפליין.

---

## שימוש מהיר

```bash
cd ~/takeout-pipeline

# 1) בדיקה יבשה — לא כותב state, לא מעלה, לא משנה דבר
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive --dry-run --limit 5

# 2) הרצה אמיתית עם ברירות מחדל (WebP q75 + x265 CRF 23 CPU)
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive

# 3) הרצה מומלצת לארכיון גדול (VAAPI דרך Docker + WebP q75)
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive \
  --video-backend docker-vaapi --vaapi-qp 30

# 4) פרופילים נוספים
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive \
  --image-format mozjpeg --image-quality 85     # JPEG תואם, דחיסה טובה מ-Pillow JPEG
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive \
  --image-format avif --avif-crf 30             # הקטנה מקסימלית, איטי משמעותית ב-CPU
./takeout_pipeline.py --src gdrive:Takeout --dst onedrive:Media_Archive \
  --image-format jpg --image-quality 85         # תאימות מקסימלית

# 5) מקור/יעד מקומיים לבדיקות
./takeout_pipeline.py --src ./local_takeout --dst ./out --limit 3
```

הרצה ארוכה מומלץ להפעיל ב-`tmux`/`screen`:

```bash
setsid/Popen מנותק (start_new_session, PPID 1) \
  "cd ~/takeout-pipeline && python3 -u takeout_pipeline.py \
   --src gdrive:Takeout --dst onedrive:Media_Archive \
   --video-backend docker-vaapi --vaapi-qp 30 2>&1 | tee work/logs/run_full_\$(date -u +%Y%m%dT%H%M%SZ).log"
```

---

## דגלי CLI

| דגל | ברירת מחדל | תיאור |
|---|---|---|
| `--src` | (חובה) | `gdrive:Takeout`, קובץ ZIP בודד, תיקייה/קובץ מקומי |
| `--dst` | (חובה) | `onedrive:Media_Archive` או תיקייה מקומית |
| `--dry-run` | כבוי | הצגה בלבד; אינו יוצר state/לוגים/העלאות |
| `--limit N` | ללא | עיבוד לכל היותר N פריטי מדיה (אחרי מיון) |
| `--image-format {webp,jpg,jpeg,mozjpeg,avif}` | `webp` | פורמט פלט לתמונות |
| `--image-quality 75` | `75` | איכות WebP/JPEG/mozjpeg |
| `--max-image-bytes 1572864` | `1572864` | יעד גודל מקסימלי לתמונות (1.5MiB); תמונות גדולות יותר נדחסות/מוקטנות עד ליעד. `0` מבטל |
| `--avif-crf 30` | `30` | CRF ל-AVIF (0–63) |
| `--video-backend {cpu,docker-vaapi}` | `cpu` | CPU x265/x264 או VAAPI ב-Docker |
| `--vaapi-qp 30` | `30` | CQP ל-`hevc_vaapi` (נמוך=איכות/גודל גבוהים) |
| `--vaapi-device /dev/dri/renderD128` | `/dev/dri/renderD128` | התקן VAAPI |
| `--docker-image takeout-vaapi-ffmpeg:latest` | `takeout-vaapi-ffmpeg:latest` | תמונת Docker ל-VAAPI |
| `--video-codec {libx265,libx264}` | `libx265` | קודק CPU (`libx265` עם `-tag:v hvc1`) |
| `--video-crf 23` | `23` | CRF ל-CPU |
| `--video-preset medium` | `medium` | preset ל-x265/x264 |
| `--audio-bitrate 128k` | `128k` | AAC |
| `--timestamp-timezone {utc,local}` | `utc` | המרת `photoTakenTime.timestamp` למחרוזת EXIF; `mtime` תמיד epoch |
| `--state ./work/state.sqlite` | `./work/state.sqlite` | SQLite state לאידמפוטנטיות |
| `--work-dir ./work` | `./work` | תיקיית עבודה: state, cache, tmp, logs |
| `--log-dir` | `<work-dir>/logs` | תיקיית לוגים |
| `--workers 8` | `8` | מקביליות אינדוקס central directories |
| `--process-workers 4` | `4` | פריטי מדיה מעובדים במקביל |
| `--json-workers 16` | `16` | מקביליות קריאת JSON sidecars |
| `--upload-workers 16` | `16` | מקביליות העלאות דרך rclone RC |
| `--no-zip-cache` | כבוי | לא להוריד ZIP שלם; לקרוא ב-HTTP ranged |
| `--zip-cache-min-items 3` | `3` | סף פריטים בקבוצת ZIP כדי להוריד אותה למטמון |
| `--upload-json-sidecars` | כבוי | להעלות גם קובצי JSON מקוריים של Takeout |
| `--no-dedupe` | כבוי | לבטל דדופ תוכן |
| `--keep-temp` | כבוי | להשאיר תיקיות זמניות לדיבוג |
| `--notify-webhook URL` | — | POST סיכום ל-webhook (או `PIPELINE_WEBHOOK_URL`) |
| `--video-timeout SEC` | ללא | timeout ל-ffmpeg |
| `--allow-missing-tools` | כבוי | אזהרה במקום כשל אם חסר כלי מסוים |

---

## איך זה עובד

### 1. סריקה ואינדקס ZIP

- **מקור מרוחק:** `rclone lsjson -R` מפרט את קבצי ה-ZIP והקבצים הרופפים. לכל ZIP נטען central directory
  באמצעות קריאות ranged. במצב הרגיל נוצר `rclone serve http --read-only` מקומי על `127.0.0.1:<port>`,
  והקריאות עוברות ב-HTTP Range עם חיבור keep-alive לכל thread (מהיר משמעותית מהפעלת `rclone cat` לכל בקשה).
  אם ה-HTTP reader לא זמין, יש נפילה שקופה ל-`rclone cat --offset/--count`.
- **אינדקס נשמר** ב-`work/zip_index_cache.json` (גרסת סכמה `ZIP_CACHE_VERSION`), כך שהרצות המשך מדלגות
  על קראת central directories מרוחקות (בפועל סריקה של 424 ZIP-ים נמשכת ~5–6 שניות מהמטמון).
- **קבצים לא-מדיה** (HTML, PDF וכו') מדולגים; זיהוי סיומות לפי `IMAGE_EXTS`/`VIDEO_EXTS`.
- **מצב `--dry-run`:** אינו כותב state/logs/tmp, אך קורא אינדקס ומאמת התאמות ומטא-דאטה.

### 2. התאמת JSON של Takeout

`JsonMatcher` בונה אינדקס לפי תיקייה (casefold + NFC) ומדרג מועמדים:
- התאמה מדויקת לשם (`foo.jpg` ↔ `foo.jpg.supplemental-metadata.json` / `foo.jpg.json`) — ניקוד 90–100.
- התאמה לפי שם ללא סיומת / סיומת שונה — 80–94.
- שמות מקוצרים/חתוכים של Takeout — דורשים אישור `title` מתוך ה-JSON (מונע התאמה שגויה בין שמות דומים).
- אם קיימים כמה מועמדים חזקים — `title` מכריע; אחרת נבחר הראשון דטרמיניסטית.
- ה-JSON יכול להימצא ב-ZIP אחר מזה של המדיה; הקריאה מתבצעת דרך אותו HTTP reader (עם cache בזיכרון ל-bytes/lazy parsed).
- קבצי JSON לא נמצאים ב-ZIP? הפייפליין ממשיך בלי מטא-דאטה JSON ומדווח `[warn] no Takeout JSON matched`.

### 3. מטא-דאטה (ExifTool)

- **תאריך:** `photoTakenTime.timestamp` → `DateTimeOriginal` ו-`CreateDate`; לווידאו גם
  `MediaCreateDate`, `TrackCreateDate`, `ContentCreateDate` (ובפועל XMP/QuickTime לפי התמיכה).
  ברירת המחדל היא UTC (`--timestamp-timezone local` משנה זאת להמרה לזמן מקומי).
- **GPS:** נלקח מ-`geoDataExif`, ואם חסר או `(0,0)` — מ-`geoData`. לפני כתיבה מתבצע ניקוי של תגי
  GPS/מיקום קודמים (`-all:GPS*=`, ולווידאו גם `LocationInformation`/`GPSCoordinates`) כדי למנוע סתירות
  מול מיקום מה-container/מקור. ל-MP4/MOV נכתבים גם `Keys:GPSCoordinates` וגם `UserData:LocationInformation`.
- **שימור תגים מקוריים:** לתמונות שהומרו, `-TagsFromFile <source> -All:All -unsafe` מועבר באותה קריאת
  ExifTool שמטמיעה את תאריך/GPS (חוסך קריאה שלמה לכל פריט).
- **אימות:** לאחר הכתיבה מתבצע ExifTool readback (`-j -G1`) והשוואת תאריך/GPS (עם סבילות 1e-4 למעלות).
  כשל אימות מפיל את הפריט הנוכחי בלבד ונרשם ב-`errors.log`.
- **`mtime`:** נקבע ל-`photoTakenTime.timestamp`; אם אין JSON — ל-mtime המקורי של פריט המקור.
- **זיהוי תוכן שגוי (magic sniffing):** Google Takeout לעיתים מייצא קובץ JPEG בשם `.heic` (למשל תמונות
  שעברו עריכה). אחרי ההורדה נבדקים ה-magic bytes; אם `.heic`/`.heif` הוא למעשה JPEG/PNG/WebP/GIF,
  הוא מטופל לפי הסוג האמיתי (המרה ל-WebP, הטמעת מטא-דאטה) במקום להיכשל ב-`Not a valid HEIC`.
  קבצי HEIC אמיתיים (ש-Pillow ללא פלאגין אינו דוחה) נשמרים כמקור עם מטא-דאטה.

### 4. דחיסה

**תמונות** (`compress_image`):
- WebP: Pillow, `quality` (ברירת מחדל 75), `method=6`; תומך בשקיפות (RGBA).
- JPEG: Pillow, `optimize=True, progressive=True`.
- mozjpeg: המרה ל-PPM ואז `cjpeg -quality Q -optimize -progressive`.
- AVIF: `avifenc -c aom --min CRF --max CRF --speed 6 --jobs all -y 420`.
- אוריינטציה: EXIF Orientation מתוקן (transpose) ואיפוס `Orientation=1` בעת הצורך.
- תמונות אנימטיביות (GIF/WebP מונפש) או פורמטים לא נתמכים (למשל HEIC אמיתי) → נשמר המקור עם מטא-דאטה;
  נרשם `compress-fallback` ב-`errors.log` (סוג benign, לא כשל פריט).
- **יעד גודל (ברירת מחדל 1.5MiB):** אם קוד המקור גדול מ-`--max-image-bytes`, `compress_image` מנסה
  קודם איכויות יורדות (q75→65→55→... עם רצפה) ואם צריך מקטין את הרזולוציה בהדרגה (LANCZOS, שמירה על
  יחס גובה-רוחב, עד צלע מינימלית ~480px) עד שהפלט `<= min(max_image_bytes, 95%×מקור)`. אם המקור קטן
  או שווה ליעד — נשמרת התנהגות q75 הרגילה (פלט מתקבל רק אם `<=95%` מהמקור, אחרת נשמר המקור).
  תמונות שכבר `done` עם `out_size` מעל היעד (קבצים בעלי סיומת נתמכת) נכנסות אוטומטית לתור עיבוד מחדש;
  אם הפלט החדש בנתיב אחר (למשל `.jpg`→`.webp`) הקובץ הישן נמחק מ-OneDrive רק לאחר שההעלאה החדשה הצליחה.
  כל פריט תמונה שומר ב-state `output_profile` (`format`, `quality`, `avif_crf`, `max_image_bytes`); אם הפרופיל משתנה,
  תמונות שכבר `done` (מסוגים נתמכים) מעובדות מחדש אוטומטית בריצה הבאה כדי להתאים לפרופיל החדש.
- **כלל 95%:** אם הפלט `> 95%` מהמקור — נזרק, המקור נשמר ומוטמעת בו מטא-דאטה (`kept_original_oversize`).

**וידאו** (`compress_video`):
- CPU: `ffmpeg -c:v libx265|libx264 -preset {preset} -crf {crf} -pix_fmt yuv420p -c:a aac -b:a {bitrate}
  -movflags +faststart`, `-map_metadata 0 -map_chapters 0`, `-tag:v hvc1` ל-x265.
- Docker VAAPI: מריץ `docker run --rm --device /dev/dri --user <uid>:<gid> --group-add <render/video gids>
  -v <work_dir>:<work_dir> --entrypoint ffmpeg takeout-vaapi-ffmpeg:latest` עם
  `hevc_vaapi -rc_mode CQP -qp <qp> -vf format=nv12,hwupload -tag:v hvc1`, AAC 128k, faststart.
- כשל קידוד/פלט ריק/חריגה → נשמר המקור (`kept_original_encode_error`) ונרשמת שגיאה; הריצה ממשיכה.
- פלט מעל 95% מהמקור → נשמר המקור (`kept_original_oversize`).

> **חשוב:** דחיסת תמונות היא **תוכנה (CPU)**, לא חומרה. ל-VAAPI אין קידוד WebP; קידוד JPEG בחומרה היה
> נותן קבצים גדולים יותר ובאיכות נמוכה יותר. VAAPI משמש רק לווידאו HEVC.

### 5. דדופ תוכן

- פריטי ZIP מקבלים `crc` ו-`usize` מה-central directory; המפתח הוא `(size, crc32)`. קבצים מקומיים/רופפים
  (ללא CRC) מקבלים SHA-256.
- לכל קבוצת תוכן זההה נבחר עותק קנוני:
  1. אם קיים פריט שכבר `done` ב-state — הוא נשאר הקנוני (לא נוגעים בהעלאה קודמת).
  2. אחרת — הפריט הראשון לפי המיון הדטרמיניסטי (`rel_path` casefold, `rel_path`, `source_identity`).
- שאר העותקים אינם נכנסים לתור העיבוד; בסוף הריצה הם מסומנים `duplicate_skipped` עם
  `error=duplicate of <canonical>`.
- אם העותק הקנוני נכשל (או אינו קיים), הפייפליין מנסה אוטומטית ("promotion") עותק כפול אחד כקנוני חדש;
  רק אם כולם נכשלו — כולם יישארו `failed` לניסיון חוזר בהרצה הבאה.
- דוגמה מהארכיון שנבדק: 147,642 פריטי מדיה, 125,843 תוכן ייחודי, 21,581 קבוצות כפולות, 21,799 עותקים
  נוספים (~130GB מקור, ~15%) — בעיקר כפולים בין אלבומים/שנים של Google Photos.
- `--no-dedupe` מבטל את הדדופ.

### 6. JSON sidecars

- ברירת המחדל: **לא מעלים** את קובצי ה-JSON של Takeout; המטא-דאטה החשוב (תאריך/GPS וכל התגים המקוריים
  של המדיה) כבר מוטמע במדיה. קובצי JSON של Takeout כוללים מידע נוסף (כותרת, תיאור, אנשים, אלבום, URL)
  אך נפחם זניח (~110MB לכל הארכיון של 147k קבצים).
- `--upload-json-sidecars` מחזיר העלאה של ה-sidecar המקורי ללא שינוי, לצד המדיה (עם אותו מסלול יחסי).

### 7. העלאה, state ואידמפוטנטיות

- **העלאה מרוחקת:** `RcloneRcdClient` מרים `rclone rcd` מקומי על `127.0.0.1:<port>` עם `--rc-no-auth`
  (מקומי בלבד) ומשתמש ב-`operations/mkdir` ו-`operations/copyfile` באמצעות חיבורי HTTP מתמשכים ומרובה threads.
  אם rcd אינו זמין — נפילה ל-`rclone copyto` פר-קובץ.
- **תיקיות יעד:** `ensure_dir` יוצר תיקייה פעם אחת לכל נתיב (עם event לסנכרון בין threads); `operations/copyfile`
  דורש שהתיקייה קיימת מראש.
- **יעד מקומי:** כתיבה ל-`.part` ואז `os.replace`.
- **התנגשות שמות ביעד:** `_resolve_dst_collision` בודק גם `state.dst_owner` וגם הזמנות תוך-ריצה
  (`_reserved_dst`) ומוסיף סיומת `<stem>_<src_ext>_<hash8><ext>` במקרה של התנגשות בין שני מקורות שונים.
- **State (SQLite WAL):** טבלת `items` עם עמודות:
  `item_key, src_path, src_identity, src_size, dst_path, json_src, action, out_size, status, error,
  attempts, run_id, created_at, updated_at`.
  - `item_key = sha256("v1|source_identity|size|crc_or_mtime")`; יציב בין הרצות.
  - סטטוסים: `done`, `failed`, `duplicate_skipped`.
  - פעולות: `compressed`, `kept_original_oversize`, `kept_original_encode_error`, `duplicate_skipped`.
- **Resume:** בהרצה חוזרת `done` מדולג (`skipped_done`), `failed` נכנס מחדש לתור (`prior_attempts+1`),
  `duplicate_skipped` נחשב שוב בעת חישוב הדדופ. מומלץ לא להריץ שני תהליכים במקביל על אותו state/`tmp`.
- **שינוי פרופיל:** אם תשנו למשל מ-WebP ל-JPEG על אותו state, פריטים שכבר `done` ידולגו; יש להשתמש ב-state
  נפרד או להסיר רשומות מה-state (מתועד גם ב-`README`/קוד).

### 8. שגיאות, סיכום והתראות

- כל פריט עטוף ב-`try/except`; כשל פריט לא עוצר את הריצה.
- קבצי לוג (תחת `--log-dir`, ברירת מחדל `work/logs/`):
  - `pipeline.log` — לוג הריצה (גם stdout).
  - `errors.log` — שורה לכל שגיאה עם timestamp UTC, `run`, `stage`, `src`, `error`.
  - `last_summary.json` / `last_summary.txt` — סיכום הריצה האחרונה.
- סיכום כולל: processed/skipped_done/duplicates_skipped/failed, compressed/kept_original, missing_json,
  bytes_in/out/saved, by_type, failures ראשונים, elapsed, state_stats.
- **Webhook:** `--notify-webhook` או `PIPELINE_WEBHOOK_URL`; טוקן אופציונלי ב-`PIPELINE_WEBHOOK_TOKEN`
  (`Authorization: Bearer`).
- **Email (אופציונלי):** `PIPELINE_SMTP_HOST`, `PIPELINE_SMTP_PORT` (ברירת מחדל 587), `PIPELINE_SMTP_USER`,
  `PIPELINE_SMTP_PASS`, `PIPELINE_EMAIL_FROM`, `PIPELINE_EMAIL_TO` (מופרד בפסיקים),
  `PIPELINE_SMTP_STARTTLS` (`0` לכיבוי).
- כשל בהתראה נרשם כ-warning ואינו מפיל ריצה.

---

## ביצועים ובנצ'מרקים

### צווארי בקבוק שנמצאו ותיקונם

| בעיה | מדידה | פתרון |
|---|---|---|
| 6 פעולות `rclone` פר פריט (~3–4s כל אחת) | ~30s לפריט, ~2 תמונות/דקה | מטמון ZIP מקומי + HTTP keep-alive ל-JSON + `rclone rcd` |
| הורדת ZIP שלם לכל קבוצה | 2.0–2.15GB ב-~59–61s (~35MB/s) | הורדה פעם אחת לקבוצה, חילוץ מקומי, prefetch של ה-ZIP הבא, מחיקה בסוף |
| העלאות סדרתיות | `copyfile` ב-worker אחד ~0.57 קבצים/s | 16 upload workers → ~9–13 קבצים/s |
| JSON sidecars מפוזרים ב-ZIP אחרים | `rclone cat` ~2.4 קבצים/s ב-8 workers | HTTP reader + 16 workers + prefetch חלון |
| תמונות CPU-bound | WebP method 6 ~2s לתמונת 12MP; 4 workers | `--process-workers`; אופציה `method=4` (מהיר ~30–40%, פוגע מעט בגודל) |
| וידאו CPU איטי | x265 ~0.09–0.19x realtime | VAAPI Docker ~2.3x realtime (פי ~25–30) |
| כפילויות מאלבומים | ~21.8k עותקים כפולים, ~130GB | דדופ לפי size+CRC לפני עיבוד |

### סיכום תוצאות (פירוט מלא ב-[docs/BENCHMARKS.md](docs/BENCHMARKS.md))

**תמונות** (ללא שינוי בפרופיל; כלל 95% שומר מקור כשהפלט גדול):

| דוגמה | WebP q85 | mozjpeg q85 | AVIF crf28 |
|---|---|---|---|
| 20230302_195927.jpg (2.2MB) | 337,784 B (84.6%), SSIM 0.9806, 1.8s | 570,506 B (74.1%), SSIM 0.9874, 1.0s | 143,153 B (93.5%), SSIM 0.9763, 1.6s (איטי בסביבה אחרת עד ~38s) |
| IMG_20220214_090153.jpg (2.5MB) | 1,828,162 B (26.3%), SSIM 0.9827, 4.5s | 2,082,942 B (16.1%), SSIM 0.9914, 2.3s | 958,225 B (61.4%), SSIM 0.9738 |
| IMG_20220215_105704.jpg (0.5MB) | 500,450 B (גדול מהמקור → נשמר מקור) | 566,870 B (גדול → נשמר מקור) | 263,001 B (46.3%) |

- **WebP q85** (הטבלה ההיסטורית; ברירת המחדל בפייפליין כעת q75, ראו השוואת q75 למעלה) הוא איזון טוב בין גודל/איכות/מהירות; **mozjpeg** מתאים כשרוצים פלט JPEG
  תואם; **AVIF** נותן הקטנה מקסימלית אך איטי משמעותית ולא תמיד תואם בתצוגות מקדימות.

**jpegli vs mozjpeg vs WebP (בדיקה חדשה, 7 תמונות אמיתיות — פירוט מלא ב-[docs/BENCHMARKS.md](docs/BENCHMARKS.md)):**

| Variant | ממוצע גודל (7 תמונות) | חיסכון ממוצע מול מקור | SSIM ממוצע | PSNR ממוצע | זמן קידוד ממוצע |
|---|---:|---:|---:|---:|---:|
| WebP q75 (נוכחי) | **0.84MB** | 54.6% | 0.9702 | 41.17 | 3.01s |
| WebP q80 | 1.03MB | 42.9% | 0.9759 | 42.31 | 3.97s |
| WebP q85 | 1.27MB | 27.2% | 0.9811 | 43.61 | 3.94s |
| mozjpeg q85 | 1.43MB | 8.9% | 0.9929 | 46.97 | 1.79s |
| jpegli q85 | 1.53MB | 4.8% | 0.9932 | 48.52 | **0.47s** |
| jpegli q75 | 1.19MB | 21.5% | 0.9862 | 45.29 | 0.45s |

- **WebP q75 עדיין הקטן ביותר בכל 7 הדוגמאות** (ממוצע 0.84MB), אבל איטי יותר בקידוד וה-SSIM/PSNR נמוכים יותר.
- **jpegli** מהיר מאוד (ממוצע 0.47s, פי ~6 מ-WebP method=6) ואיכות גבוהה, תואם JPEG מלא; גודלו דומה ל-mozjpeg q85.
- `cjpegli` מותקן תחת `tools/bin/cjpegli`; תמיכה אפשרית בעתיד כ-`--image-format jpegli` (כולל לולאת יעד 1.5MiB).

**וידאו** (HEVC + AAC 128k, 20.5s 1080p30 17Mbps sample):

| פרופיל | גודל פלט | חיסכון | זמן קידוד | x realtime | SSIM |
|---|---:|---:|---:|---:|---:|
| x265 CRF 23 (CPU) | 28.3MB | 36.2% | 237.1s | 0.09x | 0.9642 |
| x265 CRF 26 (CPU) | 19.8MB | 55.2% | 217.5s | 0.09x | 0.9562 |
| **VAAPI QP 30** | 23.4MB | 47.3% | **8.9s** | **2.32x** | 0.9589 |
| VAAPI QP 32 | 17.9MB | 59.7% | 7.2s | 2.86x | 0.9517 |

- VAAPI QP 30 מהיר פי ~25–30 מ-x265 CPU, עם גודל קטן מ-CRF 23 ואיכות דומה.
- קובץ 2.7GB אמיתי דחס ל-516.9MB (~19%) תוך ~13 דקות (כולל קידוד VAAPI והורדה/העלאה).
- **המלצה לארכיון גדול:** `--video-backend docker-vaapi --vaapi-qp 30 --image-format webp --image-quality 75`.

### מדדי הארכיון האמיתי (נכון להרצה שנבדקה)

- 424 קובצי ZIP, 909.9GB מקור (147,645 קבצי מדיה: ~135k תמונות 203.5GB, ~12.3k וידאו 698GB, 3 רופפים).
- OneDrive פנוי התחלתי: ~942GB (מתוך ~1.10TB); צפי פלט סופי: ~430–570GB אחרי דחיסה ודדופ (תלוי ביחס
  הדחיסה של הווידאו; במקרה הגרוע אם רוב הווידאו נשמר כמקור — ~850GB, עדיין נכנס).
- אחרי אופטימיזציה: קצב תמונות ~11–13 לדקה (פי ~6 מ-2 לדקה); ETA כולו ~ימים בודדים עד ~8–10 ימים
  בהתאם להרכב הווידאו/תמונות (רוב הזמן בקידוד תוכנה של תמונות וקידוד VAAPI של וידאו).

---

## ניטור, ntfy והתראות

### `monitor_status.py` — ניטור מאוחד (סטטוס שעתי + watchdog)

סקריפט אחד (קריאה בלבד של state/logים) משמש גם לדוח סטטוס וגם כ-watchdog מתוזמן:

```bash
cd ~/takeout-pipeline
python3 monitor_status.py --cron          # מצב cron: בדיקות כל 10 דקות + דוח שעתי 10-22 + התראות ntfy
python3 monitor_status.py                 # דוח טקסטואלי מלא עכשיו
python3 monitor_status.py --ntfy          # דוח מלא + שליחה מיידית ל-ntfy
python3 monitor_status.py --json          # פלט JSON למכונות
python3 monitor_status.py --no-onedrive   # דילוג על rclone about (מהיר יותר)
```

**מצב `--cron`** (זה מה שמותקן ב-crontab, כל 10 דקות):
- בכל ריצה בודק תקלות חמורות ושולח ntfy *רק אם יש בעיה*:
  - התהליך אינו רץ ונותרו פריטים,
  - התהליך חי אך אין התקדמות (לא הושלם/נכשל אף פריט) יותר מ-`--no-progress-minutes` (ברירת מחדל 45),
  - שורות שגיאה חמורות חדשות ב-`errors.log` (offsett מצטבר; מדלג על fallbackים תמימים),
  - מקום דיסק נמוך מ-`--disk-min-gb` (ברירת מחדל 3GB),
  - סיום ריצה — פעם אחת נשלח הסיכום הסופי (`last_summary.txt`) גם מחוץ לשעות 10–22.
- **בשעות 10:00–22:00 (שעון ישראל), פעם בשעה** (slot ייחודי לפי שעה), נשלח דוח סטטוס מלא ל-ntfy —
  גם אם הכול תקין — בדיוק כמו הבדיקה השעתית הקודמת, אך **ללא מודל שפה**.
- **קריאה למודל שפה רק בתקלה אמיתית:** אם יש התראת בעיה (תהליך מת/אין התקדמות/שגיאה חמורה), הסקריפט
  מפעיל ברקע `opencode run --session <session> --auto "<התראה + הוראות>"` (עם cooldown של 30 דקות
  בין קריאות, `--llm-cooldown-minutes`) כדי שה-agent יבדוק, ינסה לתקן/להפעיל מחדש וידווח. אין קריאות
  קריאות LLM שגרתיות. אפשר לבטל עם `--no-llm` או לשנות סשן עם `--llm-session`.
- מצב/cooldowns/offset נשמרים ב-`work/watchdog_state.json`; פלט cron נכתב ל-`work/logs/watchdog.log`,
  ופלט קריאות ה-LLM ל-`work/logs/watchdog_llm.log`.

הדוח (מלא/שעתי) כולל:
- האם התהליך/tmux/rclone rcd/serve חיים.
- התקדמות: `[item X/Y]` מהלוג, `done`, `duplicate_skipped`, `failed` מה-state.
- קצב בשעה האחרונה (תמונות/וידאו) ו-ETA גס.
- שגיאות בשעה האחרונה: חמורות מול `fallback-benign` (למשל GIF/אנימציה/HEIC אמיתי שנשמרו כמקור);
  סה״כ `errors.log` וכשלים חדשים ב-state (מחושב מתחילת הריצה הנוכחית).
- מקום פנוי בדיסק, גודל `zipcache`/`tmp`, מקום פנוי ב-OneDrive (`rclone about`) ונפח שהועלה.
- התראות ופעולות מומלצות (תהליך מת, דיסק נמוך, שגיאות חמורות, JSON unexpectedly ב-state).

### השהיה אוטומטית במכסת Google Drive

כשה-API של Google Drive מחזיר `403 downloadQuotaExceeded` (מכסת הורדה יומית/לפי קובץ), `monitor_status.py --cron`
תומך בקובץ השהיה `work/quota_pause.json`:
- בזמן השהיה (`now < resume_at`) אין התראות "תהליך מת" ואין קריאות LLM; עדיין נשלח דוח שעתי 10–22 עם ציון "מושהה".
- לאחר `resume_at` הסקריפט בודק קריאת range קטנה (`quota_probe`); אם המכסה חזרה — מפעיל מחדש את tmux `takeout-full`,
  מעדכן את `work/last_run_log.txt` ושולח ntfy; אם עדיין מוגבל — דוחה את הבדיקה ב-30 דקות (עם התראה מרוסנת).
- `HttpRangeReader` מריץ את `rclone serve http` עם `--vfs-read-chunk-size 1M --vfs-read-chunk-size-limit 4M`
  כדי לא להוריד chunks של 128MB עבור קריאות JSON קטנות (שמכלות את מכסת Download של Drive).

### הגדרת ntfy

הסקריפט קורא קונפיגורציה (ללא הדפסה) מ-`~/.config/takeout-pipeline/ntfy.env` או `work/ntfy.env`
(או משתני סביבה עם אותם שמות):

```ini
# chmod 600 מומלץ
NTFY_URL=https://ntfy.sh/your-private-topic
# או:
# NTFY_SERVER=https://ntfy.sh
# NTFY_TOPIC=your-private-topic
# NTFY_TOKEN=tk_...        # אופציונלי (Bearer)
```

הודעת ntfy נשלחת ב-POST עם `Title`, `Tags`, `Priority`; אם אין הגדרה — הסקריפט מדפיס הודעה
`ntfy not configured` ואינו נכשל.

### התקנת ה-cron (מאוחד)

```cron
*/10 * * * * cd /path/to/takeout-pipeline && /usr/bin/python3 monitor_status.py --cron >> work/logs/watchdog.log 2>&1
```

- ריצה זו מכסה גם את הדוח השעתי (10–22) וגם את ההתראות (כל 10 דקות) — אין צורך באוטומציית OpenCode נפרדת.
- בסיום הריצה הדוח השעתי מפסיק (הסקריפט שולח סיכום סופי פעם אחת, ואז שותק כשאין התראות).
- הסקריפט אינו חושף טוקנים/קונפיג. אין לשמור קובצי `ntfy.env`/`.podcast.env` ב-git (ראה `.gitignore`).

---

## בדיקות

```bash
python3 -m py_compile takeout_pipeline.py monitor_status.py
python3 -m unittest discover -s tests -v
```

בדיקות קיימות (15):
- `tests/test_pipeline.py`: התאמת JSON (סיומות, `.supplemental-metadata.json`, עברית/תווים מיוחדים,
  שמות מקוצרים, מניעת התאמות שגויות, `geoDataExif`/`geoData`/0,0), ניקוי GPS סותר ו-QuickTime location.
- `tests/test_e2e_local.py`: E2E מקומי מלא (WebP + x265 סינתטי), כלל 95% ושמירת מקור, קובץ פגום → fallback,
  אימות מטא-דאטה/`mtime`, אי-שינוי מקור, אידמפוטנטיות, dry-run ללא שינויים, JSON ב-ZIP נפרד,
  דדופ תוכן (CRC/זהות), ו-JPEG בשם `.heic` (magic sniffing).

---

## מבנה הפרויקט

```
takeout-pipeline/
├── takeout_pipeline.py     # הפייפליין הראשי (CLI, סריקה, JSON, ExifTool, דחיסה, דדופ, העלאה, state)
├── monitor_status.py       # ניטור מאוחד: דוח שעתי + watchdog + קריאת LLM רק בתקלה
├── check_env.sh            # בדיקת סביבה/כלים (לא מדפיס טוקנים)
├── README.md
├── docs/
│   ├── BENCHMARKS.md       # בנצ'מרקים תמונות/וידאו + SSIM/PSNR
│   └── benchmark_results.json
├── tests/
│   ├── test_pipeline.py    # יחידה: JSON/GPS/metadata
│   └── test_e2e_local.py   # E2E מקומי, דדופ, HEIC שגוי
├── tools/                  # (לא ב-git) כלים מקומיים: ffmpeg, exiftool, avifenc, cjpeg
└── work/                   # (לא ב-git) state.sqlite, logs, zip_index_cache, tmp, zipcache
```

- `work/` יכיל נתוני ריצה; אין להעלות אותו ל-git (state/logים/cache/מדיה זמנית).
- `tools/` מכיל בינאריים שהורדו; יש להתקין לפי הסעיף למעלה או לשמור מחוץ ל-git.

---

## פתרון תקלות ומגבלות

| סימפטום | סיבה סבירה | טיפול |
|---|---|---|
| `rclone rc ... Connection refused` | תהליך `rclone rcd` נפל/נעצר עם התהליך | הפייפליין מפעיל מחדש rcd בניסיון חוזר; אם הרבה פריטים נכשלו — הפעילו מחדש; `failed` ינוסו שוב |
| `Not a valid HEIC (looks more like a JPEG)` | Takeout תייג JPEG כ-`.heic` | תוקן ב-magic sniffing; פריטים שנכשלו ינוסו בהרצה הבאה |
| `insufficient free disk space` | דיסק מקומי מלא (נדרש ~`2×size+100MB` לכל פריט + מקום ל-ZIP cache) | פנו מקום; הורידו `--zip-cache-min-items`/השתמשו ב-`--no-zip-cache`; הפייפליין משתמש ב-`DiskSpaceGuard` וממתין/נכשל בטוח |
| פריטי HEIC נשמרים כמקור | Pillow ללא פלאגין HEIC | נשמר המקור עם מטא-דאטה (אם exiftool תומך); אפשר `--image-format avif`? לא — HEIC decode עדיין דורש פלאגין; אין אובדן |
| תמונות איטיות (~2s לתמונה 12MP) | WebP method=6 ב-CPU | `--process-workers` גדול יותר; אופציה עתידית method=4 (~30–40% מהיר, קובץ גדול בכמה אחוזים) |
| AVIF איטי מאוד | libaom CPU | השתמשו ב-WebP q75 או mozjpeg; AVIF רק לחיסכון מקסימלי |
| `rclone about onedrive` איטי/נכשל | רשת/הרשאות | `monitor_status.py --no-onedrive`; בדקו `rclone lsd onedrive:` |
| הרצה כפולה/state נעול | שני תהליכים על אותו `state.sqlite`/`tmp` | הרצה אחת בלבד; השתמשו ב-`--state`/`--work-dir` נפרדים |
| רוצים לשנות פרופיל | פריטים `done` מדולגים | השתמשו ב-state נפרד או הסירו רשומות מה-state (בזהירות) |
| נגמר המקום ב-OneDrive | הערכה: ~430–570GB צפוי, גרוע ~850GB | דדופ פעיל; ניתן להקטין איכות/להשתמש ב-AVIF; עקבו אחרי `rclone about onedrive:` |

### מגבלות ידועות

- דחיסת תמונות בתוכנה בלבד (ל-VAAPI אין WebP).
- Pillow 10.2 ללא פלאגין HEIC אינו ממיר HEIC אמיתי; הקובץ נשמר עם מטא-דאטה.
- קידוד VAAPI עשוי להיות תלוי-דגם/דרייבר; יש לבדוק `vainfo` בתוך המכולה.
- `--upload-json-sidecars` אינו ברירת מחדל; מי שצריך את ה-sidecar המקורי יפתח את הדגל.
- הפייפליין אינו מבצע server-side copy או מחיקה ב-OneDrive; דדופ הוא אופטימיזציית עיבוד/העלאה בלבד
  (עם `--no-dedupe` אפשר לשחזר התנהגות שמרה על כל נתיב).
- ה-stateschema תואם לאחור; שינוי `item_key`/`ZIP_CACHE_VERSION` יחייב טיפול/מיגרציה.

---

## החלטות תכנון ולקחים

1. **לא להוריד ZIP שלם לכל קובץ:** Takeout מפזר קבצים על פני ZIP-ים גדולים (עד ~2.15GB). הורדת ZIP פעם
   אחת לקבוצת עבודה (עם prefetch של הבא בתור) הפכה IO אקראי יקר לקריאה מקומית מהירה.
2. **`rclone` per-process overhead הוא האויב:** כל `rclone` חדש עולה שניות; `rclone rcd` + connection reuse
   + HTTP range reader מורידים את זה משמעותית.
3. **JSON אינו בהכרח לצד המדיה:** Takeout שם sidecars ב-ZIP אחרים; לכן prefetch מרובה-חוטים של JSON חיוני,
   במיוחד כשיש 16 workers והמטא-דאטה נדרש לפני כל פריט.
4. **דדופ לפי CRC+גודל מ-central directory כמעט בחינם:** בלי לקרוא את התוכן; לקבצים מקומיים SHA-256.
   חשוב להעדיף `done` קיים כקנוני כדי לא לשכפל/למחוק עבודה קודמת.
5. **95% הוא כלל בטיחות, לא הצעה:** הוא מונע הגדלת נפח בקובצי מקור שכבר דחוסים (למשל JPEG קטן/HEIC).
6. **ExifTool הוא חלק מהנתיב הקריטי:** שילוב `-TagsFromFile` עם כתיבת תאריך/GPS לקריאה אחת, ואימות
   נפרד, חוסך זמן בלי לוותר על בטיחות.
7. **GPS סותר הוא באג שקט:** תמונות/סרטונים מגיעים לעיתים עם GPS מה-container/מצלמה שאינו תואם ל-JSON;
   ניקוי תגים ישנים לפני כתיבה + אימות פתרו זאת.
8. **Takeout אינו תמיד מה שהוא אומר:** `.heic` שהוא בעצם JPEG; זיהוי magic bytes פתר 128 כשלים חד-פעמיים
   בארכיון אמיתי.
9. **ניטור חיוני לארכיון של ימים:** `monitor_status.py` מפריד בין כשלים אמיתיים ל-fallbackים תמימים,
   מחשב קצב/ETA, מתריע על דיסק/תהליך מת, ומאפשר אוטומציה שעתית עם ntfy.

---

## רישיון

אין רישיון מוגדר בפרויקט זה נכון לעכשיו; הוסיפו `LICENSE` לפי הצורך לפני פרסום ציבורי.
