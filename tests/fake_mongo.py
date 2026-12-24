"""A small in-memory stand-in for a pymongo collection.

For tests that need to see what a run left behind (which rows exist afterwards)
rather than which calls were made. It covers what the trade-market job, the
averages upsert and the cleanup script use, nothing more: equality and range
filters, sorting, upserts with ``$set``/``$inc``, and index bookkeeping.
"""
from types import SimpleNamespace

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

_RANGE = {
    "$lt": lambda actual, bound: actual < bound,
    "$lte": lambda actual, bound: actual <= bound,
    "$gt": lambda actual, bound: actual > bound,
    "$gte": lambda actual, bound: actual >= bound,
}


def _value_matches(actual, expected):
    if not (isinstance(expected, dict) and any(str(key).startswith("$") for key in expected)):
        # As in MongoDB, {"tier": None} also matches a document without the field.
        return actual == expected
    for op, operand in expected.items():
        if op in _RANGE:
            if actual is None or not _RANGE[op](actual, operand):
                return False
        elif op == "$in":
            if actual not in operand:
                return False
        elif op == "$ne":
            if actual == operand:
                return False
        else:
            raise NotImplementedError(f"FakeCollection does not know {op}")
    return True


def matches(doc, query):
    return all(_value_matches(doc.get(field), expected) for field, expected in (query or {}).items())


def _project(doc, projection):
    if not projection:
        return dict(doc)
    included = [field for field, keep in projection.items() if keep and field != "_id"]
    if included:
        out = {field: doc[field] for field in included if field in doc}
        if projection.get("_id", True) and "_id" in doc:
            out["_id"] = doc["_id"]
        return out
    return {field: value for field, value in doc.items() if projection.get(field, True)}


class FakeCursor:
    def __init__(self, docs, projection, batch_sizes):
        self._docs = docs
        self._projection = projection
        self._batch_sizes = batch_sizes

    def sort(self, key_or_list, direction=1):
        keys = key_or_list if isinstance(key_or_list, list) else [(key_or_list, direction)]
        for field, way in reversed(keys):
            self._docs.sort(key=lambda doc: (doc.get(field) is not None, doc.get(field)), reverse=way < 0)
        return self

    def limit(self, count):
        self._docs = self._docs[:count]
        return self

    def batch_size(self, size):
        self._batch_sizes.append(size)
        return self

    def __iter__(self):
        # A fresh dict per document, as a driver hands out: callers may change what they read.
        return iter([_project(doc, self._projection) for doc in self._docs])


class FakeCollection:
    def __init__(self, docs=()):
        self.docs = []
        self.insert_many_sizes = []
        self.read_batch_sizes = []  # what each cursor was asked to fetch per round trip
        self.indexes = {"_id_": {"key": [("_id", 1)]}}
        self._failures = {}
        for doc in docs:
            self._store(dict(doc))

    # -- test controls -------------------------------------------------------
    def fail(self, method, error, times=None):
        """Make later calls of ``method`` raise ``error``: all of them, or the next ``times``."""
        self._failures[method] = [error, times]

    def _check(self, method):
        if method not in self._failures:
            return
        error, times = self._failures[method]
        if times is not None:
            if times <= 1:
                del self._failures[method]
            else:
                self._failures[method][1] = times - 1
        raise error

    def _store(self, doc):
        doc.setdefault("_id", ObjectId())
        if any(existing["_id"] == doc["_id"] for existing in self.docs):
            raise DuplicateKeyError(f"duplicate _id {doc['_id']!r}")
        self.docs.append(doc)
        return doc["_id"]

    # -- reads ---------------------------------------------------------------
    def find(self, filter=None, projection=None, sort=None, **_kwargs):
        self._check("find")
        cursor = FakeCursor([doc for doc in self.docs if matches(doc, filter)], projection, self.read_batch_sizes)
        return cursor.sort(sort) if sort else cursor

    def find_one(self, filter=None, projection=None, sort=None, **_kwargs):
        self._check("find_one")
        for doc in self.find(filter, projection, sort=sort):
            return doc
        return None

    def count_documents(self, filter, **_kwargs):
        self._check("count_documents")
        return sum(1 for doc in self.docs if matches(doc, filter))

    # -- writes --------------------------------------------------------------
    def insert_one(self, doc):
        self._check("insert_one")
        return SimpleNamespace(inserted_id=self._store(dict(doc)))

    def insert_many(self, docs, ordered=True):
        self._check("insert_many")
        docs = list(docs)
        self.insert_many_sizes.append(len(docs))
        return SimpleNamespace(inserted_ids=[self._store(dict(doc)) for doc in docs])

    def update_one(self, filter, update, upsert=False):
        self._check("update_one")
        target = next((doc for doc in self.docs if matches(doc, filter)), None)
        upserted_id = None
        if target is None:
            if not upsert:
                return SimpleNamespace(matched_count=0, upserted_id=None)
            # An upsert starts from the filter's equality fields.
            target = {field: value for field, value in filter.items() if not isinstance(value, dict)}
            target.update(update.get("$setOnInsert", {}))
            upserted_id = self._store(target)
        target.update(update.get("$set", {}))
        for field, step in update.get("$inc", {}).items():
            target[field] = target.get(field, 0) + step
        return SimpleNamespace(matched_count=0 if upserted_id else 1, upserted_id=upserted_id)

    def replace_one(self, filter, replacement, upsert=False):
        self._check("replace_one")
        target = next((doc for doc in self.docs if matches(doc, filter)), None)
        if target is None:
            upserted_id = self._store(dict(replacement)) if upsert else None
            return SimpleNamespace(matched_count=0, upserted_id=upserted_id)
        kept_id = target["_id"]
        target.clear()
        target.update(replacement, _id=kept_id)
        return SimpleNamespace(matched_count=1, upserted_id=None)

    def delete_many(self, filter):
        self._check("delete_many")
        kept = [doc for doc in self.docs if not matches(doc, filter)]
        deleted = len(self.docs) - len(kept)
        self.docs = kept
        return SimpleNamespace(deleted_count=deleted)

    # -- indexes -------------------------------------------------------------
    def index_information(self):
        return {name: dict(spec) for name, spec in self.indexes.items()}

    def create_index(self, keys, unique=False, name=None, **_kwargs):
        self._check("create_index")
        keys = [(keys, 1)] if isinstance(keys, str) else list(keys)
        name = name or "_".join(f"{field}_{way}" for field, way in keys)
        if unique:
            seen = set()
            for doc in self.docs:
                value = tuple(doc.get(field) for field, _way in keys)
                if value in seen:
                    raise DuplicateKeyError(f"duplicate key {value!r} for index {name}")
                seen.add(value)
        self.indexes[name] = {"key": keys, **({"unique": True} if unique else {})}
        return name

    def drop_index(self, name):
        self._check("drop_index")
        del self.indexes[name]
