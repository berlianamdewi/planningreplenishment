"""Pembaca file input: Active BIN, Reserve (Inventory), Sales Order (CSV), dan Running Rate (Excel sales).
Header dideteksi otomatis berdasarkan nama kolom, bukan posisi kolom."""
import io
import re
import zipfile

import pandas as pd


class LoaderError(Exception):
    pass


def norm(x) -> str:
    return re.sub(r"[^a-z0-9]+", " ", str(x).lower()).strip()


# Nama kolom yang dikenali (sudah dinormalisasi: huruf kecil, tanpa tanda baca).
SPECS = {
    "bin": {  # Active BIN: Item and Location (Location mengandung DMC, Location Type PICK)
        "owner": ["owner"],
        "item": ["item", "sku"],
        "loc_type": ["location type"],
        "location": ["location"],
        "cap_max": ["maximum capacity master unit", "maximum capacity", "capacity maximum"],
        "available": ["available quantity", "available"],
    },
    "res": {  # Reserve: data stok per LPN
        "item": ["item", "sku"],
        "description": ["description"],
        "lot": ["lot"],
        "location": ["location"],
        "lpn": ["lpn"],
        "on_hand": ["on hand"],
        "available": ["available"],
        "status": ["status"],
        "owner": ["owner"],
    },
}
REQUIRED = {
    "bin": ["owner", "item", "location", "cap_max", "available"],
    "res": ["item", "lot", "location", "lpn", "available", "status"],
}
LABEL = {"bin": "Active BIN", "res": "Reserve (Inventory)"}

# Sales Order: hanya 4 status ini yang dihitung sebagai kebutuhan
SO_STATUSES = {"created externally", "did not allocate", "not started", "released"}
RR_SHEET = "HPL DMC"
RR_COLUMN = "rr 13 week"


def _is_xlsb(data: bytes) -> bool:
    """File .xlsb = paket zip yang berisi xl/workbook.bin."""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            return "xl/workbook.bin" in z.namelist()
    except zipfile.BadZipFile:
        return False


def _engine(data: bytes):
    """Engine pandas: pyxlsb untuk .xlsb, otomatis (openpyxl) untuk .xlsx."""
    if _is_xlsb(data):
        try:
            import pyxlsb  # noqa: F401
        except ImportError:
            raise LoaderError("File .xlsb butuh library 'pyxlsb'. Jalankan: pip install pyxlsb")
        return "pyxlsb"
    return None


def _excel(data: bytes) -> pd.ExcelFile:
    return pd.ExcelFile(io.BytesIO(data), engine=_engine(data))


def _detect(raw: pd.DataFrame, kind: str):
    """Cari baris header dalam 10 baris pertama. Return (index, {field: kolom}) atau None."""
    for i in range(min(10, len(raw))):
        vals = [norm(v) for v in raw.iloc[i].tolist()]
        mapping = {}
        for field, aliases in SPECS[kind].items():
            for a in aliases:
                if a in vals:
                    mapping[field] = vals.index(a)
                    break
        if all(f in mapping for f in REQUIRED[kind]):
            return i, mapping
    return None


def candidates(data: bytes, kind: str) -> list:
    """Nama sheet yang cocok dengan jenis file."""
    xl = _excel(data)
    out = []
    for sh in xl.sheet_names:
        head = xl.parse(sh, header=None, nrows=10, dtype=str, keep_default_na=False)
        if _detect(head, kind):
            out.append(sh)
    return out


def num(s: pd.Series) -> pd.Series:
    t = s.astype(str).str.replace(",", "", regex=False).str.strip()
    return pd.to_numeric(t, errors="coerce")


def _clean_text(s: pd.Series) -> pd.Series:
    return s.astype(str).str.replace("\u00a0", " ", regex=False).str.replace("\u202f", " ", regex=False).str.strip()


def load(data: bytes, kind: str, sheet: str = None) -> pd.DataFrame:
    """Baca satu file Excel (Active BIN / Reserve) menjadi DataFrame bersih sesuai jenisnya."""
    if sheet is None:
        cands = candidates(data, kind)
        if not cands:
            need = ", ".join(REQUIRED[kind])
            raise LoaderError(
                f"File {LABEL[kind]} tidak sesuai: tidak ada sheet yang punya kolom wajib ({need}). "
                f"Periksa nama kolom di baris header."
            )
        sheet = cands[0]
    raw = pd.read_excel(io.BytesIO(data), sheet_name=sheet, header=None, dtype=str, keep_default_na=False,
                        engine=_engine(data))
    found = _detect(raw, kind)
    if not found:
        raise LoaderError(f"Sheet '{sheet}' tidak punya kolom wajib untuk {LABEL[kind]}.")
    idx, mapping = found
    body = raw.iloc[idx + 1:]
    df = pd.DataFrame({f: body.iloc[:, c].values for f, c in mapping.items()})
    for c in df.columns:
        df[c] = _clean_text(df[c])
    df = df[df["item"] != ""].reset_index(drop=True)

    if kind == "bin":
        df["cap_max"] = num(df["cap_max"]).fillna(0.0)
        df["available"] = num(df["available"]).fillna(0.0)
        if "loc_type" not in df:
            df["loc_type"] = ""
        # Aturan Active BIN: Location mengandung DMC dan Location Type PICK
        df = df[df["location"].str.upper().str.contains("DMC", regex=False)]
        if (df["loc_type"] != "").any():
            df = df[df["loc_type"].str.upper().str.contains("PICK", regex=False)]
        df = df.reset_index(drop=True)
    else:
        df["available"] = num(df["available"]).fillna(0.0)
        df["on_hand"] = num(df["on_hand"]).fillna(0.0) if "on_hand" in df else df["available"]
        df["status"] = df["status"].str.upper()
        # Lot Infor selalu 10 digit (mis. 0000023776). Jika Excel membuang nol di depan, kembalikan.
        df["lot"] = df["lot"].str.replace(r"\.0+$", "", regex=True)   # xlsb: lot numerik terbaca 6292.0
        short = df["lot"].str.fullmatch(r"\d{1,9}")
        df.loc[short, "lot"] = df.loc[short, "lot"].str.zfill(10)
        df["lot_num"] = num(df["lot"])          # untuk urutan FIFO
        for c in ["owner", "description"]:
            if c not in df:
                df[c] = ""
    return df


# ---------------------------------------------------------------- Sales Order (data 3)
def load_so(data: bytes, filename: str = "so.csv"):
    """Baca Sales Order (CSV atau Excel). Pakai kolom SKU, Qty SO, Status.

    Hanya status Created Externally, Did Not Allocate, Not Started, Released yang dihitung.
    Return (DataFrame[item, qty_so] sudah dijumlahkan per SKU, info dict).
    """
    try:
        if filename.lower().endswith((".xlsx", ".xls", ".xlsb")):
            raw = pd.read_excel(io.BytesIO(data), dtype=str, keep_default_na=False, engine=_engine(data))
        else:
            try:
                raw = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, sep=None,
                                  engine="python", encoding="utf-8-sig")
            except UnicodeDecodeError:
                raw = pd.read_csv(io.BytesIO(data), dtype=str, keep_default_na=False, sep=None,
                                  engine="python", encoding="latin-1")
    except Exception as e:
        raise LoaderError(f"File Sales Order tidak bisa dibaca: {e}")

    cols = {norm(c): c for c in raw.columns}
    missing = [n for n in ("sku", "qty so", "status") if n not in cols]
    if missing:
        raise LoaderError("File Sales Order tidak punya kolom: " + ", ".join(m.upper() for m in missing))

    df = pd.DataFrame({
        "item": _clean_text(raw[cols["sku"]]).str.upper(),
        "qty_so": num(raw[cols["qty so"]]).fillna(0.0),
        "status": raw[cols["status"]].map(norm),
    })
    df = df[df["item"] != ""]
    used = df[df["status"].isin(SO_STATUSES)]
    out = used.groupby("item", as_index=False)["qty_so"].sum()
    info = {"rows": int(len(df)), "rows_used": int(len(used)), "skus": int(len(out)),
            "excluded_status": sorted(set(df.loc[~df["status"].isin(SO_STATUSES), "status"]))}
    return out, info


# ---------------------------------------------------------------- Running Rate (data 4)
def load_rr(data: bytes, sheet: str = RR_SHEET) -> pd.DataFrame:
    """Baca Excel sales: sheet HPL DMC, kolom Item Code dan RR 13 Week (dicari lewat nama header)."""
    try:
        xl = _excel(data)
    except LoaderError:
        raise
    except Exception as e:
        raise LoaderError(f"File Running Rate tidak bisa dibaca: {e}")
    names = {norm(s): s for s in xl.sheet_names}
    if norm(sheet) not in names:
        raise LoaderError(f"Sheet '{sheet}' tidak ditemukan. Sheet yang ada: {', '.join(xl.sheet_names)}")
    raw = xl.parse(names[norm(sheet)], header=None, dtype=str, keep_default_na=False)

    for i in range(min(15, len(raw))):
        vals = [norm(v) for v in raw.iloc[i].tolist()]
        if "item code" in vals and RR_COLUMN in vals:
            ic, rc = vals.index("item code"), vals.index(RR_COLUMN)
            body = raw.iloc[i + 1:]
            df = pd.DataFrame({"item": _clean_text(body.iloc[:, ic]).str.upper(),
                               "rr": num(body.iloc[:, rc]).fillna(0.0)})
            df = df[df["item"] != ""].drop_duplicates("item", keep="first").reset_index(drop=True)
            return df
    raise LoaderError(f"Sheet '{sheet}' tidak punya kolom 'Item Code' dan 'RR 13 Week' di 15 baris pertama.")


def build_demand(rr: pd.DataFrame = None, so: pd.DataFrame = None) -> pd.DataFrame:
    """Gabung RR dan SO per item. Item yang tidak ada di salah satu sumber dianggap 0."""
    rr = rr if rr is not None else pd.DataFrame(columns=["item", "rr"])
    so = so if so is not None else pd.DataFrame(columns=["item", "qty_so"])
    d = rr.merge(so, on="item", how="outer")
    d["rr"] = d["rr"].fillna(0.0).astype(float)
    d["qty_so"] = d["qty_so"].fillna(0.0).astype(float)
    return d
