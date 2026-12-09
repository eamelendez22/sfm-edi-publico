#!/usr/bin/env python3
"""
SFM - Centro EDI Redwood / Leviton  (página web semiautomática)
================================================================
Funciona igual en tu Mac (python3 app.py) o en la nube (Render).

Qué hace sola:
  - Cada X minutos revisa el sFTP de Redwood buscando cargas nuevas (204).
  - Manda el 997 (acuse técnico) automáticamente.
  - Manda correos de aviso (carga nueva, cambios, cancelación, carga en rojo).
  - Si un archivo no se pudo subir, lo reintenta en la siguiente revisión.

Qué hace la gente desde la página:
  - Acepta o rechaza cargas (=> 990). Viaje, caja y camión son opcionales
    y se pueden asignar después.
  - Reporta cada estatus del viaje (=> 214).
  - El administrador crea usuarios y cambia ajustes.

Datos secretos (contraseñas) NO van en el código: van en variables de entorno
(en Render: pestaña "Environment") o en config.json si corres en tu Mac.
"""

import json
import os
import secrets
import smtplib
import socket
import ssl
import sqlite3
import threading
import time
from datetime import datetime
from email.message import EmailMessage
from functools import wraps

from flask import (Flask, flash, g, redirect, render_template_string, request,
                   session, url_for)
from werkzeug.security import check_password_hash, generate_password_hash

import edi_toolkit as edi

# ---------------------------------------------------------------------------
# RUTAS DE ARCHIVOS
#   En Railway, DATA_DIR apunta al disco permanente (volumen en /data).
#   En tu Mac, todo se guarda junto a este archivo.
# ---------------------------------------------------------------------------
BASE = os.path.dirname(os.path.abspath(__file__))
# ¿Estamos en la nube? (Railway pone variables que empiezan con RAILWAY_)
EN_NUBE = bool(os.environ.get("RENDER") or any(k.startswith("RAILWAY_") for k in os.environ))
DATA_DIR = os.environ.get("DATA_DIR") or BASE
os.makedirs(DATA_DIR, exist_ok=True)
CONFIG_PATH = os.path.join(BASE, "config.json")
DB_PATH = os.path.join(DATA_DIR, "edi.db")
PENDING_DIR = os.path.join(DATA_DIR, "pendientes_subir")
SENT_DIR = os.path.join(DATA_DIR, "enviados")
RECEIVED_DIR = os.path.join(DATA_DIR, "recibidos")
SIM_DIR = os.path.join(DATA_DIR, "simulacion_sftp")
edi.CONTROL_FILE = os.path.join(DATA_DIR, "control_numbers.json")   # números de control en el disco permanente

# Zona horaria (El Paso / Juárez). En la nube se fija con la variable TZ.
if os.environ.get("TZ") and hasattr(time, "tzset"):
    time.tzset()

DEFAULTS = {
    # Ajustes que el admin puede cambiar desde la página
    "modo": "simulacion",            # simulacion | prueba | produccion
    "minutos_revision": "5",
    "minutos_alerta_990": "30",
    "link_gps_214": "no",
    "auto_aceptar": "no",            # "si" = aceptar automáticamente cada carga nueva (990 = A)            # "no" = solo guardar el link · "K1" = mandarlo dentro del 214
    # Conexión (normalmente no cambian)
    "sftp_host": "",                 # va en la variable SFTP_HOST (no en el código público)
    "sftp_port": "22",
    "sftp_usuario": "",              # va en la variable SFTP_USUARIO (no en el código público)
    # SECRETOS: mejor en variables de entorno
    "sftp_password": "",
    "smtp_servidor": "smtp.gmail.com",
    "smtp_puerto": "587",
    "smtp_usuario": "",
    "smtp_password": "",
    "smtp_remitente": "",
    "brevo_api_key": "",             # Brevo: correo por internet (Railway Hobby bloquea SMTP)
    "app_url": "",
    "codigo_instalacion": "",        # código secreto para crear el PRIMER administrador
}
EDITABLES = ("modo", "minutos_revision", "minutos_alerta_990", "link_gps_214", "auto_aceptar")

LOCK = threading.Lock()          # solo el revisor de fondo habla con Redwood
QLOCK = threading.Lock()         # para preparar archivos (rápido, nunca usa la red)
WAKE = threading.Event()         # "despierta" al revisor para que trabaje YA
SIN_DISCO = EN_NUBE and not os.environ.get("DATA_DIR")
STATE = {"revisando": False, "ultima_revision": None, "ultimo_error": None, "ultimo_correo_error": 0}
LOGIN_FAILS = {}   # ip -> [tiempos de intentos fallidos]

CODE_ES = {
    "AA": ("Cita de recolección", "pickup"),
    "AB": ("Cita de entrega", "delivery"),
    "X3": ("Llegó a recolección", "pickup"),
    "AF": ("Salió de recolección (cargado)", "pickup"),
    "X6": ("En camino a entrega", "enroute"),
    "AG": ("Entrega estimada", "delivery"),
    "X2": ("Llegada estimada al cliente", "delivery"),
    "X1": ("Llegó a entrega", "delivery"),
    "D1": ("Terminó descarga (entregado)", "delivery"),
}
CODE_ORDER = ["AA", "AB", "X3", "AF", "X6", "AG", "X2", "X1", "D1"]


# ---------------------------------------------------------------------------
# BASE DE DATOS
# ---------------------------------------------------------------------------
class _Conexion(sqlite3.Connection):
    """Conexión que al salir del bloque "with" guarda (o deshace) Y SE CIERRA.
    Así ninguna conexión se queda abierta trabando la base de datos."""
    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def db():
    con = sqlite3.connect(DB_PATH, timeout=30, factory=_Conexion)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=30000")   # espera hasta 30 s si otro está escribiendo
    return con


def add_column(con, table, column, decl):
    cols = [r["name"] for r in con.execute("PRAGMA table_info(%s)" % table)]
    if column not in cols:
        con.execute("ALTER TABLE %s ADD COLUMN %s %s" % (table, column, decl))


DISCO = {}


def revisar_disco():
    """Prueba si el disco de datos se puede escribir y cuánto espacio libre tiene."""
    info = {"escribible": False, "libre_mb": None, "error": ""}
    try:
        st = os.statvfs(DATA_DIR)
        info["libre_mb"] = int(st.f_bavail * st.f_frsize / 1024 / 1024)
    except Exception:
        pass
    prueba = os.path.join(DATA_DIR, ".prueba_escritura")
    try:
        with open(prueba, "w") as f:
            f.write("ok")
            f.flush()
            os.fsync(f.fileno())
        os.remove(prueba)
        info["escribible"] = True
    except Exception as e:
        info["error"] = str(e)
    return info


def _instancia():
    return "%s/pid%d" % (socket.gethostname(), os.getpid())


INSTANCIA = _instancia()
LATIDO = os.path.join(DATA_DIR, "instancia_activa.json")


def revisar_instancias():
    """Detecta si OTRA copia del programa está usando el mismo disco (causa de 'database is locked')."""
    print("Esta copia del programa: %s" % INSTANCIA, flush=True)
    try:
        with open(LATIDO) as f:
            otra = json.load(f)
        edad = time.time() - otra.get("t", 0)
        if otra.get("instancia", "").split("/")[0] != socket.gethostname() and edad < 180:
            print("⚠️ ATENCIÓN: otra copia (%s) estaba activa hace %d s usando el mismo disco." %
                  (otra.get("instancia"), edad), flush=True)
    except (OSError, ValueError):
        pass
    latido()


def latido():
    try:
        with open(LATIDO, "w") as f:
            json.dump({"instancia": _instancia(), "t": time.time()}, f)
    except OSError:
        pass


def probar_base():
    """Intenta escribir de verdad en la base (y deshacerlo). Regresa "OK" o el error."""
    if not os.path.exists(DB_PATH):
        return "OK"
    try:
        con = sqlite3.connect(DB_PATH, timeout=30)
        try:
            ok = con.execute("PRAGMA quick_check").fetchone()[0]
            if ok != "ok":
                return "base dañada: %s" % ok
            con.execute("BEGIN IMMEDIATE")
            con.execute("CREATE TABLE IF NOT EXISTS _prueba_escritura (x)")
            con.execute("INSERT INTO _prueba_escritura VALUES (1)")
            con.rollback()
        finally:
            con.close()
        return "OK"
    except sqlite3.Error as e:
        return "%s: %s" % (type(e).__name__, e)


def reparar_base(motivo):
    """Pasa todo lo que se pueda leer a una base NUEVA y guarda la vieja como respaldo."""
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    nueva = DB_PATH + ".nueva"
    for f in (nueva, nueva + "-journal"):
        if os.path.exists(f):
            os.remove(f)
    print("REPARANDO base de datos (%s)..." % motivo, flush=True)
    vieja = sqlite3.connect(DB_PATH, timeout=30)
    vieja.row_factory = sqlite3.Row
    dst = sqlite3.connect(nueva)
    copiadas = {}
    tablas = vieja.execute("SELECT name, sql FROM sqlite_master WHERE type='table' "
                           "AND name NOT LIKE 'sqlite_%' AND name<>'_prueba_escritura'").fetchall()
    for t in tablas:
        dst.execute(t["sql"])
        n = 0
        try:
            for row in vieja.execute('SELECT * FROM "%s"' % t["name"]):
                dst.execute('INSERT INTO "%s" VALUES (%s)' % (t["name"], ",".join("?" * len(row))), tuple(row))
                n += 1
        except sqlite3.Error as e:
            print("  tabla %s: se rescataron %d filas (error: %s)" % (t["name"], n, e), flush=True)
        copiadas[t["name"]] = n
    dst.commit()
    dst.close()
    vieja.close()
    for ext in ("", "-wal", "-shm", "-journal"):
        if os.path.exists(DB_PATH + ext):
            os.replace(DB_PATH + ext, "%s.respaldo-%s%s" % (DB_PATH, stamp, ext))
    os.replace(nueva, DB_PATH)
    print("Base reparada. Filas rescatadas: %s. Respaldo: edi.db.respaldo-%s" % (copiadas, stamp), flush=True)


def init_db():
    # Modo normal de SQLite (DELETE). El modo WAL dio "disk I/O error" en el disco de Render.
    # Si la base quedó en WAL, aquí se regresa a normal (y se borran los archivos -wal / -shm).
    try:
        con = sqlite3.connect(DB_PATH, timeout=30)
        modo = con.execute("PRAGMA journal_mode=DELETE").fetchone()[0]
        con.close()
        print("Base de datos en modo: %s" % modo, flush=True)
    except sqlite3.Error as e:   # si no se puede, seguimos (no debe impedir que arranque)
        print("Aviso: no se pudo ajustar el modo de la base: %s" % e, flush=True)
    DISCO.update(revisar_disco())
    print("Disco de datos (%s): %s" % (DATA_DIR, DISCO), flush=True)
    revisar_instancias()
    estado = probar_base()
    print("Prueba de escritura en la base: %s" % estado, flush=True)
    if estado != "OK":
        reparar_base(estado)
        print("Prueba de escritura después de reparar: %s" % probar_base(), flush=True)
    with db() as con:
        con.executescript("""
        CREATE TABLE IF NOT EXISTS archivos_vistos (nombre TEXT PRIMARY KEY, visto TEXT);
        CREATE TABLE IF NOT EXISTS cargas (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            carga TEXT, archivo TEXT, raw TEXT, recibida TEXT, modo TEXT,
            estado TEXT, proposito TEXT, pro TEXT, remolque TEXT,
            respondio TEXT, respondida TEXT, motivo TEXT);
        CREATE TABLE IF NOT EXISTS eventos (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            carga_id INTEGER, codigo TEXT, fecha TEXT, ciudad TEXT, estado TEXT, pais TEXT,
            usuario TEXT, enviado TEXT, archivo TEXT);
        CREATE TABLE IF NOT EXISTS bitacora (id INTEGER PRIMARY KEY AUTOINCREMENT, fecha TEXT, texto TEXT);
        CREATE TABLE IF NOT EXISTS usuarios (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            usuario TEXT UNIQUE, nombre TEXT, email TEXT, hash TEXT,
            rol TEXT DEFAULT 'operador', avisos INTEGER DEFAULT 1, activo INTEGER DEFAULT 1, creado TEXT);
        CREATE TABLE IF NOT EXISTS ajustes (clave TEXT PRIMARY KEY, valor TEXT);
        """)
        # Columnas nuevas (por si la base de datos es de una versión anterior)
        add_column(con, "cargas", "camion", "TEXT")
        add_column(con, "cargas", "alerta_enviada", "INTEGER DEFAULT 0")
        add_column(con, "eventos", "link", "TEXT")


def get_secret_key():
    if os.environ.get("SECRET_KEY"):
        return os.environ["SECRET_KEY"]
    with db() as con:
        r = con.execute("SELECT valor FROM ajustes WHERE clave='secret_key'").fetchone()
        if r:
            return r["valor"]
        key = secrets.token_hex(32)
        con.execute("INSERT INTO ajustes VALUES ('secret_key', ?)", (key,))
        return key


def log(texto, con=None):
    row = (datetime.now().strftime("%Y-%m-%d %H:%M:%S"), texto)
    if con is not None:
        con.execute("INSERT INTO bitacora (fecha, texto) VALUES (?, ?)", row)
        return
    try:
        with db() as c:
            c.execute("INSERT INTO bitacora (fecha, texto) VALUES (?, ?)", row)
    except Exception as e:      # la bitácora nunca debe tapar el error importante
        print("No se pudo escribir en bitácora (%s): %s" % (e, texto), flush=True)


# ---------------------------------------------------------------------------
# CONFIGURACIÓN  (orden: valores por defecto -> config.json -> variables de entorno -> ajustes de la página)
# ---------------------------------------------------------------------------
def load_config():
    cfg = dict(DEFAULTS)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH) as f:
            cfg.update({k: str(v) for k, v in json.load(f).items() if v not in (None, "")})
    for k in DEFAULTS:
        if os.environ.get(k.upper()):
            cfg[k] = os.environ[k.upper()]
    # Limpia espacios pegados por accidente (Google muestra la contraseña de aplicación con espacios)
    for k in ("smtp_usuario", "smtp_remitente", "sftp_usuario", "sftp_host", "smtp_servidor", "smtp_puerto"):
        cfg[k] = str(cfg.get(k, "")).strip()
    cfg["smtp_password"] = str(cfg.get("smtp_password", "")).replace(" ", "").strip()
    try:
        with db() as con:
            for r in con.execute("SELECT clave, valor FROM ajustes"):
                if r["clave"] in EDITABLES:
                    cfg[r["clave"]] = r["valor"]
    except sqlite3.OperationalError:
        pass
    return cfg


def folders(cfg):
    if cfg["modo"] == "produccion":
        return "/Outbound", "/Inbound"
    return "/Test/Outbound", "/Test/Inbound"


# ---------------------------------------------------------------------------
# CORREOS DE AVISO
# ---------------------------------------------------------------------------
def email_ready(cfg):
    if cfg.get("brevo_api_key"):
        return bool(cfg.get("smtp_remitente") or cfg.get("smtp_usuario"))
    return bool(cfg["smtp_usuario"] and cfg["smtp_password"])


def _send_brevo(cfg, to, subject, text):
    """Manda el correo por la API de Brevo (HTTPS, puerto 443: funciona en Railway Hobby)."""
    import urllib.request
    payload = {"sender": {"email": cfg.get("smtp_remitente") or cfg["smtp_usuario"], "name": "SFM Centro EDI"},
               "to": [{"email": t} for t in to], "subject": subject, "textContent": text}
    req = urllib.request.Request("https://api.brevo.com/v3/smtp/email", data=json.dumps(payload).encode(),
                                 headers={"api-key": cfg["brevo_api_key"], "content-type": "application/json",
                                          "accept": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read()
    except urllib.error.HTTPError as e:
        raise RuntimeError("Brevo respondió %s: %s" % (e.code, e.read().decode(errors="replace")[:300]))


def recipients():
    with db() as con:
        return [r["email"] for r in con.execute(
            "SELECT email FROM usuarios WHERE activo=1 AND avisos=1 AND email<>''")]


def smtp_send(cfg, msg):
    """Manda por SMTP. Puerto 465 = conexión segura directa (SSL); 587 = STARTTLS."""
    host, port = cfg["smtp_servidor"], int(cfg["smtp_puerto"])
    ctx = ssl.create_default_context()
    paso = "conectar a %s:%d" % (host, port)
    try:
        if port == 465:
            s = smtplib.SMTP_SSL(host, port, timeout=20, context=ctx)
        else:
            s = smtplib.SMTP(host, port, timeout=20)
        with s:
            if port != 465:
                paso = "iniciar cifrado (STARTTLS)"
                s.ehlo()
                s.starttls(context=ctx)
                s.ehlo()
            paso = "iniciar sesión en Gmail"
            s.login(cfg["smtp_usuario"], cfg["smtp_password"])
            paso = "enviar el mensaje"
            s.send_message(msg)
    except smtplib.SMTPAuthenticationError:
        raise RuntimeError("Gmail rechazó el usuario o la contraseña de aplicación (paso: %s)" % paso)
    except Exception as e:
        raise RuntimeError("Falló al %s: %s" % (paso, e))


def smtp_diagnostico(cfg):
    """Prueba si la red deja salir a los puertos de correo."""
    host = cfg["smtp_servidor"]
    out = []
    for port in (587, 465):
        try:
            with socket.create_connection((host, port), timeout=8) as sock:
                if port == 465:
                    with ssl.create_default_context().wrap_socket(sock, server_hostname=host) as ss:
                        banner = ss.recv(100)
                else:
                    banner = sock.recv(100)
            ok = banner.startswith(b"220")
            out.append("puerto %d: %s" % (port, "ABIERTO ✅" if ok else "responde raro (%r)" % banner[:30]))
        except Exception as e:
            out.append("puerto %d: BLOQUEADO ❌ (%s)" % (port, type(e).__name__))
    return " · ".join(out)


def send_email(subject, body, to=None, wait=False):
    """Manda un correo. Por defecto en segundo plano para no trabar la página."""
    cfg = load_config()
    to = to or recipients()
    if not email_ready(cfg) or not to:
        return False

    def _send():
        try:
            link = cfg["app_url"].rstrip("/")
            text = body + ("\n\nAbrir el Centro EDI: %s" % link if link else "")
            if cfg.get("brevo_api_key"):
                _send_brevo(cfg, to, subject, text)
                log("Correo enviado a %s: %s" % (", ".join(to), subject))
                return
            msg = EmailMessage()
            msg["Subject"] = subject
            msg["From"] = cfg["smtp_remitente"] or cfg["smtp_usuario"]
            msg["To"] = ", ".join(to)
            msg.set_content(text)
            smtp_send(cfg, msg)
            log("Correo enviado a %s: %s" % (", ".join(to), subject))
        except Exception as e:
            log("ERROR al mandar correo (%s): %s" % (subject, e))
            raise

    if wait:
        _send()
    else:
        threading.Thread(target=lambda: _safe(_send), daemon=True).start()
    return True


def _safe(fn):
    try:
        fn()
    except Exception:
        pass


def describe_load(info):
    pick = edi._stop(info, "pickup").get("party", {})
    drop = edi._stop(info, "delivery").get("party", {})
    lines = ["Carga Redwood: %s" % info.get("shipment_id", ""),
             "Recoge: %s - %s, %s" % (pick.get("name", ""), pick.get("city", ""), pick.get("state", "")),
             "Entrega: %s - %s, %s" % (drop.get("name", ""), drop.get("city", ""), drop.get("state", ""))]
    for kind, label in (("pickup", "Fechas recolección"), ("delivery", "Fechas entrega")):
        dates = [fmt_g62(d) for d in edi._stop(info, kind).get("dates", [])]
        if dates:
            lines.append("%s: %s" % (label, "; ".join(dates)))
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# sFTP  (real o simulado)
# ---------------------------------------------------------------------------
class SimSFTP:
    """Imita el sFTP con carpetas locales, para practicar sin tocar Redwood."""
    def __init__(self):
        for sub in ("Outbound", "Inbound", "Test/Outbound", "Test/Inbound"):
            os.makedirs(os.path.join(SIM_DIR, sub), exist_ok=True)

    def _p(self, path):
        return os.path.join(SIM_DIR, path.lstrip("/"))

    def listdir(self, path):
        return sorted(os.listdir(self._p(path)))

    def read(self, path):
        with open(self._p(path), encoding="utf-8", errors="replace") as f:
            return f.read()

    def put(self, local, remote):
        with open(local) as src, open(self._p(remote), "w") as dst:
            dst.write(src.read())

    def close(self):
        pass


class RealSFTP:
    def __init__(self, cfg):
        import paramiko
        faltan = [v for k, v in (("sftp_host", "SFTP_HOST"), ("sftp_usuario", "SFTP_USUARIO"),
                                 ("sftp_password", "SFTP_PASSWORD")) if not cfg[k]]
        if faltan:
            raise RuntimeError("Faltan variables del sFTP: %s" % ", ".join(faltan))
        host, port = cfg["sftp_host"], int(cfg["sftp_port"])
        # Tiempo límite en cada paso: si Redwood no responde, nos rendimos en vez de quedarnos trabados
        try:
            sock = socket.create_connection((host, port), timeout=30)
        except OSError as e:
            raise RuntimeError("No se pudo abrir conexión con %s:%d (%s). Si es 'timed out', "
                               "probablemente Redwood bloquea la IP del servidor." % (host, port, e))
        self.t = paramiko.Transport(sock)
        self.t.banner_timeout = 30
        self.t.auth_timeout = 30
        try:
            self.t.start_client(timeout=30)                 # saludo y cifrado: máx. 30 s
        except Exception as e:
            self.t.close()
            raise RuntimeError("Se conectó a %s:%d pero el servidor no respondió al saludo SFTP en 30 s (%s). "
                               "Puede ser bloqueo por IP o servidor caído." % (host, port, type(e).__name__))
        try:
            self.t.auth_password(cfg["sftp_usuario"], cfg["sftp_password"])
        except paramiko.AuthenticationException:
            self.t.close()
            raise RuntimeError("Redwood rechazó el usuario o la contraseña del sFTP (revisa SFTP_USUARIO y SFTP_PASSWORD).")
        except Exception as e:
            self.t.close()
            raise RuntimeError("Falló el inicio de sesión en el sFTP: %s" % e)
        self.s = paramiko.SFTPClient.from_transport(self.t)
        self.s.get_channel().settimeout(60)

    def listdir(self, path):
        return sorted(self.s.listdir(path))

    def read(self, path):
        with self.s.open(path) as f:
            return f.read().decode("utf-8", errors="replace")

    def put(self, local, remote):
        # confirm=False: no revisamos que el archivo siga ahí, porque Redwood
        # puede recogerlo al instante (y eso NO es un error)
        self.s.put(local, remote, confirm=False)

    def close(self):
        try:
            self.s.close()
        finally:
            self.t.close()


def open_sftp(cfg):
    return SimSFTP() if cfg["modo"] == "simulacion" else RealSFTP(cfg)


def seed_simulation():
    """La primera vez, pone una carga de práctica en el sFTP simulado."""
    target = os.path.join(SIM_DIR, "Test", "Outbound")
    if os.path.isdir(target):
        return
    os.makedirs(target, exist_ok=True)
    src = os.path.join(BASE, "muestra", "204-3PLOGIC-SDMY-PRACTICA01.edi")
    if os.path.exists(src):
        with open(src) as a, open(os.path.join(target, os.path.basename(src)), "w") as b:
            b.write(a.read())


# ---------------------------------------------------------------------------
# ENVIAR ARCHIVOS
# ---------------------------------------------------------------------------
def unique_name(prefix, info):
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    n = 0
    while True:
        name = "%s-SDMY-%s-%s%02d.edi" % (prefix, info["gs_sender"], stamp, n)
        if not os.path.exists(os.path.join(PENDING_DIR, name)) and \
           not os.path.exists(os.path.join(SENT_DIR, name)):
            return name
        n += 1


def queue_file(name, content):
    os.makedirs(PENDING_DIR, exist_ok=True)
    errors = edi.validate(content)
    if errors:
        raise RuntimeError("Archivo inválido %s: %s" % (name, errors))
    with open(os.path.join(PENDING_DIR, name), "w", newline="") as f:
        f.write(content)


def upload_pending(cfg, sftp=None):
    os.makedirs(PENDING_DIR, exist_ok=True)
    os.makedirs(SENT_DIR, exist_ok=True)
    files = sorted(os.listdir(PENDING_DIR))
    if not files:
        return 0
    own = sftp is None
    sftp = sftp or open_sftp(cfg)
    _, inbound = folders(cfg)
    sent = 0
    try:
        for name in files:
            local = os.path.join(PENDING_DIR, name)
            sftp.put(local, "%s/%s" % (inbound, name))
            os.replace(local, os.path.join(SENT_DIR, name))
            with db() as con:
                con.execute("UPDATE eventos SET enviado=? WHERE archivo=?",
                            (datetime.now().strftime("%Y-%m-%d %H:%M"), name))
                log("Subido a %s: %s" % (inbound, name), con)
            sent += 1
    finally:
        if own:
            sftp.close()
    return sent


# ---------------------------------------------------------------------------
# REVISIÓN AUTOMÁTICA
# ---------------------------------------------------------------------------
def check_sftp():
    cfg = load_config()
    outbound, _ = folders(cfg)
    nuevas = 0
    avisos = []
    STATE["revisando"] = True
    try:
        nuevas, avisos = _check_sftp_inner(cfg, outbound)
    finally:
        STATE["revisando"] = False
    STATE["ultima_revision"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    STATE["ultimo_error"] = None
    modo = "" if cfg["modo"] == "produccion" else " [%s]" % cfg["modo"].upper()
    for subject, body in avisos:
        send_email(subject + modo, body)
    check_alerts(cfg)
    return nuevas


def _check_sftp_inner(cfg, outbound):
    nuevas = 0
    avisos = []
    with LOCK:
        sftp = open_sftp(cfg)
        try:
            for name in sftp.listdir(outbound):
                with db() as con:
                    if con.execute("SELECT 1 FROM archivos_vistos WHERE nombre=?", (name,)).fetchone():
                        continue
                raw = sftp.read("%s/%s" % (outbound, name))
                os.makedirs(RECEIVED_DIR, exist_ok=True)
                with open(os.path.join(RECEIVED_DIR, name), "w") as f:
                    f.write(raw)
                with db() as con:
                    con.execute("INSERT INTO archivos_vistos VALUES (?, ?)", (name, datetime.now().isoformat()))
                try:
                    segs, _ = edi.parse_x12(raw)
                    info = edi.extract_204(segs)
                except Exception as e:
                    log("No se pudo leer %s: %s" % (name, e))
                    continue
                if info.get("st_type") != "204":
                    log("Ignorado (no es 204): %s" % name)
                    continue
                avisos.append(handle_204(cfg, name, raw, info))
                nuevas += 1
            upload_pending(cfg, sftp)
        finally:
            sftp.close()
    return nuevas, avisos


def handle_204(cfg, name, raw, info):
    """Guarda la carga, pone el 997 en la fila de envío y regresa el aviso por correo.
    Si "auto_aceptar" está encendido, también manda el 990 de ACEPTACIÓN sin esperar a nadie."""
    carga = info.get("shipment_id", "")
    purpose = info.get("purpose", "00")
    now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    auto = cfg.get("auto_aceptar") == "si"
    aceptar_990 = False
    with db() as con:
        prev = con.execute("SELECT * FROM cargas WHERE carga=? ORDER BY id DESC LIMIT 1", (carga,)).fetchone()
        if purpose == "01" and prev:
            con.execute("UPDATE cargas SET estado='cancelada', motivo='Redwood canceló la carga' WHERE id=?",
                        (prev["id"],))
            log("Carga %s CANCELADA por Redwood" % carga, con)
            aviso = ("❌ Redwood CANCELÓ la carga %s" % carga, describe_load(info))
        elif purpose == "04" and prev:
            if auto:
                # Se re-acepta solo; se conservan viaje/caja/camión y el historial de estatus
                con.execute("UPDATE cargas SET raw=?, archivo=?, proposito='04', estado='aceptada', alerta_enviada=0, "
                            "respondio='Automático', respondida=?, "
                            "motivo='Redwood mandó CAMBIOS (aceptados automáticamente): revisar fechas y paradas' "
                            "WHERE id=?", (raw, name, now, prev["id"]))
                log("Carga %s con CAMBIOS (B2A 04) - ACEPTADA AUTOMÁTICAMENTE" % carga, con)
                aviso = ("✏️ Redwood CAMBIÓ la carga %s (se aceptó sola) - revisa los cambios" % carga,
                         describe_load(info))
                aceptar_990 = True
            else:
                con.execute("UPDATE cargas SET raw=?, archivo=?, proposito='04', estado='nueva', alerta_enviada=0, "
                            "motivo='Redwood mandó CAMBIOS: revisar y responder otra vez' WHERE id=?",
                            (raw, name, prev["id"]))
                log("Carga %s con CAMBIOS (B2A 04)" % carga, con)
                aviso = ("✏️ Redwood CAMBIÓ la carga %s - hay que responder otra vez" % carga, describe_load(info))
        elif purpose == "01":
            log("Cancelación de una carga que no teníamos: %s (no se hace nada)" % carga, con)
            aviso = ("❌ Redwood mandó cancelación de %s (no estaba registrada)" % carga, describe_load(info))
        else:
            if auto:
                con.execute("INSERT INTO cargas (carga, archivo, raw, recibida, modo, estado, proposito, respondio, respondida) "
                            "VALUES (?,?,?,?,?,?,?,?,?)",
                            (carga, name, raw, now, cfg["modo"], "aceptada", purpose, "Automático", now))
                log("Carga nueva %s ACEPTADA AUTOMÁTICAMENTE (%s)" % (carga, name), con)
                aviso = ("✅ Carga NUEVA %s aceptada automáticamente - asignar camión y caja" % carga,
                         describe_load(info))
                aceptar_990 = True
            else:
                con.execute("INSERT INTO cargas (carga, archivo, raw, recibida, modo, estado, proposito) "
                            "VALUES (?,?,?,?,?,?,?)", (carga, name, raw, now, cfg["modo"], "nueva", purpose))
                log("Carga nueva recibida: %s (%s)" % (carga, name), con)
                aviso = ("🟠 Carga NUEVA de Redwood: %s - aceptar o rechazar" % carga, describe_load(info))
    queue_file(unique_name("997", info), edi.make_997(info))
    if aceptar_990:
        pro = (prev["pro"] if (prev is not None and purpose == "04" and prev["pro"]) else None)
        queue_file(unique_name("990", info), edi.make_990(info, accept=True, pro=pro))
    return aviso


def check_alerts(cfg):
    """Avisa UNA vez por carga cuando pasa el tiempo límite sin respuesta."""
    limit = int(cfg["minutos_alerta_990"])
    with db() as con:
        rows = con.execute("SELECT * FROM cargas WHERE estado='nueva' AND COALESCE(alerta_enviada,0)=0").fetchall()
        late = [r for r in rows if minutes_since(r["recibida"]) >= limit]
        for r in late:
            con.execute("UPDATE cargas SET alerta_enviada=1 WHERE id=?", (r["id"],))
    for r in late:
        send_email("🔴 URGENTE: carga %s lleva %d min sin respuesta" % (r["carga"], minutes_since(r["recibida"])),
                   "Redwood espera la respuesta (990).\n\n" + describe_load(info_of(r)))


def poller():
    """Revisor de fondo: el ÚNICO que se conecta con Redwood.
    Trabaja cada X minutos, o de inmediato cuando alguien presiona un botón."""
    while True:
        cfg = load_config()
        try:
            with open(LATIDO) as f:
                otra = json.load(f).get("instancia")
            if otra and otra.split("/")[0] != socket.gethostname():
                print("⚠️ ATENCIÓN: otra copia del programa (%s) está usando el mismo disco." % otra, flush=True)
        except (OSError, ValueError):
            pass
        latido()
        try:
            n = check_sftp()
            print("Revisión sFTP OK (%s): %d nueva(s)" % (cfg["modo"], n), flush=True)
        except Exception as e:
            STATE["ultimo_error"] = "%s: %s" % (datetime.now().strftime("%H:%M"), e)
            print("ERROR al revisar sFTP (%s): %r" % (cfg["modo"], e), flush=True)   # aparece en los Logs de Render
            log("ERROR al revisar sFTP: %s" % e)
            if time.time() - STATE["ultimo_correo_error"] > 3600:   # máximo un correo de error por hora
                STATE["ultimo_correo_error"] = time.time()
                send_email("⚠️ Centro EDI: no se puede conectar con Redwood",
                           "Error: %s\n\nLa página seguirá intentando sola." % e)
        WAKE.wait(timeout=max(1, int(cfg.get("minutos_revision", 5))) * 60)
        WAKE.clear()


# ---------------------------------------------------------------------------
# AYUDANTES
# ---------------------------------------------------------------------------
def info_of(row):
    segs, _ = edi.parse_x12(row["raw"])
    info = edi.extract_204(segs)
    keys = row.keys()
    equipo = (row["remolque"] if "remolque" in keys else "") or (row["camion"] if "camion" in keys else "")
    info["equipment"] = equipo or ""
    return info


def minutes_since(ts):
    try:
        return int((datetime.now() - datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")).total_seconds() // 60)
    except (TypeError, ValueError):
        return 0


def fmt_g62(d):
    names = {"37": "No antes de", "38": "No después de", "53": "Entregar no antes de",
             "54": "Entregar no después de", "69": "Recolección programada", "70": "Entrega programada",
             "10": "Recolección", "68": "Entrega solicitada"}
    date, t = d.get("date", ""), d.get("time", "")
    nice = "%s/%s/%s" % (date[6:8], date[4:6], date[0:4]) if len(date) == 8 else date
    if t and t != "0000":
        nice += " %s:%s" % (t[:2], t[2:4])
    return "%s: %s" % (names.get(d.get("qual"), "Fecha " + d.get("qual", "")), nice)


# ---------------------------------------------------------------------------
# APLICACIÓN WEB
# ---------------------------------------------------------------------------
app = Flask(__name__)
app.config.update(SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax",
                  SESSION_COOKIE_SECURE=EN_NUBE,
                  PERMANENT_SESSION_LIFETIME=60 * 60 * 12)


_REVISOR = {"pid": None}
_REVISOR_LOCK = threading.Lock()


@app.before_request
def arrancar_revisor():
    """Arranca el revisor de fondo UNA vez, en el mismo proceso que atiende las páginas."""
    if os.environ.get("NO_POLLER") or _REVISOR["pid"] == os.getpid():
        return
    with _REVISOR_LOCK:
        if _REVISOR["pid"] != os.getpid():
            _REVISOR["pid"] = os.getpid()
            threading.Thread(target=poller, daemon=True).start()
            print("Revisor de fondo iniciado en el proceso %d (el que atiende las páginas)" % os.getpid(), flush=True)


@app.before_request
def load_user():
    g.user = None
    uid = session.get("uid")
    if uid:
        with db() as con:
            u = con.execute("SELECT * FROM usuarios WHERE id=? AND activo=1", (uid,)).fetchone()
        if u:
            g.user = u
        else:
            session.clear()


def login_required(f):
    @wraps(f)
    def wrap(*a, **kw):
        with db() as con:
            if not con.execute("SELECT 1 FROM usuarios").fetchone():
                return redirect(url_for("primer_admin"))
        if not g.user:
            return redirect(url_for("login"))
        return f(*a, **kw)
    return wrap


def admin_required(f):
    @wraps(f)
    @login_required
    def wrap(*a, **kw):
        if g.user["rol"] != "admin":
            flash("Solo el administrador puede entrar ahí.", "error")
            return redirect(url_for("inicio"))
        return f(*a, **kw)
    return wrap


def render(tpl, **kw):
    return render_template_string(tpl, css=CSS, user=g.user, **kw)


def check_password_rules(pw):
    if len(pw) < 8:
        return "La contraseña debe tener al menos 8 caracteres."
    return None


@app.route("/inicio-sistema", methods=["GET", "POST"])
def primer_admin():
    """Solo aparece la primera vez, cuando todavía no hay usuarios.
    Pide el CÓDIGO DE INSTALACIÓN (variable CODIGO_INSTALACION) para que nadie más
    pueda crear el primer administrador."""
    cfg = load_config()
    codigo = cfg.get("codigo_instalacion", "")
    en_nube = EN_NUBE
    bloqueado = en_nube and not codigo          # en la nube el código es OBLIGATORIO
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    fails = [t for t in LOGIN_FAILS.get(ip, []) if time.time() - t < 600]
    LOGIN_FAILS[ip] = fails
    with db() as con:
        if con.execute("SELECT 1 FROM usuarios").fetchone():
            return redirect(url_for("login"))
        if request.method == "POST" and not bloqueado:
            f = request.form
            err = check_password_rules(f.get("password", ""))
            if len(fails) >= 5:
                err = "Demasiados intentos. Espera 10 minutos."
            elif codigo and not secrets.compare_digest(f.get("codigo", "").strip(), codigo):
                fails.append(time.time())
                err = "Código de instalación incorrecto."
            elif not f.get("usuario", "").strip() or not f.get("nombre", "").strip():
                err = "Llena usuario y nombre."
            elif f.get("password") != f.get("password2"):
                err = "Las contraseñas no coinciden."
            if err:
                flash(err, "error")
            else:
                con.execute("INSERT INTO usuarios (usuario, nombre, email, hash, rol, avisos, activo, creado) "
                            "VALUES (?,?,?,?, 'admin', 1, 1, ?)",
                            (f["usuario"].strip().lower(), f["nombre"].strip(), f.get("email", "").strip(),
                             generate_password_hash(f["password"]), datetime.now().isoformat()))
                log("Se creó el administrador %s" % f["usuario"].strip().lower(), con)
                flash("Administrador creado. Ya puedes entrar.", "ok")
                return redirect(url_for("login"))
    return render_template_string(PRIMER_ADMIN_HTML, css=CSS, pide_codigo=bool(codigo), bloqueado=bloqueado)


@app.route("/login", methods=["GET", "POST"])
def login():
    ip = request.headers.get("X-Forwarded-For", request.remote_addr or "").split(",")[0].strip()
    fails = [t for t in LOGIN_FAILS.get(ip, []) if time.time() - t < 600]
    LOGIN_FAILS[ip] = fails
    if request.method == "POST":
        if len(fails) >= 5:
            flash("Demasiados intentos. Espera 10 minutos.", "error")
        else:
            with db() as con:
                u = con.execute("SELECT * FROM usuarios WHERE usuario=? AND activo=1",
                                (request.form.get("usuario", "").strip().lower(),)).fetchone()
            if u and check_password_hash(u["hash"], request.form.get("password", "")):
                session.clear()
                session.permanent = True
                session["uid"] = u["id"]
                LOGIN_FAILS.pop(ip, None)
                return redirect(url_for("inicio"))
            fails.append(time.time())
            flash("Usuario o contraseña incorrectos.", "error")
    return render_template_string(LOGIN_HTML, css=CSS)


@app.route("/salir")
def salir():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def inicio():
    cfg = load_config()
    with db() as con:
        nuevas = con.execute("SELECT * FROM cargas WHERE estado='nueva' ORDER BY recibida").fetchall()
        curso = con.execute("SELECT * FROM cargas WHERE estado='aceptada' ORDER BY recibida DESC").fetchall()
        fin = con.execute("SELECT * FROM cargas WHERE estado IN ('entregada','rechazada','cancelada') "
                          "ORDER BY id DESC LIMIT 25").fetchall()
        ult = {r["carga_id"]: r for r in con.execute(
            "SELECT e.* FROM eventos e JOIN (SELECT carga_id, MAX(id) m FROM eventos GROUP BY carga_id) x "
            "ON e.id = x.m").fetchall()}
    pend = len(os.listdir(PENDING_DIR)) if os.path.isdir(PENDING_DIR) else 0
    cards = []
    for r in nuevas:
        info = info_of(r)
        cards.append({"row": r, "min": minutes_since(r["recibida"]),
                      "pick": edi._stop(info, "pickup"), "drop": edi._stop(info, "delivery")})
    curso_rows = []
    for r in curso:
        e = ult.get(r["id"])
        curso_rows.append({"row": r, "ultimo": ("%s - %s" % (e["codigo"], CODE_ES[e["codigo"]][0])) if e else "Sin estatus todavía",
                           "fecha": e["fecha"] if e else "", "falta": not (r["pro"] and (r["remolque"] or r["camion"]))})
    return render(INICIO_HTML, cfg=cfg, cards=cards, curso=curso_rows, fin=fin, state=STATE, pend=pend,
                  alerta=int(cfg["minutos_alerta_990"]), fmt_g62=fmt_g62, correo=email_ready(cfg),
                  sin_disco=SIN_DISCO)


@app.route("/revisar", methods=["POST"])
@login_required
def revisar():
    WAKE.set()
    flash("⏳ Revisando Redwood en segundo plano. La página se actualiza sola; si hay un error aparecerá aquí arriba.", "ok")
    return redirect(url_for("inicio"))


def try_upload(cfg):
    """Ya NO sube desde aquí: deja el archivo listo y despierta al revisor de fondo."""
    WAKE.set()
    if cfg["modo"] == "simulacion":
        flash("Listo (SIMULACIÓN: no se envía nada a Redwood).", "ok")
    else:
        flash("Guardado ✔. Se está enviando a Redwood en segundo plano (en el historial cambia de 'pendiente' a la hora de subida).", "ok")


@app.route("/carga/<int:cid>/responder", methods=["POST"])
@login_required
def responder(cid):
    cfg = load_config()
    accept = request.form.get("accion") == "aceptar"
    pro = request.form.get("pro", "").strip()
    remolque = request.form.get("remolque", "").strip()
    camion = request.form.get("camion", "").strip()
    motivo = request.form.get("motivo", "").strip()
    with QLOCK:
        with db() as con:
            r = con.execute("SELECT * FROM cargas WHERE id=?", (cid,)).fetchone()
            if not r or r["estado"] != "nueva":
                flash("Esta carga ya fue respondida.", "error")
                return redirect(url_for("inicio"))
            info = info_of(r)
            # Si no hay número de viaje, el 990 lleva el número de carga de Redwood como PRO
            # (así fue como Redwood aprobó las pruebas).
            queue_file(unique_name("990", info), edi.make_990(info, accept=accept, pro=pro or None))
            con.execute("UPDATE cargas SET estado=?, pro=?, remolque=?, camion=?, respondio=?, respondida=?, motivo=? "
                        "WHERE id=?", ("aceptada" if accept else "rechazada", pro, remolque, camion,
                                       g.user["nombre"], datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                                       "" if accept else motivo, cid))
            log("%s %s la carga %s" % (g.user["nombre"], "ACEPTÓ" if accept else "RECHAZÓ", r["carga"]), con)
    try_upload(cfg)
    return redirect(url_for("carga", cid=cid) if accept else url_for("inicio"))


@app.route("/carga/<int:cid>")
@login_required
def carga(cid):
    with db() as con:
        r = con.execute("SELECT * FROM cargas WHERE id=?", (cid,)).fetchone()
        if not r:
            return redirect(url_for("inicio"))
        eventos = con.execute("SELECT * FROM eventos WHERE carga_id=? ORDER BY id DESC", (cid,)).fetchall()
    info = info_of(r)
    pick = edi._stop(info, "pickup").get("party", {})
    drop = edi._stop(info, "delivery").get("party", {})
    hechos = {e["codigo"] for e in eventos}
    botones = []
    for c in CODE_ORDER:
        desc, where = CODE_ES[c]
        p = pick if where == "pickup" else drop if where == "delivery" else {}
        botones.append({"code": c, "desc": desc, "hecho": c in hechos,
                        "city": p.get("city", ""), "state": p.get("state", ""), "country": p.get("country", "US")})
    return render(CARGA_HTML, r=r, info=info, eventos=eventos, botones=botones,
                  link_214=load_config().get("link_gps_214") == "K1",
                  ahora=datetime.now().strftime("%Y-%m-%dT%H:%M"), fmt_g62=fmt_g62, CODE_ES=CODE_ES)


@app.route("/carga/<int:cid>/datos", methods=["POST"])
@login_required
def datos(cid):
    """Asignar o corregir número de viaje, caja y camión DESPUÉS de aceptar."""
    f = request.form
    with db() as con:
        r = con.execute("SELECT * FROM cargas WHERE id=?", (cid,)).fetchone()
        if not r:
            return redirect(url_for("inicio"))
        new = (f.get("pro", "").strip(), f.get("remolque", "").strip(), f.get("camion", "").strip())
        con.execute("UPDATE cargas SET pro=?, remolque=?, camion=? WHERE id=?", new + (cid,))
        log("%s asignó en carga %s: viaje=%s, caja=%s, camión=%s" % ((g.user["nombre"], r["carga"]) + new), con)
    flash("Datos guardados. Los próximos estatus ya llevarán la caja/camión.", "ok")
    return redirect(url_for("carga", cid=cid))


@app.route("/carga/<int:cid>/estatus", methods=["POST"])
@login_required
def estatus(cid):
    cfg = load_config()
    code = request.form.get("codigo", "")
    if code not in CODE_ES:
        flash("Código inválido", "error")
        return redirect(url_for("carga", cid=cid))
    try:
        when = datetime.strptime(request.form.get("fecha", ""), "%Y-%m-%dT%H:%M")
    except ValueError:
        flash("Fecha u hora inválida", "error")
        return redirect(url_for("carga", cid=cid))
    city = request.form.get("ciudad", "").strip().upper()
    state = request.form.get("estado", "").strip().upper()
    country = request.form.get("pais", "").strip().upper() or "US"
    if not city or not state:
        flash("Escribe ciudad y estado.", "error")
        return redirect(url_for("carga", cid=cid))
    link = request.form.get("link", "").strip() if code == "X6" else ""
    if link and not link.lower().startswith(("http://", "https://")):
        flash("El link de GPS debe empezar con http:// o https://", "error")
        return redirect(url_for("carga", cid=cid))
    if len(link) > 600:
        flash("El link de GPS es demasiado largo (máximo 600 caracteres).", "error")
        return redirect(url_for("carga", cid=cid))
    link_en_214 = link if (link and cfg.get("link_gps_214") == "K1") else None
    _, kind, stop_kind, _ = [x for x in edi.REQUIRED_214 if x[0] == code][0]
    with QLOCK:
        with db() as con:
            r = con.execute("SELECT * FROM cargas WHERE id=?", (cid,)).fetchone()
            if r["estado"] not in ("aceptada", "entregada"):
                flash("Primero hay que aceptar la carga.", "error")
                return redirect(url_for("carga", cid=cid))
            info = info_of(r)
            name = unique_name("214", info)
            queue_file(name, edi.make_214(info, code, kind, stop_kind, when, city=city, state=state, country=country,
                                          link_k1=link_en_214))
            con.execute("INSERT INTO eventos (carga_id, codigo, fecha, ciudad, estado, pais, usuario, archivo, link) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (cid, code, when.strftime("%Y-%m-%d %H:%M"), city, state,
                                                       country, g.user["nombre"], name, link))
            if code == "D1":
                con.execute("UPDATE cargas SET estado='entregada' WHERE id=?", (cid,))
            log("%s reportó %s en carga %s" % (g.user["nombre"], code, r["carga"]), con)
    try_upload(cfg)
    return redirect(url_for("carga", cid=cid))


@app.route("/bitacora")
@login_required
def bitacora():
    with db() as con:
        rows = con.execute("SELECT * FROM bitacora ORDER BY id DESC LIMIT 300").fetchall()
    return render(BITACORA_HTML, rows=rows)


# ----- Mi cuenta -----
@app.route("/mi-cuenta", methods=["GET", "POST"])
@login_required
def mi_cuenta():
    if request.method == "POST":
        f = request.form
        with db() as con:
            if f.get("accion") == "datos":
                con.execute("UPDATE usuarios SET email=?, avisos=? WHERE id=?",
                            (f.get("email", "").strip(), 1 if f.get("avisos") else 0, g.user["id"]))
                flash("Datos guardados.", "ok")
            else:
                if not check_password_hash(g.user["hash"], f.get("actual", "")):
                    flash("La contraseña actual no es correcta.", "error")
                elif check_password_rules(f.get("nueva", "")):
                    flash(check_password_rules(f.get("nueva", "")), "error")
                elif f.get("nueva") != f.get("nueva2"):
                    flash("Las contraseñas nuevas no coinciden.", "error")
                else:
                    con.execute("UPDATE usuarios SET hash=? WHERE id=?",
                                (generate_password_hash(f["nueva"]), g.user["id"]))
                    flash("Contraseña cambiada.", "ok")
        return redirect(url_for("mi_cuenta"))
    return render(MI_CUENTA_HTML)


# ----- Administración -----
@app.route("/usuarios", methods=["GET", "POST"])
@admin_required
def usuarios():
    if request.method == "POST":
        f = request.form
        usuario = f.get("usuario", "").strip().lower()
        err = check_password_rules(f.get("password", ""))
        if not usuario or not f.get("nombre", "").strip():
            err = "Llena usuario y nombre."
        if err:
            flash(err, "error")
        else:
            try:
                with db() as con:
                    con.execute("INSERT INTO usuarios (usuario, nombre, email, hash, rol, avisos, activo, creado) "
                                "VALUES (?,?,?,?,?,?,1,?)",
                                (usuario, f["nombre"].strip(), f.get("email", "").strip(),
                                 generate_password_hash(f["password"]), f.get("rol", "operador"),
                                 1 if f.get("avisos") else 0, datetime.now().isoformat()))
                    log("%s creó el usuario %s" % (g.user["nombre"], usuario), con)
                flash("Usuario %s creado. Pásale su usuario y contraseña." % usuario, "ok")
            except sqlite3.IntegrityError:
                flash("Ese usuario ya existe.", "error")
        return redirect(url_for("usuarios"))
    with db() as con:
        rows = con.execute("SELECT * FROM usuarios ORDER BY activo DESC, nombre").fetchall()
    return render(USUARIOS_HTML, rows=rows)


@app.route("/usuarios/<int:uid>", methods=["POST"])
@admin_required
def usuario_editar(uid):
    f = request.form
    with db() as con:
        u = con.execute("SELECT * FROM usuarios WHERE id=?", (uid,)).fetchone()
        if not u:
            return redirect(url_for("usuarios"))
        rol = f.get("rol", u["rol"])
        activo = 1 if f.get("activo") else 0
        if uid == g.user["id"] and (rol != "admin" or not activo):
            flash("No puedes quitarte el admin ni desactivarte a ti mismo.", "error")
            return redirect(url_for("usuarios"))
        con.execute("UPDATE usuarios SET nombre=?, email=?, rol=?, avisos=?, activo=? WHERE id=?",
                    (f.get("nombre", u["nombre"]).strip(), f.get("email", "").strip(), rol,
                     1 if f.get("avisos") else 0, activo, uid))
        if f.get("password"):
            err = check_password_rules(f["password"])
            if err:
                flash(err, "error")
                return redirect(url_for("usuarios"))
            con.execute("UPDATE usuarios SET hash=? WHERE id=?", (generate_password_hash(f["password"]), uid))
        log("%s modificó el usuario %s" % (g.user["nombre"], u["usuario"]), con)
    flash("Usuario actualizado.", "ok")
    return redirect(url_for("usuarios"))


@app.route("/ajustes", methods=["GET", "POST"])
@admin_required
def ajustes():
    cfg = load_config()
    if request.method == "POST":
        f = request.form
        if f.get("accion") == "probar_correo":
            to = [g.user["email"]] if g.user["email"] else []
            if not to:
                flash("Primero pon tu correo en 'Mi cuenta'.", "error")
            elif not email_ready(cfg):
                flash("Faltan los datos del correo (BREVO_API_KEY y SMTP_REMITENTE).", "error")
            else:
                try:
                    send_email("✅ Prueba del Centro EDI de SFM", "Si recibes esto, los avisos por correo funcionan.",
                               to=to, wait=True)
                    flash("Correo de prueba enviado a %s." % to[0], "ok")
                except Exception as e:
                    flash("No se pudo mandar el correo: %s" % e, "error")
                    if not cfg.get("brevo_api_key"):
                        flash("Diagnóstico de red hacia %s → %s" % (cfg["smtp_servidor"], smtp_diagnostico(cfg)), "error")
            return redirect(url_for("ajustes"))
        modo = f.get("modo")
        if modo == "produccion" and cfg["modo"] != "produccion" and f.get("confirmar") != "PRODUCCION":
            flash('Para pasar a PRODUCCIÓN escribe PRODUCCION en la casilla de confirmación.', "error")
            return redirect(url_for("ajustes"))
        try:
            vals = {"modo": modo if modo in ("simulacion", "prueba", "produccion") else cfg["modo"],
                    "minutos_revision": str(max(1, int(f.get("minutos_revision", 5)))),
                    "minutos_alerta_990": str(max(1, int(f.get("minutos_alerta_990", 30)))),
                    "link_gps_214": "K1" if f.get("link_gps_214") == "K1" else "no",
                    "auto_aceptar": "si" if f.get("auto_aceptar") == "si" else "no"}
        except ValueError:
            flash("Los minutos deben ser números.", "error")
            return redirect(url_for("ajustes"))
        with db() as con:
            for k, v in vals.items():
                con.execute("INSERT OR REPLACE INTO ajustes VALUES (?, ?)", (k, v))
            log("%s cambió ajustes: %s" % (g.user["nombre"], vals), con)
        flash("Ajustes guardados.", "ok")
        return redirect(url_for("ajustes"))
    return render(AJUSTES_HTML, cfg=cfg, correo=email_ready(cfg), sftp_pw=bool(cfg["sftp_password"]),
                  dest=recipients(), data_dir=DATA_DIR, disco=revisar_disco())


# ---------------------------------------------------------------------------
# DISEÑO
# ---------------------------------------------------------------------------
CSS = """
*{box-sizing:border-box} body{font-family:-apple-system,Segoe UI,Roboto,Arial,sans-serif;margin:0;background:#f3f4f6;color:#111827}
header{background:#0f2a44;color:#fff;padding:14px 24px;display:flex;align-items:center;gap:16px;flex-wrap:wrap}
header h1{font-size:20px;margin:0;flex:1} header a{color:#cbd5e1;text-decoration:none;font-size:14px} header a:hover{color:#fff}
main{max-width:1100px;margin:0 auto;padding:20px}
h2{font-size:18px;margin:28px 0 10px} .muted{color:#6b7280;font-size:13px}
.card{background:#fff;border-radius:10px;padding:16px;margin-bottom:14px;box-shadow:0 1px 3px rgba(0,0,0,.08)}
.card.urgente{border-left:6px solid #dc2626} .card.nueva{border-left:6px solid #f59e0b}
.row{display:flex;gap:16px;flex-wrap:wrap} .col{flex:1;min-width:220px}
.big{font-size:20px;font-weight:700}
.badge{display:inline-block;padding:3px 10px;border-radius:999px;font-size:12px;font-weight:700}
.b-sim{background:#e0e7ff;color:#3730a3} .b-prueba{background:#fef3c7;color:#92400e} .b-prod{background:#dcfce7;color:#166534}
.b-red{background:#fee2e2;color:#991b1b} .b-ok{background:#dcfce7;color:#166534} .b-gray{background:#e5e7eb;color:#374151} .b-amb{background:#fef3c7;color:#92400e}
input,select{padding:9px;border:1px solid #d1d5db;border-radius:8px;font-size:15px;font-family:inherit}
button,.btn{padding:10px 16px;border:0;border-radius:8px;font-size:15px;font-weight:600;cursor:pointer;text-decoration:none;display:inline-block}
.verde{background:#16a34a;color:#fff} .rojo{background:#dc2626;color:#fff} .azul{background:#2563eb;color:#fff} .gris{background:#e5e7eb;color:#111}
table{width:100%;border-collapse:collapse;background:#fff;border-radius:10px;overflow:hidden}
th,td{text-align:left;padding:10px;border-bottom:1px solid #f0f0f0;font-size:14px;vertical-align:middle} th{background:#f9fafb;color:#374151}
.flash{padding:12px;border-radius:8px;margin-bottom:12px} .flash.ok{background:#dcfce7} .flash.error{background:#fee2e2}
.grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(320px,1fr));gap:12px}
.st{background:#fff;border-radius:10px;padding:14px;box-shadow:0 1px 3px rgba(0,0,0,.08)} .st.hecho{opacity:.8;border-left:5px solid #16a34a}
.st form{display:flex;flex-wrap:wrap;gap:6px;margin-top:8px} .st input{width:100%}
.tres{display:flex;gap:6px;width:100%} .tres input{flex:1;min-width:0}
label.f{display:block;margin-bottom:10px} label.f span{display:block;font-size:13px;color:#6b7280;margin-bottom:3px}
.small input,.small select{padding:6px;font-size:13px} .small button{padding:6px 10px;font-size:13px}
"""

LAYOUT_TOP = """<!doctype html><html lang="es"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{% block t %}SFM EDI{% endblock %}</title>
<style>{{ css|safe }}</style>{% block head %}{% endblock %}</head><body>
<header><h1>SFM · Centro EDI Redwood / Leviton</h1>
<a href="/">Inicio</a><a href="/bitacora">Bitácora</a>
{% if user.rol == 'admin' %}<a href="/usuarios">Usuarios</a><a href="/ajustes">Ajustes</a>{% endif %}
<a href="/mi-cuenta">👤 {{ user.nombre }}</a><a href="/salir">Salir</a></header>
<main>{% with m = get_flashed_messages(with_categories=true) %}{% for c, t in m %}<div class="flash {{c}}">{{t}}</div>{% endfor %}{% endwith %}
"""

FLASHES = """{% with m = get_flashed_messages(with_categories=true) %}{% for c, t in m %}<div class="flash {{c}}">{{t}}</div>{% endfor %}{% endwith %}"""

LOGIN_HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Entrar · SFM EDI</title><style>{{ css|safe }}</style></head><body>
<main style="max-width:380px;margin-top:80px"><div class="card"><h2 style="margin-top:0">SFM · Centro EDI</h2>""" + FLASHES + """
<form method="post"><label class="f"><span>Usuario</span><input name="usuario" style="width:100%" autocapitalize="none" required></label>
<label class="f"><span>Contraseña</span><input name="password" type="password" style="width:100%" required></label>
<button class="azul" style="width:100%">Entrar</button></form></div></main></body></html>"""

PRIMER_ADMIN_HTML = """<!doctype html><html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>Primer uso · SFM EDI</title><style>{{ css|safe }}</style></head><body>
<main style="max-width:420px;margin-top:60px"><div class="card"><h2 style="margin-top:0">Bienvenido · Crear administrador</h2>
<p class="muted">Esto solo aparece la primera vez. El administrador puede crear usuarios y cambiar ajustes.</p>""" + FLASHES + """
{% if bloqueado %}<div class="flash error">Por seguridad, falta configurar el <b>código de instalación</b>.
En Render ve a tu servicio → <b>Environment</b> → agrega la variable <b>CODIGO_INSTALACION</b> con un código que solo tú sepas, guarda y vuelve a abrir esta página.</div>
{% else %}<form method="post">
{% if pide_codigo %}<label class="f"><span>Código de instalación (el que pusiste en Render)</span><input name="codigo" type="password" style="width:100%" required></label>{% endif %}
<label class="f"><span>Usuario (para entrar)</span><input name="usuario" style="width:100%" autocapitalize="none" required></label>
<label class="f"><span>Nombre completo</span><input name="nombre" style="width:100%" required></label>
<label class="f"><span>Correo (para avisos)</span><input name="email" type="email" style="width:100%"></label>
<label class="f"><span>Contraseña (mínimo 8)</span><input name="password" type="password" style="width:100%" required></label>
<label class="f"><span>Repite la contraseña</span><input name="password2" type="password" style="width:100%" required></label>
<button class="azul" style="width:100%">Crear administrador</button></form>{% endif %}</div></main></body></html>"""

INICIO_HTML = LAYOUT_TOP.replace("{% block head %}{% endblock %}",
    '<meta http-equiv="refresh" content="60">').replace("{% block t %}SFM EDI{% endblock %}",
    "{% if cards %}({{ cards|length }}) {% endif %}SFM EDI") + """
<div class="row" style="align-items:center">
 <div class="col">
  {% if cfg.modo == 'produccion' %}<span class="badge b-prod">PRODUCCIÓN</span>
  {% elif cfg.modo == 'prueba' %}<span class="badge b-prueba">PRUEBA (Test)</span>
  {% else %}<span class="badge b-sim">SIMULACIÓN (práctica, no se envía nada a Redwood)</span>{% endif %}
  {% if not correo %}<span class="badge b-gray">Avisos por correo sin configurar</span>{% endif %}
  {% if cfg.auto_aceptar == 'si' %}<span class="badge b-amb">✅ Aceptación automática ENCENDIDA</span>{% endif %}
  <div class="muted" style="margin-top:6px">Última revisión del sFTP: {{ state.ultima_revision or 'todavía no' }} · se revisa cada {{ cfg.minutos_revision }} min · la página se actualiza sola cada minuto</div>
  {% if sin_disco %}<div class="flash error" style="margin-top:8px">⚠️ <b>Falta el disco permanente.</b> Agrega un volumen en /data y la variable DATA_DIR=/data, o los datos se BORRARÁN al actualizar.</div>{% endif %}
  {% if state.revisando %}<div class="flash ok" style="margin-top:8px">⏳ Conectando con Redwood en este momento...</div>{% endif %}
  {% if state.ultimo_error %}<div class="flash error" style="margin-top:8px">⚠️ Error de conexión: {{ state.ultimo_error }}</div>{% endif %}
  {% if pend %}<div class="flash error" style="margin-top:8px">⚠️ {{ pend }} archivo(s) esperando subirse a Redwood. Se reintenta solo.</div>{% endif %}
 </div>
 <form method="post" action="/revisar"><button class="azul">🔄 Revisar ahora</button></form>
</div>

<h2>🟠 Cargas nuevas — hay que responder ({{ cards|length }})</h2>
{% if not cards %}<div class="card muted">No hay cargas nuevas. Cuando Redwood mande una, aparecerá aquí.</div>{% endif %}
{% for c in cards %}
<div class="card {{ 'urgente' if c.min >= alerta else 'nueva' }}">
 <div class="row">
  <div class="col"><div class="muted">Carga Redwood</div><div class="big">{{ c.row.carga }}</div>
   {% if c.row.proposito == '04' %}<span class="badge b-red">CAMBIOS de Redwood</span>{% endif %}
   <div class="muted" style="margin-top:6px">Llegó: {{ c.row.recibida }} ·
   {% if c.min >= alerta %}<b style="color:#dc2626">hace {{ c.min }} min — ¡responder ya!</b>{% else %}hace {{ c.min }} min{% endif %}</div>
   {% if c.row.motivo %}<div class="muted"><b>{{ c.row.motivo }}</b></div>{% endif %}</div>
  <div class="col"><div class="muted">📦 Recoge</div><b>{{ c.pick.party.name if c.pick.party else '' }}</b><br>
   {{ c.pick.party.city if c.pick.party else '' }}, {{ c.pick.party.state if c.pick.party else '' }}
   {% for d in c.pick.dates %}<div class="muted">{{ fmt_g62(d) }}</div>{% endfor %}</div>
  <div class="col"><div class="muted">🏁 Entrega</div><b>{{ c.drop.party.name if c.drop.party else '' }}</b><br>
   {{ c.drop.party.city if c.drop.party else '' }}, {{ c.drop.party.state if c.drop.party else '' }}
   {% for d in c.drop.dates %}<div class="muted">{{ fmt_g62(d) }}</div>{% endfor %}</div>
 </div>
 <form method="post" action="/carga/{{ c.row.id }}/responder" style="margin-top:14px">
  <div class="row" style="align-items:flex-end;gap:10px">
   <div><div class="muted">No. de viaje SFM (opcional)</div><input name="pro" placeholder="Se puede poner después" size="16"></div>
   <div><div class="muted">Caja (opcional)</div><input name="remolque" placeholder="Ej. 5301" size="9"></div>
   <div><div class="muted">Camión (opcional)</div><input name="camion" placeholder="Ej. 112" size="9"></div>
   <button class="verde" name="accion" value="aceptar">✅ Aceptar carga</button>
  </div>
  <div class="row" style="align-items:flex-end;gap:10px;margin-top:10px">
   <input name="motivo" placeholder="Motivo si rechazas (opcional)" size="30">
   <button class="rojo" name="accion" value="rechazar" onclick="return confirm('¿Seguro que quieres RECHAZAR esta carga?')">❌ Rechazar</button>
  </div>
 </form>
</div>
{% endfor %}

<h2>🚚 Viajes en curso ({{ curso|length }})</h2>
{% if curso %}<table><tr><th>Carga</th><th>Viaje SFM</th><th>Caja / Camión</th><th>Último estatus</th><th>Cuándo</th><th></th></tr>
{% for c in curso %}<tr><td><b>{{ c.row.carga }}</b></td><td>{{ c.row.pro or '—' }}</td>
<td>{{ c.row.remolque or '—' }} / {{ c.row.camion or '—' }} {% if c.falta %}<span class="badge b-amb">falta asignar</span>{% endif %}</td>
<td>{{ c.ultimo }}</td><td>{{ c.fecha }}</td>
<td><a class="btn azul" href="/carga/{{ c.row.id }}">Abrir →</a></td></tr>{% endfor %}</table>
{% else %}<div class="card muted">No hay viajes en curso.</div>{% endif %}

<h2>✔️ Terminadas / rechazadas / canceladas</h2>
{% if fin %}<table><tr><th>Carga</th><th>Estado</th><th>Viaje SFM</th><th>Respondió</th><th></th></tr>
{% for r in fin %}<tr><td>{{ r.carga }}</td><td>
{% if r.estado=='entregada' %}<span class="badge b-ok">Entregada</span>{% elif r.estado=='rechazada' %}<span class="badge b-gray">Rechazada</span>{% else %}<span class="badge b-red">Cancelada</span>{% endif %}
</td><td>{{ r.pro or '' }}</td><td>{{ r.respondio or '' }}</td><td><a href="/carga/{{ r.id }}">Ver</a></td></tr>{% endfor %}</table>
{% else %}<div class="card muted">Todavía no hay.</div>{% endif %}
</main></body></html>"""

CARGA_HTML = LAYOUT_TOP + """
<a href="/" class="muted">← Volver</a>
<div class="card" style="margin-top:10px"><div class="row">
 <div class="col"><div class="muted">Carga Redwood</div><div class="big">{{ r.carga }}</div>
  <div class="muted">Estado: <b>{{ r.estado }}</b> · Respondió: {{ r.respondio or '-' }} {{ r.respondida or '' }}</div>
  {% if r.motivo %}<div class="muted">{{ r.motivo }}</div>{% endif %}</div>
 {% for s in info.stops %}<div class="col"><div class="muted">Parada {{ s.seq }} · {{ '📦 Recoge' if s.reason in ('LD','CL','PL') else '🏁 Entrega' }}</div>
  <b>{{ s.party.name if s.party else '' }}</b><br>{{ s.party.address if s.party else '' }}<br>
  {{ s.party.city if s.party else '' }}, {{ s.party.state if s.party else '' }} {{ s.party.zip if s.party else '' }}
  {% for d in s.dates %}<div class="muted">{{ fmt_g62(d) }}</div>{% endfor %}</div>{% endfor %}
</div></div>

{% if r.estado in ('aceptada','entregada') %}
<h2>Asignación del viaje</h2>
<form method="post" action="/carga/{{ r.id }}/datos" class="card row" style="align-items:flex-end;gap:12px">
 <div><div class="muted">No. de viaje SFM</div><input name="pro" value="{{ r.pro or '' }}" size="16"></div>
 <div><div class="muted">Caja</div><input name="remolque" value="{{ r.remolque or '' }}" size="10"></div>
 <div><div class="muted">Camión</div><input name="camion" value="{{ r.camion or '' }}" size="10"></div>
 <button class="azul">💾 Guardar</button>
 <div class="muted" style="flex-basis:100%">La caja (o el camión si no hay caja) se manda en los estatus. El número de viaje es para control interno de SFM;
 si no se puso al aceptar, Redwood recibió el número de carga {{ r.carga }} como referencia.</div>
</form>

<h2>Reportar estatus a Redwood</h2>
<p class="muted">Pon la fecha y hora REAL del evento (hora local del lugar donde pasó) y presiona el botón. Las ciudades ya vienen llenas; para "En camino" escribe dónde va el camión.</p>
{% if not (r.remolque or r.camion) %}<div class="flash error">Todavía no hay caja ni camión asignados. Puedes mandar estatus, pero es mejor asignarlos arriba primero.</div>{% endif %}
<div class="grid">
{% for b in botones %}
<div class="st {{ 'hecho' if b.hecho }}"><b>{{ b.code }} · {{ b.desc }}</b> {% if b.hecho %}<span class="badge b-ok">enviado</span>{% endif %}
 <form method="post" action="/carga/{{ r.id }}/estatus">
  <input type="hidden" name="codigo" value="{{ b.code }}">
  <input type="datetime-local" name="fecha" value="{{ ahora }}" required>
  {% if b.code == 'X6' %}<input type="url" name="link" placeholder="🔗 Link GPS (Motive / MasterTrack) — opcional">
  <div class="muted" style="width:100%">{% if link_214 %}El link SÍ se manda a Redwood dentro del 214.{% else %}El link se guarda aquí (todavía no se manda a Redwood).{% endif %}</div>{% endif %}
  <div class="tres"><input name="ciudad" placeholder="Ciudad" value="{{ b.city }}" required>
  <input name="estado" placeholder="Edo" value="{{ b.state }}" required style="max-width:70px">
  <input name="pais" placeholder="País" value="{{ b.country }}" style="max-width:70px"></div>
  <button class="{{ 'gris' if b.hecho else 'azul' }}" style="width:100%" onclick="return confirm('¿Enviar {{ b.code }} - {{ b.desc }} a Redwood?')">{{ 'Enviar otra vez' if b.hecho else 'Enviar a Redwood' }}</button>
 </form></div>
{% endfor %}
</div>
{% endif %}

<h2>Historial de estatus enviados</h2>
{% if eventos %}<table><tr><th>Código</th><th>Fecha/hora</th><th>Lugar</th><th>Quién</th><th>Subido</th></tr>
{% for e in eventos %}<tr><td><b>{{ e.codigo }}</b> {{ CODE_ES[e.codigo][0] }}{% if e.link %}<br><a href="{{ e.link }}" target="_blank" rel="noopener noreferrer">🔗 Ver GPS</a>{% endif %}</td><td>{{ e.fecha }}</td><td>{{ e.ciudad }}, {{ e.estado }} {{ e.pais }}</td>
<td>{{ e.usuario }}</td><td>{% if e.enviado %}<span class="badge b-ok">{{ e.enviado }}</span>{% else %}<span class="badge b-red">pendiente</span>{% endif %}</td></tr>{% endfor %}</table>
{% else %}<div class="card muted">Todavía no se ha enviado ningún estatus.</div>{% endif %}
</main></body></html>"""

BITACORA_HTML = LAYOUT_TOP + """<h2>Bitácora (todo lo que ha pasado)</h2>
<table><tr><th>Fecha</th><th>Qué pasó</th></tr>{% for r in rows %}<tr><td style="white-space:nowrap">{{ r.fecha }}</td><td>{{ r.texto }}</td></tr>{% endfor %}</table>
</main></body></html>"""

MI_CUENTA_HTML = LAYOUT_TOP + """<h2>Mi cuenta</h2>
<div class="row">
<form method="post" class="card col"><input type="hidden" name="accion" value="datos">
 <div class="muted">Usuario: <b>{{ user.usuario }}</b> · Rol: <b>{{ user.rol }}</b></div><br>
 <label class="f"><span>Mi correo</span><input name="email" type="email" value="{{ user.email or '' }}" style="width:100%"></label>
 <label><input type="checkbox" name="avisos" {{ 'checked' if user.avisos }}> Quiero recibir avisos por correo (cargas nuevas, urgentes, cancelaciones)</label><br><br>
 <button class="azul">Guardar</button></form>
<form method="post" class="card col"><input type="hidden" name="accion" value="password">
 <label class="f"><span>Contraseña actual</span><input name="actual" type="password" style="width:100%" required></label>
 <label class="f"><span>Nueva contraseña (mínimo 8)</span><input name="nueva" type="password" style="width:100%" required></label>
 <label class="f"><span>Repite la nueva</span><input name="nueva2" type="password" style="width:100%" required></label>
 <button class="azul">Cambiar contraseña</button></form>
</div></main></body></html>"""

USUARIOS_HTML = LAYOUT_TOP + """<h2>Usuarios</h2>
<table class="small"><tr><th>Usuario</th><th>Nombre</th><th>Correo</th><th>Rol</th><th>Avisos</th><th>Activo</th><th>Nueva contraseña</th><th></th></tr>
{% for u in rows %}<tr><form method="post" action="/usuarios/{{ u.id }}">
<td><b>{{ u.usuario }}</b></td>
<td><input name="nombre" value="{{ u.nombre }}" size="14"></td>
<td><input name="email" value="{{ u.email or '' }}" size="18"></td>
<td><select name="rol"><option value="operador" {{ 'selected' if u.rol=='operador' }}>Operador</option><option value="admin" {{ 'selected' if u.rol=='admin' }}>Admin</option></select></td>
<td><input type="checkbox" name="avisos" {{ 'checked' if u.avisos }}></td>
<td><input type="checkbox" name="activo" {{ 'checked' if u.activo }}></td>
<td><input name="password" type="password" placeholder="(no cambiar)" size="11"></td>
<td><button class="azul">Guardar</button></td></form></tr>{% endfor %}</table>
<p class="muted">Para quitarle el acceso a alguien, desmarca "Activo". Su historial se conserva.</p>

<h2>Agregar usuario</h2>
<form method="post" class="card row" style="align-items:flex-end;gap:10px">
 <div><div class="muted">Usuario</div><input name="usuario" required autocapitalize="none" size="12"></div>
 <div><div class="muted">Nombre</div><input name="nombre" required size="16"></div>
 <div><div class="muted">Correo</div><input name="email" type="email" size="20"></div>
 <div><div class="muted">Contraseña (mín. 8)</div><input name="password" type="password" required size="12"></div>
 <div><div class="muted">Rol</div><select name="rol"><option value="operador">Operador</option><option value="admin">Admin</option></select></div>
 <label><input type="checkbox" name="avisos" checked> Avisos por correo</label>
 <button class="verde">➕ Agregar</button>
</form>
<p class="muted"><b>Operador:</b> acepta/rechaza cargas y manda estatus. <b>Admin:</b> además maneja usuarios y ajustes.</p>
</main></body></html>"""

AJUSTES_HTML = LAYOUT_TOP + """<h2>Ajustes</h2>
<form method="post" class="card">
 <label class="f"><span>Modo de trabajo</span>
  <select name="modo">
   <option value="simulacion" {{ 'selected' if cfg.modo=='simulacion' }}>Simulación (práctica, no se manda nada)</option>
   <option value="prueba" {{ 'selected' if cfg.modo=='prueba' }}>Prueba (carpetas /Test de Redwood)</option>
   <option value="produccion" {{ 'selected' if cfg.modo=='produccion' }}>PRODUCCIÓN (cargas reales)</option>
  </select></label>
 {% if cfg.modo != 'produccion' %}<label class="f"><span>Para pasar a PRODUCCIÓN escribe aquí: PRODUCCION</span><input name="confirmar" autocapitalize="characters"></label>{% endif %}
 <label class="f"><span>Revisar el sFTP cada (minutos)</span><input name="minutos_revision" value="{{ cfg.minutos_revision }}" size="5"></label>
 <label class="f"><span>Poner la carga en ROJO y avisar después de (minutos sin responder)</span><input name="minutos_alerta_990" value="{{ cfg.minutos_alerta_990 }}" size="5"></label>
 <label class="f"><span>Aceptar cargas automáticamente</span>
  <select name="auto_aceptar">
   <option value="no" {{ 'selected' if cfg.auto_aceptar != 'si' }}>No — una persona acepta o rechaza cada carga</option>
   <option value="si" {{ 'selected' if cfg.auto_aceptar == 'si' }}>Sí — aceptar TODAS las cargas de Redwood al llegar</option>
  </select></label>
 {% if cfg.auto_aceptar == 'si' %}<div class="flash error">Aceptación automática ENCENDIDA: cada carga que mande Redwood queda aceptada (compromiso de cubrirla). Si no se puede cubrir, hay que avisar a Redwood a mano.</div>{% endif %}
 <label class="f"><span>Link GPS del X6 (Motive / MasterTrack)</span>
  <select name="link_gps_214">
   <option value="no" {{ 'selected' if cfg.link_gps_214 != 'K1' }}>Solo guardarlo en la página (no se manda a Redwood)</option>
   <option value="K1" {{ 'selected' if cfg.link_gps_214 == 'K1' }}>Mandarlo dentro del 214 (segmentos K1) — solo si Redwood lo aprobó</option>
  </select></label>
 <button class="azul">Guardar ajustes</button>
</form>

<h2>Estado de la conexión</h2>
<div class="card">
 <p>Disco de datos: {% if disco.escribible %}<span class="badge b-ok">escribible ✓</span>{% else %}<span class="badge b-red">NO se puede escribir</span> {{ disco.error }}{% endif %}
  <span class="muted">· {{ disco.libre_mb }} MB libres · {{ data_dir }}</span></p>
 <p>Contraseña del sFTP: {% if sftp_pw %}<span class="badge b-ok">configurada</span>{% else %}<span class="badge b-red">falta</span> (variable SFTP_PASSWORD){% endif %}</p>
 <p>Correo de avisos: {% if correo %}<span class="badge b-ok">configurado ({{ cfg.smtp_remitente or cfg.smtp_usuario }})</span>{% else %}<span class="badge b-red">falta</span> (variables BREVO_API_KEY y SMTP_REMITENTE){% endif %}</p>
 <p class="muted">Reciben avisos: {{ dest|join(', ') if dest else 'nadie todavía (activa "avisos" y pon correo en Usuarios)' }}</p>
 <p class="muted">Las contraseñas no se ven ni se cambian aquí por seguridad: se ponen en Render → tu servicio → Environment.</p>
 <form method="post"><input type="hidden" name="accion" value="probar_correo"><button class="gris">📧 Mandarme un correo de prueba</button></form>
</div>
</main></body></html>"""


# ---------------------------------------------------------------------------
# ARRANQUE  (sirve igual para "python3 app.py" y para Railway/gunicorn)
# ---------------------------------------------------------------------------
init_db()
app.secret_key = get_secret_key()
seed_simulation()
# OJO: el revisor de fondo NO se arranca aquí. Algunas plataformas (como Render) cargan este
# archivo en el proceso principal de gunicorn y luego crean OTRO proceso para atender páginas.
# Si arrancáramos aquí, habría dos programas peleándose por la base de datos.
# Se arranca en la primera visita, dentro del proceso que atiende las páginas (ver arrancar_revisor).

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8080))
    print("\n  SFM Centro EDI corriendo en modo: %s" % load_config()["modo"].upper())
    print("  Abre en esta computadora:  http://localhost:%d\n" % port)
    app.run(host="0.0.0.0", port=port, debug=False, threaded=True)
