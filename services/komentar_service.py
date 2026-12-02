"""Layanan Komentar & Rating Pengguna (Publik) serta Moderasi Inline (Admin & Operator).

Menggunakan tabel `public.komentar` di Supabase PostgreSQL (lihat `schema_komentar.sql`).
Apabila tabel `komentar` belum dijalankan di Supabase, modul ini menyediakan penyimpanan
cadangan di memori (`_MEM_KOMENTAR`) agar fitur tetap langsung berfungsi tanpa gagal.
"""
import math
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional

TABLE_NAME = "komentar"

MIN_NAMA = 2
MAX_NAMA = 100
MIN_LOKASI = 2
MAX_LOKASI = 100
MIN_KOMENTAR = 3
MAX_KOMENTAR = 500
MIN_RATING = 1
MAX_RATING = 5

DEFAULT_PER_PAGE = 5

# Anti-spam ringan per IP: jeda minimal antar komentar & batas per menit
RATE_LIMIT_MIN_GAP_SEC = 3.0
RATE_LIMIT_WINDOW_SEC = 60.0
RATE_LIMIT_MAX_PER_WINDOW = 5

_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_MULTI_SPACE_RE = re.compile(r"\s+")

_WIB = timezone(timedelta(hours=7))
_BULAN_ID = [
    "",
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "Mei",
    "Jun",
    "Jul",
    "Agu",
    "Sep",
    "Okt",
    "Nov",
    "Des",
]

# Cadangan di memori apabila schema_komentar.sql belum dijalankan di Supabase
_MEM_KOMENTAR: List[Dict[str, Any]] = []
_MEM_NEXT_ID = 1

# Catatan waktu pengiriman per IP untuk rate limiting
_RATE_LOG: Dict[str, List[float]] = {}


def _clean_text(value: Any, multiline: bool = False) -> str:
    teks = str(value if value is not None else "")
    teks = teks.replace("\r\n", "\n").replace("\r", "\n")
    teks = _CONTROL_CHARS_RE.sub("", teks)
    if not multiline:
        teks = _MULTI_SPACE_RE.sub(" ", teks)
    else:
        # Batasi baris kosong berlebih agar tampilan komentar tetap rapi
        teks = re.sub(r"\n{3,}", "\n\n", teks)
    return teks.strip()


def is_honeypot_triggered(form: Any) -> bool:
    """Mengembalikan True jika field jebakan bot (honeypot) terisi."""
    hp = str(form.get("website_url", "") or "").strip()
    return bool(hp)


def check_rate_limit(client_ip: str) -> Optional[str]:
    """Memeriksa apakah IP pengirim melewati batas frekuensi kirim komentar."""
    ip = (client_ip or "unknown").strip()
    now = time.monotonic()
    history = [ts for ts in _RATE_LOG.get(ip, []) if now - ts < RATE_LIMIT_WINDOW_SEC]
    _RATE_LOG[ip] = history

    if history and (now - history[-1]) < RATE_LIMIT_MIN_GAP_SEC:
        return "Mohon tunggu beberapa detik sebelum mengirim komentar berikutnya."
    if len(history) >= RATE_LIMIT_MAX_PER_WINDOW:
        return "Terlalu banyak pengiriman komentar dalam 1 menit terakhir. Silakan coba sesaat lagi."
    return None


def record_rate_limit(client_ip: str) -> None:
    ip = (client_ip or "unknown").strip()
    now = time.monotonic()
    history = [ts for ts in _RATE_LOG.get(ip, []) if now - ts < RATE_LIMIT_WINDOW_SEC]
    history.append(now)
    _RATE_LOG[ip] = history


def reset_rate_limit_for_test() -> None:
    """Membantu pengujian otomatis membersihkan state rate-limit."""
    _RATE_LOG.clear()


def parse_komentar_form(form: Any) -> Dict[str, Any]:
    """Memvalidasi seluruh field form komentar publik dan mengembalikan payload bersih."""
    nama = _clean_text(form.get("nama", ""), multiline=False)
    negara = _clean_text(form.get("negara", ""), multiline=False)
    kota = _clean_text(form.get("kota", ""), multiline=False)
    raw_rating = str(form.get("rating", "") or "").strip()
    isi = _clean_text(form.get("komentar", ""), multiline=True)

    if not nama:
        raise ValueError("Nama wajib diisi.")
    if len(nama) < MIN_NAMA:
        raise ValueError(f"Nama minimal {MIN_NAMA} karakter.")
    if len(nama) > MAX_NAMA:
        raise ValueError(f"Nama maksimal {MAX_NAMA} karakter.")

    if not negara:
        raise ValueError("Negara wajib diisi.")
    if len(negara) < MIN_LOKASI:
        raise ValueError(f"Nama negara minimal {MIN_LOKASI} karakter.")
    if len(negara) > MAX_LOKASI:
        raise ValueError(f"Nama negara maksimal {MAX_LOKASI} karakter.")

    if not kota:
        raise ValueError("Kota wajib diisi.")
    if len(kota) < MIN_LOKASI:
        raise ValueError(f"Nama kota minimal {MIN_LOKASI} karakter.")
    if len(kota) > MAX_LOKASI:
        raise ValueError(f"Nama kota maksimal {MAX_LOKASI} karakter.")

    if not raw_rating:
        raise ValueError("Rating bintang (1–5) wajib dipilih.")
    try:
        # Tolak desimal seperti "4.5" dengan memastikan konversi int murni
        if "." in raw_rating or "," in raw_rating:
            raise ValueError
        rating = int(raw_rating)
    except ValueError:
        raise ValueError("Rating harus berupa bilangan bulat 1 sampai 5.")

    if not (MIN_RATING <= rating <= MAX_RATING):
        raise ValueError(f"Rating harus berada pada rentang {MIN_RATING} sampai {MAX_RATING} bintang.")

    if not isi:
        raise ValueError("Komentar wajib diisi.")
    if len(isi) < MIN_KOMENTAR:
        raise ValueError(f"Komentar minimal {MIN_KOMENTAR} karakter.")
    if len(isi) > MAX_KOMENTAR:
        raise ValueError(f"Komentar maksimal {MAX_KOMENTAR} karakter.")

    return {
        "nama": nama,
        "negara": negara,
        "kota": kota,
        "rating": rating,
        "komentar": isi,
    }


def format_waktu_wib(iso_str: Optional[str]) -> str:
    if not iso_str:
        return "Baru saja"
    try:
        cleaned = str(iso_str).replace("Z", "+00:00")
        dt = datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        wib = dt.astimezone(_WIB)
        return f"{wib.day:02d} {_BULAN_ID[wib.month]} {wib.year}, {wib.strftime('%H:%M')} WIB"
    except Exception:
        return str(iso_str)[:16].replace("T", " ")


def _normalize_row(row: Dict[str, Any]) -> Dict[str, Any]:
    nama = str(row.get("nama") or "Pengguna")
    inisial = nama.strip()[0].upper() if nama.strip() else "U"
    created_at = row.get("created_at")
    return {
        "id": int(row["id"]),
        "nama": nama,
        "inisial": inisial,
        "negara": str(row.get("negara") or "Indonesia"),
        "kota": str(row.get("kota") or "-"),
        "rating": int(row.get("rating") or 5),
        "komentar": str(row.get("komentar") or ""),
        "created_at": created_at,
        "waktu_tampil": format_waktu_wib(created_at),
    }


def list_komentar_data(db: Any, page: int = 1, per_page: int = DEFAULT_PER_PAGE) -> Dict[str, Any]:
    """Mengambil ringkasan rating dan daftar komentar terpaginasi (terbaru lebih dulu)."""
    rows: List[Dict[str, Any]] = []
    using_fallback = False

    if db:
        try:
            res = (
                db.table(TABLE_NAME)
                .select("id,nama,negara,kota,rating,komentar,created_at")
                .order("created_at", desc=True)
                .order("id", desc=True)
                .execute()
            )
            rows = res.data or []
        except Exception:
            using_fallback = True
            rows = sorted(
                _MEM_KOMENTAR,
                key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0)),
                reverse=True,
            )
    else:
        using_fallback = True
        rows = sorted(
            _MEM_KOMENTAR,
            key=lambda r: (str(r.get("created_at") or ""), int(r.get("id") or 0)),
            reverse=True,
        )

    normalized = [_normalize_row(r) for r in rows]
    total = len(normalized)
    rata_rating = round(sum(r["rating"] for r in normalized) / total, 2) if total > 0 else 0.0
    distribusi = {
        bintang: sum(1 for r in normalized if r["rating"] == bintang)
        for bintang in range(5, 0, -1)
    }

    per_page = max(1, int(per_page))
    total_pages = max(1, math.ceil(total / per_page))
    try:
        curr_page = int(page or 1)
    except (TypeError, ValueError):
        curr_page = 1
    curr_page = min(max(1, curr_page), total_pages)

    start = (curr_page - 1) * per_page
    items = normalized[start : start + per_page]

    return {
        "items": items,
        "total": total,
        "rata_rating": rata_rating,
        "distribusi": distribusi,
        "page": curr_page,
        "per_page": per_page,
        "total_pages": total_pages,
        "using_fallback": using_fallback,
    }


def add_komentar(db: Any, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Menyimpan komentar baru ke Supabase (atau memori cadangan bila tabel belum dibuat)."""
    global _MEM_NEXT_ID

    if db:
        try:
            res = db.table(TABLE_NAME).insert(payload).execute()
            inserted = (res.data or [None])[0]
            if inserted:
                return _normalize_row(inserted)
        except Exception:
            pass

    now_iso = datetime.now(timezone.utc).isoformat()
    mem_row = {
        "id": _MEM_NEXT_ID,
        "nama": payload["nama"],
        "negara": payload["negara"],
        "kota": payload["kota"],
        "rating": int(payload["rating"]),
        "komentar": payload["komentar"],
        "created_at": now_iso,
    }
    _MEM_NEXT_ID += 1
    _MEM_KOMENTAR.append(mem_row)
    return _normalize_row(mem_row)


def delete_komentar(db: Any, komentar_id: int) -> bool:
    """Menghapus komentar berdasarkan ID. Mengembalikan True bila data ditemukan & terhapus."""
    if db:
        try:
            existing = (
                db.table(TABLE_NAME)
                .select("id")
                .eq("id", int(komentar_id))
                .execute()
                .data
                or []
            )
            if not existing:
                return False
            db.table(TABLE_NAME).delete().eq("id", int(komentar_id)).execute()
            return True
        except Exception:
            pass

    awal = len(_MEM_KOMENTAR)
    _MEM_KOMENTAR[:] = [r for r in _MEM_KOMENTAR if int(r["id"]) != int(komentar_id)]
    return len(_MEM_KOMENTAR) < awal
