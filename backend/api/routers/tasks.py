"""
IMS 2.0 - Tasks, SOPs & Escalation System
===========================================
Complete task management with auto-escalation and SOP templates
"""

import io
import logging

from pymongo.errors import DuplicateKeyError, PyMongoError

from fastapi import APIRouter, HTTPException, Depends, Query, UploadFile, File
from fastapi.responses import StreamingResponse
from pydantic import AliasChoices, BaseModel, Field, model_validator
from typing import Optional, List, Dict
from datetime import datetime, timedelta, timezone
import hashlib
import json
from api.utils.event_time import parse_event_utc_naive, utc_now_naive
import uuid

from database.repositories.base_repository import BaseRepository

from .auth import get_current_user, require_roles
from ..dependencies import store_in_view
from ..dependencies import (
    get_task_repository,
    get_user_repository,
    get_db,
    can_access_store_scoped,
    get_order_repository,
    user_store_scope,
    validate_store_access,
)
from ..services.file_store import (
    get_file_store,
    ALLOWED_MIME_TYPES,
    MAX_FILE_SIZE_BYTES,
)
from ..utils.ist import ist_day_start_utc, ist_today
from ..services.task_triggers import (
    create_system_task,
    is_suspicious_closure,
    payment_anomalies,
    silent_tasks,
)
from ..services.task_sla import (
    DEFAULT_SLA,
    MAX_ESCALATION_LEVEL,
    canon_source,
    canon_status,
    should_escalate,
    sla_for,
)
from ..services.task_escalation import merge_into_twin, resolve_escalation_target
from ..services.task_notify import notify_escalation
from ..services.task_visibility import (
    MANUAL,
    NOT_CANCELLED,
    is_manager,
    overdue_filter,
    task_counts,
    task_roles,
    visible,
)
from ..services.user_roles import VALID_ROLES
from ..services.task_requirements import requires_cashier
from ..services.sop_checklist import (
    apply_item_toggle,
    assign_step_ids,
    completion_status,
    default_template_steps,
    merge_checklist,
    progress_of,
    steps_revision,
)

logger = logging.getLogger(__name__)

router = APIRouter()

# Valid priority codes (P0=critical, P4=low).
VALID_PRIORITIES = {"P0", "P1", "P2", "P3", "P4"}

# Valid task statuses.
VALID_STATUSES = {"OPEN", "IN_PROGRESS", "COMPLETED", "ESCALATED", "CANCELLED"}

# Statuses from which no further lifecycle transitions are allowed.
TERMINAL_STATUSES = {"COMPLETED", "CANCELLED"}

async def _managers_only(current_user: dict = Depends(get_current_user)) -> dict:
    """Cancel or reassign a task (PATCH/PUT assigned_to, /reassign, /escalate
    with a named person), and issue the day's SOP tasks: managers only
    (task_visibility.MANAGER_ROLES, roles read the way visibility reads them).
    Staff start, complete and escalate up the ladder their own tasks."""
    if not is_manager(current_user):
        raise HTTPException(
            status_code=403,
            detail="Only a store manager, area manager or admin can do this.",
        )
    return current_user


def _named_target(user_id: str, task: dict, *, any_shop: bool = False) -> dict:
    """The person a manager names through an edit, reassignment or escalation
    -- or on an SOP template, whose daily tasks go to that person: a real,
    active colleague who works at the task's shop -- the
    store reach every store gate uses -- so a task never lands on a leaver, a
    stranger from another shop, or a name nobody signs in as. ``any_shop``: a
    chain-wide SOP (only an admin edits one) may name any active colleague;
    the generator issues it only at a shop that person works at."""
    target = _strict(
        get_user_repository(), "find_by_id", user_id,
        detail="Staff records are not available right now. Try again in a minute.",
    )
    if (
        not target
        or target.get("is_active", True) is False
        or not (any_shop or can_access_store_scoped(task.get("store_id"), {**target, "roles": task_roles(target)}))
    ):
        raise HTTPException(
            status_code=400,
            detail="Pick an active colleague who works at this task's shop.",
        )
    return target


_TASKS_DOWN = "Task records are not available right now. Try again."
# The repository cannot tell "never written" from "written, reply lost", so
# the message never claims nothing changed (a re-press would then store a note
# twice): staff look at the task first (D147 wording; no money/stock effect).
_NOT_SAVED = "The change could not be confirmed. Open the task to check it before trying again."


def _saved(ok) -> None:
    """A task write that was not confirmed is a 503, never a 200 the screen
    reads as saved (a note, start, acknowledge, reassignment or escalation)."""
    if not ok:
        raise HTTPException(status_code=503, detail=_NOT_SAVED)
_SOPS_DOWN = "Checklists and SOPs could not be loaded right now. Try again."


def _strict(repo, op: str, *args, detail: str = _TASKS_DOWN, **kwargs):
    """One repository read that fails HONESTLY (R26/R27/R44): a database error
    is a 503, never the None / [] / 0 BaseRepository's fail-soft reads turn it
    into -- an outage must not read as "no tasks", "no such colleague" or "no
    earlier create". A missing repository is the same 503. Stand-ins that are
    not a BaseRepository are called as they are."""
    if repo is None:
        raise HTTPException(status_code=503, detail=detail)
    if isinstance(repo, BaseRepository):
        kwargs["strict"] = True
    try:
        return getattr(repo, op)(*args, **kwargs)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 -- any driver error is "unavailable"
        raise HTTPException(status_code=503, detail=detail) from exc


def _visible_task(repo, task_id: str, current_user: dict) -> dict:
    """THE single-task door: the task, if the caller may see it (owner ruling
    2026-10-12, services/task_visibility.py), else 404 -- never 403, so a
    task id that exists but is not yours reads exactly like one that does not.
    Seeing a task is what lets a person act on it: every read and every
    lifecycle action opens the task through here."""
    task = _strict(repo, "find_one", visible({"task_id": task_id}, current_user))
    if not task:
        raise HTTPException(status_code=404, detail="Task not found")
    return task


def _shop_filter(store_id: Optional[str], current_user: dict) -> dict:
    """An explicit ?store_id narrows a task list to that shop (403 if it is not
    one of the caller's -- BUG-062); omitted, the visibility rule alone decides.
    The list, the overdue list and the summary share it, so counts equal lists."""
    if not store_id:
        return {}
    return {"store_id": validate_store_access(store_id, current_user)}


# The metadata.kind this router's own upload stamps. Anything else in the
# shared bucket is another feature's document and must never become a task
# attachment.
_TASK_ATTACHMENT_KIND = "task_attachment"


def _authorise_attachment(file_id: str, current_user: dict) -> None:
    """AUTHORISE a caller-supplied attachment file_id before binding it to a task.

    P0 (security panel, reproduced end to end): this used to check only that the
    id EXISTED (``fs.get(fid) is None -> 400``). Existence is not authorisation.
    ONE GridFS bucket holds every binary in the app, so "it exists" is equally
    true of a GRN supplier invoice or an employee Aadhaar scan. Because the id
    is supplied by the CALLER (TaskCreate.attachment_file_id) and both
    ``POST /tasks`` and ``GET /tasks/{task_id}/file`` are AUTHENTICATED, a
    SALES_STAFF could attach someone else's file_id to a task they own and
    stream the bytes back -- the victim's real filename included. Ids are not
    hard to obtain either: this router's own upload returns live ObjectIds whose
    5-byte random is shared per process and whose counter simply increments.

    The file must therefore be (a) OUR kind of file, and (b) one THIS caller
    uploaded. Both facts come from metadata written by upload_task_file below;
    neither can be forged by the request.
    """
    fs = get_file_store()
    if fs is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    meta = fs.get_metadata(file_id)
    if (
        meta is None
        or meta.get("kind") != _TASK_ATTACHMENT_KIND
        or not meta.get("uploaded_by")
        or meta.get("uploaded_by") != current_user.get("user_id")
    ):
        # One message for every failure mode: a wrong-kind id, another user's
        # id and a forged id are indistinguishable to the caller, so this is
        # not an existence oracle over the bucket.
        raise HTTPException(
            status_code=400,
            detail="attachment_file_id does not reference a file you uploaded",
        )


def _ensure_may_close(task: dict, current_user: dict) -> None:
    """Closing a catalogue-flag task clears its flags (complete = fixed,
    cancel = withdrawn), so it takes the people who may clear a flag
    (services/catalog_flags.clears_flags) -- the same as Mark fixed. Closing a
    loyalty points exception takes an admin."""
    from ..services import catalog_flags

    if catalog_flags.is_flag_task(task) and not catalog_flags.clears_flags(current_user):
        raise HTTPException(
            status_code=403,
            detail="Only a catalogue manager or an admin can close a catalogue flag task",
        )
    # Closing a loyalty points exception waives points (owner ruling 15 of
    # 11-09; D81) or stops its automatic retry for good (owner 2026-11-08:
    # once an ADMIN closes it), a call only an admin may make; a manager who
    # reaches the shop still sees it. One checker covers both kinds.
    from .loyalty import is_loyalty_exception

    if is_loyalty_exception(task) and not {"ADMIN", "SUPERADMIN"} & set(task_roles(current_user)):
        raise HTTPException(
            status_code=403,
            detail="Only an admin can close a loyalty points exception",
        )


def _ensure_cashier_may_complete(task: dict, current_user: dict) -> None:
    required = requires_cashier(task)
    if not required and task.get("sop_template_id") and not task.get("required_role"):
        # Daily tasks issued before required_role was stored still retain the
        # source template, so naming a person cannot erase a cashier SOP rule.
        collection = _sop_collection()
        if collection is None:
            raise HTTPException(status_code=503, detail="Could not verify this SOP's required role")
        try:
            template = collection.find_one({"template_id": task["sop_template_id"]})
        except Exception as exc:
            raise HTTPException(status_code=503, detail="Could not verify this SOP's required role") from exc
        if template is None:
            raise HTTPException(status_code=503, detail="Could not verify this SOP's required role")
        required = requires_cashier(template)
    if required and "CASHIER" not in task_roles(current_user):
        raise HTTPException(status_code=403, detail="The Cashier role is required to complete this task")


# ============================================================================
# SCHEMAS
# ============================================================================


class TaskCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=500)
    description: Optional[str] = Field(default=None, max_length=2000)
    category: str = Field(default="General", max_length=100)
    priority: str = Field(default="P3")  # P0-P4
    assigned_to: str = Field(..., min_length=1, max_length=255)
    # Canonical field is `due_at`; `due_date` accepted for backwards compat.
    due_date: Optional[datetime] = None
    due_at: Optional[datetime] = None
    # Canonical field is `source` (SYSTEM|USER|SOP); `type` (manual|sop|system)
    # accepted for backwards compat.
    type: Optional[str] = None
    source: Optional[str] = None
    # Optional file attachment. The bytes are uploaded first via
    # POST /tasks/upload-file (returns a file_id), then that id is passed here
    # so sharing a file is just creating a task that carries it (owner item #5:
    # file-sharing moved from the Hub "Send a file" handoff into the task flow).
    attachment_file_id: Optional[str] = Field(default=None, max_length=128)
    attachment_filename: Optional[str] = Field(default=None, max_length=255)
    attachment_mime: Optional[str] = Field(default=None, max_length=128)
    # R44: the screen's key for ONE create. A retry with the same key (a lost
    # reply, a second key press) returns the task already made.
    client_request_id: Optional[str] = Field(default=None, max_length=64)

    @model_validator(mode="after")
    def _validate_fields(self) -> "TaskCreate":
        # Priority must be one of P0-P4.
        if self.priority and self.priority.upper() not in VALID_PRIORITIES:
            raise ValueError(
                f"Invalid priority '{self.priority}'. Must be one of {sorted(VALID_PRIORITIES)}"
            )
        # due_at must not be before the current moment — creating a task that is
        # already overdue by days/weeks is almost certainly a client bug.  A
        # 5-minute grace covers minor clock drift and quick unit-test runs.
        due = self.due_at or self.due_date
        if due is not None:
            # RUN-02: compare instants, not an aware UTC value stripped to
            # wall-clock digits against the host's local clock.
            due_naive = parse_event_utc_naive(due)
            if due_naive is not None and due_naive < utc_now_naive() - timedelta(minutes=5):
                raise ValueError(
                    "due_at must not be in the past. "
                    "Use a future date/time for the task deadline."
                )
        return self


class TaskUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    priority: Optional[str] = None
    status: Optional[str] = None  # OPEN, IN_PROGRESS, COMPLETED, ESCALATED, CANCELLED
    notes: Optional[str] = None
    assigned_to: Optional[str] = None
    due_at: Optional[datetime] = Field(default=None, validation_alias=AliasChoices("due_at", "due_date"))
    # Allow attaching (or replacing) a file on an existing task.
    attachment_file_id: Optional[str] = Field(default=None, max_length=128)
    attachment_filename: Optional[str] = Field(default=None, max_length=255)
    attachment_mime: Optional[str] = Field(default=None, max_length=128)

    @model_validator(mode="after")
    def _validate_fields(self) -> "TaskUpdate":
        if self.priority and self.priority.upper() not in VALID_PRIORITIES:
            raise ValueError(
                f"Invalid priority '{self.priority}'. Must be one of {sorted(VALID_PRIORITIES)}"
            )
        if self.status:
            norm = canon_status(self.status)
            if norm not in VALID_STATUSES:
                raise ValueError(
                    f"Invalid status '{self.status}'. Must be one of {sorted(VALID_STATUSES)}"
                )
        return self


class TaskComplete(BaseModel):
    completion_notes: str = Field(..., min_length=3, max_length=2000)


class ChecklistItemComplete(BaseModel):
    item_index: int
    completed: bool


class SOPTemplate(BaseModel):
    name: str
    type: str  # opening, closing, stock_count
    items: List[str]
    store_id: Optional[str] = None


class ChecklistCompletion(BaseModel):
    date: str
    type: str  # opening, closing, stock_count
    items_completed: List[bool]


# ============================================================================
# HELPER FUNCTIONS
# ============================================================================


def generate_task_id() -> str:
    """Generate unique task ID"""
    return f"TASK-{uuid.uuid4().hex[:8].upper()}"


def _canon_task_out(task: dict) -> dict:
    """Normalize a stored task to the canonical shape on the way OUT, so the
    API always emits UPPERCASE status + ``due_at`` + ``source`` regardless of
    whether the doc was written by the new code or a legacy lowercase write.
    Lets old rows display correctly without a destructive data migration."""
    if not isinstance(task, dict):
        return task
    if task.get("status"):
        task["status"] = canon_status(task["status"])
    if task.get("due_at") is None and task.get("due_date") is not None:
        task["due_at"] = task["due_date"]
    if not task.get("source") and task.get("type"):
        task["source"] = canon_source(task["type"])
    return task


def _enrich_assignee_names(tasks: list) -> None:
    """backlog #4: add assigned_to_name AND assigned_by_name beside the raw
    ids so the Hub and the task drawer show PEOPLE, not user ids. The drawer's
    "Created ... by" line and escalation-ladder rung 1 print assigned_by, which
    the create door stamps as current_user["user_id"] and nothing ever named.
    Batched single lookup, in-place, fail-soft. If assigned_to is a role label,
    or assigned_by is "system" (auto-generated tasks), it resolves to nobody,
    gets NO _name sibling, and the screen prints it verbatim -- never an
    invented name.
    """
    if not tasks:
        return
    try:
        from ..services.name_resolver import stamp_user_names

        stamp_user_names(
            get_db(), [t for t in tasks if isinstance(t, dict)],
            ("assigned_to", "assigned_by"),
        )
    except Exception:  # noqa: BLE001
        pass


# NOTE: `should_escalate(task, *, now=None, sla_config=None)` is imported from
# services.task_sla -- a pure, per-priority SLA check (ack clock + overdue
# grace) that replaces the old hard-coded 2-hour rule.


def _sla_config_collection():
    """Return the task_sla_config collection (or None if DB unavailable)."""
    db = get_db()
    if db is None or not getattr(db, "is_connected", True):
        return None
    try:
        return db.get_collection("task_sla_config")
    except Exception:
        return None


def _load_sla_config() -> Optional[dict]:
    """Load persisted per-priority SLA overrides, merged onto DEFAULT_SLA.
    Returns None when nothing is stored (callers fall back to DEFAULT_SLA)."""
    col = _sla_config_collection()
    if col is None:
        return None
    try:
        doc = col.find_one({"config_id": "global"}, {"_id": 0})
    except Exception:
        doc = None
    overrides = (doc or {}).get("matrix") or {}
    if not overrides:
        return None
    return {p: {**DEFAULT_SLA[p], **(overrides.get(p) or {})} for p in DEFAULT_SLA}


def _escalate_and_reassign(
    repo, task: dict, *, reason: str, by: str, now: datetime
) -> Optional[dict]:
    """Resolve the next owner up the role ladder and reassign the task to them.

    Marks the task ESCALATED, bumps escalation_level, records escalated_to +
    an escalation history entry. Returns the target user dict, or None if the
    chain is exhausted (the task is still marked ESCALATED so it surfaces)."""
    user_repo = get_user_repository()
    target = None
    if user_repo is not None:
        assignee = None
        try:
            if task.get("assigned_to"):
                assignee = user_repo.find_by_id(task.get("assigned_to"))
        except Exception:
            assignee = None
        target = resolve_escalation_target(
            user_repo.find_by_role,
            task.get("store_id"),
            assignee or {"user_id": task.get("assigned_to")},
            category=task.get("category"),
        )

    merged = merge_into_twin(repo.find_one, task, target, by=by, now=now)
    if merged:
        fields, entry = merged
        _saved(repo.update(
            task.get("task_id"), {**fields, "history": (task.get("history") or []) + [entry]}
        ))
        return None

    new_level = task.get("escalation_level", 0) + 1
    history_entry = {
        "action": "escalated",
        "level": new_level,
        "reason": reason,
        "from": task.get("assigned_to"),
        "by": by,
        "at": now,
    }
    update: dict = {
        "status": "ESCALATED",
        "escalation_level": new_level,
        "escalation_reason": reason,
        "escalated_at": now,
        "updated_at": now,
        "escalated_by": by,
    }
    if target and target.get("user_id"):
        update["assigned_to"] = target["user_id"]
        update["escalated_to"] = target["user_id"]
        history_entry["to"] = target["user_id"]
    update["history"] = (task.get("history") or []) + [history_entry]
    # Not confirmed -> 503 BEFORE anyone is told "Escalated to you".
    _saved(repo.update(task.get("task_id"), update))
    return target


def _notifications_coll():
    """Return the notifications collection (or None if DB unavailable)."""
    db = get_db()
    if db is None or not getattr(db, "is_connected", True):
        return None
    try:
        return db.get_collection("notifications")
    except Exception:
        return None


async def _escalate_reassign_notify(
    repo, task: dict, *, reason: str, by: str, now: datetime
):
    """Escalate + reassign (resolve owner) then alert the new owner in-app +
    WhatsApp. Returns the resolved target user dict (or None)."""
    target = _escalate_and_reassign(repo, task, reason=reason, by=by, now=now)
    await notify_escalation(_notifications_coll(), target, task, reason, now=now)
    return target


# ============================================================================
# ENDPOINTS: TASK MANAGEMENT
# ============================================================================


# Both "" and "/" — the app uses redirect_slashes=False (to keep CORS
# preflights simple), so both the trailing-slash and bare forms must
# resolve to the same handler. Audit Run #2 found /tasks returning 404
# on prod because the frontend calls api.get('/tasks') without slash.
@router.get("")
@router.get("/")
async def list_tasks(
    status: Optional[str] = Query(None),
    priority: Optional[str] = Query(None),
    assigned_to: Optional[str] = Query(None),
    task_type: Optional[str] = Query(None, alias="type"),
    store_id: Optional[str] = Query(None),
    skip: int = Query(0, ge=0),
    limit: int = Query(50, ge=1, le=100),
    current_user: dict = Depends(get_current_user),
):
    """List tasks with filters (status, priority, assigned_to, type)"""
    repo = get_task_repository()

    filters: dict = {}

    if status:
        # One status or several, comma-separated (the Hub asks for
        # OPEN,IN_PROGRESS). Tolerant: canonical UPPERCASE + legacy lowercase.
        wanted = {canon_status(s) for s in status.split(",") if s.strip()}
        filters["status"] = {"$in": sorted(wanted | {s.lower() for s in wanted})}
    else:
        # The default list: everything but the cancelled (the task total
        # counts the same set -- task_visibility.NOT_CANCELLED).
        filters.update(NOT_CANCELLED)
    if priority:
        filters["priority"] = priority
    if assigned_to:
        filters["assigned_to"] = assigned_to
    if task_type:
        filters["source"] = canon_source(task_type)
    # Who sees what is the visibility rule (owner ruling 2026-10-12): below
    # manager, only your own tasks and your role's at your shop -- the same
    # rule GET /{task_id} opens with, so the list never shows a task that
    # would 404 on opening. An explicit ?store_id narrows to that shop.
    filters = visible({**filters, **_shop_filter(store_id, current_user)}, current_user)

    # A read that fails is a 503 (R26): "0 tasks" must mean none were found.
    tasks = [
        _canon_task_out(t) for t in _strict(repo, "find_many", filters, skip=skip, limit=limit)
    ]
    _enrich_assignee_names(tasks)
    total = _strict(repo, "count", filters)

    return {"tasks": tasks, "total": total}


# Both bare and slashed paths — Phase 6.13 follow-up to 6.10. POST
# variants were still 404/405'ing because the earlier sweep only
# touched GET handlers.
@router.post("", status_code=201)
@router.post("/", status_code=201)
async def create_task(
    task: TaskCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a new task (P0-P4 priority, manual/sop/system type)"""
    repo = get_task_repository()

    if repo is None:
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    due_at = task.due_at or task.due_date
    if due_at is None:
        raise HTTPException(status_code=422, detail="due_at (or due_date) is required")
    now = utc_now_naive()

    user_id = current_user.get("user_id")
    store_id = current_user.get("active_store_id")
    # A role name ("cashier") is stored as the role ("CASHIER"); anyone else
    # named must pass the SAME rule the edit / reassign / escalate doors use
    # (R27) -- checked below, before anything is written, so no orphan task.
    assignee = task.assigned_to.strip()
    is_role = assignee.upper() in VALID_ROLES
    if is_role:
        assignee = assignee.upper()

    # R44 / D49: one request key is ONE task. The key fixes the task id, and
    # the task id is the document _id -- unique in every Mongo collection --
    # so two overlapping submits cannot both insert (no new index needed).
    # The same key with the same content returns the task already made; the
    # same key with CHANGED content is refused (409), never acknowledged as
    # if the edited form had been saved.
    request_key = (task.client_request_id or "").strip() or None
    fingerprint = _create_fingerprint(task, assignee, due_at, store_id) if request_key else None
    task_id = _keyed_task_id(user_id, request_key) if request_key else generate_task_id()
    if request_key:
        existing = _keyed_existing(repo, task_id, user_id, request_key)
        if existing:
            return _replay_or_conflict(existing, fingerprint)

    # Optional attachment: validate the referenced file actually exists in the
    # store BEFORE persisting (a forged/missing id -> 400, not a later 404 at
    # download time -- mirrors the GRN attachment gate). Storage-down -> 503.
    attachment = None
    if task.attachment_file_id and str(task.attachment_file_id).strip():
        fid = str(task.attachment_file_id).strip()
        _authorise_attachment(fid, current_user)
        attachment = {
            "file_id": fid,
            "filename": task.attachment_filename,
            "mime_type": task.attachment_mime,
        }

    if not is_role:
        _named_target(assignee, {"store_id": store_id})

    task_data = {
        "task_id": task_id,
        "title": task.title,
        "description": task.description,
        "category": task.category or "General",
        "priority": task.priority,  # P0-P4
        "status": "OPEN",
        "source": canon_source(task.source or task.type),  # SYSTEM | USER | SOP
        "assigned_to": assignee,
        "assigned_by": current_user.get("user_id"),
        # Raised by hand: the one marker that makes assigned_by the task's
        # creator, who keeps seeing it (services/task_visibility.py).
        "created_via": MANUAL,
        "store_id": store_id,
        "due_at": due_at,
        "attachment": attachment,
        "client_request_id": request_key,
        "request_fingerprint": fingerprint,
        "created_at": now,
        "updated_at": now,
        "escalation_level": 0,
        "history": [
            {
                "status": "OPEN",
                "timestamp": now,
                "by": current_user.get("user_id"),
                "notes": "Task created",
            }
        ],
    }

    try:
        result = repo.create(task_data, raise_on_duplicate=True) if request_key else repo.create(task_data)
    except Exception as exc:  # noqa: BLE001 -- only DuplicateKeyError is re-raised
        # The overlapping submit that lost the insert: answer from the winner.
        existing = _keyed_existing(repo, task_id, user_id, request_key) if request_key else None
        if existing:
            return _replay_or_conflict(existing, fingerprint)
        raise HTTPException(status_code=503, detail=_TASKS_DOWN) from exc

    if result:
        return {
            "task_id": result.get("task_id"),
            "message": "Task created successfully",
        }

    # The write may or may not have landed: a retry with the same key returns
    # the task if it did, and creates it once if it did not.
    raise HTTPException(status_code=503, detail="Could not confirm the task was saved. Try again.")


def _keyed_task_id(user_id, request_key: str) -> str:
    """The task id one person's one request key always gives. Longer than a
    generate_task_id() id (8 hex), so it never collides with one."""
    digest = hashlib.sha256(f"{user_id}\x00{request_key}".encode("utf-8")).hexdigest()
    return f"TASK-R{digest[:12].upper()}"


def _keyed_existing(repo, task_id: str, user_id, request_key: str):
    """The task one person's one request key already made: the keyed id, OR a
    row saved before keyed ids existed (a random id carrying the same
    (assigned_by, client_request_id)) -- so a form whose reply was lost
    across the upgrade still gets ONE task (Codex #1431 round 2)."""
    return _strict(repo, "find_one", {
        "$or": [
            {"task_id": task_id},
            {"assigned_by": user_id, "client_request_id": request_key},
        ]
    })


def _fingerprint(material: dict) -> str:
    due = material["due_at"]
    if isinstance(due, datetime):
        # Mongo keeps naive UTC to the millisecond: compare at that precision.
        due = due.astimezone(timezone.utc).replace(tzinfo=None) if due.tzinfo else due
        due = due.replace(microsecond=due.microsecond // 1000 * 1000).isoformat()
    material = {**material, "due_at": due}
    return hashlib.sha256(json.dumps(material, sort_keys=True, default=str).encode("utf-8")).hexdigest()


def _create_fingerprint(task: "TaskCreate", assignee: str, due_at: datetime, store_id) -> str:
    """What the person asked for in one create, so a retry can be told apart
    from an edited form sent under the same key."""
    return _fingerprint({
        "title": task.title,
        "description": task.description,
        "category": task.category or "General",
        "priority": task.priority,
        "assigned_to": assignee,
        "due_at": due_at,
        "source": canon_source(task.source or task.type),
        "attachment_file_id": (task.attachment_file_id or "").strip() or None,
        "store_id": store_id,
    })


def _row_fingerprint(row: dict) -> str:
    """The same fingerprint worked out from a stored task -- for a keyed row
    saved before fingerprints were stored."""
    assignee = str(row.get("assigned_to") or "").strip()
    return _fingerprint({
        "title": row.get("title"),
        "description": row.get("description"),
        "category": row.get("category") or "General",
        "priority": row.get("priority"),
        "assigned_to": assignee.upper() if assignee.upper() in VALID_ROLES else assignee,
        "due_at": row.get("due_at"),
        "source": canon_source(row.get("source")),
        "attachment_file_id": ((row.get("attachment") or {}).get("file_id") or None),
        "store_id": row.get("store_id"),
    })


def _replay_or_conflict(existing: dict, fingerprint) -> dict:
    task_id = existing.get("task_id")
    # The ORIGINAL request's stored fingerprint is the only intent a retry is
    # compared with: a later edit to the task never becomes an "original"
    # (Codex #1431 R3-B). Only a row saved before fingerprints were stored
    # falls back to the one its saved content gives.
    original = existing.get("request_fingerprint") or _row_fingerprint(existing)
    if fingerprint == original:
        return {"task_id": task_id, "message": "Task already created", "replayed": True}
    raise HTTPException(
        status_code=409,
        detail=(
            f"This form was already saved as task {task_id} "
            f"(\"{existing.get('title')}\"). Your later changes were NOT saved. "
            f"Open {task_id} to change it, or close this form and start a new task."
        ),
    )


# ============================================================================
# ENDPOINTS: TASK ATTACHMENTS (owner item #5 — file-sharing via tasks)
# ============================================================================
# Sharing a file with a colleague is now "create a task assigned to them with
# the file attached" (replaces the Hub "Send a file" handoff). The bytes are
# stored in the same GridFS file store the handoffs / GRN / expense-bill flows
# use. Upload returns a file_id; create/update persists it on the task doc;
# download streams it with the same store-scope/role gate as opening the task.


@router.post("/upload-file")
async def upload_task_file(
    file: UploadFile = File(...),
    current_user: dict = Depends(get_current_user),
):
    """Upload a file (image or PDF, <=25 MB) and get back a file_id to attach to
    a task. Mirrors the GRN / expense-bill upload pattern: size + MIME
    validation, then store.put(...). Persists the bytes durably (Railway disk is
    ephemeral). 503 if storage is unavailable."""
    if not file.filename:
        raise HTTPException(status_code=400, detail="No file provided")

    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Empty file")
    if len(content) > MAX_FILE_SIZE_BYTES:
        raise HTTPException(
            status_code=400,
            detail=f"File exceeds {MAX_FILE_SIZE_BYTES // (1024 * 1024)} MB cap",
        )
    mime = (file.content_type or "").lower()
    if mime not in ALLOWED_MIME_TYPES:
        raise HTTPException(
            status_code=400,
            detail=(
                f"File type '{mime}' not allowed. Accepted: "
                f"{sorted(ALLOWED_MIME_TYPES)}"
            ),
        )

    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")

    file_id = store.put(
        content=content,
        filename=file.filename,
        mime_type=mime,
        metadata={
            "kind": "task_attachment",
            "store_id": current_user.get("active_store_id"),
            "uploaded_by": current_user.get("user_id"),
        },
    )
    if not file_id:
        raise HTTPException(status_code=500, detail="File store write failed")

    return {
        "file_id": file_id,
        "filename": file.filename,
        "mime": mime,
        "size": len(content),
        "persisted": True,
    }


@router.get("/{task_id}/file")
async def download_task_file(
    task_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Stream a task's attached file. Permission: anyone who can SEE the task
    (same store-scope gate as opening it) may fetch its file."""
    repo = get_task_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail="Database not available")

    # Same door as GET /{task_id}: only a task the caller may see.
    task = _visible_task(repo, task_id, current_user)

    attachment = task.get("attachment") or {}
    file_id = attachment.get("file_id")
    if not file_id:
        raise HTTPException(status_code=404, detail="No file attached to this task")

    store = get_file_store()
    if store is None:
        raise HTTPException(status_code=503, detail="File storage unavailable")
    # Defence in depth behind _authorise_attachment: even if a foreign id were
    # somehow persisted on a task (a legacy row, a future write path), this
    # route will only ever stream THIS router's own kind of file. A wrong-kind
    # id reads as "no longer available", never as bytes.
    rec = store.get(file_id, require_kind=_TASK_ATTACHMENT_KIND)
    if rec is None:
        raise HTTPException(status_code=404, detail="File no longer available")

    file_content, filename, file_mime = rec
    return StreamingResponse(
        io.BytesIO(file_content),
        media_type=file_mime,
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@router.get("/my-tasks")
async def get_my_tasks(
    status: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get current user's assigned tasks"""
    repo = get_task_repository()

    filters: dict = {"assigned_to": current_user.get("user_id")}

    if status:
        canon = canon_status(status)
        filters["status"] = {"$in": list({canon, canon.lower()})}
    else:
        # By default, exclude completed/cancelled (tolerant of legacy casing).
        filters["status"] = {
            "$in": [
                "OPEN",
                "IN_PROGRESS",
                "ESCALATED",
                "open",
                "in_progress",
                "escalated",
            ]
        }

    # limit=0 -> unbounded (PR-#522 idiom): find_many's default limit=100
    # silently dropped tasks past the first 100 from the user's work list.
    tasks = [
        _canon_task_out(t)
        for t in _strict(
            repo,
            "find_many",
            visible(filters, current_user),
            sort=[("priority", 1), ("due_at", 1)],
            limit=0,
        )
    ]
    _enrich_assignee_names(tasks)

    return {"tasks": tasks, "total": len(tasks)}


@router.get("/overdue")
async def get_overdue_tasks(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get overdue tasks for escalation"""
    repo = get_task_repository()

    # Same scope as GET /tasks and GET /tasks/summary (counts equal lists).
    filters = visible(
        {**overdue_filter(), **_shop_filter(store_id, current_user)}, current_user
    )

    # limit=0 -> unbounded (PR-#522 idiom): the default limit=100 silently hid
    # overdue tasks past the first 100 from the escalation view.
    tasks = [
        _canon_task_out(t)
        for t in _strict(repo, "find_many", filters, sort=[("due_at", 1)], limit=0)
    ]
    _enrich_assignee_names(tasks)

    return {"tasks": tasks, "total": len(tasks)}


# IMPORTANT: GET /{task_id} is registered at the BOTTOM of this file via
# `router.add_api_route(...)`, NOT here. FastAPI matches routes in the
# order they're registered, and a `/{task_id}` decorator here would
# shadow every specific GET below it (`/checklists`, `/summary`,
# `/sop-templates`, ...) — they'd resolve to this handler with
# task_id="summary" etc. and return 404 ("Task not found"). The Hub's
# OPEN TASKS card silently rendered "—" because of exactly that bug.
async def get_task(
    task_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Get task by ID"""
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    task = _canon_task_out(_visible_task(repo, task_id, current_user))
    # The same people names the list carries (one shape for one task): the
    # panel re-reads a task after a save and must not fall back to user ids.
    _enrich_assignee_names([task])
    return task


@router.patch("/{task_id}")
async def update_task(
    task_id: str,
    update: TaskUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Update task (status, notes, reassign).

    Lifecycle guards:
    * Terminal tasks (COMPLETED / CANCELLED) cannot be modified at all.
    * Reassignment via PATCH is blocked on terminal tasks.
    * Backward status transitions (e.g. COMPLETED -> OPEN) are rejected.
    """
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    existing = _visible_task(repo, task_id, current_user)
    if "due_at" in update.model_fields_set:
        # Includes the legacy due_date spelling and self-assigned tasks.
        # Visibility never grants staff authority to postpone a deadline.
        await _managers_only(current_user)
    if update.assigned_to or (update.status and canon_status(update.status) == "CANCELLED"):
        await _managers_only(current_user)

    current_status = canon_status(existing.get("status"))

    # Block ALL modifications to terminal tasks to prevent history rewriting.
    if current_status in TERMINAL_STATUSES:
        if current_status == "CANCELLED" and update.status and canon_status(update.status) == "CANCELLED":
            # A cancel whose answer was lost (503) landed: the re-press settles
            # the flags it left open (idempotent, never raises).
            _ensure_may_close(existing, current_user)
            from ..services.catalog_flags import on_task_closed

            on_task_closed(existing, current_user, "CANCELLED")
        raise HTTPException(
            status_code=400,
            detail=f"Cannot modify a task in '{current_status}' status.",
        )

    if update.assigned_to:
        _named_target(update.assigned_to, existing)

    update_data = {}

    if update.title:
        update_data["title"] = update.title
    if update.description is not None:
        update_data["description"] = update.description
    if update.priority:
        update_data["priority"] = update.priority
    if update.status:
        new_status = canon_status(update.status)
        # Enforce valid forward-only transitions.
        # Allowed: any non-terminal -> any other non-terminal (e.g. OPEN->IN_PROGRESS,
        # ESCALATED->IN_PROGRESS after de-escalation), or non-terminal -> terminal.
        # Blocked: moving OUT of a terminal status (caught above) or setting a
        # terminal status without going through the dedicated /complete endpoint
        # (which records completed_at / completed_by).  COMPLETED is routed to
        # POST /{id}/complete; CANCELLED is allowed here (manager can cancel).
        if new_status == "COMPLETED":
            raise HTTPException(
                status_code=400,
                detail="Use POST /{task_id}/complete to complete a task (records "
                "completion notes, completed_by, completed_at).",
            )
        if new_status == "CANCELLED":
            _ensure_may_close(existing, current_user)
            # A cancel closes the task by hand, as Complete does (D122(5)).
            await _before_closed_by_hand(existing, current_user)
        update_data["status"] = new_status
        update_data["history"] = (existing.get("history") or []) + [
            {
                "action": "status_change",
                "from": current_status,
                "to": new_status,
                "by": current_user.get("user_id"),
                "at": utc_now_naive(),
            }
        ]
    note_push = None
    if update.notes:
        # R05: a note is ADDED to an attributed trail, never written over the
        # last one. `notes` keeps the latest text for older readers; a note
        # stored before the trail existed is carried into it first.
        entry = {
            "text": update.notes,
            "by": current_user.get("user_id"),
            "by_name": current_user.get("full_name") or current_user.get("name")
            or current_user.get("username"),
            "at": utc_now_naive(),
        }
        entries = [entry]
        if existing.get("notes") and not existing.get("notes_log"):
            entries.insert(0, {"text": existing["notes"], "by": None, "at": existing.get("updated_at"),
                               "legacy": True})
        note_push = {"notes_log": {"$each": entries}}
        update_data["notes"] = update.notes
    if update.assigned_to:
        update_data["assigned_to"] = update.assigned_to
    if update.due_at is not None:
        update_data["due_at"] = update.due_at
        if "due_date" in existing:
            update_data["due_date"] = update.due_at
        update_data["history"] = update_data.get("history", existing.get("history") or []) + [{
            "action": "due_date_change", "from": existing.get("due_at") or existing.get("due_date"),
            "to": update.due_at, "by": current_user.get("user_id"), "at": utc_now_naive(),
        }]
    if update.attachment_file_id is not None:
        fid = str(update.attachment_file_id).strip()
        if fid:
            _authorise_attachment(fid, current_user)
            update_data["attachment"] = {
                "file_id": fid,
                "filename": update.attachment_filename,
                "mime_type": update.attachment_mime,
            }
        else:
            # Empty string clears the attachment (the blob is swept by NEXUS).
            update_data["attachment"] = None

    if update_data:
        update_data["updated_at"] = utc_now_naive()
        # push only when there is a note: other repository doubles take (id, data).
        _saved(repo.update(task_id, update_data, **({"push": note_push} if note_push else {})))
        if update_data.get("status") == "CANCELLED":
            # A catalogue-flag task: cancelling it withdraws its open flags
            # (services/catalog_flags, the one rule; fail-soft).
            from ..services.catalog_flags import on_task_closed

            on_task_closed(existing, current_user, "CANCELLED")
        return {"task_id": task_id, "message": "Task updated"}

    return {"task_id": task_id, "message": "No changes made"}


async def _before_closed_by_hand(task: dict, current_user: dict) -> None:
    """THE rule for a person closing a task by hand, whichever door closes it
    (Complete, or a manager's Cancel through the task update): the record the
    task stands for is settled or asked first, BEFORE the task changes."""
    ref = str(task.get("source_ref") or "")
    if ref.startswith("return_restock_blocked:"):
        # D122(5) / D109(3): while the return's units are still out the close
        # is refused once (409: press Update stock); otherwise the return
        # records who closed its task (503: the task stays open).
        from .returns import note_stock_task_closed

        await note_stock_task_closed(ref.split(":", 1)[1], current_user, task)
    elif ref.startswith("return_cash_owed:"):
        # D123: a payout already stored settles the return as paid.
        from .returns import settle_owed_for_task

        settle_owed_for_task(ref.split(":", 1)[1], current_user)


@router.patch("/{task_id}/complete")
async def complete_task(
    task_id: str,
    completion: TaskComplete,
    current_user: dict = Depends(get_current_user),
):
    """Complete a task with completion notes"""
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    task = _visible_task(repo, task_id, current_user)
    _ensure_may_close(task, current_user)
    _ensure_cashier_may_complete(task, current_user)

    current_status = canon_status(task.get("status"))

    # Block re-completing or completing a cancelled task.
    if current_status in TERMINAL_STATUSES:
        if current_status == "COMPLETED":
            # A completion whose answer was lost (503) landed: the re-press
            # settles the flags it left open (idempotent, never raises).
            from ..services.catalog_flags import on_task_closed

            on_task_closed(task, current_user, "COMPLETED")
        raise HTTPException(
            status_code=400,
            detail=f"Task is already in '{current_status}' status and cannot be completed.",
        )

    await _before_closed_by_hand(task, current_user)

    now = utc_now_naive()
    result = repo.update(
        task_id,
        {
            "status": "COMPLETED",
            "completed_at": now,
            "updated_at": now,
            "completion_notes": completion.completion_notes,
            "completed_by": current_user.get("user_id"),
            "history": (task.get("history") or [])
            + [
                {
                    "action": "completed",
                    "from": current_status,
                    "by": current_user.get("user_id"),
                    "notes": completion.completion_notes,
                    "at": now,
                }
            ],
        },
    )

    # An unconfirmed completion may have landed (ACK lost): D147 wording, so
    # staff open the task, where a re-press reads the stored COMPLETED (400).
    _saved(result)
    # A catalogue-flag task: completing it fixes its flags (the one rule
    # in services/catalog_flags; fail-soft, the completion stands).
    from ..services.catalog_flags import on_task_closed

    on_task_closed(task, current_user, "COMPLETED")
    return {"task_id": task_id, "status": "COMPLETED", "message": "Task completed"}


# ============================================================================
# ENDPOINTS: DAILY CHECKLISTS
# ============================================================================


@router.get("/checklists")
async def get_daily_checklists(
    checklist_type: str = Query(..., alias="type"),  # opening, closing, stock_count
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Get daily checklists (opening, closing, stock count)"""
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    active_store = store_in_view(store_id, current_user, one_shop=True)

    # Get SOP template for this checklist type
    filters = {"type": checklist_type, "store_id": active_store, "active": True}

    # This would query sop_templates collection
    # For now, return structure
    return {
        "type": checklist_type,
        "store_id": active_store,
        "items": ["Check inventory", "Verify stock count", "Update system"],
        "completed_items": [False, False, False],
        "progress": "0/3",
    }


@router.post("/checklists/{checklist_type}/complete-item")
async def complete_checklist_item(
    checklist_type: str,
    completion: ChecklistItemComplete,
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Mark a checklist item as done"""
    active_store = store_in_view(store_id, current_user, writing=True)

    return {
        "checklist_type": checklist_type,
        "item_index": completion.item_index,
        "completed": completion.completed,
        "message": "Checklist item updated",
    }


# ============================================================================
# ENDPOINTS: AUTO-GENERATION & SOPs
# ============================================================================


@router.post("/auto-generate")
async def auto_generate_daily_tasks(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(_managers_only),
):
    """Issue today's daily tasks from this store's DAILY SOP templates.

    One task PER NAMED PERSON on each template (owner ruling 2026-09-03), not
    one task for whoever pressed the button. Roles on a template resolve to the
    people holding them in this store. Nothing is generated when the store has
    configured no templates - a fabricated checklist is worse than none.
    Re-running on the same day tops up what is missing rather than duplicating.
    """
    repo = get_task_repository()
    active_store = store_in_view(store_id, current_user, writing=True)

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    # Persisted DAILY templates assigned to this store (or global).
    templates: list = []
    scol = _sop_collection()
    if scol is not None:
        try:
            templates = list(
                scol.find(
                    {
                        "frequency": "DAILY",
                        "is_active": {"$ne": False},
                        "$or": [{"store_id": active_store}, {"store_id": None}],
                    },
                    {"_id": 0},
                )
            )
        except Exception:
            templates = []

    now = utc_now_naive()
    generated_count = 0
    unassigned: list = []

    # ------------------------------------------------------------------
    # WHO the SOP is actually for
    # ------------------------------------------------------------------
    # Owner ruling 2026-09-03: "instead of assigning it to store manager,
    # Cashier, optom, assign it to individuals like sameer, rupesh and so".
    #
    # Every generated task used to be assigned to WHOEVER PRESSED THE BUTTON,
    # no matter what the template said. So the manager who ran the morning
    # generate received the cashier's cash-drawer SOP, the optometrist's
    # room-prep SOP and every other one - and nobody else on the floor
    # received anything at all. The template's `assigned_users` field was
    # written by the editor and read by NOTHING.
    #
    # A role on a template is resolved to the PEOPLE holding it in this store,
    # so an SOP set to CASHIER becomes Sameer's task and Rupesh's task, by
    # name. A task is always somebody's; a job title cannot do the work.
    user_repo = get_user_repository()

    def _assignees(tpl: dict) -> list:
        """User ids this template's daily task belongs to, deduped, in order."""
        ids: list = []
        seen = set()

        def _add(uid):
            if uid and uid not in seen:
                seen.add(uid)
                ids.append(uid)

        for uid in tpl.get("assigned_users") or []:
            # Codex review of #1374: a legacy name the issuing shop may not
            # reach (another shop's, a leaver, nobody) is skipped -- the task
            # would show them this shop's procedure.
            try:
                _named_target(uid, {"store_id": active_store})
            except HTTPException:
                logger.warning(
                    "[SOP] %s: skipped assignee %s, not an active colleague at %s",
                    tpl.get("template_id"), uid, active_store,
                )
                continue
            _add(uid)
        # Roles resolve to the named people holding them IN THIS STORE. A role
        # is a way of naming a group of people, never an assignee itself.
        if user_repo is not None:
            for role in tpl.get("assigned_roles") or []:
                try:
                    for u in user_repo.find_by_role(role, active_store) or []:
                        _add(u.get("user_id") or u.get("id"))
                except Exception:
                    continue
        return ids

    def _make_task(title, description, category, items, template_id=None, assignee=None, required_role=None):
        return {
            "task_id": generate_task_id(),
            "title": title,
            "description": description,
            "category": category or "Operations",
            "priority": "P2",
            "status": "OPEN",
            "source": "SOP",
            "assigned_to": assignee or current_user.get("user_id"),
            "required_role": required_role,
            # The SOP issued it, not the manager who pressed the button.
            "assigned_by": "system",
            "store_id": active_store,
            "due_at": now + timedelta(days=1),
            "created_at": now,
            "updated_at": now,
            "escalation_level": 0,
            "sop_template_id": template_id,
            "checklist_items": [{"text": t, "completed": False} for t in items],
        }

    if templates:
        # What today already issued. Without this, pressing "generate" a second
        # time hands every member of staff a duplicate of every SOP - a hazard
        # the old code got away with only because it issued ONE task per
        # template, to one person.
        # created_at is a STORED INSTANT (written by _add_timestamps), so the
        # window must be the IST business day expressed in that frame, not
        # the box clock's midnight (BUG-104: a UTC midnight is 05:30 IST, so
        # every SOP issued before then read as 'yesterday' and was re-issued).
        day_start = ist_day_start_utc(ist_today())
        issued_today = set()
        try:
            for t in repo.find_many(
                {
                    "store_id": active_store,
                    "source": "SOP",
                    "created_at": {
                        "$gte": day_start,
                        "$lt": day_start + timedelta(days=1),
                    },
                }
            ):
                issued_today.add((t.get("sop_template_id"), t.get("assigned_to")))
        except Exception:
            issued_today = set()

        for tpl in templates:
            items = [s.get("instruction") for s in (tpl.get("steps") or [])]
            people = _assignees(tpl)
            if not people:
                # Nobody has been given this procedure. Still issue it, so the
                # work does not silently stop happening, but name the template
                # in the response so a manager can assign it to a real person.
                unassigned.append(tpl.get("title") or tpl.get("template_id"))
                people = [current_user.get("user_id")]
            for uid in people:
                if (tpl.get("template_id"), uid) in issued_today:
                    continue
                task_data = _make_task(
                    tpl.get("title") or "Daily SOP",
                    tpl.get("description") or "Daily SOP checklist",
                    tpl.get("category"),
                    items,
                    template_id=tpl.get("template_id"),
                    assignee=uid,
                    required_role="CASHIER" if requires_cashier(tpl) else None,
                )
                if repo.create(task_data):
                    generated_count += 1
    elif not templates:
        # NO TEMPLATES CONFIGURED -> GENERATE NOTHING.
        #
        # This used to fall back to a built-in starter set, which meant a shop
        # that had never written an SOP was ISSUED REAL DAILY TASKS from
        # invented procedure - "verify the starting float is Rs 5,000",
        # "retain Rs 5,000 overnight", "collect a minimum 50% advance". Not a
        # placeholder on a screen: actual work, assigned to actual staff, in
        # figures nobody at this company chose.
        #
        # An empty checklist is honest. A fabricated one is worse than none,
        # because staff cannot tell it from policy the owner wrote.
        return {
            "generated": 0,
            "message": (
                "No SOP templates are configured for this store, so no daily "
                "tasks were generated. Add the store's real procedures under "
                "Tasks > SOPs."
            ),
        }

    message = f"Generated {generated_count} daily task(s) from SOP templates"
    if unassigned:
        # Named, not counted: a manager has to open each one and put a person
        # on it. Saying "3 templates have no assignee" is not actionable.
        message += (
            ". These have nobody assigned, so they went to you - "
            "give each one a person under Tasks > SOPs: "
            + ", ".join(unassigned)
        )
    return {
        "generated": generated_count,
        "unassigned_templates": unassigned,
        "message": message,
    }


# ============================================================================
# ENDPOINTS: ESCALATION MANAGEMENT
# ============================================================================


@router.post("/{task_id}/acknowledge")
async def acknowledge_task(
    task_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Acknowledge a task (prevent escalation)"""
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    task = _visible_task(repo, task_id, current_user)

    current_status = canon_status(task.get("status"))

    # Only OPEN tasks need to be acknowledged (idempotent for IN_PROGRESS).
    if current_status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot acknowledge a task in '{current_status}' status.",
        )
    if current_status == "IN_PROGRESS":
        return {
            "task_id": task_id,
            "status": "IN_PROGRESS",
            "message": "Task already acknowledged",
        }

    now = utc_now_naive()
    _saved(
        repo.update(
            task_id,
            {
                "status": "IN_PROGRESS",
                "acknowledged_at": now,
                "updated_at": now,
                "acknowledged_by": current_user.get("user_id"),
            },
        )
    )
    return {
        "task_id": task_id,
        "status": "IN_PROGRESS",
        "message": "Task acknowledged",
    }


@router.post("/{task_id}/escalate")
async def escalate_task(
    task_id: str,
    escalate_to: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Manually escalate a task. If `escalate_to` is omitted, the next owner is
    resolved automatically up the role ladder (Store Manager -> Area Manager ->
    Admin -> Superadmin) scoped to the task's store. Naming the person hands
    the task to them -- a reassignment, so managers only, like /reassign."""
    if escalate_to:
        await _managers_only(current_user)
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    task = _visible_task(repo, task_id, current_user)

    from ..services import catalog_flags

    if catalog_flags.is_flag_task(task):
        # The same rule as the SLA scan (task_sla.should_escalate): it stays
        # with the people who may clear a flag.
        raise HTTPException(
            status_code=400,
            detail="A catalogue flag task stays with the catalogue team - it is not escalated.",
        )

    current_status = canon_status(task.get("status"))
    if current_status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot escalate a task in '{current_status}' status.",
        )

    # Storm guard (P3): cap manual escalation at the top of the ladder, exactly
    # like the AUTO path (should_escalate stops at MAX_ESCALATION_LEVEL). Once a
    # task is at/above the top rung there is no higher owner; without this the
    # manual button kept bumping escalation_level + history unboundedly with
    # escalated_to=null. Return 200 (no-op) so the UI doesn't error.
    if int(task.get("escalation_level", 0) or 0) >= MAX_ESCALATION_LEVEL:
        return {
            "task_id": task_id,
            "status": canon_status(task.get("status")),
            "escalation_level": int(task.get("escalation_level", 0) or 0),
            "escalated_to": task.get("escalated_to"),
            "message": "Task already at the top of the escalation ladder",
        }

    now = utc_now_naive()
    by = current_user.get("user_id")

    if escalate_to:
        # Explicit target chosen by a manager -- reassign ownership to them.
        target_user = _named_target(escalate_to, task)
        new_level = task.get("escalation_level", 0) + 1
        history_entry = {
            "action": "escalated",
            "level": new_level,
            "reason": "manual",
            "from": task.get("assigned_to"),
            "to": escalate_to,
            "by": by,
            "at": now,
        }
        _saved(repo.update(
            task_id,
            {
                "status": "ESCALATED",
                "assigned_to": escalate_to,
                "escalated_to": escalate_to,
                "escalated_at": now,
                "updated_at": now,
                "escalation_level": new_level,
                "escalated_by": by,
                "history": (task.get("history") or []) + [history_entry],
            },
        ))
        # Alert the explicit target (in-app + WhatsApp).
        await notify_escalation(
            _notifications_coll(),
            target_user,
            task,
            "manual",
            now=now,
        )
        return {
            "task_id": task_id,
            "status": "ESCALATED",
            "escalation_level": new_level,
            "escalated_to": escalate_to,
            "message": "Task escalated",
        }

    # Auto-resolve up the ladder.
    target = await _escalate_reassign_notify(
        repo, task, reason="manual", by=by, now=now
    )
    # The person above already holds this task's twin (merge_into_twin): it
    # was closed into that one -- say so, never "no higher owner" (R1-50).
    after = repo.find_by_id(task_id) or {}
    if canon_status(after.get("status")) == "COMPLETED":
        return {
            "task_id": task_id,
            "status": "COMPLETED",
            "escalation_level": int(task.get("escalation_level", 0) or 0),
            "escalated_to": None,
            "message": after.get("completion_notes") or "Task closed into the one already above it",
        }
    return {
        "task_id": task_id,
        "status": "ESCALATED",
        "escalation_level": task.get("escalation_level", 0) + 1,
        "escalated_to": (target or {}).get("user_id"),
        "message": (
            f"Task escalated to {target.get('user_id')}"
            if target
            else "Task escalated (no higher owner found)"
        ),
    }


# ---------------------------------------------------------------------------
# SLA auto-escalation scan bounds (F14)
# ---------------------------------------------------------------------------
# The scan used to read ONE UNORDERED slice (limit=500 here, .limit(200) in the
# TASKMASTER tick), so at scale a genuinely SLA-breached P0/P1 that happened to
# sit outside that arbitrary slice NEVER escalated -- the ladder managers rely
# on silently stopped working for exactly the busiest stores. It is now ordered
# (most-overdue first) and PAGED through the whole candidate set:
#   * PAGE_SIZE   -- candidate docs held in memory at once (bounded memory),
#   * MAX_PAGES   -- hard stop so a pathological collection can't spin forever,
#   * MAX_ACTIONS -- hard stop on escalations per run (notification-storm guard).
# TASKMASTER mirrors these values (agents/implementations/taskmaster.py) so the
# 5-minute tick and this endpoint scan identically.
ESCALATION_SCAN_PAGE_SIZE = 500
ESCALATION_SCAN_MAX_PAGES = 40  # 40 * 500 = 20,000 candidates per run
ESCALATION_SCAN_MAX_ACTIONS = 1000

# Ordering for the candidate scan: most-overdue first. A task with no due_at
# sorts first (Mongo orders missing/null before values) -- correct, because
# those are ack-clock candidates whose breach is measured from created_at, and
# the secondary key puts the oldest of them first.
ESCALATION_SCAN_SORT = [("due_at", 1), ("created_at", 1)]


def build_escalation_candidate_filter(store_id: Optional[str] = None) -> dict:
    """Server-side candidate filter for the SLA scan (shared shape with
    TASKMASTER).

    Every NON-TERMINAL task, including already-ESCALATED ones (an ignored task
    climbs the ladder again on each fresh breach), but EXCLUDING tasks that have
    topped out the ladder: should_escalate() always returns False at/above
    MAX_ESCALATION_LEVEL, so those are pure scan ballast that accumulates
    forever and would crowd live breaches out of the page window. ``$not/$gte``
    (rather than ``$lt``) so a doc with no escalation_level field still matches.

    We deliberately do NOT pre-filter on a date: a task can breach its ACK clock
    long before it is ever past due, and created_at/due_at are string-typed on
    legacy rows (Mongo type-bracketing would silently drop them from a
    Date-bounded query -- the same class of bug as F13 above). The precise
    decision stays with the pure should_escalate()."""
    filters: dict = {
        "status": {
            "$in": [
                "OPEN",
                "IN_PROGRESS",
                "ESCALATED",
                "open",
                "in_progress",
                "escalated",
            ]
        },
        "escalation_level": {"$not": {"$gte": MAX_ESCALATION_LEVEL}},
    }
    if store_id:
        filters["store_id"] = store_id
    return filters


@router.post("/auto-escalate-overdue")
async def auto_escalate_overdue_tasks(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Trigger auto-escalation of overdue tasks (admin endpoint)"""
    repo = get_task_repository()

    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    # A write (it escalates and reassigns): the shop it acts on, never the
    # reserved no-shop id -- an admin's top-bar shop when none is named.
    active_store = store_in_view(store_id, current_user, writing=True)

    # Only the tasks the caller can see: a press from the floor must not
    # escalate (and reassign) a colleague's task it may not even open.
    filters = visible(build_escalation_candidate_filter(active_store), current_user)
    now = utc_now_naive()
    sla_cfg = _load_sla_config()

    # Pass 1 -- READ-ONLY. Page through the WHOLE candidate set (most-overdue
    # first) and keep only the tasks that actually breached. Nothing is written
    # here on purpose: escalating mid-scan would move documents relative to the
    # skip window and could push an un-scanned breach past the cursor.
    breached: List[tuple] = []
    scanned = 0
    truncated = False
    for page in range(ESCALATION_SCAN_MAX_PAGES):
        batch = (
            repo.find_many(
                filters,
                sort=ESCALATION_SCAN_SORT,
                skip=page * ESCALATION_SCAN_PAGE_SIZE,
                limit=ESCALATION_SCAN_PAGE_SIZE,
            )
            or []
        )
        if not batch:
            break
        scanned += len(batch)
        for task in batch:
            flag, reason = should_escalate(task, now=now, sla_config=sla_cfg)
            if flag:
                breached.append((task, reason))
        if len(breached) >= ESCALATION_SCAN_MAX_ACTIONS:
            breached = breached[:ESCALATION_SCAN_MAX_ACTIONS]
            truncated = True
            break
        if len(batch) < ESCALATION_SCAN_PAGE_SIZE:
            break
    else:
        # Ran out of pages with a full last page -- more candidates remain.
        truncated = True

    escalated_count = 0
    merged_count = 0
    failed_count = 0
    for task, reason in breached:
        # Resolve the next owner up the role ladder + reassign + notify. A
        # write that was not confirmed alerts nobody and is counted as failed,
        # never as escalated; the rest of the pass carries on.
        try:
            await _escalate_reassign_notify(repo, task, reason=reason, by="system", now=now)
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            failed_count += 1
            continue
        # The person above already held its twin: it was closed into that one
        # (merge_into_twin) -- counted as such, never as an escalation (R1-50).
        after = repo.find_by_id(task.get("task_id")) or {}
        if canon_status(after.get("status")) == "COMPLETED":
            merged_count += 1
        else:
            escalated_count += 1

    return {
        "escalated": escalated_count,
        "merged": merged_count,
        "failed": failed_count,
        "scanned": scanned,
        "truncated": truncated,
        "message": f"Auto-escalated {escalated_count} overdue tasks"
        + (f"; {merged_count} closed into the one already above them" if merged_count else "")
        + (f"; {failed_count} could not be confirmed, run it again" if failed_count else ""),
    }


# ============================================================================
# ENDPOINTS: VARIANCE-DRIVEN AUTOMATION + INTEGRITY DETECTORS
# ============================================================================

_SCAN_ROLES = ("STORE_MANAGER", "AREA_MANAGER", "ADMIN", "ACCOUNTANT")
_INTEGRITY_ROLES = ("STORE_MANAGER", "AREA_MANAGER", "ADMIN")


@router.post("/scan/payment-variance")
async def scan_payment_variance(
    days: int = Query(7, ge=1, le=90),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(require_roles(*_SCAN_ROLES)),
):
    """Scan recent orders for money that doesn't reconcile (overpaid /
    payments-mismatch / delivered-but-unpaid) and raise a SYSTEM task per
    offending order (deduped). Safe to run repeatedly / on a schedule."""
    order_repo = get_order_repository()
    task_repo = get_task_repository()
    if order_repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    active_store = store_in_view(store_id, current_user, one_shop=True)
    # BUG-031 dual window. `orders.created_at` is a BSON Date on every live
    # write path (BaseRepository._add_timestamps stamps utc_now_naive();
    # shopify_ingest persists naive-UTC datetimes), and Mongo type-bracketing
    # means a STRING $gte bound NEVER compares against a Date field -- so the
    # ISO-string cutoff this used matched ZERO orders and the whole
    # payment-variance scan silently reported a permanently clean "no variances
    # found". Match BOTH a datetime window (today's Date-typed rows) AND a
    # string window (any legacy ISO-string created_at, e.g. migrated rows) via
    # $or, mirroring finance._cash_sales_for_window.
    cutoff_dt = utc_now_naive() - timedelta(days=days)
    cutoff_iso = cutoff_dt.isoformat()
    filters: dict = {
        "$or": [
            {"created_at": {"$gte": cutoff_dt}},
            {"created_at": {"$gte": cutoff_iso}},
        ]
    }
    if active_store:
        filters["store_id"] = active_store

    try:
        # Newest-first: now that the window can actually match rows, the 2000
        # cap truncates the OLDEST tail of the window instead of an arbitrary
        # unordered slice.
        orders = (
            order_repo.find_many(filters, sort=[("created_at", -1)], limit=2000) or []
        )
    except Exception:  # noqa: BLE001
        orders = []

    anomalies = payment_anomalies(orders)
    created = 0
    for a in anomalies:
        t = create_system_task(
            task_repo,
            title=f"Payment variance on order {a['order_id']}",
            description=f"{a['kind']}: {a['detail']}. Verify the payment record.",
            priority="P2",
            category="Finance",
            store_id=active_store,
            dedupe_ref=f"payvar:{a['order_id']}",
        )
        if t:
            created += 1

    return {
        "scanned": len(orders),
        "anomalies": len(anomalies),
        "tasks_created": created,
        "details": anomalies[:50],
    }


def _integrity_candidates(repo, filters: dict) -> list:
    """The tasks an integrity check reads (R45). A read that fails is a 503,
    never an empty list: "0 suspect tasks" must mean none were found."""
    return _strict(
        repo, "find_many", filters, limit=1000,
        detail="Could not read tasks for this check. Try again.",
    ) or []


@router.get("/integrity/fake-closures")
async def list_fake_closures(
    days: int = Query(30, ge=1, le=180),
    store_id: Optional[str] = Query(None),
    min_seconds: int = Query(20, ge=1, le=600),
    current_user: dict = Depends(require_roles(*_INTEGRITY_ROLES)),
):
    """Tasks marked complete implausibly fast (possible box-ticking). Read-only."""
    repo = get_task_repository()
    active_store = store_in_view(store_id, current_user)
    cutoff = utc_now_naive() - timedelta(days=days)
    filters: dict = {
        "status": {
            "$in": [
                "COMPLETED",
                "DONE",
                "CLOSED",
                "RESOLVED",
                "completed",
                "done",
                "closed",
            ]
        }
    }
    if active_store:
        filters["store_id"] = active_store

    candidates = _integrity_candidates(repo, visible(filters, current_user))

    flagged = []
    for t in candidates:
        created = t.get("created_at")
        cdt = created if isinstance(created, datetime) else None
        if cdt is not None and cdt < cutoff:
            continue
        if is_suspicious_closure(t, min_seconds=min_seconds):
            flagged.append(_canon_task_out(t))
    return {"flagged": flagged, "count": len(flagged)}


@router.get("/integrity/silent")
async def list_silent_tasks(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(require_roles(*_INTEGRITY_ROLES)),
):
    """OPEN tasks never acknowledged within their ack-SLA window. Read-only;
    the auto-escalator acts on these, this just surfaces them for a manager."""
    repo = get_task_repository()
    active_store = store_in_view(store_id, current_user)
    filters: dict = {"status": {"$in": ["OPEN", "open"]}}
    if active_store:
        filters["store_id"] = active_store

    candidates = _integrity_candidates(repo, visible(filters, current_user))

    silent = silent_tasks(candidates, now=utc_now_naive(), sla_config=_load_sla_config())
    return {"silent": [_canon_task_out(t) for t in silent], "count": len(silent)}


# ============================================================================
# ENDPOINTS: ANALYTICS & REPORTING
# ============================================================================


@router.get("/summary")
async def get_task_summary(
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """Status + overdue counts of the tasks the caller can see -- the same
    scope as GET /tasks and GET /tasks/overdue, so every count equals its list."""
    repo = get_task_repository()
    if repo is None:
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)

    # Every count reads strictly (R26): an outage is a 503, never all zeros.
    class _StrictCounts:
        @staticmethod
        def count(filters):
            return _strict(repo, "count", filters)

    return task_counts(_StrictCounts, current_user, _shop_filter(store_id, current_user))


# ============================================================================
# SLA CONFIG (Tasks/SOP Phase 2)
# ============================================================================
# Persisted per-priority SLA overrides in the `task_sla_config` collection
# (single global doc, config_id="global"). Unset => DEFAULT_SLA (Standard
# matrix). Drives both /auto-escalate-overdue and the TASKMASTER agent.


class SlaRow(BaseModel):
    ack_minutes: int = Field(..., ge=1, le=43200)  # <= 30 days
    grace_minutes: int = Field(..., ge=1, le=43200)


class SlaConfigUpdate(BaseModel):
    matrix: Dict[str, SlaRow]


@router.get("/sla-config")
async def get_sla_config(current_user: dict = Depends(get_current_user)):
    """Return the per-priority SLA matrix (Standard default merged with any
    stored overrides)."""
    col = _sla_config_collection()
    stored = None
    if col is not None:
        try:
            stored = col.find_one({"config_id": "global"}, {"_id": 0})
        except Exception:
            stored = None
    overrides = (stored or {}).get("matrix") or {}
    merged = {p: {**DEFAULT_SLA[p], **(overrides.get(p) or {})} for p in DEFAULT_SLA}
    return {
        "matrix": merged,
        "is_default": not bool(overrides),
        "updated_at": (stored or {}).get("updated_at"),
        "updated_by": (stored or {}).get("updated_by"),
    }


@router.put("/sla-config")
async def update_sla_config(
    payload: SlaConfigUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Persist per-priority SLA overrides. SUPERADMIN / ADMIN only."""
    allowed = {"SUPERADMIN", "ADMIN"}
    if not (set(current_user.get("roles", [])) & allowed):
        raise HTTPException(
            status_code=403, detail="Only SUPERADMIN / ADMIN may edit SLA config"
        )

    clean: dict = {}
    for p, row in payload.matrix.items():
        pu = str(p).upper()
        if pu not in DEFAULT_SLA:
            raise HTTPException(
                status_code=422, detail=f"Unknown priority '{p}' (expected P0-P4)"
            )
        clean[pu] = {"ack_minutes": row.ack_minutes, "grace_minutes": row.grace_minutes}

    col = _sla_config_collection()
    if col is None:
        raise HTTPException(status_code=503, detail="DB unavailable")
    now = utc_now_naive()
    col.update_one(
        {"config_id": "global"},
        {
            "$set": {
                "matrix": clean,
                "updated_at": now,
                "updated_by": current_user.get("user_id"),
            }
        },
        upsert=True,
    )
    merged = {p: {**DEFAULT_SLA[p], **(clean.get(p) or {})} for p in DEFAULT_SLA}
    return {"matrix": merged, "is_default": False, "message": "SLA config updated"}


# ============================================================================
# SOP TEMPLATES (Phase 6.14)
# ============================================================================
# Persisted SOPs in the `sop_templates` collection. Replaces the static
# DEFAULT_CHECKLISTS dict on the frontend so SUPERADMIN can edit items +
# assign templates to roles/users/stores. Phase 4 adds real completion
# tracking in `sop_completions` (one doc per template+store+date) via the
# /sop-checklist endpoints further below.


VALID_SOP_CATEGORIES = {"Operations", "Finance", "Sales", "Clinical", "Workshop"}
VALID_SOP_FREQUENCIES = {"DAILY", "WEEKLY", "MONTHLY", "AD_HOC"}


class SopStep(BaseModel):
    # The step's stable identity (audit R28). Optional on input: the server
    # keeps a known id, matches an unchanged instruction, or mints a new one.
    step_id: Optional[str] = Field(default=None, max_length=40)
    step_number: int = Field(..., ge=1)
    instruction: str = Field(..., min_length=1, max_length=1000)
    warning: Optional[str] = Field(default=None, max_length=500)


def _validate_sop_steps(steps: Optional[List[SopStep]]) -> Optional[List[SopStep]]:
    """Raise ValueError if any step_numbers are duplicated."""
    if not steps:
        return steps
    seen = set()
    for s in steps:
        if s.step_number in seen:
            raise ValueError(
                f"Duplicate step_number {s.step_number} in SOP steps. "
                "Each step must have a unique step_number."
            )
        seen.add(s.step_number)
    return steps


class SopTemplateCreate(BaseModel):
    title: str = Field(..., min_length=3, max_length=500)
    description: Optional[str] = Field(default=None, max_length=2000)
    category: str = "Operations"  # Operations | Finance | Sales | Clinical | Workshop
    frequency: str = "DAILY"  # DAILY | WEEKLY | MONTHLY | AD_HOC
    estimated_time: int = Field(15, ge=1, le=480)  # minutes
    steps: List[SopStep] = []
    assigned_roles: List[str] = []
    assigned_users: List[str] = []
    store_id: Optional[str] = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "SopTemplateCreate":
        if self.category not in VALID_SOP_CATEGORIES:
            raise ValueError(
                f"Invalid category '{self.category}'. "
                f"Must be one of {sorted(VALID_SOP_CATEGORIES)}"
            )
        if self.frequency.upper() not in VALID_SOP_FREQUENCIES:
            raise ValueError(
                f"Invalid frequency '{self.frequency}'. "
                f"Must be one of {sorted(VALID_SOP_FREQUENCIES)}"
            )
        _validate_sop_steps(self.steps)
        return self


class SopTemplateUpdate(BaseModel):
    title: Optional[str] = None
    description: Optional[str] = None
    category: Optional[str] = None
    frequency: Optional[str] = None
    estimated_time: Optional[int] = None
    steps: Optional[List[SopStep]] = None
    assigned_roles: Optional[List[str]] = None
    assigned_users: Optional[List[str]] = None
    is_active: Optional[bool] = None

    @model_validator(mode="after")
    def _validate_fields(self) -> "SopTemplateUpdate":
        if self.category is not None and self.category not in VALID_SOP_CATEGORIES:
            raise ValueError(
                f"Invalid category '{self.category}'. "
                f"Must be one of {sorted(VALID_SOP_CATEGORIES)}"
            )
        if (
            self.frequency is not None
            and self.frequency.upper() not in VALID_SOP_FREQUENCIES
        ):
            raise ValueError(
                f"Invalid frequency '{self.frequency}'. "
                f"Must be one of {sorted(VALID_SOP_FREQUENCIES)}"
            )
        _validate_sop_steps(self.steps)
        return self


def _sop_collection():
    """Return the sop_templates collection (or None if DB unavailable)."""
    db = get_db()
    if db is None or not getattr(db, "is_connected", True):
        return None
    try:
        return db.get_collection("sop_templates")
    except Exception:
        return None


def _sop_completions_collection():
    """Return the sop_completions collection (or None if DB unavailable)."""
    db = get_db()
    if db is None or not getattr(db, "is_connected", True):
        return None
    try:
        return db.get_collection("sop_completions")
    except Exception:
        return None


def _sop_in_reach(template_id: str, current_user: dict, *, editing: bool = False):
    """THE SOP-template door (audit R02): every read and write of one template
    opens it here. A shop's template is its own shops' only (can_access_store_
    scoped: AREA_MANAGER his shops, admins every shop) -- another shop's reads
    404, the same as a missing one. A chain-wide template (no store_id) is
    every shop's procedure: anyone may read and tick it, only an admin may
    change it (``editing``). Returns (collection, template)."""
    col = _sop_collection()
    if col is None:
        raise HTTPException(status_code=503, detail="DB unavailable")
    tpl = col.find_one({"template_id": template_id}, {"_id": 0})
    store = (tpl or {}).get("store_id")
    if not tpl or (store and not can_access_store_scoped(store, current_user)):
        raise HTTPException(status_code=404, detail="SOP template not found")
    if editing and not store and not user_store_scope(current_user)[0]:
        raise HTTPException(
            status_code=403,
            detail="Only an admin can change an SOP every shop follows",
        )
    return col, tpl


def _sop_people(user_ids: Optional[List[str]], tpl: dict) -> None:
    """Every person an SOP writer (create / PATCH / assign) ADDS passes the
    task rule _named_target for the SOP's shop -- 400 before anything is
    saved (Codex review of #1374). A chain-wide SOP: any active colleague.
    A name already on the template is not re-judged, so the editor, which
    sends the whole list back, can still save a template that names a
    since-departed person; the generator skips such a name."""
    kept = set(tpl.get("assigned_users") or [])
    for uid in user_ids or []:
        if uid not in kept:
            _named_target(uid, tpl, any_shop=not tpl.get("store_id"))


def _sop_checklist_scope(template_id: str, store_id: Optional[str], current_user: dict, *, writing: bool = False):
    """The template + the shop whose checklist a read or a tick works on -- one
    rule for both (audit R02: the read validated the shop, the write took
    payload.store_id as given). A shop's SOP is kept at that shop; a
    chain-wide one at the named shop, else the caller's own (store_in_view)."""
    _, tpl = _sop_in_reach(template_id, current_user)
    own = tpl.get("store_id")
    shop = store_in_view(store_id or own, current_user, writing=writing, one_shop=True)
    if own and shop != own:
        raise HTTPException(status_code=400, detail="This SOP belongs to another shop")
    return tpl, shop


@router.get("/sop-templates")
async def list_sop_templates(
    category: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    active_only: bool = Query(True),
    current_user: dict = Depends(get_current_user),
):
    """List SOP templates. Filter by category, store, active state."""
    col = _sop_collection()
    if col is None:
        raise HTTPException(status_code=503, detail=_SOPS_DOWN)

    filter_dict: dict = {}
    if category:
        filter_dict["category"] = category
    if store_id:
        # BUG-062: authorise the requested store (store roles 403 cross-store).
        filter_dict["store_id"] = validate_store_access(store_id, current_user)
    else:
        is_cross, stores = user_store_scope(current_user)
        if not is_cross:
            # R02: a shop login lists its own shops' SOPs and the chain-wide ones.
            filter_dict["store_id"] = {"$in": [*sorted(stores), None]}
    if active_only:
        filter_dict["is_active"] = {"$ne": False}

    # R26: a failed read is a 503 -- "no checklist is set up" must mean none is.
    try:
        templates = list(col.find(filter_dict, {"_id": 0}).sort("updated_at", -1))
    except Exception as exc:  # noqa: BLE001 -- any driver error is "unavailable"
        logger.warning("[SOP] list failed: %s", exc)
        raise HTTPException(status_code=503, detail=_SOPS_DOWN) from exc
    return {"templates": templates, "total": len(templates)}


@router.post("/sop-templates", status_code=201)
@router.post("/sop-templates/", status_code=201, include_in_schema=False)
async def create_sop_template(
    payload: SopTemplateCreate,
    current_user: dict = Depends(get_current_user),
):
    """Create a new SOP template. SUPERADMIN / ADMIN / STORE_MANAGER only."""
    # Role gate — prevents cashiers from editing SOPs
    allowed = {"SUPERADMIN", "ADMIN", "STORE_MANAGER"}
    if not (set(current_user.get("roles", [])) & allowed):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN / ADMIN / STORE_MANAGER may create SOPs",
        )

    col = _sop_collection()
    if col is None:
        raise HTTPException(status_code=503, detail="DB unavailable")

    # R02: a shop the caller holds (403 otherwise); an admin with none = chain-wide.
    store = store_in_view(payload.store_id, current_user, writing=True)
    _sop_people(payload.assigned_users, {"store_id": store})

    now = utc_now_naive()
    template_id = f"SOP-{uuid.uuid4().hex[:8].upper()}"
    doc = {
        "template_id": template_id,
        "title": payload.title,
        "description": payload.description or "",
        "category": payload.category,
        "frequency": payload.frequency,
        "estimated_time": payload.estimated_time,
        "steps": assign_step_ids([s.model_dump() for s in payload.steps], None),
        "assigned_roles": payload.assigned_roles,
        "assigned_users": payload.assigned_users,
        "store_id": store,
        "is_active": True,
        "created_by": current_user.get("user_id"),
        "created_at": now,
        "updated_at": now,
    }
    try:
        col.insert_one(doc)
    except Exception:
        logger.exception("SOP save failed")
        raise HTTPException(
            status_code=500,
            detail="Could not save the SOP - try again or contact support",
        )
    doc.pop("_id", None)
    return {"template_id": template_id, "template": doc, "message": "SOP created"}


@router.get("/sop-templates/{template_id}")
async def get_sop_template(
    template_id: str,
    current_user: dict = Depends(get_current_user),
):
    return _sop_in_reach(template_id, current_user)[1]


@router.patch("/sop-templates/{template_id}")
async def update_sop_template(
    template_id: str,
    updates: SopTemplateUpdate,
    current_user: dict = Depends(get_current_user),
):
    """Patch an SOP template. Role-gated like create."""
    allowed = {"SUPERADMIN", "ADMIN", "STORE_MANAGER"}
    if not (set(current_user.get("roles", [])) & allowed):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN / ADMIN / STORE_MANAGER may edit SOPs",
        )

    col, tpl = _sop_in_reach(template_id, current_user, editing=True)

    sent = updates.model_dump(exclude_unset=True)
    update_data = {k: v for k, v in sent.items() if v is not None}
    # Audit R12: a description the editor deliberately cleared is saved as
    # cleared. Only a field the request leaves out is left unchanged.
    if "description" in sent:
        update_data["description"] = (sent["description"] or "").strip()
    # Archiving is admin-only on DELETE; is_active here is the same switch.
    if "is_active" in update_data and not user_store_scope(current_user)[0]:
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN / ADMIN may archive or restore SOPs",
        )
    _sop_people(update_data.get("assigned_users"), tpl)
    # Serialize nested steps
    if "steps" in update_data and update_data["steps"] is not None:
        # Audit R28: steps keep their identity across reorder / renumber so a
        # stored tick can never move onto a different instruction.
        update_data["steps"] = assign_step_ids(
            [s.model_dump() if hasattr(s, "model_dump") else s for s in update_data["steps"]],
            tpl.get("steps"),
        )
    update_data["updated_at"] = utc_now_naive()
    update_data["updated_by"] = current_user.get("user_id")

    result = col.update_one({"template_id": template_id}, {"$set": update_data})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="SOP template not found")

    tpl = col.find_one({"template_id": template_id}, {"_id": 0})
    return {"template_id": template_id, "template": tpl, "message": "SOP updated"}


@router.delete("/sop-templates/{template_id}")
async def delete_sop_template(
    template_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Soft-delete (archive) an SOP template. Only SUPERADMIN/ADMIN."""
    allowed = {"SUPERADMIN", "ADMIN"}
    if not (set(current_user.get("roles", [])) & allowed):
        raise HTTPException(
            status_code=403,
            detail="Only SUPERADMIN / ADMIN may archive SOPs",
        )
    col = _sop_collection()
    if col is None:
        raise HTTPException(status_code=503, detail="DB unavailable")

    result = col.update_one(
        {"template_id": template_id},
        {
            "$set": {
                "is_active": False,
                "archived_at": utc_now_naive(),
                "archived_by": current_user.get("user_id"),
            }
        },
    )
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="SOP template not found")
    return {"template_id": template_id, "message": "SOP archived"}


class SopAssignmentPayload(BaseModel):
    assigned_roles: Optional[List[str]] = None
    assigned_users: Optional[List[str]] = None


@router.post("/sop-templates/{template_id}/assign")
async def assign_sop(
    template_id: str,
    payload: SopAssignmentPayload,
    current_user: dict = Depends(get_current_user),
):
    """
    Replace the assigned_roles + assigned_users arrays on an SOP template.
    Pass null/omit a field to leave it unchanged; pass [] to clear.
    """
    allowed = {"SUPERADMIN", "ADMIN", "STORE_MANAGER"}
    if not (set(current_user.get("roles", [])) & allowed):
        raise HTTPException(status_code=403, detail="Not authorized")

    col, tpl = _sop_in_reach(template_id, current_user, editing=True)
    _sop_people(payload.assigned_users, tpl)

    update: dict = {
        "updated_at": utc_now_naive(),
        "updated_by": current_user.get("user_id"),
    }
    if payload.assigned_roles is not None:
        update["assigned_roles"] = payload.assigned_roles
    if payload.assigned_users is not None:
        update["assigned_users"] = payload.assigned_users

    result = col.update_one({"template_id": template_id}, {"$set": update})
    if result.matched_count == 0:
        raise HTTPException(status_code=404, detail="SOP template not found")

    tpl = col.find_one({"template_id": template_id}, {"_id": 0})
    return {
        "template_id": template_id,
        "template": tpl,
        "message": "SOP assignment updated",
    }


# ============================================================================
# SOP DAILY CHECKLISTS — completion tracking (Tasks/SOP Phase 4)
# ============================================================================
# A checklist is a run of an SOP template at a store on a date. The template
# owns the steps; a `sop_completions` doc (one per template+store+date) tracks
# which steps are ticked. Replaces the old stubbed get_daily_checklists /
# complete_checklist_item (hard-coded items, no persistence).


class SopChecklistItemToggle(BaseModel):
    template_id: str
    step_number: int = Field(..., ge=1)
    completed: bool
    date: Optional[str] = None  # YYYY-MM-DD; defaults to today
    store_id: Optional[str] = None
    # Decision D47 / audit R28: the step the page showed and the checklist
    # revision it was opened on. A submission without them, or against an
    # older revision, is refused rather than signing a different instruction.
    step_id: Optional[str] = Field(default=None, max_length=40)
    revision: Optional[str] = Field(default=None, max_length=64)


SOP_STALE_DETAIL = "This checklist was changed by an editor; refresh to continue"
SOP_TICK_UNCONFIRMED = "Could not confirm this tick was saved. Refresh the checklist and tick again if needed."
SOP_TICK_BUSY = "Others are ticking this checklist right now; refresh and tick again"
_SOP_TICK_TRIES = 8
SOP_CHECKLIST_UNAVAILABLE = "The checklist could not be loaded right now; try again"


@router.get("/sop-checklist")
async def get_sop_checklist(
    template_id: str = Query(...),
    date: Optional[str] = Query(None),
    store_id: Optional[str] = Query(None),
    current_user: dict = Depends(get_current_user),
):
    """An SOP template's steps merged with today's completion state + progress.
    Read-only; the completion doc is created lazily on the first toggle."""
    tpl, active_store = _sop_checklist_scope(template_id, store_id, current_user)
    # IST audit: the checklist day key must be the IST business day. The UTC
    # day (datetime.now() on Railway) put late-night reads on yesterday's doc.
    day = date or ist_today().isoformat()

    # An unreadable completion record is a 503 (R26), never "nothing ticked":
    # the merge below would show saved ticks as undone.
    ccol = _sop_completions_collection()
    if ccol is None:
        raise HTTPException(status_code=503, detail=SOP_CHECKLIST_UNAVAILABLE)
    try:
        completion = ccol.find_one(
            {"template_id": template_id, "store_id": active_store, "date": day},
            {"_id": 0},
        )
    except Exception:
        # Never show signed steps as unticked because the read failed.
        logger.exception("[SOP] checklist completion read failed")
        raise HTTPException(status_code=503, detail=SOP_CHECKLIST_UNAVAILABLE)

    items, progress = merge_checklist(
        tpl.get("steps") or [], (completion or {}).get("items")
    )
    return {
        "template_id": template_id,
        "title": tpl.get("title"),
        "store_id": active_store,
        "date": day,
        "items": items,
        "progress": progress,
        "status": (completion or {}).get("status") or completion_status(progress),
        "revision": steps_revision(tpl.get("steps")),
    }


@router.post("/sop-checklist/item")
async def toggle_sop_checklist_item(
    payload: SopChecklistItemToggle,
    current_user: dict = Depends(get_current_user),
):
    """Tick / untick one checklist step for a template+store+date. Upserts the
    sop_completions doc and returns the updated checklist + progress."""
    ccol = _sop_completions_collection()
    if ccol is None:
        raise HTTPException(status_code=503, detail="DB unavailable")
    tpl, active_store = _sop_checklist_scope(
        payload.template_id, payload.store_id, current_user, writing=True
    )
    if tpl.get("is_active") is False:
        raise HTTPException(status_code=409, detail="This SOP is archived and can no longer be ticked")

    if payload.completed:
        _ensure_cashier_may_complete(tpl, current_user)

    # IST audit: same IST day key as the GET above -- a tick at 23:30 IST must
    # land on TODAY's completion doc, not yesterday's (UTC) one.
    day = payload.date or ist_today().isoformat()
    now = utc_now_naive()
    steps = tpl.get("steps") or []

    # Decision D47 / audit R28: the tick must be for the instruction the
    # page showed. A page opened on an older revision (a colleague reordered,
    # renumbered or reworded the SOP meanwhile) is refused; it never signs
    # whatever now holds that step number. Signed history stays as signed.
    if payload.revision != steps_revision(steps):
        raise HTTPException(status_code=409, detail=SOP_STALE_DETAIL)

    # Validate that the requested step_number actually exists in this template.
    valid_step_numbers = {s.get("step_number") for s in steps}
    if payload.step_number not in valid_step_numbers:
        raise HTTPException(
            status_code=422,
            detail=(
                f"step_number {payload.step_number} does not exist in template "
                f"'{payload.template_id}'. Valid steps: {sorted(valid_step_numbers)}"
            ),
        )
    if payload.step_id is not None and payload.step_id != next(
        (s.get("step_id") for s in steps if s.get("step_number") == payload.step_number), None
    ):
        raise HTTPException(status_code=409, detail=SOP_STALE_DETAIL)

    key = {"template_id": payload.template_id, "store_id": active_store, "date": day}
    # Codex PR-1436 round 3: two staff ticking different steps at once both
    # got 200 while one signature vanished (each saved the whole items array
    # built from the same old read). The save is now compare-and-set on the
    # doc's `rev`: a write that lost the race re-reads and re-applies its own
    # tick on top of the winner's, so no signed tick is ever dropped. A first
    # tick inserts under a fixed _id, so two first ticks cannot make two docs.
    for _attempt in range(_SOP_TICK_TRIES):
        try:
            existing = ccol.find_one(key)
        except PyMongoError:
            raise HTTPException(status_code=503, detail=SOP_TICK_UNCONFIRMED)
        items = apply_item_toggle(
            (existing or {}).get("items") or [],
            steps,
            payload.step_number,
            payload.completed,
            by=current_user.get("user_id"),
            at=now,
        )
        merged, progress = merge_checklist(steps, items)
        status = completion_status(progress)
        rev = (existing or {}).get("rev")
        doc_set = {
            **key,
            "title": tpl.get("title"),
            "items": items,
            "progress": progress,
            "status": status,
            "updated_at": now,
            "updated_by": current_user.get("user_id"),
            "rev": (rev or 0) + 1,
        }
        if status == "COMPLETED":
            doc_set["completed_at"] = now
            doc_set["completed_by"] = current_user.get("user_id")
        try:
            if existing is None:
                ccol.insert_one({
                    "_id": "SOPC:" + "|".join([payload.template_id, str(active_store), day]),
                    "completion_id": f"SOPC-{uuid.uuid4().hex[:8].upper()}",
                    "created_at": now,
                    **doc_set,
                })
                break
            # rev None also matches a doc saved before `rev` existed.
            if ccol.update_one({"_id": existing["_id"], "rev": rev}, {"$set": doc_set}).matched_count:
                break
        except DuplicateKeyError:
            continue  # another first tick created the doc: re-read, re-apply
        except PyMongoError:
            # The save may or may not have landed; ticking again is safe (it
            # sets the same step to the same state).
            raise HTTPException(status_code=503, detail=SOP_TICK_UNCONFIRMED)
    else:
        raise HTTPException(status_code=409, detail=SOP_TICK_BUSY)
    return {
        "template_id": payload.template_id,
        "title": tpl.get("title"),
        "store_id": active_store,
        "date": day,
        "items": merged,
        "progress": progress,
        "status": status,
        "revision": steps_revision(steps),
    }


# REMOVED: POST /sop-templates/seed-defaults.
#
# It wrote four INVENTED procedures into the live database and the shop had no
# way to tell them from policy somebody actually wrote - including a cash
# routine instructing staff to verify a Rs 5,000 opening float and retain
# Rs 5,000 overnight, and an order procedure demanding a 50% advance. Numbers
# nobody at this company chose, presented to staff as the company's rules.
#
# Owner ruling 2026-09-03: delete them, show an honest empty state, and let a
# manager write the real ones at /tasks/sops. The frontend button is gone; this
# removes the door behind it, because a live endpoint that seeds fiction is one
# curl away from doing it again.
# ============================================================================
# Catch-all parametric routes - registered LAST so they do not shadow
# any specific path above (`/summary`, `/checklists`, `/sop-templates`,
# `/auto-generate`, etc.). FastAPI resolves routes in registration order.
# ============================================================================
router.add_api_route("/{task_id}", get_task, methods=["GET"])


# ============================================================================
# Action aliases - match what the frontend's `tasksApi` already calls
# ============================================================================
# `PUT /tasks/{id}` was 404'ing because only PATCH is decorated above.
# `POST /tasks/{id}/start` and `/reassign` likewise didn't exist.
# Thin wrappers so the task UI works end-to-end without touching FE.


class TaskReassign(BaseModel):
    assigned_to: str = Field(..., min_length=1)
    reason: Optional[str] = None


@router.put("/{task_id}")
async def put_task(
    task_id: str,
    update: TaskUpdate,
    current_user: dict = Depends(get_current_user),
):
    """PUT alias for PATCH /{task_id} — frontend uses PUT for task edits."""
    return await update_task(task_id, update, current_user)


@router.post("/{task_id}/start")
async def start_task(
    task_id: str,
    current_user: dict = Depends(get_current_user),
):
    """Transition a task from open → in_progress."""
    repo = get_task_repository()
    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)
    task = _visible_task(repo, task_id, current_user)
    existing = canon_status(task.get("status"))
    if existing == "IN_PROGRESS":
        return {
            "task_id": task_id,
            "status": "IN_PROGRESS",
            "message": "Already in progress",
        }
    # Block starting a task that is already terminal (COMPLETED or CANCELLED).
    if existing in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot start a task in '{existing}' status.",
        )
    now = utc_now_naive()
    _saved(repo.update(
        task_id,
        {
            "status": "IN_PROGRESS",
            "started_at": now,
            "updated_at": now,
            "started_by": current_user.get("user_id"),
        },
    ))
    return {"task_id": task_id, "status": "IN_PROGRESS", "message": "Task started"}


@router.post("/{task_id}/reassign")
async def reassign_task(
    task_id: str,
    body: TaskReassign,
    current_user: dict = Depends(_managers_only),
):
    """Reassign an open/in-progress task to another user. Audit-logged via task history."""
    repo = get_task_repository()
    if repo is None:
        # A missing repository is "unavailable" (503), never a fabricated
        # success, empty list or zero (R3-A): nothing was read or saved.
        raise HTTPException(status_code=503, detail=_TASKS_DOWN)
    task = _visible_task(repo, task_id, current_user)
    task_status = canon_status(task.get("status"))
    if task_status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=400,
            detail=f"Cannot reassign a task in '{task_status}' status.",
        )
    _named_target(body.assigned_to, task)
    history_entry = {
        "action": "reassigned",
        "from": task.get("assigned_to"),
        "to": body.assigned_to,
        "reason": body.reason,
        "by": current_user.get("user_id"),
        "at": utc_now_naive(),
    }
    _saved(repo.update(
        task_id,
        {
            "assigned_to": body.assigned_to,
            "reassigned_at": utc_now_naive(),
            "reassigned_by": current_user.get("user_id"),
            "history": (task.get("history") or []) + [history_entry],
        },
    ))
    return {
        "task_id": task_id,
        "assigned_to": body.assigned_to,
        "message": "Task reassigned",
    }
