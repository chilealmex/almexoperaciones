"""Que ningún monto en pesos quepa en un integer de PostgreSQL.

El integer de Postgres llega a 2.147.483.647. Un costeo de importación con un
Invoice de 4.950.587.583 pesos hizo reventar el guardado en producción con
"integer out of range", y la pantalla devolvió un error 500 sin guardar nada.

Esto no se ve corriendo las pruebas: SQLite guarda enteros de 64 bits sin
avisar, así que el mismo monto entra sin problema y la prueba pasa mientras el
servidor falla. Por eso lo que se mira acá no es el comportamiento sino **el
tipo declarado en el modelo**, que es lo que termina en la base de verdad.
"""

import sqlalchemy as sa

from app.extensions import db

# El techo del integer con signo de PostgreSQL.
TECHO_INTEGER = 2_147_483_647

# Estas no son plata: son cuentas de cosas. "Cuántos artículos tiene la toma" o
# "cuántas diferencias de monto hay en el libro" no llega a dos mil millones, y
# agrandarlas sólo ocuparía el doble sin comprar nada.
CONTADORES = {
    ("importaciones_inventario", "total_codigos"),
    ("tomas_inventario", "total_articulos"),
    ("tomas_inventario", "dif_costo"),
    ("tomas_inventario", "dif_stock"),
    ("tomas_inventario", "dif_unidad"),
    ("conciliacion_sii_libros", "n_dif_monto"),
    ("conciliacion_sii_libros", "n_dif_datos"),
    ("conciliacion_sii_libros", "n_mayor_dif"),
}

# Cómo se reconoce una columna de dinero por su nombre. Es una heurística, y a
# propósito: una columna nueva que se llame "monto_algo" entra sola en esta
# prueba sin que nadie se acuerde de agregarla a una lista.
# "debe", "haber", "saldo" y "ecomex" se agregaron después: la primera versión
# de esta lista no los tenía y dejó fuera los montos de los asientos de
# importación, que son de los más grandes del sistema. Una heurística por
# nombre se queda corta cada vez que aparece una palabra nueva; por eso la
# lista peca de amplia y lo que no es plata se saca a mano en CONTADORES, que
# es el error barato de los dos.
PALABRAS_DE_DINERO = ("clp", "monto", "valor", "costo", "total", "precio", "pagado",
                      "debe", "haber", "saldo", "ecomex", "dif")


def _columnas_de_dinero():
    for tabla in db.metadata.sorted_tables:
        for columna in tabla.columns:
            if columna.primary_key or columna.foreign_keys:
                continue
            if (tabla.name, columna.name) in CONTADORES:
                continue
            if any(p in columna.name.lower() for p in PALABRAS_DE_DINERO):
                yield tabla, columna


def test_ninguna_columna_de_dinero_cabe_en_un_integer(app):
    """La que falló en producción fue costeo_importacion_documentos.valor_clp,
    pero eran 32 repartidas en seis módulos."""
    with app.app_context():
        chicas = [
            f"{t.name}.{c.name}"
            for t, c in _columnas_de_dinero()
            if isinstance(c.type, sa.Integer) and not isinstance(c.type, sa.BigInteger)
        ]

    assert not chicas, (
        "Estas columnas guardan pesos y no pasan de "
        f"{TECHO_INTEGER:,}: " + ", ".join(sorted(chicas)) +
        ". Un monto mayor hace fallar el guardado con 'integer out of range'. "
        "Usa db.BigInteger, o agrégala a CONTADORES si de verdad no es dinero."
    )


def test_la_prueba_mira_las_columnas_que_fallaron(app):
    """Si la heurística dejara de reconocerlas, la prueba de arriba pasaría
    sola sin mirar nada y el error volvería sin que nadie se entere."""
    with app.app_context():
        nombres = {f"{t.name}.{c.name}" for t, c in _columnas_de_dinero()}

    assert "costeo_importacion_documentos.valor_clp" in nombres
    assert "costeo_importacion_productos.costo_total_clp" in nombres
    # Los montos de los asientos de importación, que la primera versión de la
    # heurística dejó fuera: son de los más grandes del sistema.
    assert "importacion_asiento_lineas.debe" in nombres
    assert "importacion_asiento_lineas.haber" in nombres
    assert len(nombres) >= 38


def test_un_monto_mayor_que_el_techo_se_guarda_entero(db, empresa):
    """El caso real: 4.950.587.583 pesos en un documento de costeo.

    Sobre SQLite esto pasaría igual aunque la columna fuera Integer —por eso
    existe la prueba de arriba—, pero deja escrito cuál era el monto y de dónde
    salió, que es lo que se pierde cuando sólo queda el tipo en el modelo.
    """
    from app.models.costeo_importacion import CosteoImportacion, CosteoImportacionDocumento

    costeo = CosteoImportacion(empresa_id=empresa.id, n_importacion="IMP-GRANDE")
    db.session.add(costeo)
    db.session.flush()
    documento = CosteoImportacionDocumento(
        costeo_id=costeo.id, rol="invoice_1", moneda="USD", valor_clp=4_950_587_583
    )
    db.session.add(documento)
    db.session.commit()

    db.session.refresh(documento)
    assert documento.valor_clp == 4_950_587_583
    assert documento.valor_clp > TECHO_INTEGER
