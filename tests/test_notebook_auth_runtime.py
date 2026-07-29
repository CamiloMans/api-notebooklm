"""Domain-aware NotebookLM authentication runtime tests."""

from __future__ import annotations

import asyncio
import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import notebook_auth_runtime


class NotebookAuthRuntimeTests(unittest.TestCase):
    def test_v1_payload_reconstructs_google_com_storage_state(self):
        payload = {
            "version": 1,
            "cookies": {
                "SID": "legacy-sid",
                "__Secure-1PSIDTS": "legacy-psidts",
            },
        }

        storage_state = notebook_auth_runtime.storage_state_from_auth_payload(payload)

        self.assertEqual(storage_state["origins"], [])
        self.assertEqual(
            {cookie["domain"] for cookie in storage_state["cookies"]},
            {".google.com"},
        )
        self.assertEqual(
            {cookie["name"] for cookie in storage_state["cookies"]},
            {"SID", "__Secure-1PSIDTS"},
        )

    def test_v2_payload_preserves_duplicate_names_across_domains(self):
        payload = {
            "version": 2,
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
                ],
                "origins": [],
            },
        }

        storage_state = notebook_auth_runtime.storage_state_from_auth_payload(payload)
        storage_state["cookies"][0]["value"] = "changed"

        self.assertEqual(
            [cookie["domain"] for cookie in storage_state["cookies"]],
            [".google.cl", ".google.com"],
        )
        self.assertEqual(
            payload["storage_state"]["cookies"][0]["value"],
            "regional-sid",
        )

    def test_account_email_is_added_and_temporary_file_is_removed(self):
        captured: dict[str, object] = {}

        async def load_from_storage(path: Path):
            captured["path"] = Path(path)
            captured["payload"] = json.loads(Path(path).read_text(encoding="utf-8"))
            return SimpleNamespace(storage_path=Path(path))

        storage_state = {
            "cookies": [
                {
                    "name": "SID",
                    "value": "sid",
                    "domain": ".google.com",
                    "path": "/",
                }
            ],
            "origins": [],
        }

        with patch.object(
            notebook_auth_runtime.AuthTokens,
            "from_storage",
            AsyncMock(side_effect=load_from_storage),
        ):
            auth = asyncio.run(
                notebook_auth_runtime.auth_tokens_from_storage_state(
                    storage_state,
                    account_email=" user@myma.cl ",
                )
            )

        self.assertIsNone(auth.storage_path)
        self.assertEqual(
            captured["payload"]["notebooklm"]["account"]["email"],
            "user@myma.cl",
        )
        self.assertFalse(captured["path"].exists())


if __name__ == "__main__":
    unittest.main()
