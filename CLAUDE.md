# CLAUDE.md — Torre de Control FASA

> Generado 2026-08-24 por lectura directa del código (no existía antes). Refleja lo que hay en el repo hoy — si algo cambia, actualizar esto en el mismo commit que el cambio, no después.

## 1. Qué es esto

Dashboard de producción y calidad para FASA (Fundición CSC), construido por MindBridge. FastAPI sirve tanto la API como el HTML del frontend (sin build step, sin framework JS — HTML/CSS/JS planos servidos como `FileResponse`). Corre **localmente** (`arrancar.bat` levanta `uvicorn` y abre `http://127.0.0.1:8000/v2` en el navegador) — no hay despliegue a un dominio ni a Vercel/otro host, a diferencia de MindBridge/SMT Developer/SMTBROKER.

El dashboard activo es **`/v4`** (`frontend/torre_v4.html`, 406KB), con 7 pestañas:

| `data-tab` | Nombre visible |
|---|---|
| `ejecutivo` | Ejecutivo |
| `flujo` | Control del Proceso |
| `riesgo` | Calidad del Producto |
| `pron` | Plan de Producción |
| `pedidos` | Clientes · Pedidos · Partes |
| `beta` | 🤖 Agente Beta |
| `alfa` | 🤖 Agente Alfa |

"Control del Proceso" y "Calidad del Producto" son fusiones recientes de tabs que antes vivían separados (ver `git log`: *"Unifica Flujo del Proceso + Alertas y Protocolos"*, *"Unificar Probabilidad de Rechazo + Criticidad + Simulador"*).

## 2. Cómo correrlo

```bat
arrancar.bat
```
Esto mata cualquier proceso ya escuchando en el puerto 8000, abre el navegador en `/v2`, y levanta `python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000`.

Manual (equivalente, sin el paso de matar el puerto ni abrir navegador):
```
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000
```

**Variables de entorno requeridas** (`.env`, no versionado — ver `.env.example`):
```
DB_HOST=
DB_PORT=3306
DB_USER=
DB_PWD=
DB_SCHEMA=ia_fasa
ANTHROPIC_API_KEY=      # requerido por backend/routers/chat.py (Agentes Alfa/Beta conversacionales)
```

**Dependencias:** `pip install -r backend/requirements.txt` (FastAPI, uvicorn, pymysql, SQLAlchemy, pandas, openpyxl, anthropic).

### Accesos (2026-12-15)
La Torre pide usuario y contraseña (`backend/accesos.py` + `backend/routers/accesos.py`, páginas `frontend/login.html` y `frontend/usuarios.html`). Dos perfiles: `admin` (JC; ve todo y administra usuarios en `/usuarios`) y `direccion` (gerencias y dirección; ve todas las pestañas y los agentes). Piso todavía no. Un middleware protege todo salvo `/login`, `/api/auth/login`, `/api/auth/estado` y `/health`: páginas sin sesión → `/login`, API → 401 (el `fetch` de `torre_v4.html` regresa a `/login` al ver 401). Usuarios y llave de sesiones en `backend/data/accesos/` (fuera de git; NO es la BD de FASA, que sigue de solo lectura); contraseñas con scrypt; sesión = cookie HttpOnly firmada de 12 h; desactivar, cambiar contraseña o perfil corta las sesiones abiertas; 5 intentos fallidos bloquean 10 min. **El primer administrador se crea en la terminal de la máquina**, nunca por la web:
```
python -m backend.accesos crear-admin <usuario>
python -m backend.accesos cambiar-clave <usuario>   # si se olvida la contraseña
```
`TORRE_ACCESOS_DIR` cambia la carpeta de usuarios (solo para pruebas con usuarios desechables).

### Smoke tests (Playwright, en `tests/`, independiente del backend Python)
```
cd tests
npm install
npx playwright install chromium   # solo la primera vez
TORRE_USUARIO=<usuario> TORRE_CLAVE=<clave> node smoke_v4.js   # entra con un usuario de la Torre; TORRE_BASE cambia el servidor
```
Requiere el backend ya corriendo en `127.0.0.1:8000`. Verifica que los endpoints más usados respondan 200 y que las 7 pestañas de `/v4` carguen contenido real sin errores de consola. **No es cobertura exhaustiva** — es una red de seguridad barata antes de tocar `backend/main.py` (según `tests/README.md`). Correrlo siempre antes/después de un refactor de `main.py`.

## 3. Arquitectura

```
backend/
  main.py        3791 líneas — TODAS las rutas HTTP salvo Alfa/Beta/Chat (ver abajo)
  core.py        infraestructura compartida: engine de BD, run(), rango(), los 7 Puntos
                 de Control (PC-1..PC-7), evaluación de carriles/ventanas
  plan_corex.py  lee el Plan de Producción Mensual de Corex (ver §4)
  plan_lector.py respaldo: el mismo plan desde Excel
  models/        modelo ML v2: RandomForest + calibrador Platt + lookup de partes
                 (rf_rechazo_v2.joblib, ~9MB) — riesgo de rechazo por parte/colada
  routers/
    alfa.py      Agente Alfa — ritmo real, cuello de botella, proyección de entrega
    beta.py      Agente Beta — riesgo de calidad / predictivo
    chat.py      capa conversacional (tool-use) sobre alfa.py + beta.py
    arenas.py    Control de Arenas (panel de planta en Control del Proceso, no es un PC
                 por colada) sobre betamega_09_variablesdecontrol
    pronostico_semanal.py  pronóstico semanal de rechazo de CSC (gamamega_01_paretopesoperiodo),
                 sección del tab Plan de Producción
frontend/
  torre_v4.html  DASHBOARD ACTIVO (7 tabs, ver §1)
  torre_v3.html, gestion.html, ejecutivo.html, piso.html   versiones anteriores,
                 sus rutas (/v3, /gestion, /ejecutivo, /piso) siguen vivas en main.py
index.html       copia de una versión anterior servida en "/" (legado v1, sin prefijo)
scripts/         ~30 scripts de auditoría/exploración de datos, uso histórico puntual
                 — NO son parte de la app en ejecución, no tocar salvo que se pida
                 explícitamente revisar/re-ejecutar una auditoría
check_ciclo.py   diagnóstico suelto de tiempo de ciclo, no se importa desde backend/
```

**`main.py` es un monolito con 4 generaciones de rutas acumuladas** (`/` legado, `/v2`, `/v3`, `/v4`, más `/piso`, `/ejecutivo`, `/gestion` sueltos) — un refactor en curso ya extrajo Beta, Alfa y Chat a `backend/routers/` (ver commits `Refactor backend (1/N)` a `(3/N)` en el historial), pero el resto de los ~50 endpoints de `main.py` sigue sin modularizar. Si agregas un endpoint nuevo, sigue el patrón de refactor ya empezado (extraer a router en `backend/routers/`, importar lo compartido de `core.py`) en vez de seguir creciendo `main.py`.

**Regla de imports de `core.py` (ya establecida, no romper):** `core.py` no importa nada de `backend.routers.*` — los routers importan de `core.py`, nunca al revés. Evita imports circulares.

## 4. Datos

- MySQL, conexión única vía SQLAlchemy (`backend/core.py`), schema por defecto `ia_fasa` (`DB_SCHEMA` en `.env`). Varias queries referencian explícitamente un **segundo schema en el mismo servidor, `corex_test`** (ej. `corex_test.modelos`, `corex_test.clientes`) — es autoritativo para proceso/cliente, independiente del Excel del Plan de Producción.
- **El usuario de BD (`sapiens`) es SOLO LECTURA.** Todo el backend es de solo lectura por diseño (`main.py` docstring: *"FastAPI backend (READ-ONLY)"*, CORS solo permite `GET`). No agregar endpoints de escritura sin confirmar explícitamente con JC que el permiso de BD cambió.
- **El Plan de Producción Mensual se lee de Corex** (`plan_corex.py` → `ia_fasa.gamamega_01_programaperiodo`, `Periodo` YYMM mensual / YYYYWW semanal) desde oct-2026 — JC confirmó que ya no se usa el Excel. Corex solo trae el detalle por parte (piezas, kg): el encabezado (ventas, presupuesto, línea/desarrollo, inventario) y los ritmos objetivo no están capturados y salen como "no capturado en Corex", nunca se infieren. Orden en `alfa._obtener_plan()`: `programa_produccion_*` (nunca creadas) → Corex → Excel (`plan_lector.py`, solo respaldo para meses fuera de Corex).
- Varias fuentes de datos tienen calidad/cobertura documentada inline en los docstrings de `alfa.py`/`beta.py` (ej. columnas de `cscmega_08ruta` "confirmadas confiables ~93-99%", ETL de química "congelado desde 2025-12-29"). **Leer el docstring del router antes de confiar en una columna** — ya hay decisiones tomadas ahí sobre qué es autoritativo y qué no.
- **2026-10: IT borró de `ia_fasa` toda la familia `cscmega_*`/`alfamega_*`.** Lo que usa `/v4` ya se migró a `betamega_*` (rechazo por ticket: `betamega_01_rechazosbyidticket`, 2023 → hoy). Quedan referencias a tablas borradas en endpoints legados de `main.py` que `/v4` no llama (`/piso`, `/produccion/kpis`, `/colada/{id}`, etc.) — dan 500 si se llaman.
- **Rechazo por pieza = `core.RECHAZO_PZAS_SQL`** (2026-10-28; con columnas de colada para Ejecutivo: `core.PIEZAS_PROCESO_SQL`). **Desde 2026-11-06 vuelve a ser `betamega_01_rechazosbyidticket` para TODOS los meses** (interno + externo): IT rellenó jul-oct-2026 y su rechazo interno coincide 100 % con el registro de piso (`ia_fasa.rechazo`) mes por mes. Respaldo automático: `core.CORTE_B01`, calculado al arrancar el servidor, es el primer mes desde jul-2026 en que b01 trae < 80 % del rechazo interno de piso (meses con ≥ 100 rechazos); desde ahí se usa piso como el 28-oct (piezas vaciadas + `ia_fasa.rechazo`, solo interno, `solo_rechazo_interno` en las respuestas). Sin corte vale `2100-01-01`. Solo se recalcula al reiniciar el servidor. `PIEZAS_PROCESO_SQL` (Ejecutivo) sigue tomando las piezas del vaciado desde jul-2026 (`INICIO_RECHAZO_PISO`; el encabezado de kilos de `betamega_03` se quedó en 2026-08-17) con el rechazo de b01 ligado por `idTicketVaciado`. El vaciado no tiene ni una pieza del 23-jun al 28-jul-2026: esa ventana (`core.HUECO_VACIADO`) toma las piezas de `betamega_aleks_idtickethistorial` (fecha = moldeo, colada = IdColada). Siempre contar piezas con `SUM(pz)`, nunca `COUNT(*)` (los rechazos vienen en filas aparte con `pz=0`). El rechazo se captura ~11 días después del vaciado (67 % en 7 días) y el externo (devoluciones) bastante después: la semana/mes en curso salen bajos.
- **Pedidos / Clientes = `ia_fasa.fdbase`** (2026-11-02): copia viva de `piso_ia.fdbase` (misma estructura e historia desde 2022), cargada a diario desde el 27-oct; `piso_ia.fdbase` sigue congelada en 2026-03-09 y ya no se lee. Es facturación/embarque, va unos días detrás de hoy: los períodos posteriores a su `MAX(fecha)` salen sin dato, no en cero.
- **Partes empeorando** (2026-11-02, `/v3/gestion/partes-empeorando`, 4º botón de Alertas): rechazo de las últimas 4 semanas (cerradas 10 días antes de la referencia por el retraso de captura) contra el año anterior de la misma parte, z de dos proporciones sobre `RECHAZO_PZAS_SQL`. Las tablas `gamamega_00_recomendaciones_*` de CSC hacen lo mismo pero son una foto del 29-oct con datos hasta ago-2026 y sin puesto/elemento de control: NO reemplazan a `gamamega_02_recomendacionescontrol` (puente de protocolos). El 3-nov-2026 CSC recreó el puente (solo periodo semanal 202644, columna `DefectoCritico7d` + `Fuente`; el 15-dic `Fuente` ya no venía y la Torre la lee como opcional con `SELECT *`) y `gamamega_01_paretopesoperiodo` (`nomDefecto7d`): si una consulta da `Unknown column`, revisar primero si CSC renombró la columna.
- **Regla `core.meses_rechazo_no_confiables()`** (< 200 piezas, cero rechazos o, desde jul-2026, vaciado registrado < 50 % de lo moldeado — jul-2026) — la usan Beta, simulaciones, pronóstico, Ejecutivo y PC-6 para no mostrar un 0% falso. No reemplazarla por una fecha fija.
- **Avance/ritmo de producción = piezas VACIADAS** (`betamega_00_ticketsconvaciadodirecto`, completa), no terminadas: `betamega_08_ticketrutacritica` registra ~1 de cada 7 piezas desde oct-2026 y `FHrDESM` está en cero. Así lo usan Alfa, Beta (partes activas), seguimiento mensual, Riesgo del Plan y plan semanal (2026-10-25). Ciclo molde→vaciado = `vdir.FHrVaciado − betamega_aleks_idtickethistorial.FHrMoldeo`; desmoldeo/limpieza solo existen en `betamega_08` y se reportan con su muestra. `_referencia_actual_flujo()` se ancla en el último día con vaciado real.
- **Control del Proceso (2026-10-26) ya no lee `betamega_03`** (~1 % de los tickets desde jul-2026). Coladas y piezas salen de `betamega_aleks_idtickethistorial` (ticket→IdColada) + `ticketsconvaciadodirecto` + `betamega_00_coladaprocesodemoras` (encabezado; su `Horno124` es la numeración del horno que usa todo lo demás). PC-2 liga el análisis FINAL del SpectroMAX por el `Note` (colada + clase + horno), validado 344/346 contra la liga oficial. PC-4/5/6/7 solo califican si su fuente (b06/b08/b01) cubre ≥ `COBERTURA_MIN_PCT` (50 %) de las piezas de la colada; si no, GRIS con la muestra. PC-6 es GRIS en meses de rechazo no confiable. Todo en `core.evaluar_pcs_colada()`, compartida por la lista, el detalle y las alertas.
- **Resumen de control (2026-11-08)**, arriba de Control del Proceso (`backend/routers/control_resumen.py`, `/v3/gestion/resumen-control`): universo de la ventana, coladas limpias/ámbar/rojo, piezas expuestas y matriz PC × estado con cobertura. La gravedad de la colada es el peor estado de PC-1 a PC-4 (riesgo de producto); PC-5 a PC-7 van aparte. Mismo día: la ventana ya **no tiene tope de 60 coladas** (se cortaba en ~2 días; 7 días = ~170 coladas en ~7 s) y hay opción de 7 días. **Calibraciones propuestas, pendientes de Calidad:** PC-1 cuenta un material fuera arriba de `PC1_MARGEN`=2× la tolerancia de báscula y ROJO arriba de `PC1_GRAVE_PCT`=5 % de su receta (antes 46 % de las coladas salía ÁMBAR por redondeo); PC-4 se evalúa por ticket contra `m_tmin`/`m_tmax` con 5 °C de margen, grave = frío o > 15 °C arriba, ROJO si > 1/3 de los tickets son graves (antes 38 % de los tickets salía 1-5 °C arriba y pintaba casi todo ROJO). Los retornos > 30 % se reportan aparte y no colorean: comparando cada parte contra sí misma no se asocian a más rechazo. `evaluar_carril(..., estado_calculado=)` existe para PCs cuya gravedad no cabe en un solo umbral de %. **Desglose por PC** (clic en un renglón, `/v3/gestion/resumen-control/pc/{pc}`): Pareto de causas, horno × día, clase de hierro y coladas fuera. Las causas salen de `core.causas_pcs()` (material, elemento alto/bajo, alerta ITACA, frío/caliente, defecto), que cada colada de la ventana ya trae en `causas` junto con su `clase` (la del análisis o, sin análisis, la dominante de sus piezas) -- sin consultas extra; es la base prevista para las herramientas de Agente Beta. **Protocolos provisionales** (2026-11-08, `backend/protocolos.py`): P-01 a P-07 eran solo códigos; ahora traen acción en ámbar/rojo, responsable, tiempo (latencia del carril) y criterio de liberación, aprobados por JC mientras Calidad valida. PC-3 tiene variante nodular (clase con forma de grado A536): el rojo NO detiene el horno, pide inspección reforzada. Se muestran en el desglose por PC, en cada alerta (`accion` en `/v3/gestion/alertas`) y en el detalle de colada (`/v3/gestion/protocolos-provisionales`). Cuando Calidad redacte los oficiales se reemplaza el catálogo, no la Torre. Anclados al Plan de Control de CSC: cada protocolo lista sus variables (OPE-FUS-005, LAB-FUS-002, OPE-FUS-010/021/022, OPE-FUS-018/019, OPE-AF2-016) y el responsable sale en vivo de "Controlar" (`plan_control_lector`, caché 10 min); PC-2 y PC-3 tienen variante nodular que empieza por verificar la vida del tratamiento (OPE-FUS-022, 13 min) y el FeSiMg.
- **Flujo y rastreo (2026-11-08, `backend/routers/flujo_rastreo.py`, `/v3/gestion/flujo-rastreo`)** reemplaza el kanban por etapa de Control del Proceso (vista "Por horno y rastreo"; "Por No. Parte" sigue igual): indicadores, embudo de % de piezas con registro por etapa y su tabla fuente, línea de tiempo de coladas por horno coloreada por gravedad (⚑ = señal fuerte) y piezas moldeadas SIN registro de vaciado por antigüedad (30 días). El kanban ponía casi todo en "En vaciado" porque b08 registra ~1 de cada 7 piezas. Cada colada trae `rastreo` (piezas por etapa) y `ts_ultimo_vaciado`. No hay etapa "resultado": una pieza vaciada cuenta como OK hasta que se registra un rechazo. Hallazgo 8-nov: ~23-35 % de las piezas moldeadas asignadas a una colada no tienen registro en `betamega_00_ticketsconvaciadodirecto` aun 14-30 días después (¿vaciados indirectos en otra tabla?). **Espera molde → vaciado (2026-11-23, `/v3/gestion/espera-moldeo`)**: indicador INFORMATIVO dentro de Flujo y rastreo (piezas vaciadas en la ventana: < 2 h / 2-24 h / > 24 h entre `aleks.FHrMoldeo` y `vdir.FHrVaciado`, partes con más piezas fuera, últimas 5 semanas). No es PC ni colorea coladas: validado por pieza en dos mitades de 2026 (> 24 h fierro frío + tierra suelta ×1.38/×1.37; < 2 h tirado + corazón ×1.43/×1.30), pero por colada ningún umbral se sostuvo y el rechazo total no cambia (`scripts/causa_raiz/pc8_validacion.py`). La sopladura no depende de la espera.
- **Tablero de riesgo por parte (2026-11-08, `backend/routers/calidad_partes.py`, `/v3/calidad/partes-tablero`)** arriba de Calidad del Producto > Todas las partes; la lista anterior queda plegada. Envuelve `main.v2_riesgo_partes` (import diferido para evitar el ciclo) y agrega costo (ton rechazadas × `COSTO_TON_USD` promedio de la ventana), tendencia contra la ventana anterior del mismo largo (≥ 50 piezas y ≥ 3 pp), piezas vaciadas en 14 días, defecto dominante (compuerta 1 de Beta) y cuadrante (volumen ≥ mediana × tasa ajustada ≥ global). Caché 30 min; primera carga ~40 s (dos ventanas con el modelo). Al 8-nov: 1,378 t y $3.31 M en 12 meses, 28 partes = 80 % del costo.
- **¿A qué clientes les estamos fallando? (2026-11-08, `backend/routers/clientes_fallas.py`, `/v3/clientes/fallas`)** arriba de la pestaña Clientes · Pedidos · Partes. Separa rechazo EXTERNO (`IntExt='Ext'` = devolución del cliente, por `FechaRechazo`; llega ~61 días después del vaciado) de INTERNO (por fecha de vaciado), por cliente vía `main._resolver_clientes`. **% devuelto por COHORTE (2026-11-09)**: de las piezas fundidas en la ventana que salieron buenas (vaciadas − rechazo interno), cuántas devolvió el cliente (Ext por `FHrVaciado`); los últimos ~2 meses siguen acumulando devoluciones (`incompleto` en la tendencia). Antes era devoluciones por fecha de regreso / piezas de `fdbase`: poblaciones distintas por el desfase de ~2 meses, y con ventanas cortas un cliente salía con más devuelto que embarcado. `fdbase` queda solo para volumen (toneladas). `fdbase` sin renglones `-SURCH` (recargos, no piezas). fdbase no trae precio ni fecha compromiso: costo con $/t de Finanzas y sin puntualidad. Al 9-nov (12 m, por cohorte): 1,167 devueltas (2.9 %); Ingersoll Rand 57 % (sopladura en X620…), Carrier 15 %, Sumitomo 6.6 %. **Ficha única del cliente (2026-11-09, `/v3/clientes/ficha`)**: pestañas Calidad / Pedidos (90 días, partes con su tasa de devolución con ese cliente, ⚑ y **devoluciones esperadas** = piezas embarcadas en 60 días × tasa de la parte, estimación) / Tendencia mensual (toneladas, % devuelto, % interno; mes en curso sin % interno). Elegir un cliente en la matriz, el ranking o la lista abre la misma ficha y lleva la gráfica de toneladas al mismo cliente; la lista de pedidos de abajo muestra % devuelto / % interno / ⚑ del tablero (`pedBadgeCliente`).
- **Aseguramiento de calidad (2026-11-09, `/v3/clientes/aseguramiento` en `clientes_fallas.py`)**, panel arriba de la pestaña Clientes: **efectividad de contención** = rechazo interno / (interno + externo) de las piezas fundidas en la ventana, PPM de cliente (externo por millón de buenas) y % que llega bien; dona, tendencia mensual con meta (`META_CONTENCION` 95 % verde, 85 % ámbar: PROPUESTA mientras Calidad fija la oficial; últimos 2 meses incompletos, salen inflados), contención por defecto y por cliente (también en la ficha). Al 9-nov (12 m): 83.9 %, 28,672 PPM, 97.1 % llega bien; sopladura (61 %) y rechupe (70 %) = 71 % de las devoluciones; Ingersoll 52 %.
- `core.py::rango()` sin fechas explícitas **cae a un mes hardcodeado** (`2025-12-01` a `2025-12-31`), no a "los últimos N días". Si un endpoint parece devolver datos viejos sin razón aparente, es probablemente esto.

## 5. Agentes Alfa / Beta / Chat

- **Alfa** (`backend/routers/alfa.py`): responde "¿vamos a cumplir la entrega de esta parte/cliente?" cruzando ritmo real por etapa + proceso/cliente (autoritativo) + saldo pendiente (no autoritativo, se degrada con gracia si la tabla no existe).
- **Beta** (`backend/routers/beta.py`): riesgo de calidad, cruzando criticidad histórica (`gamamega_01_riesgodefectoparte`, verificada fila a fila contra tabulación manual de Carlos Cruz) con la química real de las últimas 30 coladas de la parte (`core.quimica_de_parte()`: análisis FINAL ligado por el Note como PC-2, por elemento cuántas coladas salieron fuera de especificación; desde 2026-10-26) — **dos compuertas de datos que nunca se mezclan**.
- **Chat** (`backend/routers/chat.py`): capa conversacional real (tool-use) sobre Alfa/Beta usando `anthropic` SDK, modelo **`claude-opus-5`**. Las "tools" son wrappers delgados que llaman directo a las funciones Python de Alfa/Beta (mismo proceso, sin HTTP) — **regla dura del system prompt: el agente solo puede afirmar lo que vino de un resultado de tool, nunca inventa datos.** Si tocas `chat.py`, no debilitar esa regla.
- **Selector de horizonte** (2026-10-03): botones Mes actual/Trimestre/Semestre/Año en ambas pestañas (`AF_PERIODO`/`BT_PERIODO` en `torre_v4.html`, mandado como `ChatRequest.periodo` al chat). Única fuente de verdad del mapeo horizonte→días/meses: `HORIZONTES` en `chat.py` (el frontend duplica el mismo literal en `PERIODOS_JS`, sin paso de build que los comparta — si se cambia uno, cambiar el otro a mano). `cuello_de_botella` tiene tope técnico de 30 días y `evaluar_parte`/`partes_de_cliente`/`listar_clientes_con_actividad` de 90 — Semestre/Año se clampean al máximo soportado y el modelo lo aclara, **no se suben esos topes** (decisión explícita, no tocarlos sin pedir confirmación). Beta's criticidad histórica (fija 2023+2025) y compuerta química (freshness check) **no son periodizables** — el selector ahí solo afecta `tendencia_mensual_rechazo`. **Señal fuerte (Agente Beta automático, 2026-11-08, `control_resumen.senales_beta`):** colada en ROJO de PC-1 a PC-4 con una parte cuyo defecto dominante histórico está ligado a ese PC (`DEFECTOS_POR_PC`, propuesta pendiente de Calidad) y que rechaza ≥ `SENAL_PCT_MIN`=3 %; ordena "Atender primero" y marca ⚑ en el desglose. NO usar `FlagCriticidadDefectoParte` solo: marca concentración (z), no rechazo alto -- 60 de 66 partes lo traían y 52 de 61 coladas rojas salían fuertes. **Control del Proceso en el chat (2026-11-08):** tools `resumen_control_proceso`, `desglose_punto_control` y `detalle_colada_control` (mismas funciones y caché que la pestaña, tope 336 h) + regla en el system prompt de Beta: solo recomienda acciones del protocolo provisional, siempre dice que es provisional, y cruza las partes con `riesgo_calidad_parte`. **Lectura del turno** (`/v3/gestion/resumen-control/lectura`): 3 frases de Beta (qué pasó, por qué importa, qué atender) con UNA llamada al modelo sin tools sobre el JSON del resumen + desglose del PC con más rojos; caché por ventana en bloques de 30 min; sin API devuelve `disponible:false` y el tablero sigue. **Validación del semáforo** (`/v3/gestion/resumen-control/validacion`, botón al pie del resumen): coladas de hace 12 a 54 días con PC-6 evaluable; por PC y estado, rechazo real vs esperado por la mezcla de partes (lift) y lo mismo solo con sus defectos ligados. Primer resultado (8-nov, 941 coladas 15-sep a 27-oct): NINGÚN PC predice rechazo (química ×0.89, ITACA ×1.03, temperatura ×1.10 débil; señal fuerte ×1.05; con sus defectos solo ITACA ×1.10 vs ×0.94). **Recalibración (18-nov-2026, propuesta pendiente de Calidad):** con 1,905 coladas (14-ago a 6-nov) y el VALOR medido de cada PC (desviación por material, elemento en múltiplos de tolerancia, cada alerta ITACA, fracción de tickets fríos/calientes) ningún umbral se sostuvo en las dos mitades del periodo (frío ×1.21 → ×0.99; S alto ×0.91 → ×1.59; caliente ×0.98 / ×1.02). Los colores significan **cumplimiento de especificación, no riesgo de rechazo** (lo dice la leyenda). Cambios: PC-4 solo pinta ROJO con algún ticket frío (debajo de `m_tmin`), el caliente queda informativo (alarmas de PC-4 37 % → 5 %); PC-2 no cuenta el Mg para el % y si está fuera deja ÁMBAR «por confirmar» (en 156 coladas salió muy por debajo de spec sin más rechazo ni peor nodularización: ¿muestra antes del tratamiento?). Coladas limpias 41 % → 62 %. El C casi no se evalúa (`Ct_Fx` ≠ 'S' en la mayoría de las clases). Análisis reproducible en `scripts/recalibracion_semaforo_2026-11-18/`. **Panel lateral de Beta** (`#bp-panel`, botón flotante en Control del Proceso): instancia aparte de `crearChatAgente` (historial propio) que manda `contexto` (resumen / desglose de un PC / colada + ventana, `bpContextoTxt()`) y el backend lo agrega al system prompt; las preguntas sugeridas cambian con lo que se abre (`setBetaCtx`). Los botones "🤖 Pregúntale a Beta" del desglose y del detalle de colada abren ese panel (`preguntarABeta()`), ya no cambian de pestaña. `muestra_suficiente`/`procesos_sin_dato`/`confiable` son los campos que las tools usan para avisar cuando la ventana no alcanza para ser representativa, en vez de devolver un número engañoso.

## 6. Convenciones observadas en este repo

- Los módulos clave (`core.py`, `alfa.py`, `beta.py`, `plan_lector.py`) llevan un docstring de cabecera que explica **por qué** están estructurados así, decisiones de diseño y qué se descartó — no qué hace cada función. Si edita o crea un módulo nuevo en `backend/`, seguir ese mismo estilo (ya es el estándar real del proyecto, no una sugerencia externa).
- Mensajes de commit narran la razón del cambio, no solo el qué (`"Corregir supuesto de freeze desactualizado en alfamega_01_rechazosbyidticket"`, no `"fix bug"`). Refactors grandes se numeran explícitamente (`Refactor backend (1/N)`, `(2/N)`, `(3/N)`) para que el historial se lea como una serie.
- `.gitignore` excluye `*.xlsx`, `logs/`, `.env`, `__pycache__/` — el Excel del Plan de Producción y los logs de ejecución son locales a cada máquina, no se versionan.

## 7. Estado / historial reciente (ver `git log` para más)

Commits más recientes al momento de escribir esto: fix de `NameError` en `/v2/ejecutivo/pronostico` sobre `_ALFAMEGA_MONTHLY`, y la extracción de Chat a router (paso 3 del refactor de `main.py`). El refactor de extracción a `routers/` está en progreso activo — antes de asumir dónde vive una función, revisar si ya se movió a `core.py` o a algún router.

## 8. Cómo trabajar en este repo

- Es de solo lectura contra la BD real de producción de FASA — cualquier cambio que implique escribir a `ia_fasa`/`corex_test` requiere confirmación explícita de JC, no es una decisión de implementación.
- Antes de tocar `main.py`, correr `tests/smoke_v4.js` con el backend levantado (§2) para tener una línea base.
- No hay `requirements-dev.txt` ni linter configurado en este repo — no asumir convenciones de estilo (black/ruff/etc.) que no estén ya en uso.
- `scripts/` es un cajón de auditorías históricas puntuales (muchas con sufijos `_v2`, `_v3`, `b`, `c`, `d` — iteraciones dejadas ahí, no una API estable). No reutilizar ni "limpiar" sin que se pida explícitamente — a diferencia del CSS muerto de MindBridge, aquí no está claro qué script sigue siendo relevante para alguna auditoría futura.
