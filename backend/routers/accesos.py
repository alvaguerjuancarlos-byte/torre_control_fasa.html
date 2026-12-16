"""
Rutas de accesos: entrada/salida, "¿quién soy?" y administración de usuarios.

El middleware (`proteger`) vive aquí y lo instala main.py. Ver backend/accesos.py
para el porqué del diseño. Estas rutas escriben SOLO el archivo local de
usuarios, nunca la BD de FASA (que sigue de solo lectura).
"""

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from pydantic import BaseModel

from backend import accesos as A

router = APIRouter()

FRONT = Path(__file__).parent.parent.parent / "frontend"
LIBRES = {"/login", "/api/auth/login", "/api/auth/estado", "/health", "/favicon.ico"}
NO_CACHE = {"Cache-Control": "no-cache, no-store, must-revalidate"}


def _es_pagina(request: Request) -> bool:
    return request.method == "GET" and "text/html" in request.headers.get("accept", "")


async def proteger(request: Request, call_next):
    path = request.url.path
    if path in LIBRES:
        return await call_next(request)
    # Las escrituras solo desde la misma Torre (refuerzo además de SameSite=Lax)
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origen = request.headers.get("origin")
        if origen and origen.split("://", 1)[-1] != request.headers.get("host"):
            return JSONResponse({"detail": "Origen no permitido"}, status_code=403)
    u = A.usuario_de_token(request.cookies.get(A.COOKIE))
    if not u:
        if _es_pagina(request):
            return RedirectResponse(url="/login", status_code=303)
        return JSONResponse({"detail": "Sesión vencida o no iniciada"}, status_code=401)
    request.state.usuario = u
    return await call_next(request)


def _admin(request: Request) -> dict:
    u = getattr(request.state, "usuario", None)
    if not u or u["perfil"] != "admin":
        raise HTTPException(status_code=403, detail="Solo el administrador")
    return u


# ── páginas ─────────────────────────────────────────────────────────────────

@router.get("/login", include_in_schema=False)
def pagina_login(request: Request):
    if A.usuario_de_token(request.cookies.get(A.COOKIE)):
        return RedirectResponse(url="/v4", status_code=303)
    return FileResponse(FRONT / "login.html", media_type="text/html", headers=NO_CACHE)


@router.get("/usuarios", include_in_schema=False)
def pagina_usuarios(request: Request):
    u = getattr(request.state, "usuario", None)
    if not u or u["perfil"] != "admin":
        return RedirectResponse(url="/v4", status_code=303)
    return FileResponse(FRONT / "usuarios.html", media_type="text/html", headers=NO_CACHE)


# ── API de sesión ───────────────────────────────────────────────────────────

class Entrada(BaseModel):
    usuario: str
    clave: str


@router.get("/api/auth/estado")
def estado():
    return {"hay_admin": A.hay_admin()}


@router.post("/api/auth/login")
def login(datos: Entrada, request: Request):
    if not A.hay_admin():
        raise HTTPException(status_code=409, detail="Falta crear al administrador en la terminal de la máquina.")
    ip = request.client.host if request.client else "?"
    u, err = A.autenticar(datos.usuario, datos.clave, ip)
    if not u:
        raise HTTPException(status_code=401, detail=err)
    resp = JSONResponse({"ok": True, **u})
    resp.set_cookie(A.COOKIE, A.crear_token(u["usuario"]), max_age=A.DURACION_S,
                    httponly=True, samesite="lax", secure=request.url.scheme == "https")
    return resp


@router.post("/api/auth/logout")
def logout():
    resp = JSONResponse({"ok": True})
    resp.delete_cookie(A.COOKIE)
    return resp


@router.get("/api/auth/yo")
def yo(request: Request):
    u = request.state.usuario
    return {**u, "perfil_nombre": A.PERFILES.get(u["perfil"], u["perfil"])}


# ── administración ──────────────────────────────────────────────────────────

class NuevoUsuario(BaseModel):
    usuario: str
    nombre: str = ""
    perfil: str = "direccion"
    clave: str


class Cambio(BaseModel):
    activo: Optional[bool] = None
    clave: Optional[str] = None
    perfil: Optional[str] = None
    nombre: Optional[str] = None


@router.get("/api/admin/usuarios")
def admin_listar(request: Request):
    _admin(request)
    return {"usuarios": A.listar(), "perfiles": A.PERFILES, "min_clave": A.MIN_CLAVE}


@router.post("/api/admin/usuarios")
def admin_crear(datos: NuevoUsuario, request: Request):
    _admin(request)
    err = A.crear(datos.usuario, datos.nombre, datos.perfil, datos.clave)
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}


@router.post("/api/admin/usuarios/{usuario}")
def admin_modificar(usuario: str, datos: Cambio, request: Request):
    yo_ = _admin(request)
    err = A.modificar(usuario, activo=datos.activo, clave=datos.clave, perfil=datos.perfil,
                      nombre=datos.nombre, quien=yo_["usuario"])
    if err:
        raise HTTPException(status_code=400, detail=err)
    return {"ok": True}
