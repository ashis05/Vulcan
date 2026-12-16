"""Security hardening: quota function grants, alembic_version, buckets, global AI cap

- `increment_ai_usage` is SECURITY DEFINER and trusts `p_user`; only the backend
  (table owner) may execute it.
- `alembic_version` lives in the API-exposed `public` schema; lock it down.
- Photo buckets get a size limit and a JPEG-only allowlist, and are forced private.
- `ai_global_usage` counts every Gemini request across all users, per Pacific day.

Revision ID: 0011_security_hardening
Revises: 0010_physique
Create Date: 2026-12-07

"""

from typing import Sequence, Union

from alembic import op

from app.models import AiGlobalUsage

# revision identifiers, used by Alembic.
revision: str = "0011_security_hardening"
down_revision: Union[str, None] = "0010_physique"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

STATEMENTS: list[str] = [
    "revoke execute on function public.increment_ai_usage(uuid, text, int) "
    "from public, anon, authenticated",
    "alter table public.alembic_version enable row level security",
    "revoke all on public.alembic_version from anon, authenticated",
    "alter table public.ai_global_usage enable row level security",
    "revoke all on public.ai_global_usage from anon, authenticated",
    "update storage.buckets set public = false, file_size_limit = 5242880, "
    "allowed_mime_types = array['image/jpeg'] "
    "where id in ('food-photos', 'progress-photos')",
]


def upgrade() -> None:
    AiGlobalUsage.__table__.create(op.get_bind())
    for statement in STATEMENTS:
        op.execute(statement)


def downgrade() -> None:
    # The grants stay revoked: re-opening them would restore the vulnerability.
    op.execute(
        "update storage.buckets set file_size_limit = null, allowed_mime_types = null "
        "where id in ('food-photos', 'progress-photos')"
    )
    AiGlobalUsage.__table__.drop(op.get_bind())
