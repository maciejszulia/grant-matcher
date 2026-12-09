from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from grant_matcher import collector, matcher, server

GRANTS = [
    {"url": "https://a.example/pv#sb-0123456789ab", "source": "A", "llm_status": "imported", "title": "Fotowoltaika dla MŚP",
     "beneficiary": "mikro, małe i średnie przedsiębiorstwa", "summary": "Panele fotowoltaiczne, województwo warmińsko-mazurskie",
     "deadline": "2027-01-31"},
    {"url": "https://a.example/pv-rolnik", "source": "A", "llm_status": "ok", "title": "Fotowoltaika w gospodarstwie",
     "beneficiary": "rolnicy", "summary": "Instalacje fotowoltaiczne", "deadline": None},
    {"url": "https://a.example/pv-pomorze", "source": "A", "llm_status": "ok", "title": "Fotowoltaika kujawsko-pomorskie",
     "beneficiary": "przedsiębiorcy", "summary": "Tylko województwo kujawsko-pomorskie", "deadline": None},
    {"url": "https://a.example/pv-closed", "source": "A", "llm_status": "ok", "title": "Fotowoltaika zamknięta",
     "beneficiary": "przedsiębiorcy", "deadline": "2020-01-01"},
    {"url": "sb:research/01#abc", "source": "B", "llm_status": "imported", "title": "Fotowoltaika bez strony",
     "beneficiary": "", "deadline": None},
    {"url": "https://a.example/broken", "source": "A", "llm_status": "fetch_error", "title": "Fotowoltaika błąd"},
]
PROFILE = {"industry": "fotowoltaika", "legal_form": "jdg", "voivodeship": "warmińsko-mazurskie"}


def make_db(tmp: str) -> Path:
    path = Path(tmp) / "grants.db"
    db = collector.open_db(path)
    for grant in GRANTS:
        collector.store_item(db, grant)
    db.close()
    return path


class ValidateTest(unittest.TestCase):
    def test_rejects_bad_profiles_with_a_message(self) -> None:
        for raw, message in [
            ([], "JSON object"), ({}, "at least one"), ({"industry": 5}, "string"),
            ({"industry": "x", "legal_form": "bank"}, "legal_form"), ({"industry": "x", "voivodeship": "bawaria"}, "voivodeship"),
            ({"industry": "x", "limit": 0}, "limit"), ({"industry": "x", "limit": True}, "limit"),
            ({"keywords": "pv"}, "list of strings"),
        ]:
            with self.subTest(raw=raw), self.assertRaisesRegex(matcher.ProfileError, message):
                matcher.validate_profile(raw)

    def test_region_stems_do_not_match_inside_longer_names(self) -> None:
        self.assertFalse(matcher.REGION_PATTERNS["pomorskie"].search("województwo kujawsko-pomorskie"))
        self.assertFalse(matcher.REGION_PATTERNS["śląskie"].search("dolnośląskie"))
        self.assertTrue(matcher.REGION_PATTERNS["pomorskie"].search("Pomorskie i Gdańsk"))


class MatchTest(unittest.TestCase):
    def test_ranks_open_grants_for_the_profile(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            results = matcher.run(make_db(tmp), PROFILE)
        titles = [r["title"] for r in results]
        # other voivodeship, closed and failed grants are dropped
        self.assertEqual(titles, ["Fotowoltaika dla MŚP", "Fotowoltaika bez strony", "Fotowoltaika w gospodarstwie"])
        best, no_page, farmer = results
        self.assertEqual(best["score"], 100)  # 60 text + 15 region + 25 beneficiary
        self.assertEqual(best["url"], "https://a.example/pv")  # research fragment stripped
        self.assertIsNone(no_page["url"])
        self.assertEqual(farmer["score"], 55)  # 60 + 10 national - 15 other beneficiary
        self.assertIn("beneficjent: inny typ podmiotu, sprawdź regulamin", farmer["reasons"])

    def test_no_terms_hit_gives_empty_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(matcher.run(make_db(tmp), {"industry": "kosmonautyka"}), [])

    def test_rerank_keeps_rule_score_when_model_fails(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            config = collector.LlmConfig("http://127.0.0.1:9/v1", "m", None)  # nothing listens on port 9
            results = matcher.run(make_db(tmp), {**PROFILE, "rerank": True}, config)
        self.assertEqual(results[0]["score"], 100)
        self.assertTrue(results[0]["reasons"][-1].startswith("model: brak oceny"))


class ServerTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(make_db(tmp.name), "k3y"))
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"

    def call(self, path: str, body: bytes | None = None, key: str | None = "k3y") -> tuple[int, dict]:
        headers = {"Content-Type": "application/json"}
        if key:
            headers["Authorization"] = f"Bearer {key}"
        request = urllib.request.Request(self.base + path, data=body, headers=headers, method="POST" if body is not None else "GET")
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            with error:
                return error.code, json.loads(error.read())

    def test_health_auth_validation_and_match(self) -> None:
        self.assertEqual(self.call("/health"), (200, {"ok": True, "grants": len(GRANTS)}))
        self.assertEqual(self.call("/api/match", b"{}", key=None)[0], 401)
        self.assertEqual(self.call("/api/match", b"{}", key="wrong")[0], 401)
        self.assertEqual(self.call("/api/match", b"not json")[0], 400)
        status, body = self.call("/api/match", b"{}")
        self.assertEqual((status, body["error"]), (400, "give at least one of: industry, investments, keywords"))
        self.assertEqual(self.call("/api/match", b" " * (server.MAX_BODY_BYTES + 1))[0], 413)
        status, body = self.call("/api/match", json.dumps(PROFILE).encode())
        self.assertEqual((status, body["count"], body["results"][0]["score"]), (200, 3, 100))


if __name__ == "__main__":
    unittest.main()
