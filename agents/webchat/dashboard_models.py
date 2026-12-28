"""The tables of the web chat's saved dashboards (HANA schema generation 23).

* ``chat_dashboards``: one row per dashboard a user saved: its layout, the
  data contract the layout is bound to, the stored refresh request and the
  agent that answers it, the refresh state (``refresh_status`` is the run
  lock, judged by conditional ``UPDATE``s) and the outcome of the last refresh
  (``last_refresh_error`` a fixed code, never a text).
* ``chat_dashboard_snapshots``: the data of one refresh (``id`` is the
  refresh run id), at most a few per dashboard; deleted with the dashboard
  (``ON DELETE CASCADE`` on Postgres and HANA; SQLite does not enforce keys in
  this app, so the store deletes them itself).

``refresh_prompt``, ``contract_json``, ``layout_json`` and ``data_json`` are
``Text`` (HANA's ``NCLOB``): never compared, ordered, grouped or ``DISTINCT``
in SQL. The rows are personal data of their owner (``principal``): kept until
the owner deletes them; snapshots are purged by age with the chat retention.

Imported last by ``agents/db.py`` (next to the data catalogue tables), so the
tables are on ``Base.metadata`` wherever the schema is used: ``create_all``,
the HDI artifacts and the schema history script. Imports nothing of the app
but ``agents.db``.
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from agents.db import Base, _chat_now, _chat_uuid


class ChatDashboard(Base):
    """A user's saved dashboard (agents/webchat/dashboard_routes.py)."""

    __tablename__ = "chat_dashboards"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=_chat_uuid)
    principal: Mapped[str] = mapped_column(String(255), nullable=False, index=True)
    title: Mapped[str] = mapped_column(String(120), nullable=False)
    description: Mapped[str | None] = mapped_column(String(300), nullable=True)
    # ``admin:<name>`` or ``mine:<id>``: the agent that answers a refresh.
    agent_ref: Mapped[str] = mapped_column(String(80), nullable=False)
    access: Mapped[str] = mapped_column(
        String(16), nullable=False, default="basic", server_default="basic")
    template: Mapped[str | None] = mapped_column(String(64), nullable=True)
    refresh_prompt: Mapped[str] = mapped_column(Text, nullable=False)
    contract_json: Mapped[str] = mapped_column(Text, nullable=False)
    layout_json: Mapped[str] = mapped_column(Text, nullable=False)
    revision: Mapped[int] = mapped_column(
        Integer, nullable=False, default=1, server_default="1")
    refresh_mode: Mapped[str] = mapped_column(
        String(16), nullable=False, default="manual", server_default="manual")
    stale_after_minutes: Mapped[int] = mapped_column(
        Integer, nullable=False, default=60, server_default="60")
    # The conversation the dashboard was saved from; no key: deleting the
    # conversation leaves the dashboard.
    source_conversation_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    refresh_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="idle", server_default="idle")
    refresh_started_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    last_refreshed_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True)
    last_refresh_status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="never", server_default="never")
    last_refresh_error: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_chat_now,
        server_default=func.now(),
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_chat_now,
        server_default=func.now(),
    )


class ChatDashboardSnapshot(Base):
    """The data one refresh handed in. ``id`` is the refresh run's id (also
    the ``ref_id`` of its model usage ledger rows); snapshot 0, the chat
    dashboard's own data stored when it is saved, has a fresh uuid4 and no
    ledger rows and no ``model``."""

    __tablename__ = "chat_dashboard_snapshots"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    dashboard_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("chat_dashboards.id", ondelete="CASCADE"),
        nullable=False, index=True,
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=_chat_now,
        server_default=func.now(), index=True,
    )
    data_json: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
