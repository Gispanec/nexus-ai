"""Sign in with ChatGPT: local public client; only the owner-side API opens this vault.

Use synchronous methods in a thread, not on the ASGI event loop. Public status and
errors never include an OAuth credential. Credentials are for server-side use only.
"""
from base64 import urlsafe_b64encode
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import stat
from tempfile import NamedTemporaryFile
import time
from urllib.parse import urlencode, urlsplit
from uuid import uuid4

from cryptography.fernet import Fernet, InvalidToken
import httpx
import jwt


ISSUER = "https://auth.openai.com"
AUTHORIZE = ISSUER + "/api/accounts/authorize"
TOKEN = ISSUER + "/api/accounts/oauth/token"
DISCOVERY = ISSUER + "/.well-known/openid-configuration"
JWKS = ISSUER + "/.well-known/jwks.json"
RESOURCE = "https://api.openai.com/v1"
REGISTRATION = "dynamic_agent_client"
AGENT_NAME = "nexus_ai"
PLAN = {"resource.invoke", "chatgpt.tokens.use.direct"}
SCOPES = "openid profile email offline_access resource.invoke chatgpt.tokens.use.direct"
TERMINAL = {"invalid_grant", "invalid_refresh_token", "token_expired",
            "refresh_token_expired", "refresh_token_invalidated", "refresh_token_reused"}


class SIWCError(Exception):
    """Safe for display. Never pass through upstream error descriptions."""

    def __init__(self, detail, status_code=400):
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


@dataclass(frozen=True)
class Credentials:
    access_token: str = field(repr=False)
    scope: str
    ext_agent_host_id: str = field(repr=False)
    account_id: str
    generation: str


def _string(value):
    return isinstance(value, str) and 0 < len(value) <= 65536 and bool(value.strip())


def _valid_file(fd):
    info = os.fstat(fd)
    if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
            or info.st_nlink != 1 or info.st_mode & 0o077):
        raise SIWCError("Unsafe ChatGPT credential file permissions", 503)


class _Vault:
    """flock on a stable inode, including across refresh + fsync + rename."""

    def __init__(self, directory):
        self.path = directory / "siwc.enc"

    @contextmanager
    def locked(self):
        if os.name != "posix":
            raise SIWCError("ChatGPT storage requires Linux, WSL or Docker", 503)
        import fcntl

        owner = os.getenv("NEXUS_OWNER_TOKEN", "")
        if len(owner) < 32 or owner == os.getenv("NEXUS_WORKER_TOKEN"):
            raise SIWCError("Configure a strong separate owner token", 503)
        # A random 256-bit server secret, never a password. Separate MAC domain.
        key = hmac.digest(owner.encode(), b"nexus:siwc:v1", "sha256")
        cipher = Fernet(urlsafe_b64encode(key))
        directory = self.path.parent
        try:
            directory.mkdir(mode=0o700, parents=True, exist_ok=True)
            info = directory.lstat()
            if (not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid()
                    or info.st_mode & 0o077):
                raise SIWCError("ChatGPT storage must be a private 0700 directory", 503)
            flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
            with os.fdopen(os.open(directory / "siwc.lock", flags, 0o600), "rb+") as lock:
                _valid_file(lock.fileno())
                fcntl.flock(lock, fcntl.LOCK_EX)
                try:
                    fd = os.open(self.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
                except FileNotFoundError:
                    data = {"host": uuid4().urn, "accounts": {}, "active": None,
                            "generation": None, "pending": None}
                else:
                    with os.fdopen(fd, "rb") as source:
                        _valid_file(source.fileno())
                        data = json.loads(cipher.decrypt(source.read()))
                yield data, lambda: self._save(cipher, data)
        except InvalidToken:
            raise SIWCError("Cannot decrypt ChatGPT storage. Check original owner token.", 503) from None
        except OSError:
            raise SIWCError("Cannot access private ChatGPT storage", 503) from None

    def _save(self, cipher, data):
        sealed = cipher.encrypt(json.dumps(data).encode())
        directory = self.path.parent
        with NamedTemporaryFile(dir=directory, delete=False) as out:
            try:
                out.write(sealed)
                out.flush()
                os.fsync(out.fileno())
                os.replace(out.name, self.path)
            finally:
                Path(out.name).unlink(missing_ok=True)
        fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)


def _http(url, form=None):
    """Fixed OpenAI origins only, no redirects/proxies, bounded body, no error echo."""
    try:
        deadline = time.monotonic() + 15
        with httpx.Client(timeout=8, trust_env=False, follow_redirects=False) as client:
            method = "GET" if form is None else "POST"
            with client.stream(method, url, data=form, headers={"Accept-Encoding": "identity"}) as response:
                if response.headers.get("content-encoding", "identity").lower() != "identity":
                    raise SIWCError("Invalid OAuth response encoding", 502)
                raw = bytearray()
                for chunk in response.iter_bytes():
                    raw.extend(chunk)
                    if len(raw) > 1048576 or time.monotonic() > deadline:
                        raise SIWCError("Invalid OAuth response", 502)
                payload = json.loads(raw) if raw else {}
                if not isinstance(payload, dict):
                    raise SIWCError("Invalid OAuth response", 502)
                return response.status_code, payload
    except httpx.HTTPError:
        raise SIWCError("OpenAI sign-in temporarily unavailable", 503) from None
    except (ValueError, RecursionError):
        raise SIWCError("Invalid OAuth response", 502) from None


def _identity(token, client_id, nonce):
    if not _string(token):
        raise SIWCError("Missing ChatGPT identity")
    try:
        header = jwt.get_unverified_header(token)
        if header.get("alg") != "RS256" or not _string(header.get("kid")):
            raise ValueError
        status, jwks = _http(JWKS)
        if status != 200:
            raise SIWCError("Cannot retrieve OpenAI signing keys", 503)
        matches = [k for k in jwks["keys"] if k.get("kid") == header["kid"]]
        if len(matches) != 1:
            raise ValueError
        key = matches[0]
        if (key.get("kty") != "RSA" or key.get("use", "sig") != "sig"
                or key.get("alg", "RS256") != "RS256"):
            raise ValueError
        public = jwt.PyJWK.from_dict(key, algorithm="RS256").key
        if public.key_size < 2048:
            raise ValueError
        claims = jwt.decode(token, public, algorithms=["RS256"], issuer=ISSUER,
                            audience=client_id, leeway=5, options={
                                "require": ["iss", "aud", "sub", "exp", "iat", "nonce"]})
        multi = isinstance(claims["aud"], list) and len(claims["aud"]) > 1
        if (multi or "azp" in claims) and claims.get("azp") != client_id:
            raise ValueError
        if (not _string(claims["sub"]) or not _string(claims["nonce"])
                or not secrets.compare_digest(claims["nonce"].encode(), nonce.encode())
                or ("sid" in claims and not _string(claims["sid"]))):
            raise ValueError
        return claims
    except (jwt.PyJWTError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        raise SIWCError("ChatGPT identity validation failed") from None


def _earliest(value):
    if value is None:
        return 0
    if isinstance(value, str) and not value.isdigit():
        return datetime.fromisoformat(value).timestamp()
    return int(value)


def _grant(result, prior=None):
    """Never infer consent from requested or callback scopes."""
    try:
        seconds = result["expires_in"]
        access = result["access_token"]
        refresh = result.get("refresh_token")
        scope = result.get("scope", prior["scope"] if prior else "")
        if (type(seconds) is not int or seconds <= 0 or not _string(access)
                or access.startswith("sk-") or not re.fullmatch(r"[A-Za-z0-9._~+/-]{1,32768}={0,2}", access)
                or result["token_type"].lower() != "bearer" or not isinstance(scope, str)
                or (refresh is not None and not _string(refresh))
                or ((prior or "offline_access" in scope.split()) and not refresh)):
            raise ValueError
        now = time.time()
        return {"access_token": access, "refresh_token": refresh, "scope": scope,
                "saved_at": now, "expires_at": now + seconds,
                "earliest": _earliest(result.get("earliest_refresh_at")),
                # Refresh never substitutes a new, unverified identity.
                "id_token": prior["id_token"] if prior else result["id_token"]}
    except (ValueError, TypeError, AttributeError, KeyError, OverflowError):
        raise SIWCError("Incomplete ChatGPT token response. Sign in again.", 502) from None


def _error_code(body):
    error = body.get("error")
    code = error.get("code") if isinstance(error, dict) else error
    return code if isinstance(code, str) else ""


def _revoke(client_id, refresh):
    """Returns None for a session with no renewable token."""
    if not refresh:
        return None
    for delay in (0, 0.4, 1.0):
        if delay:
            time.sleep(delay)
        try:
            status, discovery = _http(DISCOVERY)
            if status >= 500:
                continue
            if status != 200 or discovery.get("issuer") != ISSUER:
                return False
            url = discovery.get("revocation_endpoint")
            if not _string(url):
                return False
            endpoint = urlsplit(url)
            if (endpoint.scheme != "https" or endpoint.netloc != "auth.openai.com"
                    or not endpoint.path or endpoint.query or endpoint.fragment):
                return False
            status, _ = _http(url, {"token": refresh, "token_type_hint": "refresh_token",
                                    "client_id": client_id})
            if status < 500:
                return status == 200
        except (SIWCError, ValueError):
            continue
    return False


def _connected(account):
    grant = account.get("grant")
    now = time.time()
    return bool(grant and not account.get("disconnecting") and (
        grant["expires_at"] > now or (grant["refresh_token"] and grant["saved_at"] + 30 * 86400 > now)))


def _plan(account):
    return _connected(account) and PLAN.issubset(account["grant"]["scope"].split())


def _find(data, account_id):
    if not isinstance(account_id, str) or account_id not in data["accounts"]:
        raise SIWCError("Select a saved ChatGPT connection", 409)
    return data["accounts"][account_id]


def _activate(data, account_id):
    data["active"] = account_id
    data["generation"] = uuid4().hex if account_id else None
    data["pending"] = None


class SIWC:
    def __init__(self, db_path):
        directory = os.getenv("NEXUS_SIWC_DIR") or Path(db_path).resolve().parent / "secrets"
        self._vault = _Vault(Path(directory))

    @property
    def redirect_uri(self):
        port = os.getenv("NEXUS_PORT") or "8080"
        if (not re.fullmatch("[0-9]{1,5}", port) or not 1 <= int(port) <= 65535
                or os.getenv("NEXUS_BIND", "127.0.0.1") != "127.0.0.1"):
            raise SIWCError("Use local 127.0.0.1 binding and a valid NEXUS_PORT", 503)
        suffix = f":{int(port)}" if int(port) != 80 else ""
        return f"http://127.0.0.1{suffix}/auth/callback"

    def _status(self, data):
        active = data["accounts"].get(data["active"], {})
        accounts = [{"id": aid, "label": account["label"], "active": aid == data["active"],
                     "connected": _connected(account), "plan_enabled": _plan(account)}
                    for aid, account in data["accounts"].items()]
        return {"connected": _connected(active), "plan_enabled": _plan(active),
                "active_id": data["active"], "generation": data["generation"],
                "accounts": accounts, "redirect_uri": self.redirect_uri}

    def status(self):
        with self._vault.locked() as (data, _):
            return self._status(data)

    def begin(self, account_id=None):
        """One local owner; a newer sign-in invalidates an older pending one."""
        with self._vault.locked() as (data, save):
            account = {} if account_id is None else _find(data, account_id)
            verifier = secrets.token_urlsafe(64)
            challenge = urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
            pending = {"account": account_id, "state": secrets.token_urlsafe(32),
                       "nonce": secrets.token_urlsafe(32), "verifier": verifier,
                       "redirect_uri": self.redirect_uri, "expires": time.time() + 600}
            query = {"client_id": account.get("client_id", REGISTRATION),
                     "ext_agent_host_id": data["host"], "response_type": "code",
                     "redirect_uri": pending["redirect_uri"], "scope": SCOPES,
                     "resource": RESOURCE, "state": pending["state"], "nonce": pending["nonce"],
                     "code_challenge": challenge, "code_challenge_method": "S256"}
            if not account:
                query["agent_name_hint"] = AGENT_NAME
            elif _connected(account) and not _plan(account):
                query["prompt"] = "consent"
            # Deliberately use the account selector, not an ID token in the browser URL.
            data["pending"] = pending
            save()
            return {"url": AUTHORIZE + "?" + urlencode(query)}

    def callback(self, params, redirect_uri):
        with self._vault.locked() as (data, save):
            pending = data["pending"]
            state = params.get("state")
            if (not pending or not _string(state) or time.time() >= pending["expires"]
                    or not secrets.compare_digest(state.encode(), pending["state"].encode())
                    or not redirect_uri == pending["redirect_uri"] == self.redirect_uri):
                raise SIWCError("Invalid or expired ChatGPT authorization")
            data["pending"] = None
            save()  # Consume before any failure or exchange; no code replay after restart.
            if "error" in params:
                raise SIWCError("ChatGPT authorization declined or cancelled")
            if not _string(params.get("code")) or params.get("iss", ISSUER) != ISSUER:
                raise SIWCError("Invalid ChatGPT authorization response")
            aid = pending["account"]
            if aid is None:
                cid = params.get("client_id")
                if (not isinstance(cid, str) or not re.fullmatch(r"[A-Za-z0-9._~-]{1,512}", cid)
                        or cid == REGISTRATION
                        or any(a["client_id"] == cid for a in data["accounts"].values())):
                    raise SIWCError("Missing or conflicting issued ChatGPT client ID")
                aid = uuid4().hex
                account = {"client_id": cid, "label": "ChatGPT · " + aid[:8]}
                data["accounts"][aid] = account
                save()  # Keep issued ID for retry, not yet a verified or usable account.
            else:
                account = _find(data, aid)
                cid = account["client_id"]
                if params.get("client_id", cid) != cid:
                    raise SIWCError("ChatGPT client ID changed")
            status, body = _http(TOKEN, {"grant_type": "authorization_code", "client_id": cid,
                                        "code": params["code"], "code_verifier": pending["verifier"],
                                        "redirect_uri": pending["redirect_uri"], "resource": RESOURCE})
            if status != 200:
                raise SIWCError("ChatGPT exchange failed. Sign in with the saved registration.", 502)
            claims = _identity(body.get("id_token"), cid, pending["nonce"])
            if account.get("subject", claims["sub"]) != claims["sub"]:
                raise SIWCError("ChatGPT identity changed. Use the original account.")
            email = claims.get("email")
            label = email[:254] if _string(email) else "ChatGPT"
            account.pop("disconnecting", None)
            account.update(issuer=ISSUER, subject=claims["sub"], label=label + " · " + aid[:8],
                           grant=_grant(body))
            _activate(data, aid)
            save()
            return self._status(data)

    def select(self, account_id):
        with self._vault.locked() as (data, save):
            if not _connected(_find(data, account_id)):
                raise SIWCError("Sign in to this ChatGPT connection again", 409)
            if account_id != data["active"]:
                _activate(data, account_id)
                save()
            return self._status(data)

    def invalidate(self, account_id, generation):
        """Only for a confirmed remote revocation of this exact connection."""
        with self._vault.locked() as (data, save):
            if not account_id or account_id != data["active"] or generation != data["generation"]:
                return False
            _find(data, account_id).pop("grant", None)
            _activate(data, None)
            save()
            return True

    def disconnect(self, account_id=None):
        with self._vault.locked() as (data, save):
            aid = data["active"] if account_id is None else account_id
            account = _find(data, aid)
            data["pending"] = None
            if aid == data["active"]:
                _activate(data, None)
            # Persist the local stop before attempting network I/O, even on process death.
            account["disconnecting"] = True
            save()
            grant = account.pop("grant", {})
            revoked = _revoke(account["client_id"], grant.get("refresh_token"))
            account.pop("disconnecting")
            save()
            return {**self._status(data), "revoked": revoked}

    def credentials(self, account_id=None, *, generation=None, rejected_token=None):
        """Recheck task binding under the lock. No fallback to a different profile."""
        _ = self.redirect_uri  # Also reject a changed, non-loopback deployment.
        with self._vault.locked() as (data, save):
            aid = data["active"]
            if ((account_id is not None and account_id != aid)
                    or (generation is not None and generation != data["generation"])):
                raise SIWCError("ChatGPT connection changed. Approve a new request.", 409)
            account = _find(data, aid)
            if not _connected(account):
                raise SIWCError("Sign in with ChatGPT again", 409)
            if not _plan(account):
                raise SIWCError("ChatGPT plan use is not authorized", 403)
            grant = account["grant"]
            rejected = rejected_token is not None and rejected_token == grant["access_token"]
            now = time.time()
            if rejected or now >= grant["expires_at"] - 60:
                if grant["refresh_token"] and now >= grant["earliest"]:
                    grant = self._refresh(data, account, save)
                elif rejected or now >= grant["expires_at"]:
                    raise SIWCError("ChatGPT session cannot be renewed yet. Sign in again.", 409)
            if not _plan(account):
                raise SIWCError("ChatGPT plan use is not authorized", 403)
            return Credentials(grant["access_token"], grant["scope"], data["host"],
                               aid, data["generation"])

    def access_token(self, account_id=None, *, generation=None, rejected_token=None):
        return self.credentials(account_id, generation=generation,
                                rejected_token=rejected_token).access_token

    @staticmethod
    def _refresh(data, account, save):
        previous = account["grant"]
        status, body = _http(TOKEN, {"grant_type": "refresh_token",
                                    "client_id": account["client_id"],
                                    "refresh_token": previous["refresh_token"], "resource": RESOURCE})
        if status == 200:
            try:
                account["grant"] = _grant(body, previous)
            except SIWCError:
                # A 200 may have consumed the old token. Never replay it on malformed success.
                account.pop("grant")
                _activate(data, None)
                save()
                raise
            save()
            return account["grant"]
        code = _error_code(body)
        if status in (400, 401, 403) and code in TERMINAL:
            account.pop("grant")
            _activate(data, None)
            save()
            raise SIWCError("ChatGPT session ended. Sign in again.", 409)
        if code == "invalid_client":
            raise SIWCError("Check the saved ChatGPT client registration", 409)
        raise SIWCError("ChatGPT refresh temporarily unavailable", 503)
