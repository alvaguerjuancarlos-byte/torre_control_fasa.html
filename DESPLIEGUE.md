# Torre de Control FASA — despliegue en servidor

Guía para instalar la Torre en un servidor propio (Linux o Windows). La aplicación es un solo proceso
FastAPI que sirve la API y el tablero (HTML sin paso de compilación) y lee la base MySQL de FASA con un
usuario de solo lectura. Detalle técnico completo en `CLAUDE.md`.

## 1. Requisitos

- Python 3.12 o más nuevo (hoy corre en 3.14.5). 2 vCPU y 4–8 GB de RAM.
- Salida a internet hacia:
  - la base MySQL de FASA (puerto 3306);
  - `api.anthropic.com` (agentes Alfa y Beta).
- **IP fija de salida.** FASA tiene que autorizar esa IP en su MySQL, igual que hoy tiene autorizada
  la de JC.
- Importante: hoy la conexión a MySQL **no va cifrada** (sin TLS). Antes de producción, pedir a TI de FASA
  una VPN entre el servidor y FASA, o MySQL con TLS y lista de IPs permitidas.

## 2. Instalación

```bash
python3 -m venv .venv
source .venv/bin/activate            # Windows: .venv\Scripts\activate
pip install -r backend/requirements-probado.txt   # versiones exactas probadas
# (alternativa con rangos: pip install -r backend/requirements.txt)
```

`scikit-learn` debe quedar en 1.9.0: el modelo `backend/models/rf_rechazo_v2.joblib` se entrenó con esa
versión.

## 3. Configuración

Copiar `.env.example` a `.env` en la raíz y llenar:

| Variable | Qué es |
|---|---|
| `DB_HOST`, `DB_PORT`, `DB_USER`, `DB_PWD`, `DB_SCHEMA` | Base de FASA, usuario de solo lectura (`DB_SCHEMA=ia_fasa`). JC entrega las credenciales por un canal seguro, nunca en el ZIP |
| `ANTHROPIC_API_KEY` | Llave de Anthropic para los agentes |
| `TORRE_PLAN_DIR` | Opcional. Carpeta con el Plan de Producción Mensual en Excel (`Plan 08 Agosto.xlsx`…). Es respaldo: el plan se lee en vivo de Corex |
| `TORRE_PLAN_CONTROL_DIR` | Opcional. Carpeta con el Plan de Control (`Var Proceso <ÁREA>.xlsx`). Sin ella, ese panel sale vacío |
| `TORRE_ACCESOS_DIR` | Opcional. Carpeta de usuarios y llave de sesiones; por defecto `backend/data/accesos` |

`.env` y `backend/data/accesos/` nunca van a git ni en el ZIP.

## 4. Primer administrador

Los usuarios no viajan en el ZIP. El primer administrador se crea en la terminal del servidor (nunca por
la web):

```bash
python -m backend.accesos crear-admin <usuario>
python -m backend.accesos cambiar-clave <usuario>   # si se olvida
```

Después, el administrador da de alta a los gerentes en `/usuarios`. Perfiles: `admin` y `direccion`.

## 5. Arrancar

```bash
python -m uvicorn backend.main:app --host 127.0.0.1 --port 8000 --proxy-headers --forwarded-allow-ips=127.0.0.1
```

- Poner un proxy con HTTPS al frente (Caddy, Nginx o IIS) que reenvíe a `127.0.0.1:8000`. Con
  `--proxy-headers`, la cookie de sesión sale marcada como segura (solo HTTPS).
- Correrlo como servicio con reinicio automático: systemd en Linux; NSSM o el Programador de tareas en
  Windows. En Linux se puede usar `arrancar.sh`.
- Comprobar con `GET /health` (no pide sesión). El tablero está en `/v4`; sin sesión redirige a `/login`.

Ejemplo de Caddy (`/etc/caddy/Caddyfile`):

```
torre.ejemplo.com {
    reverse_proxy 127.0.0.1:8000
}
```

## 6. Qué hace el servidor solo

- **Al arrancar** precalienta en un hilo, en secuencia, las consultas lentas (ITACA, pronóstico semanal y
  plan semanal). Tarda 1 a 2 minutos; mientras tanto la primera vista puede ir lenta.
- **Cada lunes a las 05:30** recalcula la causa raíz (`scripts/causa_raiz/generar.py`) en un proceso
  aparte y escribe `backend/data/causa_raiz.json`. Si el servidor estuvo apagado, lo hace al arrancar.
  La bitácora queda en `logs/causa_raiz_semanal.log`.
- Necesita **escritura** en `backend/data/` y `logs/`.

## 7. Respaldos

Respaldar a diario `backend/data/` (usuarios, llave de sesiones, causa raíz) y `.env`. Lo demás se
reconstruye desde el ZIP o desde git.

## 8. Prueba de humo (opcional)

```bash
cd tests && npm install && npx playwright install chromium
TORRE_BASE=https://torre.ejemplo.com TORRE_USUARIO=<usuario> TORRE_CLAVE=<clave> node smoke_v4.js
```

## 9. Contenido del ZIP

| Carpeta | Qué trae |
|---|---|
| `backend/` | API, reglas de negocio, agentes, modelo de ML (`models/`), causa raíz calculada (`data/causa_raiz.json`) |
| `frontend/` | Tablero `/v4` y páginas de acceso |
| `scripts/causa_raiz/` | Recálculo semanal de causa raíz (lo llama el servidor) |
| `tests/` | Prueba de humo con Playwright |
| `CLAUDE.md` | Documentación técnica completa |
| `DESPLIEGUE.md`, `.env.example`, `arrancar.sh`, `arrancar.bat` | Esta guía y arranque |

No trae: credenciales, usuarios, Excel de FASA, scripts de auditoría ni resultados de análisis.
