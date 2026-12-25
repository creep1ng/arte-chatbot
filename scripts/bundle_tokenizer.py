"""Download the tiktoken encodings the backend needs into a directory.

Used at build time by the Lambda package and ``backend/Dockerfile``, so the
running app never downloads them. tiktoken itself fetches each file, checks it
against its pinned SHA-256 and names it the way its cache lookup expects. Files
already in the directory with the right hash are not downloaded again.
"""

import argparse
from pathlib import Path
import os
import signal
import sys

DOWNLOAD_TIMEOUT_SECONDS = 120


def bundle_encodings(target: Path) -> None:
    """Store every encoding of the model registry in ``target``.

    Args:
        target: Directory the app later uses as ``TIKTOKEN_CACHE_DIR``.

    Raises:
        SystemExit: If an encoding cannot be downloaded, verified or stored.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import tiktoken

    from backend.app.model_capabilities import MODEL_CAPABILITIES

    names = {capabilities.encoding for capabilities in MODEL_CAPABILITIES.values()}
    previous = os.environ.get("TIKTOKEN_CACHE_DIR")
    # tiktoken raises, instead of ignoring it, when it cannot write to this one.
    os.environ["TIKTOKEN_CACHE_DIR"] = str(target)
    try:
        for name in sorted(names):
            tiktoken.get_encoding(name)
    except Exception as error:
        raise SystemExit(f"Cannot bundle the tokenizer encodings: {error}") from error
    finally:
        if previous is None:
            del os.environ["TIKTOKEN_CACHE_DIR"]
        else:
            os.environ["TIKTOKEN_CACHE_DIR"] = previous
    if not target.is_dir() or not any(target.iterdir()):
        raise SystemExit(f"tiktoken stored no encoding in {target}")


def main() -> None:
    """CLI entrypoint."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target", type=Path, help="Destination directory.")
    args = parser.parse_args()
    # tiktoken downloads without a timeout: kill a stalled build instead.
    signal.alarm(DOWNLOAD_TIMEOUT_SECONDS)
    bundle_encodings(args.target)
    signal.alarm(0)
    print(f"Tokenizer encodings ready: {args.target}")


if __name__ == "__main__":
    main()
