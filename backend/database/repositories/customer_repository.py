"""
IMS 2.0 - Customer Repository
==============================
Customer and Patient data access operations
"""
from typing import List, Optional, Dict
from datetime import datetime
from .base_repository import BaseRepository


class CustomerRepository(BaseRepository):
    """Repository for Customer operations"""
    
    @property
    def entity_name(self) -> str:
        return "Customer"
    
    @property
    def id_field(self) -> str:
        return "customer_id"
    
    def find_by_mobile(self, mobile: str, strict: bool = False) -> Optional[Dict]:
        # TechCherry-imported customers store the number under `phone`;
        # natively-created docs use `mobile`. Match either so a lookup by
        # number resolves both data sources.
        return self.find_one({"$or": [{"phone": mobile}, {"mobile": mobile}]}, strict=strict)
    
    def find_by_patient_mobile(self, mobile: str) -> Optional[Dict]:
        """The account that carries `mobile` as a FAMILY MEMBER's number
        (patients[].mobile). The mobile-primary identity rule: a number that
        already belongs to someone's family member is that person -- creating a
        second top-level customer with it would split their Rx/purchase history."""
        return self.find_one({"patients.mobile": mobile})

    def find_by_email(self, email: str) -> Optional[Dict]:
        return self.find_one({"email": email})

    def pull_patient(self, customer_id: str, patient_id: str) -> bool:
        """Remove ONE family member row from an account (promote-to-own-account).
        Returns True only when a row was actually removed."""
        res = self.collection.update_one(
            {"customer_id": customer_id},
            {"$pull": {"patients": {"patient_id": patient_id}}},
        )
        return bool(getattr(res, "modified_count", 0))
    
    def find_by_gstin(self, gstin: str) -> Optional[Dict]:
        return self.find_one({"gstin": gstin})
    
    # Match the account holder's name + both phone fields + email, AND any
    # family member under the account (patients[].name / .mobile) -- searching
    # a patient's name or number must surface their customer record (the bug:
    # patient data was never searched). Native docs store the number in
    # `mobile`; TechCherry-imported docs in `phone`.
    SEARCH_FIELDS = ["name", "mobile", "phone", "email", "patients.name", "patients.mobile"]

    @staticmethod
    def store_scope(store_id: str) -> Dict:
        """THE customer-ownership rule: a shop's customers are those whose
        home_store_id (native create door) or preferred_store_id (import) is
        that shop. The list, search and the customer report all use it."""
        return {"$or": [{"home_store_id": store_id}, {"preferred_store_id": store_id}]}

    @staticmethod
    def type_scope(customer_type: str) -> Dict:
        """THE customer-type rule: B2B means customer_type == 'B2B'; B2C is
        every other customer, including rows with no type at all (TechCherry
        imports never write one, and every screen shows them as B2C).
        A field clause, so it ANDs with the store/channel $or clauses."""
        ctype = str(customer_type or "").strip().upper()
        if ctype == "B2C":
            return {"customer_type": {"$in": ["B2C", None, ""]}}
        return {"customer_type": ctype}

    @classmethod
    def _search_scope(cls, store_id: str = None, filter: Dict = None) -> Optional[Dict]:
        """Store scope (store_scope), ANDed with the caller's own filter."""
        clauses = [filter] if filter else []
        if store_id:
            clauses.append(cls.store_scope(store_id))
        if not clauses:
            return None
        return clauses[0] if len(clauses) == 1 else {"$and": clauses}

    def search_customers(
        self, query: str, store_id: str = None, filter: Dict = None,
        skip: int = 0, limit: int = 100, strict: bool = False,
    ) -> List[Dict]:
        """One page of matches, in a stable order (_id) so skip/limit pages
        are disjoint (audit R31)."""
        return self.find_many(
            self._search_query(query, self.SEARCH_FIELDS, self._search_scope(store_id, filter)),
            sort=[("_id", 1)],
            skip=skip,
            limit=limit,
            strict=strict,
        )

    def count_search_customers(self, query: str, store_id: str = None, filter: Dict = None,
                               strict: bool = False) -> int:
        """Total the SAME search_customers query matches, before skip/limit."""
        return self.search_count(
            query, self.SEARCH_FIELDS, self._search_scope(store_id, filter), strict=strict
        )

    def find_b2b_customers(self, store_id: str = None) -> List[Dict]:
        filter = {"customer_type": "B2B"}
        if store_id:
            filter["home_store_id"] = store_id
        return self.find_many(filter, sort=[("name", 1)])
    
    def find_recent(self, store_id: str, limit: int = 20) -> List[Dict]:
        filter = {"home_store_id": store_id} if store_id else {}
        return self.find_many(filter, sort=[("created_at", -1)], limit=limit)
    
    # Patient operations
    def add_patient(self, customer_id: str, patient: Dict) -> bool:
        try:
            self.collection.update_one(
                {"customer_id": customer_id},
                {"$push": {"patients": patient}}
            )
            return True
        except Exception:
            return False
    
    def find_patient(self, customer_id: str, patient_id: str) -> Optional[Dict]:
        customer = self.find_by_id(customer_id)
        if customer:
            for patient in customer.get("patients", []):
                if patient.get("patient_id") == patient_id:
                    return patient
        return None

    # Sentinel: the collection had no atomic-guard support (minimal/mock coll),
    # so the caller must fall back to the legacy snapshot path rather than treat
    # the result as "insufficient".
    DEBIT_NO_ATOMIC = "__no_atomic__"

    def try_debit_store_credit(self, customer_id: str, amount: float, guard_ref: str = None):
        """Atomically debit `amount` of store credit, guard-in-the-filter
        (mirrors the voucher redeem). The decrement runs ONLY when the filter
        still sees store_credit >= amount at modify time, so two concurrent
        redeems can never both succeed and drive the balance negative.

        Returns:
          * the POST-update customer doc (dict) on success -> read the fresh
            balance from doc["store_credit"], never a stale snapshot;
          * None when the credit was insufficient (no document matched) -> the
            caller surfaces a 400;
          * DEBIT_NO_ATOMIC when the bound collection cannot do a conditional
            update (a minimal stand-in) -> the caller falls back to the legacy
            read-modify-write path instead of wrongly rejecting.

        `amount` must be > 0. A conditional update_one (atomic in Mongo) is used
        rather than find_one_and_update so the guard works on any collection
        that honours a filtered update; the fresh doc is then re-read.
        """
        try:
            amt = round(float(amount), 2)
        except (TypeError, ValueError):
            return None
        if amt <= 0:
            return None

        # E1: funnel the guarded debit through the money-guard engine. STORE_CREDIT
        # uses the conditional update_one + re-read mechanism (NOT find_one_and_update)
        # so the guard works on any collection that honours a filtered update; the
        # money-guard's "no_atomic" reason maps back to the DEBIT_NO_ATOMIC sentinel
        # so a minimal/mock collection still falls back to the legacy snapshot path.
        from api.services import money_guard

        # guard_ref (a manual redeem form's key): the debit lands at most
        # once -- the ref rides in the same write, and a second press's filter
        # no longer matches (customers.redeem_store_credit_atomic).
        res = money_guard.debit(
            self.collection, "STORE_CREDIT", customer_id, amt,
            reason="redeem", record_ledger=False,
            guard_extra={"store_credit_refs": {"$ne": guard_ref}} if guard_ref else None,
            push_extra={"store_credit_refs": guard_ref} if guard_ref else None,
        )
        if res.ok:
            return self.find_by_id(customer_id)
        if res.reason == "no_atomic":
            return self.DEBIT_NO_ATOMIC
        return None

    def update_total_purchases(self, customer_id: str, amount: float) -> bool:
        try:
            self.collection.update_one(
                {"customer_id": customer_id},
                {"$inc": {"total_purchases": amount}}
            )
            return True
        except Exception:
            return False
