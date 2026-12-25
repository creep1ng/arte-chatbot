"""S3 client module for downloading technical datasheets from AWS S3.

This module provides a client to interact with AWS S3 for downloading
PDF files containing technical product datasheets.
"""

import logging
import os
import threading
import time
from typing import Any, Optional

import boto3
from botocore.client import BaseClient  # type: ignore[import-untyped]
from botocore.config import Config
from botocore.exceptions import ClientError, NoCredentialsError

from backend.app.config import settings

logger = logging.getLogger(__name__)

# botocore fixes timeouts per client, so bounded calls share one client per step.
# A call uses the largest step that does not exceed its own timeout.
_TIMEOUT_STEPS_SECONDS = (1.0, 1.6, 2.5, 4.0, 6.3, 10.0, 16.0, 25.0, 40.0, 63.0, 100.0)
# Bounded calls make a single attempt, so they must not start on a connection
# that S3 closed while Lambda was frozen. Same idle limit as httpx's default.
_MAX_IDLE_CONNECTION_SECONDS = 5.0


def _build_s3_client_kwargs(
    aws_access_key_id: Optional[str],
    aws_secret_access_key: Optional[str],
    aws_region: str,
) -> dict[str, Any]:
    """Build boto3 S3 client kwargs without disabling the default credential chain."""
    kwargs: dict[str, Any] = {"region_name": aws_region}
    if aws_access_key_id and aws_secret_access_key:
        kwargs["aws_access_key_id"] = aws_access_key_id
        kwargs["aws_secret_access_key"] = aws_secret_access_key
        session_token = os.getenv("AWS_SESSION_TOKEN")
        if session_token:
            kwargs["aws_session_token"] = session_token
    return kwargs


class S3DownloadError(Exception):
    """Raised when S3 download operations fail."""

    pass


class S3NotModified(Exception):
    """Raised when a conditional download finds the known version unchanged."""


class S3UploadError(Exception):
    """Raised when S3 upload operations fail."""

    pass


class DownloadedPdf(bytes):
    """Object bytes that remember which S3 version (ETag) they came from."""

    etag: Optional[str] = None


class S3Client:
    """Client for interacting with AWS S3 to download PDF files."""

    def __init__(
        self,
        bucket_name: Optional[str] = None,
        aws_access_key_id: Optional[str] = None,
        aws_secret_access_key: Optional[str] = None,
        aws_region: Optional[str] = None,
    ) -> None:
        """Initialize the S3 client.

        Args:
            bucket_name: Name of the S3 bucket. Defaults to AWS_BUCKET_NAME env var.
                         If provided explicitly, takes precedence over env/settings.
            aws_access_key_id: AWS access key ID. Defaults to AWS_ACCESS_KEY_ID env var.
                               If provided explicitly, takes precedence over env/settings.
            aws_secret_access_key: AWS secret access key. Defaults to AWS_SECRET_ACCESS_KEY env var.
                                   If provided explicitly, takes precedence over env/settings.
            aws_region: AWS region. Defaults to AWS_REGION env var.
                        If provided explicitly, takes precedence over env/settings.
        """
        # Use explicit parameters if provided, otherwise fallback to env/settings
        self.bucket_name = (
            bucket_name
            if bucket_name is not None
            else (os.getenv("AWS_BUCKET_NAME") or settings.aws_bucket_name)
        )
        self.aws_access_key_id = (
            aws_access_key_id
            if aws_access_key_id is not None
            else (os.getenv("AWS_ACCESS_KEY_ID") or settings.aws_access_key_id)
        )
        self.aws_secret_access_key = (
            aws_secret_access_key
            if aws_secret_access_key is not None
            else (os.getenv("AWS_SECRET_ACCESS_KEY") or settings.aws_secret_access_key)
        )
        self.aws_region = (
            aws_region
            if aws_region is not None
            else (os.getenv("AWS_REGION") or settings.aws_region)
        )

        if not self.bucket_name:
            logger.warning("AWS_BUCKET_NAME not configured")

        self._client = None
        self._bounded_clients: dict[float, tuple[BaseClient, float]] = {}
        self._bounded_clients_lock = threading.Lock()

    @property
    def client(self):
        """Lazy initialization of the boto3 S3 client."""
        if self._client is None:
            self._client = boto3.client(
                "s3",
                **_build_s3_client_kwargs(
                    self.aws_access_key_id,
                    self.aws_secret_access_key,
                    self.aws_region,
                ),
                config=Config(
                    connect_timeout=settings.s3_connect_timeout_seconds,
                    read_timeout=settings.s3_read_timeout_seconds,
                ),
            )
        return self._client

    def _client_for_timeout(self, timeout_seconds: Optional[float]) -> BaseClient:
        """Return a shared client; bounded ones never exceed the given timeout."""
        if timeout_seconds is None:
            return self.client
        step = max(
            (step for step in _TIMEOUT_STEPS_SECONDS if step <= timeout_seconds),
            default=None,
        )
        if step is None:
            return self._build_bounded_client(timeout_seconds)
        with self._bounded_clients_lock:
            now = time.time()
            client, used_at = self._bounded_clients.get(step, (None, now))
            if client is None:
                client = self._build_bounded_client(step)
            elif not 0 <= now - used_at <= _MAX_IDLE_CONNECTION_SECONDS:
                client.close()  # Drops idle connections; the client stays usable.
            self._bounded_clients[step] = (client, now)
            return client

    def _build_bounded_client(self, timeout_seconds: float) -> BaseClient:
        """Build a one-attempt client whose phase timeouts are capped."""
        return boto3.client(
            "s3",
            **_build_s3_client_kwargs(
                self.aws_access_key_id,
                self.aws_secret_access_key,
                self.aws_region,
            ),
            config=Config(
                connect_timeout=min(
                    timeout_seconds, settings.s3_connect_timeout_seconds
                ),
                read_timeout=min(timeout_seconds, settings.s3_read_timeout_seconds),
                retries={"total_max_attempts": 1, "mode": "standard"},
            ),
        )

    def download_pdf(
        self, s3_key: str, timeout_seconds: Optional[float] = None
    ) -> bytes:
        """Download a PDF file from S3 and return raw bytes.

        Args:
            s3_key: The S3 key (path) to the PDF file.
                    Example: "paneles/jinko-tiger-pro-460w.pdf"

        Returns:
            Raw bytes of the PDF file. They carry the ETag when S3 reports it.

        Raises:
            S3DownloadError: If the download fails.
        """
        return self._get_pdf(s3_key, timeout_seconds)

    def download_pdf_if_changed(
        self, s3_key: str, etag: str, timeout_seconds: Optional[float] = None
    ) -> Optional[bytes]:
        """Download a PDF only when its current version is not ``etag``.

        Args:
            s3_key: The S3 key (path) to the PDF file.
            etag: ETag of the version already known.
            timeout_seconds: Time available for the request.

        Returns:
            None when the PDF is unchanged, otherwise the bytes of the new version.

        Raises:
            S3DownloadError: If the check or the download fails.
        """
        try:
            return self._get_pdf(s3_key, timeout_seconds, IfNoneMatch=etag)
        except S3NotModified:
            logger.info("S3 object unchanged since last upload")
            return None

    def _get_pdf(
        self, s3_key: str, timeout_seconds: Optional[float], **conditions: str
    ) -> bytes:
        """Get and validate an object, optionally with S3 request conditions."""
        if not self.bucket_name:
            raise S3DownloadError("S3 bucket name not configured")

        try:
            logger.debug(
                "S3 download initiated: bucket=%s, key=%s",
                self.bucket_name,
                s3_key,
            )
            logger.info("Downloading S3 object: %s/%s", self.bucket_name, s3_key)
            request_client = self._client_for_timeout(timeout_seconds)
            response = request_client.get_object(
                Bucket=self.bucket_name, Key=s3_key, **conditions
            )
            content_length = response.get("ContentLength")
            if content_length and content_length > settings.max_pdf_bytes:
                raise S3DownloadError(
                    f"S3 object exceeds max PDF size: {s3_key} ({content_length} bytes)"
                )
            pdf_bytes = DownloadedPdf(response["Body"].read())
            pdf_bytes.etag = response.get("ETag")
            if len(pdf_bytes) > settings.max_pdf_bytes:
                raise S3DownloadError(
                    f"S3 object exceeds max PDF size: {s3_key} ({len(pdf_bytes)} bytes)"
                )
            if s3_key.lower().endswith(".pdf") and not pdf_bytes.startswith(b"%PDF"):
                raise S3DownloadError(f"S3 object is not a valid PDF: {s3_key}")
            logger.debug(
                "S3 download complete: key=%s, size_bytes=%d",
                s3_key,
                len(pdf_bytes),
            )
            logger.info("Downloaded %d bytes from %s", len(pdf_bytes), s3_key)
            return pdf_bytes
        except ClientError as e:
            metadata = e.response.get("ResponseMetadata", {})
            if conditions and metadata.get("HTTPStatusCode") == 304:
                raise S3NotModified from None
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            logger.error("S3 client error (%s): %s", error_code, e)
            if error_code == "NoSuchKey":
                raise S3DownloadError(f"File not found in S3: {s3_key}") from e
            raise S3DownloadError(f"S3 download failed: {e}") from e
        except NoCredentialsError:
            logger.error("AWS credentials not available")
            raise S3DownloadError("AWS credentials not configured") from None
        except Exception as e:
            logger.exception("Unexpected error downloading from S3: %s", e)
            raise S3DownloadError(f"Unexpected S3 error: {e}") from e

    def file_exists(self, s3_key: str) -> bool:
        """Check if a file exists in S3.

        Args:
            s3_key: The S3 key (path) to check.

        Returns:
            True if the file exists, False otherwise.
        """
        if not self.bucket_name:
            return False

        try:
            self.client.head_object(Bucket=self.bucket_name, Key=s3_key)
            logger.debug("S3 file exists: bucket=%s, key=%s", self.bucket_name, s3_key)
            return True
        except ClientError:
            logger.debug(
                "S3 file not found: bucket=%s, key=%s", self.bucket_name, s3_key
            )
            return False

    def put_object(
        self,
        key: str,
        data: bytes,
        content_type: str = "application/json",
    ) -> None:
        """Upload data to S3.

        Args:
            key: The S3 key (path) for the object.
            data: Raw bytes to upload.
            content_type: MIME type of the object. Defaults to application/json.

        Raises:
            S3UploadError: If the upload fails.
        """
        if not self.bucket_name:
            raise S3UploadError("S3 bucket name not configured")

        try:
            logger.debug(
                "S3 upload initiated: bucket=%s, key=%s, size_bytes=%d",
                self.bucket_name,
                key,
                len(data),
            )
            self.client.put_object(
                Bucket=self.bucket_name,
                Key=key,
                Body=data,
                ContentType=content_type,
            )
            logger.info("Uploaded %d bytes to %s", len(data), key)
        except ClientError as e:
            error_code = e.response.get("Error", {}).get("Code", "Unknown")
            logger.error("S3 upload client error (%s): %s", error_code, e)
            raise S3UploadError(f"S3 upload failed: {e}") from e
        except NoCredentialsError:
            logger.error("AWS credentials not available for upload")
            raise S3UploadError("AWS credentials not configured") from None
        except Exception as e:
            logger.exception("Unexpected error uploading to S3: %s", e)
            raise S3UploadError(f"Unexpected S3 upload error: {e}") from e
