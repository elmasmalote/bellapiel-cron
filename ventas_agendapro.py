"""
Extracción y parseo de ventas de Agenda Pro — módulo PURO (solo `requests`, sin Supabase).

⚠️ Este archivo existe IDÉNTICO en dos repos: `bellapiel-app/backend/ventas_agendapro.py` (portal:
refetch y reparación) y `bellapiel-cron/ventas_agendapro.py` (sync diario). Si se cambia uno, copiar al
otro (`tests/test_ventas_agendapro.py::test_copia_cron_identica` lo verifica cuando ambos repos están
lado a lado). La escritura en la DB NO está acá: cada repo carga el lote en staging y llama a la función
SQL `ventas_aplicar_lote` (ventas_e1.sql), que reemplaza de forma atómica.

Semántica verificada contra la API (EERR_DISENO.md §1, E1):
- `price` de una línea de servicio ya viene NETO de descuento (`discount` es informativo).
- En productos, `price` es UNITARIO → valor de la línea = price × quantity.
- Las propinas son líneas de servicio llamadas "Propina" y están DENTRO de la boleta.
- Las giftcards vendidas (`giftcards`) son recaudación, no venta: NO van a ventas_items.
- `payment_date` llega con sufijo Z pero es la HORA LOCAL DE CHILE (verificado en verano/invierno:
  la transacción real se crea +3 h en CLST y +4 h en CLT). La fecha comercial = los 10 primeros
  caracteres del texto, SIN convertir zona horaria.
- La API no trae metadatos de paginación: páginas de 30 que terminan con una página vacía; `to` es
  inclusive.

Identidad de cada línea (`linea_key`, única dentro del pago y determinística entre extracciones):
  reserva     → "b:{booking.id}"   (id propio de la reserva, estable)
  sin reserva → "m#{posición}"     (la API no trae id; el orden es estable entre extracciones)
  producto    → "p#{posición}"
Dos líneas idénticas legítimas (mismo servicio, profesional y precio) quedan como DOS filas. Nunca se
deduplica por igualdad de contenido. Re-ejecutar el sync no duplica porque el lote reemplaza el mes
completo (y los pagos involucrados) en una transacción.
"""
from __future__ import annotations

import re
import time
from datetime import date

import requests

PAYMENTS_URL = "https://agendapro.com/api/public/v1/payments"
PAGE_SIZE_OBSERVADO = 30
VERSION_PARSER = "e1-2026-11-12"

_RE_FECHA = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})")


class ExtraccionIncompleta(RuntimeError):
    """La extracción no terminó limpia (error HTTP/red tras reintentos, respuesta sin `payments`, o
    corte de páginas anómalo). Quien la recibe NO debe borrar ni reemplazar nada."""


# ── Fechas ────────────────────────────────────────────────────────────────────

def fecha_comercial(payment_date_raw: str) -> date:
    """Fecha comercial (Chile) de un pago. El texto de Agenda Pro ES la hora local de Chile aunque traiga
    'Z': se toma la fecha tal cual, SIN convertir de UTC a America/Santiago (eso desplazaría 3-4 h y
    movería las ventas del cierre de mes al mes siguiente)."""
    m = _RE_FECHA.match(payment_date_raw or "")
    if not m:
        raise ValueError(f"payment_date con formato inesperado: {payment_date_raw!r}")
    return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))


# ── Extracción ────────────────────────────────────────────────────────────────

def fetch_payments(desde: str, hasta: str, api_key: str, session=None, reintentos: int = 4,
                   espera: float = 2.0, max_paginas: int = 2000) -> tuple[list, dict]:
    """Descarga todos los pagos con fecha entre `desde` y `hasta` (YYYY-MM-DD, ambos inclusive).
    Devuelve (pagos, meta). Ante CUALQUIER falla que no se resuelva con reintentos → ExtraccionIncompleta
    (nunca devuelve una lista parcial como si fuera completa — el cron viejo hacía `break` y cargaba lo
    que tuviera)."""
    s = session or requests
    headers = {"accept": "application/json", "authorization": f"Basic {api_key}"}
    pagos, tamanos, page = [], [], 1
    while True:
        if page > max_paginas:
            raise ExtraccionIncompleta(f"más de {max_paginas} páginas: corte de seguridad")
        url = f"{PAYMENTS_URL}?from={desde}&to={hasta}&page={page}"
        ultimo_error = None
        for intento in range(reintentos + 1):
            try:
                r = s.get(url, headers=headers, timeout=60)
                if r.status_code == 200:
                    cuerpo = r.json()
                    if not isinstance(cuerpo, dict) or not isinstance(cuerpo.get("payments"), list):
                        raise ExtraccionIncompleta(f"página {page}: respuesta sin lista 'payments'")
                    break
                ultimo_error = f"HTTP {r.status_code}"
            except ExtraccionIncompleta:
                raise
            except (requests.RequestException, ValueError) as e:   # ValueError: JSON inválido
                ultimo_error = f"{type(e).__name__}: {str(e)[:120]}"
            if intento < reintentos:
                time.sleep(espera * (intento + 1))
        else:
            raise ExtraccionIncompleta(f"página {page}: {ultimo_error} tras {reintentos + 1} intentos")
        lote = cuerpo["payments"]
        tamanos.append(len(lote))
        if not lote:
            break
        pagos.extend(lote)
        page += 1
    # Todas las páginas salvo la última no vacía deberían venir llenas. Si no, la API cambió de forma de
    # paginar (o devolvió algo raro): se aborta en vez de adivinar.
    no_llenas = [i + 1 for i, n in enumerate(tamanos[:-2]) if n != PAGE_SIZE_OBSERVADO]
    if no_llenas:
        raise ExtraccionIncompleta(f"páginas intermedias con tamaño distinto de {PAGE_SIZE_OBSERVADO}: {no_llenas[:10]}")
    return pagos, {"desde": desde, "hasta": hasta, "paginas": len(tamanos), "pagos": len(pagos)}


# ── Parseo ────────────────────────────────────────────────────────────────────

def _num(v) -> float:
    try:
        return float(v or 0)
    except (TypeError, ValueError):
        return 0.0


def _txt(v) -> str:
    return (v or "").strip() if isinstance(v, str) else str(v or "").strip()


def _provider_from_seller(sd) -> str:
    """seller_details de productos/giftcards: objeto → nombre; string → tal cual."""
    if isinstance(sd, dict):
        nombre = (sd.get("name") or sd.get("full_name")
                  or " ".join(x for x in [sd.get("first_name"), sd.get("last_name")] if x))
        return (nombre or "").strip()
    return _txt(sd)


def es_propina(service: str) -> bool:
    return _txt(service).lower() == "propina"


def _transacciones(p: dict) -> list:
    return [t for dp in (p.get("down_payment") or []) for t in (dp.get("payment_transactions") or [])]


def parse_payments(pagos: list) -> dict:
    """Convierte los pagos de Agenda Pro en filas para las 4 tablas de ventas. Puro y determinístico.
    Devuelve {"items", "pagos", "medios", "giftcards", "anomalias"}."""
    items, cab, medios, gcs, anomalias = [], [], [], [], []
    vistos = set()
    for p in pagos:
        pid = p.get("id")
        raw = p.get("payment_date")
        if pid is None:
            anomalias.append({"tipo": "pago_sin_id", "payment_date": raw})
            continue
        if pid in vistos:
            anomalias.append({"tipo": "pago_repetido_en_extraccion", "id": pid})
            continue
        vistos.add(pid)
        fc = fecha_comercial(raw).isoformat()
        base = {
            "id": pid,
            "payment_date": raw,              # se guarda tal cual (convención histórica de la tabla)
            "payment_date_raw": raw,
            "fecha_comercial": fc,
            "location_name": _txt(p.get("location_name")),
            "location_id": p.get("location_id"),
            "amount": _num(p.get("amount")),  # total del pago (repetido en cada línea: NO sumar)
            "client_id": (p.get("client") or {}).get("id"),
        }
        suma_lineas = 0.0
        n_lineas = 0
        for tipo, arr, pref in (("Reserva", p.get("bookings") or [], "b"),
                                ("No Reserva", p.get("mock_bookings") or [], "m"),
                                ("Producto", p.get("products") or [], "p")):
            for idx, it in enumerate(arr):
                if tipo == "Producto":
                    service = f"{it.get('product', '') or ''} {it.get('product_display', '') or ''}".strip()
                    provider = _provider_from_seller(it.get("seller_details"))
                    cantidad = int(_num(it.get("quantity")) or 1)
                    unit = _num(it.get("price"))
                    valor = unit * cantidad
                    concepto = "producto"
                    key = f"p#{idx}"
                else:
                    service = _txt(it.get("service"))
                    provider = _txt(it.get("provider"))
                    cantidad = 1
                    unit = _num(it.get("price"))
                    valor = unit
                    concepto = "propina" if es_propina(service) else "servicio"
                    bid = it.get("id") if tipo == "Reserva" else None
                    key = f"b:{bid}" if bid is not None else f"{pref}#{idx}"
                items.append({
                    **base,
                    "linea_key": key,
                    "service": service,
                    "provider": provider,
                    "cantidad": cantidad,
                    "precio_unitario": unit,
                    "price": valor,                 # VALOR DE LA LÍNEA (neto de descuento, × cantidad)
                    "descuento": _num(it.get("discount")),
                    "tipo": tipo,
                    "concepto": concepto,
                    "booking_id": it.get("id") if tipo == "Reserva" else None,
                    "booking_status": it.get("status") if tipo == "Reserva" else None,
                    "receipt_id": it.get("receipt_id"),
                })
                suma_lineas += valor
                n_lineas += 1
        suma_gc = 0.0
        for idx, g in enumerate(p.get("giftcards") or []):
            monto = _num(g.get("price"))
            suma_gc += monto
            gcs.append({
                "payment_id": pid, "idx": idx, "payment_date": raw, "fecha_comercial": fc,
                "location_name": base["location_name"],
                "giftcard_code": _txt(g.get("giftcard_code")), "nombre": _txt(g.get("giftcard_name")),
                "monto": monto, "saldo_restante": _num(g.get("credit_amount_remaining")),
                "vendedor": _provider_from_seller(g.get("seller_details")),
            })
        for idx, t in enumerate(_transacciones(p)):
            medios.append({
                "payment_id": pid, "idx": idx, "payment_date": raw, "fecha_comercial": fc,
                "location_name": base["location_name"],
                "metodo": _txt(t.get("payment_method")), "metodo_tipo": _txt(t.get("payment_method_type")),
                "numero": _txt(t.get("number")), "monto": _num(t.get("amount")),
                "tx_created_at": t.get("created_at"),
            })
        if (p.get("memberships") or []):
            anomalias.append({"tipo": "membresias_no_soportadas", "id": pid, "n": len(p["memberships"])})
        cuadra = abs(base["amount"] - (suma_lineas + suma_gc)) < 1
        if not cuadra:
            anomalias.append({"tipo": "pago_no_cuadra", "id": pid, "amount": base["amount"],
                              "lineas": round(suma_lineas), "giftcards": round(suma_gc)})
        cab.append({
            "id": pid, "payment_date": raw, "payment_date_raw": raw, "fecha_comercial": fc,
            "location_name": base["location_name"], "location_id": base["location_id"],
            "amount": base["amount"], "paid_amount": _num(p.get("paid_amount")),
            "change_amount": _num(p.get("change_amount")),
            "n_lineas": n_lineas, "suma_lineas": suma_lineas, "suma_giftcards": suma_gc, "cuadra": cuadra,
            "receipts": [{"id": r.get("id"), "tipo": r.get("receipt_type"), "numero": r.get("number"),
                          "monto": _num(r.get("amount")), "fecha": r.get("date")}
                         for r in (p.get("receipts") or [])],
        })
    return {"items": items, "pagos": cab, "medios": medios, "giftcards": gcs, "anomalias": anomalias}


# ── Staging ───────────────────────────────────────────────────────────────────

# tabla de staging → clave de parse_payments (las columnas coinciden 1:1 con ventas_e1.sql)
TABLAS_STAGING = {
    "ventas_items_stg": "items",
    "ventas_pagos_stg": "pagos",
    "ventas_pagos_medios_stg": "medios",
    "ventas_giftcards_stg": "giftcards",
}


def filas_staging(parsed: dict, lote_id: int) -> dict:
    """{tabla_stg: [filas con lote_id]} listo para insertar (supabase-py o REST)."""
    return {tabla: [{"lote_id": lote_id, **fila} for fila in parsed[clave]]
            for tabla, clave in TABLAS_STAGING.items()}


def periodos_de_mes(año: int, mes: int) -> tuple[str, str]:
    import calendar
    return f"{año}-{mes:02d}-01", f"{año}-{mes:02d}-{calendar.monthrange(año, mes)[1]:02d}"


def extraer_validado(desde: str, hasta: str, api_key: str, intentos: int = 3, **kw) -> tuple[dict, dict]:
    """fetch + parse + validar, reintentando la extracción completa si la paginación se corrió (un pago
    repetido entre páginas = alguien registró un pago mientras se paginaba → puede haber otro saltado).
    Devuelve (parsed, validacion). Si la validación falla, quien llama NO debe escribir."""
    for i in range(intentos):
        pagos, _meta = fetch_payments(desde, hasta, api_key, **kw)
        parsed = parse_payments(pagos)
        val = validar_lote(parsed, desde, hasta)
        corrida = any(a["tipo"] == "pago_repetido_en_extraccion" for a in parsed["anomalias"])
        if val["ok"] or not corrida:
            return parsed, val
    return parsed, val


# ── Validación previa a cualquier escritura ───────────────────────────────────

MAX_RATIO_NO_CUADRA = 0.01   # >1% de pagos que no cuadran → algo cambió en la API: abortar


def validar_lote(parsed: dict, desde: str, hasta: str) -> dict:
    """Chequeos duros: si `errores` no está vacío, NO se escribe nada. `resumen` lo guarda el lote y
    la función SQL lo vuelve a verificar contra lo cargado en staging."""
    errores, avisos = [], []
    pagos, items = parsed["pagos"], parsed["items"]
    fuera = [p["id"] for p in pagos if not (desde <= p["fecha_comercial"] <= hasta)]
    if fuera:
        errores.append(f"{len(fuera)} pagos con fecha comercial fuera de {desde}..{hasta} (ej. {fuera[:3]})")
    claves = [(i["id"], i["linea_key"]) for i in items]
    if len(claves) != len(set(claves)):
        errores.append("linea_key repetida dentro de un pago")
    no_cuadra = [a for a in parsed["anomalias"] if a["tipo"] == "pago_no_cuadra"]
    if pagos and len(no_cuadra) / len(pagos) > MAX_RATIO_NO_CUADRA:
        errores.append(f"{len(no_cuadra)}/{len(pagos)} pagos no cuadran (amount ≠ líneas + giftcards)")
    elif no_cuadra:
        avisos.append(f"{len(no_cuadra)} pagos no cuadran (bajo el umbral, se cargan igual)")
    if any(a["tipo"] in ("pago_sin_id", "pago_repetido_en_extraccion") for a in parsed["anomalias"]):
        errores.append("pagos sin id o repetidos en la extracción")

    def suma(concepto):
        return round(sum(i["price"] for i in items if i["concepto"] == concepto))
    resumen = {
        "desde": desde, "hasta": hasta, "version_parser": VERSION_PARSER,
        "n_pagos": len(pagos), "n_items": len(items), "n_medios": len(parsed["medios"]),
        "n_giftcards": len(parsed["giftcards"]),
        "servicios": suma("servicio"), "productos": suma("producto"), "propinas": suma("propina"),
        "giftcards": round(sum(g["monto"] for g in parsed["giftcards"])),
        "amount_total": round(sum(p["amount"] for p in pagos)),
        "boletas": round(sum(r["monto"] for p in pagos for r in p["receipts"] if r["tipo"] == "Boleta")),
        "pagos_no_cuadran": len(no_cuadra),
    }
    return {"ok": not errores, "errores": errores, "avisos": avisos, "resumen": resumen}
