import asyncio
import glob
import hashlib
import json
import os
import random
import re
import shutil
import sqlite3
import zipfile

# 1. 最優先綁定 SSL 憑證（確保 Android 上 edge-tts HTTPS 連線正常）
try:
    import certifi
    os.environ["SSL_CERT_FILE"] = certifi.where()
    os.environ["REQUESTS_CA_BUNDLE"] = certifi.where()
except Exception:
    pass

import flet as ft

try:
    import flet_audio as fta
except Exception:
    fta = None

try:
    import edge_tts
except Exception:
    edge_tts = None


def get_app_storage_dir():
    for env_key in ("FLET_APP_STORAGE_DATA", "ANDROID_PRIVATE"):
        val = os.environ.get(env_key)
        if val:
            os.makedirs(val, exist_ok=True)
            return val
    base = os.path.dirname(os.path.abspath(__file__))
    local_dir = os.path.join(base, "local_storage")
    os.makedirs(local_dir, exist_ok=True)
    return local_dir


def get_audio_cache_dir():
    tmp = os.environ.get("FLET_APP_STORAGE_TEMP") or get_app_storage_dir()
    cdir = os.path.join(tmp, "gsat_audio_cache")
    os.makedirs(cdir, exist_ok=True)
    return cdir


APP_STORAGE = get_app_storage_dir()
DEFAULT_INTERNAL_DATA = os.path.join(APP_STORAGE, "gsat_data")
os.makedirs(DEFAULT_INTERNAL_DATA, exist_ok=True)
DB_PATH = os.path.join(APP_STORAGE, "gsat_progress.db")
CACHE_DIR = get_audio_cache_dir()

ANDROID_PUBLIC_CANDIDATES = [
    "/storage/emulated/0/gsat_data",
    "/storage/emulated/0/Download/gsat_data",
    "/storage/emulated/0/Documents/gsat_data",
    "/sdcard/gsat_data",
    "/sdcard/Download/gsat_data",
]

# --- 科幻戰術 HUD 配色盤 ---
BG_VOID = "#070B14"
BG_PANEL = "#0D1526"
BG_CARD = "#111C33"
BG_BTN = "#13213C"
BORDER_DIM = "#1E3A5F"
CYAN_NEON = "#00F0FF"
AMBER_HUD = "#F59E0B"
GREEN_OK = "#00E676"
GREEN_BG = "#062E22"
RED_ALERT = "#FF1744"
RED_BG = "#2D0A14"
TEXT_MAIN = "#E2E8F0"
TEXT_DIM = "#7F9CF5"
TEXT_MUTED = "#94A3B8"

SUBJECT_ORDER = ["國綜", "國寫", "英文", "數學A", "數學B", "社會", "自然"]
SUBJECT_CODE_TO_NAME = {
    "CH": "國綜",
    "CHW": "國寫",
    "EN": "英文",
    "ENGLISH": "英文",
    "MATHA": "數學A",
    "MATHB": "數學B",
    "SOC": "社會",
    "SCI": "自然",
}

VOICE_OPTIONS = {
    "曉曉(中英雙語)": "zh-CN-XiaoxiaoNeural",
    "Jenny(美式英文)": "en-US-JennyNeural",
}


def normalize_text_answer(text):
    s = (text or "").strip().lower()
    s = re.sub(r"\s+", " ", s)
    s = s.strip(".,!?;:\"'()[]。，！？；：「」『』（）")
    return s


def grade_question(item, user_answer):
    mode = item["interaction_mode"]
    if mode in ("single_choice", "word_bank", "sentence_insertion"):
        correct = str(item["answer"]).strip().upper()
        chosen = str(user_answer).strip().upper()
        ok = chosen == correct
        return ("correct" if ok else "wrong"), ok, correct

    if mode == "multi_choice":
        correct_set = {str(x).strip().upper() for x in item.get("answers", [])}
        chosen_set = {str(x).strip().upper() for x in (user_answer or [])}
        correct_str = ", ".join(sorted(correct_set))
        if chosen_set == correct_set:
            return "correct", True, correct_str
        n_opts = max(len(item.get("options", {})), 1)
        wrong_diff = len(chosen_set.symmetric_difference(correct_set))
        if chosen_set and (n_opts - 2 * wrong_diff) > 0:
            return "partial", False, correct_str
        return "wrong", False, correct_str

    if mode == "exact_text":
        accepted = item.get("accepted_answers", [])
        raw_user = (user_answer or "").strip()
        if item.get("case_sensitive"):
            ok = raw_user in [str(a).strip() for a in accepted]
        else:
            norm_u = normalize_text_answer(raw_user)
            ok = bool(norm_u) and norm_u in {normalize_text_answer(str(a)) for a in accepted}
        return ("correct" if ok else "wrong"), ok, " / ".join(str(a) for a in accepted)

    return "wrong", False, ""


class GSATProgressDB:
    def __init__(self, db_path=DB_PATH):
        self.db_path = db_path
        self._init_db()

    def _init_db(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS progress (
                    question_id TEXT PRIMARY KEY,
                    weight REAL DEFAULT 1.0,
                    wrong_count INTEGER DEFAULT 0,
                    correct_count INTEGER DEFAULT 0
                )
            """)
            conn.execute("""
                CREATE TABLE IF NOT EXISTS settings (
                    key TEXT PRIMARY KEY,
                    value TEXT
                )
            """)
            conn.commit()

    def get_all_settings(self):
        with sqlite3.connect(self.db_path) as conn:
            return {r[0]: r[1] for r in conn.execute("SELECT key, value FROM settings").fetchall()}

    def set_settings(self, mapping):
        if not mapping:
            return
        with sqlite3.connect(self.db_path) as conn:
            conn.executemany(
                "INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                [(str(k), str(v)) for k, v in mapping.items()],
            )
            conn.commit()

    def set_setting(self, key, value):
        self.set_settings({key: value})

    def get_all_progress(self):
        with sqlite3.connect(self.db_path) as conn:
            rows = conn.execute("SELECT question_id, weight, wrong_count, correct_count FROM progress").fetchall()
            return {r[0]: {"weight": r[1], "wrong_count": r[2], "correct_count": r[3]} for r in rows}

    def get_item_progress(self, qid):
        with sqlite3.connect(self.db_path) as conn:
            row = conn.execute(
                "SELECT weight, wrong_count, correct_count FROM progress WHERE question_id = ?", (qid,)
            ).fetchone()
            return {"weight": row[0], "wrong_count": row[1], "correct_count": row[2]} if row else {"weight": 1.0, "wrong_count": 0, "correct_count": 0}

    def update_weight(self, qid, is_correct):
        cur = self.get_item_progress(qid)
        w, wc, cc = cur["weight"], cur["wrong_count"], cur["correct_count"]
        if is_correct:
            new_w = max(1.0, round(w * 0.6, 2))
            cc += 1
        else:
            new_w = min(50.0, round(w * 2.5 + 2.0, 2))
            wc += 1
        with sqlite3.connect(self.db_path) as conn:
            conn.execute(
                """
                INSERT INTO progress (question_id, weight, wrong_count, correct_count)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(question_id) DO UPDATE SET
                    weight=excluded.weight, wrong_count=excluded.wrong_count, correct_count=excluded.correct_count
                """,
                (qid, new_w, wc, cc),
            )
            conn.commit()
        return new_w, wc, cc

    def reset_all(self):
        with sqlite3.connect(self.db_path) as conn:
            conn.execute("DELETE FROM progress")
            conn.commit()


class GSATQuestionBank:
    def __init__(self):
        self.items = []
        self.years = []
        self.subjects = []
        self.data_dirs = []

    def resolve_image_path(self, filename, source_dir=None):
        if not filename:
            return None
        dirs = []
        if source_dir:
            dirs.extend([source_dir, os.path.join(source_dir, "images")])
        for d in self.data_dirs:
            dirs.extend([d, os.path.join(d, "images")])
        for d in dirs:
            p = os.path.join(d, filename)
            if os.path.isfile(p):
                return p
        return None

    def load_from_folders(self, candidate_dirs):
        self.items = []
        self.data_dirs = []
        self.scan_diagnostics = []
        seen_exams = set()
        json_files = []

        for d in candidate_dirs:
            if not d:
                continue
            norm_d = normalize_android_path(d)
            found, msg = walk_json_files(norm_d, "_GSAT_")
            self.scan_diagnostics.append(msg)
            if found:
                for fp, sdir in found:
                    json_files.append((fp, sdir))
                    if sdir not in self.data_dirs:
                        self.data_dirs.append(sdir)

        for fp, source_dir in json_files:
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    data = json.load(f)
                info = data.get("exam_info", {})
                yr = int(info.get("year", 0))
                sc = str(info.get("subject_code") or info.get("subject") or "EN").upper()
                sname = info.get("subject_name") or SUBJECT_CODE_TO_NAME.get(sc, sc)
                if (yr, sname) in seen_exams:
                    continue
                seen_exams.add((yr, sname))
                self.items.extend(self._flatten(data, source_dir, yr, sc, sname))
            except Exception:
                continue

        self.years = sorted({x["year"] for x in self.items}, reverse=True)
        rank = {name: i for i, name in enumerate(SUBJECT_ORDER)}
        self.subjects = sorted({x["subject_name"] for x in self.items}, key=lambda s: (rank.get(s, 99), s))
        self.items.sort(key=lambda x: (-x["year"], rank.get(x["subject_name"], 99), x["number"], x["id"]))
        return len(seen_exams), len(self.items)

    def _infer_mode(self, q, default_mode="single_choice"):
        qt = q.get("hybrid_subtype") or q.get("question_type") or default_mode
        if qt in ("multi_choice", "multiple_choice"):
            return "multi_choice"
        if qt == "open_short_answer":
            return "open_short_answer"
        if qt in ("fill_in_the_blank", "short_answer", "fill_in_blank"):
            return "exact_text"
        if qt in ("word_bank", "sentence_insertion"):
            return qt
        return "single_choice"

    def _make_rec(self, q, yr, sc, sname, sec_name, src_dir, passage="", trans="", g_img=None, topic="", gl="G11", mode=None, stem_ov=None, extra=None):
        img = q.get("image_file") or g_img
        rec = {
            "id": q["id"],
            "year": yr,
            "subject_code": sc,
            "subject_name": sname,
            "number": int(q.get("number", 0)),
            "section_name": q.get("section_name", sec_name),
            "interaction_mode": mode or self._infer_mode(q),
            "grade_level": q.get("grade_level", gl),
            "topic_tag": q.get("topic_tag", topic),
            "stem": stem_ov if stem_ov is not None else q.get("stem", ""),
            "passage": passage or "",
            "passage_translation": trans or "",
            "image_file": self.resolve_image_path(img, src_dir),
            "options": q.get("options", {}),
            "answer": q.get("answer", ""),
            "answers": q.get("answers", []),
            "accepted_answers": q.get("accepted_answers", []),
            "reference_answer": q.get("reference_answer", ""),
            "scoring_rubric": q.get("scoring_rubric", ""),
            "case_sensitive": q.get("case_sensitive", False),
            "explanation_detail": q.get("explanation_detail", {}),
        }
        if extra:
            rec.update(extra)
        return rec

    def _flatten(self, data, src_dir, yr, sc, sname):
        out = []
        sec = data.get("sections", {})
        for q in sec.get("single_choice", []):
            out.append(self._make_rec(q, yr, sc, sname, "一、單選題", src_dir, mode="single_choice"))
        for q in sec.get("multi_choice", []):
            out.append(self._make_rec(q, yr, sc, sname, "二、多選題", src_dir, mode="multi_choice"))
        for q in sec.get("fill_in_blank", []):
            out.append(self._make_rec(q, yr, sc, sname, "三、選填題", src_dir, mode="exact_text"))
        for grp in sec.get("question_groups", []):
            for q in grp.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, grp.get("section_name", "題組"), src_dir, grp.get("passage", ""), grp.get("passage_translation", ""), grp.get("image_file"), grp.get("topic_tag", ""), grp.get("grade_level", "G11")))
        for q in sec.get("vocabulary", []):
            out.append(self._make_rec(q, yr, sc, sname, "一、詞彙題", src_dir, mode="single_choice"))
        for grp in sec.get("cloze_tests", []):
            for q in grp.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, grp.get("section_name", "二、綜合測驗"), src_dir, grp.get("passage", ""), grp.get("passage_translation", ""), grp.get("image_file"), grp.get("topic_tag", ""), grp.get("grade_level", "G11"), mode="single_choice", stem_ov=f"選出空格 {{{{{q['number']}}}}} 最適當的選項："))
        wb = sec.get("word_bank")
        if wb:
            wb_opts = wb.get("word_bank_options", {})
            for q in wb.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, wb.get("section_name", "三、文意選填"), src_dir, wb.get("passage", ""), wb.get("passage_translation", ""), wb.get("image_file"), wb.get("topic_tag", ""), wb.get("grade_level", "G11"), mode="word_bank", stem_ov=f"選出空格 {{{{{q['number']}}}}} 最適當的詞彙：", extra={"word_bank_options": wb_opts, "options": {k: v["word"] for k, v in wb_opts.items()}}))
        si = sec.get("sentence_insertion")
        if si:
            for q in si.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, si.get("section_name", "四、篇章結構"), src_dir, si.get("passage", ""), si.get("passage_translation", ""), si.get("image_file"), si.get("topic_tag", ""), si.get("grade_level", "G12"), mode="sentence_insertion", stem_ov=f"選出最適合填入空格 {{{{{q['number']}}}}} 的句子：", extra={"options": si.get("sentence_options", {})}))
        for grp in sec.get("reading_comprehension", []):
            for q in grp.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, grp.get("section_name", "五、閱讀測驗"), src_dir, grp.get("passage", ""), grp.get("passage_translation", ""), grp.get("image_file"), grp.get("topic_tag", ""), grp.get("grade_level", "G11"), mode="single_choice"))
        hy_raw = sec.get("hybrid_questions")
        hy_list = hy_raw if isinstance(hy_raw, list) else ([hy_raw] if isinstance(hy_raw, dict) else [])
        for hy in hy_list:
            for q in hy.get("sub_questions", []):
                out.append(self._make_rec(q, yr, sc, sname, hy.get("section_name", "第貳部分、混合題"), src_dir, hy.get("passage", ""), hy.get("passage_translation", ""), hy.get("image_file"), hy.get("topic_tag", ""), hy.get("grade_level", "G12")))
        return out



def normalize_android_path(path_str):
    """將 Android SAF 路徑（如 /tree/primary:Download/gsat_data）正規化為標準 /storage/emulated/0/... 路徑"""
    if not path_str:
        return ""
    s = path_str.strip()
    if "primary:" in s:
        tail = s.split("primary:", 1)[1].lstrip("/")
        return os.path.join("/storage/emulated/0", tail)
    return s


def walk_json_files(root_dir, pattern_substr, max_depth=3):
    """遞迴掃描資料夾內符合的 JSON 檔案（相容子資料夾分類），同時回傳 (files, status_msg)"""
    found = []
    if not root_dir:
        return found, "空路徑"
    norm_dir = normalize_android_path(root_dir)
    if not os.path.exists(norm_dir):
        return found, f"不存在：{norm_dir}"
    if not os.path.isdir(norm_dir):
        return found, f"非資料夾：{norm_dir}"
    try:
        entries = os.listdir(norm_dir)
    except PermissionError:
        return found, f"🔒 權限被系統阻擋（請開啟「所有檔案存取權」或改用 ZIP 匯入）：{norm_dir}"
    except Exception as e:
        return found, f"讀取錯誤 ({e})：{norm_dir}"

    base_depth = norm_dir.rstrip(os.sep).count(os.sep)
    for cur_root, dirs, files in os.walk(norm_dir):
        cur_depth = cur_root.rstrip(os.sep).count(os.sep) - base_depth
        if cur_depth >= max_depth:
            dirs[:] = []
        for fn in sorted(files):
            if fn.lower().endswith(".json") and pattern_substr.lower() in fn.lower():
                found.append((os.path.join(cur_root, fn), cur_root))
    if not found:
        if len(entries) == 0:
            return found, f"⚠ 資料夾看起來是空的（Android 11+ 若未開啟「所有檔案存取權」會隱藏 JSON 檔！）：{norm_dir}"
        return found, f"⚠ 找到 {len(entries)} 個項目，但沒有 {pattern_substr}*.json：{norm_dir}"
    return found, f"✅ 找到 {len(found)} 份題庫：{norm_dir}"


def import_files_into_dir(file_paths, target_dir):
    os.makedirs(target_dir, exist_ok=True)
    nj = np_ = 0
    for fp in file_paths:
        if not fp or not os.path.isfile(fp):
            continue
        low = fp.lower()
        if low.endswith(".zip"):
            with zipfile.ZipFile(fp, "r") as zf:
                for member in zf.namelist():
                    base = os.path.basename(member)
                    if not base or member.endswith("/"):
                        continue
                    if base.lower().endswith(".json") or base.lower().endswith(".png"):
                        dst = os.path.join(target_dir, base)
                        with zf.open(member) as src_f, open(dst, "wb") as dst_f:
                            shutil.copyfileobj(src_f, dst_f)
                        if base.lower().endswith(".json"):
                            nj += 1
                        else:
                            np_ += 1
        elif low.endswith(".json"):
            shutil.copy2(fp, os.path.join(target_dir, os.path.basename(fp)))
            nj += 1
        elif low.endswith(".png"):
            shutil.copy2(fp, os.path.join(target_dir, os.path.basename(fp)))
            np_ += 1
    return nj, np_


class GSATMobileApp:
    def __init__(self, page: ft.Page):
        self.page = page
        self.page.title = "GSAT 高中學測戰術學習終端"
        self.page.bgcolor = BG_VOID
        self.page.padding = 0
        self.page.theme_mode = ft.ThemeMode.DARK

        self.db = GSATProgressDB()
        self.bank = GSATQuestionBank()
        self._saved = self.db.get_all_settings()
        self._is_restoring = True

        self.file_picker = ft.FilePicker()
        if hasattr(self.page, "services"):
            self.page.services.append(self.file_picker)
        self.audio_player = None

        self.filtered_pool = []
        self.seq_index = 0
        self.random_deck = []
        self.random_index = 0
        self.history = []
        self.short_term_queue = []
        self.last_qid = None
        self.current_item = None
        self.answered_current = False
        self.session_total = 0
        self.session_correct = 0
        self.multi_checks = {}
        self.exact_input = None

        self._build_ui()
        self._restore_preferences()
        self._reload_bank()
        self._is_restoring = False

    def _candidate_dirs(self):
        saved = self._saved.get("data_dir") or ""
        dirs = [saved, DEFAULT_INTERNAL_DATA] + ANDROID_PUBLIC_CANDIDATES
        out = []
        for d in dirs:
            if d and d not in out:
                out.append(d)
        return out

    def _save_preferences(self):
        if self._is_restoring:
            return
        payload = {
            "filter_subject": self.dd_subject.value or "全部科目",
            "filter_year": self.dd_year.value or "全部年度",
            "filter_grade": self.dd_grade.value or "全部年級",
            "filter_order": self.dd_order.value or "依序刷題",
            "tts_voice": self.dd_voice.value or "曉曉(中英雙語)",
            "tts_auto": self.dd_auto_tts.value or "手動播音",
            "show_translation": "1" if self.chk_trans.value else "0",
        }
        if self.current_item:
            payload["last_qid"] = self.current_item["id"]
        self.db.set_settings(payload)

    def _restore_preferences(self):
        s = self._saved
        if s.get("filter_grade") in ("全部年級", "G10", "G11", "G12"):
            self.dd_grade.value = s["filter_grade"]
        if s.get("filter_order") in ("依序刷題", "隨機抽題", "加權抽題", "只刷錯題"):
            self.dd_order.value = s["filter_order"]
        if s.get("tts_voice") in VOICE_OPTIONS:
            self.dd_voice.value = s["tts_voice"]
        if s.get("tts_auto") in ("手動播音", "自動念題目", "答後念詳解"):
            self.dd_auto_tts.value = s["tts_auto"]
        if s.get("show_translation") in ("0", "1"):
            self.chk_trans.value = s["show_translation"] == "1"

    def _build_ui(self):
        self.lbl_session = ft.Text("0/0 (0%)", color=AMBER_HUD, size=12, weight=ft.FontWeight.BOLD)
        self.lbl_pool = ft.Text("載入中…", color=GREEN_OK, size=12, weight=ft.FontWeight.BOLD)

        header = ft.Container(
            bgcolor="#04070D",
            border=ft.Border.only(bottom=ft.BorderSide(1, CYAN_NEON)),
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Text("◈ GSAT 學測 HUD", color=CYAN_NEON, size=15, weight=ft.FontWeight.BOLD),
                    ft.Row(
                        spacing=8,
                        controls=[
                            self.lbl_pool,
                            self.lbl_session,
                            ft.IconButton(ft.Icons.FOLDER_OPEN, icon_color=CYAN_NEON, tooltip="匯入/指定題庫", on_click=self._open_data_dialog, icon_size=20),
                        ],
                    ),
                ],
            ),
        )

        self.dd_subject = ft.Dropdown(label="科目", value="全部科目", options=[ft.dropdown.Option("全部科目")], dense=True, expand=True, on_select=lambda e: self._apply_filters())
        self.dd_year = ft.Dropdown(label="年度", value="全部年度", options=[ft.dropdown.Option("全部年度")], dense=True, expand=True, on_select=lambda e: self._apply_filters())
        self.dd_grade = ft.Dropdown(
            label="年級", value="全部年級",
            options=[ft.dropdown.Option(x) for x in ("全部年級", "G10", "G11", "G12")],
            dense=True, expand=True, on_select=lambda e: self._apply_filters(),
        )
        self.dd_order = ft.Dropdown(
            label="出題", value="依序刷題",
            options=[ft.dropdown.Option(x) for x in ("依序刷題", "隨機抽題", "加權抽題", "只刷錯題")],
            dense=True, expand=True, on_select=lambda e: self._apply_filters(),
        )
        self.dd_voice = ft.Dropdown(
            label="語音", value="曉曉(中英雙語)",
            options=[ft.dropdown.Option(x) for x in VOICE_OPTIONS.keys()],
            dense=True, expand=True, on_select=lambda e: self._save_preferences(),
        )
        self.dd_auto_tts = ft.Dropdown(
            label="朗讀", value="手動播音",
            options=[ft.dropdown.Option(x) for x in ("手動播音", "自動念題目", "答後念詳解")],
            dense=True, expand=True, on_select=lambda e: self._save_preferences(),
        )

        filter_bar = ft.Container(
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.symmetric(horizontal=8, vertical=6),
            margin=ft.Margin.symmetric(horizontal=8, vertical=4),
            content=ft.Column(
                spacing=6,
                controls=[
                    ft.Row(spacing=6, controls=[self.dd_subject, self.dd_year, self.dd_grade]),
                    ft.Row(spacing=6, controls=[self.dd_order, self.dd_voice, self.dd_auto_tts]),
                ],
            ),
        )

        self.lbl_meta = ft.Text("尚未載入題庫", color=CYAN_NEON, size=13, weight=ft.FontWeight.BOLD, expand=True)
        self.chk_trans = ft.Checkbox(label="語譯", value=False, on_change=self._on_toggle_trans)
        self.btn_speak = ft.IconButton(ft.Icons.VOLUME_UP, icon_color=CYAN_NEON, tooltip="朗讀題目", on_click=self._on_speak_stem, icon_size=22)
        self.btn_stop = ft.IconButton(ft.Icons.STOP_CIRCLE_OUTLINED, icon_color=TEXT_MUTED, tooltip="停止播音", on_click=lambda e: self._stop_audio_sync(), icon_size=22)

        meta_row = ft.Row(
            alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
            controls=[self.lbl_meta, self.chk_trans, self.btn_speak, self.btn_stop],
        )

        self.img_view = ft.Image(src="", fit=ft.BoxFit.CONTAIN, height=220, visible=False)
        self.btn_zoom = ft.Button("🔍 放大原圖", on_click=self._open_zoom_dialog, visible=False)
        self.txt_passage = ft.Text("", size=15, color=TEXT_MAIN, selectable=True)
        self.txt_trans = ft.Text("", size=14, color="#CBD5E1", selectable=True, visible=False)
        self.passage_card = ft.Container(
            visible=False,
            bgcolor=BG_CARD,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.all(12),
            content=ft.Column(spacing=8, controls=[self.img_view, self.btn_zoom, self.txt_passage, self.txt_trans]),
        )

        self.txt_stem = ft.Text("", size=16, color="#FFFFFF", weight=ft.FontWeight.W_600, selectable=True)
        self.options_col = ft.Column(spacing=8)

        self.lbl_feedback = ft.Text("", size=15, weight=ft.FontWeight.BOLD)
        self.exp_col = ft.Column(spacing=6)
        self.feedback_card = ft.Container(
            visible=False,
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(10),
            padding=ft.Padding.all(12),
            content=ft.Column(
                spacing=8,
                controls=[
                    ft.Row(
                        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                        controls=[self.lbl_feedback, ft.Button("🎓 念詳解", on_click=self._on_speak_exp)],
                    ),
                    self.exp_col,
                ],
            ),
        )

        main_card = ft.Container(
            bgcolor=BG_PANEL,
            border=ft.Border.all(1, BORDER_DIM),
            border_radius=ft.BorderRadius.all(12),
            padding=ft.Padding.all(12),
            margin=ft.Margin.symmetric(horizontal=8, vertical=4),
            content=ft.Column(
                spacing=10,
                controls=[meta_row, self.passage_card, self.txt_stem, self.options_col, self.feedback_card],
            ),
        )

        self.scroll_body = ft.Column(expand=True, scroll=ft.ScrollMode.AUTO, spacing=4, controls=[filter_bar, main_card])

        bottom_bar = ft.Container(
            bgcolor="#04070D",
            border=ft.Border.only(top=ft.BorderSide(1, BORDER_DIM)),
            padding=ft.Padding.symmetric(horizontal=12, vertical=8),
            content=ft.Row(
                alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
                controls=[
                    ft.Button("⬅ 上一題", on_click=lambda e: self.prev_question()),
                    ft.Button("🔄 重掃題庫", on_click=lambda e: self._reload_bank(show_toast=True)),
                    ft.Button("下一題 ➔", on_click=lambda e: self.next_question()),
                ],
            ),
        )

        self.page.add(
            ft.SafeArea(
                expand=True,
                content=ft.Column(expand=True, spacing=0, controls=[header, self.scroll_body, bottom_bar]),
            )
        )

    def _snack(self, msg):
        sb = ft.SnackBar(content=ft.Text(msg))
        self.page.overlay.append(sb)
        sb.open = True
        self.page.update()

    def _on_toggle_trans(self, e):
        self._save_preferences()
        if self.current_item and self.current_item.get("passage_translation"):
            self.txt_trans.visible = bool(self.chk_trans.value)
            self.page.update()

    def _reload_bank(self, show_toast=False):
        n_exams, n_items = self.bank.load_from_folders(self._candidate_dirs())
        subj_vals = ["全部科目"] + self.bank.subjects
        self.dd_subject.options = [ft.dropdown.Option(x) for x in subj_vals]
        if self._is_restoring and self._saved.get("filter_subject") in subj_vals:
            self.dd_subject.value = self._saved["filter_subject"]
        elif self.dd_subject.value not in subj_vals:
            self.dd_subject.value = "全部科目"

        year_vals = ["全部年度"] + [f"{y}年" for y in self.bank.years]
        self.dd_year.options = [ft.dropdown.Option(x) for x in year_vals]
        if self._is_restoring and self._saved.get("filter_year") in year_vals:
            self.dd_year.value = self._saved["filter_year"]
        elif self.dd_year.value not in year_vals:
            self.dd_year.value = "全部年度"

        if n_items == 0:
            self.lbl_pool.value = "無題庫"
            self.lbl_meta.value = "尚未偵測到 *_GSAT_*.json"
            self.txt_stem.value = (
                "請點右上角 📂 圖示：\n"
                "1. 「匯入題庫 ZIP / JSON / PNG」（免系統權限，最推薦）\n"
                "2. 或將 gsat_data 資料夾放進手機 /Download/gsat_data 後按「🔄 重掃題庫」"
            )
            self.passage_card.visible = False
            self.options_col.controls.clear()
            self.feedback_card.visible = False
            self.page.update()
            return

        if show_toast:
            self._snack(f"已載入 {n_exams} 份學測卷，共 {n_items} 題！")
        self._apply_filters()

    def _apply_filters(self):
        subj = self.dd_subject.value or "全部科目"
        yr_str = self.dd_year.value or "全部年度"
        grade = self.dd_grade.value or "全部年級"
        order = self.dd_order.value or "依序刷題"
        prog_map = self.db.get_all_progress()

        pool = []
        for it in self.bank.items:
            if subj != "全部科目" and it["subject_name"] != subj:
                continue
            if yr_str != "全部年度" and f"{it['year']}年" != yr_str:
                continue
            if grade != "全部年級" and it["grade_level"] != grade:
                continue
            if order == "只刷錯題":
                p = prog_map.get(it["id"])
                if not p or p["wrong_count"] <= 0:
                    continue
            pool.append(it)

        self.filtered_pool = pool
        self.seq_index = 0
        if self._is_restoring and order == "依序刷題":
            saved_qid = self._saved.get("last_qid")
            if saved_qid:
                for idx, it in enumerate(pool):
                    if it["id"] == saved_qid:
                        self.seq_index = idx
                        break

        self.random_deck = list(pool)
        random.shuffle(self.random_deck)
        self.random_index = 0
        self.short_term_queue.clear()
        self._save_preferences()

        if not pool:
            self.lbl_pool.value = "0 題"
            self.current_item = None
            self.txt_stem.value = "目前篩選條件下沒有題目。"
            self.passage_card.visible = False
            self.options_col.controls.clear()
            self.feedback_card.visible = False
            self.page.update()
            return

        self.lbl_pool.value = f"{len(pool)} 題"
        self.next_question(initial=True)

    def _pick_next_item(self, initial=False):
        order = self.dd_order.value or "依序刷題"
        if order == "依序刷題":
            if not initial:
                self.seq_index = (self.seq_index + 1) % len(self.filtered_pool)
            return self.filtered_pool[self.seq_index]

        if order == "隨機抽題":
            if not self.random_deck:
                self.random_deck = list(self.filtered_pool)
                random.shuffle(self.random_deck)
                self.random_index = 0
            elif not initial:
                self.random_index += 1
                if self.random_index >= len(self.random_deck):
                    self.random_deck = list(self.filtered_pool)
                    random.shuffle(self.random_deck)
                    self.random_index = 0
            return self.random_deck[self.random_index]

        due = None
        rem = []
        for qid, cd in self.short_term_queue:
            if cd <= 1 and due is None:
                due = qid
            else:
                rem.append((qid, cd - 1))
        self.short_term_queue = rem
        if due:
            for x in self.filtered_pool:
                if x["id"] == due:
                    return x

        prog_map = self.db.get_all_progress()
        cands = [x for x in self.filtered_pool if x["id"] != self.last_qid] or self.filtered_pool
        weights = [prog_map.get(x["id"], {}).get("weight", 1.0) for x in cands]
        return random.choices(cands, weights=weights, k=1)[0]

    def prev_question(self):
        if len(self.history) >= 2:
            self.history.pop()
            self._render_question(self.history[-1], push_history=False)

    def next_question(self, initial=False):
        if not self.filtered_pool:
            return
        self._stop_audio_sync()
        item = self._pick_next_item(initial=initial)
        self._render_question(item, push_history=True)

    def _render_question(self, item, push_history=True):
        self.current_item = item
        self.last_qid = item["id"]
        self.answered_current = False
        if push_history:
            self.history.append(item)
            if len(self.history) > 80:
                self.history.pop(0)
        if not self._is_restoring:
            self.db.set_setting("last_qid", item["id"])

        prog = self.db.get_item_progress(item["id"])
        self.lbl_meta.value = f"{item['year']}年 {item['subject_name']} · {item['grade_level']} · {item['id']} (W:{prog['weight']:.1f}x)"

        img = item.get("image_file")
        passage = (item.get("passage") or "").strip()
        trans = (item.get("passage_translation") or "").strip()
        self.img_view.src = img or ""
        self.img_view.visible = bool(img)
        self.btn_zoom.visible = bool(img)
        self.txt_passage.value = passage.replace("【畫底線】", "【").replace("【／畫底線】", "】")
        self.txt_passage.visible = bool(passage)
        self.txt_trans.value = f"【語譯／中譯】\n{trans}" if trans else ""
        self.txt_trans.visible = bool(trans and self.chk_trans.value)
        self.passage_card.visible = bool(img or passage)

        self.txt_stem.value = item["stem"]
        self.feedback_card.visible = False
        self.exp_col.controls.clear()
        self.options_col.controls.clear()
        self.multi_checks = {}
        self.exact_input = None

        mode = item["interaction_mode"]
        opts = item.get("options") or {}
        if mode in ("single_choice", "word_bank", "sentence_insertion"):
            for k in sorted(opts.keys()):
                btn = ft.Container(
                    bgcolor=BG_BTN,
                    border=ft.Border.all(1, BORDER_DIM),
                    border_radius=ft.BorderRadius.all(10),
                    padding=ft.Padding.symmetric(horizontal=14, vertical=12),
                    ink=True,
                    on_click=lambda e, key=k: self._on_pick_choice(key),
                    content=ft.Text(f"[{k}]  {opts[k]}", size=15, color=TEXT_MAIN, weight=ft.FontWeight.W_500),
                    data=k,
                )
                self.options_col.controls.append(btn)
        elif mode == "multi_choice":
            for k in sorted(opts.keys()):
                chk = ft.Checkbox(label=f"[{k}]  {opts[k]}", value=False)
                self.multi_checks[k] = chk
                self.options_col.controls.append(chk)
            self.options_col.controls.append(ft.Button("✔ 提交多選答案", on_click=self._on_submit_multi))
        elif mode == "exact_text":
            self.exact_input = ft.TextField(label="請輸入答案", on_submit=self._on_submit_exact)
            self.options_col.controls.append(self.exact_input)
            self.options_col.controls.append(ft.Button("✔ 送出批改", on_click=self._on_submit_exact))
        else:
            self.options_col.controls.append(ft.Button("🔍 檢視大考中心參考答案與評分原則", on_click=self._on_reveal_open))

        self.page.update()

        if self.dd_auto_tts.value == "自動念題目":
            self.page.run_task(self._speak_text_async, item["stem"])

    def _on_pick_choice(self, chosen_key):
        if self.answered_current or not self.current_item:
            return
        self.answered_current = True
        status, is_ok, correct_str = grade_question(self.current_item, chosen_key)
        for ctrl in self.options_col.controls:
            k = ctrl.data
            if k == correct_str:
                ctrl.bgcolor = GREEN_BG
                ctrl.border = ft.Border.all(2, GREEN_OK)
            elif k == chosen_key and not is_ok:
                ctrl.bgcolor = RED_BG
                ctrl.border = ft.Border.all(2, RED_ALERT)
        self._finalize_answer(status, is_ok, correct_str)

    def _on_submit_multi(self, e):
        if self.answered_current or not self.current_item:
            return
        chosen = [k for k, c in self.multi_checks.items() if c.value]
        if not chosen:
            self._snack("請至少勾選一個選項")
            return
        self.answered_current = True
        status, is_ok, correct_str = grade_question(self.current_item, chosen)
        self._finalize_answer(status, is_ok, correct_str)

    def _on_submit_exact(self, e):
        if self.answered_current or not self.current_item or not self.exact_input:
            return
        val = (self.exact_input.value or "").strip()
        if not val:
            self._snack("請先輸入答案")
            return
        self.answered_current = True
        status, is_ok, correct_str = grade_question(self.current_item, val)
        self._finalize_answer(status, is_ok, correct_str)

    def _on_reveal_open(self, e):
        if not self.current_item:
            return
        self._show_explanation(include_rubric=True)
        self.lbl_feedback.value = "📋 請對照參考答案後點選自評結果："
        self.lbl_feedback.color = CYAN_NEON
        self.options_col.controls.clear()
        self.options_col.controls.append(
            ft.Row(
                spacing=10,
                controls=[
                    ft.Button("✔ 我答對了", on_click=lambda ev: self._on_self_open(True)),
                    ft.Button("✖ 需加強", on_click=lambda ev: self._on_self_open(False)),
                ],
            )
        )
        self.page.update()

    def _on_self_open(self, is_ok):
        if self.answered_current or not self.current_item:
            return
        self.answered_current = True
        self._finalize_answer("correct" if is_ok else "wrong", is_ok, "非選自評")

    def _finalize_answer(self, status, is_ok, correct_str):
        qid = self.current_item["id"]
        new_w, _, _ = self.db.update_weight(qid, is_ok)
        self.session_total += 1
        if is_ok:
            self.session_correct += 1
        pct = (self.session_correct / self.session_total * 100.0) if self.session_total else 0.0
        self.lbl_session.value = f"{self.session_correct}/{self.session_total} ({pct:.0f}%)"

        if not is_ok:
            self.short_term_queue.append((qid, random.randint(2, 4)))

        if status == "correct":
            self.lbl_feedback.value = f"✔ VERIFIED // 正解：{correct_str}（W:{new_w:.1f}x）"
            self.lbl_feedback.color = GREEN_OK
        elif status == "partial":
            self.lbl_feedback.value = f"△ PARTIAL // 完整正解：{correct_str}（W:{new_w:.1f}x）"
            self.lbl_feedback.color = AMBER_HUD
        else:
            self.lbl_feedback.value = f"✖ MISMATCH // 正解：{correct_str}（W:{new_w:.1f}x）"
            self.lbl_feedback.color = RED_ALERT

        self._show_explanation(include_rubric=(self.current_item["interaction_mode"] == "open_short_answer"))
        self.page.update()

        if self.dd_auto_tts.value == "答後念詳解":
            self.page.run_task(self._speak_exp_async)

    def _show_explanation(self, include_rubric=False):
        item = self.current_item
        ed = item.get("explanation_detail") or {}
        self.exp_col.controls.clear()
        if include_rubric:
            if item.get("reference_answer"):
                self.exp_col.controls.append(ft.Text("【大考中心滿分參考答案】", color=GREEN_OK, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(item["reference_answer"], color=TEXT_MAIN, size=14, selectable=True))
            if item.get("scoring_rubric"):
                self.exp_col.controls.append(ft.Text("【評分原則】", color=CYAN_NEON, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(str(item["scoring_rubric"]), color=TEXT_MAIN, size=14, selectable=True))

        for title, key, color in [
            ("【考點】", "knowledge_point", CYAN_NEON),
            ("【破題關鍵】", "key_clue", GREEN_OK),
            ("【誘答排雷】", "distractor_analysis", AMBER_HUD),
            ("【語譯／補充】", "translation", TEXT_DIM),
        ]:
            val = (ed.get(key) or "").strip()
            if val:
                self.exp_col.controls.append(ft.Text(title, color=color, weight=ft.FontWeight.BOLD, size=14))
                self.exp_col.controls.append(ft.Text(val, color=TEXT_MAIN, size=14, selectable=True))
        self.feedback_card.visible = True

    def _stop_audio_sync(self):
        if self.audio_player is not None:
            try:
                self.page.run_task(self.audio_player.pause)
            except Exception:
                pass

    def _on_speak_stem(self, e):
        if self.current_item:
            self.page.run_task(self._speak_text_async, self.current_item["stem"])

    def _on_speak_exp(self, e):
        if self.current_item:
            self.page.run_task(self._speak_exp_async)

    async def _speak_exp_async(self):
        if not self.current_item:
            return
        ed = self.current_item.get("explanation_detail") or {}
        parts = [ed.get(k, "").strip() for k in ("knowledge_point", "key_clue", "distractor_analysis", "translation") if ed.get(k, "").strip()]
        if parts:
            await self._speak_text_async("。".join(parts), force_voice="zh-CN-XiaoxiaoNeural")

    async def _speak_text_async(self, text, force_voice=None):
        if not text or edge_tts is None or fta is None:
            return
        clean = re.sub(r"\s+", " ", text).strip()[:1800]
        voice = force_voice or VOICE_OPTIONS.get(self.dd_voice.value, "zh-CN-XiaoxiaoNeural")
        key = hashlib.md5(f"{voice}_{clean}".encode("utf-8")).hexdigest()
        mp3_path = os.path.join(CACHE_DIR, f"{key}.mp3")
        try:
            if not os.path.exists(mp3_path) or os.path.getsize(mp3_path) == 0:
                comm = edge_tts.Communicate(clean, voice, rate="-10%")
                await comm.save(mp3_path)
            if self.audio_player is not None:
                try:
                    await self.audio_player.pause()
                    await self.audio_player.release()
                except Exception:
                    pass
            self.audio_player = fta.Audio(src=mp3_path, autoplay=True)
            self.page.update()
        except Exception:
            pass

    def _open_zoom_dialog(self, e):
        img = (self.current_item or {}).get("image_file")
        if not img:
            return
        dlg = ft.AlertDialog(
            title=ft.Text("高解析原題附圖"),
            content=ft.InteractiveViewer(content=ft.Image(src=img, fit=ft.BoxFit.CONTAIN)),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _open_data_dialog(self, e):
        tf_path = ft.TextField(
            label="手機題庫資料夾路徑（例如 /storage/emulated/0/Download/gsat_data）",
            value=self._saved.get("data_dir") or "/storage/emulated/0/Download/gsat_data",
            text_size=13,
        )

        async def do_pick_files(ev):
            res = await self.file_picker.pick_files(allow_multiple=True, file_type=ft.FilePickerFileType.ANY)
            if not res:
                return
            paths = [f.path for f in res if getattr(f, "path", None)]
            if paths:
                nj, np_ = import_files_into_dir(paths, DEFAULT_INTERNAL_DATA)
                self._close_dialog(dlg)
                self._reload_bank()
                self._snack(f"已匯入 {nj} 份學測 JSON 與 {np_} 張圖檔！")

        async def do_pick_dir(ev):
            dpath = await self.file_picker.get_directory_path()
            if dpath:
                tf_path.value = normalize_android_path(dpath)
                self.page.update()

        def do_save_path(ev):
            val = normalize_android_path((tf_path.value or "").strip())
            self._saved["data_dir"] = val
            self.db.set_setting("data_dir", val)
            self._close_dialog(dlg)
            self._reload_bank(show_toast=True)

        dlg = ft.AlertDialog(
            title=ft.Text("📂 手機學測題庫管理與更新"),
            content=ft.Column(
                tight=True,
                spacing=10,
                controls=[
                    ft.Text("方式一（最推薦・免系統權限）：直接選取 ZIP 題庫包或 JSON/PNG 匯入 App 內建空間。", size=13, color=TEXT_MUTED),
                    ft.Button("📦 匯入題庫 ZIP / JSON / PNG", on_click=do_pick_files),
                    ft.Divider(),
                    ft.Text("方式二：指定手機外接資料夾（如 Download/gsat_data），日後直接丟新檔即可更新。", size=13, color=TEXT_MUTED),
                    tf_path,
                    ft.Row(spacing=8, controls=[ft.Button("📁 瀏覽資料夾", on_click=do_pick_dir), ft.Button("✔ 套用此路徑", on_click=do_save_path)]),
                    ft.Text("診斷紀錄（若顯示空資料夾或權限阻擋，請至手機「設定→應用程式→權限」開啟「所有檔案存取權」，或改用上方「📦 匯入 ZIP」）：", size=11, color=TEXT_MUTED),
                    ft.Text("\n".join(getattr(self.bank, "scan_diagnostics", [])[:4]) or "尚無紀錄", size=11, color=TEXT_MUTED, selectable=True),
                ],
            ),
            actions=[ft.Button("關閉", on_click=lambda ev: self._close_dialog(dlg))],
        )
        self._show_dialog(dlg)

    def _show_dialog(self, dlg):
        self.page.overlay.append(dlg)
        dlg.open = True
        self.page.update()

    def _close_dialog(self, dlg):
        dlg.open = False
        self.page.update()


def main(page: ft.Page):
    GSATMobileApp(page)


if __name__ == "__main__":
    if hasattr(ft, "run"):
        ft.run(main)
    else:
        ft.app(main)
