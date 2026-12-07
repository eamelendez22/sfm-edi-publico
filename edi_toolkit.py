#!/usr/bin/env python3
"""
SDMY EDI Toolkit  -  Servicios de Fletes y Maniobras (SCAC: SDMY)
=================================================================
Este programa es tu "equipo EDI" para Redwood / Leviton.

Qué hace:
  1. Lee un archivo EDI 204 (oferta de carga / Load Tender) que manda Redwood.
  2. Genera la respuesta 997 (acuse técnico: "recibí tu archivo y está bien formado").
  3. Genera la respuesta 990 (aceptar o rechazar la carga).
  4. Genera los 214 (actualizaciones de estatus: llegué, salí, entregué, etc.).

Cómo usarlo (desde la Terminal):
  python3 edi_toolkit.py procesar QA204.edi                 -> 997 + 990 + todos los 214 de prueba
  python3 edi_toolkit.py procesar QA204.edi --rechazar      -> 997 + 990 de RECHAZO
  python3 edi_toolkit.py ver QA204.edi                      -> muestra el 204 de forma legible

Conceptos básicos de EDI X12 (para que entiendas los archivos):
  - Un archivo EDI es texto. Se divide en SEGMENTOS (terminan con "~").
  - Cada segmento se divide en ELEMENTOS (separados con "*").
  - Ejemplo:  B10*PRO123*LOAD456*SDMY~   -> segmento B10 con 3 elementos.
  - "Sobres" (envelopes): ISA/IEA envuelve todo el archivo, GS/GE envuelve
    un grupo de documentos, ST/SE envuelve un documento (un 214, un 990...).
"""

import argparse
import json
import os
import sys
from datetime import datetime, timedelta

# ---------------------------------------------------------------------------
# CONFIGURACIÓN DE SFM  (datos que Redwood te dio en el correo)
# ---------------------------------------------------------------------------
CARRIER = {
    "scac": "SDMY",          # Tu código SCAC
    "isa_qualifier": "02",   # "02" = el ID es un código SCAC
    "isa_id": "SDMY",        # Tu ID en el sobre ISA
    "gs_id": "SDMY",         # Tu ID en el sobre GS
}

# Archivo donde guardamos los números de control (deben ser únicos y crecer)
CONTROL_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "control_numbers.json")

# Los 9 códigos de estatus que Redwood exige para cargas TL (camión completo)
# tipo "status" = va en AT7-01 ; tipo "appt" = cita, va en AT7-03
REQUIRED_214 = [
    # código, tipo,    parada,    descripción
    ("AA", "appt",   "pickup",   "Pick-up Appointment Date and/or Time"),
    ("AB", "appt",   "delivery", "Delivery Appointment Date and/or Time"),
    ("X3", "status", "pickup",   "Arrived at Pick-up Location"),
    ("AF", "status", "pickup",   "Carrier Departed Pick-up Location with Shipment"),
    ("X6", "status", "enroute",  "En Route to Delivery Location"),
    ("AG", "status", "delivery", "Estimated Delivery"),
    ("X2", "status", "delivery", "Estimated Date/Time of Arrival at Consignee"),
    ("X1", "status", "delivery", "Arrived at Delivery Location"),
    ("D1", "status", "delivery", "Completed Unloading at Delivery Location"),
]


# ---------------------------------------------------------------------------
# 1) LEER (PARSEAR) UN ARCHIVO X12
# ---------------------------------------------------------------------------
def parse_x12(text):
    """Convierte el texto EDI en una lista de segmentos.
    Cada segmento es una lista: ['B2', '', 'SDMY', '', 'LOAD123', ...]
    Los separadores se leen del propio ISA (siempre mide 106 caracteres)."""
    text = text.lstrip("﻿").lstrip()
    if not text.startswith("ISA"):
        raise ValueError("El archivo no empieza con ISA: no parece EDI X12.")
    elem_sep = text[3]          # normalmente "*"
    sub_sep = text[104]         # normalmente ">" o ":"
    seg_term = text[105]        # normalmente "~"
    segments = []
    for raw in text.split(seg_term):
        raw = raw.strip("\r\n ")
        if raw:
            segments.append(raw.split(elem_sep))
    return segments, {"elem": elem_sep, "sub": sub_sep, "seg": seg_term}


def el(seg, i, default=""):
    """Lee el elemento i de un segmento sin tronar si no existe."""
    return seg[i] if len(seg) > i else default


def extract_204(segments):
    """Saca del 204 todo lo que necesitamos para responder."""
    info = {"refs": [], "stops": [], "notes": []}
    current_stop = None
    current_party = None
    for s in segments:
        tag = s[0]
        if tag == "ISA":
            info["isa_sender_qual"] = el(s, 5).strip()
            info["isa_sender_id"] = el(s, 6).strip()
            info["isa_receiver_qual"] = el(s, 7).strip()
            info["isa_receiver_id"] = el(s, 8).strip()
            info["isa_repetition"] = el(s, 11)
            info["isa_version"] = el(s, 12)
            info["isa_control"] = el(s, 13)
            info["usage"] = el(s, 15)          # T = prueba, P = producción
        elif tag == "GS":
            info["gs_func"] = el(s, 1)
            info["gs_sender"] = el(s, 2)
            info["gs_receiver"] = el(s, 3)
            info["gs_control"] = el(s, 6)
            info["gs_version"] = el(s, 8)
        elif tag == "ST":
            info["st_type"] = el(s, 1)
            info["st_control"] = el(s, 2)
        elif tag == "B2":
            info["b2_scac"] = el(s, 2)
            info["shipment_id"] = el(s, 4)     # Número de carga de Redwood (CLAVE)
            info["payment"] = el(s, 6)
        elif tag == "B2A":
            info["purpose"] = el(s, 1)         # 00 nuevo, 01 cancelación, 04 cambio
        elif tag == "L11" and current_stop is None:
            info["refs"].append((el(s, 1), el(s, 2)))   # (valor, tipo)
        elif tag == "NTE":
            info["notes"].append(el(s, 2))
        elif tag == "N7":
            info["equipment"] = el(s, 2)
        elif tag == "S5":
            current_stop = {"seq": el(s, 1), "reason": el(s, 2), "dates": [], "refs": []}
            info["stops"].append(current_stop)
            current_party = None
        elif tag == "N1":
            party = {"code": el(s, 1), "name": el(s, 2), "id_qual": el(s, 3), "id": el(s, 4)}
            if current_stop is not None:
                current_stop["party"] = party
            else:
                info.setdefault("parties", []).append(party)
            current_party = party
        elif tag == "N3" and current_party is not None:
            current_party["address"] = el(s, 1)
        elif tag == "N4" and current_party is not None:
            current_party.update(city=el(s, 1), state=el(s, 2), zip=el(s, 3), country=el(s, 4) or "US")
        elif tag == "G62" and current_stop is not None:
            current_stop["dates"].append({"qual": el(s, 1), "date": el(s, 2),
                                          "time_qual": el(s, 3), "time": el(s, 4)})
        elif tag == "L11" and current_stop is not None:
            current_stop["refs"].append((el(s, 1), el(s, 2)))
    return info


# ---------------------------------------------------------------------------
# 2) NÚMEROS DE CONTROL  (cada archivo enviado necesita uno nuevo y único)
# ---------------------------------------------------------------------------
def next_control(kind):
    data = {"isa": 0, "gs": 0}
    if os.path.exists(CONTROL_FILE):
        with open(CONTROL_FILE) as f:
            data.update(json.load(f))
    data[kind] += 1
    with open(CONTROL_FILE, "w") as f:
        json.dump(data, f, indent=2)
    return data[kind]


# ---------------------------------------------------------------------------
# 3) ARMAR SOBRES (ISA / GS / ST ... SE / GE / IEA)
# ---------------------------------------------------------------------------
def build_interchange(info, func_id, st_type, body_segments, now=None):
    """Envuelve los segmentos del documento en ST/SE, GS/GE e ISA/IEA.
    El destinatario se copia del REMITENTE del 204 (así siempre coincide)."""
    now = now or datetime.now()
    sep, term = "*", "~"
    sub = ">"
    isa_ctrl = next_control("isa")
    gs_ctrl = next_control("gs")
    version = info.get("gs_version") or "004010"
    isa_version = info.get("isa_version") or "00401"
    # En 4010 el ISA-11 es "U"; en 5010+ es el separador de repetición
    isa11 = info.get("isa_repetition") or "U"

    st_ctrl = "0001"
    doc = [["ST", st_type, st_ctrl]] + body_segments
    doc.append(["SE", str(len(doc) + 1), st_ctrl])   # +1 porque SE se cuenta a sí mismo

    isa = ["ISA", "00", " " * 10, "00", " " * 10,
           CARRIER["isa_qualifier"], CARRIER["isa_id"].ljust(15),
           info["isa_sender_qual"], info["isa_sender_id"].ljust(15),
           now.strftime("%y%m%d"), now.strftime("%H%M"),
           isa11, isa_version, str(isa_ctrl).zfill(9),
           "0",                          # 0 = no pedimos TA1 de regreso
           info.get("usage", "T"),       # T prueba / P producción (igual que el 204)
           sub]
    gs = ["GS", func_id, CARRIER["gs_id"], info["gs_sender"],
          now.strftime("%Y%m%d"), now.strftime("%H%M"), str(gs_ctrl), "X", version]
    ge = ["GE", "1", str(gs_ctrl)]
    iea = ["IEA", "1", str(isa_ctrl).zfill(9)]

    all_segs = [isa, gs] + doc + [ge, iea]
    return term.join(sep.join(s) for s in all_segs) + term + "\n"


# ---------------------------------------------------------------------------
# 4) LOS TRES DOCUMENTOS DE RESPUESTA
# ---------------------------------------------------------------------------
def make_997(info):
    """997 = acuse funcional. Le dice a Redwood: 'tu 204 llegó y es válido'."""
    body = [
        ["AK1", info["gs_func"], info["gs_control"]],    # grupo que acusamos (SM = 204)
        ["AK2", info["st_type"], info["st_control"]],    # documento que acusamos
        ["AK5", "A"],                                    # A = Aceptado
        ["AK9", "A", "1", "1", "1"],                     # 1 recibido, 1 aceptado
    ]
    return build_interchange(info, "FA", "997", body)


def make_990(info, accept=True, pro=None):
    """990 = respuesta a la oferta de carga: A = Acepto, D = Rechazo.
    Sigue la guía de Redwood "EDI 990 Response to a Load Tender" (4010):
      B1  -> SCAC, número de carga (B204 del 204), fecha, A/D
      N9  -> N901=TN, N902=valor del L11*...*TN del 204,
             N907 = CN>PRO del transportista (obligatorio si ACEPTAMOS)
      K1  -> K101=LW, K102=código de cliente de Redwood
    """
    today = datetime.now().strftime("%Y%m%d")
    body = [["B1", CARRIER["scac"], info["shipment_id"], today, "A" if accept else "D"]]

    tn = next((v for v, q in info["refs"] if q == "TN"), info["shipment_id"])
    n9 = ["N9", "TN", tn]
    if accept:
        n9 += ["", "", "", "", "CN>" + (pro or info["shipment_id"])]   # N903-N906 no se usan
    body.append(n9)

    # Código de cliente: el N104 del N1*LW si viene en el 204; si no, el GS02 de Redwood
    lw = next((p.get("id") for p in info.get("parties", []) if p.get("code") == "LW" and p.get("id")), None)
    body.append(["K1", "LW", lw or info["gs_sender"]])
    return build_interchange(info, "GF", "990", body)


def _first_date(stop):
    """Primera fecha (G62) de una parada, como datetime a medianoche."""
    for d in stop.get("dates", []):
        try:
            return datetime.strptime(d["date"], "%Y%m%d")
        except (ValueError, KeyError):
            pass
    return None


def _stop(info, kind):
    """Busca la parada de recolección (pickup) o de entrega (delivery)."""
    pick_codes = ("LD", "CL", "PL")   # LD = carga completa, CL = carga completa, PL = parcial
    drop_codes = ("UL", "UU", "CU", "PU")   # UL/UU = descarga
    stops = info["stops"]
    if kind == "pickup":
        found = [s for s in stops if s["reason"] in pick_codes]
        return found[0] if found else (stops[0] if stops else {})
    found = [s for s in stops if s["reason"] in drop_codes]
    return found[-1] if found else (stops[-1] if stops else {})


def make_214(info, code, kind, stop_kind, when, city=None, state=None, country=None):
    """214 = actualización de estatus del embarque."""
    stop = _stop(info, "delivery" if stop_kind == "enroute" else stop_kind)
    party = stop.get("party", {})
    city = city or party.get("city", "")
    state = state or party.get("state", "")
    country = country or party.get("country", "US")

    body = [["B10", info["shipment_id"], info["shipment_id"], CARRIER["scac"]]]
    for value, qual in info["refs"]:                      # devolvemos las referencias del 204
        body.append(["L11", value, qual])

    # Origen y destino (N1 SH = Shipper, CN = Consignee)
    for k, code_n1 in (("pickup", "SH"), ("delivery", "CN")):
        p = _stop(info, k).get("party", {})
        if p:
            n1 = ["N1", code_n1, p.get("name", "")]
            if p.get("id"):
                n1 += [p.get("id_qual", ""), p["id"]]
            body.append(n1)
            if p.get("address"):
                body.append(["N3", p["address"]])
            body.append(["N4", p.get("city", ""), p.get("state", ""), p.get("zip", ""), p.get("country", "US")])

    body.append(["LX", "1"])
    d, t = when.strftime("%Y%m%d"), when.strftime("%H%M")
    if kind == "status":
        # AT7-01 código de estatus, AT7-02 motivo (NS = estatus normal)
        body.append(["AT7", code, "NS", "", "", d, t, "LT"])
    else:
        # AT7-03 código de cita, AT7-04 motivo (NA = cita normal)
        body.append(["AT7", "", "", code, "NA", d, t, "LT"])
    body.append(["MS1", city, state, country])
    if info.get("equipment"):                            # MS2 solo si ya hay caja/camión asignado
        body.append(["MS2", CARRIER["scac"], info["equipment"]])
    if stop.get("seq") and stop_kind != "enroute":
        body.append(["L11", stop["seq"], "QN"])          # QN = número de parada
    return build_interchange(info, "QM", "214", body)


# ---------------------------------------------------------------------------
# 5) VALIDADOR  (revisa que los conteos de los sobres cuadren)
# ---------------------------------------------------------------------------
def validate(text):
    segs, _ = parse_x12(text)
    errors = []
    st_index = None
    for i, s in enumerate(segs):
        if s[0] == "ST":
            st_index = i
        if s[0] == "SE":
            count = i - st_index + 1
            if int(s[1]) != count:
                errors.append(f"SE01 dice {s[1]} pero hay {count} segmentos")
    if len(segs[0]) != 17 or len("*".join(segs[0])) != 105:
        errors.append("ISA no mide 106 caracteres")
    if segs[0][13] != segs[-1][2]:
        errors.append("ISA13 e IEA02 no coinciden")
    return errors


# ---------------------------------------------------------------------------
# 6) LÍNEA DE COMANDOS
# ---------------------------------------------------------------------------
def cmd_ver(path):
    segs, _ = parse_x12(open(path, encoding="utf-8", errors="replace").read())
    info = extract_204(segs)
    print(f"\nRemitente ISA : {info['isa_sender_qual']} / {info['isa_sender_id']}")
    print(f"Receptor ISA  : {info['isa_receiver_qual']} / {info['isa_receiver_id']}")
    print(f"Versión       : {info.get('gs_version')}   Uso: {info.get('usage')} (T=prueba, P=producción)")
    print(f"Carga (B204)  : {info.get('shipment_id')}   Propósito B2A: {info.get('purpose')}")
    print(f"Referencias   : {info['refs']}")
    for s in info["stops"]:
        p = s.get("party", {})
        print(f"  Parada {s['seq']} [{s['reason']}] {p.get('name','')} - {p.get('city','')}, {p.get('state','')} {p.get('country','')}  fechas={s['dates']}")
    print()


def cmd_procesar(path, out_dir, reject=False, reason="", trailer="", pro=""):
    segs, _ = parse_x12(open(path, encoding="utf-8", errors="replace").read())
    info = extract_204(segs)
    if trailer:
        info["equipment"] = trailer
    if info.get("st_type") != "204":
        sys.exit("Este archivo no es un 204.")
    os.makedirs(out_dir, exist_ok=True)
    load = info["shipment_id"] or "SINCARGA"
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    files = {}

    rcv = info["gs_sender"]
    files[f"997-SDMY-{rcv}-{stamp}00.edi"] = make_997(info)
    files[f"990-SDMY-{rcv}-{stamp}00.edi"] = make_990(info, accept=not reject, pro=pro)

    if not reject:
        # Línea de tiempo de PRUEBA basada en las fechas del 204
        # (en producción las horas reales vendrán de Motive)
        base = _first_date(_stop(info, "pickup")) or datetime.now().replace(second=0, microsecond=0)
        dbase = _first_date(_stop(info, "delivery")) or base + timedelta(days=1)
        times = {"AA": base + timedelta(hours=8), "AB": dbase + timedelta(hours=8),
                 "X3": base + timedelta(hours=7, minutes=45), "AF": base + timedelta(hours=9),
                 "X6": base + timedelta(hours=9, minutes=15), "AG": dbase + timedelta(hours=8),
                 "X2": dbase + timedelta(hours=8), "X1": dbase + timedelta(hours=7, minutes=50),
                 "D1": dbase + timedelta(hours=9)}
        for n, (code, kind, stop_kind, desc) in enumerate(REQUIRED_214, 1):
            extra = {}
            if stop_kind == "enroute":
                # Para la prueba: la ubicación "en camino" es la ciudad de recolección
                p = _stop(info, "pickup").get("party", {})
                extra = {"city": p.get("city", ""), "state": p.get("state", ""), "country": p.get("country", "US")}
            files[f"214-SDMY-{rcv}-{stamp}{n:02d}.edi"] = make_214(
                info, code, kind, stop_kind, times[code], **extra)

    for name, content in files.items():
        problems = validate(content)
        with open(os.path.join(out_dir, name), "w", newline="") as f:
            f.write(content)
        print(("OK   " if not problems else "ERROR ") + name + ("" if not problems else f"  {problems}"))
    print(f"\n{len(files)} archivos creados en: {out_dir}")


def _load_204(path, trailer=""):
    segs, _ = parse_x12(open(path, encoding="utf-8", errors="replace").read())
    info = extract_204(segs)
    if info.get("st_type") != "204":
        sys.exit("Este archivo no es un 204.")
    if trailer:
        info["equipment"] = trailer
    return info


def _save(out_dir, name, content):
    os.makedirs(out_dir, exist_ok=True)
    # Si ya existe un archivo con ese nombre, subimos el número final (00 -> 01 -> 02...)
    base, ext = os.path.splitext(name)
    n = int(base[-2:])
    while os.path.exists(os.path.join(out_dir, name)):
        n += 1
        name = f"{base[:-2]}{n:02d}{ext}"
    problems = validate(content)
    with open(os.path.join(out_dir, name), "w", newline="") as f:
        f.write(content)
    print(("OK    " if not problems else "ERROR ") + os.path.join(out_dir, name) + ("" if not problems else f"  {problems}"))


def cmd_responder(path, out_dir, reject=False, pro=""):
    """PRODUCCIÓN: solo 997 + 990 (sin 214 de prueba)."""
    info = _load_204(path)
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    rcv = info["gs_sender"]
    _save(out_dir, f"997-SDMY-{rcv}-{stamp}00.edi", make_997(info))
    _save(out_dir, f"990-SDMY-{rcv}-{stamp}01.edi", make_990(info, accept=not reject, pro=pro))
    print(f"\nCarga {info['shipment_id']} {'RECHAZADA' if reject else 'ACEPTADA'}. Sube la carpeta '{out_dir}' a Inbound.")


def cmd_estatus(path, code, fecha, out_dir, city="", state="", country="", trailer=""):
    """PRODUCCIÓN: un solo 214 con la hora y lugar REALES."""
    code = code.upper()
    match = [r for r in REQUIRED_214 if r[0] == code]
    if not match:
        sys.exit(f"Código {code} no válido. Usa uno de: {', '.join(r[0] for r in REQUIRED_214)}")
    _, kind, stop_kind, desc = match[0]
    try:
        when = datetime.strptime(fecha, "%Y-%m-%d %H:%M")
    except ValueError:
        sys.exit('Fecha inválida. Formato:  "2026-12-07 08:15"')
    if stop_kind == "enroute" and not city:
        sys.exit("Para X6 (en camino) escribe dónde va el camión: --ciudad --estado --pais")
    info = _load_204(path, trailer)
    extra = {k: v for k, v in (("city", city), ("state", state), ("country", country)) if v}
    stamp = datetime.now().strftime("%Y%m%d%H%M%S")
    _save(out_dir, f"214-SDMY-{info['gs_sender']}-{stamp}00.edi",
          make_214(info, code, kind, stop_kind, when, **extra))
    print(f"\n214 {code} ({desc}) para carga {info['shipment_id']} a las {fecha}.")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="SDMY EDI Toolkit (Redwood / Leviton)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("ver", help="Mostrar un 204 de forma legible")
    v.add_argument("archivo")
    p = sub.add_parser("procesar", help="Generar 997, 990 y 214 desde un 204")
    p.add_argument("archivo")
    p.add_argument("--salida", default="salida")
    p.add_argument("--rechazar", action="store_true")
    p.add_argument("--motivo", default="")
    p.add_argument("--pro", default="", help="Número PRO de SFM para el 990 (si no, usa el número de carga)")
    p.add_argument("--remolque", default="", help="Número de caja/remolque para el MS2")
    r = sub.add_parser("responder", help="PRODUCCIÓN: generar 997 + 990 de un 204")
    r.add_argument("archivo")
    r.add_argument("--salida", default="enviar")
    r.add_argument("--rechazar", action="store_true")
    r.add_argument("--pro", default="")
    e = sub.add_parser("estatus", help="PRODUCCIÓN: generar UN 214 con hora y lugar reales")
    e.add_argument("archivo", help="El 204 de la carga")
    e.add_argument("codigo", help="AA, AB, X3, AF, X6, AG, X2, X1 o D1")
    e.add_argument("fecha", help='Fecha y hora local, ej. "2026-12-07 08:15"')
    e.add_argument("--salida", default="enviar")
    e.add_argument("--ciudad", default="")
    e.add_argument("--estado", default="")
    e.add_argument("--pais", default="")
    e.add_argument("--remolque", default="")
    a = ap.parse_args()
    if a.cmd == "responder":
        cmd_responder(a.archivo, a.salida, a.rechazar, a.pro)
    elif a.cmd == "estatus":
        cmd_estatus(a.archivo, a.codigo, a.fecha, a.salida, a.ciudad, a.estado, a.pais, a.remolque)
    elif a.cmd == "ver":
        cmd_ver(a.archivo)
    else:
        cmd_procesar(a.archivo, a.salida, a.rechazar, a.motivo, a.remolque, a.pro)
