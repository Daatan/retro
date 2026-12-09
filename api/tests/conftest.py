"""Test bootstrap.

``ApiSettings`` requires ``ORACLE_API_KEY`` and validates it at import time
(``config.py`` builds ``settings`` on import). Set a default so the suite is
runnable locally and in CI without a real secret. ``setdefault`` leaves any
real value (e.g. set by the developer) untouched.
"""

import os
import tempfile

os.environ.setdefault("ORACLE_API_KEY", "test-key")
# No SSM lookup of the Jev provider under test (retro#901): legacy settings unless a test sets one.
os.environ.setdefault("JEV_PROVIDER_SSM_NAME", "")

# The forecast cache is disk-backed and shared across processes (retro#405) —
# exactly the property that makes the REAL directory poisonous under test: a
# previous pytest run's entries would satisfy this run's pipeline calls. Every
# run gets a fresh directory. Must happen before forecast_api imports, because
# cache.py builds its singleton at import time.
os.environ.setdefault("CACHE_DIR", tempfile.mkdtemp(prefix="oracle-forecast-cache-test-"))

# The app's startup (lifespan) loads the source leaderboard, by default from
# data_dir (/home/ubuntu/truthmachine/data). Some CI runner images have a
# /home/ubuntu the runner user cannot enter, and on Python 3.12 (the box's version,
# which CI pins since retro#1116) Path.exists() raises PermissionError there instead
# of returning False. That failed every `with TestClient(app)` test on those runners.
# A path in a fresh empty directory: the file is missing, as on a dev box.
os.environ.setdefault(
    "LEADERBOARD_PATH",
    os.path.join(tempfile.mkdtemp(prefix="oracle-leaderboard-test-"), "leaderboard.json"),
)

# The settlement match gate (retro#388) ships enabled so it can shadow in prod.
# In the suite it must be OFF by default: it fires on every pinning fixture, and
# a test run should not depend on Bedrock being reachable (it fails open, so the
# assertions still hold — but each attempt costs a real timeout). Tests that
# exercise the gate turn it on explicitly.
os.environ.setdefault("SETTLEMENT_VERIFIER_ENABLED", "false")

# The verdict store (retro#532) also ships enabled, and is also OFF under test
# by default, for two reasons of its own: suites assert on verify-call counts,
# which a cross-test cache hit would silently satisfy; and the default path
# lives under data_dir, which does not exist on a dev box. Cache tests turn it
# on explicitly against a tmp_path store. Single-shot sampling for the same
# call-count reason; majority tests raise it explicitly.
os.environ.setdefault("SETTLEMENT_VERDICT_CACHE_ENABLED", "false")
os.environ.setdefault("SETTLEMENT_VERIFIER_VOTES", "1")

# The event decomposition store (retro#758) — same reasons as the verdict store
# above: its default path lives under data_dir, which does not exist on a dev
# box, and a cross-test cache hit would silently satisfy a call-count assertion.
# test_event_decomposition_store.py exercises the store directly against a
# tmp_path, unaffected by this.
os.environ.setdefault("EVENT_DECOMPOSITION_CACHE_ENABLED", "false")
# The extraction memo (retro#895) — same reasons again: default path under data_dir, and a
# cross-test hit would skip a mocked extractor call. test_extraction_memo.py turns it on
# against a tmp_path store.
os.environ.setdefault("EXTRACTION_MEMO_ENABLED", "false")

# The subject gate (retro#805/#833) ships enabled, and derive_subject_card() makes a real
# Bedrock/Haiku call once per question — so every un-stubbed run_forecast in the suite paid a
# network round trip (~2 s each; the 69-case aggregation matrix alone took 2m+ for ~25 s of CPU)
# and, with AWS credentials on the box, real tokens. OFF by default under test; tests that
# exercise the gate turn it on explicitly (retro#887).
os.environ.setdefault("SUBJECT_GATE_ENABLED", "false")


import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _fresh_jev_provider():
    """The Jev provider choice is resolved once per process (retro#901, platform#108); no test
    inherits another's."""
    from forecast_api import jev_shadow
    jev_shadow._PROVIDER.clear()
    yield
    jev_shadow._PROVIDER.clear()
