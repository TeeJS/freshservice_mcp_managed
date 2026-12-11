"""Exercise the shared-mode status tool through the MCP HTTP app."""

import json
import os
import unittest
from unittest.mock import patch

import httpx
from mcp import types
from starlette.testclient import TestClient

from freshservice_mcp import oauth, server


SETTINGS = {
    "MCP_OAUTH_ENABLED": "true",
    "MCP_OAUTH_ISSUER": "https://auth.example.test",
    "MCP_SERVER_URL": "https://mcp.example.test",
    "MCP_READ_GROUPS": "readers",
    "MCP_WRITE_GROUPS": "writers",
    "FRESHSERVICE_ENABLE_STATUS_UPDATES": "true",
}


def mcp_request(client, token, method, params=None):
    headers = {"Accept": "application/json, text/event-stream", "Authorization": f"Bearer {token}"}
    init = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {
            "protocolVersion": types.LATEST_PROTOCOL_VERSION, "capabilities": {},
            "clientInfo": {"name": "status-test", "version": "1"},
        },
    })
    init.raise_for_status()
    session_id = init.headers.get("mcp-session-id")
    if session_id:
        headers["mcp-session-id"] = session_id
    notification = {"jsonrpc": "2.0", "method": "notifications/initialized"}
    client.post("/mcp", headers=headers, json=notification).raise_for_status()
    response = client.post("/mcp", headers=headers, json={
        "jsonrpc": "2.0", "id": 2, "method": method, "params": params or {},
    })
    response.raise_for_status()
    for line in response.text.splitlines():
        if line.startswith("data:"):
            return json.loads(line[5:])
    return response.json()


class SharedStatusUpdatesTest(unittest.TestCase):
    def test_enable_requires_oauth_and_write_group(self):
        for overrides in (
            {"MCP_WRITE_GROUPS": ""},
            {"MCP_OAUTH_ENABLED": "false", "MCP_ALLOW_INSECURE": "true"},
        ):
            with self.subTest(overrides=overrides):
                with patch.dict(os.environ, SETTINGS | overrides, clear=True):
                    with self.assertRaises(SystemExit) as raised:
                        server.main()
                self.assertEqual(raised.exception.code, 1)

    def test_only_writers_can_move_tickets_and_only_status_is_sent(self):
        current_status = 2
        requests = []
        ignore_put = False

        def freshservice(request):
            nonlocal current_status
            self.assertEqual(request.url.path, "/api/v2/tickets/123")
            self.assertEqual(request.headers["authorization"], "Basic dGVzdC1rZXk6WA==")
            body = json.loads(request.content) if request.content else None
            requests.append((request.method, body))
            if request.method == "PUT" and not ignore_put:
                current_status = body["status"]
            return httpx.Response(200, json={"ticket": {"status": current_status}})

        real_client = httpx.AsyncClient

        def upstream_client(**kwargs):
            return real_client(transport=httpx.MockTransport(freshservice), **kwargs)

        def verify(_, token):
            return {"sub": token, "groups": [token]}

        with patch.dict(os.environ, SETTINGS, clear=True), patch.object(server.uvicorn, "run") as run:
            server.main()
        app = run.call_args.args[0]
        with (
            patch.object(oauth.ResourceServer, "verify", verify),
            patch.object(server, "FRESHSERVICE_APIKEY", "test-key"),
            patch.object(server, "FRESHSERVICE_DOMAIN", "example.freshservice.com"),
            patch.object(server.httpx, "AsyncClient", upstream_client),
            TestClient(app, base_url="http://localhost") as client,
        ):
            readers = mcp_request(client, "readers", "tools/list")["result"]["tools"]
            writers = mcp_request(client, "writers", "tools/list")["result"]["tools"]
            self.assertNotIn("update_ticket_status", {tool["name"] for tool in readers})
            tools = {tool["name"]: tool for tool in writers}
            self.assertEqual(set(tools) - server.READONLY_TOOLS, {"update_ticket_status"})
            self.assertEqual(set(tools["update_ticket_status"]["inputSchema"]["properties"]), {"ticket_id", "status"})

            def update(group, status, ticket_id=123):
                call = mcp_request(client, group, "tools/call", {
                    "name": "update_ticket_status", "arguments": {"ticket_id": ticket_id, "status": status},
                })
                self.assertNotIn("error", call, call)
                return call["result"]

            self.assertTrue(update("readers", "Pending Approval")["isError"])
            self.assertTrue(update("writers", "Resolved")["isError"])
            self.assertTrue(update("writers", "Open", ticket_id=0)["isError"])
            self.assertEqual(requests, [])

            result = update("writers", "Pending Approval")["structuredContent"]["result"]
            self.assertEqual(result, {
                "ticket_id": 123, "previous_status": 2, "status": 10,
                "status_name": "Pending Approval", "changed": True,
            })
            self.assertEqual(requests, [("GET", None), ("PUT", {"status": 10})])

            result = update("writers", "Pending Approval")["structuredContent"]["result"]
            self.assertFalse(result["changed"])
            self.assertEqual(requests[-1], ("GET", None))
            self.assertEqual(len(requests), 3)

            ignore_put = True
            result = update("writers", "Open")["structuredContent"]["result"]
            self.assertIn("expected 2", result["error"])
            self.assertEqual(requests[-1], ("PUT", {"status": 2}))


if __name__ == "__main__":
    unittest.main()
