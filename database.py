"""
database.py - SQLite データベース操作
"""
import sqlite3
import pandas as pd
from pathlib import Path
from datetime import datetime

# Fly.io の永続ボリューム(/data)があればそちらを使う
_data_dir = Path("/data") if Path("/data").exists() else Path(__file__).parent
DB_PATH = _data_dir / "shift_data.db"


def init_db():
    """データベースとテーブルを初期化する"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    c.execute('''
        CREATE TABLE IF NOT EXISTS shifts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            driver      TEXT    NOT NULL,
            date        TEXT    NOT NULL,
            job_main    TEXT,
            job_early   TEXT,
            special_flag INTEGER DEFAULT 0,
            upload_id   TEXT,
            created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    c.execute('''
        CREATE TABLE IF NOT EXISTS uploads (
            id           TEXT PRIMARY KEY,
            filename     TEXT,
            year_month   TEXT,
            record_count INTEGER,
            uploaded_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # ドライバーごとの与野タイプ設定（固定スポット用）
    # yono_type: 'normal'=通常 / 'spot'=スポット / 'early_shift'=早番
    c.execute('''
        CREATE TABLE IF NOT EXISTS driver_config (
            driver      TEXT PRIMARY KEY,
            yono_type   TEXT NOT NULL DEFAULT 'normal',
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    ''')

    # 日付別の与野タイプ手動設定（稼働確認画面UIから保存）
    c.execute('''
        CREATE TABLE IF NOT EXISTS yono_overrides (
            date        TEXT NOT NULL,
            driver      TEXT NOT NULL,
            yono_type   TEXT NOT NULL DEFAULT 'normal',
            updated_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (date, driver)
        )
    ''')

    # 手動シフト修正（担当変更・追加・差し替え・休み）
    c.execute('''
        CREATE TABLE IF NOT EXISTS shift_overrides (
            date         TEXT NOT NULL,
            driver       TEXT NOT NULL,
            action       TEXT NOT NULL DEFAULT 'upsert',
            job_main     TEXT,
            job_early    TEXT,
            special_flag INTEGER DEFAULT 0,
            updated_at   TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (date, driver)
        )
    ''')

    # shifts に yono_type 列を追加（既存テーブルへの移行対応）
    try:
        c.execute("ALTER TABLE shifts ADD COLUMN yono_type TEXT DEFAULT 'normal'")
    except Exception:
        pass
    # shifts に yokonori_flag 列を追加（既存テーブルへの移行対応）
    try:
        c.execute("ALTER TABLE shifts ADD COLUMN yokonori_flag INTEGER DEFAULT 0")
    except Exception:
        pass
    # driver_config に hidden 列を追加（既存テーブルへの移行対応）
    try:
        c.execute("ALTER TABLE driver_config ADD COLUMN hidden INTEGER DEFAULT 0")
    except Exception:
        pass

    conn.commit()
    conn.close()


def save_shifts(shifts_data: list, upload_id: str, year_month: str):
    """
    シフトデータを保存する。
    同月のデータが既に存在する場合は上書きする。
    """
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # 同月の既存データを削除（再アップロード対応）
    c.execute("DELETE FROM shifts WHERE date LIKE ?", (f"{year_month}%",))

    for shift in shifts_data:
        c.execute('''
            INSERT INTO shifts (driver, date, job_main, job_early, special_flag, yono_type, yokonori_flag, upload_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            shift['driver'],
            shift['date'],
            shift.get('job_main'),
            shift.get('job_early'),
            int(shift.get('special_flag', 0)),
            shift.get('yono_type', 'normal'),
            int(shift.get('yokonori_flag', 0)),
            upload_id,
        ))

    conn.commit()
    conn.close()


def save_upload_record(upload_id: str, filename: str, year_month: str, record_count: int):
    """アップロード履歴を保存する"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT OR REPLACE INTO uploads (id, filename, year_month, record_count)
        VALUES (?, ?, ?, ?)
    ''', (upload_id, filename, year_month, record_count))
    conn.commit()
    conn.close()


def get_shifts_by_date(target_date: str) -> pd.DataFrame:
    """指定日のシフトを全件取得する（手動修正を反映）"""
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT * FROM shifts WHERE date = ? ORDER BY driver",
        conn, params=(target_date,),
    )
    overrides = pd.read_sql_query(
        "SELECT * FROM shift_overrides WHERE date = ?",
        conn, params=(target_date,),
    )
    conn.close()

    df['is_manual'] = False

    if overrides.empty:
        return df

    # delete アクション: そのドライバーを除外
    delete_drivers = set(overrides[overrides['action'] == 'delete']['driver'].tolist())
    if delete_drivers:
        df = df[~df['driver'].isin(delete_drivers)].copy()
        df.reset_index(drop=True, inplace=True)

    # upsert アクション: 既存行の更新 or 新規追加
    for _, ov in overrides[overrides['action'] == 'upsert'].iterrows():
        driver = ov['driver']
        jm  = None if pd.isna(ov['job_main'])    else ov['job_main']
        je  = None if pd.isna(ov['job_early'])   else ov['job_early']
        sf  = 0    if pd.isna(ov['special_flag']) else int(ov['special_flag'])
        if driver in df['driver'].values:
            mask = df['driver'] == driver
            df.loc[mask, 'job_main']    = jm
            df.loc[mask, 'job_early']   = je
            df.loc[mask, 'special_flag'] = sf
            df.loc[mask, 'is_manual']   = True
        else:
            base_cols = [c for c in df.columns if c != 'is_manual']
            new_row = {c: None for c in base_cols}
            new_row.update({
                'driver': driver,
                'date': target_date,
                'job_main': jm,
                'job_early': je,
                'special_flag': sf,
                'yono_type': 'normal',
                'yokonori_flag': 0,
                'is_manual': True,
            })
            df = pd.concat([df, pd.DataFrame([new_row])], ignore_index=True)

    return df


def get_available_dates() -> list:
    """データが存在する日付の一覧を返す"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT DISTINCT date FROM shifts ORDER BY date")
    dates = [row[0] for row in c.fetchall()]
    conn.close()
    return dates


def get_upload_history() -> pd.DataFrame:
    """アップロード履歴を返す"""
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT * FROM uploads ORDER BY uploaded_at DESC",
        conn,
    )
    conn.close()
    return df


def get_all_shifts_for_month(year_month: str) -> pd.DataFrame:
    """指定月の全シフトを返す（CSVダウンロード用）"""
    conn = sqlite3.connect(DB_PATH)
    df = pd.read_sql_query(
        "SELECT driver, date, job_main, job_early, special_flag "
        "FROM shifts WHERE date LIKE ? ORDER BY date, driver",
        conn,
        params=(f"{year_month}%",),
    )
    conn.close()
    return df


def delete_month_data(year_month: str):
    """指定月のデータを全削除する"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM shifts WHERE date LIKE ?", (f"{year_month}%",))
    c.execute("DELETE FROM uploads WHERE year_month = ?", (year_month,))
    conn.commit()
    conn.close()


# ────────────────────────────────────────────────
# ドライバー設定
# ────────────────────────────────────────────────

def get_all_driver_configs() -> dict:
    """全ドライバーの設定を返す。{driver: yono_type}"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT driver, yono_type FROM driver_config")
    result = {row[0]: row[1] for row in c.fetchall()}
    conn.close()
    return result


def save_driver_config(driver: str, yono_type: str):
    """ドライバーの与野タイプを保存する"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO driver_config (driver, yono_type, updated_at)
        VALUES (?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(driver) DO UPDATE SET
            yono_type  = excluded.yono_type,
            updated_at = CURRENT_TIMESTAMP
    ''', (driver, yono_type))
    conn.commit()
    conn.close()


def save_driver_configs_bulk(configs: dict):
    """ドライバー設定を一括保存する。{driver: yono_type}"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    for driver, yono_type in configs.items():
        c.execute('''
            INSERT INTO driver_config (driver, yono_type, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(driver) DO UPDATE SET
                yono_type  = excluded.yono_type,
                updated_at = CURRENT_TIMESTAMP
        ''', (driver, yono_type))
    conn.commit()
    conn.close()


def get_yono_overrides_by_date(target_date: str) -> dict:
    """指定日の与野タイプ手動設定を返す。{driver: yono_type}"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT driver, yono_type FROM yono_overrides WHERE date = ?", (target_date,))
    result = {row[0]: row[1] for row in c.fetchall()}
    conn.close()
    return result


def save_yono_overrides_bulk(target_date: str, overrides: dict):
    """日付別与野タイプを一括保存する。{driver: yono_type}"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    for driver, yono_type in overrides.items():
        c.execute('''
            INSERT INTO yono_overrides (date, driver, yono_type, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(date, driver) DO UPDATE SET
                yono_type  = excluded.yono_type,
                updated_at = CURRENT_TIMESTAMP
        ''', (target_date, driver, yono_type))
    conn.commit()
    conn.close()


def get_all_known_drivers() -> list:
    """シフトデータに存在する全ドライバー名を返す（非表示除く）"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    # driver_config で hidden=1 のドライバーを除外
    c.execute("""
        SELECT DISTINCT s.driver FROM shifts s
        LEFT JOIN driver_config dc ON s.driver = dc.driver
        WHERE COALESCE(dc.hidden, 0) = 0
        ORDER BY s.driver
    """)
    drivers = [row[0] for row in c.fetchall()]
    conn.close()
    return drivers


def register_drivers_if_new(drivers: list):
    """ドライバーリストをdriver_configに登録する（未登録のみ）"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    for driver in drivers:
        c.execute('''
            INSERT OR IGNORE INTO driver_config (driver, yono_type, hidden)
            VALUES (?, 'normal', 0)
        ''', (driver,))
    conn.commit()
    conn.close()


def save_driver_hidden(driver: str, hidden: bool):
    """ドライバーの非表示フラグを保存する"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO driver_config (driver, yono_type, hidden, updated_at)
        VALUES (?, 'normal', ?, CURRENT_TIMESTAMP)
        ON CONFLICT(driver) DO UPDATE SET
            hidden     = excluded.hidden,
            updated_at = CURRENT_TIMESTAMP
    ''', (driver, int(hidden)))
    conn.commit()
    conn.close()


def get_driver_hidden_status() -> dict:
    """全ドライバーの非表示フラグを返す。{driver: bool}"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT driver, hidden FROM driver_config")
    result = {row[0]: bool(row[1]) for row in c.fetchall()}
    conn.close()
    return result


def get_all_drivers_extended() -> list:
    """設定タブ用：シフトDB + driver_config の全ドライバーをソートして返す"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT DISTINCT driver FROM shifts")
    shift_drivers = {row[0] for row in c.fetchall()}
    c.execute("SELECT driver FROM driver_config")
    config_drivers = {row[0] for row in c.fetchall()}
    conn.close()
    return sorted(shift_drivers | config_drivers)


# ────────────────────────────────────────────────
# 手動シフト修正
# ────────────────────────────────────────────────

def get_shift_overrides_by_date(target_date: str) -> list:
    """指定日の手動修正一覧を返す"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute(
        "SELECT driver, action, job_main, job_early, special_flag "
        "FROM shift_overrides WHERE date = ? ORDER BY driver",
        (target_date,),
    )
    rows = [
        {'driver': r[0], 'action': r[1], 'job_main': r[2],
         'job_early': r[3], 'special_flag': r[4]}
        for r in c.fetchall()
    ]
    conn.close()
    return rows


def save_shift_override(date: str, driver: str, action: str,
                        job_main=None, job_early=None, special_flag=0):
    """手動修正を保存する（UPSERT）"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute('''
        INSERT INTO shift_overrides (date, driver, action, job_main, job_early, special_flag, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ON CONFLICT(date, driver) DO UPDATE SET
            action       = excluded.action,
            job_main     = excluded.job_main,
            job_early    = excluded.job_early,
            special_flag = excluded.special_flag,
            updated_at   = CURRENT_TIMESTAMP
    ''', (date, driver, action, job_main, job_early, int(special_flag or 0)))
    conn.commit()
    conn.close()


def delete_shift_override(date: str, driver: str):
    """手動修正を削除する（元に戻す）"""
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("DELETE FROM shift_overrides WHERE date = ? AND driver = ?", (date, driver))
    conn.commit()
    conn.close()
