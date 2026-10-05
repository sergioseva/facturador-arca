"""Integración con la API de Mercado Pago: lectura de transferencias recibidas.

Usa el Access Token de producción personal del usuario (el que se genera en
developers.mercadopago.com, sin flujo OAuth) solo para LEER pagos — nunca se
cobra ni se mueve dinero desde acá.
"""

from datetime import datetime, timedelta, timezone

import requests

API_BASE = "https://api.mercadopago.com"
TIMEOUT = 15

# Tipos de documento de ARCA (AFIP) usados al mapear la identificación del pagador.
_DOC_TIPO_MP = {"DNI": 96, "CUIT": 80, "CUIL": 86}


class MPError(Exception):
    pass


def _get(path, access_token, params=None):
    try:
        resp = requests.get(
            f"{API_BASE}{path}",
            headers={"Authorization": f"Bearer {access_token}"},
            params=params or {},
            timeout=TIMEOUT,
        )
    except requests.RequestException as e:
        raise MPError(f"No se pudo conectar con Mercado Pago: {e}") from e

    if resp.status_code == 401:
        raise MPError("El Access Token de Mercado Pago es inválido o venció. Revisalo en Mi cuenta.")
    if not resp.ok:
        detalle = ""
        try:
            detalle = resp.json().get("message", "")
        except ValueError:
            pass
        raise MPError(f"Mercado Pago respondió con error ({resp.status_code}). {detalle}".strip())
    return resp.json()


def _es_transferencia(pago):
    return pago.get("operation_type") == "money_transfer" and pago.get("status") == "approved"


def _mapear_doc(identification):
    if not identification:
        return None, None
    tipo = (identification.get("type") or "").upper()
    nro = (identification.get("number") or "").strip()
    if not nro:
        return None, None
    return _DOC_TIPO_MP.get(tipo), nro


def _normalizar(pago):
    payer = pago.get("payer") or {}
    doc_tipo, doc_nro = _mapear_doc(payer.get("identification"))
    nombre = " ".join(
        p for p in (payer.get("first_name"), payer.get("last_name")) if p
    ).strip() or payer.get("email") or ""
    return {
        "mp_payment_id": str(pago["id"]),
        "fecha": pago.get("date_approved") or pago.get("date_created") or "",
        "monto": float(pago.get("transaction_amount") or 0),
        "payer_nombre": nombre,
        "payer_doc_tipo": doc_tipo,
        "payer_doc_nro": doc_nro,
        "payer_email": payer.get("email") or "",
        "descripcion": pago.get("description") or "Transferencia recibida",
    }


def buscar_transferencias(access_token, dias=60):
    """Trae del último `dias` los pagos aprobados de tipo money_transfer (recibidos).

    Filtra `operation_type` del lado de Mercado Pago (no solo en el cliente):
    reduce mucho el total a paginar y evita traer pagos que de entrada no sirven.
    """
    desde = (datetime.now(timezone.utc) - timedelta(days=dias)).strftime("%Y-%m-%dT%H:%M:%S.000-00:00")
    hasta = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000-00:00")

    resultados, offset, limite = [], 0, 100
    while True:
        data = _get(
            "/v1/payments/search",
            access_token,
            params={
                "sort": "date_created",
                "criteria": "desc",
                "range": "date_created",
                "begin_date": desde,
                "end_date": hasta,
                "operation_type": "money_transfer",
                "limit": limite,
                "offset": offset,
            },
        )
        pagos = data.get("results", [])
        resultados.extend(_normalizar(p) for p in pagos if _es_transferencia(p))
        total = (data.get("paging") or {}).get("total", 0)
        offset += limite
        if offset >= total or not pagos:
            break
    return resultados
