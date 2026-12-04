"""Automated WMS Replenishment Generator (Streamlit)."""
import os
import re

import pandas as pd
import streamlit as st

from replen import loaders
from replen.engine import Settings, run_replenishment
from replen.export import exception_book, report_book, write_wms

st.set_page_config(page_title="WMS Replenishment Generator", layout="wide")
st.title("Automated WMS Replenishment Generator")

TEMPLATE_PATH = os.path.join(os.path.dirname(__file__), "template", "WMS_Template.xlsx")


@st.cache_data(show_spinner=False)
def _candidates(data: bytes, kind: str):
    return loaders.candidates(data, kind)


@st.cache_data(show_spinner=False)
def _load(data: bytes, kind: str, sheet):
    return loaders.load(data, kind, sheet)


@st.cache_data(show_spinner=False)
def _load_so(data: bytes, filename: str):
    return loaders.load_so(data, filename)


@st.cache_data(show_spinner=False)
def _load_rr(data: bytes):
    return loaders.load_rr(data)


def pick_sheet(label, data, kind, key):
    cands = _candidates(data, kind)
    if not cands:
        return None
    if len(cands) == 1:
        return cands[0]
    return st.selectbox(f"Sheet untuk {label}", cands, key=key)


def read_one(label, kind, uploaded, key):
    """Baca satu file; tampilkan pesan jika tidak sesuai."""
    data = uploaded.getvalue()
    sheet = pick_sheet(f"{label} ({uploaded.name})", data, kind, f"sheet_{key}_{uploaded.name}")
    try:
        df = _load(data, kind, sheet)
    except loaders.LoaderError as e:
        st.error(f"{uploaded.name}: {e}")
        return None
    st.success(f"{uploaded.name} (sheet {sheet}): {len(df):,} baris terbaca")
    return df


# ---------------- Sidebar: pengaturan ----------------
with st.sidebar:
    st.header("Pengaturan")
    st.caption("Prioritas dihitung dari Available / Maximum Capacity")
    p1 = st.slider("Prioritas 1 jika rasio di bawah", 0.0, 1.0, 0.5, 0.05)
    p2 = st.slider("Prioritas 2 jika rasio di bawah", 0.0, 1.0, 0.8, 0.05)
    st.caption("Nilai PRIORITY di file WMS")
    w1 = st.text_input("Prioritas 1", "1")
    w2 = st.text_input("Prioritas 2", "5")
    w3 = st.text_input("Prioritas 3", "9")
    st.caption("Pembagian task (kolom USERKEYOVERRIDE)")
    users_txt = st.text_area(
        "User Key operator, satu per baris", "ferdiana@taco.co.id", height=130,
        help="Task dibagi rata ke semua user di daftar ini. Isi dengan User Key asli di Infor (formatnya email). "
             "Kosongkan jika tidak mau mengisi USERKEYOVERRIDE.")

    with st.expander("Lanjutan: aturan Reserve"):
        res_pattern = st.text_input(
            "Pola lokasi (regex)", Settings().reserve_pattern,
            help="Hanya lokasi yang cocok dengan pola ini yang boleh jadi sumber Reserve. Bawaan: "
                 "DMC + 2 huruf (AA-ZZ) + angka 01-99 + angka 01-99, contoh DMC.AA.02.01. "
                 "Otomatis membuang DMC.TAMP, DMC.TEMP.OVL1, PACK.HPLG.6.")
        excl_txt = st.text_input(
            "LPN yang dikecualikan jika mengandung (pisah koma)", "DMG, CTL",
            help="DMG = barang damage, CTL = catalog. Dikecualikan apa pun statusnya (HOLD atau OK).")

users = list(dict.fromkeys(u.strip() for u in users_txt.splitlines() if u.strip()))
exclude_lpn = [t.strip() for t in excl_txt.split(",") if t.strip()]
st.sidebar.write(f"Task dibagi ke **{len(users)} orang**" if users else "USERKEYOVERRIDE dikosongkan")

try:
    re.compile(res_pattern)
except re.error as e:
    st.sidebar.error(f"Pola lokasi tidak valid: {e}")
    st.stop()
settings = Settings(p1_below=p1, p2_below=p2, wms_priority={1: w1, 2: w2, 3: w3}, users=users,
                    reserve_pattern=res_pattern, exclude_lpn=exclude_lpn)

# ---------------- Upload ----------------
st.subheader("1. Upload data")
st.caption("Kebutuhan replenish = Max Capacity - Available + (RR 13 Week + Qty SO)")
c1, c2, c3, c4 = st.columns(4)
with c1:
    f_bin = st.file_uploader("1. Item and Location (Active BIN)", type=["xlsx"], key="bin")
with c2:
    f_res = st.file_uploader("2. Inventory Balances (Reserve)", type=["xlsx"], key="res")
with c3:
    f_so = st.file_uploader("3. Sales Order", type=["csv", "xlsx"], key="so")
with c4:
    f_rr = st.file_uploader("4. Running Rate Sales (sheet HPL DMC)", type=["xlsx"], key="rr")

bins = res = so = rr = None
so_info = None
if f_bin:
    bins = read_one("Active BIN", "bin", f_bin, "bin")
if f_res:
    res = read_one("Reserve", "res", f_res, "res")
if f_so:
    try:
        so, so_info = _load_so(f_so.getvalue(), f_so.name)
        st.success(f"{f_so.name}: {so_info['rows']:,} baris SO, {so_info['rows_used']:,} baris berstatus dipakai, "
                   f"{so_info['skus']:,} SKU")
    except loaders.LoaderError as e:
        st.error(f"{f_so.name}: {e}")
if f_rr:
    try:
        rr = _load_rr(f_rr.getvalue())
        st.success(f"{f_rr.name} (sheet HPL DMC): {len(rr):,} item, RR 13 Week terbaca")
    except loaders.LoaderError as e:
        st.error(f"{f_rr.name}: {e}")

# ---------------- Preview ----------------
if any(x is not None for x in (bins, res, so, rr)):
    st.subheader("2. Preview data")
    t1, t2, t3, t4 = st.tabs(["Active BIN", "Reserve", "Sales Order", "Running Rate"])
    with t1:
        if bins is not None:
            st.write(f"{len(bins):,} baris (DMC, PICK), {bins['item'].nunique():,} SKU. "
                     f"Max Capacity 0/kosong: {int((bins['cap_max'] <= 0).sum())}")
            st.dataframe(bins.head(100), use_container_width=True)
    with t2:
        if res is not None:
            rx = re.compile(res_pattern)
            lpn_up = res["lpn"].str.upper()
            bad = pd.Series(False, index=res.index)
            for t in exclude_lpn:
                bad |= lpn_up.str.contains(t.upper(), regex=False)
            ok = ((res["status"] == "OK") & (res["lpn"] != "") & (res["available"] > 0) & ~bad
                  & res["location"].str.upper().map(lambda v: bool(rx.fullmatch(v))))
            st.write(f"{len(res):,} baris, {res['item'].nunique():,} SKU. Bisa dipakai sebagai sumber "
                     f"(OK, ber-LPN, Available>0, bukan damage/catalog): {int(ok.sum()):,}")
            st.dataframe(res.head(100), use_container_width=True)
    with t3:
        if so is not None:
            ex = ", ".join(so_info["excluded_status"]) or "-"
            st.write(f"Qty SO dijumlahkan per SKU. Status yang tidak dipakai: {ex}")
            st.dataframe(so.head(100), use_container_width=True)
    with t4:
        if rr is not None:
            st.dataframe(rr.head(100), use_container_width=True)

# ---------------- Generate ----------------
st.subheader("3. Generate replenishment")
ready = bins is not None and res is not None
if not ready:
    st.info("Upload minimal data Active BIN dan Reserve untuk memulai.")
elif so is None or rr is None:
    miss = " dan ".join(n for n, d in (("Sales Order", so), ("Running Rate", rr)) if d is None)
    st.warning(f"{miss} belum diupload, jadi dianggap 0. Kebutuhan hanya Max Capacity - Available.")
if st.button("Generate", type="primary", disabled=not ready):
    with st.spinner("Menghitung..."):
        demand = loaders.build_demand(rr, so) if (rr is not None or so is not None) else None
        st.session_state["result"] = run_replenishment(bins, res, settings, demand)
        st.session_state["template"] = open(TEMPLATE_PATH, "rb").read()

result = st.session_state.get("result")
if result is not None:
    st.subheader("4. Hasil")
    cols = st.columns(len(result.summary))
    for col, (k, v) in zip(cols, result.summary.items()):
        col.metric(k, f"{v:,}")
    tab1, tab2, tab3, tab4, tab5 = st.tabs(["Task WMS", "Pembagian per orang", "Ringkasan SKU", "Exception", "Validasi"])
    with tab1:
        st.dataframe(result.tasks, use_container_width=True)
    with tab2:
        d = result.task_detail
        if len(d) and (d["USERKEYOVERRIDE"] != "").any():
            d = d.assign(QTY=pd.to_numeric(d["QTY"]))
            per_user = (d.groupby("USERKEYOVERRIDE")
                        .agg(Jumlah_Task=("SKU", "size"), Total_Qty=("QTY", "sum"), Jumlah_SKU=("SKU", "nunique"))
                        .reset_index())
            per_prio = d.pivot_table(index="USERKEYOVERRIDE", columns="Prioritas", values="SKU",
                                     aggfunc="size", fill_value=0).reset_index()
            st.caption("Satu SKU dikerjakan satu orang. Jumlah task dibagi seimbang per orang dan per prioritas.")
            st.dataframe(per_user.merge(per_prio, on="USERKEYOVERRIDE"), use_container_width=True)
        else:
            st.info("USERKEYOVERRIDE tidak diisi.")
    with tab3:
        st.dataframe(result.sku_report, use_container_width=True)
    with tab4:
        st.dataframe(result.exceptions, use_container_width=True)
    with tab5:
        st.dataframe(result.validations, use_container_width=True)

    st.subheader("5. Download")
    d1, d2, d3 = st.columns(3)
    try:
        d1.download_button("Excel output WMS (siap upload)", write_wms(result.tasks, st.session_state["template"]),
                           "WMS_Replenishment.xlsx",
                           "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:  # template tidak sesuai
        d1.error(f"Gagal membuat file WMS: {e}")
    d2.download_button("Laporan hasil replenishment", report_book(result), "Laporan_Replenishment.xlsx",
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    d3.download_button("Laporan exception & validasi", exception_book(result), "Laporan_Exception.xlsx",
                       "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
