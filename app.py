"""
Facturador ARCA — SaaS multiusuario.

Cada usuario tiene su cuenta y su configuración fiscal (tenant_config). Emite
Factura C en nombre propio vía el computador fiscal de la plataforma (modelo de
delegación): un solo certificado, y `Auth.Cuit` = CUIT del tenant.
"""

import glob
import os
import secrets
from datetime import datetime, timedelta

from dotenv import load_dotenv
from flask import (
    Flask,
    Response,
    abort,
    flash,
    g,
    redirect,
    render_template,
    request,
    send_file,
    session,
    url_for,
)
from flask_limiter import Limiter
from flask_limiter.util import get_remote_address
from flask_wtf import CSRFProtect
from flask_wtf.csrf import CSRFError
from werkzeug.middleware.proxy_fix import ProxyFix

import afip
import auth
import categorias
import db
import mercadopago
import pdf
import json

load_dotenv()

app = Flask(__name__)
app.secret_key = os.environ["FLASK_SECRET_KEY"]
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)  # detrás de Caddy

app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=os.environ.get("COOKIE_SECURE", "1") == "1",
    PERMANENT_SESSION_LIFETIME=timedelta(hours=12),
    # El token CSRF vive lo mismo que la sesión (por defecto vencía a la hora,
    # aunque la sesión siguiera activa).
    WTF_CSRF_TIME_LIMIT=None,
)

csrf = CSRFProtect(app)
limiter = Limiter(get_remote_address, app=app, default_limits=[], storage_uri="memory://")

# Credencial de la PLATAFORMA (computador fiscal). El cert se elige por entorno:
# producción usa el cert de producción; homologación, el de homologación (ARCA
# los registra por separado). Así cada cliente puede probar en homo antes de pasar
# a producción real.
PLATFORM_CERT = os.environ.get("PLATFORM_CERT_PATH") or os.environ.get("CERT_PATH", "certs/prod.crt")
PLATFORM_KEY = os.environ.get("PLATFORM_KEY_PATH") or os.environ.get("KEY_PATH", "certs/prod.key")
PLATFORM_CERT_HOMO = os.environ.get("PLATFORM_CERT_HOMO_PATH", "certs/homo.crt")
PLATFORM_KEY_HOMO = os.environ.get("PLATFORM_KEY_HOMO_PATH", "certs/homo.key")
PLATFORM_CUIT = os.environ.get("PLATFORM_CUIT", "")      # para mostrar en onboarding
PLATFORM_ALIAS = os.environ.get("PLATFORM_ALIAS", "")    # alias del computador fiscal


def _cert_key(entorno):
    """(cert, key) según entorno: homologación usa su propio certificado."""
    if entorno == "homologacion":
        return PLATFORM_CERT_HOMO, PLATFORM_KEY_HOMO
    return PLATFORM_CERT, PLATFORM_KEY

# Capturas guía del onboarding: se suben desde el panel y se guardan en el
# volumen de datos (persisten entre deploys). Cada "slot" es una pantalla de AFIP.
ONBOARDING_DIR = os.path.join(os.path.dirname(__file__), "data", "onboarding")
os.makedirs(ONBOARDING_DIR, exist_ok=True)

GUIA_SLOTS = [
    {"key": "arca", "paso": 1, "titulo": "Paso 1 · Elegir ARCA",
     "desc": "La lista de organismos, con ARCA seleccionado."},
    {"key": "servicio", "paso": 1, "titulo": "Paso 1 · Elegir el servicio",
     "desc": "La lista de servicios, con “Facturación Electrónica”."},
    {"key": "representante", "paso": 1, "titulo": "Paso 1 · Representante",
     "desc": "La pantalla donde se ingresa el CUIT de la plataforma como representante."},
    {"key": "punto_venta", "paso": 2, "titulo": "Paso 2 · Punto de venta",
     "desc": "El alta del punto de venta tipo “Factura Electrónica – Web Services”."},
]
_SLOT_KEYS = {s["key"] for s in GUIA_SLOTS}
_IMG_EXTS = ("png", "jpg", "jpeg", "webp", "gif")

CONDICIONES_VENTA = [
    "Contado", "Tarjeta de Débito", "Tarjeta de Crédito", "Cuenta Corriente",
    "Cheque", "Transferencia Bancaria", "Otra", "Otros medios de pago electrónico",
]


def _slot_file(key):
    matches = glob.glob(os.path.join(ONBOARDING_DIR, key + ".*"))
    return matches[0] if matches else None


def _guia_imgs():
    return {s["key"]: bool(_slot_file(s["key"])) for s in GUIA_SLOTS}


@app.errorhandler(CSRFError)
def _csrf_vencido(e):
    """Token CSRF vencido/ausente (típico: pestaña abierta de un día para otro).
    En vez de la pantalla blanca de "Bad Request", mandamos al login (o de vuelta
    a la página si la sesión sigue viva)."""
    if request.path.startswith("/api/"):
        return {"error": "Tu sesión expiró. Recargá la página e ingresá de nuevo."}, 400
    volver = auth.safe_next(request.referrer) or auth.safe_next(request.full_path)
    if not auth.load_user():
        auth.logout_user()
        return redirect(url_for("login", expirada=1, next=volver))
    return redirect(volver or url_for("facturar"))


@app.before_request
def _cargar_usuario():
    auth.load_user()  # deja g.user (dict o None) disponible en todas las vistas


# --- filtros de template ----------------------------------------------------

_MESES = ["", "ene", "feb", "mar", "abr", "may", "jun",
          "jul", "ago", "sep", "oct", "nov", "dic"]


@app.template_filter("mes")
def formato_mes(yyyymm):
    return f"{_MESES[int(yyyymm[4:6])]} {yyyymm[0:4]}"


@app.template_filter("ars")
def formato_ars(value):
    s = f"{float(value):,.2f}"
    return s.replace(",", "_").replace(".", ",").replace("_", ".")


def _topes_vigentes():
    raw = db.get_config("topes_json")
    if raw:
        try:
            return (
                json.loads(raw),
                db.get_config("topes_vigente_desde", categorias.VIGENTE_DESDE),
                db.get_config("topes_actualizado"),
            )
        except (ValueError, TypeError):
            pass
    return dict(categorias.TOPES), categorias.VIGENTE_DESDE, None


def _parse_importe(raw):
    """Formato argentino '10.000.000,50' -> '10000000.50' (string para float)."""
    return raw.strip().replace(".", "").replace(",", ".")


def _num(raw):
    """Parsea un número en formato argentino a float (0 si vacío/inválido)."""
    try:
        return float(_parse_importe(raw or "0") or "0")
    except ValueError:
        return 0.0


def _num_cell(v):
    """Número desde una celda de Excel/CSV (puede venir como número o texto AR)."""
    if v is None:
        return 0.0
    if isinstance(v, (int, float)):
        return float(v)
    return _num(str(v))


def _parse_items_excel(fs):
    """Lee ítems de un .xlsx o .csv. Columnas: descripción, cantidad, precio unit.
    Detecta encabezado por nombre; si no hay, asume ese orden. Devuelve lista de
    {desc, cant, precio}."""
    nombre = (fs.filename or "").lower()
    if nombre.endswith(".csv"):
        import csv
        import io as _io
        raw = fs.read().decode("utf-8-sig", errors="replace")
        delim = ";" if raw.count(";") > raw.count(",") else ","
        rows = [list(r) for r in csv.reader(_io.StringIO(raw), delimiter=delim)]
    elif nombre.endswith(".xlsx"):
        from openpyxl import load_workbook
        wb = load_workbook(fs, read_only=True, data_only=True)
        rows = [list(r) for r in wb.active.iter_rows(values_only=True)]
    else:
        raise ValueError("Formato no soportado. Subí un archivo .xlsx o .csv.")

    rows = [r for r in rows if r and any(c not in (None, "") for c in r)]
    if not rows:
        raise ValueError("El archivo está vacío.")

    header = [str(c or "").strip().lower() for c in rows[0]]

    def find(*keys):
        for i, h in enumerate(header):
            if any(k in h for k in keys):
                return i
        return None

    di = find("desc", "detalle", "producto", "concepto", "articul", "item", "ítem")
    ci = find("cant")
    pi = find("precio", "import", "valor", "monto", "unit")
    if di is None and ci is None and pi is None:
        di, ci, pi, start = 0, 1, 2, 0       # sin encabezado: asumir el orden
    else:
        di = 0 if di is None else di
        ci = 1 if ci is None else ci
        pi = 2 if pi is None else pi
        start = 1

    items = []
    for r in rows[start:]:
        def cell(i):
            return r[i] if (i is not None and i < len(r)) else None
        desc = str(cell(di) or "").strip()
        cant = _num_cell(cell(ci))
        precio = _num_cell(cell(pi))
        if not desc and cant == 0 and precio == 0:
            continue
        items.append({"desc": desc or "Ítem", "cant": cant or 1, "precio": precio})
        if len(items) >= 200:
            break
    if not items:
        raise ValueError("No se encontraron ítems. Esperado: descripción, cantidad, precio.")
    return items


# --- auth -------------------------------------------------------------------


@app.route("/")
def landing():
    if g.user:
        return redirect(url_for("facturar"))
    return render_template("landing.html")


@app.route("/login", methods=["GET", "POST"])
@limiter.limit("8 per minute", methods=["POST"])
def login():
    if g.user:
        return redirect(url_for("facturar"))
    error = None
    if request.method == "POST":
        email = request.form.get("email", "")
        password = request.form.get("password", "")
        user = db.get_user_by_email(email)
        if user and user["activo"] and auth.verify_password(user["password_hash"], password):
            auth.login_user(user)
            return redirect(auth.safe_next(request.args.get("next")) or url_for("facturar"))
        error = "Email o clave incorrectos."
    elif request.args.get("expirada"):
        error = "Tu sesión expiró. Ingresá de nuevo para continuar."
    return render_template("login.html", error=error)


@app.route("/logout")
def logout():
    auth.logout_user()
    return redirect(url_for("login"))


# --- facturar ---------------------------------------------------------------


@app.route("/facturar", methods=["GET", "POST"])
@auth.login_required
def facturar():
    cfg = db.get_tenant_config(g.user["id"])
    if not cfg or not cfg.get("delegacion_ok") or not cfg.get("cuit"):
        return redirect(url_for("onboarding"))

    resultado = None
    error = None
    if request.method == "POST":
        importe = "0"
        try:
            # Ítems (renglones): descripción + cantidad + precio unitario.
            descs = request.form.getlist("item_desc")
            cants = request.form.getlist("item_cant")
            precios = request.form.getlist("item_precio")
            items, total = [], 0.0
            for d, ca, pr in zip(descs, cants, precios):
                d = d.strip()
                cant, precio = _num(ca), _num(pr)
                if not d and cant == 0 and precio == 0:
                    continue
                sub = round(cant * precio, 2)
                items.append({"desc": d or (cfg.get("item_descripcion") or "Venta"),
                              "cant": cant, "precio": precio, "subtotal": sub})
                total += sub
            total = round(total, 2)
            if not items or total <= 0:
                raise ValueError("Agregá al menos un ítem con importe mayor a 0.")
            importe = str(total)

            fecha = request.form.get("fecha", "").strip() or None
            fecha_cmp = (fecha or datetime.now(afip.AR_TZ).strftime("%Y-%m-%d")).replace("-", "")
            ultima_fc = db.ultima_fecha_factura(g.user["id"], cfg["entorno"])
            if ultima_fc and fecha_cmp < ultima_fc:
                raise ValueError(
                    "No podés facturar con una fecha anterior a tu última factura "
                    f"({ultima_fc[6:8]}/{ultima_fc[4:6]}/{ultima_fc[0:4]}). Elegí esa fecha o una posterior."
                )
            doc_tipo = request.form.get("doc_tipo", "99").strip() or "99"
            doc_nro = request.form.get("doc_nro", "").strip()
            cond_iva = request.form.get("cond_iva", "").strip() or None
            nombre = request.form.get("receptor_nombre", "").strip()
            cond_venta = request.form.get("condicion_venta", "").strip() or cfg.get("condicion_venta") or "Contado"
            cert, key = _cert_key(cfg["entorno"])
            resultado = afip.emitir_factura_c(
                cuit=cfg["cuit"],
                entorno=cfg["entorno"],
                cert_path=cert,
                key_path=key,
                punto_venta=cfg["punto_venta"],
                importe=importe,
                concepto=cfg["concepto"],
                fecha=fecha,
                # En homologación AFIP no tiene las actividades del emisor vinculadas
                # (sandbox) y rechazaría con [10223]; solo se envía en producción.
                actividad=(cfg.get("actividad") or None) if cfg["entorno"] == "produccion" else None,
                doc_tipo=doc_tipo,
                doc_nro=doc_nro,
                cond_iva_receptor=cond_iva,
            )
            resultado["condicion_venta"] = cond_venta
            resultado["items_json"] = json.dumps(items, ensure_ascii=False)
            resultado["item_descripcion"] = items[0]["desc"]
            for it in items:
                db.agregar_item(g.user["id"], it["desc"])
            resultado["id"] = db.guardar(g.user["id"], resultado)
            # recordar el receptor si quedó identificado (no Consumidor Final)
            if resultado.get("doc_tipo") and int(resultado["doc_tipo"]) != 99:
                db.guardar_receptor(
                    g.user["id"], resultado["doc_tipo"], resultado["doc_nro"],
                    nombre, int(cond_iva) if cond_iva else None,
                )
            mp_id = request.form.get("mp_id", "").strip()
            if mp_id:
                db.marcar_transferencia_mp_facturada(g.user["id"], mp_id, resultado["id"])
        except (afip.AfipError, ValueError) as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001
            error = f"Error inesperado: {e}"

        if error:
            try:
                monto = float(importe) if importe else None
            except ValueError:
                monto = None
            try:
                db.registrar_error(
                    g.user["id"], datetime.now(afip.AR_TZ).isoformat(),
                    cfg["entorno"], monto, error,
                )
            except Exception:  # noqa: BLE001
                pass

    hoy_date = datetime.now(afip.AR_TZ).date()
    hoy = hoy_date.strftime("%Y-%m-%d")
    fecha_min_afip = hoy_date - timedelta(days=10)

    ultima_fc = db.ultima_fecha_factura(g.user["id"], cfg["entorno"])
    ultima_fc_iso = f"{ultima_fc[0:4]}-{ultima_fc[4:6]}-{ultima_fc[6:8]}" if ultima_fc else None
    ultima_fc_date = datetime.strptime(ultima_fc, "%Y%m%d").date() if ultima_fc else None
    fecha_min = max(fecha_min_afip, ultima_fc_date) if ultima_fc_date else fecha_min_afip

    mp_prefill = None
    mp_id = request.args.get("mp_id", "").strip()
    if request.method == "GET" and mp_id:
        t = db.obtener_transferencia_mp(g.user["id"], mp_id)
        if t and t["estado"] == "pendiente":
            fecha_prefill = hoy_date
            nota_fecha = None
            try:
                d = datetime.strptime((t["fecha"] or "")[:10], "%Y-%m-%d").date()
                if d > hoy_date:
                    d = hoy_date
                elif d < fecha_min:
                    motivo = ("ya facturaste algo más reciente" if fecha_min == ultima_fc_date
                               else "ARCA solo permite facturar hasta 10 días atrás")
                    nota_fecha = (
                        f"Esta transferencia es del {d.strftime('%d/%m/%Y')}, pero {motivo} "
                        "— ajustamos la fecha, revisala."
                    )
                    d = fecha_min
                fecha_prefill = d
            except ValueError:
                pass
            mp_prefill = {
                "mp_id": t["mp_payment_id"],
                "monto": t["monto"],
                "nombre": t["payer_nombre"] or "",
                "doc_tipo": t["payer_doc_tipo"] or "",
                "doc_nro": t["payer_doc_nro"] or "",
                "fecha": fecha_prefill.strftime("%Y-%m-%d"),
                "nota_fecha": nota_fecha,
            }

    return render_template(
        "facturar.html",
        resultado=resultado, error=error,
        entorno=cfg["entorno"], punto_venta=cfg["punto_venta"], cuit=cfg["cuit"],
        hoy=hoy, receptores=db.listar_receptores(g.user["id"]),
        doc_nombres=afip.DOC_TIPO_NOMBRES,
        condiciones=CONDICIONES_VENTA,
        cond_venta_default=cfg.get("condicion_venta") or "Contado",
        items=db.listar_items(g.user["id"]),
        item_default=cfg.get("item_descripcion") or "",
        mp_prefill=mp_prefill,
        ultima_fecha_factura=ultima_fc_iso,
    )


@app.route("/nota-credito/<int:fid>", methods=["GET", "POST"])
@auth.login_required
def nota_credito(fid):
    """
    Emite una Nota de Crédito C que corrige una factura propia. El receptor y el
    concepto salen de la factura asociada — ARCA exige que coincidan — así que
    lo único que se elige es el importe (total para anularla, menor para
    corregir una diferencia).
    """
    cfg = db.get_tenant_config(g.user["id"])
    if not cfg or not cfg.get("delegacion_ok") or not cfg.get("cuit"):
        return redirect(url_for("onboarding"))

    factura = db.get_factura(g.user["id"], fid)
    if not factura:
        abort(404)
    if (factura.get("tipo") or "").lower().startswith("nota de cr"):
        abort(404)   # no se emite una NC sobre otra NC

    resultado = None
    error = None
    if request.method == "POST":
        try:
            importe = _num(request.form.get("importe", ""))
            if importe <= 0:
                raise ValueError("El importe de la nota de crédito tiene que ser mayor a 0.")
            if importe > float(factura["importe"]):
                raise ValueError(
                    "La nota de crédito no puede superar el importe de la factura "
                    f"($ {formato_ars(factura['importe'])})."
                )
            motivo = request.form.get("motivo", "").strip()
            cert, key = _cert_key(cfg["entorno"])
            resultado = afip.emitir_nota_credito_c(
                cuit=cfg["cuit"],
                entorno=cfg["entorno"],
                cert_path=cert,
                key_path=key,
                punto_venta=factura["punto_venta"],
                importe=importe,
                asoc_punto_venta=factura["punto_venta"],
                asoc_numero=factura["numero"],
                asoc_fecha=factura["fecha"],
                concepto=cfg["concepto"],
                # Igual que al facturar: en homologación las actividades no están
                # vinculadas en el sandbox y ARCA rechazaría con [10223].
                actividad=(cfg.get("actividad") or None) if cfg["entorno"] == "produccion" else None,
                # El receptor DEBE ser el mismo que el de la factura asociada.
                doc_tipo=factura.get("doc_tipo"),
                doc_nro=factura.get("doc_nro"),
                cond_iva_receptor=factura.get("cond_iva"),
            )
            asociada = f"Factura C {factura['punto_venta']:04d}-{factura['numero']:08d}"
            desc = motivo or f"Nota de crédito de {asociada}"
            resultado["condicion_venta"] = factura.get("condicion_venta")
            resultado["item_descripcion"] = desc
            resultado["items_json"] = json.dumps(
                [{"desc": desc, "cant": 1, "precio": resultado["importe"],
                  "subtotal": resultado["importe"]}], ensure_ascii=False,
            )
            resultado["observaciones"] = " ".join(
                x for x in (f"Asociada a {asociada}.", motivo, resultado.get("observaciones")) if x
            )
            resultado["id"] = db.guardar(g.user["id"], resultado)
        except (afip.AfipError, ValueError) as e:
            error = str(e)
        except Exception as e:  # noqa: BLE001
            error = f"Error inesperado: {e}"

        if error:
            try:
                db.registrar_error(
                    g.user["id"], datetime.now(afip.AR_TZ).isoformat(),
                    cfg["entorno"], None, f"Nota de crédito: {error}",
                )
            except Exception:  # noqa: BLE001
                pass

    return render_template(
        "nota_credito.html",
        factura=factura, resultado=resultado, error=error,
        entorno=cfg["entorno"], cuit=cfg["cuit"],
    )


@app.route("/api/items-excel", methods=["POST"])
@auth.login_required
def api_items_excel():
    """Parsea un Excel/CSV de ítems y devuelve la lista para precargar el facturador."""
    fs = request.files.get("archivo")
    if not fs or not fs.filename:
        return {"error": "Elegí un archivo .xlsx o .csv."}
    try:
        return {"items": _parse_items_excel(fs)}
    except ValueError as e:
        return {"error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"error": f"No se pudo leer el archivo: {e}"}


@app.route("/api/padron")
@auth.login_required
def api_padron():
    """Devuelve la razón social/nombre de un CUIT/CUIL (consulta al padrón de ARCA)."""
    doc = "".join(c for c in request.args.get("doc", "") if c.isdigit())
    if len(doc) != 11:
        return {"error": "Ingresá un CUIT/CUIL de 11 dígitos."}
    if not PLATFORM_CUIT:
        return {"error": "La consulta de padrón no está configurada."}
    cfg = db.get_tenant_config(g.user["id"]) or {}
    entorno = cfg.get("entorno", "homologacion")
    cert, key = _cert_key(entorno)
    try:
        info = afip.consultar_padron(doc, entorno, cert, key, PLATFORM_CUIT)
        return {"nombre": info["nombre"], "estado": info.get("estado")}
    except Exception as e:  # noqa: BLE001
        msg = str(e)
        # No exponer errores internos de config/WSAA al usuario final.
        if any(k in msg.lower() for k in ("autoriz", "wsaa", "login", "ssl", "timed out", "connection")):
            return {"error": "No se pudo verificar el nombre en ARCA ahora."}
        return {"error": msg}


@app.route("/historial")
@auth.login_required
def historial():
    cfg = db.get_tenant_config(g.user["id"]) or {}
    entorno = cfg.get("entorno", "homologacion")
    return render_template(
        "historial.html",
        facturas=db.listar(g.user["id"], entorno=entorno),
        totales=db.totales(g.user["id"]),
        entorno=entorno,
    )


@app.route("/factura/<int:fid>.pdf")
@auth.login_required
def factura_pdf_route(fid):
    f = db.get_factura(g.user["id"], fid)
    if not f:
        abort(404)
    cfg = db.get_tenant_config(g.user["id"]) or {}
    f["concepto"] = cfg.get("concepto")
    try:
        f["items"] = json.loads(f["items_json"]) if f.get("items_json") else None
    except (ValueError, TypeError):
        f["items"] = None
    if f.get("doc_tipo") and int(f["doc_tipo"]) != 99 and f.get("doc_nro"):
        r = db.get_receptor(g.user["id"], f["doc_tipo"], f["doc_nro"])
        f["receptor_nombre"] = (r or {}).get("nombre") or ""
    emisor = {
        "cuit": cfg.get("cuit") or "",
        "razon_social": cfg.get("razon_social") or "",
        "condicion": "Responsable Monotributo",
        "domicilio": cfg.get("domicilio_comercial") or "",
        "ingresos_brutos": cfg.get("ingresos_brutos") or "",
        "inicio_actividades": cfg.get("inicio_actividades") or "",
        "condicion_venta": f.get("condicion_venta") or cfg.get("condicion_venta") or "",
        "item_descripcion": cfg.get("item_descripcion") or "",
        "leyenda": cfg.get("leyenda") or "",
    }
    data = pdf.factura_pdf(f, emisor)
    slug = "nota-credito-C" if (f.get("tipo") or "").lower().startswith("nota de cr") else "factura-C"
    nombre = f"{slug}-{int(f['punto_venta']):04d}-{int(f['numero']):08d}.pdf"
    return Response(
        data, mimetype="application/pdf",
        headers={"Content-Disposition": f'inline; filename="{nombre}"'},
    )


# --- control monotributo ----------------------------------------------------


@app.route("/resumen", methods=["GET", "POST"])
@auth.login_required
def resumen():
    uid = g.user["id"]
    cfg = db.get_tenant_config(uid) or {}
    entorno = cfg.get("entorno", "homologacion")
    msg = error = None

    if request.method == "POST":
        if "refrescar_topes" in request.form:
            try:
                topes, vigente = categorias.fetch_topes_arca()
                db.set_config("topes_json", json.dumps(topes))
                db.set_config("topes_vigente_desde", vigente)
                db.set_config("topes_actualizado", datetime.now(afip.AR_TZ).strftime("%d/%m/%Y %H:%M"))
                msg = f"Topes actualizados desde ARCA (vigentes desde {vigente})."
            except Exception as e:  # noqa: BLE001
                error = f"No pude actualizar los topes desde ARCA: {e}"
        elif "borrar_importados" in request.form:
            n = db.borrar_mis_comprobantes(uid, entorno)
            msg = (
                f"Borré {n} comprobante(s) importado(s). Las facturas emitidas por el "
                "facturador quedaron intactas."
                if n
                else "No había comprobantes importados para borrar."
            )
        elif "categoria" in request.form:
            cat = request.form["categoria"].strip().upper()
            if cat in categorias.TOPES or cat == "":
                db.upsert_tenant_config(uid, categoria=cat)
                msg = f"Categoría {cat} guardada." if cat else "Categoría desactivada."
            else:
                error = "Categoría inválida."
        else:
            archivo = request.files.get("csv")
            if not archivo or not archivo.filename:
                error = "Elegí el archivo CSV/ZIP exportado de Mis Comprobantes."
            else:
                try:
                    r = db.importar_mis_comprobantes(uid, archivo.read(), entorno)
                    if r.get("error"):
                        error = r["error"]
                    else:
                        rango = ""
                        if r["desde"]:
                            rango = f" (del {r['desde'][6:8]}/{r['desde'][4:6]}/{r['desde'][0:4]} al {r['hasta'][6:8]}/{r['hasta'][4:6]}/{r['hasta'][0:4]})"
                        msg = f"Importados {r['importados']} comprobantes{rango}."
                except Exception as e:  # noqa: BLE001
                    error = f"No pude procesar el archivo: {e}"

    hace_12 = (datetime.now(afip.AR_TZ) - timedelta(days=365)).strftime("%Y%m%d")
    detalle = db.resumen_detallado(uid, entorno, hace_12)
    topes, vigente_desde, topes_actualizado = _topes_vigentes()
    cat = (db.get_tenant_config(uid) or {}).get("categoria", "")
    total = detalle["movil"]["total"]
    cat_info = None
    if cat in topes:
        tope = topes[cat]
        cat_info = {
            "categoria": cat, "tope": tope, "restante": tope - total,
            "excedido": total > tope,
            "pct": min(total / tope * 100, 100) if tope else 0,
            "pct_real": (total / tope * 100) if tope else 0,
            "sugerida": categorias.categoria_para(total, topes),
        }

    return render_template(
        "resumen.html",
        meses=detalle["meses"], movil12=detalle["movil"],
        info=db.info_mis(uid, entorno), entorno=entorno,
        msg=msg, error=error, categoria=cat, cat_info=cat_info,
        topes=topes, vigente_desde=vigente_desde, topes_actualizado=topes_actualizado,
    )


@app.route("/recibidos", methods=["GET", "POST"])
@auth.login_required
def recibidos():
    uid = g.user["id"]
    cfg = db.get_tenant_config(uid) or {}
    entorno = cfg.get("entorno", "homologacion")
    msg = error = None

    if request.method == "POST":
        archivo = request.files.get("csv")
        if "borrar_recibidos" in request.form:
            n = db.borrar_recibidos(uid)
            msg = f"Borré {n} comprobante(s) recibido(s)." if n else "No había comprobantes recibidos para borrar."
        elif not archivo or not archivo.filename:
            error = "Elegí el archivo CSV/ZIP de Comprobantes Recibidos."
        else:
            try:
                r = db.importar_recibidos(uid, archivo.read())
                if r.get("error"):
                    error = r["error"]
                else:
                    rango = ""
                    if r["desde"]:
                        rango = f" (del {r['desde'][6:8]}/{r['desde'][4:6]}/{r['desde'][0:4]} al {r['hasta'][6:8]}/{r['hasta'][4:6]}/{r['hasta'][0:4]})"
                    msg = f"Importados {r['importados']} comprobantes recibidos{rango}."
            except Exception as e:  # noqa: BLE001
                error = f"No pude procesar el archivo: {e}"

    hace_12 = (datetime.now(afip.AR_TZ) - timedelta(days=365)).strftime("%Y%m%d")
    emit = db.resumen_detallado(uid, entorno, hace_12)
    recib = db.resumen_recibidos(uid, hace_12)
    comp = {}
    for m in emit["meses"]:
        comp[m["mes"]] = {"mes": m["mes"], "emitido": m["total"], "recibido": 0.0}
    for m in recib["meses"]:
        comp.setdefault(m["mes"], {"mes": m["mes"], "emitido": 0.0, "recibido": 0.0})["recibido"] = m["total"]
    comparativo = [comp[k] for k in sorted(comp, reverse=True)]
    emit12 = emit["movil"]["total"]
    recib12 = recib["movil"]["total"]
    ratio = (recib12 / emit12 * 100) if emit12 else None

    return render_template(
        "recibidos.html",
        comparativo=comparativo, meses=recib["meses"],
        info=db.info_recibidos(uid), entorno=entorno,
        emit12=emit12, recib12=recib12, ratio=ratio,
        msg=msg, error=error,
    )


MP_AUTO_SYNC_COOLDOWN = timedelta(minutes=10)


def _sincronizar_mp(uid, token):
    """Sincroniza y actualiza mp_last_sync siempre (incluso si falla), para no
    reintentar en cada request mientras el error persista (ej. token vencido)."""
    try:
        encontradas = mercadopago.buscar_transferencias(token)
        return db.upsert_transferencias_mp(uid, encontradas)
    finally:
        db.upsert_tenant_config(uid, mp_last_sync=datetime.now(afip.AR_TZ).isoformat())


def _hace_tiempo(iso):
    if not iso:
        return None
    try:
        dt = datetime.fromisoformat(iso)
    except ValueError:
        return None
    mins = int((datetime.now(afip.AR_TZ) - dt).total_seconds() // 60)
    if mins < 1:
        return "hace instantes"
    if mins < 60:
        return f"hace {mins} min"
    horas = mins // 60
    if horas < 24:
        return f"hace {horas} h"
    return f"hace {horas // 24} d"


@app.route("/mercadopago", methods=["GET", "POST"])
@auth.login_required
def mercadopago_view():
    uid = g.user["id"]
    cfg = db.get_tenant_config(uid) or {}
    token = (cfg.get("mp_access_token") or "").strip()
    msg = error = None

    if request.method == "POST" and "sincronizar" in request.form:
        if not token:
            error = "Primero guardá tu Access Token de Mercado Pago en Mi cuenta."
        else:
            try:
                nuevas = _sincronizar_mp(uid, token)
                msg = (f"Encontré {nuevas} transferencia(s) nueva(s)." if nuevas
                       else "No hay transferencias nuevas en los últimos 60 días.")
            except mercadopago.MPError as e:
                error = str(e)
    elif request.method == "POST" and "marcar" in request.form:
        db.marcar_transferencia_mp_facturada(uid, request.form["marcar"], None)
        msg = "Marcada como facturada."
    elif request.method == "POST" and "despendiente" in request.form:
        db.marcar_transferencia_mp_pendiente(uid, request.form["despendiente"])
        msg = "Vuelta a pendiente."
    elif request.method == "GET" and token:
        last = cfg.get("mp_last_sync")
        try:
            vencido = not last or (datetime.now(afip.AR_TZ) - datetime.fromisoformat(last)) > MP_AUTO_SYNC_COOLDOWN
        except ValueError:
            vencido = True
        if vencido:
            try:
                _sincronizar_mp(uid, token)
            except mercadopago.MPError:
                pass  # auto-sync silencioso: si falla, el botón manual muestra el motivo

    cfg = db.get_tenant_config(uid) or {}  # releer: el sync puede haber actualizado mp_last_sync
    return render_template(
        "mercadopago.html",
        transferencias=db.listar_transferencias_mp(uid),
        token_configurado=bool(token),
        ultima_sync=_hace_tiempo(cfg.get("mp_last_sync")),
        msg=msg, error=error,
    )


@app.route("/facturar-lote", methods=["GET", "POST"])
@auth.login_required
def facturar_lote():
    """Factura en lote transferencias de Mercado Pago pendientes, elegidas desde
    /mercadopago. Dos modos: 'junto' (una sola factura por la suma de todas) o
    'individual' (una factura por cada transferencia)."""
    cfg = db.get_tenant_config(g.user["id"])
    if not cfg or not cfg.get("delegacion_ok") or not cfg.get("cuit"):
        return redirect(url_for("onboarding"))
    uid = g.user["id"]

    # OJO: usar request.values (args + form combinados) acá duplicaba cada mp_id
    # cuando el formulario de confirmación hacía POST sin "action" propio: el
    # navegador reenvía el POST a la URL actual, que todavía lleva en la query
    # string el ?modo=...&mp_id=... de la carga por GET, y eso se sumaba a los
    # mismos valores que ya venían en los campos ocultos del POST — cada
    # transferencia terminaba facturada dos veces. Por eso una fuente por método.
    origen = request.form if request.method == "POST" else request.args
    modo = origen.get("modo", "").strip()
    if modo not in ("junto", "individual"):
        return redirect(url_for("mercadopago_view"))

    hoy_date = datetime.now(afip.AR_TZ).date()
    hoy = hoy_date.strftime("%Y-%m-%d")
    fecha_min_afip = hoy_date - timedelta(days=10)
    ultima_fc = db.ultima_fecha_factura(uid, cfg["entorno"])
    ultima_fc_date = datetime.strptime(ultima_fc, "%Y%m%d").date() if ultima_fc else None
    fecha_min = max(fecha_min_afip, ultima_fc_date) if ultima_fc_date else fecha_min_afip

    def fecha_ajustada(fecha_str):
        try:
            d = datetime.strptime((fecha_str or "")[:10], "%Y-%m-%d").date()
        except ValueError:
            return hoy_date, None
        if d > hoy_date:
            return hoy_date, None
        if d < fecha_min:
            return fecha_min, f"se ajustó desde el {d.strftime('%d/%m/%Y')}"
        return d, None

    mp_ids = origen.getlist("mp_id")
    transfers = []
    for mid in mp_ids:
        t = db.obtener_transferencia_mp(uid, mid)
        if t and t["estado"] == "pendiente":
            transfers.append(t)
    transfers.sort(key=lambda t: t["fecha"])

    resultados = []
    errores = []
    procesado = False

    if request.method == "POST":
        procesado = True
        if not transfers:
            errores.append("Esas transferencias ya no están pendientes (puede que ya las hayas facturado).")
        else:
            cert, key = _cert_key(cfg["entorno"])
            cond_venta = request.form.get("condicion_venta", "").strip() or cfg.get("condicion_venta") or "Contado"

            if modo == "junto":
                try:
                    fecha = request.form.get("fecha", "").strip() or hoy
                    fecha_cmp = fecha.replace("-", "")
                    if ultima_fc and fecha_cmp < ultima_fc:
                        raise ValueError(
                            "No podés facturar con una fecha anterior a tu última factura "
                            f"({ultima_fc[6:8]}/{ultima_fc[4:6]}/{ultima_fc[0:4]}). Elegí esa fecha o una posterior."
                        )
                    doc_tipo = request.form.get("doc_tipo", "99").strip() or "99"
                    doc_nro = request.form.get("doc_nro", "").strip()
                    cond_iva = request.form.get("cond_iva", "").strip() or None
                    nombre = request.form.get("receptor_nombre", "").strip()

                    items, total = [], 0.0
                    for t in transfers:
                        sub = round(float(t["monto"]), 2)
                        quien = t["payer_nombre"] or t["payer_email"] or "Transferencia"
                        items.append({
                            "desc": f"{t['descripcion'] or 'Transferencia MP'} — {t['fecha'][:10]} — {quien}",
                            "cant": 1, "precio": sub, "subtotal": sub,
                        })
                        total += sub
                    total = round(total, 2)

                    resultado = afip.emitir_factura_c(
                        cuit=cfg["cuit"], entorno=cfg["entorno"], cert_path=cert, key_path=key,
                        punto_venta=cfg["punto_venta"], importe=str(total), concepto=cfg["concepto"],
                        fecha=fecha,
                        actividad=(cfg.get("actividad") or None) if cfg["entorno"] == "produccion" else None,
                        doc_tipo=doc_tipo, doc_nro=doc_nro, cond_iva_receptor=cond_iva,
                    )
                    resultado["condicion_venta"] = cond_venta
                    resultado["items_json"] = json.dumps(items, ensure_ascii=False)
                    resultado["item_descripcion"] = items[0]["desc"]
                    resultado["id"] = db.guardar(uid, resultado)
                    for t in transfers:
                        db.marcar_transferencia_mp_facturada(uid, t["mp_payment_id"], resultado["id"])
                    if resultado.get("doc_tipo") and int(resultado["doc_tipo"]) != 99:
                        db.guardar_receptor(
                            uid, resultado["doc_tipo"], resultado["doc_nro"], nombre,
                            int(cond_iva) if cond_iva else None,
                        )
                    resultado["cantidad"] = len(transfers)
                    resultados.append(resultado)
                except (afip.AfipError, ValueError) as e:
                    errores.append(str(e))
                except Exception as e:  # noqa: BLE001
                    errores.append(f"Error inesperado: {e}")

            else:  # individual: una factura por transferencia, Consumidor Final salvo que se pida lo contrario
                fechas = request.form.getlist("fecha_item")
                usar_pagador = set(request.form.getlist("usar_pagador"))
                fecha_de = dict(zip(mp_ids, fechas))
                ultima = ultima_fc
                for t in transfers:
                    fecha_i = (fecha_de.get(t["mp_payment_id"]) or hoy).strip()
                    fecha_cmp = fecha_i.replace("-", "")
                    if ultima and fecha_cmp < ultima:
                        fecha_i = f"{ultima[0:4]}-{ultima[4:6]}-{ultima[6:8]}"
                        fecha_cmp = ultima
                    identificar = t["mp_payment_id"] in usar_pagador and t["payer_doc_tipo"]
                    doc_tipo = t["payer_doc_tipo"] if identificar else 99
                    doc_nro = t["payer_doc_nro"] if identificar else None
                    try:
                        resultado = afip.emitir_factura_c(
                            cuit=cfg["cuit"], entorno=cfg["entorno"], cert_path=cert, key_path=key,
                            punto_venta=cfg["punto_venta"], importe=str(round(float(t["monto"]), 2)),
                            concepto=cfg["concepto"], fecha=fecha_i,
                            actividad=(cfg.get("actividad") or None) if cfg["entorno"] == "produccion" else None,
                            doc_tipo=doc_tipo, doc_nro=doc_nro,
                        )
                        desc = t["descripcion"] or "Transferencia MP"
                        resultado["condicion_venta"] = cond_venta
                        resultado["item_descripcion"] = desc
                        resultado["items_json"] = json.dumps(
                            [{"desc": desc, "cant": 1, "precio": resultado["importe"],
                              "subtotal": resultado["importe"]}],
                            ensure_ascii=False,
                        )
                        resultado["id"] = db.guardar(uid, resultado)
                        db.marcar_transferencia_mp_facturada(uid, t["mp_payment_id"], resultado["id"])
                        if resultado.get("doc_tipo") and int(resultado["doc_tipo"]) != 99:
                            db.guardar_receptor(
                                uid, resultado["doc_tipo"], resultado["doc_nro"], t["payer_nombre"], None,
                            )
                        ultima = max(ultima or "", fecha_cmp)
                        resultado["_mp_id"] = t["mp_payment_id"]
                        resultados.append(resultado)
                    except (afip.AfipError, ValueError) as e:
                        errores.append(f"Transferencia del {t['fecha'][:10]} (${formato_ars(t['monto'])}): {e}")
                    except Exception as e:  # noqa: BLE001
                        errores.append(f"Transferencia del {t['fecha'][:10]}: error inesperado: {e}")

            if errores:
                try:
                    db.registrar_error(
                        uid, datetime.now(afip.AR_TZ).isoformat(), cfg["entorno"], None,
                        f"Facturar lote ({modo}): " + "; ".join(errores),
                    )
                except Exception:  # noqa: BLE001
                    pass
            # Las que quedaron facturadas en este request salen de la lista pendiente
            # (relevante en modo individual con éxito parcial).
            facturadas_ahora = (
                {r["_mp_id"] for r in resultados} if modo == "individual"
                else {t["mp_payment_id"] for t in transfers} if resultados else set()
            )
            transfers = [t for t in transfers if t["mp_payment_id"] not in facturadas_ahora]

    filas = []
    for t in transfers:
        d, nota = fecha_ajustada(t["fecha"])
        filas.append({**t, "fecha_prefill": d.strftime("%Y-%m-%d"), "nota_fecha": nota})
    total = round(sum(float(t["monto"]) for t in transfers), 2)

    return render_template(
        "facturar_lote.html",
        modo=modo, filas=filas, total=total, cantidad=len(filas),
        resultados=resultados, errores=errores, procesado=procesado,
        hoy=hoy, fecha_min=fecha_min.strftime("%Y-%m-%d"),
        entorno=cfg["entorno"], punto_venta=cfg["punto_venta"], cuit=cfg["cuit"],
        receptores=db.listar_receptores(uid),
        condiciones=CONDICIONES_VENTA,
        cond_venta_default=cfg.get("condicion_venta") or "Contado",
        ultima_fecha_factura=(f"{ultima_fc[0:4]}-{ultima_fc[4:6]}-{ultima_fc[6:8]}" if ultima_fc else None),
    )


# --- onboarding -------------------------------------------------------------


@app.route("/onboarding", methods=["GET", "POST"])
@auth.login_required
def onboarding():
    uid = g.user["id"]
    cfg = db.get_tenant_config(uid) or {}
    error = None

    if request.method == "POST" and request.form.get("accion") == "marcar":
        # El cliente avisa que completó sus pasos en AFIP.
        db.upsert_tenant_config(
            uid, cliente_marco_arca=1,
            arca_marcado_en=datetime.now(afip.AR_TZ).strftime("%d/%m/%Y %H:%M"),
        )
        cfg = db.get_tenant_config(uid) or {}

    elif request.method == "POST":
        # Carga de datos + verificación — solo si el admin habilitó (o ya conectado).
        if not (cfg.get("admin_habilito") or cfg.get("delegacion_ok")):
            error = "Todavía no está habilitada la carga de datos. Esperá la confirmación del administrador."
        else:
            cuit = "".join(c for c in request.form.get("cuit", "") if c.isdigit())
            pv = request.form.get("punto_venta", "").strip()
            actividad = "".join(c for c in request.form.get("actividad", "") if c.isdigit())
            razon = request.form.get("razon_social", "").strip()
            concepto = request.form.get("concepto", "2").strip()
            entorno = request.form.get("entorno", "homologacion").strip()

            if len(cuit) != 11:
                error = "El CUIT debe tener 11 dígitos (sin guiones)."
            elif not pv.isdigit():
                error = "El punto de venta debe ser un número."
            else:
                db.upsert_tenant_config(
                    uid, cuit=cuit, punto_venta=int(pv), actividad=actividad or None,
                    razon_social=razon, concepto=int(concepto), entorno=entorno,
                )
                cert, key = _cert_key(entorno)
                try:
                    afip.verificar_delegacion(cuit, entorno, cert, key, int(pv))
                    db.set_delegacion_ok(uid, 1)
                    return redirect(url_for("facturar"))
                except Exception as e:  # noqa: BLE001
                    db.set_delegacion_ok(uid, 0)
                    msg = str(e)
                    if "11002" in msg:
                        try:
                            pvs = afip.listar_puntos_venta(cuit, entorno, cert, key)
                        except Exception:  # noqa: BLE001
                            pvs = []
                        if pvs:
                            disp = "Tus puntos de venta Web Service disponibles son: " + ", ".join(str(p) for p in pvs) + "."
                        else:
                            disp = "No encontramos puntos de venta Web Service: creá uno del tipo “Factura Electrónica – Web Services”."
                        error = f"El punto de venta {pv} no está habilitado para Web Service. {disp}"
                    elif "lista de relaciones" in msg or "[600]" in msg:
                        error = (
                            "Todavía no está habilitada la delegación. Si ya autorizaste el "
                            "servicio WSFE a la plataforma, ARCA puede tardar un rato en "
                            "habilitarla (de minutos a un par de horas, a veces hasta el día "
                            "siguiente). Esperá un poco y volvé a tocar “Verificar conexión” — "
                            "no hace falta volver a autorizar."
                        )
                    else:
                        error = (
                            f"ARCA no validó la conexión: {e}\n\n"
                            "Revisá que (1) hayas autorizado el computador fiscal de la "
                            "plataforma para el servicio WSFE en Administrador de Relaciones, "
                            "y (2) que el punto de venta sea del tipo Web Service."
                        )
                cfg = db.get_tenant_config(uid) or {}

    return render_template(
        "onboarding.html", cfg=cfg, error=error,
        platform_cuit=PLATFORM_CUIT, platform_alias=PLATFORM_ALIAS,
        imgs=_guia_imgs(),
    )


# --- cuenta -----------------------------------------------------------------


@app.route("/cuenta", methods=["GET", "POST"])
@auth.login_required
def cuenta():
    uid = g.user["id"]
    msg = error = None
    if request.method == "POST":
        if request.form.get("accion") == "datos":
            db.upsert_tenant_config(
                uid,
                razon_social=request.form.get("razon_social", "").strip(),
                domicilio_comercial=request.form.get("domicilio_comercial", "").strip(),
                ingresos_brutos=request.form.get("ingresos_brutos", "").strip(),
                inicio_actividades=request.form.get("inicio_actividades", "").strip(),
                condicion_venta=request.form.get("condicion_venta", "").strip(),
                item_descripcion=request.form.get("item_descripcion", "").strip(),
                leyenda=request.form.get("leyenda", "").strip(),
            )
            msg = "Datos de facturación guardados."
        elif request.form.get("accion") == "item_add":
            db.agregar_item(uid, request.form.get("item", ""))
            msg = "Ítem agregado al catálogo."
        elif request.form.get("accion") == "item_del":
            db.borrar_item(uid, request.form.get("item", ""))
            msg = "Ítem eliminado."
        elif request.form.get("accion") == "mp_token":
            token = request.form.get("mp_access_token", "").strip()
            db.upsert_tenant_config(uid, mp_access_token=token)
            msg = "Access Token de Mercado Pago guardado." if token else "Access Token de Mercado Pago borrado."
        elif request.form.get("accion") == "mp_token_borrar":
            db.upsert_tenant_config(uid, mp_access_token="")
            msg = "Access Token de Mercado Pago borrado."
        else:
            actual = request.form.get("password_actual", "")
            nueva = request.form.get("password_nueva", "")
            if not auth.verify_password(g.user["password_hash"], actual):
                error = "La clave actual es incorrecta."
            elif len(nueva) < 8:
                error = "La clave nueva debe tener al menos 8 caracteres."
            else:
                db.set_user_password(uid, auth.hash_password(nueva))
                msg = "Clave actualizada."
    return render_template(
        "cuenta.html", cfg=db.get_tenant_config(uid) or {}, msg=msg, error=error,
        condiciones=CONDICIONES_VENTA, items=db.listar_items(uid),
    )


# --- admin (invite-only) ----------------------------------------------------


@app.route("/admin/guia")
@auth.admin_required
def admin_guia():
    return render_template(
        "admin_guia.html", platform_cuit=PLATFORM_CUIT, platform_alias=PLATFORM_ALIAS
    )


@app.route("/guia-img/<slot>")
@auth.login_required
def guia_img(slot):
    if slot not in _SLOT_KEYS:
        abort(404)
    path = _slot_file(slot)
    if not path:
        abort(404)
    return send_file(path)


@app.route("/admin/imagenes", methods=["GET", "POST"])
@auth.admin_required
def admin_imagenes():
    msg = error = None
    if request.method == "POST":
        slot = request.form.get("slot", "")
        if slot not in _SLOT_KEYS:
            error = "Slot inválido."
        elif request.form.get("accion") == "borrar":
            f = _slot_file(slot)
            if f:
                os.remove(f)
            msg = "Imagen eliminada."
        else:
            archivo = request.files.get("imagen")
            if not archivo or not archivo.filename:
                error = "Elegí una imagen."
            else:
                ext = archivo.filename.rsplit(".", 1)[-1].lower() if "." in archivo.filename else ""
                if ext not in _IMG_EXTS:
                    error = "Formato no soportado (png, jpg, webp, gif)."
                else:
                    prev = _slot_file(slot)
                    if prev:
                        os.remove(prev)
                    archivo.save(os.path.join(ONBOARDING_DIR, slot + "." + ext))
                    msg = "Imagen subida."
    slots = [{**s, "tiene": bool(_slot_file(s["key"]))} for s in GUIA_SLOTS]
    return render_template("admin_imagenes.html", slots=slots, msg=msg, error=error)


@app.route("/admin/users", methods=["GET", "POST"])
@auth.admin_required
def admin_users():
    msg = error = None
    if request.method == "POST":
        accion = request.form.get("accion")
        if accion == "crear":
            email = request.form.get("email", "").strip().lower()
            password = request.form.get("password", "")
            role = "admin" if request.form.get("role") == "admin" else "user"
            if "@" not in email or len(password) < 8:
                error = "Email inválido o clave de menos de 8 caracteres."
            elif db.get_user_by_email(email):
                error = "Ya existe un usuario con ese email."
            else:
                db.create_user(email, auth.hash_password(password), role=role)
                msg = f"Usuario {email} creado."
        elif accion == "toggle":
            target = int(request.form.get("user_id"))
            if target == g.user["id"]:
                error = "No podés desactivar tu propia cuenta."
            else:
                u = db.get_user_by_id(target)
                if u:
                    db.set_user_active(target, 0 if u["activo"] else 1)
                    msg = "Usuario actualizado."
        elif accion == "blanquear":
            target = int(request.form.get("user_id"))
            u = db.get_user_by_id(target)
            if u:
                pw = secrets.token_urlsafe(9)
                db.set_user_password(target, auth.hash_password(pw))
                msg = f"Clave de {u['email']} reseteada. Clave temporal nueva: {pw}"
        elif accion == "habilitar":
            target = int(request.form.get("user_id"))
            u = db.get_user_by_id(target)
            db.upsert_tenant_config(target, admin_habilito=1)
            msg = f"Habilitaste la carga de datos para {u['email'] if u else target}."
        elif accion == "borrar":
            target = int(request.form.get("user_id"))
            if target == g.user["id"]:
                error = "No podés borrar tu propia cuenta."
            else:
                u = db.get_user_by_id(target)
                db.delete_user(target)
                msg = f"Usuario {u['email'] if u else target} borrado (cuenta y datos)."
    usuarios = db.list_users_estado()
    esperando = sum(
        1 for u in usuarios
        if u.get("cliente_marco_arca") and not u.get("admin_habilito")
        and not u.get("delegacion_ok") and u["role"] != "admin"
    )
    return render_template(
        "admin_users.html", usuarios=usuarios, esperando=esperando, msg=msg, error=error
    )


if __name__ == "__main__":
    db.init_db()
    app.run(host="127.0.0.1", port=5001, debug=False)
