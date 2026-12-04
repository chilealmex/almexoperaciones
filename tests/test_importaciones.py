"""Módulo de Importaciones: lógica de cálculo contable y rutas."""

from app.extensions import db as _db
from app.models.importacion import DinRegistro, Importacion, ProveedorImportacion
from app.utils import importaciones_calculo as calculo
from tests.conftest import login
from tests.test_permissions import _crear_superadmin


def _crear_importacion(db, empresa, **kwargs):
    datos = {"empresa_id": empresa.id, "monto": 0}
    datos.update(kwargs)
    importacion = Importacion(**datos)
    db.session.add(importacion)
    db.session.flush()
    calculo.sembrar_lineas_plantilla(importacion)
    calculo.recalcular(importacion)
    db.session.commit()
    return importacion


# --- Lógica de cálculo (recalcular) ---------------------------------------


def test_sembrar_lineas_plantilla_crea_las_seis_grupos_y_sus_cuentas(db, empresa):
    importacion = _crear_importacion(db, empresa)
    for tipo in calculo.TIPOS_ASIENTO:
        assert importacion.meta_de(tipo) is not None
        assert len(importacion.lineas_de(tipo)) == len(calculo.ROW_TEMPLATES[tipo])


def test_factura_agencia_calcula_iva_19_por_ciento_y_total_proveedor(db, empresa):
    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    importacion.linea_por_rol("factura_agencia", "fa_l2").debe = 50_000
    calculo.recalcular(importacion)
    db.session.commit()

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 28_500  # 19% de 150.000
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 178_500


def test_din_convierte_usd_a_clp_y_calcula_factura_por_recibir(db, empresa):
    importacion = _crear_importacion(db, empresa)
    meta = importacion.meta_de("din")
    meta.monto_usd = 1000
    meta.tipo_cambio = 900
    calculo.recalcular(importacion)
    db.session.commit()

    din_monto = importacion.linea_por_rol("din", "din_monto")
    din_fpr = importacion.linea_por_rol("din", "din_facturaporrecibir")
    din_provnac = importacion.linea_por_rol("din", "din_provnac")
    assert din_monto.debe == 900_000
    assert din_fpr.debe == round(900_000 / 0.19)
    assert din_provnac.haber == din_monto.debe + din_fpr.debe


def test_cuadratura_toma_los_totales_de_factura_agencia_din_y_saldo_anterior(db, empresa):
    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    importacion.meta_de("din").monto_usd = 500
    importacion.meta_de("din").tipo_cambio = 900
    importacion.meta_de("cuadratura").saldo_anterior_monto = 15_000
    calculo.recalcular(importacion)
    db.session.commit()

    fa_provnac = importacion.linea_por_rol("factura_agencia", "fa_provnac")
    din_fpr = importacion.linea_por_rol("din", "din_facturaporrecibir")
    din_provnac = importacion.linea_por_rol("din", "din_provnac")

    assert importacion.linea_por_rol("cuadratura", "cua_provnac_ini").debe == fa_provnac.haber
    assert importacion.linea_por_rol("cuadratura", "cua_anticipo").haber == 15_000
    assert importacion.linea_por_rol("cuadratura", "cua_facturaporrecibir").haber == din_fpr.debe
    assert importacion.linea_por_rol("cuadratura", "cua_provnac_tesoreria").debe == din_provnac.haber


def test_costeo_diferencia_positiva_se_traslada_al_ajuste(db, empresa):
    importacion = _crear_importacion(db, empresa, monto=1_000_000)
    importacion.linea_por_rol("costeo", "costeo_invoice").haber = 700_000
    importacion.linea_por_rol("costeo", "costeo_seguro").haber = 100_000
    calculo.recalcular(importacion)
    db.session.commit()

    assert importacion.costeo_valor == 1_000_000
    assert importacion.costeo_suma == 800_000
    assert importacion.costeo_diferencia == 200_000

    aj_ext = importacion.linea_por_rol("ajuste", "aj_extransito")
    aj_adj = importacion.linea_por_rol("ajuste", "aj_ajuste")
    assert (aj_ext.debe, aj_ext.haber) == (200_000, 0)
    assert (aj_adj.debe, aj_adj.haber) == (0, 200_000)


def test_costeo_diferencia_negativa_se_traslada_al_ajuste_en_sentido_contrario(db, empresa):
    importacion = _crear_importacion(db, empresa, monto=500_000)
    importacion.linea_por_rol("costeo", "costeo_invoice").haber = 700_000
    calculo.recalcular(importacion)
    db.session.commit()

    assert importacion.costeo_diferencia == -200_000
    aj_ext = importacion.linea_por_rol("ajuste", "aj_extransito")
    aj_adj = importacion.linea_por_rol("ajuste", "aj_ajuste")
    assert (aj_ext.debe, aj_ext.haber) == (0, 200_000)
    assert (aj_adj.debe, aj_adj.haber) == (200_000, 0)


def test_costeo_valor_linea_copia_los_datos_generales_de_la_importacion(db, empresa):
    from datetime import date

    importacion = _crear_importacion(db, empresa, monto=250_000, pei="39", fecha_pei=date(2026, 3, 1), proveedor_nombre="ACME")
    linea_valor = importacion.linea_por_rol("costeo", "costeo_valor")
    assert linea_valor.debe == 250_000
    assert linea_valor.n_doc == "39"
    assert linea_valor.proveedor == "ACME"
    assert linea_valor.fecha == date(2026, 3, 1)


def test_dif_por_linea_de_costeo_es_haber_menos_ecomex(db, empresa):
    importacion = _crear_importacion(db, empresa)
    linea = importacion.linea_por_rol("costeo", "costeo_invoice")
    linea.haber = 100_000
    linea.ecomex = 90_000
    calculo.recalcular(importacion)
    assert linea.dif == 10_000


def test_descripcion_de_linea_de_plantilla_no_se_puede_editar_a_mano(db, empresa):
    importacion = _crear_importacion(db, empresa)
    assert calculo.es_campo_calculado("costeo", "costeo_invoice", "descripcion") is True
    assert calculo.es_campo_calculado("costeo", None, "descripcion") is False


def test_grupo_esta_cuadrado_y_tiene_descuadre(db, empresa):
    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    calculo.recalcular(importacion)
    db.session.commit()
    # factura agencia siempre cuadra sola (el haber se calcula a partir del debe)
    assert calculo.grupo_esta_cuadrado(importacion, "factura_agencia") is True

    # una cuadratura desbalanceada a mano sí debe detectarse
    importacion.linea_por_rol("cuadratura", "cua_deudores").debe = 5_000
    calculo.recalcular(importacion)
    db.session.commit()
    assert calculo.tiene_descuadre(importacion) is True


def test_agregar_lineas_faltantes_no_duplica_las_existentes(db, empresa):
    importacion = _crear_importacion(db, empresa)
    total_costeo = len(importacion.lineas_de("costeo"))
    agregadas = calculo.agregar_lineas_faltantes(importacion, "costeo")
    assert agregadas == 0
    assert len(importacion.lineas_de("costeo")) == total_costeo


# --- Rutas: permisos ---------------------------------------------------


def test_las_rutas_exigen_sesion(client):
    assert client.get("/importaciones/").status_code == 302


def test_bodega_no_tiene_acceso_a_importaciones(client, usuario_bodega):
    login(client, "bodega@test.cl")
    assert client.get("/importaciones/").status_code == 403


def test_admin_ve_el_dashboard_y_las_vistas_principales(client, usuario_admin):
    login(client, "admin@test.cl")
    for ruta in (
        "/importaciones/",
        "/importaciones/resumen",
        "/importaciones/detalle",
        "/importaciones/costeo-detallado",
        "/importaciones/agencias",
        "/importaciones/proveedores",
        "/importaciones/din",
    ):
        respuesta = client.get(ruta)
        assert respuesta.status_code == 200, ruta


# --- Rutas: CRUD de importaciones --------------------------------------


def test_crear_importacion_siembra_los_asientos_y_redirige_al_detalle(client, usuario_admin, empresa, db):
    login(client, "admin@test.cl")
    respuesta = client.post(
        "/importaciones/resumen/nueva",
        data={
            "pei": "39",
            "imp": "1284",
            "proveedor_nombre": "ACME LTD",
            "monto": "1000000",
            "agencia": "DHL",
            "tipo_saldo": "a_favor",
            "saldo_agencia": "0",
            "estado": "pendiente",
        },
        follow_redirects=True,
    )
    assert respuesta.status_code == 200
    importacion = Importacion.query.filter_by(empresa_id=empresa.id, pei="39").first()
    assert importacion is not None
    assert len(importacion.lineas) == sum(len(v) for v in calculo.ROW_TEMPLATES.values())
    assert importacion.linea_por_rol("costeo", "costeo_valor").debe == 1_000_000


def test_detalle_por_pei_encuentra_la_importacion_por_numero(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="77")
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/detalle?pei=77", follow_redirects=False)
    assert respuesta.status_code == 302
    assert "/importaciones/detalle/" in respuesta.headers["Location"]


def test_cuadratura_contable_se_puede_filtrar_por_estado_y_texto(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="10", proveedor_nombre="ALMEX CANADA", estado="cerrado")
    _crear_importacion(db, empresa, pei="11", proveedor_nombre="DONGGUAN FANGKUN", estado="pendiente")
    login(client, "admin@test.cl")

    respuesta = client.get("/importaciones/detalle?estado=cerrado")
    texto = respuesta.get_data(as_text=True)
    assert "ALMEX CANADA" in texto
    assert "DONGGUAN FANGKUN" not in texto

    respuesta = client.get("/importaciones/detalle?texto=DONGGUAN")
    texto = respuesta.get_data(as_text=True)
    assert "DONGGUAN FANGKUN" in texto
    assert "ALMEX CANADA" not in texto


def test_cuadratura_contable_lista_muestra_monto_y_oc(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="12", proveedor_nombre="ALMEX CANADA", monto=11574390, oc="14541")
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/detalle")
    texto = respuesta.get_data(as_text=True)
    assert "11.574.390" in texto
    assert "14541" in texto


def test_secciones_de_asientos_muestran_alerta_de_comprobante_faltante(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="13")
    login(client, "admin@test.cl")

    respuesta = client.get(f"/importaciones/detalle/{importacion.id}")
    texto = respuesta.get_data(as_text=True)
    assert "Sin N° comprobante" in texto

    importacion.meta_de("din").cbte = "4582"
    _db.session.commit()

    respuesta = client.get(f"/importaciones/detalle/{importacion.id}")
    texto = respuesta.get_data(as_text=True)
    assert "N° comprobante 4582" in texto


def test_resumen_muestra_el_estado_como_badge_de_solo_lectura(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="20", estado="costeando")
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/resumen")
    texto = respuesta.get_data(as_text=True)
    assert "bg-warning" in texto
    assert "Costeando" in texto
    assert "select-estado" not in texto


def test_filtro_por_mes_no_usa_strftime_y_filtra_bien(client, usuario_admin, empresa, db):
    """func.strftime() no existe en PostgreSQL (producción) y revienta con un 500;
    el filtro debe armarse con extract(), que sí es portable entre motores."""
    from datetime import date

    _crear_importacion(db, empresa, pei="30", proveedor_nombre="ALMEX AGOSTO", fecha_pei=date(2026, 8, 15))
    _crear_importacion(db, empresa, pei="31", proveedor_nombre="ALMEX JULIO", fecha_pei=date(2026, 7, 10))
    login(client, "admin@test.cl")

    for ruta in ("/importaciones/resumen", "/importaciones/detalle", "/importaciones/agencias"):
        respuesta = client.get(ruta, query_string={"mes": "2026-08"})
        assert respuesta.status_code == 200, ruta
        texto = respuesta.get_data(as_text=True)
        assert "ALMEX AGOSTO" in texto, ruta
        assert "ALMEX JULIO" not in texto, ruta


def test_filtro_din_por_mes_no_revienta(client, usuario_admin, empresa, db):
    from datetime import date

    db.session.add(DinRegistro(empresa_id=empresa.id, numero="1", oc="14000", fecha_pago=date(2026, 8, 1)))
    db.session.commit()
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/din", query_string={"mes": "2026-08"})
    assert respuesta.status_code == 200


def test_guardar_grupo_recalcula_y_persiste(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa)
    fa_l1 = importacion.linea_por_rol("factura_agencia", "fa_l1")
    login(client, "admin@test.cl")

    respuesta = client.post(
        f"/importaciones/detalle/{importacion.id}/grupo/factura_agencia/guardar",
        data={f"linea-{fa_l1.id}-debe": "100000", f"linea-{fa_l1.id}-cuenta": "EX. EN TRANSITO"},
        follow_redirects=True,
    )
    assert respuesta.status_code == 200

    _db.session.refresh(importacion)
    fa_iva = importacion.linea_por_rol("factura_agencia", "fa_iva")
    assert fa_iva.debe == 19_000


def test_pagina_de_cuadratura_contable_solo_tiene_un_boton_guardar(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="90")
    login(client, "admin@test.cl")
    respuesta = client.get(f"/importaciones/detalle/{importacion.id}")
    texto = respuesta.get_data(as_text=True)
    assert "Guardar todo" in texto
    assert "Guardar cambios" not in texto


def test_guardar_todo_actualiza_meta_de_varios_grupos_sin_pisarse(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="91")
    login(client, "admin@test.cl")

    respuesta = client.post(
        f"/importaciones/detalle/{importacion.id}/guardar",
        data={
            "meta-factura_agencia-proveedor": "PROVEEDOR FA",
            "meta-factura_agencia-cbte": "1001",
            "meta-din-proveedor": "PROVEEDOR DIN",
            "meta-din-cbte": "2002",
            "meta-din-monto_usd": "500",
            "meta-din-tipo_cambio": "900",
            "meta-cuadratura-cbte": "3003",
            "meta-cuadratura_ups_dhl-cbte": "4004",
            "meta-ajuste-cbte": "5005",
        },
        follow_redirects=True,
    )
    assert respuesta.status_code == 200

    _db.session.refresh(importacion)
    assert importacion.meta_de("factura_agencia").proveedor == "PROVEEDOR FA"
    assert importacion.meta_de("factura_agencia").cbte == "1001"
    assert importacion.meta_de("din").proveedor == "PROVEEDOR DIN"
    assert importacion.meta_de("din").cbte == "2002"
    assert importacion.meta_de("din").monto_usd == 500
    assert importacion.meta_de("cuadratura").cbte == "3003"
    assert importacion.meta_de("cuadratura_ups_dhl").cbte == "4004"
    assert importacion.meta_de("ajuste").cbte == "5005"


def test_agregar_y_eliminar_linea_libre(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa)
    login(client, "admin@test.cl")
    total_antes = len(importacion.lineas_de("costeo"))

    client.post(f"/importaciones/detalle/{importacion.id}/grupo/costeo/agregar-linea", follow_redirects=True)
    _db.session.refresh(importacion)
    assert len(importacion.lineas_de("costeo")) == total_antes + 1

    nueva = [l for l in importacion.lineas_de("costeo") if l.rol is None][0]
    client.post(f"/importaciones/detalle/linea/{nueva.id}/eliminar", follow_redirects=True)
    _db.session.expire_all()
    assert len(importacion.lineas_de("costeo")) == total_antes


def test_eliminar_importacion(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="88")
    login(client, "admin@test.cl")
    client.post(f"/importaciones/resumen/{importacion.id}/eliminar", follow_redirects=True)
    assert Importacion.query.get(importacion.id) is None


# --- Rutas: proveedores y DIN -------------------------------------------


def test_crud_proveedor_de_importacion(client, usuario_admin, empresa, db):
    login(client, "admin@test.cl")
    client.post(
        "/importaciones/proveedores/nuevo",
        data={"rut": "46208", "nombre": "NOVO DR LTD", "pais": "ASIA", "tratado_tlc": "NO"},
        follow_redirects=True,
    )
    proveedor = ProveedorImportacion.query.filter_by(empresa_id=empresa.id, nombre="NOVO DR LTD").first()
    assert proveedor is not None

    client.post(
        f"/importaciones/proveedores/{proveedor.id}/editar",
        data={"rut": "46208", "nombre": "NOVO DR LTD CHILE", "pais": "ASIA", "tratado_tlc": "SI"},
        follow_redirects=True,
    )
    _db.session.refresh(proveedor)
    assert proveedor.nombre == "NOVO DR LTD CHILE"
    assert proveedor.tratado_tlc == "SI"

    client.post(f"/importaciones/proveedores/{proveedor.id}/eliminar", follow_redirects=True)
    assert ProveedorImportacion.query.get(proveedor.id) is None


def test_formulario_de_importacion_muestra_selector_de_proveedores_con_pais_y_tratado(client, usuario_admin, empresa, db):
    db.session.add(ProveedorImportacion(empresa_id=empresa.id, nombre="ALMEX CANADA", pais="CANADA", tratado_tlc="SI"))
    db.session.commit()
    login(client, "admin@test.cl")

    respuesta = client.get("/importaciones/resumen/nueva")
    texto = respuesta.get_data(as_text=True)
    assert '<option value="ALMEX CANADA"' in texto
    assert "Crear nuevo proveedor" in texto
    assert '"ALMEX CANADA": {"pais": "CANADA", "tratado_tlc": "SI"}' in texto


def test_al_crear_importacion_con_proveedor_nuevo_se_agrega_al_catalogo(client, usuario_admin, empresa, db):
    login(client, "admin@test.cl")
    client.post(
        "/importaciones/resumen/nueva",
        data={
            "proveedor_nombre": "NUEVO PROVEEDOR SPA",
            "tipo_saldo": "a_favor",
            "monto": "0",
            "saldo_agencia": "0",
            "estado": "pendiente",
        },
        follow_redirects=True,
    )
    proveedor = ProveedorImportacion.query.filter_by(empresa_id=empresa.id, nombre="NUEVO PROVEEDOR SPA").first()
    assert proveedor is not None


def test_crud_registro_din(client, usuario_admin, empresa, db):
    login(client, "admin@test.cl")
    client.post(
        "/importaciones/din/nueva",
        data={
            "numero": "1289",
            "oc": "14156",
            "agencia": "UPS",
            "monto_doc_agencia": "386424",
            "proveedor": "MC Master",
            "estado": "pendiente",
            "advalorem": "0",
            "total_pagado": "109170",
        },
        follow_redirects=True,
    )
    registro = DinRegistro.query.filter_by(empresa_id=empresa.id, numero="1289").first()
    assert registro is not None
    assert registro.total_pagado == 109170

    client.post(f"/importaciones/din/{registro.id}/eliminar", follow_redirects=True)
    assert DinRegistro.query.get(registro.id) is None


def test_descarga_excel_de_din(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="10", monto=100_000)
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/din.xlsx")
    assert respuesta.status_code == 200
    assert "spreadsheetml" in respuesta.headers["Content-Type"]


# --- Bloqueo del estado Cerrado -----------------------------------------


def test_usuario_normal_no_puede_reabrir_una_importacion_cerrada_via_ruta_estado(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="20", estado="cerrado")
    login(client, "admin@test.cl")

    client.post(
        f"/importaciones/resumen/{importacion.id}/estado",
        data={"estado": "pendiente"},
        follow_redirects=True,
    )
    _db.session.refresh(importacion)
    assert importacion.estado == "cerrado"


def test_usuario_normal_no_puede_reabrir_una_importacion_cerrada_via_editar(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="21", estado="cerrado")
    login(client, "admin@test.cl")

    client.post(
        f"/importaciones/resumen/{importacion.id}/editar",
        data={"estado": "pendiente", "tipo_saldo": "a_favor", "monto": "0", "saldo_agencia": "0"},
        follow_redirects=True,
    )
    _db.session.refresh(importacion)
    assert importacion.estado == "cerrado"


def test_superadmin_si_puede_reabrir_una_importacion_cerrada(client, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="22", estado="cerrado")
    superadmin = _crear_superadmin(db, empresa)
    login(client, superadmin.email)

    client.post(
        f"/importaciones/resumen/{importacion.id}/estado",
        data={"estado": "pendiente"},
        follow_redirects=True,
    )
    _db.session.refresh(importacion)
    assert importacion.estado == "pendiente"


def test_resumen_muestra_candado_y_no_select_editable(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="23", estado="cerrado")
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/resumen")
    texto = respuesta.get_data(as_text=True)
    assert "🔒" in texto
    assert "select-estado" not in texto


def test_resumen_muestra_boton_reabrir_solo_a_superadmin(client, empresa, db):
    _crear_importacion(db, empresa, pei="24", estado="cerrado")
    superadmin = _crear_superadmin(db, empresa)
    login(client, superadmin.email)
    respuesta = client.get("/importaciones/resumen")
    assert "Reabrir" in respuesta.get_data(as_text=True)


def test_resumen_muestra_las_notas(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="25", notas="Falta factura de agencia")
    login(client, "admin@test.cl")
    respuesta = client.get("/importaciones/resumen")
    assert "Falta factura de agencia" in respuesta.get_data(as_text=True)


def test_secciones_de_cuadratura_contable_aparecen_plegadas_por_defecto(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="25")
    login(client, "admin@test.cl")
    respuesta = client.get(f"/importaciones/detalle/{importacion.id}")
    texto = respuesta.get_data(as_text=True)
    assert 'aria-expanded="false"' in texto
    assert 'class="collapse show"' not in texto
    assert 'aria-expanded="true"' not in texto


def test_agencias_usa_una_sola_tabla_para_que_las_columnas_queden_alineadas(
    client, usuario_admin, empresa, db
):
    """Con una tabla por agencia, cada una calculaba sus anchos por su cuenta y
    las columnas quedaban corridas de un grupo a otro. Una sola tabla con filas
    de encabezado por agencia es lo que garantiza que caigan en la misma vertical.
    """
    import re
    from datetime import date
    from tests.conftest import login

    # Dos agencias con nombres y proveedores de largo muy distinto: es el caso
    # que antes descuadraba los anchos entre grupos.
    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia="UNITED PARCEL SERVICE DE CHILE LIMITADA",
                    fecha_pei=date(2026, 7, 6), pei=62, oc="14423",
                    proveedor_nombre="ONLINE COMPONENTS"),
        Importacion(empresa_id=empresa.id, agencia="DHL",
                    fecha_pei=date(2026, 7, 8), pei=56, oc="14443",
                    proveedor_nombre="MCMASTER CAR"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get("/importaciones/agencias").get_data(as_text=True)

    assert texto.count("<table") == 1, "cada agencia volvió a tener su propia tabla"
    assert texto.count("fila-agencia") >= 2      # una fila de encabezado por agencia
    assert "UNITED PARCEL SERVICE DE CHILE LIMITADA" in texto
    assert "DHL" in texto
    assert "MCMASTER CAR" in texto

    # Los títulos se escriben una sola vez, no uno por grupo.
    assert len(re.findall(r"<th[^>]*>\s*Monto guía", texto)) == 1

def test_el_resumen_no_deja_que_las_filas_crezcan_a_dos_lineas(client, usuario_admin, empresa, db):
    """Fecha, proveedor y agencia van en una sola línea.

    Con nombres largos, esas tres celdas envolvían y cada fila terminaba
    midiendo distinto (medido en el navegador: 60, 63, 82 y 125 px en la misma
    pantalla). Lo que no cabe ahora se corta y se lee completo con el mouse
    encima, así que todas las filas miden lo mismo.
    """
    from datetime import date
    from tests.conftest import login

    db.session.add(Importacion(
        empresa_id=empresa.id, fecha_pei=date(2026, 6, 15), pei=50, imp="1288",
        proveedor_nombre="DONGGUAN FANGKUN MACHINERY EQUIPMENT COMPANY",
        oc="14152", monto=4349898, agencia="UNITED PARCEL SERVICE DE CHILE LIMITADA",
        estado="pendiente"))
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get("/importaciones/resumen").get_data(as_text=True)

    assert "tabla-resumen-imp" in texto
    assert "col-fecha" in texto
    assert texto.count("col-texto-largo") == 2  # proveedor y agencia

    # El nombre completo se conserva en el title, aunque en pantalla se corte.
    assert 'title="DONGGUAN FANGKUN MACHINERY EQUIPMENT COMPANY"' in texto
    assert 'title="UNITED PARCEL SERVICE DE CHILE LIMITADA"' in texto

    # Notas es la columna opcional más ancha: sólo aparece cuando de verdad cabe.
    assert "d-none d-xxl-table-cell" in texto


def test_agencias_dice_si_el_saldo_es_a_favor_o_en_contra(client, usuario_admin, empresa, db):
    """El signo solo no lo dice: hay que leerlo escrito."""
    from datetime import date

    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 8),
                    pei=56, saldo_agencia=120000, tipo_saldo="a_favor"),
        Importacion(empresa_id=empresa.id, agencia="FEDEX", fecha_pei=date(2026, 7, 9),
                    pei=57, saldo_agencia=80000, tipo_saldo="en_contra"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get("/importaciones/agencias").get_data(as_text=True)

    assert "A favor / En contra" in texto
    assert "A favor" in texto
    assert "En contra" in texto


def test_la_etiqueta_del_saldo_sigue_al_signo_del_total(db, empresa):
    """El total de la agencia es la suma con signo, no el tipo de cada movimiento."""
    from app.models.importacion import etiqueta_de_saldo

    assert etiqueta_de_saldo(150000) == "A favor"
    assert etiqueta_de_saldo(-150000) == "En contra"
    assert etiqueta_de_saldo(0) == "Sin saldo"

    a_favor = Importacion(empresa_id=empresa.id, agencia="DHL",
                          saldo_agencia=90000, tipo_saldo="a_favor")
    en_contra = Importacion(empresa_id=empresa.id, agencia="DHL",
                            saldo_agencia=90000, tipo_saldo="en_contra")
    assert a_favor.etiqueta_saldo == "A favor"
    assert en_contra.etiqueta_saldo == "En contra"
    assert etiqueta_de_saldo(a_favor.saldo_signado + en_contra.saldo_signado) == "Sin saldo"


def test_la_misma_agencia_escrita_distinto_va_en_un_solo_bloque(client, usuario_admin, empresa, db):
    """El caso real: dos bloques "UNITED PARCEL SERVICE DE CHILE LIMITADA".

    Se veían idénticos en pantalla y cada uno mostraba un saldo parcial, así que
    ninguno de los dos era el saldo verdadero de la agencia.
    """
    from datetime import date

    nombre = "UNITED PARCEL SERVICE DE CHILE LIMITADA"
    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia=nombre, fecha_pei=date(2026, 7, 6),
                    pei=52, saldo_agencia=1240664, tipo_saldo="en_contra"),
        Importacion(empresa_id=empresa.id, agencia=nombre + " ", fecha_pei=date(2026, 7, 8),
                    pei=56, saldo_agencia=1089320, tipo_saldo="en_contra"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get("/importaciones/agencias").get_data(as_text=True)

    # Sólo dentro de la tabla: en el desplegable el nombre sale igual, y ahí
    # aparece dos veces por opción (en el value y en el texto).
    cuerpo = texto[texto.index("<tbody>"):texto.index("</tbody>")]
    assert cuerpo.count(nombre) == 1, "la agencia sigue apareciendo en dos bloques"
    # Y el saldo del bloque es la suma de los dos movimientos, no uno de ellos
    assert "$-2.329.984" in cuerpo


def test_el_desplegable_no_ofrece_la_misma_agencia_dos_veces(client, usuario_admin, empresa, db):
    from datetime import date

    nombre = "DHL EXPRESS"
    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia=nombre, fecha_pei=date(2026, 7, 6), pei=1),
        Importacion(empresa_id=empresa.id, agencia="dhl  express", fecha_pei=date(2026, 7, 7), pei=2),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get("/importaciones/agencias").get_data(as_text=True)

    opciones = texto[texto.index('name="agencia"'):]
    opciones = opciones[:opciones.index("</select>")]
    assert opciones.count("<option") == 2, "una opción por agencia real, más 'Todas'"


def test_filtrar_por_agencia_trae_las_dos_formas_de_escribirla(client, usuario_admin, empresa, db):
    """Si el filtro compara el texto exacto, deja fuera justo lo que debe juntar."""
    from datetime import date

    nombre = "AGENCIA MARITIMA DEL SUR"
    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia=nombre, fecha_pei=date(2026, 7, 6),
                    pei=71, proveedor_nombre="PROVEEDOR UNO"),
        Importacion(empresa_id=empresa.id, agencia=nombre.lower() + " ", fecha_pei=date(2026, 7, 7),
                    pei=72, proveedor_nombre="PROVEEDOR DOS"),
        Importacion(empresa_id=empresa.id, agencia="OTRA AGENCIA", fecha_pei=date(2026, 7, 8),
                    pei=73, proveedor_nombre="PROVEEDOR TRES"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    texto = client.get(f"/importaciones/agencias?agencia={nombre}").get_data(as_text=True)

    assert "PROVEEDOR UNO" in texto
    assert "PROVEEDOR DOS" in texto
    assert "PROVEEDOR TRES" not in texto


def test_agencias_dice_si_cada_importacion_esta_cerrada(client, usuario_admin, empresa, db):
    from datetime import date

    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 6),
                    pei=81, proveedor_nombre="CERRADA SA", estado="cerrado"),
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 7),
                    pei=82, proveedor_nombre="EN CURSO SA", estado="costeando"),
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 8),
                    pei=83, proveedor_nombre="SIN EMPEZAR SA", estado="pendiente"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    cuerpo = client.get("/importaciones/agencias").get_data(as_text=True)
    cuerpo = cuerpo[cuerpo.index("<tbody>"):cuerpo.index("</tbody>")]

    assert "Estado" in client.get("/importaciones/agencias").get_data(as_text=True)
    for etiqueta in ("Cerrado", "Costeando", "Pendiente"):
        assert etiqueta in cuerpo, f"falta el estado {etiqueta}"
    # Con su color: verde lo cerrado, rojo lo que no ha partido
    assert "bg-success" in cuerpo and "bg-danger" in cuerpo


def test_la_agencia_avisa_cuantas_le_quedan_sin_cerrar(client, usuario_admin, empresa, db):
    """Un saldo con importaciones abiertas todavía se puede mover."""
    from datetime import date

    db.session.add_all([
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 6),
                    pei=91, estado="cerrado"),
        Importacion(empresa_id=empresa.id, agencia="DHL", fecha_pei=date(2026, 7, 7),
                    pei=92, estado="pendiente"),
        Importacion(empresa_id=empresa.id, agencia="FEDEX", fecha_pei=date(2026, 7, 8),
                    pei=93, estado="cerrado"),
    ])
    db.session.commit()

    login(client, "admin@test.cl")
    cuerpo = client.get("/importaciones/agencias").get_data(as_text=True)
    cuerpo = cuerpo[cuerpo.index("<tbody>"):cuerpo.index("</tbody>")]

    assert "1 sin cerrar" in cuerpo      # DHL
    assert "Todas cerradas" in cuerpo    # FEDEX


def test_el_color_del_estado_es_el_mismo_en_resumen_y_en_agencias(client, usuario_admin, empresa, db):
    """Vivía escrito a mano en cada plantilla y podían separarse."""
    from app.models.importacion import COLOR_ESTADO_IMPORTACION

    assert COLOR_ESTADO_IMPORTACION["cerrado"] == "bg-success"
    assert COLOR_ESTADO_IMPORTACION["costeando"].startswith("bg-warning")
    assert COLOR_ESTADO_IMPORTACION["pendiente"] == "bg-danger"

    from datetime import date
    db.session.add(Importacion(empresa_id=empresa.id, agencia="DHL",
                               fecha_pei=date(2026, 7, 6), pei=95, estado="costeando"))
    db.session.commit()

    login(client, "admin@test.cl")
    for ruta in ("/importaciones/resumen", "/importaciones/agencias"):
        texto = client.get(ruta).get_data(as_text=True)
        assert COLOR_ESTADO_IMPORTACION["costeando"] in texto, f"{ruta} no usa el color común"


# --- Que no se dupliquen -----------------------------------------------------
#
# En el resumen aparecían dos filas idénticas: PEI 76, IMP 1320, FISHER SPACE
# PEN CO, OC 14753, $717.000, las dos del 29-10. No son dos importaciones: es
# la misma cargada dos veces, y pasa sin querer con dos clics seguidos en
# Guardar o volviendo a crearla porque no se vio que ya estaba.


def _datos(**extra):
    datos = {"pei": "76", "imp": "1320", "proveedor_nombre": "FISHER SPACE PEN CO",
             "oc": "14753", "monto": "717000", "tipo_saldo": "a_favor",
             "saldo_agencia": "0", "estado": "pendiente"}
    datos.update(extra)
    return datos


def test_no_se_crea_una_segunda_importacion_con_el_mismo_pei(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="76", proveedor_nombre="FISHER SPACE PEN CO")
    login(client, "admin@test.cl")

    respuesta = client.post("/importaciones/resumen/nueva", data=_datos(), follow_redirects=True)

    assert Importacion.query.filter_by(empresa_id=empresa.id, pei="76").count() == 1
    cuerpo = respuesta.get_data(as_text=True)
    assert "Ya existe una importación con el PEI 76" in cuerpo
    # Y dice de cuál se trata, que es lo que permite ir a verla.
    assert "FISHER SPACE PEN CO" in cuerpo


def test_el_pei_se_compara_sin_espacios_ni_mayusculas(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="A-76")
    login(client, "admin@test.cl")

    client.post("/importaciones/resumen/nueva", data=_datos(pei=" a-76 "), follow_redirects=True)

    assert Importacion.query.filter_by(empresa_id=empresa.id).count() == 1


def test_sin_pei_se_pueden_crear_varias(client, usuario_admin, empresa, db):
    """La cuadratura generada desde un costeo nace sin PEI: se pide después.

    Si la falta de PEI contara como repetida, no se podría generar la segunda
    del día.
    """
    login(client, "admin@test.cl")

    for _ in range(2):
        client.post("/importaciones/resumen/nueva", data=_datos(pei=""), follow_redirects=True)

    assert Importacion.query.filter_by(empresa_id=empresa.id).count() == 2


def test_un_pei_guardado_vacio_no_bloquea_a_los_que_no_tienen(client, usuario_admin, empresa, db):
    """Sin PEI no hay con qué comparar, y hay filas con el PEI en blanco.

    Guardadas como NULL, SQL ya no las hace coincidir con "" por su cuenta;
    guardadas como cadena vacía —que es como quedan las que vienen de una
    planilla— sí coincidirían, y una importación nueva sin PEI aparecería como
    repetida de otra que tampoco lo tiene.
    """
    _crear_importacion(db, empresa, pei="", proveedor_nombre="SIN PEI")
    login(client, "admin@test.cl")

    client.post("/importaciones/resumen/nueva", data=_datos(pei=""), follow_redirects=True)

    assert Importacion.query.filter_by(empresa_id=empresa.id).count() == 2


def test_el_pei_repetido_de_otra_empresa_no_estorba(client, usuario_admin, empresa, db):
    from app.models.empresa import Empresa

    otra = Empresa(rut="77.000.000-0", razon_social="Otra SPA")
    db.session.add(otra)
    db.session.commit()
    _crear_importacion(db, empresa=otra, pei="76")
    login(client, "admin@test.cl")

    client.post("/importaciones/resumen/nueva", data=_datos(), follow_redirects=True)

    assert Importacion.query.filter_by(empresa_id=empresa.id, pei="76").count() == 1


def test_editando_tampoco_se_puede_dejar_el_pei_de_otra(client, usuario_admin, empresa, db):
    _crear_importacion(db, empresa, pei="76")
    otra = _crear_importacion(db, empresa, pei="77")
    login(client, "admin@test.cl")

    respuesta = client.post(f"/importaciones/resumen/{otra.id}/editar",
                            data=_datos(pei="76"), follow_redirects=True)

    db.session.refresh(otra)
    assert otra.pei == "77"
    assert "Ya existe una importación con el PEI 76" in respuesta.get_data(as_text=True)


def test_guardar_una_importacion_sin_cambiarle_el_pei_sigue_funcionando(client, usuario_admin, empresa, db):
    """No se puede chocar consigo misma: sería imposible editar nada."""
    importacion = _crear_importacion(db, empresa, pei="76")
    login(client, "admin@test.cl")

    client.post(f"/importaciones/resumen/{importacion.id}/editar",
                data=_datos(proveedor_nombre="FISHER SPACE PEN CO LTDA"), follow_redirects=True)

    db.session.refresh(importacion)
    assert importacion.proveedor_nombre == "FISHER SPACE PEN CO LTDA"


def test_el_formulario_no_deja_enviar_dos_veces(client, usuario_admin, empresa, db):
    """La causa más probable del duplicado: dos clics seguidos en Guardar."""
    login(client, "admin@test.cl")

    cuerpo = client.get("/importaciones/resumen/nueva").get_data(as_text=True)

    assert "data-boton-ocupado" in cuerpo


# --- Eliminar una importación ------------------------------------------------
#
# La ruta existía desde siempre, pero ninguna pantalla la ofrecía: una
# importación cargada dos veces no había forma de sacarla. Y borrarla con un
# costeo vinculado habría dado un error de clave foránea en PostgreSQL, que en
# las pruebas no se ve porque SQLite no las exige.


def test_la_pantalla_de_editar_ofrece_eliminarla(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="76")
    login(client, "admin@test.cl")

    cuerpo = client.get(f"/importaciones/resumen/{importacion.id}/editar").get_data(as_text=True)

    assert f"/importaciones/resumen/{importacion.id}/eliminar" in cuerpo
    assert "Eliminar esta importación" in cuerpo


def test_al_crear_todavia_no_hay_nada_que_eliminar(client, usuario_admin, empresa, db):
    login(client, "admin@test.cl")

    cuerpo = client.get("/importaciones/resumen/nueva").get_data(as_text=True)

    assert "Eliminar esta importación" not in cuerpo


def test_una_cerrada_no_se_elimina_desde_la_pantalla(client, usuario_admin, empresa, db):
    """Lo mismo que con el estado: cerrada es cerrada mientras no la reabran."""
    importacion = _crear_importacion(db, empresa, pei="76", estado="cerrado")
    login(client, "admin@test.cl")

    cuerpo = client.get(f"/importaciones/resumen/{importacion.id}/editar").get_data(as_text=True)

    assert "Eliminar esta importación" not in cuerpo


def test_eliminarla_suelta_el_costeo_que_la_tenia_vinculada(client, usuario_admin, empresa, db):
    """Sin soltarlo, PostgreSQL rechaza el borrado entero por la clave foránea.

    Y el costeo no se arrastra: es el trabajo de costear la importación y no se
    pierde porque la cuadratura se haya borrado. Suelto, además, vuelve a poder
    generar una.
    """
    from app.models.costeo_importacion import CosteoImportacion

    importacion = _crear_importacion(db, empresa, pei="76")
    costeo = CosteoImportacion(empresa_id=empresa.id, n_importacion="1320",
                               importacion_id=importacion.id)
    db.session.add(costeo)
    db.session.commit()
    costeo_id = costeo.id
    login(client, "admin@test.cl")

    respuesta = client.post(f"/importaciones/resumen/{importacion.id}/eliminar",
                            follow_redirects=True)

    assert Importacion.query.get(importacion.id) is None
    sobreviviente = CosteoImportacion.query.get(costeo_id)
    assert sobreviviente is not None
    assert sobreviviente.importacion_id is None
    assert "quedó suelto" in respuesta.get_data(as_text=True)


def test_eliminar_una_sin_costeo_no_menciona_ninguno(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa, pei="76")
    login(client, "admin@test.cl")

    respuesta = client.post(f"/importaciones/resumen/{importacion.id}/eliminar",
                            follow_redirects=True)

    cuerpo = respuesta.get_data(as_text=True)
    assert "Importación eliminada." in cuerpo
    assert "suelto" not in cuerpo


def test_eliminar_la_duplicada_deja_la_otra(client, usuario_admin, empresa, db):
    """El caso real: dos PEI 76 y hay que quedarse con una."""
    primera = _crear_importacion(db, empresa, pei="76", proveedor_nombre="FISHER SPACE PEN CO")
    duplicada = _crear_importacion(db, empresa, pei="76", proveedor_nombre="FISHER SPACE PEN CO")
    login(client, "admin@test.cl")

    client.post(f"/importaciones/resumen/{duplicada.id}/eliminar", follow_redirects=True)

    quedan = Importacion.query.filter_by(empresa_id=empresa.id, pei="76").all()
    assert [i.id for i in quedan] == [primera.id]


# --- Facturas de agencia con cargos exentos ----------------------------------
#
# El IVA CF se calculaba como el 19% de las tres primeras líneas, sin
# excepción, y la línea no se puede editar porque es un campo calculado. Con
# una factura que trae cargos exentos —o que es exenta entera— eso dejaba un
# IVA que la factura no tiene y no había forma de corregirlo desde la pantalla.


def test_una_linea_exenta_no_paga_iva(db, empresa):
    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    linea_exenta = importacion.linea_por_rol("factura_agencia", "fa_l2")
    linea_exenta.debe = 50_000
    linea_exenta.exenta = True

    calculo.recalcular(importacion)

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 19_000
    # Al proveedor se le debe todo igual: lo afecto, lo exento y el IVA.
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 169_000


def test_una_factura_entera_exenta_no_lleva_iva(db, empresa):
    importacion = _crear_importacion(db, empresa)
    for rol in ("fa_l1", "fa_l2"):
        linea = importacion.linea_por_rol("factura_agencia", rol)
        linea.debe = 100_000
        linea.exenta = True

    calculo.recalcular(importacion)

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 0
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 200_000


def test_sin_marcar_nada_el_calculo_es_el_de_siempre(db, empresa):
    """Las importaciones ya cargadas no pueden cambiar de monto."""
    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    importacion.linea_por_rol("factura_agencia", "fa_l2").debe = 50_000

    calculo.recalcular(importacion)

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 28_500
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 178_500


def test_solo_las_tres_lineas_de_monto_pueden_ser_exentas(db, empresa):
    """El IVA y el proveedor nacional salen de ellas: marcarlos no querría decir nada."""
    assert calculo.puede_ser_exenta("factura_agencia", "fa_l1")
    assert calculo.puede_ser_exenta("factura_agencia", "fa_l3")
    assert not calculo.puede_ser_exenta("factura_agencia", "fa_iva")
    assert not calculo.puede_ser_exenta("factura_agencia", "fa_provnac")
    assert not calculo.puede_ser_exenta("din", "din_monto")


def test_la_pantalla_ofrece_marcar_la_linea_como_exenta(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa)
    linea = importacion.linea_por_rol("factura_agencia", "fa_l1")
    login(client, "admin@test.cl")

    cuerpo = client.get(f"/importaciones/detalle/{importacion.id}").get_data(as_text=True)

    assert f"linea-{linea.id}-exenta" in cuerpo
    # Pero no en la línea del IVA, que se calcula a partir de las otras.
    iva = importacion.linea_por_rol("factura_agencia", "fa_iva")
    assert f"linea-{iva.id}-exenta" not in cuerpo


def test_marcar_la_casilla_la_guarda_y_recalcula(client, usuario_admin, empresa, db):
    importacion = _crear_importacion(db, empresa)
    l1 = importacion.linea_por_rol("factura_agencia", "fa_l1")
    l2 = importacion.linea_por_rol("factura_agencia", "fa_l2")
    login(client, "admin@test.cl")

    client.post(
        f"/importaciones/detalle/{importacion.id}/guardar",
        data={f"linea-{l1.id}-debe": "100000", f"linea-{l1.id}-haber": "0",
              f"linea-{l1.id}-cuenta": "EX. EN TRANSITO",
              f"linea-{l2.id}-debe": "50000", f"linea-{l2.id}-haber": "0",
              f"linea-{l2.id}-cuenta": "EX. EN TRANSITO",
              f"linea-{l2.id}-exenta": "1"},
        follow_redirects=True,
    )

    db.session.refresh(l1); db.session.refresh(l2)
    assert l1.exenta is False
    assert l2.exenta is True
    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 19_000


def test_desmarcarla_vuelve_a_cobrar_el_iva(client, usuario_admin, empresa, db):
    """Las casillas sin marcar no se envían: hay que leerlas por presencia."""
    importacion = _crear_importacion(db, empresa)
    l1 = importacion.linea_por_rol("factura_agencia", "fa_l1")
    l1.debe = 100_000
    l1.exenta = True
    calculo.recalcular(importacion)
    db.session.commit()
    login(client, "admin@test.cl")

    client.post(
        f"/importaciones/detalle/{importacion.id}/guardar",
        data={f"linea-{l1.id}-debe": "100000", f"linea-{l1.id}-haber": "0",
              f"linea-{l1.id}-cuenta": "EX. EN TRANSITO"},
        follow_redirects=True,
    )

    db.session.refresh(l1)
    assert l1.exenta is False
    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 19_000


def test_guardar_solo_el_grupo_del_din_no_desmarca_las_exentas(client, usuario_admin, empresa, db):
    """Cada grupo tiene su propio botón de guardar, que toca sólo sus líneas.

    Con "Guardar todo" es distinto: ahí viajan las casillas de todos los
    grupos, y una que no llega es una que se desmarcó.
    """
    importacion = _crear_importacion(db, empresa)
    l1 = importacion.linea_por_rol("factura_agencia", "fa_l1")
    l1.debe = 100_000
    l1.exenta = True
    db.session.commit()
    din = importacion.linea_por_rol("din", "din_monto")
    login(client, "admin@test.cl")

    client.post(f"/importaciones/detalle/{importacion.id}/grupo/din/guardar",
                data={f"linea-{din.id}-cuenta": "DIN"}, follow_redirects=True)

    db.session.refresh(l1)
    assert l1.exenta is True


def test_la_marca_no_se_guarda_en_una_linea_que_no_puede_ser_exenta(client, usuario_admin, empresa, db):
    """La pantalla no ofrece la casilla ahí, pero el formulario se puede armar a mano.

    Marcar el IVA como exento no cambia ningún monto —el cálculo sólo mira las
    tres primeras líneas—, pero quedaría guardado un dato que no quiere decir
    nada y que al leer el asiento confunde.
    """
    importacion = _crear_importacion(db, empresa)
    iva = importacion.linea_por_rol("factura_agencia", "fa_iva")
    login(client, "admin@test.cl")

    client.post(f"/importaciones/detalle/{importacion.id}/grupo/factura_agencia/guardar",
                data={f"linea-{iva.id}-exenta": "1"}, follow_redirects=True)

    db.session.refresh(iva)
    assert iva.exenta is False


def test_una_linea_agregada_a_mano_tambien_paga_iva_y_se_le_debe(db, empresa):
    """Antes el cálculo miraba sólo fa_l1, fa_l2 y fa_l3.

    Una cuarta línea agregada con "+ Agregar línea" no pagaba IVA ni se le
    debía al proveedor nacional, y el asiento quedaba descuadrado sin que nadie
    dijera por qué.
    """
    from app.models.importacion import ImportacionAsientoLinea

    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    extra = ImportacionAsientoLinea(importacion=importacion, tipo="factura_agencia",
                                    orden=9, cuenta="EX. EN TRANSITO", debe=50_000)
    db.session.add(extra)
    db.session.flush()

    calculo.recalcular(importacion)

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 28_500
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 178_500


def test_una_linea_agregada_a_mano_tambien_puede_ser_exenta(db, empresa):
    from app.models.importacion import ImportacionAsientoLinea

    importacion = _crear_importacion(db, empresa)
    importacion.linea_por_rol("factura_agencia", "fa_l1").debe = 100_000
    extra = ImportacionAsientoLinea(importacion=importacion, tipo="factura_agencia",
                                    orden=9, cuenta="EX. EN TRANSITO", debe=50_000,
                                    exenta=True)
    db.session.add(extra)
    db.session.flush()

    calculo.recalcular(importacion)

    assert importacion.linea_por_rol("factura_agencia", "fa_iva").debe == 19_000
    assert importacion.linea_por_rol("factura_agencia", "fa_provnac").haber == 169_000
    # Y la pantalla le ofrece el botón, aunque no tenga rol.
    assert calculo.puede_ser_exenta("factura_agencia", None)


def test_el_boton_de_exenta_se_ve_como_boton(client, usuario_admin, empresa, db):
    """Lo que pidió la usuaria: un botón al lado de la línea, no una casilla."""
    importacion = _crear_importacion(db, empresa)
    linea = importacion.linea_por_rol("factura_agencia", "fa_l1")
    login(client, "admin@test.cl")

    cuerpo = client.get(f"/importaciones/detalle/{importacion.id}").get_data(as_text=True)

    bloque = cuerpo[cuerpo.find(f"linea-{linea.id}-exenta") - 200:]
    bloque = bloque[:600]
    assert "btn-check" in bloque
    assert "Exenta" in bloque
