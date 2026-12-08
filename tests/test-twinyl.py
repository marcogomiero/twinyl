"""Tests for twinyl.py, no network needed.

Run from the project root:

  python3 tests/test-twinyl.py -v

The file name has a dash, so "unittest discover" cannot find it, run it directly.
"""

import importlib.util
import json
import re
import socket
import stat
import sys
import tempfile
import threading
import unittest
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec

# The script is not a package, so load it by path.
SCRIPT = Path(__file__).resolve().parent.parent / "twinyl.py"
spec = importlib.util.spec_from_file_location("twinyl", SCRIPT)
tw = importlib.util.module_from_spec(spec)
sys.modules["twinyl"] = tw
spec.loader.exec_module(tw)

NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
OLD = (NOW - timedelta(days=2)).isoformat()


def album(sid, title, artist="Artist", upc=""):
    return tw.Album(sid, title, artist, tw.normalize_upc(upc), 10)


def lib(*albums):
    return {a.service_id: a for a in albums}


def pair(apple_id, spotify_id, since=OLD):
    return tw.Pair(apple_id, spotify_id, f"title {apple_id}", "Artist", since)


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def local_request(url, data=None):
    # Bypass any proxy from the environment, the target is on loopback.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"} if data else {})
    try:
        with opener.open(req, timeout=5) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as err:
        return err.code, err.read().decode()


class NormalizingTest(unittest.TestCase):
    def test_upc_forms_compare_equal(self):
        self.assertEqual(tw.normalize_upc("886449464326"), tw.normalize_upc("0886449464326"))
        self.assertEqual(tw.normalize_upc(None), "")
        self.assertEqual(tw.normalize_upc("abc"), "")

    def test_lookup_upc_drops_pad_zero(self):
        self.assertEqual(tw.lookup_upc(tw.normalize_upc("886449464326")), "886449464326")

    def test_text_ignores_case_accents_and_punctuation(self):
        self.assertEqual(tw.norm_text("Beyoncé: Lemonade!"), tw.norm_text("beyonce  lemonade"))

    def test_first_artist(self):
        self.assertEqual(tw.first_artist("Simon & Garfunkel"), "Simon")
        self.assertEqual(tw.first_artist("A, B"), "A")
        self.assertEqual(tw.first_artist("Solo"), "Solo")

    def test_artists_match_by_containment(self):
        self.assertTrue(tw.artists_match("Simon & Garfunkel", "Simon, Garfunkel"))
        self.assertTrue(tw.artists_match("Daft Punk", "Daft Punk, Pharrell Williams"))
        self.assertFalse(tw.artists_match("Daft Punk", "Justice"))
        self.assertFalse(tw.artists_match("", "Justice"))


class AlbumIndexTest(unittest.TestCase):
    def test_match_by_upc_even_when_titles_differ(self):
        index = tw.AlbumIndex([album("s1", "Title (Remastered)", upc="123456789012")])
        found = index.take(album("a1", "Title", upc="0123456789012"))
        self.assertEqual(found.service_id, "s1")

    def test_match_by_title_and_artist(self):
        index = tw.AlbumIndex([album("s1", "Discovery", "Daft Punk")])
        self.assertEqual(index.take(album("a1", "Discovery", "Daft Punk")).service_id, "s1")

    def test_same_title_other_artist_is_no_match(self):
        index = tw.AlbumIndex([album("s1", "Greatest Hits", "Queen")])
        self.assertIsNone(index.take(album("a1", "Greatest Hits", "ABBA")))

    def test_a_hit_is_used_up(self):
        index = tw.AlbumIndex([album("s1", "Discovery", "Daft Punk", upc="111111111111")])
        wanted = album("a1", "Discovery", "Daft Punk", upc="111111111111")
        self.assertIsNotNone(index.take(wanted))
        self.assertIsNone(index.take(wanted))


class MakePlanTest(unittest.TestCase):
    def setUp(self):
        self.a1 = album("a1", "One", upc="111111111111")
        self.a2 = album("a2", "Only on Apple")
        self.s1 = album("s1", "One", upc="111111111111")
        self.s9 = album("s9", "Only on Spotify")

    def plan(self, apple, spotify, pairs, direction, now=NOW):
        return tw.make_plan(lib(*apple), lib(*spotify), pairs, direction, now)

    def test_first_run_pairs_what_matches_and_pushes_the_rest(self):
        plan = self.plan([self.a1, self.a2], [self.s1, self.s9], [], tw.A2S)
        self.assertEqual(plan.adopt, [(self.a1, self.s1)])
        self.assertEqual(plan.push_to_spotify, [self.a2])
        self.assertEqual(plan.push_to_apple, [])
        self.assertEqual(plan.remove_from_spotify, [])

    def test_first_run_never_removes(self):
        plan = self.plan([], [self.s1, self.s9], [], tw.A2S)
        self.assertEqual(plan.remove_from_spotify, [])

    def test_both_directions_copy_both_ways(self):
        plan = self.plan([self.a1, self.a2], [self.s1, self.s9], [], tw.BOTH)
        self.assertEqual(plan.push_to_spotify, [self.a2])
        self.assertEqual(plan.push_to_apple, [self.s9])

    def test_spotify_to_apple_only_copies_to_apple(self):
        plan = self.plan([self.a1, self.a2], [self.s1, self.s9], [], tw.S2A)
        self.assertEqual(plan.push_to_spotify, [])
        self.assertEqual(plan.push_to_apple, [self.s9])

    def test_paired_albums_are_left_alone(self):
        plan = self.plan([self.a1], [self.s1], [pair("a1", "s1")], tw.BOTH)
        self.assertEqual(plan, tw.Plan())

    def test_removal_on_apple_goes_to_spotify(self):
        pairs = [pair("a1", "s1")]
        for direction in (tw.A2S, tw.BOTH):
            plan = self.plan([], [self.s1], pairs, direction)
            self.assertEqual(plan.remove_from_spotify, pairs)
        self.assertEqual(self.plan([], [self.s1], pairs, tw.S2A).remove_from_spotify, [])

    def test_removal_on_spotify_is_only_reported(self):
        pairs = [pair("a1", "s1")]
        for direction in (tw.S2A, tw.BOTH):
            plan = self.plan([self.a1], [], pairs, direction)
            self.assertEqual(plan.remove_from_apple, pairs)
            self.assertEqual(plan.remove_from_spotify, [])
        self.assertEqual(self.plan([self.a1], [], pairs, tw.A2S).remove_from_apple, [])

    def test_pair_gone_from_both_sides_is_forgotten(self):
        pairs = [pair("a1", "s1")]
        self.assertEqual(self.plan([], [], pairs, tw.BOTH).forget, pairs)

    def test_recent_pair_gets_time_before_a_removal(self):
        fresh = [pair("a1", "s1", since=(NOW - timedelta(hours=1)).isoformat())]
        plan = self.plan([], [self.s1], fresh, tw.BOTH)
        self.assertEqual(plan.pending, fresh)
        self.assertEqual(plan.remove_from_spotify, [])


class FakeApple:
    def __init__(self, albums, catalog=()):
        self.albums = lib(*albums)
        self.catalog = list(catalog)
        self.added = []

    def library_albums(self, include_partial):
        return dict(self.albums)

    def find(self, wanted):
        return next((c for c in self.catalog if tw.same_album(c, wanted)), None)

    def add(self, ids):
        self.added += ids
        for i in ids:
            self.albums[i] = next(c for c in self.catalog if c.service_id == i)


class FakeSpotify:
    def __init__(self, albums, catalog=()):
        self.albums = lib(*albums)
        self.catalog = list(catalog)
        self.saved = []
        self.removed = []

    def saved_albums(self):
        return dict(self.albums)

    def find(self, wanted):
        return next((c for c in self.catalog if tw.same_album(c, wanted)), None)

    def save(self, ids):
        self.saved += ids
        for i in ids:
            self.albums[i] = next(c for c in self.catalog if c.service_id == i)

    def remove(self, ids):
        self.removed += ids
        for i in ids:
            del self.albums[i]


class RunSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.state_path = Path(self.tmp.name) / "state.json"
        self.lines = []

    def run_sync(self, apple, spotify, state, direction=tw.A2S, apply=True, max_removals=10):
        return tw.run_sync(apple, spotify, state, direction, apply, max_removals, False, NOW, self.lines.append)

    def test_dry_run_changes_nothing(self):
        new = album("a1", "New", upc="111111111111")
        apple = FakeApple([new])
        spotify = FakeSpotify([], catalog=[album("s1", "New", upc="111111111111")])
        state = tw.State(self.state_path)
        self.assertEqual(self.run_sync(apple, spotify, state, apply=False), 0)
        self.assertEqual(spotify.saved, [])
        self.assertFalse(self.state_path.exists())
        self.assertIn("+ Spotify      Artist - New", self.lines)

    def test_apply_adds_new_and_removes_dropped_albums(self):
        new = album("a_new", "New", upc="111111111111")
        found = album("s_new", "New", upc="111111111111")
        old_on_spotify = album("s_old", "Old")
        state = tw.State(self.state_path, [pair("a_old", "s_old")])
        apple = FakeApple([new])
        spotify = FakeSpotify([old_on_spotify], catalog=[found])

        self.assertEqual(self.run_sync(apple, spotify, state), 0)

        self.assertEqual(spotify.saved, ["s_new"])
        self.assertEqual(spotify.removed, ["s_old"])
        saved_state = tw.State.load(self.state_path)
        self.assertEqual([(p.apple_id, p.spotify_id) for p in saved_state.pairs], [("a_new", "s_new")])

    def test_second_run_has_nothing_to_do(self):
        a = album("a1", "New", upc="111111111111")
        s = album("s1", "New", upc="111111111111")
        apple, spotify = FakeApple([a]), FakeSpotify([], catalog=[s])
        state = tw.State(self.state_path)
        self.run_sync(apple, spotify, state)
        spotify.saved.clear()
        self.run_sync(apple, spotify, tw.State.load(self.state_path))
        self.assertEqual((spotify.saved, spotify.removed, apple.added), ([], [], []))

    def test_removal_limit_stops_before_any_write(self):
        pairs = [pair(f"a{i}", f"s{i}") for i in range(3)]
        spotify = FakeSpotify([album(f"s{i}", f"T{i}") for i in range(3)])
        state = tw.State(self.state_path, pairs)
        self.assertEqual(self.run_sync(FakeApple([]), spotify, state, max_removals=2), 2)
        self.assertEqual(spotify.removed, [])

    def test_album_missing_on_the_other_side_is_reported_and_not_paired(self):
        apple = FakeApple([album("a1", "Rare")])
        spotify = FakeSpotify([], catalog=[])
        state = tw.State(self.state_path)
        self.run_sync(apple, spotify, state)
        self.assertIn("? not on Spotify: Artist - Rare", self.lines)
        self.assertEqual(tw.State.load(self.state_path).pairs, [])

    def test_both_directions_add_to_apple(self):
        s = album("s1", "From Spotify", upc="222222222222")
        found = album("a9", "From Spotify", upc="222222222222")
        apple = FakeApple([], catalog=[found])
        spotify = FakeSpotify([s])
        self.run_sync(apple, spotify, tw.State(self.state_path), direction=tw.BOTH)
        self.assertEqual(apple.added, ["a9"])

    def test_removal_on_spotify_is_listed_for_manual_deletion(self):
        a = album("a1", "Dropped")
        apple, spotify = FakeApple([a]), FakeSpotify([])
        state = tw.State(self.state_path, [pair("a1", "s1")])
        self.run_sync(apple, spotify, state, direction=tw.BOTH)
        self.assertTrue(any(line.startswith("! Apple Music") for line in self.lines))
        self.assertEqual(len(tw.State.load(self.state_path).pairs), 1)


class StateTest(unittest.TestCase):
    def test_round_trip_and_private_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sub" / "state.json"
            state = tw.State(path, [pair("a1", "s1")])
            state.save()
            self.assertEqual(tw.State.load(path).pairs, state.pairs)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_missing_file_is_an_empty_state(self):
        self.assertEqual(tw.State.load(Path("/nonexistent/state.json")).pairs, [])


class ParserTest(unittest.TestCase):
    def library_item(self, in_library, total, with_catalog=True):
        item = {"attributes": {"name": "Lib name", "artistName": "Lib artist", "trackCount": in_library},
                "relationships": {"catalog": {"data": []}}}
        if with_catalog:
            item["relationships"]["catalog"]["data"] = [{
                "id": "1577502911",
                "attributes": {"name": "Gold-Diggers Sound", "artistName": "Leon Bridges",
                               "upc": "886449464326", "trackCount": total},
            }]
        return item

    def test_complete_library_album(self):
        parsed, partial = tw.apple_library_album(self.library_item(12, 12))
        self.assertEqual((parsed.service_id, parsed.title), ("1577502911", "Gold-Diggers Sound"))
        self.assertEqual(parsed.upc, tw.normalize_upc("886449464326"))
        self.assertFalse(partial)

    def test_partial_library_album(self):
        self.assertTrue(tw.apple_library_album(self.library_item(2, 12))[1])

    def test_uploaded_album_without_catalog_entry_is_skipped(self):
        self.assertIsNone(tw.apple_library_album(self.library_item(5, 5, with_catalog=False)))

    def test_spotify_album(self):
        item = {"id": "abc", "name": "Discovery", "total_tracks": 14,
                "artists": [{"name": "Daft Punk"}, {"name": "Guest"}],
                "external_ids": {"upc": "724384960650"}}
        parsed = tw.spotify_album(item)
        self.assertEqual((parsed.service_id, parsed.artist), ("abc", "Daft Punk, Guest"))
        self.assertEqual(parsed.upc, tw.normalize_upc("724384960650"))

    def test_spotify_album_without_external_ids(self):
        self.assertEqual(tw.spotify_album({"id": "x", "name": "N"}).upc, "")

    def test_batches(self):
        self.assertEqual(list(tw.batches([1, 2, 3, 4, 5], 2)), [[1, 2], [3, 4], [5]])
        self.assertEqual(list(tw.batches([], 2)), [])


class FakeResponse:
    def __init__(self, status, headers=None, body=None):
        self.status_code = status
        self.headers = headers or {}
        self.text = json.dumps(body or {})
        self._body = body or {}

    def json(self):
        return self._body


class FakeSession:
    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = 0

    def request(self, method, url, **kwargs):
        self.calls += 1
        return self.responses.pop(0)


class HttpTest(unittest.TestCase):
    def test_retries_after_429_and_honours_retry_after(self):
        waits = []
        http = tw.Http(FakeSession(FakeResponse(429, {"Retry-After": "7"}), FakeResponse(200, body={"ok": 1})),
                       sleep=waits.append)
        self.assertEqual(http.request("GET", "https://example.test/").json(), {"ok": 1})
        self.assertEqual(waits, [7.0])

    def test_client_error_raises_without_retry(self):
        session = FakeSession(FakeResponse(403, body={"error": "premium required"}))
        with self.assertRaises(tw.ApiError):
            tw.Http(session, sleep=lambda s: None).request("GET", "https://example.test/")
        self.assertEqual(session.calls, 1)

    def test_gives_up_after_the_last_attempt(self):
        session = FakeSession(*[FakeResponse(503) for _ in range(tw.Http.MAX_ATTEMPTS)])
        with self.assertRaises(tw.ApiError):
            tw.Http(session, sleep=lambda s: None).request("GET", "https://example.test/")
        self.assertEqual(session.calls, tw.Http.MAX_ATTEMPTS)


class SignInTest(unittest.TestCase):
    def test_spotify_flow_sends_a_matching_pkce_verifier(self):
        port = free_port()
        seen = {}

        def fake_browser(url):
            query = parse_qs(urlparse(url).query)
            seen["challenge"] = query["code_challenge"][0]
            seen["method"] = query["code_challenge_method"][0]
            seen["redirect"] = query["redirect_uri"][0]
            callback = f"{query['redirect_uri'][0]}?code=thecode&state={query['state'][0]}"
            threading.Thread(target=local_request, args=(callback,)).start()

        class TokenHttp:
            def request(self, method, url, data=None, **kwargs):
                seen["form"] = data
                return FakeResponse(200, body={"access_token": "at", "refresh_token": "rt", "expires_in": 3600})

        original = tw.webbrowser.open
        tw.webbrowser.open = fake_browser
        try:
            tokens = tw.authorize_spotify(TokenHttp(), "client123", port)
        finally:
            tw.webbrowser.open = original

        self.assertEqual(tokens["refresh_token"], "rt")
        self.assertEqual(seen["method"], "S256")
        self.assertEqual(seen["redirect"], f"http://127.0.0.1:{port}/callback")
        self.assertEqual(seen["form"]["code"], "thecode")
        expected = tw.base64.urlsafe_b64encode(
            tw.hashlib.sha256(seen["form"]["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        self.assertEqual(expected, seen["challenge"])

    def test_apple_flow_rejects_a_wrong_nonce(self):
        port = free_port()
        outcome = {}

        def fake_browser(url):
            def drive():
                _, page = local_request(url)
                nonce = re.search(r'"nonce": "([^"]+)"', page).group(1)
                body = lambda n: json.dumps({"nonce": n, "token": "user-token"}).encode()
                outcome["bad"] = local_request(url + "token", body("wrong"))[0]
                outcome["good"] = local_request(url + "token", body(nonce))[0]
            threading.Thread(target=drive).start()

        original = tw.webbrowser.open
        tw.webbrowser.open = fake_browser
        try:
            token = tw.authorize_apple("dev-token", port)
        finally:
            tw.webbrowser.open = original

        self.assertEqual(token, "user-token")
        self.assertEqual(outcome["bad"], 404)

    def test_developer_token_carries_team_and_key_id(self):
        key = ec.generate_private_key(ec.SECP256R1())
        pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                serialization.NoEncryption())
        with tempfile.TemporaryDirectory() as tmp:
            key_file = Path(tmp) / "AuthKey.p8"
            key_file.write_bytes(pem)
            token = tw.apple_developer_token("TEAM123456", "KEY1234567", str(key_file))
        self.assertEqual(jwt.get_unverified_header(token)["kid"], "KEY1234567")
        claims = jwt.decode(token, key.public_key(), algorithms=["ES256"])
        self.assertEqual(claims["iss"], "TEAM123456")
        self.assertLessEqual(claims["exp"] - claims["iat"], 15777000)


class FakeHttp:
    """Stands in for tw.Http: answers from a table and remembers every call."""

    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def request(self, method, url, **kwargs):
        self.calls.append((method, url, kwargs))
        answer = self.routes[(method, url)]
        return FakeResponse(200, body=answer(kwargs) if callable(answer) else answer)


def catalog_item(sid, name, artist, upc, tracks=10):
    return {"id": sid, "attributes": {"name": name, "artistName": artist, "upc": upc, "trackCount": tracks}}


class AppleClientTest(unittest.TestCase):
    def client(self, routes):
        routes[("GET", tw.APPLE_API + "/me/storefront")] = {"data": [{"id": "it"}]}
        self.http = FakeHttp(routes)
        return tw.AppleMusic(self.http, "dev", "user")

    def test_sends_both_tokens(self):
        client = self.client({})
        self.assertEqual(client.headers, {"Authorization": "Bearer dev", "Music-User-Token": "user"})

    def test_library_albums_follow_the_pages_and_skip_partial_ones(self):
        def item(sid, in_library, total):
            return {"attributes": {"trackCount": in_library}, "relationships": {"catalog": {"data": [
                catalog_item(sid, f"T{sid}", "A", "100000000001", total)]}}}

        pages = {0: {"data": [item("1", 10, 10), item("2", 1, 10)], "next": "/v1/me/library/albums?offset=2"},
                 2: {"data": [item("3", 5, 5)]}}
        client = self.client({("GET", tw.APPLE_API + "/me/library/albums"): lambda kw: pages[kw["params"]["offset"]]})
        self.assertEqual(sorted(client.library_albums(include_partial=False)), ["1", "3"])
        self.assertEqual(sorted(client.library_albums(include_partial=True)), ["1", "2", "3"])

    def test_find_by_upc_uses_the_storefront_of_the_user(self):
        url = tw.APPLE_API + "/catalog/it/albums"
        client = self.client({("GET", url): {"data": [catalog_item("42", "Found", "A", "886449464326")]}})
        found = client.find(album("s1", "Whatever", upc="886449464326"))
        self.assertEqual(found.service_id, "42")
        params = [c for c in self.http.calls if c[1] == url][0][2]["params"]
        self.assertEqual(params, {"filter[upc]": "886449464326"})

    def test_find_falls_back_to_search_when_the_upc_is_unknown(self):
        search = {"results": {"albums": {"data": [
            catalog_item("7", "Other Album", "Someone", "1"), catalog_item("8", "Discovery", "Daft Punk", "2")]}}}
        client = self.client({
            ("GET", tw.APPLE_API + "/catalog/it/albums"): {"data": []},
            ("GET", tw.APPLE_API + "/catalog/it/search"): search,
        })
        found = client.find(album("s1", "Discovery", "Daft Punk", upc="724384960650"))
        self.assertEqual(found.service_id, "8")

    def test_find_returns_none_when_nothing_matches(self):
        client = self.client({("GET", tw.APPLE_API + "/catalog/it/search"): {"results": {}}})
        self.assertIsNone(client.find(album("s1", "Nope", "Nobody")))

    def test_add_splits_into_batches(self):
        client = self.client({("POST", tw.APPLE_API + "/me/library"): {}})
        client.add([str(i) for i in range(30)])
        posts = [c for c in self.http.calls if c[0] == "POST"]
        self.assertEqual([len(c[2]["params"]["ids[albums]"].split(",")) for c in posts], [25, 5])


class SpotifyClientTest(unittest.TestCase):
    def client(self, routes, expires_in=3600):
        self.http = FakeHttp(routes)
        self.persisted = []
        tokens = {"access_token": "old", "refresh_token": "r1", "expires_at": tw.time.time() + expires_in}
        self.tokens = tokens
        return tw.Spotify(self.http, "cid", tokens, lambda: self.persisted.append(dict(tokens)))

    def test_saved_albums_follow_the_pages(self):
        def item(sid):
            return {"album": {"id": sid, "name": sid, "artists": [{"name": "A"}]}}

        pages = {0: {"items": [item("a"), item("b")], "next": "x"}, 2: {"items": [item("c")], "next": None}}
        client = self.client({("GET", tw.SPOTIFY_API + "/me/albums"): lambda kw: pages[kw["params"]["offset"]]})
        self.assertEqual(sorted(client.saved_albums()), ["a", "b", "c"])

    def test_save_and_remove_use_uris_in_batches_of_forty(self):
        client = self.client({("PUT", tw.SPOTIFY_API + "/me/library"): {},
                              ("DELETE", tw.SPOTIFY_API + "/me/library"): {}})
        ids = [f"id{i}" for i in range(45)]
        client.save(ids)
        client.remove(ids[:3])
        put = [c[2]["params"]["uris"] for c in self.http.calls if c[0] == "PUT"]
        self.assertEqual([len(u.split(",")) for u in put], [40, 5])
        self.assertTrue(put[0].startswith("spotify:album:id0,spotify:album:id1"))
        delete = [c for c in self.http.calls if c[0] == "DELETE"]
        self.assertEqual(delete[0][2]["params"]["uris"], "spotify:album:id0,spotify:album:id1,spotify:album:id2")

    def test_find_stops_at_the_upc_hit(self):
        hit = {"albums": {"items": [{"id": "s5", "name": "X", "artists": [{"name": "Y"}]}]}}
        client = self.client({("GET", tw.SPOTIFY_API + "/search"): hit})
        self.assertEqual(client.find(album("a1", "X", "Y", upc="886449464326")).service_id, "s5")
        self.assertEqual(len(self.http.calls), 1)
        self.assertEqual(self.http.calls[0][2]["params"]["q"], "upc:886449464326")

    def test_find_by_name_checks_the_candidates(self):
        items = [{"id": "s1", "name": "Discovery Live", "artists": [{"name": "Daft Punk"}]},
                 {"id": "s2", "name": "Discovery", "artists": [{"name": "Daft Punk"}]}]
        client = self.client({("GET", tw.SPOTIFY_API + "/search"): {"albums": {"items": items}}})
        self.assertEqual(client.find(album("a1", 'Discovery', "Daft Punk")).service_id, "s2")

    def test_expired_token_is_refreshed_and_stored(self):
        refresh = {"access_token": "new", "expires_in": 3600}
        client = self.client({("POST", tw.SPOTIFY_ACCOUNTS + "/api/token"): refresh,
                              ("GET", tw.SPOTIFY_API + "/me/albums"): {"items": [], "next": None}},
                             expires_in=-10)
        client.saved_albums()
        form = self.http.calls[0][2]["data"]
        self.assertEqual((form["grant_type"], form["refresh_token"], form["client_id"]), ("refresh_token", "r1", "cid"))
        self.assertEqual(self.http.calls[1][2]["headers"], {"Authorization": "Bearer new"})
        self.assertEqual(self.persisted[0]["access_token"], "new")
        self.assertEqual(self.persisted[0]["refresh_token"], "r1")


if __name__ == "__main__":
    unittest.main()
