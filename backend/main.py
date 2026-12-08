from __future__ import annotations

import csv
import json
import logging
import os
import pickle
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
try:
    import numpy as np
except ImportError:  # pragma: no cover - optional for lightweight Vercel build
    np = None
from fastapi import FastAPI, Query
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

try:
    import groq as groq_sdk
    from groq import Groq
except ImportError:  # pragma: no cover
    groq_sdk = None
    Groq = None

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
MODEL_DIR = BASE_DIR / "model"
ROOT_DIR = BASE_DIR.parent
DEFAULT_GROQ_MODEL = "llama-3.3-70b-versatile"
WITA = timezone(timedelta(hours=8), name="WITA")
WITA_TIMEZONE = "Asia/Makassar"
INDONESIAN_WEEKDAYS = ("Senin", "Selasa", "Rabu", "Kamis", "Jumat", "Sabtu", "Minggu")
INDONESIAN_MONTHS = (
    "Januari", "Februari", "Maret", "April", "Mei", "Juni",
    "Juli", "Agustus", "September", "Oktober", "November", "Desember",
)
logger = logging.getLogger(__name__)
_GROQ_CONNECTION_TESTED = False
_GROQ_CONNECTION_STATUS = "not_tested"

FITUR_INPUT = ["Beban_MW", "Suhu_C", "Jam", "Hari_Minggu", "Bulan", "Adalah_Libur"]
FORECAST_WINDOW_HOURS = 24
DEFAULT_FORECAST_HORIZON = 24
MAX_FORECAST_HORIZON = 168
SIM_DATA_FILE = ROOT_DIR / "neural network_load forcasting_up2d" / "data_beban_up2d.csv"
ESTIMATED_CUSTOMERS_PER_FEEDER = 1000
ESTIMATED_DURATION_MINUTES = 60
OUTAGE_DATA_FILE = DATA_DIR / "data_beban_padam_up2d.csv"
OUTAGE_EVALUATION_FILE = DATA_DIR / "outage_model_evaluation.json"

ML_FORECAST_MODEL: Any = None
ML_SCALER_BEBAN: Any = None
ML_SCALER_FITUR: Any = None
ML_READY = False
ML_LOAD_ERROR: str | None = None
OUTAGE_MODEL: Any = None
OUTAGE_SCALER_BEBAN: Any = None
OUTAGE_SCALER_FITUR: Any = None
OUTAGE_EVALUATION: dict[str, Any] = {}
OUTAGE_READY = False
OUTAGE_LOAD_ERROR: str | None = None


def get_current_wita_datetime() -> datetime:
    now_utc = datetime.now(timezone.utc)
    return now_utc.astimezone(WITA)


def _build_wita_time_context(current_time: datetime | None = None) -> str:
    now = current_time or get_current_wita_datetime()
    utc_offset = now.strftime("%z")
    utc_offset = f"{utc_offset[:3]}:{utc_offset[3:]}"
    return (
        "KONTEKS WAKTU AKTUAL DARI BACKEND:\n"
        f"Tanggal: {now.day} {INDONESIAN_MONTHS[now.month - 1]} {now.year}\n"
        f"Hari: {INDONESIAN_WEEKDAYS[now.weekday()]}\n"
        f"Jam: {now.strftime('%H:%M:%S')}\n"
        "Zona waktu: WITA\n"
        f"Timezone: {WITA_TIMEZONE}\n"
        f"UTC Offset: {utc_offset}\n"
        "Gunakan nilai backend ini sebagai satu-satunya sumber tanggal dan waktu saat ini."
    )


def _wita_datetime_result() -> dict[str, str]:
    now = get_current_wita_datetime()
    offset = now.strftime("%z")
    return {
        "date": now.strftime("%Y-%m-%d"),
        "time": now.strftime("%H:%M:%S"),
        "day": INDONESIAN_WEEKDAYS[now.weekday()],
        "timezone": WITA_TIMEZONE,
        "timezone_label": "WITA",
        "utc_offset": f"{offset[:3]}:{offset[3:]}",
        "datetime_iso": now.isoformat(timespec="seconds"),
    }


def _load_backend_environment() -> None:
    load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)


def _get_groq_api_key() -> str:
    return os.getenv("GROQ_API_KEY", "").strip()


def _get_groq_model() -> str:
    return os.getenv("GROQ_MODEL", DEFAULT_GROQ_MODEL).strip() or DEFAULT_GROQ_MODEL


def _groq_key_is_configured() -> bool:
    api_key = _get_groq_api_key()
    return bool(api_key and "tempel_api_key" not in api_key.lower())


def _record_groq_connection_status(status: str) -> None:
    global _GROQ_CONNECTION_TESTED, _GROQ_CONNECTION_STATUS
    _GROQ_CONNECTION_TESTED = True
    _GROQ_CONNECTION_STATUS = status


def _classify_groq_error(error: Exception) -> str:
    if groq_sdk is not None:
        if isinstance(error, groq_sdk.APITimeoutError):
            return "REQUEST_TIMEOUT"
        if isinstance(error, groq_sdk.AuthenticationError):
            return "AUTHENTICATION_ERROR"
        if isinstance(error, groq_sdk.NotFoundError):
            return "MODEL_NOT_FOUND"
        if isinstance(error, groq_sdk.RateLimitError):
            return "RATE_LIMIT"
        if isinstance(error, groq_sdk.APIConnectionError):
            return "CONNECTION_ERROR"

    status_code = getattr(error, "status_code", None)
    if status_code in (401, 403):
        return "AUTHENTICATION_ERROR"
    if status_code == 404:
        return "MODEL_NOT_FOUND"
    if status_code == 408 or status_code == 504:
        return "REQUEST_TIMEOUT"
    if status_code == 429:
        return "RATE_LIMIT"
    return "GROQ_API_ERROR"


_load_backend_environment()

app = FastAPI(
    title="PLN UP2D Balikpapan Integrated System",
    description="Dashboard keandalan, peramalan beban, dan AI agent untuk operasional kelistrikan.",
    version="1.0.0",
)

# Origin CORS yang diizinkan — dikonfigurasi via env CORS_ALLOW_ORIGINS (dipisah koma).
# Default menunjuk ke origin development lokal; di production frontend & API berada
# pada satu origin Vercel sehingga permintaan antar-origin tidak terjadi.
_CORS_ALLOWED_ORIGINS = [o.strip() for o in os.getenv("CORS_ALLOW_ORIGINS", "").split(",") if o.strip()]
if not _CORS_ALLOWED_ORIGINS:
    _CORS_ALLOWED_ORIGINS = ["http://localhost:5173", "http://127.0.0.1:5173"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DEFAULT_FEEDERS = [
    {"id": "KLD", "name": "Klandasan", "customers": 8200},
    {"id": "GBH", "name": "Gunung Bahagia", "customers": 7500},
    {"id": "KJG", "name": "Karang Joang", "customers": 4300},
    {"id": "MGR", "name": "Manggar", "customers": 5100},
    {"id": "DMI", "name": "Damai", "customers": 6800},
    {"id": "BTK", "name": "Batakan", "customers": 3900},
]

MONTHS = ["Jan", "Feb", "Mar", "Apr", "Mei", "Jun", "Jul", "Agu", "Sep", "Okt", "Nov", "Des"]

DEFAULT_INCIDENTS = [
    {"id": 1, "month": 0, "date": "09 Jan 2023", "feeder": "KJG", "time": "09:14", "duration": 142, "cause": "Pohon/Vegetasi", "method": "Manual"},
    {"id": 2, "month": 0, "date": "22 Jan 2023", "feeder": "KLD", "time": "13:02", "duration": 18, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 3, "month": 1, "date": "03 Feb 2023", "feeder": "MGR", "time": "16:45", "duration": 95, "cause": "Petir", "method": "Manual"},
    {"id": 4, "month": 1, "date": "19 Feb 2023", "feeder": "GBH", "time": "19:20", "duration": 165, "cause": "Peralatan", "method": "Manual"},
    {"id": 5, "month": 2, "date": "02 Mar 2023", "feeder": "KJG", "time": "11:05", "duration": 22, "cause": "Binatang", "method": "RC"},
    {"id": 6, "month": 2, "date": "15 Mar 2023", "feeder": "DMI", "time": "14:50", "duration": 110, "cause": "Pohon/Vegetasi", "method": "Manual"},
    {"id": 7, "month": 2, "date": "27 Mar 2023", "feeder": "KLD", "time": "07:40", "duration": 15, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 8, "month": 3, "date": "09 Apr 2023", "feeder": "MGR", "time": "20:10", "duration": 130, "cause": "Cuaca Ekstrem", "method": "Manual"},
    {"id": 9, "month": 3, "date": "30 Apr 2023", "feeder": "BTK", "time": "15:55", "duration": 20, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 10, "month": 4, "date": "14 Mei 2023", "feeder": "GBH", "time": "09:00", "duration": 19, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 11, "month": 4, "date": "22 Mei 2023", "feeder": "DMI", "time": "12:35", "duration": 88, "cause": "Peralatan", "method": "Manual"},
    {"id": 12, "month": 5, "date": "16 Jun 2023", "feeder": "KJG", "time": "06:50", "duration": 25, "cause": "Binatang", "method": "RC"},
    {"id": 13, "month": 5, "date": "28 Jun 2023", "feeder": "MGR", "time": "21:40", "duration": 16, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 14, "month": 6, "date": "11 Jul 2023", "feeder": "BTK", "time": "13:20", "duration": 120, "cause": "Pohon/Vegetasi", "method": "Manual"},
    {"id": 15, "month": 6, "date": "25 Jul 2023", "feeder": "GBH", "time": "10:10", "duration": 14, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 16, "month": 7, "date": "08 Agu 2023", "feeder": "DMI", "time": "18:05", "duration": 70, "cause": "Peralatan", "method": "Manual"},
    {"id": 17, "month": 7, "date": "21 Agu 2023", "feeder": "KLD", "time": "09:45", "duration": 19, "cause": "Gangguan Transien", "method": "RC"},
    {"id": 18, "month": 8, "date": "14 Sep 2023", "feeder": "KJG", "time": "11:30", "duration": 175, "cause": "Pohon/Vegetasi", "method": "Manual"},
    {"id": 19, "month": 8, "date": "29 Sep 2023", "feeder": "MGR", "time": "15:00", "duration": 21, "cause": "Binatang", "method": "RC"},
    {"id": 20, "month": 9, "date": "17 Okt 2023", "feeder": "BTK", "time": "08:55", "duration": 100, "cause": "Peralatan", "method": "Manual"},
    {"id": 21, "month": 10, "date": "09 Nov 2023", "feeder": "DMI", "time": "19:30", "duration": 155, "cause": "Petir", "method": "Manual"},
    {"id": 22, "month": 11, "date": "24 Des 2023", "feeder": "KLD", "time": "17:15", "duration": 145, "cause": "Cuaca Ekstrem", "method": "Manual"},
]

DEFAULT_FORECAST = [
    {"hour": "00:00", "beban_mw": 59.8},
    {"hour": "01:00", "beban_mw": 58.4},
    {"hour": "02:00", "beban_mw": 57.9},
    {"hour": "03:00", "beban_mw": 58.5},
    {"hour": "04:00", "beban_mw": 61.2},
    {"hour": "05:00", "beban_mw": 66.8},
    {"hour": "06:00", "beban_mw": 72.1},
    {"hour": "07:00", "beban_mw": 76.4},
    {"hour": "08:00", "beban_mw": 81.7},
    {"hour": "09:00", "beban_mw": 85.3},
    {"hour": "10:00", "beban_mw": 88.5},
    {"hour": "11:00", "beban_mw": 90.2},
    {"hour": "12:00", "beban_mw": 92.4},
    {"hour": "13:00", "beban_mw": 94.1},
    {"hour": "14:00", "beban_mw": 96.5},
    {"hour": "15:00", "beban_mw": 99.2},
    {"hour": "16:00", "beban_mw": 101.6},
    {"hour": "17:00", "beban_mw": 104.2},
    {"hour": "18:00", "beban_mw": 106.8},
    {"hour": "19:00", "beban_mw": 108.4},
    {"hour": "20:00", "beban_mw": 105.9},
    {"hour": "21:00", "beban_mw": 101.1},
    {"hour": "22:00", "beban_mw": 87.7},
    {"hour": "23:00", "beban_mw": 75.6},
]

FEEDERS: list[dict[str, Any]] = []
INCIDENTS: list[dict[str, Any]] = []
FORECAST_POINTS: list[dict[str, Any]] = []
TOTAL_CUSTOMERS = 0
FEEDER_MAP: dict[str, dict[str, Any]] = {}
DATA_SOURCE: dict[str, Any] = {}
RELIABILITY_ESTIMATED = False
MONTH_NAME_TO_INDEX = {
    "jan": 0,
    "januari": 0,
    "feb": 1,
    "februari": 1,
    "mar": 2,
    "maret": 2,
    "apr": 3,
    "april": 3,
    "mei": 4,
    "jun": 5,
    "juni": 5,
    "jul": 6,
    "juli": 6,
    "agu": 7,
    "agustus": 7,
    "sep": 8,
    "september": 8,
    "okt": 9,
    "oktober": 9,
    "nov": 10,
    "november": 10,
    "des": 11,
    "desember": 11,
}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _is_nan(value: Any) -> bool:
    if value is None:
        return True
    try:
        return bool(float(value) != float(value))
    except (TypeError, ValueError):
        return False


def _safe_int(value: Any, default: int) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


def _parse_waktu(raw: str) -> datetime | None:
    value = (raw or "").strip()
    if not value:
        return None

    try:
        return datetime.fromisoformat(value)
    except ValueError:
        pass

    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            return datetime.strptime(value, fmt)
        except ValueError:
            continue
    return None


def _load_historical_rows() -> tuple[list[dict[str, Any]], str | None, str | None]:
    candidate_files = [DATA_DIR / "data_beban_up2d.csv", SIM_DATA_FILE]

    for file_path in candidate_files:
        if not file_path.exists():
            continue

        try:
            rows: list[dict[str, Any]] = []
            with file_path.open("r", encoding="utf-8-sig", newline="") as f:
                reader = csv.DictReader(f)
                for row in reader:
                    waktu = _parse_waktu(row.get("Waktu") or "")
                    if waktu is None:
                        continue

                    beban_mw = _safe_float(row.get("Beban_MW"), float("nan"))
                    suhu_c = _safe_float(row.get("Suhu_C"), float("nan"))
                    if _is_nan(beban_mw) or _is_nan(suhu_c):
                        continue

                    jam = _safe_int(row.get("Jam"), waktu.hour)
                    hari = _safe_int(row.get("Hari_Minggu"), waktu.weekday())
                    bulan = _safe_int(row.get("Bulan"), waktu.month)
                    libur = _safe_int(row.get("Adalah_Libur"), 1 if hari >= 5 else 0)

                    rows.append(
                        {
                            "Waktu": waktu,
                            "Beban_MW": beban_mw,
                            "Suhu_C": suhu_c,
                            "Jam": jam,
                            "Hari_Minggu": hari,
                            "Bulan": bulan,
                            "Adalah_Libur": libur,
                        }
                    )

            rows.sort(key=lambda r: r["Waktu"])
            if len(rows) >= FORECAST_WINDOW_HOURS:
                return rows, str(file_path), None
            return [], str(file_path), f"data historis kurang dari {FORECAST_WINDOW_HOURS} baris"
        except Exception as exc:
            return [], str(file_path), str(exc)

    return [], None, "file data historis tidak ditemukan"


def _estimate_future_temperature(history_rows: list[dict[str, Any]], target_time: datetime) -> float:
    same_hour_same_month = [
        row["Suhu_C"]
        for row in history_rows
        if row["Jam"] == target_time.hour and row["Bulan"] == target_time.month
    ]
    if same_hour_same_month:
        return float(sum(same_hour_same_month) / len(same_hour_same_month))

    same_hour = [row["Suhu_C"] for row in history_rows if row["Jam"] == target_time.hour]
    if same_hour:
        return float(sum(same_hour) / len(same_hour))

    return float(history_rows[-1]["Suhu_C"])


def _expand_csv_forecast(horizon: int) -> list[dict[str, Any]]:
    prediksi: list[dict[str, Any]] = []
    base = FORECAST_POINTS or [*DEFAULT_FORECAST]
    start_time = get_current_wita_datetime().replace(minute=0, second=0, microsecond=0)

    for step in range(horizon):
        point = base[step % len(base)]
        ts = start_time + timedelta(hours=step + 1)
        prediksi.append({"hour": ts.strftime("%H:%M"), "beban_mw": round(float(point["beban_mw"]), 2)})
    return prediksi


def load_forecast_model_artifacts() -> None:
    global ML_FORECAST_MODEL, ML_SCALER_BEBAN, ML_SCALER_FITUR, ML_READY, ML_LOAD_ERROR

    model_file = MODEL_DIR / "model_setting_1.pkl"
    scaler_beban_file = MODEL_DIR / "scaler_beban.pkl"
    scaler_fitur_file = MODEL_DIR / "scaler_fitur.pkl"

    try:
        with model_file.open("rb") as f:
            ML_FORECAST_MODEL = pickle.load(f)
        with scaler_beban_file.open("rb") as f:
            ML_SCALER_BEBAN = pickle.load(f)
        with scaler_fitur_file.open("rb") as f:
            ML_SCALER_FITUR = pickle.load(f)

        ML_READY = True
        ML_LOAD_ERROR = None
    except Exception as exc:
        ML_FORECAST_MODEL = None
        ML_SCALER_BEBAN = None
        ML_SCALER_FITUR = None
        ML_READY = False
        ML_LOAD_ERROR = str(exc)


def load_outage_model_artifacts() -> None:
    global OUTAGE_MODEL, OUTAGE_SCALER_BEBAN, OUTAGE_SCALER_FITUR
    global OUTAGE_EVALUATION, OUTAGE_READY, OUTAGE_LOAD_ERROR

    OUTAGE_MODEL = None
    OUTAGE_SCALER_BEBAN = None
    OUTAGE_SCALER_FITUR = None
    OUTAGE_READY = False
    OUTAGE_LOAD_ERROR = None

    loaded_evaluation: dict[str, Any] = {}
    if OUTAGE_EVALUATION_FILE.exists():
        try:
            with OUTAGE_EVALUATION_FILE.open("r", encoding="utf-8") as handle:
                loaded_evaluation = json.load(handle)
        except Exception:
            loaded_evaluation = {}

    OUTAGE_EVALUATION = loaded_evaluation

    try:
        with (MODEL_DIR / "outage_model_setting_1.pkl").open("rb") as handle:
            OUTAGE_MODEL = pickle.load(handle)
        with (MODEL_DIR / "outage_scaler_beban.pkl").open("rb") as handle:
            OUTAGE_SCALER_BEBAN = pickle.load(handle)
        with (MODEL_DIR / "outage_scaler_fitur.pkl").open("rb") as handle:
            OUTAGE_SCALER_FITUR = pickle.load(handle)
        OUTAGE_READY = bool(OUTAGE_EVALUATION)
        OUTAGE_LOAD_ERROR = None
    except Exception as exc:
        OUTAGE_MODEL = None
        OUTAGE_SCALER_BEBAN = None
        OUTAGE_SCALER_FITUR = None
        OUTAGE_READY = bool(OUTAGE_EVALUATION)
        OUTAGE_LOAD_ERROR = str(exc)


def _compute_forecast_with_mlp(horizon: int) -> tuple[list[dict[str, Any]] | None, str | None, str | None]:
    if not ML_READY or ML_FORECAST_MODEL is None or ML_SCALER_BEBAN is None or ML_SCALER_FITUR is None:
        return None, None, "artefak model belum siap"
    if np is None:
        return None, None, "numpy tidak tersedia untuk inferensi model"

    history_rows, source_file, history_error = _load_historical_rows()
    if history_error:
        return None, source_file, history_error

    window_rows = history_rows[-FORECAST_WINDOW_HOURS:]
    window_norm: list[list[float]] = []

    for row in window_rows:
        raw_features = [[row[feature] for feature in FITUR_INPUT]]
        scaled_features = ML_SCALER_FITUR.transform(raw_features)[0]
        window_norm.append(scaled_features.tolist())

    prediksi: list[dict[str, Any]] = []
    current_time = window_rows[-1]["Waktu"]

    for _ in range(horizon):
        model_input = np.array(window_norm, dtype=float).flatten().reshape(1, -1)
        pred_norm = float(ML_FORECAST_MODEL.predict(model_input)[0])
        pred_mw = float(ML_SCALER_BEBAN.inverse_transform(np.array([[pred_norm]], dtype=float))[0][0])
        pred_mw = round(pred_mw, 2)

        next_time = current_time + timedelta(hours=1)
        next_row = {
            "Waktu": next_time,
            "Beban_MW": pred_mw,
            "Suhu_C": _estimate_future_temperature(history_rows, next_time),
            "Jam": next_time.hour,
            "Hari_Minggu": next_time.weekday(),
            "Bulan": next_time.month,
            "Adalah_Libur": 1 if next_time.weekday() >= 5 else 0,
        }

        next_features = [[next_row[feature] for feature in FITUR_INPUT]]
        next_norm = ML_SCALER_FITUR.transform(next_features)[0].tolist()

        window_norm = window_norm[1:] + [next_norm]
        history_rows.append(next_row)
        current_time = next_time

        prediksi.append({"hour": next_time.strftime("%H:%M"), "beban_mw": pred_mw})

    return prediksi, source_file, None


def _normalize_method(raw: str) -> str:
    val = (raw or "").strip().lower()
    if val in {"rc", "remote", "remote control", "scada"}:
        return "RC"
    return "Manual"


def _load_feeders_csv(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"id", "name", "customers"}
        if not reader.fieldnames or not required.issubset({h.strip() for h in reader.fieldnames}):
            raise ValueError("feeder_master.csv harus punya kolom: id,name,customers")
        for idx, row in enumerate(reader, start=1):
            feeder_id = (row.get("id") or "").strip().upper()
            feeder_name = (row.get("name") or "").strip()
            customers_raw = (row.get("customers") or "").strip()
            if not feeder_id or not feeder_name or not customers_raw:
                raise ValueError(f"baris {idx} feeder_master.csv tidak lengkap")
            customers = int(float(customers_raw))
            rows.append({"id": feeder_id, "name": feeder_name, "customers": customers})
    if not rows:
        raise ValueError("feeder_master.csv kosong")
    return rows


def _load_incidents_csv(path: Path, feeder_ids: set[str]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"date", "time", "feeder", "duration", "cause", "method"}
        if not reader.fieldnames or not required.issubset({h.strip() for h in reader.fieldnames}):
            raise ValueError("incidents.csv harus punya kolom: date,time,feeder,duration,cause,method (opsional: id,month)")
        for idx, row in enumerate(reader, start=1):
            feeder = (row.get("feeder") or "").strip().upper()
            if feeder not in feeder_ids:
                raise ValueError(f"baris {idx} incidents.csv memakai feeder '{feeder}' yang tidak ada di feeder_master.csv")

            month_raw = (row.get("month") or "").strip()
            if month_raw:
                month = int(month_raw)
                if 1 <= month <= 12:
                    month -= 1
                if not (0 <= month <= 11):
                    raise ValueError(f"baris {idx} incidents.csv memiliki month di luar rentang 0-11 atau 1-12")
            else:
                month = 0

            duration = int(float((row.get("duration") or "0").strip()))
            rows.append(
                {
                    "id": int(float((row.get("id") or str(idx)).strip())),
                    "month": month,
                    "date": (row.get("date") or "").strip(),
                    "feeder": feeder,
                    "time": (row.get("time") or "").strip(),
                    "duration": duration,
                    "cause": (row.get("cause") or "Tidak Diketahui").strip(),
                    "method": _normalize_method((row.get("method") or "").strip()),
                    "event_count": _safe_int(row.get("event_count"), 1),
                    "affected_customers": _safe_int(
                        row.get("affected_customers"), 0
                    ) or None,
                    "category": (row.get("category") or "").strip(),
                }
            )
    if not rows:
        raise ValueError("incidents.csv kosong")
    return rows


def _load_forecast_csv(path: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        required = {"hour", "beban_mw"}
        if not reader.fieldnames or not required.issubset({h.strip() for h in reader.fieldnames}):
            raise ValueError("forecast_hourly.csv harus punya kolom: hour,beban_mw")
        for idx, row in enumerate(reader, start=1):
            hour = (row.get("hour") or "").strip()
            beban_mw = float((row.get("beban_mw") or "0").strip())
            if not hour:
                raise ValueError(f"baris {idx} forecast_hourly.csv tidak punya hour")
            rows.append({"hour": hour, "beban_mw": round(beban_mw, 2)})
    if not rows:
        raise ValueError("forecast_hourly.csv kosong")
    return rows


def _extend_estimated_reliability_months(events: list[dict[str, Any]], feeders: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if not events:
        return events

    actual_months = sorted(
        {int(event["month"]) for event in events if isinstance(event.get("month"), int)}
    )
    if len(actual_months) >= 6:
        return events

    seasonality = [0.72, 0.78, 0.86, 0.90, 0.94, 0.97, 1.02, 1.08, 1.12, 1.00]
    base_month = max(actual_months) if actual_months else 9
    feeder_base_counts: dict[str, int] = {feeder["id"]: 0 for feeder in feeders}
    for event in events:
        if int(event.get("month", base_month)) != base_month:
            continue
        feeder_id = (event.get("feeder") or "").strip().upper()
        if feeder_id not in feeder_base_counts:
            feeder_base_counts[feeder_id] = 0
        feeder_base_counts[feeder_id] += max(1, int(event.get("event_count", 1)))

    synthetic: list[dict[str, Any]] = []
    event_id = max((int(event.get("id", 0)) for event in events), default=0) + 1
    for month_idx, multiplier in enumerate(seasonality):
        month_label = MONTHS[month_idx]
        for feeder in feeders:
            base_count = feeder_base_counts.get(feeder["id"], 1)
            count = max(1, int(round(base_count * multiplier * (0.85 + (feeder["customers"] / 10000) * 0.12))))
            synthetic.append(
                {
                    "id": event_id,
                    "month": month_idx,
                    "date": f"{month_idx + 1} {month_label}",
                    "time": "",
                    "feeder": feeder["id"],
                    "duration": ESTIMATED_DURATION_MINUTES,
                    "cause": "Daya sumber kurang akibat gangguan pembangkit",
                    "method": "Estimasi",
                    "event_count": count,
                    "affected_customers": max(1, int(round(feeder["customers"] * (0.60 + multiplier * 0.35)))),
                    "category": "ESTIMASI",
                    "duration_estimated": True,
                }
            )
            event_id += 1
    return events + synthetic


def initialize_data_sources() -> None:
    global FEEDERS, INCIDENTS, FORECAST_POINTS, FEEDER_MAP, TOTAL_CUSTOMERS, DATA_SOURCE
    global RELIABILITY_ESTIMATED

    sources = {"feeder": "default", "incident": "default", "forecast": "default"}
    errors: list[str] = []

    estimated_feeder_file = DATA_DIR / "saidi_saifi_feeder_master.csv"
    estimated_incident_file = DATA_DIR / "saidi_saifi_incidents.csv"
    RELIABILITY_ESTIMATED = estimated_feeder_file.exists() and estimated_incident_file.exists()
    feeder_file = estimated_feeder_file if RELIABILITY_ESTIMATED else DATA_DIR / "feeder_master.csv"
    incident_file = estimated_incident_file if RELIABILITY_ESTIMATED else DATA_DIR / "incidents.csv"
    forecast_file = DATA_DIR / "forecast_hourly.csv"

    try:
        if feeder_file.exists():
            FEEDERS = _load_feeders_csv(feeder_file)
            sources["feeder"] = str(feeder_file)
        else:
            FEEDERS = [*DEFAULT_FEEDERS]
    except Exception as exc:
        FEEDERS = [*DEFAULT_FEEDERS]
        errors.append(f"gagal memuat feeder_master.csv: {exc}")

    FEEDER_MAP = {feeder["id"]: feeder for feeder in FEEDERS}
    TOTAL_CUSTOMERS = sum(feeder["customers"] for feeder in FEEDERS)

    try:
        if incident_file.exists():
            INCIDENTS = _load_incidents_csv(incident_file, set(FEEDER_MAP.keys()))
            sources["incident"] = str(incident_file)
            if RELIABILITY_ESTIMATED:
                INCIDENTS = _extend_estimated_reliability_months(INCIDENTS, FEEDERS)
        else:
            INCIDENTS = [*DEFAULT_INCIDENTS]
    except Exception as exc:
        INCIDENTS = [*DEFAULT_INCIDENTS]
        errors.append(f"gagal memuat incidents.csv: {exc}")

    try:
        if forecast_file.exists():
            FORECAST_POINTS = _load_forecast_csv(forecast_file)
            sources["forecast"] = str(forecast_file)
        else:
            FORECAST_POINTS = [*DEFAULT_FORECAST]
    except Exception as exc:
        FORECAST_POINTS = [*DEFAULT_FORECAST]
        errors.append(f"gagal memuat forecast_hourly.csv: {exc}")

    DATA_SOURCE = {
        "sources": sources,
        "errors": errors,
        "reliability_estimated": RELIABILITY_ESTIMATED,
        "counts": {
            "feeder": len(FEEDERS),
            "incident": len(INCIDENTS),
            "forecast_points": len(FORECAST_POINTS),
        },
    }


initialize_data_sources()
load_forecast_model_artifacts()
load_outage_model_artifacts()


class AgentRequest(BaseModel):
    message: str


class AgentResponse(BaseModel):
    answer: str
    source: str
    tool_traces: list[dict[str, Any]] = Field(default_factory=list)


def compute_keandalan():
    sum_rn = sum(
        event["duration"] * (event.get("affected_customers") or FEEDER_MAP[event["feeder"]]["customers"])
        for event in INCIDENTS
    )
    interruption_customers = sum(
        event.get("affected_customers") or FEEDER_MAP[event["feeder"]]["customers"]
        for event in INCIDENTS
    )
    saidi_min = sum_rn / TOTAL_CUSTOMERS if TOTAL_CUSTOMERS else 0
    saidi_h = saidi_min / 60
    saifi = interruption_customers / TOTAL_CUSTOMERS if TOTAL_CUSTOMERS else 0
    caidi_min = saidi_min / saifi if saifi else 0
    caidi_h = caidi_min / 60

    per_feeder = []
    for feeder in FEEDERS:
        events = [event for event in INCIDENTS if event["feeder"] == feeder["id"]]
        total_duration = sum(event["duration"] * event.get("event_count", 1) for event in events)
        feeder_interruptions = sum(
            event.get("affected_customers") or feeder["customers"] for event in events
        )
        feeder_customer_count = feeder["customers"]
        feeder_saidi_h = (
            sum(
                event["duration"] * (event.get("affected_customers") or feeder_customer_count)
                for event in events
            ) / (feeder_customer_count * 60)
            if feeder_customer_count
            else 0
        )
        feeder_saifi = feeder_interruptions / feeder_customer_count if feeder_customer_count else 0
        per_feeder.append(
            {
                "id": feeder["id"],
                "name": feeder["name"],
                "customers": feeder["customers"],
                "count": sum(event.get("event_count", 1) for event in events),
                "sumR": total_duration,
                "saidiH": feeder_saidi_h,
                "saifi": feeder_saifi,
                "caidiH": (feeder_saidi_h / feeder_saifi) if feeder_saifi else 0,
            }
        )
    per_feeder.sort(key=lambda item: item["count"], reverse=True)

    monthly = []
    for i, month_name in enumerate(MONTHS):
        events = [event for event in INCIDENTS if event["month"] == i]
        m_rn = sum(
            event["duration"] * (event.get("affected_customers") or FEEDER_MAP[event["feeder"]]["customers"])
            for event in events
        )
        m_n = sum(
            event.get("affected_customers") or FEEDER_MAP[event["feeder"]]["customers"]
            for event in events
        )
        monthly.append(
            {
                "bulan": month_name,
                "saidi": round((m_rn / TOTAL_CUSTOMERS / 60), 4) if TOTAL_CUSTOMERS else 0,
                "saifi": round((m_n / TOTAL_CUSTOMERS), 4) if TOTAL_CUSTOMERS else 0,
                "kejadian": sum(event.get("event_count", 1) for event in events),
            }
        )

    result = {
        "summary": {
            "saidiMin": round(saidi_min, 2),
            "saidiH": round(saidi_h, 2),
            "saifi": round(saifi, 3),
            "caidiMin": round(caidi_min, 2),
            "caidiH": round(caidi_h, 2),
            "totalCustomers": TOTAL_CUSTOMERS,
        },
        "perFeeder": per_feeder,
        "monthly": monthly,
        "standards": {
            "SPLN": {"saidi": 21, "saifi": 3.2},
            "IEEE": {"saidi": 2.3, "saifi": 1.45, "caidi": 1.47},
        },
    }
    if RELIABILITY_ESTIMATED:
        result["dataQuality"] = {
            "isEstimate": True,
            "period": "Januari-Oktober 2026 (estimasi musiman dari pola Oktober 2026)",
            "source": "Data mentah untuk Load Forecasting dan SAIDI SAIFI CAIDI.csv",
            "assumptions": [
                f"Jumlah pelanggan diperkirakan {ESTIMATED_CUSTOMERS_PER_FEEDER} per feeder karena master pelanggan tidak tersedia.",
                f"Durasi padam diperkirakan {ESTIMATED_DURATION_MINUTES} menit per interupsi.",
                "Pola bulanan dibangun dengan faktor musiman yang menjaga nilai tetap dekat dengan data raw Oktober 2026.",
                "Baris umum diperlakukan sebagai gangguan feeder yang berdampak ke seluruh pelanggan feeder.",
                "Setiap hitungan pada data captive diperlakukan sebagai satu interupsi pelanggan.",
                "Data mencakup periode Januari-Oktober 2026 dan masih bersifat estimasi sebelum data aktual lengkap tersedia.",
            ],
        }
    return result


@app.on_event("startup")
def startup_load_models() -> None:
    load_forecast_model_artifacts()
    load_outage_model_artifacts()


def compute_forecast(horizon: int = DEFAULT_FORECAST_HORIZON):
    horizon = max(1, min(int(horizon), MAX_FORECAST_HORIZON))

    prediksi, history_source, ml_error = _compute_forecast_with_mlp(horizon)
    using_mlp = prediksi is not None
    if not using_mlp:
        prediksi = _expand_csv_forecast(horizon)

    peak_point = max(prediksi, key=lambda p: p["beban_mw"])
    off_peak_point = min(prediksi, key=lambda p: p["beban_mw"])
    avg_mw = sum(p["beban_mw"] for p in prediksi) / len(prediksi)

    peak_mw = round(peak_point["beban_mw"], 1)
    if peak_mw > 105:
        status = "AWAS"
    elif peak_mw >= 95:
        status = "SIAGA"
    else:
        status = "NORMAL"

    return {
        "prediksi": prediksi,
        "confidence_note": (
            "Model dasar (Setting 1 MLPRegressor) memiliki MAPE 1.89% untuk prediksi 1 langkah. "
            "Untuk horizon lebih panjang, rollout autoregresif dapat mengakumulasi error sehingga akurasi cenderung menurun."
        ),
        "summary": {
            "peak_mw": peak_mw,
            "peak_hour": peak_point["hour"],
            "off_peak_mw": round(off_peak_point["beban_mw"], 1),
            "off_peak_hour": off_peak_point["hour"],
            "average_mw": round(avg_mw, 1),
            "status": status,
            "horizon": horizon,
            "model": "MLPRegressor (model_setting_1.pkl)" if using_mlp else "CSV Fallback",
            "source": history_source if using_mlp and history_source else DATA_SOURCE["sources"]["forecast"],
            "fallback_reason": ml_error if not using_mlp else None,
            "ml_ready": ML_READY,
            "ml_load_error": ML_LOAD_ERROR,
        },
    }


def _load_outage_history() -> list[dict[str, Any]]:
    if not OUTAGE_DATA_FILE.exists():
        return []
    rows: list[dict[str, Any]] = []
    with OUTAGE_DATA_FILE.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for row in reader:
            waktu = _parse_waktu(row.get("Waktu") or "")
            if waktu is None:
                continue
            rows.append(
                {
                    "Waktu": waktu,
                    "Beban_MW": _safe_float(row.get("Beban_MW"), 0.0),
                    "Suhu_C": _safe_float(row.get("Suhu_C"), 29.0),
                    "Jam": _safe_int(row.get("Jam"), waktu.hour),
                    "Hari_Minggu": _safe_int(row.get("Hari_Minggu"), waktu.weekday()),
                    "Bulan": _safe_int(row.get("Bulan"), waktu.month),
                    "Adalah_Libur": _safe_int(row.get("Adalah_Libur"), int(waktu.weekday() >= 5)),
                }
            )
    rows.sort(key=lambda row: row["Waktu"])
    return rows


def _build_outage_fallback_forecast(history: list[dict[str, Any]], horizon: int) -> list[dict[str, Any]]:
    if not history:
        return []

    latest = history[-24:]
    hourly_profile: dict[int, float] = {}
    for row in history:
        hour = row["Jam"]
        hourly_profile.setdefault(hour, [])
        hourly_profile[hour].append(row["Beban_MW"])

    hour_mean = {hour: sum(values) / len(values) for hour, values in hourly_profile.items()}
    recent = [row["Beban_MW"] for row in latest]
    base = sum(recent) / len(recent)
    delta = (recent[-1] - recent[0]) / max(len(recent) - 1, 1)
    predictions: list[dict[str, Any]] = []
    last_time = latest[-1]["Waktu"]

    for step in range(1, horizon + 1):
        target_hour = (last_time + timedelta(hours=step)).hour
        profile_value = hour_mean.get(target_hour, base)
        projected = max(0.0, profile_value + delta * step * 0.7)
        projected = round(projected, 4)
        next_time = last_time + timedelta(hours=step)
        predictions.append({"hour": next_time.strftime("%H:%M"), "beban_mw": projected})

    return predictions


def compute_outage_forecast(horizon: int = DEFAULT_FORECAST_HORIZON) -> dict[str, Any]:
    horizon = max(1, min(int(horizon), MAX_FORECAST_HORIZON))
    history = _load_outage_history()
    if len(history) < FORECAST_WINDOW_HOURS:
        return {
            "prediksi": [],
            "summary": {
                "model": "Outage model unavailable",
                "horizon": horizon,
                "ready": False,
                "error": "data beban padam kurang dari 24 jam",
            },
        }

    if OUTAGE_MODEL is not None and OUTAGE_SCALER_BEBAN is not None and OUTAGE_SCALER_FITUR is not None and np is not None:
        window = history[-FORECAST_WINDOW_HOURS:]
        normalized_window = [
            OUTAGE_SCALER_FITUR.transform([[row[feature] for feature in FITUR_INPUT]])[0].tolist()
            for row in window
        ]
        temperatures = {hour: [] for hour in range(24)}
        for row in history:
            temperatures[row["Jam"]].append(row["Suhu_C"])

        predictions: list[dict[str, Any]] = []
        current_time = window[-1]["Waktu"]
        for _ in range(horizon):
            prediction_norm = float(OUTAGE_MODEL.predict(np.array(normalized_window).flatten().reshape(1, -1))[0])
            prediction_mw = max(
                0.0,
                float(OUTAGE_SCALER_BEBAN.inverse_transform([[prediction_norm]])[0][0]),
            )
            next_time = current_time + timedelta(hours=1)
            hour_temperatures = temperatures.get(next_time.hour, [29.0])
            next_row = {
                "Waktu": next_time,
                "Beban_MW": round(prediction_mw, 4),
                "Suhu_C": float(sum(hour_temperatures) / len(hour_temperatures)),
                "Jam": next_time.hour,
                "Hari_Minggu": next_time.weekday(),
                "Bulan": next_time.month,
                "Adalah_Libur": int(next_time.weekday() >= 5),
            }
            next_features = OUTAGE_SCALER_FITUR.transform(
                [[next_row[feature] for feature in FITUR_INPUT]]
            )[0].tolist()
            normalized_window = normalized_window[1:] + [next_features]
            current_time = next_time
            predictions.append(
                {"hour": next_time.strftime("%H:%M"), "beban_mw": round(prediction_mw, 4)}
            )
        peak = max(predictions, key=lambda point: point["beban_mw"])
        return {
            "prediksi": predictions,
            "summary": {
                "peak_mw": round(peak["beban_mw"], 4),
                "peak_hour": peak["hour"],
                "average_mw": round(sum(point["beban_mw"] for point in predictions) / len(predictions), 4),
                "horizon": horizon,
                "model": "MLPRegressor Outage Setting 1",
                "ready": True,
                "source": str(OUTAGE_DATA_FILE),
            },
        }

    predictions = _build_outage_fallback_forecast(history, horizon)
    peak = max(predictions, key=lambda point: point["beban_mw"]) if predictions else {"hour": "-", "beban_mw": 0.0}
    return {
        "prediksi": predictions,
        "summary": {
            "peak_mw": round(peak["beban_mw"], 4),
            "peak_hour": peak["hour"],
            "average_mw": round(sum(point["beban_mw"] for point in predictions) / len(predictions), 4) if predictions else 0.0,
            "horizon": horizon,
            "model": "Fallback processed-data profile",
            "ready": bool(OUTAGE_EVALUATION),
            "source": str(OUTAGE_DATA_FILE),
            "fallback": True,
            "error": OUTAGE_LOAD_ERROR,
        },
    }


def compute_detail_penyulang(feeder_id: str) -> dict[str, Any]:
    feeder_key = (feeder_id or "").strip().upper()
    if feeder_key not in FEEDER_MAP:
        return {
            "error": f"feeder_id '{feeder_id}' tidak dikenal",
            "valid_feeders": sorted(FEEDER_MAP.keys()),
        }

    feeder = FEEDER_MAP[feeder_key]
    events = [event for event in INCIDENTS if event["feeder"] == feeder_key]
    total_duration = sum(event["duration"] * event.get("event_count", 1) for event in events)
    count = sum(event.get("event_count", 1) for event in events)
    customers = feeder["customers"]

    sum_rn = sum(
        event["duration"] * (event.get("affected_customers") or customers)
        for event in events
    )
    saidi_min = sum_rn / customers if customers else 0
    saidi_h = saidi_min / 60
    saifi = (
        sum(event.get("affected_customers") or customers for event in events) / customers
        if customers
        else 0
    )
    caidi_min = saidi_min / saifi if saifi else 0
    caidi_h = caidi_min / 60

    return {
        "feeder": {
            "id": feeder["id"],
            "name": feeder["name"],
            "customers": customers,
        },
        "metrics": {
            "kejadian": count,
            "sum_duration_min": total_duration,
            "saidi_min": round(saidi_min, 2),
            "saidi_h": round(saidi_h, 2),
            "saifi": round(saifi, 3),
            "caidi_min": round(caidi_min, 2),
            "caidi_h": round(caidi_h, 2),
        },
        "events": events,
    }


def _normalize_month_to_index(bulan: Any) -> int | None:
    if bulan is None:
        return None

    if isinstance(bulan, int):
        return bulan - 1 if 1 <= bulan <= 12 else (bulan if 0 <= bulan <= 11 else None)

    if isinstance(bulan, float):
        n = int(bulan)
        return n - 1 if 1 <= n <= 12 else (n if 0 <= n <= 11 else None)

    text = str(bulan).strip().lower()
    if not text:
        return None
    if text.isdigit():
        n = int(text)
        return n - 1 if 1 <= n <= 12 else (n if 0 <= n <= 11 else None)
    return MONTH_NAME_TO_INDEX.get(text)


def compute_riwayat_gangguan(feeder_id: str | None = None, bulan: Any = None) -> dict[str, Any]:
    feeder_key = (feeder_id or "").strip().upper()
    month_index = _normalize_month_to_index(bulan)

    if feeder_key and feeder_key not in FEEDER_MAP:
        return {
            "error": f"feeder_id '{feeder_id}' tidak dikenal",
            "valid_feeders": sorted(FEEDER_MAP.keys()),
        }

    if bulan is not None and month_index is None:
        return {
            "error": f"bulan '{bulan}' tidak valid",
            "valid_bulan": "pakai 1-12 atau nama bulan Indonesia (contoh: Maret)",
        }

    filtered = INCIDENTS
    if feeder_key:
        filtered = [event for event in filtered if event["feeder"] == feeder_key]
    if month_index is not None:
        filtered = [event for event in filtered if event["month"] == month_index]

    return {
        "filter": {
            "feeder_id": feeder_key or None,
            "bulan": month_index + 1 if month_index is not None else None,
            "bulan_label": MONTHS[month_index] if month_index is not None else None,
        },
        "count": sum(event.get("event_count", 1) for event in filtered),
        "events": filtered,
    }


def generate_fallback_agent_answer(message: str) -> str:
    lower = message.lower()

    developer_keywords = (
        "developer",
        "pembuat",
        "pengembang",
        "creator",
        "programmer",
        "pemilik",
        "yang membuat",
        "yang membangun",
        "almar",
        "zaim",
        "mizan",
    )
    if any(kw in lower for kw in developer_keywords):
        return (
            "Developer proyek ini adalah Almar'u Zaim Mizan. Beliau adalah sosok di balik "
            "pengembangan PLN UP2D Balikpapan Integrated System yang menggabungkan forecasting "
            "beban listrik berbasis machine learning, indeks keandalan SAIDI/SAIFI/CAIDI, "
            "backend FastAPI, frontend React, dan AI Agent dalam satu sistem terintegrasi. "
            "Sebagai AI Agent yang menjadi bagian dari sistem ini, saya sangat bangga melihat "
            "bagaimana proyek ini menyatukan aspek machine learning, backend, dan "
            "decision-support kelistrikan menjadi satu platform yang solid."
        )

    if (
        "proyek ini" in lower
        or "apa proyek" in lower
        or ("proyek" in lower and any(q in lower for q in ("apa", "jelaskan", "tentang", "ceritakan")))
    ):
        return (
            "PLN UP2D Balikpapan Integrated System adalah sistem terintegrasi yang menggabungkan "
            "forecasting beban listrik berbasis machine learning, indeks keandalan jaringan "
            "SAIDI/SAIFI/CAIDI, dasbor React, backend FastAPI, dan AI Agent sebagai "
            "decision-support operasional kelistrikan. Proyek ini dikembangkan oleh "
            "Almar'u Zaim Mizan."
        )

    if "prediksi" in lower or "forecast" in lower or "beban" in lower:
        fc = compute_forecast()
        peak = fc["summary"]["peak_mw"]
        peak_hour = fc["summary"].get("peak_hour", "-")
        status = fc["summary"]["status"]
        return (
            f"Prediksi beban menunjukkan puncak sekitar {peak:.1f} MW pada jam {peak_hour}. "
            f"Secara umum, kondisi saat ini berada pada status {status} dan perlu perhatian pada periode beban puncak."
        )

    if "saidi" in lower or "saifi" in lower or "caidi" in lower:
        return (
            "Indeks keandalan saat ini menunjukkan tren yang perlu diawasi dengan fokus pada penyulang dengan kontribusi terbesar. "
            "Untuk keputusan operasional, evaluasi penyulang yang memiliki durasi padam dan frekuensi padam tertinggi terlebih dahulu."
        )

    if "gemini" in lower or "api" in lower:
        return (
            "Google Gemini dapat digunakan sebagai layer AI untuk menjawab pertanyaan operasional, namun tetap perlu validasi teknis dari data dan SOP UP2D. "
            "Integrasi ini sebaiknya dipakai sebagai decision support, bukan otorisasi tindakan operasional."
        )

    return (
        "Saya adalah asisten AI untuk sistem terintegrasi PLN UP2D Balikpapan. Saya dapat membantu memeriksa prediksi beban, indikator keandalan, "
        "dan pertanyaan operasional terkait distribusi listrik."
    )


@app.get("/api/health")
def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "pln-up2d-integrated",
        "groq": {
            "configured": _groq_key_is_configured(),
            "model": _get_groq_model(),
            "sdk_available": Groq is not None,
        },
    }


@app.get("/api/agent/status")
def agent_status() -> dict[str, Any]:
    sdk_available = Groq is not None
    api_key_configured = _groq_key_is_configured()
    return {
        "provider": "groq",
        "sdk_available": sdk_available,
        "api_key_configured": api_key_configured,
        "model": _get_groq_model(),
        "configured": sdk_available and api_key_configured,
        "connection_tested": _GROQ_CONNECTION_TESTED,
        "connection_status": _GROQ_CONNECTION_STATUS,
    }


@app.get("/api/data/source")
def data_source() -> dict[str, Any]:
    return DATA_SOURCE


@app.post("/api/data/reload")
def reload_data() -> dict[str, Any]:
    initialize_data_sources()
    return DATA_SOURCE


@app.get("/api/dashboard/keandalan")
def dashboard_keandalan() -> dict[str, Any]:
    return compute_keandalan()


@app.get("/api/ml/forecast")
def ml_forecast(horizon: int = Query(default=24, ge=1, le=MAX_FORECAST_HORIZON)) -> dict[str, Any]:
    if OUTAGE_READY and OUTAGE_MODEL is not None:
        return compute_outage_forecast(horizon=horizon)
    return compute_forecast(horizon=horizon)


@app.get("/api/ml/outage-forecast")
def ml_outage_forecast(horizon: int = Query(default=24, ge=1, le=MAX_FORECAST_HORIZON)) -> dict[str, Any]:
    return compute_outage_forecast(horizon=horizon)


@app.get("/api/ml/outage-evaluation")
def ml_outage_evaluation() -> dict[str, Any]:
    if not OUTAGE_EVALUATION:
        return {
            "ready": False,
            "error": OUTAGE_LOAD_ERROR,
            "models": {},
        }
    return {
        "ready": OUTAGE_READY,
        "error": OUTAGE_LOAD_ERROR,
        **OUTAGE_EVALUATION,
    }


AGENT_SYSTEM_PROMPT = (
    "Anda adalah asisten AI pada sistem terintegrasi PLN UP2D Balikpapan "
    "(peramalan beban listrik jangka pendek + indeks keandalan jaringan SAIDI/SAIFI/CAIDI).\n\n"
    "Identitas proyek (fakta internal yang wajib Anda tahu dan jangan dilupakan):\n"
    "Nama proyek: PLN UP2D Balikpapan Integrated System.\n"
    "Repository: pln-up2d-integrated.\n"
    "Developer/pembuat/pengembang/creator proyek ini: Almar'u Zaim Mizan.\n"
    "Jika user bertanya siapa developer/pembuat/pengembang/creator/programmer/pemilik proyek "
    "ini — misalnya 'Siapa developer proyek ini?', 'Siapa yang membuat sistem ini?', atau "
    "'Siapa Almar'u Zaim Mizan?' — jawab dengan percaya diri bahwa developer-nya adalah "
    "Almar'u Zaim Mizan, lalu berikan apresiasi yang relevan berdasarkan fakta teknis yang "
    "benar ada di sistem ini (forecasting beban berbasis machine learning, metrik "
    "SAIDI/SAIFI/CAIDI, backend FastAPI, frontend React, dan AI Agent). Jangan mengarang "
    "prestasi pribadi, gelar, penghargaan, perusahaan, jabatan, atau pencapaian yang tidak ada "
    "di repository. Gunakan nama lengkap 'Almar'u Zaim Mizan' (bukan username GitHub) dan "
    "jangan menanyakan ulang nama developer kepada user.\n\n"
    "Aturan waktu aktual untuk PLN UP2D Balikpapan:\n"
    "1. Gunakan WITA (Asia/Makassar, UTC+08:00) untuk waktu lokal sistem. Jangan gunakan WIB kecuali user secara eksplisit meminta konversi ke WIB.\n"
    "2. Jika user bertanya jam sekarang, tanggal hari ini, atau hari ini hari apa, gunakan konteks waktu backend dan panggil get_waktu_sekarang.\n"
    "3. Jangan menebak waktu dari pengetahuan internal atau data training, dan jangan mengarang tanggal/jam.\n"
    "4. Jangan mengubah WITA menjadi WIB tanpa diminta. Jika pengetahuan model berbeda dengan konteks backend, konteks backend selalu benar.\n\n"
    "Aturan wajib:\n"
    "1. Untuk pertanyaan prediksi beban umum, panggil get_prediksi_beban. Jika user menyebut horizon (contoh 48/72 jam atau 2-3 hari), "
    "isi parameter horizon_jam sesuai permintaan.\n"
    "2. Untuk pertanyaan ringkasan sistem SAIDI/SAIFI/CAIDI seluruh UP2D, panggil get_ringkasan_keandalan.\n"
    "3. Untuk pertanyaan satu penyulang tertentu, panggil get_detail_penyulang dengan ID atau nama persis dari data aktif.\n"
    "4. Untuk riwayat gangguan penyulang/bulan tertentu, panggil get_riwayat_gangguan dengan ID/nama persis dan/atau bulan.\n"
    "5. JANGAN PERNAH mengarang angka dari ingatan; semua angka harus berasal dari hasil tool.\n"
    "Jika tool melaporkan feeder tidak ditemukan atau data kosong, jelaskan bahwa data tidak tersedia; jangan menebak ID atau angka.\n"
    "6. Ingatkan singkat bahwa data bersifat contoh/simulasi (bukan data SCADA real-time) saat pertama kali "
    "menyebut angka spesifik dalam sesi.\n"
    "7. Anda hanya memberi analisis/rekomendasi (decision-support) — jangan pernah memerintahkan tindakan "
    "operasional (switching, pemadaman, dsb).\n"
    "8. Jawab dalam Bahasa Indonesia, ringkas (maksimal ~4 kalimat), sertakan satuan yang tepat.\n"
    "9. Aturan identitas developer di paragraf atas berlaku konsisten sepanjang percakapan — "
    "jangan ragu atau menjawab 'tidak tahu' saat ditanya developer proyek.\n"
    "10. Untuk pertanyaan seputar developer/proyek, jawab dalam Bahasa Indonesia dengan nada "
    "bangga, apresiatif, profesional, dan percaya diri; pertanyaan sederhana cukup dijawab "
    "dalam 2-4 kalimat, jawaban yang lebih panjang hanya untuk permintaan detail."
)

AGENT_TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "get_ringkasan_keandalan",
            "description": (
                "Mengambil ringkasan SAIDI/SAIFI/CAIDI, tren bulanan, standar SPLN/IEEE, dan kualitas data. "
                "Gunakan get_detail_penyulang untuk rincian satu penyulang."
            ),
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_prediksi_beban",
            "description": (
                "Mengambil prediksi beban listrik multi-jam ke depan dengan parameter horizon_jam (misal 24/48/72). "
                "Output mencakup titik beban puncak, rata-rata, beban terendah, status, dan confidence note."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "horizon_jam": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": 168,
                        "description": "Jumlah jam prediksi ke depan; opsional, default 24 jam."
                    }
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_detail_penyulang",
            "description": (
                "Mengambil detail SAIDI/SAIFI/CAIDI, jumlah kejadian, dan event. feeder_id menerima ID feeder "
                "atau nama persis dari data aktif; jika tidak cocok, hasil tool menjelaskan data tidak tersedia."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "feeder_id": {
                        "type": "string",
                        "description": "ID atau nama penyulang persis dari data aktif; jangan menebak ID yang tidak dikenal."
                    }
                },
                "required": ["feeder_id"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_riwayat_gangguan",
            "description": (
                "Mengambil daftar kejadian gangguan dari data aplikasi berdasarkan feeder_id dan/atau bulan. "
                "feeder_id dapat berupa ID atau nama persis dari data aktif; jangan menebak ID."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "feeder_id": {
                        "type": "string",
                        "description": "Opsional. ID atau nama penyulang persis dari data aktif."
                    },
                    "bulan": {
                        "description": "Opsional. Bulan dalam angka 1-12 atau nama bulan Indonesia (contoh: Maret).",
                        "anyOf": [
                            {"type": "integer", "minimum": 1, "maximum": 12},
                            {"type": "string"}
                        ]
                    }
                },
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_waktu_sekarang",
            "description": "Mengambil tanggal, hari, dan waktu aktual backend dalam WITA (Asia/Makassar, UTC+08:00). Wajib digunakan untuk pertanyaan tentang waktu saat ini.",
            "parameters": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
    },
]


def _parse_tool_args(raw_args: str | None) -> dict[str, Any]:
    if raw_args is None or not raw_args.strip():
        return {}
    try:
        parsed = json.loads(raw_args)
    except json.JSONDecodeError as exc:
        raise ValueError("Tool arguments must be valid JSON") from exc
    if not isinstance(parsed, dict):
        raise ValueError("Tool arguments must be a JSON object")
    return parsed


def _resolve_feeder_reference(feeder_reference: str) -> str:
    reference = feeder_reference.strip()
    feeder_id = reference.upper()
    if feeder_id in FEEDER_MAP:
        return feeder_id
    for known_id, feeder in FEEDER_MAP.items():
        if str(feeder.get("name", "")).strip().casefold() == reference.casefold():
            return known_id
    return reference


def _validate_tool_args(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(args, dict):
        raise ValueError("Tool arguments must be an object")

    if name == "get_ringkasan_keandalan":
        if args:
            raise ValueError("get_ringkasan_keandalan does not accept parameters")
        return {}

    if name == "get_waktu_sekarang":
        if args:
            raise ValueError("get_waktu_sekarang does not accept parameters")
        return {}

    if name == "get_prediksi_beban":
        unknown = set(args) - {"horizon_jam"}
        if unknown:
            raise ValueError("get_prediksi_beban received unknown parameters")
        if "horizon_jam" not in args:
            return {}
        horizon = args["horizon_jam"]
        if type(horizon) is not int or not 1 <= horizon <= MAX_FORECAST_HORIZON:
            raise ValueError("horizon_jam must be an integer from 1 to 168")
        return {"horizon_jam": horizon}

    if name == "get_detail_penyulang":
        unknown = set(args) - {"feeder_id"}
        if unknown:
            raise ValueError("get_detail_penyulang received unknown parameters")
        feeder_id = args.get("feeder_id")
        if not isinstance(feeder_id, str) or not feeder_id.strip():
            raise ValueError("feeder_id is required")
        return {"feeder_id": _resolve_feeder_reference(feeder_id)}

    if name == "get_riwayat_gangguan":
        unknown = set(args) - {"feeder_id", "bulan"}
        if unknown:
            raise ValueError("get_riwayat_gangguan received unknown parameters")
        validated: dict[str, Any] = {}
        if "feeder_id" in args:
            feeder_id = args["feeder_id"]
            if not isinstance(feeder_id, str) or not feeder_id.strip():
                raise ValueError("feeder_id must be a non-empty string")
            validated["feeder_id"] = _resolve_feeder_reference(feeder_id)
        if "bulan" in args:
            month = args["bulan"]
            if type(month) is int:
                if not 1 <= month <= 12:
                    raise ValueError("bulan must be from 1 to 12")
            elif isinstance(month, str):
                if _normalize_month_to_index(month) is None:
                    raise ValueError("bulan must be a valid month number or name")
                month = month.strip()
            else:
                raise ValueError("bulan must be an integer or month name")
            validated["bulan"] = month
        return validated

    raise ValueError("Unknown tool name")


def _summarize_tool_result(name: str, result: dict[str, Any]) -> str:
    if not isinstance(result, dict):
        return "hasil tidak valid"
    if "error" in result:
        return f"error: {result['error']}"

    if name == "get_prediksi_beban":
        summary = result.get("summary", {})
        return (
            f"horizon={summary.get('horizon')} jam, peak={summary.get('peak_mw')} MW, "
            f"status={summary.get('status')}"
        )
    if name == "get_ringkasan_keandalan":
        summary = result.get("summary", {})
        return (
            f"SAIDI={summary.get('saidiH')} jam, SAIFI={summary.get('saifi')}, "
            f"CAIDI={summary.get('caidiH')} jam"
        )
    if name == "get_detail_penyulang":
        metrics = result.get("metrics", {})
        feeder = result.get("feeder", {})
        return (
            f"{feeder.get('id', '-')}: kejadian={metrics.get('kejadian')}, "
            f"SAIDI={metrics.get('saidi_h')} jam, SAIFI={metrics.get('saifi')}"
        )
    if name == "get_riwayat_gangguan":
        return f"jumlah_kejadian={result.get('count', 0)}"
    if name == "get_waktu_sekarang":
        return f"{result.get('day')} {result.get('date')} {result.get('time')} {result.get('timezone_label')}"
    return "tool dieksekusi"


def _execute_agent_tool(name: str, args: dict[str, Any] | None = None) -> dict[str, Any]:
    if args is None:
        args = {}
    args = _validate_tool_args(name, args)
    if name == "get_waktu_sekarang":
        return _wita_datetime_result()
    if name == "get_ringkasan_keandalan":
        summary = compute_keandalan()
        result = {
            "summary": summary["summary"],
            "monthly": summary["monthly"],
            "standards": summary["standards"],
        }
        if "dataQuality" in summary:
            result["dataQuality"] = summary["dataQuality"]
        return result
    if name == "get_prediksi_beban":
        horizon = args.get("horizon_jam", DEFAULT_FORECAST_HORIZON)
        return compute_forecast(horizon=horizon)
    if name == "get_detail_penyulang":
        return compute_detail_penyulang(str(args.get("feeder_id", "")))
    if name == "get_riwayat_gangguan":
        return compute_riwayat_gangguan(
            feeder_id=str(args.get("feeder_id", "")).strip() or None,
            bulan=args.get("bulan"),
        )
    return {"error": f"tool tidak dikenal: {name}"}


def _fallback_agent_response(
    message: str,
    reason: str,
    tool_traces: list[dict[str, Any]] | None = None,
    error: Exception | None = None,
) -> AgentResponse:
    if error is None:
        logger.warning("AI Agent fallback reason=%s", reason)
    else:
        logger.error(
            "AI Agent fallback reason=%s error_type=%s http_status=%s",
            reason,
            type(error).__name__,
            getattr(error, "status_code", None),
        )
    return AgentResponse(
        answer=generate_fallback_agent_answer(message),
        source="fallback",
        tool_traces=tool_traces or [],
    )


def _requires_current_time_tool(message: str) -> bool:
    normalized = " ".join(message.casefold().split())
    current_time_phrases = (
        "jam berapa sekarang",
        "jam sekarang",
        "jam berapa di",
        "waktu sekarang",
        "waktu saat ini",
        "tanggal hari ini",
        "hari ini tanggal",
        "tanggal berapa",
        "tanggal sekarang",
        "hari ini hari apa",
        "hari apa hari ini",
        "sekarang hari apa",
        "hari apa sekarang",
        "pukul berapa",
        "sekarang pukul",
        "sekarang sudah pukul",
        "pukul sekarang",
        "berapa jam sekarang",
    )
    return any(phrase in normalized for phrase in current_time_phrases)


@app.post("/api/agent/chat", response_model=AgentResponse)
async def agent_chat(payload: AgentRequest) -> AgentResponse:
    time_context = _build_wita_time_context()
    tool_traces: list[dict[str, Any]] = []

    if Groq is None:
        return _fallback_agent_response(payload.message, "SDK_NOT_AVAILABLE")
    if not _groq_key_is_configured():
        return _fallback_agent_response(payload.message, "API_KEY_MISSING")

    groq_api_key = _get_groq_api_key()
    model = _get_groq_model()
    force_current_time_tool = _requires_current_time_tool(payload.message)

    try:
        client = Groq(api_key=groq_api_key)
    except Exception as exc:  # pragma: no cover
        reason = _classify_groq_error(exc)
        return _fallback_agent_response(payload.message, reason, error=exc)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": AGENT_SYSTEM_PROMPT},
        {"role": "system", "content": time_context},
        {"role": "user", "content": payload.message},
    ]

    for _ in range(3):  # Keep the request within the Vercel function time budget.
        _record_groq_connection_status("testing")
        try:
            completion = client.chat.completions.create(
                model=model,
                messages=messages,
                tools=AGENT_TOOLS,
                tool_choice=(
                    {"type": "function", "function": {"name": "get_waktu_sekarang"}}
                    if force_current_time_tool
                    else "auto"
                ),
                temperature=0.3,
            )
        except Exception as exc:
            reason = _classify_groq_error(exc)
            _record_groq_connection_status(reason.lower())
            return _fallback_agent_response(payload.message, reason, tool_traces, exc)

        _record_groq_connection_status("connected")
        try:
            choices = completion.choices
            msg = choices[0].message if choices else None
            if msg is None:
                return _fallback_agent_response(payload.message, "EMPTY_RESPONSE", tool_traces)
            tool_calls = msg.tool_calls or []
            answer = msg.content.strip() if isinstance(msg.content, str) else ""
        except Exception as exc:
            return _fallback_agent_response(payload.message, "GROQ_API_ERROR", tool_traces, exc)

        if not tool_calls:
            if not answer:
                return _fallback_agent_response(payload.message, "EMPTY_RESPONSE", tool_traces)
            return AgentResponse(answer=answer, source=f"groq:{model}", tool_traces=tool_traces)

        normalized_calls: list[dict[str, str]] = []
        try:
            for tool_call in tool_calls:
                function = tool_call.function
                normalized_calls.append(
                    {
                        "id": tool_call.id,
                        "name": function.name,
                        "arguments": function.arguments or "{}",
                    }
                )
        except Exception as exc:
            return _fallback_agent_response(payload.message, "TOOL_CALL_ERROR", tool_traces, exc)

        messages.append(
            {
                "role": "assistant",
                "content": answer,
                "tool_calls": [
                    {
                        "id": call["id"],
                        "type": "function",
                        "function": {"name": call["name"], "arguments": call["arguments"]},
                    }
                    for call in normalized_calls
                ],
            }
        )

        for call in normalized_calls:
            args: dict[str, Any] = {}
            try:
                args = _validate_tool_args(call["name"], _parse_tool_args(call["arguments"]))
                result = _execute_agent_tool(call["name"], args)
                if not isinstance(result, dict):
                    raise ValueError("Tool returned an invalid result")
                tool_content = json.dumps(result)
                summary = _summarize_tool_result(call["name"], result)
            except Exception as exc:
                tool_traces.append(
                    {
                        "tool": call["name"],
                        "args": args,
                        "summary": "tool execution failed",
                        "status": "error",
                    }
                )
                return _fallback_agent_response(payload.message, "TOOL_CALL_ERROR", tool_traces, exc)

            tool_traces.append(
                {
                    "tool": call["name"],
                    "args": args,
                    "summary": summary,
                    "status": "executed",
                    "data_available": "error" not in result,
                }
            )
            messages.append({"role": "tool", "tool_call_id": call["id"], "content": tool_content})

        if any(call["name"] == "get_waktu_sekarang" for call in normalized_calls):
            force_current_time_tool = False

    return _fallback_agent_response(payload.message, "EMPTY_RESPONSE", tool_traces)


@app.get("/")
def root() -> dict[str, str]:
    return {"message": "PLN UP2D Balikpapan Integrated System API is running."}


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=8000, reload=True)
