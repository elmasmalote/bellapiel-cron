"""
Sync diario Agenda Pro → Supabase (ventas_items y tablas de ventas). Versión E1.

Qué cambió respecto de la versión anterior:
- Usa `ventas_agendapro.py` (copia IDÉNTICA del portal): preserva líneas idénticas legítimas (antes se
  descartaban → se perdía plata), productos = unitario × cantidad, propinas/giftcards/medios de pago separados.
- Ante una falla de Agenda Pro NO carga nada (antes hacía `break` y subía lo que tuviera).
- No escribe directo en ventas_items: carga un lote en staging y llama a `ventas_aplicar_lote`
  (ventas_e1.sql), que reemplaza el período en UNA transacción y archiva lo reemplazado. Si la base
  rechaza el lote (staging incompleto, caída sospechosa del total), el período queda como estaba.

Períodos: el mes en curso; los días 1 a 3 también el mes anterior (correcciones de cierre).
Requiere SUPABASE_URL, SUPABASE_SERVICE_KEY, AGENDA_PRO_API_KEY. Sale con código ≠ 0 si algo falla
(Railway lo marca como fallido).
Uso: python sync.py            → períodos por defecto
     python sync.py 2026-10    → un mes puntual
"""
import json
import logging
import os
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

import ventas_agendapro as va

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("sync")

BATCH_SIZE = 500
TZ = ZoneInfo("America/Santiago")


def _cfg():
    url, key, ap = os.getenv("SUPABASE_URL"), os.getenv("SUPABASE_SERVICE_KEY"), os.getenv("AGENDA_PRO_API_KEY")
    if not all([url, key, ap]):
        raise RuntimeError("Faltan variables de entorno")
    return url, key, ap


class Supa:
    """Cliente REST mínimo (sin dependencia de supabase-py)."""

    def __init__(self, url, key, session=None):
        self.url, self.s = url.rstrip("/"), session or requests.Session()
        self.h = {"apikey": key, "Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _ok(self, r, que):
        if r.status_code >= 300:
            raise RuntimeError(f"{que}: HTTP {r.status_code} {r.text[:300]}")
        return r

    def insert(self, tabla, filas, devolver=False):
        h = {**self.h, "Prefer": "return=representation" if devolver else "return=minimal"}
        r = self._ok(self.s.post(f"{self.url}/rest/v1/{tabla}", data=json.dumps(filas, default=str),
                                 headers=h, timeout=60), f"insert {tabla}")
        return r.json() if devolver else None

    def update(self, tabla, filtro, campos):
        self._ok(self.s.patch(f"{self.url}/rest/v1/{tabla}?{filtro}", data=json.dumps(campos, default=str),
                              headers=self.h, timeout=60), f"update {tabla}")

    def delete(self, tabla, filtro):
        self._ok(self.s.delete(f"{self.url}/rest/v1/{tabla}?{filtro}", headers=self.h, timeout=60), f"delete {tabla}")

    def select(self, tabla, query):
        return self._ok(self.s.get(f"{self.url}/rest/v1/{tabla}?{query}", headers=self.h, timeout=60),
                        f"select {tabla}").json()

    def rpc(self, fn, params):
        r = self.s.post(f"{self.url}/rest/v1/rpc/{fn}", data=json.dumps(params), headers=self.h, timeout=300)
        if r.status_code >= 300:
            raise RuntimeError(f"rpc {fn}: HTTP {r.status_code} {r.text[:500]}")
        return r.json()


def sincronizar(db: Supa, desde: str, hasta: str, api_key: str, origen: str = "cron") -> dict:
    parsed, val = va.extraer_validado(desde, hasta, api_key)      # ExtraccionIncompleta → se propaga
    for a in val["avisos"]:
        logger.warning("  %s", a)
    if not val["ok"]:
        raise RuntimeError("extracción rechazada, no se escribió nada: " + "; ".join(val["errores"]))
    if val["resumen"]["n_pagos"] == 0:
        logger.info("  %s..%s sin pagos en Agenda Pro: no se toca nada", desde, hasta)
        return {"omitido": True}
    lote = db.insert("ventas_sync_lotes", [{"origen": origen, "desde": desde, "hasta": hasta, "estado": "cargando",
                                            "resumen": val["resumen"], "creado_por": "bellapiel-cron"}],
                     devolver=True)[0]["id"]
    try:
        for tabla, filas in va.filas_staging(parsed, lote).items():
            for i in range(0, len(filas), BATCH_SIZE):
                db.insert(tabla, filas[i:i + BATCH_SIZE])
        db.update("ventas_sync_lotes", f"id=eq.{lote}", {"estado": "validado"})
        res = db.rpc("ventas_aplicar_lote", {"p_lote": lote, "p_forzar": False})
    except Exception as e:
        estado = None
        try:
            estado = db.select("ventas_sync_lotes", f"id=eq.{lote}&select=estado")[0]["estado"]
        except Exception:
            pass
        if estado != "aplicado":
            db.update("ventas_sync_lotes", f"id=eq.{lote}", {"estado": "abortado", "error": str(e)[:500]})
            for tabla in va.TABLAS_STAGING:
                try:
                    db.delete(tabla, f"lote_id=eq.{lote}")
                except Exception:
                    logger.exception("no se pudo limpiar %s", tabla)
            raise
        res = {"nota": "aplicado (respuesta perdida)"}
    # Clasificación del lote recién aplicado (RPC ventas_clasificar_lote): reglas manuales del portal
    # (mapeo_servicios_manual) + match exacto de nombre + historial consistente — mismo orden de
    # precedencia que db.reaplicar_mapeos en el portal. Antes acá se llamaba ventas_clasificar_por_historial,
    # que moría todas las noches por statement timeout (scan completo de ventas_items > 8s de PostgREST)
    # y el error quedaba tragado: las ventas del día quedaban en Pendientes sin que nadie lo viera.
    # Ahora la falla no aborta el lote (la data ya está aplicada) pero se registra y main() la cuenta
    # como falla para que Railway marque la corrida.
    try:
        res["clasificacion"] = db.rpc("ventas_clasificar_lote", {"p_lote": lote})
    except Exception as e:
        logger.exception("ventas_clasificar_lote falló: las ventas nuevas quedan en Pendientes hasta la próxima corrida")
        res["clasificacion_error"] = str(e)[:300]
    res["lote_id"] = lote
    return res


def periodos(hoy) -> list:
    actual = va.periodos_de_mes(hoy.year, hoy.month)
    if hoy.day > 3:
        return [actual]
    y, m = (hoy.year, hoy.month - 1) if hoy.month > 1 else (hoy.year - 1, 12)
    return [va.periodos_de_mes(y, m), actual]


def main(argv) -> int:
    url, key, ap = _cfg()
    db = Supa(url, key)
    if len(argv) > 1:
        y, m = map(int, argv[1].split("-"))
        lista = [va.periodos_de_mes(y, m)]
    else:
        lista = periodos(datetime.now(TZ))         # el "hoy" comercial es el de Chile, no el del servidor
    fallas = 0
    for desde, hasta in lista:
        logger.info("### Sync Bellapiel %s → %s (parser %s) ###", desde, hasta, va.VERSION_PARSER)
        try:
            res = sincronizar(db, desde, hasta, ap)
            logger.info("  resultado: %s", res)
            if res.get("clasificacion_error"):
                fallas += 1
        except Exception as e:
            fallas += 1
            logger.error("  FALLÓ %s..%s — el período quedó como estaba: %s", desde, hasta, e)
    return 1 if fallas else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
