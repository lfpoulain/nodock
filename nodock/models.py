from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from nodock.database import Base


class TimestampMixin:
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class Setting(Base):
    __tablename__ = "settings"

    key: Mapped[str] = mapped_column(String(160), primary_key=True)
    value: Mapped[str] = mapped_column(Text, nullable=False)


class App(TimestampMixin, Base):
    __tablename__ = "apps"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True, index=True)
    display_name: Mapped[str | None] = mapped_column(String(120))
    # The unused "description" column of migration 0001 stays in the table; it is not mapped.
    runtime_type: Mapped[str] = mapped_column(String(24), default="python")
    runtime_version: Mapped[str | None] = mapped_column(String(40))
    package_manager: Mapped[str | None] = mapped_column(String(40))
    source_type: Mapped[str] = mapped_column(String(32), default="git")
    source_url: Mapped[str | None] = mapped_column(Text)
    source_branch: Mapped[str] = mapped_column(String(120), default="main")
    install_command: Mapped[str | None] = mapped_column(Text)
    start_command: Mapped[str | None] = mapped_column(Text)
    port: Mapped[int | None] = mapped_column(Integer, unique=True)
    status: Mapped[str] = mapped_column(String(32), default="stopped")
    pm2_name: Mapped[str | None] = mapped_column(String(120))
    last_deployed_at: Mapped[datetime | None] = mapped_column(DateTime)

    deployments: Mapped[list[Deployment]] = relationship(back_populates="app", cascade="all, delete-orphan")


# Migration 0001 also creates an unused "secrets" table; it is kept (not mapped) so the schema stays stable.


class Snapshot(Base):
    __tablename__ = "snapshots"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id", ondelete="CASCADE"))
    name: Mapped[str] = mapped_column(String(180))
    description: Mapped[str | None] = mapped_column(Text)
    archive_path: Mapped[str] = mapped_column(Text)
    size_bytes: Mapped[int | None] = mapped_column(Integer)
    runtime_type: Mapped[str | None] = mapped_column(String(24))
    runtime_version: Mapped[str | None] = mapped_column(String(40))
    trigger: Mapped[str | None] = mapped_column(String(40))
    # Commit deployed when the snapshot was taken (migration 0002); None for older snapshots.
    commit_hash: Mapped[str | None] = mapped_column(String(80))
    pinned: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


class Deployment(Base):
    __tablename__ = "deployments"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    app_id: Mapped[int] = mapped_column(ForeignKey("apps.id", ondelete="CASCADE"))
    status: Mapped[str] = mapped_column(String(32), default="pending")
    trigger: Mapped[str | None] = mapped_column(String(40))
    commit_hash: Mapped[str | None] = mapped_column(String(80))
    log_path: Mapped[str | None] = mapped_column(Text)
    started_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

    app: Mapped[App] = relationship(back_populates="deployments")


class PythonVersion(Base):
    __tablename__ = "python_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[str] = mapped_column(String(40), unique=True)
    binary_path: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), default="system")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    installed: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


class NodeVersion(Base):
    __tablename__ = "node_versions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    version: Mapped[str] = mapped_column(String(40), unique=True)
    binary_path: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(32), default="system")
    is_default: Mapped[bool] = mapped_column(Boolean, default=False)
    installed: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())


class Job(Base):
    __tablename__ = "jobs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    kind: Mapped[str] = mapped_column(String(80))
    title: Mapped[str] = mapped_column(String(180))
    status: Mapped[str] = mapped_column(String(32), default="queued")
    log_path: Mapped[str | None] = mapped_column(Text)
    related_app_id: Mapped[int | None] = mapped_column(ForeignKey("apps.id", ondelete="SET NULL"))
    error: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.current_timestamp())
    started_at: Mapped[datetime | None] = mapped_column(DateTime)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime)

