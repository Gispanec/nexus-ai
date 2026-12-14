"""Offline OAuth provider, synthetic identities and a disposable POSIX credential store."""
from base64 import urlsafe_b64encode
from concurrent.futures import ProcessPoolExecutor
import hashlib
import json
from multiprocessing import get_context
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from unittest import TestCase, skipUnless
from unittest.mock import patch
from urllib.parse import parse_qsl, urlsplit
from uuid import UUID

from cryptography.hazmat.primitives.asymmetric import rsa
import httpx
import jwt

from nexus import siwc


def _token(access="fake-access", refresh="fake-refresh", **extra):
    return {"access_token": access, "refresh_token": refresh, "token_type": "Bearer",
            "expires_in": 3600, "scope": siwc.SCOPES, **extra}


def _renew(db):
    def refresh(url, form):
        assert url == siwc.TOKEN
        assert form == {"grant_type": "refresh_token", "resource": siwc.RESOURCE,
                        "client_id": "oaiapp_first", "refresh_token": "fake-refresh"}
        time.sleep(0.15)
        return 200, _token("new-access", "new-refresh")

    with patch("nexus.siwc._http", side_effect=refresh) as endpoint:
        return siwc.SIWC(db).access_token(rejected_token="fake-access"), endpoint.call_count


@skipUnless(os.name == "posix", "OAuth storage runs in Docker / POSIX")
class SIWCTest(TestCase):
    @classmethod
    def setUpClass(cls):
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(cls.key.public_key())),
                   "kid": "current", "alg": "RS256", "use": "sig"}

    def setUp(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.db = directory / "tasks.sqlite"
        self.vault = directory / "secrets" / "siwc.enc"
        self.enterContext(patch.dict(os.environ, {"NEXUS_PORT": "8555", "NEXUS_BIND": "127.0.0.1",
            "NEXUS_OWNER_TOKEN": "fake-owner-" * 5, "NEXUS_SIWC_DIR": ""}))
        self.auth = siwc.SIWC(self.db)
        self.calls = []
        self.revoke = siwc.ISSUER + "/test-revocation"
        self.revocations = [200]
        self.token_status = 200
        self.keys = [self.jwk]
        self.reply = {}
        client = httpx.Client

        def offline(**kwargs):
            self.assertFalse(kwargs["follow_redirects"])
            self.assertFalse(kwargs["trust_env"])
            return client(transport=httpx.MockTransport(self.provider), **kwargs)

        http = self.enterContext(patch("nexus.siwc.httpx"))
        http.Client.side_effect = offline
        http.HTTPError = httpx.HTTPError

    def provider(self, request):
        self.calls.append((str(request.url), dict(parse_qsl(request.content.decode()))))
        if str(request.url) == siwc.JWKS:
            return httpx.Response(200, json={"keys": self.keys})
        if str(request.url) == siwc.DISCOVERY:
            return httpx.Response(200, json={"issuer": siwc.ISSUER, "revocation_endpoint": self.revoke})
        self.assertEqual(request.method, "POST")
        self.assertIn("application/x-www-form-urlencoded", request.headers["Content-Type"])
        if str(request.url) == self.revoke:
            return httpx.Response(self.revocations.pop(0))
        self.assertEqual(str(request.url), siwc.TOKEN)
        return httpx.Response(self.token_status, json=self.reply)

    def begin(self, aid=None):
        url = self.auth.begin(aid)["url"]
        self.assertEqual(url.partition("?")[0], siwc.AUTHORIZE)
        query = dict(parse_qsl(urlsplit(url).query))
        self.assertEqual(query["redirect_uri"], "http://127.0.0.1:8555/auth/callback")
        self.assertEqual(query["resource"], siwc.RESOURCE)
        self.assertNotIn("id_token_hint", query)
        return query

    def authorize(self, query, cid="oaiapp_first", claims=None, **grant):
        now = int(time.time())
        identity = {"sub": "owner", "email": "owner@example.invalid", "iat": now, "exp": now + 300,
                    "nonce": query["nonce"], "aud": cid, "iss": siwc.ISSUER, **(claims or {})}
        token = jwt.encode(identity, self.key, algorithm="RS256", headers={"kid": "current"})
        self.reply = _token(id_token=token, **grant)
        params = {"state": query["state"], "code": "fake-code", "scope": siwc.SCOPES}
        if query["client_id"] == siwc.REGISTRATION:
            params["client_id"] = cid
        return params

    def complete(self, query, *args, **kwargs):
        return self.auth.callback(self.authorize(query, *args, **kwargs), query["redirect_uri"])

    def test_owner_browser_callback_and_sqlite_snapshot(self):
        from fastapi.testclient import TestClient
        from nexus.api import create_app
        self.enterContext(patch.dict(os.environ, NEXUS_WORKER_TOKEN="fake-worker-" * 5,
                                     NEXUS_BACKUP_DIR=""))
        owner = {"Authorization": "Bearer " + os.environ["NEXUS_OWNER_TOKEN"]}
        worker = {"Authorization": "Bearer " + os.environ["NEXUS_WORKER_TOKEN"]}
        app = create_app(self.db, scheduler=False)
        client = self.enterContext(TestClient(app, base_url="http://127.0.0.1:8555",
                                              follow_redirects=False))
        base = "/api/connections/chatgpt"
        self.assertEqual(client.post(base + "/start", headers=worker, json={}).status_code, 401)
        self.assertEqual(client.get(base).status_code, 401)

        def launch():
            result = client.post(base + "/start", headers=owner, json={})
            self.assertEqual(result.status_code, 200)
            self.assertIn("httponly", result.headers["set-cookie"].lower())
            self.assertEqual(result.headers["cache-control"], "no-store")
            q = dict(parse_qsl(urlsplit(result.json()["authorize_url"]).query))
            return self.authorize(q)

        attempt = launch()
        client.cookies.clear()
        client.get("/auth/callback", params=attempt)
        self.assertFalse(self.calls)
        attempt = launch()
        client.get("/auth/callback", params=[*attempt.items(), ("code", "duplicate")])
        self.assertFalse(self.calls)
        attempt = launch()
        result = client.get("/auth/callback", params=attempt)
        self.assertEqual(result.status_code, 303)
        self.assertNotIn("fake-code", result.headers["location"])
        self.assertEqual(result.headers["referrer-policy"], "no-referrer")
        self.assertEqual(result.headers["cache-control"], "no-store")
        status = client.get(base, headers=owner).json()
        self.assertTrue(status["plan_enabled"])
        self.assertFalse(status["armed"])
        self.assertTrue(status["generation"])
        backup = client.post("/api/backups", headers=owner)
        self.assertEqual(backup.status_code, 201)
        snap = (self.db.parent / "backups" / backup.json()["name"]).read_bytes()
        for value in ("fake-access", "fake-refresh", "fake-code", "oaiapp_first", self.reply["id_token"]):
            self.assertNotIn(value.encode(), snap)
            self.assertNotIn(value, json.dumps(status))

    def test_public_pkce_private_encrypted_storage_and_restart(self):
        q = self.begin()
        self.assertEqual(q["client_id"], siwc.REGISTRATION)
        self.assertEqual(q["agent_name_hint"], "nexus_ai")
        self.assertEqual(UUID(q["ext_agent_host_id"]).version, 4)
        self.assertEqual(q["code_challenge_method"], "S256")
        self.assertNotEqual(q["state"], q["nonce"])
        self.assertNotIn(q["nonce"].encode(), self.vault.read_bytes())
        status = self.complete(q)
        self.assertTrue(status["plan_enabled"])
        url, form = self.calls[0]
        self.assertEqual(url, siwc.TOKEN)
        verifier = form.pop("code_verifier")
        digest = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(q["code_challenge"], digest)
        self.assertEqual(form, {"resource": siwc.RESOURCE, "code": "fake-code",
                                "grant_type": "authorization_code", "client_id": "oaiapp_first",
                                "redirect_uri": q["redirect_uri"]})
        self.assertFalse(self.db.exists())
        self.assertEqual(self.vault.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.vault.parent.stat().st_mode & 0o777, 0o700)
        restored = siwc.SIWC(self.db)
        self.assertEqual(restored.status(), status)
        credential = restored.credentials(status["active_id"], generation=status["generation"])
        self.assertEqual(credential.access_token, "fake-access")
        self.assertEqual(credential.ext_agent_host_id, q["ext_agent_host_id"])
        for secret in ["fake-code", "fake-access", "fake-refresh", self.reply["id_token"], "oaiapp_first"]:
            self.assertNotIn(secret, repr(credential) + json.dumps(status))
            self.assertNotIn(secret.encode(), self.vault.read_bytes())
        with patch.dict(os.environ, NEXUS_OWNER_TOKEN="different" * 6):
            self.assertRaises(siwc.SIWCError, restored.begin)
        self.assertEqual(restored.status(), status)
        self.vault.chmod(0o644)
        self.assertRaises(siwc.SIWCError, restored.status)

    def test_state_expiry_error_replay_and_redirect_binding(self):
        q = self.begin()
        params = {"state": q["state"], "code": "fake", "client_id": "oaiapp_first"}
        self.assertRaises(siwc.SIWCError, self.auth.callback, params, "http://localhost:8555/auth/callback")
        self.assertRaises(siwc.SIWCError, self.auth.callback, dict(params, state="other"), q["redirect_uri"])
        with patch.dict(os.environ, NEXUS_PORT="8556"):
            self.assertRaises(siwc.SIWCError, self.auth.callback, params, q["redirect_uri"])
        denied = dict(params, error="access_denied", error_description="never show this")
        with self.assertRaises(siwc.SIWCError) as error:
            self.auth.callback(denied, q["redirect_uri"])
        self.assertNotIn("never show this", str(error.exception))
        self.assertRaises(siwc.SIWCError, self.auth.callback, params, q["redirect_uri"])
        q = self.begin()
        with patch("nexus.siwc.time.time", return_value=time.time() + 601):
            self.assertRaises(siwc.SIWCError, self.complete, q)
        for client in (None, siwc.REGISTRATION):
            q = self.begin()
            bad = dict(params, state=q["state"], client_id=client)
            self.assertRaises(siwc.SIWCError, self.auth.callback, bad, q["redirect_uri"])
        with patch.dict(os.environ, NEXUS_BIND="0.0.0.0"):
            self.assertRaises(siwc.SIWCError, self.auth.begin)
        self.assertFalse(self.calls)

    def test_failed_exchange_keeps_registration_only(self):
        q = self.begin()
        self.token_status = 400
        self.assertRaises(siwc.SIWCError, self.complete, q)
        status = self.auth.status()
        self.assertFalse(status["connected"])
        self.assertIsNone(status["active_id"])
        retry = self.begin(status["accounts"][0]["id"])
        self.assertEqual(retry["client_id"], "oaiapp_first")
        self.assertNotIn("agent_name_hint", retry)
        self.assertEqual(q["ext_agent_host_id"], retry["ext_agent_host_id"])
        self.assertNotEqual(q["state"], retry["state"])
        self.assertNotEqual(q["nonce"], retry["nonce"])
        self.token_status = 200
        self.assertTrue(self.complete(retry)["connected"])

    def test_reauthorization_requires_same_verified_identity_and_issued_client(self):
        saved = self.complete(self.begin())
        aid = saved["active_id"]
        for claims in ({"iss": "wrong"}, {"aud": "wrong"}, {"nonce": "wrong"}, {"sub": ""},
                       {"exp": 10}, {"sub": "other"}, {"azp": "other"},
                       {"aud": ["oaiapp_first", "other"]}):
            with self.subTest(claims=claims):
                self.assertRaises(siwc.SIWCError, self.complete, self.begin(aid), claims=claims)
                self.assertEqual(self.auth.status(), saved)
        self.keys = [{**self.jwk, "kid": "wrong"}]
        self.assertRaises(siwc.SIWCError, self.complete, self.begin(aid))
        wrong_key = rsa.generate_private_key(public_exponent=65537, key_size=2048).public_key()
        self.keys = [{**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(wrong_key)), "kid": "current"}]
        self.assertRaises(siwc.SIWCError, self.complete, self.begin(aid))
        q = self.begin(aid)
        before = len(self.calls)
        self.assertRaises(siwc.SIWCError, self.auth.callback,
                          {"state": q["state"], "code": "x", "client_id": "other"}, q["redirect_uri"])
        self.assertEqual(len(self.calls), before)
        self.assertEqual(self.auth.status(), saved)

    def test_identity_only_scope_no_inference_or_automatic_fallback(self):
        status = self.complete(self.begin(), scope="openid email profile", refresh=None)
        self.assertTrue(status["connected"])
        self.assertFalse(status["plan_enabled"])
        self.assertRaises(siwc.SIWCError, self.auth.credentials)
        q = self.begin(status["active_id"])
        self.assertEqual(q["prompt"], "consent")
        self.assertTrue(self.complete(q)["plan_enabled"])

    def test_switch_pins_generation_and_invalidation(self):
        first = self.complete(self.begin())
        aid = first["active_id"]
        second = self.complete(self.begin(), "oaiapp_second", access="other-access")
        self.assertEqual(len({a["label"] for a in second["accounts"]}), 2)
        self.assertRaises(siwc.SIWCError, self.auth.credentials, aid)
        back = self.auth.select(aid)
        self.assertRaises(siwc.SIWCError, self.auth.credentials, aid, generation=first["generation"])
        self.assertEqual(self.auth.access_token(aid, generation=back["generation"]), "fake-access")
        self.assertFalse(self.auth.invalidate(aid, first["generation"]))
        self.assertTrue(self.auth.invalidate(aid, back["generation"]))
        self.assertRaises(siwc.SIWCError, self.auth.credentials)
        self.assertTrue(self.auth.select(second["active_id"])["connected"])

    def test_two_processes_serialize_refresh_and_save_latest_pair(self):
        saved = self.complete(self.begin())
        with ProcessPoolExecutor(max_workers=2, mp_context=get_context("spawn")) as workers:
            results = list(workers.map(_renew, [self.db, self.db]))
        self.assertEqual(sorted(results), [("new-access", 0), ("new-access", 1)])
        self.assertEqual(self.auth.status(), saved)
        self.reply = _token("latest", "latest-refresh", scope="openid")
        self.assertRaises(siwc.SIWCError, self.auth.credentials, rejected_token="new-access")
        self.assertEqual(self.calls[-1][1]["refresh_token"], "new-refresh")
        self.assertFalse(self.auth.status()["plan_enabled"])

    def test_early_refresh_transient_failure_and_terminal_revocation(self):
        self.complete(self.begin(), expires_in=30, earliest_refresh_at=int(time.time()) + 15)
        self.assertEqual(self.auth.access_token(), "fake-access")
        self.assertEqual(len(self.calls), 2)
        self.token_status = 503
        self.reply = {"error": "invalid_grant", "error_description": "do not show"}
        with patch("nexus.siwc.time.time", return_value=time.time() + 20):
            self.assertRaises(siwc.SIWCError, self.auth.credentials)
            self.assertTrue(self.auth.status()["connected"])
            self.token_status = 400
            self.reply = {"error": {"code": "refresh_token_reused"}}
            self.assertRaises(siwc.SIWCError, self.auth.credentials)
            self.assertFalse(self.auth.status()["connected"])

    def test_disconnect_retries_and_preserves_registration_not_tokens(self):
        saved = self.complete(self.begin())
        self.revocations = [503, 200]
        with patch("nexus.siwc.time.sleep") as delay:
            result = self.auth.disconnect()
        delay.assert_called_once()
        self.assertTrue(result["revoked"])
        self.assertFalse(result["connected"])
        self.assertEqual(self.calls[-1], (self.revoke, {"token_type_hint": "refresh_token",
            "token": "fake-refresh", "client_id": "oaiapp_first"}))
        self.assertRaises(siwc.SIWCError, self.auth.select, saved["active_id"])
        self.complete(self.begin(saved["active_id"]))
        self.revoke = "https://not-openai.invalid/revoke"
        self.assertFalse(self.auth.disconnect()["revoked"])
        self.assertEqual(self.calls[-1][0], siwc.DISCOVERY)
        self.assertRaises(siwc.SIWCError, self.auth.credentials)
