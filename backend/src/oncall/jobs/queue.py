from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, cast
from uuid import UUID

from sqlalchemy import or_, select, tuple_, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from oncall.infrastructure.db.models import BackgroundJob


class JobQueue:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def enqueue(
        self,
        type_: str,
        payload: dict,
        idempotency_key: str | None = None,
        priority: int = 100,
        *,
        commit: bool = True,
    ) -> BackgroundJob:
        """Persist a durable job.

        ``commit=False`` is used when a job is part of a larger business
        transaction (for example: incident + conversation + notification +
        investigation).  The row is flushed so its id is available, while the
        caller owns the final commit.  Existing callers keep the historical
        commit-per-job behaviour by default.
        """
        if idempotency_key:
            existing = await self.session.scalar(
                select(BackgroundJob).where(BackgroundJob.idempotency_key == idempotency_key)
            )
            if existing:
                return existing
        job = BackgroundJob(
            type=type_, payload=payload, idempotency_key=idempotency_key, priority=priority
        )
        self.session.add(job)
        if commit:
            await self.session.commit()
            await self.session.refresh(job)
        else:
            await self.session.flush()
        return job

    async def claim(self, types: list[str], lease_seconds: int = 120) -> BackgroundJob | None:
        now = datetime.now().astimezone()
        serial_types = ("incident_investigate", "incident_follow_up")
        earlier = aliased(BackgroundJob)
        predecessor = (
            select(earlier.id)
            .where(
                earlier.type.in_(serial_types),
                earlier.status.in_(("pending", "running")),
                earlier.payload["incident_id"].astext
                == BackgroundJob.payload["incident_id"].astext,
                tuple_(earlier.priority, earlier.created_at, earlier.id)
                < tuple_(BackgroundJob.priority, BackgroundJob.created_at, BackgroundJob.id),
            )
            .exists()
        )
        stmt = (
            select(BackgroundJob)
            .where(
                BackgroundJob.type.in_(types),
                BackgroundJob.status.in_(["pending", "running"]),
                BackgroundJob.available_at <= now,
                or_(BackgroundJob.lease_until.is_(None), BackgroundJob.lease_until < now),
                or_(BackgroundJob.type.not_in(serial_types), ~predecessor),
            )
            .order_by(BackgroundJob.priority.asc(), BackgroundJob.created_at.asc())
            .with_for_update(skip_locked=True)
            .limit(1)
        )
        job = await self.session.scalar(stmt)
        if not job:
            return None
        job.status = "running"
        job.lease_until = now + timedelta(seconds=lease_seconds)
        job.attempts += 1
        await self.session.commit()
        await self.session.refresh(job)
        return job

    async def renew(self, job_id: UUID, attempt: int, lease_seconds: int) -> bool:
        result = cast(
            CursorResult[Any],
            await self.session.execute(
                update(BackgroundJob)
                .where(
                    BackgroundJob.id == job_id,
                    BackgroundJob.status == "running",
                    BackgroundJob.attempts == attempt,
                )
                .values(lease_until=datetime.now().astimezone() + timedelta(seconds=lease_seconds))
            ),
        )
        await self.session.commit()
        return bool(result.rowcount)

    async def complete(self, job_id: UUID, *, attempt: int | None = None) -> None:
        # Core UPDATE is idempotent: if the job was deleted concurrently (e.g. a test
        # fixture or a future reaper removed it mid-run), it affects 0 rows silently.
        stmt = update(BackgroundJob).where(BackgroundJob.id == job_id)
        if attempt is not None:
            stmt = stmt.where(BackgroundJob.status == "running", BackgroundJob.attempts == attempt)
        await self.session.execute(stmt.values(status="done", lease_until=None))
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()

    async def fail(
        self, job_id: UUID, error: str, retry_delay_seconds: int = 10, *, attempt: int | None = None
    ) -> None:
        # A durable handler may leave the shared session in a rolled-back state after
        # a mid-flight failure. Reset, re-read by id, and mutate via Core UPDATE so a
        # concurrent delete of the job row can never take down the worker loop.
        await self.session.rollback()
        stmt = select(BackgroundJob.attempts, BackgroundJob.max_attempts).where(
            BackgroundJob.id == job_id
        )
        if attempt is not None:
            stmt = stmt.where(BackgroundJob.status == "running", BackgroundJob.attempts == attempt)
        row = (await self.session.execute(stmt.with_for_update())).first()
        if row is None:
            return
        attempts, max_attempts = row[0], row[1]
        values: dict[str, Any] = {"lease_until": None, "last_error": error[:8000]}
        if attempts >= max_attempts:
            values["status"] = "dead"
        else:
            values["status"] = "pending"
            values["available_at"] = datetime.now().astimezone() + timedelta(
                seconds=retry_delay_seconds * max(1, attempts)
            )
        await self.session.execute(
            update(BackgroundJob).where(BackgroundJob.id == job_id).values(**values)
        )
        try:
            await self.session.commit()
        except Exception:
            await self.session.rollback()
