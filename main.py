import argparse, copy, hmac, ipaddress, json, logging, math, os, pwd, queue, re, secrets, serial, signal, sqlite3, statistics, subprocess, sys, tempfile, threading, time, uuid, webbrowser, zlib
from datetime import datetime, timedelta
from functools import lru_cache
from pathlib import Path
from typing import Callable, List, Optional
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from flask import Flask, Response, abort, jsonify, redirect, render_template, request, session
from serial.tools import list_ports
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.serving import make_server
try:
    import tkinter as tk
    from tkinter import font as tkfont, messagebox, ttk
except ImportError:
    tk = tkfont = messagebox = ttk = None
config = sys.modules[__name__]
MEGA_PORT = os.environ.get('FISHTANK_MEGA_PORT', 'auto-mega')
BAUD_RATE = 115200
CAMERA_WIDTH = 960
CAMERA_HEIGHT = 540
CAMERA_FPS_DELAY = 1.0 / 12.0
JPEG_QUALITY = 50
CAMERA_VIEWER_TIMEOUT = 8
MAX_CAMERA_VIEWERS = max(1, int(os.environ.get('FISHTANK_MAX_CAMERA_VIEWERS', '3')))
WEBSITE_VIEWER_TIMEOUT = 20
MAX_WEBSITE_VIEWERS = max(1, int(os.environ.get('FISHTANK_MAX_WEBSITE_VIEWERS', '5')))
MAX_ADMIN_SESSIONS = 2
ADMIN_PIN = os.environ.get('FISHTANK_ADMIN_PIN', 'admin123')
APP_SECRET_KEY = os.environ.get('FISHTANK_SECRET_KEY') or secrets.token_hex(32)
DB_FILE = os.environ.get('FISHTANK_DB_FILE', str(Path(__file__).with_name('fish_tank_state.db')))
FEEDING_TIMEZONE = os.environ.get('FISHTANK_FEEDING_TIMEZONE', 'Asia/Manila')
FEEDING_GRACE_SECONDS = max(0, int(os.environ.get('FISHTANK_FEEDING_GRACE_SECONDS', '300')))
TEMP_LIMIT_C = 29.0
TEMP_OVERHEAT_LIMIT_C = 32.0
TURBIDITY_LIMIT_NTU = 300.0
TURBIDITY_CRITICAL_NTU = 600.0
SIMULATE_SENSORS = False
DEVELOPER_OPTIONS = True
PH_SETTLE_SECONDS = 120.0
QUALITY_CONFIRM_SECONDS = 5.0
QUALITY_MAX_PACKET_GAP_SECONDS = 3.0
PH_LOW_LIMIT = 6.5
PH_HIGH_LIMIT = 8.0
PH_CRITICAL_LOW_LIMIT = 6.0
PH_CRITICAL_HIGH_LIMIT = 8.5
PREDICTION_DELAY_SECONDS = 30.0
PREDICTION_ALERT_DURATION_SECONDS = 30.0
TREND_WINDOW_SECONDS = PREDICTION_DELAY_SECONDS
HISTORY_KEEP_SECONDS = 300.0
HISTORY_SAMPLE_INTERVAL = 3.0
MAX_TK_ALERTS = 5
NOISE_TOLERANCE = {'temp': 0.05, 'turbidity': 1.0, 'turbidity_adc': 2.0, 'ph': 0.01}
MIN_RISE_PER_SECOND = {'temp': 0.005, 'turbidity': 0.2, 'turbidity_adc': 1.0, 'ph': 0.001}
sensor_data = {'temp': '--', 'float_stat': '--', 'turbidity': '--', 'turbidity_adc': None, 'ph': '--'}
sensor_history = {'temp': [], 'turbidity': [], 'turbidity_adc': [], 'ph': []}
last_history_sample_at = {'temp': 0.0, 'turbidity': 0.0, 'turbidity_adc': 0.0, 'ph': 0.0}
active_prediction_alerts = {}
active_camera_viewers = {}
active_website_viewers = {}
serial_ports = []
output_serial_ports = []
input_serial_ports = []
shutting_down = False
settings_version = 0
last_sensor_received_at = 0.0
MAX_FEED_CYCLES = (1 << 32) - 1
WEB_HOST = os.environ.get('FISHTANK_HOST', '0.0.0.0')
WEB_PORT = int(os.environ.get('FISHTANK_PORT', '5000'))
sensor_lock = threading.RLock()
prediction_lock = threading.Lock()
camera_lock = threading.RLock()
website_viewer_lock = threading.RLock()
serial_write_lock = threading.RLock()
feeding_schedule_lock = threading.RLock()
WEEKDAY_NAMES = ('Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday')
FEED_TIME_PATTERN = re.compile('^(?:[01]\\d|2[0-3]):[0-5]\\d$')
EVERY_DAY = 7
FEEDING_DAY_NAMES = (*WEEKDAY_NAMES, 'Every day (Monday–Sunday)')
def db_connect():
    return sqlite3.connect(DB_FILE, timeout=10)
def init_database():
    with db_connect() as conn:
        conn.execute('BEGIN IMMEDIATE')
        conn.execute('\n            CREATE TABLE IF NOT EXISTS app_state (\n                key TEXT PRIMARY KEY,\n                value TEXT NOT NULL,\n                updated_at REAL NOT NULL\n            )\n            ')
        conn.execute('\n            CREATE TABLE IF NOT EXISTS feeding_schedules (\n                id INTEGER PRIMARY KEY AUTOINCREMENT,\n                day_of_week INTEGER NOT NULL CHECK(day_of_week BETWEEN 0 AND 7),\n                feed_time TEXT NOT NULL,\n                enabled INTEGER NOT NULL DEFAULT 1 CHECK(enabled IN (0, 1)),\n                last_triggered_date TEXT,\n                last_triggered_at REAL,\n                last_status TEXT,\n                created_at REAL NOT NULL,\n                updated_at REAL NOT NULL,\n                UNIQUE(day_of_week, feed_time)\n            )\n            ')
        schema = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='feeding_schedules'").fetchone()[0]
        if re.search('BETWEEN\\s+0\\s+AND\\s+6', schema, re.I):
            sequence = None
            if conn.execute("SELECT 1 FROM sqlite_master WHERE name='sqlite_sequence'").fetchone():
                sequence = conn.execute("SELECT seq FROM sqlite_sequence WHERE name='feeding_schedules'").fetchone()
            replacement = re.sub('BETWEEN\\s+0\\s+AND\\s+6', 'BETWEEN 0 AND 7', schema, flags=re.I)
            replacement = replacement.replace('feeding_schedules', 'feeding_schedules_new', 1)
            conn.execute(replacement)
            conn.execute('INSERT INTO feeding_schedules_new SELECT * FROM feeding_schedules')
            conn.execute('DROP TABLE feeding_schedules')
            conn.execute('ALTER TABLE feeding_schedules_new RENAME TO feeding_schedules')
            if sequence:
                conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq, ?) WHERE name='feeding_schedules'", (sequence[0],))
        conn.execute('\n            CREATE INDEX IF NOT EXISTS idx_feeding_schedules_due\n            ON feeding_schedules(enabled, day_of_week, feed_time)\n            ')
        columns = {row[1] for row in conn.execute('PRAGMA table_info(feeding_schedules)')}
        if 'cycles' not in columns:
            conn.execute('ALTER TABLE feeding_schedules ADD COLUMN cycles INTEGER NOT NULL DEFAULT 3')
        conn.execute('CREATE TABLE IF NOT EXISTS feeding_jobs (\n            id INTEGER PRIMARY KEY AUTOINCREMENT, cycles INTEGER NOT NULL,\n            source TEXT NOT NULL, schedule_id INTEGER, trigger_date TEXT,\n            status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL)')
        installed = conn.execute("SELECT 1 FROM app_state WHERE key='tank_defaults_v2'").fetchone()
        if not installed:
            now = time.time()
            if not conn.execute('SELECT 1 FROM feeding_schedules LIMIT 1').fetchone():
                conn.executemany('INSERT INTO feeding_schedules(day_of_week, feed_time, cycles, created_at, updated_at) VALUES (?, ?, 3, ?, ?)', [(EVERY_DAY, feed_time, now, now) for feed_time in ('07:00', '19:00')])
            for old, new in [({'limit_temp': 30, 'limit_temp_critical': 35}, {'limit_temp': 29, 'limit_temp_critical': 32}), ({'limit_ph_low': 6.5, 'limit_ph_high': 8.5, 'limit_ph_critical_low': 6, 'limit_ph_critical_high': 9}, {'limit_ph_high': 8, 'limit_ph_critical_high': 8.5})]:
                if all((conn.execute('SELECT 1 FROM app_state WHERE key=? AND CAST(value AS REAL)=?', (key, value)).fetchone() for key, value in old.items())):
                    conn.executemany('UPDATE app_state SET value=?, updated_at=? WHERE key=?', [(str(value), now, key) for key, value in new.items()])
            conn.execute("INSERT INTO app_state VALUES ('tank_defaults_v2', '1', ?)", (now,))
        create_tables(conn)
        conn.commit()
def validate_feed_cycles(value):
    if isinstance(value, bool) or not re.fullmatch('[0-9]+', str(value)):
        raise ValueError('Cycles must be a positive whole number')
    cycles = int(value)
    if cycles < 1:
        raise ValueError('Cycles must be a positive whole number')
    if cycles > MAX_FEED_CYCLES:
        raise ValueError('Cycle count exceeds the Mega counter capacity (4,294,967,295)')
    return cycles
def validate_feeding_day(day_of_week):
    if isinstance(day_of_week, bool) or not re.fullmatch('[0-7]', str(day_of_week)):
        raise ValueError('Select Monday–Sunday or Every day')
    try:
        day = int(day_of_week)
    except (TypeError, ValueError):
        raise ValueError('Select Monday–Sunday or Every day')
    if day < 0 or day > 7:
        raise ValueError('Select Monday–Sunday or Every day')
    return day
def validate_feed_time(feed_time):
    value = str(feed_time or '').strip()
    if not FEED_TIME_PATTERN.fullmatch(value):
        raise ValueError('Time must use the 24-hour HH:MM format')
    return value
def normalize_schedule_enabled(enabled):
    if isinstance(enabled, bool):
        return enabled
    if enabled in (1, '1', 'true', 'True', 'yes', 'on'):
        return True
    if enabled in (0, '0', 'false', 'False', 'no', 'off'):
        return False
    raise ValueError('Enabled must be true or false')
def _schedule_row_to_dict(row):
    return {'id': int(row['id']), 'day': int(row['day_of_week']), 'dayName': FEEDING_DAY_NAMES[int(row['day_of_week'])], 'time': row['feed_time'], 'enabled': bool(row['enabled']), 'cycles': int(row['cycles']), 'lastTriggeredDate': row['last_triggered_date'], 'lastTriggeredAt': row['last_triggered_at'], 'lastStatus': row['last_status']}
def get_feeding_schedules():
    with feeding_schedule_lock, db_connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute('\n            SELECT id, day_of_week, feed_time, enabled, cycles,\n                   last_triggered_date, last_triggered_at, last_status\n            FROM feeding_schedules\n            ORDER BY day_of_week, feed_time, id\n            ').fetchall()
    return [_schedule_row_to_dict(row) for row in rows]
def create_feeding_schedule(day_of_week, feed_time, enabled=True, cycles=3):
    cycles = validate_feed_cycles(cycles)
    day = validate_feeding_day(day_of_week)
    scheduled_time = validate_feed_time(feed_time)
    is_enabled = normalize_schedule_enabled(enabled)
    now = time.time()
    try:
        with feeding_schedule_lock, db_connect() as conn:
            cursor = conn.execute('\n                INSERT INTO feeding_schedules\n                    (day_of_week, feed_time, enabled, cycles, created_at, updated_at)\n                VALUES (?, ?, ?, ?, ?, ?)\n                ', (day, scheduled_time, int(is_enabled), cycles, now, now))
            schedule_id = cursor.lastrowid
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise ValueError('A feeding schedule already exists for that day and time') from exc
    return get_feeding_schedule(schedule_id)
def get_feeding_schedule(schedule_id):
    try:
        normalized_id = int(schedule_id)
    except (TypeError, ValueError):
        return None
    with feeding_schedule_lock, db_connect() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('\n            SELECT id, day_of_week, feed_time, enabled, cycles,\n                   last_triggered_date, last_triggered_at, last_status\n            FROM feeding_schedules WHERE id = ?\n            ', (normalized_id,)).fetchone()
    return _schedule_row_to_dict(row) if row else None
def update_feeding_schedule(schedule_id, day_of_week, feed_time, enabled, cycles=None):
    if cycles is not None:
        cycles = validate_feed_cycles(cycles)
    try:
        normalized_id = int(schedule_id)
    except (TypeError, ValueError):
        raise ValueError('Invalid feeding schedule ID')
    day = validate_feeding_day(day_of_week)
    scheduled_time = validate_feed_time(feed_time)
    is_enabled = normalize_schedule_enabled(enabled)
    try:
        with feeding_schedule_lock, db_connect() as conn:
            cursor = conn.execute('\n                UPDATE feeding_schedules\n                SET last_triggered_date = CASE\n                        WHEN day_of_week <> ? OR feed_time <> ? THEN NULL\n                        ELSE last_triggered_date\n                    END,\n                    day_of_week = ?, feed_time = ?, enabled = ?, cycles = COALESCE(?, cycles), updated_at = ?\n                WHERE id = ?\n                ', (day, scheduled_time, day, scheduled_time, int(is_enabled), cycles, time.time(), normalized_id))
            conn.commit()
    except sqlite3.IntegrityError as exc:
        raise ValueError('A feeding schedule already exists for that day and time') from exc
    if cursor.rowcount == 0:
        return None
    if not is_enabled:
        with db_connect() as conn:
            conn.execute("UPDATE feeding_schedules SET last_status='cancelled' WHERE id=? AND last_status='pending'", (normalized_id,))
    return get_feeding_schedule(normalized_id)
def delete_feeding_schedule(schedule_id):
    try:
        normalized_id = int(schedule_id)
    except (TypeError, ValueError):
        return False
    with feeding_schedule_lock, db_connect() as conn:
        cursor = conn.execute('DELETE FROM feeding_schedules WHERE id = ?', (normalized_id,))
        conn.commit()
    return cursor.rowcount > 0
def claim_due_feeding_schedules(local_now):
    triggered_at = local_now.timestamp()
    with feeding_schedule_lock, db_connect() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute('BEGIN IMMEDIATE')
        enabled_rows = conn.execute('\n            SELECT id, day_of_week, feed_time, enabled, cycles,\n                   last_triggered_date, last_triggered_at, last_status\n            FROM feeding_schedules\n            WHERE enabled = 1\n            ORDER BY id\n            ').fetchall()
        claimed = []
        for row in enabled_rows:
            if row['last_status'] == 'pending':
                continue
            hour, minute = (int(part) for part in row['feed_time'].split(':'))
            daily = int(row['day_of_week']) == EVERY_DAY
            days_back = 0 if daily else (local_now.weekday() - int(row['day_of_week'])) % 7
            occurrence = (local_now - timedelta(days=days_back)).replace(hour=hour, minute=minute, second=0, microsecond=0)
            if daily and occurrence > local_now:
                occurrence -= timedelta(days=1)
            seconds_late = (local_now - occurrence).total_seconds()
            trigger_date = occurrence.date().isoformat()
            if not 0 <= seconds_late <= FEEDING_GRACE_SECONDS:
                continue
            if row['last_triggered_date'] == trigger_date:
                continue
            conn.execute("\n                UPDATE feeding_schedules\n                SET last_triggered_date = ?, last_triggered_at = ?,\n                    last_status = 'pending', updated_at = ?\n                WHERE id = ?\n                ", (trigger_date, triggered_at, time.time(), row['id']))
            schedule = _schedule_row_to_dict(row)
            schedule['triggerDate'] = trigger_date
            schedule['scheduledDateTime'] = occurrence.isoformat()
            claimed.append(schedule)
        conn.commit()
    return claimed
def get_pending_feeding_schedules():
    with feeding_schedule_lock, db_connect() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("\n            SELECT id, day_of_week, feed_time, enabled, cycles,\n                   last_triggered_date, last_triggered_at, last_status\n            FROM feeding_schedules\n            WHERE enabled = 1 AND last_status = 'pending' AND last_triggered_date IS NOT NULL\n            ORDER BY last_triggered_at, id\n            ").fetchall()
    return [_schedule_row_to_dict(row) for row in rows]
def complete_feeding_schedule_attempt(schedule_id, trigger_date, succeeded):
    status = 'success' if succeeded else 'failed'
    with feeding_schedule_lock, db_connect() as conn:
        if succeeded:
            conn.execute('\n                UPDATE feeding_schedules\n                SET last_status = ?, updated_at = ?\n                WHERE id = ? AND last_triggered_date = ?\n                ', (status, time.time(), int(schedule_id), trigger_date))
        else:
            conn.execute('\n                UPDATE feeding_schedules\n                SET last_triggered_date = NULL, last_status = ?, updated_at = ?\n                WHERE id = ? AND last_triggered_date = ?\n                ', (status, time.time(), int(schedule_id), trigger_date))
        conn.commit()
def get_db_value(key, default=None):
    try:
        with db_connect() as conn:
            row = conn.execute('SELECT value FROM app_state WHERE key = ?', (key,)).fetchone()
        return row[0] if row else default
    except Exception as exc:
        print(f'Database read error for {key}: {exc}')
        return default
def set_db_value(key, value):
    try:
        with db_connect() as conn:
            conn.execute('\nINSERT INTO app_state (key, value, updated_at)\n                VALUES (?, ?, ?)\n                ON CONFLICT(key) DO UPDATE SET\n                    value = excluded.value,\n                    updated_at = excluded.updated_at\n                WHERE app_state.value <> excluded.value\n                ', (key, str(value), time.time()))
            conn.commit()
    except Exception as exc:
        print(f'Database write error for {key}: {exc}')
def load_float_setting(key, default):
    raw_value = get_db_value(key)
    if raw_value is None:
        set_db_value(key, default)
        return default
    try:
        return float(raw_value)
    except ValueError:
        return default
def load_int_setting(key, default):
    raw_value = get_db_value(key)
    if raw_value is None:
        set_db_value(key, default)
        return default
    try:
        return int(float(raw_value))
    except ValueError:
        return default
def normalize_prediction_timing_settings():
    global PREDICTION_DELAY_SECONDS, PREDICTION_ALERT_DURATION_SECONDS
    global TREND_WINDOW_SECONDS, HISTORY_KEEP_SECONDS
    try:
        PREDICTION_DELAY_SECONDS = max(1.0, float(PREDICTION_DELAY_SECONDS))
    except (TypeError, ValueError):
        PREDICTION_DELAY_SECONDS = 30.0
    try:
        PREDICTION_ALERT_DURATION_SECONDS = max(1.0, float(PREDICTION_ALERT_DURATION_SECONDS))
    except (TypeError, ValueError):
        PREDICTION_ALERT_DURATION_SECONDS = 30.0
    TREND_WINDOW_SECONDS = PREDICTION_DELAY_SECONDS
    HISTORY_KEEP_SECONDS = max(300.0, TREND_WINDOW_SECONDS + PREDICTION_ALERT_DURATION_SECONDS + 60.0)
def clear_prediction_alert_cache():
    global active_prediction_alerts
    with prediction_lock:
        active_prediction_alerts.clear()
def load_persisted_settings():
    global TEMP_LIMIT_C, TEMP_OVERHEAT_LIMIT_C
    global TURBIDITY_LIMIT_NTU, TURBIDITY_CRITICAL_NTU
    global PH_LOW_LIMIT, PH_HIGH_LIMIT, PH_CRITICAL_LOW_LIMIT, PH_CRITICAL_HIGH_LIMIT
    global PREDICTION_DELAY_SECONDS, PREDICTION_ALERT_DURATION_SECONDS, MAX_CAMERA_VIEWERS, MAX_WEBSITE_VIEWERS, MAX_ADMIN_SESSIONS
    TEMP_LIMIT_C = load_float_setting('limit_temp', TEMP_LIMIT_C)
    TEMP_OVERHEAT_LIMIT_C = load_float_setting('limit_temp_critical', TEMP_OVERHEAT_LIMIT_C)
    TURBIDITY_LIMIT_NTU = load_float_setting('limit_turbidity', TURBIDITY_LIMIT_NTU)
    TURBIDITY_CRITICAL_NTU = load_float_setting('limit_turbidity_critical', TURBIDITY_CRITICAL_NTU)
    PH_LOW_LIMIT = load_float_setting('limit_ph_low', PH_LOW_LIMIT)
    PH_HIGH_LIMIT = load_float_setting('limit_ph_high', PH_HIGH_LIMIT)
    PH_CRITICAL_LOW_LIMIT = load_float_setting('limit_ph_critical_low', PH_CRITICAL_LOW_LIMIT)
    PH_CRITICAL_HIGH_LIMIT = load_float_setting('limit_ph_critical_high', PH_CRITICAL_HIGH_LIMIT)
    MAX_CAMERA_VIEWERS = max(1, load_int_setting('max_camera_viewers', MAX_CAMERA_VIEWERS))
    MAX_WEBSITE_VIEWERS = max(1, load_int_setting('max_website_viewers', MAX_WEBSITE_VIEWERS))
    MAX_ADMIN_SESSIONS = max(1, load_int_setting('max_admin_sessions', MAX_ADMIN_SESSIONS))
    enforce_limit()
    PREDICTION_DELAY_SECONDS = load_float_setting('prediction_delay_seconds', PREDICTION_DELAY_SECONDS)
    PREDICTION_ALERT_DURATION_SECONDS = load_float_setting('prediction_alert_duration_seconds', PREDICTION_ALERT_DURATION_SECONDS)
    normalize_prediction_timing_settings()
    set_db_value('servo_tilt_angle', load_int_setting('servo_tilt_angle', 90))
    set_db_value('servo_pan_angle', load_int_setting('servo_pan_angle', 110))
    set_db_value('prediction_delay_seconds', PREDICTION_DELAY_SECONDS)
    set_db_value('prediction_alert_duration_seconds', PREDICTION_ALERT_DURATION_SECONDS)
    set_db_value('max_camera_viewers', MAX_CAMERA_VIEWERS)
    set_db_value('max_website_viewers', MAX_WEBSITE_VIEWERS)
    set_db_value('max_admin_sessions', MAX_ADMIN_SESSIONS)
def update_limits_from_payload(payload):
    global TEMP_LIMIT_C, TEMP_OVERHEAT_LIMIT_C
    global TURBIDITY_LIMIT_NTU, TURBIDITY_CRITICAL_NTU
    global PH_LOW_LIMIT, PH_HIGH_LIMIT, PH_CRITICAL_LOW_LIMIT, PH_CRITICAL_HIGH_LIMIT
    global PREDICTION_DELAY_SECONDS, PREDICTION_ALERT_DURATION_SECONDS, MAX_CAMERA_VIEWERS, MAX_WEBSITE_VIEWERS, MAX_ADMIN_SESSIONS, settings_version
    updates = {'limit_temp': ('tempLimit', float, 0.0), 'limit_temp_critical': ('tempCriticalLimit', float, 0.0), 'limit_ph_low': ('phLowLimit', float, 0.0), 'limit_ph_high': ('phHighLimit', float, 0.0), 'limit_ph_critical_low': ('phCriticalLowLimit', float, 0.0), 'limit_ph_critical_high': ('phCriticalHighLimit', float, 0.0), 'max_camera_viewers': ('maxCameraViewers', int, 1), 'max_website_viewers': ('maxWebsiteViewers', int, 1), 'max_admin_sessions': ('maxAdminSessions', int, 1), 'prediction_delay_seconds': ('predictionDelaySeconds', float, 1.0), 'prediction_alert_duration_seconds': ('predictionAlertDurationSeconds', float, 1.0)}
    changed = {}
    pending_values = {}
    for db_key, (payload_key, caster, min_value) in updates.items():
        if payload_key not in payload or payload[payload_key] in (None, ''):
            continue
        try:
            raw_number = float(payload[payload_key])
            if not math.isfinite(raw_number) or isinstance(payload[payload_key], bool):
                raise ValueError('Use a finite number')
            if caster is int and (not raw_number.is_integer()):
                raise ValueError('Use a whole number')
            value = int(raw_number) if caster is int else float(raw_number)
        except (TypeError, ValueError):
            raise ValueError(f'Invalid value for {payload_key}')
        if value < min_value:
            raise ValueError(f'{payload_key} must be at least {min_value:g}')
        pending_values[db_key] = value
        changed[payload_key] = value
    def proposed(key, fallback):
        return pending_values.get(key, fallback)
    if proposed('limit_temp', TEMP_LIMIT_C) >= proposed('limit_temp_critical', TEMP_OVERHEAT_LIMIT_C):
        raise ValueError('Temperature warning must be below its critical limit')
    ph = [proposed(k, v) for k, v in zip(('limit_ph_critical_low', 'limit_ph_low', 'limit_ph_high', 'limit_ph_critical_high'), (PH_CRITICAL_LOW_LIMIT, PH_LOW_LIMIT, PH_HIGH_LIMIT, PH_CRITICAL_HIGH_LIMIT))]
    if not 0 <= ph[0] < ph[1] < ph[2] < ph[3] <= 14:
        raise ValueError('Use pH values from 0–14. The critical lower limit must be below the warning range, and the critical upper limit must be above it.')
    with db_connect() as conn:
        conn.executemany('INSERT INTO app_state(key,value,updated_at) VALUES(?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at', [(k, str(v), time.time()) for k, v in pending_values.items()])
    load_persisted_settings()
    clear_prediction_alert_cache()
    if changed:
        settings_version += 1
    return changed
def get_servo_position():
    return {'tilt': load_int_setting('servo_tilt_angle', 90), 'pan': load_int_setting('servo_pan_angle', 110)}
def update_servo_position_for_command(command):
    position = get_servo_position()
    step = 10
    if command == 'up':
        position['tilt'] = max(30, min(130, position['tilt'] - step))
    elif command == 'down':
        position['tilt'] = max(30, min(130, position['tilt'] + step))
    elif command == 'left':
        position['pan'] = max(40, min(180, position['pan'] + step))
    elif command == 'right':
        position['pan'] = max(40, min(180, position['pan'] - step))
    elif command == 'center':
        position['tilt'] = 90
        position['pan'] = 110
    set_db_value('servo_tilt_angle', position['tilt'])
    set_db_value('servo_pan_angle', position['pan'])
    return position
def get_public_limits():
    return {'temperature': {'limit': TEMP_LIMIT_C, 'overheatLimit': TEMP_OVERHEAT_LIMIT_C, 'unit': '°C'}, 'turbidity': {'limit': TURBIDITY_LIMIT_NTU, 'criticalLimit': TURBIDITY_CRITICAL_NTU, 'unit': 'NTU'}, 'ph': {'lowLimit': PH_LOW_LIMIT, 'highLimit': PH_HIGH_LIMIT, 'criticalLowLimit': PH_CRITICAL_LOW_LIMIT, 'criticalHighLimit': PH_CRITICAL_HIGH_LIMIT, 'unit': 'pH'}, 'maxCameraViewers': MAX_CAMERA_VIEWERS, 'maxWebsiteViewers': MAX_WEBSITE_VIEWERS, 'maxAdminSessions': MAX_ADMIN_SESSIONS, 'predictionDelaySeconds': PREDICTION_DELAY_SECONDS, 'predictionAlertDurationSeconds': PREDICTION_ALERT_DURATION_SECONDS, 'trendWindowSeconds': TREND_WINDOW_SECONDS}
def build_camera_serial_message(command):
    camera_map = {'up': 'UP', 'down': 'DOWN', 'left': 'LEFT', 'right': 'RIGHT', 'center': 'CENTER', 'feed': 'NO'}
    feed_value = 'ONE' if command == 'feed' else 'NO'
    return f'MegaOutput,CAMERA:{camera_map[command]},FEED:{feed_value}\n'
def build_scheduled_feed_serial_message():
    return 'MegaOutput,CAMERA:NO,FEED:SCHEDULED\n'
def build_pump_serial_message(command):
    command = str(command or '').strip().upper()
    valid = {'EXTRACT_ON', 'EXTRACT_OFF', 'INSERT_ON', 'INSERT_OFF', 'STOP_ALL', 'BOTH_ON'}
    if command not in valid:
        raise ValueError('Invalid pump command')
    return f'MegaOutput,PUMP:{command}\n'
def build_input_sensor_mode_message(mode):
    mode = str(mode or '').strip().upper()
    if mode not in {'NORMAL', 'AUTO_QUALITY', 'AUTO_EXTRACT', 'FLOAT_ONLY'}:
        raise ValueError('Invalid input sensor mode')
    return f'MegaInput,MODE:{mode}\n'
def send_to_all_serial_ports(message):
    return _send_to_serial_targets(list(serial_ports), message)
def register_mega_serial_port(ser):
    with serial_write_lock:
        if ser not in output_serial_ports:
            output_serial_ports.append(ser)
        if ser not in input_serial_ports:
            input_serial_ports.append(ser)
def unregister_output_serial_port(ser):
    with serial_write_lock:
        if ser in output_serial_ports:
            output_serial_ports.remove(ser)
def unregister_input_serial_port(ser):
    with serial_write_lock:
        if ser in input_serial_ports:
            input_serial_ports.remove(ser)
def send_to_output_serial_ports(message):
    with serial_write_lock:
        targets = list(output_serial_ports)
    return _send_to_serial_targets(targets, message)
def send_to_identified_output_serial_ports(message):
    with serial_write_lock:
        targets = list(output_serial_ports)
    return _send_to_serial_targets(targets, message)
def send_to_input_serial_ports(message):
    with serial_write_lock:
        targets = list(input_serial_ports)
    return _send_to_serial_targets(targets, message)
def begin_shutdown():
    global shutting_down
    with serial_write_lock:
        shutting_down = True
        message = 'MegaOutput,SYSTEM:OFF\nMegaOutput,PUMP:STOP_ALL\nMegaOutput,FEED:STOP\nMegaOutput,FANMODE:OFF\nMegaInput,SYSTEM:OFF\n'.encode('ascii')
        targets = list(dict.fromkeys(serial_ports + output_serial_ports + input_serial_ports))
        for ser in targets:
            try:
                if ser and ser.is_open:
                    ser.write(message)
            except Exception as exc:
                print(f'[SHUTDOWN] Stop write failed: {exc}; Mega watchdog will expire.')
def _send_to_serial_targets(targets, message):
    sent = False
    encoded_message = message.encode('utf-8')
    with serial_write_lock:
        if shutting_down:
            return False
        for ser in targets:
            try:
                if ser and ser.is_open:
                    written = ser.write(encoded_message)
                    sent = sent or written == len(encoded_message)
            except Exception as exc:
                print(f'Serial write error: {exc}')
    return sent
def require_admin_json():
    if not is_admin():
        return (jsonify({'ok': False, 'error': 'Admin mode required'}), 403)
    return None
def to_display(value, unit='C'):
    number = float(value)
    return number * 9 / 5 + 32 if unit == 'F' else number
def to_celsius(value, unit='C'):
    number = float(value)
    return (number - 32) * 5 / 9 if unit == 'F' else number
def format_reading(value, unit='C'):
    text = str(value or '--').strip()
    if text.upper() in {'PAUSED', 'DISABLED', 'WAITING', 'ERROR'}:
        return text.upper()
    try:
        number = to_display(value, unit)
        if math.isfinite(number):
            return f'{number:.1f} °{unit}'
    except (TypeError, ValueError):
        pass
    return f'-- °{unit}'
def convert_text(text, unit='C'):
    return re.sub('(-?\\d+(?:\\.\\d+)?)\\s*°C', lambda m: f'{to_display(m.group(1), unit):.1f}°{unit}', str(text))
class MegaPortDiscovery:
    bridges = {(6790, 29987), (6790, 21795), (1027, 24577), (9025, 66), (10755, 66), (9025, 16), (10755, 16)}
    auto_slots = {'auto-mega'}
    def __init__(self):
        self._lock = threading.Lock()
        self._bindings = {}
        self._claimed = {}
    @staticmethod
    def _identity(info):
        location = getattr(info, 'location', None)
        if location:
            return ('usb', info.vid, info.pid, location)
        return ('path', os.path.realpath(info.device))
    def acquire(self, slot):
        try:
            ports = sorted(list_ports.comports(), key=lambda p: p.device)
        except (OSError, ValueError):
            return None
        with self._lock:
            binding = self._bindings.get(slot)
            if binding is not None:
                candidates = [p for p in ports if self._identity(p) == binding]
            else:
                candidates = [p for p in ports if os.path.realpath(p.device) == os.path.realpath(slot)]
                if slot in self.auto_slots:
                    candidates += [p for p in ports if p not in candidates and (p.vid, p.pid) in self.bridges]
            for info in candidates:
                identity = self._identity(info)
                if identity in self._claimed or any((key != slot and value == identity for key, value in self._bindings.items())):
                    continue
                self._bindings[slot] = identity
                self._claimed[identity] = slot
                return info.device
            if binding is None and slot not in self.auto_slots and (not candidates) and os.path.exists(slot):
                identity = ('path', os.path.realpath(slot))
                if identity not in self._claimed:
                    self._claimed[identity] = slot
                    return slot
            return None
    def release(self, slot):
        with self._lock:
            for key, owner in list(self._claimed.items()):
                if owner == slot:
                    del self._claimed[key]
IDLE_TIMEOUT_SECONDS = 300
_as_lock = threading.RLock()
_as_active = {}
def _prune(now):
    for token, last_seen in list(_as_active.items()):
        if now - last_seen >= IDLE_TIMEOUT_SECONDS:
            del _as_active[token]
    excess = len(_as_active) - config.MAX_ADMIN_SESSIONS
    for token in sorted(_as_active, key=_as_active.get)[:max(0, excess)]:
        del _as_active[token]
def is_admin():
    with _as_lock:
        now = time.monotonic()
        _prune(now)
        token = session.get('admin_session_id')
        if session.get('role') == 'admin' and token in _as_active:
            _as_active[token] = now
            return True
        session.pop('admin_session_id', None)
        if session.get('role') == 'admin':
            session['role'] = 'audience'
        return False
def login():
    with _as_lock:
        now = time.monotonic()
        _prune(now)
        if is_admin():
            return True
        if len(_as_active) >= config.MAX_ADMIN_SESSIONS:
            return False
        token = secrets.token_urlsafe(32)
        _as_active[token] = now
        session['admin_session_id'] = token
        session['role'] = 'admin'
        return True
def logout():
    with _as_lock:
        _as_active.pop(session.pop('admin_session_id', None), None)
        session['role'] = 'audience'
def as_status():
    with _as_lock:
        _prune(time.monotonic())
        return {'active': len(_as_active), 'max': config.MAX_ADMIN_SESSIONS, 'idleTimeoutSeconds': IDLE_TIMEOUT_SECONDS}
def revoke_all():
    with _as_lock:
        _as_active.clear()
def enforce_limit():
    with _as_lock:
        _prune(time.monotonic())
lock = threading.RLock()
def verify(pin):
    if not isinstance(pin, str) or not 1 <= len(pin) <= 128:
        return False
    try:
        supplied = pin.encode('utf-8')
    except UnicodeEncodeError:
        return False
    with lock:
        try:
            with config.db_connect() as conn:
                row = conn.execute('SELECT value FROM app_state WHERE key = ?', ('admin_pin_hash',)).fetchone()
        except sqlite3.Error:
            return False
        if row is None:
            return hmac.compare_digest(supplied, config.ADMIN_PIN.encode())
        return bool(row[0]) and check_password_hash(row[0], pin)
def change(current, new, confirmation):
    if new != confirmation:
        raise ValueError('New PINs do not match.')
    if not isinstance(new, str) or not 4 <= len(new) <= 128 or new != new.strip():
        raise ValueError('Use 4–128 characters, without spaces at the beginning or end.')
    hashed = generate_password_hash(new)
    with lock:
        if not verify(current):
            raise ValueError('Current Admin PIN is incorrect.')
        config.set_db_value('admin_pin_hash', hashed)
        revoke_all()
_mode = 'AUTO'
_supported = False
_reported_mode = None
_on = None
_pending = 'NONE'
_reason = 'Waiting for MegaOutput'
_last_seen = 0.0
_last_sent = 0.0
def fan_init():
    global _mode
    with config.sensor_lock:
        _mode = 'AUTO'
        disconnected()
def disconnected():
    global _supported, _reported_mode, _on, _last_seen, _pending
    with config.sensor_lock:
        _supported, _reported_mode, _on = (False, None, None)
        _last_seen, _pending = (0.0, 'NONE')
def fan_sync():
    global _last_sent
    with config.sensor_lock:
        if not _supported or not config.output_serial_ports:
            return False
        _last_sent = time.monotonic()
        return config.send_to_identified_output_serial_ports(f'MegaOutput,FANMODE:{_mode}\n')
def retry_sync():
    with config.sensor_lock:
        if _supported and _reported_mode != _mode and (time.monotonic() - _last_sent >= 2):
            fan_sync()
def fan_handle_status(line):
    global _supported, _reported_mode, _on, _pending, _reason, _last_seen
    fields = dict((p.split(':', 1) for p in line.split(',') if ':' in p))
    with config.sensor_lock:
        if fields.get('READY') == '1':
            disconnected()
        if fields.get('FANCTRL') == 'V1':
            first = not _supported
            _supported = True
            if first:
                fan_sync()
        if _supported and fields.get('FANMODE') in ('AUTO', 'ON', 'OFF') and (fields.get('COOLER') in ('ON', 'OFF')):
            _reported_mode = fields['FANMODE']
            _on = fields['COOLER'] == 'ON'
            _pending = fields.get('FANPENDING', 'NONE')
            _reason = fields.get('REASON', '')
            _last_seen = time.monotonic()
def set_mode(mode):
    if config.shutting_down:
        raise ValueError('System is off. Restart the application to resume.')
    global _mode, _reported_mode
    if not isinstance(mode, str) or mode.upper() not in ('AUTO', 'ON', 'OFF'):
        raise ValueError('Choose Auto, On or Off for the fan.')
    with config.sensor_lock:
        if not fan_get_status()['available']:
            raise ValueError('Fan unavailable: connect the MegaOutput with the updated fan firmware.')
        previous = _mode
        _mode = mode.upper()
        if not fan_sync():
            _mode = previous
            raise ValueError('Fan command could not be sent. Check the MegaOutput connection.')
        _reported_mode = None
        return fan_get_status()
def fan_get_status():
    with config.sensor_lock:
        fresh = _on is not None and time.monotonic() - _last_seen <= 6
        available = bool(config.output_serial_ports) and _supported and fresh
        return {'mode': _mode, 'reportedMode': _reported_mode, 'on': _on if available else None, 'available': available, 'supported': _supported, 'confirmed': available and _reported_mode == _mode, 'pending': _pending if available else 'NONE', 'reason': _reason, 'confirmationSeconds': 5}
def stop_for_shutdown():
    global _mode
    with config.sensor_lock:
        _mode = 'OFF'
        fan_sync()
PH_BUFFERS = {'adc401': '4.01', 'adc686': '6.86', 'adc918': '9.18'}
PH_PAIRS = {'686_918': ('adc686', 'adc918'), '401_686': ('adc401', 'adc686'), '401_918': ('adc401', 'adc918')}
CATEGORIES = ('Very Cloudy', 'Cloudy', 'Slightly Cloudy', 'Clear', 'Very Clear')
DEFAULT_PH = {'points': 3, 'adc401': 917, 'adc686': 828.33, 'adc918': 758.11}
DEFAULT_RANGES = [{'min': 0, 'max': 399, 'label': 'Very Cloudy', 'category': 'Very Cloudy'}, {'min': 400, 'max': 599, 'label': 'Cloudy', 'category': 'Cloudy'}, {'min': 600, 'max': 1023, 'label': 'Clear', 'category': 'Clear'}]
_profile = {'ph': DEFAULT_PH.copy(), 'turbidity': None}
_compiled_ranges = copy.deepcopy(DEFAULT_RANGES)
_maintenance = False
_ph_filtered = None
_ph_time = None
_live = {'phADC': None, 'turbidityADC': None, 'receivedAt': None}
def _number(value, name, lo=0, hi=1023):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f'{name} must be a number.')
    if not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError(f'{name} must be between {lo} and {hi}.')
    return value
def validate(payload):
    if not isinstance(payload, dict) or not {'ph', 'turbidity'} <= set(payload) or set(payload) - {'ph', 'turbidity', 'turbidityUnit', 'turbidityPoints'}:
        raise ValueError('Provide pH and turbidity settings.')
    ph = payload['ph']
    if ph is not None:
        if not isinstance(ph, dict):
            raise ValueError('Provide pH calibration values.')
        points = ph.get('points', 2)
        if isinstance(points, bool) or points not in (2, 3):
            raise ValueError('Choose 2-point or 3-point pH calibration.')
        pair = ph.get('pair', '686_918')
        if not isinstance(pair, str) or pair not in PH_PAIRS:
            raise ValueError('Choose a valid pH buffer pair.')
        keys = ('adc401', 'adc686', 'adc918') if points == 3 else PH_PAIRS[pair]
        allowed = set(keys) | {'points'} | ({'pair'} if points == 2 else set())
        if set(ph) - allowed or not set(keys) <= set(ph):
            raise ValueError('Enter ADC values only for the selected pH buffers.')
        values = {key: _number(ph[key], 'pH ' + PH_BUFFERS[key] + ' ADC', 1, 1022) for key in keys}
        for lower, upper in zip(keys, keys[1:]):
            if values[lower] - values[upper] < 20:
                raise ValueError(PH_BUFFERS[lower] + ' ADC must exceed ' + PH_BUFFERS[upper] + ' ADC by at least 20 counts.')
        if 'points' in ph:
            values['points'] = points
        if 'pair' in ph:
            values['pair'] = pair
        ph = values
    unit = payload.get('turbidityUnit', 'ADC')
    if unit not in ('ADC', 'NTU'):
        raise ValueError('Choose ADC or NTU for turbidity ranges.')
    points = payload.get('turbidityPoints')
    if points is not None:
        if not isinstance(points, list) or not 2 <= len(points) <= 8:
            raise ValueError('Use 2 to 8 known-NTU reference points.')
        checked = []
        for point in points:
            if not isinstance(point, dict) or set(point) != {'adc', 'ntu'}:
                raise ValueError('Each NTU reference needs an ADC reading and known NTU value.')
            checked.append(dict(adc=_number(point['adc'], 'Reference ADC'), ntu=_number(point['ntu'], 'Reference NTU', 0, 1000)))
        points = sorted(checked, key=lambda point: point['ntu'])
        for left, right in zip(points, points[1:]):
            if right['ntu'] <= left['ntu'] or left['adc'] - right['adc'] < 1:
                raise ValueError('NTU must increase as ADC decreases, with at least 1 ADC count between references.')
        if points[0]['adc'] - points[-1]['adc'] < 20:
            raise ValueError('Reference points must span at least 20 ADC counts.')
    if unit == 'NTU' and (points is None or payload['turbidity'] is None):
        raise ValueError('NTU mode requires reference calibration and custom clarity ranges.')
    rows = payload['turbidity']
    if rows is not None:
        if not isinstance(rows, list) or not 1 <= len(rows) <= 20:
            raise ValueError('Use 1 to 20 turbidity ranges.')
        result, labels = ([], set())
        reserved = {'waiting', 'paused', 'disabled', 'error', '--', 'unknown', 'nan'}
        for row in rows:
            if not isinstance(row, dict) or set(row) != {'min', 'max', 'label', 'category'}:
                raise ValueError('Each range needs minimum, maximum, display name and category.')
            limit = 1023 if unit == 'ADC' else 1000
            low = _number(row['min'], f'Minimum {unit}', 0, limit)
            high = _number(row['max'], f'Maximum {unit}', 0, limit)
            if unit == 'ADC' and (int(low) != low or int(high) != high or low > high):
                raise ValueError('ADC ranges must use whole numbers with minimum ≤ maximum.')
            if unit == 'NTU' and low >= high:
                raise ValueError('NTU minimum must be less than maximum.')
            label = row['label']
            if not isinstance(label, str) or not 1 <= len(label.strip()) <= 32 or any((ord(c) < 32 for c in label)):
                raise ValueError('Display names must contain 1 to 32 printable characters.')
            label = label.strip()
            if label.casefold() in labels or label.casefold() in reserved:
                raise ValueError('Use unique display names, excluding sensor status words.')
            labels.add(label.casefold())
            if row['category'] not in CATEGORIES:
                raise ValueError('Choose a standard clarity category for each range.')
            result.append(dict(min=int(low) if unit == 'ADC' else low, max=int(high) if unit == 'ADC' else high, label=label, category=row['category']))
        rows = sorted(result, key=lambda row: row['min'])
        next_value = 0
        for row in rows:
            if row['min'] != next_value:
                raise ValueError('Ranges must cover the full scale without gaps or overlaps. ' + ('ADC: 0–1023 inclusive.' if unit == 'ADC' else 'NTU: 0–1000; each maximum equals the next minimum.'))
            next_value = row['max'] + (1 if unit == 'ADC' else 0)
        if next_value != (1024 if unit == 'ADC' else 1000):
            raise ValueError('Ranges must end at ' + ('ADC 1023.' if unit == 'ADC' else 'NTU 1000.'))
    result = {'ph': ph, 'turbidity': rows}
    if 'turbidityUnit' in payload or 'turbidityPoints' in payload:
        result.update(turbidityUnit=unit, turbidityPoints=points)
    compile_adc_ranges(result)
    return result
def estimate_ntu(adc, points):
    if adc is None or not points or (not points[-1]['adc'] <= adc <= points[0]['adc']):
        return None
    for left, right in zip(points, points[1:]):
        if right['adc'] <= adc <= left['adc']:
            fraction = (left['adc'] - adc) / (left['adc'] - right['adc'])
            return left['ntu'] + fraction * (right['ntu'] - left['ntu'])
    return None
def compile_adc_ranges(profile):
    rows = profile['turbidity'] or DEFAULT_RANGES
    if profile.get('turbidityUnit', 'ADC') == 'ADC':
        return copy.deepcopy(rows)
    points, compiled = (profile['turbidityPoints'], [])
    for adc in range(1024):
        value = estimate_ntu(adc, points)
        if value is None:
            row = rows[-1] if adc < points[-1]['adc'] else rows[0]
        else:
            row = next((row for row in rows if row['min'] <= value < row['max'] or value == 1000 == row['max']))
        if compiled and all((compiled[-1][key] == row[key] for key in ('label', 'category'))):
            compiled[-1]['max'] = adc
        else:
            compiled.append(dict(min=adc, max=adc, label=row['label'], category=row['category']))
    if len(compiled) > 20:
        raise ValueError('NTU ranges generate too many Mega ranges (maximum 20).')
    return compiled
def effective_adc_ranges():
    with config.sensor_lock:
        return copy.deepcopy(_compiled_ranges)
def reset_readings():
    global _ph_filtered, _ph_time
    with config.sensor_lock:
        _ph_filtered = _ph_time = None
        _live.update(phADC=None, turbidityADC=None, receivedAt=None)
def cal_init():
    global _profile, _maintenance, _compiled_ranges
    with config.sensor_lock:
        saved = config.get_db_value('sensor_calibration')
        _profile = validate(json.loads(saved)) if saved is not None else {'ph': DEFAULT_PH.copy(), 'turbidity': None}
        _compiled_ranges = compile_adc_ranges(_profile)
        _maintenance = config.get_db_value('calibration_active', '0') == '1'
        reset_readings()
def active():
    with config.sensor_lock:
        return _maintenance
def _clear_history():
    for key in ('ph', 'turbidity', 'turbidity_adc'):
        config.sensor_history[key].clear()
        config.last_history_sample_at[key] = 0
    config.clear_prediction_alert_cache()
def _persist(key, value):
    with config.db_connect() as conn:
        conn.execute('INSERT INTO app_state (key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at', (key, value, time.time()))
def set_active(enabled):
    global _maintenance
    if type(enabled) is not bool:
        raise ValueError('Calibration mode must be true or false.')
    with config.sensor_lock:
        if enabled != _maintenance:
            _persist('calibration_active', '1' if enabled else '0')
            _maintenance = enabled
            _clear_history()
            reset_readings()
            calibration_changed()
        return cal_status()
def cal_save(payload):
    global _profile, _compiled_ranges
    proposed = validate(payload)
    compiled = compile_adc_ranges(proposed)
    with config.sensor_lock:
        if not _maintenance:
            raise ValueError('Start calibration before saving changes.')
        _persist('sensor_calibration', json.dumps(proposed, allow_nan=False))
        _profile = proposed
        _compiled_ranges = compiled
        reset_readings()
        _clear_history()
        calibration_changed()
        config.settings_version += 1
        return cal_status()
def category_for_label(value):
    with config.sensor_lock:
        for row in _profile['turbidity'] or []:
            if str(value).strip().casefold() == row['label'].casefold():
                return row['category']
    return value
def is_custom_label(value):
    with config.sensor_lock:
        return any((str(value).strip().casefold() == row['label'].casefold() for row in _profile['turbidity'] or []))
def _adc(value):
    try:
        result = float(value)
        return result if math.isfinite(result) and 0 <= result <= 1023 else None
    except (TypeError, ValueError):
        return None
def apply_packet(fields):
    global _ph_filtered, _ph_time
    policy = get_sensor_policy()
    now = time.monotonic()
    pa = _adc(fields.get('pHADC')) if policy['ph'] else None
    ta = _adc(fields.get('TurbidityADC')) if policy['turbidity'] else None
    if ta is not None and (int(ta) != ta or str(fields.get('Turbidity', '')).strip().upper() in {'WAITING', 'PAUSED', 'DISABLED', 'ERROR', '--'}):
        ta = None
    _live.update(phADC=pa, turbidityADC=ta, receivedAt=now)
    if pa is None:
        _ph_filtered = _ph_time = None
    if ta is not None:
        fields['Turbidity'] = next((row['label'] for row in _compiled_ranges if row['min'] <= ta <= row['max']))
    elif _profile['turbidity'] is not None:
        fields['Turbidity'] = 'WAITING'
    for key, field in (('ph', 'pH'), ('turbidity', 'Turbidity')):
        if not enabled(key):
            fields[field] = 'DISABLED'
        elif not policy[key]:
            fields[field] = 'PAUSED'
def _ntu_reading(adc):
    points = _profile.get('turbidityPoints')
    ntu = estimate_ntu(adc, points)
    result = dict(turbidityNTU=ntu, turbidityNTUState='unavailable', estimatedNTU=None, estimateState=None, turbidityVoltage=None)
    if adc is None:
        return result
    voltage = adc * 5.0 / 1023
    result['turbidityVoltage'] = voltage
    if ntu is not None:
        result['turbidityNTUState'] = 'calibrated'
        return result
    result['turbidityNTUState'] = 'out_of_range' if points else 'estimated'
    if voltage < 2.5:
        result.update(estimatedNTU=3000.0, estimateState='cloudy_limit')
    elif voltage > 4.2:
        result.update(estimatedNTU=0.0, estimateState='clear_limit')
    else:
        estimate = (-1120.4 * voltage + 5742.3) * voltage - 4352.9
        result.update(estimatedNTU=max(0.0, min(3000.0, estimate)), estimateState='curve')
    return result
def cal_clarity_labels():
    rows = _profile['turbidity'] or DEFAULT_RANGES
    first = CATEGORIES.index(rows[0]['category'])
    last = CATEGORIES.index(rows[-1]['category'])
    if first < last or (first == last and _profile.get('turbidityUnit', 'ADC') == 'ADC'):
        rows = reversed(rows)
    ordered = sorted(rows, key=lambda row: CATEGORIES.index(row['category']), reverse=True)
    return [row['label'] for row in ordered]
def clarity_readout(reading):
    text = str(reading).strip().upper()
    if text in {'PAUSED', 'DISABLED', 'WAITING', 'ERROR'}:
        return text
    received = _live['receivedAt']
    if _maintenance or received is None or time.monotonic() - received > config.QUALITY_MAX_PACKET_GAP_SECONDS:
        return 'WAITING'
    rows = _profile['turbidity'] or DEFAULT_RANGES
    for row in rows:
        if str(reading).strip().casefold() == row['label'].casefold():
            return row['label']
    if _profile['turbidity']:
        return 'WAITING'
    try:
        ntu = float(text.removesuffix('NTU').strip())
    except ValueError:
        return 'WAITING'
    if not math.isfinite(ntu) or ntu < 0:
        return 'WAITING'
    if ntu >= config.TURBIDITY_CRITICAL_NTU:
        return 'Very Cloudy'
    return 'Cloudy' if ntu >= config.TURBIDITY_LIMIT_NTU else 'Clear'
def cal_status():
    with config.sensor_lock:
        age = None if _live['receivedAt'] is None else max(0, time.monotonic() - _live['receivedAt'])
        fresh = age is not None and age <= config.QUALITY_MAX_PACKET_GAP_SECONDS
        policy = get_sensor_policy()
        adc = _live['turbidityADC'] if fresh and policy['turbidity'] else None
        return dict(profile=copy.deepcopy(_profile), defaults=copy.deepcopy(DEFAULT_RANGES), categories=list(CATEGORIES), active=_maintenance, live={'phADC': _live['phADC'] if fresh and policy['ph'] else None, 'turbidityADC': adc, **_ntu_reading(adc), 'ageSeconds': age, 'fresh': fresh})
_ack = None
_last_send = 0.0
_mc_revision = None
_last_check = 0.0
def reset():
    global _ack, _last_send, _mc_revision, _last_check
    _ack = _mc_revision = None
    _last_send = _last_check = 0.0
def commands():
    profile = cal_status()['profile']
    ph = profile['ph'] or {'adc686': 0, 'adc918': 0}
    rows = effective_adc_ranges()
    settings = dict(ph=ph, rows=rows, low=config.PH_CRITICAL_LOW_LIMIT, high=config.PH_CRITICAL_HIGH_LIMIT, wl=config.PH_LOW_LIMIT, wh=config.PH_HIGH_LIMIT, fan=config.TEMP_OVERHEAT_LIMIT_C, confirm=round(config.QUALITY_CONFIRM_SECONDS * 1000), settle=round(config.PH_SETTLE_SECONDS * 1000), maintenance=active())
    revision = zlib.crc32(json.dumps(settings, sort_keys=True).encode())
    first = f"MegaConfig,BEGIN:{revision},PL:{settings['low']:g},PH:{settings['high']:g},WL:{settings['wl']:g},WH:{settings['wh']:g},A6:{ph.get('adc686', 0):.4f},A9:{ph.get('adc918', 0):.4f},PC:{ph.get('points', 2)},A4:{ph.get('adc401', 0):.4f},PP:{list(PH_PAIRS).index(ph.get('pair', '686_918'))},FAN:{settings['fan']:g},CONF:{settings['confirm']},SETTLE:{settings['settle']},MAINT:{int(settings['maintenance'])},ROWS:{len(rows)}\n"
    messages = [first]
    for i, row in enumerate(rows):
        category = CATEGORIES.index(row['category'])
        messages.append(f"MegaConfig,ROW:{revision},I:{i},MIN:{row['min']},MAX:{row['max']},CAT:{category}\n")
    messages.append(f'MegaConfig,COMMIT:{revision}\n')
    return (revision, ''.join(messages))
def mc_sync(force=False):
    global _last_send, _mc_revision, _last_check
    if config.shutting_down or not config.output_serial_ports:
        return False
    with config.sensor_lock:
        now = time.monotonic()
        if not force and now - _last_check < 0.5:
            return _ack == _mc_revision and _ack is not None
        _last_check = now
        revision, payload = commands()
        if not force and revision == _ack:
            return True
        if not force and revision == _mc_revision and (now - _last_send < 2):
            return False
        _mc_revision, _last_send = (revision, now)
        return config.send_to_identified_output_serial_ports(payload)
def mc_handle_status(line):
    global _ack
    fields = dict((p.split(':', 1) for p in line.split(',') if ':' in p))
    ws_handle_status(fields)
    if 'CFG' in fields:
        try:
            _ack = int(fields['CFG'])
        except ValueError:
            pass
    if 'WATER' in fields:
        accept_mega_status(fields)
SENSORS = {'temp': ('Temperature', 'Disables temperature alerts and automatic cooling. Manual fan control remains available.'), 'ph': ('pH', 'Disables pH alerts and pH-triggered water replacement.'), 'turbidity': ('Turbidity', 'Disables cloudiness alerts and turbidity-triggered extraction.'), 'float_low': ('Low float switch', 'Bypasses low-level refill requests and low-level extraction protection.'), 'float_normal': ('Normal float switch', 'Bypasses the normal-level pump stop. An enabled upper switch can still stop refilling.'), 'float_upper': ('Upper float switch', 'Bypasses overflow alerts and upper-level pump protection.')}
FLOAT_KEYS = ('float_low', 'float_normal', 'float_upper')
_enabled = {key: True for key in SENSORS}
_raw = {key: None for key in SENSORS}
_raw['turbidity_adc'] = None
_sc_revision = 0
_input_revision = None
_cooler_confirmed = None
_legacy_allowed = True
_session = secrets.token_hex(8)
_last_input_sync = 0.0
_last_output_sync = 0.0
def sc_init():
    global _sc_revision, _input_revision, _cooler_confirmed, _legacy_allowed
    with config.sensor_lock:
        reset_confirmation()
        saved = json.loads(config.get_db_value('sensor_enabled', '{}'))
        for key in SENSORS:
            _enabled[key] = saved.get(key, True) is True
            _raw[key] = None
        _raw['turbidity_adc'] = None
        _sc_revision = secrets.randbelow(1000000000) + 1
        _input_revision = None
        _cooler_confirmed = None
        _legacy_allowed = all(_enabled.values())
        for key in config.sensor_history:
            config.sensor_history[key].clear()
            config.last_history_sample_at[key] = 0
        config.clear_prediction_alert_cache()
        refresh_display()
def enabled(key):
    with config.sensor_lock:
        return _enabled[key]
def all_floats_enabled():
    return all((enabled(key) for key in FLOAT_KEYS))
def float_reading(key):
    with config.sensor_lock:
        return _raw[key] if _enabled[key] else None
def sc_water_level():
    with config.sensor_lock:
        if not any((_enabled[key] for key in FLOAT_KEYS)):
            return 'DISABLED'
        low, normal, upper = (float_reading(key) for key in FLOAT_KEYS)
        if upper is True:
            return 'Water Level is Overflowing'
        if normal is True:
            return 'Water Level is Normal'
        if low is False:
            return 'Water Level is Very Low'
        if low is True and normal is False:
            return 'Water Level is Low'
        return 'PARTIAL' if not all_floats_enabled() else 'WAITING'
def sync_input():
    global _last_input_sync
    with config.sensor_lock:
        _last_input_sync = time.monotonic()
        mask = sum((1 << i for i, key in enumerate(SENSORS) if _enabled[key]))
        return config.send_to_input_serial_ports(f'MegaInput,SENSORS:{mask},REV:{_sc_revision}\n')
def sync_output():
    global _last_output_sync, _cooler_confirmed
    with config.sensor_lock:
        _last_output_sync = time.monotonic()
        _cooler_confirmed = None
        state = 'ON' if _enabled['temp'] else 'OFF'
        return config.send_to_identified_output_serial_ports(f'MegaOutput,TEMPSENSOR:{state}\n')
def retry_pending_sync():
    with config.sensor_lock:
        if config.input_serial_ports and _input_revision != _sc_revision and (time.monotonic() - _last_input_sync >= 2):
            sync_input()
        if config.output_serial_ports and _cooler_confirmed != _enabled['temp'] and (time.monotonic() - _last_output_sync >= 2):
            sync_output()
def input_reconnected():
    global _input_revision
    with config.sensor_lock:
        _input_revision = None
        reset_readings()
        config.sensor_history['turbidity_adc'].clear()
        config.last_history_sample_at['turbidity_adc'] = 0
        config.clear_prediction_alert_cache()
        reset_confirmation()
        for key in _raw:
            _raw[key] = None
        refresh_display()
        return sync_input()
def output_status(line):
    global _cooler_confirmed
    for part in line.split(','):
        if part in ('TEMPSENSOR:ON', 'TEMPSENSOR:OFF'):
            with config.sensor_lock:
                _cooler_confirmed = part == 'TEMPSENSOR:ON'
def accept_packet(fields):
    global _input_revision
    with config.sensor_lock:
        if 'SENSORCFG' in fields:
            if fields['SENSORCFG'] != str(_sc_revision):
                if time.monotonic() - _last_input_sync >= 2:
                    sync_input()
                return False
            _input_revision = _sc_revision
        elif not _legacy_allowed:
            return False
        apply_packet(fields)
        for key, field in (('temp', 'Temp'), ('ph', 'pH'), ('turbidity', 'Turbidity')):
            value = fields.get(field, 'WAITING')
            _raw[key] = value if _enabled[key] else None
        try:
            adc = int(fields.get('TurbidityADC', ''))
        except (TypeError, ValueError):
            adc = None
        _raw['turbidity_adc'] = adc if _enabled['turbidity'] and adc is not None and (0 <= adc <= 1023) else None
        for key, field in (('float_low', 'FloatLow'), ('float_normal', 'FloatNormal'), ('float_upper', 'FloatUpper')):
            value = fields.get(field)
            _raw[key] = value == '1' if _enabled[key] and value in ('0', '1') else None
        return True
def refresh_display():
    with config.sensor_lock:
        policy = get_sensor_policy()
        for key in ('temp', 'ph', 'turbidity'):
            config.sensor_data[key] = 'DISABLED' if not _enabled[key] else 'PAUSED' if not policy[key] else _raw[key] if _raw[key] is not None else 'WAITING'
        config.sensor_data['float_stat'] = sc_water_level()
        config.sensor_data['turbidity_adc'] = _raw['turbidity_adc'] if _enabled['turbidity'] and policy['turbidity'] and (str(config.sensor_data['turbidity']).upper() not in {'WAITING', 'DISABLED', 'PAUSED', 'ERROR', '--'}) else None
def apply(changes):
    global _sc_revision, _input_revision, _legacy_allowed, _cooler_confirmed
    if not isinstance(changes, dict) or not changes or set(changes) - set(SENSORS):
        raise ValueError('Provide one or more known sensor names.')
    if any((type(value) is not bool for value in changes.values())):
        raise ValueError('Sensor enabled values must be true or false.')
    with config.sensor_lock:
        changed = {key for key, value in changes.items() if _enabled[key] != value}
        if not changed:
            return sc_get_status()
        proposed = dict(_enabled, **changes)
        with config.db_connect() as conn:
            conn.execute('INSERT INTO app_state (key,value,updated_at) VALUES (?,?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at', ('sensor_enabled', json.dumps(proposed), time.time()))
        if changed & {'ph', 'turbidity'}:
            reset_readings()
        _enabled.update(proposed)
        _sc_revision += 1
        _input_revision = None
        _legacy_allowed = False
        if 'temp' in changed:
            _cooler_confirmed = None
        for key in changed:
            _raw[key] = None
            if key == 'turbidity':
                _raw['turbidity_adc'] = None
                config.sensor_history['turbidity_adc'].clear()
                config.last_history_sample_at['turbidity_adc'] = 0
            if key in config.sensor_history:
                config.sensor_history[key].clear()
                config.last_history_sample_at[key] = 0
        config.clear_prediction_alert_cache()
        sensor_settings_changed(changed)
        refresh_display()
        config.settings_version += 1
        sync_input()
        if 'temp' in changed:
            sync_output()
        return sc_get_status()
def sc_get_status():
    with config.sensor_lock:
        policy = get_sensor_policy()
        sensors = {}
        for key, (label, effect) in SENSORS.items():
            raw = _raw[key]
            if key == 'turbidity' and raw is not None:
                raw = clarity_readout(raw) if policy[key] else 'PAUSED'
            status = 'disabled' if not _enabled[key] else 'paused' if key in ('temp', 'ph', 'turbidity') and (not policy[key]) else 'waiting' if raw is None or str(raw).upper() in ('WAITING', '--', 'DISABLED') else 'paused' if str(raw).upper() == 'PAUSED' else 'error' if str(raw).upper() == 'ERROR' else 'active'
            sensors[key] = {'label': label, 'effect': effect, 'enabled': _enabled[key], 'status': status, 'reading': raw if _enabled[key] else None}
        disabled = [key for key in SENSORS if not _enabled[key]]
        return {'sensors': sensors, 'disabled': disabled, 'revision': _sc_revision, 'session': _session, 'inputApplied': bool(config.input_serial_ports) and _input_revision == _sc_revision, 'coolerApplied': bool(config.output_serial_ports) and _cooler_confirmed == _enabled['temp'], 'allDisabled': len(disabled) == len(SENSORS)}
def filter_alerts(alerts):
    with config.sensor_lock:
        names = {'Temperature': 'temp', 'Turbidity': 'turbidity', 'pH Level': 'ph'}
        return [alert for alert in alerts if (alert.get('sensor') not in names or _enabled[names[alert['sensor']]]) and (alert.get('sensor') != 'Water Level' or all_floats_enabled() or str(alert.get('value')) == sc_water_level())]
_wc_lock = config.sensor_lock
_state = {'mode': 'idle', 'reason': 'normal', 'extractionOn': False, 'insertionOn': False, 'manualOverride': False, 'sensorMode': 'NORMAL', 'startedAt': None, 'updatedAt': time.time(), 'lastWaterLevel': '--', 'lastTurbidity': '--', 'lastPh': '--', 'phCondition': 'unknown', 'levelCorrection': None, 'phSettlingRequired': False, 'phSettlingSince': None}
_quality_samples = {}
def reset_confirmation():
    with _wc_lock:
        _quality_samples.clear()
def calibration_changed():
    with _wc_lock:
        reset_confirmation()
        _state['phSettlingRequired'] = True
        _state['phSettlingSince'] = None
        mc_sync(force=True)
def _ph_settling_status(now):
    waiting = bool(_state.get('phSettlingRequired'))
    since = _state.get('phSettlingSince')
    remaining = max(0, math.ceil(config.PH_SETTLE_SECONDS - (now - since))) if since is not None else None
    return {'active': waiting and _state['mode'] != 'auto_extract_ph', 'remainingSeconds': remaining, 'durationSeconds': config.PH_SETTLE_SECONDS, 'waitingForNormal': waiting and since is None}
def _parse_ph(value):
    try:
        number = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    if not math.isfinite(number):
        return None
    if number < 0.0 or number > 14.0:
        return None
    return number
def _ph_condition(value):
    ph = _parse_ph(value)
    if ph is None:
        return 'unknown'
    if ph < float(config.PH_LOW_LIMIT):
        return 'acidic'
    if ph > float(config.PH_HIGH_LIMIT):
        return 'alkaline'
    return 'safe'
def _send_pump(command):
    message = config.build_pump_serial_message(command)
    sent = config.send_to_identified_output_serial_ports(message)
    print(f'[WATER] {command} sent={sent}')
    return sent
def _send_sensor_mode(mode):
    mode = str(mode).upper()
    message = config.build_input_sensor_mode_message(mode)
    sent = config.send_to_input_serial_ports(message)
    print(f'[SENSORS] mode={mode} sent={sent}')
    return sent
def _set_sensor_mode_locked(mode):
    mode = str(mode).upper()
    if _state['sensorMode'] == mode:
        return
    if mode == 'FLOAT_ONLY':
        reset_confirmation()
    _state['sensorMode'] = mode
    _send_sensor_mode(mode)
def _set_state_locked(mode, reason, extraction, insertion, manual_override=None):
    old_extract = bool(_state['extractionOn'])
    old_insert = bool(_state['insertionOn'])
    if (old_extract, old_insert) != (bool(extraction), bool(insertion)):
        _send_pump(_pump_command(extraction, insertion))
    if mode in {'idle', 'manual_idle', 'manual_extract', 'manual_insert', 'manual_both'}:
        _state['levelCorrection'] = None
    if mode in {'auto_extract_ph', 'auto_extract_turbidity'}:
        _state['qualitySensor'] = 'ph' if mode == 'auto_extract_ph' else 'turbidity'
    else:
        _state['qualitySensor'] = None
    _state['mode'] = mode
    _state['reason'] = reason
    _state['extractionOn'] = bool(extraction)
    _state['insertionOn'] = bool(insertion)
    _state['updatedAt'] = time.time()
    if manual_override is not None:
        _state['manualOverride'] = bool(manual_override)
    if extraction or insertion:
        _state['phSettlingRequired'] = True
        _state['phSettlingSince'] = None
        if _state['startedAt'] is None or (not old_extract and (not old_insert)):
            _state['startedAt'] = time.time()
        config.clear_prediction_alert_cache()
    else:
        _state['startedAt'] = None
    if mode in {'auto_extract_turbidity', 'auto_extract_ph'}:
        _set_sensor_mode_locked('AUTO_QUALITY')
    elif extraction or insertion:
        _set_sensor_mode_locked('FLOAT_ONLY')
    else:
        _set_sensor_mode_locked('NORMAL')
def wc_get_status():
    with _wc_lock:
        status = dict(_state)
        now = time.monotonic()
        status['phSettling'] = _ph_settling_status(now)
        status['calibrationActive'] = active()
        status['confirmationSeconds'] = config.QUALITY_CONFIRM_SECONDS
        status['pendingQuality'] = [{'sensor': key, 'condition': item['condition'], 'seconds': round(item['elapsed'], 1)} for key, item in _quality_samples.items() if now - item['last'] <= config.QUALITY_MAX_PACKET_GAP_SECONDS and item['elapsed'] < config.QUALITY_CONFIRM_SECONDS]
    status['pumpActive'] = bool(status['extractionOn'] or status['insertionOn'])
    status['sensorsPaused'] = status['sensorMode'] != 'NORMAL'
    status['temperatureActive'] = enabled('temp')
    status['phActive'] = status['sensorMode'] in {'NORMAL', 'AUTO_QUALITY'}
    status['turbidityActive'] = status['sensorMode'] in {'NORMAL', 'AUTO_QUALITY'}
    policy = get_sensor_policy()
    status.update(temperatureActive=policy['temp'], phActive=policy['ph'], turbidityActive=policy['turbidity'], floatActive=policy['float'])
    status['outputConnected'] = bool(config.output_serial_ports)
    status['inputConnected'] = bool(config.input_serial_ports)
    return status
def is_pump_active():
    with _wc_lock:
        return bool(busy() or _state['extractionOn'] or _state['insertionOn'])
def get_sensor_policy():
    with _wc_lock:
        mode = _state['sensorMode']
    return {'mode': mode, 'float': any((enabled(k) for k in FLOAT_KEYS)), 'temp': enabled('temp'), 'ph': enabled('ph') and mode in {'NORMAL', 'AUTO_QUALITY'}, 'turbidity': enabled('turbidity') and mode in {'NORMAL', 'AUTO_QUALITY'}}
def sensor_settings_changed(changed):
    with _wc_lock:
        reset_confirmation()
def restore_sensor_mode_to_hardware():
    with _wc_lock:
        reset_confirmation()
        mode = _state['sensorMode']
        return _send_sensor_mode(mode)
def _pump_command(extraction, insertion):
    if extraction and insertion:
        return 'BOTH_ON'
    if extraction:
        return 'EXTRACT_ON'
    if insertion:
        return 'INSERT_ON'
    return 'STOP_ALL'
def pause_for_connection_loss():
    with _wc_lock:
        reset_confirmation()
        _send_pump('STOP_ALL')
        _set_state_locked('manual_idle', 'connection_lost', False, False, manual_override=True)
        _state['levelCorrection'] = None
        _state['phSettlingRequired'] = True
        _state['phSettlingSince'] = None
def stop_all_for_shutdown():
    with _wc_lock:
        _send_pump('STOP_ALL')
        _set_state_locked('idle', 'shutdown', False, False, manual_override=False)
def manual_action(action):
    if config.shutting_down:
        raise ValueError('System is off. Restart the application to resume.')
    action = str(action or '').strip().lower()
    with _wc_lock:
        if busy():
            if action in {'stop_all', 'extract_stop', 'insert_stop'}:
                stop()
                return wc_get_status()
            raise ValueError('Stop the scheduled exchange before changing pump controls.')
        reset_confirmation()
        if action in {'extract_start', 'insert_start', 'both_start'} and (not config.output_serial_ports):
            raise ValueError('MegaOutput disconnected; cannot start a pump')
        if action == 'auto_resume':
            _send_pump('STOP_ALL')
        else:
            config.send_to_identified_output_serial_ports('MegaOutput,WATERMODE:MANUAL\n')
        if action == 'both_start':
            _set_state_locked('manual_both', 'manual', True, True, manual_override=True)
        elif action == 'extract_start':
            _set_state_locked('manual_extract', 'manual', True, False, manual_override=True)
        elif action == 'extract_stop':
            _set_state_locked('manual_insert' if _state['insertionOn'] else 'manual_idle', 'manual_stopped', False, _state['insertionOn'], manual_override=True)
        elif action == 'insert_start':
            _set_state_locked('manual_insert', 'manual', False, True, manual_override=True)
        elif action == 'insert_stop':
            _set_state_locked('manual_extract' if _state['extractionOn'] else 'manual_idle', 'manual_stopped', _state['extractionOn'], False, manual_override=True)
        elif action == 'stop_all':
            _set_state_locked('manual_idle', 'manual_stopped', False, False, manual_override=True)
        elif action == 'auto_resume':
            _set_state_locked('idle', 'auto_resumed', False, False, manual_override=False)
        else:
            raise ValueError('Unknown water-control action')
        if action == 'auto_resume':
            config.send_to_identified_output_serial_ports('MegaOutput,WATERMODE:AUTO\n')
        return wc_get_status()
def accept_pump_status(fields):
    if fields.get('REASON') != 'COMMAND':
        return
    extract, insert = (fields.get('PUMP_EXTRACT'), fields.get('PUMP_INSERT'))
    if extract not in {'ON', 'OFF'} or insert not in {'ON', 'OFF'}:
        return
    with _wc_lock:
        _state.update(extractionOn=extract == 'ON', insertionOn=insert == 'ON', manualOverride=True, updatedAt=time.time())
def accept_mega_status(fields):
    allowed = {'idle', 'manual_idle', 'manual_extract', 'manual_insert', 'manual_both', 'auto_extract_ph', 'auto_extract_turbidity', 'auto_extract_overflow', 'auto_insert', 'scheduled_drain', 'scheduled_refill'}
    mode = fields.get('WATER')
    if mode not in allowed or fields.get('MODE') not in {'NORMAL', 'AUTO_QUALITY', 'FLOAT_ONLY'}:
        return
    with _wc_lock:
        if config.shutting_down:
            return
        _state.update(mode=mode, reason='mega_local', extractionOn=fields.get('EXTRACT') == '1', insertionOn=fields.get('INSERT') == '1', manualOverride=fields.get('MANUAL') == '1', sensorMode=fields['MODE'], updatedAt=time.time(), phSettlingRequired=fields.get('SETTLING') == '1')
        remaining = int(fields.get('REMAIN', '-1'))
        _state['phSettlingSince'] = time.monotonic() - max(0, config.PH_SETTLE_SECONDS - remaining) if remaining >= 0 else None
        _state['startedAt'] = _state['startedAt'] or time.time() if is_pump_active() else None
def process_sensor_update(water_level, turbidity, ph_value):
    with _wc_lock:
        if not all_floats_enabled():
            water_level = sc_water_level()
        if not enabled('turbidity'):
            turbidity = 'DISABLED'
        if not enabled('ph'):
            ph_value = 'DISABLED'
        ph_condition = _ph_condition(ph_value)
        _state['lastWaterLevel'] = str(water_level or '--')
        _state['lastTurbidity'] = str(turbidity or '--')
        _state['lastPh'] = str(ph_value or '--')
        _state['phCondition'] = ph_condition
        _state['updatedAt'] = time.time()
        return wc_get_status()
_fc_lock = config.sensor_lock
_fc_ready = False
_fc_active = None
_last = None
def fc_init():
    global _fc_active, _fc_ready, _last
    with _fc_lock, config.db_connect() as conn:
        conn.execute("UPDATE feeding_jobs SET status='unknown', updated_at=? WHERE status IN ('sent','running','stopping')", (time.time(),))
        conn.execute("UPDATE feeding_schedules SET last_status='unknown' WHERE last_status IN ('sent','running')")
        _fc_active = None
        _fc_ready = False
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM feeding_jobs ORDER BY id DESC LIMIT 1').fetchone()
        _last = dict(row) if row else None
def _record_status(status):
    global _last
    if _fc_active is None:
        return
    _fc_active['status'] = status
    _fc_active['updated_at'] = time.time()
    with config.db_connect() as conn:
        conn.execute('UPDATE feeding_jobs SET status=?, updated_at=? WHERE id=?', (status, time.time(), _fc_active['id']))
        if _fc_active.get('schedule_id'):
            conn.execute('UPDATE feeding_schedules SET last_status=? WHERE id=? AND last_triggered_date=?', (status, _fc_active['schedule_id'], _fc_active['trigger_date']))
    _last = dict(_fc_active)
def fc_disconnect():
    global _fc_ready
    with _fc_lock:
        _fc_ready = False
        _record_status('unknown')
def fc_handle_status(line):
    global _fc_ready, _fc_active
    fields = dict((part.split(':', 1) for part in line.split(',') if ':' in part))
    with _fc_lock:
        if fields.get('FEEDER') == 'V3':
            _record_status('unknown')
            _fc_active = None
            _fc_ready = True
        event = fields.get('FEED')
        if not event:
            return
        if event == 'STOPPED' and fields.get('JOB') == '0':
            _record_status('cancelled')
            _fc_active = None
            return
        if not _fc_active or fields.get('JOB') != str(_fc_active['id']):
            return
        if event == 'DEFERRED' and _fc_active['status'] == 'sent':
            schedule_id, date = (_fc_active.get('schedule_id'), _fc_active.get('trigger_date'))
            _record_status('deferred' if schedule_id else 'rejected')
            if schedule_id:
                with config.db_connect() as conn:
                    conn.execute("UPDATE feeding_schedules SET last_status='pending' WHERE id=? AND last_triggered_date=? AND last_status='deferred' AND enabled=1", (schedule_id, date))
            _fc_active = None
            return
        status = {'STARTED': 'running', 'COMPLETE': 'complete', 'STOPPED': 'cancelled', 'REJECTED': 'rejected'}.get(event)
        if status:
            _record_status(status)
            if status in ('complete', 'cancelled', 'rejected'):
                _fc_active = None
def fc_get_status():
    with _fc_lock:
        if _fc_active and _fc_active['status'] in ('sent', 'running', 'stopping'):
            if time.time() - _fc_active['created_at'] > _fc_active['cycles'] * 2 + 15:
                _record_status('unknown')
        return {'ready': _fc_ready and len(config.output_serial_ports) == 1, 'busy': _fc_active is not None, 'active': dict(_fc_active) if _fc_active else None, 'last': dict(_last) if _last else None, 'paused': config.get_db_value('feeding_paused', '0') == '1', 'maxCycles': config.MAX_FEED_CYCLES}
def set_paused(paused):
    paused = config.normalize_schedule_enabled(paused)
    with _fc_lock, config.db_connect() as conn:
        conn.execute("INSERT INTO app_state(key,value,updated_at) VALUES('feeding_paused',?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at", ('1' if paused else '0', time.time()))
        if paused:
            conn.execute("UPDATE feeding_schedules SET last_status='cancelled' WHERE last_status='pending'")
    return fc_get_status()
def request_feed(cycles=1, source='manual', schedule=None):
    if config.shutting_down:
        raise ValueError('System is off. Restart the application to resume.')
    global _fc_active, _last
    cycles = config.validate_feed_cycles(cycles)
    with _fc_lock:
        status = fc_get_status()
        if not status['ready']:
            raise ValueError('Feeder unavailable. Connect one MegaOutput with the updated firmware.')
        if status['busy']:
            raise ValueError('Feeder is busy or awaiting confirmation. Stop the feeder before another request.')
        if is_pump_active():
            raise ValueError('Wait until water pumping has stopped before feeding.')
        if source == 'schedule' and status['paused']:
            raise ValueError('Automatic feeding is paused.')
        now = time.time()
        with config.db_connect() as conn:
            conn.execute('BEGIN IMMEDIATE')
            if schedule:
                row = conn.execute('SELECT enabled,cycles,last_status,last_triggered_date FROM feeding_schedules WHERE id=?', (schedule['id'],)).fetchone()
                if not row or not row[0] or row[2] != 'pending' or (row[3] != schedule['lastTriggeredDate']):
                    raise ValueError('Schedule changed or paused before dispatch')
                cycles = config.validate_feed_cycles(row[1])
            cursor = conn.execute('INSERT INTO feeding_jobs(cycles,source,schedule_id,trigger_date,status,created_at,updated_at) VALUES(?,?,?,?,?,?,?)', (cycles, source, schedule['id'] if schedule else None, schedule['lastTriggeredDate'] if schedule else None, 'sent', now, now))
            _fc_active = {'id': cursor.lastrowid, 'cycles': cycles, 'source': source, 'schedule_id': schedule['id'] if schedule else None, 'trigger_date': schedule['lastTriggeredDate'] if schedule else None, 'status': 'sent', 'created_at': now, 'updated_at': now}
            if schedule:
                conn.execute("UPDATE feeding_schedules SET last_status='sent' WHERE id=? AND last_triggered_date=?", (schedule['id'], schedule['lastTriggeredDate']))
        _last = dict(_fc_active)
        message = f"MegaOutput,FEED:CUSTOM,CYCLES:{cycles},JOB:{_fc_active['id']}\n"
        if not config.send_to_identified_output_serial_ports(message):
            _record_status('unknown')
            raise ValueError('Delivery uncertain. Inspect the feeder and press Stop; this request will not be repeated.')
        return fc_get_status()
def stop_feeder():
    with _fc_lock:
        if not config.output_serial_ports:
            raise ValueError('MegaOutput disconnected; feeder stop cannot be confirmed.')
        _record_status('stopping')
        if not config.send_to_identified_output_serial_ports('MegaOutput,FEED:STOP,JOB:0\n'):
            _record_status('unknown')
            raise ValueError('Could not send stop. Check the MegaOutput connection.')
        return fc_get_status()
_feeding_zone = None
def get_feeding_zone():
    global _feeding_zone
    if _feeding_zone is not None:
        return _feeding_zone
    try:
        _feeding_zone = ZoneInfo(config.FEEDING_TIMEZONE)
    except ZoneInfoNotFoundError:
        print(f'Unknown feeding timezone {config.FEEDING_TIMEZONE!r}; using UTC')
        _feeding_zone = ZoneInfo('UTC')
    return _feeding_zone
def get_next_feeding_run(schedules, local_now=None):
    zone = get_feeding_zone()
    now = local_now or datetime.now(zone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    else:
        now = now.astimezone(zone)
    next_run = None
    next_schedule_id = None
    for schedule in schedules:
        if not schedule.get('enabled'):
            continue
        hour, minute = (int(part) for part in schedule['time'].split(':'))
        daily = int(schedule['day']) == config.EVERY_DAY
        days_ahead = 0 if daily else (int(schedule['day']) - now.weekday()) % 7
        candidate = (now + timedelta(days=days_ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if candidate <= now:
            seconds_late = (now - candidate).total_seconds()
            already_triggered = schedule.get('lastTriggeredDate') == candidate.date().isoformat()
            if seconds_late > config.FEEDING_GRACE_SECONDS or already_triggered:
                candidate += timedelta(days=1 if daily else 7)
        if next_run is None or candidate < next_run:
            next_run = candidate
            next_schedule_id = schedule['id']
    if next_run is None:
        return None
    return {'scheduleId': next_schedule_id, 'dateTime': next_run.isoformat()}
def feeding_schedule_response():
    schedules = config.get_feeding_schedules()
    zone = get_feeding_zone()
    pending = config.get_pending_feeding_schedules()
    return {'ok': True, 'timezone': getattr(zone, 'key', str(zone)), 'schedules': schedules, 'nextRun': get_next_feeding_run(schedules), 'postponed': len(pending), 'postponedSchedules': [item['id'] for item in pending], 'pumpActive': is_pump_active(), 'feeder': fc_get_status()}
def process_due_feeding_schedules(local_now=None):
    zone = get_feeding_zone()
    now = local_now or datetime.now(zone)
    if now.tzinfo is None:
        now = now.replace(tzinfo=zone)
    else:
        now = now.astimezone(zone)
    config.claim_due_feeding_schedules(now)
    pending = config.get_pending_feeding_schedules()
    if not pending:
        return []
    status = fc_get_status()
    if status['paused']:
        with config.db_connect() as conn:
            conn.execute("UPDATE feeding_schedules SET last_status='cancelled' WHERE last_status='pending'")
        return []
    if is_pump_active() or status['busy'] or (not status['ready']):
        return []
    results = []
    for schedule in pending[:1]:
        try:
            request_feed(schedule['cycles'], 'schedule', schedule)
            results.append({'scheduleId': schedule['id'], 'sent': True})
        except ValueError as exc:
            print(f'Scheduled feed deferred: {exc}')
    return results
def feeding_schedule_worker(stop_event=None, poll_seconds=1.0):
    while stop_event is None or not stop_event.is_set():
        try:
            if not config.shutting_down:
                process_due_feeding_schedules()
        except Exception as exc:
            print(f'Feeding scheduler error: {exc}')
        if stop_event is not None:
            if stop_event.wait(poll_seconds):
                break
        else:
            time.sleep(poll_seconds)
_ws_lock = config.sensor_lock
_ws_active = None
_ws_ready = False
_started_at = time.time()
NORMAL_RECOVERY_SECONDS = 2.0
PUMP_ACK_SECONDS = 3.0
_PUMPS = {'both': ('BOTH_ON', ('ON', 'ON'), 'Both pumps running'), 'drain': ('EXTRACT_ON', ('ON', 'OFF'), 'Correcting high water: drain only'), 'refill': ('INSERT_ON', ('OFF', 'ON'), 'Correcting low water: refill only')}
def create_tables(conn):
    conn.execute('CREATE TABLE IF NOT EXISTS water_schedules (\n        id INTEGER PRIMARY KEY AUTOINCREMENT, day INTEGER NOT NULL,\n        time TEXT NOT NULL, drain_seconds INTEGER NOT NULL, refill_seconds INTEGER NOT NULL,\n        enabled INTEGER NOT NULL, last_date TEXT, last_at REAL, last_status TEXT,\n        UNIQUE(day,time))')
    conn.execute('CREATE TABLE IF NOT EXISTS water_jobs (\n        id INTEGER PRIMARY KEY AUTOINCREMENT, schedule_id INTEGER, trigger_date TEXT,\n        status TEXT NOT NULL, reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL)')
def ws_init():
    global _ws_active, _ws_ready, _started_at
    with _ws_lock, config.db_connect() as conn:
        conn.execute("UPDATE water_jobs SET status='interrupted',reason='Application restarted',updated_at=? WHERE status IN ('sent','draining','refilling','exchanging','stopping')", (time.time(),))
        conn.execute("UPDATE water_schedules SET last_status='interrupted' WHERE last_status IN ('claimed','sent','draining','refilling','exchanging','stopping')")
        _ws_active, _ws_ready, _started_at = (None, False, time.time())
def _seconds(value, name, maximum):
    if isinstance(value, bool) or not re.fullmatch('[0-9]+', str(value)) or (not 1 <= int(value) <= maximum):
        raise ValueError(f'{name} must be a whole number from 1 to {maximum} seconds.')
    return int(value)
def _row(row):
    return dict(id=row['id'], day=row['day'], dayName=config.FEEDING_DAY_NAMES[row['day']], time=row['time'], durationSeconds=min(row['drain_seconds'], row['refill_seconds']), drainSeconds=row['drain_seconds'], refillSeconds=row['refill_seconds'], enabled=bool(row['enabled']), lastTriggeredDate=row['last_date'], lastTriggeredAt=row['last_at'], lastStatus=row['last_status'])
def schedules():
    with _ws_lock, config.db_connect() as conn:
        conn.row_factory = sqlite3.Row
        return [_row(r) for r in conn.execute('SELECT * FROM water_schedules ORDER BY day,time,id')]
def ws_save(payload, schedule_id=None):
    if not isinstance(payload, dict) or set(payload) - {'day', 'time', 'drainSeconds', 'refillSeconds', 'durationSeconds', 'enabled'}:
        raise ValueError('Invalid water schedule.')
    with _ws_lock:
        old = next((s for s in schedules() if s['id'] == schedule_id), None)
        if schedule_id is not None and old is None:
            raise ValueError('Water schedule not found.')
        values = {**(old or {}), **payload}
        day = config.validate_feeding_day(values.get('day'))
        at = config.validate_feed_time(values.get('time'))
        if 'durationSeconds' in payload:
            if 'drainSeconds' in payload or 'refillSeconds' in payload:
                raise ValueError('Choose one shared duration for both pumps.')
            values['drainSeconds'] = values['refillSeconds'] = payload['durationSeconds']
        drain = _seconds(values.get('drainSeconds'), 'Drain duration', 600)
        refill = _seconds(values.get('refillSeconds'), 'Refill timeout', 1800)
        enabled = config.normalize_schedule_enabled(values.get('enabled', True))
        try:
            with config.db_connect() as conn:
                if old:
                    conn.execute('UPDATE water_schedules SET day=?,time=?,drain_seconds=?,refill_seconds=?,enabled=? WHERE id=?', (day, at, drain, refill, int(enabled), schedule_id))
                else:
                    schedule_id = conn.execute('INSERT INTO water_schedules(day,time,drain_seconds,refill_seconds,enabled) VALUES(?,?,?,?,?)', (day, at, drain, refill, int(enabled))).lastrowid
        except sqlite3.IntegrityError as exc:
            raise ValueError('A water schedule already exists for that day and time.') from exc
        return next((s for s in schedules() if s['id'] == schedule_id))
def delete(schedule_id):
    with _ws_lock, config.db_connect() as conn:
        conn.execute('DELETE FROM water_schedules WHERE id=?', (schedule_id,))
def busy():
    with _ws_lock:
        return _ws_active is not None
def _record(status, reason=''):
    if not _ws_active:
        return
    _ws_active.update(status=status, reason=reason)
    with config.db_connect() as conn:
        conn.execute('UPDATE water_jobs SET status=?,reason=?,updated_at=? WHERE id=?', (status, reason, time.time(), _ws_active['id']))
        conn.execute('UPDATE water_schedules SET last_status=? WHERE id=? AND last_date=?', (status, _ws_active['schedule_id'], _ws_active['trigger_date']))
def ws_disconnect():
    global _ws_ready, _ws_active
    with _ws_lock:
        _ws_ready = False
        _record('interrupted', 'Mega disconnected; run will not restart')
        _ws_active = None
def ws_handle_status(fields):
    global _ws_ready, _ws_active
    with _ws_lock:
        if fields.get('WATERCHANGE') == 'V1':
            _ws_ready = True
def _stop_exchange(outcome, reason):
    if _ws_active['status'] == 'stopping':
        if outcome != 'complete':
            _ws_active['outcome'] = outcome
            _record('stopping', reason)
        return
    _ws_active['outcome'] = outcome
    _ws_active['pending'].append((('OFF', 'OFF'), time.monotonic()))
    config.send_to_identified_output_serial_ports('MegaOutput,PUMP:STOP_ALL\n')
    _record('stopping', reason)
def _request_pumps(mode, now):
    if _ws_active['targetMode'] == mode:
        return
    if len(_ws_active['pending']) >= 3:
        _stop_exchange('interrupted', 'Controller is not keeping up with level changes')
        return
    command, pair, _ = _PUMPS[mode]
    _ws_active['targetMode'] = mode
    _ws_active['pending'].append((pair, now))
    if not config.send_to_identified_output_serial_ports(f'MegaOutput,PUMP:{command}\n'):
        _stop_exchange('interrupted', 'Pump adjustment delivery uncertain')
def pump_feedback(fields):
    global _ws_active
    with _ws_lock:
        if not _ws_active:
            return
        pair = (fields.get('PUMP_EXTRACT'), fields.get('PUMP_INSERT'))
        pending = _ws_active['pending']
        if fields.get('REASON') != 'COMMAND' or not pending or pair != pending[0][0]:
            if _ws_active['status'] != 'stopping' and pair != _PUMPS[_ws_active['pumpMode']][1]:
                _stop_exchange('failed', 'Pump operation changed unexpectedly')
            return
        pending.pop(0)
        if pair != ('OFF', 'OFF'):
            _ws_active['confirmed'] = True
            _ws_active['pumpMode'] = next((mode for mode, spec in _PUMPS.items() if spec[1] == pair))
            if _ws_active['status'] != 'stopping':
                _record('exchanging', _PUMPS[_ws_active['pumpMode']][2])
        elif _ws_active['status'] == 'stopping' and (not pending) and _ws_active['confirmed']:
            outcome = _ws_active['outcome']
            if outcome == 'complete':
                config.send_to_identified_output_serial_ports('MegaOutput,WATERMODE:AUTO\n')
            _record(outcome, _ws_active['reason'])
            _ws_active = None
def service_exchange():
    with _ws_lock:
        if not _ws_active:
            return True
        if _ws_active['status'] == 'stopping':
            return False
        reason = _level_fault()
        now = time.monotonic()
        elapsed = now - _ws_active['monotonic']
        if reason or active() or config.shutting_down:
            _stop_exchange('failed', reason or 'System or calibration changed')
        elif _ws_active['pending'] and now - _ws_active['pending'][0][1] >= PUMP_ACK_SECONDS:
            _stop_exchange('interrupted', 'Pump command not confirmed')
        elif elapsed >= _ws_active['durationSeconds']:
            _stop_exchange('complete', 'Shared duration elapsed')
        else:
            low, normal, upper = (float_reading(k) for k in FLOAT_KEYS)
            if upper or not normal:
                _ws_active['normalSince'] = None
                _request_pumps('drain' if upper else 'refill', now)
            elif _ws_active['targetMode'] != 'both':
                if _ws_active['normalSince'] is None:
                    _ws_active['normalSince'] = now
                elif now - _ws_active['normalSince'] >= NORMAL_RECOVERY_SECONDS:
                    _request_pumps('both', now)
        return _ws_active['status'] != 'stopping'
def _level_fault():
    if not all_floats_enabled():
        return 'Enable all three float switches'
    if not 0 <= time.time() - config.last_sensor_received_at <= 3:
        return 'Water-level readings are stale'
    floats = [float_reading(k) for k in FLOAT_KEYS]
    if any((type(value) is not bool for value in floats)):
        return 'Water-level readings are unavailable'
    low, normal, upper = floats
    if upper and (not normal) or (normal and (not low)):
        return 'Float readings are inconsistent'
    return None
def stop():
    with _ws_lock:
        if _ws_active:
            _stop_exchange('cancelled', 'Stopped by operator')
        else:
            config.send_to_identified_output_serial_ports('MegaOutput,WATERCHANGE:STOP\n')
            manual_action('stop_all')
        return response()
def _block_reason():
    if config.shutting_down:
        return 'System off'
    if not _ws_ready or len(config.output_serial_ports) != 1:
        return 'Controller disconnected or not ready'
    if _ws_active:
        return 'Another water change is active'
    state = wc_get_status()
    if state['manualOverride']:
        return 'Automatic water control is paused'
    if state['extractionOn'] or state['insertionOn']:
        return 'Pumps already running'
    feeder = fc_get_status()
    if feeder['busy']:
        return 'Feeder is busy'
    if active():
        return 'Sensor calibration is active'
    fault = _level_fault()
    if fault:
        return fault
    if [float_reading(k) for k in FLOAT_KEYS] != [True, True, False]:
        return 'Water must be at Normal before starting a scheduled exchange'
    return None
def process_due(local_now=None):
    global _ws_active
    zone = get_feeding_zone()
    now = local_now or datetime.now(zone)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    with _ws_lock:
        if config.shutting_down:
            return []
        claimed = []
        with config.db_connect() as conn:
            conn.row_factory = sqlite3.Row
            conn.execute('BEGIN IMMEDIATE')
            for row in conn.execute('SELECT * FROM water_schedules WHERE enabled=1 ORDER BY id').fetchall():
                daily = row['day'] == config.EVERY_DAY
                back = 0 if daily else (now.weekday() - row['day']) % 7
                hour, minute = map(int, row['time'].split(':'))
                occurrence = (now - timedelta(days=back)).replace(hour=hour, minute=minute, second=0, microsecond=0)
                if daily and occurrence > now:
                    occurrence -= timedelta(days=1)
                date = occurrence.date().isoformat()
                if not 0 <= (now - occurrence).total_seconds() < 60 or row['last_date'] == date:
                    continue
                conn.execute("UPDATE water_schedules SET last_date=?,last_at=?,last_status='claimed' WHERE id=?", (date, now.timestamp(), row['id']))
                claimed.append((_row(row), date, occurrence.timestamp()))
        results = []
        for schedule, date, scheduled_at in claimed:
            reason = 'Missed while application was stopped' if scheduled_at < _started_at else _block_reason()
            with config.db_connect() as conn:
                status = 'skipped' if reason else 'sent'
                job = conn.execute('INSERT INTO water_jobs(schedule_id,trigger_date,status,reason,created_at,updated_at) VALUES(?,?,?,?,?,?)', (schedule['id'], date, status, reason or '', time.time(), time.time())).lastrowid
                conn.execute('UPDATE water_schedules SET last_status=? WHERE id=?', (status, schedule['id']))
            if not reason:
                started = time.monotonic()
                _ws_active = dict(id=job, schedule_id=schedule['id'], trigger_date=date, status='sent', reason='', monotonic=started, durationSeconds=schedule['durationSeconds'], confirmed=False, targetMode='both', pumpMode='both', normalSince=None, pending=[(('ON', 'ON'), started)])
                sent = config.send_to_identified_output_serial_ports('MegaOutput,PUMP:BOTH_ON\n')
                if not sent:
                    _stop_exchange('interrupted', 'Start delivery uncertain')
                    status = 'stopping'
            results.append(dict(scheduleId=schedule['id'], status=status, reason=reason))
        return results
def next_run(items, local_now=None):
    zone = get_feeding_zone()
    now = local_now or datetime.now(zone)
    now = now.replace(tzinfo=zone) if now.tzinfo is None else now.astimezone(zone)
    candidates = []
    for item in items:
        if not item['enabled']:
            continue
        daily = item['day'] == config.EVERY_DAY
        ahead = 0 if daily else (item['day'] - now.weekday()) % 7
        hour, minute = map(int, item['time'].split(':'))
        at = (now + timedelta(days=ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        if at <= now and ((now - at).total_seconds() >= 60 or at.timestamp() < _started_at or item['lastTriggeredDate'] == at.date().isoformat()):
            at += timedelta(days=1 if daily else 7)
        candidates.append((at, item['id']))
    if not candidates:
        return None
    at, ident = min(candidates)
    return dict(scheduleId=ident, dateTime=at.isoformat())
def response():
    with _ws_lock, config.db_connect() as conn:
        conn.row_factory = sqlite3.Row
        row = conn.execute('SELECT * FROM water_jobs ORDER BY id DESC LIMIT 1').fetchone()
        items = schedules()
        active = None
        if _ws_active:
            active = {k: v for k, v in _ws_active.items() if k in {'id', 'schedule_id', 'trigger_date', 'status', 'reason', 'durationSeconds'}}
            active['controlText'] = 'Waiting for pump confirmation' if _ws_active['pending'] else _PUMPS[_ws_active['pumpMode']][2]
            active['remainingSeconds'] = max(0, min(_ws_active['durationSeconds'], math.ceil(_ws_active['durationSeconds'] - (time.monotonic() - _ws_active['monotonic']))))
        return dict(ok=True, schedules=items, timezone=str(get_feeding_zone()), nextRun=next_run(items), ready=_ws_ready and len(config.output_serial_ports) == 1, active=active, last=dict(row) if row else None)
def ws_worker(stop_event):
    while not stop_event.is_set():
        try:
            process_due()
        except Exception as exc:
            print(f'Water schedule error: {exc}')
        if stop_event.wait(1):
            break
def extract_number(value):
    if value is None:
        return None
    match = re.search('-?\\d+(?:\\.\\d+)?', str(value))
    if not match:
        return None
    try:
        number = float(match.group(0))
    except ValueError:
        return None
    return number if math.isfinite(number) else None
def get_sensor_numeric(sensor_key, value):
    if sensor_key != 'turbidity':
        return extract_number(value)
    value = category_for_label(value)
    numeric = extract_number(value)
    if numeric is not None:
        return numeric
    text = str(value).strip().lower() if value is not None else ''
    if text in {'very cloudy', 'muddy', 'dirty'}:
        return config.TURBIDITY_CRITICAL_NTU
    if any((word in text for word in ('very cloudy', 'cloudy', 'slightly cloudy', 'muddy', 'dirty'))):
        return config.TURBIDITY_LIMIT_NTU
    if any((word in text for word in ('clear', 'very clear', 'clean'))):
        return 0.0
    return None
def get_prediction_numeric(sensor_key, value):
    if sensor_key == 'turbidity' and is_custom_label(value):
        return None
    return extract_number(value)
def format_float_status(value):
    if value is None or not str(value).strip() or str(value).strip() == '--':
        return '--'
    raw = str(value).strip()
    text = raw.lower().replace('_', ' ').replace('-', ' ').strip()
    if 'overflow' in text or ('upper' in text and 'on' in text):
        return 'Water Level is Overflowing'
    if 'very low' in text:
        return 'Water Level is Very Low'
    if 'normal' in text:
        return 'Water Level is Normal'
    if text in {'low', 'water level is low'} or 'water level is low' in text:
        return 'Water Level is Low'
    if text in {'on', '1', 'true', 'yes', 'high', 'full', 'detected', 'water detected', 'float on'}:
        return 'Water Level Detected'
    if text in {'off', '0', 'false', 'no', 'empty', 'not detected', 'water not detected', 'float off'}:
        return 'Water Level is Very Low'
    return raw
def record_sensor_history_locked(temp_value, turbidity_value, ph_value, turbidity_adc=None):
    now = time.time()
    adc_history = config.sensor_history['turbidity_adc']
    gap_limit = config.HISTORY_SAMPLE_INTERVAL + config.QUALITY_MAX_PACKET_GAP_SECONDS
    if turbidity_adc is None or (adc_history and now - adc_history[-1][0] > gap_limit):
        adc_history.clear()
        config.last_history_sample_at['turbidity_adc'] = 0
    for key, raw_value in (('temp', temp_value), ('turbidity', turbidity_value), ('turbidity_adc', turbidity_adc), ('ph', ph_value)):
        value = get_prediction_numeric(key, raw_value)
        if value is None:
            continue
        if now - config.last_history_sample_at[key] < config.HISTORY_SAMPLE_INTERVAL:
            continue
        config.sensor_history[key].append((now, value))
        config.last_history_sample_at[key] = now
        oldest_allowed = now - config.HISTORY_KEEP_SECONDS
        config.sensor_history[key] = [sample for sample in config.sensor_history[key] if sample[0] >= oldest_allowed]
def format_duration(seconds):
    seconds = max(1, int(round(seconds)))
    if seconds < 60:
        return f'{seconds} sec'
    if seconds < 3600:
        return f'{seconds / 60.0:.1f} min'
    return f'{seconds / 3600.0:.1f} hr'
def _median_smooth(samples, window_size=3):
    if not samples:
        return []
    smoothed = []
    for index, (timestamp, _) in enumerate(samples):
        start = max(0, index - window_size + 1)
        values = [value for _, value in samples[start:index + 1]]
        smoothed.append((timestamp, statistics.median(values)))
    return smoothed
def _linear_regression(samples):
    if len(samples) < 2:
        return None
    start_time = samples[0][0]
    x_values = [timestamp - start_time for timestamp, _ in samples]
    y_values = [value for _, value in samples]
    count = len(samples)
    mean_x = sum(x_values) / count
    mean_y = sum(y_values) / count
    denominator = sum(((x - mean_x) ** 2 for x in x_values))
    if denominator <= 0:
        return None
    numerator = sum(((x - mean_x) * (y - mean_y) for x, y in zip(x_values, y_values)))
    slope = numerator / denominator
    intercept = mean_y - slope * mean_x
    total_variance = sum(((y - mean_y) ** 2 for y in y_values))
    residual_variance = sum(((y - (intercept + slope * x)) ** 2 for x, y in zip(x_values, y_values)))
    if total_variance <= 1e-12:
        r_squared = 0.0
    else:
        r_squared = max(0.0, min(1.0, 1.0 - residual_variance / total_variance))
    return (slope, intercept, r_squared)
def _direction_consistency(samples, direction, tolerance):
    if len(samples) < 2:
        return 0.0
    good = 0
    total = 0
    for index in range(1, len(samples)):
        difference = samples[index][1] - samples[index - 1][1]
        directional_change = difference * direction
        total += 1
        if directional_change >= -tolerance:
            good += 1
    return good / total if total else 0.0
def _fit_trend(history, key):
    now = time.time()
    trend_window = max(1.0, float(config.TREND_WINDOW_SECONDS))
    samples = []
    for sample in reversed(history.get(key, ())):
        if now - sample[0] > trend_window + 5.0:
            break
        samples.append(sample)
    samples.reverse()
    return _fit_window(tuple(samples), trend_window, config.MIN_RISE_PER_SECOND.get(key, 0.0), config.NOISE_TOLERANCE.get(key, 0.0), 0.45 if key in {'turbidity', 'turbidity_adc'} else 0.55)
@lru_cache(maxsize=12)
def _fit_window(samples, trend_window, minimum_slope, tolerance, minimum_r_squared):
    minimum_samples = 6
    if len(samples) < minimum_samples:
        return None
    span = samples[-1][0] - samples[0][0]
    if span < trend_window:
        return None
    smoothed = _median_smooth(samples, window_size=3)
    regression = _linear_regression(smoothed)
    if regression is None:
        return None
    slope, _, r_squared = regression
    direction = 1 if slope > 0 else -1
    directional_slope = abs(slope)
    if directional_slope < minimum_slope:
        return None
    if r_squared < minimum_r_squared:
        return None
    consistency = _direction_consistency(smoothed, direction, tolerance)
    if consistency < 0.7:
        return None
    return (slope, r_squared, consistency, span)
def _prediction(fit, current, name, unit, safe, critical, danger, trend):
    if fit is None or current is None:
        return None
    slope, r_squared, consistency, span = fit
    direction = 1 if trend == 'rising' else -1
    directional_slope = slope * direction
    if directional_slope <= 0:
        return None
    if trend == 'rising':
        if current >= critical:
            return None
        target = critical if current >= safe else safe
    else:
        if current <= critical:
            return None
        target = critical if current <= safe else safe
    remaining = (target - current) * direction
    if remaining <= 0:
        return None
    eta = remaining / directional_slope
    if not math.isfinite(eta) or eta <= 0:
        return None
    if eta > 30 * 60:
        return None
    if target == critical:
        effect = danger
    else:
        effect = 'exceed its configured limit' if trend == 'rising' else 'fall below its configured limit'
    verb = 'rising' if trend == 'rising' else 'dropping'
    confidence_percent = int(round(r_squared * 100))
    return {'sensor': name, 'type': 'prediction', 'severity': 'prediction', 'trend': trend, 'title': f'{name} {trend} trend detected', 'message': f'{name} has shown a consistent {verb} trend for about {format_duration(span)}. If this trend continues, it may reach {target:g}{unit} within about {format_duration(eta)}. Trend confidence: {confidence_percent}%.', 'short_message': f'If this trend continues, {name.lower()} may {effect} within about {format_duration(eta)}.', 'value': current, 'unit': unit, 'limit': target, 'eta_seconds': eta, 'trend_rate_per_second': slope, 'confidence': r_squared, 'direction_consistency': consistency}
def _turbidity_prediction(snapshot, history):
    adc = snapshot.get('turbidity_adc')
    samples = history.get('turbidity_adc', [])
    max_age = config.HISTORY_SAMPLE_INTERVAL + config.QUALITY_MAX_PACKET_GAP_SECONDS
    if adc is None:
        current = get_prediction_numeric('turbidity', snapshot.get('turbidity'))
        if current is not None:
            alert = _prediction(_fit_trend(history, 'turbidity'), current, 'Turbidity', ' NTU', config.TURBIDITY_LIMIT_NTU, config.TURBIDITY_CRITICAL_NTU, 'become too cloudy', 'rising')
            if alert:
                target = 'Very Cloudy' if alert['limit'] >= config.TURBIDITY_CRITICAL_NTU else 'Cloudy'
                alert['message'] = alert['short_message'] = f"Water may become {target} in about {format_duration(alert['eta_seconds'])} if this trend continues."
            return alert
        return None
    if not isinstance(adc, (int, float)) or isinstance(adc, bool) or (not 0 <= adc <= 1023) or (not samples) or (time.time() - samples[-1][0] > max_age):
        return None
    fit = _fit_trend(history, 'turbidity_adc')
    if fit is None:
        return None
    slope, r_squared, consistency, _ = fit
    ranges = effective_adc_ranges()
    index = next((i for i, row in enumerate(ranges) if row['min'] <= adc <= row['max']))
    target_index = index + (1 if slope > 0 else -1)
    if not 0 <= target_index < len(ranges):
        return None
    target = ranges[target_index]
    boundary = target['min'] if slope > 0 else target['max']
    eta = (boundary - adc) / slope
    if not 0 < eta <= 30 * 60:
        return None
    message = f"Water clarity may reach {target['label']} in about {format_duration(eta)} if this trend continues."
    return {'sensor': 'Turbidity', 'type': 'prediction', 'severity': 'prediction', 'source': 'turbidity_adc', 'trend': 'rising' if slope > 0 else 'falling', 'title': 'Water clarity forecast', 'message': message, 'short_message': message, 'target_label': target['label'], 'target_category': target['category'], 'value': adc, 'unit': ' ADC', 'limit': boundary, 'eta_seconds': eta, 'trend_rate_per_second': slope, 'confidence': r_squared, 'direction_consistency': consistency}
def _add_limit(alerts, sensor, title, message, value, unit, limit, severity):
    alerts.append({'sensor': sensor, 'type': 'limit', 'severity': severity, 'title': title, 'message': message, 'value': value, 'unit': unit, 'limit': limit})
def _active_predictions(candidates, snapshot):
    now = time.time()
    duration = max(1.0, float(config.PREDICTION_ALERT_DURATION_SECONDS))
    current = {(a['sensor'], a['trend'], a['limit'], a.get('target_label'), a.get('source')): a for a in candidates if a is not None}
    with config.prediction_lock:
        cache = config.active_prediction_alerts
        previous = cache.get('visible', {})
        new = current.keys() - previous.get('seen', set())
        key = previous.get('key')
        if new:
            key = min(new, key=lambda k: (current[k]['eta_seconds'], k[:3]))
        if key in current:
            alert = dict(current[key], created_at=previous['alert']['created_at'] if key == previous.get('key') else now, expires_at=now + duration, lasts_seconds=duration, prediction_delay_seconds=config.PREDICTION_DELAY_SECONDS)
            cache['visible'] = dict(key=key, seen=set(current), alert=alert)
            return [alert]
        alert = previous.get('alert')
        if alert and alert.get('source') != 'turbidity_adc' and (alert['expires_at'] > now):
            field = {'Temperature': 'temp', 'pH Level': 'ph', 'Turbidity': 'turbidity'}[alert['sensor']]
            reading = get_prediction_numeric(field, snapshot.get(field))
            if reading is not None and (reading - alert['limit']) * (1 if alert['trend'] == 'rising' else -1) < 0:
                previous['seen'] = set(current)
                return [alert]
        cache.clear()
        if current:
            cache['visible'] = dict(seen=set(current))
        return []
def build_sensor_alerts(sensor_snapshot, history_snapshot):
    with config.sensor_lock:
        return _build_sensor_alerts_locked(sensor_snapshot, history_snapshot)
def _build_sensor_alerts_locked(sensor_snapshot, history_snapshot):
    sensor_snapshot = dict(sensor_snapshot)
    history_snapshot = dict(history_snapshot)
    for key in ('temp', 'ph', 'turbidity'):
        if not enabled(key) or (active() and key in ('ph', 'turbidity')):
            sensor_snapshot[key] = 'DISABLED'
            history_snapshot[key] = []
            if key == 'turbidity':
                sensor_snapshot['turbidity_adc'] = None
                history_snapshot['turbidity_adc'] = []
    if not all_floats_enabled():
        sensor_snapshot['float_stat'] = sc_water_level()
    alerts = []
    temp = get_sensor_numeric('temp', sensor_snapshot.get('temp'))
    turbidity = get_sensor_numeric('turbidity', sensor_snapshot.get('turbidity'))
    ph = get_sensor_numeric('ph', sensor_snapshot.get('ph'))
    if temp is None:
        history_snapshot['temp'] = []
    if ph is None:
        history_snapshot['ph'] = []
    water_level = format_float_status(sensor_snapshot.get('float_stat'))
    water_text = str(water_level).lower()
    if 'overflow' in water_text:
        alerts.append({'sensor': 'Water Level', 'type': 'limit', 'severity': 'critical', 'title': 'Water Level: OVERFLOWING', 'message': 'Critical: the water is above the normal level. Check the tank now.', 'short_message': 'Critical: water is overflowing. Check the tank now.', 'value': water_level, 'unit': '', 'limit': 'Normal'})
    elif 'very low' in water_text:
        alerts.append({'sensor': 'Water Level', 'type': 'limit', 'severity': 'critical', 'title': 'Water Level: VERY LOW', 'message': 'Critical: the water is very low. Refill the tank soon.', 'short_message': 'Critical: water is very low. Refill the tank soon.', 'value': water_level, 'unit': '', 'limit': 'Normal'})
    elif 'low' in water_text and 'normal' not in water_text:
        alerts.append({'sensor': 'Water Level', 'type': 'limit', 'severity': 'warning', 'title': 'Water Level: LOW', 'message': 'Warning: the water level is low. Check if the tank needs more water.', 'short_message': 'Warning: water level is low. Check the tank.', 'value': water_level, 'unit': '', 'limit': 'Normal'})
    if temp is not None and temp >= config.TEMP_LIMIT_C:
        severity = 'critical' if temp >= config.TEMP_OVERHEAT_LIMIT_C else 'warning'
        limit = config.TEMP_OVERHEAT_LIMIT_C if severity == 'critical' else config.TEMP_LIMIT_C
        _add_limit(alerts, 'Temperature', 'Temperature is above its limit', f'Current temperature is {temp:g}°C. The {severity} limit is {limit:g}°C.', temp, '°C', limit, severity)
    if turbidity is not None and turbidity >= config.TURBIDITY_LIMIT_NTU:
        severity = 'critical' if turbidity >= config.TURBIDITY_CRITICAL_NTU else 'warning'
        reading = sensor_snapshot.get('turbidity')
        if is_custom_label(reading) or reading in CATEGORIES:
            label = reading
        else:
            label = 'Very Cloudy' if severity == 'critical' else 'Cloudy'
        _add_limit(alerts, 'Turbidity', 'Water clarity needs attention', f'Water clarity is {label}.', label, '', None, severity)
    if ph is not None and ph >= config.PH_HIGH_LIMIT:
        severity = 'critical' if ph >= config.PH_CRITICAL_HIGH_LIMIT else 'warning'
        _add_limit(alerts, 'pH Level', 'pH is too alkaline', f"Current pH is {ph:g}. {severity.title()} upper limit: {(config.PH_CRITICAL_HIGH_LIMIT if severity == 'critical' else config.PH_HIGH_LIMIT):g}.", ph, ' pH', config.PH_CRITICAL_HIGH_LIMIT if severity == 'critical' else config.PH_HIGH_LIMIT, severity)
    elif ph is not None and ph <= config.PH_LOW_LIMIT:
        severity = 'critical' if ph <= config.PH_CRITICAL_LOW_LIMIT else 'warning'
        _add_limit(alerts, 'pH Level', 'pH is too acidic', f"Current pH is {ph:g}. {severity.title()} lower limit: {(config.PH_CRITICAL_LOW_LIMIT if severity == 'critical' else config.PH_LOW_LIMIT):g}.", ph, ' pH', config.PH_CRITICAL_LOW_LIMIT if severity == 'critical' else config.PH_LOW_LIMIT, severity)
    ph_fit = _fit_trend(history_snapshot, 'ph')
    candidates = [_prediction(_fit_trend(history_snapshot, 'temp'), temp, 'Temperature', '°C', config.TEMP_LIMIT_C, config.TEMP_OVERHEAT_LIMIT_C, 'overheat', 'rising'), _turbidity_prediction(sensor_snapshot, history_snapshot), _prediction(ph_fit, ph, 'pH Level', ' pH', config.PH_HIGH_LIMIT, config.PH_CRITICAL_HIGH_LIMIT, 'become too alkaline', 'rising'), _prediction(ph_fit, ph, 'pH Level', ' pH', config.PH_LOW_LIMIT, config.PH_CRITICAL_LOW_LIMIT, 'become too acidic', 'falling')]
    alerts.extend(_active_predictions(candidates, sensor_snapshot))
    return filter_alerts(alerts)
class MCUCommunicator:
    def __init__(self, app_callback: Optional[Callable]=None):
        self.app_callback = app_callback
        self.serial_connections: List[serial.Serial] = []
        self.running = False
        self._lock = threading.Lock()
        self._off_ack = threading.Event()
        self._discovery = MegaPortDiscovery()
        self._seen_roles = set()
    def disconnect_all(self):
        with self._lock:
            for ser in self.serial_connections:
                try:
                    if ser and ser.is_open:
                        ser.close()
                except Exception as exc:
                    print('[SERIAL] Close error:', exc)
            self.serial_connections.clear()
            serial_ports.clear()
            output_serial_ports.clear()
            config.input_serial_ports.clear()
    def _send_serial_message(self, ser, message):
        return config._send_to_serial_targets([ser], message)
    def send_servo_restore_command(self, ser):
        position = get_servo_position()
        message = f"MegaOutput,CAMERA:SET,TILT:{position['tilt']},PAN:{position['pan']},FEED:NO\n"
        return self._send_serial_message(ser, message)
    def send_command(self, command):
        if command == 'feed':
            return request_feed(1)
        message = build_camera_serial_message(command)
        return send_to_output_serial_ports(message)
    @staticmethod
    def _extract_value(part):
        if ':' not in part:
            return ''
        return part.split(':', 1)[1].strip()
    def _parse_output_message(self, line):
        if 'SYSTEM:OFF' in line:
            self._off_ack.set()
        if 'REASON:HOST_TIMEOUT' in line and (not config.shutting_down):
            print('[SERIAL] Output heartbeat expired; stopping pumps and reconnecting.')
            self._pause_after_connection_loss()
            raise serial.SerialException('MegaOutput HOST_TIMEOUT')
        fan_handle_status(line)
        fc_handle_status(line)
        output_status(line)
        if 'COOLER:ON' in line:
            print('[COOLER] MegaOutput reports cooler ON')
        elif 'COOLER:OFF' in line:
            print('[COOLER] MegaOutput reports cooler OFF')
        if 'PUMP_EXTRACT:' in line and 'PUMP_INSERT:' in line:
            fields = dict((part.split(':', 1) for part in line.split(',') if ':' in part))
            accept_pump_status(fields)
            pump_feedback(fields)
        if 'PUMP_EXTRACT:ON' in line:
            print('[WATER] MegaOutput reports extraction pump ON')
        if 'PUMP_EXTRACT:OFF' in line:
            print('[WATER] MegaOutput reports extraction pump OFF')
        if 'PUMP_INSERT:ON' in line:
            print('[WATER] MegaOutput reports insertion pump ON')
        if 'PUMP_INSERT:OFF' in line:
            print('[WATER] MegaOutput reports insertion pump OFF')
    def _parse_servo_message(self, line):
        parts = line.split(',')
        for part in parts:
            part = part.strip()
            if part.startswith('TILT:'):
                set_db_value('servo_tilt_angle', self._extract_value(part))
            elif part.startswith('PAN:'):
                set_db_value('servo_pan_angle', self._extract_value(part))
    def simulate_readings(self, stop_event):
        started = time.monotonic()
        while not stop_event.is_set():
            phase = (time.monotonic() - started) / 10
            temp = 27 + 0.7 * math.sin(phase)
            ph = 7.2 + 0.12 * math.sin(phase / 2)
            adc = round(850 + 120 * math.sin(phase))
            clarity = next((row['label'] for row in DEFAULT_RANGES if row['min'] <= adc <= row['max']))
            revision = sc_get_status()['revision']
            self._parse_sensor_message(f'MegaInput,Temp:{temp:.1f},pH:{ph:.2f},pHADC:{round(885 - (ph - 7.2) * 50)},Turbidity:{clarity},TurbidityADC:{adc},FloatLow:1,FloatNormal:1,FloatUpper:0,SENSORCFG:{revision}')
            stop_event.wait(1)
    def _parse_sensor_message(self, line):
        with config.sensor_lock:
            if config.shutting_down:
                return (sensor_data.copy(), [])
            fields = dict((part.strip().split(':', 1) for part in line.split(',') if ':' in part))
            if 'PH' in fields or 'Ph' in fields:
                fields['pH'] = fields.get('PH', fields.get('Ph'))
            if not accept_packet(fields):
                return (sensor_data.copy(), build_sensor_alerts(sensor_data, sensor_history))
            config.last_sensor_received_at = time.time()
            if any((key in fields for key in ('FloatLow', 'FloatNormal', 'FloatUpper'))):
                float_val = sc_water_level()
            elif all_floats_enabled():
                float_val = format_float_status(fields.get('FloatSensor', fields.get('FloatSensor1', '--')))
            else:
                float_val = sc_water_level()
            process_sensor_update(float_val, fields.get('Turbidity'), fields.get('pH'))
            refresh_display()
            sensor_data['float_stat'] = float_val
            record_sensor_history_locked(sensor_data['temp'], None if active() else sensor_data['turbidity'], None if active() else sensor_data['ph'], turbidity_adc=None if active() else sensor_data['turbidity_adc'])
            snapshot = sensor_data.copy()
            alerts = build_sensor_alerts(snapshot, sensor_history)
        if self.app_callback:
            try:
                self.app_callback(snapshot['temp'], snapshot['float_stat'], snapshot['turbidity'], snapshot['ph'], alerts)
            except Exception as exc:
                print('[GUI] Callback error:', exc)
        return (snapshot, alerts)
    def _pause_after_connection_loss(self):
        if config.shutting_down:
            return
        pause_for_connection_loss()
        fc_disconnect()
        ws_disconnect()
        config.send_to_identified_output_serial_ports('MegaOutput,FEED:STOP,JOB:0\n')
        stop_for_shutdown()
    def _identify_mega(self, ser, reset=False):
        first = ser not in config.output_serial_ports or ser not in config.input_serial_ports
        if not first and (not reset):
            return False
        if any((p is not ser for p in config.output_serial_ports + config.input_serial_ports)):
            raise serial.SerialException('Another controller is already connected')
        recovered = 'mega' in self._seen_roles
        self._seen_roles.add('mega')
        if recovered:
            self._pause_after_connection_loss()
        unregister_output_serial_port(ser)
        unregister_input_serial_port(ser)
        commands = ['MegaOutput,SYSTEM:OFF\n'] if recovered else []
        commands += ['MegaOutput,SYSTEM:ON\n', 'MegaOutput,PUMP:STOP_ALL\n']
        if recovered:
            commands.append('MegaOutput,FEED:STOP,JOB:0\n')
        for command in commands:
            if not self._send_serial_message(ser, command):
                raise serial.SerialException('Could not initialize Mega')
        config.register_mega_serial_port(ser)
        sync_output()
        input_reconnected()
        reset()
        mc_sync(force=True)
        mode = 'MANUAL' if wc_get_status()['manualOverride'] else 'AUTO'
        self._send_serial_message(ser, f'MegaOutput,WATERMODE:{mode}\n')
        if not recovered:
            self.send_servo_restore_command(ser)
        self._mega_armed_at = time.monotonic()
        print('[SERIAL] Mega ' + ('reconnected; pumps remain stopped.' if recovered else 'identified (input + output).'))
        return True
    def read_serial_data(self, port):
        ser = None
        role = None
        try:
            ser = serial.Serial(port, BAUD_RATE, timeout=1, write_timeout=1)
            with self._lock:
                self.serial_connections.append(ser)
                if ser not in serial_ports:
                    serial_ports.append(ser)
            print(f'[SERIAL] Connected to {port}')
            time.sleep(2)
            last_heartbeat = 0.0
            last_received = time.monotonic()
            role = None
            while self.running:
                try:
                    if ser.in_waiting > 0:
                        line = ser.readline().decode('utf-8', errors='replace').strip()
                        if line:
                            print(f'[{port}] {line}')
                            identity = line.startswith('AquaPiMega,') and ',PROTOCOL:1,' in line
                            if role == 'mega' or identity:
                                last_received = time.monotonic()
                            if identity:
                                role = 'mega'
                                initialized = self._identify_mega(ser, 'READY:1' in line)
                                if initialized:
                                    self._parse_output_message(line)
                                elif 'SYSTEM:OFF' in line and (not config.shutting_down) and (time.monotonic() - self._mega_armed_at > 2):
                                    raise serial.SerialException('Mega stopped; reconnecting safely')
                            elif role != 'mega':
                                if time.monotonic() - last_received > 8.0:
                                    raise serial.SerialException('Expected current AquaPi Mega firmware')
                                continue
                            if line.startswith('AquaPiMega,'):
                                mc_handle_status(line)
                            if line.startswith('MegaOutput'):
                                self._parse_output_message(line)
                            if line.startswith('MegaServo'):
                                self._parse_servo_message(line)
                            if line.startswith('MegaInput,'):
                                self._parse_sensor_message(line)
                except serial.SerialException:
                    raise
                except Exception as exc:
                    print(f'[SERIAL] Parse error on {port}: {exc}')
                now = time.monotonic()
                allow_heartbeat = role != 'mega' or service_exchange()
                if allow_heartbeat and now - last_heartbeat >= 1.0:
                    if ser in config.output_serial_ports:
                        self._send_serial_message(ser, 'MegaOutput,HEARTBEAT:1\n')
                    last_heartbeat = now
                if not config.shutting_down and now - last_received > 8.0:
                    raise serial.SerialException('No Mega messages for 8 seconds')
                retry_pending_sync()
                retry_sync()
                mc_sync()
                time.sleep(0.02)
        except serial.SerialException as exc:
            print(f'[SERIAL] Error on {port}: {exc}')
        except Exception as exc:
            print(f'[SERIAL] Unexpected error on {port}: {exc}')
        finally:
            if ser is not None:
                identified = ser in config.output_serial_ports or ser in config.input_serial_ports
                unregister_output_serial_port(ser)
                unregister_input_serial_port(ser)
                with self._lock:
                    if ser in self.serial_connections:
                        self.serial_connections.remove(ser)
                    if ser in serial_ports:
                        serial_ports.remove(ser)
                try:
                    ser.close()
                except Exception:
                    pass
                if identified and self.running and (not config.shutting_down):
                    self._pause_after_connection_loss()
                if role == 'mega':
                    fc_disconnect()
                    ws_disconnect()
                    disconnected()
    def start_reading(self, port=MEGA_PORT):
        if self.running:
            return
        self.running = True
        ports = [port]
        for port in ports:
            thread = threading.Thread(target=self._read_with_reconnect, args=(port,), daemon=True)
            thread.start()
    def _read_with_reconnect(self, port):
        while self.running:
            device = self._discovery.acquire(port)
            if device is not None:
                try:
                    if device != port:
                        print(f'[SERIAL] Rediscovered {port} at {device}')
                    self.read_serial_data(device)
                except Exception as exc:
                    print(f'[SERIAL] Recovery error on {device}: {exc}; retrying.')
                finally:
                    self._discovery.release(port)
            if self.running:
                time.sleep(2)
    def stop_reading(self):
        self._off_ack.clear()
        config.begin_shutdown()
        if self.running and config.output_serial_ports:
            self._off_ack.wait(timeout=0.75)
        self.running = False
        self.disconnect_all()
    def get_sensor_data(self):
        with config.sensor_lock:
            return sensor_data.copy()
    def get_sensor_history(self):
        with config.sensor_lock:
            return {key: list(values) for key, values in sensor_history.items()}
    def get_alerts(self):
        with config.sensor_lock:
            return build_sensor_alerts(sensor_data, sensor_history)
_default_communicator = None
def get_communicator(app_callback=None):
    global _default_communicator
    if _default_communicator is None:
        _default_communicator = MCUCommunicator(app_callback)
    elif app_callback is not None and _default_communicator.app_callback is None:
        _default_communicator.app_callback = app_callback
    return _default_communicator
def read_serial_data(app, port):
    callback = app.update_labels if hasattr(app, 'update_labels') else None
    communicator = get_communicator(callback)
    communicator.read_serial_data(port)
def send_command(command):
    communicator = get_communicator()
    return communicator.send_command(command)
def build_snapshot():
    with config.sensor_lock:
        version = config.settings_version
        readings = config.sensor_data.copy()
        clarity = clarity_readout(readings.get('turbidity'))
        alerts = build_sensor_alerts(readings, config.sensor_history)
        controls = sc_get_status()
        controls['waterControl'] = wc_get_status()
    readings['turbidity'] = clarity
    return (version, readings, controls, alerts)
class SnapshotWorker:
    def __init__(self, builder=build_snapshot):
        self.builder = builder
        self.results = queue.Queue(maxsize=1)
        self._wake = threading.Event()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._run, name='AquaPi GUI snapshots', daemon=True)
        self.thread.start()
        self.request()
    def request(self):
        self._wake.set()
    def close(self):
        self._stop.set()
        self._wake.set()
    def _run(self):
        while not self._stop.is_set():
            self._wake.wait(1.0)
            self._wake.clear()
            if self._stop.is_set():
                break
            try:
                result = self.builder()
                try:
                    self.results.get_nowait()
                except queue.Empty:
                    pass
                self.results.put_nowait(result)
            except Exception:
                logging.exception('Unable to prepare desktop readings')
            self._stop.wait(0.25)
FONT_STYLE = 'Segoe UI'
def schedule_button(parent, text, command, color, active, foreground='white'):
    return tk.Button(parent, text=text, command=command, font=(FONT_STYLE, 10, 'bold'), bg=color, activebackground=active, fg=foreground, activeforeground=foreground, disabledforeground='#94A3B8', relief='flat', padx=14, pady=8, cursor='hand2')
class ScheduleLayout:
    def __init__(self, window, app, title, close):
        self.app = app
        window.title(title)
        window.configure(bg=app.bg_color)
        window.transient(app.root)
        screen_w, screen_h = (window.winfo_screenwidth(), window.winfo_screenheight())
        width = min(screen_w, 900, max(720, int(screen_w * 0.72)))
        height = min(screen_h, 650, max(500, int(screen_h * 0.72)))
        window.minsize(min(720, width), min(500, height))
        window.geometry(f'{width}x{height}+{(screen_w - width) // 2}+{(screen_h - height) // 2}')
        container = tk.Frame(window, bg=app.bg_color)
        container.pack(expand=True, fill='both', padx=22, pady=20)
        container.columnconfigure(0, weight=1)
        container.rowconfigure(2, weight=1)
        self.header = tk.Frame(container, bg=app.bg_color)
        self.header.grid(row=0, column=0, sticky='ew', pady=(0, 14))
        self.header.columnconfigure(0, weight=1)
        tk.Label(self.header, text=title, font=(FONT_STYLE, 20, 'bold'), bg=app.bg_color, fg=app.text_main).grid(row=0, column=0, sticky='w')
        tk.Label(self.header, text=f'Recurring schedules • Timezone: {config.FEEDING_TIMEZONE}', font=(FONT_STYLE, 10), bg=app.bg_color, fg=app.text_sub).grid(row=1, column=0, sticky='w', pady=(3, 0))
        schedule_button(self.header, 'Close', close, app.card_soft, app.border_color, app.text_main).grid(row=0, column=1, rowspan=3, sticky='e')
        self.form = tk.Frame(container, bg=app.panel_color, highlightthickness=1, highlightbackground=app.border_color, padx=16, pady=14)
        self.form.grid(row=1, column=0, sticky='ew', pady=(0, 14))
        self.table = tk.Frame(container, bg=app.panel_color, highlightthickness=1, highlightbackground=app.border_color, padx=10, pady=10)
        self.table.grid(row=2, column=0, sticky='nsew')
        self.table.columnconfigure(0, weight=1)
        self.table.rowconfigure(0, weight=1)
        self.actions = tk.Frame(container, bg=app.bg_color)
        self.actions.grid(row=3, column=0, sticky='ew', pady=(12, 0))
        style = ttk.Style(window)
        style.configure('Schedule.Treeview', font=(FONT_STYLE, 10), rowheight=34, background=app.card_color, fieldbackground=app.card_color, foreground=app.text_main)
        style.configure('Schedule.Treeview.Heading', font=(FONT_STYLE, 10, 'bold'))
        style.map('Schedule.Treeview', background=[('selected', app.accent_primary)], foreground=[('selected', 'white')])
    def field(self, column, label, variable, choices=None, width=8):
        self.form.columnconfigure(column, weight=1)
        padx = (0 if column == 0 else 8, 0)
        tk.Label(self.form, text=label, font=(FONT_STYLE, 10, 'bold'), bg=self.app.panel_color, fg=self.app.text_main).grid(row=0, column=column, sticky='w', padx=padx)
        if choices is None:
            widget = ttk.Entry(self.form, textvariable=variable, width=width, font=(FONT_STYLE, 11))
        else:
            widget = ttk.Combobox(self.form, textvariable=variable, values=choices, state='readonly', width=width, font=(FONT_STYLE, 11))
        widget.grid(row=1, column=column, sticky='ew', padx=padx, pady=(5, 10))
        return widget
    def day_and_time(self, day, hour, minute):
        return (self.field(0, 'Day', day, config.FEEDING_DAY_NAMES, width=20), self.field(1, 'Hour (24-hour)', hour, tuple((f'{n:02}' for n in range(24)))), self.field(2, 'Minute', minute, tuple((f'{n:02}' for n in range(60)))))
LIMIT_FIELDS = (('tempLimit', 'Temperature warning (°C)', ('temperature', 'limit')), ('tempCriticalLimit', 'Temperature critical (°C)', ('temperature', 'overheatLimit')), ('phLowLimit', 'Lower', ('ph', 'lowLimit')), ('phHighLimit', 'Upper', ('ph', 'highLimit')), ('phCriticalLowLimit', 'Lower', ('ph', 'criticalLowLimit')), ('phCriticalHighLimit', 'Upper', ('ph', 'criticalHighLimit')), ('predictionDelaySeconds', 'Prediction history (seconds)', ('predictionDelaySeconds',)), ('predictionAlertDurationSeconds', 'Prediction display time (seconds)', ('predictionAlertDurationSeconds',)), ('maxWebsiteViewers', 'Maximum dashboard viewers', ('maxWebsiteViewers',)), ('maxCameraViewers', 'Maximum camera viewers', ('maxCameraViewers',)), ('maxAdminSessions', 'Maximum signed-in Admin devices', ('maxAdminSessions',)))
def style_controls(root, theme):
    style = ttk.Style(root)
    style.configure('Aqua.TFrame', background=theme['bg'])
    style.configure('Aqua.Card.TFrame', background=theme['panel'])
    style.configure('Aqua.TLabel', background=theme['panel'], foreground=theme['text_main'], font=('DejaVu Sans', 10))
    style.configure('Aqua.Title.TLabel', background=theme['bg'], foreground=theme['text_main'], font=('DejaVu Sans', 19, 'bold'))
    style.configure('Aqua.Heading.TLabel', background=theme['panel'], foreground=theme['text_main'], font=('DejaVu Sans', 15, 'bold'))
    style.configure('Aqua.Status.TLabel', background=theme['info_box_bg'], foreground=theme['text_main'], padding=12, font=('DejaVu Sans', 10))
    style.configure('Aqua.Message.TLabel', background=theme['bg'], foreground=theme['text_main'], font=('DejaVu Sans', 10))
    style.configure('Aqua.TButton', padding=(12, 9), font=('DejaVu Sans', 10), background=theme['card_soft'], foreground=theme['text_main'])
    style.map('Aqua.TButton', background=[('active', theme['border'])], foreground=[('disabled', '#8494a2')])
    style.configure('Aqua.Primary.TButton', padding=(12, 9), font=('DejaVu Sans', 10), background='#126b80', foreground='white')
    style.map('Aqua.Primary.TButton', background=[('disabled', '#a5bac0'), ('active', '#0b5264')], foreground=[('disabled', 'white'), ('!disabled', 'white')])
    style.configure('Aqua.Danger.TButton', padding=(12, 9), font=('DejaVu Sans', 10), background='#b73542', foreground='white')
    style.map('Aqua.Danger.TButton', background=[('disabled', '#c6a5a8'), ('active', '#922832')], foreground=[('!disabled', 'white')])
    style.configure('Aqua.Nav.TButton', padding=(12, 11), anchor='w', font=('DejaVu Sans', 10), background=theme['bg'], foreground=theme['text_sub'])
    style.map('Aqua.Nav.TButton', background=[('pressed', '#126b80'), ('active', theme['border'])], foreground=[('pressed', 'white')])
    style.configure('Aqua.TEntry', padding=8, font=('DejaVu Sans', 11))
    style.configure('Aqua.TLabelframe', background=theme['panel'], padding=12, borderwidth=1, relief='solid', bordercolor=theme['border'], lightcolor=theme['border'], darkcolor=theme['border'])
    style.configure('Aqua.TLabelframe.Label', background=theme['panel'], foreground=theme['text_main'], font=('DejaVu Sans', 10, 'bold'))
class LocalControls(tk.Toplevel if tk else object):
    def __init__(self, parent, schedule_callback, on_temperature_unit_change, water_schedule_callback):
        super().__init__(parent)
        self.temperature_unit = 'F' if config.get_db_value('gui_temperature_unit', 'C') == 'F' else 'C'
        self.on_temperature_unit_change = on_temperature_unit_change
        self.title('AquaPi • Controls & settings')
        self.geometry(f'{min(860, self.winfo_screenwidth() - 40)}x{min(610, self.winfo_screenheight() - 60)}')
        self.minsize(620, 400)
        self.transient(parent)
        self.configure(bg=ttk.Style(self).lookup('Aqua.TFrame', 'background'))
        self.busy = False
        self.results = queue.Queue(maxsize=1)
        self._last_status = None
        self.after_id = None
        self.command_buttons = []
        self.sensor_rows = {}
        self.limit_vars = {}
        self.limit_labels = {}
        self.message = tk.StringVar()
        heading = ttk.Frame(self, style='Aqua.TFrame', padding=(22, 18, 22, 12))
        heading.pack(fill='x')
        ttk.Label(heading, text='Controls & settings', style='Aqua.Title.TLabel').pack(anchor='w')
        body = ttk.Frame(self, style='Aqua.TFrame', padding=(16, 0, 16, 0))
        body.pack(fill='both', expand=True)
        sidebar = ttk.Frame(body, style='Aqua.TFrame')
        sidebar.pack(side='left', fill='y', padx=(0, 16))
        content = ttk.Frame(body, style='Aqua.Card.TFrame')
        content.pack(side='left', fill='both', expand=True)
        content.rowconfigure(0, weight=1)
        content.columnconfigure(0, weight=1)
        self.tabs, self.pages, self.navigation, self.canvases = ({}, {}, {}, {})
        sections = [('Feeding', 'Feeding'), ('Water pumps', 'Water Changes'), ('Fan', 'Cooling Fan'), ('Alert settings', 'System settings'), ('Admin PIN', 'Admin PIN')]
        if config.DEVELOPER_OPTIONS:
            sections.append(('Sensors', 'Sensors'))
        for key, label in sections:
            button = ttk.Button(sidebar, text=label, style='Aqua.Nav.TButton', command=lambda name=key: self.show_page(name), width=16)
            button.pack(fill='x', pady=(0, 6))
            self.navigation[key] = button
            page = ttk.Frame(content, style='Aqua.Card.TFrame')
            page.grid(row=0, column=0, sticky='nsew')
            canvas = tk.Canvas(page, bg=ttk.Style(self).lookup('Aqua.Card.TFrame', 'background'), highlightthickness=0, width=400)
            scrollbar = ttk.Scrollbar(page, orient='vertical', command=canvas.yview)
            canvas.configure(yscrollcommand=scrollbar.set)
            scrollbar.pack(side='right', fill='y')
            canvas.pack(fill='both', expand=True)
            frame = ttk.Frame(canvas, style='Aqua.Card.TFrame', padding=20)
            window = canvas.create_window((0, 0), window=frame, anchor='nw')
            frame.bind('<Configure>', lambda event, c=canvas: c.configure(scrollregion=c.bbox('all')))
            canvas.bind('<Configure>', lambda event, c=canvas, i=window: c.itemconfigure(i, width=event.width))
            self.pages[key], self.tabs[key], self.canvases[key] = (page, frame, canvas)
        self.bind('<MouseWheel>', self._scroll)
        self.bind('<Button-4>', lambda event: self._scroll(event, -1))
        self.bind('<Button-5>', lambda event: self._scroll(event, 1))
        self._build_feeding(schedule_callback)
        self._build_pumps(water_schedule_callback)
        self._build_fan()
        self._build_limits()
        self._build_pin()
        if config.DEVELOPER_OPTIONS:
            self._build_sensors()
        ttk.Label(self, textvariable=self.message, style='Aqua.Message.TLabel', wraplength=720, padding=(22, 10)).pack(fill='x')
        self.worker = SnapshotWorker(self._read_status)
        self.show_page('Feeding')
        self.protocol('WM_DELETE_WINDOW', self.close)
        self.bind('<Escape>', lambda event: self.close())
        self.refresh()
    def _title(self, parent, text):
        ttk.Label(parent, text=text, style='Aqua.Heading.TLabel').pack(anchor='w', pady=(0, 16))
    def _button(self, parent, text, command, style='Aqua.TButton'):
        button = ttk.Button(parent, text=text, command=command, style=style)
        self.command_buttons.append(button)
        return button
    def _status(self, parent):
        value = tk.StringVar(value='Connecting…')
        ttk.Label(parent, textvariable=value, style='Aqua.Status.TLabel', wraplength=430).pack(fill='x', pady=(0, 16))
        return value
    def _build_feeding(self, schedule_callback):
        panel = self.tabs['Feeding']
        self._title(panel, 'Feeding')
        self.feed_status = self._status(panel)
        form = ttk.Frame(panel, style='Aqua.Card.TFrame')
        form.pack(fill='x', pady=(0, 16))
        ttk.Label(form, text='Cycles per serving', style='Aqua.TLabel').grid(row=0, column=0, sticky='w', pady=(0, 6))
        self.cycles = tk.StringVar(value='1')
        ttk.Entry(form, textvariable=self.cycles, width=8, style='Aqua.TEntry').grid(row=1, column=0, sticky='w')
        self.feed_button = self._button(form, 'Feed now', self.feed_now, 'Aqua.Primary.TButton')
        self.feed_button.grid(row=1, column=1, padx=10)
        self._button(form, 'Stop feeder', lambda: self.run(stop_feeder), 'Aqua.Danger.TButton').grid(row=1, column=2)
        row = ttk.Frame(panel, style='Aqua.Card.TFrame')
        row.pack(fill='x', pady=(0, 16))
        self._button(row, 'Pause schedule', lambda: self.run(lambda: set_paused(True))).pack(side='left', padx=(0, 8))
        self._button(row, 'Resume schedule', lambda: self.run(lambda: set_paused(False))).pack(side='left')
        ttk.Button(panel, text='Feeding schedule', style='Aqua.Primary.TButton', command=schedule_callback).pack(anchor='w')
    def _build_pumps(self, water_schedule_callback):
        panel = self.tabs['Water pumps']
        self._title(panel, 'Water Changes')
        self.pump_status = self._status(panel)
        grid = ttk.Frame(panel, style='Aqua.Card.TFrame')
        grid.pack(fill='x')
        grid.columnconfigure((0, 1), weight=1)
        actions = [('Drain water', 'extract_start', 'Aqua.Primary.TButton'), ('Refill water', 'insert_start', 'Aqua.Primary.TButton'), ('Stop draining', 'extract_stop', 'Aqua.TButton'), ('Stop refilling', 'insert_stop', 'Aqua.TButton'), ('Drain + refill', 'both_start', 'Aqua.TButton'), ('Stop all pumps', 'stop_all', 'Aqua.Danger.TButton')]
        for i, (label, action, style) in enumerate(actions):
            self._button(grid, label, lambda a=action: self.run(lambda: manual_action(a)), style).grid(row=i // 2, column=i % 2, sticky='ew', padx=4, pady=5)
        self._button(panel, 'Resume automatic control', lambda: self.run(lambda: manual_action('auto_resume'))).pack(fill='x', padx=4, pady=(8, 18))
        ttk.Separator(panel).pack(fill='x', pady=(0, 18))
        ttk.Button(panel, text='Water-change schedule', style='Aqua.Primary.TButton', command=water_schedule_callback).pack(anchor='w')
    def _build_fan(self):
        panel = self.tabs['Fan']
        self._title(panel, 'Cooling Fan')
        self.fan_status = self._status(panel)
        row = ttk.Frame(panel, style='Aqua.Card.TFrame')
        row.pack(fill='x')
        self.fan_buttons = []
        for label, mode in [('Auto', 'AUTO'), ('Fan on', 'ON'), ('Fan off', 'OFF')]:
            button = self._button(row, label, lambda m=mode: self.run(lambda: set_mode(m)))
            button.pack(side='left', padx=(0, 10))
            self.fan_buttons.append(button)
    def _build_sensors(self):
        panel = self.tabs['Sensors']
        self._title(panel, 'Sensors')
        self.sensor_sync = self._status(panel)
        for key, (label, _) in SENSORS.items():
            row = ttk.Frame(panel, style='Aqua.Card.TFrame')
            row.pack(fill='x', pady=(0, 14))
            row.columnconfigure(0, weight=1)
            ttk.Label(row, text=label, style='Aqua.TLabel').grid(row=0, column=0, sticky='w')
            status = tk.StringVar()
            ttk.Label(row, textvariable=status, style='Aqua.TLabel').grid(row=1, column=0, sticky='w', pady=(4, 0))
            button = self._button(row, 'Enable', lambda k=key: self.run(lambda: apply({k: not enabled(k)})))
            button.grid(row=0, column=1, rowspan=2, padx=(12, 0))
            self.sensor_rows[key] = (status, button)
    def _build_limits(self):
        panel = self.tabs['Alert settings']
        self._title(panel, 'System settings')
        values = config.get_public_limits()
        groups = [('Temperature', LIMIT_FIELDS[:2]), ('pH · Warning range', LIMIT_FIELDS[2:4]), ('pH · Critical limits', LIMIT_FIELDS[4:6]), ('Predictions', LIMIT_FIELDS[6:8]), ('Access limits', LIMIT_FIELDS[8:])]
        for title, fields in groups:
            group = ttk.LabelFrame(panel, text=title, style='Aqua.TLabelframe')
            group.pack(fill='x', pady=(0, 14))
            group.columnconfigure((0, 1), weight=1)
            for i, (key, label, path) in enumerate(fields):
                value = values
                for part in path:
                    value = value[part]
                if key in ('tempLimit', 'tempCriticalLimit'):
                    value = to_display(value, self.temperature_unit)
                    label = label.replace('°C', '°' + self.temperature_unit)
                var = tk.StringVar(value=f'{value:g}')
                self.limit_vars[key] = var
                field = ttk.Frame(group, style='Aqua.Card.TFrame')
                field.grid(row=i // 2, column=i % 2, sticky='ew', padx=5, pady=5)
                self.limit_labels[key] = ttk.Label(field, text=label, style='Aqua.TLabel', wraplength=175)
                self.limit_labels[key].pack(anchor='w', pady=(0, 6))
                ttk.Entry(field, textvariable=var, width=16, style='Aqua.TEntry').pack(fill='x')
        self._button(panel, 'Save settings', self.submit_limits, 'Aqua.Primary.TButton').pack(anchor='w')
    def _build_pin(self):
        panel = self.tabs['Admin PIN']
        self._title(panel, 'Admin PIN')
        self.pin_vars = [tk.StringVar() for _ in range(3)]
        for label, var in zip(('Current PIN', 'New PIN', 'Confirm new PIN'), self.pin_vars):
            ttk.Label(panel, text=label, style='Aqua.TLabel').pack(anchor='w', pady=(0, 5))
            ttk.Entry(panel, textvariable=var, show='•', style='Aqua.TEntry', width=28).pack(anchor='w', pady=(0, 14))
        self.pin_save_button = self._button(panel, 'Save PIN', self.change_admin_pin, 'Aqua.Primary.TButton')
        self.pin_save_button.pack(anchor='w')
    def show_page(self, name):
        self.pages[name].tkraise()
        self.active_page = name
        for key, button in self.navigation.items():
            button.state(['pressed'] if key == name else ['!pressed'])
        self.message.set('')
    def _scroll(self, event, direction=None):
        canvas = self.canvases[self.active_page]
        bounds = canvas.bbox('all')
        if bounds and bounds[3] > canvas.winfo_height():
            canvas.yview_scroll(direction or (-1 if event.delta > 0 else 1), 'units')
    def feed_now(self):
        cycles = self.cycles.get()
        self.run(lambda: request_feed(cycles))
    def change_admin_pin(self):
        values = [var.get() for var in self.pin_vars]
        self.run(lambda: change(*values), 'PIN changed. Sign in again on the web.', clear_pin=True)
    def change_temperature_unit(self, unit):
        previous = self.temperature_unit
        self.temperature_unit = unit
        for key in ('tempLimit', 'tempCriticalLimit'):
            try:
                value = to_celsius(self.limit_vars[key].get(), previous)
                self.limit_vars[key].set(f'{to_display(value, unit):g}')
            except ValueError:
                pass
            label = self.limit_labels[key]
            label.configure(text=label.cget('text').replace('°' + previous, '°' + unit))
        if self._last_status:
            self._render_status(self._last_status)
    def save_limits(self):
        payload = {key: var.get() for key, var in self.limit_vars.items()}
        for key in ('tempLimit', 'tempCriticalLimit'):
            payload[key] = to_celsius(payload[key], self.temperature_unit)
        return config.update_limits_from_payload(payload)
    def submit_limits(self):
        try:
            payload = {key: var.get() for key, var in self.limit_vars.items()}
            for key in ('tempLimit', 'tempCriticalLimit'):
                payload[key] = to_celsius(payload[key], self.temperature_unit)
        except ValueError:
            self.message.set('Enter valid temperature limits.')
            return
        self.run(lambda: config.update_limits_from_payload(payload), 'Settings saved.')
    def run(self, action, success='Done.', clear_pin=False):
        if self.busy:
            return
        self.busy = True
        self.message.set('Sending…')
        for button in self.command_buttons:
            button.state(['disabled'])
        def work():
            try:
                action()
                self.results.put((True, success, clear_pin))
            except Exception as exc:
                self.results.put((False, str(exc), False))
        threading.Thread(target=work, name='AquaPi local command', daemon=True).start()
    @staticmethod
    def _read_status():
        return dict(fan=fan_get_status(), sensors=sc_get_status(), feeder=fc_get_status(), pumps=wc_get_status())
    def _render_status(self, snapshot):
        fan, controls, state, pumps = (snapshot[key] for key in ('fan', 'sensors', 'feeder', 'pumps'))
        text = 'Fan disconnected'
        if fan['available']:
            text = fan['mode'] + ' · Fan ' + ('ON' if fan['on'] else 'OFF')
            if not fan['confirmed']:
                text += ' · Awaiting confirmation'
            elif fan['pending'] != 'NONE':
                text += ' · Checking temperature'
        self.fan_status.set(text)
        for mode, button in zip(('AUTO', 'ON', 'OFF'), self.fan_buttons):
            button.configure(style='Aqua.Primary.TButton' if fan['mode'] == mode else 'Aqua.TButton')
            button.state(['!disabled'] if fan['available'] and (not self.busy) else ['disabled'])
        for key, (status, button) in self.sensor_rows.items():
            item = controls['sensors'][key]
            reading = item['reading']
            if key == 'temp':
                value = format_reading(reading, self.temperature_unit)
            elif type(reading) is bool:
                value = 'Water detected' if reading else 'No water detected'
            else:
                value = str(reading if reading is not None else '')
            status.set(item['status'].title() + (' · ' + value if item['status'] == 'active' else ''))
            button.configure(text='Disable' if item['enabled'] else 'Enable')
        if self.sensor_rows:
            self.sensor_sync.set('Synchronized' if controls['inputApplied'] and controls['coolerApplied'] else 'Syncing sensor settings…')
        job = state['active'] or state['last']
        text = 'Schedule paused' if state['paused'] else 'Schedule enabled'
        if not state['ready']:
            text += ' · Feeder disconnected'
        if job:
            text += f"\n{job['cycles']} cycles · {job['status']}"
        self.feed_status.set(text)
        ready = state['ready'] and (not state['busy']) and (not pumps['pumpActive']) and (not self.busy)
        self.feed_button.state(['!disabled'] if ready else ['disabled'])
        running = 'Both pumps running' if pumps['extractionOn'] and pumps['insertionOn'] else 'Draining' if pumps['extractionOn'] else 'Refilling' if pumps['insertionOn'] else 'Pumps stopped'
        text = ('Manual' if pumps['manualOverride'] else 'Automatic') + ' · ' + running
        if not pumps['outputConnected']:
            text += ' · Disconnected'
        if pumps.get('pendingQuality'):
            text += ' · Checking water quality'
        self.pump_status.set(text)
    def refresh(self, schedule=True):
        try:
            success, text, clear_pin = self.results.get_nowait()
            self.busy = False
            for button in self.command_buttons:
                button.state(['!disabled'])
            self.message.set(text)
            if clear_pin:
                for var in self.pin_vars:
                    var.set('')
            if self._last_status:
                self._render_status(self._last_status)
            self.worker.request()
        except queue.Empty:
            pass
        try:
            snapshot = self.worker.results.get_nowait()
            if snapshot != self._last_status:
                self._last_status = snapshot
                self._render_status(snapshot)
        except queue.Empty:
            pass
        if schedule:
            self.after_id = self.after(100, self.refresh)
    def close(self):
        self.worker.close()
        if self.after_id:
            self.after_cancel(self.after_id)
        self.destroy()
class WaterScheduleWindow(tk.Toplevel if tk else object):
    def __init__(self, app):
        super().__init__(app.root)
        self.rows = {}
        self.loaded_id = None
        self.busy = False
        self.results = queue.Queue()
        self.after_id = None
        layout = ScheduleLayout(self, app, 'Water-change Schedule', self.destroy)
        self.summary = tk.StringVar()
        tk.Label(layout.header, textvariable=self.summary, font=(FONT_STYLE, 10), bg=app.bg_color, fg=app.text_main, justify='left', wraplength=550).grid(row=2, column=0, sticky='w', pady=(5, 0))
        self.day = tk.StringVar(value=config.FEEDING_DAY_NAMES[0])
        self.hour = tk.StringVar(value='08')
        self.minute = tk.StringVar(value='00')
        self.duration = tk.StringVar()
        self.selectors = layout.day_and_time(self.day, self.hour, self.minute)
        self.entries = (layout.field(3, 'Shared duration (seconds)', self.duration),)
        tk.Label(layout.header, text='60 seconds = 1 minute. High water pauses refill; low water pauses draining.\nBoth resume after 2 seconds of stable Normal. The timer keeps running.', font=(FONT_STYLE, 9), bg=app.bg_color, fg=app.text_sub, justify='left', wraplength=550).grid(row=3, column=0, sticky='w', pady=(5, 0))
        form_actions = tk.Frame(layout.form, bg=app.panel_color)
        form_actions.grid(row=2, column=0, columnspan=5, sticky='ew')
        self.add_button = schedule_button(form_actions, 'Add Schedule', self.save, app.accent_green, '#059669')
        self.save_button = schedule_button(form_actions, 'Save Selected Changes', lambda: self.save(self.selected_id()), app.accent_primary, '#1D4ED8')
        for button in (self.add_button, self.save_button):
            button.pack(side='left', padx=(0, 8))
        self.message = tk.StringVar(value='Select a schedule below to edit it.')
        tk.Label(form_actions, textvariable=self.message, font=(FONT_STYLE, 9), anchor='w', justify='left', wraplength=265, bg=app.panel_color, fg=app.text_sub).pack(side='left', fill='x', expand=True)
        columns = ('day', 'time', 'duration', 'state', 'last')
        self.tree = ttk.Treeview(layout.table, columns=columns, show='headings', selectmode='browse', style='Schedule.Treeview', height=5)
        for key, title, width in zip(columns, ('Day', 'Time', 'Both pumps (s)', 'Status', 'Last run'), (170, 75, 110, 80, 120)):
            self.tree.heading(key, text=title)
            self.tree.column(key, width=width, minwidth=55, anchor='w' if key in ('day', 'last') else 'center')
        self.tree.grid(row=0, column=0, sticky='nsew')
        scroll = ttk.Scrollbar(layout.table, orient='vertical', command=self.tree.yview)
        scroll.grid(row=0, column=1, sticky='ns')
        self.tree.configure(yscrollcommand=scroll.set)
        self.tree.bind('<<TreeviewSelect>>', self.update_selection)
        self.toggle_button = schedule_button(layout.actions, 'Pause Selected', self.toggle, app.accent_warning, '#D97706')
        self.delete_button = schedule_button(layout.actions, 'Delete Selected', self.delete, app.accent_danger, '#DC2626')
        self.stop_button = schedule_button(layout.actions, 'Stop water change', self.stop, app.accent_danger, '#DC2626')
        for button in (self.toggle_button, self.delete_button, self.stop_button):
            button.pack(side='left', padx=(0, 8))
        self.worker = SnapshotWorker(response)
        schedule_button(layout.actions, 'Refresh', self.worker.request, app.card_soft, app.border_color, app.text_main).pack(side='right')
        self.protocol('WM_DELETE_WINDOW', self.destroy)
        self.bind('<Escape>', lambda _: self.destroy())
        self.bind('<Destroy>', self._on_destroy, add='+')
        self.update_selection()
        self.poll()
    def selected_id(self):
        selection = self.tree.selection()
        return int(selection[0]) if selection else None
    def update_selection(self, _event=None):
        row = self.rows.get(self.selected_id())
        selected_state = 'normal' if row and (not self.busy) else 'disabled'
        for button in (self.save_button, self.toggle_button, self.delete_button):
            button.configure(state=selected_state)
        self.toggle_button.configure(text='Enable Selected' if row and (not row['enabled']) else 'Pause Selected')
        if self.busy:
            return
        if row and self.loaded_id != row['id']:
            self.day.set(row['dayName'])
            hour, minute = row['time'].split(':')
            self.hour.set(hour)
            self.minute.set(minute)
            self.duration.set(row['durationSeconds'])
        self.loaded_id = row['id'] if row else None
    def set_busy(self, busy):
        self.busy = busy
        for field in self.selectors:
            field.configure(state='disabled' if busy else 'readonly')
        for widget in (*self.entries, self.add_button, self.stop_button):
            widget.configure(state='disabled' if busy else 'normal')
        self.update_selection()
    def run(self, callback, success_message):
        if self.busy:
            return
        self.set_busy(True)
        def work():
            try:
                callback()
                self.results.put(success_message)
            except Exception as exc:
                self.results.put(str(exc))
        threading.Thread(target=work, daemon=True).start()
    def save(self, schedule_id=None):
        payload = dict(day=config.FEEDING_DAY_NAMES.index(self.day.get()), time=f'{self.hour.get()}:{self.minute.get()}', durationSeconds=self.duration.get())
        self.run(lambda: ws_save(payload, schedule_id), 'Water schedule saved.')
    def toggle(self):
        row = self.rows.get(self.selected_id())
        if row:
            self.run(lambda: ws_save({'enabled': not row['enabled']}, row['id']), 'Schedule updated.')
    def delete(self):
        target = self.selected_id()
        if target is not None and messagebox.askyesno('Delete schedule', 'Delete this water-change schedule?', parent=self):
            self.run(lambda: delete(target), 'Schedule deleted.')
    def stop(self):
        self.run(stop, 'Stop requested.')
    def render(self, data):
        job = data['active'] or data['last']
        upcoming = data['nextRun']['dateTime'].replace('T', ' ') if data['nextRun'] else 'None'
        lines = [f'Next water change: {upcoming}']
        if not data['ready']:
            lines.append('Controller disconnected.')
        if job:
            if data['active'] and job['status'] == 'exchanging':
                lines.append(f"{job['controlText']}: about {job['remainingSeconds']}s remaining of {job['durationSeconds']}s")
            else:
                lines.append(f"{('Current' if data['active'] else 'Last')}: {job['status']} {job.get('reason') or ''}".strip())
        self.summary.set('  •  '.join(lines))
        rows = {row['id']: row for row in data['schedules']}
        if rows == self.rows and list(rows) == list(self.rows):
            return
        self.rows = rows
        for item in self.tree.get_children():
            if int(item) not in rows:
                self.tree.delete(item)
        for index, (key, row) in enumerate(rows.items()):
            values = (row['dayName'], row['time'], row['durationSeconds'], 'Active' if row['enabled'] else 'Paused', row['lastStatus'] or 'Not run')
            item = str(key)
            if self.tree.exists(item):
                self.tree.item(item, values=values)
                self.tree.move(item, '', index)
            else:
                self.tree.insert('', index, iid=item, values=values)
        self.update_selection()
    def poll(self):
        try:
            message = self.results.get_nowait()
            self.set_busy(False)
            self.message.set(message)
            self.worker.request()
        except queue.Empty:
            pass
        try:
            self.render(self.worker.results.get_nowait())
        except queue.Empty:
            pass
        self.after_id = self.after(100, self.poll)
    def _on_destroy(self, event):
        if event.widget is self:
            self.worker.close()
            if self.after_id:
                self.after_cancel(self.after_id)
ACCENT_PRIMARY = '#2563EB'
ACCENT_GREEN = '#10B981'
ACCENT_WARNING = '#F59E0B'
ACCENT_DANGER = '#EF4444'
ACCENT_PREDICTION = '#8B5CF6'
GUI_THEME_DB_KEY = 'tkinter_gui_theme'
LIGHT_THEME = {'bg': '#F4F7FB', 'panel': '#FFFFFF', 'card': '#FFFFFF', 'card_soft': '#F8FAFC', 'text_main': '#172033', 'text_sub': '#6B7890', 'border': '#E5EAF2', 'mode_icon': '☀', 'mode_text': 'Light', 'info_box_bg': '#EFF6FF', 'info_box_border': '#DBEAFE'}
DARK_THEME = {'bg': '#0A1020', 'panel': '#111A2D', 'card': '#172238', 'card_soft': '#0D1628', 'text_main': '#F4F7FC', 'text_sub': '#A2B0C5', 'border': '#26354D', 'mode_icon': '☽', 'mode_text': 'Dark', 'info_box_bg': '#152238', 'info_box_border': '#1E3A5F'}
LIGHT_TINTS = {ACCENT_PRIMARY: '#EFF6FF', ACCENT_GREEN: '#ECFDF5', ACCENT_WARNING: '#FFFBEB', ACCENT_DANGER: '#FEF2F2', ACCENT_PREDICTION: '#F5F3FF'}
DARK_TINTS = {ACCENT_PRIMARY: '#132038', ACCENT_GREEN: '#0F2A22', ACCENT_WARNING: '#2E2410', ACCENT_DANGER: '#2E1518', ACCENT_PREDICTION: '#211A38'}
class RoundedFrame(tk.Canvas if tk else object):
    def __init__(self, parent, bg, radius=14, border_color=None, left_accent=None, outline_width=1, pad_x=10, pad_y=8, **kwargs):
        super().__init__(parent, bg=parent['bg'], highlightthickness=0, bd=0, **kwargs)
        self._bg = bg
        self._radius = radius
        self._border_color = border_color
        self._left_accent = left_accent
        self._outline_width = outline_width
        self._pad_x = pad_x
        self._pad_y = pad_y
        self._draw_signature = None
        self.inner = tk.Frame(self, bg=bg)
        self.bind('<Configure>', self._redraw)
    def _round_rect(self, x1, y1, x2, y2, r, **kwargs):
        points = [x1 + r, y1, x2 - r, y1, x2, y1, x2, y1 + r, x2, y2 - r, x2, y2, x2 - r, y2, x1 + r, y2, x1, y2, x1, y2 - r, x1, y1 + r, x1, y1]
        return self.create_polygon(points, smooth=True, **kwargs)
    def _redraw(self, event=None):
        w = self.winfo_width()
        h = self.winfo_height()
        if w < 2 or h < 2:
            return
        signature = (w, h, self._bg, self._border_color, self._left_accent, self._radius)
        if signature == self._draw_signature:
            return
        self._draw_signature = signature
        self.delete('bg')
        outline = self._border_color or self._bg
        self._round_rect(1, 1, w - 2, h - 2, self._radius, fill=self._bg, outline=outline, width=self._outline_width, tags='bg')
        if self._left_accent:
            self.create_rectangle(0, self._radius, 4, h - self._radius, fill=self._left_accent, outline=self._left_accent, tags='bg')
        self.tag_lower('bg')
        self.inner.place(x=self._pad_x, y=self._pad_y, relwidth=1, relheight=1, width=-2 * self._pad_x, height=-2 * self._pad_y)
class FocusedMonitorApp:
    def __init__(self, root):
        self.root = root
        self.root.title('AquaPi')
        self.root.attributes('-fullscreen', True)
        self.temperature_unit = 'F' if config.get_db_value('gui_temperature_unit', 'C') == 'F' else 'C'
        saved_theme = str(config.get_db_value(GUI_THEME_DB_KEY, 'light')).strip().lower()
        self.dark_mode = saved_theme == 'dark'
        self._apply_theme_vars(DARK_THEME if self.dark_mode else LIGHT_THEME)
        self.accent_primary = ACCENT_PRIMARY
        self.accent_green = ACCENT_GREEN
        self.accent_warning = ACCENT_WARNING
        self.accent_danger = ACCENT_DANGER
        self.accent_prediction = ACCENT_PREDICTION
        self.root.configure(bg=self.bg_color)
        self.root.bind('<Escape>', lambda event: self.root.attributes('-fullscreen', False))
        self._last_update = None
        self._last_card_state = {}
        self._last_alert_signature = None
        self._snapshot_worker = SnapshotWorker()
        self._pending_updates = self._snapshot_worker.results
        self._desktop_controls = {'disabled': [], 'allDisabled': False, 'sensors': {}}
        self.root.bind('<Destroy>', lambda event: self._snapshot_worker.close() if event.widget is self.root else None, add='+')
        self._settings_version_seen = config.settings_version
        self.schedule_ui = None
        screen_width = self.root.winfo_screenwidth()
        screen_height = self.root.winfo_screenheight()
        self.compact_screen = screen_height < 760 or screen_width < 1100
        self.value_wrap_length = max(125, int(screen_width * 0.16))
        self.alert_wrap_length = max(260, int(screen_width * 0.38))
        self.value_font_size = 21 if self.compact_screen else 26
        self.value_status_font_size = 10 if self.compact_screen else 11
        self.alert_title_font_size = 13 if self.compact_screen else 14
        self.alert_message_font_size = 11 if self.compact_screen else 12
        self.alert_meta_font_size = 9 if self.compact_screen else 10
        self.value_cards = {}
        self.value_labels = {}
        self.status_pills = {}
        self.status_pill_labels = {}
        self.alert_cards = []
        self._build_ui()
        self._tick_clock()
        self._process_pending_updates()
    def _apply_theme_vars(self, theme):
        style_controls(self.root, theme)
        self.bg_color = theme['bg']
        self.panel_color = theme['panel']
        self.card_color = theme['card']
        self.card_soft = theme['card_soft']
        self.text_main = theme['text_main']
        self.text_sub = theme['text_sub']
        self.border_color = theme['border']
        self.mode_icon = theme['mode_icon']
        self.mode_text = theme['mode_text']
        self.info_box_bg = theme['info_box_bg']
        self.info_box_border = theme['info_box_border']
    def _tint(self, color):
        tints = DARK_TINTS if self.dark_mode else LIGHT_TINTS
        fallback = self.card_soft
        return tints.get(color, fallback)
    def _subcomment_color(self):
        return '#FFFFFF' if self.dark_mode else self.text_sub
    def toggle_theme(self, event=None):
        self.dark_mode = not self.dark_mode
        config.set_db_value(GUI_THEME_DB_KEY, 'dark' if self.dark_mode else 'light')
        self._apply_theme_vars(DARK_THEME if self.dark_mode else LIGHT_THEME)
        self.root.configure(bg=self.bg_color)
        if getattr(self, 'controls_window', None) is not None and self.controls_window.winfo_exists():
            self.controls_window.close()
        self._close_schedule_window()
        for child in self.root.winfo_children():
            child.destroy()
        self.schedule_ui = None
        self._build_ui()
        if self._last_update is not None:
            self._apply_updates(*self._last_update)
    def _build_ui(self):
        self.value_cards = {}
        self.value_labels = {}
        self.status_pills = {}
        self.status_pill_labels = {}
        self.alert_cards = []
        self._last_card_state = {}
        self._last_alert_signature = None
        main_frame = tk.Frame(self.root, bg=self.bg_color)
        main_frame.pack(expand=True, fill='both', padx=28, pady=(22, 14))
        main_frame.grid_rowconfigure(2, weight=1)
        main_frame.grid_columnconfigure(0, weight=1, uniform='main')
        main_frame.grid_columnconfigure(1, weight=1, uniform='main')
        header = RoundedFrame(main_frame, bg=self.panel_color, radius=20, border_color=self.border_color, height=86 if self.compact_screen else 96, pad_x=20, pad_y=12)
        header.grid(row=0, column=0, columnspan=2, sticky='ew', pady=(0, 16))
        header = header.inner
        header.grid_columnconfigure(0, weight=1)
        tk.Label(header, text='SAMPLE DATA • LAPTOP PREVIEW' if config.SIMULATE_SENSORS else 'FISH MONITOR • LOCAL DASHBOARD', font=(FONT_STYLE, 9, 'bold'), bg=self.panel_color, fg=self.accent_green, anchor='w').grid(row=0, column=0, sticky='w', pady=(0, 2))
        title_label = tk.Label(header, text='AquaPi', font=(FONT_STYLE, 24, 'bold'), bg=self.panel_color, fg=self.text_main, anchor='w')
        title_label.grid(row=1, column=0, sticky='w')
        tk.Label(header, text='Real-time water quality, level, and early-warning insights', font=(FONT_STYLE, 10), bg=self.panel_color, fg=self.text_sub, anchor='w').grid(row=2, column=0, sticky='w', pady=(2, 0))
        toolbar = tk.Frame(main_frame, bg=self.bg_color)
        toolbar.grid(row=1, column=0, columnspan=2, sticky='ew', pady=(0, 10))
        mode_pill = RoundedFrame(toolbar, bg=self.panel_color, radius=16, border_color=self.border_color, height=32, width=104, pad_x=8, pad_y=4)
        schedule_button = tk.Button(toolbar, text='Feeding' if self.compact_screen else 'Feeding Schedule', command=self.open_feeding_schedule_window, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_green, fg='#FFFFFF', activebackground='#059669', activeforeground='#FFFFFF', relief='flat', bd=0, padx=14, pady=7, cursor='hand2')
        schedule_button.grid(row=0, column=0, sticky='e', padx=(10, 8))
        tk.Button(toolbar, text='Water changes' if self.compact_screen else 'Water-change schedule', command=self.open_water_schedule, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_primary, fg='white', relief='flat', padx=10, pady=7).grid(row=0, column=1, padx=4)
        tk.Button(toolbar, text='Controls & settings', command=self.open_controls_window, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_primary, fg='white', relief='flat', padx=10, pady=7).grid(row=0, column=2, padx=6)
        tk.Button(toolbar, text='Open web', command=lambda: webbrowser.open(f'http://localhost:{config.WEB_PORT}'), relief='flat', padx=8, pady=7).grid(row=0, column=3, sticky='e', padx=6)
        mode_pill.grid(row=0, column=4, sticky='e', padx=(0, 8))
        mode_pill.grid_propagate(False)
        mode_label = tk.Label(mode_pill.inner, text=f'{self.mode_icon}  {self.mode_text}', font=(FONT_STYLE, 11, 'bold'), bg=self.panel_color, fg=self.accent_primary, cursor='hand2')
        mode_label.pack(expand=True)
        mode_pill.config(cursor='hand2')
        mode_pill.bind('<Button-1>', self.toggle_theme)
        mode_label.bind('<Button-1>', self.toggle_theme)
        self.clock_label = tk.Label(header, text='--:--:--', font=(FONT_STYLE, 15, 'bold'), bg=self.panel_color, fg=self.accent_primary, anchor='e')
        self.clock_label.grid(row=1, column=3, sticky='e', padx=(10, 0))
        header.grid_columnconfigure(3, weight=0)
        self.values_panel = self._create_panel(main_frame, 'Sensor readings', 'Live conditions across your tank')
        self.values_panel.grid(row=2, column=0, sticky='nsew', padx=(0, 8))
        self.values_panel.grid_rowconfigure(1, weight=1)
        self.values_panel.grid_columnconfigure(0, weight=1)
        values_grid = tk.Frame(self.values_panel, bg=self.panel_color)
        values_grid.grid(row=1, column=0, sticky='nsew', padx=14, pady=(0, 14))
        values_grid.grid_columnconfigure(0, weight=1, uniform='values')
        values_grid.grid_columnconfigure(1, weight=1, uniform='values')
        values_grid.grid_rowconfigure(0, weight=1, uniform='values')
        values_grid.grid_rowconfigure(1, weight=1, uniform='values')
        self._create_value_card(values_grid, 'temp', 0, 0, 'Water Temperature', 'T', self._format_temp_display(None), 'Waiting for temperature reading', self.accent_primary)
        self._create_value_card(values_grid, 'water', 0, 1, 'Water Level', 'W', '--', 'Float sensor status', self.accent_green)
        self._create_value_card(values_grid, 'turbidity', 1, 0, 'Water Clarity', 'TB', '--', 'Water clarity reading', self.accent_prediction)
        self._create_value_card(values_grid, 'ph', 1, 1, 'pH Level', 'pH', '--', 'Acidity / alkalinity reading', self.accent_warning)
        self.notifications_panel = self._create_panel(main_frame, 'Smart notifications', 'Alerts and trends', show_badge=True)
        self.notifications_panel.grid(row=2, column=1, sticky='nsew', padx=(8, 0))
        self.notifications_panel.grid_rowconfigure(3, weight=1)
        self.notifications_panel.grid_columnconfigure(0, weight=1)
        self._create_status_legend(self.notifications_panel)
        self.alert_list = tk.Frame(self.notifications_panel, bg=self.panel_color)
        self.alert_list.grid(row=3, column=0, sticky='nsew', padx=14, pady=(0, 14))
        self.alert_list.grid_columnconfigure(0, weight=1)
        for index in range(config.MAX_TK_ALERTS):
            self.alert_list.grid_rowconfigure(index, weight=1)
        self._create_empty_alert()
        for index in range(config.MAX_TK_ALERTS):
            card = self._create_alert_card(self.alert_list, index)
            self.alert_cards.append(card)
        self.footer_label = tk.Label(main_frame, text='Press Esc to exit fullscreen', font=(FONT_STYLE, 10), bg=self.bg_color, fg=self.text_sub)
        self.footer_label.grid(row=3, column=0, columnspan=2, pady=(6, 0), sticky='ew')
    def open_controls_window(self):
        window = getattr(self, 'controls_window', None)
        if window is not None and window.winfo_exists():
            window.lift()
        else:
            self.controls_window = LocalControls(self.root, self.open_feeding_schedule_window, self.set_temperature_unit, self.open_water_schedule)
    def open_water_schedule(self):
        window = getattr(self, 'water_schedule_window', None)
        if window is None or not window.winfo_exists():
            self.water_schedule_window = WaterScheduleWindow(self)
        else:
            window.deiconify()
            window.lift()
            window.focus_set()
    def open_feeding_schedule_window(self):
        if self.schedule_ui:
            window = self.schedule_ui.get('window')
            try:
                if window and window.winfo_exists():
                    window.deiconify()
                    window.lift()
                    window.focus_force()
                    self._refresh_schedule_tree()
                    return
            except tk.TclError:
                pass
        window = tk.Toplevel(self.root)
        layout = ScheduleLayout(window, self, 'Feeding Schedule', self._close_schedule_window)
        header, form = (layout.header, layout.form)
        cycles_var = tk.StringVar(value='3')
        day_var = tk.StringVar(value=config.FEEDING_DAY_NAMES[0])
        hour_var = tk.StringVar(value='08')
        minute_var = tk.StringVar(value='00')
        status_var = tk.StringVar(value='Add a new schedule, or select one below to edit its day and time.')
        current_date_var = tk.StringVar()
        tk.Label(header, textvariable=current_date_var, font=(FONT_STYLE, 10), bg=self.bg_color, fg=self.text_main, anchor='w').grid(row=2, column=0, sticky='w', pady=(5, 0))
        layout.day_and_time(day_var, hour_var, minute_var)
        layout.field(3, 'Cycles (whole number)', cycles_var, width=12)
        form_buttons = tk.Frame(form, bg=self.panel_color)
        form_buttons.grid(row=2, column=0, columnspan=4, sticky='ew')
        tk.Button(form_buttons, text='Add Schedule', command=self._add_gui_schedule, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_green, fg='#FFFFFF', activebackground='#059669', activeforeground='#FFFFFF', relief='flat', padx=15, pady=8, cursor='hand2').pack(side='left', padx=(0, 8))
        save_button = tk.Button(form_buttons, text='Save Selected Changes', command=self._save_gui_schedule_changes, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_primary, fg='#FFFFFF', activebackground='#1D4ED8', activeforeground='#FFFFFF', disabledforeground='#94A3B8', relief='flat', padx=15, pady=8, state='disabled')
        save_button.pack(side='left', padx=(0, 8))
        tk.Label(form_buttons, textvariable=status_var, font=(FONT_STYLE, 9), bg=self.panel_color, fg=self.text_sub, anchor='w').pack(side='left', fill='x', expand=True, padx=(8, 0))
        table_frame = layout.table
        columns = ('day', 'time', 'cycles', 'next_feed', 'status', 'last_feed')
        tree = ttk.Treeview(table_frame, columns=columns, show='headings', selectmode='browse', style='Schedule.Treeview')
        tree.heading('day', text='Day')
        tree.heading('time', text='Time')
        tree.heading('cycles', text='Cycles')
        tree.column('cycles', width=60, minwidth=50, anchor='center')
        tree.heading('next_feed', text='Next Feed Date')
        tree.heading('status', text='Status')
        tree.heading('last_feed', text='Last Feed Sent')
        tree.column('day', width=105, minwidth=90, anchor='w')
        tree.column('time', width=95, minwidth=85, anchor='center')
        tree.column('next_feed', width=195, minwidth=170, anchor='w')
        tree.column('status', width=80, minwidth=70, anchor='center')
        tree.column('last_feed', width=190, minwidth=160, anchor='w')
        tree.grid(row=0, column=0, sticky='nsew')
        tree.bind('<<TreeviewSelect>>', self._update_schedule_selection_ui)
        scrollbar = ttk.Scrollbar(table_frame, orient='vertical', command=tree.yview)
        scrollbar.grid(row=0, column=1, sticky='ns')
        tree.configure(yscrollcommand=scrollbar.set)
        actions = layout.actions
        toggle_button = tk.Button(actions, text='Select a Schedule', command=self._toggle_gui_schedule, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_warning, fg='#FFFFFF', activebackground='#D97706', activeforeground='#FFFFFF', relief='flat', padx=14, pady=8, state='disabled')
        toggle_button.pack(side='left', padx=(0, 8))
        tk.Button(actions, text='Delete Selected', command=self._delete_gui_schedule, font=(FONT_STYLE, 10, 'bold'), bg=self.accent_danger, fg='#FFFFFF', activebackground='#DC2626', activeforeground='#FFFFFF', relief='flat', padx=14, pady=8, cursor='hand2').pack(side='left', padx=(0, 8))
        tk.Button(actions, text='Refresh', command=self._refresh_schedule_tree, font=(FONT_STYLE, 10, 'bold'), bg=self.card_soft, fg=self.text_main, activebackground=self.border_color, relief='flat', padx=14, pady=8, cursor='hand2').pack(side='right')
        self.schedule_ui = {'window': window, 'tree': tree, 'day_var': day_var, 'cycles_var': cycles_var, 'hour_var': hour_var, 'minute_var': minute_var, 'status_var': status_var, 'current_date_var': current_date_var, 'save_button': save_button, 'toggle_button': toggle_button, 'loaded_schedule_id': None}
        window.protocol('WM_DELETE_WINDOW', self._close_schedule_window)
        window.bind('<Escape>', lambda _event: self._close_schedule_window())
        self._refresh_schedule_tree()
        self._schedule_window_auto_refresh()
    def _close_schedule_window(self):
        if not self.schedule_ui:
            return
        window = self.schedule_ui.get('window')
        self.schedule_ui = None
        try:
            if window and window.winfo_exists():
                window.destroy()
        except tk.TclError:
            pass
    def _schedule_window_auto_refresh(self):
        if not self.schedule_ui:
            return
        window = self.schedule_ui.get('window')
        try:
            if not window or not window.winfo_exists():
                self.schedule_ui = None
                return
            self._refresh_schedule_tree(preserve_message=True)
            window.after(5000, self._schedule_window_auto_refresh)
        except tk.TclError:
            self.schedule_ui = None
    def _selected_gui_schedule(self):
        if not self.schedule_ui:
            return None
        tree = self.schedule_ui['tree']
        selection = tree.selection()
        if not selection:
            self.schedule_ui['status_var'].set('Select a schedule first.')
            return None
        return config.get_feeding_schedule(int(selection[0]))
    def _update_schedule_selection_ui(self, _event=None, update_message=True, load_form=True):
        if not self.schedule_ui:
            return
        tree = self.schedule_ui['tree']
        selection = tree.selection()
        button = self.schedule_ui['toggle_button']
        save_button = self.schedule_ui['save_button']
        if not selection:
            button.configure(text='Select a Schedule', state='disabled', cursor='')
            save_button.configure(state='disabled', cursor='')
            self.schedule_ui['loaded_schedule_id'] = None
            return
        schedule = config.get_feeding_schedule(int(selection[0]))
        if not schedule:
            button.configure(text='Select a Schedule', state='disabled', cursor='')
            save_button.configure(state='disabled', cursor='')
            self.schedule_ui['loaded_schedule_id'] = None
            return
        save_button.configure(state='normal', cursor='hand2')
        if load_form and self.schedule_ui['loaded_schedule_id'] != schedule['id']:
            hour, minute = schedule['time'].split(':')
            self.schedule_ui['day_var'].set(schedule['dayName'])
            self.schedule_ui['hour_var'].set(hour)
            self.schedule_ui['minute_var'].set(minute)
            self.schedule_ui['cycles_var'].set(str(schedule['cycles']))
            self.schedule_ui['loaded_schedule_id'] = schedule['id']
        if schedule['enabled']:
            button.configure(text='Pause Selected', state='normal', bg=self.accent_warning, activebackground='#D97706', cursor='hand2')
            action_text = 'Pause Selected to stop it.'
        else:
            button.configure(text='Enable Selected', state='normal', bg=self.accent_green, activebackground='#059669', cursor='hand2')
            action_text = 'Enable Selected before it can feed.'
        if update_message:
            self.schedule_ui['status_var'].set(f"Selected {schedule['dayName']} at {self._format_schedule_time(schedule['time'])}. Change the fields above and choose Save Selected Changes, or {action_text}")
    def _schedule_form_values(self):
        day_name = self.schedule_ui['day_var'].get()
        if day_name not in config.FEEDING_DAY_NAMES:
            raise ValueError('Select a valid day')
        day = config.FEEDING_DAY_NAMES.index(day_name)
        feed_time = f"{self.schedule_ui['hour_var'].get()}:{self.schedule_ui['minute_var'].get()}"
        return (day, config.validate_feed_time(feed_time))
    def _add_gui_schedule(self):
        if not self.schedule_ui:
            return
        try:
            day, feed_time = self._schedule_form_values()
            schedule = config.create_feeding_schedule(day, feed_time, True, self.schedule_ui['cycles_var'].get())
            self.schedule_ui['status_var'].set(f"Added {schedule['dayName']} at {self._format_schedule_time(feed_time)}.")
            self._refresh_schedule_tree(preserve_message=True, select_id=schedule['id'])
        except ValueError as exc:
            messagebox.showerror('Schedule Error', str(exc), parent=self.schedule_ui['window'])
    def _save_gui_schedule_changes(self):
        if not self.schedule_ui:
            return
        selected = self._selected_gui_schedule()
        if not selected:
            return
        try:
            day, feed_time = self._schedule_form_values()
            schedule = config.update_feeding_schedule(selected['id'], day, feed_time, selected['enabled'], self.schedule_ui['cycles_var'].get())
            self.schedule_ui['loaded_schedule_id'] = schedule['id']
            self.schedule_ui['status_var'].set(f"Saved changes: {schedule['dayName']} at {self._format_schedule_time(schedule['time'])}.")
            self._refresh_schedule_tree(preserve_message=True, select_id=schedule['id'])
        except ValueError as exc:
            messagebox.showerror('Schedule Error', str(exc), parent=self.schedule_ui['window'])
    def _toggle_gui_schedule(self):
        if not self.schedule_ui:
            return
        selected = self._selected_gui_schedule()
        if not selected:
            return
        try:
            schedule = config.update_feeding_schedule(selected['id'], selected['day'], selected['time'], not selected['enabled'])
            action = 'Enabled' if schedule['enabled'] else 'Paused'
            self.schedule_ui['status_var'].set(f'{action} the selected schedule.')
            self._refresh_schedule_tree(preserve_message=True, select_id=schedule['id'])
        except ValueError as exc:
            messagebox.showerror('Schedule Error', str(exc), parent=self.schedule_ui['window'])
    def _delete_gui_schedule(self):
        if not self.schedule_ui:
            return
        selected = self._selected_gui_schedule()
        if not selected:
            return
        confirmed = messagebox.askyesno('Delete Feeding Schedule', f"Delete {selected['dayName']} at {self._format_schedule_time(selected['time'])}?", parent=self.schedule_ui['window'])
        if not confirmed:
            return
        config.delete_feeding_schedule(selected['id'])
        self.schedule_ui['status_var'].set('Feeding schedule deleted.')
        self._refresh_schedule_tree(preserve_message=True)
    def _refresh_schedule_tree(self, preserve_message=False, select_id=None):
        if not self.schedule_ui:
            return
        tree = self.schedule_ui['tree']
        existing_selection = tree.selection()
        if select_id is None and existing_selection:
            select_id = int(existing_selection[0])
        for item_id in tree.get_children():
            tree.delete(item_id)
        schedules = config.get_feeding_schedules()
        zone = self._get_feeding_zone()
        now = datetime.now(zone)
        self.schedule_ui['current_date_var'].set('Date: ' + now.strftime('%A, %B %d, %Y').replace(' 0', ' '))
        for schedule in schedules:
            status = 'Active' if schedule['enabled'] else 'Paused'
            last_feed = self._format_schedule_last_feed(schedule)
            tree.insert('', 'end', iid=str(schedule['id']), values=(schedule['dayName'], self._format_schedule_time(schedule['time']), schedule['cycles'], self._format_schedule_next_feed(schedule, now), status, last_feed))
        if select_id is not None and tree.exists(str(select_id)):
            tree.selection_set(str(select_id))
            tree.focus(str(select_id))
            tree.see(str(select_id))
        self._update_schedule_selection_ui(update_message=False, load_form=False)
        if not preserve_message:
            active_count = sum((1 for schedule in schedules if schedule['enabled']))
            self.schedule_ui['status_var'].set(f'{active_count} active schedule(s) • {len(schedules)} total.')
    def _format_schedule_time(self, feed_time):
        return datetime.strptime(feed_time, '%H:%M').strftime('%I:%M %p').lstrip('0')
    def _get_feeding_zone(self):
        try:
            return ZoneInfo(config.FEEDING_TIMEZONE)
        except ZoneInfoNotFoundError:
            return ZoneInfo('UTC')
    def _format_schedule_next_feed(self, schedule, now=None):
        if not schedule.get('enabled'):
            return 'Paused'
        zone = self._get_feeding_zone()
        local_now = now or datetime.now(zone)
        if local_now.tzinfo is None:
            local_now = local_now.replace(tzinfo=zone)
        else:
            local_now = local_now.astimezone(zone)
        hour, minute = (int(part) for part in schedule['time'].split(':'))
        daily = int(schedule['day']) == config.EVERY_DAY
        days_ahead = 0 if daily else (int(schedule['day']) - local_now.weekday()) % 7
        candidate = (local_now + timedelta(days=days_ahead)).replace(hour=hour, minute=minute, second=0, microsecond=0)
        due_now = False
        if candidate <= local_now:
            seconds_late = (local_now - candidate).total_seconds()
            already_triggered = schedule.get('lastTriggeredDate') == candidate.date().isoformat()
            if seconds_late <= config.FEEDING_GRACE_SECONDS and (not already_triggered):
                due_now = True
            else:
                candidate += timedelta(days=1 if daily else 7)
        date_text = candidate.strftime('%A, %b %d, %Y').replace(' 0', ' ')
        return f'Due now • {date_text}' if due_now else date_text
    def _format_schedule_last_feed(self, schedule):
        if schedule.get('lastStatus') not in {'success', 'complete'} or not schedule.get('lastTriggeredAt'):
            return 'Last: ' + str(schedule.get('lastStatus') or 'No serving yet')
        zone = self._get_feeding_zone()
        triggered = datetime.fromtimestamp(float(schedule['lastTriggeredAt']), tz=zone)
        return triggered.strftime('%b %d, %Y • %I:%M %p').replace(' 0', ' ')
    def _create_panel(self, parent, title, subtitle='', show_badge=False):
        panel = RoundedFrame(parent, bg=self.panel_color, radius=18, border_color=self.border_color)
        inner = panel.inner
        inner.grid_columnconfigure(0, weight=1)
        panel.grid_columnconfigure(0, weight=1)
        panel.grid_rowconfigure(0, weight=0)
        title_frame = tk.Frame(inner, bg=self.panel_color)
        title_frame.grid(row=0, column=0, sticky='ew', padx=2, pady=(6, 10))
        title_frame.grid_columnconfigure(0, weight=1)
        label = tk.Label(title_frame, text=title, font=(FONT_STYLE, 16, 'bold'), bg=self.panel_color, fg=self.text_main, anchor='w')
        label.grid(row=0, column=0, sticky='w')
        if show_badge:
            sensor_status = self._desktop_controls
            self.status_badge = RoundedFrame(title_frame, bg=self._tint(self.accent_green), radius=14, border_color=self.accent_green, height=30, width=100, pad_x=8, pad_y=4)
            self.status_badge.grid(row=0, column=1, sticky='e')
            self.status_badge.grid_propagate(False)
            self.status_badge_label = tk.Label(self.status_badge.inner, text='PARTIAL' if sensor_status['disabled'] else 'NO ALERTS', font=(FONT_STYLE, 11, 'bold'), bg=self._tint(self.accent_green), fg=self.accent_green)
            self.status_badge_label.pack(expand=True)
            if sensor_status['allDisabled']:
                self.status_badge.grid_remove()
        if subtitle:
            sub_label = tk.Label(title_frame, text=subtitle, font=(FONT_STYLE, 10), bg=self.panel_color, fg=self.text_sub, anchor='w')
            sub_label.grid(row=1, column=0, sticky='w', pady=(3, 0))
        panel.grid_rowconfigure(1, weight=1)
        return panel
    def _create_value_card(self, parent, key, row, column, title, icon, initial_value, initial_status, accent):
        card = RoundedFrame(parent, bg=self.card_color, radius=14, border_color=self.border_color, left_accent=accent)
        card.grid(row=row, column=column, sticky='nsew', padx=6, pady=6)
        inner = card.inner
        inner.grid_rowconfigure(2, weight=1)
        inner.grid_columnconfigure(0, weight=1)
        top = tk.Frame(inner, bg=self.card_color)
        top.grid(row=0, column=0, sticky='ew', padx=4, pady=(4, 6))
        top.grid_columnconfigure(1, weight=1)
        badge_width = max(32, 18 * len(icon) + 20)
        icon_badge = RoundedFrame(top, bg=self._tint(accent), radius=9, height=28, width=badge_width, pad_x=6, pad_y=3)
        icon_badge.grid(row=0, column=0, sticky='w', padx=(0, 10))
        icon_badge.grid_propagate(False)
        tk.Label(icon_badge.inner, text=icon, font=(FONT_STYLE, 10, 'bold'), bg=self._tint(accent), fg=accent).pack(expand=True)
        title_label = tk.Label(top, text=title, font=(FONT_STYLE, 12, 'bold'), bg=self.card_color, fg=self.text_main, anchor='w')
        title_label.grid(row=0, column=1, sticky='w')
        value_label = tk.Label(inner, text=initial_value, font=(FONT_STYLE, self.value_font_size, 'bold'), bg=self.card_color, fg=self.text_main, anchor='w', justify='left', wraplength=self.value_wrap_length)
        value_label.grid(row=1, column=0, sticky='ew', padx=4, pady=(8, 2))
        status_label = tk.Label(inner, text=initial_status, font=(FONT_STYLE, self.value_status_font_size), bg=self.card_color, fg=self._subcomment_color(), anchor='w', justify='left', wraplength=self.value_wrap_length)
        status_label.grid(row=2, column=0, sticky='new', padx=4, pady=(3, 8))
        pill = RoundedFrame(inner, bg=self._tint(accent), radius=12, border_color=accent, height=26, width=90, pad_x=6, pad_y=3)
        pill.grid(row=3, column=0, sticky='w', padx=4, pady=(2, 4))
        pill.grid_propagate(False)
        pill_label = tk.Label(pill.inner, text='ⓘ Waiting', font=(FONT_STYLE, 9, 'bold'), bg=self._tint(accent), fg=accent)
        pill_label.pack(expand=True)
        if key == 'temp':
            self.temperature_unit_var = tk.StringVar(value=self.temperature_unit)
            units = tk.Frame(inner, bg=self.card_color)
            units.grid(row=3, column=0, sticky='e', padx=4, pady=(2, 4))
            for unit in ('C', 'F'):
                tk.Radiobutton(units, text='°' + unit, value=unit, variable=self.temperature_unit_var, indicatoron=False, command=self.change_temperature_unit, font=(FONT_STYLE, 10, 'bold'), bg=self.card_color, fg=self.text_main, selectcolor=self._tint(accent), activebackground=self._tint(accent), activeforeground=self.text_main, relief='flat', borderwidth=0, padx=8, pady=4, cursor='hand2').pack(side='left', padx=2)
        self.value_cards[key] = card
        self.value_labels[key] = value_label
        self.status_pills[key] = (pill, accent)
        self.status_pill_labels[key] = pill_label
        self.value_cards[key + '_status_label'] = status_label
    def _create_status_legend(self, parent):
        legend = tk.Frame(parent, bg=self.panel_color)
        legend.grid(row=2, column=0, sticky='ew', padx=14, pady=(0, 10))
        items = [('Normal', 'Within the safe range', self.accent_green), ('Warning', 'Needs attention', self.accent_warning), ('Critical', 'Needs immediate action', self.accent_danger), ('Prediction', 'Trend may reach a limit', self.accent_prediction)]
        for col in range(4):
            legend.grid_columnconfigure(col, weight=1, uniform='statuslegend')
        for col, (name, description, color) in enumerate(items):
            card = tk.Frame(legend, bg=self._tint(color), highlightthickness=1, highlightbackground=color, padx=8, pady=6)
            card.grid(row=0, column=col, sticky='nsew', padx=3)
            title_color = '#FFFFFF' if self.dark_mode else color
            desc_color = '#FFFFFF' if self.dark_mode else self.text_sub
            tk.Label(card, text=name.upper(), font=(FONT_STYLE, 9, 'bold'), bg=self._tint(color), fg=title_color, anchor='w').pack(anchor='w')
            tk.Label(card, text=description, font=(FONT_STYLE, 8), bg=self._tint(color), fg=desc_color, anchor='w', justify='left', wraplength=max(105, int(self.alert_wrap_length / 4) - 18)).pack(anchor='w', pady=(2, 0))
    def _create_empty_alert(self):
        self.empty_alert_card = RoundedFrame(self.alert_list, bg=self.card_soft, radius=16, border_color=self.border_color)
        self.empty_alert_card.grid(row=0, column=0, rowspan=config.MAX_TK_ALERTS, sticky='nsew')
        inner = self.empty_alert_card.inner
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_rowconfigure(0, weight=1)
        empty_center = tk.Frame(inner, bg=self.card_soft)
        empty_center.grid(row=0, column=0)
        check_canvas = tk.Canvas(empty_center, width=90, height=90, bg=self.card_soft, highlightthickness=0)
        check_canvas.pack(pady=(0, 12))
        check_canvas.create_oval(4, 4, 86, 86, fill=self._tint(self.accent_green), outline=self._tint(self.accent_green))
        check_canvas.create_line(28, 46, 40, 60, width=5, fill=self.accent_green, capstyle='round')
        check_canvas.create_line(40, 60, 64, 30, width=5, fill=self.accent_green, capstyle='round')
        empty_title = tk.Label(empty_center, text='No active sensor alerts', font=(FONT_STYLE, 18, 'bold'), bg=self.card_soft, fg=self.text_main, wraplength=self.alert_wrap_length, justify='center')
        empty_title.pack(pady=(0, 4))
        empty_sub = tk.Label(empty_center, text='No active limit warnings or trend predictions right now.', font=(FONT_STYLE, 12), bg=self.card_soft, fg=self.text_sub, wraplength=self.alert_wrap_length, justify='center')
        empty_sub.pack(pady=(0, 14))
    def _create_alert_card(self, parent, index):
        frame = RoundedFrame(parent, bg=self.card_color, radius=14, border_color=self.border_color, left_accent=self.accent_warning)
        frame.grid(row=index, column=0, sticky='nsew', pady=(0, 7))
        frame.grid_remove()
        inner = frame.inner
        inner.grid_columnconfigure(0, weight=1)
        inner.grid_columnconfigure(1, weight=0)
        title_label = tk.Label(inner, text='Sensor Alert', font=(FONT_STYLE, self.alert_title_font_size, 'bold'), bg=self.card_color, fg=self.text_main, anchor='w', justify='left', wraplength=max(150, self.alert_wrap_length - 105))
        title_label.grid(row=0, column=0, sticky='ew', padx=4, pady=(6, 2))
        severity_badge = RoundedFrame(inner, bg=self._tint(self.accent_warning), radius=10, border_color=self.accent_warning, height=22, width=76, pad_x=5, pad_y=2)
        severity_badge.grid(row=0, column=1, sticky='ne', padx=4, pady=(5, 2))
        severity_badge.grid_propagate(False)
        severity_label = tk.Label(severity_badge.inner, text='WARNING', font=(FONT_STYLE, 8, 'bold'), bg=self._tint(self.accent_warning), fg=self.accent_warning)
        severity_label.pack(expand=True)
        message_label = tk.Label(inner, text='', font=(FONT_STYLE, self.alert_message_font_size), bg=self.card_color, fg=self.text_sub, anchor='nw', justify='left', wraplength=self.alert_wrap_length)
        message_label.grid(row=1, column=0, columnspan=2, sticky='ew', padx=4, pady=(4, 2))
        meta_label = tk.Label(inner, text='', font=(FONT_STYLE, self.alert_meta_font_size, 'bold'), bg=self.card_color, fg=self.text_sub, anchor='w', justify='left', wraplength=self.alert_wrap_length)
        meta_label.grid(row=2, column=0, columnspan=2, sticky='ew', padx=4, pady=(3, 8))
        return {'frame': frame, 'title': title_label, 'message': message_label, 'meta': meta_label, 'severity_badge': severity_badge, 'severity_label': severity_label}
    def _tick_clock(self):
        self.clock_label.config(text=time.strftime('%I:%M:%S %p'))
        controls = self._desktop_controls
        if controls['allDisabled']:
            self.footer_label.config(text='All sensors disabled • Sensor protections bypassed • Feeding and manual controls available', fg=self.text_sub)
        elif controls['disabled']:
            labels = ', '.join((controls['sensors'][k]['label'] for k in controls['disabled']))
            self.footer_label.config(text='Disabled sensors: ' + labels, fg=self.text_sub)
        else:
            self.footer_label.config(text='Controls & settings for manual actions • Esc exits full screen', fg=self.text_sub)
        self.root.after(1000, self._tick_clock)
    def update_labels(self, temp, float_stat, turbidity, ph, alerts=None):
        self._snapshot_worker.request()
    def _process_pending_updates(self):
        if self._settings_version_seen != config.settings_version:
            self._settings_version_seen = config.settings_version
            self._snapshot_worker.request()
        try:
            version, snapshot, controls, alerts = self._pending_updates.get_nowait()
        except queue.Empty:
            pass
        else:
            if version == config.settings_version:
                self._desktop_controls = controls
                self._apply_updates(snapshot['temp'], snapshot['float_stat'], snapshot['turbidity'], snapshot['ph'], alerts)
            else:
                self._snapshot_worker.request()
        self.root.after(100, self._process_pending_updates)
    def _apply_updates(self, temp, float_stat, turbidity, ph, alerts):
        self._last_update = (temp, float_stat, turbidity, ph, alerts)
        self._set_value_card('temp', self._format_temp_display(temp), self._temperature_status(temp), self._temperature_color(temp))
        self._set_value_card('water', self._format_water_display(float_stat), self._water_status(float_stat), self._water_color(float_stat))
        self._set_value_card('turbidity', self._format_plain_display(turbidity), self._turbidity_status(turbidity), self._turbidity_color(turbidity))
        self._set_value_card('ph', self._format_plain_display(ph), self._ph_status(ph), self._ph_color(ph))
        self._render_alerts(alerts)
    def _set_value_card(self, key, value, status, color):
        display_text = str(value) if value is not None else '--'
        if display_text.upper() in {'DISABLED', 'PARTIAL', 'WAITING', 'PAUSED'}:
            color = '#64748B'
        state = (display_text, status, color, self.dark_mode)
        if self._last_card_state.get(key) == state:
            return
        self._last_card_state[key] = state
        font_size = self.value_font_size
        if key == 'water':
            if display_text.lower() == 'overflowing':
                font_size = 16 if self.compact_screen else 20
            elif display_text.lower() == 'very low':
                font_size = 18 if self.compact_screen else 22
            else:
                font_size = 20 if self.compact_screen else 24
        self.value_labels[key].config(text=display_text, font=(FONT_STYLE, font_size, 'bold'))
        self.value_cards[key + '_status_label'].config(text=status, wraplength=self.value_wrap_length, justify='left')
        pill, default_accent = self.status_pills[key]
        active_color = color if color != self.text_main else default_accent
        tint = self._tint(active_color)
        pill.itemconfig('bg', fill=tint, outline=active_color)
        pill._bg = tint
        pill._border_color = active_color
        pill.inner.config(bg=tint)
        label = self.status_pill_labels[key]
        pill_text_color = '#FFFFFF' if self.dark_mode else active_color
        label.config(bg=tint, fg=pill_text_color)
        label.config(text=self._pill_word(status))
    def _pill_word(self, status):
        text = status.lower()
        if 'partial' in text:
            return 'Partial'
        if 'disabled' in text:
            return 'Disabled'
        if 'paused' in text:
            return 'Paused'
        if 'waiting' in text:
            return 'ⓘ Waiting'
        if 'critical' in text:
            return '⚠ Critical'
        if 'warning' in text or 'above' in text or 'below' in text or ('off' in text):
            return '⚠ Warning'
        return '✓ Normal'
    def change_temperature_unit(self, event=None):
        self.set_temperature_unit('F' if self.temperature_unit_var.get() == 'F' else 'C')
    def set_temperature_unit(self, unit):
        self.temperature_unit = 'F' if unit == 'F' else 'C'
        self.temperature_unit_var.set(self.temperature_unit)
        config.set_db_value('gui_temperature_unit', self.temperature_unit)
        self._last_alert_signature = None
        if self._last_update is not None:
            self._apply_updates(*self._last_update)
        controls = getattr(self, 'controls_window', None)
        if controls is not None and controls.winfo_exists():
            controls.change_temperature_unit(self.temperature_unit)
    def _format_temp_display(self, value):
        return format_reading(value, self.temperature_unit)
    def _format_plain_display(self, value):
        if value is None:
            return '--'
        text = str(value).strip()
        return text if text else '--'
    def _format_water_display(self, value):
        text = str(format_float_status(value)).lower()
        if text in {'disabled', 'partial', 'waiting'}:
            return text.upper()
        if 'overflow' in text:
            return 'Overflowing'
        if 'very low' in text:
            return 'Very Low'
        if 'normal' in text:
            return 'Normal'
        if 'low' in text:
            return 'Low'
        if 'detected' in text:
            return 'DETECTED'
        return '--'
    def _temperature_status(self, value):
        if str(value).strip().upper() == 'DISABLED':
            return 'Disabled by operator; alerts and automatic actions bypassed.'
        if str(value).strip().upper() == 'PAUSED':
            return 'Paused while a water pump is active.'
        numeric = get_sensor_numeric('temp', value)
        if numeric is None:
            return 'Waiting for the temperature sensor.'
        if numeric >= config.TEMP_OVERHEAT_LIMIT_C:
            return 'Critical: the water temperature is dangerously high.'
        if numeric >= config.TEMP_LIMIT_C:
            return 'Warning: the water is warmer than the safe setting.'
        return 'Temperature is within the safe setting.'
    def _temperature_color(self, value):
        numeric = get_sensor_numeric('temp', value)
        if numeric is None:
            return self.text_main
        if numeric >= config.TEMP_OVERHEAT_LIMIT_C:
            return self.accent_danger
        if numeric >= config.TEMP_LIMIT_C:
            return self.accent_warning
        return self.accent_green
    def _water_status(self, value):
        floats = [self._desktop_controls.get('sensors', {}).get(key, {}).get('enabled', True) for key in ('float_low', 'float_normal', 'float_upper')]
        if not all(floats):
            return 'Disabled: all float switches.' if not any(floats) else 'Partial monitoring; disabled float protections bypassed.'
        text = str(format_float_status(value)).lower()
        if 'overflow' in text:
            return 'Critical: water is overflowing.'
        if 'normal' in text:
            return 'Water level is normal.'
        if 'very low' in text:
            return 'Critical: water level is very low.'
        if 'low' in text:
            return 'Warning: water level is low. Check if the tank needs water.'
        if 'detected' in text:
            return 'Water level sensor is active.'
        return 'Waiting for the water-level sensor.'
    def _water_color(self, value):
        text = str(format_float_status(value)).lower()
        if 'overflow' in text:
            return self.accent_danger
        if 'normal' in text:
            return self.accent_green
        if 'very low' in text:
            return self.accent_danger
        if 'low' in text:
            return self.accent_warning
        if 'detected' in text:
            return self.accent_green
        return self.text_main
    def _turbidity_status(self, value):
        water = getattr(self, '_desktop_controls', {}).get('waterControl', {})
        if water.get('calibrationActive'):
            return 'Calibration active: automatic clarity correction paused.'
        if str(value).strip().upper() == 'DISABLED':
            return 'Disabled by operator; alerts and automatic actions bypassed.'
        if str(value).strip().upper() == 'PAUSED':
            return 'Paused during insertion/manual pumping; floats remain active.'
        numeric = get_sensor_numeric('turbidity', value)
        if numeric is None:
            return 'Waiting for the turbidity sensor.'
        if numeric >= config.TURBIDITY_CRITICAL_NTU:
            return 'Critical: the water is much cloudier than the safe setting.'
        if numeric >= config.TURBIDITY_LIMIT_NTU:
            return 'Warning: the water is cloudier than the safe setting.'
        return 'Water clarity is within the safe setting.'
    def _turbidity_color(self, value):
        numeric = get_sensor_numeric('turbidity', value)
        if numeric is None:
            return self.text_main
        if numeric >= config.TURBIDITY_CRITICAL_NTU:
            return self.accent_danger
        if numeric >= config.TURBIDITY_LIMIT_NTU:
            return self.accent_warning
        return self.accent_green
    def _ph_status(self, value):
        water = getattr(self, '_desktop_controls', {}).get('waterControl', {})
        if water.get('calibrationActive'):
            return 'Calibration active: automatic pH correction paused.'
        if str(value).strip().upper() == 'DISABLED':
            return 'Disabled by operator; alerts and automatic actions bypassed.'
        if str(value).strip().upper() == 'PAUSED':
            return 'Paused while a water pump is active.'
        numeric = get_sensor_numeric('ph', value)
        if numeric is None:
            return 'Waiting for the pH sensor.'
        if numeric >= config.PH_CRITICAL_HIGH_LIMIT:
            return 'Critical: pH is much too high (too alkaline).'
        if numeric <= config.PH_CRITICAL_LOW_LIMIT:
            return 'Critical: pH is much too low (too acidic).'
        if numeric >= config.PH_HIGH_LIMIT:
            return 'Warning: pH is too high (too alkaline).'
        if numeric <= config.PH_LOW_LIMIT:
            return 'Warning: pH is too low (too acidic).'
        return 'pH is within the safe range.'
    def _ph_color(self, value):
        numeric = get_sensor_numeric('ph', value)
        if numeric is None:
            return self.text_main
        if numeric >= config.PH_CRITICAL_HIGH_LIMIT or numeric <= config.PH_CRITICAL_LOW_LIMIT:
            return self.accent_danger
        if numeric >= config.PH_HIGH_LIMIT or numeric <= config.PH_LOW_LIMIT:
            return self.accent_warning
        return self.accent_green
    def _render_alerts(self, alerts):
        alert_signature = (self.dark_mode, tuple(self._desktop_controls['disabled']), tuple(((alert.get('sensor'), alert.get('type'), alert.get('severity'), alert.get('trend'), alert.get('title'), alert.get('short_message'), alert.get('message'), str(alert.get('value')), str(alert.get('limit')), round(float(alert.get('eta_seconds', 0) or 0), 1)) for alert in alerts or [])))
        if alert_signature == self._last_alert_signature:
            return
        self._last_alert_signature = alert_signature
        if not alerts:
            sensor_status = self._desktop_controls
            if sensor_status['allDisabled']:
                self.status_badge.grid_remove()
            else:
                self.status_badge.grid()
            self.status_badge_label.config(text='PARTIAL' if sensor_status['disabled'] else 'NO ALERTS', bg=self._tint(self.accent_green), fg='#FFFFFF' if self.dark_mode else self.accent_green)
            self.status_badge.itemconfig('bg', fill=self._tint(self.accent_green), outline=self.accent_green)
            self.status_badge.inner.config(bg=self._tint(self.accent_green))
            self.empty_alert_card.grid()
            for card in self.alert_cards:
                card['frame'].grid_remove()
                card['visible'] = False
            return
        ordered_alerts = self._prioritize_alerts(alerts)
        critical_count = sum((1 for alert in ordered_alerts if alert.get('severity') == 'critical'))
        prediction_count = sum((1 for alert in ordered_alerts if alert.get('severity') == 'prediction'))
        summary_color = self.accent_danger if critical_count else self.accent_prediction if prediction_count else self.accent_warning
        summary_text = f'{critical_count} CRITICAL' if critical_count else f'{prediction_count} PRED' if prediction_count else f'{len(ordered_alerts)} ACTIVE'
        tint = self._tint(summary_color)
        self.status_badge.grid()
        self.status_badge_label.config(text=summary_text, bg=tint, fg='#FFFFFF' if self.dark_mode else summary_color)
        self.status_badge.itemconfig('bg', fill=tint, outline=summary_color)
        self.status_badge.inner.config(bg=tint)
        self.empty_alert_card.grid_remove()
        for index, card in enumerate(self.alert_cards):
            if index >= len(ordered_alerts):
                card['frame'].grid_remove()
                card['visible'] = False
                continue
            alert = ordered_alerts[index]
            severity = alert.get('severity', 'warning')
            color = self._severity_color(severity)
            title = self._alert_title(alert)
            message = convert_text(self._alert_message(alert), self.temperature_unit)
            if index == config.MAX_TK_ALERTS - 1 and len(ordered_alerts) > config.MAX_TK_ALERTS:
                remaining = len(ordered_alerts) - config.MAX_TK_ALERTS + 1
                title = f'+{remaining} more notification(s)'
                message = 'Prediction alerts are shown first. Open the web dashboard for all details.'
            meta = self._alert_meta(alert)
            visible_state = (title, message, meta, severity, self.dark_mode)
            if card.get('rendered') == visible_state and card.get('visible'):
                continue
            card['rendered'] = visible_state
            card['visible'] = True
            card['frame']._left_accent = color
            card['frame']._redraw()
            alert_title_color = '#FFFFFF' if self.dark_mode else color
            alert_body_color = '#FFFFFF' if self.dark_mode else self.text_sub
            alert_meta_color = '#FFFFFF' if self.dark_mode else color if meta else self.text_sub
            card['title'].config(text=title, fg=alert_title_color)
            card['message'].config(text=message, fg=alert_body_color)
            card['meta'].config(text=meta, fg=alert_meta_color)
            badge_tint = self._tint(color)
            card['severity_badge']._bg = badge_tint
            card['severity_badge']._border_color = color
            card['severity_badge'].itemconfig('bg', fill=badge_tint, outline=color)
            card['severity_badge'].inner.config(bg=badge_tint)
            card['severity_label'].config(text=str(severity).upper(), bg=badge_tint, fg='#FFFFFF' if self.dark_mode else color)
            card['frame'].grid()
    def _severity_color(self, severity):
        if severity == 'critical':
            return self.accent_danger
        if severity == 'prediction':
            return self.accent_prediction
        if severity == 'warning':
            return self.accent_warning
        return self.accent_green
    def _prioritize_alerts(self, alerts):
        def priority(alert):
            severity = alert.get('severity', 'warning')
            alert_type = alert.get('type', '')
            sensor = str(alert.get('sensor', '')).lower()
            if severity == 'critical':
                return 0
            if 'water level' in sensor and severity == 'warning':
                return 1
            if severity == 'prediction' or alert_type == 'prediction':
                return 2
            if severity == 'warning':
                return 3
            return 4
        return sorted(alerts, key=priority)
    def _alert_title(self, alert):
        if alert.get('severity') == 'prediction' or alert.get('type') == 'prediction':
            return 'PREDICTION: ' + str(alert.get('sensor') or 'Sensor')
        return alert.get('title') or alert.get('sensor') or 'Sensor Alert'
    def _alert_message(self, alert):
        if alert.get('severity') == 'prediction' or alert.get('type') == 'prediction':
            return alert.get('short_message') or alert.get('message') or 'Prediction alert needs attention.'
        return alert.get('message') or 'Sensor value needs attention.'
    def _alert_meta(self, alert):
        if alert.get('sensor') == 'Turbidity':
            return ''
        parts = []
        value = alert.get('value')
        limit = alert.get('limit')
        unit = alert.get('unit', '')
        if unit == '°C':
            if isinstance(value, (int, float)):
                value = to_display(value, self.temperature_unit)
            if isinstance(limit, (int, float)):
                limit = to_display(limit, self.temperature_unit)
            unit = '°' + self.temperature_unit
        if isinstance(value, (int, float)):
            parts.append(f'Value: {value:.1f}{unit}' if unit in ('°C', '°F') else f'Value: {value:g}{unit}')
        if isinstance(limit, (int, float)):
            parts.append(f'Limit/target: {limit:.1f}{unit}' if unit in ('°C', '°F') else f'Limit/target: {limit:g}{unit}')
        if alert.get('trend'):
            parts.append(f"Trend: {alert.get('trend')}")
        lasts_seconds = alert.get('lasts_seconds')
        if isinstance(lasts_seconds, (int, float)):
            parts.append(f'Lasts: {format_duration(lasts_seconds)}')
        return '   •   '.join(parts)
cv2 = None
Picamera2 = None
if not config.SIMULATE_SENSORS:
    try:
        import cv2
        from picamera2 import Picamera2
    except ImportError:
        cv2 = Picamera2 = None
        print('Camera libraries unavailable. Camera streaming is disabled.')
PICAMERA_AVAILABLE = Picamera2 is not None
flask_app = Flask(__name__)
flask_app.secret_key = APP_SECRET_KEY
picam2 = None
latest_camera_frame = None
latest_camera_frame_sequence = 0
camera_frame_condition = threading.Condition(camera_lock)
camera_capture_thread = None
def _cleanup_expired_website_viewers_locked():
    now = time.time()
    expired = [viewer_id for viewer_id, last_seen in active_website_viewers.items() if now - last_seen > WEBSITE_VIEWER_TIMEOUT]
    for viewer_id in expired:
        active_website_viewers.pop(viewer_id, None)
def _website_viewer_id():
    viewer_id = session.get('website_viewer_id')
    if not viewer_id:
        viewer_id = 'web-' + uuid.uuid4().hex
        session['website_viewer_id'] = viewer_id
    return viewer_id
def _get_website_viewer_count():
    with website_viewer_lock:
        _cleanup_expired_website_viewers_locked()
        return len(active_website_viewers)
def _touch_website_viewer():
    viewer_id = _website_viewer_id()
    with website_viewer_lock:
        _cleanup_expired_website_viewers_locked()
        if viewer_id not in active_website_viewers and len(active_website_viewers) >= config.MAX_WEBSITE_VIEWERS:
            return (False, len(active_website_viewers))
        active_website_viewers[viewer_id] = time.time()
        return (True, len(active_website_viewers))
@flask_app.before_request
def enforce_total_website_viewer_limit():
    if config.shutting_down and request.method not in {'GET', 'HEAD', 'OPTIONS'}:
        return (jsonify({'ok': False, 'error': 'System is off. Restart the application to resume.'}), 503)
    if request.path.startswith('/static/'):
        return None
    allowed, viewers = _touch_website_viewer()
    if allowed:
        is_admin()
        return None
    payload = {'ok': False, 'error': 'Website viewer limit reached', 'viewers': viewers, 'max_viewers': config.MAX_WEBSITE_VIEWERS}
    if request.path.startswith('/api/'):
        return (jsonify(payload), 429)
    return (f'<h1>Viewer limit reached</h1><p>This dashboard currently allows {config.MAX_WEBSITE_VIEWERS} active viewer(s). Please try again after another viewer leaves.</p>', 503, {'Retry-After': str(WEBSITE_VIEWER_TIMEOUT)})
@flask_app.route('/api/viewers/status')
def website_viewer_status():
    viewers = _get_website_viewer_count()
    return jsonify({'ok': True, 'active_viewers': viewers, 'max_viewers': config.MAX_WEBSITE_VIEWERS})
@flask_app.route('/api/viewers/stop', methods=['POST'])
def website_viewer_stop():
    viewer_id = session.get('website_viewer_id')
    with website_viewer_lock:
        if viewer_id:
            active_website_viewers.pop(viewer_id, None)
        viewers = len(active_website_viewers)
    return jsonify({'ok': True, 'active_viewers': viewers})
@flask_app.route('/')
def index():
    return render_template('index.html', tank_timezone=get_feeding_zone().key, page='index', title='Real-Time Readout')
@flask_app.route('/camera')
def camera_page():
    return render_template('index.html', page='camera', title='Camera')
@flask_app.route('/graphs')
def graphs_page():
    return render_template('index.html', page='graphs', title='Graphs')
@flask_app.route('/feeding')
def feeding_page():
    return render_template('index.html', page='feeding', title='Feeding')
@flask_app.route('/controls')
def controls_page():
    return redirect('/water-changes')
@flask_app.route('/water-changes')
def water_changes_page():
    return render_template('index.html', page='water', title='Water Changes')
@flask_app.route('/cooling-fan')
def cooling_fan_page():
    return render_template('index.html', page='fan', title='Cooling Fan')
@flask_app.route('/sensors')
def sensors_page():
    if not config.DEVELOPER_OPTIONS:
        abort(404)
    if not is_admin():
        return redirect('/access')
    return redirect('/developer#sensor-controls')
@flask_app.route('/settings')
def settings_page():
    return render_template('index.html', page='settings', title='System settings')
@flask_app.route('/access')
def access_page():
    return render_template('index.html', page='access', title='Access')
@flask_app.context_processor
def developer_navigation():
    return {'developer_visible': bool(config.DEVELOPER_OPTIONS and is_admin())}
@flask_app.route('/developer')
def developer_page():
    if not config.DEVELOPER_OPTIONS:
        abort(404)
    if not is_admin():
        return redirect('/access')
    return render_template('index.html', page='developer', title='Developer option')
@flask_app.route('/api/developer/calibration', methods=['GET', 'PUT', 'POST'])
def developer_calibration_api():
    if not config.DEVELOPER_OPTIONS:
        abort(404)
    error = require_admin_json()
    if error:
        return error
    if request.method == 'GET':
        return jsonify(ok=True, calibration=cal_status())
    if request.headers.get('Sec-Fetch-Site') == 'cross-site':
        return (jsonify(ok=False, error='Use the AquaPi calibration page.'), 403)
    if request.headers.get('Origin') and urlsplit(request.headers['Origin']).netloc != request.host:
        return (jsonify(ok=False, error='Use the AquaPi calibration page.'), 403)
    data = request.get_json(silent=True)
    try:
        if request.method == 'POST':
            if not isinstance(data, dict) or set(data) != {'active'}:
                raise ValueError('Provide the calibration mode.')
            result = set_active(data['active'])
        else:
            result = cal_save(data)
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 400)
    except (sqlite3.Error, OSError):
        return (jsonify(ok=False, error='Calibration was not saved. Check free space and database permissions.'), 503)
    return jsonify(ok=True, calibration=result)
@flask_app.route('/api/auth/status')
def auth_status():
    return jsonify({'ok': True, 'role': 'admin' if is_admin() else 'audience', 'adminSessions': as_status(), 'developerOptions': bool(config.DEVELOPER_OPTIONS and is_admin()), 'servo': get_servo_position(), 'limits': get_public_limits(), 'waterControl': wc_get_status()})
@flask_app.route('/api/auth/login', methods=['POST'])
def auth_login():
    data = request.get_json(silent=True)
    pin = data.get('pin') if isinstance(data, dict) else None
    with lock:
        if not verify(pin):
            logout()
            return (jsonify({'ok': False, 'error': 'Invalid admin PIN'}), 401)
        if not login():
            return (jsonify(ok=False, role='audience', adminSessions=as_status(), error=f'Admin sign-in limit reached ({config.MAX_ADMIN_SESSIONS}). Sign out on another device first.'), 409)
    return jsonify(ok=True, role='admin', adminSessions=as_status())
@flask_app.route('/api/auth/logout', methods=['POST'])
def auth_logout():
    logout()
    return jsonify({'ok': True, 'role': 'audience'})
@flask_app.route('/api/limits', methods=['GET', 'PUT'])
def limits_api():
    if request.method == 'GET':
        return jsonify({'ok': True, 'limits': get_public_limits()})
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    try:
        changed = update_limits_from_payload(request.get_json(force=True))
    except ValueError as exc:
        return (jsonify({'ok': False, 'error': str(exc)}), 400)
    return jsonify({'ok': True, 'changed': changed, 'limits': get_public_limits()})
@flask_app.route('/api/fan', methods=['GET', 'POST'])
def fan_api():
    if request.method == 'GET':
        return jsonify(ok=True, fan=fan_get_status())
    error = require_admin_json()
    if error:
        return error
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or set(payload) != {'mode'}:
        return (jsonify(ok=False, error='Provide a fan mode: AUTO, ON or OFF.'), 400)
    try:
        return jsonify(ok=True, fan=set_mode(payload['mode']))
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 400)
@flask_app.route('/api/water-control', methods=['GET', 'POST'])
def water_control_api():
    if request.method == 'GET':
        return jsonify({'ok': True, 'waterControl': wc_get_status()})
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    payload = request.get_json(silent=True) or {}
    action = str(payload.get('action', '')).strip().lower()
    try:
        status = manual_action(action)
    except ValueError as exc:
        return (jsonify({'ok': False, 'error': str(exc)}), 400)
    return jsonify({'ok': True, 'waterControl': status})
@flask_app.route('/api/feeding-schedules', methods=['GET', 'POST'])
def feeding_schedules_api():
    if request.method == 'GET':
        return jsonify(feeding_schedule_response())
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    payload = request.get_json(silent=True) or {}
    try:
        schedule = config.create_feeding_schedule(payload.get('day'), payload.get('time'), payload.get('enabled', True), payload.get('cycles', 3))
    except ValueError as exc:
        return (jsonify({'ok': False, 'error': str(exc)}), 400)
    response = feeding_schedule_response()
    response['schedule'] = schedule
    return (jsonify(response), 201)
@flask_app.route('/api/feeding-schedules/<int:schedule_id>', methods=['PUT', 'DELETE'])
def feeding_schedule_item_api(schedule_id):
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    existing = config.get_feeding_schedule(schedule_id)
    if existing is None:
        return (jsonify({'ok': False, 'error': 'Feeding schedule not found'}), 404)
    if request.method == 'DELETE':
        config.delete_feeding_schedule(schedule_id)
        return jsonify(feeding_schedule_response())
    payload = request.get_json(silent=True) or {}
    try:
        schedule = config.update_feeding_schedule(schedule_id, payload.get('day', existing['day']), payload.get('time', existing['time']), payload.get('enabled', existing['enabled']), payload.get('cycles', existing['cycles']))
    except ValueError as exc:
        return (jsonify({'ok': False, 'error': str(exc)}), 400)
    response = feeding_schedule_response()
    response['schedule'] = schedule
    return jsonify(response)
@flask_app.route('/api/sensor-controls', methods=['GET', 'PUT'])
def sensor_controls():
    if request.method == 'PUT':
        if not config.DEVELOPER_OPTIONS:
            abort(404)
        error = require_admin_json()
        if error:
            return error
        data = request.get_json(silent=True)
        try:
            if not isinstance(data, dict) or set(data) != {'enabled'}:
                raise ValueError('Expected an enabled object containing sensor names and booleans.')
            status = apply(data['enabled'])
        except ValueError as exc:
            return (jsonify(ok=False, error=str(exc)), 400)
        return jsonify(ok=True, sensorControls=status)
    return jsonify(ok=True, sensorControls=sc_get_status())
@flask_app.route('/api/sensors')
def sensors():
    with sensor_lock:
        sensor_snapshot = sensor_data.copy()
        clarity = clarity_readout(sensor_snapshot.get('turbidity'))
        clarity_labels = cal_clarity_labels()
        category = category_for_label(clarity) if clarity in clarity_labels else None
        alerts = build_sensor_alerts(sensor_snapshot, sensor_history)
        controls = sc_get_status()
        water_status = wc_get_status()
    response_data = sensor_snapshot.copy()
    response_data['float_stat'] = format_float_status(response_data.get('float_stat'))
    response_data['turbidity'] = clarity
    response_data['turbidityCategory'] = category
    response_data['clarityCategory'] = category
    response_data['clarityLabels'] = clarity_labels
    response_data['turbidityCustom'] = is_custom_label(sensor_snapshot.get('turbidity'))
    response_data['alerts'] = alerts
    response_data['sensorControls'] = controls
    response_data['waterControl'] = water_status
    response_data['limits'] = get_public_limits()
    response_data['role'] = 'admin' if is_admin() else 'audience'
    response_data['adminSessions'] = as_status()
    response_data['servo'] = get_servo_position()
    response_data['websiteViewers'] = {'active': _get_website_viewer_count(), 'max': config.MAX_WEBSITE_VIEWERS}
    response_data['feeder'] = fc_get_status()
    response_data['fan'] = fan_get_status()
    age = time.time() - config.last_sensor_received_at if config.last_sensor_received_at else None
    response_data['connection'] = {'sensorAgeSeconds': age, 'stale': (age is None or age > 10) and (not response_data['sensorControls']['allDisabled']), 'input': bool(config.input_serial_ports), 'output': bool(config.output_serial_ports)}
    return jsonify(response_data)
@flask_app.route('/api/control', methods=['POST'])
def control():
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    data = request.get_json(force=True)
    command = str(data.get('command', '')).strip().lower()
    valid_commands = {'feed', 'up', 'down', 'left', 'right', 'center'}
    if command not in valid_commands:
        return (jsonify({'ok': False, 'error': 'Invalid command'}), 400)
    if command == 'feed':
        try:
            return jsonify(ok=True, feeder=request_feed(data.get('cycles', 1)), servo=get_servo_position())
        except ValueError as exc:
            return (jsonify(ok=False, error=str(exc)), 409)
    serial_message = build_camera_serial_message(command)
    sent = config.send_to_identified_output_serial_ports(serial_message)
    if not sent:
        return (jsonify(ok=False, error='MegaOutput disconnected; command not sent'), 503)
    position = update_servo_position_for_command(command)
    return jsonify({'ok': sent, 'command': command, 'serial': serial_message.strip(), 'servo': position})
def cleanup_expired_camera_viewers_locked():
    now = time.time()
    expired_viewer_ids = [viewer_id for viewer_id, last_seen in active_camera_viewers.items() if now - last_seen > CAMERA_VIEWER_TIMEOUT]
    for viewer_id in expired_viewer_ids:
        active_camera_viewers.pop(viewer_id, None)
    return expired_viewer_ids
def get_active_camera_viewer_count_locked():
    cleanup_expired_camera_viewers_locked()
    return len(active_camera_viewers)
def register_camera_viewer(viewer_id):
    if not viewer_id:
        return (False, 0)
    with camera_lock:
        viewer_count = get_active_camera_viewer_count_locked()
        if viewer_id not in active_camera_viewers and viewer_count >= config.MAX_CAMERA_VIEWERS:
            return (False, viewer_count)
        active_camera_viewers[viewer_id] = time.time()
        return (True, get_active_camera_viewer_count_locked())
def unregister_camera_viewer(viewer_id):
    with camera_lock:
        if viewer_id:
            active_camera_viewers.pop(viewer_id, None)
        return get_active_camera_viewer_count_locked()
@flask_app.route('/api/camera/viewer/start', methods=['POST'])
def camera_viewer_start():
    data = request.get_json(silent=True) or {}
    viewer_id = str(data.get('viewerId', '')).strip()
    if not viewer_id:
        return (jsonify({'ok': False, 'error': 'Missing viewerId'}), 400)
    allowed, viewers = register_camera_viewer(viewer_id)
    if not allowed:
        return (jsonify({'ok': False, 'error': 'Camera viewer limit reached', 'viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS}), 429)
    return jsonify({'ok': True, 'viewerId': viewer_id, 'viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS})
@flask_app.route('/api/camera/viewer/heartbeat', methods=['POST'])
def camera_viewer_heartbeat():
    data = request.get_json(silent=True) or {}
    viewer_id = str(data.get('viewerId', '')).strip()
    if not viewer_id:
        return (jsonify({'ok': False, 'error': 'Missing viewerId'}), 400)
    allowed, viewers = register_camera_viewer(viewer_id)
    if not allowed:
        return (jsonify({'ok': False, 'error': 'Camera viewer limit reached', 'viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS}), 429)
    return jsonify({'ok': True, 'viewerId': viewer_id, 'viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS})
@flask_app.route('/api/camera/viewer/stop', methods=['POST'])
def camera_viewer_stop():
    data = request.get_json(silent=True) or {}
    viewer_id = str(data.get('viewerId', '')).strip()
    viewers = unregister_camera_viewer(viewer_id)
    return jsonify({'ok': True, 'viewerId': viewer_id, 'viewers': viewers})
@flask_app.route('/api/camera/status')
def camera_status():
    with camera_lock:
        viewers = get_active_camera_viewer_count_locked()
        running = picam2 is not None and PICAMERA_AVAILABLE
    return jsonify({'ok': True, 'camera_running': running, 'active_viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS})
def get_camera():
    global picam2
    if config.shutting_down:
        return None
    if not PICAMERA_AVAILABLE:
        print('Camera not available: picamera2 module not installed')
        return None
    with camera_lock:
        if config.shutting_down:
            return None
        if picam2 is None:
            print('Starting Raspberry Pi camera...')
            try:
                picam2 = Picamera2()
                cam_cfg = picam2.create_video_configuration(main={'size': (CAMERA_WIDTH, CAMERA_HEIGHT), 'format': 'RGB888'}, buffer_count=2, queue=False)
                picam2.configure(cam_cfg)
                try:
                    picam2.set_controls({'AwbEnable': True, 'AeEnable': True})
                except Exception as exc:
                    print(f'Camera auto-control warning: {exc}')
                picam2.start()
                time.sleep(2)
                start_camera_capture_worker()
            except Exception as e:
                print(f'Failed to start camera: {e}')
                return None
        return picam2
def start_camera_capture_worker():
    global camera_capture_thread
    if camera_capture_thread is not None and camera_capture_thread.is_alive():
        return
    camera_capture_thread = threading.Thread(target=capture_camera_frames, daemon=True)
    camera_capture_thread.start()
def capture_camera_frames():
    global latest_camera_frame, latest_camera_frame_sequence
    while True:
        with camera_lock:
            camera = picam2
        if camera is None:
            return
        try:
            frame = camera.capture_array()
            frame = cv2.cvtColor(frame, cv2.COLOR_RGB2BGR)
            ok, buffer = cv2.imencode('.jpg', frame, [int(cv2.IMWRITE_JPEG_QUALITY), JPEG_QUALITY])
            if ok:
                with camera_frame_condition:
                    latest_camera_frame = buffer.tobytes()
                    latest_camera_frame_sequence += 1
                    camera_frame_condition.notify_all()
            time.sleep(CAMERA_FPS_DELAY)
        except Exception as exc:
            print(f'Camera capture error: {exc}')
            time.sleep(0.2)
def generate_camera_frames(viewer_id):
    if not PICAMERA_AVAILABLE:
        print('Camera stream not available: picamera2 module not installed')
        return
    last_sequence = -1
    try:
        while True:
            try:
                camera = get_camera()
                if camera is None:
                    yield b'--frame\r\nContent-Type: text/plain\r\n\r\nCamera not available\r\n'
                    time.sleep(2)
                    continue
                with camera_frame_condition:
                    if latest_camera_frame is None or latest_camera_frame_sequence == last_sequence:
                        camera_frame_condition.wait(timeout=1.0)
                    frame = latest_camera_frame
                    last_sequence = latest_camera_frame_sequence
                if frame is None:
                    continue
                yield (b'--frame\r\nContent-Type: image/jpeg\r\n\r\n' + frame + b'\r\n')
            except GeneratorExit:
                print('Camera stream client disconnected.')
                break
            except Exception as e:
                print(f'Camera stream error: {e}')
                time.sleep(1)
    finally:
        unregister_camera_viewer(viewer_id)
@flask_app.route('/camera_feed')
def camera_feed():
    if not PICAMERA_AVAILABLE:
        return ('Camera not available: picamera2 module not installed', 503)
    viewer_id = str(request.args.get('viewerId', '')).strip()
    if not viewer_id:
        viewer_id = 'stream-' + uuid.uuid4().hex
    allowed, viewers = register_camera_viewer(viewer_id)
    if not allowed:
        return (jsonify({'ok': False, 'error': 'Camera viewer limit reached', 'viewers': viewers, 'max_viewers': config.MAX_CAMERA_VIEWERS}), 429)
    response = Response(generate_camera_frames(viewer_id), mimetype='multipart/x-mixed-replace; boundary=frame')
    response.headers['Cache-Control'] = 'no-store, no-cache, must-revalidate, max-age=0'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    response.headers['X-Accel-Buffering'] = 'no'
    return response
def stop_camera_if_needed():
    global picam2, latest_camera_frame, latest_camera_frame_sequence
    if not PICAMERA_AVAILABLE or picam2 is None:
        return
    print('Stopping Raspberry Pi camera: no active camera page viewers.')
    try:
        picam2.stop()
        picam2.close()
    except Exception as e:
        print(f'Camera stop error: {e}')
    with camera_frame_condition:
        picam2 = None
        latest_camera_frame = None
        latest_camera_frame_sequence += 1
        camera_frame_condition.notify_all()
def camera_watchdog():
    while True:
        try:
            if not PICAMERA_AVAILABLE:
                time.sleep(5)
                continue
            should_stop = False
            with camera_lock:
                viewers = get_active_camera_viewer_count_locked()
                if picam2 is not None and viewers <= 0:
                    should_stop = True
            if should_stop:
                with camera_lock:
                    stop_camera_if_needed()
            time.sleep(2)
        except Exception as e:
            print(f'Camera watchdog error: {e}')
            time.sleep(2)
def run_flask():
    flask_app.run(host=config.WEB_HOST, port=config.WEB_PORT, debug=False, threaded=True, use_reloader=False)
@flask_app.route('/api/feeder', methods=['GET', 'POST'])
def feeder_api():
    if request.method == 'GET':
        return jsonify(ok=True, feeder=fc_get_status())
    admin_error = require_admin_json()
    if admin_error:
        return admin_error
    payload = request.get_json(silent=True) or {}
    try:
        action = payload.get('action')
        if action == 'feed':
            result = request_feed(payload.get('cycles', 1))
        elif action == 'stop':
            result = stop_feeder()
        elif action == 'pause':
            result = set_paused(True)
        elif action == 'resume':
            result = set_paused(False)
        else:
            raise ValueError('Choose feed, stop, pause or resume')
        return jsonify(ok=True, feeder=result)
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 409)
def require_water_schedule_admin():
    error = require_admin_json()
    if error:
        return error
    if request.headers.get('Sec-Fetch-Site') == 'cross-site' or (request.headers.get('Origin') and urlsplit(request.headers['Origin']).netloc != request.host):
        return (jsonify(ok=False, error='Use the AquaPi water schedule page.'), 403)
    return None
@flask_app.route('/api/water-schedules', methods=['GET', 'POST'])
def water_schedules_api():
    if request.method == 'GET':
        return jsonify(response())
    error = require_water_schedule_admin()
    if error:
        return error
    try:
        ws_save(request.get_json(silent=True))
        return jsonify(response())
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 400)
@flask_app.route('/api/water-schedules/<int:schedule_id>', methods=['PUT', 'DELETE'])
def water_schedule_item(schedule_id):
    error = require_water_schedule_admin()
    if error:
        return error
    if not any((s['id'] == schedule_id for s in schedules())):
        return (jsonify(ok=False, error='Water schedule not found'), 404)
    try:
        if request.method == 'DELETE':
            delete(schedule_id)
        else:
            ws_save(request.get_json(silent=True), schedule_id)
        return jsonify(response())
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 400)
@flask_app.route('/api/water-change/stop', methods=['POST'])
def stop_scheduled_water_change():
    error = require_water_schedule_admin()
    if error:
        return error
    try:
        return jsonify(stop())
    except ValueError as exc:
        return (jsonify(ok=False, error=str(exc)), 409)
PROJECT = Path(__file__).resolve().parent
SESSION_KEYS = ('DISPLAY', 'WAYLAND_DISPLAY', 'XAUTHORITY', 'XDG_RUNTIME_DIR', 'DBUS_SESSION_BUS_ADDRESS', 'XDG_SESSION_TYPE', 'XDG_CURRENT_DESKTOP')
def checked(args):
    result = subprocess.run(args, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(result.stderr.strip() or result.stdout.strip() or 'Setup was cancelled or the requested operation failed.')
    return result.stdout.strip()
def desktop_arg(path):
    value = str(path)
    if any((ord(c) < 32 for c in value)):
        raise ValueError('Use a folder name without control characters.')
    for char in ('\\', '"', '$', chr(96)):
        value = value.replace(char, '\\' + char)
    return '"' + value.replace('\\', '\\\\').replace('%', '%%') + '"'
def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        out.write(data)
    os.replace(out.name, path)
def autostart_launch():
    args = ['systemd-run', '--user', '--collect', '--unit=aquapi-desktop', '--service-type=exec', '--working-directory=' + str(PROJECT), '--property=EnvironmentFile=-/etc/default/aquapi', '--property=Restart=on-failure', '--property=RestartSec=5']
    args.extend(('--setenv=' + k + '=' + os.environ[k] for k in SESSION_KEYS if os.environ.get(k)))
    checked(args + [sys.executable, str(PROJECT / 'main.py')])
def autostart_install():
    if os.getuid() == 0 or not (PROJECT / 'main.py').is_file():
        raise ValueError('Place install_autostart.py beside your working AquaPi main.py, then run it as your usual Pi desktop user.')
    interpreter = PROJECT / '.venv/bin/python'
    if not interpreter.is_file():
        interpreter = Path(sys.executable)
    checked([interpreter, '-c', 'import tkinter, flask, werkzeug, serial; tkinter.Tk().destroy()'])
    checked(['systemctl', '--user', 'show-environment'])
    settings = Path('/etc/default/aquapi')
    if settings.exists() and (not os.access(settings, os.R_OK)):
        raise RuntimeError('Your Pi account needs read access to /etc/default/aquapi to use the existing settings.')
    desktop = Path(os.environ.get('XDG_CONFIG_HOME') or Path.home() / '.config') / 'autostart/aquapi-session.desktop'
    entry = '[Desktop Entry]\nType=Application\nName=AquaPi\nTerminal=false\nExec=' + desktop_arg(interpreter) + ' ' + desktop_arg(__file__) + ' --launch\n'
    previous = desktop.read_bytes() if desktop.exists() else None
    atomic_write(desktop, entry.encode())
    try:
        status = checked(['pkexec', '/bin/sh', '-ec', '\nexport SUDO_USER="$1" USER="$1"\n/usr/bin/raspi-config nonint do_boot_behaviour B4\ntunnel=$(systemctl show cloudflared.service -p LoadState --value)\nif [ "$tunnel" = loaded ]; then systemctl enable cloudflared.service; fi\nif systemctl is-enabled --quiet aquapi.service; then systemctl disable aquapi.service; fi\nprintf \'%s\' "$tunnel"\n', 'aquapi-setup', pwd.getpwuid(os.getuid()).pw_name])
    except Exception:
        if previous is None:
            desktop.unlink(missing_ok=True)
        else:
            atomic_write(desktop, previous)
        raise
    return 'Setup complete. Restart the Pi when the pumps and feeder are idle. AquaPi will open after desktop login. The website will run in the background.\n\n' + ('Your existing Cloudflare service is enabled for boot.' if status.endswith('loaded') else 'No installed Cloudflare Tunnel service was found. Local startup is ready.')
def local_network_urls():
    if config.WEB_HOST in {'127.0.0.1', 'localhost', '::1'}:
        return []
    try:
        if config.WEB_HOST == '0.0.0.0':
            result = subprocess.run(['hostname', '-I'], capture_output=True, text=True, timeout=2, check=True)
            addresses = result.stdout.split()
        else:
            addresses = [config.WEB_HOST]
        urls = []
        for value in addresses:
            try:
                address = ipaddress.ip_address(value)
            except ValueError:
                continue
            if address.version == 4 and (not address.is_loopback) and (not address.is_unspecified):
                url = f'http://{address}:{config.WEB_PORT}'
                if url not in urls:
                    urls.append(url)
        return urls
    except (OSError, subprocess.SubprocessError):
        return []
def main():
    parser = argparse.ArgumentParser(description='Fish monitoring local control system')
    parser.add_argument('--headless', action='store_true', help='Run without a desktop display')
    parser.add_argument('--open-browser', action='store_true', help='Open the local dashboard')
    parser.add_argument('--launch', action='store_true', help='Launch AquaPi desktop session')
    parser.add_argument('--install-autostart', action='store_true', help='Install Raspberry Pi autostart')
    args = parser.parse_args()
    if args.launch:
        autostart_launch()
        return
    if args.install_autostart:
        root = tk.Tk()
        root.withdraw()
        messagebox.showinfo('AquaPi startup', autostart_install(), parent=root)
        return
    if config.SIMULATE_SENSORS:
        config.DB_FILE = str(Path(__file__).with_name('fish_tank_preview.db'))
    config.init_database()
    config.load_persisted_settings()
    fan_init()
    fc_init()
    cal_init()
    sc_init()
    ws_init()
    stop_event = threading.Event()
    server = make_server(config.WEB_HOST, config.WEB_PORT, flask_app, threaded=True)
    root = None
    workers = []
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    communicator = get_communicator()
    try:
        if not args.headless:
            if tk is None:
                print('Tkinter unavailable; running in headless web mode.')
            else:
                root = tk.Tk()
                app = FocusedMonitorApp(root)
                communicator.app_callback = app.update_labels
        server_thread.start()
        if config.SIMULATE_SENSORS:
            print('Laptop preview: simulated sensor readings.')
            workers.append(threading.Thread(target=communicator.simulate_readings, args=(stop_event,), daemon=True))
        else:
            threading.Thread(target=camera_watchdog, daemon=True).start()
            communicator.start_reading(config.MEGA_PORT)
            for target in (feeding_schedule_worker, ws_worker):
                workers.append(threading.Thread(target=target, args=(stop_event,), daemon=True))
        for worker in workers:
            worker.start()
        url = f'http://localhost:{config.WEB_PORT}'
        print(f'Dashboard: {url} (bind address: {config.WEB_HOST})')
        for phone_url in local_network_urls():
            print(f'Phone / same Wi-Fi: {phone_url}')
        if args.open_browser:
            webbrowser.open(url)
        def close(*_):
            stop_event.set()
            if root is not None:
                root.quit()
        signal.signal(signal.SIGTERM, close)
        signal.signal(signal.SIGINT, close)
        if root is not None:
            root.protocol('WM_DELETE_WINDOW', close)
            root.mainloop()
        else:
            stop_event.wait()
    finally:
        stop_event.set()
        config.begin_shutdown()
        for worker in workers:
            if worker.is_alive():
                worker.join(timeout=3)
        try:
            stop_feeder()
        except ValueError:
            pass
        stop_for_shutdown()
        stop_all_for_shutdown()
        communicator.stop_reading()
        with config.camera_lock:
            stop_camera_if_needed()
        if server_thread.is_alive():
            server.shutdown()
        server.server_close()
        if root is not None:
            try:
                root.destroy()
            except Exception:
                pass
if __name__ == '__main__':
    main()
