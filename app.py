"""
app.py - 軽貨物ドライバー シフト確認 Web アプリ (Streamlit)

主な機能:
  - PDFアップロード & 解析（pdfplumber による直接テキスト抽出）
  - 日付指定 / 明日の稼働ワンクリック表示
  - ドライバーごとの与野タイプ設定（通常/スポット/早番）
  - CSV / PDFダウンロード
"""
import hashlib
import hmac
import io
import os
import re
import uuid
from datetime import date, datetime, timedelta
from typing import Optional

import extra_streamlit_components as stx
import numpy as np
import pandas as pd
import streamlit as st
from fpdf import FPDF
from PIL import Image as PILImage

import database as db
import pdf_parser as parser

# ────────────────────────────────────────────────
# 定数
# ────────────────────────────────────────────────

MAIN_JOBS_ORDER = ['与野', '川口前川（スポット）', 'ヤオコー', '巣鴨', 'イイダ', '滝野川', '高島平', '東天紅', 'ハナマサ', 'イオン板橋', 'ミート']
EXCLUDED_JOBS   = {'ダイオ', '草加'}

LOGO_DIR = os.path.join(os.path.dirname(__file__), 'logos')
LOGO_MAP = {
    '与野':   '与野.png',
    '巣鴨':   '巣鴨.png',
    '高島平': '高島平.png',
    'イイダ': 'イイダ.png',
    '東天紅': '東天紅.png',
    'ハナマサ':'ハナマサ.png',
}

# ロゴ前処理キャッシュ（白背景除去 + bbox自動クロップ）
_logo_buf_cache: dict = {}

def _prepare_logo_buf(logo_path: str):
    """背景色（コーナーから自動検出）を透明化してロゴ実体部分だけをクロップしたPNG BytesIOを返す。"""
    if logo_path in _logo_buf_cache:
        return _logo_buf_cache[logo_path]
    try:
        with PILImage.open(logo_path) as im:
            arr = np.array(im.convert('RGBA'))
        h, w = arr.shape[:2]
        # コーナー4点の色をサンプリして背景色を決定
        corners = [arr[0,0,:3], arr[0,w-1,:3], arr[h-1,0,:3], arr[h-1,w-1,:3]]
        bg = np.array(corners).mean(axis=0).astype(int)
        # 背景色に近いピクセル（各チャンネル±30以内）を透明化
        tol = 30
        mask = (
            (np.abs(arr[:,:,0].astype(int) - int(bg[0])) < tol) &
            (np.abs(arr[:,:,1].astype(int) - int(bg[1])) < tol) &
            (np.abs(arr[:,:,2].astype(int) - int(bg[2])) < tol)
        )
        arr[mask, 3] = 0
        im2 = PILImage.fromarray(arr)
        bbox = im2.getbbox()
        if bbox:
            im2 = im2.crop(bbox)
        buf = io.BytesIO()
        im2.save(buf, 'PNG')
        buf.seek(0)
        _logo_buf_cache[logo_path] = (buf, im2.size)
        return buf, im2.size
    except Exception:
        return None, (1, 1)

JOB_COLORS = {
    '与野':     {'bg': '#f0fdf4', 'border': '#43a047', 'header_bg': '#2e7d32', 'header_txt': '#ffffff'},
    '川口前川（スポット）':    {'bg': '#fdf2f8', 'border': '#ec4899', 'header_bg': '#be185d', 'header_txt': '#ffffff'},
    '巣鴨':     {'bg': '#fff8f0', 'border': '#ef6c00', 'header_bg': '#e65100', 'header_txt': '#ffffff'},
    'イイダ':   {'bg': '#fafafa', 'border': '#757575', 'header_bg': '#37474f', 'header_txt': '#ffffff'},
    '高島平':   {'bg': '#f0f7ff', 'border': '#1e88e5', 'header_bg': '#0d47a1', 'header_txt': '#ffffff'},
    '東天紅':   {'bg': '#fdf4ff', 'border': '#8e24aa', 'header_bg': '#6a1b9a', 'header_txt': '#ffffff'},
    'ハナマサ':   {'bg': '#fffde7', 'border': '#fdd835', 'header_bg': '#f9a825', 'header_txt': '#1a1a1a'},
    'イオン板橋': {'bg': '#fef8f3', 'border': '#c2713f', 'header_bg': '#a05a2c', 'header_txt': '#ffffff'},
    'ヤオコー':   {'bg': '#fff8f0', 'border': '#f97316', 'header_bg': '#c2410c', 'header_txt': '#ffffff'},
    '滝野川':     {'bg': '#fafafa', 'border': '#757575', 'header_bg': '#37474f', 'header_txt': '#ffffff'},
    'ミート':     {'bg': '#fce7f3', 'border': '#db2777', 'header_bg': '#9d174d', 'header_txt': '#ffffff'},
}

EARLY_JOB_COLORS = {
    'リネン':       {'bg': '#eff6ff', 'border': '#1565c0', 'header_bg': '#0d47a1', 'header_txt': '#ffffff'},
    'リネン対面':   {'bg': '#dbeafe', 'border': '#1565c0', 'header_bg': '#0a3060', 'header_txt': '#ffffff'},
    'リネン2回線':  {'bg': '#bfdbfe', 'border': '#0d47a1', 'header_bg': '#082040', 'header_txt': '#ffffff'},
    '洗濯':         {'bg': '#f7fee7', 'border': '#689f38', 'header_bg': '#33691e', 'header_txt': '#ffffff'},
    'カゴ回収':     {'bg': '#eef2ff', 'border': '#3949ab', 'header_bg': '#283593', 'header_txt': '#ffffff'},
}

WEEKDAY_JA = ['月', '火', '水', '木', '金', '土', '日']

YONO_TYPE_LABELS = {
    'normal': '通常',
    'sc4':    'SC4走',
    'sc5':    'SC5走',
    'mae4':   '前4走',
    'mae5':   '前5走',
    'roku':   '6走',
    'shime':  '配車',
    'late':   '遅番',
}
YONO_TYPE_OPTIONS = ['normal', 'sc4', 'sc5', 'mae4', 'mae5', 'roku', 'shime', 'late']

# 与野タイプの表示順（ここを並び替えると出力の順番が変わる）
YONO_SORT_ORDER = ['shime', 'mae4', 'mae5', 'sc4', 'sc5', 'roku', 'late', 'normal']

YONO_EXPECTED = {}  # 人数チェックの基準値（未設定中は警告なし）

# ドライバーアバター用カラーパレット（名前ハッシュで固定色）
_AVATAR_PALETTE = [
    '#3b82f6', '#10b981', '#8b5cf6', '#f59e0b',
    '#ef4444', '#06b6d4', '#ec4899', '#14b8a6',
    '#f97316', '#6366f1', '#84cc16', '#a855f7',
]


def _avatar_color(name: str) -> str:
    return _AVATAR_PALETTE[hash(name) % len(_AVATAR_PALETTE)]


# ────────────────────────────────────────────────
# ページ設定 & CSS
# ────────────────────────────────────────────────

def setup_page():
    st.set_page_config(
        page_title='シフト確認',
        page_icon='🚛',
        layout='wide',
        initial_sidebar_state='collapsed',
    )
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Noto+Sans+JP:wght@400;500;700&family=IBM+Plex+Mono:wght@400;500&display=swap');

    * { box-sizing: border-box; }

    .main .block-container,
    .stMainBlockContainer,
    section[data-testid="stMain"] .block-container,
    div[data-testid="stAppViewBlockContainer"] {
        padding: 0.5rem 1rem 5rem 1rem !important;
        max-width: 100% !important;
        font-family: 'Noto Sans JP', 'Hiragino Kaku Gothic ProN', 'Meiryo', sans-serif;
    }
    /* Streamlit のデフォルト左右余白を除去 */
    section[data-testid="stMain"] > div {
        padding-left: 0 !important;
        padding-right: 0 !important;
        max-width: 100% !important;
    }
    #MainMenu, footer, header { visibility: hidden; }

    /* ── APP HEADER ── */
    .app-header {
        background: #1a1a1a;
        padding: 1.5rem 1.2rem 1.3rem;
        text-align: center;
        border-bottom: 3px solid #1a1a1a;
    }
    .app-header .brand {
        font-size: 0.65rem;
        font-weight: 700;
        letter-spacing: 0.3em;
        text-transform: uppercase;
        color: #555;
        margin-bottom: 0.4rem;
    }
    .app-header h1 {
        font-size: 1.6rem;
        font-weight: 700;
        letter-spacing: 0.08em;
        color: #f5f5f5;
        margin: 0 0 0.55rem;
    }
    .app-header .today-line {
        font-family: 'IBM Plex Mono', 'Courier New', monospace;
        font-size: 0.7rem;
        color: #444;
        letter-spacing: 0.1em;
    }

    /* ── TABS ── */
    .stTabs [role="tablist"] {
        background: #ffffff !important;
        border-bottom: 2px solid #e8e6df !important;
        padding: 0 0.8rem;
        gap: 0;
    }
    .stTabs [role="tab"] {
        font-size: 0.78rem !important;
        font-weight: 700 !important;
        letter-spacing: 0.12em !important;
        text-transform: uppercase !important;
        padding: 0.8rem 1rem !important;
        color: #aaa !important;
        border-bottom: 2px solid transparent !important;
        margin-bottom: -2px !important;
    }
    .stTabs [role="tab"][aria-selected="true"] {
        color: #1a1a1a !important;
        border-bottom-color: #1a1a1a !important;
    }
    .stTabs [role="tabpanel"] {
        padding: 1rem 0.9rem 0 !important;
    }

    /* ── DATE DISPLAY ── */
    .date-block {
        display: flex;
        align-items: center;
        gap: 1.2rem;
        padding: 1.2rem 0 1rem;
        border-bottom: 1px solid #e0ddd6;
        margin-bottom: 1.3rem;
    }
    .date-block .d-num {
        font-family: 'IBM Plex Mono', 'Courier New', monospace;
        font-size: 3rem;
        font-weight: 500;
        color: #1a1a1a;
        letter-spacing: -0.04em;
        line-height: 1;
        white-space: nowrap;
    }
    .date-block .d-slash {
        font-family: 'IBM Plex Mono', monospace;
        font-size: 1.8rem;
        color: #ccc;
        line-height: 1;
    }
    .date-block .d-meta {
        display: flex;
        flex-direction: column;
        gap: 0.15rem;
    }
    .date-block .d-year {
        font-family: 'IBM Plex Mono', monospace;
        font-size: 0.65rem;
        color: #aaa;
        letter-spacing: 0.1em;
    }
    .date-block .d-wd {
        font-size: 1rem;
        font-weight: 700;
        color: #1a1a1a;
        letter-spacing: 0.02em;
    }
    .date-block .d-badge {
        margin-left: auto;
        font-family: 'IBM Plex Mono', monospace;
        font-size: 0.6rem;
        font-weight: 500;
        letter-spacing: 0.12em;
        text-transform: uppercase;
        padding: 0.3rem 0.75rem;
        border-radius: 2px;
    }
    .badge-weekday { background: #e8f0fe; color: #1a56db; border: 1px solid #c3d6fd; }
    .badge-weekend { background: #fef3f2; color: #c0392b; border: 1px solid #fbd3cf; }
    .badge-holiday { background: #fef3f2; color: #c0392b; border: 1px solid #fbd3cf; }

    /* ── SECTION LABEL ── */
    .section-label {
        font-size: 0.65rem;
        font-weight: 700;
        letter-spacing: 0.22em;
        text-transform: uppercase;
        color: #aaa;
        margin: 1.5rem 0 0.7rem;
    }

    /* ── JOB CARD ── */
    .job-card {
        background: #ffffff;
        border-radius: 4px;
        overflow: hidden;
        margin-bottom: 0.55rem;
        border: 1px solid #e8e6df;
        border-left-width: 4px;
    }
    .job-card-header {
        padding: 0.65rem 1rem;
        display: flex;
        align-items: center;
        justify-content: space-between;
        border-bottom: 1px solid #f0ede6;
        background: #faf9f6;
    }
    .job-card-title {
        font-size: 1rem;
        font-weight: 700;
        letter-spacing: 0.08em;
        color: #333;
    }
    .job-card-count {
        font-family: 'IBM Plex Mono', 'Courier New', monospace;
        font-size: 0.75rem;
        color: #aaa;
        letter-spacing: 0.06em;
    }
    .job-card-body { background: #fff; }

    /* ── DRIVER ROW ── */
    .driver-row {
        display: flex;
        align-items: center;
        padding: 0.72rem 1rem;
        border-bottom: 1px solid #f5f3ef;
        gap: 0.6rem;
    }
    .driver-row:last-child { border-bottom: none; }
    .yono-sep {
        height: 0;
        border-top: 1.5px solid #9ca3af;
        margin: 0 1rem;
    }
    .d-name {
        font-size: 1rem;
        font-weight: 500;
        color: #1a1a1a;
        flex: 1;
        letter-spacing: 0.01em;
    }
    .d-badges {
        display: flex;
        gap: 0.3rem;
        align-items: center;
    }

    /* ── BADGES ── */
    .badge {
        font-size: 0.72rem;
        font-weight: 700;
        padding: 0.25rem 0.65rem;
        border-radius: 3px;
        white-space: nowrap;
        letter-spacing: 0.04em;
    }
    .badge-special     { background: #b91c1c; color: #fff; }
    .badge-early       { background: #1e40af; color: #fff; }
    .badge-spot        { background: #075985; color: #fff; }
    .badge-early-shift { background: #5b21b6; color: #fff; }
    .badge-long        { background: #d97706; color: #fff; }
    .badge-yokonori    { background: #b45309; color: #fff; }
    .badge-sc4         { background: #7c3aed; color: #fff; }
    .badge-sc5         { background: #16a34a; color: #fff; }
    .badge-mae4        { background: #1d4ed8; color: #fff; }
    .badge-mae5        { background: #d97706; color: #fff; }
    .badge-roku        { background: #f87171; color: #fff; }
    .badge-shime       { background: #ffffff; color: #1a1a1a; border: 1px solid #9ca3af; }
    .badge-late        { background: #9ca3af; color: #fff; }
    .badge-manual      { background: #f3f4f6; color: #6b7280; border: 1px solid #d1d5db; font-size: 0.65rem; }

    /* ── WARNING ── */
    .warning-card {
        background: #fffbeb;
        border: 1px solid #fde68a;
        border-left: 4px solid #d97706;
        border-radius: 3px;
        padding: 0.8rem 1rem;
        margin-bottom: 1rem;
        font-size: 0.82rem;
        line-height: 1.75;
        color: #92400e;
        white-space: pre-line;
    }

    /* ── TOTAL BAR ── */
    .total-bar {
        display: flex;
        align-items: baseline;
        justify-content: flex-end;
        gap: 0.4rem;
        padding: 0.8rem 0.2rem 0;
        border-top: 1px solid #e8e6df;
        margin-top: 0.5rem;
    }
    .total-bar .t-label {
        font-size: 0.72rem;
        color: #aaa;
        letter-spacing: 0.08em;
        text-transform: uppercase;
    }
    .total-bar .t-num {
        font-family: 'IBM Plex Mono', monospace;
        font-size: 1.15rem;
        font-weight: 500;
        color: #1a1a1a;
    }
    .total-bar .t-unit {
        font-size: 0.75rem;
        color: #888;
    }

    /* ── BUTTONS ── */
    div.stButton > button {
        width: 100%;
        background: #1a1a1a !important;
        color: #f5f5f5 !important;
        border: none !important;
        border-radius: 3px !important;
        font-weight: 700 !important;
        font-size: 0.82rem !important;
        letter-spacing: 0.1em !important;
        text-transform: uppercase !important;
        height: 2.8rem !important;
        transition: background 0.15s !important;
    }
    div.stButton > button:hover {
        background: #333 !important;
    }

    /* ── DIVIDER ── */
    .thin-divider {
        height: 1px;
        background: #e8e6df;
        margin: 1.2rem 0;
        border: none;
    }

    /* ── UPLOAD HINT ── */
    .upload-hint {
        border: 1.5px dashed #d0cdc6;
        border-radius: 4px;
        padding: 1.4rem 1rem;
        text-align: center;
        color: #888;
        font-size: 0.85rem;
        margin-bottom: 0.8rem;
        line-height: 1.7;
        background: #faf9f6;
    }
    .upload-hint strong { color: #444; font-weight: 700; }

    /* ── EMPTY STATE ── */
    .empty-state {
        text-align: center;
        padding: 3rem 1rem;
        color: #ccc;
    }
    .empty-state .empty-icon { font-size: 2.2rem; margin-bottom: 0.6rem; }
    .empty-state p {
        font-size: 0.82rem;
        margin: 0;
        line-height: 1.9;
        color: #aaa;
    }

    @media (max-width: 480px) {
        .main .block-container { padding: 0 0 5rem; }
        .date-block .d-num { font-size: 2.4rem; }
        .d-name { font-size: 0.95rem; }
        .stTabs [role="tab"] { padding: 0.7rem 0.7rem !important; font-size: 0.72rem !important; }
    }
    </style>
    """, unsafe_allow_html=True)


# ────────────────────────────────────────────────
# 与野人数チェック
# ────────────────────────────────────────────────

LEGACY_TYPES = {'spot', 'early_shift', 'long'}


def _effective_yono_type(row, driver_configs: dict) -> str:
    """
    与野タイプを決定する優先順位:
      1. 日付別手動設定（yono_overrides）が driver_configs にマージ済み
      2. driver_config の固定設定
      3. デフォルト 'normal'
    PDF色自動判定は無効化済み（pdf_parser では常に 'normal' で保存）
    旧タイプ（spot, early_shift, long）は 'normal' に読み替える。
    """
    result = driver_configs.get(row.get('driver', ''), 'normal')
    return result if result not in LEGACY_TYPES else 'normal'


def _merged_yono_configs(target_date_str: str, driver_configs: dict) -> dict:
    """日付別手動設定(yono_overrides)をdriver_configsにマージして返す。日付設定が優先。"""
    overrides = db.get_yono_overrides_by_date(target_date_str)
    merged = dict(driver_configs)
    merged.update(overrides)
    return merged


def _sorted_yono_rows(job_df, driver_configs) -> tuple:
    """与野ドライバーをYONO_SORT_ORDERの順でソートして返す。
    Returns: (sorted_rows: list[dict], sep_indices: set[int])
    sep_indices は「その行インデックスの手前に区切り線を入れる」インデックスの集合。
    """
    def _rank(yt):
        try:
            return YONO_SORT_ORDER.index(yt)
        except ValueError:
            return len(YONO_SORT_ORDER)

    rows_with_type = [
        (r.to_dict(), _effective_yono_type(r, driver_configs))
        for _, r in job_df.iterrows()
    ]
    rows_with_type.sort(key=lambda x: _rank(x[1]))

    sep_indices = {
        i for i in range(1, len(rows_with_type))
        if rows_with_type[i][1] != rows_with_type[i - 1][1]
    }
    return [r for r, _ in rows_with_type], sep_indices


def _is_weekend(d: date) -> bool:
    try:
        import jpholiday
        return d.weekday() >= 5 or jpholiday.is_holiday(d)
    except ImportError:
        return d.weekday() >= 5


def _is_holiday(d: date) -> bool:
    try:
        import jpholiday
        return jpholiday.is_holiday(d)
    except ImportError:
        return False


def check_yono_warning(yono_df: pd.DataFrame, target_date: date) -> Optional[str]:
    # YONO_EXPECTED が空の場合は警告なし
    if not YONO_EXPECTED:
        return None

    is_weekend = _is_weekend(target_date)
    day_key    = 'weekend' if is_weekend else 'weekday'
    if day_key not in YONO_EXPECTED:
        return None

    counts = {}
    for _, row in yono_df.iterrows():
        t = row.get('effective_yono_type', 'normal')
        counts[t] = counts.get(t, 0) + 1

    expected = YONO_EXPECTED[day_key]
    day_type = '土日祝' if is_weekend else '平日'

    total_actual   = sum(counts.values())
    total_expected = sum(expected.values())

    if total_actual == total_expected:
        return None

    lines = [f'⚠️  与野人数が基準と異なります（{day_type}）']
    for k, v in expected.items():
        actual = counts.get(k, 0)
        label  = YONO_TYPE_LABELS.get(k, k)
        lines.append(f'{label}: {actual}名  (基準 {v}名)')
    lines.append(f'合計: {total_actual}名  (基準 {total_expected}名)')
    return '\n'.join(lines)


# ────────────────────────────────────────────────
# HTML コンポーネント生成
# ────────────────────────────────────────────────

def _date_chip_html(target_date: date) -> str:
    wd = WEEKDAY_JA[target_date.weekday()]
    if _is_holiday(target_date):
        badge_cls, badge_label = 'badge-holiday', '祝日'
    elif target_date.weekday() >= 5:
        badge_cls, badge_label = 'badge-weekend', '休日'
    else:
        badge_cls, badge_label = 'badge-weekday', '平日'
    m  = f'{target_date.month:02d}'
    d  = f'{target_date.day:02d}'
    yr = str(target_date.year)
    return f"""
<div class="date-block">
  <span class="d-num">{m}</span>
  <span class="d-slash">/</span>
  <span class="d-num">{d}</span>
  <div class="d-meta">
    <span class="d-year">{yr}</span>
    <span class="d-wd">{wd}曜日</span>
  </div>
  <span class="d-badge {badge_cls}">{badge_label}</span>
</div>"""


def _card_html(title: str, color: dict, drivers_html: str, count: int) -> str:
    return f"""
<div class="job-card" style="border-left-color:{color['border']};">
  <div class="job-card-header">
    <span class="job-card-title">{title}</span>
    <span class="job-card-count">{count} 名</span>
  </div>
  <div class="job-card-body">
    {drivers_html}
  </div>
</div>"""


def _driver_row_html(driver: str, job_early: Optional[str],
                     special: bool, yono_type: Optional[str] = None,
                     yokonori: bool = False, is_manual: bool = False) -> str:
    badges = ''
    if job_early:
        badges += f'<span class="badge badge-early">{job_early}</span>'
    type_to_badge = {
        'sc4':   ('badge-sc4',   'SC4走'),
        'sc5':   ('badge-sc5',   'SC5走'),
        'mae4':  ('badge-mae4',  '前4走'),
        'mae5':  ('badge-mae5',  '前5走'),
        'roku':  ('badge-roku',  '6走'),
        'shime': ('badge-shime', '配車'),
        'late':  ('badge-late',  '遅番'),
    }
    if yono_type in type_to_badge:
        cls, label = type_to_badge[yono_type]
        badges += f'<span class="badge {cls}">{label}</span>'
    if yokonori:
        badges += '<span class="badge badge-yokonori">横乗り</span>'
    if special:
        badges += '<span class="badge badge-special">特殊</span>'
    if is_manual:
        badges += '<span class="badge badge-manual">✎</span>'

    badges_html = f'<div class="d-badges">{badges}</div>' if badges else ''
    return f"""
<div class="driver-row">
  <span class="d-name">{driver}</span>
  {badges_html}
</div>"""


# ────────────────────────────────────────────────
# シフト表示
# ────────────────────────────────────────────────

def render_shift_view(target_date_str: str):
    df = db.get_shifts_by_date(target_date_str)

    try:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').date()
    except ValueError:
        st.error('日付の形式が正しくありません。')
        return

    st.markdown(_date_chip_html(target_date), unsafe_allow_html=True)

    if df.empty:
        st.markdown("""
        <div class="empty-state">
          <div class="empty-icon">📭</div>
          <p>この日のシフトデータはありません。<br>PDFをアップロードしてください。</p>
        </div>""", unsafe_allow_html=True)
        return

    display_df = df[~df['job_main'].fillna('').isin(EXCLUDED_JOBS)].copy()
    driver_configs = _merged_yono_configs(target_date_str, db.get_all_driver_configs())

    yono_df = display_df[display_df['job_main'] == '与野'].copy()
    yono_df['effective_yono_type'] = yono_df.apply(
        lambda r: _effective_yono_type(r, driver_configs), axis=1
    )
    warning = check_yono_warning(yono_df, target_date)
    if warning:
        st.markdown(f'<div class="warning-card">{warning}</div>', unsafe_allow_html=True)

    st.markdown('<div class="section-label">案件別稼働</div>', unsafe_allow_html=True)

    has_any = False
    for job in MAIN_JOBS_ORDER:
        job_df = display_df[display_df['job_main'] == job]
        if job_df.empty:
            continue
        has_any = True
        color = JOB_COLORS.get(job, {
            'bg': '#fafafa', 'border': '#9e9e9e',
            'header_bg': '#424242', 'header_txt': '#fff',
        })
        rows_html = ''
        if job == '与野':
            sorted_rows, sep_idx = _sorted_yono_rows(job_df, driver_configs)
            for i, r in enumerate(sorted_rows):
                if i in sep_idx:
                    rows_html += '<div class="yono-sep"></div>'
                rows_html += _driver_row_html(
                    r['driver'], None, bool(r.get('special_flag')),
                    _effective_yono_type(r, driver_configs),
                    yokonori=bool(r.get('yokonori_flag')),
                    is_manual=bool(r.get('is_manual', False)))
        else:
            for _, r in job_df.iterrows():
                rows_html += _driver_row_html(
                    r['driver'], None, bool(r.get('special_flag')), None,
                    yokonori=bool(r.get('yokonori_flag')),
                    is_manual=bool(r.get('is_manual', False)))
        st.markdown(_card_html(job, color, rows_html, len(job_df)), unsafe_allow_html=True)

    if not has_any:
        st.markdown("""
        <div class="empty-state">
          <div class="empty-icon">🔍</div>
          <p>案件データがありません。</p>
        </div>""", unsafe_allow_html=True)

    early_df = display_df[display_df['job_early'].notna() & (display_df['job_early'] != '')]
    if not early_df.empty:
        st.markdown('<div class="section-label">🌅 早朝案件</div>', unsafe_allow_html=True)
        for early_job, grp in early_df.groupby('job_early'):
            color = EARLY_JOB_COLORS.get(early_job, {
                'bg': '#eef2ff', 'border': '#3949ab',
                'header_bg': '#283593', 'header_txt': '#fff',
            })
            rows_html = ''.join(
                _driver_row_html(r['driver'], None, False,
                                 is_manual=bool(r.get('is_manual', False)))
                for _, r in grp.iterrows()
            )
            st.markdown(_card_html(early_job, color, rows_html, len(grp)), unsafe_allow_html=True)

    st.markdown(
        f'<div class="total-bar">'
        f'<span class="t-label">Total</span>'
        f'<span class="t-num">{len(display_df)}</span>'
        f'<span class="t-unit">名</span>'
        f'</div>',
        unsafe_allow_html=True,
    )


# ────────────────────────────────────────────────
# CSV / PDF ダウンロード
# ────────────────────────────────────────────────

def generate_csv(year_month: str) -> bytes:
    df = db.get_all_shifts_for_month(year_month)
    if df.empty:
        return b''
    driver_configs = db.get_all_driver_configs()
    df['yono_type'] = df.apply(
        lambda r: YONO_TYPE_LABELS.get(driver_configs.get(r['driver'], 'normal'), '通常')
        if r['job_main'] == '与野' else '', axis=1
    )
    df['special_flag'] = df['special_flag'].map({0: '', 1: '特殊'})
    df = df[['driver', 'date', 'job_main', 'job_early', 'yono_type', 'special_flag']]
    df.columns = ['ドライバー', '日付', 'メイン案件', '早朝案件', '与野タイプ', '特殊フラグ']
    return df.to_csv(index=False, encoding='utf-8-sig').encode('utf-8-sig')


def generate_day_csv(target_date_str: str) -> bytes:
    df = db.get_shifts_by_date(target_date_str)
    if df.empty:
        return b''
    driver_configs = db.get_all_driver_configs()
    out = df[['driver', 'date', 'job_main', 'job_early', 'special_flag']].copy()
    out['yono_type'] = out.apply(
        lambda r: YONO_TYPE_LABELS.get(driver_configs.get(r['driver'], 'normal'), '通常')
        if r['job_main'] == '与野' else '', axis=1
    )
    out['special_flag'] = out['special_flag'].map({0: '', 1: '特殊'})
    out = out[['driver', 'date', 'job_main', 'job_early', 'yono_type', 'special_flag']]
    out.columns = ['ドライバー', '日付', 'メイン案件', '早朝案件', '与野タイプ', '特殊フラグ']
    return out.to_csv(index=False, encoding='utf-8-sig').encode('utf-8-sig')


def _build_shift_html(target_date_str: str) -> str:
    """Web UIと同じデザインのスタンドアロンHTMLを生成する"""
    df = db.get_shifts_by_date(target_date_str)
    try:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').date()
    except ValueError:
        return ''
    if df.empty:
        return ''

    driver_configs = _merged_yono_configs(target_date_str, db.get_all_driver_configs())
    display_df = df[~df['job_main'].fillna('').isin(EXCLUDED_JOBS)].copy()

    date_html = _date_chip_html(target_date)

    cards_html = '<div class="section-label">案件別稼働</div>'
    for job in MAIN_JOBS_ORDER:
        job_df = display_df[display_df['job_main'] == job]
        if job_df.empty:
            continue
        color = JOB_COLORS.get(job, {'bg': '#fafafa', 'border': '#9e9e9e', 'header_bg': '#424242', 'header_txt': '#fff'})
        rows_html = ''
        if job == '与野':
            sorted_rows, sep_idx = _sorted_yono_rows(job_df, driver_configs)
            for i, r in enumerate(sorted_rows):
                if i in sep_idx:
                    rows_html += '<div class="yono-sep"></div>'
                rows_html += _driver_row_html(r['driver'], None, bool(r.get('special_flag')), _effective_yono_type(r, driver_configs), yokonori=bool(r.get('yokonori_flag')), is_manual=bool(r.get('is_manual', False)))
        else:
            for _, r in job_df.iterrows():
                rows_html += _driver_row_html(r['driver'], None, bool(r.get('special_flag')), None, yokonori=bool(r.get('yokonori_flag')), is_manual=bool(r.get('is_manual', False)))
        cards_html += _card_html(job, color, rows_html, len(job_df))

    early_section_html = ''
    early_df = display_df[display_df['job_early'].notna() & (display_df['job_early'] != '')]
    if not early_df.empty:
        early_section_html = '<div class="section-label">早朝案件</div>'
        for early_job, grp in early_df.groupby('job_early'):
            color = EARLY_JOB_COLORS.get(early_job, {'bg': '#eef2ff', 'border': '#3949ab', 'header_bg': '#283593', 'header_txt': '#fff'})
            rows_html = ''.join(
                _driver_row_html(r['driver'], None, False,
                                 is_manual=bool(r.get('is_manual', False)))
                for _, r in grp.iterrows()
            )
            early_section_html += _card_html(early_job, color, rows_html, len(grp))

    total_html = (
        f'<div class="total-bar">'
        f'<span class="t-label">Total</span>'
        f'<span class="t-num">{len(display_df)}</span>'
        f'<span class="t-unit">名</span>'
        f'</div>'
    )

    css = '''
* { box-sizing: border-box; margin: 0; padding: 0; }
body {
    background: #f2f1ed;
    padding: 0.8rem 0.6rem 1.5rem;
    font-family: "Noto Sans CJK JP", "Noto Sans JP", "Hiragino Kaku Gothic ProN", "Meiryo", sans-serif;
    width: 420px;
}
.date-block {
    display: flex;
    align-items: center;
    gap: 1.2rem;
    padding: 1.2rem 0 1rem;
    border-bottom: 1px solid #e0ddd6;
    margin-bottom: 1.3rem;
}
.date-block .d-num {
    font-family: "Courier New", monospace;
    font-size: 3rem;
    font-weight: 500;
    color: #1a1a1a;
    line-height: 1;
    white-space: nowrap;
}
.date-block .d-slash {
    font-family: "Courier New", monospace;
    font-size: 1.8rem;
    color: #ccc;
    line-height: 1;
}
.date-block .d-meta { display: flex; flex-direction: column; gap: 0.15rem; }
.date-block .d-year {
    font-family: "Courier New", monospace;
    font-size: 0.65rem;
    color: #aaa;
}
.date-block .d-wd { font-size: 1rem; font-weight: 700; color: #1a1a1a; }
.date-block .d-badge {
    margin-left: auto;
    font-family: "Courier New", monospace;
    font-size: 0.6rem;
    font-weight: 500;
    padding: 0.3rem 0.75rem;
    border-radius: 2px;
}
.badge-weekday { background: #e8f0fe; color: #1a56db; border: 1px solid #c3d6fd; }
.badge-weekend { background: #fef3f2; color: #c0392b; border: 1px solid #fbd3cf; }
.badge-holiday { background: #fef3f2; color: #c0392b; border: 1px solid #fbd3cf; }
.section-label {
    font-size: 0.65rem;
    font-weight: 700;
    letter-spacing: 0.22em;
    text-transform: uppercase;
    color: #aaa;
    margin: 1.5rem 0 0.7rem;
}
.job-card {
    background: #ffffff;
    border-radius: 4px;
    overflow: hidden;
    margin-bottom: 0.55rem;
    border: 1px solid #e8e6df;
    border-left-width: 4px;
}
.job-card-header {
    padding: 0.65rem 1rem;
    display: flex;
    align-items: center;
    justify-content: space-between;
    border-bottom: 1px solid #f0ede6;
    background: #faf9f6;
}
.job-card-title { font-size: 1rem; font-weight: 700; color: #333; }
.job-card-count {
    font-family: "Courier New", monospace;
    font-size: 0.75rem;
    color: #aaa;
}
.job-card-body { background: #fff; }
.driver-row {
    display: flex;
    align-items: center;
    padding: 0.72rem 1rem;
    border-bottom: 1px solid #f5f3ef;
    gap: 0.6rem;
}
.driver-row:last-child { border-bottom: none; }
.yono-sep {
    height: 0;
    border-top: 1.5px solid #9ca3af;
    margin: 0 1rem;
}
.d-name { font-size: 1rem; font-weight: 500; color: #1a1a1a; flex: 1; }
.d-badges { display: flex; gap: 0.3rem; align-items: center; }
.badge {
    font-size: 0.72rem;
    font-weight: 700;
    padding: 0.25rem 0.65rem;
    border-radius: 3px;
    white-space: nowrap;
}
.badge-special     { background: #b91c1c; color: #fff; }
.badge-early       { background: #1e40af; color: #fff; }
.badge-spot        { background: #075985; color: #fff; }
.badge-early-shift { background: #5b21b6; color: #fff; }
.badge-long        { background: #d97706; color: #fff; }
.badge-yokonori    { background: #b45309; color: #fff; }
.badge-sc4         { background: #7c3aed; color: #fff; }
.badge-sc5         { background: #16a34a; color: #fff; }
.badge-mae4        { background: #1d4ed8; color: #fff; }
.badge-mae5        { background: #d97706; color: #fff; }
.badge-roku        { background: #f87171; color: #fff; }
.badge-shime       { background: #ffffff; color: #1a1a1a; border: 1px solid #9ca3af; }
.badge-late        { background: #9ca3af; color: #fff; }
.badge-manual      { background: #f3f4f6; color: #6b7280; border: 1px solid #d1d5db; font-size: 0.65rem; }
.total-bar {
    display: flex;
    align-items: baseline;
    justify-content: flex-end;
    gap: 0.4rem;
    padding: 0.8rem 0.2rem 0;
    border-top: 1px solid #e8e6df;
    margin-top: 0.5rem;
}
.t-label { font-size: 0.72rem; color: #aaa; }
.t-num { font-family: "Courier New", monospace; font-size: 1.15rem; font-weight: 500; color: #1a1a1a; }
.t-unit { font-size: 0.75rem; color: #888; }
'''

    return f"""<!DOCTYPE html>
<html lang="ja">
<head>
<meta charset="utf-8">
<style>{css}</style>
</head>
<body>
{date_html}
{cards_html}
{early_section_html}
{total_html}
</body>
</html>"""


def generate_day_image(target_date_str: str) -> bytes:
    """プロ級ダークテーマ 750px PNG renderer."""
    from PIL import Image, ImageDraw, ImageFont

    df = db.get_shifts_by_date(target_date_str)
    if df.empty:
        return b''

    try:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').date()
    except ValueError:
        return b''

    driver_configs = _merged_yono_configs(target_date_str, db.get_all_driver_configs())
    wd = WEEKDAY_JA[target_date.weekday()]
    is_weekend = target_date.weekday() >= 5

    base = os.path.dirname(os.path.abspath(__file__))
    font_path = os.path.join(base, 'fonts', 'ipaexg.ttf')

    def load_font(size):
        try:
            return ImageFont.truetype(font_path, size)
        except Exception:
            return ImageFont.load_default()

    def h2r(h):
        s = h.lstrip('#')
        return tuple(int(s[i:i+2], 16) for i in (0, 2, 4))

    # フォント
    f_year   = load_font(14)
    f_date   = load_font(48)
    f_sec    = load_font(12)
    f_job    = load_font(22)
    f_count  = load_font(13)
    f_driver = load_font(18)
    f_badge  = load_font(11)
    f_badge_bold = load_font(13)
    f_footer = load_font(12)

    # 案件カラー（PNG専用）
    PNG_COLORS = {
        '与野':    '#22c55e',
        '川口前川（スポット）':   '#ec4899',
        'ヤオコー': '#f97316',
        '巣鴨':    '#eab308',
        'イイダ':  '#94a3b8',
        '滝野川':  '#94a3b8',
        '高島平':  '#38bdf8',
        'ハナマサ': '#ca8a04',
        '東天紅':  '#ef4444',
        'イオン板橋': '#c2713f',
        'ミート':  '#f472b6',
    }
    PNG_EARLY_COLORS = {
        'リネン':      '#3b82f6',
        'リネン対面':  '#3b82f6',
        'リネン2回線': '#3b82f6',
        '洗濯':        '#4ade80',
        'カゴ回収':    '#94a3b8',
    }
    PNG_DISPLAY = {
        '与野':    'イオン与野',
        '川口前川（スポット）':   '川口前川（スポット）',
        'ヤオコー': 'ヤオコー',
        '巣鴨':    '西友巣鴨',
        'イイダ':  'イイダ',
        '滝野川':  '滝野川',
        '高島平':  '高島平',
        'ハナマサ': 'ハナマサ',
        '東天紅':  '東天紅',
        'イオン板橋': 'イオン板橋',
        'ミート':  'ミート矢澤',
    }

    # レイアウト定数
    W         = 750
    PAD       = 28
    BG        = h2r('#1a2b4a')
    CARD_BG   = h2r('#243354')
    CARD_R    = 12
    BAR_W     = 6
    CARD_GAP  = 16
    HDR_TOP   = 24    # ヘッダー上余白
    HDR_BOT   = 20    # ヘッダー下余白
    ROW_H     = 40    # ドライバー1行高さ
    JOB_HDR_H = 52    # カードのジョブヘッダー行高さ
    CARD_BOT  = 8     # カード内下余白
    SEC_H     = 44    # セクション区切り高さ
    FOOTER_H  = 48

    display_df = df[df['job_main'].notna() & (df['job_main'] != '')].copy()
    early_df   = df[df['job_early'].notna() & (df['job_early'] != '')].copy()

    JOB_ORDER  = ['与野', '川口前川（スポット）', 'ヤオコー', '巣鴨', 'イイダ', '滝野川', '高島平', '東天紅', 'ハナマサ', 'イオン板橋', 'ミート']
    JOB_HIDDEN = {'ダイオ'}   # 表示しない案件
    daytime_jobs = [j for j in JOB_ORDER if not display_df[display_df['job_main'] == j].empty]
    for j in display_df['job_main'].unique():
        if j not in daytime_jobs and j not in JOB_HIDDEN:
            daytime_jobs.append(j)
    early_jobs = list(early_df['job_early'].dropna().unique()) if not early_df.empty else []

    # ── 高さ計算 ──
    HDR_H = HDR_TOP + 18 + 6 + 56 + HDR_BOT   # 年 + 日付 + 余白
    total_h = HDR_H + SEC_H
    for job in daytime_jobs:
        n = len(display_df[display_df['job_main'] == job])
        total_h += JOB_HDR_H + n * ROW_H + CARD_BOT + CARD_GAP
    if early_jobs:
        total_h += SEC_H
        for ej in early_jobs:
            n = len(early_df[early_df['job_early'] == ej])
            total_h += JOB_HDR_H + n * ROW_H + CARD_BOT + CARD_GAP
    total_h += FOOTER_H

    img  = Image.new('RGB', (W, total_h), BG)
    draw = ImageDraw.Draw(img)

    # ── ヘッダー ──
    year_txt = f"{target_date.year}年"
    date_txt = f"{target_date.month}月{target_date.day}日（{wd}）"

    draw.text((PAD, HDR_TOP), year_txt, font=f_year, fill=h2r('#64748b'), anchor='lt')
    date_y = HDR_TOP + 18 + 6
    draw.text((PAD, date_y), date_txt, font=f_date, fill='white', anchor='lt')

    # 平日/土日バッジ（右端・日付テキスト中央に合わせる）
    badge_txt = '土日' if is_weekend else '平日'
    badge_col = h2r('#f97316') if is_weekend else h2r('#3b82f6')
    bw  = int(draw.textlength(badge_txt, font=f_count)) + 24
    BH  = 28
    bx  = W - PAD - bw
    by  = date_y + 14   # 48pxフォントの中央付近
    draw.rounded_rectangle([bx, by, bx + bw, by + BH], radius=BH // 2, fill=badge_col)
    draw.text((bx + 12, by + BH // 2), badge_txt, font=f_count, fill='white', anchor='lm')

    y = HDR_H

    # ── セクション区切り ──
    def draw_section_label(label):
        nonlocal y
        line_y = y + SEC_H // 2
        draw.line([(PAD, line_y), (W - PAD, line_y)], fill=h2r('#2d3d5a'), width=1)
        lw = int(draw.textlength(label, font=f_sec)) + 16
        lx = PAD + 12
        # 線の上にラベル背景（BG色で線を隠す）
        draw.rectangle([lx - 8, line_y - 9, lx + lw, line_y + 9], fill=BG)
        draw.text((lx, line_y), label, font=f_sec, fill=h2r('#94a3b8'), anchor='lm')
        y += SEC_H

    # ── カード描画 ──
    def draw_card(display_name, job_color_hex, rows, hide_badges=False, sep_indices=None):
        nonlocal y
        jcol = h2r(job_color_hex)
        n     = len(rows)
        card_h = JOB_HDR_H + n * ROW_H + CARD_BOT

        cx0, cy0 = PAD, y
        cx1, cy1 = W - PAD, y + card_h

        # カード背景
        draw.rounded_rectangle([cx0, cy0, cx1, cy1], radius=CARD_R, fill=CARD_BG)
        # 左カラーバー：全体を案件カラーで角丸描画後、右部分をCARD_BGで上書き
        draw.rounded_rectangle([cx0, cy0, cx0 + CARD_R * 2, cy1], radius=CARD_R, fill=jcol)
        draw.rectangle([cx0 + BAR_W, cy0, cx0 + CARD_R * 2, cy1], fill=CARD_BG)

        # カードヘッダー行
        hdr_mid = cy0 + JOB_HDR_H // 2
        draw.text((cx0 + BAR_W + 16, hdr_mid), display_name,
                  font=f_job, fill=jcol, anchor='lm')
        cnt_txt = f"{n}名"
        draw.text((cx1 - 16, hdr_mid), cnt_txt, font=f_count,
                  fill=h2r('#94a3b8'), anchor='rm')

        # ヘッダー下区切り線
        sep_y = cy0 + JOB_HDR_H
        draw.line([(cx0 + BAR_W + 8, sep_y), (cx1 - 8, sep_y)],
                  fill=h2r('#2d3d5a'), width=1)

        # 担当者行
        BADGE_H  = 20
        BADGE_PD = 7
        BADGE_GAP = 5
        for i, row in enumerate(rows):
            driver  = row['driver']
            ry      = cy0 + JOB_HDR_H + i * ROW_H
            row_mid = ry + ROW_H // 2

            # 左の小丸ドット
            DOT_R = 5
            dot_x = cx0 + BAR_W + 20
            draw.ellipse([dot_x - DOT_R, row_mid - DOT_R,
                          dot_x + DOT_R, row_mid + DOT_R], fill=jcol)

            # ドライバー名
            driver_disp = (driver + '  ✎') if row.get('is_manual') else driver
            draw.text((dot_x + DOT_R + 10, row_mid), driver_disp,
                      font=f_driver, fill='white', anchor='lm')

            # バッジ
            if not hide_badges:
                # (text, bg, fg, bold)
                badges = []
                # 与野タイプバッジは与野案件のみ表示
                if row.get('job_main') == '与野':
                    cfg = _effective_yono_type(row, driver_configs)
                    PNG_YONO_BADGE_MAP = {
                        'sc4':   ('SC4走', '#7c3aed', '#ffffff', True),
                        'sc5':   ('SC5走', '#16a34a', '#ffffff', True),
                        'mae4':  ('前4走', '#1d4ed8', '#ffffff', True),
                        'mae5':  ('前5走', '#d97706', '#ffffff', True),
                        'roku':  ('6走',   '#f87171', '#ffffff', True),
                        'shime': ('配車',  '#ffffff', '#1a1a1a', True),
                        'late':  ('遅番',  '#9ca3af', '#ffffff', True),
                    }
                    if cfg in PNG_YONO_BADGE_MAP:
                        badges.append(PNG_YONO_BADGE_MAP[cfg])
                if row.get('yokonori_flag', 0):
                    badges.append(('横乗り', '#831843', '#f9a8d4', False))
                if row.get('special_flag', 0):
                    badges.append(('特殊', '#450a0a', '#f87171', False))

                BOLD_PD = 12   # スポット/早番の横パディング
                BOLD_H  = 28   # スポット/早番のバッジ高さ
                BOLD_R  = 20   # 角丸半径
                bx = cx1 - 12
                for btxt, bbg, bfg, is_bold in reversed(badges):
                    if is_bold:
                        bw  = int(draw.textlength(btxt, font=f_badge_bold)) + BOLD_PD * 2
                        bhy = row_mid - BOLD_H // 2
                        bx -= bw
                        draw.rounded_rectangle([bx, bhy, bx + bw, bhy + BOLD_H],
                                              radius=BOLD_R, fill=h2r(bbg))
                        draw.text((bx + BOLD_PD, row_mid), btxt,
                                  font=f_badge_bold, fill=h2r(bfg), anchor='lm')
                    else:
                        bw = int(draw.textlength(btxt, font=f_badge)) + BADGE_PD * 2
                        bx -= bw
                        by = row_mid - BADGE_H // 2
                        draw.rounded_rectangle([bx, by, bx + bw, by + BADGE_H],
                                              radius=BADGE_H // 2, fill=h2r(bbg))
                        draw.text((bx + BADGE_PD, row_mid), btxt,
                                  font=f_badge, fill=h2r(bfg), anchor='lm')
                    bx -= BADGE_GAP

            # 行間区切り線（最後の行は除く）
            if i < n - 1:
                is_group_sep = sep_indices and (i + 1) in sep_indices
                line_col = h2r('#6b7f96') if is_group_sep else h2r('#2d3d5a')
                line_w   = 2 if is_group_sep else 1
                draw.line([(cx0 + BAR_W + 8, ry + ROW_H),
                           (cx1 - 8, ry + ROW_H)],
                          fill=line_col, width=line_w)

        y += card_h + CARD_GAP

    # ── メイン案件 ──
    draw_section_label('メイン案件')
    for job in daytime_jobs:
        job_df_now = display_df[display_df['job_main'] == job]
        if job == '与野':
            sorted_rows, sep_idx = _sorted_yono_rows(job_df_now, driver_configs)
            draw_card(PNG_DISPLAY.get(job, job),
                      PNG_COLORS.get(job, '#94a3b8'),
                      sorted_rows, hide_badges=False, sep_indices=sep_idx)
        else:
            draw_card(PNG_DISPLAY.get(job, job),
                      PNG_COLORS.get(job, '#94a3b8'),
                      job_df_now.to_dict('records'), hide_badges=False)

    # ── 早朝案件 ──
    if early_jobs:
        draw_section_label('早朝案件')
        for ej in early_jobs:
            ej_rows = early_df[early_df['job_early'] == ej].to_dict('records')
            draw_card(ej, PNG_EARLY_COLORS.get(ej, '#3b82f6'), ej_rows, hide_badges=True)

    # ── フッター ──
    now_str = datetime.now().strftime('%Y/%m/%d %H:%M')
    draw.text((PAD, total_h - FOOTER_H // 2),
              f'稼働表システム　生成：{now_str}',
              font=f_footer, fill=h2r('#475569'), anchor='lm')

    buf = io.BytesIO()
    img.save(buf, 'PNG', optimize=True)
    return buf.getvalue()


def _load_font(pdf: FPDF):
    import glob
    import subprocess
    base = os.path.dirname(os.path.abspath(__file__))

    # 最優先: リポジトリ同梱の IPAexGothic（Streamlit Cloud で確実に動作）
    candidates = [
        os.path.join(base, 'fonts', 'ipaexg.ttf'),
        os.path.join(base, 'fonts', 'NotoSansCJK.ttc'),
        '/System/Library/Fonts/ヒラギノ角ゴシック W3.ttc',
        '/System/Library/Fonts/Hiragino Sans GB W3.ttc',
    ]

    for path in candidates:
        if not os.path.exists(path):
            continue
        try:
            pdf.add_font('CJK', '', path, uni=True)
            return 'CJK'
        except Exception:
            pass

    return None


def generate_day_pdf(target_date_str: str) -> bytes:
    df = db.get_shifts_by_date(target_date_str)
    try:
        target_date = datetime.strptime(target_date_str, '%Y-%m-%d').date()
    except ValueError:
        return b''

    driver_configs = _merged_yono_configs(target_date_str, db.get_all_driver_configs())
    wd = WEEKDAY_JA[target_date.weekday()]

    # ── 寸法定数 ──
    PAGE_W   = 110
    MARGIN   = 3
    CW       = PAGE_W - MARGIN * 2
    DATE_BAR = 18
    ROW_H    = 7.8
    HDR_H    = 8.2
    SPACING  = 1.0
    SEC_H    = 4.5
    LEFT_BAR = 3.0
    FOOTER_H = 5.0

    C_BG     = (245, 244, 241)
    C_WHITE  = (255, 255, 255)
    C_DARK   = (22,  22,  22)
    C_BORDER = (224, 221, 214)
    C_TEXT   = (26,  26,  26)
    C_MUTED  = (160, 160, 160)
    C_LABEL  = (140, 140, 140)

    COLOR_MAP = {
        '与野':    (67, 160,  71), '川口前川（スポット）':   (236,  72, 153),
        'ヤオコー': (249, 115,  22),
        '巣鴨':    (230,  81,   0),'イイダ':  ( 55,  71,  79),
        '滝野川':  ( 55,  71,  79),
        '高島平':  ( 13,  71, 161),'東天紅':  (106,  27, 154),
        'ハナマサ':   (240, 185,   0),
        'イオン板橋': (194, 113,  63),
        'ミート':  (219,  39, 119),
    }
    EARLY_COLORS = {
        'リネン': (13, 71, 161), 'リネン対面': (10, 48, 96),
        '洗濯':   (51, 105, 30), 'カゴ回収':   (40, 53, 147),
    }
    YONO_BADGE = {
        'sc4':   ((124,  58, 237), 'SC4走'),
        'sc5':   (( 22, 163,  74), 'SC5走'),
        'mae4':  (( 29,  78, 216), '前4走'),
        'mae5':  ((217, 119,   6), '前5走'),
        'roku':  ((248, 113, 113), '6走'),
        'shime': ((200, 200, 200), '配車'),
        'late':  ((156, 163, 175), '遅番'),
    }

    display_df_pre = df[~df['job_main'].fillna('').isin(EXCLUDED_JOBS)]
    early_df_pre   = display_df_pre[
        display_df_pre['job_early'].notna() & (display_df_pre['job_early'] != '')]

    def _get_yt(row):
        return driver_configs.get(row.get('driver', ''), 'normal')

    # コンテンツ高さを事前計算
    content_h = SEC_H
    for job in MAIN_JOBS_ORDER:
        rows_pre = display_df_pre[display_df_pre['job_main'] == job].to_dict('records')
        if not rows_pre: continue
        content_h += HDR_H + len(rows_pre) * ROW_H + SPACING
    if not early_df_pre.empty:
        content_h += SEC_H
        for _, grp in early_df_pre.groupby('job_early'):
            content_h += HDR_H + len(grp) * ROW_H + SPACING

    PAGE_H = DATE_BAR + 3 + content_h + FOOTER_H + 2

    pdf = FPDF(orientation='P', unit='mm', format=(PAGE_W, PAGE_H))
    pdf.add_page()
    pdf.set_auto_page_break(auto=False)
    font = _load_font(pdf)

    def sf(size): pdf.set_font(font if font else 'Helvetica', size=size)
    def t(s):     return s if font else s.encode('ascii', 'replace').decode()
    def fill(r, g, b): pdf.set_fill_color(r, g, b)
    def ink(r, g, b):  pdf.set_text_color(r, g, b)
    def draw(r, g, b): pdf.set_draw_color(r, g, b)

    # ── 背景 ──
    fill(*C_BG); draw(*C_BG)
    pdf.rect(0, 0, PAGE_W, PAGE_H, 'FD')

    # ── 日付ダークヘッダーバー ──
    fill(*C_DARK); draw(*C_DARK)
    pdf.rect(0, 0, PAGE_W, DATE_BAR, 'F')

    sf(14); ink(255, 255, 255)
    pdf.set_xy(MARGIN, 2.5)
    pdf.cell(42, 10, t(f"{target_date.month:02d}  /  {target_date.day:02d}"), align='L')

    sf(5); ink(100, 100, 100)
    pdf.set_xy(MARGIN + 43, 3)
    pdf.cell(20, 3, str(target_date.year), align='L')

    sf(7.5); ink(210, 210, 210)
    pdf.set_xy(MARGIN + 43, 7.5)
    pdf.cell(20, 5, t(f'{wd}曜日'), align='L')

    is_we    = _is_weekend(target_date)
    day_type = '休日' if is_we else '平日'
    bw_b, bh_b = 13, 4.5
    bx_b = PAGE_W - MARGIN - bw_b
    fill(150, 28, 28) if is_we else fill(25, 68, 145)
    draw(150, 28, 28) if is_we else draw(25, 68, 145)
    pdf.rect(bx_b, (DATE_BAR - bh_b) / 2, bw_b, bh_b, 'F')
    sf(5); ink(255, 255, 255)
    pdf.set_xy(bx_b, (DATE_BAR - bh_b) / 2 + 0.5)
    pdf.cell(bw_b, bh_b - 1, t(day_type), align='C')

    pdf.set_y(DATE_BAR + 3)

    if df.empty:
        sf(9); ink(*C_MUTED); pdf.set_x(MARGIN)
        pdf.cell(CW, 10, t('データがありません。'), align='C')
        return bytes(pdf.output())

    display_df = display_df_pre

    # ── セクションラベル ──
    def draw_section_label(text):
        y = pdf.get_y()
        sf(5); ink(*C_LABEL)
        pdf.set_xy(MARGIN, y + 1.5)
        pdf.cell(CW, SEC_H - 1.5, t(text), align='L')
        pdf.set_y(y + SEC_H)

    # ── カード（フルカラーヘッダー + 左ストライプ行）──
    def draw_card(label, rows, ar, ag, ab, hide_early=False, hide_badges=False, header_badge=None, sep_indices=None):
        if not rows: return
        cx, cy = MARGIN, pdf.get_y()

        # フルカラーヘッダー
        fill(ar, ag, ab); draw(ar, ag, ab)
        pdf.rect(cx, cy, CW, HDR_H, 'F')
        sf(7.5); ink(255, 255, 255)
        pdf.set_xy(cx + 2.5, cy + 1.2)
        pdf.cell(38, HDR_H - 2.4, t(label), align='L')

        # ヘッダーバッジ（スポット/早番）
        if header_badge:
            hb_text = header_badge[0]
            sf(5.5)
            bw_hdr = pdf.get_string_width(hb_text) + 5
            bh_hdr = HDR_H * 0.52
            lbl_w  = pdf.get_string_width(label)
            bx_hdr = cx + 3 + lbl_w + 2.5
            dr = max(0, ar - 35); dg = max(0, ag - 35); db = max(0, ab - 35)
            fill(dr, dg, db); draw(dr, dg, db)
            pdf.set_xy(bx_hdr, cy + (HDR_H - bh_hdr) / 2)
            pdf.cell(bw_hdr, bh_hdr, t(hb_text), fill=True, align='C')

        # 人数（右端）
        sf(6); ink(220, 220, 220)
        pdf.set_xy(cx, cy + 2)
        pdf.cell(CW - 2, HDR_H - 4, t(str(len(rows))), align='R')

        pdf.set_y(cy + HDR_H)

        # ドライバー行
        tag_h  = ROW_H * 0.50
        drv_fs = 7.5

        for idx, row in enumerate(rows):
            ry = pdf.get_y()
            fill(*C_WHITE); draw(*C_BORDER)
            pdf.rect(cx, ry, CW, ROW_H, 'FD')
            fill(ar, ag, ab); draw(ar, ag, ab)
            pdf.rect(cx, ry, LEFT_BAR, ROW_H, 'F')

            x_cur = cx + LEFT_BAR + 2.5

            if row.get('job_early') and not hide_early:
                fill(30, 64, 175); ink(255, 255, 255); sf(5.5)
                tw = pdf.get_string_width(row['job_early']) + 4
                draw(30, 64, 175)
                pdf.set_xy(x_cur, ry + (ROW_H - tag_h) / 2)
                pdf.cell(tw, tag_h, t(row['job_early']), fill=True, align='C')
                x_cur += tw + 2

            sf(drv_fs); ink(*C_TEXT)
            pdf.set_xy(x_cur, ry + (ROW_H - drv_fs * 0.35) / 2)
            _drv_disp = (row['driver'] + ' ✎') if row.get('is_manual') else row['driver']
            pdf.cell(CW - LEFT_BAR - 28, drv_fs * 0.35 + 1.5, t(_drv_disp), align='L')

            rx = cx + CW - 1.5
            def put_badge(lbl_b, br, bg_c, bb):
                nonlocal rx
                sf(5.5); bw_p = pdf.get_string_width(lbl_b) + 4
                rx -= bw_p + 1.5
                fill(br, bg_c, bb); draw(br, bg_c, bb); ink(255, 255, 255)
                pdf.set_xy(rx, ry + (ROW_H - tag_h) / 2)
                pdf.cell(bw_p, tag_h, t(lbl_b), fill=True, align='C')

            if not hide_badges:
                if row.get('special_flag'):  put_badge('特殊',  185, 28, 28)
                if row.get('yokonori_flag'): put_badge('横乗り', 180, 83,  9)
                # 与野タイプバッジは与野案件のみ表示
                if row.get('job_main') == '与野':
                    yt = _get_yt(row)
                    if yt in YONO_BADGE:
                        (br, bg_c, bb), lbl_b = YONO_BADGE[yt]
                        put_badge(lbl_b, br, bg_c, bb)

            pdf.set_y(ry + ROW_H)

            # グループ区切り線
            if sep_indices and (idx + 1) in sep_indices:
                draw(130, 140, 155); pdf.set_line_width(0.4)
                pdf.line(cx + LEFT_BAR, ry + ROW_H, cx + CW, ry + ROW_H)
                draw(*C_BORDER); pdf.set_line_width(0.1)

        pdf.set_y(cy + HDR_H + len(rows) * ROW_H + SPACING)

    # ── 案件別稼働 ──
    draw_section_label('案件別稼働')
    for job in MAIN_JOBS_ORDER:
        job_df_now = display_df[display_df['job_main'] == job]
        if job_df_now.empty: continue
        accent = COLOR_MAP.get(job, (80, 80, 80))
        if job == '与野':
            sorted_rows, sep_idx = _sorted_yono_rows(job_df_now, driver_configs)
            draw_card(job, sorted_rows, *accent, hide_early=True, sep_indices=sep_idx)
        else:
            draw_card(job, job_df_now.to_dict('records'), *accent, hide_early=True)

    # ── 早朝案件 ──
    early_df = display_df[
        display_df['job_early'].notna() & (display_df['job_early'] != '')]
    if not early_df.empty:
        draw_section_label('早朝案件')
        for ej, grp in early_df.groupby('job_early'):
            ec = EARLY_COLORS.get(ej, (13, 71, 161))
            draw_card(ej, grp.to_dict('records'), *ec, hide_early=True, hide_badges=True)

    # ── フッター ──
    fy = PAGE_H - FOOTER_H
    draw(*C_BORDER)
    pdf.line(MARGIN, fy, MARGIN + CW, fy)
    sf(5.5); ink(*C_MUTED)
    pdf.set_xy(MARGIN, fy + 1.5)
    pdf.cell(CW, 4, t(f'出力  {datetime.now().strftime("%Y.%m.%d  %H:%M")}'), align='R')

    return bytes(pdf.output())


# ────────────────────────────────────────────────
# タブ: 稼働確認
# ────────────────────────────────────────────────

def tab_view():
    available = db.get_available_dates()

    col1, col2 = st.columns(2)
    with col1:
        if st.button('⚡ 明日の稼働', use_container_width=True):
            st.session_state['view_date'] = (date.today() + timedelta(days=1)).strftime('%Y-%m-%d')
    with col2:
        if st.button('📅 今日の稼働', use_container_width=True):
            st.session_state['view_date'] = date.today().strftime('%Y-%m-%d')

    if available:
        min_d = datetime.strptime(min(available), '%Y-%m-%d').date()
        max_d = datetime.strptime(max(available), '%Y-%m-%d').date()
    else:
        min_d = date.today()
        max_d = date.today() + timedelta(days=31)

    default_val = date.today() + timedelta(days=1)
    if 'view_date' in st.session_state:
        try:
            default_val = datetime.strptime(st.session_state['view_date'], '%Y-%m-%d').date()
        except Exception:
            pass
    # min/max の範囲内にクランプ
    default_val = max(min_d, min(max_d, default_val))

    col_date, col_btn = st.columns([3, 1])
    with col_date:
        selected = st.date_input('日付を選択', value=default_val,
                                 min_value=min_d, max_value=max_d,
                                 format='YYYY/MM/DD',
                                 label_visibility='collapsed')
    with col_btn:
        if st.button('表示', use_container_width=True):
            st.session_state['view_date'] = selected.strftime('%Y-%m-%d')

    view_date_str = st.session_state.get(
        'view_date', (date.today() + timedelta(days=1)).strftime('%Y-%m-%d'))

    render_shift_view(view_date_str)

    # ── 与野タイプ 日付別手動設定 ──
    yono_shift_df = db.get_shifts_by_date(view_date_str)
    yono_drivers = sorted(
        yono_shift_df[yono_shift_df['job_main'] == '与野']['driver'].unique().tolist()
    ) if not yono_shift_df.empty else []

    if yono_drivers:
        st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
        st.markdown('<div class="section-label">与野タイプ設定（日付別）</div>', unsafe_allow_html=True)
        current_overrides = db.get_yono_overrides_by_date(view_date_str)

        with st.form(f'yono_override_form_{view_date_str}'):
            new_overrides = {}
            for driver in yono_drivers:
                current = current_overrides.get(driver, 'normal')
                if current not in YONO_TYPE_OPTIONS:
                    current = 'normal'
                col_name, col_sel = st.columns([2, 2])
                with col_name:
                    st.markdown(
                        f'<div style="display:flex;align-items:center;padding:0.45rem 0;">'
                        f'<span style="font-weight:600;font-size:0.95rem;color:#1e293b;">'
                        f'{driver}</span></div>',
                        unsafe_allow_html=True,
                    )
                with col_sel:
                    sel = st.selectbox(
                        label=driver,
                        options=YONO_TYPE_OPTIONS,
                        index=YONO_TYPE_OPTIONS.index(current),
                        format_func=lambda x: YONO_TYPE_LABELS[x],
                        key=f'yono_ov_{view_date_str}_{driver}',
                        label_visibility='collapsed',
                    )
                new_overrides[driver] = sel
            submitted_ov = st.form_submit_button('💾 与野タイプを保存', use_container_width=True)

        if submitted_ov:
            db.save_yono_overrides_bulk(view_date_str, new_overrides)
            st.success('✅ 与野タイプを保存しました。')
            st.rerun()

    # ── 手動修正 ──
    st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
    st.markdown('<div class="section-label">手動修正</div>', unsafe_allow_html=True)

    _shift_df    = yono_shift_df  # get_shifts_by_date() の結果（修正反映済み）
    _today_drvs  = sorted(_shift_df['driver'].dropna().unique().tolist()) if not _shift_df.empty else []
    _all_known   = db.get_all_known_drivers()

    _JOB_OPT   = MAIN_JOBS_ORDER + ['その他']
    _EARLY_OPT = ['（なし）'] + list(EARLY_JOB_COLORS.keys()) + ['その他']

    op = st.selectbox(
        '操作を選ぶ',
        ['担当変更', 'ドライバー追加', '差し替え', '休み・中止'],
        key='manual_op',
        label_visibility='collapsed',
    )

    if op == '担当変更':
        if not _today_drvs:
            st.caption('この日のシフトデータがありません。')
        else:
            with st.form('manual_change_form'):
                drv_c   = st.selectbox('ドライバー', _today_drvs, key='mc_driver')
                new_job = st.selectbox('メイン案件', _JOB_OPT, key='mc_new_job')
                cust_j  = st.text_input('案件名（自由入力）', key='mc_cust_j',
                                        placeholder='「その他」選択時に入力')
                new_ear = st.selectbox('早朝案件', _EARLY_OPT, key='mc_new_ear')
                cust_e  = st.text_input('早朝案件名（自由入力）', key='mc_cust_e',
                                        placeholder='「その他」選択時に入力')
                ok_c = st.form_submit_button('変更を保存', use_container_width=True)
            if ok_c:
                fj = cust_j.strip() if new_job == 'その他' else new_job
                fe = None
                if new_ear == 'その他':
                    fe = cust_e.strip() or None
                elif new_ear != '（なし）':
                    fe = new_ear
                db.save_shift_override(view_date_str, drv_c, 'upsert', job_main=fj, job_early=fe)
                st.success(f'✅ {drv_c} の担当を変更しました。')
                st.rerun()

    elif op == 'ドライバー追加':
        _not_today = [d for d in _all_known if d not in _today_drvs]
        with st.form('manual_add_form'):
            sel_d   = st.selectbox('ドライバー一覧', ['（直接入力する）'] + _not_today, key='ma_sel_d')
            txt_d   = st.text_input('または直接入力（こちらが優先）', key='ma_txt_d',
                                    placeholder='名前を直接入力')
            new_job = st.selectbox('メイン案件', _JOB_OPT, key='ma_new_job')
            cust_j  = st.text_input('案件名（自由入力）', key='ma_cust_j',
                                    placeholder='「その他」選択時に入力')
            new_ear = st.selectbox('早朝案件', _EARLY_OPT, key='ma_new_ear')
            cust_e  = st.text_input('早朝案件名（自由入力）', key='ma_cust_e',
                                    placeholder='「その他」選択時に入力')
            ok_a = st.form_submit_button('追加', use_container_width=True)
        if ok_a:
            drv_a = txt_d.strip() or (sel_d if sel_d != '（直接入力する）' else '')
            if not drv_a:
                st.warning('ドライバーを選択または入力してください。')
            else:
                fj = cust_j.strip() if new_job == 'その他' else new_job
                fe = None
                if new_ear == 'その他':
                    fe = cust_e.strip() or None
                elif new_ear != '（なし）':
                    fe = new_ear
                db.save_shift_override(view_date_str, drv_a, 'upsert', job_main=fj, job_early=fe)
                db.register_drivers_if_new([drv_a])
                st.success(f'✅ {drv_a} を追加しました。')
                st.rerun()

    elif op == '差し替え':
        if not _today_drvs:
            st.caption('この日のシフトデータがありません。')
        else:
            with st.form('manual_replace_form'):
                drv_a = st.selectbox('差し替え元（休みにする人）', _today_drvs, key='mr_drv_a')
                drv_b = st.selectbox('差し替え先（代わりに入る人）',
                                     _all_known if _all_known else ['（登録なし）'], key='mr_drv_b')
                ok_r  = st.form_submit_button('差し替え', use_container_width=True)
            if ok_r and drv_a != drv_b:
                row_a = _shift_df[_shift_df['driver'] == drv_a]
                if not row_a.empty:
                    a = row_a.iloc[0]
                    _je = a.get('job_early')
                    _je = None if (_je is None or (isinstance(_je, float) and pd.isna(_je))) else _je
                    db.save_shift_override(
                        view_date_str, drv_b, 'upsert',
                        job_main=a.get('job_main'),
                        job_early=_je,
                    )
                    db.save_shift_override(view_date_str, drv_a, 'delete')
                    db.register_drivers_if_new([drv_b])
                    st.success(f'✅ {drv_a} → {drv_b} に差し替えました。')
                    st.rerun()

    elif op == '休み・中止':
        if not _today_drvs:
            st.caption('この日のシフトデータがありません。')
        else:
            with st.form('manual_absent_form'):
                drv_d = st.selectbox('ドライバー', _today_drvs, key='md_drv')
                ok_d  = st.form_submit_button('休み・中止として保存', use_container_width=True)
            if ok_d:
                db.save_shift_override(view_date_str, drv_d, 'delete')
                st.success(f'✅ {drv_d} を休み・中止にしました。')
                st.rerun()

    # ── 修正済み一覧 ──
    _overrides = db.get_shift_overrides_by_date(view_date_str)
    if _overrides:
        st.markdown('<div class="section-label" style="margin-top:0.8rem;">修正済み一覧</div>',
                    unsafe_allow_html=True)
        for ov in _overrides:
            col_info, col_btn = st.columns([3, 1])
            with col_info:
                if ov['action'] == 'delete':
                    st.markdown(
                        f'<div style="padding:0.4rem 0;color:#ef4444;">✘ {ov["driver"]}（休み・中止）</div>',
                        unsafe_allow_html=True,
                    )
                else:
                    details = ov.get('job_main') or '—'
                    if ov.get('job_early'):
                        details += f'・{ov["job_early"]}'
                    st.markdown(
                        f'<div style="padding:0.4rem 0;color:#374151;">✎ {ov["driver"]} → {details}</div>',
                        unsafe_allow_html=True,
                    )
            with col_btn:
                if st.button('元に戻す',
                             key=f'revert_{ov["driver"]}_{view_date_str}',
                             use_container_width=True):
                    db.delete_shift_override(view_date_str, ov['driver'])
                    st.rerun()

    st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
    st.markdown('<div class="section-label">ダウンロード</div>', unsafe_allow_html=True)
    img_data = generate_day_image(view_date_str)
    st.download_button('🖼️ 画像として保存', data=img_data,
                       file_name=f'shift_{view_date_str}.png', mime='image/png',
                       disabled=not img_data, use_container_width=True,
                       key='dl_view')


# ────────────────────────────────────────────────
# タブ: ドライバー設定
# ────────────────────────────────────────────────

def tab_settings():
    st.caption('ドライバーごとに「与野」案件のデフォルトタイプを設定します。稼働確認画面の日付別設定が優先されます。')

    all_drivers    = db.get_all_drivers_extended()
    hidden_status  = db.get_driver_hidden_status()
    current_configs = db.get_all_driver_configs()

    active_drivers = [d for d in all_drivers if not hidden_status.get(d, False)]
    hidden_drivers = [d for d in all_drivers if hidden_status.get(d, False)]

    # ── 与野タイプ設定フォーム ──
    if active_drivers:
        with st.form('driver_config_form'):
            st.markdown('<div class="section-label">与野タイプ 固定設定</div>', unsafe_allow_html=True)
            new_configs  = {}
            hide_checked = {}
            for driver in active_drivers:
                current_type = current_configs.get(driver, 'normal')
                if current_type not in YONO_TYPE_OPTIONS:
                    current_type = 'normal'
                col_name, col_sel, col_hide = st.columns([2, 2, 1])
                with col_name:
                    st.markdown(
                        f'<div style="display:flex;align-items:center;padding:0.45rem 0;">'
                        f'<span style="font-weight:600;font-size:0.95rem;color:#1e293b;">{driver}</span></div>',
                        unsafe_allow_html=True,
                    )
                with col_sel:
                    selected_type = st.selectbox(
                        label=driver,
                        options=YONO_TYPE_OPTIONS,
                        index=YONO_TYPE_OPTIONS.index(current_type),
                        format_func=lambda x: YONO_TYPE_LABELS[x],
                        key=f'cfg_{driver}',
                        label_visibility='collapsed',
                    )
                with col_hide:
                    hide_checked[driver] = st.checkbox(
                        '非表示', key=f'hide_{driver}', value=False
                    )
                new_configs[driver] = selected_type

            st.markdown('<div style="height:0.5rem;"></div>', unsafe_allow_html=True)
            submitted = st.form_submit_button('💾 設定を保存', use_container_width=True)

        if submitted:
            db.save_driver_configs_bulk(new_configs)
            for driver, to_hide in hide_checked.items():
                if to_hide:
                    db.save_driver_hidden(driver, True)
            st.success('✅ 設定を保存しました。')
            st.rerun()
    else:
        st.markdown("""
        <div class="empty-state">
          <div class="empty-icon">⚙️</div>
          <p>シフトデータがありません。<br>先にPDFをアップロードしてください。</p>
        </div>""", unsafe_allow_html=True)

    # ── ドライバー追加 ──
    st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
    st.markdown('<div class="section-label">ドライバー追加</div>', unsafe_allow_html=True)
    col_input, col_btn = st.columns([3, 1])
    with col_input:
        new_driver_name = st.text_input(
            'ドライバー名', key='new_driver_input',
            label_visibility='collapsed', placeholder='ドライバー名を入力'
        )
    with col_btn:
        if st.button('追加', use_container_width=True, key='add_driver_btn'):
            name = new_driver_name.strip()
            if name:
                db.register_drivers_if_new([name])
                st.success(f'✅ {name} を追加しました。')
                st.rerun()
            else:
                st.warning('名前を入力してください。')

    # ── 非表示ドライバー管理 ──
    if hidden_drivers:
        st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
        st.markdown('<div class="section-label">非表示ドライバー（退職・休職）</div>', unsafe_allow_html=True)
        for driver in hidden_drivers:
            col_name, col_btn = st.columns([3, 1])
            with col_name:
                st.markdown(
                    f'<span style="color:#94a3b8;text-decoration:line-through;">{driver}</span>',
                    unsafe_allow_html=True,
                )
            with col_btn:
                if st.button('表示に戻す', key=f'unhide_{driver}', use_container_width=True):
                    db.save_driver_hidden(driver, False)
                    st.rerun()


# ────────────────────────────────────────────────
# タブ: アップロード
# ────────────────────────────────────────────────

def tab_upload():
    st.markdown("""
    <div class="upload-hint">
      <strong>月初にシフトPDFをアップロード</strong><br>
      同月のデータが既にある場合は上書きされます
    </div>""", unsafe_allow_html=True)

    today = date.today()
    col1, col2 = st.columns(2)
    with col1:
        sel_year  = st.selectbox('年', [today.year, today.year + 1], index=0)
    with col2:
        sel_month = st.selectbox('月', list(range(1, 13)), index=today.month - 1)

    year_month = f'{sel_year}-{sel_month:02d}'
    uploaded   = st.file_uploader('PDFファイルを選択', type=['pdf'], label_visibility='collapsed')

    if uploaded is not None:
        st.info(f'📎 {uploaded.name}  ({uploaded.size:,} bytes)')

        col_dbg, col_parse = st.columns([1, 1])
        with col_dbg:
            debug_mode = st.checkbox('生テーブル確認')
        with col_parse:
            do_parse = st.button('🔍 解析開始', use_container_width=True)

        if debug_mode:
            pdf_bytes_dbg = uploaded.read()
            with st.spinner('読み取り中...'):
                raw = parser.debug_raw_table(pdf_bytes_dbg)
            if raw:
                st.caption('生テーブル（先頭5行）')
                st.dataframe(pd.DataFrame(raw[:5]), use_container_width=True)
            else:
                st.warning('テーブルを検出できませんでした。')
            uploaded.seek(0)

        if do_parse:
            with st.spinner('PDFを解析中...'):
                try:
                    pdf_bytes = uploaded.read()
                    shifts    = parser.parse_pdf(pdf_bytes, year_month)

                    if not shifts:
                        st.error('シフトデータを抽出できませんでした。\n'
                                 '「生テーブル確認」でテーブルを確認してください。')
                        return

                    upload_id = str(uuid.uuid4())
                    db.save_shifts(shifts, upload_id, year_month)
                    db.save_upload_record(upload_id, uploaded.name, year_month, len(shifts))
                    # PDFに含まれるドライバーを自動登録
                    db.register_drivers_if_new(list({s['driver'] for s in shifts}))
                    st.success(f'✅ 解析完了  {len(shifts):,} 件を保存しました')

                    sdf = pd.DataFrame(shifts)
                    if not sdf.empty:
                        st.dataframe(
                            sdf.groupby('date').size().reset_index(name='件数'),
                            use_container_width=True, height=280,
                        )
                except Exception as e:
                    st.error(f'解析中にエラーが発生しました:\n{e}')

    st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
    st.markdown('<div class="section-label">アップロード履歴</div>', unsafe_allow_html=True)
    history = db.get_upload_history()
    if history.empty:
        st.caption('アップロード履歴はありません。')
    else:
        st.dataframe(
            history[['filename', 'year_month', 'record_count', 'uploaded_at']].rename(columns={
                'filename': 'ファイル名', 'year_month': '対象年月',
                'record_count': '件数', 'uploaded_at': 'アップロード日時',
            }),
            use_container_width=True, hide_index=True,
        )


# ────────────────────────────────────────────────
# タブ: ダウンロード
# ────────────────────────────────────────────────

def tab_download():
    available = db.get_available_dates()
    if not available:
        st.markdown("""
        <div class="empty-state">
          <div class="empty-icon">📂</div>
          <p>ダウンロードできるデータがありません。</p>
        </div>""", unsafe_allow_html=True)
        return

    months_available = sorted(set(d[:7] for d in available), reverse=True)
    sel_month = st.selectbox('対象年月', months_available)

    dates_in_month = sorted([d for d in available if d.startswith(sel_month)])
    if dates_in_month:
        st.markdown('<div class="section-label">日付を選んで画像ダウンロード</div>', unsafe_allow_html=True)
        sel_date = st.selectbox('日付', dates_in_month, key='dl_date')
        img_data = generate_day_image(sel_date)
        st.download_button('🖼️ 画像として保存', data=img_data,
                           file_name=f'shift_{sel_date}.png', mime='image/png',
                           disabled=not img_data, use_container_width=True,
                           key='dl_download')

    st.markdown('<hr class="thin-divider">', unsafe_allow_html=True)
    st.markdown(f'<div class="section-label">{sel_month} データ一覧</div>', unsafe_allow_html=True)
    df = db.get_all_shifts_for_month(sel_month)
    if df.empty:
        st.caption('データがありません。')
    else:
        df['special_flag'] = df['special_flag'].map({0: '', 1: '特殊'})
        df.columns = ['ドライバー', '日付', 'メイン案件', '早朝案件', '特殊フラグ']
        st.dataframe(df, use_container_width=True, hide_index=True)


# ────────────────────────────────────────────────
# メインエントリポイント
# ────────────────────────────────────────────────

# ────────────────────────────────────────────────
# クッキー認証
# ────────────────────────────────────────────────

COOKIE_NAME   = 'shift_auth'
COOKIE_EXPIRY = 30  # days（iPhoneSafariでは7日前後で削除される場合あり）


def _get_cookie_secret() -> str:
    """署名用シークレットを Secrets から取得。未設定なら空文字。"""
    try:
        return st.secrets['COOKIE_SECRET']
    except Exception:
        return ''


def _make_auth_token(secret: str) -> str:
    """HMAC-SHA256 署名付き認証トークンを生成する。"""
    payload = 'shift-auth-v1'
    sig = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
    return f'{payload}.{sig}'


def _verify_auth_token(token: str, secret: str) -> bool:
    """署名付き認証トークンを検証する（タイミング攻撃耐性あり）。"""
    try:
        payload, sig = token.split('.', 1)
        if payload != 'shift-auth-v1':
            return False
        expected = hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(sig, expected)
    except Exception:
        return False


def _check_password() -> bool:
    """パスワードゲート。認証済みなら True を返す。"""
    if st.session_state.get('_authenticated'):
        return True

    try:
        correct = st.secrets['APP_PASSWORD']
    except Exception:
        correct = os.environ.get('APP_PASSWORD', 'shift2026')

    cookie_secret = _get_cookie_secret()

    # CookieManager（同じ key='shift_cm' で session 内に1インスタンス共有）
    cm = stx.CookieManager(key='shift_cm')

    # ── クッキーによる自動ログイン ──
    if cookie_secret:
        cookie_val = cm.get(COOKIE_NAME)
        if cookie_val and _verify_auth_token(str(cookie_val), cookie_secret):
            st.session_state['_authenticated'] = True
            return True

    # ── ログイン画面 ──
    st.markdown("""
    <style>
    .login-wrap {
        max-width: 360px;
        margin: 5rem auto 0;
        padding: 2.5rem 2rem;
        background: #fff;
        border: 1px solid #e8e6df;
        border-top: 4px solid #1a1a1a;
        border-radius: 4px;
    }
    .login-wrap h2 {
        font-size: 1.1rem;
        font-weight: 700;
        letter-spacing: 0.1em;
        color: #1a1a1a;
        margin: 0 0 0.3rem;
    }
    .login-wrap p {
        font-size: 0.78rem;
        color: #aaa;
        margin: 0 0 1.5rem;
        letter-spacing: 0.05em;
    }
    </style>
    <div class="login-wrap">
      <h2>SHIFT  SYSTEM</h2>
      <p>Logistics · Operations</p>
    </div>
    """, unsafe_allow_html=True)

    pwd = st.text_input('パスワード', type='password', placeholder='パスワードを入力')

    if st.button('ログイン', use_container_width=True):
        if pwd == correct:
            st.session_state['_authenticated'] = True
            if cookie_secret:
                token  = _make_auth_token(cookie_secret)
                expiry = datetime.now() + timedelta(days=COOKIE_EXPIRY)
                cm.set(COOKIE_NAME, token, expires_at=expiry)
            st.rerun()
        else:
            st.error('パスワードが違います')
    return False


def main():
    setup_page()

    if not _check_password():
        return

    db.init_db()

    today = date.today()
    wd_today = WEEKDAY_JA[today.weekday()]
    st.markdown(f"""
    <div class="app-header">
      <div class="brand">Logistics · Operations</div>
      <h1>シフト確認</h1>
      <div class="today-line">TODAY &nbsp; {today.year}.{today.month:02d}.{today.day:02d} &nbsp; {wd_today}曜日</div>
    </div>""", unsafe_allow_html=True)

    # ── ログアウトボタン ──
    if _get_cookie_secret():
        cm_main = stx.CookieManager(key='shift_cm')
        _, col_logout = st.columns([9, 1])
        with col_logout:
            if st.button('ログアウト', key='btn_logout', use_container_width=True):
                cm_main.delete(COOKIE_NAME)
                st.session_state.pop('_authenticated', None)
                st.rerun()

    tabs = st.tabs(['稼働確認', '設定', 'アップロード', 'ダウンロード'])
    with tabs[0]: tab_view()
    with tabs[1]: tab_settings()
    with tabs[2]: tab_upload()
    with tabs[3]: tab_download()


if __name__ == '__main__':
    main()
