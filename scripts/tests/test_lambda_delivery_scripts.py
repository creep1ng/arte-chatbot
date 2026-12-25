"""Tests for Lambda delivery package, smoke, and rollback helpers."""

from __future__ import annotations

import ast
import base64
import hashlib
import importlib.util
import marshal
from pathlib import Path
import shutil
import subprocess
import sys
import zipfile

from botocore.exceptions import ClientError
import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import build_lambda_package
from build_lambda_package import (
    PRUNED_DEPENDENCIES,
    assert_sha256,
    build_package,
    dependency_install_command,
    lambda_runtime_python,
    scan_package,
    sha256_file,
)
from lambda_rollback import (
    discover_alias_target,
    rollback_lambda_alias,
)
from lambda_smoke import SmokeConfig, run_smoke


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def fake_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Tiny project whose model uses a local encoding, loaded by real tiktoken."""
    root = tmp_path / "project"
    encoding = root / "small.tiktoken"
    registry = "from types import SimpleNamespace\n"
    registry += "MODEL_CAPABILITIES = {'m': SimpleNamespace(encoding='small')}\n"
    files = {
        "backend/__init__.py": "",
        "backend/main.py": "ANSWER = 42\n",
        "backend/app/__init__.py": "",
        "backend/app/model_capabilities.py": registry,
        "rag/__init__.py": "",
        "small.tiktoken": "".join(
            f"{base64.b64encode(bytes([byte])).decode()} {byte}\n"
            for byte in range(256)
        ),
        str(build_lambda_package.RUNTIME_VARIABLES_PATH): (
            'variable "runtime" {\n  type = string\n  default = '
            f'"python{sys.version_info.major}.{sys.version_info.minor}"\n}}\n'
        ),
    }
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    (root / "scripts").mkdir()
    shutil.copy(REPOSITORY_ROOT / "scripts/bundle_tokenizer.py", root / "scripts")

    # tiktoken discovers encodings in the tiktoken_ext namespace package.
    plugin = tmp_path / "plugin/tiktoken_ext/small.py"
    plugin.parent.mkdir(parents=True)
    digest = hashlib.sha256(encoding.read_bytes()).hexdigest()
    plugin.write_text(
        "from tiktoken.load import load_tiktoken_bpe\n"
        "def small():\n"
        f"    ranks = load_tiktoken_bpe({str(encoding)!r}, {digest!r})\n"
        "    return {'name': 'small', 'pat_str': '.', 'mergeable_ranks': ranks,\n"
        "            'special_tokens': {}}\n"
        "ENCODING_CONSTRUCTORS = {'small': small}\n"
    )
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "plugin"))
    return root


class FakeHttpClient:
    """HTTP test double for smoke checks."""

    def get(self, url: str, **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        return httpx.Response(200, json={"status": "healthy"}, request=request)

    def post(self, url: str, **_: object) -> httpx.Response:
        request = httpx.Request("POST", url)
        return httpx.Response(
            200,
            json={
                "response": "ok",
                "session_id": "smoke-session",
                "num_sources": 1,
                "source_documents": [{"ruta": "raw/paneles/example.pdf"}],
            },
            request=request,
        )


class FakeTable:
    """DynamoDB Table test double."""

    def query(self, **kwargs: object) -> dict[str, object]:
        assert kwargs["ExpressionAttributeValues"] == {
            ":pk": "local-staging#ci#SESSION#smoke-session"
        }
        return {"Items": [{"PK": "local-staging#ci#SESSION#smoke-session"}]}


class FakeDynamoDBResource:
    """DynamoDB resource test double."""

    def Table(self, table_name: str) -> FakeTable:  # noqa: N802 - boto3 API shape
        assert table_name == "state-table"
        return FakeTable()


class FakeDeniedDynamoDBClient:
    """DynamoDB client that simulates IAM denial."""

    def describe_table(self, *, TableName: str) -> None:  # noqa: N803 - boto3 API shape
        assert TableName == "denied-table"
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "DescribeTable",
        )


class FakeLambdaClient:
    """Lambda client test double for alias discovery and rollback."""

    def __init__(self) -> None:
        self.version = "7"
        self.updated_to = ""

    def get_alias(self, *, FunctionName: str, Name: str) -> dict[str, object]:  # noqa: N803
        assert FunctionName == "backend"
        assert Name == "live"
        return {"FunctionVersion": self.version, "RoutingConfig": {}}

    def update_alias(
        self,
        *,
        FunctionName: str,
        Name: str,
        FunctionVersion: str,
        Description: str,
    ) -> None:
        assert FunctionName == "backend"
        assert Name == "live"
        assert Description == "Rollback to version 6"
        self.updated_to = FunctionVersion
        self.version = FunctionVersion


def test_package_scan_rejects_env_files_and_plaintext_secret_markers(
    tmp_path: Path,
) -> None:
    """Lambda package scan must fail on local env files and obvious secrets."""
    package_path = tmp_path / "bad.zip"
    with zipfile.ZipFile(package_path, "w") as archive:
        archive.writestr("backend/main.py", "print('ok')")
        archive.writestr(".env.deploy", "CHAT_API_KEY=secret")

    findings = scan_package(package_path)

    assert any("forbidden secret path" in finding for finding in findings)


def test_package_sha256_assertion_detects_mismatch(tmp_path: Path) -> None:
    """Package hash checks protect same-package promotion."""
    package_path = tmp_path / "package.zip"
    with zipfile.ZipFile(package_path, "w") as archive:
        archive.writestr("backend/main.py", "print('ok')")

    digest = sha256_file(package_path)
    assert_sha256(package_path, digest)
    with pytest.raises(SystemExit):
        assert_sha256(package_path, "0" * 64)


def test_dependency_install_uses_uv_pip_target_for_uv_run_compatibility(
    tmp_path: Path,
) -> None:
    """Package builds must not require pip inside the active uv environment."""
    requirements_path = tmp_path / "requirements.txt"
    package_root = tmp_path / "package"

    command = dependency_install_command(requirements_path, package_root)

    assert command[:3] == ["uv", "pip", "install"]
    assert "--python" in command
    assert sys.executable in command
    assert "--target" in command
    assert str(package_root) in command


def test_package_ships_the_verified_encoding_and_valid_bytecode(
    fake_project: Path, tmp_path: Path
) -> None:
    """Lambda must neither download the tokenizer nor recompile the sources."""
    package_path = tmp_path / "package.zip"
    build_package(fake_project, package_path, include_dependencies=False)

    encoding = fake_project / "small.tiktoken"
    cache_name = hashlib.sha1(str(encoding).encode()).hexdigest()
    with zipfile.ZipFile(package_path) as archive:
        names = archive.namelist()
        cached = archive.read(f"backend/app/tiktoken_cache/{cache_name}")
        assert cached == encoding.read_bytes()

        sources = [name for name in names if name.endswith(".py")]
        assert "backend/main.py" in sources
        for source in sources:
            bytecode = archive.read(importlib.util.cache_from_source(source))
            assert bytecode[:4] == importlib.util.MAGIC_NUMBER
            # Flag 0b01: hash-based and unchecked, so zip timestamps do not matter.
            assert int.from_bytes(bytecode[4:8], "little") == 0b01
            assert bytecode[8:16] == importlib.util.source_hash(archive.read(source))
            code = marshal.loads(bytecode[16:])
            assert code.co_filename == f"/var/task/{source}"
    assert scan_package(package_path) == []


def test_package_build_fails_when_the_encoding_does_not_match_its_hash(
    fake_project: Path, tmp_path: Path
) -> None:
    """A corrupted download must stop the build instead of shipping."""
    with (fake_project / "small.tiktoken").open("a") as encoding:
        encoding.write("corrupted\n")

    with pytest.raises(subprocess.CalledProcessError):
        build_package(
            fake_project, tmp_path / "package.zip", include_dependencies=False
        )
    assert not (tmp_path / "package.zip").exists()


def test_package_build_requires_the_lambda_python(
    fake_project: Path, tmp_path: Path
) -> None:
    """Bytecode of another Python version would be silently ignored in Lambda."""
    (fake_project / build_lambda_package.RUNTIME_VARIABLES_PATH).write_text(
        'variable "runtime" {\n  default = "python3.1"\n}\n'
    )

    with pytest.raises(SystemExit, match="Python 3.1 "):
        build_package(
            fake_project, tmp_path / "package.zip", include_dependencies=False
        )


def test_lambda_runtime_matches_the_python_ci_builds_with() -> None:
    """The version check reads the real Terraform variable."""
    pinned = (REPOSITORY_ROOT / ".python-version").read_text().strip()

    assert lambda_runtime_python(REPOSITORY_ROOT) == pinned


def test_package_build_rejects_a_zip_over_the_direct_upload_limit(
    fake_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An oversized package fails in the build, not in the deploy."""
    monkeypatch.setattr(build_lambda_package, "MAX_PACKAGE_BYTES", 100)

    with pytest.raises(SystemExit, match="direct upload"):
        build_package(
            fake_project, tmp_path / "package.zip", include_dependencies=False
        )


def test_runtime_code_never_imports_the_dependencies_left_out() -> None:
    """The package lacks these, so importing them would break production."""
    imported: set[str] = set()
    for directory in build_lambda_package.SOURCE_DIRECTORIES:
        for path in (REPOSITORY_ROOT / directory).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Import):
                    imported |= {alias.name.split(".")[0] for alias in node.names}
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imported.add(node.module.split(".")[0])

    assert "fastapi" in imported
    assert imported.isdisjoint(PRUNED_DEPENDENCIES)


def test_smoke_rejects_staging_when_base_url_matches_production() -> None:
    """Staging smoke must not accidentally target production."""
    config = SmokeConfig(
        base_url="https://chatbot.artesolutions.com.co",
        chat_api_key="key",
        forbidden_urls=("https://chatbot.artesolutions.com.co",),
    )

    with pytest.raises(RuntimeError, match="production host|forbidden"):
        run_smoke(config, http_client=FakeHttpClient())


def test_smoke_validates_health_chat_state_and_iam_denial() -> None:
    """Smoke checks cover direct endpoint, File Inputs, DynamoDB, and IAM denial."""
    config = SmokeConfig(
        base_url="https://staging-chatbot-api-ci.example.com",
        chat_api_key="key",
        require_source_docs=True,
        state_table_name="state-table",
        state_key_prefix="local-staging#ci",
        iam_denied_dynamodb_table_name="denied-table",
    )

    evidence = run_smoke(
        config,
        http_client=FakeHttpClient(),
        dynamodb_resource=FakeDynamoDBResource(),
        dynamodb_client=FakeDeniedDynamoDBClient(),
    )

    assert "health ok: healthy" in evidence
    assert "file inputs ok: source_documents=1" in evidence
    assert "dynamodb persistence ok" in evidence
    assert "iam denied ok: dynamodb" in evidence


def test_rollback_discovers_and_restores_lambda_alias() -> None:
    """Rollback helper must discover the old target before alias restore."""
    client = FakeLambdaClient()

    before = discover_alias_target(client, function_name="backend", alias_name="live")
    after = rollback_lambda_alias(
        client,
        function_name="backend",
        alias_name="live",
        target_version="6",
    )

    assert before.function_version == "7"
    assert client.updated_to == "6"
    assert after.function_version == "6"
