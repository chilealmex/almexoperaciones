"""Los montos en pesos pasan a bigint

El integer de PostgreSQL llega a 2.147.483.647. Un costeo de importación con un
Invoice de 4.950.587.583 pesos —poco más del doble— hacía reventar el guardado
con "integer out of range", y la pantalla devolvía un error 500 sin guardar
nada:

    UPDATE costeo_importacion_documentos SET valor_clp = 4950587583

No es un problema de esa columna sola: son 32 columnas de dinero repartidas en
seis módulos, todas con el mismo techo. La que falló primero fue la del costeo
porque ahí pasan los montos más grandes, pero `costo_total_clp` es una suma y
habría reventado antes con un par de facturas más.

No se ve en las pruebas porque corren sobre SQLite, que guarda enteros de 64
bits sin avisar. Por eso además de esta migración va una prueba que mira el
tipo declarado en el modelo y falla si alguna columna de dinero vuelve a
quedar en Integer.

Los contadores se quedan como están: "cuántos artículos" o "cuántas
diferencias" no llega a dos mil millones nunca.

Revision ID: e1f4b7a92c36
Revises: c4a81e5d9307
Create Date: 2026-12-02

"""
from alembic import op
import sqlalchemy as sa


revision = "e1f4b7a92c36"
down_revision = "c4a81e5d9307"
branch_labels = None
depends_on = None


# (tabla, columna, admite nulo)
MONTOS = [
    ("din_registros", "monto_doc_agencia", False),
    ("din_registros", "advalorem", False),
    ("din_registros", "total_pagado", False),
    ("importaciones", "monto", False),
    ("importaciones", "costeo_valor", False),
    ("provisiones_ingreso", "monto_provision", False),
    ("activos_fijos", "valor_compra", False),
    ("activos_fijos", "valor_residual", False),
    ("arriendos_entrada", "monto_periodo", False),
    ("contratos_cliente", "monto", False),
    ("costeo_importaciones", "din_monto_doc_agencia", True),
    ("costeo_importaciones", "din_advalorem_clp", True),
    ("costeo_importaciones", "din_total_pagado", True),
    ("importacion_grupo_meta", "saldo_anterior_monto", False),
    ("importacion_grupo_meta", "saldo_nuevo_monto", False),
    ("reversas_provision", "monto", False),
    ("arriendos_salida", "monto_periodo", False),
    ("costeo_importacion_documentos", "valor_clp", False),
    ("costeo_importacion_gastos_internos", "valor_clp", False),
    ("costeo_importacion_productos", "ad_valorem_manual_clp", True),
    ("costeo_importacion_productos", "exw_clp", False),
    ("costeo_importacion_productos", "crating_clp", False),
    ("costeo_importacion_productos", "flete_clp", False),
    ("costeo_importacion_productos", "seguro_clp", False),
    ("costeo_importacion_productos", "cif_clp", False),
    ("costeo_importacion_productos", "ad_valorem_clp", False),
    ("costeo_importacion_productos", "gastos_internos_clp", False),
    ("costeo_importacion_productos", "costo_total_clp", False),
    ("costeo_importacion_productos", "costo_unitario_inicial_clp", False),
    ("costeo_importacion_productos", "costo_unitario_final_clp", False),
    ("pagos_arriendo_entrada", "monto", False),
    ("facturacion_arriendo_salida", "monto", False),
]


def _cambiar(tipo_nuevo, tipo_viejo):
    # SQLite no sabe de ALTER COLUMN TYPE y además no tiene el problema: sus
    # enteros son de 64 bits. Se salta, igual que hacen las migraciones que ya
    # existen en el proyecto.
    if op.get_bind().dialect.name == "sqlite":
        return
    for tabla, columna, nulo in MONTOS:
        op.alter_column(tabla, columna, existing_type=tipo_viejo, type_=tipo_nuevo,
                        existing_nullable=nulo)


def upgrade():
    _cambiar(sa.BigInteger(), sa.Integer())


def downgrade():
    # Vuelve a integer. Si alguna fila ya tiene un monto que no cabe, Postgres
    # se niega, que es lo correcto: bajar la migración no puede truncar plata.
    _cambiar(sa.Integer(), sa.BigInteger())
