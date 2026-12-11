"""store per-event Instagram handle for gallery owner branding"""
from alembic import op
import sqlalchemy as sa


revision = "0007_gallery_instagram_handle"
down_revision = "0006_photo_strip"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "gallery_settings",
        sa.Column("instagram_handle", sa.String(length=30), nullable=False, server_default="cs.bxxm"),
    )


def downgrade():
    op.drop_column("gallery_settings", "instagram_handle")
