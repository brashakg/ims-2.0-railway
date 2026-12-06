"""
IMS 2.0 - Workshop Repository
==============================
Workshop job data access operations
"""

from api.utils.event_time import utc_event_iso, utc_now, utc_now_iso, utc_now_naive
import uuid
from typing import List, Optional, Dict, Any
from datetime import datetime, date, timedelta
from api.utils.ist import ist_today
from api.utils.dates import iso_date_window
from .base_repository import BaseRepository


def job_id_for_order(order_id: str) -> str:
    """The one job_id an order's lab job can carry. create() stores it as _id,
    so two doors inserting for one order collide in Mongo itself -- whether or
    not uniq_workshop_job_per_order built, which it cannot while legacy
    duplicates exist."""
    return str(uuid.uuid5(uuid.NAMESPACE_OID, f"workshop-job:{order_id}"))


def end_jobs_of_cancelled_order(jobs, order_id: str, reason: Optional[str]) -> int:
    """THE rule (PR #1264): a cancelled order's open job ends with it -- the lab
    must not finish, nor the pickup scan hand over, glasses for an order that is
    cancelled. A job already DELIVERED stays as the record of what left."""
    res = jobs.update_many(
        {"order_id": order_id, "status": {"$nin": ["DELIVERED", "CANCELLED"]}},
        {"$set": {
            "status": "CANCELLED",
            "cancelled_with_order": True,
            "cancellation_reason": reason,
            "updated_at": utc_now_iso(),
        }},
    )
    return int(getattr(res, "modified_count", 0) or 0)


def end_job_if_order_cancelled(order_repo, wrepo, order_id: str) -> bool:
    """The re-check every job insert owes: True when the order reads CANCELLED
    now, its job ended. Job and order are different collections, so write-then-
    read is the compare-and-set: the cancel writes the order and then sweeps the
    jobs, a door writes the job and then reads the order, and at least one of
    the two sees the other. A read or write that fails here is the hourly
    repair's (repair_workshop_handoffs)."""
    order = order_repo.find_by_id(order_id) if order_repo is not None else None
    if (order or {}).get("status") != "CANCELLED":
        return False
    end_jobs_of_cancelled_order(wrepo.collection, order_id, order.get("cancellation_reason"))
    return True


class WorkshopJobRepository(BaseRepository):
    """Repository for Workshop Job operations"""

    @property
    def entity_name(self) -> str:
        return "WorkshopJob"

    @property
    def id_field(self) -> str:
        return "job_id"

    def find_by_number(self, job_number: str) -> Optional[Dict]:
        return self.find_one({"job_number": job_number})

    def find_by_order(self, order_id: str) -> List[Dict]:
        """Raises on a failed read: [] means "no job", and callers create one
        on that answer."""
        return [self._clean_id(d) for d in self.collection.find({"order_id": order_id})]

    def find_by_store(self, store_id: str, status: str = None) -> List[Dict]:
        # BUG-061: limit=0 -> full-store rollup (workshop dashboard KPIs sum/count
        # ALL jobs by status). The default 100 cap understated the counts. The
        # paginated workshop list endpoints use their own find_many(skip/limit).
        # store_id None = every shop (an admin with no shop picked).
        filter_dict = {"store_id": store_id} if store_id else {}
        if status:
            filter_dict["status"] = status
        return self.find_many(filter_dict, sort=[("created_at", -1)], limit=0)

    def find_reach_keys(self, filter_dict: Dict) -> List[Dict]:
        """The id fields the store rule needs, of every job matching the filter."""
        return list(
            self.collection.find(
                filter_dict, {"_id": 0, "job_id": 1, "order_id": 1, "store_id": 1}
            )
        )

    def find_pending(self, store_id: str = None, limit: int = 100) -> List[Dict]:
        filter_dict = {"status": {"$in": ["PENDING", "IN_PROGRESS"]}}
        if store_id:
            filter_dict["store_id"] = store_id
        return self.find_many(filter_dict, sort=[("expected_date", 1)], limit=limit)

    def find_ready(self, store_id: str = None, limit: int = 100) -> List[Dict]:
        filter_dict = {"status": "READY"}
        if store_id:
            filter_dict["store_id"] = store_id
        return self.find_many(filter_dict, sort=[("completed_at", -1)], limit=limit)

    def find_overdue(self, store_id: str = None, limit: int = 100) -> List[Dict]:
        # expected_date is a date-only ISO STRING ("2026-05-30", written by
        # create_job / update_job), so the bound is a string too, and it is
        # day-granular: a job due TODAY is not overdue until the IST day rolls
        # over (a stamped bound would flag it at 00:01). "today" is the IST
        # business day -- the server runs UTC, and between 18:30-24:00 UTC the
        # box clock is still on the previous day, under-flagging jobs already
        # late in India. ONE rule, shared with OrderRepository.find_overdue and
        # the clinical date window: the last admitted day is yesterday, i.e.
        # strictly-less-than the IST-today string.
        filter_dict = {
            "status": {"$in": ["PENDING", "IN_PROGRESS"]},
            "expected_date": iso_date_window(to_day=ist_today() - timedelta(days=1)),
        }
        if store_id:
            filter_dict["store_id"] = store_id
        return self.find_many(filter_dict, sort=[("expected_date", 1)], limit=limit)

    def update_status(
        self,
        job_id: str,
        status: str,
        by_user: str = None,
        notes: str = None,
        picked_up_by_name: str = None,
        picked_up_by_phone: str = None,
        expected_status: str = None,
        extra: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """``expected_status``: compare-and-set -- the write lands only while
        the stored job still reads that status (False otherwise, nothing
        written). A handover door passes it so two racing doors cannot both
        hand the same job over (one DELIVERED history entry, one pickup).
        ``extra``: more fields written in the SAME update as the status, so
        they land if and only if the transition does."""
        now = utc_now().replace(tzinfo=None)
        update: Dict[str, Any] = {**(extra or {}), "status": status, "status_updated_at": now}
        if by_user:
            update["status_updated_by"] = by_user
        if notes:
            update["status_notes"] = notes
        if status == "COMPLETED":
            update["completed_at"] = now
        if status == "DELIVERED":
            update["delivered_at"] = now
            # Pickup record: WHO collected the job (customer / relative /
            # driver). Optional -- never gates the delivery, purely a record.
            if picked_up_by_name:
                update["picked_up_by_name"] = picked_up_by_name
            if picked_up_by_phone:
                update["picked_up_by_phone"] = picked_up_by_phone
        # Append this transition to status_history so every step (and the
        # DELIVERED pickup record) is preserved -- mirrors the qc_history
        # read-append-write pattern. Fail-soft: a missing/unreadable job doc
        # never blocks the status write itself.
        try:
            existing = self.find_by_id(job_id)
        except Exception:
            existing = None
        if expected_status and isinstance(existing, dict) and existing.get("status") != expected_status:
            return False
        if isinstance(existing, dict):
            entry: Dict[str, Any] = {"status": status, "at": utc_event_iso(now)}
            if by_user:
                entry["by_user"] = by_user
            if notes:
                entry["notes"] = notes
            if status == "DELIVERED":
                if picked_up_by_name:
                    entry["picked_up_by_name"] = picked_up_by_name
                if picked_up_by_phone:
                    entry["picked_up_by_phone"] = picked_up_by_phone
            update["status_history"] = list(
                existing.get("status_history") or []
            ) + [entry]
        if expected_status:
            return self.update(job_id, update, expected={"status": expected_status})
        return self.update(job_id, update)

    def assign_technician(self, job_id: str, technician_id: str) -> bool:
        return self.update(
            job_id,
            {
                "technician_id": technician_id,
                "assigned_at": utc_now_naive(),
            },
        )

    def add_qc_result(
        self,
        job_id: str,
        passed: bool,
        notes: str,
        by_user: str,
        checklist_items: Optional[List[Dict]] = None,
        waived: bool = False,
        waive_reason: Optional[str] = None,
        expected_status: Optional[str] = None,
    ) -> bool:
        """``expected_status``: compare-and-set on the status the QC door
        judged. The QC fields, the qc_history entry and the status transition
        are ONE write that lands only while the job still reads that status,
        so a job handed over at the counter meanwhile is never rewritten to
        QC_FAILED/READY and carries no record of the refused attempt (False,
        nothing written; the door answers 409).

        Record a QC result and transition the job status via update_status so
        that all timestamp fields (status_updated_at, delivered_at, ...) are
        stamped consistently.

        Bug fixed: the previous implementation directly wrote ``status`` in the
        same update dict as ``qc_passed``. That bypassed ``update_status`` which
        stamps ``status_updated_at`` and (for COMPLETED) ``completed_at``. The
        KPI endpoint's ``delivered_today`` count and ``avg_turnaround_days``
        both rely on those fields being present, so the old code produced
        incorrect zero/None KPIs for jobs that had gone through QC.
        """
        now = utc_now().replace(tzinfo=None)
        target_status = "READY" if (passed or waived) else "QC_FAILED"

        qc_update: Dict[str, Any] = {
            "qc_passed": passed,
            "qc_notes": notes,
            "qc_by": by_user,
            "qc_at": now,
            "qc_waived": waived,
        }
        if waived and waive_reason:
            qc_update["qc_waive_reason"] = waive_reason
        if checklist_items is not None:
            qc_update["qc_checklist"] = checklist_items
        # Append to qc_history so every QC attempt is preserved
        existing = self.find_by_id(job_id)
        if existing is not None:
            history = list(existing.get("qc_history") or [])
            history.append(
                {
                    "passed": passed,
                    "waived": waived,
                    "notes": notes,
                    "by_user": by_user,
                    "at": utc_event_iso(now),
                    "checklist": checklist_items or [],
                }
            )
            qc_update["qc_history"] = history

        # QC fields ride in the status write itself: no partial QC record on
        # a job whose transition was refused.
        return self.update_status(
            job_id, target_status, by_user, expected_status=expected_status, extra=qc_update
        )

    def get_technician_workload(
        self, store_id: str, exclude_job_ids: Optional[List[str]] = None
    ) -> List[Dict]:
        pipeline = [
            {
                "$match": {
                    **({"store_id": store_id} if store_id else {}),
                    **({"job_id": {"$nin": exclude_job_ids}} if exclude_job_ids else {}),
                    "status": {"$in": ["PENDING", "IN_PROGRESS"]},
                }
            },
            {
                "$group": {
                    "_id": "$technician_id",
                    "job_count": {"$sum": 1},
                    "oldest_job": {"$min": "$created_at"},
                }
            },
            {"$sort": {"job_count": -1}},
        ]
        return self.aggregate(pipeline)
