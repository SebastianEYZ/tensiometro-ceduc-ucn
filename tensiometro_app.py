"""Tensiómetro - Pacientes y mediciones (Tkinter + pyserial/HID + SQLite).

Uso:  py tensiometro_app.py
Requiere: py -m pip install -r requirements.txt (tkinter y sqlite3 ya vienen con Python)

- Pestaña "Pacientes": ficha de ingreso (identificación, contacto, previsión,
  contacto de emergencia, antecedentes clínicos y consentimiento).
- Pestaña "Medición": lee el tensiómetro (o simula) y guarda cada medición
  asociada al paciente activo.

Todo se guarda localmente en tensiometro.db (misma carpeta del programa).
"""
import csv
import json
import queue
import random
import re
import shutil
import sqlite3
import sys
import threading
import time
import tkinter as tk
import unicodedata
from contextlib import contextmanager
from datetime import date, datetime
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

try:
    import serial
    from serial.tools import list_ports
except ImportError:
    serial = None
    list_ports = None

try:
    from pywinusb import hid as hid_win
except ImportError:
    hid_win = None

BAUDIOS = [9600, 19200, 38400, 57600, 115200]
CONGELADO = getattr(sys, "frozen", False)
CARPETA = Path(sys.executable).resolve().parent if CONGELADO else Path(__file__).resolve().parent
RECURSOS = Path(getattr(sys, "_MEIPASS", CARPETA))
ARCHIVO_LOG = CARPETA / "datos_tensiometro.txt"
ARCHIVO_DB = CARPETA / "tensiometro.db"
ARCHIVO_CONFIG = CARPETA / "tensiometro_config.json"
ARCHIVO_ESTADO = CARPETA / "estado_ui.txt"
LOGO = RECURSOS / "assets" / "logo_ceduc_ucn.png"
LOG_MAX_BYTES = 1_000_000
LOG_COPIAS = 3

SEXOS = ["Femenino", "Masculino", "Otro / No informa"]
ESTADOS_CIVILES = ["Soltero/a", "Casado/a", "Conviviente civil", "Separado/a", "Divorciado/a", "Viudo/a"]
DOCUMENTOS = ["RUT", "Pasaporte", "Otro"]
PREVISIONES = ["FONASA", "ISAPRE", "Capredena / Dipreca", "Particular", "Sin previsión", "Otra"]
TRAMOS = ["", "A", "B", "C", "D"]
BRAZOS = ["Izquierdo", "Derecho"]
POSICIONES = ["Sentado", "Acostado", "De pie"]
ANTECEDENTES = ["Hipertensión arterial", "Diabetes", "Cardiopatía", "Enfermedad renal",
                "Dislipidemia", "Tabaquismo", "Obesidad", "Accidente cerebrovascular"]

# Campos de texto simple que van directo a la base de datos
CAMPOS_TEXTO = ["nombres", "apellido_paterno", "apellido_materno", "sexo", "nacionalidad",
                "estado_civil", "ocupacion", "telefono", "correo", "direccion", "comuna",
                "prevision", "prevision_detalle", "tramo", "emergencia_nombre",
                "emergencia_parentesco", "emergencia_telefono", "antecedentes_otros"]
CAMPOS_LARGOS = {"motivo_consulta": "Motivo de consulta", "alergias": "Alergias",
                 "medicamentos": "Medicamentos habituales", "observaciones": "Observaciones"}

RE_SYS = re.compile(r"(?:SYS|SIS|SISTOLICA)\s*[:=]?\s*(\d{2,3})", re.I)
RE_DIA = re.compile(r"(?:DIA|DIAS|DIASTOLICA)\s*[:=]?\s*(\d{2,3})", re.I)
RE_PUL = re.compile(r"(?:PUL|PULSE|PULSO|HR|BPM)\s*[:=]?\s*(\d{2,3})", re.I)
RE_CORREO = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
RE_TELEFONO = re.compile(r"^\+?[\d\s\-()]{8,18}$")
RE_LECTURA = re.compile(
    r"(?:SYS|SIS|SISTOLICA)\s*[:=]?\s*\d{2,3}"
    r"[^\r\n]*?(?:DIA|DIAS|DIASTOLICA)\s*[:=]?\s*\d{2,3}"
    r"(?:[^\r\n]*?(?:PUL|PULSE|PULSO|HR|BPM)\s*[:=]?\s*\d{2,3})?",
    re.I,
)

VID_CONTEC08A = 0x0483
PID_CONTEC08A = 0x5750
CMD_PING_HID = (0x40, 0x8F, 0xFF, 0xFE, 0xFD, 0xFC)
CMD_CONSULTAR_HID = (0x42, 0x8F, 0xFF, 0xFE, 0xFD, 0xFC)
CMD_DESCARGAR_HID = (0x43, 0x41, 0x01, 0x04, 0x02)


def dispositivos_hid():
    if hid_win is None:
        return []
    filtro = hid_win.HidDeviceFilter(vendor_id=VID_CONTEC08A, product_id=PID_CONTEC08A)
    return filtro.get_devices()


def comando_hid(cmd):
    """Arma un reporte de salida HID de 65 bytes (ID 0 + 64 bytes)."""
    return bytes((0, *cmd)) + bytes(64 - len(cmd))


def decodificar_registro_hid(buf):
    """Decodifica un reporte HID del CONTEC08A; None si no es una medición válida."""
    if len(buf) < 15:
        return None
    b = buf[1:]
    if not (b[0] & 0x80):  # los registros de datos llevan el bit alto; 0x80 y 0x82 son válidos
        return None
    sis, dia, pul, mapa = b[2], b[3] & 0x7F, b[4] & 0x7F, b[5] & 0x7F
    if not (50 <= sis <= 300 and 30 <= dia <= 200 and dia < sis):
        return None
    try:
        fecha = datetime(2000 + (b[6] & 0x7F), b[7] & 0x7F, b[9] & 0x7F,
                         b[10] & 0x7F, b[11] & 0x7F)
    except ValueError:
        return None
    return {
        "sistolica": sis,
        "diastolica": dia,
        "pulso": pul if 30 <= pul <= 250 else None,
        "mapa": mapa,
        "fecha": fecha.strftime("%Y-%m-%d %H:%M:00"),
        "hid_key": bytes(buf[:15]).hex(),
    }


def argumentos_registrar(medicion):
    """Convierte el evento 'medicion' en los argumentos de App.registrar."""
    return {
        "sis": medicion["sistolica"],
        "dia": medicion["diastolica"],
        "pul": medicion["pulso"],
        "fecha": medicion.get("fecha"),
        "hid_key": medicion.get("hid_key"),
    }


# ======================= utilidades =======================
def parsear(texto):
    """Devuelve (sys, dia, pul) o None si el texto no tiene una medición válida."""
    m_s, m_d = RE_SYS.search(texto), RE_DIA.search(texto)
    if not (m_s and m_d):
        return None
    m_p = RE_PUL.search(texto)
    sis, dia = int(m_s.group(1)), int(m_d.group(1))
    pul = int(m_p.group(1)) if m_p else None
    if not (50 <= sis <= 300 and 30 <= dia <= 200 and dia < sis):
        return None
    if pul is not None and not (30 <= pul <= 250):
        pul = None
    return sis, dia, pul


def clasificar(sis, dia):
    """Categoría referencial (no es un diagnóstico médico)."""
    if sis >= 180 or dia >= 120:
        return "Crisis hipertensiva", "#b71c1c"
    if sis >= 140 or dia >= 90:
        return "Hipertensión nivel 2", "#d84315"
    if sis >= 130 or dia >= 80:
        return "Hipertensión nivel 1", "#ef6c00"
    if sis >= 120:
        return "Elevada", "#f9a825"
    if sis < 90 or dia < 60:
        return "Baja", "#1565c0"
    return "Normal", "#2e7d32"


def validar_rut(texto):
    """Valida el dígito verificador. Devuelve el RUT formateado (12.345.678-5) o None."""
    r = re.sub(r"[^0-9kK]", "", texto).upper()
    if len(r) < 2 or not r[:-1].isdigit():
        return None
    cuerpo, dv = r[:-1], r[-1]
    suma, mult = 0, 2
    for d in reversed(cuerpo):
        suma += int(d) * mult
        mult = 2 if mult == 7 else mult + 1
    resto = 11 - suma % 11
    esperado = "0" if resto == 11 else "K" if resto == 10 else str(resto)
    if dv != esperado:
        return None
    return f"{int(cuerpo):,}".replace(",", ".") + "-" + dv


def parsear_fecha(texto):
    """Acepta dd-mm-aaaa o dd/mm/aaaa. Devuelve date o None."""
    try:
        return datetime.strptime(texto.strip().replace("/", "-"), "%d-%m-%Y").date()
    except ValueError:
        return None


def calcular_edad(nacimiento, hoy=None):
    hoy = hoy or date.today()
    return hoy.year - nacimiento.year - ((hoy.month, hoy.day) < (nacimiento.month, nacimiento.day))


def a_numero(texto):
    try:
        return float(texto.replace(",", "."))
    except ValueError:
        return None


def ahora_db():
    """Fecha y hora en ISO 8601, ordenable alfabéticamente."""
    return f"{datetime.now():%Y-%m-%d %H:%M:%S}"


def normalizar_fecha_db(texto):
    """Convierte fechas antiguas DD-MM-AAAA a ISO. Devuelve None si no aplica."""
    if not texto:
        return None
    for formato in ("%Y-%m-%d %H:%M:%S", "%d-%m-%Y %H:%M:%S", "%Y-%m-%d", "%d-%m-%Y"):
        try:
            return datetime.strptime(texto.strip(), formato).strftime("%Y-%m-%d %H:%M:%S")
        except ValueError:
            continue
    return None


def formatear_fecha_db(texto, con_hora=True):
    """Muestra una fecha ISO (o antigua) en formato local dd-mm-aaaa."""
    iso = normalizar_fecha_db(texto)
    if iso is None:
        return texto or ""
    formato = "%d-%m-%Y %H:%M:%S" if con_hora else "%d-%m-%Y"
    return datetime.strptime(iso, "%Y-%m-%d %H:%M:%S").strftime(formato)


def extraer_lecturas(texto):
    """Devuelve (lecturas completas, texto sin consumir) de un bloque recibido."""
    lecturas, fin = [], 0
    for m in RE_LECTURA.finditer(texto):
        lectura = parsear(m.group(0))
        if lectura:
            lecturas.append(lectura)
            fin = m.end()
    return lecturas, (texto[fin:].lstrip("\r\n") if lecturas else texto)


def cargar_config():
    try:
        with open(ARCHIVO_CONFIG, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def guardar_config(datos):
    try:
        with open(ARCHIVO_CONFIG, "w", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False, indent=2)
    except OSError:
        pass


def valor_autoconectar(cfg):
    valor = cfg.get("autoconectar", True)
    if isinstance(valor, str):
        return valor.strip().lower() in {"1", "true", "sí", "si", "yes", "on"}
    return bool(valor)


# ======================= base de datos =======================
@contextmanager
def transaccion():
    con = sqlite3.connect(ARCHIVO_DB)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    try:
        yield con
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def iniciar_db():
    with transaccion() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS pacientes (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            n_ficha TEXT UNIQUE,
            fecha_ingreso TEXT NOT NULL,
            doc_tipo TEXT NOT NULL,
            doc_numero TEXT NOT NULL,
            nombres TEXT NOT NULL,
            apellido_paterno TEXT NOT NULL,
            apellido_materno TEXT,
            fecha_nacimiento TEXT NOT NULL,
            sexo TEXT, nacionalidad TEXT, estado_civil TEXT, ocupacion TEXT,
            telefono TEXT, correo TEXT, direccion TEXT, comuna TEXT,
            prevision TEXT, prevision_detalle TEXT, tramo TEXT,
            emergencia_nombre TEXT, emergencia_parentesco TEXT, emergencia_telefono TEXT,
            motivo_consulta TEXT, alergias TEXT, medicamentos TEXT,
            antecedentes TEXT, antecedentes_otros TEXT,
            peso_kg REAL, talla_cm REAL, observaciones TEXT,
            consentimiento INTEGER NOT NULL DEFAULT 0,
            UNIQUE (doc_tipo, doc_numero)
        );
        CREATE TABLE IF NOT EXISTS mediciones (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            paciente_id INTEGER NOT NULL REFERENCES pacientes(id),
            fecha TEXT NOT NULL,
            sistolica INTEGER NOT NULL,
            diastolica INTEGER NOT NULL,
            pulso INTEGER,
            categoria TEXT,
            brazo TEXT,
            posicion TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_mediciones_paciente_fecha
            ON mediciones(paciente_id, fecha);
        PRAGMA user_version = 1;
        """)
        migrar_fechas(con)
        migrar_hid_key(con)


def migrar_hid_key(con):
    columnas = {f[1] for f in con.execute("PRAGMA table_info(mediciones)")}
    if "hid_key" not in columnas:
        con.execute("ALTER TABLE mediciones ADD COLUMN hid_key TEXT")


def migrar_fechas(con):
    """Normaliza a ISO las fechas guardadas por versiones anteriores."""
    for tabla, columna in (("pacientes", "fecha_ingreso"), ("mediciones", "fecha")):
        filas = con.execute(f"SELECT id, {columna} FROM {tabla} WHERE {columna} IS NOT NULL").fetchall()
        for fila in filas:
            iso = normalizar_fecha_db(fila[columna])
            if iso and iso != fila[columna]:
                con.execute(f"UPDATE {tabla} SET {columna} = ? WHERE id = ?", (iso, fila["id"]))


def insertar_paciente(datos):
    datos = dict(datos, fecha_ingreso=ahora_db())
    cols = ", ".join(datos)
    marcas = ", ".join("?" for _ in datos)
    with transaccion() as con:
        pid = con.execute(f"INSERT INTO pacientes ({cols}) VALUES ({marcas})", list(datos.values())).lastrowid
        con.execute("UPDATE pacientes SET n_ficha = ? WHERE id = ?", (f"F-{pid:06d}", pid))
    return pid


def actualizar_paciente(pid, datos):
    sets = ", ".join(f"{k} = ?" for k in datos)
    with transaccion() as con:
        con.execute(f"UPDATE pacientes SET {sets} WHERE id = ?", list(datos.values()) + [pid])


def obtener_paciente(pid):
    with transaccion() as con:
        return con.execute("SELECT * FROM pacientes WHERE id = ?", (pid,)).fetchone()


def sin_tildes(texto):
    """Minúsculas y sin tildes, para buscar 'perez' y encontrar 'Pérez'."""
    base = unicodedata.normalize("NFD", texto.lower())
    return "".join(c for c in base if unicodedata.category(c) != "Mn")


def buscar_pacientes(texto):
    clave = sin_tildes(texto.strip())
    with transaccion() as con:
        filas = con.execute("""
            SELECT id, n_ficha, nombres, apellido_paterno, apellido_materno, doc_tipo, doc_numero
            FROM pacientes ORDER BY apellido_paterno, nombres""").fetchall()
    return [r for r in filas if clave in sin_tildes(
        f"{r['nombres']} {r['apellido_paterno']} {r['apellido_materno'] or ''} {r['doc_numero']} {r['n_ficha']}")]


def insertar_medicion(pid, sis, dia, pul, categoria, brazo, posicion, fecha=None, hid_key=None):
    with transaccion() as con:
        con.execute("""INSERT INTO mediciones
            (paciente_id, fecha, sistolica, diastolica, pulso, categoria, brazo, posicion, hid_key)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (pid, fecha or ahora_db(), sis, dia, pul, categoria, brazo, posicion, hid_key))


def medicion_existente(pid, sis, dia, pul, fecha, hid_key=None):
    with transaccion() as con:
        if hid_key:
            return con.execute("""SELECT 1 FROM mediciones
                WHERE paciente_id = ? AND hid_key = ? LIMIT 1""",
                               (pid, hid_key)).fetchone() is not None
        return con.execute("""SELECT 1 FROM mediciones
            WHERE paciente_id = ? AND fecha = ? AND sistolica = ? AND diastolica = ?
              AND (pulso = ? OR (pulso IS NULL AND ? IS NULL)) LIMIT 1""",
                           (pid, fecha, sis, dia, pul, pul)).fetchone() is not None


def listar_mediciones(pid):
    with transaccion() as con:
        return con.execute("""SELECT id, fecha, sistolica, diastolica, pulso, categoria, brazo, posicion
                              FROM mediciones WHERE paciente_id = ? ORDER BY fecha DESC, id DESC""",
                           (pid,)).fetchall()


def obtener_medicion(mid):
    with transaccion() as con:
        return con.execute("SELECT * FROM mediciones WHERE id = ?", (mid,)).fetchone()


def actualizar_medicion(mid, sis, dia, pul, brazo, posicion):
    cat, _color = clasificar(sis, dia)
    with transaccion() as con:
        con.execute("""UPDATE mediciones
                       SET sistolica = ?, diastolica = ?, pulso = ?, categoria = ?, brazo = ?, posicion = ?
                       WHERE id = ?""", (sis, dia, pul, cat, brazo, posicion, mid))


def eliminar_medicion(mid):
    with transaccion() as con:
        con.execute("DELETE FROM mediciones WHERE id = ?", (mid,))


def eliminar_paciente(pid):
    with transaccion() as con:
        con.execute("DELETE FROM mediciones WHERE paciente_id = ?", (pid,))
        con.execute("DELETE FROM pacientes WHERE id = ?", (pid,))


def nombre_completo(r):
    return " ".join(x for x in (r["nombres"], r["apellido_paterno"], r["apellido_materno"]) if x)


# ======================= lectura del tensiómetro =======================
class Lector(threading.Thread):
    """Lee del puerto serie, del HID CONTEC08A o simula; envía eventos a una cola."""

    def __init__(self, q, puerto, baud, simular, modo="serie"):
        super().__init__(daemon=True)
        self.q, self.puerto, self.baud, self.simular, self.modo = q, puerto, baud, simular, modo
        self.parar = threading.Event()

    def run(self):
        try:
            if self.simular:
                self._simular()
            elif self.modo == "hid":
                self._hid()
            else:
                self._serial()
        except Exception as e:  # puerto ocupado, cable desconectado, etc.
            self.q.put(("error", str(e)))
        finally:
            self.q.put(("fin", None))

    def _serial(self):
        with serial.Serial(self.puerto, self.baud, timeout=0.3) as s:
            self.q.put(("estado", f"Conectado a {self.puerto} ({self.baud} baudios)"))
            while not self.parar.is_set():
                datos = s.read(256)
                if datos:
                    self.q.put(("datos", datos))

    def _hid(self):
        if hid_win is None:
            raise RuntimeError("Falta pywinusb: py -m pip install pywinusb")
        dispositivos = dispositivos_hid()
        if not dispositivos:
            raise RuntimeError("No se detectó el CONTEC08A por HID")
        d = dispositivos[0]
        reportes = []

        def registrar_reporte(datos):
            reportes.append(bytes(datos))

        d.open()
        try:
            d.set_raw_data_handler(registrar_reporte)
            self.q.put(("estado", "Conectado al CONTEC08A por HID (sondeo continuo)"))

            def enviar(cmd, espera=0.9):
                antes = len(reportes)
                d.send_output_report(list(comando_hid(cmd)))
                self.parar.wait(espera)
                return reportes[antes:]

            def descargar():
                reportes.clear()
                enviar(CMD_DESCARGAR_HID)
                esperados = None
                inicio = time.monotonic()
                while not self.parar.is_set() and time.monotonic() - inicio < 20:
                    if esperados is None and len(reportes) >= 2 and len(reportes[1]) > 5:
                        esperados = 2 + (reportes[1][5] & 0x7F)
                    if esperados and len(reportes) >= esperados:
                        break
                    self.parar.wait(0.1)
                return reportes[2:esperados or len(reportes)]

            enviar(CMD_PING_HID)
            enviar(CMD_PING_HID)
            enviar(CMD_CONSULTAR_HID)
            vistos = set()
            while not self.parar.is_set():
                for r in descargar():
                    reg = decodificar_registro_hid(r)
                    if reg is None or reg["hid_key"] in vistos:
                        continue
                    vistos.add(reg["hid_key"])
                    texto = f"SYS:{reg['sistolica']} DIA:{reg['diastolica']}"
                    if reg["pulso"] is not None:
                        texto += f" PUL:{reg['pulso']}"
                    texto += "\r\n"
                    self.q.put(("estado", f"Registro {reg['fecha']}: {reg['sistolica']}/"
                                          f"{reg['diastolica']} ({reg['pulso'] or '--'} lpm)"))
                    self.q.put(("raw", texto.encode("ascii")))
                    self.q.put(("medicion", {"sistolica": reg["sistolica"],
                                             "diastolica": reg["diastolica"],
                                             "pulso": reg["pulso"],
                                             "fecha": reg["fecha"],
                                             "hid_key": reg["hid_key"]}))
                if self.parar.wait(1):
                    break
                if self.parar.is_set():
                    break
                enviar(CMD_CONSULTAR_HID)
        finally:
            d.close()

    def _simular(self):
        self.q.put(("estado", "Simulación activa: llega una medición cada 3 s"))
        while not self.parar.wait(3):
            sis = random.randint(105, 160)
            dia = random.randint(65, 100)
            pul = random.randint(58, 95)
            msg = f"SYS:{sis} DIA:{dia} PUL:{pul}\r\n".encode()
            mitad = len(msg) // 2  # en dos pedazos, como puede pasar con un equipo real
            self.q.put(("datos", msg[:mitad]))
            if self.parar.wait(0.3):
                break
            self.q.put(("datos", msg[mitad:]))


class EditarMedicion(tk.Toplevel):
    def __init__(self, parent, medicion, callback):
        super().__init__(parent)
        self.title("Editar medición")
        self.transient(parent)
        self.grab_set()
        self.resizable(False, False)
        self.callback, self.mid = callback, medicion["id"]

        marco = ttk.Frame(self, padding=12)
        marco.pack(fill="both", expand=True)
        self.vars = {}
        campos = (("sistolica", "Sistólica (mmHg)", medicion["sistolica"]),
                  ("diastolica", "Diastólica (mmHg)", medicion["diastolica"]),
                  ("pulso", "Pulso (lpm)", medicion["pulso"] if medicion["pulso"] is not None else ""))
        for fila, (clave, etiqueta, valor) in enumerate(campos):
            ttk.Label(marco, text=etiqueta).grid(row=fila, column=0, sticky="e", padx=(0, 6), pady=4)
            var = tk.StringVar(value=str(valor))
            ttk.Entry(marco, textvariable=var, width=12).grid(row=fila, column=1, sticky="w", pady=4)
            self.vars[clave] = var
        ttk.Label(marco, text="Brazo").grid(row=3, column=0, sticky="e", padx=(0, 6), pady=4)
        self.brazo = ttk.Combobox(marco, values=BRAZOS, state="readonly", width=16)
        self.brazo.set(medicion["brazo"] or BRAZOS[0])
        self.brazo.grid(row=3, column=1, sticky="w", pady=4)
        ttk.Label(marco, text="Posición").grid(row=4, column=0, sticky="e", padx=(0, 6), pady=4)
        self.pos = ttk.Combobox(marco, values=POSICIONES, state="readonly", width=16)
        self.pos.set(medicion["posicion"] or POSICIONES[0])
        self.pos.grid(row=4, column=1, sticky="w", pady=4)

        botones = ttk.Frame(marco)
        botones.grid(row=5, column=0, columnspan=2, pady=(12, 0))
        ttk.Button(botones, text="Guardar", command=self.aceptar).pack(side="left", padx=(0, 6))
        ttk.Button(botones, text="Cancelar", command=self.destroy).pack(side="left")

    def aceptar(self):
        try:
            sis = int(self.vars["sistolica"].get())
            dia = int(self.vars["diastolica"].get())
            texto_pulso = self.vars["pulso"].get().strip()
            pul = int(texto_pulso) if texto_pulso else None
        except ValueError:
            messagebox.showerror("Datos", "Los valores deben ser números enteros.", parent=self)
            return
        if not (50 <= sis <= 300 and 30 <= dia <= 200 and dia < sis):
            messagebox.showerror("Datos", "Valores de presión fuera de rango.", parent=self)
            return
        if pul is not None and not (30 <= pul <= 250):
            messagebox.showerror("Datos", "Pulso fuera de rango.", parent=self)
            return
        self.callback(self.mid, sis, dia, pul, self.brazo.get(), self.pos.get())
        self.destroy()


# ======================= interfaz =======================
class App(tk.Tk):
    def __init__(self):
        super().__init__()
        iniciar_db()
        self.cfg = cargar_config()
        self.title("CEDUC UCN - Tensiómetro")
        self.geometry("1000x830")
        self.minsize(900, 730)

        self.q = queue.Queue()
        self.lector = None
        self.buffer = bytearray()
        self.simulando = False
        self.ultima_guardada = None
        self.paciente_id = None      # paciente activo para las mediciones
        self.paciente_ficha = ""
        self.edicion_id = None       # paciente que se está editando (None = nuevo)

        self.v = {}                  # variables de texto del formulario
        self.t = {}                  # cuadros de texto largo
        self.ant = {}                # checkboxes de antecedentes
        self.var_consent = tk.BooleanVar()
        self.var_edad = tk.StringVar(value="--")
        self.var_imc = tk.StringVar(value="--")
        self.var_ficha = tk.StringVar(value="Paciente nuevo — la ficha se asigna al guardar")
        self.var_busqueda = tk.StringVar()
        self.var_paciente = tk.StringVar()
        self.var_simular = tk.BooleanVar(value=self.cfg.get("simular", serial is None))
        self.var_hid = tk.BooleanVar(value=self.cfg.get("hid", bool(dispositivos_hid())))
        self.var_hex = tk.BooleanVar(value=False)
        self.var_estado = tk.StringVar(value="Listo")
        self.var_ultima_fecha = tk.StringVar(value="Sin medición todavía")

        self._crear_menu()
        self._crear_encabezado()
        ttk.Label(self, textvariable=self.var_estado, relief="sunken", anchor="w").pack(fill="x", side="bottom")
        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=6, pady=6)
        tab_pac, tab_med = ttk.Frame(self.nb), ttk.Frame(self.nb)
        self.nb.add(tab_pac, text="  Pacientes  ")
        self.nb.add(tab_med, text="  Medición  ")
        self._crear_tab_pacientes(tab_pac)
        self._crear_tab_medicion(tab_med)

        self.cargar_lista()
        hijos = self.tree_pac.get_children()
        if len(hijos) == 1:
            self.tree_pac.selection_set(hijos[0])
            self.al_seleccionar_paciente()
        else:
            self._mostrar_paciente_activo()
        self.actualizar_puertos()
        self.aplicar_config()
        if valor_autoconectar(self.cfg) and not self.var_simular.get():
            self.after(300, self._autoconectar)
        self.protocol("WM_DELETE_WINDOW", self.cerrar)
        self.after(100, self.procesar_cola)

    # ---------- encabezado y menú ----------
    def _crear_menu(self):
        menu = tk.Menu(self)
        self.config(menu=menu)
        archivo = tk.Menu(menu, tearoff=0)
        archivo.add_command(label="Respaldar base de datos", command=self.respaldar_db)
        archivo.add_command(label="Exportar todos los datos a CSV", command=self.exportar_todo_csv)
        archivo.add_separator()
        archivo.add_command(label="Salir", command=self.cerrar)
        menu.add_cascade(label="Archivo", menu=archivo)

    def _crear_encabezado(self):
        barra = ttk.Frame(self)
        barra.pack(fill="x", padx=6, pady=(6, 2))
        self.imagen_logo = None
        if LOGO.exists():
            try:
                img = tk.PhotoImage(file=str(LOGO))
                factor = max(1, img.width() // 80)
                self.imagen_logo = img.subsample(factor, factor)
                ttk.Label(barra, image=self.imagen_logo).pack(side="left")
            except tk.TclError:
                self.imagen_logo = None
        if self.imagen_logo is None:
            ttk.Label(barra, text="CEDUC UCN", font=("Segoe UI", 16, "bold"),
                      foreground="#0b5c8a").pack(side="left", padx=8)
        ttk.Label(barra, text="Tensiómetro — Registro de pacientes y mediciones",
                  font=("Segoe UI", 14, "bold")).pack(side="left", padx=12)

    def aplicar_config(self):
        baud = str(self.cfg.get("baud", 9600))
        if baud in [str(b) for b in BAUDIOS]:
            self.cmb_baud.set(baud)
        brazo = self.cfg.get("brazo")
        if brazo in BRAZOS:
            self.cmb_brazo.set(brazo)
        pos = self.cfg.get("posicion")
        if pos in POSICIONES:
            self.cmb_pos.set(pos)
        puerto = self.cfg.get("puerto")
        if puerto:
            dispositivo = str(puerto).split(" - ")[0].strip()
            coincide = next((v for v in self.cmb_puerto["values"]
                             if v == dispositivo or v.startswith(dispositivo + " - ")), None)
            if coincide:
                self.cmb_puerto.set(coincide)

    def config_actual(self):
        return {
            "baud": int(self.cmb_baud.get() or 9600),
            "puerto": self.cmb_puerto.get(),
            "brazo": self.cmb_brazo.get(),
            "posicion": self.cmb_pos.get(),
            "simular": self.var_simular.get(),
            "hid": self.var_hid.get(),
            "autoconectar": valor_autoconectar(self.cfg),
        }

    # ---------- pestaña pacientes ----------
    def _crear_tab_pacientes(self, tab):
        izq = ttk.LabelFrame(tab, text="Buscar paciente")
        izq.pack(side="left", fill="y", padx=6, pady=6)
        ttk.Label(izq, text="Nombre, documento o N° ficha:").pack(anchor="w", padx=6, pady=(6, 0))
        ent = ttk.Entry(izq, textvariable=self.var_busqueda, width=34)
        ent.pack(padx=6, pady=4)
        self.var_busqueda.trace_add("write", lambda *a: self.cargar_lista())
        self.tree_pac = ttk.Treeview(izq, columns=("ficha", "nombre", "doc"), show="headings", height=22)
        for c, t, w in (("ficha", "Ficha", 70), ("nombre", "Nombre", 170), ("doc", "Documento", 100)):
            self.tree_pac.heading(c, text=t)
            self.tree_pac.column(c, width=w)
        self.tree_pac.pack(fill="y", expand=True, padx=6, pady=6)
        self.tree_pac.bind("<<TreeviewSelect>>", self.al_seleccionar_paciente)

        der = ttk.Frame(tab)
        der.pack(side="left", fill="both", expand=True, padx=6, pady=6)
        barra = ttk.Frame(der)
        barra.pack(fill="x", pady=(0, 6))
        ttk.Button(barra, text="Nuevo paciente", command=self.nuevo).pack(side="left", padx=(0, 6))
        ttk.Button(barra, text="Guardar", command=self.guardar).pack(side="left", padx=(0, 6))
        ttk.Button(barra, text="Usar para medición →", command=self.usar_para_medicion).pack(side="left")
        ttk.Button(barra, text="Eliminar", command=self.eliminar_paciente).pack(side="left", padx=(6, 0))
        ttk.Label(der, textvariable=self.var_ficha, foreground="#1565c0",
                  anchor="w").pack(fill="x", pady=(0, 6))

        form = ttk.Notebook(der)
        form.pack(fill="both", expand=True)
        t1, t2, t3 = ttk.Frame(form), ttk.Frame(form), ttk.Frame(form)
        form.add(t1, text=" 1. Identificación ")
        form.add(t2, text=" 2. Contacto y previsión ")
        form.add(t3, text=" 3. Datos clínicos ")

        # --- identificación
        self._campo(t1, 0, 0, "Tipo de documento *", "doc_tipo", DOCUMENTOS)
        self._campo(t1, 0, 1, "N° documento (RUT) *", "doc_numero")
        self._campo(t1, 1, 0, "Nombres *", "nombres")
        self._campo(t1, 1, 1, "Apellido paterno *", "apellido_paterno")
        self._campo(t1, 2, 0, "Apellido materno", "apellido_materno")
        self._campo(t1, 2, 1, "Fecha nac. (dd-mm-aaaa) *", "fecha_nacimiento")
        ttk.Label(t1, text="Edad:").grid(row=3, column=0, sticky="e", padx=(8, 4), pady=3)
        ttk.Label(t1, textvariable=self.var_edad, font=("Segoe UI", 10, "bold")).grid(row=3, column=1, sticky="w")
        self._campo(t1, 3, 1, "Sexo", "sexo", SEXOS)
        self._campo(t1, 4, 0, "Nacionalidad / país de origen", "nacionalidad")
        self._campo(t1, 4, 1, "Estado civil", "estado_civil", ESTADOS_CIVILES)
        self._campo(t1, 5, 0, "Ocupación", "ocupacion")
        self.v["fecha_nacimiento"].trace_add("write", lambda *a: self.actualizar_edad())

        # --- contacto y previsión
        self._campo(t2, 0, 0, "Teléfono", "telefono")
        self._campo(t2, 0, 1, "Correo electrónico", "correo")
        self._campo(t2, 1, 0, "Dirección", "direccion")
        self._campo(t2, 1, 1, "Comuna", "comuna")
        self._campo(t2, 2, 0, "Previsión", "prevision", PREVISIONES)
        self._campo(t2, 2, 1, "Tramo FONASA", "tramo", TRAMOS)
        self._campo(t2, 3, 0, "Isapre / institución", "prevision_detalle")
        emer = ttk.LabelFrame(t2, text="Contacto de emergencia")
        emer.grid(row=4, column=0, columnspan=4, sticky="we", padx=8, pady=12)
        self._campo(emer, 0, 0, "Nombre", "emergencia_nombre")
        self._campo(emer, 0, 1, "Parentesco", "emergencia_parentesco")
        self._campo(emer, 1, 0, "Teléfono", "emergencia_telefono")

        # --- datos clínicos
        fila = 0
        self._texto(t3, fila, "Motivo de consulta", "motivo_consulta")
        self._texto(t3, fila + 1, "Alergias", "alergias")
        self._texto(t3, fila + 2, "Medicamentos habituales", "medicamentos")
        ttk.Label(t3, text="Antecedentes:").grid(row=3, column=0, sticky="ne", padx=(8, 4), pady=3)
        marco_ant = ttk.Frame(t3)
        marco_ant.grid(row=3, column=1, columnspan=3, sticky="w")
        for i, nombre in enumerate(ANTECEDENTES):
            var = tk.BooleanVar()
            self.ant[nombre] = var
            ttk.Checkbutton(marco_ant, text=nombre, variable=var).grid(row=i // 3, column=i % 3, sticky="w", padx=6)
        self._campo(t3, 4, 0, "Otros antecedentes", "antecedentes_otros")
        self._campo(t3, 5, 0, "Peso (kg)", "peso_kg")
        self._campo(t3, 5, 1, "Talla (cm)", "talla_cm")
        ttk.Label(t3, text="IMC:").grid(row=6, column=0, sticky="e", padx=(8, 4))
        ttk.Label(t3, textvariable=self.var_imc, font=("Segoe UI", 10, "bold")).grid(row=6, column=1, sticky="w")
        self.v["peso_kg"].trace_add("write", lambda *a: self.actualizar_imc())
        self.v["talla_cm"].trace_add("write", lambda *a: self.actualizar_imc())
        self._texto(t3, 7, "Observaciones", "observaciones")
        ttk.Checkbutton(
            t3, variable=self.var_consent,
            text="* El paciente fue informado y autoriza el registro de sus datos y mediciones."
        ).grid(row=8, column=0, columnspan=4, sticky="w", padx=8, pady=8)

        ttk.Label(der, text="* Campos obligatorios. Los datos se guardan solo en este equipo (tensiometro.db).",
                  foreground="gray").pack(anchor="w", pady=(6, 0))
        self.nuevo()

    def _campo(self, marco, fila, col, etiqueta, clave, valores=None, ancho=28):
        ttk.Label(marco, text=etiqueta).grid(row=fila, column=col * 2, sticky="e", padx=(8, 4), pady=3)
        var = tk.StringVar()
        if valores is None:
            w = ttk.Entry(marco, textvariable=var, width=ancho)
        else:
            w = ttk.Combobox(marco, textvariable=var, values=valores, state="readonly", width=ancho - 2)
        w.grid(row=fila, column=col * 2 + 1, sticky="w", padx=(0, 8), pady=3)
        self.v[clave] = var

    def _texto(self, marco, fila, etiqueta, clave):
        ttk.Label(marco, text=etiqueta + ":").grid(row=fila, column=0, sticky="ne", padx=(8, 4), pady=3)
        t = tk.Text(marco, height=2, width=62, wrap="word", font=("Segoe UI", 10))
        t.grid(row=fila, column=1, columnspan=3, sticky="we", padx=(0, 8), pady=3)
        self.t[clave] = t

    def actualizar_edad(self):
        f = parsear_fecha(self.v["fecha_nacimiento"].get())
        self.var_edad.set(f"{calcular_edad(f)} años" if f and f <= date.today() else "--")

    def actualizar_imc(self):
        peso = a_numero(self.v["peso_kg"].get())
        talla = a_numero(self.v["talla_cm"].get())
        if peso and talla and talla > 0:
            self.var_imc.set(f"{peso / (talla / 100) ** 2:.1f}")
        else:
            self.var_imc.set("--")

    def nuevo(self):
        self.edicion_id = None
        for k, var in self.v.items():
            var.set("")
        self.v["doc_tipo"].set("RUT")
        self.v["nacionalidad"].set("Chilena")
        for t in self.t.values():
            t.delete("1.0", "end")
        for var in self.ant.values():
            var.set(False)
        self.var_consent.set(False)
        self.var_ficha.set("Paciente nuevo — la ficha se asigna al guardar")
        if self.tree_pac.selection():
            self.tree_pac.selection_remove(self.tree_pac.selection())

    def recoger_form(self):
        """Valida y devuelve (datos, errores)."""
        err = []
        g = {k: v.get().strip() for k, v in self.v.items()}
        datos = {k: (g[k] or None) for k in CAMPOS_TEXTO}

        tipo = g["doc_tipo"] or "RUT"
        numero = g["doc_numero"]
        if not numero:
            err.append("Falta el número de documento.")
        elif tipo == "RUT":
            rut = validar_rut(numero)
            if rut is None:
                err.append("El RUT no es válido (revisa el dígito verificador).")
            numero = rut or numero
        else:
            numero = numero.upper()
        datos["doc_tipo"], datos["doc_numero"] = tipo, numero

        if not g["nombres"]:
            err.append("Falta el nombre.")
        if not g["apellido_paterno"]:
            err.append("Falta el apellido paterno.")

        f = parsear_fecha(g["fecha_nacimiento"])
        if f is None:
            err.append("La fecha de nacimiento debe tener el formato dd-mm-aaaa.")
        elif f > date.today() or calcular_edad(f) > 120:
            err.append("La fecha de nacimiento no es razonable.")
        datos["fecha_nacimiento"] = f.isoformat() if f else ""

        if g["correo"] and not RE_CORREO.match(g["correo"]):
            err.append("El correo electrónico no parece válido.")
        for clave, nombre in (("telefono", "teléfono"), ("emergencia_telefono", "teléfono de emergencia")):
            if g[clave] and not RE_TELEFONO.match(g[clave]):
                err.append(f"El {nombre} no parece válido.")

        peso = talla = None
        if g["peso_kg"]:
            peso = a_numero(g["peso_kg"])
            if peso is None or not 1 <= peso <= 400:
                err.append("El peso debe estar entre 1 y 400 kg.")
        if g["talla_cm"]:
            talla = a_numero(g["talla_cm"])
            if talla is None or not 30 <= talla <= 250:
                err.append("La talla debe estar entre 30 y 250 cm.")
        datos["peso_kg"], datos["talla_cm"] = peso, talla

        for clave in CAMPOS_LARGOS:
            datos[clave] = self.t[clave].get("1.0", "end").strip() or None
        datos["antecedentes"] = ", ".join(n for n, v in self.ant.items() if v.get()) or None

        if not self.var_consent.get():
            err.append("Falta marcar la autorización/consentimiento del paciente.")
        datos["consentimiento"] = 1 if self.var_consent.get() else 0
        return datos, err

    def guardar(self):
        datos, err = self.recoger_form()
        if err:
            messagebox.showwarning("Revisa los datos", "\n".join("• " + e for e in err))
            return
        try:
            if self.edicion_id is None:
                pid = insertar_paciente(datos)
            else:
                pid = self.edicion_id
                actualizar_paciente(pid, datos)
        except sqlite3.IntegrityError:
            messagebox.showerror("Paciente duplicado", "Ya existe un paciente con ese tipo y número de documento.")
            return
        self.cargar_lista()
        self.tree_pac.selection_set(str(pid))
        self.var_estado.set("Paciente guardado correctamente")
        if self.paciente_id == pid:
            self.set_paciente_activo(pid)

    def cargar_lista(self):
        for i in self.tree_pac.get_children():
            self.tree_pac.delete(i)
        for r in buscar_pacientes(self.var_busqueda.get()):
            nombre = f"{r['apellido_paterno']} {r['apellido_materno'] or ''}, {r['nombres']}".replace("  ", " ")
            self.tree_pac.insert("", "end", iid=str(r["id"]), values=(r["n_ficha"], nombre, r["doc_numero"]))

    def al_seleccionar_paciente(self, _evento=None):
        sel = self.tree_pac.selection()
        if sel:
            pid = int(sel[0])
            self.cargar_paciente(pid)
            self.set_paciente_activo(pid)

    def cargar_paciente(self, pid):
        r = obtener_paciente(pid)
        if r is None:
            return
        self.edicion_id = pid
        for k, var in self.v.items():
            valor = r[k] if k in r.keys() else None
            var.set("" if valor is None else str(valor))
        self.v["doc_tipo"].set(r["doc_tipo"])
        self.v["doc_numero"].set(r["doc_numero"])
        self.v["fecha_nacimiento"].set(date.fromisoformat(r["fecha_nacimiento"]).strftime("%d-%m-%Y"))
        for clave, t in self.t.items():
            t.delete("1.0", "end")
            t.insert("1.0", r[clave] or "")
        marcados = {x.strip() for x in (r["antecedentes"] or "").split(",")}
        for nombre, var in self.ant.items():
            var.set(nombre in marcados)
        self.var_consent.set(bool(r["consentimiento"]))
        ingreso = formatear_fecha_db(r["fecha_ingreso"])
        self.var_ficha.set(f"Ficha {r['n_ficha']} | Ingreso: {ingreso}")

    def usar_para_medicion(self):
        if self.edicion_id is None:
            messagebox.showinfo("Paciente", "Primero guarda o selecciona un paciente de la lista.")
            return
        self.set_paciente_activo(self.edicion_id)
        self.nb.select(1)

    # ---------- pestaña medición ----------
    def _crear_tab_medicion(self, tab):
        pad = {"padx": 8, "pady": 4}
        self.lbl_activo = tk.Label(tab, textvariable=self.var_paciente, anchor="w",
                                   font=("Segoe UI", 11, "bold"), padx=8, pady=6)
        self.lbl_activo.pack(fill="x", padx=6, pady=(6, 0))

        con = ttk.LabelFrame(tab, text="Conexión")
        con.pack(fill="x", **pad)
        ttk.Label(con, text="Puerto:").grid(row=0, column=0, **pad)
        self.cmb_puerto = ttk.Combobox(con, width=38, state="readonly")
        self.cmb_puerto.grid(row=0, column=1, **pad)
        ttk.Button(con, text="Actualizar", command=self.actualizar_puertos).grid(row=0, column=2, **pad)
        ttk.Label(con, text="Baudios:").grid(row=0, column=3, **pad)
        self.cmb_baud = ttk.Combobox(con, width=8, state="readonly", values=BAUDIOS)
        self.cmb_baud.set(9600)
        self.cmb_baud.grid(row=0, column=4, **pad)
        self.btn_conectar = ttk.Button(con, text="Conectar", command=self.alternar_conexion)
        self.btn_conectar.grid(row=1, column=1, sticky="w", **pad)
        ttk.Checkbutton(con, text="Modo simulación (sin tensiómetro)",
                        variable=self.var_simular).grid(row=1, column=2, columnspan=3, sticky="w", **pad)
        ttk.Label(con, text="Brazo:").grid(row=2, column=0, **pad)
        self.cmb_brazo = ttk.Combobox(con, width=12, state="readonly", values=BRAZOS)
        self.cmb_brazo.set(BRAZOS[0])
        self.cmb_brazo.grid(row=2, column=1, sticky="w", **pad)
        ttk.Label(con, text="Posición:").grid(row=2, column=2, **pad)
        self.cmb_pos = ttk.Combobox(con, width=12, state="readonly", values=POSICIONES)
        self.cmb_pos.set(POSICIONES[0])
        self.cmb_pos.grid(row=2, column=3, columnspan=2, sticky="w", **pad)
        ttk.Checkbutton(con, text="HID CONTEC08A (USB)", variable=self.var_hid).grid(
            row=3, column=0, columnspan=3, sticky="w", **pad)

        res = ttk.LabelFrame(tab, text="Última medición")
        res.pack(fill="x", **pad)
        for c in range(3):
            res.columnconfigure(c, weight=1)
        self.lbl_sys = self._valor(res, 0, "Sistólica (mmHg)")
        self.lbl_dia = self._valor(res, 1, "Diastólica (mmHg)")
        self.lbl_pul = self._valor(res, 2, "Pulso (lpm)")
        self.lbl_cat = tk.Label(res, text="Sin datos", font=("Segoe UI", 12, "bold"))
        self.lbl_cat.grid(row=2, column=0, columnspan=3, pady=(0, 2))
        ttk.Label(res, textvariable=self.var_ultima_fecha,
                  foreground="#1565c0").grid(row=3, column=0, columnspan=3)
        ttk.Label(res, text="Clasificación referencial, no reemplaza el criterio médico.",
                  foreground="gray").grid(row=4, column=0, columnspan=3, pady=(0, 6))

        hist = ttk.LabelFrame(tab, text="Historial del paciente activo")
        hist.pack(fill="both", expand=True, **pad)
        cols = ("fecha", "sys", "dia", "pul", "cat", "brazo", "pos")
        self.tree = ttk.Treeview(hist, columns=cols, show="headings", height=5)
        for c, t, w in zip(cols, ("Fecha y hora", "Sistólica", "Diastólica", "Pulso", "Categoría", "Brazo", "Posición"),
                           (150, 70, 80, 60, 160, 80, 80)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="center")
        self.tree.pack(fill="both", expand=True, padx=6, pady=6)
        self.tree.bind("<<TreeviewSelect>>", self.al_seleccionar_medicion)
        self.tree.bind("<Double-1>", lambda _e: self.editar_medicion())
        botones = ttk.Frame(hist)
        botones.pack(fill="x", padx=6, pady=(0, 6))
        ttk.Button(botones, text="Editar medición", command=self.editar_medicion).pack(side="left")
        ttk.Button(botones, text="Eliminar medición", command=self.eliminar_medicion).pack(side="left", padx=6)
        ttk.Button(botones, text="Exportar historial a CSV", command=self.exportar_csv).pack(side="right")

        reg = ttk.LabelFrame(tab, text="Datos recibidos (lo que envía el aparato)")
        reg.pack(fill="both", expand=True, **pad)
        ttk.Checkbutton(reg, text="Ver en HEX", variable=self.var_hex).pack(anchor="w", padx=6)
        self.txt = tk.Text(reg, height=5, state="disabled", font=("Consolas", 10))
        self.txt.pack(fill="both", expand=True, padx=6, pady=6)

    def _valor(self, padre, col, titulo):
        ttk.Label(padre, text=titulo).grid(row=0, column=col, pady=(6, 0))
        lbl = tk.Label(padre, text="--", font=("Segoe UI", 34, "bold"))
        lbl.grid(row=1, column=col)
        return lbl

    def _mostrar_paciente_activo(self, texto=None, ok=False):
        if texto is None:
            texto = "Sin paciente activo: elígelo en la pestaña Pacientes (las mediciones NO se guardarán)."
        self.var_paciente.set(texto)
        self.lbl_activo.config(fg="#2e7d32" if ok else "#b71c1c")

    def set_paciente_activo(self, pid):
        r = obtener_paciente(pid)
        if r is None:
            return
        self.paciente_id, self.paciente_ficha = pid, r["n_ficha"]
        edad = calcular_edad(date.fromisoformat(r["fecha_nacimiento"]))
        self._mostrar_paciente_activo(
            f"Paciente activo: {r['n_ficha']} | {nombre_completo(r)} | {r['doc_tipo']} {r['doc_numero']} | {edad} años",
            ok=True)
        for lbl in (self.lbl_sys, self.lbl_dia, self.lbl_pul):
            lbl.config(text="--")
        self.lbl_cat.config(text="Sin datos", fg="black")
        self.var_ultima_fecha.set("Sin medición todavía")
        self.cargar_historial()

    def cargar_historial(self):
        self.tree.delete(*self.tree.get_children())
        if self.paciente_id is None:
            return
        for r in listar_mediciones(self.paciente_id):
            self.tree.insert("", "end", iid=str(r["id"]),
                             values=(formatear_fecha_db(r["fecha"]), r["sistolica"], r["diastolica"],
                                     r["pulso"] if r["pulso"] is not None else "",
                                     r["categoria"], r["brazo"], r["posicion"]))

    def exportar_csv(self):
        if self.paciente_id is None:
            messagebox.showinfo("Exportar", "Elige primero un paciente activo.")
            return
        ruta = filedialog.asksaveasfilename(
            defaultextension=".csv", initialdir=CARPETA, initialfile=f"mediciones_{self.paciente_ficha}.csv",
            filetypes=[("CSV (Excel)", "*.csv")])
        if not ruta:
            return
        with open(ruta, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f, delimiter=";")
            w.writerow(["fecha", "sistolica", "diastolica", "pulso", "categoria", "brazo", "posicion"])
            for r in reversed(listar_mediciones(self.paciente_id)):
                w.writerow([formatear_fecha_db(r["fecha"]), r["sistolica"], r["diastolica"],
                            r["pulso"], r["categoria"], r["brazo"], r["posicion"]])
        self.var_estado.set(f"Historial exportado a {ruta}")

    def al_seleccionar_medicion(self, _evento=None):
        sel = self.tree.selection()
        if sel:
            r = obtener_medicion(int(sel[0]))
            if r:
                self.var_estado.set(f"Medición seleccionada: {formatear_fecha_db(r['fecha'])} — "
                                    f"{r['sistolica']}/{r['diastolica']} mmHg")

    def editar_medicion(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Editar", "Selecciona una medición del historial.")
            return
        r = obtener_medicion(int(sel[0]))
        if r is None:
            return

        def guardar(mid, sis, dia, pul, brazo, posicion):
            actualizar_medicion(mid, sis, dia, pul, brazo, posicion)
            self.cargar_historial()
            self.var_estado.set("Medición actualizada")

        EditarMedicion(self, r, guardar)

    def eliminar_medicion(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("Eliminar", "Selecciona una medición del historial.")
            return
        if not messagebox.askyesno("Confirmar", "¿Eliminar la medición seleccionada?"):
            return
        for iid in sel:
            eliminar_medicion(int(iid))
        self.cargar_historial()
        self.var_estado.set("Medición eliminada")

    def eliminar_paciente(self):
        pid = self.edicion_id or self.paciente_id
        if pid is None:
            messagebox.showinfo("Eliminar", "Selecciona un paciente de la lista.")
            return
        p = obtener_paciente(pid)
        if p is None:
            return
        if not messagebox.askyesno(
                "Confirmar",
                f"¿Eliminar a {nombre_completo(p)} y todas sus mediciones?\nEsta acción no se puede deshacer."):
            return
        eliminar_paciente(pid)
        if self.paciente_id == pid:
            self.paciente_id = None
            self.paciente_ficha = ""
            self._mostrar_paciente_activo()
            self.cargar_historial()
            for lbl in (self.lbl_sys, self.lbl_dia, self.lbl_pul):
                lbl.config(text="--")
            self.lbl_cat.config(text="Sin datos", fg="black")
            self.var_ultima_fecha.set("Sin medición todavía")
        self.nuevo()
        self.cargar_lista()
        self.var_estado.set("Paciente y mediciones eliminados")

    def respaldar_db(self):
        ruta = filedialog.asksaveasfilename(
            defaultextension=".db", initialdir=CARPETA,
            initialfile=f"tensiometro_backup_{datetime.now():%Y%m%d_%H%M%S}.db",
            filetypes=[("Base de datos SQLite", "*.db")])
        if not ruta:
            return
        try:
            shutil.copy2(ARCHIVO_DB, ruta)
            self.var_estado.set(f"Respaldo creado: {ruta}")
        except OSError as e:
            messagebox.showerror("Respaldo", str(e))

    def exportar_todo_csv(self):
        ruta = filedialog.asksaveasfilename(
            defaultextension=".csv", initialdir=CARPETA, initialfile="pacientes.csv",
            filetypes=[("CSV (Excel)", "*.csv")])
        if not ruta:
            return
        try:
            base = Path(ruta)
            with transaccion() as con:
                cols_pac = [f[1] for f in con.execute("PRAGMA table_info(pacientes)")]
                pacientes = con.execute("SELECT * FROM pacientes ORDER BY id").fetchall()
                cols_med = ["m.id", "m.paciente_id", "p.n_ficha", "m.fecha", "m.sistolica",
                            "m.diastolica", "m.pulso", "m.categoria", "m.brazo", "m.posicion"]
                mediciones = con.execute("""SELECT """ + ", ".join(cols_med) + """
                    FROM mediciones m LEFT JOIN pacientes p ON p.id = m.paciente_id ORDER BY m.id""").fetchall()
            with open(ruta, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(cols_pac)
                for r in pacientes:
                    w.writerow([formatear_fecha_db(r[c]) if c == "fecha_ingreso" else ("" if r[c] is None else r[c])
                                for c in cols_pac])
            ruta_med = base.with_name(base.stem + "_mediciones.csv")
            with open(ruta_med, "w", newline="", encoding="utf-8-sig") as f:
                w = csv.writer(f, delimiter=";")
                w.writerow(["id", "paciente_id", "n_ficha", "fecha", "sistolica", "diastolica",
                            "pulso", "categoria", "brazo", "posicion"])
                for r in mediciones:
                    w.writerow([formatear_fecha_db(r["fecha"]) if k == "fecha" else ("" if r[k] is None else r[k])
                                for k in r.keys()])
            self.var_estado.set(f"Datos exportados: {base.name} y {ruta_med.name}")
        except OSError as e:
            messagebox.showerror("Exportar", str(e))

    # ---------- conexión ----------
    def actualizar_puertos(self):
        puertos = ([f"{p.device} - {p.description}" for p in list_ports.comports()]
                   if list_ports is not None else [])
        if puertos:
            self.cmb_puerto["values"] = puertos
            self.cmb_puerto.current(0)
            self.var_estado.set(f"{len(puertos)} puerto(s) detectado(s)")
            return
        if dispositivos_hid():
            etiqueta = "HID CONTEC08A (USB)"
            self.cmb_puerto["values"] = [etiqueta]
            self.cmb_puerto.current(0)
            self.var_hid.set(True)
            self.var_estado.set(f"{etiqueta}: seleccionado, no requiere puerto COM")
            return
        self.cmb_puerto["values"] = []
        self.cmb_puerto.set("")
        estado = ("Falta pyserial: py -m pip install pyserial" if list_ports is None
                  else "No se detectó ningún puerto COM")
        self.var_estado.set(estado + " (usa la simulación para probar)")

    def _autoconectar(self):
        if self.btn_conectar.cget("text") == "Conectar":
            self.alternar_conexion(requerir_paciente=False)

    def alternar_conexion(self, requerir_paciente=True):
        if self.lector and self.lector.is_alive():
            self.desconectar()
            return
        simular = self.var_simular.get()
        hid_mode = self.var_hid.get() and not simular
        puerto = self.cmb_puerto.get().split(" - ")[0].strip()
        if puerto.startswith("HID "):
            puerto = ""
        modo = "hid" if hid_mode else "serie"
        if not simular:
            if hid_mode:
                if hid_win is None:
                    messagebox.showerror("Falta pywinusb", "Instala con:\npy -m pip install pywinusb")
                    return
                if not dispositivos_hid():
                    messagebox.showwarning("HID", "No se detectó el CONTEC08A por USB/HID.")
                    return
            else:
                if serial is None:
                    messagebox.showerror("Falta pyserial", "Instala con:\npy -m pip install pyserial")
                    return
                if not puerto:
                    messagebox.showwarning("Puerto", "Selecciona un puerto o activa el modo simulación.")
                    return
            if requerir_paciente and self.paciente_id is None:
                messagebox.showwarning("Paciente", "Selecciona un paciente en la lista o pulsa 'Usar para medición' antes de conectar.")
                return
        self.buffer.clear()
        self.simulando = simular
        guardar_config(self.config_actual())
        self.lector = Lector(self.q, puerto, int(self.cmb_baud.get() or 9600), simular, modo)
        self.lector.start()
        self.btn_conectar.config(text="Desconectar")

    def desconectar(self):
        if self.lector:
            self.lector.parar.set()

    # ---------- eventos ----------
    def procesar_cola(self):
        try:
            while True:
                tipo, valor = self.q.get_nowait()
                if tipo == "datos":
                    self.recibir(valor)
                elif tipo == "raw":
                    self.mostrar(valor)
                elif tipo == "medicion":
                    self.registrar(**argumentos_registrar(valor))
                elif tipo == "estado":
                    self.var_estado.set(valor)
                elif tipo == "error":
                    self.var_estado.set(f"Error: {valor}")
                    messagebox.showerror("Error de conexión", valor)
                elif tipo == "fin":
                    self.btn_conectar.config(text="Conectar")
                    estado = self.var_estado.get()
                    if not estado.startswith(("Error", "Medición", "Registro")):
                        self.var_estado.set("Desconectado")
        except queue.Empty:
            pass
        self.publicar_estado_ui()
        self.after(100, self.procesar_cola)

    def publicar_estado_ui(self):
        ahora = time.monotonic()
        if ahora - getattr(self, "_ultimo_estado_ui", 0) < 0.5:
            return
        self._ultimo_estado_ui = ahora
        estado = {
            "paciente_id": self.paciente_id,
            "paciente": self.var_paciente.get(),
            "sistolica": self.lbl_sys.cget("text"),
            "diastolica": self.lbl_dia.cget("text"),
            "pulso": self.lbl_pul.cget("text"),
            "categoria": self.lbl_cat.cget("text"),
            "ultima_fecha": self.var_ultima_fecha.get(),
            "estado": self.var_estado.get(),
            "boton": self.btn_conectar.cget("text"),
            "puerto": self.cmb_puerto.get(),
            "hid": self.var_hid.get(),
            "simular": self.var_simular.get(),
        }
        try:
            ARCHIVO_ESTADO.write_text(json.dumps(estado, ensure_ascii=False, indent=2), encoding="utf-8")
        except OSError:
            pass

    def mostrar(self, datos):
        hexa = " ".join(f"{b:02x}" for b in datos)
        texto = datos.decode("utf-8", errors="replace")
        visible = hexa if self.var_hex.get() else texto.replace("\r", "\\r").replace("\n", "\\n")
        self.txt.config(state="normal")
        self.txt.insert("end", visible + "\n")
        self.txt.see("end")
        self.txt.config(state="disabled")
        if not self.simulando:
            self._log_datos(hexa, texto)

    def recibir(self, datos):
        self.mostrar(datos)
        self.buffer.extend(datos)
        contenido = self.buffer.decode("utf-8", errors="replace")
        lecturas, sobrante = extraer_lecturas(contenido)
        self.buffer = bytearray(sobrante[:2000].encode("utf-8", errors="replace"))
        for lectura in lecturas:
            self.registrar(*lectura)

    def _log_datos(self, hexa, texto):
        try:
            if ARCHIVO_LOG.exists() and ARCHIVO_LOG.stat().st_size > LOG_MAX_BYTES:
                for i in range(LOG_COPIAS - 1, 0, -1):
                    origen, destino = ARCHIVO_LOG.with_suffix(f".{i}"), ARCHIVO_LOG.with_suffix(f".{i + 1}")
                    if origen.exists():
                        destino.unlink(missing_ok=True)
                        origen.rename(destino)
                ARCHIVO_LOG.rename(ARCHIVO_LOG.with_suffix(".1"))
            with open(ARCHIVO_LOG, "a", encoding="utf-8") as f:
                f.write(f"{ahora_db()} HEX: {hexa} | TXT: {texto!r}\n")
        except OSError:
            pass

    def registrar(self, sis, dia, pul, fecha=None, hid_key=None):
        cat, color = clasificar(sis, dia)
        self.lbl_sys.config(text=sis)
        self.lbl_dia.config(text=dia)
        self.lbl_pul.config(text=pul if pul is not None else "--")
        self.lbl_cat.config(text=cat, fg=color)
        self.var_ultima_fecha.set(f"Última medición: {formatear_fecha_db(fecha) if fecha else 'ahora'}")
        self.update_idletasks()
        if self.paciente_id is None:
            self.var_estado.set("Medición recibida pero NO guardada: no hay paciente activo.")
            return
        if fecha:
            if medicion_existente(self.paciente_id, sis, dia, pul, fecha, hid_key):
                self.var_estado.set("Registro HID ya existente; no se duplicó")
                return
        else:
            ahora = datetime.now()
            actual = (self.paciente_id, sis, dia, pul)
            if self.ultima_guardada and (ahora - self.ultima_guardada[0]).total_seconds() < 2 \
                    and self.ultima_guardada[1] == actual:
                self.var_estado.set("Medición repetida ignorada (menos de 2 s)")
                return
        insertar_medicion(self.paciente_id, sis, dia, pul, cat,
                          self.cmb_brazo.get(), self.cmb_pos.get(), fecha, hid_key)
        if not fecha:
            self.ultima_guardada = (ahora, actual)
        self.cargar_historial()
        self.var_estado.set(f"Medición guardada en la ficha {self.paciente_ficha}")

    def cerrar(self):
        guardar_config(self.config_actual())
        self.desconectar()
        if self.lector and self.lector.is_alive():
            self.lector.join(timeout=1)
        self.destroy()


if __name__ == "__main__":
    App().mainloop()
