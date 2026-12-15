"""Remote access: Cloudflare Access tokens, roles and the control server guard."""

import base64
import json
import tempfile
import time
import unittest

try:
    import _sandbox  # noqa: F401  keeps every store out of the real home
except ModuleNotFoundError:
    from tests import _sandbox  # noqa: F401

from vice.config import Config, normalize_remote

try:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import padding, rsa
except ModuleNotFoundError:
    rsa = None

try:
    from vice import remote
    from vice.share import ShareServer
except ModuleNotFoundError:
    remote = None
    ShareServer = None

TEAM = "team.cloudflareaccess.com"
AUD = "a" * 64
HOST = "vice.example.com"
OWNER = "owner@example.com"
FRIEND = "friend@example.com"


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _token(key, claims: dict, *, kid: str = "k1", alg: str = "RS256") -> str:
    head = _b64(json.dumps({"alg": alg, "kid": kid, "typ": "JWT"}).encode())
    body = _b64(json.dumps(claims).encode())
    sig = key.sign(f"{head}.{body}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{body}.{_b64(sig)}"


def _claims(**over) -> dict:
    now = int(time.time())
    claims = {"aud": [AUD], "iss": f"https://{TEAM}", "email": OWNER,
              "exp": now + 3600, "iat": now, "nbf": now}
    claims.update(over)
    return claims


@unittest.skipUnless(rsa is not None and remote is not None, "cryptography/aiohttp missing")
class VerifyTokenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cls.keys = {"k1": cls.key.public_key()}

    def verify(self, token: str) -> dict:
        return remote.verify_token(token, self.keys, team_domain=TEAM, audience=AUD)

    def test_a_good_token_passes(self) -> None:
        self.assertEqual(self.verify(_token(self.key, _claims()))["email"], OWNER)

    def test_a_single_string_audience_passes(self) -> None:
        self.verify(_token(self.key, _claims(aud=AUD)))

    def test_wrong_claims_are_refused(self) -> None:
        cases = {
            "other app": _claims(aud=["b" * 64]),
            "other team": _claims(iss="https://evil.cloudflareaccess.com"),
            "expired": _claims(exp=int(time.time()) - 600),
            "not yet valid": _claims(nbf=int(time.time()) + 600),
            "no email": _claims(email=""),
        }
        for name, claims in cases.items():
            with self.subTest(name), self.assertRaises(remote.AccessDenied):
                self.verify(_token(self.key, claims))

    def test_another_keys_signature_is_refused(self) -> None:
        other = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        with self.assertRaises(remote.AccessDenied):
            self.verify(_token(other, _claims()))

    def test_a_tampered_payload_is_refused(self) -> None:
        head, _, sig = _token(self.key, _claims()).split(".")
        body = _b64(json.dumps(_claims(email="evil@example.com")).encode())
        with self.assertRaises(remote.AccessDenied):
            self.verify(f"{head}.{body}.{sig}")

    def test_alg_none_is_refused(self) -> None:
        head = _b64(json.dumps({"alg": "none", "kid": "k1"}).encode())
        body = _b64(json.dumps(_claims()).encode())
        with self.assertRaises(remote.AccessDenied):
            self.verify(f"{head}.{body}.")

    def test_garbage_is_refused(self) -> None:
        for token in ("", "abc", "a.b.c", "....."):
            with self.subTest(token=token), self.assertRaises(remote.AccessDenied):
                self.verify(token)

    def test_an_unknown_key_asks_for_a_refetch(self) -> None:
        with self.assertRaises(KeyError):
            self.verify(_token(self.key, _claims(), kid="rotated"))


@unittest.skipUnless(rsa is not None and remote is not None, "cryptography/aiohttp missing")
class AccessVerifierTests(unittest.IsolatedAsyncioTestCase):
    async def test_keys_are_refetched_once_for_an_unknown_key(self) -> None:
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        calls = []

        async def fetch(team: str) -> dict:
            calls.append(team)
            # The first fetch predates the key rotation.
            return {} if len(calls) == 1 else {"k1": key.public_key()}

        verifier = remote.AccessVerifier(fetch)
        token = _token(key, _claims())
        claims = await verifier.verify(token, team_domain=TEAM, audience=AUD)
        self.assertEqual(claims["email"], OWNER)
        # Inside the refetch window an unknown key does not fetch again.
        with self.assertRaises(remote.AccessDenied):
            await verifier.verify(_token(key, _claims(), kid="nope"), team_domain=TEAM, audience=AUD)
        self.assertEqual(len(calls), 2)


@unittest.skipUnless(remote is not None, "aiohttp missing")
class SettingsTests(unittest.TestCase):
    def test_lists_and_hostnames_are_cleaned(self) -> None:
        cfg = Config()
        cfg.remote.hostname = "https://Vice.Example.com/path"
        cfg.remote.team_domain = " team.cloudflareaccess.com "
        cfg.remote.owners = [" Owner@Example.com ", "owner@example.com", "not-an-email"]
        cfg.remote.trusted = ["owner@example.com", "Friend@example.com"]
        normalize_remote(cfg)
        self.assertEqual(cfg.remote.hostname, "vice.example.com")
        self.assertEqual(cfg.remote.team_domain, TEAM)
        self.assertEqual(cfg.remote.owners, [OWNER])
        # An owner is not also listed as merely trusted.
        self.assertEqual(cfg.remote.trusted, [FRIEND])


@unittest.skipUnless(ShareServer is not None, "aiohttp missing")
class RoutePermissionTests(unittest.TestCase):
    # Owner-only on purpose. A new route must be added here or to
    # remote.TRUSTED_ROUTES, so nobody exposes one to trusted people by accident.
    OWNER_ONLY = {
        ("POST", "/api/clips/{slug}/reveal"),
        ("POST", "/api/clips/{slug}/open"),
        ("POST", "/api/clips/{slug}/copy-file"),
        ("POST", "/api/overlay/move"),
        ("POST", "/api/recorder/install-gsr"),
        ("POST", "/api/images/{slug}/reveal"),
        ("POST", "/api/images/{slug}/open"),
        ("POST", "/api/images/{slug}/copy"),
        ("GET", "/api/displays"),
        ("GET", "/api/audio-sources"),
        ("POST", "/api/config"),
        ("POST", "/api/update/check"),
        ("POST", "/api/trigger"),
        ("POST", "/api/controller/capture"),
        ("POST", "/api/quit"),
        ("POST", "/api/sounds/preview"),
        ("POST", "/api/sounds/try"),
        ("POST", "/api/uninstall"),
    }

    def test_every_route_has_a_decision(self) -> None:
        server = ShareServer(Config())
        routes = set()
        for route in server._local_app.router.routes():
            if route.method == "HEAD":
                continue
            routes.add((route.method, route.resource.canonical))
        undecided = routes - remote.TRUSTED_ROUTES - self.OWNER_ONLY
        self.assertFalse(undecided, f"decide owner-only or trusted: {sorted(undecided)}")
        stale = (remote.TRUSTED_ROUTES | self.OWNER_ONLY) - routes
        self.assertFalse(stale, f"no such route any more: {sorted(stale)}")


@unittest.skipUnless(ShareServer is not None, "aiohttp missing")
class RemoteGuardTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        from aiohttp.test_utils import TestClient, TestServer

        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        cfg = Config()
        cfg.output.directory = self.tmp.name
        cfg.remote.enabled = True
        cfg.remote.hostname = HOST
        cfg.remote.team_domain = TEAM
        cfg.remote.audience = AUD
        cfg.remote.owners = [OWNER]
        cfg.remote.trusted = [FRIEND]
        self.server = ShareServer(cfg)

        server = self

        class FakeVerifier:
            # The token is the email; the signature check is VerifyTokenTests' job.
            async def verify(self, token, *, team_domain, audience):
                server.seen = (team_domain, audience)
                if token == "forged":
                    raise remote.AccessDenied("bad token signature")
                return {"email": token}

        self.server._remote_verifier = FakeVerifier()
        self.client = TestClient(TestServer(self.server._local_app))
        await self.client.start_server()
        self.addAsyncCleanup(self.client.close)

    def _as(self, email=None, host=HOST, **extra) -> dict:
        headers = {"Host": host, "Cf-Ray": "abc-FRA", **extra}
        if email:
            headers[remote.ACCESS_HEADER] = email
        return headers

    async def test_no_token_is_refused(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as())
        self.assertEqual(resp.status, 403)

    async def test_a_forged_token_is_refused(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as("forged"))
        self.assertEqual(resp.status, 403)

    async def test_someone_not_on_the_lists_is_refused(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as("stranger@example.com"))
        self.assertEqual(resp.status, 403)

    async def test_another_hostname_is_refused(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as(OWNER, host="evil.example"))
        self.assertEqual(resp.status, 403)

    async def test_cloudflare_traffic_claiming_localhost_still_needs_a_token(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as(host="localhost"))
        self.assertEqual(resp.status, 403)

    async def test_turned_off_lets_nobody_in(self) -> None:
        self.server.cfg.remote.enabled = False
        resp = await self.client.get("/api/status", headers=self._as(OWNER))
        self.assertEqual(resp.status, 403)

    async def test_the_owner_gets_everything(self) -> None:
        resp = await self.client.get("/api/status", headers=self._as(OWNER))
        self.assertEqual(resp.status, 200)
        body = await resp.json()
        self.assertEqual(body["viewer"], {"role": "owner", "email": OWNER, "remote": True})
        self.assertEqual(self.seen, (TEAM, AUD))
        resp = await self.client.get("/api/config", headers=self._as(OWNER))
        self.assertIn("remote", await resp.json())

    async def test_the_cookie_works_as_well_as_the_header(self) -> None:
        resp = await self.client.get(
            "/api/status", headers=self._as(Cookie=f"CF_Authorization={OWNER}"))
        self.assertEqual(resp.status, 200)

    async def test_trusted_people_get_the_library(self) -> None:
        for path in ("/api/clips", "/api/playlists", "/api/status", "/"):
            with self.subTest(path=path):
                resp = await self.client.get(path, headers=self._as(FRIEND))
                self.assertNotEqual(resp.status, 403)

    async def test_trusted_people_cannot_reach_settings_or_the_pc(self) -> None:
        for method, path in (("POST", "/api/config"), ("POST", "/api/uninstall"),
                             ("POST", "/api/trigger"), ("POST", "/api/quit"),
        ("POST", "/api/controller/capture"),
                             ("POST", "/api/clips/x/reveal"), ("GET", "/api/displays")):
            with self.subTest(path=path):
                resp = await self.client.request(
                    method, path, headers=self._as(FRIEND, Origin=f"https://{HOST}"), json={})
                self.assertEqual(resp.status, 403)

    async def test_trusted_people_do_not_see_who_else_has_access(self) -> None:
        resp = await self.client.get("/api/config", headers=self._as(FRIEND))
        self.assertEqual(resp.status, 200)
        self.assertNotIn("remote", await resp.json())

    async def test_cross_site_writes_are_still_refused_remotely(self) -> None:
        resp = await self.client.post(
            "/api/app-state", data="{}", headers=self._as(OWNER, Origin="https://evil.example"))
        self.assertEqual(resp.status, 403)

    async def test_the_sites_own_writes_pass(self) -> None:
        resp = await self.client.post(
            "/api/app-state", data="{}", headers=self._as(FRIEND, Origin=f"https://{HOST}"))
        self.assertEqual(resp.status, 200)

    async def test_the_remote_websocket_connects(self) -> None:
        ws = await self.client.ws_connect(
            "/ws", headers=self._as(FRIEND, Origin=f"https://{HOST}"))
        await ws.close()

    async def test_local_use_is_unchanged(self) -> None:
        resp = await self.client.get("/api/status")
        self.assertEqual(resp.status, 200)
        self.assertEqual((await resp.json())["viewer"]["role"], "owner")


if __name__ == "__main__":
    unittest.main()
