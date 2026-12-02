import re
from datetime import date, datetime, timezone

from flask import abort, flash, redirect, render_template, request, url_for
from flask_login import current_user

from app.utils.formatting import format_clp

from app.contabilidad import bp
from app.contabilidad.forms import (
    AccionForm,
    ConciliacionSiiForm,
    ImportarMayorForm,
    ImportarProvisionesForm,
    NuevaProvisionForm,
    PeriodoDifTcForm,
)
from app.extensions import db
from app.models.contabilidad import (
    ConciliacionSii,
    ConciliacionSiiDocumento,
    ConciliacionSiiLibro,
    F29Cuenta,
    F29Declarado,
    F29Documento,
    F29DeclaradoCodigo,
    F29Movimiento,
    LineaDifTc,
    PeriodoDifTc,
    ProvisionIngreso,
    ReversaProvision,
    TipoCambioDifTc,
)
from app.utils.conciliacion_sii import COLUMNAS_MONTO as COLUMNAS_MONTO_CONCILIACION
from app.utils.conciliacion_sii import ESTADO_ETIQUETAS as ESTADO_ETIQUETAS_CONCILIACION
from app.utils.conciliacion_sii import ESTADOS as ESTADOS_CONCILIACION
from app.utils.conciliacion_sii import TIPOS_DOCUMENTO as TIPOS_DOCUMENTO_SII
from app.utils.conciliacion_sii import MAYOR_ETIQUETAS
from app.utils.conciliacion_sii import (
    ArchivoInvalido,
    comparar_con_mayor,
    cruzar,
    juntar_mayores,
    leer_cuentas_contables,
    leer_cuentas_mayor,
    leer_libro_defontana,
    leer_rcv_sii,
    separar_por_sistema,
)
from app.utils.decorators import require_permission
from app.utils.f29 import CONCEPTOS as CONCEPTOS_F29
from app.utils.f29 import CODIGOS_INFORMATIVOS, GLOSAS as GLOSAS_F29
from app.utils.f29 import ESTADOS_COMPARACION as ESTADOS_COMPARACION_F29
from app.utils.f29 import comparar_con_declarado, concepto_de_cuenta, propuesta_f29
from app.utils.f29_pdf import leer_f29_pdf
from app.utils.dif_tipo_cambio import recalcular_periodo, totales_periodo
from app.utils.dif_tipo_cambio_excel import PlanillaInvalida as PlanillaInvalidaMayor
from app.utils.dif_tipo_cambio_excel import leer_mayor
from app.utils.exportar import (
    CLP,
    FECHA,
    PORCENTAJE,
    col,
    responder_excel,
    responder_excel_hojas,
    responder_plantilla_excel,
)
from app.utils.provision_ingresos_excel import HOJA as HOJA_PROVISIONES
from app.utils.provision_ingresos_excel import (
    MESES_NOMBRES,
    PlanillaInvalida,
    leer_provisiones,
    mes_legible,
    nombre_mes,
    numero_de_mes,
)


def _empresa_id():
    return current_user.empresa_id


def _parse_entero(valor):
    """Acepta lo que se ve en pantalla ('$1.234') y también un número pelado."""
    if valor is None:
        return None
    texto = str(valor).replace("$", "").replace(".", "").replace(" ", "").strip()
    if not texto:
        return None
    try:
        return int(round(float(texto.replace(",", "."))))
    except ValueError:
        return None


def _parse_decimal(valor):
    """Número con coma o punto decimal, como se escribe en pantalla. Vacío = None."""
    if valor is None:
        return None
    texto = str(valor).replace("$", "").replace(" ", "").strip()
    if not texto:
        return None
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        return float(texto)
    except ValueError:
        return None


def _saldo_de(linea):
    """Lo que queda por reversar: la provisión menos TODAS las reversas.

    Sigue guardándose en su columna, y no se calcula al vuelo, porque la
    pantalla filtra por él en la base —pendientes contra cerradas— y eso no
    se puede hacer sobre algo que sólo existe en memoria.
    """
    return (linea.monto_provision or 0) - linea.reversado


def _linea_cerrada(linea):
    """Saldo en $0 = provisión reversada por completo. Queda bloqueada.

    Un superadmin sí puede modificarla, para poder corregir un monto mal escrito.
    """
    return (linea.saldo or 0) == 0 and not current_user.es_superadmin


def _query_base():
    return ProvisionIngreso.query.filter_by(empresa_id=_empresa_id())


def estado_filtrado(args) -> str:
    """Qué estado se está mostrando; al entrar sin elegir nada, las pendientes.

    Lo cerrado ya no requiere trabajo, así que abrir la pantalla con todo el
    histórico cargado es lento y además entierra lo que falta por reversar.
    Para ver el resto está la opción "Todas", que viaja como estado=todas: si
    fuera un valor vacío no habría forma de distinguir "quiero verlas todas"
    de "recién llego a la pantalla".
    """
    estado = (args.get("estado") or "").strip()
    if estado:
        return estado
    # Buscar por mes de reversa es ir a ver algo ya reversado, y lo reversado
    # por completo está cerrado: con el filtro de siempre la pantalla saldría
    # vacía y parecería que ese mes no tiene nada.
    if (args.get("mes_reversa") or "").strip():
        return "todas"
    return "pendiente"


def _aplicar_filtros(query, args):
    texto = (args.get("texto") or "").strip()
    mes = (args.get("mes") or "").strip()
    anio = (args.get("anio") or "").strip()
    estado = estado_filtrado(args)
    if texto:
        comodin = f"%{texto}%"
        query = query.filter(
            db.or_(
                ProvisionIngreso.cliente.ilike(comodin),
                ProvisionIngreso.ot.ilike(comodin),
                ProvisionIngreso.cbte_prov.ilike(comodin),
                ProvisionIngreso.rut.ilike(comodin),
                ProvisionIngreso.centro_costos.ilike(comodin),
            )
        )
    # extract() en vez de strftime(): strftime solo existe en SQLite y en
    # PostgreSQL (producción) tira un error 500.
    if mes:
        try:
            query = query.filter(db.extract("month", ProvisionIngreso.mes_ano) == int(mes))
        except ValueError:
            pass
    if anio:
        try:
            query = query.filter(db.extract("year", ProvisionIngreso.mes_ano) == int(anio))
        except ValueError:
            pass
    # Una línea con saldo $0 ya está reversada por completo: se considera cerrada.
    if estado == "pendiente":
        query = query.filter(ProvisionIngreso.saldo > 0)
    elif estado == "cerrado":
        query = query.filter(ProvisionIngreso.saldo <= 0)
    return query


def _anios_disponibles():
    """Los años que existen, preguntándoselo a la base.

    Antes se traían todas las líneas a memoria sólo para sacar esta lista; con
    muchos movimientos eso es cargar miles de filas para llenar un desplegable.
    """
    filas = db.session.query(db.extract("year", ProvisionIngreso.mes_ano)).filter_by(
        empresa_id=_empresa_id()
    ).distinct()
    return sorted({int(f[0]) for f in filas if f[0] is not None}, reverse=True)


def _meses_disponibles():
    """Los meses que realmente aparecen, con su nombre, ordenados de enero a diciembre."""
    filas = db.session.query(db.extract("month", ProvisionIngreso.mes_ano)).filter_by(
        empresa_id=_empresa_id()
    ).distinct()
    numeros = sorted({int(f[0]) for f in filas if f[0] is not None})
    return [(str(n), MESES_NOMBRES[n - 1]) for n in numeros]


def _meses_de_reversa_disponibles():
    """Los meses en que se reversó algo, para el desplegable del filtro.

    El mes de reversa no es el de la provisión: una provisión de marzo se
    reversa en mayo, o en mayo y junio. Por eso tiene su propio filtro, y acá
    va el mes con su año junto —"may-26"—, que es como se habla de él.
    """
    filas = (
        db.session.query(ReversaProvision.mes)
        .join(ProvisionIngreso, ReversaProvision.provision_id == ProvisionIngreso.id)
        .filter(ProvisionIngreso.empresa_id == _empresa_id())
        .distinct()
    )
    claves = {mes_normalizado(f[0]) for f in filas if f[0]}
    # Primero los meses de verdad, del más reciente al más viejo, que es el
    # orden en que se trabaja. Lo que venía escrito a mano y no se entiende
    # como mes va al final, tal cual, en vez de desaparecer del filtro.
    normales = sorted((c for c in claves if c.isdigit() and len(c) == 6), reverse=True)
    raros = sorted(c for c in claves if not (c.isdigit() and len(c) == 6))
    return [(c, mes_reversa_legible(c)) for c in normales] + [(c, c) for c in raros]


def _filtrar_por_mes_reversa(lineas, args):
    """Deja las líneas que tienen alguna reversa en el mes pedido.

    Va en Python y no en la consulta porque el mes está guardado como texto y
    escrito de varias formas: lo cargado antes de este cambio trae "05.2026" y
    lo nuevo "202605". Comparar el texto en SQL dejaría fuera justamente las
    líneas viejas, que son las que ella va a buscar.
    """
    pedido = (args.get("mes_reversa") or "").strip()
    if not pedido:
        return lineas
    return [
        l for l in lineas
        if any(mes_normalizado(r.mes) == pedido for r in l.reversas)
    ]


@bp.route("/")
@require_permission("contabilidad", "ver")
def index():
    return redirect(url_for("contabilidad.provision_ingresos"))


@bp.route("/provision-ingresos")
@require_permission("contabilidad", "ver")
def provision_ingresos():
    lineas = _filtrar_por_mes_reversa(
        _aplicar_filtros(_query_base(), request.args)
        .order_by(ProvisionIngreso.mes_ano.desc(), ProvisionIngreso.cbte_prov, ProvisionIngreso.ot)
        .all(),
        request.args,
    )
    totales = {
        "provision": sum(l.monto_provision or 0 for l in lineas),
        "reversa": sum(l.reversado for l in lineas),
        "saldo": sum(l.saldo or 0 for l in lineas),
        "cerradas": sum(1 for l in lineas if (l.saldo or 0) <= 0),
        "pendientes": sum(1 for l in lineas if (l.saldo or 0) > 0),
    }
    # Cuántas quedan fuera de lo que se está viendo, para poder decirlo en
    # pantalla: si no, con el filtro por defecto parecería que se perdieron.
    total_lineas = _query_base().count()

    # Formulario vacío para cargar una línea a mano, con el mes y el año de hoy
    # ya puestos, que es lo que se va a usar casi siempre.
    hoy = date.today()
    nueva_form = NuevaProvisionForm(formdata=None, mes=hoy.month, anio=hoy.year)
    nueva_form.mes.choices = [(n, MESES_NOMBRES[n - 1]) for n in range(1, 13)]

    return render_template(
        "contabilidad/provision_ingresos.html",
        lineas=lineas,
        totales=totales,
        total_lineas=total_lineas,
        estado_actual=estado_filtrado(request.args),
        meses=_meses_disponibles(),
        anios=_anios_disponibles(),
        filtros=request.args,
        meses_reversa=_meses_de_reversa_disponibles(),
        importar_form=ImportarProvisionesForm(),
        accion_form=AccionForm(),
        nueva_form=nueva_form,
        es_admin=current_user.es_admin_o_superior,
        mes_legible=mes_legible,
        nombre_mes=nombre_mes,
        mes_reversa_legible=mes_reversa_legible,
    )


@bp.route("/provision-ingresos/plantilla.xlsx")
@require_permission("contabilidad", "ver")
def plantilla_provision_ingresos():
    """Planilla vacía con las columnas que espera la importación, para llenar y subir."""
    return responder_plantilla_excel(
        "plantilla-provision-de-ingresos",
        HOJA_PROVISIONES,
        [
            "Mes", "Año", "Cbte Prov", "OT", "Monto Provisión", "Reversa", "Mes Reversa",
            "Cbte Reversa", "Cliente", "Centro de Costos", "Rut", "Obs", "Saldo",
        ],
        fila_ejemplo=[
            3, 2026, 67, 6095, 3700000, 3700000, "05.2026", 109,
            "CIA MINERA COLLAHUASI", "EMPNEGVTAVTAPRE", "89468900-5", "", 0,
        ],
    )


@bp.route("/provision-ingresos/importar", methods=["POST"])
@require_permission("contabilidad", "editar")
def importar_provision_ingresos():
    form = ImportarProvisionesForm()
    if not form.validate_on_submit():
        flash("Elige un archivo Excel (.xlsx) para importar.", "warning")
        return redirect(url_for("contabilidad.provision_ingresos"))

    try:
        lineas = leer_provisiones(form.archivo.data)
    except PlanillaInvalida as error:
        flash(str(error), "danger")
        return redirect(url_for("contabilidad.provision_ingresos"))

    # La planilla manda: las líneas nuevas se agregan y las que ya estaban se
    # actualizan con lo que trae el archivo. Nada se elimina: una línea que ya
    # no venga en la planilla se queda como está.
    existentes = {(l.mes_ano, l.cbte_prov, l.ot): l for l in _query_base().all()}
    nuevas = actualizadas = 0
    for linea in lineas:
        datos = {k: v for k, v in linea.items() if k != "fila"}
        clave = (linea["mes_ano"], linea["cbte_prov"], linea["ot"])
        # La reversa de la planilla va aparte: allá cabe una sola por línea, y
        # acá pueden ser varias cargadas a mano. Dejarla mandar aplastaría ese
        # detalle cada vez que se importa.
        reversa_planilla = {
            "monto": datos.pop("reversa", None),
            # El mes se guarda normalizado, igual que al cargarlo a mano: así
            # la pantalla lo muestra como "may-26" y no como "05.2026", que es
            # como viene de la planilla.
            "mes": mes_normalizado(datos.pop("mes_reversa", None)) or None,
            "comprobante": datos.pop("cbte_reversa", None),
        }
        registro = existentes.get(clave)
        if registro is None:
            registro = ProvisionIngreso(empresa_id=_empresa_id(), **datos)
            existentes[clave] = registro
            db.session.add(registro)
            nuevas += 1
            # En una línea que no existía no hay historial que proteger, así
            # que la reversa de la planilla estrena el suyo.
            if reversa_planilla["monto"]:
                registro.reversas.append(ReversaProvision(**reversa_planilla))
        else:
            for campo, valor in datos.items():
                setattr(registro, campo, valor)
            actualizadas += 1
        registro.saldo = _saldo_de(registro)
    db.session.commit()

    partes = []
    if nuevas:
        partes.append(f"{nuevas} línea(s) nueva(s)")
    if actualizadas:
        partes.append(f"{actualizadas} actualizada(s) con los datos de la planilla")
    mensaje = "Se cargaron " + " y ".join(partes) + "." if partes else "La planilla no traía líneas."
    flash(mensaje, "success" if partes else "info")
    return redirect(url_for("contabilidad.provision_ingresos"))


@bp.route("/provision-ingresos/guardar", methods=["POST"])
@require_permission("contabilidad", "editar")
def guardar_provision_ingresos():
    form = AccionForm()
    if not form.validate_on_submit():
        abort(400)

    todas = _query_base().all()
    pedidos = []
    for linea in todas:
        prefijo = f"linea-{linea.id}-"
        if prefijo + "cbte_prov" not in request.form:
            continue  # línea que no está en la página que se envió
        if _linea_cerrada(linea):
            continue  # ya quedó en $0: no se toca salvo que la reabra un superadmin
        nuevo_cbte = (request.form.get(prefijo + "cbte_prov") or "").strip()
        nuevo_ot = (request.form.get(prefijo + "ot") or "").strip()
        if (nuevo_cbte, nuevo_ot) != (linea.cbte_prov, linea.ot):
            pedidos.append((linea, nuevo_cbte, nuevo_ot))

    cambiadas, rechazadas = _cambiar_identidad(todas, pedidos)
    db.session.commit()

    flash("Cambios guardados.", "success")
    if cambiadas:
        flash(
            f"{_frase(cambiadas, 'línea cambió', 'líneas cambiaron')} de comprobante u OT: "
            + " · ".join(cambiadas)
            + ". La próxima importación ya no las va a reconocer con los datos "
            "viejos: si la planilla sigue trayendo los de antes, va a crear "
            "líneas nuevas en vez de actualizar éstas.",
            "warning",
        )
    for aviso in rechazadas:
        flash(aviso, "danger")
    return redirect(url_for("contabilidad.provision_ingresos", **request.args))


def _frase(cosas, singular, plural) -> str:
    return f"{len(cosas)} {singular if len(cosas) == 1 else plural}"


def _cambiar_identidad(todas, pedidos):
    """Cambia el comprobante de provisión y la OT de las líneas pedidas.

    Son parte de la llave con que se reconoce la línea —mes, comprobante y
    OT—, así que cambiarlas no es editar un dato más: la línea deja de calzar
    con la de la planilla. Se avisa después, y acá se cuida lo que el aviso no
    puede arreglar.

    Dos líneas del mismo mes no pueden quedar con el mismo comprobante y la
    misma OT: la base lo prohíbe, y dejarlo llegar hasta allá sería un error
    500 en vez de una explicación. Se rechaza una por una, así que un cambio
    malo no bota los demás.
    """
    ocupadas = {(l.mes_ano, l.cbte_prov, l.ot) for l in todas}
    cambiadas, rechazadas = [], []
    for linea, cbte, ot in pedidos:
        if not cbte or not ot:
            rechazadas.append(
                f"La línea {linea.cbte_prov}/{linea.ot} se quedó como estaba: "
                "el comprobante y la OT no pueden ir en blanco."
            )
            continue
        # Se recorta antes de comparar: la columna guarda 30 caracteres, y
        # comprobar el choque con el texto largo dejaría pasar dos que van a
        # terminar iguales en la base.
        cbte, ot = cbte[:30], ot[:30]
        antes = (linea.mes_ano, linea.cbte_prov, linea.ot)
        ocupadas.discard(antes)
        if (linea.mes_ano, cbte, ot) in ocupadas:
            rechazadas.append(
                f"Ya hay otra línea de ese mes con comprobante {cbte} y OT {ot}: "
                f"la línea {linea.cbte_prov}/{linea.ot} se quedó como estaba."
            )
            ocupadas.add(antes)
            continue
        cambiadas.append(f"{linea.cbte_prov}/{linea.ot} → {cbte}/{ot}")
        linea.cbte_prov, linea.ot = cbte, ot
        ocupadas.add((linea.mes_ano, linea.cbte_prov, linea.ot))
    return cambiadas, rechazadas


@bp.route("/provision-ingresos/nueva", methods=["POST"])
@require_permission("contabilidad", "editar")
def nueva_provision_ingreso():
    """Agrega una línea a mano, sin tener que armar y subir el Excel."""
    form = NuevaProvisionForm()
    form.mes.choices = [(n, MESES_NOMBRES[n - 1]) for n in range(1, 13)]

    if not form.validate_on_submit():
        for campo, errores in form.errors.items():
            etiqueta = getattr(form, campo).label.text
            flash(f"{etiqueta}: {errores[0]}", "danger")
        return redirect(url_for("contabilidad.provision_ingresos"))

    monto = _parse_entero(form.monto_provision.data)
    if monto is None:
        flash("El monto de la provisión no se entiende. Escríbelo como 1310000 o $1.310.000.", "danger")
        return redirect(url_for("contabilidad.provision_ingresos"))

    periodo = date(form.anio.data, form.mes.data, 1)
    cbte = form.cbte_prov.data.strip()
    ot = form.ot.data.strip()

    # La línea se identifica por período + comprobante + OT, igual que en la
    # planilla. Si ya existe se avisa en vez de reventar con el error de la
    # restricción de la base.
    if _query_base().filter_by(mes_ano=periodo, cbte_prov=cbte, ot=ot).first():
        flash(
            f"Ya existe una línea de {nombre_mes(periodo)} {periodo.year} "
            f"con el comprobante {cbte} y la OT {ot}.",
            "warning",
        )
        return redirect(url_for("contabilidad.provision_ingresos"))

    linea = ProvisionIngreso(
        empresa_id=_empresa_id(),
        mes_ano=periodo,
        cbte_prov=cbte,
        ot=ot,
        monto_provision=monto,
        cliente=(form.cliente.data or "").strip() or None,
        centro_costos=(form.centro_costos.data or "").strip() or None,
        rut=(form.rut.data or "").strip() or None,
        obs=(form.obs.data or "").strip() or None,
    )
    linea.saldo = _saldo_de(linea)  # sin reversa todavía, el saldo es la provisión entera
    db.session.add(linea)
    db.session.commit()
    flash(f"Línea agregada: OT {ot}, comprobante {cbte}.", "success")
    return redirect(url_for("contabilidad.provision_ingresos"))


@bp.route("/provision-ingresos/<int:linea_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_provision_ingreso(linea_id):
    form = AccionForm()
    if not form.validate_on_submit():
        abort(400)
    linea = ProvisionIngreso.query.get_or_404(linea_id)
    if linea.empresa_id != _empresa_id():
        abort(404)
    db.session.delete(linea)
    db.session.commit()
    flash("Línea eliminada.", "success")
    return redirect(url_for("contabilidad.provision_ingresos"))


def _detalle_reversas(linea) -> str:
    """Las reversas de la línea en una celda: "may-26 $1.000.000 cbte 109".

    El Excel tiene una fila por provisión, así que el detalle no cabe en
    columnas. Puesto así no se pierde: sin esto, bajarse la planilla dejaría
    sólo el total y volvería al problema de no saber qué se reversó cuándo.
    """
    partes = []
    for reversa in linea.reversas:
        texto = f"{mes_reversa_legible(reversa.mes) or 'sin mes'} {format_clp(reversa.monto)}"
        if reversa.comprobante:
            texto += f" cbte {reversa.comprobante}"
        if reversa.nota:
            texto += f" ({reversa.nota})"
        partes.append(texto)
    return " · ".join(partes)


@bp.route("/provision-ingresos/exportar.xlsx")
@require_permission("contabilidad", "ver")
def exportar_provision_ingresos():
    lineas = _filtrar_por_mes_reversa(
        _aplicar_filtros(_query_base(), request.args)
        .order_by(ProvisionIngreso.mes_ano.desc(), ProvisionIngreso.cbte_prov, ProvisionIngreso.ot)
        .all(),
        request.args,
    )
    columnas = [
        col("Mes", ancho=12),
        col("Año", ancho=8),
        col("Cbte Prov", ancho=12),
        col("OT", ancho=10),
        col("Monto Provisión", ancho=18, formato=CLP, total="suma"),
        # Una provisión puede llevar varias reversas. La columna de siempre
        # trae el total —es lo que cuadra con el saldo— y el detalle de cada
        # una va aparte, para que bajarse el Excel no pierda el historial.
        col("Reversa", ancho=16, formato=CLP, total="suma"),
        col("Mes Reversa", ancho=18),
        col("Cbte Reversa", ancho=14),
        col("Detalle de reversas", ancho=50),
        col("Cliente", ancho=38),
        col("Centro de Costos", ancho=20),
        col("Rut", ancho=14),
        col("Obs", ancho=24),
        col("Saldo", ancho=16, formato=CLP, total="suma"),
    ]
    filas = [
        [
            nombre_mes(l.mes_ano), l.mes_ano.year if l.mes_ano else None,
            l.cbte_prov, l.ot, l.monto_provision, l.reversado,
            " y ".join(mes_reversa_legible(m) for m in l.meses_reversados) or None,
            " y ".join(sorted({r.comprobante for r in l.reversas if r.comprobante})) or None,
            _detalle_reversas(l) or None,
            l.cliente, l.centro_costos, l.rut, l.obs, l.saldo,
        ]
        for l in lineas
    ]
    return responder_excel("provision-de-ingresos", "Provisión de Ingresos", columnas, filas)


# ===================== Dif TC PR/CL =====================


MONEDAS_DIF_TC = ("USD", "EUR")


def _sembrar_tipos_cambio(periodo, valores=None):
    """Deja una fila por moneda en la tabla de cambio del período."""
    valores = {k.upper(): v for k, v in (valores or {}).items()}
    existentes = {tc.moneda for tc in periodo.tipos_cambio}
    for moneda in list(MONEDAS_DIF_TC) + [m for m in valores if m not in MONEDAS_DIF_TC]:
        if moneda in existentes:
            continue
        periodo.tipos_cambio.append(TipoCambioDifTc(moneda=moneda, valor=valores.get(moneda, 0) or 0))


def _get_periodo_or_404(periodo_id):
    periodo = PeriodoDifTc.query.get_or_404(periodo_id)
    if periodo.empresa_id != _empresa_id():
        abort(404)
    return periodo


def _periodo_bloqueado(periodo):
    """Un período cerrado ya se contabilizó: solo un superadmin puede reabrirlo."""
    return periodo.estado == "cerrado" and not current_user.es_superadmin


def _form_periodo(obj=None):
    form = PeriodoDifTcForm(obj=obj)
    form.mes.choices = [(n, MESES_NOMBRES[n - 1]) for n in range(1, 13)]
    return form


@bp.route("/dif-tc")
@require_permission("contabilidad", "ver")
def dif_tc():
    periodos = (
        PeriodoDifTc.query.filter_by(empresa_id=_empresa_id())
        .order_by(PeriodoDifTc.anio.desc(), PeriodoDifTc.mes.desc())
        .all()
    )
    hoy = date.today()
    form = _form_periodo()
    if not form.is_submitted():
        form.anio.data, form.mes.data = hoy.year, hoy.month
    return render_template(
        "contabilidad/dif_tc_lista.html",
        periodos=periodos,
        resumenes={p.id: totales_periodo(p) for p in periodos},
        form=form,
        accion_form=AccionForm(),
        nombre_mes_numero=lambda n: MESES_NOMBRES[n - 1],
    )


@bp.route("/dif-tc/nuevo", methods=["POST"])
@require_permission("contabilidad", "editar")
def nuevo_periodo_dif_tc():
    form = _form_periodo()
    if not form.validate_on_submit():
        flash("Revisa el mes y el año del período.", "warning")
        return redirect(url_for("contabilidad.dif_tc"))

    existe = PeriodoDifTc.query.filter_by(
        empresa_id=_empresa_id(), anio=form.anio.data, mes=form.mes.data
    ).first()
    if existe:
        flash(f"Ya existe el período {MESES_NOMBRES[form.mes.data - 1]} {form.anio.data}.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=existe.id))

    valores = {
        "USD": _parse_decimal(form.tipo_cambio_usd.data) or 0,
        "EUR": _parse_decimal(form.tipo_cambio_eur.data) or 0,
    }
    periodo = PeriodoDifTc(
        empresa_id=_empresa_id(), anio=form.anio.data, mes=form.mes.data,
        tipo_cambio=valores["USD"], notas=form.notas.data or None,
    )
    db.session.add(periodo)
    _sembrar_tipos_cambio(periodo, valores)
    db.session.commit()
    flash("Período creado. Ahora importa el mayor del mes.", "success")
    return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))


@bp.route("/dif-tc/<int:periodo_id>")
@require_permission("contabilidad", "ver")
def ver_periodo_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    return render_template(
        "contabilidad/dif_tc_ver.html",
        periodo=periodo,
        totales=totales_periodo(periodo),
        nombre_mes_numero=lambda n: MESES_NOMBRES[n - 1],
        importar_form=ImportarMayorForm(),
        accion_form=AccionForm(),
    )


@bp.route("/dif-tc/<int:periodo_id>/importar", methods=["POST"])
@require_permission("contabilidad", "editar")
def importar_mayor_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    if _periodo_bloqueado(periodo):
        flash("Este período está cerrado. Solo un superadmin puede modificarlo.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))

    form = ImportarMayorForm()
    if not form.validate_on_submit():
        flash("Elige un archivo Excel (.xlsx) para importar.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))

    try:
        lineas, tipos_cambio = leer_mayor(form.archivo.data)
    except PlanillaInvalidaMayor as error:
        flash(str(error), "danger")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))

    # El mayor del mes reemplaza al del período: es una foto de la base contable
    # a esa fecha, no algo que se acumule. Los meses anteriores no se tocan.
    for linea in list(periodo.lineas):
        db.session.delete(linea)
    db.session.flush()
    for datos in lineas:
        periodo.lineas.append(LineaDifTc(**datos))
    # La planilla trae los tipos de cambio del mes, así que mandan sobre lo que
    # hubiera. Las monedas que no vienen en el archivo se dejan como estaban.
    _sembrar_tipos_cambio(periodo, tipos_cambio)
    for tc in periodo.tipos_cambio:
        if tipos_cambio.get(tc.moneda) is not None:
            tc.valor = tipos_cambio[tc.moneda]
    db.session.flush()
    recalcular_periodo(periodo)
    db.session.commit()

    mensaje = f"Se cargaron {len(lineas)} línea(s) del mayor."
    if tipos_cambio:
        detalle = ", ".join(f"{m} {v}" for m, v in sorted(tipos_cambio.items()))
        mensaje += f" Tipos de cambio de la planilla: {detalle}."
    flash(mensaje, "success")
    return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))


@bp.route("/dif-tc/<int:periodo_id>/guardar", methods=["POST"])
@require_permission("contabilidad", "editar")
def guardar_periodo_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    form = AccionForm()
    if not form.validate_on_submit():
        abort(400)
    if _periodo_bloqueado(periodo):
        flash("Este período está cerrado. Solo un superadmin puede modificarlo.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))

    periodo.notas = (request.form.get("notas") or "").strip() or None

    for tc in periodo.tipos_cambio:
        valor = _parse_decimal(request.form.get(f"tc-{tc.id}-valor"))
        if valor is not None:
            tc.valor = valor
    nueva_moneda = (request.form.get("nueva_moneda") or "").strip().upper()
    nuevo_valor = _parse_decimal(request.form.get("nuevo_tipo_cambio"))
    if nueva_moneda and nueva_moneda not in {tc.moneda for tc in periodo.tipos_cambio}:
        periodo.tipos_cambio.append(TipoCambioDifTc(moneda=nueva_moneda, valor=nuevo_valor or 0))

    for linea in periodo.lineas:
        campo = f"linea-{linea.id}-mon_orig"
        if campo not in request.form:
            continue
        linea.mon_orig = _parse_decimal(request.form.get(campo))
        linea.tipo_moneda = (request.form.get(f"linea-{linea.id}-tipo_moneda") or "").strip().upper() or None
    recalcular_periodo(periodo)
    db.session.commit()
    flash("Cambios guardados.", "success")
    return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))


@bp.route("/dif-tc/<int:periodo_id>/estado", methods=["POST"])
@require_permission("contabilidad", "editar")
def cambiar_estado_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    form = AccionForm()
    if not form.validate_on_submit():
        abort(400)

    nuevo = request.form.get("estado")
    if nuevo not in ("en_proceso", "cerrado"):
        abort(400)
    if periodo.estado == "cerrado" and not current_user.es_superadmin:
        flash("Solo un superadmin puede reabrir un período cerrado.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))

    periodo.estado = nuevo
    db.session.commit()
    flash("Período cerrado." if nuevo == "cerrado" else "Período reabierto.", "success")
    return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))


@bp.route("/dif-tc/<int:periodo_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_periodo_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    form = AccionForm()
    if not form.validate_on_submit():
        abort(400)
    if _periodo_bloqueado(periodo):
        flash("Este período está cerrado. Solo un superadmin puede eliminarlo.", "warning")
        return redirect(url_for("contabilidad.ver_periodo_dif_tc", periodo_id=periodo.id))
    db.session.delete(periodo)
    db.session.commit()
    flash("Período eliminado.", "success")
    return redirect(url_for("contabilidad.dif_tc"))


@bp.route("/dif-tc/<int:periodo_id>/exportar.xlsx")
@require_permission("contabilidad", "ver")
def exportar_periodo_dif_tc(periodo_id):
    periodo = _get_periodo_or_404(periodo_id)
    columnas = [
        col("Cuenta", ancho=14), col("Descripción", ancho=32), col("Fecha", ancho=12, formato=FECHA),
        col("Tipo", ancho=12), col("Número", ancho=10), col("ID Ficha", ancho=10), col("Ficha", ancho=32),
        col("Cargo ($)", ancho=16, formato=CLP, total="suma"),
        col("Abono ($)", ancho=16, formato=CLP, total="suma"),
        col("Saldo ($)", ancho=16, formato=CLP, total="suma"),
        col("Código Doc.", ancho=16), col("Documento", ancho=24), col("Vencimiento", ancho=13),
        col("Número Doc.", ancho=13), col("Tipo Mov.", ancho=12), col("Serie", ancho=12),
        col("Número Mov.", ancho=13), col("Moneda Ref.", ancho=12), col("Comentario", ancho=36),
        col("Doc. Pago", ancho=12), col("Número Doc. Pago", ancho=16), col("Serie Doc. Pago.", ancho=16),
        col("TIPO MONEDA", ancho=13), col("Mon Orig", ancho=16),
        col("Valor en $", ancho=18, formato=CLP, total="suma"),
        col("Dif de cambio", ancho=18, formato=CLP, total="suma"),
        col("% Dif Variación", ancho=15, formato=PORCENTAJE),
    ]
    filas = [
        [
            l.cuenta, l.descripcion, l.fecha, l.tipo, l.numero, l.id_ficha, l.ficha,
            l.cargo, l.abono, l.saldo, l.codigo_doc, l.documento, l.vencimiento, l.numero_doc,
            l.tipo_mov, l.serie, l.numero_mov, l.moneda_ref, l.comentario, l.doc_pago,
            l.numero_doc_pago, l.serie_doc_pago, l.tipo_moneda, l.mon_orig,
            l.valor_clp, l.dif_cambio, l.pct_variacion,
        ]
        for l in periodo.lineas
    ]
    return responder_excel(
        f"dif-tc-{periodo.anio}-{periodo.mes:02d}",
        f"Dif TC {MESES_NOMBRES[periodo.mes - 1]} {periodo.anio}",
        columnas, filas,
        "Tipos de cambio aplicados: "
        + (", ".join(f"{tc.moneda} {tc.valor}" for tc in periodo.tipos_cambio) or "sin definir"),
    )


# --- Conciliación SII / Defontana ----------------------------------------
#
# Cada mes se comprueba que lo que el SII tiene registrado a nombre de la
# empresa esté contabilizado igual en Defontana. Los dos libros —compras y
# ventas— se cargan por separado, porque rara vez están listos el mismo día.

FILTROS_CONCILIACION = ("pendientes", "aceptados", "otro_mes", "mayor_dif", "mayor_falta") + ESTADOS_CONCILIACION

# Motivo más frecuente, para no obligar a escribirlo cada vez: las facturas de
# combustible llevan impuesto específico y el SII y Defontana no lo reparten
# igual entre neto e impuestos.
MOTIVO_HABITUAL = "Impuesto específico a los combustibles"

# MESES_NOMBRES es una tupla base 0; acá los meses se manejan como 1-12.
MESES_ELEGIBLES = [(numero, MESES_NOMBRES[numero - 1]) for numero in range(1, 13)]


def _nombre_de_mes(numero) -> str:
    return MESES_NOMBRES[numero - 1] if 1 <= (numero or 0) <= 12 else ""


def _conciliacion_or_404(conciliacion_id):
    return ConciliacionSii.query.filter_by(
        id=conciliacion_id, empresa_id=_empresa_id()
    ).first_or_404()


def _etiqueta_periodo(conciliacion) -> str:
    return f"{_nombre_de_mes(conciliacion.mes)} {conciliacion.anio}"


def _conciliacion_bloqueada(conciliacion) -> bool:
    """Un período cerrado ya se revisó: sólo un superadmin puede tocarlo."""
    return conciliacion.cerrado and not current_user.es_superadmin


def _guardar_cruce(conciliacion, clave_libro, resultado, nombre_sii, nombre_defontana,
                   es_carga=True):
    """Reemplaza el cruce de un libro con el recién calculado.

    Se borra el anterior en vez de acumular: la conciliación se rehace varias
    veces en el mes a medida que se corrigen los asientos, y lo que interesa es
    la foto de ahora, no el historial de intentos.

    Con es_carga=False se está recalculando lo ya guardado y no llegó ningún
    archivo nuevo: se deja intacto quién cargó el libro y cuándo, y no se suma
    una carga. Si no, un recálculo mentiría diciendo que alguien subió algo.
    """
    libro = conciliacion.libro_por_clave(clave_libro)
    aceptaciones, meses, del_mayor = {}, {}, {}
    if libro is None:
        libro = ConciliacionSiiLibro(libro=clave_libro, cargas=0)
        conciliacion.libros.append(libro)
    else:
        # Las diferencias ya revisadas se guardan por tipo y folio antes de
        # borrar, y se vuelven a poner sobre el cruce nuevo. La conciliación se
        # recarga varias veces en el mes mientras se corrigen asientos, y perder
        # ese trabajo en cada recarga haría inútil poder aceptarlas.
        aceptaciones = {
            d.llave: (d.motivo_aceptacion, d.aceptado_por_id, d.aceptado_en)
            for d in libro.documentos if d.aceptado
        }
        # La nota del mes contable también: la conciliación se recarga varias
        # veces mientras se corrigen asientos, y volver a anotar documento por
        # documento en cada recarga haría inútil poder anotarlo.
        meses = {
            d.llave: (d.mes_contable, d.mes_contable_por_id, d.mes_contable_en)
            for d in libro.documentos if d.mes_contable
        }
        # Y lo que dijo el Libro Mayor: volver a subirlo en cada recálculo
        # sería rehacer el mismo trabajo.
        del_mayor = {
            d.llave: (d.iva_mayor, d.total_mayor, d.mayor_estado, d.mes_mayor)
            for d in libro.documentos if d.mayor_estado
        }
        for documento in list(libro.documentos):
            db.session.delete(documento)
        db.session.flush()

    libro.archivo_sii = (nombre_sii or "")[:255] or None
    libro.archivo_defontana = (nombre_defontana or "")[:255] or None
    if es_carga:
        libro.cargado_en = datetime.now(timezone.utc)
        libro.cargado_por_id = current_user.id
        libro.cargas = (libro.cargas or 0) + 1

    conteos = resultado["conteos"]
    libro.n_coincide = conteos["coincide"]
    libro.n_solo_sii = conteos["solo_sii"]
    libro.n_solo_defontana = conteos["solo_defontana"]
    libro.n_dif_monto = conteos["dif_monto"]
    libro.n_dif_datos = conteos["dif_datos"]

    totales = resultado["totales"]
    for campo in ("neto_sii", "neto_defontana", "exento_sii", "exento_defontana",
                  "iva_sii", "iva_defontana", "total_sii", "total_defontana"):
        setattr(libro, campo, totales[campo])

    reaplicadas = 0
    con_mes = 0
    for orden, fila in enumerate(resultado["filas"]):
        previa = aceptaciones.get((fila["tipo_doc"], fila["folio"]))
        # El mes anotado se vuelve a poner mientras el documento siga sin
        # cuadrar: si el asiento se corrigió y ahora calza, ya no hay nada que
        # explicar.
        mes_previo = meses.get((fila["tipo_doc"], fila["folio"]))
        con_mes_este = bool(mes_previo) and fila["estado"] != "coincide"
        # Sólo se reaplica si el documento sigue sin cuadrar: si el asiento se
        # corrigió y ahora calza, no hay nada que aceptar.
        reaplicar = bool(previa) and fila["estado"] != "coincide"
        if reaplicar:
            reaplicadas += 1
        libro.documentos.append(ConciliacionSiiDocumento(
            tipo_doc=fila["tipo_doc"],
            tipo_doc_desc=fila["tipo_doc_desc"][:60],
            folio=fila["folio"][:40],
            fecha=(fila["fecha"] or "")[:20] or None,
            rut_sii=(fila["rut_sii"] or "")[:20] or None,
            contraparte_sii=(fila["contraparte_sii"] or "")[:200] or None,
            rut_defontana=(fila["rut_defontana"] or "")[:20] or None,
            contraparte_defontana=(fila["contraparte_defontana"] or "")[:200] or None,
            neto_sii=fila["neto_sii"], neto_defontana=fila["neto_defontana"],
            exento_sii=fila["exento_sii"], exento_defontana=fila["exento_defontana"],
            iva_sii=fila["iva_sii"], iva_defontana=fila["iva_defontana"],
            total_sii=fila["total_sii"], total_defontana=fila["total_defontana"],
            dif_neto=fila["dif_neto"], dif_exento=fila["dif_exento"],
            dif_iva=fila["dif_iva"], diferencia=fila["diferencia"],
            estado=fila["estado"],
            diferencia_descrita=(fila["diferencia_descrita"] or "")[:400] or None,
            orden=orden,
            aceptado=reaplicar,
            motivo_aceptacion=previa[0] if reaplicar else None,
            aceptado_por_id=previa[1] if reaplicar else None,
            aceptado_en=previa[2] if reaplicar else None,
            mes_contable=mes_previo[0] if con_mes_este else None,
            mes_contable_por_id=mes_previo[1] if con_mes_este else None,
            mes_contable_en=mes_previo[2] if con_mes_este else None,
            **dict(zip(("iva_mayor", "total_mayor", "mayor_estado", "mes_mayor"),
                       del_mayor.get((fila["tipo_doc"], fila["folio"]), (None, None, None, None)))),
        ))
        if con_mes_este and not reaplicar:
            con_mes += 1
    libro.n_aceptados = reaplicadas
    libro.n_otro_mes = con_mes
    libro.n_mayor_dif = sum(
        1 for d in libro.documentos if d.mayor_estado and d.mayor_estado.startswith("dif")
    )
    return libro


def agrupar_por_anio(conciliaciones) -> list:
    """Los períodos agrupados por año, con lo que hace falta saber sin abrirlo.

    Devuelve [{'anio', 'meses', 'pendientes', 'por_revisar', 'cerrados',
    'sin_cargar'}] del año más nuevo al más viejo. El resumen va en el
    encabezado porque, plegado, es lo único que se ve: un año que dice "todo
    cuadra" no hace falta abrirlo, y uno que dice "3 meses por revisar" se
    abre sabiendo qué se busca.

    'pendientes' suma los documentos que exigen trabajo en los dos libros de
    todos los meses del año; 'por_revisar' cuenta los meses que tienen alguno.
    """
    por_anio = {}
    for conciliacion in conciliaciones:
        por_anio.setdefault(conciliacion.anio, []).append(conciliacion)

    grupos = []
    for anio in sorted(por_anio, reverse=True):
        meses = sorted(por_anio[anio], key=lambda c: c.mes, reverse=True)
        pendientes = sum(
            libro.pendientes for c in meses for libro in c.libros
        )
        grupos.append({
            "anio": anio,
            "meses": meses,
            "pendientes": pendientes,
            "por_revisar": sum(
                1 for c in meses if any(libro.pendientes for libro in c.libros)
            ),
            "cerrados": sum(1 for c in meses if c.cerrado),
            # Un mes al que le falta un libro no está listo, aunque lo cargado
            # cuadre: es la otra razón para volver a él.
            "sin_cargar": sum(1 for c in meses if len(c.libros) < 2),
        })
    return grupos


@bp.route("/conciliacion-sii")
@require_permission("contabilidad", "ver")
def conciliacion_sii():
    conciliaciones = (
        ConciliacionSii.query.filter_by(empresa_id=_empresa_id())
        .order_by(ConciliacionSii.anio.desc(), ConciliacionSii.mes.desc())
        .all()
    )
    hoy = date.today()
    form = ConciliacionSiiForm(anio=hoy.year, mes=hoy.month)
    form.mes.choices = MESES_ELEGIBLES
    grupos = agrupar_por_anio(conciliaciones)
    return render_template(
        "contabilidad/conciliacion_sii.html",
        grupos=grupos,
        conciliaciones=conciliaciones,
        # Sólo el año más nuevo abierto: el resto se despliega al pincharlo,
        # que es justamente lo que se pidió para no ver todos los períodos.
        anio_abierto=grupos[0]["anio"] if grupos else None,
        form=form,
        accion=AccionForm(),
        meses=MESES_NOMBRES,
        periodos=[
            (f"{c.anio}-{c.mes:02d}", f"{MESES_NOMBRES[c.mes - 1]} {c.anio}")
            for c in conciliaciones
        ],
    )


@bp.route("/conciliacion-sii/informe.xlsx")
@require_permission("contabilidad", "ver")
def exportar_informe_conciliacion_sii():
    """El cruce de varios meses en un Excel, para mirarlo todo junto.

    Dos hojas: el resumen mes a mes —si cuadra o en qué se diferencia— y el
    detalle documento por documento de esos mismos meses. El detalle sale con
    sus filtros puestos, que es lo que hace falta para armarle encima una
    tabla dinámica.
    """
    clave = request.args.get("libro")
    if clave not in ("compra", "venta"):
        abort(404)
    desde = (request.args.get("desde") or "").strip()
    hasta = (request.args.get("hasta") or "").strip()

    periodos = [
        c for c in ConciliacionSii.query.filter_by(empresa_id=_empresa_id())
        .order_by(ConciliacionSii.anio, ConciliacionSii.mes).all()
        if (not desde or f"{c.anio}-{c.mes:02d}" >= desde)
        and (not hasta or f"{c.anio}-{c.mes:02d}" <= hasta)
    ]
    etiqueta = "Compras" if clave == "compra" else "Ventas"
    rango = _rango_legible(desde, hasta, periodos)

    resumen, detalle = [], []
    for conciliacion in periodos:
        libro = conciliacion.libro_por_clave(clave)
        if libro is None:
            continue
        mes = f"{conciliacion.anio}-{conciliacion.mes:02d}"
        resumen.append([
            mes, _etiqueta_periodo(conciliacion),
            "Cerrado" if conciliacion.cerrado else "Abierto",
            "Cuadra" if libro.cuadra else f"{libro.pendientes} por revisar",
            libro.n_coincide, libro.n_solo_sii, libro.n_solo_defontana,
            libro.n_dif_monto, libro.n_dif_datos, libro.n_aceptados, libro.n_otro_mes,
            libro.total_sii, libro.total_defontana, libro.diferencia,
        ])
        for documento in libro.documentos:
            detalle.append([
                mes, _etiqueta_periodo(conciliacion), etiqueta,
                ESTADO_ETIQUETAS_CONCILIACION.get(documento.estado, documento.estado),
                documento.tipo_doc_desc or documento.tipo_doc, documento.folio,
                documento.fecha,
                documento.rut_sii or documento.rut_defontana,
                documento.contraparte_sii or documento.contraparte_defontana,
                documento.neto_sii, documento.iva_sii, documento.total_sii,
                documento.neto_defontana, documento.iva_defontana, documento.total_defontana,
                (documento.total_sii or 0) - (documento.total_defontana or 0),
                "Sí" if documento.aceptado else "",
                documento.mes_contable_texto,
            ])

    hojas = [
        (
            f"Resumen {etiqueta}",
            [col("Período", ancho=12), col("Mes", ancho=18), col("Estado", ancho=12),
             col("Cuadra", ancho=18),
             col("Coincide", ancho=11), col("Solo SII", ancho=11),
             col("Solo Defontana", ancho=15), col("Dif. monto", ancho=12),
             col("Dif. datos", ancho=12), col("Aceptadas", ancho=11),
             col("En otro mes", ancho=12),
             col("Total SII", ancho=18, formato=CLP),
             col("Total Defontana", ancho=18, formato=CLP),
             col("Diferencia", ancho=16, formato=CLP)],
            resumen, rango,
        ),
        (
            f"Detalle {etiqueta}",
            [col("Período", ancho=12), col("Mes", ancho=18), col("Libro", ancho=10),
             col("Estado", ancho=20), col("Tipo doc.", ancho=26), col("Folio", ancho=14),
             col("Fecha", ancho=12), col("RUT", ancho=16), col("Razón social", ancho=40),
             col("Neto SII", ancho=16, formato=CLP), col("IVA SII", ancho=14, formato=CLP),
             col("Total SII", ancho=16, formato=CLP),
             col("Neto Defontana", ancho=16, formato=CLP),
             col("IVA Defontana", ancho=14, formato=CLP),
             col("Total Defontana", ancho=16, formato=CLP),
             col("Diferencia", ancho=14, formato=CLP),
             col("Aceptada", ancho=10), col("Contabilizado en", ancho=18)],
            detalle, rango,
        ),
    ]
    return responder_excel_hojas(f"conciliacion-{clave}", hojas)


def _rango_legible(desde, hasta, periodos) -> str:
    if not periodos:
        return "Sin períodos en ese rango"
    primero = _etiqueta_periodo(periodos[0])
    ultimo = _etiqueta_periodo(periodos[-1])
    return primero if primero == ultimo else f"{primero} a {ultimo}"


@bp.route("/conciliacion-sii/cargar", methods=["POST"])
@require_permission("contabilidad", "editar")
def cargar_conciliacion_sii():
    form = ConciliacionSiiForm()
    form.mes.choices = MESES_ELEGIBLES
    if not form.validate_on_submit():
        for errores in form.errors.values():
            for error in errores:
                flash(error, "danger")
        return redirect(url_for("contabilidad.conciliacion_sii"))

    pares = {
        "compra": (form.sii_compra.data, form.defontana_compra.data),
        "venta": (form.sii_venta.data, form.defontana_venta.data),
    }
    if not any(archivo_sii or archivo_defo for archivo_sii, archivo_defo in pares.values()):
        flash("Elige al menos un par de archivos para cruzar.", "warning")
        return redirect(url_for("contabilidad.conciliacion_sii"))

    conciliacion = ConciliacionSii.query.filter_by(
        empresa_id=_empresa_id(), anio=form.anio.data, mes=form.mes.data
    ).first()
    # Antes de leer un solo archivo: un mes cerrado no se toca. El mes se elige
    # a mano en una lista y equivocarse ahí reemplazaba en silencio un período
    # ya conciliado. El bloqueo vale también para el superadmin —el error de
    # dedo no distingue cargos—; para reemplazarlo hay que reabrirlo a
    # propósito, que es un acto aparte y queda registrado.
    if conciliacion is not None and conciliacion.cerrado:
        flash(
            f"{_etiqueta_periodo(conciliacion)} está cerrado: no se cargó nada y "
            "la información anterior quedó intacta. Si de verdad quieres "
            "reemplazarla, reabre el período primero.",
            "danger",
        )
        return redirect(url_for("contabilidad.conciliacion_sii"))

    if conciliacion is None:
        conciliacion = ConciliacionSii(
            empresa_id=_empresa_id(), anio=form.anio.data, mes=form.mes.data
        )
        db.session.add(conciliacion)
        db.session.flush()

    mensajes, avisos = [], []
    for clave, (archivo_sii, archivo_defo) in pares.items():
        etiqueta = "Compras" if clave == "compra" else "Ventas"
        if not archivo_sii and not archivo_defo:
            continue
        if not archivo_sii or not archivo_defo:
            falta = "el RCV del SII" if not archivo_sii else "el libro de Defontana"
            avisos.append(f"{etiqueta}: falta {falta}, así que no se cruzó.")
            continue
        try:
            documentos_sii = leer_rcv_sii(archivo_sii, clave)
            documentos_defo = leer_libro_defontana(archivo_defo)
        except ArchivoInvalido as error:
            avisos.append(f"{etiqueta}: {error}")
            continue

        resultado = cruzar(documentos_sii, documentos_defo, clave)
        _guardar_cruce(conciliacion, clave, resultado, archivo_sii.filename, archivo_defo.filename)
        conteos = resultado["conteos"]
        mensajes.append(
            f"{etiqueta}: {len(resultado['filas'])} documentos · "
            f"{conteos['coincide']} coinciden · {conteos['solo_sii']} solo en el SII · "
            f"{conteos['solo_defontana']} solo en Defontana · "
            f"{conteos['dif_monto']} con diferencia de monto · "
            f"{conteos['dif_datos']} con diferencia de datos"
        )

    if not mensajes:
        db.session.rollback()
        for aviso in avisos or ["No se pudo cruzar nada con los archivos entregados."]:
            flash(aviso, "danger")
        return redirect(url_for("contabilidad.conciliacion_sii"))

    db.session.commit()
    flash(" ".join(mensajes), "success")
    for aviso in avisos:
        flash(aviso, "warning")
    return redirect(url_for("contabilidad.conciliacion_sii"))


def _documentos_filtrados(libro, args):
    """Documentos del libro con la búsqueda y el filtro de estado aplicados."""
    busqueda = (args.get("q") or "").strip()
    filtro = args.get("filtro") or ""
    if filtro not in FILTROS_CONCILIACION:
        filtro = ""

    consulta = ConciliacionSiiDocumento.query.filter_by(libro_id=libro.id)
    if busqueda:
        patron = f"%{busqueda}%"
        consulta = consulta.filter(db.or_(
            ConciliacionSiiDocumento.folio.ilike(patron),
            ConciliacionSiiDocumento.rut_sii.ilike(patron),
            ConciliacionSiiDocumento.rut_defontana.ilike(patron),
            ConciliacionSiiDocumento.contraparte_sii.ilike(patron),
            ConciliacionSiiDocumento.contraparte_defontana.ilike(patron),
        ))
    if filtro == "pendientes":
        consulta = consulta.filter(
            ConciliacionSiiDocumento.estado != "coincide",
            ConciliacionSiiDocumento.aceptado.is_(False),
            # Un documento anotado en otro mes no falta: está en otro libro.
            ConciliacionSiiDocumento.mes_contable.is_(None),
        )
    elif filtro == "aceptados":
        consulta = consulta.filter(ConciliacionSiiDocumento.aceptado.is_(True))
    elif filtro == "otro_mes":
        consulta = consulta.filter(ConciliacionSiiDocumento.mes_contable.isnot(None))
    elif filtro == "mayor_dif":
        consulta = consulta.filter(ConciliacionSiiDocumento.mayor_estado.like("dif%"))
    elif filtro == "mayor_falta":
        consulta = consulta.filter(ConciliacionSiiDocumento.mayor_estado == "falta")
    elif filtro:
        consulta = consulta.filter(ConciliacionSiiDocumento.estado == filtro)

    elif not filtro:
        # Un documento anotado en otro mes no es de este libro: sale de la
        # lista y queda en su filtro, "En otro mes". Antes seguía apareciendo
        # entre los demás y había que volver a mirarlo cada vez.
        consulta = consulta.filter(ConciliacionSiiDocumento.mes_contable.is_(None))

    tipo = (args.get("tipo") or "").strip()
    if tipo:
        consulta = consulta.filter(ConciliacionSiiDocumento.tipo_doc == tipo)

    documentos = consulta.order_by(ConciliacionSiiDocumento.orden).all()
    return documentos, busqueda, filtro, tipo


def _anotados_como_de_este_mes(conciliacion, libro):
    """Documentos que otro período anotó como contabilizados en éste.

    La misma factura está en los dos meses: en el que la tiene contabilizada
    aparece como "solo en Defontana" y en el que la informa el SII como "solo
    en SII". Anotarla en uno explica también la fila del otro, así que ahí se
    dice de dónde viene y se deja el camino de vuelta.
    """
    mes = f"{conciliacion.anio}-{conciliacion.mes:02d}"
    filas = (
        ConciliacionSiiDocumento.query
        .join(ConciliacionSiiLibro,
              ConciliacionSiiDocumento.libro_id == ConciliacionSiiLibro.id)
        .join(ConciliacionSii, ConciliacionSiiLibro.conciliacion_id == ConciliacionSii.id)
        .filter(
            ConciliacionSiiDocumento.mes_contable == mes,
            ConciliacionSiiLibro.libro == libro.libro,
            ConciliacionSiiLibro.id != libro.id,
            ConciliacionSii.empresa_id == conciliacion.empresa_id,
        )
        .all()
    )
    return {
        (d.tipo_doc, d.folio): {
            "id": d.libro_ref.conciliacion.id,
            "etiqueta": _etiqueta_periodo(d.libro_ref.conciliacion),
        }
        for d in filas
    }


def _totales_de_documentos(documentos):
    """Suma cada columna de plata de lo que se está viendo en pantalla."""
    return {
        campo: sum(getattr(d, campo) or 0 for d in documentos)
        for campo, _etiqueta in COLUMNAS_MONTO_CONCILIACION
    }


def _libro_or_404(conciliacion, clave):
    libro = conciliacion.libro_por_clave(clave)
    if libro is None:
        abort(404)
    return libro


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>")
@require_permission("contabilidad", "ver")
def ver_libro_conciliacion_sii(conciliacion_id, clave):
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)

    documentos, busqueda, filtro, tipo = _documentos_filtrados(libro, request.args)
    tipos = sorted({d.tipo_doc for d in libro.documentos}, key=lambda t: t.zfill(4))

    return render_template(
        "contabilidad/conciliacion_sii_libro.html",
        conciliacion=conciliacion,
        libro=libro,
        documentos=documentos,
        anotados_de_otro=_anotados_como_de_este_mes(conciliacion, libro),
        totales=_totales_de_documentos(documentos),
        columnas_monto=COLUMNAS_MONTO_CONCILIACION,
        etiquetas_estado=ESTADO_ETIQUETAS_CONCILIACION,
        tipos=tipos,
        tipos_desc=TIPOS_DOCUMENTO_SII,
        q=busqueda,
        filtro=filtro,
        tipo=tipo,
        mes_nombre=_nombre_de_mes(conciliacion.mes),
        etiquetas_mayor=MAYOR_ETIQUETAS,
        motivo_habitual=MOTIVO_HABITUAL,
        accion=AccionForm(),
        # Un período cerrado se mira pero no se toca: sin el formulario de
        # aceptar, el botón no promete algo que la ruta va a rechazar.
        puede_editar=(current_user.tiene_permiso("contabilidad", "editar")
                      and not conciliacion.cerrado),
    )


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>.xlsx")
@require_permission("contabilidad", "ver")
def exportar_libro_conciliacion_sii(conciliacion_id, clave):
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)
    documentos, _q, _filtro, _tipo = _documentos_filtrados(libro, request.args)

    columnas = [
        col("Estado", ancho=20, total="texto"),
        col("Tipo Doc.", ancho=28),
        col("Folio", ancho=12),
        col("Contabilizado en", ancho=18),
        col("IVA en el mayor", ancho=16, formato=CLP),
        col("Total en el mayor", ancho=16, formato=CLP),
        col("Mayor", ancho=26),
        col("Mes del mayor", ancho=16),
        col("En qué se diferencia", ancho=60),
        col("Fecha", ancho=12),
        col("RUT (SII)", ancho=15),
        col("Razón social (SII)", ancho=34),
        col("RUT (Defontana)", ancho=15),
        col("Razón social (Defontana)", ancho=34),
    ]
    columnas += [col(etiqueta, ancho=16, formato=CLP, total="suma")
                 for _campo, etiqueta in COLUMNAS_MONTO_CONCILIACION]

    filas = []
    for documento in documentos:
        fila = [
            ESTADO_ETIQUETAS_CONCILIACION.get(documento.estado, documento.estado),
            documento.tipo_doc_desc or documento.tipo_doc,
            documento.folio,
            documento.mes_contable_texto,
            documento.iva_mayor,
            documento.total_mayor,
            MAYOR_ETIQUETAS.get(documento.mayor_estado, ""),
            documento.mes_mayor_texto,
            documento.diferencia_descrita or "",
            documento.fecha or "",
            documento.rut_sii or "",
            documento.contraparte_sii or "",
            documento.rut_defontana or "",
            documento.contraparte_defontana or "",
        ]
        fila += [getattr(documento, campo) or 0 for campo, _e in COLUMNAS_MONTO_CONCILIACION]
        filas.append(fila)

    etiqueta = "Compras" if clave == "compra" else "Ventas"
    periodo = f"{_nombre_de_mes(conciliacion.mes)} {conciliacion.anio}"
    return responder_excel(
        f"conciliacion-sii-{clave}-{conciliacion.anio}-{conciliacion.mes:02d}",
        f"Conciliación SII / Defontana — {etiqueta}",
        columnas,
        filas,
        periodo,
    )


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>/<int:documento_id>/aceptar", methods=["POST"])
@require_permission("contabilidad", "editar")
def aceptar_diferencia_conciliacion_sii(conciliacion_id, clave, documento_id):
    """Da por buena la diferencia de un documento, o deshace esa decisión.

    No cambia ningún monto ni oculta la fila: sólo deja constancia de que
    alguien la revisó y decidió que está bien, y la saca de lo pendiente. El
    caso típico es el combustible, donde el impuesto específico hace que el
    neto del SII y el de Defontana nunca calcen.
    """
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)
    if not AccionForm().validate_on_submit():
        abort(400)

    if conciliacion.cerrado:
        flash(
            f"{_etiqueta_periodo(conciliacion)} está cerrado. Reábrelo para cambiar algo.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    documento = ConciliacionSiiDocumento.query.filter_by(
        id=documento_id, libro_id=libro.id
    ).first_or_404()

    if documento.aceptado:
        documento.aceptado = False
        documento.motivo_aceptacion = None
        documento.aceptado_por_id = None
        documento.aceptado_en = None
        mensaje = f"El documento {documento.tipo_doc}/{documento.folio} vuelve a contarse como pendiente."
    elif documento.estado == "coincide":
        flash("Ese documento ya cuadra: no hay diferencia que aceptar.", "warning")
        return redirect(_volver_al_libro(conciliacion, clave))
    else:
        motivo = (request.form.get("motivo") or "").strip() or MOTIVO_HABITUAL
        documento.aceptado = True
        documento.motivo_aceptacion = motivo[:200]
        documento.aceptado_por_id = current_user.id
        documento.aceptado_en = datetime.now(timezone.utc)
        mensaje = f"Diferencia aceptada en {documento.tipo_doc}/{documento.folio}: {motivo}."

    _recontar_resueltos(libro)
    db.session.commit()
    flash(mensaje, "success")
    return redirect(_volver_al_libro(conciliacion, clave))


def _recontar_resueltos(libro):
    """Cuántos documentos ya no están pendientes, y por cuál de las dos razones.

    Los dos grupos no se pisan: un documento aceptado y además anotado en otro
    mes se cuenta una sola vez, o el mes quedaría con menos pendientes de los
    que tiene.
    """
    sin_cuadrar = [d for d in libro.documentos if d.estado != "coincide"]
    libro.n_aceptados = sum(1 for d in sin_cuadrar if d.aceptado)
    libro.n_otro_mes = sum(1 for d in sin_cuadrar if d.mes_contable and not d.aceptado)


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>/<int:documento_id>/mes-contable", methods=["POST"])
@require_permission("contabilidad", "editar")
def mes_contable_conciliacion_sii(conciliacion_id, clave, documento_id):
    """Anota en qué mes quedó contabilizado el documento, o borra esa nota.

    En Defontana el libro en que cae un documento lo decide su "fecha
    contable", que es otro campo que la fecha del documento. Si esa fecha queda
    en el mes equivocado, el documento aparece en un período y falta en el otro
    sin que ninguno de los dos sistemas esté mal: el SII lo informa en
    noviembre y el libro de Defontana lo tiene en octubre.

    Anotarlo no cambia ningún monto ni esconde la fila: deja dicho dónde está
    el documento y lo saca de lo pendiente de este mes.
    """
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)
    if not AccionForm().validate_on_submit():
        abort(400)

    if conciliacion.cerrado:
        flash(
            f"{_etiqueta_periodo(conciliacion)} está cerrado. Reábrelo para cambiar algo.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    documento = ConciliacionSiiDocumento.query.filter_by(
        id=documento_id, libro_id=libro.id
    ).first_or_404()

    mes = _mes_valido(request.form.get("mes"))
    if mes is None:
        documento.mes_contable = None
        documento.mes_contable_por_id = None
        documento.mes_contable_en = None
        mensaje = (f"Se quitó la nota del mes contable en {documento.tipo_doc}/{documento.folio}: "
                   "vuelve a contarse como pendiente.")
    else:
        documento.mes_contable = mes
        documento.mes_contable_por_id = current_user.id
        documento.mes_contable_en = datetime.now(timezone.utc)
        mensaje = (f"{documento.tipo_doc}/{documento.folio} queda como contabilizado en "
                   f"{documento.mes_contable_texto}.")

    _recontar_resueltos(libro)
    db.session.commit()
    flash(mensaje, "success")
    return redirect(_volver_al_libro(conciliacion, clave))


def _mes_valido(valor):
    """"2025-10" tal como lo manda un <input type="month">, o None para quitarlo.

    Se valida acá y no en el modelo porque lo que llega es texto de un
    formulario: un mes inventado —"2025-13"— dejaría una nota que después no se
    puede ni leer ni ordenar.
    """
    texto = (valor or "").strip()
    if not texto:
        return None
    partes = texto.split("-")
    if len(partes) != 2 or not partes[0].isdigit() or not partes[1].isdigit():
        return None
    anio, mes = int(partes[0]), int(partes[1])
    if not (2000 <= anio <= 2100) or not (1 <= mes <= 12):
        return None
    return f"{anio:04d}-{mes:02d}"


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>/mayor", methods=["POST"])
@require_permission("contabilidad", "editar")
def cargar_mayor_conciliacion_sii(conciliacion_id, clave):
    """Cruza el libro con el Libro Mayor: dónde quedó contabilizado cada documento.

    El mayor dice en qué cuentas quedó cada factura: el IVA en la cuenta de IVA
    y el total en la de proveedores (o clientes, en ventas). Si esos dos calzan
    con lo que informa el libro, el neto quedó bien contabilizado, porque
    neto = total − IVA.

    Se suben las dos cuentas juntas —una trae el IVA y la otra el total—, y se
    guarda lo que el mayor dice de cada documento. No cambia ningún monto del
    cruce: agrega una tercera columna de verdad.
    """
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)
    if not AccionForm().validate_on_submit():
        abort(400)

    if conciliacion.cerrado:
        flash(
            f"{_etiqueta_periodo(conciliacion)} está cerrado. Reábrelo para cambiar algo.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    archivos = [a for a in request.files.getlist("mayor") if a and a.filename]
    if not archivos:
        flash(
            "Elige los dos Libros Mayores a la vez: el de la cuenta de IVA y el de "
            "proveedores o clientes. Son dos archivos distintos.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    try:
        mayores = [cuenta for a in archivos for cuenta in leer_cuentas_mayor(a)]
    except ArchivoInvalido as error:
        flash(str(error), "danger")
        return redirect(_volver_al_libro(conciliacion, clave))

    if not any(cuenta["documentos"] for cuenta in mayores):
        flash(
            "El Libro Mayor no trae líneas con documento. Descárgalo de la cuenta de IVA "
            "y de la de proveedores o clientes, que son las que nombran cada factura.",
            "danger",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    mayor = juntar_mayores(mayores)
    if not mayor["iva"] or not mayor["total"]:
        # Son dos mayores distintos, uno por cuenta, y van los dos en la misma
        # subida: el cruce no guarda nada a medias, así que con uno solo no se
        # puede completar después.
        traido, falta = (("la cuenta de IVA", "la de proveedores o clientes")
                         if mayor["iva"] else
                         ("la cuenta de proveedores o clientes", "la de IVA"))
        flash(
            f"Subiste {traido} y falta {falta}. Son dos mayores distintos y van los dos "
            "a la vez, porque el IVA sale de uno y el total del otro: vuelve a elegir, "
            "marcando los dos archivos en el mismo cuadro.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    for documento in libro.documentos:
        visto = comparar_con_mayor(_documento_como_dict(documento), mayor)
        documento.iva_mayor = visto["iva_mayor"]
        documento.total_mayor = visto["total_mayor"]
        documento.mayor_estado = visto["estado"]
        documento.mes_mayor = visto["mes_mayor"]

    libro.mayor_cuentas = ", ".join(c["nombre"] for c in mayor["cuentas"])[:255]
    libro.mayor_cargado_en = datetime.now(timezone.utc)
    libro.n_mayor_dif = sum(
        1 for d in libro.documentos if d.mayor_estado and d.mayor_estado.startswith("dif")
    )
    db.session.commit()

    cuadran = sum(1 for d in libro.documentos if d.mayor_estado == "cuadra")
    flash(
        f"Libro Mayor cruzado con {libro.etiqueta.lower()} de {_etiqueta_periodo(conciliacion)}: "
        f"{cuadran} documentos cuadran, {libro.n_mayor_dif} no.",
        "success",
    )
    return redirect(_volver_al_libro(conciliacion, clave))


def _documento_como_dict(documento) -> dict:
    """Lo que comparar_con_mayor necesita, sin que el módulo sepa del modelo."""
    return {
        "folio": documento.folio,
        "estado": documento.estado,
        "rut_sii": documento.rut_sii,
        "rut_defontana": documento.rut_defontana,
        "iva_sii": documento.iva_sii,
        "iva_defontana": documento.iva_defontana,
        "total_sii": documento.total_sii,
        "total_defontana": documento.total_defontana,
    }


@bp.route("/conciliacion-sii/<int:conciliacion_id>/<clave>/recalcular", methods=["POST"])
@require_permission("contabilidad", "editar")
def recalcular_libro_conciliacion_sii(conciliacion_id, clave):
    """Vuelve a cruzar el libro con lo que ya está guardado, sin pedir archivos.

    El cruce guarda su veredicto en el momento de cargar los archivos, así que
    cuando se corrige una regla de comparación los meses ya cargados siguen
    mostrando la evaluación vieja. Hasta ahora la única salida era volver a
    subir los dos archivos de cada mes.

    No se inventa nada: la fila guardada tiene las dos versiones completas de
    cada documento, que es exactamente lo que necesita el cruce. Lo que cambia
    es sólo cómo se comparan.
    """
    if clave not in ("compra", "venta"):
        abort(404)
    conciliacion = _conciliacion_or_404(conciliacion_id)
    libro = _libro_or_404(conciliacion, clave)
    if not AccionForm().validate_on_submit():
        abort(400)

    if conciliacion.cerrado:
        flash(
            f"{_etiqueta_periodo(conciliacion)} está cerrado. Reábrelo para recalcularlo.",
            "warning",
        )
        return redirect(_volver_al_libro(conciliacion, clave))

    antes = {d.llave: d.estado for d in libro.documentos}
    documentos_sii, documentos_defo = separar_por_sistema(libro.documentos)
    resultado = cruzar(documentos_sii, documentos_defo, clave)
    _guardar_cruce(
        conciliacion, clave, resultado,
        libro.archivo_sii, libro.archivo_defontana, es_carga=False,
    )
    db.session.commit()

    cambiados = sum(
        1 for fila in resultado["filas"]
        if antes.get((fila["tipo_doc"], fila["folio"])) not in (None, fila["estado"])
    )
    if cambiados:
        cuantos = (
            "1 documento cambió de estado" if cambiados == 1
            else f"{cambiados} documentos cambiaron de estado"
        )
        flash(
            f"{libro.etiqueta} de {_etiqueta_periodo(conciliacion)} recalculado: {cuantos}.",
            "success",
        )
    else:
        flash(
            f"{libro.etiqueta} de {_etiqueta_periodo(conciliacion)} recalculado: "
            "ningún documento cambió de estado.",
            "info",
        )
    return redirect(_volver_al_libro(conciliacion, clave))


def _volver_al_libro(conciliacion, clave):
    """Vuelve a la misma pantalla conservando búsqueda y filtros."""
    argumentos = {k: v for k, v in request.args.items() if k in ("q", "filtro", "tipo")}
    return url_for(
        "contabilidad.ver_libro_conciliacion_sii",
        conciliacion_id=conciliacion.id, clave=clave, **argumentos,
    )


@bp.route("/conciliacion-sii/<int:conciliacion_id>/estado", methods=["POST"])
@require_permission("contabilidad", "editar")
def cambiar_estado_conciliacion_sii(conciliacion_id):
    """Cierra el período o lo reabre.

    Cerrar es la forma de decir "este mes ya está revisado". Reabrir es lo que
    protege: si cualquiera pudiera hacerlo, cerrar no serviría de nada.
    """
    conciliacion = _conciliacion_or_404(conciliacion_id)
    if not AccionForm().validate_on_submit():
        abort(400)

    nuevo = request.form.get("estado")
    if nuevo not in ("abierto", "cerrado"):
        abort(400)
    if conciliacion.cerrado and not current_user.es_superadmin:
        flash("Solo un superadmin puede reabrir un período cerrado.", "warning")
        return redirect(url_for("contabilidad.conciliacion_sii"))

    conciliacion.estado = nuevo
    if nuevo == "cerrado":
        conciliacion.cerrado_en = datetime.now(timezone.utc)
        conciliacion.cerrado_por_id = current_user.id
        mensaje = (f"{_etiqueta_periodo(conciliacion)} quedó cerrado: ya no se puede "
                   "cargar ni modificar sin reabrirlo.")
    else:
        conciliacion.cerrado_en = None
        conciliacion.cerrado_por_id = None
        mensaje = f"{_etiqueta_periodo(conciliacion)} vuelve a estar abierto."

    db.session.commit()
    flash(mensaje, "success")
    return redirect(url_for("contabilidad.conciliacion_sii"))


@bp.route("/conciliacion-sii/<int:conciliacion_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_conciliacion_sii(conciliacion_id):
    conciliacion = _conciliacion_or_404(conciliacion_id)
    if not AccionForm().validate_on_submit():
        abort(400)
    if _conciliacion_bloqueada(conciliacion):
        flash("Este período está cerrado. Solo un superadmin puede eliminarlo.", "warning")
        return redirect(url_for("contabilidad.conciliacion_sii"))
    etiqueta = _etiqueta_periodo(conciliacion)
    db.session.delete(conciliacion)
    db.session.commit()
    flash(f"Se eliminó la conciliación de {etiqueta}.", "success")
    return redirect(url_for("contabilidad.conciliacion_sii"))


# --- Reversas de una provisión ---------------------------------------------
#
# Una provisión se reversa a veces en partes, en meses distintos y con un
# comprobante cada una. Antes cabía una sola y el mes se escribía a mano
# ("may-26 y jun-26"), con lo que el monto de cada mes se perdía.

MES_REVERSA = re.compile(r"^(?:(\d{4})[.\-/ ]?(\d{1,2})|(\d{1,2})[.\-/ ](\d{4}))$")
# "may-26", "mayo 2026": es como viene escrito en la planilla de la que salió
# esto, así que tiene que entenderse igual que la forma con números.
MES_CON_NOMBRE = re.compile(r"^([^\W\d_]{3,12})[.\-/ ]+(\d{2}|\d{4})$", re.UNICODE)


def mes_normalizado(texto: str) -> str:
    """El mes escrito como AAAAMM, que es como se ordena y se agrupa.

    Se escribe de muchas formas —"09.2026", "2026-09", "9/2026", "may-26"— y
    todas son el mismo mes. Sin normalizar, la vista por mes abriría una
    columna por cada forma de escribirlo. Lo que no se entiende se guarda tal
    cual: es preferible una columna rara a perder el dato, y en lo que ya está
    cargado hay casillas como "may-26 y jun-26" que son justamente lo que este
    cambio viene a reemplazar.
    """
    limpio = " ".join(str(texto or "").split())
    numeros = MES_REVERSA.match(limpio)
    if numeros:
        anio, mes = ((numeros.group(1), numeros.group(2)) if numeros.group(1)
                     else (numeros.group(4), numeros.group(3)))
        return _mes_como_aaaamm(anio, mes) or limpio[:60]
    con_nombre = MES_CON_NOMBRE.match(limpio)
    if con_nombre:
        return (_mes_como_aaaamm(con_nombre.group(2), numero_de_mes(con_nombre.group(1)))
                or limpio[:60])
    return limpio[:60]


def _mes_como_aaaamm(anio, mes) -> str:
    """AAAAMM, con el año de dos dígitos entendido como de este siglo.

    Devuelve "" si no es un mes de verdad: un "202613" guardado como si fuera
    un mes abriría una columna que no corresponde a ninguno, y es mejor
    dejarlo tal como se escribió.
    """
    if not mes:
        return ""
    anio, mes = int(anio), int(mes)
    if anio < 100:
        anio += 2000
    if not 1 <= mes <= 12:
        return ""
    return f"{anio:04d}{mes:02d}"


def mes_reversa_legible(texto) -> str:
    """'202605' -> 'may-26', como se lee el mes en toda la planilla.

    Lo que no sea un mes reconocible se muestra tal cual, sin inventarle una
    fecha: es el caso de lo que venía escrito a mano.
    """
    limpio = str(texto or "").strip()
    if len(limpio) == 6 and limpio.isdigit() and 1 <= int(limpio[4:]) <= 12:
        return mes_legible(date(int(limpio[:4]), int(limpio[4:]), 1))
    return limpio


def _provision_de(provision_id):
    return _query_base().filter_by(id=provision_id).first_or_404()


@bp.route("/provision-ingresos/<int:provision_id>/reversa", methods=["POST"])
@require_permission("contabilidad", "editar")
def agregar_reversa_provision(provision_id):
    """Agrega una reversa a la provisión. Se suman, no se reemplazan."""
    if not AccionForm().validate_on_submit():
        abort(400)

    linea = _provision_de(provision_id)
    monto = _parse_entero(request.form.get("monto"))
    if not monto:
        flash("Escribe el monto de la reversa.", "warning")
        return redirect(url_for("contabilidad.provision_ingresos", **request.args))
    if _linea_cerrada(linea):
        # Ya está reversada por completo: una reversa más la dejaría reversada
        # por sobre lo provisionado. Si lo que hay que arreglar es una reversa
        # mal cargada, se elimina esa —lo hace un admin— y se vuelve a cargar.
        flash(
            f"La línea {linea.cbte_prov}/{linea.ot} ya está reversada por completo "
            f"({format_clp(linea.reversado)} de {format_clp(linea.monto_provision)}): "
            "no se le puede agregar otra reversa. Si alguna está mal cargada, "
            "elimínala primero y vuelve a agregarla.",
            "danger",
        )
        return redirect(url_for("contabilidad.provision_ingresos", **request.args))

    linea.reversas.append(ReversaProvision(
        monto=monto,
        mes=mes_normalizado(request.form.get("mes")) or None,
        comprobante=(request.form.get("comprobante") or "").strip()[:60] or None,
        nota=(request.form.get("nota") or "").strip() or None,
        creado_por_id=current_user.id,
    ))
    linea.saldo = _saldo_de(linea)
    db.session.commit()

    aviso = (f"Reversa de {format_clp(monto)} agregada a {linea.cbte_prov}/{linea.ot}. "
             f"Lleva {format_clp(linea.reversado)} reversado de {format_clp(linea.monto_provision)}.")
    if linea.reversado_de_mas:
        # No se impide —puede ser un monto mal tecleado que se corrige con la
        # siguiente— pero no puede pasar callado.
        flash(aviso + f" Quedó reversada {format_clp(linea.reversado_de_mas)} POR SOBRE lo provisionado.",
              "danger")
    else:
        flash(aviso, "success")
    return redirect(url_for("contabilidad.provision_ingresos", **request.args))


@bp.route("/provision-ingresos/reversa/<int:reversa_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_reversa_provision(reversa_id):
    """Borra una reversa. Sólo admin: cambia el saldo de una provisión."""
    if not current_user.es_admin_o_superior:
        abort(403)
    if not AccionForm().validate_on_submit():
        abort(400)

    reversa = (
        ReversaProvision.query.join(ProvisionIngreso)
        .filter(ReversaProvision.id == reversa_id, ProvisionIngreso.empresa_id == _empresa_id())
        .first_or_404()
    )
    linea, monto = reversa.provision, reversa.monto
    # Se saca de la colección, no con session.delete: así la línea deja de
    # verla en el acto y el saldo se recalcula sobre lo que queda. Borrándola
    # por separado, la colección en memoria seguía trayéndola y el saldo
    # quedaba como si la reversa siguiera ahí.
    linea.reversas.remove(reversa)
    linea.saldo = _saldo_de(linea)
    db.session.commit()
    flash(f"Reversa de {format_clp(monto)} eliminada de {linea.cbte_prov}/{linea.ot}.", "success")
    return redirect(url_for("contabilidad.provision_ingresos", **request.args))


@bp.route("/provision-ingresos/por-mes")
@require_permission("contabilidad", "ver")
def provision_reversas_por_mes():
    """Las reversas vistas como las mira contabilidad: una columna por mes.

    Es la misma información de la pantalla principal, puesta como la planilla
    que se usaba antes: cada provisión en una fila, cada mes de reversa en una
    columna, el monto en la celda que cruza las dos, y el total a la derecha.
    Así se ve de un vistazo en qué meses se fue reversando algo que se partió.
    """
    lineas = _filtrar_por_mes_reversa(
        _aplicar_filtros(_query_base(), request.args)
        .order_by(ProvisionIngreso.mes_ano.desc(), ProvisionIngreso.cbte_prov, ProvisionIngreso.ot)
        .all(),
        request.args,
    )
    # Se agrupa por el mes normalizado y no por el texto guardado: lo que se
    # cargó antes de este cambio trae "05.2026" y lo nuevo "202605", y son el
    # mismo mes. Agrupar por el texto abriría dos columnas para uno.
    filas = []
    for linea in lineas:
        por_mes = {}
        sin_mes = 0
        for reversa in linea.reversas:
            mes = mes_normalizado(reversa.mes)
            if not mes:
                # Sin mes anotado no cabe en ninguna columna, y perderla haría
                # que el total de la fila no cuadre con el de la pantalla.
                sin_mes += reversa.monto or 0
                continue
            casilla = por_mes.setdefault(mes, {"monto": 0, "comprobantes": [], "notas": []})
            casilla["monto"] += reversa.monto or 0
            if reversa.comprobante:
                casilla["comprobantes"].append(reversa.comprobante)
            if reversa.nota:
                casilla["notas"].append(reversa.nota)
        filas.append({"linea": linea, "por_mes": por_mes, "sin_mes": sin_mes})

    # Sólo los meses que de verdad tienen algo: una columna por cada mes del
    # calendario dejaría la tabla llena de guiones.
    meses = sorted({m for f in filas for m in f["por_mes"]})

    return render_template(
        "contabilidad/provision_por_mes.html",
        filas=filas,
        meses=meses,
        totales_mes={m: sum(f["por_mes"].get(m, {}).get("monto", 0) for f in filas) for m in meses},
        total_sin_mes=sum(f["sin_mes"] for f in filas),
        total_provision=sum(f["linea"].monto_provision or 0 for f in filas),
        total_reversado=sum(f["linea"].reversado for f in filas),
        total_saldo=sum(f["linea"].saldo or 0 for f in filas),
        estado_actual=estado_filtrado(request.args),
        meses_filtro=_meses_disponibles(),
        meses_reversa=_meses_de_reversa_disponibles(),
        anios=_anios_disponibles(),
        filtros=request.args,
        nombre_mes=nombre_mes,
        mes_legible=mes_legible,
        mes_reversa_legible=mes_reversa_legible,
    )


# --- F29: la propuesta con el Libro Mayor ---------------------------------
#
# El formulario se llena con lo que las cuentas de impuestos movieron en el
# mes, y eso está en el mayor. Las cuentas se van subiendo de a una —el mayor
# se baja de Defontana cuenta por cuenta— y se quedan guardadas, así que la
# propuesta se va completando a medida que se suben.


def _cuentas_del_mes(mes):
    """Las cuentas cargadas, con lo que movieron en ese mes."""
    cuentas = []
    for cuenta in F29Cuenta.query.order_by(F29Cuenta.nombre).all():
        movimientos = [
            {"tipo": m.tipo, "debe": m.debe, "haber": m.haber,
             "lineas": m.lineas, "documentos": m.documentos}
            for m in cuenta.movimientos if m.mes == mes
        ]
        cuentas.append({
            "id": cuenta.id,
            "cuenta": cuenta.cuenta,
            "nombre": cuenta.nombre,
            "concepto": cuenta.concepto,
            "signo": cuenta.signo,
            "movimientos": movimientos,
        })
    return cuentas


def _documentos_por_codigo(propuesta, mes) -> dict:
    """Los documentos que forman cada código, para poder desplegarlos."""
    del_mes = _documentos_del_mes(mes)
    por_codigo = {}
    for linea in propuesta["lineas"]:
        tipos = {d["tipo"] for d in linea.get("detalle", ()) if d.get("tipo")}
        documentos = [d for tipo in tipos for d in del_mes.get(tipo, ())]
        if documentos:
            por_codigo[linea["codigo"]] = sorted(
                documentos, key=lambda d: -abs(d.monto or 0)
            )
    return por_codigo


def _mes_f29_texto(mes) -> str:
    """"2026-09" escrito como se lee: "septiembre 2026"."""
    try:
        anio, numero = str(mes).split("-")
        return f"{MESES_NOMBRES[int(numero) - 1]} {anio}"
    except (ValueError, IndexError):
        return str(mes or "")


def _documentos_del_mes(mes, tipos=None):
    """Los documentos del mayor de ese mes, agrupados por tipo de asiento.

    Es lo que hay que mirar cuando un código no calza: en julio de 2026 la
    diferencia del código 502 resultó ser una sola factura, la 5804.
    """
    consulta = F29Documento.query.filter_by(mes=mes)
    if tipos:
        consulta = consulta.filter(F29Documento.tipo.in_(list(tipos)))
    por_tipo = {}
    for documento in consulta.order_by(F29Documento.folio).all():
        por_tipo.setdefault(documento.tipo, []).append(documento)
    return por_tipo


def _meses_del_f29():
    filas = db.session.query(F29Movimiento.mes).distinct().all()
    return sorted((f[0] for f in filas), reverse=True)


CODIGOS_F29_LEIBLES = set(GLOSAS_F29) | set(CODIGOS_INFORMATIVOS)


def _meses_con_algo():
    """Los meses que tienen movimiento cargado o un formulario presentado."""
    declarados = [d[0] for d in db.session.query(F29Declarado.mes).distinct().all()]
    return sorted(set(_meses_del_f29()) | set(declarados), reverse=True)


VISTAS_F29 = ("propuesta", "comparacion", "detalle", "archivos")


def _meses_por_anio(meses):
    """Los meses agrupados por año, del más nuevo al más viejo.

    Una lista plana de "2026-10" se vuelve ilegible en cuanto hay más de un
    año, y los años van a ir sumándose.
    """
    anios = {}
    for mes in meses:
        anio, numero = mes.split("-")
        anios.setdefault(anio, []).append((mes, MESES_NOMBRES[int(numero) - 1]))
    return [
        (anio, sorted(anios[anio], reverse=True))
        for anio in sorted(anios, reverse=True)
    ]


@bp.route("/f29")
@require_permission("contabilidad", "ver")
def f29():
    meses = _meses_con_algo()
    mes = request.args.get("mes") or (meses[0] if meses else "")
    cuentas = _cuentas_del_mes(mes) if mes else []
    propuesta = propuesta_f29(cuentas) if mes else None
    declarado = F29Declarado.query.filter_by(mes=mes).first() if mes else None
    cargadas = F29Cuenta.query.order_by(F29Cuenta.nombre).all()

    vista = request.args.get("vista")
    if vista not in VISTAS_F29:
        # Sin nada cargado no hay nada que proponer: lo primero es subir los
        # archivos, así que ahí se entra.
        vista = "propuesta" if cargadas else "archivos"

    return render_template(
        "contabilidad/f29.html",
        cargadas=cargadas,
        vista=vista,
        vistas=VISTAS_F29,
        meses=meses,
        meses_por_anio=_meses_por_anio(meses),
        mes=mes,
        mes_texto=_mes_f29_texto(mes),
        propuesta=propuesta,
        declarado=declarado,
        comparacion=(comparar_con_declarado(propuesta["lineas"], declarado.por_codigo)
                     if propuesta and declarado else None),
        documentos_por_codigo=_documentos_por_codigo(propuesta, mes) if propuesta else {},
        declarados=F29Declarado.query.order_by(F29Declarado.mes.desc()).all(),
        cuentas=cuentas,
        conceptos=CONCEPTOS_F29,
        accion=AccionForm(),
    )


@bp.route("/f29/declarado", methods=["POST"])
@require_permission("contabilidad", "editar")
def cargar_declarado_f29():
    """Guarda uno o varios F29 presentados, leídos de su PDF.

    Se guarda uno por mes y el período lo dice el propio formulario, así que
    no hay que elegirlo: volver a subir el de un mes reemplaza al anterior,
    que es lo que pasa cuando se rectifica.
    """
    archivos = [a for a in request.files.getlist("f29") if a and a.filename]
    if not archivos:
        flash("Elige al menos un F29 en PDF.", "warning")
        return redirect(url_for("contabilidad.f29", **request.args))

    leidos = []
    for archivo in archivos:
        try:
            leidos.append((archivo.filename, leer_f29_pdf(archivo, CODIGOS_F29_LEIBLES)))
        except ArchivoInvalido as error:
            flash(f"{archivo.filename}: {error}", "danger")
            return redirect(url_for("contabilidad.f29", **request.args))

    meses = []
    for nombre, leido in leidos:
        declarado = F29Declarado.query.filter_by(mes=leido["mes"]).first()
        if declarado is None:
            declarado = F29Declarado(mes=leido["mes"])
            db.session.add(declarado)
        else:
            declarado.codigos.clear()
            db.session.flush()
        declarado.folio = (leido["folio"] or "")[:30]
        declarado.archivo = nombre[:255]
        declarado.cargado_en = datetime.now(timezone.utc)
        declarado.cargado_por_id = getattr(current_user, "id", None)
        for codigo, valor in leido["codigos"].items():
            declarado.codigos.append(F29DeclaradoCodigo(codigo=codigo, valor=valor))
        meses.append(leido["mes"])

    db.session.commit()
    flash(
        "F29 cargado: " + ", ".join(_mes_f29_texto(m) for m in meses) + ".",
        "success",
    )
    argumentos = dict(request.args)
    argumentos["mes"] = meses[0]
    return redirect(url_for("contabilidad.f29", **argumentos))


@bp.route("/f29/declarado/<int:declarado_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_declarado_f29(declarado_id):
    declarado = db.session.get(F29Declarado, declarado_id)
    if declarado is None:
        abort(404)
    mes = declarado.mes
    db.session.delete(declarado)
    db.session.commit()
    flash(f"Se quitó el F29 de {_mes_f29_texto(mes)}.", "success")
    return redirect(url_for("contabilidad.f29", **request.args))


@bp.route("/f29/cargar", methods=["POST"])
@require_permission("contabilidad", "editar")
def cargar_f29():
    """Guarda una o varias cuentas del Libro Mayor para armar el F29.

    Lo que ya estaba cargado se queda: subir la cuenta de IVA crédito no borra
    la de IVA débito. Volver a subir la misma cuenta reemplaza sus
    movimientos, porque el mayor es una foto de la contabilidad y la de hoy
    manda sobre la de ayer.
    """
    archivos = [a for a in request.files.getlist("mayor") if a and a.filename]
    if not archivos:
        flash("Elige al menos un Libro Mayor.", "warning")
        return redirect(url_for("contabilidad.f29", **request.args))

    try:
        leidas = [(a.filename, c) for a in archivos
                  for c in leer_cuentas_contables(a, a.filename)]
    except ArchivoInvalido as error:
        flash(str(error), "danger")
        return redirect(url_for("contabilidad.f29", **request.args))

    nuevas, actualizadas, sin_concepto = 0, 0, []
    for archivo, leida in leidas:
        cuenta = F29Cuenta.query.filter_by(cuenta=leida["cuenta"]).first()
        if cuenta is None:
            cuenta = F29Cuenta(cuenta=leida["cuenta"], cargas=0)
            db.session.add(cuenta)
            nuevas += 1
        else:
            actualizadas += 1
            # Primero se borran los movimientos de la carga anterior y recién
            # después se insertan los nuevos: si no, los dos juegos chocan en
            # la misma base.
            cuenta.movimientos.clear()
            cuenta.documentos.clear()
            db.session.flush()

        cuenta.nombre = leida["nombre"][:120]
        cuenta.concepto = concepto_de_cuenta(leida["nombre"])
        cuenta.signo = leida["signo"]
        cuenta.archivo = archivo[:255]
        cuenta.cargas = (cuenta.cargas or 0) + 1
        cuenta.cargado_en = datetime.now(timezone.utc)
        cuenta.cargado_por_id = getattr(current_user, "id", None)
        cuenta.lineas = sum(m["lineas"] for m in leida["movimientos"].values())
        for (mes, tipo), movimiento in leida["movimientos"].items():
            cuenta.movimientos.append(F29Movimiento(
                mes=mes, tipo=(tipo or "")[:40],
                debe=movimiento["debe"], haber=movimiento["haber"],
                lineas=movimiento["lineas"], documentos=movimiento["documentos"],
            ))
        for documento in leida.get("detalle", {}).values():
            cuenta.documentos.append(F29Documento(
                mes=documento["mes"], tipo=(documento["tipo"] or "")[:40],
                folio=documento["folio"][:40], rut=documento["rut"][:20],
                glosa=documento["glosa"], monto=documento["monto"],
                lineas=documento["lineas"],
            ))
        if not cuenta.concepto:
            sin_concepto.append(cuenta.nombre)

    db.session.commit()

    partes = []
    if nuevas:
        partes.append(f"{nuevas} cuenta(s) nueva(s)")
    if actualizadas:
        partes.append(f"{actualizadas} actualizada(s)")
    flash("Libro Mayor cargado: " + " y ".join(partes) + ".", "success")
    if sin_concepto:
        flash(
            "No se reconoció a qué parte del F29 aporta: " + ", ".join(sin_concepto) +
            ". Queda cargada igual, con su movimiento a la vista.",
            "warning",
        )
    return redirect(url_for("contabilidad.f29", **request.args))


@bp.route("/f29/<int:cuenta_id>/eliminar", methods=["POST"])
@require_permission("contabilidad", "editar")
def eliminar_cuenta_f29(cuenta_id):
    cuenta = db.session.get(F29Cuenta, cuenta_id)
    if cuenta is None:
        abort(404)
    nombre = cuenta.nombre
    db.session.delete(cuenta)
    db.session.commit()
    flash(f"Se quitó {nombre} de la propuesta del F29.", "success")
    return redirect(url_for("contabilidad.f29", **request.args))


@bp.route("/f29/propuesta.xlsx")
@require_permission("contabilidad", "ver")
def exportar_f29():
    """El informe del mes: el mayor, la propuesta y lo declarado.

    Cuatro hojas, para poder seguir una diferencia de punta a punta: el
    formulario código por código, lo que movió cada cuenta, los documentos uno
    por uno y lo declarado en el F29.
    """
    mes = request.args.get("mes") or (_meses_del_f29() or [""])[0]
    cuentas = _cuentas_del_mes(mes) if mes else []
    propuesta = propuesta_f29(cuentas) if mes else {"lineas": [], "controles": []}
    declarado = F29Declarado.query.filter_by(mes=mes).first() if mes else None
    comparacion = (
        comparar_con_declarado(propuesta["lineas"], declarado.por_codigo)
        if declarado else None
    )
    etiqueta = _mes_f29_texto(mes) or "sin mes"

    # --- El formulario, con lo declarado al lado si está cargado ------
    columnas = [
        col("Código", ancho=10),
        col("Glosa", ancho=46),
        col("Propuesta", ancho=18, formato=CLP),
    ]
    if comparacion:
        columnas += [
            col("Declarado", ancho=18, formato=CLP),
            col("Diferencia", ancho=16, formato=CLP),
            col("Estado", ancho=14),
        ]
    columnas.append(col("Cuenta contable", ancho=42))

    por_codigo = {f["codigo"]: f for f in (comparacion or {}).get("filas", ())}
    filas = []
    for linea in propuesta["lineas"]:
        fila = [linea["codigo"], linea["glosa"], linea["valor"]]
        if comparacion:
            visto = por_codigo.get(linea["codigo"])
            fila += [
                visto["declarado"] if visto else None,
                visto["diferencia"] if visto else None,
                ESTADOS_COMPARACION_F29.get(visto["estado"], "") if visto else "",
            ]
        fila.append(linea["de"])
        filas.append(fila)

    hojas = [(f"F29 {etiqueta}", columnas, filas, "")]

    # --- Lo que movió cada cuenta ------------------------------------
    hojas.append((
        "Mayor por cuenta",
        [col("Cuenta", ancho=14), col("Nombre", ancho=30), col("Tipo", ancho=20),
         col("Debe", ancho=16, formato=CLP), col("Haber", ancho=16, formato=CLP),
         col("Líneas", ancho=10), col("Documentos", ancho=12)],
        [[c["cuenta"], c["nombre"], m["tipo"], m["debe"], m["haber"],
          m["lineas"], m["documentos"]]
         for c in cuentas for m in sorted(c["movimientos"], key=lambda x: x["tipo"] or "")],
        "",
    ))

    # --- Los documentos, uno por uno ---------------------------------
    documentos = [
        d for tipo in sorted(_documentos_del_mes(mes)) for d in _documentos_del_mes(mes)[tipo]
    ] if mes else []
    hojas.append((
        "Documentos del mayor",
        [col("Tipo", ancho=20), col("Folio", ancho=16), col("RUT", ancho=16),
         col("Glosa", ancho=60), col("Monto", ancho=18, formato=CLP)],
        [[d.tipo, d.folio, d.rut, d.glosa, d.monto] for d in documentos],
        "",
    ))

    # --- Lo declarado, tal como vino del F29 --------------------------
    if declarado:
        hojas.append((
            "Declarado en el F29",
            [col("Código", ancho=10), col("Glosa", ancho=46),
             col("Declarado", ancho=18, formato=CLP)],
            [[codigo, GLOSAS_F29.get(codigo) or CODIGOS_INFORMATIVOS.get(codigo, ""), valor]
             for codigo, valor in sorted(declarado.por_codigo.items())],
            f"Folio {declarado.folio}" if declarado.folio else "",
        ))

    return responder_excel_hojas(f"f29-{mes or 'sin-mes'}", hojas)