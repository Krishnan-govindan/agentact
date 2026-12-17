"""The MCP source over streamable HTTP, against the bundled server with a bearer token."""
import asyncio
import os
import socket
import subprocess
import sys
import time

import pytest

from agentact.sources import ReadOnlyViolation, SourceError
from agentact.sources.mcp_source import MCPSource

pytestmark = pytest.mark.skipif(not os.environ.get("ADS_DB_URL"), reason="needs ADS_DB_URL with the sample ads DB")
TOKEN = "test-token-0123456789abcdef"


@pytest.fixture(scope="module")
def server():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = subprocess.Popen([sys.executable, "-m", "agentact.mcp_servers.ads_sql", "--http", str(port)],
                         env={**os.environ, "ADS_MCP_TOKEN": TOKEN}, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(50):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=0.2).close()
            break
        except OSError:
            time.sleep(0.2)
    yield f"http://127.0.0.1:{port}/mcp"
    p.terminate()
    p.wait(5)


def _src(url, token):
    return MCPSource("http_test", {"type": "mcp", "transport": "http", "url": url, "dialect": "postgres",
                                   "headers": {"Authorization": f"Bearer {token}"},
                                   "actions": {"pause_campaign": "pause_campaign"}})


def test_http_query_and_schema(server):
    async def go():
        src = _src(server, TOKEN)
        tables = {t["table"] for t in await src.schema()}
        assert "ads.ad_insights" in tables
        rows = await src.query("SELECT count(*) AS n FROM ads.ad_insights")
        assert rows[0]["n"] > 0
        with pytest.raises(ReadOnlyViolation):
            await src.query("UPDATE ads.campaigns SET status = 'x'")

    asyncio.run(go())


def test_http_wrong_token_refused(server):
    async def go():
        with pytest.raises(Exception):
            await _src(server, "wrong-token-wrong-token").query("SELECT 1 AS x")

    asyncio.run(go())
