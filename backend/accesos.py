"""
Accesos a la Torre: usuarios, contraseñas, sesiones y perfiles (2026-12-15).

Por qué está hecho así:
- La BD de FASA es de solo lectura (usuario sapiens), así que los usuarios NO
  pueden vivir ahí. Viven en `backend/data/accesos/usuarios.json`, fuera de git,
  junto con la llave que firma las sesiones (`secreto.key`). Si la carpeta se
  borra, la Torre pide crear otra vez al administrador; no se pierde nada de FASA.
- Contraseñas con scrypt de la biblioteca estándar (sin dependencias nuevas que
  instalar en la máquina de FASA). Nunca se guarda ni se registra la contraseña.
- Sesión = cookie HttpOnly firmada con HMAC (usuario, versión, vencimiento). Cada
  petición vuelve a leer al usuario: desactivarlo o cambiarle la contraseña sube
  su `version` y corta al instante las sesiones abiertas, sin tabla de sesiones.
  La sesión dura un turno (12 h).
- Dos perfiles por ahora (decisión de JC, 15-dic): `admin` (ve todo y administra
  usuarios) y `direccion` (gerencias y dirección: ve todas las pestañas y los
  agentes, no administra). Piso queda para después.
- El middleware protege TODO salvo la página de entrada, su API y /health. Las
  páginas sin sesión se mandan a /login; la API responde 401 (el frontend, al
  ver 401, regresa a /login).
- Las contraseñas las fija el administrador. El primer administrador se crea en
  la terminal de la máquina (`python -m backend.accesos crear-admin <usuario>`),
  nunca por la web: así nadie de la red puede adueñarse de una Torre recién
  instalada.
"""

import base64
import getpass
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import threading
import time
from pathlib import Path

# TORRE_ACCESOS_DIR solo para pruebas (carpeta desechable); en uso normal, backend/data/accesos
DIR = Path(os.environ.get("TORRE_ACCESOS_DIR") or Path(__file__).parent / "data" / "accesos")
USUARIOS_JSON = DIR / "usuarios.json"
SECRETO = DIR / "secreto.key"

COOKIE = "torre_sesion"
DURACION_S = 12 * 3600
PERFILES = {"admin": "Administrador", "direccion": "Gerencias y Dirección"}
MIN_CLAVE = 8

# Bloqueo por intentos fallidos (en memoria, por usuario + IP)
MAX_FALLOS = 5
BLOQUEO_S = 10 * 60

_lock = threading.Lock()
_fallos: dict = {}


# ── almacenamiento ──────────────────────────────────────────────────────────

def _leer() -> dict:
    if not USUARIOS_JSON.exists():
        return {"usuarios": {}}
    return json.loads(USUARIOS_JSON.read_text(encoding="utf-8"))


def _escribir(data: dict) -> None:
    DIR.mkdir(parents=True, exist_ok=True)
    tmp = USUARIOS_JSON.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, USUARIOS_JSON)


def _secreto() -> bytes:
    if not SECRETO.exists():
        DIR.mkdir(parents=True, exist_ok=True)
        SECRETO.write_bytes(secrets.token_bytes(32))
    return SECRETO.read_bytes()


def hay_admin() -> bool:
    return any(u.get("perfil") == "admin" and u.get("activo")
               for u in _leer()["usuarios"].values())


# ── contraseñas ─────────────────────────────────────────────────────────────

def _hash(clave: str, sal: bytes) -> str:
    h = hashlib.scrypt(clave.encode("utf-8"), salt=sal, n=2 ** 14, r=8, p=1, dklen=32)
    return base64.b64encode(h).decode()


def _nueva_clave(clave: str) -> dict:
    sal = secrets.token_bytes(16)
    return {"sal": base64.b64encode(sal).decode(), "hash": _hash(clave, sal)}


def _clave_ok(u: dict, clave: str) -> bool:
    sal = base64.b64decode(u["sal"])
    return hmac.compare_digest(_hash(clave, sal), u["hash"])


def validar_clave(clave: str) -> str | None:
    if len(clave or "") < MIN_CLAVE:
        return f"La contraseña debe tener al menos {MIN_CLAVE} caracteres."
    return None


def normalizar_usuario(usuario: str) -> str:
    return (usuario or "").strip().lower()


def validar_usuario(usuario: str) -> str | None:
    if not re.fullmatch(r"[a-z0-9._-]{3,40}", usuario):
        return "El usuario debe tener de 3 a 40 letras sin acento, números, punto, guion o guion bajo."
    return None


# ── sesiones ────────────────────────────────────────────────────────────────

def _firmar(payload: str) -> str:
    return hmac.new(_secreto(), payload.encode(), hashlib.sha256).hexdigest()


def crear_token(usuario: str) -> str:
    u = _leer()["usuarios"][usuario]
    payload = f"{usuario}|{u.get('version', 1)}|{int(time.time()) + DURACION_S}"
    raw = f"{payload}|{_firmar(payload)}"
    return base64.urlsafe_b64encode(raw.encode()).decode()


def usuario_de_token(token: str | None) -> dict | None:
    """Devuelve {usuario, nombre, perfil} si la sesión es válida, si no None."""
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode()).decode()
        usuario, version, vence, firma = raw.split("|")
    except Exception:
        return None
    if not hmac.compare_digest(firma, _firmar(f"{usuario}|{version}|{vence}")):
        return None
    if int(vence) < time.time():
        return None
    u = _leer()["usuarios"].get(usuario)
    if not u or not u.get("activo") or str(u.get("version", 1)) != version:
        return None
    return {"usuario": usuario, "nombre": u.get("nombre") or usuario, "perfil": u["perfil"]}


# ── entrada ─────────────────────────────────────────────────────────────────

def autenticar(usuario: str, clave: str, ip: str) -> tuple[dict | None, str | None]:
    usuario = normalizar_usuario(usuario)
    k = (usuario, ip)
    ahora = time.time()
    with _lock:
        n, desde = _fallos.get(k, (0, ahora))
        if n >= MAX_FALLOS and ahora - desde < BLOQUEO_S:
            mins = int((BLOQUEO_S - (ahora - desde)) // 60) + 1
            return None, f"Demasiados intentos. Intenta de nuevo en {mins} min."
    u = _leer()["usuarios"].get(usuario)
    if u and u.get("activo") and _clave_ok(u, clave or ""):
        with _lock:
            _fallos.pop(k, None)
        data = _leer()
        data["usuarios"][usuario]["ultimo_acceso"] = time.strftime("%Y-%m-%d %H:%M")
        _escribir(data)
        return {"usuario": usuario, "nombre": u.get("nombre") or usuario, "perfil": u["perfil"]}, None
    with _lock:
        n, desde = _fallos.get(k, (0, ahora))
        if ahora - desde >= BLOQUEO_S:
            n, desde = 0, ahora
        _fallos[k] = (n + 1, desde)
    return None, "Usuario o contraseña incorrectos."


# ── administración ──────────────────────────────────────────────────────────

def listar() -> list:
    out = []
    for usuario, u in sorted(_leer()["usuarios"].items()):
        out.append({"usuario": usuario, "nombre": u.get("nombre") or "", "perfil": u["perfil"],
                    "perfil_nombre": PERFILES.get(u["perfil"], u["perfil"]),
                    "activo": bool(u.get("activo")), "creado": u.get("creado"),
                    "ultimo_acceso": u.get("ultimo_acceso")})
    return out


def crear(usuario: str, nombre: str, perfil: str, clave: str) -> str | None:
    usuario = normalizar_usuario(usuario)
    err = validar_usuario(usuario) or validar_clave(clave)
    if err:
        return err
    if perfil not in PERFILES:
        return "Perfil no válido."
    with _lock:
        data = _leer()
        if usuario in data["usuarios"]:
            return "Ese usuario ya existe."
        data["usuarios"][usuario] = {"nombre": (nombre or "").strip(), "perfil": perfil, "activo": True,
                                     "version": 1, "creado": time.strftime("%Y-%m-%d %H:%M"),
                                     **_nueva_clave(clave)}
        _escribir(data)
    return None


def modificar(usuario: str, *, activo: bool | None = None, clave: str | None = None,
              perfil: str | None = None, nombre: str | None = None, quien: str = "") -> str | None:
    with _lock:
        data = _leer()
        u = data["usuarios"].get(usuario)
        if not u:
            return "Ese usuario no existe."
        admins_activos = [k for k, v in data["usuarios"].items() if v["perfil"] == "admin" and v.get("activo")]
        quita_admin = (activo is False or (perfil and perfil != "admin")) and u["perfil"] == "admin"
        if quita_admin and admins_activos == [usuario]:
            return "No se puede: es el único administrador activo."
        if usuario == quien and activo is False:
            return "No puedes desactivar tu propio usuario."
        corta_sesiones = False
        if clave is not None:
            err = validar_clave(clave)
            if err:
                return err
            u.update(_nueva_clave(clave))
            corta_sesiones = True
        if activo is not None:
            u["activo"] = bool(activo)
            corta_sesiones = corta_sesiones or not activo
        if perfil is not None:
            if perfil not in PERFILES:
                return "Perfil no válido."
            corta_sesiones = corta_sesiones or perfil != u["perfil"]
            u["perfil"] = perfil
        if nombre is not None:
            u["nombre"] = nombre.strip()
        if corta_sesiones:
            u["version"] = int(u.get("version", 1)) + 1
        _escribir(data)
    return None


# ── terminal: primer administrador ──────────────────────────────────────────

def _cli(argv: list) -> int:
    if len(argv) < 2 or argv[0] not in ("crear-admin", "cambiar-clave"):
        print("Uso:\n  python -m backend.accesos crear-admin <usuario>\n"
              "  python -m backend.accesos cambiar-clave <usuario>")
        return 2
    usuario = normalizar_usuario(argv[1])
    c1 = getpass.getpass("Contraseña: ")
    c2 = getpass.getpass("Repite la contraseña: ")
    if c1 != c2:
        print("Las contraseñas no coinciden.")
        return 1
    if argv[0] == "crear-admin":
        err = crear(usuario, input("Nombre (opcional): "), "admin", c1)
    else:
        err = modificar(usuario, clave=c1, activo=True)
    print(err or f"Listo: {usuario}.")
    return 1 if err else 0


if __name__ == "__main__":
    sys.exit(_cli(sys.argv[1:]))
