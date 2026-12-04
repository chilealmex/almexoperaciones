"""Los montos que la primera pasada a bigint dejó fuera

e1f4b7a92c36 agrandó 32 columnas de dinero buscándolas por su nombre: "clp",
"monto", "valor", "costo", "total", "precio", "pagado". Siete se escaparon
porque no se llaman así, y entre ellas están las peores:

    importacion_asiento_lineas.debe
    importacion_asiento_lineas.haber

Son los montos de los asientos de importación, de los más grandes del sistema.
La importación de 4.950.587.583 pesos que reventó el costeo habría reventado
también su asiento, con el mismo "integer out of range", sólo que en otra
pantalla y otro día.

Las otras cinco son ecomex, dif, costeo_diferencia, saldo_agencia y el saldo
de las provisiones de ingreso.

Lo que NO se toca son los contadores —cuántos artículos, cuántas diferencias—,
que no llegan a dos mil millones nunca.

La prueba que vigila esto ya existía y no lo vio: su lista de palabras no
tenía "debe" ni "haber". Se le agregaron, junto con la razón por la que una
heurística por nombre se queda corta cada vez que aparece una palabra nueva.

Revision ID: b8e2c05a71f9
Revises: d5c92f6a81b4
Create Date: 2026-12-04

"""
from alembic import op
import sqlalchemy as sa


revision = "b8e2c05a71f9"
down_revision = "d5c92f6a81b4"
branch_labels = None
depends_on = None


# (tabla, columna, admite nulo)
MONTOS = [
    ("importacion_asiento_lineas", "debe", False),
    ("importacion_asiento_lineas", "haber", False),
    ("importacion_asiento_lineas", "ecomex", True),
    ("importacion_asiento_lineas", "dif", True),
    ("importaciones", "costeo_diferencia", False),
    ("importaciones", "saldo_agencia", False),
    ("provisiones_ingreso", "saldo", False),
]


def _cambiar(tipo_nuevo, tipo_viejo):
    # SQLite no sabe de ALTER COLUMN TYPE y tampoco tiene el problema: sus
    # enteros son de 64 bits.
    if op.get_bind().dialect.name == "sqlite":
        return
    for tabla, columna, nulo in MONTOS:
        op.alter_column(tabla, columna, existing_type=tipo_viejo, type_=tipo_nuevo,
                        existing_nullable=nulo)


def upgrade():
    _cambiar(sa.BigInteger(), sa.Integer())


def downgrade():
    _cambiar(sa.Integer(), sa.BigInteger())
