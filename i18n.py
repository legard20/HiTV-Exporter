from __future__ import annotations

import os
from typing import Dict

from PySide6.QtCore import QSettings

from paths import is_frozen, resolve_runtime_data_dir

SETTINGS_ORG = "HiTVExporter"
SETTINGS_APP = "HiTVExporter"


def _open_qsettings(org: str = SETTINGS_ORG, app: str = SETTINGS_APP) -> QSettings:
    """
    When running as a portable frozen `.exe` (with default org/app), store settings in
    `<exe_dir>/data/settings.ini` so the entire build is 100% portable.
    """
    if is_frozen() and org == SETTINGS_ORG and app == SETTINGS_APP:
        ini_path = os.path.join(resolve_runtime_data_dir(ensure_exists=True), "settings.ini")
        return QSettings(ini_path, QSettings.IniFormat)
    return QSettings(org, app)


def load_saved_language() -> str:
    """Load persisted UI language ('en' or 'ar') from QSettings."""
    val = str(_open_qsettings().value("ui_language", "en") or "en").lower()
    return "ar" if val.startswith("ar") else "en"


def save_language(lang: str) -> None:
    """Persist UI language ('en' or 'ar') into QSettings."""
    norm = "ar" if (lang or "").lower().startswith("ar") else "en"
    qs = _open_qsettings()
    qs.setValue("ui_language", norm)
    qs.sync()


def _parse_bool_setting(val: object, default: bool = False) -> bool:
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    return str(val).strip().lower() in ("1", "true", "yes", "on")


def load_app_settings(org: str = SETTINGS_ORG, app: str = SETTINGS_APP) -> Dict[str, object]:
    """Load persisted user preferences (language, container format, audio mode, auto-sync, auto-identify)."""
    qs = _open_qsettings(org, app)
    lang = str(qs.value("ui_language", "en") or "en").lower()
    fmt = str(qs.value("container_ext", "mkv") or "mkv").lower()
    audio = str(qs.value("audio_mode", "copy") or "copy").lower()
    auto_sync = _parse_bool_setting(qs.value("auto_sync_subs", False), default=False)
    auto_id = _parse_bool_setting(qs.value("auto_identify_titles", True), default=True)
    return {
        "ui_language": "ar" if lang.startswith("ar") else "en",
        "container_ext": "mp4" if fmt == "mp4" else "mkv",
        "audio_mode": "enhanced" if audio == "enhanced" else "copy",
        "auto_sync_subs": auto_sync,
        "auto_identify_titles": auto_id,
    }


def save_app_settings(
    ui_language: str,
    container_ext: str,
    audio_mode: str,
    auto_sync_subs: bool,
    auto_identify_titles: bool = True,
    org: str = SETTINGS_ORG,
    app: str = SETTINGS_APP,
) -> None:
    """Persist user preferences into QSettings (portable INI when frozen)."""
    qs = _open_qsettings(org, app)
    qs.setValue("ui_language", "ar" if (ui_language or "").lower().startswith("ar") else "en")
    qs.setValue("container_ext", "mp4" if (container_ext or "").lower() == "mp4" else "mkv")
    qs.setValue("audio_mode", "enhanced" if (audio_mode or "").lower() == "enhanced" else "copy")
    qs.setValue("auto_sync_subs", bool(auto_sync_subs))
    qs.setValue("auto_identify_titles", bool(auto_identify_titles))
    qs.sync()


STRINGS: Dict[str, Dict[str, str]] = {
    "window_title": {
        "en": "HiTV Exporter — Dual-Mode Offline Media Studio",
        "ar": "مستخرج HiTV — استوديو استخراج الوسائط بدون إنترنت",
    },
    "brand_title": {
        "en": "HiTV Exporter",
        "ar": "مستخرج HiTV",
    },
    "brand_sub": {
        "en": "Read-Only ADB",
        "ar": "قراءة فقط عبر ADB",
    },
    "disconnected_badge": {
        "en": "● Disconnected — No Device",
        "ar": "● غير متصل — لا يوجد جهاز",
    },
    "mode_disconnected": {
        "en": "DISCONNECTED",
        "ar": "غير متصل",
    },
    "mode_root": {
        "en": "ROOT MODE",
        "ar": "وضع الروت",
    },
    "mode_nonroot": {
        "en": "NON-ROOT MODE",
        "ar": "وضع بدون روت",
    },
    "mode_unauthorized": {
        "en": "UNAUTHORIZED",
        "ar": "غير مصرح",
    },
    "unauthorized_badge": {
        "en": "● Unauthorized — Check Device Screen",
        "ar": "● غير مصرح — راجع شاشة الهاتف",
    },
    "btn_scan": {
        "en": "Scan Device",
        "ar": "فحص الجهاز",
    },
    "btn_scanning": {
        "en": "Scanning…",
        "ar": "جارٍ الفحص",
    },
    "btn_browse": {
        "en": "Browse",
        "ar": "استعراض",
    },
    "btn_open": {
        "en": "Open",
        "ar": "فتح",
    },
    "btn_settings": {
        "en": "⚙ Settings",
        "ar": "⚙ الإعدادات",
    },
    "settings_title": {
        "en": "Settings — HiTV Exporter",
        "ar": "الإعدادات — مستخرج HiTV",
    },
    "settings_grp_general": {
        "en": "Language & Export Defaults",
        "ar": "اللغة وإعدادات الاستخراج",
    },
    "settings_lbl_lang": {
        "en": "Interface Language:",
        "ar": "لغة الواجهة:",
    },
    "settings_lbl_format": {
        "en": "Output Format:",
        "ar": "صيغة الملف:",
    },
    "settings_lbl_audio": {
        "en": "Audio Processing:",
        "ar": "معالجة الصوت:",
    },
    "settings_lbl_subs": {
        "en": "Subtitles:",
        "ar": "الترجمة:",
    },
    "settings_grp_tools": {
        "en": "External Tool Paths (ADB & FFmpeg)",
        "ar": "مسارات الأدوات الخارجية (ADB و FFmpeg)",
    },
    "settings_grp_diag": {
        "en": "Troubleshooting & Diagnostics",
        "ar": "استكشاف الأخطاء والتشخيص",
    },
    "btn_audio_copy": {
        "en": "Original Copy (-c:a copy · Zero Delay)",
        "ar": "نسخ أصلي (افتراضي · بدون أي تأخير للصوت)",
    },
    "btn_audio_enhanced": {
        "en": "Enhanced Audio (Dynaudnorm + 256k AAC)",
        "ar": "صوت محسّن (موازنة مستوى الصوت + 256k AAC)",
    },
    "btn_auto_sync": {
        "en": "Auto-Sync Subtitles (ffsubsync)",
        "ar": "مزامنة تلقائية للترجمة (ffsubsync)",
    },
    "chk_auto_identify_titles": {
        "en": "Auto-Identify Movie & Series Titles from Subtitles (Non-Root)",
        "ar": "التعرف التلقائي على أسماء الأفلام والمسلسلات من الترجمة (بدون روت)",
    },
    "desc_auto_identify_titles": {
        "en": "Queries extracted show/movie names against external metadata APIs (Wikipedia, TVMaze, Jikan) to resolve official titles & seasons. Disable anytime for strictly offline naming.",
        "ar": "يبحث عن أسماء الأفلام والمسلسلات المستخرجة عبر واجهات البيانات الخارجية (Wikipedia و TVMaze و Jikan) لتحديد العناوين والمواسم الرسمية. يمكنك إيقافه في أي وقت للعمل بدون إنترنت بالكامل.",
    },
    "tip_auto_identify_titles": {
        "en": "Queries extracted show/movie titles against external metadata APIs (Wikipedia, TVMaze, Jikan) in the background and caches results locally. Disable anytime for offline-only naming.",
        "ar": "يبحث في الخلفية عن أسماء الأفلام والمسلسلات عبر واجهات البيانات الخارجية (Wikipedia و TVMaze و Jikan) ويحفظ النتائج محلياً. يمكنك إيقافه في أي وقت.",
    },
    "btn_diagnostics": {
        "en": "Export Diagnostics (.zip)",
        "ar": "تصدير ملف التشخيص (.zip)",
    },
    "btn_fetch_titles": {
        "en": "Fetch Real Titles",
        "ar": "جلب الأسماء الحقيقية",
    },
    "btn_select_all": {
        "en": "Select All",
        "ar": "تحديد الكل",
    },
    "btn_deselect_all": {
        "en": "Deselect All",
        "ar": "إلغاء التحديد",
    },
    "btn_scan_connected": {
        "en": "Scan Connected Device",
        "ar": "فحص الجهاز المتصل",
    },
    "btn_logs_show": {
        "en": "Logs ▴",
        "ar": "السجل ▴",
    },
    "btn_logs_hide": {
        "en": "Logs ▾",
        "ar": "السجل ▾",
    },
    "btn_copy_logs": {
        "en": "Copy Logs",
        "ar": "نسخ السجل",
    },
    "btn_clear": {
        "en": "Clear",
        "ar": "مسح",
    },
    "btn_cancel": {
        "en": "Cancel",
        "ar": "إلغاء",
    },
    "btn_export": {
        "en": "Export Selected",
        "ar": "استخراج المحدد",
    },
    "btn_open_exported_folder": {
        "en": "📂 Open Exported Folder",
        "ar": "📂 فتح مجلد الملفات",
    },
    "btn_open_file_compact": {
        "en": "📂 Open",
        "ar": "📂 فتح",
    },
    "btn_sync_subs": {
        "en": "🔄 Sync Subs",
        "ar": "🔄 مزامنة الترجمة",
    },
    "btn_sync_local_file": {
        "en": "🔄 Sync Local Video File(s)...",
        "ar": "🔄 مزامنة ترجمة ملفات فيديو على الكمبيوتر...",
    },
    "tip_sync_subs": {
        "en": "Sync embedded subtitles in this exported file to its audio waveform (offline on disk, no re-download).",
        "ar": "مزامنة ملفات الترجمة المدمجة في هذا الفيديو مع موجة الصوت (على الجهاز مباشرة دون إعادة التحميل).",
    },
    "tip_sync_local_file": {
        "en": "Pick one or more previously exported .mkv / .mp4 files on your PC to auto-sync their embedded subtitles.",
        "ar": "اختيار ملف أو أكثر (.mkv أو .mp4) تم استخراجها مسبقاً لمزامنة الترجمة المدمجة فيها تلقائياً.",
    },
    "sync_subs_running": {
        "en": "Syncing subtitles ({i}/{n}): {name}...",
        "ar": "جارٍ مزامنة الترجمة ({i}/{n}): {name}...",
    },
    "sync_subs_done": {
        "en": "Subtitle sync complete: {ok}/{total} file(s) synced cleanly.",
        "ar": "اكتملت مزامنة الترجمة: تم تحديث {ok} من {total} ملف بنجاح.",
    },
    "btn_preview_subs": {
        "en": "Preview Subs",
        "ar": "معاينة الترجمة",
    },
    "btn_add_sub": {
        "en": "+ Sub",
        "ar": "إضافة ترجمة",
    },
    "btn_identify_season": {
        "en": "Identify Season",
        "ar": "تحديد الموسم",
    },
    "btn_episodes": {
        "en": "Episodes ({n}) {arrow}",
        "ar": "الحلقات ({n}) {arrow}",
    },
    "btn_close": {
        "en": "Close",
        "ar": "إغلاق",
    },
    "btn_save": {
        "en": "Save",
        "ar": "حفظ",
    },
    "chk_show_incomplete": {
        "en": "Show In-Progress / Queued ({n})",
        "ar": "إظهار قيد التحميل والانتظار ({n})",
    },
    "search_placeholder": {
        "en": "Filter movies & series by title or ID",
        "ar": "تصفية الأفلام والمسلسلات بالاسم أو المعرّف",
    },
    "output_placeholder": {
        "en": "Export destination folder",
        "ar": "مجلد حفظ الملفات",
    },
    "card_title_placeholder": {
        "en": "Enter movie or series title",
        "ar": "أدخل اسم الفيلم أو المسلسل",
    },
    "season_badge": {
        "en": "Season {n}",
        "ar": "الموسم {n}",
    },
    "series_pill": {
        "en": "SERIES · {n} EPS",
        "ar": "مسلسل · {n} حلقة",
    },
    "movie_pill": {
        "en": "MOVIE",
        "ar": "فيلم",
    },
    "ep1_opening_prefix": {
        "en": "Ep 1 Opening (Post-OP): ",
        "ar": "بداية الحلقة 1 (بعد الشارة): ",
    },
    "movie_opening_prefix": {
        "en": "Opening: ",
        "ar": "البداية: ",
    },
    "log_header": {
        "en": "Live Activity & FFmpeg Remux Log",
        "ar": "سجل النشاط المباشر ومعالجة FFmpeg",
    },
    "idle": {
        "en": "Idle",
        "ar": "جاهز",
    },
    "selected_summary": {
        "en": "Selected: {n} item(s) · {size}",
        "ar": "المحدد: {n} عنصر · {size}",
    },
    "stats_connect_prompt": {
        "en": "Connect your Android phone or tablet and click 'Scan Device'",
        "ar": "وصّل هاتفك أو جهازك اللوحي عبر USB ثم اضغط «فحص الجهاز»",
    },
    "stats_disconnected": {
        "en": "Disconnected — plug in an Android device via USB Debugging",
        "ar": "غير متصل — وصّل جهاز أندرويد مع تفعيل تصحيح USB",
    },
    "stats_connected_ready": {
        "en": "Connected: {model} (Android {ver} · {mode}) — click 'Scan Device'",
        "ar": "متصل: {model} (أندرويد {ver} · {mode}) — اضغط «فحص الجهاز»",
    },
    "stats_zero_downloads": {
        "en": "0 offline downloads found in HiTV",
        "ar": "لم يتم العثور على تنزيلات في تطبيق HiTV",
    },
    "stats_found": {
        "en": "Found {series} Series · {movies} Movie(s) ({items} items · {size}{hidden})",
        "ar": "تم العثور على {series} مسلسل · {movies} فيلم ({items} عنصر · {size}{hidden})",
    },
    "stats_hidden_incomplete": {
        "en": " · {n} incomplete/queued hidden",
        "ar": " · {n} قيد التحميل/الانتظار مخفي",
    },
    "progress_ready_titles": {
        "en": "Ready — {n} title(s) on {model}. Select items and click Export.",
        "ar": "جاهز — {n} عمل على {model}. حدد ما تريد ثم اضغط «استخراج المحدد».",
    },
    "progress_scanning_adb": {
        "en": "Connecting to ADB daemon...",
        "ar": "جارٍ الاتصال بخدمة ADB...",
    },
    "progress_cancelling": {
        "en": "Cancelling export...",
        "ar": "جارٍ إلغاء الاستخراج...",
    },
    "progress_preview_loading": {
        "en": "Reading subtitle preview for '{title}'...",
        "ar": "جارٍ قراءة معاينة الترجمة لـ «{title}»...",
    },
    "progress_preview_loaded": {
        "en": "Subtitle preview loaded.",
        "ar": "تم تحميل معاينة الترجمة.",
    },
    "progress_identifying_season": {
        "en": "Identifying season for '{q}' (Jikan + TVMaze 3-zone analysis)...",
        "ar": "جارٍ تحديد الموسم لـ «{q}» عبر Jikan و TVMaze...",
    },
    "empty_title_ready": {
        "en": "Ready to Scan Connected Android Device",
        "ar": "جاهز لفحص جهاز أندرويد المتصل",
    },
    "empty_title_connected": {
        "en": "Connected: {model}",
        "ar": "متصل: {model}",
    },
    "empty_desc_connected": {
        "en": "Android {ver} · {mode} detected automatically.\nClick 'Scan Connected Device' to index offline HiTV movies & series.",
        "ar": "تم اكتشاف أندرويد {ver} · {mode} تلقائياً.\nاضغط «فحص الجهاز المتصل» لفهرسة أفلام ومسلسلات HiTV المحمّلة.",
    },
    "empty_desc_guide": {
        "en": (
            "1. Connect your Android phone or tablet via USB with USB Debugging enabled.\n"
            "2. Click 'Scan Device' — 100% read-only (never modifies or deletes files on your phone).\n"
            "• Root Mode: Reads HiTV databases + microSD mounts for exact titles & episode order.\n"
            "• Non-Root Mode: Pairs co-created subtitles & video chunks automatically, skips OP/ED themes, "
            "and supports optional 'Fetch Real Titles' & 'Identify Season'."
        ),
        "ar": (
            "١. وصّل هاتفك أو جهازك اللوحي بكابل USB مع تفعيل «تصحيح أخطاء USB».\n"
            "٢. اضغط «فحص الجهاز» — وضع قراءة فقط 100% (لا يعدّل أو يحذف أي ملف من هاتفك).\n"
            "• وضع الروت: يقرأ قواعد بيانات HiTV وبطاقة الذاكرة لاستخراج الأسماء والترتيب بدقة.\n"
            "• وضع بدون روت: يربط الترجمة والفيديو تلقائياً، يتخطى شارات البداية والنهاية، "
            "ويدعم «جلب الأسماء الحقيقية» و«تحديد الموسم»."
        ),
    },
    "empty_title_disconnected": {
        "en": "Device Disconnected",
        "ar": "تم فصل الجهاز",
    },
    "empty_desc_disconnected": {
        "en": "No Android device detected over ADB. Reconnect your phone or tablet with USB Debugging enabled.",
        "ar": "لم يتم العثور على جهاز أندرويد عبر ADB. أعد توصيل جهازك وتأكد من تفعيل تصحيح USB.",
    },
    # Crystal-clear Episode & Card Statuses
    "status_ready": {
        "en": "● Ready",
        "ar": "● جاهز",
    },
    "status_fast": {
        "en": "⚡ Ready",
        "ar": "⚡ جاهز",
    },
    "status_protected": {
        "en": "Protected / DRM",
        "ar": "محمي / DRM",
    },
    "status_queued": {
        "en": "Queued (0 B)",
        "ar": "في الانتظار (0 B)",
    },
    "status_downloading": {
        "en": "Downloading ({m}/{t})",
        "ar": "قيد التحميل ({m}/{t} جزء)",
    },
    "status_downloading_plain": {
        "en": "Downloading",
        "ar": "قيد التحميل",
    },
    "status_cancelled": {
        "en": "Cancelled",
        "ar": "ملغى",
    },
    "status_missing_audio": {
        "en": "⚠ Missing audio track",
        "ar": "⚠ مسار الصوت مفقود",
    },
    "schema_mismatch_title": {
        "en": "HiTV Storage Structure Mismatch",
        "ar": "تغيّر محتمل في بنية تخزين HiTV",
    },
    "export_done_banner": {
        "en": "Export finished: {ok}/{total} item(s) exported cleanly.",
        "ar": "اكتمل الاستخراج: تم حفظ {ok} من {total} ملف بنجاح.",
    },
    "export_cancelled_banner": {
        "en": "Export cancelled ({ok}/{total} completed before stop).",
        "ar": "تم إلغاء الاستخراج (اكتمل {ok} من {total} قبل الإيقاف).",
    },
    # Hover Tooltips (EN + AR)
    "tip_scan": {
        "en": "Scan the connected Android device for offline HiTV movies & series (100% read-only).",
        "ar": "فحص جهاز أندرويد المتصل للعثور على أفلام ومسلسلات HiTV المحمّلة (قراءة فقط 100%).",
    },
    "tip_output": {
        "en": "Destination folder on your PC where exported video files are saved.",
        "ar": "مجلد الحفظ على جهاز الكمبيوتر حيث سيتم حفظ ملفات الفيديو المستخرجة.",
    },
    "tip_browse": {
        "en": "Choose a different export destination folder on your PC.",
        "ar": "اختيار مجلد حفظ مختلف على جهاز الكمبيوتر.",
    },
    "tip_settings": {
        "en": "Open Settings: Language (AR/EN), Format (.MKV/.MP4), Audio Mode, Auto-Sync Subs, ADB/FFmpeg paths & Diagnostics.",
        "ar": "فتح الإعدادات: اللغة (عربي/إنجليزي)، الصيغة (MKV/MP4)، الصوت، المزامنة التلقائية، مسارات الأدوات والتشخيص.",
    },
    "tip_audio_copy": {
        "en": "Original Copy (Default): bit-exact audio stream copy with -copyts -start_at_zero for 100% zero A/V delay.",
        "ar": "نسخ أصلي (الافتراضي): نسخ مسار الصوت الأصلي كما هو بأقصى سرعة مع تطابق 100% بين الصوت والصورة بدون تأخير.",
    },
    "tip_audio_enhanced": {
        "en": "Enhanced Audio: single-pass frame-aligned volume leveling (dynaudnorm, 256k AAC) preserving video/audio PTS sync.",
        "ar": "صوت محسّن: موازنة مستوى الصوت بمرحلة واحدة (dynaudnorm, 256k AAC) مع الحفاظ الكامل على تزامن الصوت والصورة.",
    },
    "tip_auto_sync": {
        "en": "Opt-in Auto-Sync (ffsubsync): OFF by default because native HiTV subtitles already match -copyts -start_at_zero; enable only for unsynced external .srt files.",
        "ar": "مزامنة تلقائية اختيارية (ffsubsync): متوقفة افتراضياً لأن ترجمات HiTV الأصلية متزامنة مسبقاً؛ فعّلها فقط لملفات الترجمة الخارجية غير المتزامنة.",
    },
    "tip_auto_sync_missing": {
        "en": "Auto-Sync unavailable — install 'ffsubsync' via pip to enable automatic waveform alignment.",
        "ar": "المزامنة التلقائية غير متاحة حالياً — قم بتثبيت ffsubsync لتفعيلها.",
    },
    "tip_diagnostics": {
        "en": "Export a sanitized .zip diagnostics bundle (logs, Android version/mode, anonymized sample — zero personal data).",
        "ar": "تصدير ملف تشخيص مضغوط وآمن (.zip) بدون أي بيانات شخصية أو أرقام تسلسلية.",
    },
    "tip_fetch_titles": {
        "en": "Optional (Non-Root): reads visible show names from HiTV's Downloads or Series screen via read-only UI dump and caches them locally.",
        "ar": "اختياري (بدون روت): يقرأ أسماء المسلسلات والأفلام الظاهرة على شاشة HiTV ويحفظها محلياً.",
    },
    "tip_show_incomplete": {
        "en": "Show or hide Queued (0 B) and in-progress Downloading items.",
        "ar": "إظهار أو إخفاء الملفات التي في الانتظار (0 B) أو قيد التحميل.",
    },
    "tip_select_all": {
        "en": "Select all 100% Ready items for export.",
        "ar": "تحديد جميع العناصر الجاهزة بنسبة 100% للاستخراج.",
    },
    "tip_add_sub": {
        "en": "Attach an external .srt or .ass subtitle file from your PC to embed into this export.",
        "ar": "إرفاق ملف ترجمة خارجي (.srt أو .ass) من جهاز الكمبيوتر لدمجه مع هذا الفيديو.",
    },
    "tip_identify_season": {
        "en": "Identify exact Season & Episode Titles (supports Arabic & English show names via Jikan + TVMaze 3-zone matching).",
        "ar": "تحديد رقم الموسم وعناوين الحلقات الرسمية تلقائياً (يدعم البحث بالعربية والإنجليزية عبر Jikan و TVMaze).",
    },
    "tip_open_exported": {
        "en": "Open Windows Explorer directly to the exported video folder and highlight the file.",
        "ar": "فتح مستكشف الملفات مباشرة على مجلد الفيديو المستخرج وتحديد الملف.",
    },
    # Fetch Real Titles Consent Dialog
    "fetch_dlg_title": {
        "en": "Fetch Real Titles from HiTV Screen (Optional)",
        "ar": "جلب الأسماء الحقيقية من شاشة HiTV (اختياري)",
    },
    "fetch_dlg_hdr": {
        "en": "Read Visible Show Titles from HiTV Screen",
        "ar": "قراءة أسماء العروض الظاهرة على شاشة HiTV",
    },
    "fetch_dlg_desc": {
        "en": (
            "In Non-Root Mode, Android restricts access to HiTV's private title database.\n\n"
            "If you approve, HiTV Exporter will read only the visible text on HiTV's Downloads list "
            "or an open Series detail page via read-only UI XML dump, match cards by layout & size, "
            "and save the titles locally.\n\n"
            "• Never runs automatically during normal scans.\n"
            "• Never taps, modifies, or deletes anything on your device."
        ),
        "ar": (
            "في وضع بدون روت يمنع نظام أندرويد قراءة قاعدة بيانات أسماء العروض الخاصة بتطبيق HiTV.\n\n"
            "بعد موافقتك، سيقوم البرنامج بقراءة النصوص الظاهرة فقط على شاشة «التنزيلات» أو صفحة المسلسل "
            "المفتوحة في HiTV بوضع قراءة فقط، ومطابقة البطاقات حسب التخطيط والحجم، ثم حفظ الأسماء محلياً.\n\n"
            "• لا يعمل تلقائياً أبداً أثناء الفحص العادي.\n"
            "• لا يضغط على الشاشة ولا يعدّل أو يحذف أي ملف من هاتفك."
        ),
    },
    "fetch_btn_open_read": {
        "en": "Open HiTV & Read Screen",
        "ar": "فتح HiTV وقراءة الشاشة",
    },
    "fetch_btn_read_now": {
        "en": "Read Current Screen Now",
        "ar": "قراءة الشاشة الحالية الآن",
    },
    # Subtitle Preview Dialog
    "sub_prev_title": {
        "en": "Subtitle Preview — {title}",
        "ar": "معاينة الترجمة — {title}",
    },
    "sub_prev_desc": {
        "en": "Opening subtitle cues read directly from device (100% read-only) to help identify media:",
        "ar": "أولى سطور الترجمة المقروءة مباشرة من الجهاز (قراءة فقط 100%) للمساعدة في التعرف على العمل:",
    },
    "sub_prev_ar": {
        "en": "Arabic (AR · Default Track)",
        "ar": "العربية (AR · المسار الافتراضي)",
    },
    "sub_prev_en": {
        "en": "English (EN)",
        "ar": "الإنجليزية (EN)",
    },
    # Identify Season Dialog
    "id_season_prompt_title": {
        "en": "Identify Season (Arabic / English)",
        "ar": "تحديد الموسم (عربي / إنجليزي)",
    },
    "id_season_prompt_label": {
        "en": "Enter the show or anime name in English OR Arabic (e.g. Urusei Yatsura, اوروسي, Futurama):",
        "ar": "أدخل اسم المسلسل أو الأنمي بالعربية أو الإنجليزية (مثلاً: اوروسي، هجوم العمالقة، Futurama):",
    },
}


def tr(key: str, lang: str = "en", **kwargs) -> str:
    """Lookup localized UI string with optional `.format(**kwargs)` interpolation."""
    entry = STRINGS.get(key)
    if not entry:
        return key
    raw = entry.get(lang) or entry.get("en") or key
    if kwargs:
        try:
            return raw.format(**kwargs)
        except Exception:
            return raw
    return raw
