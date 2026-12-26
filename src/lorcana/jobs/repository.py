"""PostgreSQL persistence for durable job leases."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Mapping
from uuid import UUID

from sqlalchemy import delete, func, literal, or_, select, union_all, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.engine import Connection

from lorcana.db.schema.jobs import active_playhub_import, job_attempts, jobs


# Keep one slot for heavy scheduled work across the worker pool. The
# transaction lock serializes admission only, not the execution of a job.
# Overdue catalog runs can fetch the same snapshot and race its unique key.
_HEAVY = ("ratings.build_publish", "maintenance.prune_jobs", "catalog.refresh_lorcast")
_ADMISSION_LOCK = 174380913
_FIFO_INTERVAL = 8


class JobRepository:
    def __init__(self):
        self._claim_turn = 0

    def enqueue(
        self,
        connection: Connection,
        *,
        job_id: UUID,
        kind: str,
        resource_key: str | None,
        payload: Mapping[str, Any],
        idempotency_key: str | None,
        priority: int,
        max_attempts: int,
        available_at: datetime,
        created_at: datetime,
    ) -> tuple[UUID, bool]:
        if kind == "playhub.import_event":
            resource_key = str(int(payload["event_id"]))
        values = dict(
            job_id=job_id,
            kind=kind,
            resource_key=resource_key,
            payload=dict(payload),
            idempotency_key=idempotency_key,
            status="queued",
            priority=priority,
            attempt_count=0,
            max_attempts=max_attempts,
            available_at=available_at,
            created_at=created_at,
            updated_at=created_at,
        )
        if kind == "playhub.import_event":
            active_job = active_playhub_import & (jobs.c.resource_key == resource_key)
            statement = insert(jobs).values(**values).on_conflict_do_nothing()
            while True:
                created = connection.execute(
                    statement.returning(jobs.c.job_id)
                ).scalar_one_or_none()
                if created is not None:
                    return created, True
                # The active job can finish between the insert and this read.
                existing = connection.execute(
                    select(jobs.c.job_id).where(
                        or_(active_job, jobs.c.idempotency_key == idempotency_key)
                        if idempotency_key is not None else active_job
                    ).limit(1)
                ).scalar_one_or_none()
                if existing is not None:
                    return existing, False

        if idempotency_key is None:
            connection.execute(jobs.insert().values(**values))
            return job_id, True

        statement = (
            insert(jobs)
            .values(**values)
            .on_conflict_do_nothing(index_elements=[jobs.c.idempotency_key])
            .returning(jobs.c.job_id)
        )
        created_id = connection.execute(statement).scalar_one_or_none()
        if created_id is not None:
            return created_id, True
        existing = connection.execute(
            select(jobs.c.job_id).where(jobs.c.idempotency_key == idempotency_key)
        ).scalar_one()
        return existing, False


    def enqueue_import_batch(
        self, connection: Connection, *, entries: list[tuple[UUID, int]],
        generation: str, now: datetime,
    ) -> int:
        """Use both the active-import and generation uniqueness constraints."""
        if not entries:
            return 0
        rows = [
            dict(
                job_id=job_id, kind="playhub.import_event", resource_key=str(event_id),
                payload={"event_id": event_id},
                idempotency_key=f"playhub.import_event:{event_id}:{generation}",
                status="queued", priority=10, attempt_count=0, max_attempts=3,
                available_at=now, created_at=now, updated_at=now,
            )
            for job_id, event_id in sorted(entries, key=lambda item: item[1])
        ]
        result = connection.execute(
            insert(jobs).values(rows).on_conflict_do_nothing().returning(jobs.c.job_id)
        )
        return len(result.all())

    def prune_completed_before(
        self,
        connection: Connection,
        *,
        completed_before: datetime,
        limit: int,
    ) -> int:
        """Delete a bounded batch of terminal operational jobs and attempts."""
        doomed = tuple(
            connection.execute(
                select(jobs.c.job_id)
                .where(
                    jobs.c.status.in_(["succeeded", "failed", "cancelled"]),
                    jobs.c.completed_at.is_not(None),
                    jobs.c.completed_at < completed_before,
                )
                .order_by(jobs.c.completed_at, jobs.c.job_id)
                .limit(limit)
                .with_for_update(skip_locked=True)
            ).scalars().all()
        )
        if not doomed:
            return 0
        connection.execute(delete(job_attempts).where(job_attempts.c.job_id.in_(doomed)))
        connection.execute(delete(jobs).where(jobs.c.job_id.in_(doomed)))
        return len(doomed)

    def expire_exhausted_leases(self, connection: Connection, *, now: datetime) -> int:
        expired = connection.execute(
            select(jobs.c.job_id, jobs.c.lease_token, jobs.c.attempt_count)
            .where(
                jobs.c.status == literal("running", literal_execute=True),
                jobs.c.lease_expires_at <= now,
                jobs.c.attempt_count >= jobs.c.max_attempts,
            )
            .with_for_update(skip_locked=True)
        ).all()
        for job_id, lease_token, attempt_number in expired:
            connection.execute(
                update(jobs)
                .where(jobs.c.job_id == job_id, jobs.c.lease_token == lease_token)
                .values(
                    status="failed",
                    completed_at=now,
                    updated_at=now,
                    lease_owner=None,
                    lease_token=None,
                    lease_expires_at=None,
                    last_error_category="lease_expired",
                    last_error_summary="Worker lease expired after the final allowed attempt.",
                )
            )
            connection.execute(
                update(job_attempts)
                .where(
                    job_attempts.c.job_id == job_id,
                    job_attempts.c.attempt_number == attempt_number,
                    job_attempts.c.status == "running",
                )
                .values(
                    status="lease_expired",
                    completed_at=now,
                    error_category="lease_expired",
                    error_summary="Worker lease expired.",
                )
            )
        return len(expired)

    @staticmethod
    def _heavy_running(connection, now):
        return connection.scalar(select(select(jobs.c.job_id).where(
            jobs.c.status == literal("running", literal_execute=True),
            jobs.c.kind.in_(_HEAVY), jobs.c.lease_expires_at > now,
        ).exists()))

    @staticmethod
    def _pick(connection, now, *, oldest, exclude_heavy=False):
        # Each branch can use its partial index even on a generic prepared
        # plan. Lock at most one candidate per branch in the claim transaction.
        # PostgreSQL disallows FOR UPDATE on UNION itself, so use subqueries.
        def ordering(c):
            chronological = (c.available_at, c.created_at, c.job_id)
            return chronological if oldest else (c.priority.desc(), *chronological)

        def candidate(status, *conditions):
            if exclude_heavy:
                conditions = (*conditions, jobs.c.kind.not_in(_HEAVY))
            return (
                select(jobs)
                .where(jobs.c.status == literal(status, literal_execute=True), *conditions)
                .order_by(*ordering(jobs.c))
                .with_for_update(skip_locked=True)
                .limit(1)
                .subquery()
            )

        queued = candidate("queued", jobs.c.available_at <= now)
        expired = candidate(
            "running",
            jobs.c.lease_expires_at <= now,
            jobs.c.attempt_count < jobs.c.max_attempts,
        )
        choices = union_all(select(queued), select(expired)).subquery()
        return connection.execute(
            select(choices)
            .order_by(*ordering(choices.c))
            .limit(1)
        ).mappings().one_or_none()

    @staticmethod
    def covered_rating_build(connection: Connection, job_id: UUID) -> UUID | None:
        """Only reuse an actual successful run started after this scheduled tick."""
        current = jobs.alias("scheduled")
        prior = jobs.alias("prior")
        return connection.scalar(
            select(prior.c.job_id)
            .select_from(current.join(prior, prior.c.kind == current.c.kind).join(
                job_attempts, job_attempts.c.job_id == prior.c.job_id
            ))
            .where(
                current.c.job_id == job_id,
                current.c.kind == "ratings.build_publish",
                current.c.idempotency_key.like("schedule:%"),
                prior.c.idempotency_key.like("schedule:%"),
                func.split_part(prior.c.idempotency_key, ":", 2)
                == func.split_part(current.c.idempotency_key, ":", 2),
                prior.c.payload == current.c.payload,
                prior.c.resource_key.is_not_distinct_from(current.c.resource_key),
                prior.c.status == "succeeded",
                prior.c.progress["rating_run_id"].astext.is_not(None),
                job_attempts.c.status == "succeeded",
                job_attempts.c.started_at >= current.c.created_at,
                job_attempts.c.started_at >= current.c.available_at,
            )
            .order_by(job_attempts.c.started_at.desc()).limit(1)
        )

    def claim(
        self,
        connection: Connection,
        *,
        worker_id: str,
        lease_token: UUID,
        now: datetime,
        lease_expires_at: datetime,
    ):
        self.expire_exhausted_leases(connection, now=now)
        oldest = (self._claim_turn + 1) % _FIFO_INTERVAL == 0
        row = self._pick(connection, now, oldest=oldest)
        if row is not None and row["kind"] in _HEAVY:
            # Use separate READ COMMITTED statements so an earlier admission
            # is visible after acquiring the advisory lock. Never wait for it.
            admitted = connection.scalar(select(func.pg_try_advisory_xact_lock(_ADMISSION_LOCK)))
            if not admitted or self._heavy_running(connection, now):
                row = self._pick(connection, now, oldest=oldest, exclude_heavy=True)
        if row is None:
            return None

        if row["status"] == "running" and row["lease_token"] is not None:
            connection.execute(
                update(job_attempts)
                .where(
                    job_attempts.c.job_id == row["job_id"],
                    job_attempts.c.attempt_number == row["attempt_count"],
                    job_attempts.c.status == "running",
                )
                .values(
                    status="lease_expired",
                    completed_at=now,
                    error_category="lease_expired",
                    error_summary="Worker lease expired and the job was reclaimed.",
                )
            )

        self._claim_turn = (self._claim_turn + 1) % _FIFO_INTERVAL
        attempt_number = int(row["attempt_count"]) + 1
        connection.execute(
            update(jobs)
            .where(jobs.c.job_id == row["job_id"])
            .values(
                status="running",
                attempt_count=attempt_number,
                lease_owner=worker_id,
                lease_token=lease_token,
                lease_expires_at=lease_expires_at,
                updated_at=now,
                last_error_category=None,
                last_error_summary=None,
            )
        )
        connection.execute(
            job_attempts.insert().values(
                job_id=row["job_id"],
                attempt_number=attempt_number,
                lease_token=lease_token,
                worker_id=worker_id,
                started_at=now,
                status="running",
            )
        )
        return {
            "job_id": row["job_id"],
            "kind": row["kind"],
            "ready_seconds": max(0.0, (now - row["available_at"]).total_seconds()),
            "resource_key": row["resource_key"],
            "payload": dict(row["payload"]),
            "attempt_number": attempt_number,
            "max_attempts": row["max_attempts"],
            "lease_owner": worker_id,
            "lease_token": lease_token,
            "lease_expires_at": lease_expires_at,
        }

    def heartbeat(
        self,
        connection: Connection,
        *,
        job_id: UUID,
        lease_token: UUID,
        now: datetime,
        lease_expires_at: datetime,
        progress: Mapping[str, Any] | None,
    ) -> bool:
        values: dict[str, Any] = {
            "lease_expires_at": lease_expires_at,
            "updated_at": now,
        }
        if progress is not None:
            values["progress"] = dict(progress)
        result = connection.execute(
            update(jobs)
            .where(
                jobs.c.job_id == job_id,
                jobs.c.status == "running",
                jobs.c.lease_token == lease_token,
            )
            .values(**values)
        )
        return result.rowcount == 1

    def succeed(
        self,
        connection: Connection,
        *,
        job_id: UUID,
        lease_token: UUID,
        now: datetime,
        progress: Mapping[str, Any] | None,
    ) -> bool:
        result = connection.execute(
            update(jobs)
            .where(
                jobs.c.job_id == job_id,
                jobs.c.status == "running",
                jobs.c.lease_token == lease_token,
            )
            .values(
                status="succeeded",
                progress=None if progress is None else dict(progress),
                completed_at=now,
                updated_at=now,
                lease_owner=None,
                lease_token=None,
                lease_expires_at=None,
            )
        )
        if result.rowcount != 1:
            return False
        connection.execute(
            update(job_attempts)
            .where(job_attempts.c.job_id == job_id, job_attempts.c.lease_token == lease_token)
            .values(status="succeeded", completed_at=now)
        )
        return True

    def fail(
        self,
        connection: Connection,
        *,
        job_id: UUID,
        lease_token: UUID,
        now: datetime,
        retry_at: datetime | None,
        error_category: str,
        error_summary: str,
    ) -> bool:
        current = connection.execute(
            select(jobs.c.attempt_count, jobs.c.max_attempts)
            .where(
                jobs.c.job_id == job_id,
                jobs.c.status == "running",
                jobs.c.lease_token == lease_token,
            )
            .with_for_update()
        ).one_or_none()
        if current is None:
            return False
        can_retry = retry_at is not None and current.attempt_count < current.max_attempts
        values: dict[str, Any] = {
            "status": "queued" if can_retry else "failed",
            "updated_at": now,
            "completed_at": None if can_retry else now,
            "lease_owner": None,
            "lease_token": None,
            "lease_expires_at": None,
            "last_error_category": error_category,
            "last_error_summary": error_summary,
        }
        if can_retry:
            values["available_at"] = retry_at
        connection.execute(update(jobs).where(jobs.c.job_id == job_id).values(**values))
        connection.execute(
            update(job_attempts)
            .where(job_attempts.c.job_id == job_id, job_attempts.c.lease_token == lease_token)
            .values(
                status="failed",
                completed_at=now,
                error_category=error_category,
                error_summary=error_summary,
            )
        )
        return True
