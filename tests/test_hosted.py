import asyncio
import unittest
from datetime import datetime, timedelta
from unittest.mock import PropertyMock, patch
from urllib.parse import parse_qs, urlsplit

import gradio as gr
from fastapi import Request
from fastapi.testclient import TestClient
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow

from app import build_app
from sma.agent import WorkflowContext, create_workflow
from sma.config import Settings
from sma.domain import Draft, KST
from sma.hosted import APP_PATH, CALLBACK_PATH, OAUTH_PATH, HostedAuth, HostedConfig
from sma.providers import GoogleCalendar, SCOPES

ORIGIN = "https://sma.example.test"
NOW = datetime(2026, 12, 6, 10, tzinfo=KST)


def token(account):
    return Credentials(token=f"access-{account}", refresh_token=f"refresh-{account}", scopes=SCOPES)


class HostedTests(unittest.TestCase):
    def setUp(self):
        self.auth = HostedAuth(HostedConfig(ORIGIN, "server-client", "server-secret"))

    def start_login(self, client):
        response = client.get(f"{OAUTH_PATH}/login", follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        url = urlsplit(response.headers["location"])
        self.assertEqual(url.hostname, "accounts.google.com")
        query = parse_qs(url.query)
        self.assertEqual(query["redirect_uri"], [ORIGIN + CALLBACK_PATH])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn("server-secret", response.headers["location"])
        return query["state"][0]

    def finish_login(self, client, account):
        state = self.start_login(client)
        with patch.object(Flow, "fetch_token") as exchange, patch.object(Flow, "credentials", new_callable=PropertyMock) as creds:
            creds.return_value = token(account)
            response = client.get(CALLBACK_PATH, params={"state": state, "code": "google-code"}, follow_redirects=False)
            exchange.assert_called_once_with(code="google-code", timeout=12)
        self.assertEqual(response.headers["location"], APP_PATH)
        return response

    def test_oauth_state_is_browser_bound_and_single_use(self):
        app = self.auth.web_app()
        with TestClient(app, base_url=ORIGIN) as alice, TestClient(app, base_url=ORIGIN) as other:
            state = self.start_login(alice)
            with patch.object(Flow, "fetch_token") as exchange:
                response = other.get(CALLBACK_PATH, params={"state": state, "code": "wrong-browser"}, follow_redirects=False)
                exchange.assert_not_called()
                self.assertEqual(response.headers["location"], "/?error=true")
            with patch.object(Flow, "fetch_token") as exchange, patch.object(Flow, "credentials", new_callable=PropertyMock) as creds:
                creds.return_value = token("alice")
                response = alice.get(CALLBACK_PATH, params={"state": state, "code": "google-code"}, follow_redirects=False)
                self.assertEqual(response.headers["location"], APP_PATH)
                other.cookies.set(self.auth.login_cookie, state)
                response = other.get(CALLBACK_PATH, params={"state": state, "code": "replay"}, follow_redirects=False)
                exchange.assert_called_once()
                self.assertEqual(response.headers["location"], "/?error=true")

    def test_session_and_google_credentials_stay_server_side_and_logout_is_same_origin(self):
        with TestClient(self.auth.web_app(), base_url=ORIGIN) as client:
            response = self.finish_login(client, "alice")
            cookies = response.headers.get_list("set-cookie")
            session = next(value for value in cookies if value.startswith(self.auth.session_cookie + "="))
            self.assertIn("HttpOnly", session)
            self.assertIn("Secure", session)
            self.assertNotIn("access-alice", str(response.headers))
            self.assertNotIn("refresh-alice", str(response.headers))
            self.assertEqual(response.headers["cache-control"], "no-store")
            self.assertEqual(client.post(f"{OAUTH_PATH}/logout", headers={"origin": "https://other.example"}).status_code, 403)
            self.assertEqual(client.get("/", follow_redirects=False).headers["location"], APP_PATH)
            self.assertEqual(client.post(f"{OAUTH_PATH}/logout", headers={"origin": ORIGIN}, follow_redirects=False).status_code, 303)
            self.assertIn("Google로 로그인", client.get("/").text)

    def test_mounted_app_requires_login_and_rejects_another_accounts_draft(self):
        settings = Settings(maps_key="server-maps-key", calendar_id="local-test-calendar")

        async def make_blocks():
            return build_app(settings, self.auth)

        demo = asyncio.run(make_blocks())
        app = gr.mount_gradio_app(self.auth.web_app(), demo.queue(), path=APP_PATH.rstrip("/"),
                                  auth_dependency=self.auth.identity, root_path=APP_PATH.rstrip("/"))
        send = next(fn.fn for fn in demo.fns.values() if fn.api_name == "message")
        confirm = next(fn.fn for fn in demo.fns.values() if fn.api_name == "confirm")
        other = TestClient(app, base_url=ORIGIN)
        self.addCleanup(other.close)
        with TestClient(app, base_url=ORIGIN) as alice:
            self.assertEqual(alice.get(APP_PATH).status_code, 401)
            self.finish_login(alice, "alice")
            page = alice.get(APP_PATH)
            self.assertEqual(page.status_code, 200)
            self.assertNotIn("Google Routes API 키", page.text)
            self.assertNotIn("server-maps-key", page.text)
            self.assertNotIn(alice.cookies.get(self.auth.session_cookie), page.text)
            self.finish_login(other, "other")

            def request(client):
                return gr.Request(Request({"type": "http", "headers": [
                    (b"cookie", f"{self.auth.session_cookie}={client.cookies.get(self.auth.session_cookie)}".encode())
                ]}))

            with patch.object(GoogleCalendar, "busy", return_value=[]) as busy, patch.object(GoogleCalendar, "save", return_value=[]) as save:
                result = send("내일 오전 7시에 일어날 거니까 알람 맞춰줘", [], {}, request(alice))
                state = result[2]
                self.assertTrue(state["calendar_checked"])
                self.assertNotIn("access-alice", repr(state))
                self.assertNotIn("refresh-alice", repr(state))
                busy.assert_called_once()
                save.assert_not_called()
                with self.assertRaises(gr.Error):
                    confirm(result[1], state, request(other))
                save.assert_not_called()
                result = confirm(result[1], state, request(alice))
                self.assertTrue(result[2]["saved"])
                save.assert_called_once()

                api = APP_PATH + "gradio_api/call/message"
                anonymous = TestClient(app, base_url=ORIGIN)
                self.addCleanup(anonymous.close)
                self.assertEqual(anonymous.post(api, json={"data": ["기상 알림", []]}).status_code, 401)
                queued = alice.post(api, json={"data": ["내일 오전 7시에 일어날 거니까 알람 맞춰줘", []]})
                self.assertEqual(queued.status_code, 200, queued.text)
                response = alice.get(f"{api}/{queued.json()['event_id']}")
                self.assertIn("event: complete", response.text)
                self.assertNotIn("access-alice", response.text)

    def test_graph_uses_current_users_provider_for_reads_and_writes(self):
        settings = Settings(calendar_id="configured-local-calendar")
        alice = GoogleCalendar(settings, user_credentials=token("alice"))
        other = GoogleCalendar(settings, user_credentials=token("other"))
        graph = create_workflow(settings, clock=lambda: NOW)
        draft = Draft(title="기상 알림", travel="NONE", alarm_only=True,
                      task_reminder_date=(NOW + timedelta(days=1)).date(), task_reminder_time=NOW.time())
        self.assertIn("/primary/events", alice.url)
        with patch.object(alice, "busy", return_value=[]) as read_alice, patch.object(other, "busy", return_value=[]) as read_other, \
                patch.object(alice, "save", return_value=[]) as write_alice, patch.object(other, "save", return_value=[]) as write_other:
            alice_state = graph.invoke({"action": "message", "text": "다시 조회", "draft": draft, "retry_lookup": True},
                                       context=WorkflowContext(alice))
            other_state = graph.invoke({"action": "message", "text": "다시 조회", "draft": draft, "retry_lookup": True},
                                       context=WorkflowContext(other))
            read_alice.assert_called_once()
            read_other.assert_called_once()
            graph.invoke({**other_state, "action": "confirm"}, context=WorkflowContext(other))
            write_alice.assert_not_called()
            write_other.assert_called_once_with(other_state["plan"])
            graph.invoke({**alice_state, "action": "confirm"}, context=WorkflowContext(alice))
            write_alice.assert_called_once_with(alice_state["plan"])
