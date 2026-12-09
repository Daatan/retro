"""Cloud SDKs stay in adapters (Daatan/platform#106; this guard is phase 0, Daatan/platform#107).

A cloud SDK may be imported only from a directory named `adapters/` or from a file listed in
`cloud-sdk-baseline.txt`, the imports that predate the guard. If a test here fails:

- a new import: put the cloud call behind a small port, the SDK in an adapter (news-indexer's
  `ingest_queue/` is the model: the port in `port.py`, one module per provider, picked by env);
- a stale baseline line: that file no longer imports a cloud SDK, so delete the line.

It lives in pipeline/tests but checks the whole repo, every project. news-indexer carries the
same guard (`tests/test_cloud_sdk_guard.py`); keep the two in step.
"""

import ast
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # the repo, not pipeline/
BASELINE = ROOT / "cloud-sdk-baseline.txt"
CLOUD_SDKS = ("boto3", "botocore", "aiobotocore", "google.cloud")
SKIP_DIRS = {"tests", "node_modules", "venv", "__pycache__", "build", "dist"}


def _is_cloud_sdk(module: str) -> bool:
    return any(module == sdk or module.startswith(sdk + ".") for sdk in CLOUD_SDKS)


def cloud_imports(source: str) -> list[tuple[int, str]]:
    """(line, module) of every cloud SDK import in `source`, inside functions too."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            found += [(node.lineno, a.name) for a in node.names if _is_cloud_sdk(a.name)]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            if _is_cloud_sdk(node.module):
                found.append((node.lineno, node.module))
            else:  # `from google import cloud`
                found += [
                    (node.lineno, f"{node.module}.{a.name}")
                    for a in node.names
                    if _is_cloud_sdk(f"{node.module}.{a.name}")
                ]
    return sorted(found)


def python_sources(root: Path = ROOT) -> list[Path]:
    """Every Python file the guard checks: all but tests, hidden dirs and build output."""
    out = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS and not d.startswith(".")]
        out += [
            Path(dirpath) / name
            for name in filenames
            if name.endswith(".py") and not name.startswith("test_") and name != "conftest.py"
        ]
    return sorted(out)


def baseline() -> set[str]:
    lines = (
        line.split("#", 1)[0].strip() for line in BASELINE.read_text(encoding="utf-8").splitlines()
    )
    return {line for line in lines if line}


def _in_adapters(rel: str) -> bool:
    return "adapters" in Path(rel).parts[:-1]


def _imports_by_file() -> dict[str, list[tuple[int, str]]]:
    out = {}
    for path in python_sources():
        found = cloud_imports(path.read_text(encoding="utf-8"))
        if found:
            out[path.relative_to(ROOT).as_posix()] = found
    return out


def test_cloud_sdks_are_imported_only_in_adapters_or_the_baseline():
    allowed = baseline()
    offenders = [
        f"{rel}:{line}: {module}"
        for rel, found in _imports_by_file().items()
        if not _in_adapters(rel) and rel not in allowed
        for line, module in found
    ]
    assert not offenders, (
        "cloud SDK imported outside adapters/ (put it behind a port; see this file's docstring):\n"
        + "\n".join(offenders)
    )


def test_every_baseline_line_still_imports_a_cloud_sdk():
    stale = sorted(baseline() - _imports_by_file().keys())
    assert not stale, (
        "no cloud SDK import any more, delete from cloud-sdk-baseline.txt:\n" + "\n".join(stale)
    )


def test_the_guard_sees_every_import_form():
    source = (
        "import boto3\n"
        "import os, botocore.session\n"
        "from botocore.config import Config\n"
        "import google.cloud.storage as gcs\n"
        "from google.cloud import bigquery\n"
        "from google import cloud\n"
        "def lazy():\n"
        "    import aiobotocore\n"
    )
    assert [m for _, m in cloud_imports(source)] == [
        "boto3",
        "botocore.session",
        "botocore.config",
        "google.cloud.storage",
        "google.cloud",
        "google.cloud",
        "aiobotocore",
    ]


def test_the_guard_ignores_what_is_not_a_cloud_sdk():
    source = (
        '"""import boto3 in a docstring"""\n'
        "import boto3_stubs\n"
        "from google import genai\n"
        "from .boto3 import shim\n"
        "import googleapiclient\n"
        "x = 'from google.cloud import storage'\n"
    )
    assert cloud_imports(source) == []


def test_the_walk_checks_code_and_skips_tests():
    names = {p.relative_to(ROOT).as_posix() for p in python_sources()}
    assert "pipeline/src/tm/web_search.py" in names
    assert "api/src/forecast_api/jev_shadow.py" in names
    assert any(n.startswith("bayesoracle/") for n in names)  # every project, not just pipeline/
    assert not any("/tests/" in f"/{n}" for n in names)
    assert _in_adapters("src/x/adapters/s3.py") and not _in_adapters("src/adapters.py")
