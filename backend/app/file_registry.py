"""Registry of catalog PDFs already uploaded to OpenAI, so they can be reused.

A record maps one S3 object version (key plus ETag) to the OpenAI file created
from it. OpenAI deletes the file itself through ``expires_after``; a record
always stops being used well before that moment.
"""

import hashlib
import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Hashable
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Optional, Protocol

from botocore.exceptions import ClientError

logger = logging.getLogger(__name__)

# Time between our record expiring and OpenAI deleting the file. It covers clock
# skew and any question that picked the file just before the record expired.
RECORD_SAFETY_SECONDS = 600
MAX_MEMORY_RECORDS = 256


@dataclass(frozen=True)
class FileRecord:
    """An OpenAI file that holds one version of a catalog PDF."""

    etag: str
    file_id: str
    size_bytes: int
    expires_at: int


def record_expiry(uploaded_at: float, file_ttl_seconds: int) -> int:
    """Return the epoch second after which an uploaded file is not reused.

    Args:
        uploaded_at: Epoch time taken before the upload started.
        file_ttl_seconds: Lifetime requested from OpenAI for the file.

    Returns:
        The record expiry, always earlier than the OpenAI file expiry.
    """
    return int(uploaded_at) + file_ttl_seconds - RECORD_SAFETY_SECONDS


def registry_scope(api_key: str, bucket_name: str) -> str:
    """Return a non-reversible id of the OpenAI account and the PDF bucket.

    File ids only work for the project that created them, so records made with
    another key, project or endpoint must never match.
    """
    parts = [
        "arte-openai-files",
        api_key,
        os.getenv("OPENAI_BASE_URL", ""),
        os.getenv("OPENAI_ORG_ID", ""),
        os.getenv("OPENAI_PROJECT_ID", ""),
        bucket_name,
    ]
    return hashlib.sha256("\0".join(parts).encode()).hexdigest()[:32]


class FileRegistry(Protocol):
    """Persistence boundary for reusable OpenAI files, keyed by S3 key."""

    def get(self, s3_key: str) -> Optional[FileRecord]:
        """Return the unexpired record of a PDF, if any."""

    def put(self, s3_key: str, record: FileRecord) -> None:
        """Store the record of a PDF, replacing any older one."""

    def forget(self, s3_key: str, file_id: str) -> None:
        """Drop the record of a PDF only while it still points to ``file_id``."""


class InMemoryFileRegistry:
    """Bounded, thread-safe registry for a single process."""

    def __init__(self, max_records: int = MAX_MEMORY_RECORDS) -> None:
        self._max_records = max_records
        self._records: OrderedDict[str, FileRecord] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, s3_key: str) -> Optional[FileRecord]:
        """Return the unexpired record of a PDF, if any."""
        with self._lock:
            record = self._records.get(s3_key)
            if record is None:
                return None
            if record.expires_at <= time.time():
                del self._records[s3_key]
                return None
            self._records.move_to_end(s3_key)
            return record

    def put(self, s3_key: str, record: FileRecord) -> None:
        """Store a record, evicting the least recently used one when full."""
        with self._lock:
            self._records[s3_key] = record
            self._records.move_to_end(s3_key)
            while len(self._records) > self._max_records:
                self._records.popitem(last=False)

    def forget(self, s3_key: str, file_id: str) -> None:
        """Drop the record of a PDF only while it still points to ``file_id``."""
        with self._lock:
            record = self._records.get(s3_key)
            if record is not None and record.file_id == file_id:
                del self._records[s3_key]


class DynamoDBFileRegistry:
    """Registry shared by Lambda instances through the chatbot state table.

    Keys: ``PK=[prefix#]FILE#{scope}#{s3_key}``, ``SK=OPENAI``.
    """

    def __init__(self, table: Any, scope: str, key_prefix: str = "") -> None:
        # The low-level client is thread-safe; the Table resource is not.
        self._client = table.meta.client
        self._table_name = table.name
        prefix = key_prefix.strip("#")
        self._pk_prefix = f"{prefix}#FILE#{scope}#" if prefix else f"FILE#{scope}#"

    def get(self, s3_key: str) -> Optional[FileRecord]:
        """Return the unexpired record of a PDF, if any."""
        item = self._client.get_item(
            TableName=self._table_name, Key=self._key(s3_key), ConsistentRead=True
        ).get("Item")
        # DynamoDB removes expired items late, so the expiry is checked here too.
        if not item or int(item["expires_at"]) <= time.time():
            return None
        return FileRecord(
            etag=item["etag"],
            file_id=item["file_id"],
            size_bytes=int(item["size_bytes"]),
            expires_at=int(item["expires_at"]),
        )

    def put(self, s3_key: str, record: FileRecord) -> None:
        """Store the record of a PDF, replacing any older one."""
        self._client.put_item(
            TableName=self._table_name,
            Item={
                **self._key(s3_key),
                "etag": record.etag,
                "file_id": record.file_id,
                "size_bytes": record.size_bytes,
                "expires_at": record.expires_at,
            },
        )

    def forget(self, s3_key: str, file_id: str) -> None:
        """Drop the record of a PDF only while it still points to ``file_id``."""
        try:
            self._client.delete_item(
                TableName=self._table_name,
                Key=self._key(s3_key),
                ConditionExpression="file_id = :file_id",
                ExpressionAttributeValues={":file_id": file_id},
            )
        except ClientError as exc:
            code = exc.response.get("Error", {}).get("Code")
            if code != "ConditionalCheckFailedException":
                raise

    def _key(self, s3_key: str) -> dict[str, str]:
        return {"PK": f"{self._pk_prefix}{s3_key}", "SK": "OPENAI"}


@dataclass(frozen=True)
class UploadedPdf:
    """A PDF available at OpenAI for a File Input request."""

    file_id: str
    # Other questions may use the file too, so only OpenAI's expiry deletes it.
    is_shared: bool
    # Uploaded by an earlier question, so OpenAI may no longer have it.
    is_reused: bool


class UploadFlights:
    """Let concurrent questions in one process share the same upload.

    Uses thread-safe futures because questions may run on different event loops.
    """

    def __init__(self) -> None:
        self._flights: dict[Hashable, "Future[Optional[UploadedPdf]]"] = {}
        self._lock = threading.Lock()

    def join(self, key: Hashable) -> tuple["Future[Optional[UploadedPdf]]", bool]:
        """Return the upload in progress for ``key`` and whether we must do it."""
        with self._lock:
            flight = self._flights.get(key)
            if flight is not None:
                return flight, False
            flight = Future()
            # A running future cannot be cancelled by a follower that gives up.
            flight.set_running_or_notify_cancel()
            self._flights[key] = flight
            return flight, True

    def finish(self, key: Hashable, uploaded: Optional[UploadedPdf]) -> None:
        """Release the followers; ``None`` tells them that the upload failed."""
        with self._lock:
            flight = self._flights.pop(key)
        flight.set_result(uploaded)
