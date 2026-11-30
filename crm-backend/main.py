from fastapi import FastAPI, HTTPException, Header, Depends, Security, Request
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field
from typing import Optional, Literal
import firebase_admin
from html import escape
import os
import json
import logging 
from urllib.error import HTTPError, URLError
from urllib.request import Request as URLRequest, urlopen
from firebase_admin import credentials, firestore, auth
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from google.cloud import firestore as google_firestore

os.environ["GRPC_DNS_RESOLVER"] = "native"

firebase_key_json = os.environ.get("FIREBASE_CREDENTIALS_JSON")
if firebase_key_json:
    cred_dict = json.loads(firebase_key_json)
    cred = credentials.Certificate(cred_dict)
else:
    ruta_llave = "serviceAccountKey.json"
    if not os.path.exists(ruta_llave):
        ruta_llave = "../serviceAccountKey.json"
    cred = credentials.Certificate(ruta_llave)

firebase_admin.initialize_app(cred)
db = firestore.client()

app = FastAPI(title="API CRM, SCM y ERP La Nueva Ideal", version="3.4.0")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["https://weblanuevaideal.web.app", "http://127.0.0.1:5500", "http://localhost:5500"],
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
    allow_headers=["*"],
)

class Cliente(BaseModel):
    nombre: str; correo: str; telefono: str; empresa: str; estado: str = "activo"
class Interaccion(BaseModel):
    cliente_id: str; tipo: str; descripcion: str; usuario_id: str
class Proveedor(BaseModel):
    nombre: str; contacto: str; correo: str; telefono: str
class Producto(BaseModel):
    nombre: str; descripcion: str = ""; categoria: str; stock_actual: int; stock_minimo: int; proveedor_id: str; costo_unitario: float; estrategia_logistica: str = "PULL"; imagen: Optional[str] = None; precio: Optional[float] = None
class Movimiento(BaseModel):
    producto_id: str; tipo: str; cantidad: int; motivo: str; usuario_id: str
    
class OrdenCompra(BaseModel):
    producto_id: str
    proveedor_id: str
    cantidad: int

security = HTTPBearer()

def permitir_roles(*roles_permitidos):
    async def comprobar(request: Request, credenciales: HTTPAuthorizationCredentials = Security(security)):
        try:
            usuario_jwt = auth.verify_id_token(credenciales.credentials)
        except Exception:
            raise HTTPException(status_code=401, detail="Token de Firebase inválido o vencido")
        uid = usuario_jwt.get("uid")
        usuario_doc = db.collection("usuarios").document(uid).get()
        perfil = (usuario_doc.to_dict() or {}) if usuario_doc.exists else {}
        rol_efectivo = str(perfil.get("rol") or "").strip().lower()
        if rol_efectivo not in roles_permitidos:
            raise HTTPException(status_code=403, detail="No tienes permisos para esta operación")
        # El actor siempre se deriva de Firebase Auth y Firestore, nunca del body.
        request.state.actor = {
            "uid": uid,
            "nombre": perfil.get("nombre") or usuario_jwt.get("name") or usuario_jwt.get("email") or "Usuario",
            "correo": usuario_jwt.get("email") or perfil.get("correo") or "",
            "rol": rol_efectivo,
        }
        return {**usuario_jwt, "rol_verificado": rol_efectivo}
    return comprobar

verificar_token_admin = permitir_roles("admin")
verificar_token_crm = permitir_roles("admin", "ventas")
verificar_token_scm = permitir_roles("admin", "logistica")
verificar_token_erp_escritura = permitir_roles("admin", "ventas")
verificar_token_erp_lectura = permitir_roles("admin", "ventas", "logistica")
# Ventas puede consultar el catálogo de productos, pero no modificarlo.
verificar_token_catalogo = permitir_roles("admin", "ventas", "logistica")

# =============================================================
# BITÁCORA DE ACTIVIDAD (ACTOR VERIFICADO EN EL SERVIDOR)
# =============================================================
# Acciones de negocio; no registra cada clic o lectura del dashboard.
# La fecha y la identidad las define FastAPI. Los cambios antiguos no se
# pueden atribuir retrospectivamente sin evidencia histórica.

def clasificar_evento(metodo: str, ruta: str):
    segmentos = [seg for seg in ruta.split("/") if seg]
    if not segmentos:
        return None
    raiz = segmentos[0]
    if raiz == "actividad" and ruta == "/actividad/acceso" and metodo == "POST":
        return ("Sistema", "Acceso al panel", "Abrió el panel de administración")
    definiciones = {
        "clientes": ("CRM", "cliente"),
        "interacciones": ("CRM", "interacción"),
        "proveedores": ("SCM", "proveedor"),
        "productos": ("SCM", "producto"),
        "movimientos": ("SCM", "movimiento de inventario"),
        "ordenes_compra": ("SCM", "orden de compra"),
        "ordenes_clientes": ("ERP", "orden de cliente"),
        "usuarios": ("Sistema", "usuario"),
    }
    if raiz not in definiciones:
        return None
    modulo, objeto = definiciones[raiz]
    if metodo == "POST":
        verbo = "Registró" if raiz in {"movimientos", "interacciones", "ordenes_clientes"} else "Creó"
    elif metodo in {"PUT", "PATCH"}:
        verbo = "Aprobó" if raiz == "ordenes_compra" and ruta.endswith("/estado") else "Actualizó"
    elif metodo == "DELETE":
        verbo = "Dio de baja" if raiz == "clientes" else "Eliminó"
    else:
        return None
    nombre = f"{verbo} {objeto}"
    referencia = segmentos[1] if len(segmentos) > 1 else ""
    descripcion = f"{nombre.capitalize()}" + (f" · ID: {referencia}" if referencia else "")
    return (modulo, nombre, descripcion)


def guardar_evento(actor: dict, modulo: str, accion: str, detalle: str, referencia: str = ""):
    db.collection("bitacora_actividad").document().set({
        "actor_uid": actor["uid"],
        "actor_nombre": actor["nombre"],
        "actor_correo": actor["correo"],
        "actor_rol": actor["rol"],
        "modulo": modulo,
        "accion": accion,
        "detalle": detalle[:400],
        "referencia": referencia,
        "fecha": datetime.now(timezone.utc).isoformat(),
    })


@app.middleware("http")
async def auditoria_cambios(request: Request, call_next):
    respuesta = await call_next(request)
    evento = clasificar_evento(request.method, request.url.path)
    actor = getattr(request.state, "actor", None)
    if evento and actor and not getattr(request.state, "suprimir_auditoria", False) and 200 <= respuesta.status_code < 300:
        modulo, accion, detalle = evento
        detalle = getattr(request.state, "detalle_actividad", detalle)
        segmentos = request.url.path.strip("/").split("/")
        referencia = segmentos[1] if len(segmentos) > 1 else ""
        try:
            guardar_evento(actor, modulo, accion, detalle, referencia)
        except Exception:
            # El cambio de negocio ya sucedió; registrar el fallo explícitamente.
            logging.getLogger("uvicorn.error").exception(
                "[BITÁCORA] No se pudo registrar %s %s", request.method, request.url.path
            )
    return respuesta


@app.get("/actividad")
def obtener_actividad(usuario=Depends(verificar_token_erp_lectura)):
    rol = usuario["rol_verificado"]
    uid = usuario["uid"]
    coleccion = db.collection("bitacora_actividad")
    if rol == "admin":
        documentos = coleccion.order_by("fecha", direction=firestore.Query.DESCENDING).limit(150).stream()
        registros = [{"id": d.id, **(d.to_dict() or {})} for d in documentos]
    else:
        # En el proyecto escolar evitamos un índice compuesto para esta consulta.
        # Si la bitácora crece, añadir índice actor_uid+fecha y paginación.
        documentos = coleccion.where("actor_uid", "==", uid).stream()
        registros = [{"id": d.id, **(d.to_dict() or {})} for d in documentos]
        registros.sort(key=lambda a: str(a.get("fecha") or ""), reverse=True)
        registros = registros[:150]
    return {"alcance": "equipo" if rol == "admin" else "personal", "registros": registros}


@app.post("/actividad/acceso")
def registrar_acceso(usuario=Depends(verificar_token_erp_lectura)):
    # Este endpoint registra que se abrió el panel, no garantiza un login nuevo.
    return {"mensaje": "Acceso al panel registrado"}


class UsuarioEdicion(BaseModel):
    nombre: str = Field(min_length=1, max_length=150)
    telefono: str = Field(max_length=30)
    rol: Literal["admin", "ventas", "logistica", "cliente"]


@app.put("/usuarios/{uid}")
def editar_usuario(uid: str, payload: UsuarioEdicion, request: Request, usuario=Depends(verificar_token_admin)):
    ref = db.collection("usuarios").document(uid)
    existente = ref.get()
    if not existente.exists:
        raise HTTPException(status_code=404, detail="El usuario no existe en Firestore")
    anterior = existente.to_dict() or {}
    ref.update(payload.model_dump())
    request.state.detalle_actividad = (
        f"Actualizó usuario {anterior.get('nombre', uid)}: "
        f"rol {anterior.get('rol', 'sin rol')} → {payload.rol}"
    )
    return {"mensaje": "Usuario actualizado"}


@app.get("/")
def raiz(): return {"mensaje": "API de La Nueva Ideal en línea"}

@app.get("/health")
def salud():
    """Permite verificar el despliegue de Render sin exponer datos o credenciales."""
    return {"estado":"ok", "version":"3.4.0"}

@app.post("/correo/bienvenida")
def enviar_correo_bienvenida(
    credenciales: HTTPAuthorizationCredentials = Security(security),
):
    try:
        usuario = auth.verify_id_token(credenciales.credentials)
    except Exception as exc:
        raise HTTPException(
            status_code=401,
            detail="Token de Firebase inválido o vencido",
        ) from exc

    correo = usuario.get("email")
    uid = usuario.get("uid")
    if not correo or not uid:
        raise HTTPException(status_code=401, detail="El token no contiene un correo válido")

    perfil = db.collection("usuarios").document(uid).get()
    if not perfil.exists:
        raise HTTPException(status_code=409, detail="No se encontró el perfil del usuario")
    nombre = (perfil.to_dict() or {}).get("nombre") or "cliente"

    brevo_api_key = os.environ.get("BREVO_API_KEY", "").strip()
    remitente = os.environ.get("BREVO_FROM_EMAIL", "").strip()
    nombre_remitente = os.environ.get(
        "BREVO_FROM_NAME",
        "La Nueva Ideal",
    ).strip()
    login_url = os.environ.get(
        "FRONTEND_LOGIN_URL",
        "https://weblanuevaideal.web.app/?welcome=1",
    ).strip()

    if not brevo_api_key or not remitente:
        raise HTTPException(
            status_code=503,
            detail="El servicio de correo no está configurado correctamente",
        )
    if not login_url.startswith("https://"):
        raise HTTPException(
            status_code=503,
            detail="La dirección segura de inicio de sesión no está configurada",
        )

    contenido = {
        "sender": {
            "name": nombre_remitente,
            "email": remitente,
        },
        "to": [{"email": correo, "name": str(nombre)}],
        "subject": "¡Bienvenido a La Nueva Ideal!",
        "htmlContent": (
            "<html><body>"
            f"<p>Hola {escape(str(nombre))},</p>"
            "<p>¡Te damos la bienvenida a La Nueva Ideal! "
            "Gracias por crear tu cuenta.</p>"
            f'<p><a href="{escape(login_url, quote=True)}">'
            "Iniciar sesión</a></p>"
            "</body></html>"
        ),
    }
    solicitud = URLRequest(
        "https://api.brevo.com/v3/smtp/email",
        data=json.dumps(contenido, ensure_ascii=False).encode("utf-8"),
        headers={
            "accept": "application/json",
            "api-key": brevo_api_key,
            "content-type": "application/json",
        },
        method="POST",
    )

    try:
        with urlopen(solicitud, timeout=15) as respuesta:
            respuesta.read()
    except HTTPError as exc:
        try:
            resultado = json.loads(exc.read().decode("utf-8"))
            detalle = str(resultado.get("message") or resultado.get("code") or "")
        except (UnicodeDecodeError, json.JSONDecodeError):
            detalle = ""
        logging.getLogger("uvicorn.error").exception(
            "[CORREO] Brevo rechazó el envío (HTTP %s): %s",
            exc.code,
            detalle[:300],
        )
        raise HTTPException(
            status_code=502,
            detail="No se pudo enviar el correo de bienvenida",
        ) from exc
    except (URLError, TimeoutError, OSError) as exc:
        logging.getLogger("uvicorn.error").exception(
            "[CORREO] No se pudo conectar con la API de Brevo"
        )
        raise HTTPException(
            status_code=502,
            detail="No se pudo enviar el correo de bienvenida",
        ) from exc

    return {"mensaje": "Correo de bienvenida enviado"}

@app.post("/clientes", status_code=201, dependencies=[Depends(verificar_token_crm)])
async def crear_cliente(cliente: Cliente, request: Request):
    nuevo = cliente.model_dump(); nuevo["fecha_registro"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    doc_ref = db.collection("clientes").document(); doc_ref.set(nuevo)
    request.state.detalle_actividad = f"Creó cliente: {cliente.nombre}"
    return {"id": doc_ref.id}
@app.get("/clientes", dependencies=[Depends(verificar_token_crm)])
def obtener_clientes(): return [{"id": doc.id, **doc.to_dict()} for doc in db.collection("clientes").get()]
@app.get("/clientes/{id}", dependencies=[Depends(verificar_token_crm)])
async def obtener_cliente(id: str):
    doc_ref = db.collection("clientes").document(id).get()
    if not doc_ref.exists: raise HTTPException(status_code=404)
    return {"id": id, **doc_ref.to_dict()}
@app.put("/clientes/{id}", dependencies=[Depends(verificar_token_crm)])
async def actualizar_cliente(id: str, cliente: Cliente, request: Request):
    db.collection("clientes").document(id).update(cliente.model_dump())
    request.state.detalle_actividad = f"Actualizó cliente: {cliente.nombre}"
    return {"mensaje": "Ok"}
@app.delete("/clientes/{id}", dependencies=[Depends(verificar_token_crm)])
async def eliminar_cliente(id: str, request: Request):
    db.collection("clientes").document(id).update({"estado": "inactivo"})
    request.state.detalle_actividad = f"Dio de baja cliente: {id}"
    return {"mensaje": "Ok"}

@app.get("/interacciones", dependencies=[Depends(verificar_token_crm)])
def obtener_interacciones(): return [{"id": doc.id, **doc.to_dict()} for doc in db.collection("interacciones").get()]
@app.post("/interacciones", status_code=201)
async def crear_interaccion(interaccion: Interaccion, request: Request, usuario=Depends(verificar_token_crm)):
    nueva = interaccion.model_dump(); nueva["fecha"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    nueva["usuario_id"] = usuario.get("email") or usuario["uid"]
    db.collection("interacciones").add(nueva)
    request.state.detalle_actividad = f"Registró interacción {interaccion.tipo} para cliente {interaccion.cliente_id}"
    return {"mensaje": "Ok"}
@app.get("/clientes/{cliente_id}/interacciones", dependencies=[Depends(verificar_token_crm)])
def obtener_interacciones_cliente(cliente_id: str): return [{"id": doc.id, **doc.to_dict()} for doc in db.collection("interacciones").where("cliente_id", "==", cliente_id).get()]

@app.post("/proveedores", status_code=201, dependencies=[Depends(verificar_token_scm)])
async def crear_proveedor(proveedor: Proveedor, request: Request):
    doc_ref = db.collection("proveedores").document(); doc_ref.set(proveedor.model_dump())
    request.state.detalle_actividad = f"Creó proveedor: {proveedor.nombre}"
    return {"id": doc_ref.id}
@app.get("/proveedores", dependencies=[Depends(verificar_token_scm)])
def obtener_proveedores(): return [{"id": doc.id, **doc.to_dict()} for doc in db.collection("proveedores").get()]
@app.put("/proveedores/{id}", dependencies=[Depends(verificar_token_scm)])
async def actualizar_proveedor(id: str, proveedor: Proveedor, request: Request):
    doc_ref = db.collection("proveedores").document(id)
    if not doc_ref.get().exists:
        raise HTTPException(status_code=404, detail="Proveedor no encontrado")
    doc_ref.update(proveedor.model_dump())
    request.state.detalle_actividad = f"Actualizó proveedor: {proveedor.nombre}"
    return {"mensaje": "Proveedor actualizado"}

@app.delete("/proveedores/{id}", dependencies=[Depends(verificar_token_scm)])
async def eliminar_proveedor(id: str, request: Request):
    db.collection("proveedores").document(id).delete()
    request.state.detalle_actividad = f"Eliminó proveedor: {id}"
    return {"mensaje": "Proveedor eliminado"}

@app.post("/productos", status_code=201, dependencies=[Depends(verificar_token_scm)])
async def crear_producto(producto: Producto, request: Request):
    doc_ref = db.collection("productos").document(); doc_ref.set(producto.model_dump())
    request.state.detalle_actividad = f"Creó producto: {producto.nombre}"
    return {"id": doc_ref.id}
@app.get("/productos")
def obtener_productos(usuario=Depends(verificar_token_catalogo)):
    productos = [{"id": documento.id, **documento.to_dict()} for documento in db.collection("productos").get()]
    # Ventas consulta nombre, precio y disponibilidad; no recibe costos,
    # proveedores internos, stock mínimo ni estrategia de reposición.
    if usuario.get("rol_verificado") == "ventas":
        campos = {"id", "nombre", "descripcion", "categoria", "imagen", "precio", "stock_actual", "cantidad"}
        return [{llave: valor for llave, valor in producto.items() if llave in campos} for producto in productos]
    return productos
@app.get("/catalogo_publico")
def catalogo_publico():
    """Catálogo público: sin costos internos ni estrategia de abastecimiento."""
    return [
        {
            "id": documento.id,
            "nombre": datos.get("nombre", ""),
            "descripcion": datos.get("descripcion", ""),
            "categoria": datos.get("categoria", ""),
            "imagen": datos.get("imagen", ""),
            "precio": datos.get("precio", 0),
            "cantidad": max(0, int(datos.get("stock_actual", datos.get("cantidad", 0)) or 0)),
        }
        for documento in db.collection("productos").stream()
        for datos in [documento.to_dict() or {}]
    ]

@app.put("/productos/{id}", dependencies=[Depends(verificar_token_scm)])
async def actualizar_producto(id: str, producto: Producto, request: Request):
    db.collection("productos").document(id).update(producto.model_dump())
    request.state.detalle_actividad = f"Actualizó producto: {producto.nombre}"
    return {"mensaje": "Ok"}
@app.delete("/productos/{id}", dependencies=[Depends(verificar_token_scm)])
async def eliminar_producto(id: str, request: Request):
    db.collection("productos").document(id).delete()
    request.state.detalle_actividad = f"Eliminó producto: {id}"
    return {"mensaje": "Ok"}

@app.get("/movimientos", dependencies=[Depends(verificar_token_scm)])
def obtener_movimientos():
    return [{"id": doc.id, **doc.to_dict()} for doc in db.collection("movimientos").order_by("fecha", direction=firestore.Query.DESCENDING).limit(50).get()]

@app.post("/movimientos", status_code=201)
async def registrar_movimiento(mov: Movimiento, request: Request, usuario=Depends(verificar_token_scm)):
    # El usuario_id enviado por el cliente no es autoritativo.
    mov.usuario_id = usuario.get("email") or usuario["uid"]
    if mov.tipo not in ('Entrada', 'Salida') or mov.cantidad <= 0:
        raise HTTPException(status_code=400, detail='El movimiento debe ser Entrada o Salida con cantidad positiva.')
    prod_ref = db.collection('productos').document(mov.producto_id)
    transaccion = db.transaction()

    @google_firestore.transactional
    def aplicar(transaction):
        snap = prod_ref.get(transaction=transaction)
        if not snap.exists:
            raise HTTPException(status_code=404, detail='Producto no encontrado')
        data = snap.to_dict()
        stock = int(data.get('stock_actual', data.get('cantidad', 0)))
        if mov.tipo == 'Salida' and mov.cantidad > stock:
            raise HTTPException(status_code=409, detail=f'Stock insuficiente. Solo tienes {stock} piezas.')
        nuevo_stock = stock + mov.cantidad if mov.tipo == 'Entrada' else stock - mov.cantidad
        es_push = (mov.tipo == 'Salida' and nuevo_stock <= int(data.get('stock_minimo', 0))
                   and data.get('estrategia_logistica', 'PULL') == 'PUSH')
        tiene_pendiente = False
        if es_push:
            consulta = db.collection('ordenes_compra').where('producto_id', '==', mov.producto_id)
            tiene_pendiente = any(
                doc.to_dict().get('estado') == 'Pendiente'
                for doc in transaction.get(consulta)
            )
        momento = datetime.now(timezone.utc).isoformat()
        transaction.update(prod_ref, {'stock_actual': nuevo_stock})
        transaction.set(db.collection('movimientos').document(), {
            **mov.model_dump(), 'fecha': momento, 'stock_resultante': nuevo_stock
        })
        if es_push and not tiene_pendiente:
            transaction.set(db.collection('ordenes_compra').document(), {
                'producto_id': mov.producto_id, 'proveedor_id': data.get('proveedor_id', ''),
                'cantidad': max(int(data.get('stock_minimo', 0)) * 2, 10),
                'estado': 'Pendiente', 'fecha': momento, 'tipo': 'Automática (PUSH)'
            })
        return {'mensaje': 'Movimiento registrado.', 'stock_resultante': nuevo_stock}

    resultado = aplicar(transaccion)
    request.state.detalle_actividad = f"Movimiento {mov.tipo}: {mov.cantidad} piezas · producto {mov.producto_id}"
    return resultado

@app.post("/ordenes_compra", status_code=201, dependencies=[Depends(verificar_token_scm)])
async def crear_orden_manual(orden: OrdenCompra, request: Request):
    if orden.cantidad <= 0:
        raise HTTPException(status_code=400, detail='La cantidad debe ser mayor que cero')
    transaction = db.transaction()

    @google_firestore.transactional
    def registrar(transaction):
        producto = db.collection('productos').document(orden.producto_id).get(transaction=transaction)
        if not producto.exists:
            raise HTTPException(status_code=404, detail='Producto no encontrado')
        consulta = db.collection('ordenes_compra').where('producto_id', '==', orden.producto_id)
        if any(doc.to_dict().get('estado') == 'Pendiente' for doc in transaction.get(consulta)):
            raise HTTPException(status_code=409, detail='Ya existe una orden pendiente para este producto.')
        transaction.set(db.collection('ordenes_compra').document(), {
            **orden.model_dump(), 'estado':'Pendiente',
            'fecha': datetime.now(timezone.utc).isoformat(), 'tipo': 'Manual (PULL)'
        })
        return {'mensaje': 'Orden manual generada'}

    resultado = registrar(transaction)
    request.state.detalle_actividad = f"Orden de compra manual: {orden.cantidad} piezas · producto {orden.producto_id}"
    return resultado

@app.get("/ordenes_compra", dependencies=[Depends(verificar_token_scm)])
def obtener_ordenes_compra():
    return [{"id": d.id, **d.to_dict()} for d in db.collection('ordenes_compra')
            .order_by('fecha', direction=firestore.Query.DESCENDING).stream()]

@app.put("/ordenes_compra/{id}/estado", dependencies=[Depends(verificar_token_scm)])
async def actualizar_orden_compra(id: str, data: dict, request: Request):
    if data.get('estado') != 'Aprobada':
        raise HTTPException(status_code=400, detail='Esta acción solo permite aprobar órdenes de compra.')
    orden_ref = db.collection('ordenes_compra').document(id)
    transaccion = db.transaction()

    @google_firestore.transactional
    def aprobar(transaction):
        orden_snap = orden_ref.get(transaction=transaction)
        if not orden_snap.exists:
            raise HTTPException(status_code=404, detail='Orden no encontrada')
        orden = orden_snap.to_dict()
        if orden.get('estado') != 'Pendiente':
            return {'mensaje': 'La orden ya fue procesada.', 'estado': orden.get('estado')}
        prod_ref = db.collection('productos').document(orden['producto_id'])
        prod_snap = prod_ref.get(transaction=transaction)
        if not prod_snap.exists:
            raise HTTPException(status_code=404, detail='No existe el producto de la orden')
        producto = prod_snap.to_dict()
        cantidad = int(orden.get('cantidad', 0))
        if cantidad <= 0:
            raise HTTPException(status_code=400, detail='La orden no contiene una cantidad válida')
        nuevo_stock = int(producto.get('stock_actual', producto.get('cantidad', 0))) + cantidad
        momento = datetime.now(timezone.utc).isoformat()
        transaction.update(prod_ref, {'stock_actual': nuevo_stock})
        transaction.set(db.collection('movimientos').document(), {
            'producto_id': orden['producto_id'], 'tipo': 'Entrada', 'cantidad': cantidad,
            'motivo': f'Reabastecimiento SCM ({orden.get("tipo", "Compra")})',
            'usuario_id': 'Sistema SCM', 'fecha': momento, 'stock_resultante': nuevo_stock
        })
        transaction.update(orden_ref, {'estado':'Completada'})
        return {'mensaje':'Orden aprobada e inventario actualizado', 'estado':'Completada'}

    resultado = aprobar(transaccion)
    if resultado.get("mensaje") == "La orden ya fue procesada.":
        request.state.suprimir_auditoria = True
    else:
        request.state.detalle_actividad = f"Aprobó reabastecimiento de orden {id}"
    return resultado

# =============================================================
# VENTAS: ACTIVIDAD DEL EMPLEADO AUTENTICADO
# =============================================================
@app.get("/mi-actividad")
def mi_actividad_compatibilidad(usuario=Depends(verificar_token_erp_lectura)):
    """Ruta anterior para la pantalla 3.3 de Ventas."""
    datos = obtener_actividad(usuario)
    return {"registros": [{
        "tipo": e.get("accion", "Actividad"),
        "fecha": e.get("fecha", ""),
        "descripcion": e.get("detalle", ""),
        "referencia": e.get("referencia", "")
    } for e in datos["registros"]]}

# =============================================================
# ERP: ÓRDENES DE CLIENTES Y SINCRONIZACIÓN CRM + SCM
# =============================================================

class ItemOrdenCliente(BaseModel):
    producto_id: str = Field(min_length=1, max_length=150)
    cantidad: int = Field(ge=1, le=10000)

class OrdenClienteNueva(BaseModel):
    cliente_id: str = Field(min_length=1, max_length=150)
    items: list[ItemOrdenCliente] = Field(
        min_length=1,
        max_length=40
    )

    # Evita registrar dos veces una misma solicitud.
    solicitud_id: Optional[str] = Field(
        default=None,
        min_length=8,
        max_length=80,
        pattern=r"^[A-Za-z0-9_-]+$"
    )

def dinero_erp(valor):
    """Calcula importes usando el precio del catálogo."""
    try:
        numero = Decimal(str(valor))

        if not numero.is_finite() or numero < 0:
            raise ValueError()

        return numero.quantize(
            Decimal("0.01"),
            rounding=ROUND_HALF_UP
        )

    except (ValueError, TypeError, InvalidOperation):
        raise HTTPException(
            status_code=400,
            detail="Un producto tiene un precio de venta inválido."
        )

# =============================================================
# 1. LISTAR ÓRDENES DE CLIENTES
# =============================================================

@app.get(
    "/ordenes_clientes",
    dependencies=[Depends(verificar_token_erp_lectura)]
)
def listar_ordenes_clientes():

    documentos = (
        db.collection("ordenes_clientes")
        .order_by(
            "fecha",
            direction=firestore.Query.DESCENDING
        )
        .stream()
    )

    return [
        {"id": documento.id, **documento.to_dict()}
        for documento in documentos
    ]

# =============================================================
# 2. CONSULTAR DETALLE DE UNA ORDEN
# =============================================================

@app.get(
    "/ordenes_clientes/{orden_id}",
    dependencies=[Depends(verificar_token_erp_lectura)]
)
def detalle_orden_cliente(orden_id: str):

    documento = (
        db.collection("ordenes_clientes")
        .document(orden_id)
        .get()
    )

    if not documento.exists:
        raise HTTPException(
            status_code=404,
            detail="Orden de cliente no encontrada"
        )

    return {
        "id": documento.id,
        **documento.to_dict()
    }

# =============================================================
# 3. CREAR ORDEN DE CLIENTE
# =============================================================

@app.post("/ordenes_clientes", status_code=201)
def crear_orden_cliente(
    payload: OrdenClienteNueva,
    request: Request,
    usuario=Depends(verificar_token_erp_escritura)
):

    # -----------------------------------------
    # VALIDACIÓN DE CANTIDADES
    # -----------------------------------------

    cantidades = {}

    for renglon in payload.items:

        cantidades[renglon.producto_id] = (
            cantidades.get(renglon.producto_id, 0)
            + renglon.cantidad
        )

        if cantidades[renglon.producto_id] > 10000:
            raise HTTPException(
                status_code=400,
                detail="Cantidad máxima por producto: 10000"
            )

    # -----------------------------------------
    # REFERENCIAS DE FIRESTORE
    # -----------------------------------------

    if payload.solicitud_id:
        orden_ref = (
            db.collection("ordenes_clientes")
            .document(payload.solicitud_id)
        )
    else:
        orden_ref = (
            db.collection("ordenes_clientes")
            .document()
        )

    cliente_ref = (
        db.collection("clientes")
        .document(payload.cliente_id)
    )

    producto_refs = [
        (
            prod_id,
            db.collection("productos").document(prod_id)
        )
        for prod_id in sorted(cantidades)
    ]

    contador_ref = (
        db.collection("config_erp")
        .document("contador_ordenes_clientes")
    )

    tx = db.transaction()

    # =========================================
    # TRANSACCIÓN DE FIRESTORE
    # =========================================

    @google_firestore.transactional
    def registrar(transaction):

        # -------------------------------------
        # EVITAR ÓRDENES DUPLICADAS
        # -------------------------------------

        anterior = orden_ref.get(transaction=transaction)

        if anterior.exists:
            return {
                "id": anterior.id,
                **anterior.to_dict(),
                "_ya_existia": True
            }

        # -------------------------------------
        # VALIDAR CLIENTE
        # -------------------------------------

        cliente_snap = cliente_ref.get(transaction=transaction)

        if not cliente_snap.exists:
            raise HTTPException(
                status_code=404,
                detail="El cliente seleccionado no existe."
            )

        cliente = cliente_snap.to_dict()

        if str(
            cliente.get("estado", "activo")
        ).lower() == "inactivo":

            raise HTTPException(
                status_code=400,
                detail="No puedes crear órdenes para un cliente inactivo."
            )

        # -------------------------------------
        # VALIDAR PRODUCTOS E INVENTARIO
        # -------------------------------------

        productos = []

        for prod_id, referencia in producto_refs:

            snap = referencia.get(transaction=transaction)

            if not snap.exists:
                raise HTTPException(
                    status_code=404,
                    detail=f"Producto {prod_id} no encontrado."
                )

            producto = snap.to_dict()

            cantidad = cantidades[prod_id]

            stock = int(
                producto.get(
                    "stock_actual",
                    producto.get("cantidad", 0)
                )
            )

            if cantidad > stock:

                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"Stock insuficiente para "
                        f"{producto.get('nombre', prod_id)}: "
                        f"quedan {stock} piezas."
                    )
                )

            precio = dinero_erp(
                producto.get("precio")
            )

            productos.append(
                (
                    prod_id,
                    referencia,
                    producto,
                    cantidad,
                    stock,
                    precio
                )
            )

        # -------------------------------------
        # GENERAR FOLIO CONSECUTIVO
        # -------------------------------------

        contador = contador_ref.get(transaction=transaction)

        if contador.exists:
            siguiente = (
                int(
                    contador.to_dict().get(
                        "consecutivo",
                        0
                    )
                ) + 1
            )
        else:
            siguiente = 1

        # -------------------------------------
        # COMPROBAR REABASTECIMIENTO PUSH
        # -------------------------------------

        pendientes = {}

        for (
            prod_id,
            referencia,
            producto,
            cantidad,
            stock,
            precio
        ) in productos:

            stock_nuevo = stock - cantidad

            stock_minimo = int(
                producto.get("stock_minimo", 0)
            )

            estrategia = producto.get(
                "estrategia_logistica",
                "PULL"
            )

            if (
                stock_nuevo <= stock_minimo
                and estrategia == "PUSH"
            ):

                # Consultar por producto solamente
                # para evitar requerir un índice compuesto.

                consulta = (
                    db.collection("ordenes_compra")
                    .where(
                        "producto_id",
                        "==",
                        prod_id
                    )
                )

                pendientes[prod_id] = any(
                    doc.to_dict().get("estado") == "Pendiente"
                    for doc in transaction.get(consulta)
                )

        # -------------------------------------
        # PREPARAR INFORMACIÓN DE LA VENTA
        # -------------------------------------

        momento = datetime.now(
            timezone.utc
        ).isoformat()

        folio = f"OV-{siguiente:06d}"

        items_detalle = []

        total = Decimal("0.00")

        # -------------------------------------
        # DESCONTAR INVENTARIO Y CREAR KARDEX
        # -------------------------------------

        for (
            prod_id,
            referencia,
            producto,
            cantidad,
            stock,
            precio
        ) in productos:

            subtotal = precio * cantidad

            total += subtotal

            stock_nuevo = stock - cantidad

            items_detalle.append({
                "producto_id": prod_id,
                "nombre": producto.get(
                    "nombre",
                    "Producto"
                ),
                "cantidad": cantidad,
                "precio_unitario": float(precio),
                "subtotal": float(subtotal)
            })

            # Actualizar inventario
            transaction.update(
                referencia,
                {
                    "stock_actual": stock_nuevo
                }
            )

            # Registrar salida en Kardex
            movimiento_ref = (
                db.collection("movimientos")
                .document()
            )

            transaction.set(
                movimiento_ref,
                {
                    "producto_id": prod_id,
                    "tipo": "Salida",
                    "cantidad": cantidad,
                    "motivo": f"Venta ERP {folio}",
                    "usuario_id": usuario.get(
                        "email",
                        usuario.get("uid", "ERP")
                    ),
                    "orden_cliente_id": orden_ref.id,
                    "fecha": momento,
                    "stock_resultante": stock_nuevo
                }
            )

            # ---------------------------------
            # GENERAR ORDEN PUSH SI HACE FALTA
            # ---------------------------------

            if (
                prod_id in pendientes
                and not pendientes[prod_id]
            ):

                compra_ref = (
                    db.collection("ordenes_compra")
                    .document()
                )

                transaction.set(
                    compra_ref,
                    {
                        "producto_id": prod_id,
                        "proveedor_id": producto.get(
                            "proveedor_id",
                            ""
                        ),
                        "cantidad": max(
                            int(
                                producto.get(
                                    "stock_minimo",
                                    0
                                )
                            ) * 2,
                            10
                        ),
                        "estado": "Pendiente",
                        "fecha": momento,
                        "tipo": "Automática (PUSH)"
                    }
                )

        # -------------------------------------
        # GUARDAR ORDEN ERP
        # -------------------------------------

        orden = {
            "folio": folio,
            "fecha": momento,
            "estado": "Procesada",
            "cliente_id": payload.cliente_id,
            "cliente_nombre": cliente.get(
                "nombre",
                "Cliente"
            ),
            "cliente_correo": cliente.get(
                "correo",
                ""
            ),
            "items": items_detalle,
            "subtotal": float(total),
            "total": float(total),
            "usuario_id": usuario.get(
                "email",
                usuario.get("uid", "ERP")
            )
        }

        transaction.set(
            orden_ref,
            orden
        )

        transaction.set(
            contador_ref,
            {
                "consecutivo": siguiente
            }
        )

        return {
            "id": orden_ref.id,
            **orden
        }

    # =========================================
    # EJECUTAR TRANSACCIÓN Y REGISTRAR ERRORES
    # =========================================

    try:
        resultado = registrar(tx)
        if resultado.pop("_ya_existia", False):
            # Reintento idempotente: no generar un evento de nueva venta.
            request.state.suprimir_auditoria = True
        else:
            request.state.detalle_actividad = (
                f"Registró orden ERP {resultado.get('folio', '')}: "
                f"{resultado.get('cliente_nombre', 'Cliente')} · ${resultado.get('total', 0):.2f}"
            )
        return resultado

    except HTTPException:
        # Conservar errores de validación:
        # 400, 404 y 409.
        raise

    except Exception as exc:

        # Mostrar el error completo en Render Logs.
        logging.getLogger("uvicorn.error").exception(
            "[ERP] Falló POST /ordenes_clientes, solicitud_id=%s",
            payload.solicitud_id or "(sin idempotencia)"
        )

        # No exponer detalles internos al navegador.
        raise HTTPException(
            status_code=500,
            detail=(
                "No fue posible registrar la orden. "
                "Consulta los logs de Render."
            )
        ) from exc


# ETAPA 4: checkout, pedidos, monedero, promociones e impuestos.
# NO modifica los endpoints existentes CRM/SCM/ERP.
try:
    from .etapa4 import construir_router_etapa4
except ImportError:
    from etapa4 import construir_router_etapa4

app.include_router(construir_router_etapa4(db, permitir_roles))


# =========================================================
# MANTENIMIENTO — MONEDEROS DE CLIENTES
# =========================================================

try:
    from .mantenimiento import construir_router_mantenimiento
except ImportError:
    from mantenimiento import construir_router_mantenimiento

app.include_router(
    construir_router_mantenimiento(db, permitir_roles)
)
