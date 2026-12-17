"""
Torre de Control FASA — FastAPI backend (READ-ONLY)
Corre localmente; el HTML apunta a http://localhost:8000
"""

import os
import json
import math
import time
from pathlib import Path
from datetime import datetime, timedelta
from typing import Optional, Dict, Tuple, List
from dataclasses import dataclass
import numpy as np
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse
from sqlalchemy import text

from backend.core import (
    engine, run, rango, FAMILIA_SQL, SCHEMA,
    VentanaControl, CarrilControl, CARRILES, MOTIVOS_GRIS,
    evaluar_pc7, evaluar_carril, _evaluar_coladas_ventana,
    _buscar_protocolos, _REDISENO_COMBOS, _referencia_actual_flujo,
    historial_rechazo_partes, tasa_shrunk,
    QUIM_SELECT_SQL, evaluar_quimica, meses_rechazo_no_confiables,
    cargas_por_colada, resumen_carga, itaca_por_coladas, _itaca_copas,
    colada_por_id, datos_pcs_coladas, evaluar_pcs_colada, meses_no_confiables_cache,
    COBERTURA_MIN_PCT,
    piezas_de_coladas,
    RECHAZO_PZAS_SQL, PIEZAS_PROCESO_SQL, RECHAZO_SOLO_INTERNO_DESDE, INICIO_RECHAZO_PISO,
)

app = FastAPI(title="Torre de Control FASA", version="0.1.0")


@app.on_event("startup")
def _precalentar_itaca():
    # PC-3: el primer barrido de itaca_acqresults (sin índices) tarda ~20 s; se hace en un hilo
    # al arrancar para que la primera vista de Control del Proceso no lo pague. Igual la tasa
    # de la Torre del pronóstico semanal (~16 s en frío, 1 año de tickets) y el vaciado real
    # del plan semanal (~30 s, ticketsconvaciadodirecto sin índice).
    # En UN hilo y en secuencia, no en paralelo: es la BD de producción de FASA y lanzar los
    # barridos a la vez la saturaba (cortes 2003/2013 durante pruebas del 2026-10-25).
    import threading
    hoy = datetime.now().date()

    def _secuencia():
        for paso in (lambda: _itaca_copas(hoy - timedelta(days=3), hoy),
                     _pronostico_semanal_router_module._tasas_torre,
                     _pronostico_semanal_router_module.precalentar_plan_semanal,
                     _alfa_router_module.precalentar_alfa):
            try:
                paso()
            except Exception:
                pass  # un precalentado fallido solo hace más lenta la primera consulta
    threading.Thread(target=_secuencia, daemon=True).start()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost", "http://127.0.0.1", "null"],
    allow_methods=["GET"],
    allow_headers=["*"],
)

# Accesos (2026-12-15): todo pide sesión salvo /login, su API y /health (ver backend/accesos.py)
from backend.routers import accesos as _accesos_router_module
app.middleware("http")(_accesos_router_module.proteger)
app.include_router(_accesos_router_module.router)

from backend.routers import beta as _beta_router_module
from backend.routers import alfa as _alfa_router_module
from backend.routers import chat as _chat_router_module
from backend.routers import costo_calidad as _costo_calidad_router_module
from backend.routers import riesgo_plan as _riesgo_plan_router_module
from backend.routers import plan_control as _plan_control_router_module
from backend.routers import arenas as _arenas_router_module
from backend.routers import pronostico_semanal as _pronostico_semanal_router_module
from backend.routers import causa_raiz as _causa_raiz_router_module
from backend.routers import control_resumen as _control_resumen_router_module
from backend.routers import flujo_rastreo as _flujo_rastreo_router_module
from backend.routers import calidad_partes as _calidad_partes_router_module
from backend.routers import clientes_fallas as _clientes_fallas_router_module
from backend.routers import recomendaciones_semana as _recomendaciones_semana_router_module
from backend.routers import simulador_parte as _simulador_parte_router_module
from backend.protocolos import protocolo as _protocolo_provisional
app.include_router(_beta_router_module.router)
app.include_router(_alfa_router_module.router)
app.include_router(_chat_router_module.router)
app.include_router(_costo_calidad_router_module.router)
app.include_router(_riesgo_plan_router_module.router)
app.include_router(_plan_control_router_module.router)
app.include_router(_arenas_router_module.router)
app.include_router(_control_resumen_router_module.router)
app.include_router(_flujo_rastreo_router_module.router)
app.include_router(_calidad_partes_router_module.router)
app.include_router(_clientes_fallas_router_module.router)
app.include_router(_pronostico_semanal_router_module.router)
app.include_router(_causa_raiz_router_module.router)
app.include_router(_recomendaciones_semana_router_module.router)
app.include_router(_simulador_parte_router_module.router)


# ── Modelo ML v2 (RF + calibrador Platt + lookup de partes) ──────────────────
_MODELS_DIR    = Path(__file__).parent / "models"
_ML_MODEL      = None
_ML_CALIBRATOR = None   # LogisticRegression Platt sobre OOF del RF
_ML_META       = None
_PARTE_LOOKUP  = None   # {no_parte: {rate_prior, peso_kgs, log_peso, sin_hist}}

def _load_ml():
    global _ML_MODEL, _ML_CALIBRATOR, _ML_META, _PARTE_LOOKUP
    try:
        import joblib
        _ML_MODEL     = joblib.load(_MODELS_DIR / "rf_rechazo_v2.joblib")
        _ML_META      = json.loads((_MODELS_DIR / "feature_meta.json").read_text())
        _PARTE_LOOKUP = json.loads((_MODELS_DIR / "parte_lookup.json").read_text(encoding="utf-8"))
        cal_path = _MODELS_DIR / "rf_calibrator.joblib"
        if cal_path.exists():
            _ML_CALIBRATOR = joblib.load(cal_path)
            print(f"[ML] modelo + calibrador Platt cargados — AUC cv={_ML_META['auc_cv']}  partes={len(_PARTE_LOOKUP)}")
        else:
            print(f"[ML] modelo cargado (sin calibrador) — AUC cv={_ML_META['auc_cv']}  partes={len(_PARTE_LOOKUP)}")
    except Exception as e:
        print(f"[ML] sin modelo ({e}) — endpoint /v2/ml/* devolvera null")

_load_ml()


def ml_score(no_parte: str,
             temp_ok: Optional[float] = None,
             pc5_cumple: Optional[float] = None,
             mes: Optional[int] = None,
             horno: Optional[str] = None,
             rate_prior_override: Optional[float] = None) -> Optional[float]:
    """Devuelve prob_rechazo calibrada (0-1). None si el modelo no está cargado.
    rate_prior_override: tasa observada del periodo actual (0-1). Si se pasa,
    reemplaza el rate_2024 del lookup — hace el modelo independiente del año."""
    if _ML_MODEL is None or _PARTE_LOOKUP is None or _ML_META is None:
        return None
    S     = _ML_META["sentinel"]
    gm    = _ML_META["global_mean"]
    gmp   = _ML_META["global_median_peso"]
    parte = _PARTE_LOOKUP.get(no_parte, {})
    rate_feature = rate_prior_override if rate_prior_override is not None \
                   else float(parte.get("rate_prior", gm))
    vals  = {
        "pct_quimica_ok":       S,
        "n_quimica_disponible": S,
        "temp_ok_n":            S if temp_ok    is None else float(temp_ok),
        "pc5_cumple_n":         S if pc5_cumple is None else float(pc5_cumple),
        "inoc_s_n":             S,
        "mes":                  S if mes        is None else float(mes),
        "rate_parte_2024":      rate_feature,
        "rate_parte_2024_flag": 0.0 if rate_prior_override is not None else float(parte.get("sin_hist", 1)),
        "log_peso":             float(parte.get("log_peso",   np.log1p(gmp))),
    }
    import pandas as pd
    row = {}
    for col in _ML_META["feature_columns"]:
        if col.startswith("horno_"):
            h_val = col.replace("horno_", "")
            row[col] = 1.0 if horno is not None and str(horno) == h_val else 0.0
        else:
            row[col] = vals.get(col, _ML_META["sentinel"])
    X = pd.DataFrame([row])[_ML_META["feature_columns"]]
    raw_prob = float(_ML_MODEL.predict_proba(X)[0, 1])
    if _ML_CALIBRATOR is not None:
        cal_prob = float(_ML_CALIBRATOR.predict_proba(np.array([[raw_prob]]))[0, 1])
        return round(cal_prob, 4)
    return round(raw_prob, 4)


def ml_score_batch(no_partes: list) -> dict:
    """Version vectorizada de ml_score() para varias partes a la vez, todas con los
    parametros opcionales en default (sin temp_ok/pc5_cumple/mes/horno/rate_prior_override)
    -- UNA sola llamada a predict_proba en vez de una por parte.

    Encontrada al investigar por que /v2/ejecutivo/pronostico se sentia "colgado"
    (JC, 2026-09-24): el loop de partes_80 llamaba ml_score() por cada una de las
    ~69 partes necesarias para cubrir el 80% del volumen, cada llamada reconstruyendo
    un DataFrame de una fila e invocando el modelo por separado -- ~7-9s medidos,
    tiempo suficiente para que el navegador (limite de 6 conexiones concurrentes por
    origen) dejara en cola otras requests de la misma pestana Ejecutivo (ver
    core.py::engine, pool_size subido de 5 a 15 el mismo dia -- eso NO era la causa
    real, se descarto con instrumentacion antes de encontrar esta)."""
    if _ML_MODEL is None or _PARTE_LOOKUP is None or _ML_META is None or not no_partes:
        return {}
    S   = _ML_META["sentinel"]
    gm  = _ML_META["global_mean"]
    gmp = _ML_META["global_median_peso"]
    import pandas as pd
    rows = []
    for no_parte in no_partes:
        parte = _PARTE_LOOKUP.get(no_parte, {})
        vals = {
            "pct_quimica_ok":       S,
            "n_quimica_disponible": S,
            "temp_ok_n":            S,
            "pc5_cumple_n":         S,
            "inoc_s_n":             S,
            "mes":                  S,
            "rate_parte_2024":      float(parte.get("rate_prior", gm)),
            "rate_parte_2024_flag": float(parte.get("sin_hist", 1)),
            "log_peso":             float(parte.get("log_peso", np.log1p(gmp))),
        }
        row = {}
        for col in _ML_META["feature_columns"]:
            row[col] = 0.0 if col.startswith("horno_") else vals.get(col, S)
        rows.append(row)
    X = pd.DataFrame(rows)[_ML_META["feature_columns"]]
    raw_probs = _ML_MODEL.predict_proba(X)[:, 1]
    if _ML_CALIBRATOR is not None:
        scores = _ML_CALIBRATOR.predict_proba(raw_probs.reshape(-1, 1))[:, 1]
    else:
        scores = raw_probs
    return {no_partes[i]: round(float(scores[i]), 4) for i in range(len(no_partes))}


# ── UI ───────────────────────────────────────────────────────────────────────
# "/" y "/v2" apuntaban a frontend/torre_control.html y frontend/torre_v2.html,
# archivos que ya no existen (dashboard activo es /v4, ver CLAUDE.md) -- daban
# 500 en vez de servir algo. Redirigen a /v4 en vez de reintroducir el archivo
# viejo (encontrado 2026-10-02, JC reportó arrancar.bat abriendo una pagina rota).

@app.get("/")
def serve_ui():
    return RedirectResponse(url="/v4")


# ── Health + rango disponible ────────────────────────────────────────────────

@app.get("/health")
def health():
    try:
        with engine.connect() as cx:
            cx.execute(text("SELECT 1"))
        return {"status": "ok", "schema": SCHEMA}
    except Exception as e:
        raise HTTPException(status_code=503, detail=str(e))


@app.get("/rango-datos")
def rango_datos():
    """Retorna la fecha mínima y máxima disponible en la BD (betamega_01; la fuente
    anterior, cscmega_01rechazosbyidticket, fue borrada por IT en 2026-10)."""
    rows = run("""
        SELECT
            DATE(MIN(FHrVaciado)) AS fecha_min,
            DATE(MAX(FHrVaciado)) AS fecha_max,
            YEAR(MIN(FHrVaciado)) AS anio_min,
            YEAR(MAX(FHrVaciado)) AS anio_max
        FROM betamega_01_rechazosbyidticket
    """)
    return rows[0] if rows else {}


# ── Panel 1: KPIs ────────────────────────────────────────────────────────────

@app.get("/produccion/kpis")
def produccion_kpis(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    d, h = rango(desde, hasta)
    rows = run("""
        SELECT
            COUNT(*)                        AS total_tickets,
            SUM(bRechazo)                   AS total_rechazos,
            ROUND(AVG(bRechazo)*100, 2)     AS pct_rechazo,
            COUNT(DISTINCT u_Colada)        AS coladas_unicas,
            COUNT(DISTINCT u_Horno)         AS hornos_activos,
            MIN(u_Fecha)                    AS primer_ticket,
            MAX(u_Fecha)                    AS ultimo_ticket
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
    """, {"d": d, "h": h})
    return rows[0] if rows else {}


# ── Panel 1: Bitácora ────────────────────────────────────────────────────────

@app.get("/produccion/turno")
def produccion_turno(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
    horno: int = Query(default=None),
):
    d, h = rango(desde, hasta)
    filtro_horno = "AND t.u_Horno = :horno" if horno else ""
    rows = run(f"""
        SELECT
            t.idTicket,
            t.u_Colada,
            t.u_Horno,
            t.u_Fecha,
            t.bRechazo,
            t.IntExt,
            t.nomDefecto,
            t.cveDefecto
        FROM cscmega_01resultadoidticket t
        WHERE t.u_FechaHr BETWEEN :d AND :h
        {filtro_horno}
        ORDER BY t.u_FechaHr DESC
        LIMIT 500
    """, {"d": d, "h": h, "horno": horno})
    return {"total": len(rows), "tickets": rows}


# ── Panel 1: Top defectos ─────────────────────────────────────────────────────

@app.get("/produccion/rechazos-por-defecto")
def rechazos_por_defecto(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            nomDefecto,
            cveDefecto,
            COUNT(*) AS ocurrencias
        FROM cscmega_01resultadoidticket
        WHERE bRechazo = 1
          AND u_FechaHr BETWEEN :d AND :h
          AND nomDefecto IS NOT NULL
        GROUP BY nomDefecto, cveDefecto
        ORDER BY ocurrencias DESC
        LIMIT 20
    """, {"d": d, "h": h})


# ── Panel 2: Coladas recientes ───────────────────────────────────────────────

@app.get("/produccion/coladas-recientes")
def coladas_recientes(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            c.c_IdColada          AS c_id_colada,
            c.u_Colada            AS u_colada,
            c.u_Horno             AS u_horno,
            c.c_Status            AS status,
            c.c_FechaInicial      AS fecha_inicio,
            c.c_FechaFinal        AS fecha_fin,
            c.c_Kilos             AS kilos,
            c.c_TiempoFundicion   AS tiempo_fusion,
            COUNT(r.idTicket)     AS total_tickets,
            SUM(r.bRechazo)       AS rechazos,
            ROUND(AVG(r.bRechazo)*100, 1) AS pct_rechazo
        FROM cscmega_03coladacargametalica c
        LEFT JOIN cscmega_01rechazosbyidticket r ON r.u_Colada = c.u_Colada
        WHERE c.u_Fecha BETWEEN :d AND :h
          AND c.c_IdColada > 0
        GROUP BY c.c_IdColada, c.u_Colada, c.u_Horno, c.c_Status,
                 c.c_FechaInicial, c.c_FechaFinal, c.c_Kilos, c.c_TiempoFundicion
        ORDER BY c.u_Fecha DESC
        LIMIT 20
    """, {"d": d, "h": h})


# ── Panel 2: Detalle de colada ────────────────────────────────────────────────

@app.get("/colada/{id_colada}")
def detalle_colada(id_colada: int):
    meta = run("""
        SELECT c_IdColada, u_Colada, u_Horno, u_Fecha, c_Kilos,
               c_TiempoFundicion, c_FechaInicial, c_FechaFinal,
               c_FechaInicioVaciado1, c_FechaFinalVaciado,
               c_Folio, c_InoculanteEnHornos, c_ItacaLadle, c_Status
        FROM cscmega_03coladacargametalica
        WHERE c_IdColada = :id LIMIT 1
    """, {"id": id_colada})

    if not meta:
        raise HTTPException(status_code=404, detail=f"Colada {id_colada} no encontrada")

    quim_base = run("""
        SELECT idTicket, u_Fecha, aB_C, aB_Si, aB_Mn, aB_S, aB_P, aB_Mg,
               aB_Origen, aB_FechaMuestra,
               ROUND(aB_C + aB_Si/3.0 + aB_P/3.0, 4) AS ce_pct
        FROM cscmega_05cquimicosbase
        WHERE u_Colada = :col AND aB_C > 0 LIMIT 1
    """, {"col": meta[0]["u_Colada"]})

    quim_final = run("""
        SELECT idTicket, u_Fecha, aF_C, aF_Si, aF_Mn, aF_S, aF_P, aF_Mg,
               aF_Origen, aF_FechaMuestra,
               ROUND(aF_C + aF_Si/3.0 + aF_P/3.0, 4) AS ce_pct
        FROM cscmega_05bquimicosfinal
        WHERE u_Colada = :col AND aF_C > 0 LIMIT 1
    """, {"col": meta[0]["u_Colada"]})

    temperatura = run("""
        SELECT idTicket, vt_TemperaturaVaciado, bCumplimientoTemperaturaRango,
               bCumplimientoTemperaturaOk, vt_TiempoVaciado, m_no_parte
        FROM cscmega_06modelosvaciado
        WHERE u_Colada = :col AND vt_TemperaturaVaciado BETWEEN 1100 AND 1600
        LIMIT 10
    """, {"col": meta[0]["u_Colada"]})

    return {
        "id_colada": id_colada,
        "metadatos": meta[0],
        "quimica_base": quim_base[0] if quim_base else None,
        "quimica_final": quim_final[0] if quim_final else None,
        "temperatura_vaciado": temperatura,
        "brechas": {
            "cementite_itaca": "SIN FUENTE en ia_fasa",
            "nodularization_itaca": "SIN FUENTE en ia_fasa",
            "porosity_itaca": "SIN FUENTE en ia_fasa",
            "igq_itaca": "SIN FUENTE en ia_fasa",
        }
    }


@app.get("/colada/{id_colada}/tickets")
def tickets_de_colada(id_colada: int):
    return run("""
        SELECT t.idTicket, t.u_Fecha, t.bRechazo, t.IntExt,
               t.nomDefecto, t.cveDefecto, r.FhrVACI, r.FHrMOLD, r.FHrLIMP
        FROM cscmega_01resultadoidticket t
        LEFT JOIN cscmega_08ruta r ON r.u_idTicket = t.idTicket
        WHERE t.u_Colada = :col
        ORDER BY t.u_FechaHr LIMIT 500
    """, {"col": id_colada})


# ── Panel 3: Flujo de proceso ─────────────────────────────────────────────────

# ══════════════════════════════════════════════════════════════════════════════
# TORRE DE CONTROL V2 — endpoints unificados
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/v2")
def serve_v2():
    return RedirectResponse(url="/v4")


def _tons_mensuales(d_ini: str, d_fin: str) -> Dict[str, dict]:
    """Toneladas producidas y rechazadas por mes usando peso real de pieza.
    Join betamega_03_coladasproceso x corex_test.modelos.PesoKgs (99.7% cobertura).

    MIGRACIÓN (2026-09-23): de alfamega_01_rechazosbyidticket (congelada desde
    2025-12-29, igual que cscmega_*) a betamega_03_coladasproceso (viva hasta hoy)."""
    rows = run(f"""
        SELECT
            DATE_FORMAT(r.FHrVaciado, '%Y-%m') AS mes,
            ROUND(SUM(r.pz * m.PesoKgs)/1000, 2) AS tons,
            ROUND(SUM(CASE WHEN r.bRechazo=1 THEN m.PesoKgs ELSE 0 END)/1000, 2) AS tons_rech
        FROM {PIEZAS_PROCESO_SQL} r
        JOIN (
            SELECT NoParte, MAX(IdModelo) AS IdModelo
            FROM corex_test.modelos
            WHERE PesoKgs > 0
            GROUP BY NoParte
        ) best ON best.NoParte = r.No_Parte
        JOIN corex_test.modelos m ON m.IdModelo = best.IdModelo
        WHERE r.FHrVaciado BETWEEN :d AND :h
        GROUP BY mes ORDER BY mes
    """, {"d": d_ini, "h": d_fin})
    return {r["mes"]: {"tons": float(r["tons"] or 0), "tons_rech": float(r["tons_rech"] or 0)}
            for r in rows}


# ── Meses sin rechazo confiable: producción desde piezas VACIADAS (2026-10-25) ─────────────
# Desde jul-2026 betamega_03 (y todo lo derivado de ticketsorigen) solo ve una fracción de los
# tickets -- hueco de la liga ticket→vaciado, tema #1 a IT -- y bRechazo está congelado. Para
# los meses de core.meses_rechazo_no_confiables, Ejecutivo toma la producción de fuentes
# completas y deja el rechazo en None ("sin dato"), nunca 0. Lo usan /v2/ejecutivo/pronostico
# (Piezas producidas), /v2/ejecutivo/resumen-anual (Período) y /produccion/tonelaje-mensual.

def _vaciado_mensual(d_ini: str, d_fin: str, meses: set) -> dict:
    """{'YYYY-MM': {n, col, tons, mold, incompleto}} para los meses pedidos.
    n = piezas vaciadas (ticketsconvaciadodirecto; base ~8 % menor que tickets: piezas físicas,
    sin tickets heredados); col = coladas (Colada-Horno distintas); tons = n × PesoKgs del
    modelo; mold = piezas moldeadas (aleks). incompleto = vaciado < 50 % de lo moldeado
    (julio-2026: 394 vaciadas vs 4,364 moldeadas -- el registro de vaciado también falla ahí)."""
    if not meses:
        return {}
    lookup = _PARTE_LOOKUP or {}
    out: dict = {mk: {"n": 0, "col": 0, "tons": 0.0, "mold": 0} for mk in meses}
    for r in run("""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mk, TRIM(no_parte) AS no_parte, COUNT(*) AS n
        FROM betamega_00_ticketsconvaciadodirecto
        WHERE FHrVaciado BETWEEN :d AND :h GROUP BY mk, TRIM(no_parte)
    """, {"d": d_ini, "h": d_fin}):
        if r["mk"] in out:
            out[r["mk"]]["n"] += int(r["n"] or 0)
            out[r["mk"]]["tons"] += ((lookup.get(r["no_parte"]) or {}).get("peso_kgs", 0) or 0) * int(r["n"] or 0) / 1000
    for r in run("""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mk, COUNT(DISTINCT CONCAT(Colada,'-',Horno)) AS col
        FROM betamega_00_ticketsconvaciadodirecto WHERE FHrVaciado BETWEEN :d AND :h GROUP BY mk
    """, {"d": d_ini, "h": d_fin}):
        if r["mk"] in out:
            out[r["mk"]]["col"] = int(r["col"] or 0)
    for r in run("""
        SELECT DATE_FORMAT(FHrMoldeo,'%Y-%m') AS mk, COUNT(DISTINCT IdTicket) AS n
        FROM betamega_aleks_idtickethistorial WHERE FHrMoldeo BETWEEN :d AND :h GROUP BY mk
    """, {"d": d_ini, "h": d_fin}):
        if r["mk"] in out:
            out[r["mk"]]["mold"] = int(r["n"] or 0)
    for v in out.values():
        v["tons"] = round(v["tons"], 1)
        v["incompleto"] = bool(v["mold"]) and v["n"] < 0.5 * v["mold"]
    return out


def _coladas_kg_mensual(d_ini: str, d_fin: str, meses: set) -> dict:
    """{'YYYY-MM': {coladas, kg, por_horno: {horno: {coladas, kg}}}} -- metal cargado por colada
    para los meses pedidos. Kilos y horno (numeración Horno124, la misma de betamega_03) de
    betamega_00_coladaprocesodemoras; las coladas que faltan ahí (hueco 18-ago al 29-sep-2026)
    se completan con los kg reales de betamega_00_cargasmetalicas, fechadas por el primer moldeo
    de la colada en betamega_aleks_idtickethistorial y sin horno ("s/h"). En may-jun 2026 las dos
    fuentes difieren ~2 % en kg."""
    if not meses:
        return {}
    out: dict = {mk: {"coladas": 0, "kg": 0.0, "por_horno": {}} for mk in meses}

    def _sumar(mk, horno, kg):
        if mk not in out:
            return
        o = out[mk]
        o["coladas"] += 1
        o["kg"] += kg
        h = o["por_horno"].setdefault(horno, {"coladas": 0, "kg": 0.0})
        h["coladas"] += 1
        h["kg"] += kg

    vistas = set()
    for r in run("""
        SELECT idColada, DATE_FORMAT(FechaInicial,'%Y-%m') AS mk, Horno124 AS horno, Kilos
        FROM betamega_00_coladaprocesodemoras
        WHERE FechaInicial BETWEEN :d AND :h AND Kilos > 0
    """, {"d": d_ini, "h": d_fin}):
        vistas.add(r["idColada"])
        _sumar(r["mk"], str(r["horno"]), float(r["Kilos"]))
    faltan = {r["IdColada"]: r["mk"] for r in run("""
        SELECT IdColada, DATE_FORMAT(MIN(FHrMoldeo),'%Y-%m') AS mk
        FROM betamega_aleks_idtickethistorial
        WHERE FHrMoldeo BETWEEN :d AND :h AND IdColada > 0 GROUP BY IdColada
    """, {"d": d_ini, "h": d_fin}) if r["IdColada"] not in vistas and r["mk"] in out}
    if faltan:
        # Acotado al rango de IdColada: deduplicar cargasmetalicas completa tarda 20-30 s
        for r in run("""
            SELECT IdColada, SUM(kg) AS kg FROM
              (SELECT IdColada, Tipo, Clave, Descripcion, MAX(KgsReal) AS kg
               FROM betamega_00_cargasmetalicas WHERE IdColada BETWEEN :a AND :b
               GROUP BY IdColada, Tipo, Clave, Descripcion) x
            GROUP BY IdColada
        """, {"a": min(faltan), "b": max(faltan)}):
            if r["IdColada"] in faltan and r["kg"]:
                _sumar(faltan[r["IdColada"]], "s/h", float(r["kg"]))
    return out


@app.get("/v2/ejecutivo/resumen-anual")
def v2_resumen_anual(anio: int = Query(default=2025)):
    """
    Devuelve la estructura D completa que consume el dashboard ejecutivo:
    mensual, trimestral, semanal, anual, parts, best, worst, meta.

    MIGRACIÓN (2026-09-23): unificado sobre betamega_03_coladasproceso para
    TODOS los años (antes cscmega_01rechazosbyidticket/cscmega_01resultadoidticket/
    cscmega_03coladacargametalica para 2025+, con una rama "histórica" aparte
    para 2023/2024 sobre alfamega_01_rechazosbyidticket con fusion_min/ciclo_min/cat
    siempre en 0 -- ambas familias (cscmega_*/alfamega_01) congeladas desde
    2025-12-29). betamega_03 cubre 2023-2026 de forma uniforme y trae todos los
    campos necesarios (bRechazo, No_Parte, nomDefecto, Colada, Horno,
    MinutosTiempoHorno, FechaInicial, FechaLiberado) -- ya no hace falta la rama
    histórica empobrecida, se eliminó _resumen_anual_historico(). 2023/2024 ahora
    también traen fusion_min/ciclo_min/cat reales (antes siempre 0).
    """
    d_ini = f"{anio}-01-01 00:00:00"
    d_fin = f"{anio}-12-31 23:59:59"

    # ── Totales por mes ──────────────────────────────────────────────────────
    meses_raw = run(f"""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mes,
               SUM(pz) AS n, SUM(bRechazo) AS r,
               ROUND((SUM(bRechazo)/SUM(pz))*100,2) AS rate,
               COUNT(DISTINCT CONCAT(Colada,'-',Horno)) AS coladas
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h
        GROUP BY mes ORDER BY mes
    """, {"d": d_ini, "h": d_fin})

    # ── Categorías de calidad por colada por mes (coladas + piezas + rechazos) ─
    cat_raw = run(f"""
        SELECT mes,
               SUM(CASE WHEN rate  = 0              THEN 1      ELSE 0 END) AS ac_col,
               SUM(CASE WHEN rate  = 0              THEN piezas ELSE 0 END) AS ac_pz,
               SUM(CASE WHEN rate  = 0              THEN rech   ELSE 0 END) AS ac_r,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN 1      ELSE 0 END) AS eo_col,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN piezas ELSE 0 END) AS eo_pz,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN rech   ELSE 0 END) AS eo_r,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN 1      ELSE 0 END) AS fo_col,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN piezas ELSE 0 END) AS fo_pz,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN rech   ELSE 0 END) AS fo_r,
               SUM(CASE WHEN rate >= 15              THEN 1      ELSE 0 END) AS gr_col,
               SUM(CASE WHEN rate >= 15              THEN piezas ELSE 0 END) AS gr_pz,
               SUM(CASE WHEN rate >= 15              THEN rech   ELSE 0 END) AS gr_r
        FROM (
            SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mes,
                   CONCAT(Colada,'-',Horno) AS ck,
                   SUM(pz) AS piezas,
                   SUM(bRechazo) AS rech,
                   ROUND(SUM(bRechazo)/SUM(pz)*100, 2) AS rate
            FROM {PIEZAS_PROCESO_SQL} pp
            WHERE FHrVaciado BETWEEN :d AND :h
            GROUP BY mes, ck
        ) sub
        GROUP BY mes ORDER BY mes
    """, {"d": d_ini, "h": d_fin})
    cat_idx = {c["mes"]: c for c in cat_raw}

    # ── Tiempos de ciclo por mes (betamega_03_coladasproceso) ─────────────
    ciclo_raw = run(f"""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mes,
               ROUND(AVG(CASE
                   WHEN MinutosTiempoHorno > 0 AND MinutosTiempoHorno < 300
                   THEN MinutosTiempoHorno END), 1) AS fusion_min,
               ROUND(AVG(CASE
                   WHEN FechaInicial IS NOT NULL AND FechaLiberado IS NOT NULL
                    AND TIMESTAMPDIFF(MINUTE,FechaInicial,FechaLiberado) BETWEEN 30 AND 500
                   THEN TIMESTAMPDIFF(MINUTE,FechaInicial,FechaLiberado)
               END), 1) AS ciclo_min
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h
        GROUP BY mes ORDER BY mes
    """, {"d": d_ini, "h": d_fin})
    ciclo_idx = {c["mes"]: c for c in ciclo_raw}

    # ── Familias por mes ─────────────────────────────────────────────────────
    fam_raw = run(f"""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mes,
               {FAMILIA_SQL} AS familia,
               COUNT(*) AS n
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE bRechazo=1 AND FHrVaciado BETWEEN :d AND :h
          AND nomDefecto IS NOT NULL
        GROUP BY mes, familia ORDER BY mes, n DESC
    """, {"d": d_ini, "h": d_fin})

    # Indexar familias por mes
    fam_idx = {}
    for f in fam_raw:
        fam_idx.setdefault(f["mes"], []).append(f)

    tons_idx = _tons_mensuales(d_ini, d_fin)

    MES_LBLS = ["Ene","Feb","Mar","Abr","May","Jun",
                "Jul","Ago","Sep","Oct","Nov","Dic"]

    mensual = []
    for m in meses_raw:
        mes_num = int(m["mes"].split("-")[1]) - 1
        fams = fam_idx.get(m["mes"], [])
        total_fam = sum(f["n"] for f in fams) or 1
        cic = ciclo_idx.get(m["mes"], {})
        cat = cat_idx.get(m["mes"], {})
        rate = float(m["rate"] or 0)
        tons_entry = tons_idx.get(m["mes"], {})
        tons = tons_entry.get("tons", 0.0)
        tons_rech = tons_entry.get("tons_rech", 0.0)
        mensual.append({
            "lbl": MES_LBLS[mes_num],
            "rate": rate,
            "n": int(m["n"] or 0),
            "r": int(m["r"] or 0),
            "coladas": int(m["coladas"] or 0),
            "tons": tons,
            "tons_rech": tons_rech,
            "fusion_min": float(cic.get("fusion_min") or 0),
            "ciclo_min": float(cic.get("ciclo_min") or 0),
            "cat": {
                "aceptada":       {"col": int(cat.get("ac_col") or 0), "pz": int(cat.get("ac_pz") or 0), "r": int(cat.get("ac_r") or 0)},
                "en_objetivo":    {"col": int(cat.get("eo_col") or 0), "pz": int(cat.get("eo_pz") or 0), "r": int(cat.get("eo_r") or 0)},
                "fuera_objetivo": {"col": int(cat.get("fo_col") or 0), "pz": int(cat.get("fo_pz") or 0), "r": int(cat.get("fo_r") or 0)},
                "grave":          {"col": int(cat.get("gr_col") or 0), "pz": int(cat.get("gr_pz") or 0), "r": int(cat.get("gr_r") or 0)},
            },
            "fams": [{"f": f["familia"],
                      "pct": round(f["n"]/total_fam*100,1),
                      "n": int(f["n"])} for f in fams if f["familia"] != "Otros"],
            "mes": mes_num + 1, "fuente": "tickets",
            "solo_rechazo_interno": m["mes"] >= RECHAZO_SOLO_INTERNO_DESDE,
        })

    # ── Meses sin rechazo confiable (2026-10-25, ver _vaciado_mensual) ────────
    # Piezas y coladas de vaciado; rate/r/fams en None/vacío ("sin dato"), nunca 0.
    # Trimestre y año calculan la tasa SOLO con meses confiables y listan los que faltan.
    no_conf = set(meses_rechazo_no_confiables(d_ini, d_fin))
    if no_conf:
        vac = _vaciado_mensual(d_ini, d_fin, no_conf)
        # Coladas: demoras + cargas (completo aun con el vaciado incompleto de julio: 760 vs 64)
        col_kg = _coladas_kg_mensual(d_ini, d_fin, no_conf)
        vacio = {"col": 0, "pz": 0, "r": 0}
        mensual = [m for m in mensual if f"{anio}-{m['mes']:02d}" not in no_conf]
        for mk in sorted(no_conf):
            v = vac[mk]
            if not v["n"] and not v["mold"]:
                continue
            mes_num = int(mk[5:7])
            mensual.append({
                "lbl": MES_LBLS[mes_num - 1], "rate": None, "n": v["n"], "r": None,
                "coladas": col_kg[mk]["coladas"] or v["col"], "tons": v["tons"], "tons_rech": None,
                "fusion_min": 0.0, "ciclo_min": 0.0,
                "cat": {k: dict(vacio) for k in ("aceptada", "en_objetivo", "fuera_objetivo", "grave")},
                "fams": [], "mes": mes_num, "fuente": "vaciado",
                "n_moldeadas": v["mold"], "vaciado_incompleto": v["incompleto"],
            })
        mensual.sort(key=lambda m: m["mes"])

    def _tasa(meses):
        """(rate, meses sin rechazo) con solo los meses confiables del grupo."""
        conf = [m for m in meses if m["r"] is not None]
        n_c, r_c = sum(m["n"] for m in conf), sum(m["r"] for m in conf)
        sin = [m["lbl"] for m in meses if m["r"] is None]
        return (round(r_c / n_c * 100, 2) if n_c else None), r_c if conf else None, sin

    # ── Trimestral ───────────────────────────────────────────────────────────
    Q_LBLS = ["1Q","2Q","3Q","4Q"]
    trimestral = []
    for q in range(4):
        # Por número de mes, no por posición: con meses faltantes el slice [q*3:(q+1)*3] se corría
        mq = [m for m in mensual if (m["mes"] - 1) // 3 == q]
        if not mq: continue
        n_t = sum(m["n"] for m in mq)
        c_t = sum(m["coladas"] for m in mq)
        rate_t, r_t, sin_t = _tasa(mq)
        tons_t = round(sum(m["tons"] for m in mq), 1)
        tons_rech_t = round(sum(m["tons_rech"] or 0 for m in mq), 1)
        mq_f = [m for m in mq if m["fusion_min"] > 0]
        mq_c = [m for m in mq if m["ciclo_min"] > 0]
        fusion_t = round(sum(m["fusion_min"] for m in mq_f)/len(mq_f), 1) if mq_f else 0
        ciclo_t  = round(sum(m["ciclo_min"]  for m in mq_c)/len(mq_c), 1) if mq_c else 0
        fam_ac = {}
        for m in mq:
            for f in m["fams"]:
                fam_ac[f["f"]] = fam_ac.get(f["f"],0) + f["n"]
        tot_fac = sum(fam_ac.values()) or 1
        cat_t = {k: {"col": sum(m["cat"][k]["col"] for m in mq), "pz": sum(m["cat"][k]["pz"] for m in mq), "r": sum(m["cat"][k]["r"] for m in mq)} for k in ("aceptada","en_objetivo","fuera_objetivo","grave")}
        trimestral.append({
            "lbl": Q_LBLS[q], "rate": rate_t, "n": n_t, "r": r_t, "coladas": c_t,
            "meses_sin_rechazo": sin_t,
            "tons": tons_t, "tons_rech": tons_rech_t,
            "fusion_min": fusion_t, "ciclo_min": ciclo_t, "cat": cat_t,
            "fams": [{"f":k,"pct":round(v/tot_fac*100,1),"n":v}
                     for k,v in sorted(fam_ac.items(),key=lambda x:-x[1])]
        })

    # ── Anual ────────────────────────────────────────────────────────────────
    n_a = sum(m["n"] for m in mensual)
    rate_a, r_a, sin_a = _tasa(mensual)
    c_a = sum(m["coladas"] for m in mensual)
    tons_a = round(sum(m["tons"] for m in mensual), 1)
    tons_rech_a = round(sum(m["tons_rech"] or 0 for m in mensual), 1)
    ma_f = [m for m in mensual if m["fusion_min"] > 0]
    ma_c = [m for m in mensual if m["ciclo_min"] > 0]
    fusion_a = round(sum(m["fusion_min"] for m in ma_f)/len(ma_f), 1) if ma_f else 0
    ciclo_a  = round(sum(m["ciclo_min"]  for m in ma_c)/len(ma_c), 1) if ma_c else 0
    fam_an = {}
    for m in mensual:
        for f in m["fams"]:
            fam_an[f["f"]] = fam_an.get(f["f"],0) + f["n"]
    tot_an = sum(fam_an.values()) or 1
    cat_a = {k: {"col": sum(m["cat"][k]["col"] for m in mensual), "pz": sum(m["cat"][k]["pz"] for m in mensual), "r": sum(m["cat"][k]["r"] for m in mensual)} for k in ("aceptada","en_objetivo","fuera_objetivo","grave")}
    anual = {
        "lbl": str(anio), "n": n_a, "r": r_a, "coladas": c_a,
        "tons": tons_a, "tons_rech": tons_rech_a,
        "fusion_min": fusion_a, "ciclo_min": ciclo_a, "cat": cat_a,
        "rate": rate_a,
        "meses_sin_rechazo": sin_a,
        "fams": [{"f":k,"pct":round(v/tot_an*100,1),"n":v}
                 for k,v in sorted(fam_an.items(),key=lambda x:-x[1])]
    }

    # ── Semanal (últimas semanas del año) ────────────────────────────────────
    sem_raw = run(f"""
        SELECT YEARWEEK(FHrVaciado,3) AS wk,
               MIN(DATE(FHrVaciado)) AS lunes,
               SUM(pz) AS n, SUM(bRechazo) AS r,
               ROUND((SUM(bRechazo)/SUM(pz))*100,2) AS rate,
               COUNT(DISTINCT CONCAT(Colada,'-',Horno)) AS coladas
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h
        GROUP BY wk HAVING n >= 50 ORDER BY wk
    """, {"d": d_ini, "h": d_fin})

    sem_fam = run(f"""
        SELECT YEARWEEK(FHrVaciado,3) AS wk,
               {FAMILIA_SQL} AS familia, COUNT(*) AS n
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE bRechazo=1 AND FHrVaciado BETWEEN :d AND :h
          AND nomDefecto IS NOT NULL
        GROUP BY wk, familia ORDER BY wk, n DESC
    """, {"d": d_ini, "h": d_fin})

    sf_idx = {}
    for f in sem_fam:
        sf_idx.setdefault(f["wk"], []).append(f)

    sem_ciclo = run(f"""
        SELECT YEARWEEK(FHrVaciado,3) AS wk,
               ROUND(AVG(CASE
                   WHEN MinutosTiempoHorno > 0 AND MinutosTiempoHorno < 300
                   THEN MinutosTiempoHorno END), 1) AS fusion_min,
               ROUND(AVG(CASE
                   WHEN FechaInicial IS NOT NULL AND FechaLiberado IS NOT NULL
                    AND TIMESTAMPDIFF(MINUTE,FechaInicial,FechaLiberado) BETWEEN 30 AND 500
                   THEN TIMESTAMPDIFF(MINUTE,FechaInicial,FechaLiberado)
               END), 1) AS ciclo_min
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h
        GROUP BY wk
    """, {"d": d_ini, "h": d_fin})
    sc_idx = {c["wk"]: c for c in sem_ciclo}

    sem_cat = run(f"""
        SELECT wk,
               SUM(CASE WHEN rate  = 0              THEN 1      ELSE 0 END) AS ac_col,
               SUM(CASE WHEN rate  = 0              THEN piezas ELSE 0 END) AS ac_pz,
               SUM(CASE WHEN rate  = 0              THEN rech   ELSE 0 END) AS ac_r,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN 1      ELSE 0 END) AS eo_col,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN piezas ELSE 0 END) AS eo_pz,
               SUM(CASE WHEN rate  > 0 AND rate < 7 THEN rech   ELSE 0 END) AS eo_r,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN 1      ELSE 0 END) AS fo_col,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN piezas ELSE 0 END) AS fo_pz,
               SUM(CASE WHEN rate >= 7 AND rate < 15 THEN rech   ELSE 0 END) AS fo_r,
               SUM(CASE WHEN rate >= 15              THEN 1      ELSE 0 END) AS gr_col,
               SUM(CASE WHEN rate >= 15              THEN piezas ELSE 0 END) AS gr_pz,
               SUM(CASE WHEN rate >= 15              THEN rech   ELSE 0 END) AS gr_r
        FROM (
            SELECT YEARWEEK(FHrVaciado,3) AS wk,
                   CONCAT(Colada,'-',Horno) AS ck,
                   SUM(pz) AS piezas,
                   SUM(bRechazo) AS rech,
                   ROUND(SUM(bRechazo)/SUM(pz)*100, 2) AS rate
            FROM {PIEZAS_PROCESO_SQL} pp
            WHERE FHrVaciado BETWEEN :d AND :h
            GROUP BY wk, ck
        ) sub
        GROUP BY wk
    """, {"d": d_ini, "h": d_fin})
    scat_idx = {c["wk"]: c for c in sem_cat}

    semanal = []
    for s in sem_raw:
        # Semana con piezas y cero rechazos = rechazo aún no capturado (se registra ~11 días
        # después del vaciado, en promedio), no una semana perfecta: se omite.
        if not int(s["r"] or 0):
            continue
        fams = sf_idx.get(s["wk"], [])
        tf = sum(f["n"] for f in fams) or 1
        cic = sc_idx.get(s["wk"], {})
        scat = scat_idx.get(s["wk"], {})
        semanal.append({
            "lbl": "S"+str(s["wk"])[-2:],
            "rate": float(s["rate"] or 0),
            "n": int(s["n"] or 0),
            "r": int(s["r"] or 0),
            "coladas": int(s["coladas"] or 0),
            "fusion_min": float(cic.get("fusion_min") or 0),
            "ciclo_min": float(cic.get("ciclo_min") or 0),
            "cat": {
                "aceptada":       {"col": int(scat.get("ac_col") or 0), "pz": int(scat.get("ac_pz") or 0), "r": int(scat.get("ac_r") or 0)},
                "en_objetivo":    {"col": int(scat.get("eo_col") or 0), "pz": int(scat.get("eo_pz") or 0), "r": int(scat.get("eo_r") or 0)},
                "fuera_objetivo": {"col": int(scat.get("fo_col") or 0), "pz": int(scat.get("fo_pz") or 0), "r": int(scat.get("fo_r") or 0)},
                "grave":          {"col": int(scat.get("gr_col") or 0), "pz": int(scat.get("gr_pz") or 0), "r": int(scat.get("gr_r") or 0)},
            },
            "fams": [{"f":f["familia"],"pct":round(f["n"]/tf*100,1),"n":int(f["n"])}
                     for f in fams if f["familia"] != "Otros"]
        })

    # ── Top partes por rechazo ───────────────────────────────────────────────
    parts_raw = run(f"""
        SELECT No_Parte AS p,
               SUM(pz) AS n,
               ROUND((SUM(bRechazo)/SUM(pz))*100,1) AS rate
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h AND No_Parte IS NOT NULL
        GROUP BY No_Parte HAVING n >= 50
        ORDER BY rate DESC LIMIT 10
    """, {"d": d_ini, "h": d_fin})

    # ── Best / worst mes ─────────────────────────────────────────────────────
    rates = [(m["lbl"], m["rate"]) for m in mensual if m["n"] >= 100 and m["rate"] is not None]
    best  = min(rates, key=lambda x: x[1]) if rates else ("—", 0)
    worst = max(rates, key=lambda x: x[1]) if rates else ("—", 0)

    return {
        "meta": {
            "target": 7, "bandLo": 5, "bandHi": 7,
            "tonPt": 87.6, "cLo": 711, "cHi": 1185,
            "avg": rate_a if rate_a is not None else 13.3
        },
        "mensual": mensual,
        "trimestral": trimestral,
        "semanal": semanal,
        "anual": anual,
        "parts": [{"p":p["p"],"n":int(p["n"]),"rate":float(p["rate"]),"tag":"—"}
                  for p in parts_raw],
        "best":  {"lbl": best[0],  "rate": best[1]},
        "worst": {"lbl": worst[0], "rate": worst[1]},
    }


@app.get("/v2/ejecutivo/pronostico")
def v2_pronostico(ventana: int = 12, periodos: int = 3, year: int = 0):
    """
    Pronostico de produccion y tasa de rechazo.
    ventana: meses historicos a incluir (6, 12, 18, 24).
    year: si > 0 y < 2025, modo historico — usa max_date = 31 dic de ese año.
    Devuelve historico mensual, pronostico (vacío si periodos=0), partes_80.

    MIGRACIÓN (2026-09-23): unificado sobre betamega_03_coladasproceso para todo
    el rango de fechas -- antes había un corte duro en 2025-01-01 (PIVOT):
    meses previos leían de un cache en memoria precargado de
    alfamega_01_rechazosbyidticket (_ALFAMEGA_MONTHLY, necesario en su momento
    porque esa tabla no tenía índice en FHrVaciado y cada scan tardaba ~5s),
    meses de 2025 en adelante consultaban cscmega_01rechazosbyidticket/
    cscmega_01resultadoidticket en vivo. Ambas familias congeladas desde
    dic-2025. betamega_03 cubre 2023-2026 parejo y responde rápido sin
    necesitar precarga, así que se eliminó el split pre/post-PIVOT y la
    dependencia de _ALFAMEGA_MONTHLY (ver también core.py::_preload_alfamega,
    eliminada por quedar sin usuarios).
    """
    from datetime import date, timedelta
    import calendar as cal_mod

    ventana = max(6, min(24, int(ventana)))
    periodos = max(0, min(3, int(periodos)))   # permite 0 para años históricos
    MESES = ['','Ene','Feb','Mar','Abr','May','Jun','Jul','Ago','Sep','Oct','Nov','Dic']

    # Modo histórico: fijar max_date al último día del año solicitado.
    # Umbral dinámico (año actual), no hardcodeado -- un "2025" fijo aquí se
    # desactualiza cada enero (ver mismo fix en initPronostico() del frontend,
    # 2026-09-23: JC reportó que seleccionar 2025 en Ejecutivo seguía mostrando
    # "últimos 12 meses" en vez de anclarse a 2025, porque el año actual ya es 2026).
    if 0 < year < date.today().year:
        max_date = date(year, 12, 31)
    else:
        max_row = run(f"SELECT MAX(DATE(FHrVaciado)) AS mx FROM {PIEZAS_PROCESO_SQL} pp", {})
        max_date = date.fromisoformat(str(max_row[0]["mx"])) if max_row and max_row[0]["mx"] else date(2025, 12, 29)

    # Lista de meses del historico
    end = date(max_date.year, max_date.month, 1)
    months = []
    for i in range(ventana - 1, -1, -1):
        m = end.month - i
        y = end.year
        while m <= 0:
            m += 12
            y -= 1
        months.append(date(y, m, 1))

    h_ini = months[0].isoformat() + " 00:00:00"
    h_fin = date(months[-1].year, months[-1].month,
                 cal_mod.monthrange(months[-1].year, months[-1].month)[1]).isoformat() + " 23:59:59"

    # ── Batch query: conteos por mes ──────────────────────────────
    # Rango AMPLIADO 2 años hacia atrás desde months[0]: _retro()/_query_month()
    # comparan cada mes de "historico" contra el mismo mes 1-2 años antes, y sin
    # esto cada una de esas ~24 comparaciones (12 meses x 2 años atrás) disparaba
    # una query individual a la BD -- ~8.7s medidos para ventana=12. Con el rango
    # ampliado en este único batch, _query_month() casi siempre encuentra el mes
    # ya en hist_agg y no necesita ir a la BD por separado.
    retro_ini = date(months[0].year - 2, months[0].month, 1).isoformat() + " 00:00:00"
    hist_agg: dict = {}
    for r in run(f"""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mk,
               SUM(pz) AS n, SUM(bRechazo) AS rec,
               COUNT(DISTINCT CONCAT(Colada,'-',Horno)) AS col
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h
        GROUP BY mk
    """, {"d": retro_ini, "h": h_fin}):
        hist_agg[r["mk"]] = {"n": int(r["n"] or 0), "rec": int(r["rec"] or 0), "col": int(r["col"] or 0)}

    # ── Batch query: toneladas por mes (via parte_lookup) ─────────
    lookup = _PARTE_LOOKUP or {}
    tons_agg: dict = {}

    def _acum_tons(rows):
        for r in rows:
            mk = r["mk"]
            pk = (lookup.get(r["no_parte"]) or {}).get("peso_kgs", 0) or 0
            if mk not in tons_agg:
                tons_agg[mk] = {"tons": 0.0, "tons_rech": 0.0}
            tons_agg[mk]["tons"]      += pk * int(r["cnt"] or 0) / 1000
            tons_agg[mk]["tons_rech"] += pk * int(r["rec"] or 0) / 1000

    _acum_tons(run(f"""
        SELECT DATE_FORMAT(FHrVaciado,'%Y-%m') AS mk,
               No_Parte AS no_parte, SUM(pz) AS cnt, SUM(bRechazo) AS rec
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h AND No_Parte IS NOT NULL AND No_Parte != ''
        GROUP BY mk, No_Parte
    """, {"d": h_ini, "h": h_fin}))

    # ── Meses sin rechazo confiable: piezas vaciadas, rechazo None (ver _vaciado_mensual) ──
    # Antes la gráfica mostraba jul-oct 2026 con ~0 piezas y 0 % de rechazo, y esos meses
    # jalaban hacia abajo el estimado. Los incompletos no entran al volumen del pronóstico.
    no_conf = set(meses_rechazo_no_confiables(h_ini, h_fin))
    vac_agg = _vaciado_mensual(h_ini, h_fin, no_conf)

    # ── Historico list ────────────────────────────────────────────
    historico = []
    for m in months:
        mk = f"{m.year}-{m.month:02d}"
        if mk in no_conf:
            v = vac_agg[mk]
            historico.append({
                "anio": m.year, "mes": m.month,
                "label": f"{MESES[m.month]} {str(m.year)[2:]}",
                "n_piezas":    v["n"],
                "n_rechazos":  None,
                "rate":        None,
                "coladas":     v["col"],
                "tons":        v["tons"],
                "tons_rech":   None,
                "fuente":      "vaciado",
                "n_moldeadas": v["mold"],
                "vaciado_incompleto": v["incompleto"],
            })
            continue
        agg = hist_agg.get(mk, {"n": 0, "rec": 0, "col": 0})
        t   = tons_agg.get(mk, {"tons": 0.0, "tons_rech": 0.0})
        n, rec = agg["n"], agg["rec"]
        historico.append({
            "anio": m.year, "mes": m.month,
            "label": f"{MESES[m.month]} {str(m.year)[2:]}",
            "n_piezas":    n,
            "n_rechazos":  rec,
            "rate":        round(rec / n * 100, 1) if n else 0,
            "coladas":     agg["col"],
            "tons":        round(t["tons"], 1),
            "tons_rech":   round(t["tons_rech"], 1),
            "fuente":      "tickets",
            "solo_rechazo_interno": mk >= RECHAZO_SOLO_INTERNO_DESDE,
        })

    # ── Forecast: proximo mes ─────────────────────────────────────
    nm = max_date.month + 1
    ny = max_date.year
    if nm > 12:
        nm, ny = 1, ny + 1

    def _query_month(y, m):
        mk = f"{y}-{m:02d}"
        if mk in hist_agg:
            t = tons_agg.get(mk, {"tons": 0.0, "tons_rech": 0.0})
            return {**hist_agg[mk], **t}
        ld = cal_mod.monthrange(y, m)[1]
        d0 = f"{y}-{m:02d}-01 00:00:00"
        d1 = f"{y}-{m:02d}-{ld:02d} 23:59:59"
        rows = run(f"SELECT SUM(pz) AS n, SUM(bRechazo) AS rec FROM {PIEZAS_PROCESO_SQL} pp WHERE FHrVaciado BETWEEN :d AND :h", {"d": d0, "h": d1})
        if rows and rows[0]["n"]:
            return {"n": int(rows[0]["n"]), "rec": int(rows[0]["rec"] or 0), "col": 0, "tons": 0.0, "tons_rech": 0.0}
        return None

    # ── Estimados retrospectivos: hist_agg (ventana actual) + fallback en vivo
    # para meses fuera de ella (ej. comparar contra hace 2 años desde el borde
    # de la ventana) ───────────────────────────────────────────────
    def _retro(y, m):
        mk = f"{y}-{m:02d}"
        return hist_agg.get(mk) or _query_month(y, m)

    for h in historico:
        yp1 = _retro(h["anio"] - 1, h["mes"])
        yp2 = _retro(h["anio"] - 2, h["mes"])
        if yp1 and yp2 and (yp1.get("n") or 0) > 0 and (yp2.get("n") or 0) > 0:
            n_e   = round(0.65 * yp1["n"]   + 0.35 * yp2["n"])
            rec_e = round(0.65 * yp1["rec"] + 0.35 * yp2["rec"])
        elif yp1 and (yp1.get("n") or 0) > 0:
            n_e, rec_e = yp1["n"], yp1["rec"]
        else:
            n_e = rec_e = None
        h["n_piezas_est"] = n_e
        h["rate_est"]     = round(rec_e / n_e * 100, 1) if n_e else None

    # ── Shrinkage Bayesiano sobre tasas mensuales (congruente con simulación) ──
    K_SHRINK = 75
    # Solo meses con rechazo confiable entran a la tasa (los de vaciado traen n_rechazos None)
    _conf = [h for h in historico if h["n_rechazos"] is not None]
    _tot_n   = sum(h["n_piezas"]   for h in _conf)
    _tot_rec = sum(h["n_rechazos"] for h in _conf)
    _global_rate = _tot_rec / _tot_n if _tot_n else 0.15
    for h in historico:
        if h["n_rechazos"] is None:
            h["rate_shrunk"] = None
            continue
        n = h["n_piezas"]
        w = n / (n + K_SHRINK) if n else 0
        raw = h["n_rechazos"] / n if n else _global_rate
        h["rate_shrunk"] = round((w * raw + (1 - w) * _global_rate) * 100, 1)

    def _shrink_rate(data):
        """Aplica shrinkage a un dict {n, rec} y devuelve rec_shrunk."""
        if not data or not data.get("n"):
            return None
        n = data["n"]
        w = n / (n + K_SHRINK)
        raw = data["rec"] / n
        return (w * raw + (1 - w) * _global_rate) * n

    # ── Promedio ponderado por recencia del horizonte visible ────────────────
    # decay=0.88: el mes más reciente pesa 1.0, cada mes atrás pesa 12% menos.
    # Volumen: todos los meses con piezas salvo vaciado incompleto. Tasa: solo meses confiables
    # (la tasa ponderada se aplica después al volumen ponderado).
    _decay = 0.88

    def _pond(meses, f):
        if not meses:
            return 0.0
        wts = [_decay ** (len(meses) - 1 - i) for i in range(len(meses))]
        return sum(f(h) * w for h, w in zip(meses, wts)) / sum(wts)

    _act_n = [h for h in historico if h["n_piezas"] > 0 and not h.get("vaciado_incompleto")]
    _act_r = [h for h in historico if h["n_piezas"] > 0 and h["rate_shrunk"] is not None]
    _wt_n    = _pond(_act_n, lambda h: h["n_piezas"])
    _wt_tons = _pond(_act_n, lambda h: h["tons"])
    _wt_rate = _pond(_act_r, lambda h: h["rate_shrunk"] / 100) if _act_r else _global_rate
    _wt_rec  = _wt_rate * _wt_n

    periodos = max(0, min(3, int(periodos)))
    pronostico = []
    n_est_first = 0
    for p_idx in range(periodos):
        fm = max_date.month + 1 + p_idx
        fy = max_date.year
        while fm > 12:
            fm -= 12
            fy += 1

        yp1 = _query_month(fy - 1, fm)
        yp2 = _query_month(fy - 2, fm)

        if yp1 and yp2:
            seas_n    = 0.65 * yp1["n"]   + 0.35 * yp2["n"]
            rec1 = _shrink_rate(yp1) or 0
            rec2 = _shrink_rate(yp2) or 0
            seas_rec  = 0.65 * rec1 + 0.35 * rec2
            seas_tons = 0.65 * (yp1.get("tons") or 0) + 0.35 * (yp2.get("tons") or 0)
            confianza, metodo = "alta", "blend_estacional_shrinkage"
        elif yp1:
            seas_n    = yp1["n"]
            seas_rec  = _shrink_rate(yp1) or 0
            seas_tons = yp1.get("tons") or 0
            confianza, metodo = "media", "blend_estacional_shrinkage"
        else:
            seas_n, seas_rec, seas_tons = _wt_n, _wt_rec, _wt_tons
            confianza, metodo = "baja", "promedio_ponderado_shrinkage"

        # Blend 50% estacional + 50% promedio ponderado (ambos con shrinkage)
        n_est    = round(0.5 * seas_n    + 0.5 * _wt_n)
        rec_est  = round(0.5 * seas_rec  + 0.5 * _wt_rec)
        tons_est = round(0.5 * seas_tons + 0.5 * _wt_tons, 1)

        rate_est = round(rec_est / n_est * 100, 1) if n_est else 0

        # Dato real del período pronosticado (si ya ocurrió)
        actual = _query_month(fy, fm)
        n_real   = int(actual["n"])   if actual and actual.get("n") else None
        rec_real = int(actual["rec"]) if actual and actual.get("n") else None
        rate_real = round(rec_real / n_real * 100, 1) if n_real else None

        pronostico.append({
            "anio": fy, "mes": fm,
            "label":          f"{MESES[fm]} {str(fy)[2:]}",
            "n_piezas_est":   n_est,
            "n_rechazos_est": rec_est,
            "rate_est":       rate_est,
            "tons_est":       tons_est,
            "tons_rech_est":  round(tons_est * rate_est / 100, 1),
            "confianza":      confianza,
            "metodo":         metodo,
            "n_piezas_real":  n_real,
            "rate_real":      rate_real,
        })
        if p_idx == 0:
            n_est_first = n_est

    # ── Partes 80/20 ──────────────────────────────────────────────
    parts_agg: dict = {}

    def _acum_parts(rows):
        for r in rows:
            p = r["no_parte"]
            parts_agg.setdefault(p, {"n": 0, "rec": 0})
            parts_agg[p]["n"]   += int(r["n"] or 0)
            parts_agg[p]["rec"] += int(r["rec"] or 0)

    _acum_parts(run(f"""
        SELECT No_Parte AS no_parte, SUM(pz) AS n, SUM(bRechazo) AS rec
        FROM {PIEZAS_PROCESO_SQL} pp
        WHERE FHrVaciado BETWEEN :d AND :h AND No_Parte IS NOT NULL AND No_Parte != ''
        GROUP BY No_Parte
    """, {"d": h_ini, "h": h_fin}))

    total_vol = sum(d["n"] for d in parts_agg.values())
    sorted_parts = sorted(parts_agg.items(), key=lambda x: x[1]["n"], reverse=True)
    # Batch de scores ML para todas las partes candidatas de una sola vez (ver
    # ml_score_batch) -- el loop de abajo corta en 80% acumulado, pero calificar
    # de más aquí es barato (una sola predict_proba) comparado con una llamada
    # individual por parte dentro del loop.
    ml_scores = ml_score_batch([no_parte for no_parte, _ in sorted_parts])
    partes_80, acum = [], 0
    for no_parte, d in sorted_parts:
        acum += d["n"]
        pct_acum = round(acum / total_vol * 100, 1) if total_vol else 0
        rate_p   = round(d["rec"] / d["n"] * 100, 1) if d["n"] else 0
        share    = d["n"] / total_vol if total_vol else 0
        prod_est_p = round(share * n_est_first)
        rech_est_p = round(rate_p / 100 * prod_est_p)
        prob = ml_scores.get(no_parte)
        ml_tend = None
        if prob is not None and d["n"] >= 10:
            rf = rate_p / 100
            ml_tend = "up" if prob > rf + 0.05 else "down" if prob < rf - 0.05 else "flat"
        partes_80.append({
            "no_parte":    no_parte,
            "n_ventana":   d["n"],
            "rate_ventana": rate_p,
            "pct_vol_acum": pct_acum,
            "prod_est":    prod_est_p,
            "rech_est":    rech_est_p,
            "peso_kgs":    (lookup.get(no_parte) or {}).get("peso_kgs"),
            "ml_tend":     ml_tend,
        })
        if pct_acum >= 80:
            break

    return {
        "ventana":   ventana,
        "max_date":  max_date.isoformat(),
        "historico": historico,
        "pronostico": pronostico,
        "partes_80": partes_80,
    }


@app.get("/v2/ejecutivo/cierre-ciclo")
def v2_cierre_ciclo(anio: int = Query(default=2025), desde: str = Query(default=None), hasta: str = Query(default=None)):
    """
    Histograma de coladas por tiempo de cierre de ciclo, para el año completo o para una ventana
    acotada dentro de ese año (desde/hasta, YYYY-MM-DD) -- mismo patrón que /v2/pedidos/lista,
    para que Ejecutivo pueda pedir esta gráfica por trimestre/mes en vez de solo año completo
    (JC, 2026-09-29).

    Buckets de cerradas más finos (JC, 2026-09-29, al quitar la tarjeta de alerta de cuarentena y
    pasar a un histograma real): ≤8h/8-16/16-24/24-32/32-48/48-72/72-96/96-120/120-144h, luego
    144-720h y >720h (atípico) agrupados. cuarentena/en_proceso siguen siendo categorías de
    ESTADO (sin cerrar), no bins de tiempo -- se calculan aparte y se dibujan como barras más en
    el mismo histograma, ya no en una tarjeta de alerta separada.

    Referencia para "sigue abierta" (JC, 2026-09-29): antes siempre el fin del año/ventana
    pedida -- para el año en curso eso ancla contra el 31-dic, una fecha FUTURA respecto a hoy,
    así que cualquier colada con aunque fuera 1 pieza sin cerrar contaba como si llevara meses
    abierta (inflaba "cuarentena" artificialmente). Ahora es min(hoy, fin de la ventana): para un
    año/trimestre/mes ya cerrado no cambia nada (hoy > esa fecha de todas formas), pero para el
    año en curso ancla contra el momento real de la consulta.

    Umbral de cuarentena: 144h sin cerrar (JC, 2026-09-28).

    Cuarentena partida en dos (JC, 2026-09-29, tras investigar por qué el número salía
    tan alto -- ver hallazgo): una colada cuenta como "sin cerrar" si le falta bLIMP=1
    en AUNQUE SEA UNA de sus ~26 piezas en promedio, sin importar cuántas de las demás
    sí cerraron -- así que casi cualquier colada con una sola pieza suelta cae aquí para
    siempre. De esas piezas sueltas, ~41% ya tienen veredicto de rechazo (bRechazo=1,
    con nomDefecto real) -- una pieza rechazada sale del flujo normal hacia scrap/
    retrabajo y es válido que nunca llegue a limpieza, así que esa colada NO es
    backlog real, solo no encaja en la definición estricta de "cerrada". El resto
    (~59%) no tiene veredicto en absoluto (bRechazo=0/NULL, bLIMP=0) -- ese sí podría
    ser atraso genuino o un hueco de captura. 'cuarentena_sv' (sin veredicto) es la
    categoría que de verdad amerita atención; 'cuarentena_rc' (ya rechazada) está aquí
    solo por la definición estricta de cierre, no por falta real de avance. Una colada
    con piezas pendientes de ambos tipos cae en 'cuarentena_sv' (el caso más exigente).

    MIGRACIÓN (2026-09-23): de cscmega_01rechazosbyidticket+cscmega_08ruta (ambas
    congeladas desde dic-2025) a betamega_03_coladasproceso+betamega_08_ticketrutacritica
    (vivas hasta hoy) -- mismo par de tablas/join ya validado en
    core.py::_evaluar_coladas_ventana(). Se quita el corte "anio < 2025" (devolvía
    todo en cero): betamega_03/08 cubren 2023-2026 parejo.
    """
    if desde and hasta:
        d_ini = desde + " 00:00:00"
        d_fin = hasta + " 23:59:59"
    else:
        d_ini = f"{anio}-01-01 00:00:00"
        d_fin = f"{anio}-12-31 23:59:59"

    ahora = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    ref = min(ahora, d_fin)

    rows = run("""
        SELECT
            CASE
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=   8 THEN 'h08'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  16 THEN 'h16'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  24 THEN 'h24'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  32 THEN 'h32'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  48 THEN 'h48'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  72 THEN 'h72'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <=  96 THEN 'h96'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <= 120 THEN 'h120'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <= 144 THEN 'h144'
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <= 720 THEN 'h144p'
                WHEN sub.n_limp >= sub.total                        THEN 'atipico'
                WHEN TIMESTAMPDIFF(HOUR, sub.vaci_min, :ref) < 144  THEN 'en_proceso'
                WHEN sub.n_pend_sin_veredicto > 0                   THEN 'cuarentena_sv'
                ELSE                                                     'cuarentena_rc'
            END AS bucket,
            COUNT(*)   AS coladas,
            ROUND(AVG(CASE
                WHEN sub.n_limp >= sub.total AND sub.ciclo_h <= 720
                THEN sub.ciclo_h END), 1)          AS ciclo_prom_h,
            SUM(sub.total - sub.n_limp)            AS piezas_pendientes
        FROM (
            SELECT
                rb.Colada, rb.Horno,
                COUNT(*)        AS total,
                SUM(r.bLIMP)    AS n_limp,
                MIN(r.FHrVACI)  AS vaci_min,
                ROUND(TIMESTAMPDIFF(MINUTE,
                    MIN(r.FHrVACI), MAX(r.FHrLIMP)) / 60.0, 1) AS ciclo_h,
                SUM(CASE WHEN r.bLIMP=0 AND (r.bRechazo=0 OR r.bRechazo IS NULL)
                    THEN 1 ELSE 0 END)             AS n_pend_sin_veredicto
            FROM betamega_03_coladasproceso rb
            JOIN betamega_08_ticketrutacritica r ON r.idTicket = rb.idTicket
            WHERE rb.FHrVaciado BETWEEN :d AND :h
              AND r.FHrVACI IS NOT NULL
            GROUP BY rb.Colada, rb.Horno
        ) sub
        GROUP BY bucket
    """, {"d": d_ini, "h": d_fin, "ref": ref})

    ORDER  = ["h08", "h16", "h24", "h32", "h48", "h72", "h96", "h120", "h144", "h144p",
              "en_proceso", "cuarentena_sv", "cuarentena_rc", "atipico"]
    LABELS = {
        "h08":       "≤ 8 h",
        "h16":       "8 – 16 h",
        "h24":       "16 – 24 h",
        "h32":       "24 – 32 h",
        "h48":       "32 – 48 h",
        "h72":       "48 – 72 h",
        "h96":       "72 – 96 h",
        "h120":      "96 – 120 h",
        "h144":      "120 – 144 h",
        "h144p":     "144 h – 30 d",
        "en_proceso":    "En proceso (< 144 h)",
        "cuarentena_sv": "Cuarentena · sin veredicto (> 144 h)",
        "cuarentena_rc": "Cuarentena · ya rechazada, sin limpiar (> 144 h)",
        "atipico":       "Atípico (> 30 días)",
    }
    idx   = {r["bucket"]: r for r in rows}
    total = sum(int(r["coladas"]) for r in rows)

    distribucion = []
    for k in ORDER:
        r = idx.get(k, {})
        n = int(r.get("coladas") or 0)
        distribucion.append({
            "bucket":          k,
            "label":           LABELS[k],
            "n":               n,
            "pct":             round(n / total * 100, 1) if total else 0,
            "ciclo_prom_h":    float(r.get("ciclo_prom_h") or 0),
            "piezas_pendientes": int(r.get("piezas_pendientes") or 0),
        })

    cerradas  = sum(d["n"] for d in distribucion
                    if d["bucket"] in ("h08","h16","h24","h32","h48","h72","h96","h120","h144","h144p"))
    en_meta   = sum(d["n"] for d in distribucion
                    if d["bucket"] in ("h08","h16","h24"))
    cuarentena_sv_n  = idx.get("cuarentena_sv", {}).get("coladas") or 0
    cuarentena_sv_pz = idx.get("cuarentena_sv", {}).get("piezas_pendientes") or 0
    cuarentena_rc_n  = idx.get("cuarentena_rc", {}).get("coladas") or 0
    cuarentena_rc_pz = idx.get("cuarentena_rc", {}).get("piezas_pendientes") or 0

    return {
        "anio":            anio,
        "referencia":      ref,
        "total_coladas":   total,
        "cerradas":        cerradas,
        "en_meta_24h":     en_meta,
        "pct_en_meta":     round(en_meta / cerradas * 100, 1) if cerradas else 0,
        "cuarentena":         int(cuarentena_sv_n + cuarentena_rc_n),
        "cuarentena_piezas":  int(cuarentena_sv_pz + cuarentena_rc_pz),
        "cuarentena_sv":      int(cuarentena_sv_n),
        "cuarentena_sv_piezas": int(cuarentena_sv_pz),
        "cuarentena_rc":      int(cuarentena_rc_n),
        "cuarentena_rc_piezas": int(cuarentena_rc_pz),
        "distribucion":    distribucion,
    }


@app.get("/v2/ml/riesgo-parte")
def v2_ml_riesgo_parte(
    no_parte:   str            = Query(...),
    temp_ok:    Optional[float]= Query(default=None),
    pc5_cumple: Optional[float]= Query(default=None),
    mes:        Optional[int]  = Query(default=None),
    horno:      Optional[str]  = Query(default=None),
):
    """
    Score ML de riesgo de rechazo para un numero de parte.
    Devuelve prob_rechazo (0-1) y metadata de la parte desde el lookup.
    Features de proceso (temp_ok, pc5_cumple, mes, horno) son opcionales;
    sin ellos usa sentinel y el score se basa principalmente en historial de parte y peso.
    """
    prob = ml_score(no_parte, temp_ok, pc5_cumple, mes, horno)
    parte_info = (_PARTE_LOOKUP or {}).get(no_parte, {})
    return {
        "no_parte":       no_parte,
        "prob_rechazo":   prob,
        "rate_prior_2024": parte_info.get("rate_prior"),
        "peso_kgs":        parte_info.get("peso_kgs"),
        "sin_historial":   parte_info.get("sin_hist", 1),
        "modelo_cargado":  _ML_MODEL is not None,
    }


@app.get("/v2/ml/riesgo-colada")
def v2_ml_riesgo_colada(
    u_colada: int,
    horno:    int,
    desde:    str = Query(default=None),
    hasta:    str = Query(default=None),
):
    """
    Score ML promedio para una colada completa.
    Agrega el score por pieza (no_parte) ponderado por n piezas de ese tipo en la colada.
    """
    d, h = rango(desde, hasta)
    tickets = run("""
        SELECT rt.No_Parte AS no_parte, COUNT(*) AS n,
               ROUND(AVG(rb.bRechazo)*100,1) AS rate_real,
               MAX(v.bCumplimientoTemperaturaOk) AS temp_ok
        FROM cscmega_01rechazosbyidticket rb
        JOIN cscmega_01resultadoidticket rt ON rt.idTicket = rb.idTicket
        LEFT JOIN alfamega_06_vaciado v ON v.idTicket = rb.idTicket
        WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
          AND rb.u_Fecha BETWEEN :d AND :h
          AND rt.No_Parte IS NOT NULL AND rt.No_Parte != ''
        GROUP BY rt.No_Parte ORDER BY n DESC
    """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    if not tickets:
        return {"u_colada": u_colada, "horno": horno, "prob_promedio": None, "partes": []}

    mes_actual = datetime.now().month
    partes_scored = []
    total_n = sum(int(t["n"]) for t in tickets)

    for t in tickets:
        temp = None if t["temp_ok"] is None else float(t["temp_ok"])
        prob = ml_score(t["no_parte"], temp_ok=temp, mes=mes_actual, horno=str(horno))
        partes_scored.append({
            "no_parte":     t["no_parte"],
            "n":            int(t["n"]),
            "rate_real":    float(t["rate_real"] or 0),
            "prob_rechazo": prob,
            "rate_prior":   (_PARTE_LOOKUP or {}).get(t["no_parte"], {}).get("rate_prior"),
        })

    if any(p["prob_rechazo"] is not None for p in partes_scored):
        prob_pond = sum(
            p["prob_rechazo"] * p["n"] for p in partes_scored if p["prob_rechazo"] is not None
        ) / total_n
    else:
        prob_pond = None

    return {
        "u_colada":     u_colada,
        "horno":        horno,
        "prob_promedio": round(prob_pond, 4) if prob_pond is not None else None,
        "total_piezas": total_n,
        "partes":       partes_scored,
    }


@app.get("/v2/ejecutivo/partes-scatter")
def v2_partes_scatter(anio: int = Query(default=2025), desde: str = Query(default=None), hasta: str = Query(default=None)):
    """
    Scatter de rechazo por NoParte para el año indicado, o para una ventana acotada dentro de
    ese año (desde/hasta, YYYY-MM-DD) -- mismo patrón que /v2/pedidos/lista, para que Ejecutivo
    pueda pedir esta gráfica por trimestre/mes en vez de solo año completo (JC, 2026-09-29).
    Retorna: no_parte, n (piezas), rechazos, rate (%), tons, tons_rech.

    El piso HAVING n>=100 está calibrado para un año completo -- con una ventana más corta se
    escala proporcional a los días pedidos (piso 15) para que "Mes" no salga vacío casi siempre.

    MIGRACIÓN (2026-09-23): unificado sobre betamega_03_coladasproceso para todos
    los años -- antes dos ramas (cscmega_01rechazosbyidticket+cscmega_01resultadoidticket
    para 2025+, alfamega_01_rechazosbyidticket para <2025), ambas familias congeladas
    desde dic-2025. betamega_03 ya trae No_Parte+bRechazo en la misma fila, no hace
    falta join contra una segunda tabla de tickets.
    """
    from datetime import date

    if desde and hasta:
        d_ini = desde + " 00:00:00"
        d_fin = hasta + " 23:59:59"
        dias_ventana = (date.fromisoformat(hasta) - date.fromisoformat(desde)).days + 1
    else:
        d_ini = f"{anio}-01-01 00:00:00"
        d_fin = f"{anio}-12-31 23:59:59"
        dias_ventana = 365
    piso_n = max(15, round(100 * dias_ventana / 365))

    rows = run(f"""
        SELECT rb.No_Parte AS no_parte,
               SUM(rb.pz)                                              AS n,
               SUM(rb.bRechazo)                                      AS rechazos,
               ROUND((SUM(rb.bRechazo)/SUM(rb.pz))*100, 2)                        AS rate,
               ROUND(SUM(rb.pz * COALESCE(m.PesoKgs,0))/1000.0, 2)          AS tons,
               ROUND(SUM(CASE WHEN rb.bRechazo=1 THEN COALESCE(m.PesoKgs,0) ELSE 0 END)/1000.0, 2) AS tons_rech,
               COUNT(DISTINCT MONTH(rb.FHrVaciado))                  AS meses_activa
        FROM {PIEZAS_PROCESO_SQL} rb
        LEFT JOIN (
            SELECT NoParte, MAX(IdModelo) AS IdModelo
            FROM corex_test.modelos WHERE PesoKgs > 0 GROUP BY NoParte
        ) best ON best.NoParte = rb.No_Parte
        LEFT JOIN corex_test.modelos m ON m.IdModelo = best.IdModelo
        WHERE rb.FHrVaciado BETWEEN :d AND :h
          AND rb.No_Parte IS NOT NULL AND rb.No_Parte != ''
        GROUP BY rb.No_Parte
        HAVING n >= {piso_n}
        ORDER BY tons_rech DESC
    """, {"d": d_ini, "h": d_fin})

    return [
        {
            "no_parte":     r["no_parte"],
            "n":            int(r["n"] or 0),
            "rechazos":     int(r["rechazos"] or 0),
            "rate":         float(r["rate"] or 0),
            "tons":         float(r["tons"] or 0),
            "tons_rech":    float(r["tons_rech"] or 0),
            "meses_activa": int(r["meses_activa"] or 0),
        }
        for r in rows
    ]


@app.get("/v2/gestion/riesgo-partes")
def v2_riesgo_partes(anio: int = None, mes: int = None, ventana: int = 12):
    """
    Catalogo de probabilidad de rechazo por numero de parte.
    ventana: meses a analizar (6, 12, 18 o 24). Default 12.
    Si se pasan anio+mes: ventana de meses previos al mes objetivo (prior al mes a simular).
    Sin params: ventana hacia atras desde el ultimo dato disponible.
    """
    from datetime import date, timedelta
    import calendar

    def _restar_meses(d: date, meses: int) -> date:
        m = d.month - meses
        y = d.year
        while m <= 0:
            m += 12
            y -= 1
        return date(y, m, 1)

    if anio and mes:
        max_date = date(anio, mes, 1) - timedelta(days=1)
        ini_date = _restar_meses(date(anio, mes, 1), ventana)
    else:
        max_row = run("SELECT MAX(DATE(FHrVaciado)) AS mx FROM betamega_03_coladasproceso WHERE c_IdColada > 0", {})
        max_date_str = str(max_row[0]["mx"]) if max_row and max_row[0]["mx"] else "2025-12-31"
        max_date = date.fromisoformat(max_date_str)
        ini_date = _restar_meses(max_date, ventana)
    d_ini = ini_date.isoformat() + " 00:00:00"
    d_fin = max_date.isoformat()  + " 23:59:59"

    agg = historial_rechazo_partes(d_ini, d_fin)

    # Score ML + métricas por parte
    lookup = _PARTE_LOOKUP or {}
    resultado = []
    for no_parte, d in agg.items():
        n, rec = d["n"], d["rechazos"]
        if n < 50:          # partes con muy poco volumen no son representativas
            continue
        rate_periodo = round(rec / n * 100, 1) if n else 0
        prob = ml_score(no_parte, rate_prior_override=rec/n if n else None)
        parte_info = lookup.get(no_parte, {})
        rech_esp = round(prob * n, 0) if prob is not None else None
        resultado.append({
            "no_parte":        no_parte,
            "n_periodo":       n,
            "rechazos_periodo": rec,
            "rate_periodo":    rate_periodo,
            "prob_ml":         prob,
            "rechazos_esp":    int(rech_esp) if rech_esp is not None else None,
            "rate_prior":      round(float(parte_info.get("rate_prior", 0)) * 100, 1) if parte_info else None,
            "peso_kgs":        parte_info.get("peso_kgs"),
            "sin_historial":   parte_info.get("sin_hist", 1),
        })

    # ── Shrinkage Bayesiano ──────────────────────────────────────────────────
    # Tasa global ponderada por volumen (prior empírico)
    total_n   = sum(r["n_periodo"]        for r in resultado)
    total_rec = sum(r["rechazos_periodo"] for r in resultado)
    global_rate = total_rec / total_n if total_n else 0.15

    K = 75
    for r in resultado:
        r["rate_shrunk"], r["shrink_w"] = tasa_shrunk(r["n_periodo"], r["rechazos_periodo"], global_rate, K)
    # ────────────────────────────────────────────────────────────────────────

    resultado.sort(key=lambda x: x["rechazos_esp"] or 0, reverse=True)
    return {
        "ventana_meses": ventana,
        "global_rate":   round(global_rate * 100, 1),
        "shrink_k":      K,
        "ventana":       {"desde": d_ini[:10], "hasta": d_fin[:10]},
        "partes":        resultado,
    }


def _rechazo_por_parte(d: str, h: str, excluir_meses: tuple = ()) -> list:
    """Piezas y rechazos por No_Parte en [d, h] desde betamega_01_rechazosbyidticket
    (2023 -> hoy, una sola tabla). Reemplaza las dos ramas viejas de las simulaciones:
    cscmega_01rechazosbyidticket+resultadoidticket (2025+) y alfamega_01 (<2025),
    ambas borradas por IT en 2026-10. `excluir_meses` ('YYYY-MM') saca meses sin rechazo
    confiable (ver core.meses_rechazo_no_confiables) -- sus ceros diluirían la tasa."""
    params = {"d": d, "h": h}
    filtro = ""
    if excluir_meses:
        params.update({f"m{i}": m for i, m in enumerate(excluir_meses)})
        filtro = "AND DATE_FORMAT(FHrVaciado, '%Y-%m') NOT IN (" +                  ",".join(f":m{i}" for i in range(len(excluir_meses))) + ")"
    return run(f"""
        SELECT No_Parte AS no_parte, SUM(pz) AS n, SUM(bRechazo) AS rec
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE FHrVaciado BETWEEN :d AND :h
          AND No_Parte IS NOT NULL AND No_Parte != ''
          {filtro}
        GROUP BY No_Parte
    """, params)


@app.get("/v2/gestion/simulacion-programa")
def v2_simulacion_programa(anio: int = 2025, mes: int = 3, ventana: int = 12):
    """
    Simulacion de prediccion de rechazo para un mes dado.
    - 'Programa': produccion real del mes objetivo (n piezas por parte).
    - 'Prediccion': tasa historica `ventana` meses previos al mes × n piezas (sin leakage).
    - 'Real': rechazos que ocurrieron en el mes objetivo.
    - prob_ml: senal de tendencia ML (ordinal, no absolutamente calibrada).
    """
    from datetime import date, timedelta
    import calendar

    ventana = max(6, min(ventana, 24))  # clamp 6–24

    last_day = calendar.monthrange(anio, mes)[1]
    d_ini = f"{anio}-{mes:02d}-01 00:00:00"
    d_fin = f"{anio}-{mes:02d}-{last_day:02d} 23:59:59"

    # Ventana historica: `ventana` meses antes del inicio del mes objetivo
    h_mes  = (mes - 1 - ventana) % 12 + 1
    h_anio = anio + (mes - 1 - ventana) // 12
    t_hist_ini = date(h_anio, h_mes, 1)
    t_hist_fin = date(anio, mes, 1) - timedelta(days=1)
    h_ini = t_hist_ini.isoformat() + " 00:00:00"
    h_fin = t_hist_fin.isoformat() + " 23:59:59"

    # --- Produccion real + tasa historica previa (betamega_01, sin leakage) ---
    rows_mes = [{"no_parte": r["no_parte"], "n": r["n"], "rechazos_real": r["rec"]}
             for r in _rechazo_por_parte(d_ini, d_fin)]
    real_no_confiable = meses_rechazo_no_confiables(d_ini, d_fin)
    hist_excluidos = meses_rechazo_no_confiables(h_ini, h_fin)
    hist_agg: dict = {r["no_parte"]: {"n": int(r["n"] or 0), "rec": int(r["rec"] or 0)}
                      for r in _rechazo_por_parte(h_ini, h_fin, tuple(hist_excluidos))}

    GLOBAL_RATE = 0.1509  # fallback si la parte no tiene historial previo

    # Tasa global empírica del historial para shrinkage
    total_hist_n   = sum(v["n"]   for v in hist_agg.values())
    total_hist_rec = sum(v["rec"] for v in hist_agg.values())
    global_rate_hist = total_hist_rec / total_hist_n if total_hist_n else GLOBAL_RATE
    K = 75  # mismo K que en riesgo-partes

    partes = []
    total_n = 0
    total_pred = 0.0
    total_real = 0

    for r in rows_mes:
        n = int(r["n"] or 0)
        real = int(r["rechazos_real"] or 0)
        if n < 5:
            continue
        h = hist_agg.get(r["no_parte"], {})
        hn = h.get("n", 0)
        rate_hist = h["rec"] / hn if hn >= 10 else GLOBAL_RATE
        # Shrinkage Bayesiano sobre la tasa histórica
        w = hn / (hn + K) if hn > 0 else 0
        rate_shrunk = w * rate_hist + (1 - w) * global_rate_hist
        pred = round(rate_shrunk * n, 1)

        partes.append({
            "no_parte":      r["no_parte"],
            "n_piezas":      n,
            "rate_hist":     round(rate_hist * 100, 1),
            "rate_shrunk":   round(rate_shrunk * 100, 1),
            "rechazos_pred": pred,
            "rechazos_real": real,
            "rate_real":     round(real / n * 100, 1) if n else 0,
            "delta":         round(pred - real, 1),
            "hist_n":        hn,
            "shrink_w":      round(w, 2),
        })
        total_n    += n
        total_pred += pred
        total_real += real

    partes.sort(key=lambda x: x["rechazos_pred"], reverse=True)

    rate_pred_total = round(total_pred / total_n * 100, 1) if total_n else 0
    rate_real_total = round(total_real / total_n * 100, 1) if total_n else 0

    return {
        "periodo": {"anio": anio, "mes": mes, "desde": d_ini[:10], "hasta": d_fin[:10],
                    "hist_desde": h_ini[:10], "hist_hasta": h_fin[:10]},
        "ventana": ventana,
        # Meses del período simulado sin rechazo confiable: el "real" sale en 0 falso,
        # el frontend no debe mostrarlo como tasa real ni calcular precisión con él.
        "real_confiable": not real_no_confiable,
        "meses_real_no_confiable": real_no_confiable,
        "meses_hist_excluidos": hist_excluidos,
        "resumen": {
            "total_piezas":  total_n,
            "rechazos_pred": round(total_pred, 0),
            "rechazos_real": total_real,
            "rate_pred":     rate_pred_total,
            "rate_real":     rate_real_total,
            "delta_pct":     round(rate_pred_total - rate_real_total, 1),
            "n_partes":      len(partes),
        },
        "partes": partes,
    }


@app.get("/v2/gestion/simulacion-trimestre")
def v2_simulacion_trimestre(anio: int = 2025, trimestre: int = 1, ventana: int = 12):
    """
    Simulacion trimestral: agrega los 3 meses del trimestre como una sola unidad.
    - trimestre: 1=Ene-Mar, 2=Abr-Jun, 3=Jul-Sep, 4=Oct-Dic
    - ventana: meses de historial previos al trimestre (6/12/18/24)
    """
    from datetime import date, timedelta
    import calendar

    trimestre = max(1, min(trimestre, 4))
    ventana   = max(6, min(ventana, 24))

    mes_ini = (trimestre - 1) * 3 + 1   # 1, 4, 7, 10
    mes_fin = mes_ini + 2                # 3, 6, 9, 12
    last_day = calendar.monthrange(anio, mes_fin)[1]

    d_ini = f"{anio}-{mes_ini:02d}-01 00:00:00"
    d_fin = f"{anio}-{mes_fin:02d}-{last_day:02d} 23:59:59"

    # Ventana historica: `ventana` meses antes del inicio del trimestre
    h_mes  = (mes_ini - 1 - ventana) % 12 + 1
    h_anio = anio + (mes_ini - 1 - ventana) // 12
    t_hist_ini = date(h_anio, h_mes, 1)
    t_hist_fin = date(anio, mes_ini, 1) - timedelta(days=1)

    h_ini = t_hist_ini.isoformat() + " 00:00:00"
    h_fin = t_hist_fin.isoformat() + " 23:59:59"

    # --- Produccion real + tasa historica previa (betamega_01, sin leakage) ---
    rows_tri = [{"no_parte": r["no_parte"], "n": r["n"], "rechazos_real": r["rec"]}
             for r in _rechazo_por_parte(d_ini, d_fin)]
    real_no_confiable = meses_rechazo_no_confiables(d_ini, d_fin)
    hist_excluidos = meses_rechazo_no_confiables(h_ini, h_fin)
    hist_agg: dict = {r["no_parte"]: {"n": int(r["n"] or 0), "rec": int(r["rec"] or 0)}
                      for r in _rechazo_por_parte(h_ini, h_fin, tuple(hist_excluidos))}

    GLOBAL_RATE      = 0.1509
    total_hist_n     = sum(v["n"]   for v in hist_agg.values())
    total_hist_rec   = sum(v["rec"] for v in hist_agg.values())
    global_rate_hist = total_hist_rec / total_hist_n if total_hist_n else GLOBAL_RATE
    K = 75

    partes = []
    total_n = 0; total_pred = 0.0; total_real = 0

    for r in rows_tri:
        n    = int(r["n"] or 0)
        real = int(r["rechazos_real"] or 0)
        if n < 5:
            continue
        h        = hist_agg.get(r["no_parte"], {})
        hn       = h.get("n", 0)
        rate_hist = h["rec"] / hn if hn >= 10 else GLOBAL_RATE
        w         = hn / (hn + K) if hn > 0 else 0
        rate_shrunk = w * rate_hist + (1 - w) * global_rate_hist
        pred = round(rate_shrunk * n, 1)

        partes.append({
            "no_parte":      r["no_parte"],
            "n_piezas":      n,
            "rate_hist":     round(rate_hist * 100, 1),
            "rate_shrunk":   round(rate_shrunk * 100, 1),
            "rechazos_pred": pred,
            "rechazos_real": real,
            "rate_real":     round(real / n * 100, 1) if n else 0,
            "delta":         round(pred - real, 1),
            "hist_n":        hn,
            "shrink_w":      round(w, 2),
        })
        total_n    += n
        total_pred += pred
        total_real += real

    partes.sort(key=lambda x: x["rechazos_pred"], reverse=True)

    rate_pred_total = round(total_pred / total_n * 100, 1) if total_n else 0
    rate_real_total = round(total_real / total_n * 100, 1) if total_n else 0
    NOMBRES_Q = {1: "Q1 · Ene–Mar", 2: "Q2 · Abr–Jun", 3: "Q3 · Jul–Sep", 4: "Q4 · Oct–Dic"}

    return {
        "periodo": {"anio": anio, "trimestre": trimestre,
                    "label": NOMBRES_Q[trimestre],
                    "desde": d_ini[:10], "hasta": d_fin[:10],
                    "hist_desde": h_ini[:10], "hist_hasta": h_fin[:10]},
        "ventana": ventana,
        # Meses del período simulado sin rechazo confiable: el "real" sale en 0 falso,
        # el frontend no debe mostrarlo como tasa real ni calcular precisión con él.
        "real_confiable": not real_no_confiable,
        "meses_real_no_confiable": real_no_confiable,
        "meses_hist_excluidos": hist_excluidos,
        "resumen": {
            "total_piezas":  total_n,
            "rechazos_pred": round(total_pred, 0),
            "rechazos_real": total_real,
            "rate_pred":     rate_pred_total,
            "rate_real":     rate_real_total,
            "delta_pct":     round(rate_pred_total - rate_real_total, 1),
            "n_partes":      len(partes),
        },
        "partes": partes,
    }


@app.get("/v2/gestion/pronostico-programa")
def v2_pronostico_programa(anio: int = 2025):
    """
    Pronóstico de rechazos por familia de defecto en el horizonte mensual.
    Cruza el programa de producción real de cada mes del año con las tasas
    de gamamega_01_riesgodefectoparte (sábana 2025), devolviendo rechazos
    esperados por familia + Pareto por parte, para cada mes del año.
    Una sola llamada = 2 queries DB (gamamega + producción anual).
    """
    import calendar

    MESES_NOM = ['','Ene','Feb','Mar','Abr','May','Jun','Jul','Ago','Sep','Oct','Nov','Dic']

    # 1. Cargar tasas de gamamega (1,379 filas — estática)
    gama_rows = run(f"""
        SELECT No_Parte, nomDefecto,
               COALESCE(PrcRchz2025, 0.0)               AS prc25,
               COALESCE(FlagCriticidadDefectoParte, 0)   AS flag_crit,
               COALESCE(FlagTendInterAnual, 0)           AS flag_tend,
               {FAMILIA_SQL}                             AS familia
        FROM gamamega_01_riesgodefectoparte
        WHERE COALESCE(PrcRchz2025, 0) > 0
    """)
    gama_by_parte: dict = {}
    for g in gama_rows:
        p = g["No_Parte"]
        gama_by_parte.setdefault(p, []).append(g)

    # 2. Producción real + rechazos reales, agrupados mes × parte (betamega_01, 2023 -> hoy;
    #    antes cscmega_01 para 2025+ y alfamega_01 para <2025, ambas borradas por IT 2026-10)
    prod_rows = run(f"""
        SELECT MONTH(FHrVaciado) AS mes,
               No_Parte          AS no_parte,
               SUM(pz)          AS n_piezas,
               SUM(bRechazo)     AS real_rec
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE FHrVaciado BETWEEN :d AND :h
          AND No_Parte IS NOT NULL AND No_Parte != ''
        GROUP BY MONTH(FHrVaciado), No_Parte
        HAVING SUM(pz) >= 5
    """, {"d": f"{anio}-01-01 00:00:00", "h": f"{anio}-12-31 23:59:59"})

    no_conf = set(meses_rechazo_no_confiables(f"{anio}-01-01 00:00:00", f"{anio}-12-31 23:59:59"))

    # 3. Cruce gamamega × producción en Python, por mes
    mes_data: dict = {}
    for r in prod_rows:
        m = int(r["mes"])
        p = r["no_parte"]
        n = int(r["n_piezas"] or 0)
        real = int(r["real_rec"] or 0)

        if m not in mes_data:
            mes_data[m] = {"familias": {}, "partes": {}, "real_rec": 0, "total_piezas": 0}
        mes_data[m]["real_rec"]     += real
        mes_data[m]["total_piezas"] += n

        for g in gama_by_parte.get(p, []):
            esp = float(g["prc25"]) * n
            fam = g["familia"]
            mes_data[m]["familias"][fam] = mes_data[m]["familias"].get(fam, 0) + esp

            pd = mes_data[m]["partes"]
            if p not in pd:
                pd[p] = {"n": n, "total_esp": 0.0, "familias": {}, "defectos": []}
            pd[p]["total_esp"] += esp
            pd[p]["familias"][fam] = pd[p]["familias"].get(fam, 0) + esp
            pd[p]["defectos"].append({
                "defecto":   str(g["nomDefecto"]),
                "familia":   fam,
                "esp":       round(esp, 1),
                "prc25":     float(g["prc25"]),
                "flag_crit": int(g["flag_crit"]),
                "flag_tend": int(g["flag_tend"]),
            })

    # 4. Construir salida mes a mes
    fam_anual: dict  = {}
    total_esp_anual  = 0.0
    total_real_anual = 0

    meses_out = []
    for m in range(1, 13):
        md = mes_data.get(m)
        if not md:
            meses_out.append({"mes": m, "lbl": MESES_NOM[m],
                               "total_piezas": 0, "total_esp": 0, "real_rec": 0,
                               "familias": {}, "partes": [], "top_combos": []})
            continue

        total_esp_mes = sum(md["familias"].values())
        total_esp_anual  += total_esp_mes
        if f"{anio}-{m:02d}" not in no_conf:
            total_real_anual += md["real_rec"]
        for fam, esp in md["familias"].items():
            fam_anual[fam] = fam_anual.get(fam, 0) + esp

        # Pareto de partes del mes
        cum = 0.0
        partes_sorted = sorted(md["partes"].items(), key=lambda x: -x[1]["total_esp"])
        partes_out = []
        for p, pd in partes_sorted:
            cum += pd["total_esp"]
            top_def = sorted(pd["defectos"], key=lambda x: -x["esp"])
            partes_out.append({
                "no_parte":   p,
                "n_piezas":   pd["n"],
                "total_esp":  round(pd["total_esp"], 1),
                "tasa_esp":   round(pd["total_esp"] / pd["n"] * 100, 1) if pd["n"] else 0,
                "top_defecto": top_def[0]["defecto"] if top_def else "",
                "flag_crit":  any(x["flag_crit"] for x in pd["defectos"]),
                "flag_tend":  any(x["flag_tend"] for x in pd["defectos"]),
                "cum_pct":    round(cum / total_esp_mes * 100, 1) if total_esp_mes else 0,
                "familias":   {k: round(v, 1) for k, v in pd["familias"].items()},
            })

        # Top combos parte × defecto del mes
        combos = []
        for p, pd in md["partes"].items():
            for d in sorted(pd["defectos"], key=lambda x: -x["esp"])[:3]:
                combos.append({"no_parte": p, "n_piezas": pd["n"], **d})
        combos.sort(key=lambda x: -x["esp"])

        meses_out.append({
            "mes":          m,
            "lbl":          MESES_NOM[m],
            "total_piezas": md["total_piezas"],
            "total_esp":    round(total_esp_mes, 1),
            "real_rec":     md["real_rec"],
            "real_confiable": f"{anio}-{m:02d}" not in no_conf,
            "familias":     {k: round(v, 1) for k, v in md["familias"].items()},
            "partes":       partes_out[:20],
            "top_combos":   combos[:15],
        })

    # KPIs anuales
    top_mes = max((m for m in range(1, 13) if m in mes_data),
                  key=lambda m: sum(mes_data[m]["familias"].values()),
                  default=None)

    return {
        "anio": anio,
        "meses": meses_out,
        "kpis": {
            "total_esp":     round(total_esp_anual, 0),
            "total_real":    total_real_anual,
            "meses_real_no_confiable": sorted(no_conf),
            "top_mes":       top_mes,
            "top_mes_lbl":   MESES_NOM[top_mes] if top_mes else "—",
            "top_familia":   max(fam_anual, key=fam_anual.get) if fam_anual else "",
            "familias_anual": {k: round(v, 1) for k, v in
                               sorted(fam_anual.items(), key=lambda x: -x[1])},
        },
    }


@app.get("/v2/gestion/timeline")
def v2_gestion_timeline(
    referencia: str = Query(default="2025-12-18T16:00"),
    horas: int = Query(default=8),
):
    """
    Timeline para el Gantt de gestión — queries simples, respuesta rápida.
    Tiempos en minutos desde medianoche de la fecha de referencia.
    """
    ref_dt = datetime.fromisoformat(referencia)
    desde_dt = ref_dt - timedelta(hours=horas)
    d = desde_dt.strftime("%Y-%m-%d %H:%M:%S")
    h = ref_dt.strftime("%Y-%m-%d %H:%M:%S")
    midnight = ref_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    def to_min(iso):
        if not iso: return None
        try:
            dt = iso if isinstance(iso, datetime) else datetime.fromisoformat(str(iso))
            return round((dt - midnight).total_seconds() / 60)
        except Exception:
            return None

    # 1. Coladas básicas — query simple y rápida
    coladas_raw = run("""
        SELECT c_IdColada AS id, MAX(u_Horno) AS horno,
               MIN(c_FechaInicial) AS ini_dt, MAX(c_FechaFinal) AS fin_dt,
               MAX(c_TiempoFundicion) AS min_fusion, MAX(c_Status) AS status
        FROM cscmega_03coladacargametalica
        WHERE c_FechaInicial BETWEEN :d AND :h AND c_IdColada > 0
        GROUP BY c_IdColada
        ORDER BY ini_dt
        LIMIT 60
    """, {"d": d, "h": h})

    if not coladas_raw:
        return {"anchor": to_min(ref_dt), "coladas": []}

    ids = [int(c["id"]) for c in coladas_raw]
    id_list = ",".join(str(i) for i in ids)

    # 2. Mapear c_IdColada → u_Colada (necesario para los índices siguientes)
    colada_num_raw = run(f"""
        SELECT c_IdColada, u_Colada
        FROM cscmega_03coladacargametalica
        WHERE c_IdColada IN ({id_list})
    """, {})
    cnum_idx = {c["c_IdColada"]: c["u_Colada"] for c in colada_num_raw}
    u_coladas = list(set(v for v in cnum_idx.values() if v))
    u_list = ",".join(str(u) for u in u_coladas) if u_coladas else "0"

    # 3. Vaciado reconstituido de cscmega_08ruta vía rechazos (query directa)
    vac_raw = run(f"""
        SELECT t.u_Colada, MIN(r.FhrVACI) AS lib_dt
        FROM cscmega_01rechazosbyidticket t
        JOIN cscmega_08ruta r ON r.u_idTicket = t.idTicket
        WHERE t.u_Fecha BETWEEN :d AND :h
          AND r.FhrVACI IS NOT NULL
        GROUP BY t.u_Colada
    """, {"d": d, "h": h})
    vac_idx = {v["u_Colada"]: v["lib_dt"] for v in vac_raw}

    # 4. Temperatura de vaciado (filtrada por u_Colada de la ventana)
    temp_raw = run(f"""
        SELECT u_Colada,
               ROUND(AVG(vt_TemperaturaVaciado)) AS temp
        FROM cscmega_06modelosvaciado
        WHERE u_Colada IN ({u_list})
          AND vt_TemperaturaVaciado BETWEEN 1100 AND 1600
        GROUP BY u_Colada
    """, {})
    temp_idx = {t["u_Colada"]: int(t["temp"]) for t in temp_raw if t["temp"]}

    # 5. Clase ITACA para determinar nodular
    clase_raw = run(f"""
        SELECT u_Colada, MAX(cls_ClaseITACA) AS clase
        FROM cscmega_04clase
        WHERE u_Colada IN ({u_list})
        GROUP BY u_Colada
    """, {})
    clase_idx = {c["u_Colada"]: (c["clase"] or "") for c in clase_raw}

    anchor = to_min(ref_dt)
    coladas = []
    for c in coladas_raw:
        cid = int(c["id"])
        u_col = cnum_idx.get(cid)
        ini = to_min(c["ini_dt"])
        fin = to_min(c["fin_dt"])
        lib_dt = vac_idx.get(u_col)
        lib = to_min(lib_dt) if lib_dt else fin
        clase = clase_idx.get(u_col, "—")[:12]
        nod = any(k in str(clase).upper() for k in
                  ["GGG","NODULAR","NL","65-45","80-55","100-70","60-40"])
        temp = temp_idx.get(u_col)
        coladas.append({
            "id":    cid,
            "horno": int(c["horno"]),
            "clase": clase,
            "nod":   nod,
            "carga": (ini - 20) if ini else ini,
            "ini":   ini,
            "fin":   fin,
            "lib":   lib or fin,
            "temp":  temp,
        })

    return {"anchor": anchor, "coladas": coladas}


@app.get("/v2/gestion/colada/{id_colada}/abanico")
def v2_abanico(id_colada: int):
    """Piezas individuales de la colada para el abanico (molde pills)."""
    tickets = run("""
        SELECT t.idTicket, t.bRechazo, t.nomDefecto,
               ROW_NUMBER() OVER (ORDER BY t.u_FechaHr) AS seq
        FROM cscmega_01resultadoidticket t
        JOIN cscmega_02pksquimicos pks ON pks.idTicket = t.idTicket
        WHERE pks.c_IdColada = :id
        ORDER BY t.u_FechaHr
        LIMIT 100
    """, {"id": id_colada})

    moldes = {}
    for t in tickets:
        k = str(int(t["seq"]))
        moldes[k] = [{"ok": not t["bRechazo"],
                      "def": t["nomDefecto"] or ""}]

    np = len(tickets)
    nr = sum(1 for t in tickets if t["bRechazo"])
    return {"np": np, "nr": nr, "moldes": moldes}


@app.get("/v2/gestion/perfil-parte")
def v2_perfil_parte(no_parte: str = Query(default=None)):
    """
    Perfil de rechazo por defecto para simulación prospectiva (tab Simulador).
    Sin no_parte: lista de 279 partes disponibles para el selector.
    Con no_parte: todos los defectos de esa parte — tasas 2023/2025,
                  z-score de criticidad, z-score de tendencia y flags.
    """
    if not no_parte:
        rows = run(
            "SELECT DISTINCT No_Parte FROM gamamega_01_riesgodefectoparte ORDER BY No_Parte",
            {}
        )
        return {"partes": [r["No_Parte"] for r in rows if r["No_Parte"]]}

    rows = run("""
        SELECT
            nomDefecto,
            COALESCE(nPzas2023, 0)                   AS n23,
            COALESCE(nRchz2023, 0)                   AS rchz23,
            COALESCE(PrcRchz2023, 0.0)               AS prc23,
            COALESCE(nPzas2025, 0)                   AS n25,
            COALESCE(nRchz2025, 0)                   AS rchz25,
            COALESCE(PrcRchz2025, 0.0)               AS prc25,
            COALESCE(zDefectoParte, 0.0)             AS z,
            COALESCE(FlagCriticidadDefectoParte, 0)  AS flag_crit,
            COALESCE(zInterAnual, 0.0)               AS z_tend,
            COALESCE(FlagTendInterAnual, 0)          AS flag_tend,
            COALESCE(BestPractice, '')               AS best
        FROM gamamega_01_riesgodefectoparte
        WHERE No_Parte = :np
        ORDER BY nRchz2025 DESC, nRchz2023 DESC
    """, {"np": no_parte})

    defectos = []
    for r in rows:
        defectos.append({
            "defecto":   str(r["nomDefecto"] or ""),
            "n23":       int(r["n23"] or 0),
            "rchz23":    int(r["rchz23"] or 0),
            "prc23":     round(float(r["prc23"] or 0) * 100, 2),
            "n25":       int(r["n25"] or 0),
            "rchz25":    int(r["rchz25"] or 0),
            "prc25":     round(float(r["prc25"] or 0) * 100, 2),
            "z":         round(float(r["z"] or 0), 2),
            "flag_crit": int(r["flag_crit"] or 0),
            "z_tend":    round(float(r["z_tend"] or 0), 2),
            "flag_tend": int(r["flag_tend"] or 0),
            "best":      str(r["best"] or ""),
        })

    return {"no_parte": no_parte, "defectos": defectos}


# ══════════════════════════════════════════════════════════════════════════════
# PISO DE PRODUCCIÓN — endpoints
# ══════════════════════════════════════════════════════════════════════════════

PISO_FRONTEND = Path(__file__).parent.parent / "frontend" / "piso.html"

@app.get("/piso", response_class=FileResponse)
def serve_piso():
    return FileResponse(PISO_FRONTEND, media_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})


@app.get("/piso/flujo")
def piso_flujo(
    referencia: str = Query(default="2025-12-19T08:00"),
    horas_atras: int = Query(default=72),
    horas_adelante: int = Query(default=8),
):
    """
    Coladas con ciclo completo de piezas por etapa.
    Ancla en FhrVACI (vaciado real), no en u_Fecha (registro del ticket).
    Lookback de 72h cubre el ciclo completo (~50h promedio).
    """
    ref_dt = datetime.fromisoformat(referencia)
    desde_dt = ref_dt - timedelta(hours=horas_atras)
    hasta_dt = ref_dt + timedelta(hours=horas_adelante)
    d = desde_dt.strftime("%Y-%m-%d %H:%M:%S")
    h = hasta_dt.strftime("%Y-%m-%d %H:%M:%S")
    midnight = ref_dt.replace(hour=0, minute=0, second=0, microsecond=0)

    def to_min(iso):
        if not iso: return None
        try:
            dt = iso if isinstance(iso, datetime) else datetime.fromisoformat(str(iso))
            return round((dt - midnight).total_seconds() / 60)
        except Exception: return None

    rows = run("""
        SELECT
            t.u_Colada, t.u_Horno,
            COUNT(DISTINCT t.idTicket)  AS piezas,
            SUM(t.bRechazo)             AS rechazos,
            SUM(r.bMOLD)  AS n_mold,
            SUM(r.bVACI)  AS n_vaci,
            SUM(r.bDESM)  AS n_desm,
            SUM(r.bLIMP)  AS n_limp,
            MIN(r.FhrVACI)  AS vaci_ini,
            MAX(r.FhrVACI)  AS vaci_fin,
            MIN(r.FHrDESM)  AS desm_ini,
            MAX(r.FHrDESM)  AS desm_fin,
            MIN(r.FHrLIMP)  AS limp_ini,
            MAX(r.FHrLIMP)  AS limp_fin
        FROM cscmega_01rechazosbyidticket t
        JOIN cscmega_08ruta r ON r.u_idTicket = t.idTicket
        WHERE r.FhrVACI BETWEEN :d AND :h
          AND r.FhrVACI IS NOT NULL
        GROUP BY t.u_Colada, t.u_Horno
        ORDER BY vaci_ini
    """, {"d": d, "h": h})

    anchor = to_min(ref_dt)
    coladas = []
    for c in rows:
        piezas = int(c["piezas"] or 0)
        n_limp = int(c["n_limp"] or 0)
        n_desm = int(c["n_desm"] or 0)
        n_vaci = int(c["n_vaci"] or 0)
        rechazos = int(c["rechazos"] or 0)
        # Etapa actual del lote (basada en la pieza más retrasada)
        if n_limp >= piezas:
            etapa = "Terminado"
        elif n_limp > 0:
            etapa = "En limpieza"
        elif n_desm > 0:
            etapa = "En desmoldeo"
        elif n_vaci > 0:
            etapa = "En vaciado"
        else:
            etapa = "Sin datos"

        coladas.append({
            "u_colada":   int(c["u_Colada"]),
            "horno":      int(c["u_Horno"]),
            "piezas":     piezas,
            "rechazos":   rechazos,
            "pct_rechazo": round(rechazos / piezas * 100, 1) if piezas else 0,
            "n_mold":  int(c["n_mold"] or 0),
            "n_vaci":  n_vaci,
            "n_desm":  n_desm,
            "n_limp":  n_limp,
            "etapa":   etapa,
            "vaci_ini": to_min(c["vaci_ini"]),
            "vaci_fin": to_min(c["vaci_fin"]),
            "desm_ini": to_min(c["desm_ini"]),
            "desm_fin": to_min(c["desm_fin"]),
            "limp_ini": to_min(c["limp_ini"]),
            "limp_fin": to_min(c["limp_fin"]),
        })

    # KPIs globales
    total   = sum(c["piezas"] for c in coladas)
    term    = sum(c["piezas"] for c in coladas if c["etapa"] == "Terminado")
    en_proc = total - term
    rechazos_t = sum(c["rechazos"] for c in coladas)

    return {
        "anchor": anchor,
        "referencia": referencia,
        "horas_atras": horas_atras,
        "horas_adelante": horas_adelante,
        "kpis": {
            "total_piezas": total,
            "terminadas": term,
            "en_proceso": en_proc,
            "rechazos": rechazos_t,
            "pct_rechazo": round(rechazos_t / total * 100, 1) if total else 0,
            "coladas": len(coladas),
        },
        "coladas": coladas,
    }


@app.get("/piso/colada/{u_colada}/{horno}/gates")
def piso_gates_colada(u_colada: int, horno: int,
                      desde: str = Query(default=None),
                      hasta: str = Query(default=None)):
    """Gates de control de proceso para una colada: fusión, hold, temperatura, calidad."""
    d, h = rango(desde, hasta)

    # G1 + G2: tiempos de fusión y hold post-fusión
    proc = run("""
        SELECT
            c_TiempoFundicion                                        AS fusion_min,
            TIMESTAMPDIFF(MINUTE, c_FechaFinal, c_FechaLiberado)    AS hold_min
        FROM cscmega_03coladacargametalica
        WHERE u_Colada = :col AND u_Horno = :horn
          AND u_Fecha BETWEEN :d AND :h
        ORDER BY c_FechaInicial DESC LIMIT 1
    """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    # G3: temperatura de vaciado
    temp = run("""
        SELECT ROUND(AVG(vt_TemperaturaVaciado)) AS temp_avg
        FROM cscmega_06modelosvaciado
        WHERE u_Colada = :col
          AND vt_TemperaturaVaciado BETWEEN 1100 AND 1600
    """, {"col": u_colada})

    # G5: calidad del lote
    cal = run("""
        SELECT COUNT(*) AS piezas, SUM(bRechazo) AS rechazos,
               ROUND(AVG(bRechazo)*100, 1) AS pct_rechazo
        FROM cscmega_01rechazosbyidticket
        WHERE u_Colada = :col AND u_Horno = :horn
          AND u_Fecha BETWEEN :d AND :h
    """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    # Defecto dominante (para protocolo G7)
    def_raw = run("""
        SELECT t.nomDefecto, COUNT(*) AS n
        FROM cscmega_01rechazosbyidticket rb
        JOIN cscmega_01resultadoidticket t ON t.idTicket = rb.idTicket
        WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
          AND rb.bRechazo = 1 AND t.nomDefecto IS NOT NULL
          AND rb.u_Fecha BETWEEN :d AND :h
        GROUP BY t.nomDefecto ORDER BY n DESC LIMIT 1
    """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    # G4-G6: avance por etapa (cscmega_08ruta)
    etapa_raw = run("""
        SELECT COUNT(*) AS total,
               SUM(r.bVACI) AS n_vaci,
               SUM(r.bDESM) AS n_desm,
               SUM(r.bLIMP) AS n_limp
        FROM cscmega_01rechazosbyidticket rb
        JOIN cscmega_08ruta r ON r.u_idTicket = rb.idTicket
        WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
          AND rb.u_Fecha BETWEEN :d AND :h
    """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    p       = proc[0]    if proc    else {}
    t_      = temp[0]    if temp    else {}
    c       = cal[0]     if cal     else {}
    e       = etapa_raw[0] if etapa_raw else {}
    dom_def = def_raw[0]["nomDefecto"] if def_raw else None

    fusion  = float(p.get("fusion_min") or 0)
    hold    = float(p.get("hold_min")   or 0) if p.get("hold_min") is not None else None
    temp_v  = float(t_.get("temp_avg")  or 0) if t_.get("temp_avg") is not None else None
    pct_rec = float(c.get("pct_rechazo") or 0)
    piezas  = int(c.get("piezas") or 0)

    total_e  = int(e.get("total")  or 0)
    n_vaci   = int(e.get("n_vaci") or 0)
    n_desm   = int(e.get("n_desm") or 0)
    n_limp   = int(e.get("n_limp") or 0)

    def pct_etapa(n, total):
        return round(n / total * 100) if total else 0

    def st_etapa(n, total):
        if not total:     return "pendiente"
        if n >= total:    return "ok"
        if n > 0:         return "proceso"
        return "pendiente"

    def st(cond_ok, cond_warn, has_data):
        if not has_data: return "pendiente"
        if cond_ok:      return "ok"
        if cond_warn:    return "alerta"
        return "bloqueante"

    pv = pct_etapa(n_vaci, total_e)
    pd = pct_etapa(n_desm, total_e)
    pl = pct_etapa(n_limp, total_e)

    gates = [
        {
            "id": "G1", "nombre": "Tiempo de fusión",
            "valor": f"{int(fusion)} min" if fusion else "—",
            "meta": "25 – 35 min",
            "estado": st(25 <= fusion <= 35, fusion < 25, bool(fusion)),
            "protocolo": (
                "Fusión corta: riesgo de metal no homogéneo. Extender tiempo o revisar carga."
                if fusion and fusion < 25 else
                "Fusión larga: consumo energético elevado. Revisar composición de carga."
                if fusion and fusion > 35 else None
            ),
        },
        {
            "id": "G2", "nombre": "Hold post-fusión",
            "valor": f"{int(hold)} min" if hold is not None else "—",
            "meta": "≤ 60 min",
            "estado": st(hold is not None and hold <= 60,
                         hold is not None and hold <= 90,
                         hold is not None),
            "protocolo": (
                "Hold prolongado: metal pierde temperatura. Evaluar re-calentamiento o priorizar vaciado."
                if hold is not None and hold > 60 else None
            ),
        },
        {
            "id": "G3", "nombre": "Temperatura de vaciado",
            "valor": f"{int(temp_v)} °C" if temp_v else "—",
            "meta": "1 360 – 1 420 °C",
            "estado": st(temp_v is not None and 1360 <= temp_v <= 1420,
                         temp_v is not None and 1340 <= temp_v < 1360,
                         temp_v is not None),
            "protocolo": (
                "Temp baja: alto riesgo de llenado deficiente y sopladuras. No vaciar sin autorización de fundición."
                if temp_v is not None and temp_v < 1360 else
                "Temp alta: riesgo de rechupe y microestructura deficiente. Esperar ventana de enfriamiento."
                if temp_v is not None and temp_v > 1420 else None
            ),
        },
        {
            "id": "G4", "nombre": "Vaciado",
            "valor": f"{n_vaci}/{total_e} pzas ({pv}%)" if total_e else "—",
            "meta": "100% vaciadas",
            "estado": st_etapa(n_vaci, total_e),
            "protocolo": None,
        },
        {
            "id": "G5", "nombre": "Desmoldeo",
            "valor": f"{n_desm}/{total_e} pzas ({pd}%)" if total_e else "—",
            "meta": "100% desmoldeadas",
            "estado": st_etapa(n_desm, total_e),
            "protocolo": None,
        },
        {
            "id": "G6", "nombre": "Limpieza",
            "valor": f"{n_limp}/{total_e} pzas ({pl}%)" if total_e else "—",
            "meta": "100% terminadas",
            "estado": st_etapa(n_limp, total_e),
            "protocolo": None,
        },
        {
            "id": "G7", "nombre": "Calidad del lote",
            "valor": f"{pct_rec}% rechazo" if piezas else "—",
            "meta": "< 7%",
            "estado": st(pct_rec < 7, pct_rec < 15, bool(piezas)),
            "protocolo": (
                (f"Rechazo grave ({pct_rec}%). Defecto dominante: {dom_def}. "
                 "Detener lote, convocar ingeniería, analizar causa raíz.")
                if pct_rec >= 15 else
                (f"Rechazo fuera de meta ({pct_rec}%). Monitorear tendencia por turno."
                 + (f" Defecto dominante: {dom_def}." if dom_def else ""))
                if pct_rec >= 7 else None
            ),
        },
    ]

    return {"gates": gates, "colada": u_colada, "horno": horno}


@app.get("/piso/colada/{u_colada}/{horno}/diagnostico")
def piso_diagnostico(u_colada: int, horno: int, id_colada: Optional[int] = Query(default=None)):
    """
    4 chips de diagnóstico por colada: fusión/hold, defecto top, distribución, benchmark horno.

    MIGRACIÓN (2026-09-29, auditoría "qué falta migrar a betamega"): con `id_colada` (que
    Flujo del Proceso en /v4 ya manda desde 2026-09-29) los chips 2-4 (defecto/distribución/
    benchmark) y la carga en kg se leen de betamega_03_coladasproceso (viva hasta hoy) en
    vez de cscmega_* (congelada desde 2025-12-29), y quedan indexados por c_IdColada real en
    vez de u_Colada (un consecutivo que se recicla). Sin `id_colada` se mantiene el
    comportamiento viejo por u_colada+horno sobre cscmega_*, para no romper /piso (dashboard
    legado, ver frontend/piso.html) que todavía llama así.

    Chip 1 (fusión/hold): fusión y hold separados solo existían en
    cscmega_03coladacargametalica, que IT borró en oct-2026 (este endpoint daba 500 desde
    entonces). No hay reemplazo vivo que los separe -- MinutosTiempoHorno es fusión+hold ya
    sumados (verificado contra cscmega cuando ambas existían). Con `id_colada` el chip pasa
    a ser "tiempo en horno vs límite" de betamega_00_coladaprocesodemoras (viva, una fila
    por colada, indexada por idColada real) + la causa de demora que captura el horno
    (Clave/Descripcion). Estado: ok si MinutosTiempoHorno <= TiempoLimite (el límite lo
    define Corex por colada, no se inventa aquí), alert si lo excede. Sin `id_colada` (solo
    el /piso legado) se conserva la consulta vieja, que sigue rota igual que el resto de esa
    rama.
    """
    vivo = id_colada is not None

    fusion = hold = kg_carga = None
    horno_info = None
    if vivo:
        dm = run("""
            SELECT MinutosTiempoHorno, TiempoLimite, Demora, Clave, Descripcion
            FROM betamega_00_coladaprocesodemoras
            WHERE idColada = :id LIMIT 1
        """, {"id": id_colada})
        if dm and dm[0]["MinutosTiempoHorno"] is not None:
            d0 = dm[0]
            t_horno = float(d0["MinutosTiempoHorno"])
            limite  = float(d0["TiempoLimite"]) if d0["TiempoLimite"] is not None else None
            demora  = float(d0["Demora"] or 0)
            horno_info = {
                "tiempo_horno_min": t_horno,
                "limite_min":       limite,
                "demora_min":       demora,
                "demora_clave":     d0["Clave"],
                "demora_causa":     (d0["Descripcion"] or "").strip() or None,
                "estado": ("sin_dato" if limite is None else
                           "ok" if t_horno <= limite else "alert"),
            }
    else:
        # Legado (/piso): sobre la tabla borrada, sin cambios.
        proc = run("""
            SELECT c_TiempoFundicion AS fusion_min,
                   TIMESTAMPDIFF(MINUTE, c_FechaFinal, c_FechaLiberado) AS hold_min,
                   c_Kilos AS kg_carga
            FROM cscmega_03coladacargametalica
            WHERE u_Colada = :col AND u_Horno = :horn
            ORDER BY c_FechaInicial DESC LIMIT 1
        """, {"col": u_colada, "horn": horno})
        p = proc[0] if proc else {}
        fusion   = float(p["fusion_min"]) if p.get("fusion_min") else None
        hold     = float(p["hold_min"])   if p.get("hold_min") is not None else None
        kg_carga = float(p["kg_carga"])   if p.get("kg_carga") else None

    fusion_estado = (
        "ok"    if fusion and 25 <= fusion <= 35 else
        "warn"  if fusion and fusion < 25 else
        "alert" if fusion and fusion > 35 else
        "sin_dato"
    )
    hold_estado = (
        "ok"    if hold is not None and hold <= 60 else
        "warn"  if hold is not None and hold <= 90 else
        "alert" if hold is not None and hold > 90 else
        "sin_dato"
    )

    rechazo_confiable = None
    motivo_rechazo = None
    if vivo:
        # 2026-10-26: piezas de la colada desde aleks (completa) + rechazo de betamega_01, en
        # vez de betamega_03 (hueco jul-oct). Defecto/distribución/benchmark solo se calculan
        # con rechazo confiable: mes fuera de meses_rechazo_no_confiables y betamega_01 con
        # ≥ COBERTURA_MIN_PCT de las piezas -- si no, un 0 % se leería como "sin rechazo".
        col = colada_por_id(id_colada) or {}
        kg_carga = float(col["kilos"]) if col.get("kilos") else None
        piezas = piezas_de_coladas([id_colada]).get(id_colada, [])
        con_b01 = [p for p in piezas if p["en_b01"]]
        ref = col.get("fin_fusion") or col.get("inicio_fusion")
        no_conf = meses_no_confiables_cache(ref.strftime("%Y-%m-01 00:00:00"),
                                            ref.strftime("%Y-%m-%d %H:%M:%S")) if ref else set()
        if ref and ref.strftime("%Y-%m") in no_conf:
            motivo_rechazo = f"rechazo no confiable en {ref.strftime('%Y-%m')} (vaciado del mes registrado de forma incompleta)"
        elif not piezas or len(con_b01) / len(piezas) * 100.0 < COBERTURA_MIN_PCT:
            motivo_rechazo = f"rechazo registrado en {len(con_b01)} de {len(piezas)} piezas"
        rechazo_confiable = motivo_rechazo is None

        def_raw, dist_raw = [], []
        bench_rates, bench_kg_raw, current_pct = [], [], None
        total_piezas = len(piezas)
        piezas_rech = sum(p["bRechazo"] for p in con_b01) if rechazo_confiable else 0
        if rechazo_confiable:
            # 2. Defecto dominante (top 3)
            cuenta = {}
            for p in con_b01:
                if p["bRechazo"] and p["nomDefecto"]:
                    cuenta[p["nomDefecto"]] = cuenta.get(p["nomDefecto"], 0) + 1
            def_raw = [{"nomDefecto": k, "n": v} for k, v in
                       sorted(cuenta.items(), key=lambda kv: -kv[1])[:3]]
            # 3. Distribución rechazo por SKU
            por_sku = {}
            for p in con_b01:
                s = por_sku.setdefault(p["no_parte"], {"sku": p["no_parte"], "total": 0, "rechazos": 0})
                s["total"] += 1
                s["rechazos"] += p["bRechazo"]
            dist_raw = sorted((s for s in por_sku.values() if s["total"] >= 2), key=lambda s: -s["rechazos"])
            current_pct = round(piezas_rech / len(con_b01) * 100, 1)
            # 4. Benchmark: últimas 5 coladas del mismo horno liberadas en los 30 días previos
            # (excluye la actual), cada una con rechazo de betamega_01 y la misma cobertura mínima.
            previas = run("""
                SELECT idColada, Kilos FROM betamega_00_coladaprocesodemoras
                WHERE Horno124 = :horn AND idColada != :id
                  AND FechaLiberado BETWEEN :d AND :h
                ORDER BY FechaLiberado DESC LIMIT 15
            """, {"horn": col.get("horno") or horno, "id": id_colada,
                  "d": ref - timedelta(days=30), "h": ref})
            pz_prev = piezas_de_coladas([r["idColada"] for r in previas])
            for r in previas:
                ps = [p for p in pz_prev.get(r["idColada"], []) if p["en_b01"]]
                n_all = len(pz_prev.get(r["idColada"], []))
                if not n_all or len(ps) / n_all * 100.0 < COBERTURA_MIN_PCT:
                    continue
                rech_p = sum(p["bRechazo"] for p in ps)
                bench_rates.append(round(rech_p / len(ps) * 100, 1))
                if r["Kilos"]:
                    bench_kg_raw.append({"total_p": len(ps), "rech_p": rech_p})
                if len(bench_rates) == 5:
                    break
        total_def = sum(d["n"] for d in def_raw) or 1
        defectos = [{"nombre": d["nomDefecto"], "n": int(d["n"]),
                     "pct": round(d["n"] / total_def * 100, 1)} for d in def_raw]
        total_rech_dist = sum(int(d["rechazos"] or 0) for d in dist_raw) or 1
        top_sku = dist_raw[0] if dist_raw else {}
        top_pct = round(int(top_sku.get("rechazos") or 0) / total_rech_dist * 100, 1) if dist_raw else 0
        concentrado = top_pct >= 70 and len(dist_raw) > 1
        bench_avg = round(sum(bench_rates) / len(bench_rates), 1) if bench_rates else None
        delta = round(current_pct - bench_avg, 1) if current_pct is not None and bench_avg is not None else None

        # 5. Métricas en kg  (peso_pieza = kg_carga / total_piezas)
        piezas_ok      = total_piezas - piezas_rech
        peso_pieza_est = round(kg_carga / total_piezas, 2) if kg_carga and total_piezas > 0 else None
        kg_ok_est      = round(piezas_ok   * peso_pieza_est, 1) if peso_pieza_est and rechazo_confiable else None
        kg_rech_est    = round(piezas_rech * peso_pieza_est, 1) if peso_pieza_est and rechazo_confiable else None
        pct_rech_kg    = round(kg_rech_est / kg_carga * 100, 1) if kg_rech_est is not None and kg_carga else None
    else:
        # 2. Defecto dominante (top 3)
        def_raw = run("""
            SELECT t.nomDefecto, COUNT(*) AS n
            FROM cscmega_01rechazosbyidticket rb
            JOIN cscmega_01resultadoidticket t ON t.idTicket = rb.idTicket
            WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
              AND rb.bRechazo = 1 AND t.nomDefecto IS NOT NULL
            GROUP BY t.nomDefecto ORDER BY n DESC LIMIT 3
        """, {"col": u_colada, "horn": horno})
        total_def = sum(d["n"] for d in def_raw) or 1
        defectos = [{"nombre": d["nomDefecto"],
                     "n": int(d["n"]),
                     "pct": round(d["n"] / total_def * 100, 1)} for d in def_raw]

        # 3. Distribución rechazo por SKU
        dist_raw = run("""
            SELECT t.No_Parte AS sku,
                   COUNT(*) AS total,
                   SUM(rb.bRechazo) AS rechazos
            FROM cscmega_01rechazosbyidticket rb
            JOIN cscmega_01resultadoidticket t ON t.idTicket = rb.idTicket
            WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
            GROUP BY t.No_Parte HAVING total >= 2
            ORDER BY rechazos DESC
        """, {"col": u_colada, "horn": horno})
        total_rech_dist = sum(int(d["rechazos"] or 0) for d in dist_raw) or 1
        top_sku = dist_raw[0] if dist_raw else {}
        top_pct  = round(int(top_sku.get("rechazos") or 0) / total_rech_dist * 100, 1) if dist_raw else 0
        concentrado = top_pct >= 70 and len(dist_raw) > 1

        # 4. Benchmark: últimas 5 coladas del mismo horno (excluye la actual)
        bench_raw = run("""
            SELECT ROUND(AVG(bRechazo)*100, 1) AS pct
            FROM cscmega_01rechazosbyidticket
            WHERE u_Horno = :horn AND u_Colada != :col
              AND u_Fecha >= (
                SELECT DATE_SUB(MAX(u_Fecha), INTERVAL 30 DAY)
                FROM cscmega_01rechazosbyidticket WHERE u_Horno = :horn
              )
            GROUP BY u_Colada
            ORDER BY MAX(u_Fecha) DESC LIMIT 5
        """, {"col": u_colada, "horn": horno})
        bench_rates = [float(r["pct"]) for r in bench_raw if r["pct"] is not None]
        bench_avg   = round(sum(bench_rates) / len(bench_rates), 1) if bench_rates else None

        current_pct_raw = run("""
            SELECT ROUND(AVG(bRechazo)*100, 1) AS pct
            FROM cscmega_01rechazosbyidticket
            WHERE u_Colada = :col AND u_Horno = :horn
        """, {"col": u_colada, "horn": horno})
        current_pct = float(current_pct_raw[0]["pct"]) if current_pct_raw and current_pct_raw[0]["pct"] is not None else None
        delta = round(current_pct - bench_avg, 1) if current_pct is not None and bench_avg is not None else None

        # 5. Métricas en kg  (peso_pieza = c_Kilos / total_piezas)
        totales_raw = run("""
            SELECT COUNT(*) AS total, SUM(bRechazo) AS rech
            FROM cscmega_01rechazosbyidticket
            WHERE u_Colada = :col AND u_Horno = :horn
        """, {"col": u_colada, "horn": horno})
        tot = totales_raw[0] if totales_raw else {}
        total_piezas = int(tot.get("total") or 0)
        piezas_rech  = int(tot.get("rech")  or 0)
        piezas_ok    = total_piezas - piezas_rech

        peso_pieza_est = round(kg_carga / total_piezas, 2) if kg_carga and total_piezas > 0 else None
        kg_ok_est      = round(piezas_ok   * peso_pieza_est, 1) if peso_pieza_est else None
        kg_rech_est    = round(piezas_rech * peso_pieza_est, 1) if peso_pieza_est else None
        pct_rech_kg    = round(kg_rech_est / kg_carga * 100, 1) if kg_rech_est and kg_carga else None

        # delta kg vs benchmark (últimas 5 coladas del mismo horno por kg%)
        bench_kg_raw = run("""
            SELECT cc.u_Colada,
                   cc.c_Kilos,
                   COUNT(rb.idTicket)  AS total_p,
                   SUM(rb.bRechazo)    AS rech_p
            FROM cscmega_03coladacargametalica cc
            JOIN cscmega_01rechazosbyidticket rb
                 ON rb.u_Colada = cc.u_Colada AND rb.u_Horno = cc.u_Horno
            WHERE cc.u_Horno = :horn AND cc.u_Colada != :col
              AND cc.c_Kilos > 0 AND cc.c_FechaInicial >= (
                  SELECT DATE_SUB(MAX(c_FechaInicial), INTERVAL 30 DAY)
                  FROM cscmega_03coladacargametalica WHERE u_Horno = :horn
              )
            GROUP BY cc.u_Colada, cc.c_Kilos
            ORDER BY MAX(rb.u_Fecha) DESC LIMIT 5
        """, {"col": u_colada, "horn": horno})

    bench_kg_rates = [
        round(float(r["rech_p"]) / float(r["total_p"]) * 100, 1)
        for r in bench_kg_raw if r["total_p"] and float(r["total_p"]) > 0
    ]
    bench_avg_kg  = round(sum(bench_kg_rates) / len(bench_kg_rates), 1) if bench_kg_rates else None
    delta_kg      = round(pct_rech_kg - bench_avg_kg, 1) if pct_rech_kg is not None and bench_avg_kg is not None else None

    # Per-SKU kg estimado
    skus_kg = []
    if peso_pieza_est:
        for sk in dist_raw:
            sk_total = int(sk.get("total") or 0)
            sk_rech  = int(sk.get("rechazos") or 0)
            sk_ok    = sk_total - sk_rech
            skus_kg.append({
                "sku":       sk.get("sku"),
                "kg_total":  round(sk_total * peso_pieza_est, 1),
                "kg_ok":     round(sk_ok    * peso_pieza_est, 1),
                "kg_rech":   round(sk_rech  * peso_pieza_est, 1),
                "pct_kg":    round(sk_rech / sk_total * 100, 1) if sk_total else 0,
            })

    return {
        "fusion": {
            "fusion_min": fusion,
            "hold_min": hold,
            "fusion_estado": fusion_estado,
            "hold_estado": hold_estado,
        },
        "horno": horno_info,
        "defecto": {
            "top": defectos[0] if defectos else None,
            "lista": defectos,
            "total_rechazos": total_def if def_raw else 0,
        },
        "distribucion": {
            "concentrado": concentrado,
            "sku_top": top_sku.get("sku"),
            "pct_sku_top": top_pct,
            "n_skus_con_rechazo": len([d for d in dist_raw if int(d.get("rechazos") or 0) > 0]),
        },
        "benchmark": {
            "pct_actual": current_pct,
            "pct_bench": bench_avg,
            "delta": delta,
            "n_coladas": len(bench_rates),
            "pct_actual_kg": pct_rech_kg,
            "pct_bench_kg": bench_avg_kg,
            "delta_kg": delta_kg,
        },
        "kg_metrics": {
            "kg_carga": kg_carga,
            "peso_pieza_est": peso_pieza_est,
            "total_piezas": total_piezas,
            "piezas_ok": piezas_ok,
            "piezas_rech": piezas_rech,
            "kg_ok_est": kg_ok_est,
            "kg_rech_est": kg_rech_est,
            "pct_rech_kg": pct_rech_kg,
            "skus_kg": skus_kg,
        },
        "rechazo_confiable": rechazo_confiable,
        "motivo_rechazo": motivo_rechazo,
    }


@app.get("/piso/colada/{u_colada}/{horno}/piezas")
def piso_piezas_colada(u_colada: int, horno: int,
                       id_colada: Optional[int] = Query(default=None),
                       desde: str = Query(default=None),
                       hasta: str = Query(default=None)):
    """
    Piezas individuales de una colada con su etapa actual y SKU.

    MIGRACIÓN (2026-09-29): con `id_colada` (que Flujo del Proceso en /v4 ya manda desde
    2026-09-29) se lee de betamega_03_coladasproceso+betamega_08_ticketrutacritica (vivas
    hasta hoy) en vez de cscmega_* (congelada desde 2025-12-29). Sin `id_colada` se
    mantiene el comportamiento viejo por u_colada+horno sobre cscmega_*, para no romper
    /piso (dashboard legado, ver frontend/piso.html) que todavía llama así.
    """
    d, h = rango(desde, hasta)
    rechazo_confiable = ruta_confiable = None

    if id_colada is not None:
        # 2026-10-26: piezas de aleks (completa) en vez de betamega_03 JOIN betamega_08 (hueco
        # jul-oct: la colada salía con 1-2 piezas o vacía). La colada ya define sus piezas, la
        # ventana desde/hasta no se usa en esta rama. rechazo_confiable/ruta_confiable dicen al
        # frontend si mostrar rechazos y terminadas o "—" (misma regla que PC-6 / PC-7).
        col = colada_por_id(id_colada) or {}
        piezas = piezas_de_coladas([id_colada]).get(id_colada, [])
        n = len(piezas)
        ref = col.get("fin_fusion") or col.get("inicio_fusion")
        no_conf = meses_no_confiables_cache(ref.strftime("%Y-%m-01 00:00:00"),
                                            ref.strftime("%Y-%m-%d %H:%M:%S")) if ref else set()
        n_b01 = sum(1 for p in piezas if p["en_b01"])
        n_b08 = sum(1 for p in piezas if p["en_b08"])
        rechazo_confiable = bool(n and ref and ref.strftime("%Y-%m") not in no_conf
                                 and n_b01 / n * 100.0 >= COBERTURA_MIN_PCT)
        ruta_confiable = bool(n and n_b08 / n * 100.0 >= COBERTURA_MIN_PCT)
        rows = []
        for p in sorted(piezas, key=lambda p: p["ts_vaciado"] or datetime.max):
            etapa = ("Sin registro de ruta" if not p["en_b08"] else
                     "Terminada" if p["bLIMP"] else "En limpieza" if p["bDESM"] else
                     "En desmoldeo" if p["bVACI"] else "En vaciado" if p["bMOLD"] else "Sin inicio")
            rows.append({
                "idTicket": p["idTicket"], "sku": p["no_parte"],
                "bRechazo": p["bRechazo"], "defecto": p["nomDefecto"],
                "bMOLD": p["bMOLD"], "bVACI": p["bVACI"], "bDESM": p["bDESM"], "bLIMP": p["bLIMP"],
                "ts_vaci": p["ts_vaciado"], "ts_limp": p["FHrLIMP"], "etapa": etapa,
            })
    else:
        rows = run("""
            SELECT
                t.idTicket,
                t.No_Parte          AS sku,
                t.bRechazo,
                t.nomDefecto        AS defecto,
                r.bMOLD, r.bVACI, r.bDESM, r.bLIMP,
                r.FhrVACI           AS ts_vaci,
                r.FHrLIMP           AS ts_limp,
                CASE
                  WHEN r.bLIMP = 1  THEN 'Terminada'
                  WHEN r.bDESM = 1  THEN 'En limpieza'
                  WHEN r.bVACI = 1  THEN 'En desmoldeo'
                  WHEN r.bMOLD = 1  THEN 'En vaciado'
                  ELSE 'Sin inicio'
                END                 AS etapa
            FROM cscmega_01resultadoidticket t
            JOIN cscmega_08ruta r ON r.u_idTicket = t.idTicket
            JOIN cscmega_01rechazosbyidticket rb ON rb.idTicket = t.idTicket
            WHERE rb.u_Colada = :col AND rb.u_Horno = :horn
              AND r.FhrVACI BETWEEN :d AND :h
              AND r.FhrVACI IS NOT NULL
            ORDER BY r.FhrVACI
            LIMIT 200
        """, {"col": u_colada, "horn": horno, "d": d, "h": h})

    # Agrupar por SKU
    skus = {}
    for p in rows:
        s = p["sku"] or "—"
        if s not in skus:
            skus[s] = {"sku": s, "total": 0, "ok": 0, "rechazos": 0,
                       "terminadas": 0, "en_proceso": 0}
        skus[s]["total"] += 1
        if p["bRechazo"]:
            skus[s]["rechazos"] += 1
        else:
            skus[s]["ok"] += 1
        if p["etapa"] == "Terminada":
            skus[s]["terminadas"] += 1
        else:
            skus[s]["en_proceso"] += 1

    return {
        "u_colada": u_colada,
        "horno": horno,
        "total_piezas": len(rows),
        "skus": sorted(skus.values(), key=lambda x: -x["total"]),
        "piezas": rows,
        "rechazo_confiable": rechazo_confiable,
        "ruta_confiable": ruta_confiable,
    }


# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD EJECUTIVO — endpoints
# ══════════════════════════════════════════════════════════════════════════════

EJECUTIVO_FRONTEND = Path(__file__).parent.parent / "frontend" / "ejecutivo.html"

@app.get("/ejecutivo", response_class=FileResponse)
def serve_ejecutivo():
    return FileResponse(
        EJECUTIVO_FRONTEND,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
    )


@app.get("/ejecutivo/kpis-periodo")
def ejecutivo_kpis_periodo(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """KPIs del período y del período anterior para calcular delta."""
    d, h = rango(desde, hasta)
    # Calcular período anterior de igual duración
    from datetime import datetime as dt2
    d_dt = dt2.strptime(d[:10], "%Y-%m-%d")
    h_dt = dt2.strptime(h[:10], "%Y-%m-%d")
    dur = h_dt - d_dt
    d_ant = (d_dt - dur).strftime("%Y-%m-%d") + " 00:00:00"
    h_ant = (d_dt).strftime("%Y-%m-%d") + " 23:59:59"

    actual = run("""
        SELECT
            COUNT(*)                            AS piezas_total,
            SUM(bRechazo)                       AS rechazos,
            ROUND(AVG(bRechazo)*100, 2)         AS pct_rechazo,
            COUNT(DISTINCT u_Colada)            AS coladas,
            COUNT(DISTINCT u_Horno)             AS hornos,
            COUNT(DISTINCT DATE(u_Fecha))       AS dias_produccion,
            MIN(u_Fecha)                        AS primer_registro,
            MAX(u_Fecha)                        AS ultimo_registro
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
    """, {"d": d, "h": h})

    anterior = run("""
        SELECT
            COUNT(*)                    AS piezas_total,
            SUM(bRechazo)               AS rechazos,
            ROUND(AVG(bRechazo)*100,2)  AS pct_rechazo,
            COUNT(DISTINCT u_Colada)    AS coladas
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
    """, {"d": d_ant, "h": h_ant})

    return {
        "actual": actual[0] if actual else {},
        "anterior": anterior[0] if anterior else {},
        "periodo": {"desde": d[:10], "hasta": h[:10]},
        "periodo_ant": {"desde": d_ant[:10], "hasta": h_ant[:10]},
    }


@app.get("/ejecutivo/tendencia-semanal")
def ejecutivo_tendencia_semanal(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """Rechazo y producción agrupados por semana ISO."""
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            YEARWEEK(u_Fecha, 3)            AS semana_iso,
            MIN(DATE(u_Fecha))              AS semana_inicio,
            COUNT(*)                        AS piezas,
            SUM(bRechazo)                   AS rechazos,
            ROUND(AVG(bRechazo)*100, 2)     AS pct_rechazo,
            COUNT(DISTINCT u_Colada)        AS coladas
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
        GROUP BY semana_iso
        ORDER BY semana_iso
    """, {"d": d, "h": h})


@app.get("/ejecutivo/tendencia-mensual")
def ejecutivo_tendencia_mensual(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """Rechazo y producción agrupados por mes."""
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            DATE_FORMAT(u_Fecha,'%Y-%m')    AS mes,
            COUNT(*)                        AS piezas,
            SUM(bRechazo)                   AS rechazos,
            ROUND(AVG(bRechazo)*100, 2)     AS pct_rechazo,
            COUNT(DISTINCT u_Colada)        AS coladas,
            COUNT(DISTINCT u_Horno)         AS hornos
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
        GROUP BY mes
        ORDER BY mes
    """, {"d": d, "h": h})


@app.get("/ejecutivo/top-defectos")
def ejecutivo_top_defectos(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """Top defectos del período con tendencia."""
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            nomDefecto                      AS defecto,
            COUNT(*)                        AS ocurrencias,
            ROUND(COUNT(*) * 100.0 /
                SUM(COUNT(*)) OVER(), 1)    AS pct_del_total,
            COUNT(DISTINCT u_Colada)        AS coladas_afectadas
        FROM cscmega_01resultadoidticket
        WHERE bRechazo = 1
          AND u_FechaHr BETWEEN :d AND :h
          AND nomDefecto IS NOT NULL
        GROUP BY nomDefecto
        ORDER BY ocurrencias DESC
        LIMIT 10
    """, {"d": d, "h": h})


@app.get("/ejecutivo/por-horno")
def ejecutivo_por_horno(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """KPIs agrupados por horno."""
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            u_Horno                         AS horno,
            COUNT(*)                        AS piezas,
            SUM(bRechazo)                   AS rechazos,
            ROUND(AVG(bRechazo)*100, 2)     AS pct_rechazo,
            COUNT(DISTINCT u_Colada)        AS coladas
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
        GROUP BY u_Horno
        ORDER BY pct_rechazo DESC
    """, {"d": d, "h": h})


@app.get("/ejecutivo/win-the-week")
def ejecutivo_win_the_week(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """Últimas 8 semanas para la tabla Win the Week."""
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            YEARWEEK(u_Fecha, 3)                AS semana_iso,
            MIN(DATE(u_Fecha))                  AS lunes,
            MAX(DATE(u_Fecha))                  AS domingo,
            COUNT(*)                            AS piezas,
            SUM(bRechazo)                       AS rechazos,
            ROUND(AVG(bRechazo)*100, 2)         AS pct_rechazo,
            COUNT(DISTINCT u_Colada)            AS coladas,
            COUNT(DISTINCT DATE(u_Fecha))       AS dias_activos
        FROM cscmega_01rechazosbyidticket
        WHERE u_Fecha BETWEEN :d AND :h
        GROUP BY semana_iso
        ORDER BY semana_iso DESC
        LIMIT 8
    """, {"d": d, "h": h})


# ══════════════════════════════════════════════════════════════════════════════
# DASHBOARD DE GESTIÓN — endpoints
# ══════════════════════════════════════════════════════════════════════════════

GESTION_FRONTEND = Path(__file__).parent.parent / "frontend" / "gestion.html"

@app.get("/gestion", response_class=FileResponse)
def serve_gestion():
    return FileResponse(
        GESTION_FRONTEND,
        media_type="text/html",
        headers={"Cache-Control": "no-cache, no-store, must-revalidate"}
    )


@app.get("/gestion/coladas")
def gestion_coladas(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    """
    Coladas en la ventana temporal con su ciclo de vida completo.
    Usa c_IdColada como llave única (u_Colada se repite entre hornos).
    El rango de vaciado se reconstituye de cscmega_08ruta.FhrVACI.
    """
    d, h = rango(desde, hasta)
    return run("""
        SELECT
            c.c_IdColada            AS id_colada,
            c.u_Colada              AS num_colada,
            c.u_Horno               AS horno,
            c.c_Status              AS status,
            c.c_FechaInicial        AS inicio_fusion,
            c.c_FechaFinal          AS fin_fusion,
            c.c_Kilos               AS kilos,
            c.c_TiempoFundicion     AS min_fusion,
            MIN(rt.FhrVACI)         AS inicio_vaciado,
            MAX(rt.FhrVACI)         AS fin_vaciado,
            MIN(rt.FHrMOLD)         AS inicio_moldeo,
            MAX(rt.FHrLIMP)         AS fin_limpieza,
            COUNT(DISTINCT pks.idTicket)          AS total_piezas,
            SUM(r.bRechazo)                       AS rechazos,
            ROUND(AVG(r.bRechazo)*100, 1)         AS pct_rechazo,
            ROUND(MAX(q.aB_C) + MAX(q.aB_Si)/3.0
                  + MAX(q.aB_P)/3.0, 3)           AS ce_pct,
            MAX(q.aB_C)                           AS c_pct,
            MAX(q.aB_Si)                          AS si_pct,
            MAX(q.aB_Mg)                          AS mg_pct
        FROM cscmega_03coladacargametalica c
        LEFT JOIN cscmega_02pksquimicos pks
               ON pks.c_IdColada = c.c_IdColada
        LEFT JOIN cscmega_01rechazosbyidticket r
               ON r.idTicket = pks.idTicket
        LEFT JOIN cscmega_08ruta rt
               ON rt.u_idTicket = pks.idTicket
        LEFT JOIN cscmega_05cquimicosbase q
               ON q.u_Colada = c.u_Colada AND q.aB_C > 0
        WHERE c.c_FechaInicial BETWEEN :d AND :h
          AND c.c_IdColada > 0
        GROUP BY c.c_IdColada, c.u_Colada, c.u_Horno, c.c_Status,
                 c.c_FechaInicial, c.c_FechaFinal, c.c_Kilos, c.c_TiempoFundicion
        ORDER BY c.c_FechaInicial DESC
        LIMIT 80
    """, {"d": d, "h": h})


@app.get("/gestion/colada/{id_colada}/skus")
def gestion_skus(id_colada: int):
    """SKUs (no_parte) producidos en una colada con su rechazo."""
    rows = run("""
        SELECT
            t.No_Parte              AS no_parte,
            COUNT(*)                AS piezas,
            SUM(t.bRechazo)         AS rechazos,
            ROUND(AVG(t.bRechazo)*100, 1) AS pct_rechazo,
            MAX(t.nomDefecto)       AS defecto_top
        FROM cscmega_02pksquimicos pks
        JOIN cscmega_01resultadoidticket t ON t.idTicket = pks.idTicket
        WHERE pks.c_IdColada = :id
        GROUP BY t.No_Parte
        ORDER BY piezas DESC
        LIMIT 30
    """, {"id": id_colada})
    return rows


@app.get("/gestion/colada/{id_colada}/flujo")
def gestion_flujo(id_colada: int):
    """Conteo de piezas por etapa del proceso para una colada."""
    rows = run("""
        SELECT
            COUNT(DISTINCT rt.u_idTicket)   AS total_con_ruta,
            SUM(rt.bMOLD)                   AS paso_moldeo,
            SUM(rt.bVACI)                   AS paso_vaciado,
            SUM(rt.bLIMP)                   AS paso_limpieza,
            SUM(rt.bDESM)                   AS paso_desmoldeo,
            SUM(rt.bCELD)                   AS paso_celdas,
            MIN(rt.FHrMOLD)                 AS inicio_moldeo,
            MAX(rt.FHrMOLD)                 AS fin_moldeo,
            MIN(rt.FhrVACI)                 AS inicio_vaciado,
            MAX(rt.FhrVACI)                 AS fin_vaciado,
            MIN(rt.FHrLIMP)                 AS inicio_limpieza,
            MAX(rt.FHrLIMP)                 AS fin_limpieza
        FROM cscmega_02pksquimicos pks
        JOIN cscmega_08ruta rt ON rt.u_idTicket = pks.idTicket
        WHERE pks.c_IdColada = :id
    """, {"id": id_colada})
    return rows[0] if rows else {}


@app.get("/flujo/turno")
def flujo_turno(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
):
    d, h = rango(desde, hasta)
    return run("""
        SELECT r.u_idTicket AS idTicket, r.u_NoParte,
               r.u_FechaVaciado AS fecha_vaciado,
               r.FHrMOLD, r.FhrVACI, r.FHrLIMP, r.FHrDESM, r.FHrCELD,
               r.bVaciado, t.u_Colada, t.u_Horno, t.bRechazo
        FROM cscmega_08ruta r
        JOIN cscmega_01rechazosbyidticket t ON t.idTicket = r.u_idTicket
        WHERE r.u_FechaVaciado BETWEEN :d AND :h
        ORDER BY r.u_FechaVaciado DESC LIMIT 300
    """, {"d": d, "h": h})


V3_FRONTEND = Path(__file__).parent.parent / "frontend" / "torre_v3.html"
V4_FRONTEND = Path(__file__).parent.parent / "frontend" / "torre_v4.html"

@app.get("/v3", response_class=FileResponse)
def serve_v3():
    return FileResponse(V3_FRONTEND, media_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})

@app.get("/v4", response_class=FileResponse)
def serve_v4():
    return FileResponse(V4_FRONTEND, media_type="text/html",
                        headers={"Cache-Control": "no-cache, no-store, must-revalidate"})
@app.get("/v3/gestion/coladas")
def v3_gestion_coladas(
    referencia: Optional[str] = Query(default=None),
    horas: int = Query(default=48),
):
    """
    Lista de coladas en la ventana con los 7 carriles pre-evaluados.
    Los 7 se evalúan en vivo: PC-1 desde 2026-10-13 (betamega_00_cargasmetalicas),
    PC-3 desde 2026-10-25 (itaca_acqresults ligado por hora, ver core.itaca_por_coladas).

    Sin `referencia` cae a "ahora" (2026-09-23: antes caía a un string fijo
    "2025-12-19T08:00" -- inofensivo mientras _evaluar_coladas_ventana() leía de
    cscmega_* congelada, pero desde que se migró a betamega_* (viva) un default
    fijo escondería datos nuevos a cualquier caller que no mande el parámetro).
    """
    if referencia is None:
        referencia = datetime.now().strftime("%Y-%m-%dT%H:%M")
    resultado = _evaluar_coladas_ventana(referencia, horas)
    return {"referencia": referencia, "horas": horas, "coladas": resultado}


@app.get("/v3/gestion/colada/{id_colada}/carriles")
def v3_carriles_colada(id_colada: int):
    """
    Evalúa los 7 carriles del contrato de visibilidad para una colada.

    2026-10-26: misma evaluación que la lista (core.evaluar_pcs_colada) sobre las fuentes
    completas (aleks + vaciado directo + demoras, química ligada por el Note del SpectroMAX);
    antes leía betamega_03, que desde jul-2026 solo tiene ~1 % de las piezas y daba 404 o
    colores calculados con una o dos piezas. Aquí solo se arma el detalle de cada carril.
    Historia de cada fuente y de las reglas de color: ver core.py ("COLADAS DESDE FUENTES
    COMPLETAS", PC-1, PC-2, PC-3).
    """
    col = colada_por_id(id_colada)
    if not col:
        raise HTTPException(404, f"Colada {id_colada} no encontrada")
    datos = datos_pcs_coladas([col])
    ref = col["fin_fusion"] or col["inicio_fusion"] or datetime.now()
    no_conf = meses_no_confiables_cache(ref.strftime("%Y-%m-01 00:00:00"), ref.strftime("%Y-%m-%d %H:%M:%S"))
    e = evaluar_pcs_colada(col, datos, no_conf)
    rs, q, q_elem, tr = e["resumen"], e["quim"], e["quim_elem"], e["temp"]

    carriles_out = []
    for c in CARRILES:
        ev = e["evs"][c.id_pc]
        if c.id_pc == "PC-1":
            if e["comps_carga"]:
                ev["detalle"] = {
                    **e["carga"],
                    "materiales": e["comps_carga"],
                    "nota": "Tolerancia = 2 × máx(0.5 % de la receta, resolución de báscula 1 kg / 0.01 kg); "
                            "rojo si un material se pasa más del 5 % de su receta (propuesta del 8-nov, "
                            "pendiente de Calidad). Ferroaleaciones: Corex no tiene tolerancia definida (0).",
                }
        elif c.id_pc == "PC-2":
            ev["detalle"] = {
                "disponible": bool(q),
                "motivo": None if q else ev.get("motivo_gris"),
                "clase":          q.get("clase"),
                "clase_note":     q.get("clase_note"),
                "tipo_analisis":  q.get("tipo_analisis"),
                "note":           q.get("note"),
                "fecha_analisis": str(q["AnalysisTime"]) if q.get("AnalysisTime") else None,
                "elementos":      q_elem,
                "valores":        {k: float(q[k]) for k in ("C", "Si", "Mg", "S", "P", "Mn") if q.get(k) is not None},
                "fuera_de_spec":  [k for k, v in q_elem.items() if v == "FAIL"],
                "nota": "Análisis ligado por el Note del SpectroMAX (número de colada + horno); "
                        "spec de corex_test.clases por la clase de las piezas." if q else None,
            }
        elif c.id_pc == "PC-3":
            it = e["itaca"]
            if it:
                ev["detalle"] = {
                    **it,
                    "ts": str(it["ts"]),
                    "nota": "Límites provisionales (≥70 / ≥50): el estándar TBL-OPE-IIP no está en la BD. "
                            "Copa ligada a la colada por hora, no por llave.",
                }
        elif c.id_pc == "PC-4":
            n_t = int(tr.get("n_tickets") or 0)
            ev["detalle"] = {
                "n_tickets":  n_t,
                "n_ok":       int(tr.get("n_ok") or 0),
                "piezas":     rs["piezas"],
                "temp_avg":   int(tr["temp_avg"]) if tr.get("temp_avg") else None,
                "tmin":       float(tr["tmin"]) if tr.get("tmin") else None,
                "tmax":       float(tr["tmax"]) if tr.get("tmax") else None,
                "nota":       "28% de coladas con timestamp único — compliance por flag, no por ts" if n_t else None,
            }
        elif c.id_pc == "PC-5":
            ev["detalle"] = {
                "total_piezas": rs["piezas"],
                "con_dato":     rs["n_desmoldeo"],
                "con_umbral":   rs["con_umbral"],
                "cumple":       rs["cumple_desm"],
                "pct_cumple":   rs["pct_cumple_desm"],
                "avg_h":        rs["avg_h"],
                "min_h":        rs["min_h"],
                "max_h":        rs["max_h"],
            }
        elif c.id_pc == "PC-6":
            combos = rs["combos_defecto"]
            defecto_top, no_parte_top = combos[0][0] if combos else (None, None)
            es_rediseno = (defecto_top, (no_parte_top or "").strip()) in _REDISENO_COMBOS
            protocolos = [] if es_rediseno or ev["estado"] not in ("ROJO", "AMBAR") \
                         else _buscar_protocolos([defecto_top] if defecto_top else [])
            ev["detalle"] = {
                "total_piezas": rs["piezas"],
                "con_dato":     rs["n_rechazo"],
                "rechazos":     rs["rechazos"],
                "defecto_top":  defecto_top,
                "no_parte_top": no_parte_top,
                "es_rediseno":  es_rediseno,
                "protocolos":   protocolos,
            }
        elif c.id_pc == "PC-7":
            fi = col["inicio_fusion"]
            ev["detalle"] = {
                "total_piezas":    rs["piezas"],
                "con_dato":        rs["n_ruta"],
                "terminadas":      rs["terminadas"],
                "kg_vaciados":     float(col["kilos"] or 0),
                "pct_limp":        ev["valor"],
                "dias_transcurridos": round((datetime.now() - fi).total_seconds() / 86400, 1)
                                       if isinstance(fi, datetime) else None,
            }
        carriles_out.append(ev)

    return {
        "id_colada":     id_colada,
        "u_colada":      col["u_colada"],
        "horno":         col["horno"],
        "kilos":         float(col["kilos"] or 0) or e["carga"]["kg_real"],
        "inicio_fusion": str(col["inicio_fusion"] or ""),
        "piezas":        rs["piezas"],
        "carriles":      carriles_out,
    }


# ══════════════════════════════════════════════════════════════════════════════
# ALERTAS Y PROTOCOLOS DE ACCIÓN — Andon/Jidoka
# ══════════════════════════════════════════════════════════════════════════════
# Combos conocidos de track REDISEÑO (calibración FASA 2026-07) — no corregibles
# por ningún protocolo de proceso (son de ingeniería de alimentador/mazarota).
# Se marcan aparte para no sugerir un protocolo de piso inútil.
@app.get("/v3/gestion/alertas")
def v3_gestion_alertas(
    referencia: Optional[str] = Query(default=None),
    horas: int = Query(default=48),
):
    """
    Alertas activas (algún PC en ROJO o ÁMBAR) en la ventana, con protocolo de
    acción sugerido desde el puente Defecto→ElementoControl→Puesto/Proceso
    (gamamega_02_recomendacionescontrol — sustituye a la familia deprecada
    gamamega_01_defectoelementocontrol).

    El defecto dominante solo se resuelve para alertas de PC-6, que es el único
    carril con un nomDefecto asociado; los demás PCs son mediciones de proceso
    (química, temperatura, tiempo) sin un defecto puntual que buscar en el puente.

    Sin `referencia` cae a "ahora" -- mismo motivo que /v3/gestion/coladas (ver ahí).
    """
    if referencia is None:
        referencia = datetime.now().strftime("%Y-%m-%dT%H:%M")
    coladas = _evaluar_coladas_ventana(referencia, horas)

    ESTADOS_ALERTA = ("ROJO", "AMBAR")
    alertas = []
    for col in coladas:
        for pc_id, estado in col["estados"].items():
            if estado in ESTADOS_ALERTA:
                alertas.append({
                    "id_colada":     col["id_colada"],
                    "u_colada":      col["u_colada"],
                    "horno":         col["horno"],
                    "inicio_fusion": col["inicio_fusion"],
                    "id_pc":         pc_id,
                    "estado":        estado,
                    "pct_rechazo":   col.get("pct_rechazo"),
                    "pct_cierre":    col.get("pct_cierre"),
                    "defecto_top":   None,
                    "no_parte_top":  None,
                    "clase":         col.get("clase"),
                    # protocolo provisional (2026-11-08, backend/protocolos.py): qué hacer, quién, en cuánto
                    "accion":        _protocolo_provisional(pc_id, estado, col.get("clase")),
                })

    if not alertas:
        return {"referencia": referencia, "horas": horas,
                "n_alertas": 0, "n_protocolos": 0,
                "alertas": [], "protocolos": [], "rediseno_flags": []}

    # Defecto + parte dominantes por colada, solo para alertas de PC-6. Por IdColada y sobre
    # betamega_01 (2026-10-26): leía cscmega_01 por u_Colada, borrada por IT en oct-2026.
    id_pc6 = sorted({a["id_colada"] for a in alertas if a["id_pc"] == "PC-6"})
    top_idx = {}
    for cid, piezas in piezas_de_coladas(id_pc6).items():
        combos = {}
        for p in piezas:
            if p["bRechazo"] and p["nomDefecto"]:
                k = (p["nomDefecto"], p["no_parte"])
                combos[k] = combos.get(k, 0) + 1
        if combos:
            defecto, no_parte = max(combos, key=combos.get)
            top_idx[cid] = {"defecto": defecto, "no_parte": no_parte}

    rediseno_flags = []
    for a in alertas:
        if a["id_pc"] != "PC-6":
            continue
        top = top_idx.get(a["id_colada"])
        if not top:
            continue
        a["defecto_top"]  = top["defecto"]
        a["no_parte_top"] = top["no_parte"]
        if (top["defecto"], (top["no_parte"] or "").strip()) in _REDISENO_COMBOS:
            rediseno_flags.append({
                "u_colada": a["u_colada"], "defecto": top["defecto"], "no_parte": top["no_parte"],
                "nota": "Track REDISEÑO — no corregible por protocolo de proceso "
                        "(diseño de alimentador/mazarota). Escalar a Ingeniería, no a piso.",
            })

    defectos_unicos = sorted({a["defecto_top"] for a in alertas if a["defecto_top"]})
    protocolos = _buscar_protocolos(defectos_unicos)

    return {
        "referencia":     referencia,
        "horas":          horas,
        "n_alertas":      len(alertas),
        "n_protocolos":   len(protocolos),
        "alertas":        alertas,
        "protocolos":     protocolos,
        "rediseno_flags": rediseno_flags,
    }


# Partes empeorando (2026-11-02): misma idea que gamamega_00_recomendaciones_02_catalogos_parte de
# CSC (últimas corridas vs las anteriores, z de dos proporciones), pero en vivo sobre
# core.RECHAZO_PZAS_SQL: la tabla de CSC es una foto del 29-oct con datos solo hasta ago-2026 y el
# hueco de tickets jul-ago. La ventana reciente termina EMP_LAG_DIAS antes de la referencia porque
# el rechazo se captura con retraso (ago-sep 2026: 66 % en 3 días, 91 % en 7, 96 % en 10).
EMP_LAG_DIAS, EMP_RECIENTE_DIAS, EMP_BASE_DIAS = 10, 28, 365
EMP_MIN_RECIENTE, EMP_MIN_BASE, EMP_Z, EMP_DIF_PP = 20, 50, 2.0, 5.0


@app.get("/v3/gestion/partes-empeorando")
def v3_partes_empeorando(referencia: Optional[str] = Query(default=None)):
    """Partes cuyo rechazo de las últimas EMP_RECIENTE_DIAS (cerradas EMP_LAG_DIAS antes de la
    referencia) está significativamente arriba de su propio año anterior: z >= EMP_Z y al menos
    EMP_DIF_PP puntos más. Meses no confiables (meses_rechazo_no_confiables) salen de la base; si
    caen en la ventana reciente no se evalúa. Con defecto dominante reciente y su protocolo."""
    ref = datetime.fromisoformat(referencia) if referencia else datetime.now()
    r1 = ref - timedelta(days=EMP_LAG_DIAS)
    r0 = r1 - timedelta(days=EMP_RECIENTE_DIAS)
    b0 = r0 - timedelta(days=EMP_BASE_DIAS)
    fmt = lambda d: d.strftime("%Y-%m-%d %H:%M:%S")
    p = {"b0": fmt(b0), "r0": fmt(r0), "r1": fmt(r1)}
    ventana = {"reciente_desde": r0.date().isoformat(), "reciente_hasta": r1.date().isoformat(),
               "base_desde": b0.date().isoformat()}
    malos = set(meses_rechazo_no_confiables(p["b0"], p["r1"]))
    if any(r0.strftime("%Y-%m") <= m <= r1.strftime("%Y-%m") for m in malos):
        return {**ventana, "partes": [], "evaluables": 0,
                "aviso": "La ventana reciente cae en un mes sin rechazo confiable; no se evalúa."}

    # Por ticket primero: la parte nueva de RECHAZO_PZAS_SQL trae pieza y rechazo en filas separadas.
    rows = run(f"""
        SELECT t.np AS no_parte, DATE_FORMAT(t.f, '%Y-%m') AS mes, t.f >= :r0 AS reciente,
               SUM(t.pz) AS n, SUM(t.rec) AS rec
        FROM (SELECT idTicket, MAX(No_Parte) AS np, MIN(FHrVaciado) AS f,
                     MAX(pz) AS pz, MAX(bRechazo) AS rec
              FROM {RECHAZO_PZAS_SQL} rp
              WHERE FHrVaciado >= :b0 AND FHrVaciado < :r1
              GROUP BY idTicket) t
        GROUP BY t.np, mes, reciente
    """, p)
    agg = {}
    for r in rows:
        if not r["reciente"] and r["mes"] in malos:
            continue
        a = agg.setdefault((r["no_parte"] or "").strip(), {"nr": 0, "rr": 0, "nb": 0, "rb": 0})
        n_k, r_k = ("nr", "rr") if r["reciente"] else ("nb", "rb")
        a[n_k] += int(r["n"] or 0)
        a[r_k] += int(r["rec"] or 0)

    partes, evaluables = [], 0
    for np_, a in agg.items():
        nr, rr, nb, rb = a["nr"], a["rr"], a["nb"], a["rb"]
        if not np_ or nr < EMP_MIN_RECIENTE or nb < EMP_MIN_BASE:
            continue
        evaluables += 1
        pr, pb, pool = rr / nr, rb / nb, (rr + rb) / (nr + nb)
        se = math.sqrt(pool * (1 - pool) * (1 / nr + 1 / nb))
        z = (pr - pb) / se if se else 0.0
        if z >= EMP_Z and (pr - pb) * 100 >= EMP_DIF_PP:
            partes.append({"no_parte": np_, "piezas_recientes": nr, "rechazo_reciente": rr,
                           "pct_reciente": round(pr * 100, 1), "piezas_base": nb,
                           "pct_base": round(pb * 100, 1), "z": round(z, 2)})
    partes.sort(key=lambda x: -x["z"])

    if partes:
        ph = ",".join(f":p{i}" for i in range(len(partes)))
        defs = run(f"""
            SELECT TRIM(No_Parte) AS no_parte, nomDefecto AS defecto, COUNT(DISTINCT idTicket) AS n
            FROM {RECHAZO_PZAS_SQL} rp
            WHERE FHrVaciado >= :r0 AND FHrVaciado < :r1 AND bRechazo = 1 AND nomDefecto IS NOT NULL
              AND TRIM(No_Parte) IN ({ph})
            GROUP BY TRIM(No_Parte), nomDefecto
        """, {**p, **{f"p{i}": x["no_parte"] for i, x in enumerate(partes)}})
        top = {}
        for d in defs:
            if d["n"] > top.get(d["no_parte"], {}).get("n", 0):
                top[d["no_parte"]] = d
        protos = _buscar_protocolos(sorted({d["defecto"] for d in top.values()}))
        for x in partes:
            d = top.get(x["no_parte"])
            x["defecto_top"] = d["defecto"] if d else None
            x["defecto_top_n"] = int(d["n"]) if d else 0
            x["protocolos"] = [q for q in protos if d and q["defecto"] == d["defecto"]]
            x["rediseno"] = bool(d) and (d["defecto"], x["no_parte"]) in _REDISENO_COMBOS
    return {**ventana, "partes": partes, "evaluables": evaluables, "aviso": None}


# ══════════════════════════════════════════════════════════════════════════════
# CLIENTES · PEDIDOS · PARTES — capa informativa (ia_fasa.fdbase: copia viva de piso_ia.fdbase,
# cargada a diario desde 2026-10-27; piso_ia.fdbase sigue congelada en 2026-03-09)
# ══════════════════════════════════════════════════════════════════════════════
# fdbase es facturación/embarque por pedido, NO el pedido original capturado —
# es la fuente más cercana disponible hoy (no hay Orden de Trabajo de cliente
# utilizable: corex_test.ordenestrabajo es un sistema de solicitudes de
# ingeniería/herramental, sin cliente ni relación a coladas).
# Capa puramente informativa — todavía no ligada al control de proceso.

def _resolver_clientes(no_partes: list) -> dict:
    """Batch No_Parte -> nombre de cliente, vía corex_test.modelos + corex_test.clientes."""
    if not no_partes:
        return {}
    placeholders = ",".join(f":p{i}" for i in range(len(no_partes)))
    params = {f"p{i}": p for i, p in enumerate(no_partes)}
    rows = run(f"""
        SELECT m.NoParte AS no_parte, c.Cliente AS cliente
        FROM corex_test.modelos m
        JOIN corex_test.clientes c ON c.IdCliente = m.IdCliente
        WHERE m.NoParte IN ({placeholders})
    """, params)
    return {r["no_parte"]: r["cliente"] for r in rows}


def _tasa_rechazo_partes(no_partes: list) -> dict:
    """Tasa de rechazo histórica por No_Parte (todo el histórico disponible en
    betamega_01_rechazosbyidticket, 2023 -> hoy). Antes alfamega_01_rechazosbyidticket,
    borrada de ia_fasa por IT (detectado 2026-10-10). Ojo: desde 2026-07-09 bRechazo
    no se marca en piezas nuevas (betamega_02_pks_ticketcorrida detenida), así que el
    histórico reciente diluye la tasa un poco. No es el rechazo real de un pedido/embarque
    específico — fdbase no tiene llave hacia colada/ticket."""
    if not no_partes:
        return {}
    placeholders = ",".join(f":p{i}" for i in range(len(no_partes)))
    params = {f"p{i}": p for i, p in enumerate(no_partes)}
    rows = run(f"""
        SELECT No_Parte AS no_parte, SUM(pz) AS n, SUM(bRechazo) AS rec
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE No_Parte IN ({placeholders})
        GROUP BY No_Parte
    """, params)
    return {
        r["no_parte"]: {
            "n": int(r["n"]),
            "rate": round(float(r["rec"] or 0) / float(r["n"]) * 100, 1) if r["n"] else None,
        }
        for r in rows
    }


def _ubicacion_partes(no_partes: list) -> dict:
    """Desglose de piezas por etapa (Sin datos/En vaciado/En desmoldeo/En limpieza/Terminado) de la
    colada más reciente conocida por No_Parte — mismas compuertas bMOLD/bVACI/bDESM/bLIMP que usa
    Flujo del Proceso, pero contadas de forma mutuamente excluyente por pieza (una pieza cae en una
    sola etapa: la más avanzada que alcanzó), no acumulada. No hay llave hacia un pedido/embarque
    específico — es la última actividad de producción conocida para ese No_Parte, sin importar cuándo."""
    if not no_partes:
        return {}
    # 2026-10-26: la colada más reciente sale de betamega_aleks_idtickethistorial (completa,
    # índice por no_parte; IdColada es consecutivo) y sus piezas de core.piezas_de_coladas, en vez
    # de betamega_03+betamega_08 (hueco jul-oct: tomaba una colada de junio, o una de octubre con
    # una pieza, como "la última"). Si betamega_08 registra menos de COBERTURA_MIN_PCT de esas
    # piezas, las etapas no se reportan (ruta_confiable=False): todas saldrían "sin datos".
    # Antes (2026-10-11): cscmega_01+cscmega_08 por u_Colada, borradas por IT.
    placeholders = ",".join(f":p{i}" for i in range(len(no_partes)))
    params = {f"p{i}": p for i, p in enumerate(no_partes)}
    ult = run(f"""
        SELECT TRIM(no_parte) AS no_parte, MAX(IdColada) AS id_colada
        FROM betamega_aleks_idtickethistorial
        WHERE no_parte IN ({placeholders}) AND IdColada > 0
        GROUP BY TRIM(no_parte)
    """, params)
    ult_idx = {r["no_parte"]: r["id_colada"] for r in ult}
    piezas = piezas_de_coladas(list(set(ult_idx.values())))
    ids_sql = ",".join(str(int(i)) for i in set(ult_idx.values())) or "0"
    cab = {r["idColada"]: {"u_colada": r["Colada"]} for r in run(
        f"SELECT idColada, Colada FROM betamega_00_coladaprocesodemoras WHERE idColada IN ({ids_sql})", {})}

    out = {}
    for np_, cid in ult_idx.items():
        ps = [p for p in piezas.get(cid, []) if p["no_parte"] == np_]
        if not ps:
            continue
        ruta = [p for p in ps if p["en_b08"]]
        ruta_ok = len(ruta) / len(ps) * 100.0 >= COBERTURA_MIN_PCT
        ts = [p["ts_vaciado"] for p in ps if p["ts_vaciado"]]
        out[np_] = {
            "u_colada": (cab.get(cid) or {}).get("u_colada"),
            "ultima_actividad": str(max(ts)) if ts else "",
            "piezas": len(ps),
            "ruta_confiable": ruta_ok,
            "etapas": {
                "sin_datos":    sum(1 for p in ruta if not p["bMOLD"]),
                "en_vaciado":   sum(1 for p in ruta if p["bMOLD"] and not p["bVACI"]),
                "en_desmoldeo": sum(1 for p in ruta if p["bVACI"] and not p["bDESM"]),
                "en_limpieza":  sum(1 for p in ruta if p["bDESM"] and not p["bLIMP"]),
                "terminado":    sum(1 for p in ruta if p["bLIMP"]),
            } if ruta_ok else {},
        }
    return out


@app.get("/v2/pedidos/lista")
def v2_pedidos_lista(
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
    cliente: str = Query(default=None),
    q: str = Query(default=None),
    limit: int = Query(default=200),
):
    """
    Pedidos con piezas facturadas/embarcadas por No_Parte (ia_fasa.fdbase),
    cruzado con cliente. Default: últimos 90 días desde el dato más reciente
    disponible en fdbase (no desde "hoy", que puede estar fuera de cobertura).
    """
    if not hasta:
        row = run("SELECT MAX(fecha) AS mx FROM ia_fasa.fdbase", {})
        hasta_dt = row[0]["mx"] if row and row[0]["mx"] else datetime.now().date()
    else:
        hasta_dt = datetime.fromisoformat(hasta).date()
    desde_dt = datetime.fromisoformat(desde).date() if desde else hasta_dt - timedelta(days=90)

    rows = run("""
        SELECT nopedido, no_parte, fecha, SUM(cant) AS piezas
        FROM ia_fasa.fdbase
        WHERE fecha BETWEEN :d AND :h
        GROUP BY nopedido, no_parte, fecha
    """, {"d": desde_dt.isoformat(), "h": hasta_dt.isoformat()})

    vacio = {"desde": desde_dt.isoformat(), "hasta": hasta_dt.isoformat(),
             "n_pedidos": 0, "n_clientes": 0, "n_partes": 0, "total_piezas": 0, "pedidos": []}
    if not rows:
        return vacio

    no_partes = sorted({r["no_parte"] for r in rows})
    cliente_idx = _resolver_clientes(no_partes)
    tasa_idx = _tasa_rechazo_partes(no_partes)

    pedidos: dict = {}
    for r in rows:
        ped = r["nopedido"]
        p = pedidos.setdefault(ped, {"fecha_ini": r["fecha"], "fecha_fin": r["fecha"], "partes": {}})
        p["fecha_ini"] = min(p["fecha_ini"], r["fecha"])
        p["fecha_fin"] = max(p["fecha_fin"], r["fecha"])
        p["partes"][r["no_parte"]] = p["partes"].get(r["no_parte"], 0) + float(r["piezas"] or 0)

    # Calidad por cliente: promedio de la tasa histórica de sus No_Parte, ponderado por piezas
    # de este período. No es rechazo real de estas piezas — ver nota en _tasa_rechazo_partes.
    calidad_clientes_acc: Dict[str, dict] = {}
    for ped, p in pedidos.items():
        for np_, piezas in p["partes"].items():
            cli = cliente_idx.get(np_) or "Sin cliente resuelto"
            acc = calidad_clientes_acc.setdefault(cli, {"piezas_total": 0.0, "piezas_con_dato": 0.0, "ponderado": 0.0})
            acc["piezas_total"] += piezas
            t = tasa_idx.get(np_)
            if t and t["rate"] is not None:
                acc["piezas_con_dato"] += piezas
                acc["ponderado"] += piezas * t["rate"]
    calidad_clientes = {
        cli: {
            "rate": round(acc["ponderado"] / acc["piezas_con_dato"], 1) if acc["piezas_con_dato"] else None,
            "cobertura_pct": round(acc["piezas_con_dato"] / acc["piezas_total"] * 100, 0) if acc["piezas_total"] else 0,
        }
        for cli, acc in calidad_clientes_acc.items()
    }

    salida = []
    for ped, p in pedidos.items():
        clientes_pedido: dict = {}
        for np_, piezas in p["partes"].items():
            cli = cliente_idx.get(np_) or "Sin cliente resuelto"
            clientes_pedido[cli] = clientes_pedido.get(cli, 0) + piezas
        cliente_principal = max(clientes_pedido.items(), key=lambda kv: kv[1])[0] if clientes_pedido else None
        salida.append({
            "nopedido":          ped,
            "fecha_ini":         str(p["fecha_ini"]),
            "fecha_fin":         str(p["fecha_fin"]),
            "cliente_principal": cliente_principal,
            "n_clientes":        len(clientes_pedido),
            "n_partes":          len(p["partes"]),
            "total_piezas":      round(sum(p["partes"].values()), 0),
        })

    if cliente:
        cl_low = cliente.lower()
        salida = [s for s in salida if s["cliente_principal"] and cl_low in s["cliente_principal"].lower()]
    if q:
        q_low = q.lower()
        salida = [s for s in salida
                  if q_low in s["nopedido"].lower()
                  or any(q_low in np_.lower() for np_ in pedidos[s["nopedido"]]["partes"])]

    salida.sort(key=lambda s: s["fecha_fin"], reverse=True)

    return {
        "desde": desde_dt.isoformat(), "hasta": hasta_dt.isoformat(),
        "n_pedidos":     len(salida),
        "n_clientes":    len({s["cliente_principal"] for s in salida if s["cliente_principal"]}),
        "n_partes":      len({np_ for s in salida for np_ in pedidos[s["nopedido"]]["partes"]}),
        "total_piezas":  round(sum(s["total_piezas"] for s in salida), 0),
        "pedidos":       salida[:limit],
        "calidad_clientes": calidad_clientes,
        "calidad_partes":   {np_: t["rate"] for np_, t in tasa_idx.items()},
        "calidad_nota":  "Tasa histórica de rechazo del No. Parte (todo el histórico disponible) "
                          "— no es el rechazo real de las piezas de este pedido, ya que no existe "
                          "llave entre fdbase y las coladas/tickets de producción.",
    }


@app.get("/v2/pedidos/{nopedido}/detalle")
def v2_pedido_detalle(nopedido: str):
    rows = run("""
        SELECT no_parte, SUM(cant) AS piezas, MIN(fecha) AS fecha_ini, MAX(fecha) AS fecha_fin
        FROM ia_fasa.fdbase
        WHERE nopedido = :ped
        GROUP BY no_parte
        ORDER BY piezas DESC
    """, {"ped": nopedido})
    if not rows:
        raise HTTPException(404, f"Pedido {nopedido} no encontrado")

    no_partes = [r["no_parte"] for r in rows]
    cliente_idx = _resolver_clientes(no_partes)
    tasa_idx = _tasa_rechazo_partes(no_partes)
    ubicacion_idx = _ubicacion_partes(no_partes)
    lineas = [{
        "no_parte":     r["no_parte"],
        "piezas":       round(float(r["piezas"] or 0), 0),
        "cliente":      cliente_idx.get(r["no_parte"]),
        "fecha_ini":    str(r["fecha_ini"]),
        "fecha_fin":    str(r["fecha_fin"]),
        "rate_calidad": (tasa_idx.get(r["no_parte"]) or {}).get("rate"),
        "ubicacion":    ubicacion_idx.get(r["no_parte"]),
    } for r in rows]

    return {"nopedido": nopedido, "lineas": lineas}


@app.get("/v2/pedidos/clientes-lista")
def v2_pedidos_clientes_lista():
    """Clientes con actividad en fdbase, ordenados por piezas embarcadas —
    para el selector del panel de toneladas entregadas / % rechazo."""
    rows = run("""
        SELECT c.Cliente AS cliente, SUM(f.cant) AS piezas
        FROM ia_fasa.fdbase f
        JOIN (
            SELECT NoParte, MAX(IdModelo) AS IdModelo
            FROM corex_test.modelos WHERE PesoKgs > 0
            GROUP BY NoParte
        ) best ON best.NoParte = f.no_parte
        JOIN corex_test.modelos m ON m.IdModelo = best.IdModelo
        JOIN corex_test.clientes c ON c.IdCliente = m.IdCliente
        GROUP BY c.Cliente
        ORDER BY piezas DESC
    """, {})
    return {"clientes": [r["cliente"] for r in rows]}


@app.get("/v2/pedidos/cliente-tonelaje")
def v2_pedidos_cliente_tonelaje(
    cliente: str = Query(...),
    desde: str = Query(default=None),
    hasta: str = Query(default=None),
    bucket: str = Query(default="mes"),
):
    """Toneladas entregadas (ia_fasa.fdbase x corex_test.modelos.PesoKgs) y % de rechazo real de
    producción (betamega_01_rechazosbyidticket; antes cscmega_01rechazosbyidticket, borrada por IT
    2026-10) para un cliente. Ventana y granularidad vienen del
    período activo en el resto del tab (Año/Trimestre → bucket 'mes'; Mes/Semana → bucket 'semana',
    para no perder la tendencia cuando la ventana es corta) — antes esta gráfica tenía una ventana
    fija de 12 meses independiente del filtro de abajo. Sin desde/hasta: fallback a los últimos 12
    meses anclados al MAX(fecha) real de fdbase (no "hoy", fdbase va por detrás).
    % rechazo queda en None donde no hay piezas producidas en el período. betamega_01 sí tiene
    2026, pero bRechazo no se marca en piezas vaciadas desde 2026-07-09."""
    from datetime import date, timedelta
    import calendar as cal_mod
    MESES = ['', 'Ene', 'Feb', 'Mar', 'Abr', 'May', 'Jun', 'Jul', 'Ago', 'Sep', 'Oct', 'Nov', 'Dic']

    row = run("SELECT MAX(fecha) AS mx FROM ia_fasa.fdbase", {})
    max_date = row[0]["mx"] if row and row[0]["mx"] else date.today()
    max_date = max_date.date() if isinstance(max_date, datetime) else max_date
    if desde and hasta:
        d_ini = date.fromisoformat(desde)
        d_fin = date.fromisoformat(hasta)
    else:
        end = date(max_date.year, max_date.month, 1)
        m, y = end.month - 11, end.year
        while m <= 0:
            m += 12
            y -= 1
        d_ini = date(y, m, 1)
        d_fin = date(end.year, end.month, cal_mod.monthrange(end.year, end.month)[1])

    # Resolver primero los No. Parte del cliente (tablas chicas modelos/clientes) y luego
    # filtrar fdbase/cscmega por IN(...) — evita joinear las tablas grandes contra clientes
    # por cada fila del rango pedido (esa versión tardaba ~13s por cliente).
    partes_rows = run("""
        SELECT best.NoParte AS no_parte, m.PesoKgs AS peso_kgs
        FROM (
            SELECT NoParte, MAX(IdModelo) AS IdModelo
            FROM corex_test.modelos WHERE PesoKgs > 0
            GROUP BY NoParte
        ) best
        JOIN corex_test.modelos m ON m.IdModelo = best.IdModelo
        JOIN corex_test.clientes c ON c.IdCliente = m.IdCliente
        WHERE c.Cliente = :cli
    """, {"cli": cliente})
    peso_idx = {r["no_parte"]: float(r["peso_kgs"] or 0) for r in partes_rows}
    no_partes = list(peso_idx.keys())

    es_semana = bucket == "semana"
    tons_key_sql = "DATE_SUB(fecha, INTERVAL WEEKDAY(fecha) DAY)" if es_semana else "fecha"
    rech_key_sql = "DATE_SUB(rb.FHrVaciado, INTERVAL WEEKDAY(rb.FHrVaciado) DAY)" if es_semana else "rb.FHrVaciado"
    fmt = "%Y-%m-%d" if es_semana else "%Y-%m"

    tons_idx: Dict[str, float] = {}
    rech_idx: Dict[str, Tuple[int, int]] = {}
    if no_partes:
        placeholders = ",".join(f":p{i}" for i in range(len(no_partes)))
        params = {f"p{i}": p for i, p in enumerate(no_partes)}

        tons_rows = run(f"""
            SELECT DATE_FORMAT({tons_key_sql},'{fmt}') AS bk, no_parte, SUM(cant) AS piezas
            FROM ia_fasa.fdbase
            WHERE no_parte IN ({placeholders}) AND fecha BETWEEN :d AND :h
            GROUP BY bk, no_parte
        """, {**params, "d": d_ini.isoformat(), "h": d_fin.isoformat()})
        for r in tons_rows:
            tons_idx[r["bk"]] = tons_idx.get(r["bk"], 0.0) + float(r["piezas"] or 0) * peso_idx.get(r["no_parte"], 0)
        tons_idx = {bk: v / 1000 for bk, v in tons_idx.items()}

        rech_rows = run(f"""
            SELECT DATE_FORMAT({rech_key_sql},'{fmt}') AS bk,
                   SUM(rb.pz) AS n, SUM(rb.bRechazo) AS rec
            FROM {RECHAZO_PZAS_SQL} rb
            WHERE rb.No_Parte IN ({placeholders}) AND rb.FHrVaciado BETWEEN :d AND :h
            GROUP BY bk
        """, {**params, "d": d_ini.isoformat() + " 00:00:00", "h": d_fin.isoformat() + " 23:59:59"})
        rech_idx = {r["bk"]: (int(r["n"] or 0), int(r["rec"] or 0)) for r in rech_rows}

    # Períodos a mostrar (claves + labels), cubriendo todo [d_ini, d_fin]
    periodos = []
    if es_semana:
        lunes = d_ini - timedelta(days=d_ini.weekday())
        while lunes <= d_fin:
            periodos.append((lunes.isoformat(), f"{lunes.day} {MESES[lunes.month]}"))
            lunes += timedelta(days=7)
    else:
        y, m = d_ini.year, d_ini.month
        while date(y, m, 1) <= d_fin:
            periodos.append((f"{y}-{m:02d}", f"{MESES[m]} {y}"))
            m += 1
            if m > 12:
                m = 1
                y += 1

    # 2026-10-26: sin ceros falsos. fdbase va por detrás de hoy (último embarque = max_date): un
    # período que empieza después no tiene "0 t entregadas", no tiene dato -> None. Y el % de
    # rechazo de un mes no confiable (core.meses_rechazo_no_confiables: bRechazo sin marcar
    # desde 9-jul-2026) también va a None en vez de 0 %.
    no_conf = meses_no_confiables_cache(d_ini.isoformat() + " 00:00:00", d_fin.isoformat() + " 23:59:59")
    serie = []
    for bk, lbl in periodos:
        n, rec = rech_idx.get(bk, (0, 0))
        sin_embarques = date.fromisoformat(bk if es_semana else bk + "-01") > max_date
        serie.append({
            "periodo":         bk,
            "lbl":             lbl,
            "tons_entregadas": None if sin_embarques else round(tons_idx.get(bk, 0.0), 2),
            "pct_rechazo":     round(rec / n * 100, 1) if n and bk[:7] not in no_conf else None,
        })

    return {"cliente": cliente, "bucket": bucket, "serie": serie,
            "fdbase_hasta": max_date.isoformat()}


# ══════════════════════════════════════════════════════════════════════════════
# PRODUCCIÓN — Tonelaje mensual
# ══════════════════════════════════════════════════════════════════════════════

@app.get("/produccion/tonelaje-mensual")
def produccion_tonelaje_mensual(anios: str = Query(default="2024,2025")):
    """
    Tonelaje mensual con estimación de producto terminado vs rechazo.
    Método: peso_pieza = c_Kilos / total_piezas por colada.
    kg_ok = piezas_ok * peso_pieza  |  kg_rech = piezas_rech * peso_pieza

    FIX (2026-09-06, encontrado al validar el nuevo endpoint de costo de no-calidad contra este):
    la versión anterior unía cscmega_03coladacargametalica contra un GROUP BY de
    cscmega_01rechazosbyidticket por (u_Colada, u_Horno) SIN fecha -- pero u_Colada es un
    consecutivo que SE RECICLA (~7,971 coladas reales en 2025 comparten solo ~1,200 números de
    colada distintos), así que cada colada real se unía contra el conteo de piezas de TODAS las
    coladas históricas que alguna vez tuvieron ese mismo número. Verificado: eso inflaba
    total_piezas ~45x (1,977,690 vs 43,666 tickets reales en 2025) y kg_brutos ~5.5x (64,270 t vs
    11,649 t reales) -- las toneladas absolutas mostradas en los KPI de esta card estaban mal por
    ese orden de magnitud. El %rechazo (kg) sí salía aproximadamente bien por accidente (15.02%
    contra el 15.19% corregido) porque la razón kg_rechazo/kg_brutos se preserva bajo ese tipo de
    fan-out uniforme, pero eso no hacía confiables los totales absolutos.

    Corrección: cscmega_03coladacargametalica YA trae idTicket/bRechazo por pieza (no hace falta
    unir contra cscmega_01 en absoluto) y c_Kilos se repite idéntico en todas las piezas de una
    misma colada real -- verificado que agrupando por (u_Colada, u_Horno, c_FechaInicial exacto)
    nunca hay más de un valor de c_Kilos por grupo, así que ese trío SÍ identifica una colada real
    aunque el número se recicle (dos coladas reales nunca comparten el mismo segundo exacto de
    inicio). Se agrega SELECT DISTINCT idTicket antes de agrupar -- ~0.1% de los tickets están
    duplicados en la tabla origen (mismo idTicket con distinta fecha/colada), no bloqueante pero
    se dedupea para no contar de más.

    MIGRACIÓN DE FUENTE (2026-09-22): cscmega_03coladacargametalica está congelada desde
    2025-12-29 (ETL de origen detenido, fuera de este repo). Se cambió a betamega_03_coladasproceso
    -- mismos campos con nombres equivalentes (Colada/Horno/FechaInicial/Kilos/idTicket/bRechazo en
    vez de u_Colada/u_Horno/c_FechaInicial/c_Kilos/idTicket/bRechazo). Validado contra la fuente
    vieja en nov-dic 2025 (única ventana donde ambas tienen dato): mismo número de coladas (1,075)
    y kg_brutos idéntico al kilogramo (1,546,090) con el mismo método de agregación -- es la misma
    fuente de verdad subyacente. betamega_03 además trae 568 tickets que cscmega_03 nunca capturó
    en esa misma ventana (vs. solo 37 al revés, sin duplicados) y tiene dato vivo hasta hoy, no solo
    hasta dic-2025. Mismo patrón `SELECT DISTINCT idTicket` se mantiene por seguridad aunque no se
    encontraron duplicados en la validación.
    """
    lista_anios = [a.strip() for a in anios.split(",") if a.strip().isdigit()]
    if not lista_anios:
        lista_anios = ["2025"]

    rows = run("""
        SELECT
            YEAR(ev.FechaInicial)  AS anio,
            MONTH(ev.FechaInicial) AS mes,
            ev.Horno               AS horno,
            COUNT(*)                AS coladas,
            ROUND(SUM(ev.Kilos), 0) AS kg_brutos,
            ROUND(AVG(ev.Kilos), 0) AS kg_prom_colada,
            SUM(ev.total_piezas)    AS total_piezas,
            SUM(ev.piezas_ok)       AS piezas_ok,
            SUM(ev.piezas_rech)     AS piezas_rech,
            ROUND(SUM(
                CASE WHEN ev.total_piezas > 0
                     THEN ev.Kilos / ev.total_piezas * ev.piezas_ok
                     ELSE 0 END
            ), 0) AS kg_producto_ok,
            ROUND(SUM(
                CASE WHEN ev.total_piezas > 0
                     THEN ev.Kilos / ev.total_piezas * ev.piezas_rech
                     ELSE 0 END
            ), 0) AS kg_rechazo
        FROM (
            SELECT Colada, Horno, FechaInicial,
                   MAX(Kilos)          AS Kilos,
                   COUNT(*)            AS total_piezas,
                   SUM(1 - bRechazo)   AS piezas_ok,
                   SUM(bRechazo)       AS piezas_rech
            FROM (
                SELECT DISTINCT idTicket, Colada, Horno, FechaInicial, Kilos, bRechazo
                FROM betamega_03_coladasproceso
                WHERE YEAR(FechaInicial) IN ({})
                  AND Kilos > 0
                  AND FechaInicial IS NOT NULL
            ) t
            GROUP BY Colada, Horno, FechaInicial
        ) ev
        GROUP BY anio, mes, horno
        ORDER BY anio, mes, horno
    """.format(",".join(lista_anios)))

    from collections import defaultdict
    meses = defaultdict(lambda: {
        "coladas": 0, "kg_brutos": 0.0,
        "total_piezas": 0, "piezas_ok": 0, "piezas_rech": 0,
        "kg_producto_ok": 0.0, "kg_rechazo": 0.0,
        "por_horno": {}
    })
    for r in rows:
        key = "{}-{}".format(r["anio"], str(r["mes"]).zfill(2))
        m = meses[key]
        m["anio"] = r["anio"]
        m["mes"]  = r["mes"]
        m["coladas"]       += int(r["coladas"])
        m["kg_brutos"]     += float(r["kg_brutos"] or 0)
        m["total_piezas"]  += int(r["total_piezas"] or 0)
        m["piezas_ok"]     += int(r["piezas_ok"] or 0)
        m["piezas_rech"]   += int(r["piezas_rech"] or 0)
        m["kg_producto_ok"]+= float(r["kg_producto_ok"] or 0)
        m["kg_rechazo"]    += float(r["kg_rechazo"] or 0)
        m["por_horno"][str(r["horno"])] = {
            "coladas":        int(r["coladas"]),
            "kg_brutos":      float(r["kg_brutos"] or 0),
            "kg_producto_ok": float(r["kg_producto_ok"] or 0),
            "kg_rechazo":     float(r["kg_rechazo"] or 0),
            "kg_prom_colada": float(r["kg_prom_colada"] or 0),
        }

    # Meses sin rechazo confiable (2026-10-25): betamega_03 no ve las coladas de jul-oct 2026
    # (el encabezado de colada además se quedó en 2026-08-17), así que la tarjeta salía en 4-67 t.
    # Para esos meses el metal cargado sale de _coladas_kg_mensual (demoras + cargas) y producto
    # OK/rechazo quedan en None: sin rechazo confiable no hay cómo partir los kilos.
    #
    # 2026-10-28: desde INICIO_RECHAZO_PISO (jul-2026) el rechazo sí existe (vaciado + rechazo de
    # piso, core.RECHAZO_PZAS_SQL), pero betamega_03 sigue sin las coladas. Esos meses toman el
    # metal de _coladas_kg_mensual y parten los kilos con la fracción de piezas rechazadas del
    # mes -- aproximación mensual, no colada por colada como antes de julio.
    # 2026-11-06: la fracción de rechazo ya incluye el externo (b01, ver core.CORTE_B01); solo
    # rechazo interno = desde CORTE_B01. betamega_03 trae otra vez las coladas, pero su encabezado
    # de kilos sigue en 2026-08-17, así que el tonelaje sigue saliendo de _coladas_kg_mensual.
    for y in lista_anios:
        y_ini, y_fin = f"{y}-01-01 00:00:00", f"{y}-12-31 23:59:59"
        nc = set(meses_rechazo_no_confiables(y_ini, y_fin))
        post = {f"{y}-{m:02d}" for m in range(1, 13) if f"{y}-{m:02d}" >= INICIO_RECHAZO_PISO[:7]}
        pz_mes = {}
        if post - nc:
            pz_mes = {r["mk"]: (int(r["n"] or 0), int(r["rec"] or 0)) for r in run(f"""
                SELECT DATE_FORMAT(FHrVaciado, '%Y-%m') AS mk, SUM(pz) AS n, SUM(bRechazo) AS rec
                FROM {RECHAZO_PZAS_SQL} rp
                WHERE FHrVaciado BETWEEN :d AND :h GROUP BY mk
            """, {"d": y_ini, "h": y_fin})}
        for mk, v in _coladas_kg_mensual(y_ini, y_fin, nc | post).items():
            if not v["coladas"]:
                meses.pop(mk, None)
                continue
            n_pz, n_rec = pz_mes.get(mk, (0, 0)) if mk not in nc else (0, 0)
            frac = n_rec / n_pz if n_pz else None

            def _partir(kg):
                return (None, None) if frac is None else (round(kg * (1 - frac)), round(kg * frac))

            ok, rech = _partir(v["kg"])
            meses[mk] = {
                "anio": int(mk[:4]), "mes": int(mk[5:7]),
                "fuente": "coladas" if frac is None else "coladas+rechazo",
                "solo_rechazo_interno": frac is not None and mk >= RECHAZO_SOLO_INTERNO_DESDE,
                "coladas": v["coladas"], "kg_brutos": round(v["kg"]),
                "total_piezas": n_pz or None, "piezas_ok": (n_pz - n_rec) if frac is not None else None,
                "piezas_rech": n_rec if frac is not None else None,
                "kg_producto_ok": ok, "kg_rechazo": rech,
                "por_horno": {h: {"coladas": x["coladas"], "kg_brutos": round(x["kg"]),
                                  "kg_producto_ok": _partir(x["kg"])[0], "kg_rechazo": _partir(x["kg"])[1],
                                  "kg_prom_colada": round(x["kg"] / x["coladas"]) if x["coladas"] else 0}
                              for h, x in v["por_horno"].items()},
            }

    resumen = []
    for m in sorted(meses.values(), key=lambda x: (x["anio"], x["mes"])):
        m["ton_brutos"]      = round(m["kg_brutos"] / 1000, 2)
        sin = m["kg_rechazo"] is None
        m["ton_producto_ok"] = None if sin else round(m["kg_producto_ok"] / 1000, 2)
        m["ton_rechazo"]     = None if sin else round(m["kg_rechazo"] / 1000, 2)
        m["pct_rechazo_kg"]  = None if sin else (round(m["kg_rechazo"] / m["kg_brutos"] * 100, 1) if m["kg_brutos"] else 0)
        m.setdefault("fuente", "tickets")
        resumen.append(m)

    total_anual = {}
    for m in resumen:
        y = str(m["anio"])
        if y not in total_anual:
            total_anual[y] = {"ton_brutos": 0.0, "ton_producto_ok": 0.0, "ton_rechazo": 0.0}
        total_anual[y]["ton_brutos"]      = round(total_anual[y]["ton_brutos"]      + m["ton_brutos"], 2)
        total_anual[y]["ton_producto_ok"] = round(total_anual[y]["ton_producto_ok"] + (m["ton_producto_ok"] or 0), 2)
        total_anual[y]["ton_rechazo"]     = round(total_anual[y]["ton_rechazo"]     + (m["ton_rechazo"] or 0), 2)

    return {
        "metodo": "peso_pieza = c_Kilos / total_piezas por colada. kg_ok = piezas_ok * peso_pieza.",
        "total_por_anio": total_anual,
        "meses": resumen,
    }


# Caché en proceso para /produccion/retornos-mensual: la consulta tarda 20-30 s contra la BD
# remota (deduplicar betamega_00_cargasmetalicas obliga a agrupar ~250k filas) y el dato
# cambia una vez al día. Se recalcula a la hora.
_RETORNOS_CACHE: Dict[str, tuple] = {}
_RETORNOS_TTL_SEG = 3600


@app.get("/produccion/retornos-mensual")
def produccion_retornos_mensual(anios: str = Query(default="2023,2024,2025,2026")):
    """
    % de retornos en la carga al horno por mes (2026-10-14). El Plan de Control Nivel 1 (PC-1)
    pide retornos <= 30% de la carga; las recetas de Corex lo rebasan seguido desde mar-2026.

    Fuente betamega_00_cargasmetalicas (kg reales por material, viva), fecha de
    betamega_00_coladaprocesodemoras -- no de betamega_03, que tiene el hueco de cobertura
    jul-oct 2026. Definición PROVISIONAL: retorno = Descripcion que empieza con "RETORNO"; la
    rebaba cribada propia queda fuera hasta que Calidad confirme (solicitud #13 del reporte a IT
    del 13-oct). El GROUP BY interno quita los duplicados exactos de la tabla (coladas 84371,
    84418, 84420); sin él agosto 2026 sube ~13 t de carga.

    Endpoint aparte de /produccion/tonelaje-mensual a propósito: tarda 20-30 s y no debe frenar
    las barras de la tarjeta; el frontend lo pide en paralelo y pinta la franja al llegar.

    Fecha de la colada (2026-10-25): FechaInicial de coladaprocesodemoras y, para las coladas
    que no están ahí (hueco 18-ago al 29-sep-2026), el primer moldeo en
    betamega_aleks_idtickethistorial -- mismo criterio que _coladas_kg_mensual (Rendimiento
    Metálico). Antes septiembre-2026 salía 20 % con solo 8 coladas.
    """
    lista_anios = sorted({a.strip() for a in anios.split(",") if a.strip().isdigit()}) or ["2026"]
    key = ",".join(lista_anios)
    hit = _RETORNOS_CACHE.get(key)
    if hit and time.time() - hit[0] < _RETORNOS_TTL_SEG:
        return hit[1]

    cargas = run("""
        SELECT IdColada,
               SUM(CASE WHEN es_ret = 1 THEN kg ELSE 0 END) AS kg_ret,
               SUM(kg) AS kg_carga
        FROM (
            SELECT IdColada,
                   MAX(UPPER(TRIM(Descripcion)) LIKE 'RETORNO%') AS es_ret,
                   MAX(KgsReal) AS kg
            FROM betamega_00_cargasmetalicas
            GROUP BY IdColada, Tipo, Clave, Descripcion
        ) x
        GROUP BY IdColada
    """, {})
    fecha = {r["idColada"]: r["FechaInicial"] for r in run("""
        SELECT idColada, FechaInicial FROM betamega_00_coladaprocesodemoras
        WHERE YEAR(FechaInicial) IN ({})
    """.format(key), {})}
    for r in run("""
        SELECT IdColada, MIN(FHrMoldeo) AS f FROM betamega_aleks_idtickethistorial
        WHERE IdColada > 0 AND YEAR(FHrMoldeo) IN ({}) GROUP BY IdColada
    """.format(key), {}):
        fecha.setdefault(r["IdColada"], r["f"])

    # Materiales que entran y que quedan fuera de la definición, para la leyenda bajo la gráfica
    # (2026-11-08): retornos = "RETORNO…"; las rebabas de retorno no cuentan (definición provisional).
    materiales = run("""
        SELECT UPPER(TRIM(Descripcion)) AS d, SUM(KgsReal) AS kg
        FROM betamega_00_cargasmetalicas
        WHERE UPPER(TRIM(Descripcion)) LIKE 'RETORNO%' OR UPPER(TRIM(Descripcion)) LIKE 'REBABA%RETORNO%'
        GROUP BY d ORDER BY kg DESC
    """, {})
    incluye = [m["d"] for m in materiales if m["d"].startswith("RETORNO")]
    excluye = [m["d"] for m in materiales if m["d"].startswith("REBABA")]

    agg: dict = {}
    for c in cargas:
        f = fecha.get(c["IdColada"])
        if not f or str(f.year) not in lista_anios:
            continue
        a = agg.setdefault(f"{f.year}-{f.month:02d}", {"coladas": 0, "kg_ret": 0.0, "kg_carga": 0.0})
        a["coladas"] += 1
        a["kg_ret"] += float(c["kg_ret"] or 0)
        a["kg_carga"] += float(c["kg_carga"] or 0)
    out = {
        "limite_pct": 30,
        "definicion": "provisional: materiales 'RETORNO*' / kg reales de carga (sin rebaba cribada)",
        "incluye": incluye,
        "excluye": excluye,
        "meses": {
            mk: {
                "coladas":  a["coladas"],
                "kg_ret":   round(a["kg_ret"], 0),
                "kg_carga": round(a["kg_carga"], 0),
                "pct_retornos": round(a["kg_ret"] / a["kg_carga"] * 100, 1) if a["kg_carga"] else None,
            }
            for mk, a in sorted(agg.items())
        },
    }
    _RETORNOS_CACHE[key] = (time.time(), out)
    return out


