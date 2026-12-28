"""`worker_jobs` 表数据访问层。"""

from __future__ import annotations

from sqlmodel import Session, select

from src.domain.worker import WorkerJob


class WorkerJobRepository:
    """封装外部 Worker 委派任务 `worker_jobs` 表的持久化操作。"""

    def __init__(self, session: Session) -> None:
        self.session = session

    def add_job(self, job: WorkerJob) -> WorkerJob:
        """新增一条任务记录并返回包含自增主键的实体。"""
        return self.save_job(job)

    def get_job(self, job_id: int) -> WorkerJob | None:
        """按主键查询任务。"""
        return self.session.get(WorkerJob, job_id)

    def list_jobs(self, *, limit: int = 20, status: str | None = None) -> list[WorkerJob]:
        """按主键倒序返回任务列表（可选按 status 过滤）。"""
        stmt = select(WorkerJob)
        if status is not None:
            stmt = stmt.where(WorkerJob.status == status)
        stmt = stmt.order_by(WorkerJob.id.desc()).limit(max(1, limit))  # type: ignore[union-attr]
        return list(self.session.exec(stmt).all())

    def save_job(self, job: WorkerJob) -> WorkerJob:
        """提交任务变更并返回最新实体。"""
        try:
            self.session.add(job)
            self.session.commit()
            self.session.refresh(job)
            return job
        except Exception:
            self.session.rollback()
            raise
