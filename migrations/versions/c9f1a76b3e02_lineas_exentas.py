"""La línea del asiento de factura de agencia puede ser exenta

El IVA CF del asiento se calcula como el 19% de las tres primeras líneas, y la
línea no se puede editar a mano porque es un campo calculado. Con una factura
de agencia que trae cargos exentos —o que es exenta entera— eso deja un IVA
que la factura no tiene, y no había forma de corregirlo desde la pantalla.

Ahora cada una de esas tres líneas se puede marcar exenta, y el 19% sale sólo
de las afectas. El proveedor nacional sigue llevando todo: lo afecto, lo
exento y el IVA.

Por omisión nada es exento, que es como venía funcionando: las importaciones
ya cargadas no cambian de monto.

Revision ID: c9f1a76b3e02
Revises: b8e2c05a71f9
Create Date: 2026-12-04

"""
from alembic import op
import sqlalchemy as sa


revision = "c9f1a76b3e02"
down_revision = "b8e2c05a71f9"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "importacion_asiento_lineas",
        sa.Column("exenta", sa.Boolean(), nullable=False, server_default=sa.false()),
    )


def downgrade():
    op.drop_column("importacion_asiento_lineas", "exenta")
