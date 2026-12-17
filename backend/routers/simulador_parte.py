"""
Simular una parte (2026-12-17) -- Calidad del Producto > "Simular una parte".

Antes leía gamamega_01_riesgodefectoparte (sábana 2023+2025): tasas de 2025 que ya no se parecen a
2026 (42091301 9.1 % -> 17.7 % real ene-nov; C-AC608LG 23.9 -> 41.4; C-AD625LG 18.1 -> 6.8) y 68 de
las 304 partes vaciadas en 2026 ni siquiera estaban (3.8 % de las piezas, 5.3 % del rechazo). JC
aprobó:
  1. Tasa de los últimos 12 meses YA CAPTURADOS: la ventana termina 2 semanas antes del lunes de la
     semana en curso (el rechazo llega ~11 días tarde; mismo criterio que los indicadores de
     recomendaciones_semana) y excluye los meses de core.meses_rechazo_no_confiables().
     Ajustada por shrinkage (k=75, mismo que core.tasa_shrunk y "Todas las partes"): por defecto,
     tasa_d = w * rechazos_d / n + (1 - w) * tasa de planta del defecto, w = n / (n + 75). La suma de
     los defectos da exactamente la tasa ajustada de la parte, así que el desglose cuadra con el total.
     La tasa 2025 de la sábana queda como columna de referencia.
  2. Cualquier parte vaciada en la ventana o presente en la sábana. Sin producción en la ventana:
     w = 0 (promedio de planta), y se dice.
  3. Si la parte es crítica en la última semana publicada de recomendaciones de Calidad CSC, se
     muestran sus defectos de esa semana con las recomendaciones (plan de control / manual) que la
     nombran -- las mismas de "Qué atender esta semana".

Una sola consulta agrupada por parte y defecto para toda la planta (caché 30 min); cada simulación
después es instantánea. Solo lectura.
"""
import time
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Query

from backend.core import run, RECHAZO_PZAS_SQL, meses_rechazo_no_confiables
from backend.routers.recomendaciones_semana import v3_recomendaciones_semana

router = APIRouter()
_K = 75
_SEMANAS_VENTANA = 52   # 12 meses, en semanas completas (lunes a domingo)
_SEMANAS_CAPTURA = 2
_TTL = 1800
_CACHE: dict = {}


def _clave(d: str) -> str:
    """Nombre de defecto sin acentos ni espacios dobles: la sábana trae CARBÓN LUSTROSO / INCLUSIÓN
    y el rechazo vivo CARBON LUSTROSO / INCLUSION."""
    d = "".join(c for c in unicodedata.normalize("NFD", d or "") if unicodedata.category(c) != "Mn")
    return " ".join(d.upper().split())


def _ventana() -> tuple:
    hoy = date.today()
    lunes = hoy - timedelta(days=hoy.weekday())
    hasta = lunes - timedelta(weeks=_SEMANAS_CAPTURA)          # exclusivo
    return hasta - timedelta(weeks=_SEMANAS_VENTANA), hasta


def _planta() -> dict:
    hit = _CACHE.get("planta")
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    desde, hasta = _ventana()
    excluir = meses_rechazo_no_confiables(f"{desde} 00:00:00", f"{hasta - timedelta(days=1)} 23:59:59")
    params = {"d": desde.isoformat(), "h": hasta.isoformat(), **{f"m{i}": m for i, m in enumerate(excluir)}}
    filtro = ("AND DATE_FORMAT(FHrVaciado, '%Y-%m') NOT IN ("
              + ",".join(f":m{i}" for i in range(len(excluir))) + ")") if excluir else ""
    rows = run(f"""
        SELECT TRIM(No_Parte) AS p, nomDefecto AS d, SUM(pz) AS n, SUM(bRechazo) AS r
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE FHrVaciado >= :d AND FHrVaciado < :h
          AND No_Parte IS NOT NULL AND TRIM(No_Parte) != '' {filtro}
        GROUP BY TRIM(No_Parte), nomDefecto
    """, params)
    piezas: dict = defaultdict(int)
    rech: dict = defaultdict(lambda: defaultdict(int))
    for x in rows:
        p = x["p"]
        piezas[p] += int(x["n"] or 0)
        if int(x["r"] or 0) and x["d"]:
            rech[p][_clave(x["d"])] += int(x["r"])
    n_planta = sum(piezas.values())
    por_defecto: dict = defaultdict(int)
    for p in rech:
        for d, r in rech[p].items():
            por_defecto[d] += r
    sabana = run("""
        SELECT TRIM(No_Parte) AS p, TRIM(nomDefecto) AS d, nPzas2025 AS n25, nRchz2025 AS r25
        FROM gamamega_01_riesgodefectoparte
    """, {})
    s25: dict = defaultdict(dict)
    for x in sabana:
        if x["p"]:
            n0, r0 = s25[x["p"]].get(_clave(x["d"]), (0, 0))
            s25[x["p"]][_clave(x["d"])] = (max(n0, int(x["n25"] or 0)), r0 + int(x["r25"] or 0))
    data = {
        "desde": desde, "hasta": hasta, "excluidos": excluir,
        "piezas": dict(piezas), "rech": {p: dict(v) for p, v in rech.items()},
        "n_planta": n_planta,
        "tasa_planta": {d: r / n_planta for d, r in por_defecto.items()} if n_planta else {},
        "sabana": dict(s25),
    }
    _CACHE["planta"] = (time.time(), data)
    return data


def _semana(no_parte: str) -> Optional[dict]:
    """Defectos de la última semana publicada en que la parte es crítica, con las recomendaciones que la nombran."""
    try:
        r = v3_recomendaciones_semana(None)
    except Exception:
        return None
    if not r.get("disponible"):
        return None
    defectos = []
    for g in r["defectos"]:
        if not any(p["no_parte"] == no_parte for p in g["partes"]):
            continue
        control = [x for x in g["control"] if no_parte in x["partes"]]
        manual = [x for x in g["manual"] if no_parte in x["partes"]]
        if control or manual:
            defectos.append({"defecto": g["defecto"], "control": control, "manual": manual})
    return {"periodo": r["periodo"], "semana": r["semana"], "defectos": defectos}


def simular_parte(no_parte: Optional[str]) -> dict:
    P = _planta()
    if not no_parte:
        partes = sorted(set(P["piezas"]) | set(P["sabana"]))
        return {"partes": partes, "desde": P["desde"].isoformat(),
                "hasta": (P["hasta"] - timedelta(days=1)).isoformat()}
    np_ = no_parte.strip()
    n = P["piezas"].get(np_, 0)
    propios = P["rech"].get(np_, {})
    sab = P["sabana"].get(np_, {})
    if not n and not sab:
        return {"no_parte": np_, "encontrada": False}
    w = n / (n + _K) if n else 0.0
    n25 = max((v[0] for v in sab.values()), default=0)       # cada renglón de la sábana repite las piezas de la parte
    defectos = []
    # rechazo vivo y sábana ya vienen con _clave(): CORAZÓN/CORAZON DEFECTUOSO es un solo defecto
    for d in set(propios) | set(P["tasa_planta"]) | {k for k in sab if k}:
        r = propios.get(d, 0)
        g = P["tasa_planta"].get(d, 0.0)
        tasa = w * (r / n if n else 0.0) + (1 - w) * g
        r25 = sab.get(d, (0, 0))[1]
        defectos.append({
            "defecto": d,
            "rechazos": r,
            "tasa": round(tasa * 100, 3),
            "tasa_real": round(r / n * 100, 2) if n else None,
            "tasa_planta": round(g * 100, 3),
            "tasa_2025": round(r25 / n25 * 100, 2) if n25 and d in sab else None,
        })
    tasa_total = sum(x["tasa"] for x in defectos)
    visibles = [x for x in defectos if x["rechazos"] or x["tasa"] >= 0.1 or (x["tasa_2025"] or 0) >= 0.1]
    visibles.sort(key=lambda x: -x["tasa"])
    resto = tasa_total - sum(x["tasa"] for x in visibles)
    if resto >= 0.005:
        visibles.append({"defecto": "OTROS (promedio de planta)", "rechazos": 0, "tasa": round(resto, 3),
                         "tasa_real": None, "tasa_planta": round(resto, 3), "tasa_2025": None, "otros": True})
    defectos = visibles
    total_r = sum(propios.values())
    r25 = sum(v[1] for v in sab.values())
    return {
        "no_parte": np_, "encontrada": True,
        "ventana": {"desde": P["desde"].isoformat(), "hasta": (P["hasta"] - timedelta(days=1)).isoformat(),
                    "meses_excluidos": P["excluidos"]},
        "piezas": n, "rechazos": total_r, "peso_propio": round(w, 2),
        "tasa_real": round(total_r / n * 100, 2) if n else None,
        "tasa_ajustada": round(tasa_total, 2),
        "tasa_planta": round(sum(P["tasa_planta"].values()) * 100, 2),
        "tasa_2025": round(r25 / n25 * 100, 2) if n25 else None,
        "piezas_2025": n25,
        "defectos": defectos,
        "semana": _semana(np_),
    }


@router.get("/v3/calidad/simular-parte")
def v3_simular_parte(no_parte: Optional[str] = Query(default=None)):
    return simular_parte(no_parte)
