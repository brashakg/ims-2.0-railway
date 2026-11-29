"""
IMS 2.0 - Task Repository
==========================
Task and SOP data access operations
"""
from typing import List, Optional, Dict
from datetime import datetime, timedelta
from api.utils.event_time import utc_now_naive
from .base_repository import BaseRepository


class TaskRepository(BaseRepository):
    """Repository for Task operations"""
    
    @property
    def entity_name(self) -> str:
        return "Task"
    
    @property
    def id_field(self) -> str:
        return "task_id"

    def create(self, data: Dict, *, raise_on_duplicate: bool = False) -> Optional[Dict]:
        from api.services.task_requirements import requires_cashier

        if requires_cashier(data):
            data = {**data, "required_role": "CASHIER"}
        return super().create(data, raise_on_duplicate=raise_on_duplicate)

    def update(self, id: str, data: Dict, push: Optional[Dict] = None) -> bool:
        # All assignment doors (manual, PATCH, escalation and scheduled jobs)
        # retain the requirement when replacing a role with a named person.
        if "assigned_to" in data:
            from api.services.task_requirements import requires_cashier

            previous = self.collection.find_one({self.id_field: id}) or {}
            if requires_cashier(previous) or requires_cashier(data):
                data = {**data, "required_role": "CASHIER"}
        if not push:
            return super().update(id, data)
        # ``push`` appends in the SAME write (e.g. the task note trail), so
        # two notes at once can never overwrite each other.
        try:
            data["updated_at"] = utc_now_naive()
            result = self.collection.update_one({self.id_field: id}, {"$set": data, "$push": push})
            return result.modified_count > 0
        except Exception as e:
            print(f"Error updating {self.entity_name}: {e}")
            return False
    
    def find_by_number(self, task_number: str) -> Optional[Dict]:
        return self.find_one({"task_number": task_number})
    
    def find_by_assignee(self, user_id: str, status: str = None, 
                         include_completed: bool = False) -> List[Dict]:
        filter = {"assigned_to": user_id}
        if status:
            filter["status"] = status
        elif not include_completed:
            filter["status"] = {"$nin": ["COMPLETED", "CANCELLED"]}
        return self.find_many(filter, sort=[("priority", 1), ("due_at", 1)])
    
    def find_by_store(self, store_id: str, status: str = None) -> List[Dict]:
        filter = {"store_id": store_id}
        if status:
            filter["status"] = status
        return self.find_many(filter, sort=[("priority", 1), ("due_at", 1)])
    
    def find_open(self, store_id: str = None, user_id: str = None) -> List[Dict]:
        filter = {"status": {"$in": ["OPEN", "IN_PROGRESS"]}}
        if store_id:
            filter["store_id"] = store_id
        if user_id:
            filter["assigned_to"] = user_id
        return self.find_many(filter, sort=[("priority", 1), ("due_at", 1)])
    
    def find_overdue(self, store_id: str = None) -> List[Dict]:
        filter = {
            "status": {"$in": ["OPEN", "IN_PROGRESS"]},
            "due_at": {"$lt": utc_now_naive()}
        }
        if store_id:
            filter["store_id"] = store_id
        return self.find_many(filter, sort=[("due_at", 1)])
    
    def find_escalated(self, user_id: str = None) -> List[Dict]:
        filter = {"status": "ESCALATED"}
        if user_id:
            filter["escalated_to"] = user_id
        return self.find_many(filter, sort=[("escalated_at", -1)])
    
    def find_by_priority(self, priority: str, store_id: str = None) -> List[Dict]:
        filter = {"priority": priority, "status": {"$nin": ["COMPLETED", "CANCELLED"]}}
        if store_id:
            filter["store_id"] = store_id
        return self.find_many(filter, sort=[("due_at", 1)])
    
    def find_by_entity(self, entity_type: str, entity_id: str) -> List[Dict]:
        return self.find_many({
            "linked_entity_type": entity_type,
            "linked_entity_id": entity_id
        })
    
    # Task operations
    def start_task(self, task_id: str) -> bool:
        return self.update(task_id, {
            "status": "IN_PROGRESS",
            "started_at": utc_now_naive()
        })
    
    def complete_task(self, task_id: str, notes: str = "") -> bool:
        return self.update(task_id, {
            "status": "COMPLETED",
            "completed_at": utc_now_naive(),
            "completion_notes": notes
        })
    
    def escalate_task(self, task_id: str, escalate_to: str, level: int) -> bool:
        return self.update(task_id, {
            "status": "ESCALATED",
            "escalated_to": escalate_to,
            "escalated_at": utc_now_naive(),
            "escalation_level": level
        })
    
    def reassign_task(self, task_id: str, new_assignee: str, reassigned_by: str) -> bool:
        return self.update(task_id, {
            "assigned_to": new_assignee,
            "reassigned_by": reassigned_by,
            "reassigned_at": utc_now_naive()
        })
