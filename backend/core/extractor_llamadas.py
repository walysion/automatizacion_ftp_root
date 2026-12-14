import os
import io
import time
import logging
import urllib3
import requests
import pandas as pd
from datetime import datetime, timedelta
from sqlalchemy import create_engine, text

# Silenciamos advertencias de certificados SSL autofirmados en Vicidial
urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

DB_USER = os.getenv('DB_USER', 'etl_admin')
DB_PASS = os.getenv('DB_PASSWORD', 'etl_password_segura_2026')
DB_HOST = os.getenv('DB_HOST', 'db')
DB_PORT = os.getenv('DB_PORT', '5432')
DB_NAME = os.getenv('DB_NAME', 'central_etl_db')
POSTGRES_URI = f"postgresql://{DB_USER}:{DB_PASS}@{DB_HOST}:{DB_PORT}/{DB_NAME}"
engine = create_engine(POSTGRES_URI)

def log_print(msg, type="info"):
    print(f"[ROBOT LLAMADAS] {msg}")
    if type == "error":
        logging.error(msg)
    else:
        logging.info(msg)

def asegurar_tablas_llamadas():
    with engine.begin() as conn:
        # Tabla para credenciales de Vicidial Admin (editable desde el Frontend)
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS vicidial_admin_configs (
                id SERIAL PRIMARY KEY,
                url TEXT NOT NULL,
                username TEXT NOT NULL,
                password TEXT NOT NULL
            )
        """))
        # Tabla para guardar las llamadas reales de Vicidial
        conn.execute(text("""
            CREATE TABLE IF NOT EXISTS llamadas_raw (
                call_date TEXT,
                phone_number_dialed TEXT,
                vendor_lead_code TEXT,
                campaign_id TEXT,
                usuario TEXT,
                length_in_sec INTEGER
            )
        """))

def limpiar_telefono(val):
    if pd.isna(val):
        return "000000000"
    s = str(val).strip()
    if s.endswith(".0"):
        s = s[:-2]
    digitos = "".join(c for c in s if c.isdigit())
    if not digitos or set(digitos) == {"0"}:
        return "000000000"
    return digitos[-9:].zfill(9)

def tarea_recolector_llamadas(start_date=None, end_date=None):
    """
    Descarga el Export Calls Report directo desde Vicidial Admin (sin Selenium),
    con 3 reintentos ante fallos de red/energía, y guarda la duración real en llamadas_raw.
    """
    if not start_date or not end_date:
        ayer = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
        start_date = ayer
        end_date = ayer

    asegurar_tablas_llamadas()

    try:
        with engine.connect() as conn:
            res = conn.execute(text("SELECT url, username, password FROM vicidial_admin_configs LIMIT 1")).fetchone()
            if not res:
                return False, "❌ Faltan credenciales de Vicidial Admin. Configúralas en el panel."
            admin_url, admin_user, admin_pass = res[0], res[1], res[2]
    except Exception as e:
        return False, f"❌ Error leyendo credenciales de Vicidial Admin: {e}"

    if not admin_url or not admin_user or not admin_pass:
        return False, "❌ Faltan credenciales de Vicidial Admin. Configúralas en el panel."

    # Aseguramos que apunte al endpoint directo de exportación
    if "admin.php" in admin_url:
        export_url = admin_url.replace("admin.php", "call_report_export.php")
    elif not admin_url.endswith("call_report_export.php"):
        export_url = admin_url.rstrip("/") + "/call_report_export.php"
    else:
        export_url = admin_url

    # Parámetros exactos del formulario Export Calls Report de Vicidial
    payload = {
        "query_date": start_date,
        "query_date_D": start_date,
        "query_date_T": "00:00:00",
        "end_date": end_date,
        "end_date_D": end_date,
        "end_date_T": "23:59:59",
        "date_field": "call_date",
        "header_row": "YES",
        "rec_fields": "NONE",
        "custom_fields": "NO",
        "call_notes": "NO",
        "export_fields": "STANDARD",
        "campaign[]": "---ALL---",
        "group[]": "---ALL---",
        "list_id[]": "---ALL---",
        "status[]": "---ALL---",
        "user_group[]": "---ALL---",
        "run_export": "1",
        "SUBMIT": "SUBMIT"
    }

    max_reintentos = 3
    texto = ""

    for intento in range(1, max_reintentos + 1):
        try:
            log_print(f"Descargando llamadas reales ({start_date} al {end_date}) [Intento {intento}/{max_reintentos}]...")
            resp = requests.post(
                export_url,
                data=payload,
                auth=(admin_user, admin_pass),
                verify=False,
                timeout=120
            )

            if resp.status_code == 401:
                return False, "❌ Credenciales de Vicidial Admin incorrectas (Error 401)."

            if resp.status_code == 200:
                texto = resp.text.strip()
                break

            log_print(f"⚠️ Vicidial respondió con HTTP {resp.status_code}. Reintentando en {intento * 10}s...", "error")
        except Exception as e:
            log_print(f"⚠️ Fallo de red en intento {intento}: {e}. Reintentando en {intento * 10}s...", "error")

        if intento < max_reintentos:
            time.sleep(intento * 10)
    else:
        return False, "❌ No se pudo conectar a Vicidial Admin tras 3 intentos."

    try:
        # Si Vicidial devolvió HTML o vacío, no hubo llamadas en el rango
        if not texto or texto.startswith("<html") or "call_date" not in texto[:200]:
            log_print("⚠️ Vicidial no devolvió filas de llamadas para este rango.")
            return True, "Sin llamadas registradas en el rango."

        df = pd.read_csv(io.StringIO(texto), sep="\t", dtype=str, on_bad_lines="skip")
        if df.empty:
            return True, "Reporte vacío."

        # Normalizamos nombres de columnas por seguridad
        df.columns = [str(c).strip().lower() for c in df.columns]

        df_clean = pd.DataFrame()
        df_clean["call_date"] = pd.to_datetime(df["call_date"], errors="coerce").dt.strftime("%Y-%m-%d %H:%M:%S")
        df_clean["phone_number_dialed"] = df["phone_number_dialed"].apply(limpiar_telefono)
        df_clean["vendor_lead_code"] = (
            df["vendor_lead_code"]
            .fillna("")
            .astype(str)
            .str.replace(r"\.0$", "", regex=True)
            .str.strip()
        )
        df_clean["campaign_id"] = df["campaign_id"].fillna("").astype(str).str.strip()
        df_clean["usuario"] = df["user"].fillna("").astype(str).str.strip()
        df_clean["length_in_sec"] = pd.to_numeric(df["length_in_sec"], errors="coerce").fillna(0).astype(int)

        # Filtramos filas sin fecha válida y nos quedamos con duración >= 0
        df_clean = df_clean.dropna(subset=["call_date"])

        # Reemplazo atómico (idempotente): si se corta la luz o se reintenta, nunca duplica
        with engine.begin() as conn:
            conn.execute(
                text("DELETE FROM llamadas_raw WHERE call_date >= :ini AND call_date <= :fin"),
                {"ini": f"{start_date} 00:00:00", "fin": f"{end_date} 23:59:59"}
            )
            df_clean.to_sql("llamadas_raw", conn, if_exists="append", index=False)

        msg = f"✅ {len(df_clean):,} llamadas guardadas en llamadas_raw ({start_date} al {end_date})."
        log_print(msg)
        return True, msg

    except Exception as e:
        log_print(f"Error procesando reporte de llamadas: {e}", "error")
        return False, f"❌ Error procesando reporte de llamadas: {str(e)}"