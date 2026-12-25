"""
Unit tests for the s3_client.py module.

Tests the S3 client for downloading technical datasheets from AWS S3.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch, MagicMock

import pytest

from backend.app.config import settings
from backend.app import catalog as catalog_module
from backend.app.s3_client import S3Client, S3DownloadError, S3UploadError


class TestS3ClientInitialization:
    """Tests for S3Client initialization."""

    @patch("backend.app.s3_client.settings")
    def test_s3_client_default_env_vars(self, mock_settings: MagicMock) -> None:
        """Test S3Client initialization with default env vars."""
        mock_settings.aws_bucket_name = ""
        mock_settings.aws_access_key_id = None
        mock_settings.aws_secret_access_key = None
        mock_settings.aws_region = "us-east-1"

        with patch.dict(os.environ, {}, clear=True):
            client = S3Client()
            # Should not raise, but bucket_name will be empty
            assert client.bucket_name == ""

    @patch.dict(os.environ, {"AWS_BUCKET_NAME": "test-bucket"}, clear=True)
    def test_s3_client_with_bucket_env_var(self) -> None:
        """Test S3Client initialization reads bucket from env var."""
        client = S3Client()
        assert client.bucket_name == "test-bucket"

    def test_s3_client_explicit_parameters(self) -> None:
        """Test S3Client initialization with explicit parameters."""
        client = S3Client(
            bucket_name="my-bucket",
            aws_access_key_id="AKIAIOSFODNN7EXAMPLE",
            aws_secret_access_key="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
            aws_region="us-west-2",
        )
        assert client.bucket_name == "my-bucket"
        assert client.aws_access_key_id == "AKIAIOSFODNN7EXAMPLE"
        assert client.aws_region == "us-west-2"

    @patch("backend.app.s3_client.settings")
    def test_s3_client_default_region(self, mock_settings: MagicMock) -> None:
        """Test S3Client uses region when not specified via parameter."""
        mock_settings.aws_bucket_name = ""
        mock_settings.aws_access_key_id = None
        mock_settings.aws_secret_access_key = None
        mock_settings.aws_region = "eu-west-1"

        with patch.dict(os.environ, {}, clear=True):
            client = S3Client()
            assert client.aws_region == "eu-west-1"

    @patch("backend.app.s3_client.settings")
    def test_s3_client_default_region_fallback(self, mock_settings: MagicMock) -> None:
        """Test S3Client falls back to us-east-1 when no region specified."""
        mock_settings.aws_bucket_name = ""
        mock_settings.aws_access_key_id = None
        mock_settings.aws_secret_access_key = None
        mock_settings.aws_region = "us-east-1"

        with patch.dict(os.environ, {}, clear=True):
            client = S3Client()
            assert client.aws_region == "us-east-1"


class TestS3DownloadPdf:
    """Tests for download_pdf method."""

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_success(self, mock_boto3: MagicMock) -> None:
        """Test download_pdf returns bytes on success."""
        # Setup mock
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        # Mock response with PDF bytes
        mock_body = MagicMock()
        mock_body.read.return_value = b"%PDF-1.4 test content"
        mock_s3.get_object.return_value = {"Body": mock_body}

        client = S3Client(bucket_name="test-bucket")
        result = client.download_pdf("paneles/test-panel.pdf")

        assert isinstance(result, bytes)
        assert b"%PDF-1.4" in result
        mock_s3.get_object.assert_called_once_with(
            Bucket="test-bucket", Key="paneles/test-panel.pdf"
        )

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_uses_one_attempt_capped_phase_timeouts(
        self, mock_boto3: MagicMock
    ) -> None:
        bounded_s3 = mock_boto3.client.return_value
        bounded_s3.get_object.return_value = {
            "Body": MagicMock(read=MagicMock(return_value=b"{}"))
        }

        result = S3Client(bucket_name="test-bucket").download_pdf(
            "index/catalog_index.json", timeout_seconds=2.5
        )

        assert result == b"{}"
        config = mock_boto3.client.call_args.kwargs["config"]
        assert config.connect_timeout == 2.5
        assert config.read_timeout == 2.5
        assert config.retries["total_max_attempts"] == 1

    @patch("backend.app.s3_client.boto3")
    def test_bounded_downloads_share_clients_within_their_timeout(
        self, mock_boto3: MagicMock
    ) -> None:
        mock_boto3.client.side_effect = lambda *_, **__: MagicMock()
        client = S3Client(bucket_name="test-bucket")

        shared = {id(client._client_for_timeout(t)) for t in (16.0, 19.9, 17.3)}
        assert len(shared) == 1 and mock_boto3.client.call_count == 1

        for timeout in (0.4, 1.0, 3.9, 7.0, 24.9, 500.0):
            mock_boto3.client.reset_mock()
            S3Client(bucket_name="test-bucket")._client_for_timeout(timeout)
            config = mock_boto3.client.call_args.kwargs["config"]
            assert max(config.connect_timeout, config.read_timeout) <= timeout
            assert config.retries["total_max_attempts"] == 1

    @patch("backend.app.s3_client.boto3")
    def test_bounded_client_is_built_once_across_threads(
        self, mock_boto3: MagicMock
    ) -> None:
        client = S3Client(bucket_name="test-bucket")
        with ThreadPoolExecutor(8) as pool:
            list(pool.map(client._client_for_timeout, [20.0] * 32))
        assert mock_boto3.client.call_count == 1

    @patch("backend.app.s3_client.time.time")
    @patch("backend.app.s3_client.boto3")
    def test_idle_connections_are_dropped_before_a_single_attempt(
        self, mock_boto3: MagicMock, mock_time: MagicMock
    ) -> None:
        client = S3Client(bucket_name="test-bucket")
        for now, closes in ((100.0, 0), (104.0, 0), (400.0, 1), (401.0, 1)):
            mock_time.return_value = now
            client._client_for_timeout(20.0)
            assert mock_boto3.client.return_value.close.call_count == closes
        assert mock_boto3.client.call_count == 1

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_file_not_found(self, mock_boto3: MagicMock) -> None:
        """Test download_pdf raises S3DownloadError when file not found."""
        from botocore.exceptions import ClientError

        # Setup mock to raise NoSuchKey error
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        error_response = {"Error": {"Code": "NoSuchKey", "Message": "Not Found"}}
        mock_s3.get_object.side_effect = ClientError(error_response, "GetObject")

        client = S3Client(bucket_name="test-bucket")

        with pytest.raises(S3DownloadError) as exc_info:
            client.download_pdf("paneles/nonexistent.pdf")

        assert "File not found in S3" in str(exc_info.value)

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_no_bucket_configured(self, mock_boto3: MagicMock) -> None:
        """Test download_pdf raises error when bucket not configured."""
        client = S3Client(bucket_name="")

        with pytest.raises(S3DownloadError) as exc_info:
            client.download_pdf("test.pdf")

        assert "bucket name not configured" in str(exc_info.value)

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_generic_client_error(self, mock_boto3: MagicMock) -> None:
        """Test download_pdf raises S3DownloadError on generic client error."""
        from botocore.exceptions import ClientError

        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        error_response = {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}
        mock_s3.get_object.side_effect = ClientError(error_response, "GetObject")

        client = S3Client(bucket_name="test-bucket")

        with pytest.raises(S3DownloadError) as exc_info:
            client.download_pdf("test.pdf")

        assert "S3 download failed" in str(exc_info.value)

    @patch("backend.app.s3_client.boto3")
    def test_download_pdf_no_credentials(self, mock_boto3: MagicMock) -> None:
        """Test download_pdf raises error when credentials not available."""
        from botocore.exceptions import NoCredentialsError

        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3
        mock_s3.get_object.side_effect = NoCredentialsError()

        client = S3Client(bucket_name="test-bucket")

        with pytest.raises(S3DownloadError) as exc_info:
            client.download_pdf("test.pdf")

        assert "credentials" in str(exc_info.value).lower()


def test_catalog_propagates_optional_download_timeout() -> None:
    with patch.object(catalog_module, "s3_client") as mock_s3:
        mock_s3.download_pdf.return_value = b'{"productos": []}'

        catalog = catalog_module.get_catalog(force_reload=True, timeout_seconds=4.0)

    assert catalog.products == []
    mock_s3.download_pdf.assert_called_once_with(
        catalog_module.CATALOG_INDEX_PATH, timeout_seconds=4.0
    )


class TestS3FileExists:
    """Tests for file_exists method."""

    @patch("backend.app.s3_client.boto3")
    def test_file_exists_returns_true(self, mock_boto3: MagicMock) -> None:
        """Test file_exists returns True when file exists."""
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3
        mock_s3.head_object.return_value = {}  # No exception means file exists

        client = S3Client(bucket_name="test-bucket")
        result = client.file_exists("paneles/test.pdf")

        assert result is True
        mock_s3.head_object.assert_called_once_with(
            Bucket="test-bucket", Key="paneles/test.pdf"
        )

    @patch("backend.app.s3_client.boto3")
    def test_file_exists_returns_false(self, mock_boto3: MagicMock) -> None:
        """Test file_exists returns False when file doesn't exist."""
        from botocore.exceptions import ClientError

        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3
        mock_s3.head_object.side_effect = ClientError(
            {"Error": {"Code": "404", "Message": "Not Found"}}, "HeadObject"
        )

        client = S3Client(bucket_name="test-bucket")
        result = client.file_exists("paneles/nonexistent.pdf")

        assert result is False

    @patch("backend.app.s3_client.boto3")
    def test_file_exists_no_bucket(self, mock_boto3: MagicMock) -> None:
        """Test file_exists returns False when bucket not configured."""
        client = S3Client(bucket_name="")

        result = client.file_exists("test.pdf")

        assert result is False
        # boto3 should not be called
        mock_boto3.client.assert_not_called()


class TestS3ClientLazyInitialization:
    """Tests for lazy client initialization."""

    @patch("backend.app.s3_client.boto3")
    def test_client_property_lazy_init(self, mock_boto3: MagicMock) -> None:
        """Test that boto3 client is not initialized until accessed."""
        client = S3Client(bucket_name="test-bucket")

        # Client should not be initialized yet
        assert client._client is None

        # Access the client property
        _ = client.client

        # Now it should be initialized
        assert client._client is not None
        mock_boto3.client.assert_called_once()

    @patch("backend.app.s3_client.boto3")
    @patch("backend.app.s3_client.settings")
    def test_client_uses_default_credential_chain_without_static_keys(
        self, mock_settings: MagicMock, mock_boto3: MagicMock
    ) -> None:
        """S3 client omits credential args when local static keys are absent."""
        mock_settings.aws_bucket_name = "test-bucket"
        mock_settings.aws_access_key_id = None
        mock_settings.aws_secret_access_key = None
        mock_settings.aws_region = "eu-west-1"

        with patch.dict(os.environ, {}, clear=True):
            client = S3Client()
            _ = client.client

        mock_boto3.client.assert_called_once()
        args, kwargs = mock_boto3.client.call_args
        assert args == ("s3",)
        assert kwargs["region_name"] == "eu-west-1"
        assert "aws_access_key_id" not in kwargs
        assert "aws_secret_access_key" not in kwargs
        assert (
            kwargs["config"].connect_timeout == mock_settings.s3_connect_timeout_seconds
        )
        assert kwargs["config"].read_timeout == mock_settings.s3_read_timeout_seconds

    @patch("backend.app.s3_client.boto3")
    def test_client_uses_explicit_local_static_keys_when_provided(
        self, mock_boto3: MagicMock
    ) -> None:
        """Explicit local AWS keys remain supported for developer machines."""
        client = S3Client(
            bucket_name="test-bucket",
            aws_access_key_id="local-access",
            aws_secret_access_key="local-secret",
            aws_region="us-west-2",
        )

        _ = client.client

        mock_boto3.client.assert_called_once()
        args, kwargs = mock_boto3.client.call_args
        assert args == ("s3",)
        assert kwargs["aws_access_key_id"] == "local-access"
        assert kwargs["aws_secret_access_key"] == "local-secret"
        assert kwargs["region_name"] == "us-west-2"
        assert kwargs["config"].connect_timeout == settings.s3_connect_timeout_seconds
        assert kwargs["config"].read_timeout == settings.s3_read_timeout_seconds


class TestS3DownloadError:
    """Tests for S3DownloadError exception."""

    def test_s3_download_error_is_exception(self) -> None:
        """Test S3DownloadError inherits from Exception."""
        error = S3DownloadError("Test error")
        assert isinstance(error, Exception)

    def test_s3_download_error_message(self) -> None:
        """Test S3DownloadError preserves error message."""
        error = S3DownloadError("Custom error message")
        assert str(error) == "Custom error message"


class TestS3UploadError:
    """Tests for S3UploadError exception."""

    def test_s3_upload_error_is_exception(self) -> None:
        """Test S3UploadError inherits from Exception."""
        error = S3UploadError("Test upload error")
        assert isinstance(error, Exception)

    def test_s3_upload_error_message(self) -> None:
        """Test S3UploadError preserves error message."""
        error = S3UploadError("Upload failed")
        assert str(error) == "Upload failed"


class TestS3PutObject:
    """Tests for put_object method."""

    @patch("backend.app.s3_client.boto3")
    def test_put_object_success(self, mock_boto3: MagicMock) -> None:
        """Test put_object calls S3 with correct parameters on success."""
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        client = S3Client(bucket_name="test-bucket")
        data = b'{"session_id": "abc-123"}'

        client.put_object(
            key="conversations/abc-123/1_2026-05-07T20:39:00Z.json",
            data=data,
        )

        mock_s3.put_object.assert_called_once_with(
            Bucket="test-bucket",
            Key="conversations/abc-123/1_2026-05-07T20:39:00Z.json",
            Body=data,
            ContentType="application/json",
        )

    @patch("backend.app.s3_client.boto3")
    def test_put_object_custom_content_type(self, mock_boto3: MagicMock) -> None:
        """Test put_object respects custom content_type parameter."""
        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3

        client = S3Client(bucket_name="test-bucket")
        client.put_object(
            key="test.txt",
            data=b"hello",
            content_type="text/plain",
        )

        mock_s3.put_object.assert_called_once_with(
            Bucket="test-bucket",
            Key="test.txt",
            Body=b"hello",
            ContentType="text/plain",
        )

    @patch("backend.app.s3_client.boto3")
    def test_put_object_raises_on_client_error(self, mock_boto3: MagicMock) -> None:
        """Test put_object raises S3UploadError on ClientError."""
        from botocore.exceptions import ClientError

        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3
        error_response = {"Error": {"Code": "AccessDenied", "Message": "Access Denied"}}
        mock_s3.put_object.side_effect = ClientError(error_response, "PutObject")

        client = S3Client(bucket_name="test-bucket")

        with pytest.raises(S3UploadError) as exc_info:
            client.put_object(key="test.json", data=b"{}")

        assert "S3 upload failed" in str(exc_info.value)

    @patch("backend.app.s3_client.boto3")
    def test_put_object_raises_on_no_credentials(self, mock_boto3: MagicMock) -> None:
        """Test put_object raises S3UploadError when credentials missing."""
        from botocore.exceptions import NoCredentialsError

        mock_s3 = MagicMock()
        mock_boto3.client.return_value = mock_s3
        mock_s3.put_object.side_effect = NoCredentialsError()

        client = S3Client(bucket_name="test-bucket")

        with pytest.raises(S3UploadError) as exc_info:
            client.put_object(key="test.json", data=b"{}")

        assert "credentials" in str(exc_info.value).lower()

    def test_put_object_raises_when_no_bucket(self) -> None:
        """Test put_object raises S3UploadError when bucket not configured."""
        client = S3Client(bucket_name="")

        with pytest.raises(S3UploadError) as exc_info:
            client.put_object(key="test.json", data=b"{}")

        assert "bucket name not configured" in str(exc_info.value)
