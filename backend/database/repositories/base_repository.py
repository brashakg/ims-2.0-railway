"""
IMS 2.0 - Base Repository
==========================
Abstract base class for all repositories
"""

from abc import ABC, abstractmethod
from typing import List, Optional, Dict, Any, TypeVar, Generic
from datetime import datetime, timedelta, timezone
from api.utils.event_time import utc_now_naive
import re
import uuid

T = TypeVar("T")


class BaseRepository(ABC, Generic[T]):
    """
    Abstract base repository with common CRUD operations
    """

    def __init__(self, collection):
        """
        Initialize repository with a MongoDB collection

        Args:
            collection: MongoDB collection or MockCollection instance
        """
        self.collection = collection

    def _store_code(self, store_id: str) -> str:
        """A shop's code for human ids (PAY-BV-PUN-01-2026-10, PL-BV-PUN-01-...):
        its full store_code, so no two shops share one (BV-ONLINE-01 and
        WO-ONLINE-01 both cut to ONL). The code is read off the store document
        -- Pune's store_id is a UUID -- and the id stands in only when no store
        document resolves."""
        raw = store_id or ""
        try:
            doc = self.collection.database["stores"].find_one(
                {"store_id": store_id}, {"store_code": 1}
            )
            raw = (doc or {}).get("store_code") or raw
        except Exception:  # noqa: BLE001 -- no stores collection: the id
            pass
        return "".join(c for c in raw.strip().upper() if c.isalnum() or c == "-") or "XXX"

    @property
    @abstractmethod
    def entity_name(self) -> str:
        """Name of the entity (for logging)"""
        pass

    @property
    @abstractmethod
    def id_field(self) -> str:
        """Primary ID field name"""
        pass

    def _generate_id(self) -> str:
        """Generate unique ID"""
        return str(uuid.uuid4())

    def _add_timestamps(self, data: Dict, is_update: bool = False) -> Dict:
        """Add created_at/updated_at timestamps"""
        now = utc_now_naive()
        if not is_update:
            data["created_at"] = BaseRepository._supplied_instant(data.get("created_at"), now) or now
        data["updated_at"] = now
        return data

    @staticmethod
    def _supplied_instant(value: Any, now: datetime) -> Optional[datetime]:
        """A caller-supplied creation instant worth keeping (RUN-02).

        Only an UNAMBIGUOUS instant is kept: an aware datetime or an ISO string
        carrying its offset ("Z", "+00:00", "+05:30"). A naive value cannot say
        which clock wrote it (legacy callers pass the host's local
        datetime.now()), so it is replaced by the UTC clock as before. A value
        more than five minutes ahead of the clock is not a real past event and
        is replaced too. Stored in the BSON naive-UTC frame like every other row.
        """
        if isinstance(value, str) and value.strip():
            try:
                value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime) or value.tzinfo is None:
            return None
        try:
            instant = value.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, OverflowError):
            return None
        return instant if instant <= now + timedelta(minutes=5) else None

    @staticmethod
    def _clean_id(doc: Optional[Dict]) -> Optional[Dict]:
        """Stringify a BSON ObjectId `_id` so FastAPI can JSON-serialise it.

        Docs created through this repo get a string `_id` (== id_field, see
        create()), but docs inserted directly via `insert_one` — e.g. the
        May 2026 TechCherry migration of 5,022 customers / 10,805 products /
        322 orders — carry a real MongoDB ObjectId. Returning that raw to a
        FastAPI endpoint 500s with
            ValueError: [TypeError("'ObjectId' object is not iterable")]
        which is exactly what made the Customers page fail to load once a
        TechCherry store (BV-PUN-01) was in scope. Converting to str here
        fixes every read path at once instead of per-endpoint. Lookups use
        the business id_field (customer_id, order_id, ...), never `_id`, so
        stringifying is safe.
        """
        if doc is not None:
            _id = doc.get("_id")
            if _id is not None and not isinstance(_id, str):
                doc["_id"] = str(_id)
        return doc

    # =========================================================================
    # CRUD Operations
    # =========================================================================

    def create(self, data: Dict, *, raise_on_duplicate: bool = False) -> Optional[Dict]:
        """
        Create new document

        Args:
            data: Document data
            raise_on_duplicate: when True, a unique-index DuplicateKeyError is
                RE-RAISED instead of swallowed, so a caller can map a race-lost
                insert to a clean 409 (instead of a silent None -> 500). Default
                False preserves the historical fail-soft behaviour for every other
                caller. Matched by class name so no hard pymongo import is needed
                (and MockCollection, which never raises it, is unaffected).

        Returns:
            Created document with ID
        """
        try:
            # Generate ID if not provided
            if self.id_field not in data:
                data[self.id_field] = self._generate_id()

            # Add timestamps
            data = self._add_timestamps(data)

            # Set _id to match our ID field
            data["_id"] = data[self.id_field]

            result = self.collection.insert_one(data)
            return data
        except Exception as e:
            if raise_on_duplicate and e.__class__.__name__ == "DuplicateKeyError":
                raise
            print(f"Error creating {self.entity_name}: {e}")
            return None

    def find_by_id(self, id: str, *, strict: bool = False) -> Optional[Dict]:
        """
        Find document by ID

        Args:
            id: Document ID
            strict: a read error RAISES instead of reading as "not found"
                (the default keeps the historical fail-soft None)

        Returns:
            Document or None
        """
        try:
            return self._clean_id(self.collection.find_one({self.id_field: id}))
        except Exception as e:
            if strict:
                raise
            print(f"Error finding {self.entity_name}: {e}")
            return None

    def read_or_raise(self, id: str) -> Optional[Dict]:
        """The stored document, None only when there truly is none. A failed
        read RAISES: find_by_id swallows it into None, which money doors must
        not take for "absent" (an unreadable account is not an empty one, an
        unreadable bill is not a live one)."""
        return self._clean_id(self.collection.find_one({self.id_field: id}))

    def is_absent(self, id: str) -> bool:
        """True only when the database confirms there is no such document.
        RAISES on a database error (find_by_id reports that as None too)."""
        return self.collection.find_one({self.id_field: id}) is None

    def find_one(self, filter: Dict, strict: bool = False) -> Optional[Dict]:
        """
        Find single document by filter. ``strict``: a database error RAISES
        instead of reading as "no such document" (same contract as find_many).

        Args:
            filter: MongoDB filter
            strict: a read error RAISES instead of reading as "no match"

        Returns:
            Document or None
        """
        try:
            return self._clean_id(self.collection.find_one(filter))
        except Exception as e:
            if strict:
                raise
            print(f"Error finding {self.entity_name}: {e}")
            return None

    def find_many(
        self,
        filter: Dict = None,
        sort: List[tuple] = None,
        skip: int = 0,
        limit: int = 100,
        strict: bool = False,
    ) -> List[Dict]:
        """
        Find multiple documents. ``strict``: a database error RAISES instead of
        reading as an empty list (for screens where empty must mean empty).

        strict=True re-raises a read error instead of answering [] -- for a
        list or report a failed read must never look like "nothing there".

        Args:
            filter: MongoDB filter
            sort: Sort specification [(field, direction)]
            skip: Number to skip
            limit: Maximum to return
            strict: a read error RAISES instead of reading as an empty list

        Returns:
            List of documents
        """
        try:
            cursor = self.collection.find(filter or {})

            if sort:
                cursor = cursor.sort(sort)
            if skip:
                cursor = cursor.skip(skip)
            if limit:
                cursor = cursor.limit(limit)

            return [self._clean_id(doc) for doc in cursor]
        except Exception as e:
            if strict:
                raise
            print(f"Error finding {self.entity_name}s: {e}")
            if strict:
                raise
            return []

    def update(
        self,
        id: str,
        data: Dict,
        expected: Optional[Dict] = None,
        add_to_set: Optional[Dict] = None,
    ) -> bool:
        """
        Update document by ID

        Args:
            id: Document ID
            data: Fields to update

        Returns:
            Success boolean
        """
        try:
            # Add updated timestamp
            data["updated_at"] = utc_now_naive()

            # ``expected``: extra field values the stored row must still hold
            # (a compare-and-set); no match -> False, nothing written.
            # ``add_to_set``: {list_field: value} appended in the SAME write, so
            # the value lands if and only if the $set does.
            ops: Dict = {"$set": data}
            if add_to_set:
                ops["$addToSet"] = add_to_set
            result = self.collection.update_one(
                {self.id_field: id, **(expected or {})}, ops
            )
            return result.modified_count > 0
        except Exception as e:
            print(f"Error updating {self.entity_name}: {e}")
            return False

    def update_if(self, id: str, expected: Dict, data: Dict, unset: Optional[List[str]] = None) -> bool:
        """Compare-and-set update: lands only while the stored document still
        matches ``expected`` (e.g. the status and updated_at the caller read).
        ``unset`` names fields the same write removes.

        False when another write got there first -- the caller refuses rather
        than overwriting it. A database error RAISES: it is never reported as
        a lost race."""
        data["updated_at"] = utc_now_naive()
        update: Dict = {"$set": data}
        if unset:
            update["$unset"] = {field: "" for field in unset}
        result = self.collection.update_one({**expected, self.id_field: id}, update)
        matched = getattr(result, "matched_count", None)
        if matched is None:  # MockCollection reports modified_count only
            matched = getattr(result, "modified_count", 0)
        return bool(matched)

    def delete(self, id: str) -> bool:
        """
        Delete document by ID (hard delete)

        Args:
            id: Document ID

        Returns:
            Success boolean
        """
        try:
            result = self.collection.delete_one({self.id_field: id})
            return result.deleted_count > 0
        except Exception as e:
            print(f"Error deleting {self.entity_name}: {e}")
            return False

    def soft_delete(self, id: str) -> bool:
        """
        Soft delete by setting is_active=False

        Args:
            id: Document ID

        Returns:
            Success boolean
        """
        return self.update(id, {"is_active": False, "deleted_at": utc_now_naive()})

    def count(self, filter: Dict = None, strict: bool = False) -> int:
        """
        Count documents (strict=True re-raises a read error instead of 0)

        Args:
            filter: MongoDB filter
            strict: a read error RAISES instead of counting as zero

        Returns:
            Count
        """
        try:
            return self.collection.count_documents(filter or {})
        except Exception as e:
            if strict:
                raise
            print(f"Error counting {self.entity_name}s: {e}")
            if strict:
                raise
            return 0

    def exists(self, filter: Dict) -> bool:
        """
        Check if document exists

        Args:
            filter: MongoDB filter

        Returns:
            Exists boolean
        """
        return self.find_one(filter) is not None

    # =========================================================================
    # Bulk Operations
    # =========================================================================

    def create_many(self, documents: List[Dict]) -> List[Dict]:
        """
        Create multiple documents

        Args:
            documents: List of documents

        Returns:
            List of created documents
        """
        try:
            for doc in documents:
                if self.id_field not in doc:
                    doc[self.id_field] = self._generate_id()
                doc = self._add_timestamps(doc)
                doc["_id"] = doc[self.id_field]

            self.collection.insert_many(documents)
            return documents
        except Exception as e:
            print(f"Error bulk creating {self.entity_name}s: {e}")
            return []

    def update_many(self, filter: Dict, data: Dict) -> int:
        """
        Update multiple documents

        Args:
            filter: MongoDB filter
            data: Fields to update

        Returns:
            Number updated
        """
        try:
            data["updated_at"] = utc_now_naive()
            result = self.collection.update_many(filter, {"$set": data})
            return result.modified_count
        except Exception as e:
            print(f"Error bulk updating {self.entity_name}s: {e}")
            return 0

    # =========================================================================
    # Query Helpers
    # =========================================================================

    def find_active(self, filter: Dict = None) -> List[Dict]:
        """Find only active documents"""
        query = {"is_active": True}
        if filter:
            query.update(filter)
        return self.find_many(query)

    def search(
        self,
        text: str,
        fields: List[str],
        filter: Dict = None,
        skip: int = 0,
        limit: int = 100,
        strict: bool = False,
    ) -> List[Dict]:
        """
        Tokenized text search across fields. ``strict``: a database error
        RAISES instead of reading as "no matches" (find_many's strict).

        A multi-word query is split on whitespace; EVERY token must match at
        least one of `fields` (case-insensitive), and ALL tokens must match
        somewhere. This is how a cashier actually types -- e.g.
        "Fastrack P357" finds a doc with brand="Fastrack" + model="P357BK1".

        A token matches a field from its START (^), so a SKU like "P357BK1"
        matches P357BK1* but not RAY-P357BK1. In the repository's
        WORD_SEARCH_FIELDS it may instead start ANY word of the field ("optix"
        finds "Air Optix", "ban" finds "Ray-Ban"), and "ray" still never finds
        "Spray" or "Gray". Unranked; a caller that ranks uses find_ranked.

        Args:
            text: Search text (one or more whitespace-separated tokens)
            fields: Fields to search
            filter: Additional filter
            skip / limit: pagination passthrough to find_many. Defaults match
                find_many's own defaults so existing callers are unchanged.

        Returns:
            Matching documents
        """
        try:
            query = self._search_query(text, fields, filter)
            return self.find_many(query, skip=skip, limit=limit, strict=strict)
        except Exception as e:
            print(f"Error searching {self.entity_name}s: {e}")
            if strict:
                raise
            return []

    def find_ranked(
        self,
        query: Dict,
        tiers: List[Dict],
        skip: int = 0,
        limit: int = 100,
        strict: bool = False,
    ) -> List[Dict]:
        """One page of `query`'s hits ranked by tier: those matching tiers[0]
        first, then those matching tiers[1] and not tiers[0], ..., then the
        rest, each part in storage order. Every part sits inside `query` and
        excludes the earlier tiers, so paging through returns every hit
        exactly once and count(query) is the true total. limit=0 = all. The
        one ranked search: the till and the purchase-order box both call it."""
        page: List[Dict] = []
        for i in range(len(tiers) + 1):
            part = {"$and": [query, *tiers[i:i + 1]]}
            if i:
                part["$and"].append({"$nor": tiers[:i]})
            got = self.find_many(
                part, skip=skip, limit=limit - len(page) if limit else 0,
                strict=strict,
            )
            page += got
            if limit and len(page) >= limit:
                break
            # Paged past this whole part: skip what is left in the next one.
            skip = max(0, skip - self.count(part, strict=strict)) if skip and not got else 0
        return page

    def search_count(self, text: str, fields: List[str], filter: Dict = None,
                     strict: bool = False) -> int:
        """Count of documents the SAME search() query would match (pre-slice),
        so a paginated caller can render a true total. Fail-soft 0 unless
        strict."""
        try:
            return self.count(self._search_query(text, fields, filter), strict=strict)
        except Exception as e:
            if strict:
                raise
            print(f"Error counting {self.entity_name} search: {e}")
            return 0

    # Fields a search token may match at ANY word start (the rest match from
    # their start). Set per repository, so a field has ONE rule wherever it is
    # searched; none by default.
    WORD_SEARCH_FIELDS: tuple = ()

    # A word starts the field or follows a space or one of these breaks.
    # ponytail: not index-assisted like ^ is; a scan is fine at catalogue
    # size, a text index if it ever is not.
    _WORD_BREAKS = "-/._"
    _WORD_START = r"(?:^|[\s" + re.escape(_WORD_BREAKS) + "])"

    def _search_query(
        self, text: str, fields: List[str], filter: Dict = None, word_fields=None
    ) -> Dict:
        """Build the tokenized search query search() executes. Shared with
        search_count so the list and its total can never drift. word_fields
        defaults to the repository's WORD_SEARCH_FIELDS; () = from the start
        only."""
        tokens = [t for t in (text or "").split() if t]
        if not tokens:
            # Empty query -> apply only the caller's filter (match-all
            # within scope), matching the pre-tokenization empty-string
            # behaviour where `$regex: ""` matched everything.
            return filter or {}

        query = {"$and": [self._search_token(t, fields, word_fields) for t in tokens]}
        if filter:
            query["$and"].append(filter)
        return query

    def _search_token(self, tok: str, fields, word_fields=None) -> Dict:
        """One typed word's clause, the one place the word rule is built: it
        STARTS one of `fields`, or, in word_fields (default: the repository's
        WORD_SEARCH_FIELDS), any word of it. A word made only of breaks ('-')
        starts no word, so it matches from the field start only."""
        if word_fields is None:
            word_fields = self.WORD_SEARCH_FIELDS
        esc = re.escape(tok)
        start = {"$regex": "^" + esc, "$options": "i"}
        word = {"$regex": self._WORD_START + esc, "$options": "i"}
        if not tok.strip(self._WORD_BREAKS):
            word = start
        return {"$or": [{f: word if f in word_fields else start} for f in fields]}

    def aggregate(self, pipeline: List[Dict]) -> List[Dict]:
        """
        Run aggregation pipeline

        Args:
            pipeline: Aggregation stages

        Returns:
            Aggregation results
        """
        try:
            return [self._clean_id(doc) for doc in self.collection.aggregate(pipeline)]
        except Exception as e:
            print(f"Error aggregating {self.entity_name}s: {e}")
            return []
