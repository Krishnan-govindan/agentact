"""Tests never touch the real data or memory: point both at temporary directories before imports."""
import os
import tempfile

_tmp = tempfile.mkdtemp(prefix="agentact-tests-")
os.environ.setdefault("AGENTACT_DATA_DIR", os.path.join(_tmp, "data"))
os.environ.setdefault("AGENTACT_COGNEE_DIR", os.path.join(_tmp, "cognee"))
os.environ.setdefault("AGENTACT_DISABLE_CHANNELS", "true")
