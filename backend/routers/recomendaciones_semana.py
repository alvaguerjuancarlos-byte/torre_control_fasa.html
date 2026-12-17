"""
Qué atender esta semana (2026-12-17) -- Calidad del Producto > primera sub-pestaña.

Pedido de JC: la sección mostraba la TabulacionDeCriticidad (foto fija 2023+2025, "vista
diagnóstica, no señal de piso en vivo"), así que no decía qué atender ESTA semana. CSC ya publica
cada semana las recomendaciones de calidad en gamamega_02_recomendacionescontrol (el Excel
"RecomendacionesDiciembre(Control2026 y Manual)" que mandó Calidad es una exportación de la misma
tabla: 202648-202651, 1,460 filas, mismos conteos). Cada fila liga un elemento de control (proceso,
puesto) con los defectos críticos de 7 días y las partes críticas. JC pidió agruparlas por defecto y
separar las dos fuentes:
  - Control2026: elementos del Plan de Control con código y rango (OPE-ARE-017 ..., LAB-ARE-005 ...);
    son medibles, se pueden verificar contra datos.
  - Manual: causas de piso descritas por proceso y puesto, sin código ni rango.

Decisiones:
  - Una recomendación con varios defectos (DefectoCritico7d es CSV) aparece en cada uno.
  - Los defectos se ordenan por piezas rechazadas en las 4 semanas ANTERIORES al lunes de la semana
    (core.RECHAZO_PZAS_SQL por fecha de vaciado), para que el orden no dependa de una semana todavía
    sin capturar (el rechazo llega ~11 días después del vaciado). Las partes críticas de cada defecto
    llevan sus rechazos de ese defecto en la misma ventana.
  - "Nueva" = el mismo elemento no estaba ligado a ese defecto en la semana anterior publicada.
  - Proceso: solo se unifica la escritura (CORAZON/CORAZÓN, punto final, espacios); los nombres son
    de CSC y no se corrigen.
  - Indicadores de la semana (2026-12-17, pedido de JC; antes salían de la sábana 2023-2025):
    % de rechazo, % del rechazo reciente que cubren los defectos con recomendación, recomendaciones
    (plan de control / manual / nuevas) y partes críticas con su rechazo.
    El % de rechazo NO usa las 4 semanas inmediatas: el rechazo llega ~11 días después del vaciado y
    desde CORTE_B01 solo es interno de piso, así que las 2 últimas semanas salen muy bajas (al 17-dic:
    S49 7.2 %, S50 5.3 % contra 12-15 % de las semanas ya capturadas). Usa las 4 semanas que terminan
    2 semanas antes del lunes (_SEMANAS_CAPTURA) y las compara con 2026 hasta antes de esa ventana.
    Las PARTICIPACIONES (qué parte del rechazo reciente cubren defectos y partes) sí usan la ventana
    reciente: el retraso afecta a todos por igual.
  - Solo lectura; la tabla es chica (~400 filas por semana) y se trae completa. Caché 10 min.
"""
import re
import time
import unicodedata
from collections import defaultdict
from datetime import date, timedelta
from typing import Optional

from fastapi import APIRouter, Query

from backend.core import run, RECHAZO_PZAS_SQL

router = APIRouter()
_CACHE: dict = {}
_TTL = 600
_SEMANAS_RECHAZO = 4
_SEMANAS_CAPTURA = 2
_CODIGO = re.compile(r"^([A-Z0-9]{2,4}-[A-Z0-9]{2,4}-\d{2,3})\s+(.*)$")


def _sin_acentos(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFD", s) if unicodedata.category(c) != "Mn")


def _limpio(s: Optional[str]) -> str:
    return re.sub(r"\s+", " ", (s or "").strip()).rstrip(" .")


def _lunes(periodo: int) -> date:
    """Periodo YYYYWW de CSC = semana ISO (202651 = lunes 14-dic-2026)."""
    return date.fromisocalendar(periodo // 100, periodo % 100, 1)


def _partes(csv: Optional[str]) -> list:
    return [p.strip().strip("'\"").strip() for p in (csv or "").split(",") if p.strip().strip("'\"").strip()]


def _defectos(csv: Optional[str]) -> list:
    return [d.strip() for d in (csv or "").split(",") if d.strip()]


def _rechazos(desde: date, hasta: date) -> dict:
    """{defecto: {"total": n, "partes": {no_parte: n}}} en [desde, hasta) por fecha de vaciado."""
    rows = run(f"""
        SELECT nomDefecto AS d, TRIM(No_Parte) AS p, SUM(bRechazo) AS n
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE FHrVaciado >= :d AND FHrVaciado < :h AND bRechazo = 1 AND nomDefecto IS NOT NULL
        GROUP BY nomDefecto, TRIM(No_Parte)
    """, {"d": desde.isoformat(), "h": hasta.isoformat()})
    out: dict = defaultdict(lambda: {"total": 0, "partes": defaultdict(int)})
    for r in rows:
        d, n = (r["d"] or "").strip(), int(r["n"] or 0)
        out[d]["total"] += n
        if r["p"]:
            out[d]["partes"][r["p"]] += n
    return out


def _piezas_por_parte(desde: date, hasta: date) -> dict:
    """{no_parte: (piezas, rechazos)} en [desde, hasta) por fecha de vaciado (SUM(pz), nunca COUNT)."""
    rows = run(f"""
        SELECT TRIM(No_Parte) AS p, SUM(pz) AS n, SUM(bRechazo) AS r
        FROM {RECHAZO_PZAS_SQL} rp
        WHERE FHrVaciado >= :d AND FHrVaciado < :h
        GROUP BY TRIM(No_Parte)
    """, {"d": desde.isoformat(), "h": hasta.isoformat()})
    return {(x["p"] or ""): (int(x["n"] or 0), int(x["r"] or 0)) for x in rows}


def _pct(a: int, b: int) -> Optional[float]:
    return round(a / b * 100, 1) if b else None


def recomendaciones_semana(periodo: Optional[int] = None) -> dict:
    todas = run("SELECT * FROM gamamega_02_recomendacionescontrol", {})
    periodos = sorted({int(r["Periodo"]) for r in todas if r.get("Periodo") is not None}, reverse=True)
    if not periodos:
        return {"disponible": False, "motivo": "gamamega_02_recomendacionescontrol sin filas"}
    if periodo not in periodos:
        periodo = periodos[0]
    previo = next((p for p in periodos if p < periodo), None)

    # Escritura única por proceso: la variante con acentos gana (CORAZON -> CORAZÓN)
    nombres: dict = {}
    for r in todas:
        p = _limpio(r.get("Proceso")).upper()
        k = _sin_acentos(p)
        if k not in nombres or (nombres[k] == k and p != k):
            nombres[k] = p

    def proceso(r) -> str:
        return nombres.get(_sin_acentos(_limpio(r.get("Proceso")).upper()), "")

    def clave(r, d) -> tuple:
        return (d, _sin_acentos(_limpio(r.get("ElementoControl")).upper()))

    antes = {clave(r, d) for r in todas if previo and int(r["Periodo"]) == previo
             for d in _defectos(r.get("DefectoCritico7d"))}

    lunes = _lunes(periodo)
    v_desde = lunes - timedelta(weeks=_SEMANAS_RECHAZO)
    rech = _rechazos(v_desde, lunes)

    grupos: dict = defaultdict(lambda: {"control": [], "manual": [], "partes": set()})
    filas = [r for r in todas if int(r["Periodo"]) == periodo]
    for r in filas:
        fuente = "control" if (r.get("Fuente") or "").strip().lower().startswith("control") else "manual"
        elemento = _limpio(r.get("ElementoControl"))
        m = _CODIGO.match(elemento)
        partes = _partes(r.get("NoParteCritica"))
        for d in _defectos(r.get("DefectoCritico7d")):
            g = grupos[d]
            g["partes"].update(partes)
            g[fuente].append({
                "codigo": m.group(1) if m else None,
                "elemento": re.sub(r"\s+", " ", m.group(2)) if m else elemento,
                "proceso": proceso(r),
                "puesto": _limpio(r.get("Puesto")),
                "partes": partes,
                "nueva": previo is not None and clave(r, d) not in antes,
            })

    defectos = []
    for d, g in grupos.items():
        rd = rech.get(d, {"total": 0, "partes": {}})
        for lista in (g["control"], g["manual"]):
            lista.sort(key=lambda x: (x["proceso"], x["puesto"], x["codigo"] or "", x["elemento"]))
        defectos.append({
            "defecto": d,
            "rechazos": rd["total"],
            "partes": sorted(({"no_parte": p, "rechazos": rd["partes"].get(p, 0)} for p in g["partes"]),
                             key=lambda x: (-x["rechazos"], x["no_parte"])),
            "control": g["control"],
            "manual": g["manual"],
            "nuevas": sum(x["nueva"] for x in g["control"] + g["manual"]),
        })
    defectos.sort(key=lambda x: (-x["rechazos"], -len(x["partes"]), x["defecto"]))

    n_control = sum(1 for r in filas if (r.get("Fuente") or "").strip().lower().startswith("control"))

    # Indicadores de la semana
    ventana = _piezas_por_parte(v_desde, lunes)
    pz = sum(n for n, _ in ventana.values())
    rz = sum(x for _, x in ventana.values())
    c_hasta = lunes - timedelta(weeks=_SEMANAS_CAPTURA)
    c_desde = c_hasta - timedelta(weeks=_SEMANAS_RECHAZO)
    cerrada = _piezas_por_parte(c_desde, c_hasta)
    pz_c = sum(n for n, _ in cerrada.values())
    rz_c = sum(x for _, x in cerrada.values())
    anio_desde = date(c_desde.year, 1, 1)
    previo_anio = _piezas_por_parte(anio_desde, c_desde) if c_desde > anio_desde else {}
    pz_a = sum(n for n, _ in previo_anio.values())
    rz_a = sum(x for _, x in previo_anio.values())
    rz_def = sum(rech[g["defecto"]]["total"] for g in defectos if g["defecto"] in rech)
    criticas = set().union(*(set(p["no_parte"] for p in g["partes"]) for g in defectos)) if defectos else set()
    rz_crit = sum(ventana.get(p, (0, 0))[1] for p in criticas)
    pz_crit = sum(ventana.get(p, (0, 0))[0] for p in criticas)
    top = max(criticas, key=lambda p: ventana.get(p, (0, 0))[1], default=None)
    nuevas_filas = sum(1 for r in filas if previo is not None and
                       any(clave(r, d) not in antes for d in _defectos(r.get("DefectoCritico7d"))))
    indicadores = {
        "rechazo": {"piezas": pz_c, "rechazos": rz_c, "pct": _pct(rz_c, pz_c),
                    "desde": c_desde.isoformat(), "hasta": (c_hasta - timedelta(days=1)).isoformat(),
                    "anio_pct": _pct(rz_a, pz_a), "anio_desde": anio_desde.isoformat(),
                    "reciente": {"piezas": pz, "rechazos": rz}},
        "defectos": {"n": len(defectos), "rechazos": rz_def, "pct_del_rechazo": _pct(rz_def, rz)},
        "recomendaciones": {"n": len(filas), "control": n_control, "manual": len(filas) - n_control,
                            "nuevas": nuevas_filas},
        "partes": {"n": len(criticas), "piezas": pz_crit, "rechazos": rz_crit,
                   "pct_del_rechazo": _pct(rz_crit, rz), "pct_rechazo": _pct(rz_crit, pz_crit),
                   "top": {"no_parte": top, "rechazos": ventana.get(top, (0, 0))[1]} if top else None},
    }
    return {
        "disponible": True,
        "periodo": periodo,
        "periodos": periodos,
        "previo": previo,
        "semana": {"desde": lunes.isoformat(), "hasta": (lunes + timedelta(days=6)).isoformat()},
        "ventana_rechazo": {"desde": v_desde.isoformat(), "hasta": (lunes - timedelta(days=1)).isoformat(),
                            "semanas": _SEMANAS_RECHAZO},
        "totales": {"recomendaciones": len(filas), "control": n_control, "manual": len(filas) - n_control,
                    "defectos": len(defectos)},
        "indicadores": indicadores,
        "defectos": defectos,
    }


@router.get("/v3/calidad/recomendaciones-semana")
def v3_recomendaciones_semana(periodo: Optional[int] = Query(default=None)):
    k = periodo or 0
    hit = _CACHE.get(k)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1]
    data = recomendaciones_semana(periodo)
    _CACHE[k] = (time.time(), data)
    return data
