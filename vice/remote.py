"""Remote access to the control UI, through a Cloudflare named tunnel that
Cloudflare Access guards.

The control server normally answers only on localhost, because it can do
everything Vice can: change settings (gsr_args reaches the recorder's command
line), delete clips, uninstall. Remote access opens it on one hostname, and
only to people Cloudflare Access has signed in. Two checks have to pass:

* Cloudflare Access stops anyone who is not on its own allow list before a
  request reaches this PC.
* Vice checks the signed token Access attaches to every request (the
  Cf-Access-Jwt-Assertion header) and the email inside it against its own
  lists. A tunnel or Access policy set up wrong therefore still lets nobody in.

Owners get everything the local UI can do. Trusted people get the clip
library only: watching, editing, renaming and deleting clips, images and
playlists. Settings, the recorder, uninstall and anything that acts on this
PC's desktop stay owner-only, and that is decided here by an allow list of
routes, so a route added later is owner-only until someone says otherwise.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import shutil
import time
from dataclasses import dataclass
from typing import Awaitable, Callable, Optional

import aiohttp
from aiohttp import web

log = logging.getLogger(__name__)

ROLE_OWNER = "owner"
ROLE_TRUSTED = "trusted"

ACCESS_HEADER = "Cf-Access-Jwt-Assertion"

# Clock skew allowed between Cloudflare and this PC when checking exp/nbf.
_LEEWAY = 60
# Signing keys are refetched at most this often when a token names an unknown
# key, so a flood of forged tokens cannot turn into a flood of fetches.
_KEY_REFETCH_MIN = 60.0
# And refreshed at least this often, so a rotated-out key stops being trusted.
_KEY_MAX_AGE = 3600.0

_TUNNEL_RETRY_INITIAL = 2.0
_TUNNEL_RETRY_MAX = 60.0


@dataclass(frozen=True)
class Viewer:
    """Who is using the control UI. Local requests are the owner at the PC."""
    role: str
    email: Optional[str] = None
    remote: bool = False

    @property
    def is_owner(self) -> bool:
        return self.role == ROLE_OWNER

    def as_json(self) -> dict:
        return {"role": self.role, "email": self.email, "remote": self.remote}


LOCAL_VIEWER = Viewer(role=ROLE_OWNER)


class AccessDenied(Exception):
    """The request carries no valid Access token, or one for nobody we know."""


# ── route permissions ────────────────────────────────────────────────────────

# (method, canonical route) pairs a trusted, non-owner viewer may use. HEAD is
# checked as GET. Everything else is owner-only.
TRUSTED_ROUTES: frozenset[tuple[str, str]] = frozenset({
    # The UI itself and its media
    ("GET", "/"),
    ("GET", "/fonts/{name}"),
    ("GET", "/styles/{name}"),
    ("GET", "/scripts/{name}"),
    ("GET", "/c/{ref}"),
    ("GET", "/v/{ref}"),
    ("GET", "/t/{ref}"),
    ("GET", "/i/{slug}"),
    ("GET", "/it/{slug}"),
    ("GET", "/ws"),
    # Read-only state the UI needs to render
    ("GET", "/api/status"),
    ("GET", "/api/config"),
    ("GET", "/api/theme/matugen"),
    ("GET", "/api/app-state"),
    ("POST", "/api/app-state"),
    # Clips
    ("GET", "/api/clips"),
    ("GET", "/api/clips/{slug}"),
    ("DELETE", "/api/clips/{slug}"),
    ("POST", "/api/clips/{slug}/trim"),
    ("POST", "/api/clips/{slug}/rename"),
    ("POST", "/api/clips/{slug}/game"),
    ("POST", "/api/clips/{slug}/prepare-preview"),
    ("POST", "/api/clips/{slug}/share-link"),
    ("POST", "/api/clips/{slug}/prepare-share"),
    ("POST", "/api/clips/{slug}/stream"),
    ("GET", "/hls/{sid}/{name}"),
    ("GET", "/hls/{sid}/{variant}/{name}"),
    ("GET", "/api/clips/{slug}/discord"),
    ("POST", "/api/clips/{slug}/frame"),
    ("GET", "/api/clips/{slug}/audio/{index}"),
    ("POST", "/api/clips/{slug}/view"),
    ("GET", "/api/clips/{slug}/highlights"),
    ("POST", "/api/clips/{slug}/highlights"),
    ("PATCH", "/api/clips/{slug}/highlights/{hid}"),
    ("DELETE", "/api/clips/{slug}/highlights/{hid}"),
    ("GET", "/api/clips/{slug}/keys"),
    # Editor
    ("GET", "/api/editor/project"),
    ("POST", "/api/editor/project"),
    ("POST", "/api/editor/export"),
    ("POST", "/api/editor/export/{jid}/cancel"),
    # Images
    ("GET", "/api/images"),
    ("DELETE", "/api/images/{slug}"),
    ("POST", "/api/images/{slug}/rename"),
    ("POST", "/api/images/{slug}/annotate"),
    # Playlists
    ("GET", "/api/playlists"),
    ("POST", "/api/playlists"),
    ("PATCH", "/api/playlists/{pid}"),
    ("DELETE", "/api/playlists/{pid}"),
    ("POST", "/api/playlists/{pid}/clips"),
    ("DELETE", "/api/playlists/{pid}/clips/{slug}"),
})


def route_key(req: web.Request) -> Optional[tuple[str, str]]:
    """The (method, canonical route) a request matched, or None for a 404."""
    route = req.match_info.route
    resource = getattr(route, "resource", None)
    if resource is None:
        return None
    method = "GET" if req.method == "HEAD" else req.method
    return method, resource.canonical


def allowed(viewer: Viewer, key: Optional[tuple[str, str]]) -> bool:
    if viewer.is_owner:
        return True
    # A 404 is safe to let through: there is no handler to reach.
    return key is None or key in TRUSTED_ROUTES


# ── settings ─────────────────────────────────────────────────────────────────

def normalize_email(raw) -> str:
    return str(raw or "").strip().lower()


def normalize_emails(raw) -> list[str]:
    if isinstance(raw, str):
        raw = raw.replace(";", ",").replace("\n", ",").split(",")
    out: list[str] = []
    for item in raw or []:
        email = normalize_email(item)
        if email and "@" in email and email not in out:
            out.append(email)
    return out


def normalize_host(raw) -> str:
    """A bare lowercase hostname from whatever was typed (scheme, path, port)."""
    host = str(raw or "").strip().lower()
    for prefix in ("https://", "http://"):
        if host.startswith(prefix):
            host = host[len(prefix):]
    return host.split("/", 1)[0].split(":", 1)[0].strip(".")


def role_for(cfg, email: str) -> Optional[str]:
    email = normalize_email(email)
    if not email:
        return None
    if email in cfg.owners:
        return ROLE_OWNER
    if email in cfg.trusted:
        return ROLE_TRUSTED
    return None


def configured(cfg) -> bool:
    """Whether the remote settings are complete enough to check tokens."""
    return bool(cfg.hostname and cfg.team_domain and cfg.audience)


# ── token check ──────────────────────────────────────────────────────────────

def _b64url(part: str) -> bytes:
    return base64.urlsafe_b64decode(part + "=" * (-len(part) % 4))


def _rsa_key(jwk: dict):
    from cryptography.hazmat.primitives.asymmetric.rsa import RSAPublicNumbers
    n = int.from_bytes(_b64url(jwk["n"]), "big")
    e = int.from_bytes(_b64url(jwk["e"]), "big")
    return RSAPublicNumbers(e, n).public_key()


def verify_token(token: str, keys: dict, *, team_domain: str, audience: str,
                 now: Optional[float] = None) -> dict:
    """Check an Access token's RS256 signature and claims. Returns the claims.

    `keys` maps key id to an RSA public key. Raises AccessDenied on anything
    wrong, and KeyError when the token names a key that is not in `keys`, so
    the caller can refetch them once.
    """
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding

    try:
        head_b64, body_b64, sig_b64 = token.split(".")
        header = json.loads(_b64url(head_b64))
        claims = json.loads(_b64url(body_b64))
        signature = _b64url(sig_b64)
    except (ValueError, TypeError) as exc:
        raise AccessDenied("malformed token") from exc
    if not isinstance(header, dict) or not isinstance(claims, dict):
        raise AccessDenied("malformed token")
    # Pinning the algorithm is what stops "alg: none" and HMAC-with-the-
    # public-key forgeries.
    if header.get("alg") != "RS256":
        raise AccessDenied("unexpected token algorithm")
    kid = header.get("kid")
    if kid not in keys:
        raise KeyError(kid)
    try:
        keys[kid].verify(
            signature, f"{head_b64}.{body_b64}".encode("ascii"),
            padding.PKCS1v15(), hashes.SHA256(),
        )
    except InvalidSignature as exc:
        raise AccessDenied("bad token signature") from exc

    now = time.time() if now is None else now
    aud = claims.get("aud")
    auds = aud if isinstance(aud, list) else [aud]
    if audience not in auds:
        raise AccessDenied("token is for a different application")
    if claims.get("iss") != f"https://{team_domain}":
        raise AccessDenied("token is from a different Access team")
    exp = claims.get("exp")
    if not isinstance(exp, (int, float)) or exp < now - _LEEWAY:
        raise AccessDenied("token has expired")
    nbf = claims.get("nbf")
    if isinstance(nbf, (int, float)) and nbf > now + _LEEWAY:
        raise AccessDenied("token is not valid yet")
    if not normalize_email(claims.get("email")):
        raise AccessDenied("token carries no email")
    return claims


class AccessVerifier:
    """Checks Access tokens against the team's published signing keys."""

    def __init__(self, fetch_keys: Optional[Callable[[str], Awaitable[dict]]] = None) -> None:
        self._fetch_keys = fetch_keys or _fetch_team_keys
        self._keys: dict = {}
        self._keys_team: Optional[str] = None
        self._fetched_at = 0.0
        self._lock = asyncio.Lock()

    async def _refresh(self, team_domain: str, *, force: bool) -> None:
        async with self._lock:
            age = time.monotonic() - self._fetched_at
            same_team = self._keys_team == team_domain
            if same_team and self._keys and age < (_KEY_REFETCH_MIN if force else _KEY_MAX_AGE):
                return
            try:
                self._keys = await self._fetch_keys(team_domain)
                self._keys_team = team_domain
            except Exception as exc:
                log.warning("Could not fetch Cloudflare Access signing keys: %s", exc)
                if not same_team:
                    self._keys = {}
                    self._keys_team = None
            # Also on failure, so an outage is not retried on every request.
            self._fetched_at = time.monotonic()

    async def verify(self, token: str, *, team_domain: str, audience: str) -> dict:
        await self._refresh(team_domain, force=False)
        try:
            return verify_token(token, self._keys, team_domain=team_domain, audience=audience)
        except KeyError:
            await self._refresh(team_domain, force=True)
            try:
                return verify_token(token, self._keys, team_domain=team_domain, audience=audience)
            except KeyError as exc:
                raise AccessDenied("token signed by an unknown key") from exc


async def _fetch_team_keys(team_domain: str) -> dict:
    url = f"https://{team_domain}/cdn-cgi/access/certs"
    timeout = aiohttp.ClientTimeout(total=10)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(url) as resp:
            resp.raise_for_status()
            body = await resp.json(content_type=None)
    keys = {}
    for jwk in body.get("keys", []):
        if jwk.get("kty") == "RSA" and jwk.get("kid"):
            keys[jwk["kid"]] = _rsa_key(jwk)
    if not keys:
        raise ValueError("no RSA keys in the Access certs response")
    return keys


# ── the tunnel ───────────────────────────────────────────────────────────────

class RemoteTunnel:
    """Keeps `cloudflared tunnel run` going for the named remote tunnel.

    The token is read by cloudflared from its file, so it never shows up in
    the process list. Routing (hostname to localhost port) lives on the
    Cloudflare side with the tunnel.
    """

    def __init__(self, on_change: Optional[Callable[[], Awaitable[None]]] = None) -> None:
        self._on_change = on_change
        self._task: Optional[asyncio.Task] = None
        self._proc: Optional[asyncio.subprocess.Process] = None
        self._token_file: Optional[str] = None
        self.connected = False
        self.error: Optional[str] = None

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _changed(self) -> None:
        if self._on_change:
            try:
                await self._on_change()
            except Exception as exc:
                log.debug("Remote access status broadcast failed: %s", exc)

    async def start(self, token_file: str) -> None:
        if self.running and self._token_file == token_file:
            return
        await self.stop()
        self._token_file = token_file
        if not shutil.which("cloudflared"):
            self.error = "cloudflared is not installed."
            await self._changed()
            return
        self.error = None
        self._task = asyncio.create_task(self._run(token_file))

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        was = self.connected or self.error
        self.connected = False
        self.error = None
        if was:
            await self._changed()

    async def fail(self, reason: str) -> None:
        """Report a problem without a tunnel to run (a missing token file)."""
        await self.stop()
        self.error = reason
        await self._changed()

    async def _run(self, token_file: str) -> None:
        delay = _TUNNEL_RETRY_INITIAL
        while True:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "cloudflared", "tunnel", "--no-autoupdate", "run",
                    "--token-file", token_file,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
            except OSError as exc:
                self.error = f"cloudflared failed to start: {exc}"
                await self._changed()
            else:
                self._proc = proc
                try:
                    if await self._watch(proc):
                        delay = _TUNNEL_RETRY_INITIAL
                except asyncio.CancelledError:
                    await _stop_process(proc)
                    raise
                finally:
                    self._proc = None
            if self.connected:
                self.connected = False
                await self._changed()
            log.warning("Retrying the remote access tunnel in %.0f seconds", delay)
            await asyncio.sleep(delay)
            delay = min(delay * 2, _TUNNEL_RETRY_MAX)

    async def _watch(self, proc: asyncio.subprocess.Process) -> bool:
        assert proc.stdout
        ever_connected = False
        last_error = ""
        async for raw in proc.stdout:
            line = raw.decode(errors="replace").strip()
            low = line.lower()
            if "registered tunnel connection" in low and not self.connected:
                self.connected = ever_connected = True
                self.error = None
                log.info("Remote access tunnel connected")
                await self._changed()
            elif " err " in f" {low} " or "error" in low:
                last_error = line[-300:]
        rc = await proc.wait()
        self.error = f"cloudflared exited (code {rc})" + (f": {last_error}" if last_error else "")
        log.warning("Remote access tunnel: %s", self.error)
        return ever_connected


async def _stop_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        proc.terminate()
        await asyncio.wait_for(proc.wait(), timeout=5)
    except ProcessLookupError:
        return
    except asyncio.TimeoutError:
        try:
            proc.kill()
        except ProcessLookupError:
            return
        await proc.wait()
