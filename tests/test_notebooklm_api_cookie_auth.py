"""Cookie validation and header-auth tests for notebooklm_api."""

from __future__ import annotations

import asyncio
import base64
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import notebooklm_api


def _encode_auth_header(payload: dict) -> str:
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


class _FakeNotebookAPI:
    def __init__(self, notebooks: list[object] | None = None):
        self.list = AsyncMock(return_value=notebooks or [])


class _FakeClient:
    def __init__(self, notebooks: list[object] | None = None):
        self.notebooks = _FakeNotebookAPI(notebooks=notebooks)

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return None


class NotebookLMApiCookieAuthTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(notebooklm_api.app)

    def test_validate_cookies_accepts_netscape_text(self):
        raw_cookies = "\n".join(
            [
                "#HttpOnly_.google.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsid-base",
                ".google.com\tTRUE\t/\tTRUE\t2147483647\t__Secure-1PSIDTS\tpsidts-base",
                ".google.com\tTRUE\t/\tTRUE\t2147483647\tHSID\thsid-base",
            ]
        )

        with patch.object(
            notebooklm_api,
            "auth_tokens_from_storage_state",
            AsyncMock(return_value=object()),
        ):
            response = self.client.post(
                "/auth/validate-cookies",
                json={"cookies_text": raw_cookies},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["format_detected"], "netscape_text")
        self.assertTrue(payload["token_fetch_ok"])
        self.assertEqual(payload["auth_payload"]["cookies"]["SID"], "sid-base")

    def test_validate_cookies_auto_detects_playwright_json(self):
        raw_cookies = json.dumps(
            {
                "cookies": [
                    {
                        "name": "SID",
                        "value": "sid-json",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                        "httpOnly": True,
                        "secure": True,
                        "sameSite": "Lax",
                    },
                    {
                        "name": "__Secure-1PSIDTS",
                        "value": "psidts-json",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                    },
                ],
                "origins": [],
            }
        )

        with patch.object(
            notebooklm_api,
            "auth_tokens_from_storage_state",
            AsyncMock(return_value=object()),
        ):
            response = self.client.post(
                "/auth/validate-cookies",
                json={"cookies_text": raw_cookies},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["format_detected"], "playwright_storage_json")
        self.assertEqual(payload["auth_payload"]["cookies"]["SID"], "sid-json")

    def test_validate_cookies_stores_credentials_when_myma_jwt_present(self):
        raw_cookies = json.dumps(
            {
                "cookies": [
                    {
                        "name": "SID",
                        "value": "sid-json",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                    },
                    {
                        "name": "__Secure-1PSIDTS",
                        "value": "psidts-json",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                    },
                ],
                "origins": [],
            }
        )

        with (
            patch.object(
                notebooklm_api,
                "auth_tokens_from_storage_state",
                AsyncMock(return_value=object()),
            ),
            patch.object(notebooklm_api, "_resolve_user_id_from_jwt", return_value="user-1"),
            patch.object(notebooklm_api, "get_supabase_client", return_value=object()),
            patch.object(notebooklm_api, "store_credentials") as store_credentials,
        ):
            response = self.client.post(
                "/auth/validate-cookies",
                json={"cookies_text": raw_cookies},
                headers={notebooklm_api.NOTEBOOK_USER_JWT_HEADER: "jwt-user"},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["credentials_stored"])
        store_credentials.assert_called_once()
        self.assertEqual(store_credentials.call_args.args[1], "user-1")
        self.assertEqual(store_credentials.call_args.args[2]["cookies"]["SID"], "sid-json")
        self.assertEqual(store_credentials.call_args.kwargs["status"], "valid")

    def test_validate_cookies_prefers_google_com_over_regional_duplicates(self):
        raw_cookies = json.dumps(
            {
                "cookies": [
                    {
                        "name": "SID",
                        "value": "regional-sid",
                        "domain": ".google.com.sg",
                        "path": "/",
                        "expires": -1,
                    },
                    {
                        "name": "__Secure-1PSIDTS",
                        "value": "psidts-base",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                    },
                    {
                        "name": "SID",
                        "value": "base-sid",
                        "domain": ".google.com",
                        "path": "/",
                        "expires": -1,
                    },
                ]
            }
        )

        with patch.object(
            notebooklm_api,
            "auth_tokens_from_storage_state",
            AsyncMock(return_value=object()),
        ):
            response = self.client.post(
                "/auth/validate-cookies",
                json={"cookies_text": raw_cookies},
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["auth_payload"]["cookies"]["SID"], "base-sid")

    def test_validate_cookies_returns_missing_sid(self):
        raw_cookies = "\n".join(
            [
                ".google.com\tTRUE\t/\tTRUE\t2147483647\tHSID\thsid-base",
            ]
        )

        response = self.client.post(
            "/auth/validate-cookies",
            json={"cookies_text": raw_cookies},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertIn("SID", payload["missing_required_cookies"])

    def test_validate_cookies_returns_missing_psidts(self):
        raw_cookies = "\n".join(
            [
                ".google.com\tTRUE\t/\tTRUE\t2147483647\tSID\tsid-base",
            ]
        )

        response = self.client.post(
            "/auth/validate-cookies",
            json={"cookies_text": raw_cookies},
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertIn("__Secure-1PSIDTS", payload["missing_required_cookies"])

    def test_list_notebooks_uses_header_auth_when_present(self):
        fake_client = _FakeClient(notebooks=[SimpleNamespace(id="nb-1", title="Notebook 1")])
        header_payload = {
            "version": 1,
            "cookies": {
                "SID": "sid-base",
                "__Secure-1PSIDTS": "psidts-base",
            },
            "cookie_names": ["SID", "__Secure-1PSIDTS"],
            "cookie_domains": [".google.com"],
        }

        with patch.object(
            notebooklm_api,
            "_create_client_from_notebook_auth",
            AsyncMock(return_value=fake_client),
        ) as create_client:
            response = self.client.get(
                "/notebooks",
                headers={notebooklm_api.NOTEBOOK_AUTH_HEADER: _encode_auth_header(header_payload)},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        create_client.assert_awaited_once()

    def test_list_notebooks_accepts_v2_header_auth_with_domain_aware_cookies(self):
        fake_client = _FakeClient(notebooks=[SimpleNamespace(id="nb-2", title="Notebook 2")])
        header_payload = {
            "version": 2,
            "cookies": {
                "SID": "base-sid",
                "__Secure-1PSIDTS": "base-psidts",
            },
            "cookie_names": ["SID", "__Secure-1PSIDTS"],
            "cookie_domains": [".google.com", ".google.cl"],
            "account_email": "user@myma.cl",
            "storage_state": {
                "cookies": [
                    {
                        "name": "SID",
                        "value": "regional-sid",
                        "domain": ".google.cl",
                        "path": "/",
                    },
                    {
                        "name": "SID",
                        "value": "base-sid",
                        "domain": ".google.com",
                        "path": "/",
                    },
                    {
                        "name": "__Secure-1PSIDTS",
                        "value": "base-psidts",
                        "domain": ".google.com",
                        "path": "/",
                    },
                ],
                "origins": [],
            },
        }

        with patch.object(
            notebooklm_api,
            "_create_client_from_notebook_auth",
            AsyncMock(return_value=fake_client),
        ) as create_client:
            response = self.client.get(
                "/notebooks",
                headers={
                    notebooklm_api.NOTEBOOK_AUTH_HEADER: _encode_auth_header(
                        header_payload
                    )
                },
            )

        self.assertEqual(response.status_code, 200)
        notebook_auth = create_client.await_args.args[0]
        self.assertEqual(notebook_auth["version"], 2)
        self.assertEqual(notebook_auth["account_email"], "user@myma.cl")
        sid_domains = [
            cookie["domain"]
            for cookie in notebook_auth["storage_state"]["cookies"]
            if cookie["name"] == "SID"
        ]
        self.assertEqual(sid_domains, [".google.cl", ".google.com"])

    def test_header_auth_rejects_unknown_version(self):
        response = self.client.get(
            "/notebooks",
            headers={
                notebooklm_api.NOTEBOOK_AUTH_HEADER: _encode_auth_header(
                    {
                        "version": 3,
                        "cookies": {
                            "SID": "sid",
                            "__Secure-1PSIDTS": "psidts",
                        },
                    }
                )
            },
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn("version=1 o version=2", response.json()["detail"])

    def test_list_notebooks_uses_stored_auth_from_myma_jwt(self):
        fake_client = _FakeClient(notebooks=[SimpleNamespace(id="nb-1", title="Notebook 1")])
        stored_payload = {
            "version": 2,
            "cookies": {
                "SID": "stored-sid",
                "__Secure-1PSIDTS": "stored-psidts",
            },
            "cookie_names": ["SID", "__Secure-1PSIDTS"],
            "cookie_domains": [".google.com"],
            "account_email": "stored-user@myma.cl",
            "storage_state": {
                "cookies": [
                    {
                        "name": "SID",
                        "value": "stored-sid",
                        "domain": ".google.com",
                        "path": "/",
                    },
                    {
                        "name": "__Secure-1PSIDTS",
                        "value": "stored-psidts",
                        "domain": ".google.com",
                        "path": "/",
                    },
                ],
                "origins": [],
            },
        }

        with (
            patch.object(notebooklm_api, "_resolve_user_id_from_jwt", return_value="user-1"),
            patch.object(notebooklm_api, "get_supabase_client", return_value=object()),
            patch.object(
                notebooklm_api,
                "load_credentials",
                return_value={"status": "valid", "payload_enc": "v1.encrypted"},
            ),
            patch.object(notebooklm_api, "decrypt_payload", return_value=stored_payload),
            patch.object(
                notebooklm_api,
                "_create_client_from_notebook_auth",
                AsyncMock(return_value=fake_client),
            ) as create_client,
        ):
            response = self.client.get(
                "/notebooks",
                headers={notebooklm_api.NOTEBOOK_USER_JWT_HEADER: "jwt-user"},
            )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        notebook_auth = create_client.await_args.args[0]
        self.assertEqual(notebook_auth["_credentials_source"], "stored")
        self.assertEqual(notebook_auth["_credentials_user_id"], "user-1")
        self.assertEqual(notebook_auth["version"], 2)
        self.assertEqual(notebook_auth["cookies"]["SID"], "stored-sid")
        self.assertEqual(notebook_auth["account_email"], "stored-user@myma.cl")

    def test_create_client_loads_auth_tokens_from_normalized_payload(self):
        auth_payload = {
            "version": 1,
            "cookies": {
                "SID": "legacy-sid",
                "__Secure-1PSIDTS": "legacy-psidts",
            },
            "cookie_names": ["SID", "__Secure-1PSIDTS"],
            "cookie_domains": [".google.com"],
        }
        auth_tokens = SimpleNamespace(storage_path=None)
        expected_client = object()

        with (
            patch.object(
                notebooklm_api,
                "auth_tokens_from_payload",
                AsyncMock(return_value=auth_tokens),
            ) as load_auth,
            patch.object(
                notebooklm_api,
                "NotebookLMClient",
                return_value=expected_client,
            ) as client_class,
        ):
            result = asyncio.run(
                notebooklm_api._create_client_from_notebook_auth(auth_payload)
            )

        self.assertIs(result, expected_client)
        load_auth.assert_awaited_once_with(auth_payload)
        client_class.assert_called_once_with(auth_tokens, timeout=30.0)


if __name__ == "__main__":
    unittest.main()
