"""Tests del sync (sin red ni credenciales): `python -m pytest test_sync.py` (pytest no va a requirements.txt)."""
from datetime import date

import pytest

import sync
import ventas_agendapro as va


def _pago(pid, fecha="2026-11-05T12:00:00.000Z"):
    return {"id": pid, "payment_date": fecha, "location_name": "Bellapiel Centro", "location_id": 1,
            "amount": 6000, "paid_amount": 6000, "change_amount": 0, "client": {"id": 1},
            "bookings": [], "giftcards": [], "memberships": [], "receipts": [],
            "down_payment": [{"payment_transactions": [{"payment_method": "Efectivo", "amount": 6000}]}],
            "mock_bookings": [{"service": "Extender UNA uña", "provider": "Ana", "price": 3000}] * 2,
            "products": []}


class FakeDB:
    def __init__(self, rpc_falla=None):
        self.tablas, self.rpcs, self.rpc_falla, self.seq = {}, [], rpc_falla, 0

    def insert(self, tabla, filas, devolver=False):
        out = []
        for f in filas:
            f = dict(f)
            if tabla == "ventas_sync_lotes":
                self.seq += 1
                f["id"] = self.seq
            self.tablas.setdefault(tabla, []).append(f)
            out.append(f)
        return out if devolver else None

    def update(self, tabla, filtro, campos):
        lid = int(filtro.split("eq.")[1])
        for f in self.tablas[tabla]:
            if f["id"] == lid:
                f.update(campos)

    def delete(self, tabla, filtro):
        lid = int(filtro.split("eq.")[1])
        self.tablas[tabla] = [f for f in self.tablas.get(tabla, []) if f["lote_id"] != lid]

    def select(self, tabla, query):
        lid = int(query.split("eq.")[1].split("&")[0])
        return [f for f in self.tablas[tabla] if f["id"] == lid]

    def rpc(self, fn, params):
        self.rpcs.append((fn, params))
        if fn == "ventas_aplicar_lote":
            if self.rpc_falla:
                raise RuntimeError(self.rpc_falla)
            self.update("ventas_sync_lotes", f"id=eq.{params['p_lote']}", {"estado": "aplicado"})
            return {"insertadas": len(self.tablas["ventas_items_stg"])}
        return 0


def test_lineas_identicas_se_cargan_las_dos(monkeypatch):
    monkeypatch.setattr(va, "fetch_payments", lambda *a, **k: ([_pago(1)], {}))
    db = FakeDB()
    res = sync.sincronizar(db, "2026-11-01", "2026-11-30", "k")
    assert res["insertadas"] == 2
    assert db.tablas["ventas_sync_lotes"][0]["estado"] == "aplicado"


def test_falla_de_agenda_pro_no_escribe(monkeypatch):
    def caer(*a, **k):
        raise va.ExtraccionIncompleta("HTTP 502")
    monkeypatch.setattr(va, "fetch_payments", caer)
    db = FakeDB()
    with pytest.raises(va.ExtraccionIncompleta):
        sync.sincronizar(db, "2026-11-01", "2026-11-30", "k")
    assert db.tablas == {}


def test_rechazo_de_la_base_marca_abortado_y_limpia(monkeypatch):
    monkeypatch.setattr(va, "fetch_payments", lambda *a, **k: ([_pago(1)], {}))
    db = FakeDB(rpc_falla="caida_sospechosa")
    with pytest.raises(RuntimeError):
        sync.sincronizar(db, "2026-11-01", "2026-11-30", "k")
    assert db.tablas["ventas_sync_lotes"][0]["estado"] == "abortado"
    assert db.tablas["ventas_items_stg"] == []


def test_clasificacion_fallida_no_aborta_pero_queda_registrada(monkeypatch):
    monkeypatch.setattr(va, "fetch_payments", lambda *a, **k: ([_pago(1)], {}))
    db = FakeDB()
    rpc_orig = db.rpc

    def rpc(fn, params):
        if fn == "ventas_clasificar_lote":
            raise RuntimeError("HTTP 500 timeout")
        return rpc_orig(fn, params)

    db.rpc = rpc
    res = sync.sincronizar(db, "2026-11-01", "2026-11-30", "k")
    assert db.tablas["ventas_sync_lotes"][0]["estado"] == "aplicado"   # la data quedó aplicada igual
    assert "clasificacion_error" in res                                # y la falla queda visible


def test_mes_sin_pagos_no_toca_nada(monkeypatch):
    monkeypatch.setattr(va, "fetch_payments", lambda *a, **k: ([], {}))
    db = FakeDB()
    assert sync.sincronizar(db, "2026-11-01", "2026-11-30", "k") == {"omitido": True}
    assert db.tablas == {}


def test_periodos_incluye_mes_anterior_los_primeros_dias():
    assert sync.periodos(date(2026, 11, 12)) == [("2026-11-01", "2026-11-30")]
    assert sync.periodos(date(2026, 12, 2)) == [("2026-11-01", "2026-11-30"), ("2026-12-01", "2026-12-31")]
    assert sync.periodos(date(2027, 1, 1))[0] == ("2026-12-01", "2026-12-31")
