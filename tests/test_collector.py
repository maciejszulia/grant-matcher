from __future__ import annotations

import importlib.util
import io
import json
import tempfile
import threading
import unittest
import unittest.mock
from contextlib import redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MODULE_PATH = Path(__file__).resolve().parent.parent / "grant_matcher" / "collector.py"
SPEC = importlib.util.spec_from_file_location("collector", MODULE_PATH)
assert SPEC and SPEC.loader
gf = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gf)

VALID_RESULT = {
    "relevant": 82,
    "title": "Przydomowe oczyszczalnie ścieków",
    "funder": "WFOŚiGW w Olsztynie",
    "beneficiary": "Osoby fizyczne i rolnicy",
    "amount_text": "do 50% kosztów",
    "deadline": "2027-03-31",
    "tags": ["oczyszczalnia", "ścieki"],
    "summary": "Dotacja na przydomowe oczyszczalnie. Wnioski do marca 2027.",
}


class StubServer:
    """Serves HTML pages and an OpenAI-style /v1/chat/completions endpoint; records every request."""

    def __init__(self, pages: dict[str, str], replies: list[Any], reject_response_format: bool = False) -> None:
        self.pages = pages
        self.replies = list(replies)
        self.reject_response_format = reject_response_format
        self.requests: list[dict[str, Any]] = []
        stub = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *_args: object) -> None:
                pass

            def send(self, code: int, body: str, content_type: str) -> None:
                data = body.encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                stub.requests.append({"method": "GET", "path": self.path, "headers": dict(self.headers)})
                if self.path == "/v1/models":
                    self.send(200, '{"data": []}', "application/json")
                elif self.path in stub.pages:
                    self.send(200, stub.pages[self.path], "text/html; charset=utf-8")
                else:
                    self.send(404, "not found", "text/plain")

            def do_POST(self) -> None:
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                stub.requests.append({"method": "POST", "path": self.path, "headers": dict(self.headers), "body": body})
                if stub.reject_response_format and "response_format" in body:
                    self.send(400, '{"error": "response_format not supported"}', "application/json")
                    return
                reply = stub.replies.pop(0)
                content = reply if isinstance(reply, str) else json.dumps(reply, ensure_ascii=False)
                self.send(200, json.dumps({"choices": [{"message": {"role": "assistant", "content": content}}]}),
                          "application/json")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def posts(self) -> list[dict[str, Any]]:
        return [request for request in self.requests if request["method"] == "POST"]


class LinkParserTest(unittest.TestCase):
    def test_keeps_matching_content_links_and_drops_navigation(self) -> None:
        html = """
        <nav><a href="/web/fund/kontakt">Kontakt</a></nav>
        <div class="art-prev"><ul>
          <li><div class="title"><a href="/web/fund/nabor-na-oczyszczalnie#top">Nabór na oczyszczalnie</a></div></li>
          <li><div class="title"><a href="https://www.example.gov/web/fund/nabor-na-oczyszczalnie/?utm_source=x">Nabór</a></div></li>
          <li><div class="title"><a href="/web/fund/regulamin.pdf">Regulamin</a></div></li>
          <li><div class="title"><a href="https://other.example/web/fund/obce">Obcy host</a></div></li>
        </ul></div>
        <footer><div class="links"><a href="/web/fund/polityka-prywatnosci">Polityka</a></div></footer>
        """
        links = gf.extract_links(html, "https://www.example.gov/web/fund", r"^https://www\.example\.gov/web/fund/", "title")
        self.assertEqual(links, [("https://www.example.gov/web/fund/nabor-na-oczyszczalnie", "Nabór na oczyszczalnie")])

    def test_without_container_pattern_alone_filters(self) -> None:
        html = '<a href="/2026/12/01/dotacja-oze/">Dotacja OZE</a><a href="/aktualnosci/page/2/">2</a>'
        links = gf.extract_links(html, "https://fund.example/aktualnosci/", r"/\d{4}/\d{2}/\d{2}/")
        self.assertEqual(links, [("https://fund.example/2026/12/01/dotacja-oze", "Dotacja OZE")])

    def test_normalize_url(self) -> None:
        self.assertEqual(gf.normalize_url("HTTPS://Example.ORG:443/a/b/?utm_medium=x&id=3#frag"), "https://example.org/a/b?id=3")
        self.assertEqual(gf.normalize_url("https://www.funduszeeuropejskie.gov.pl/nabory/"), "https://funduszeeuropejskie.gov.pl/nabory")

    def test_page_text_skips_scripts_and_navigation(self) -> None:
        title, text = gf.page_text("<title>T</title><nav>Menu</nav><h1>Nabór OZE</h1><script>x()</script><p>Treść &amp; więcej</p>")
        self.assertEqual(title, "Nabór OZE")
        self.assertEqual(text, "T Nabór OZE Treść & więcej")


class DatabaseTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = gf.open_db(Path(self.tmp.name) / "grants.db")

    def tearDown(self) -> None:
        self.db.close()
        self.tmp.cleanup()

    def test_fts_matches_polish_inflection_prefix_and_ignores_diacritics(self) -> None:
        gf.store_item(self.db, {"url": "https://a/1", "source": "A", "llm_status": "ok", **VALID_RESULT})
        gf.store_item(self.db, {"url": "https://a/2", "source": "A", "llm_status": "ok", "title": "Pompy ciepła"})
        self.assertEqual(gf.search(self.db, '"oczyszczaln"*'), ["https://a/1"])
        self.assertEqual(gf.search(self.db, '"sciekow"*'), ["https://a/1"])
        self.assertEqual(gf.search(self.db, '"ciepła"*'), ["https://a/2"])
        # unicode61 does not fold "ł" (no Unicode decomposition), so "ciepla" does not match "ciepła".
        self.assertEqual(gf.search(self.db, '"ciepla"*'), [])

    def test_store_is_idempotent_on_url_and_updates_index(self) -> None:
        gf.store_item(self.db, {"url": "https://a/1", "source": "A", "llm_status": "ok", **VALID_RESULT})
        gf.store_item(self.db, {"url": "https://a/1", "source": "A", "llm_status": "ok", "title": "Inny"})
        self.assertEqual(self.db.execute("SELECT COUNT(*), MAX(title) FROM grants").fetchone(), (1, VALID_RESULT["title"]))
        self.db.execute("UPDATE grants SET title = 'Zmieniony tytuł' WHERE url = 'https://a/1'")
        self.assertEqual(gf.search(self.db, '"zmieniony"*'), ["https://a/1"])
        self.assertEqual(gf.search(self.db, '"sciekow"*'), [])

    def test_collect_candidates_skips_known_urls_and_caps_new_items(self) -> None:
        class FakeFetcher:
            def get(self, _url: str) -> str:
                return "".join(f'<a href="/item/{n}">Pozycja {n}</a>' for n in range(1, 6))

        gf.store_item(self.db, {"url": "https://src.example/item/2", "source": "S", "llm_status": "ok"})
        errors: list[str] = []
        source = {"name": "S", "url": "https://src.example/", "link_pattern": r"/item/\d+$"}
        candidates = gf.collect_candidates(FakeFetcher(), self.db, [source], 3, errors)
        self.assertEqual([c["url"] for c in candidates],
                         [f"https://src.example/item/{n}" for n in (1, 3, 4)])
        self.assertEqual(errors, [])

    def test_broken_source_is_reported_and_skipped(self) -> None:
        class BrokenFetcher:
            def get(self, _url: str) -> str:
                raise OSError("connection refused")

        errors: list[str] = []
        source = {"name": "Broken", "url": "https://x/", "link_pattern": "."}
        self.assertEqual(gf.collect_candidates(BrokenFetcher(), self.db, [source], 3, errors), [])
        self.assertEqual(errors, ["Broken: OSError: connection refused"])


class FetcherTest(unittest.TestCase):
    def test_waits_between_requests_to_the_same_host_and_sends_user_agent(self) -> None:
        stub = StubServer({"/a": "A", "/b": "B"}, [])
        self.addCleanup(stub.close)
        sleeps: list[float] = []
        fetcher = gf.Fetcher(delay=2.0, sleep=sleeps.append)
        self.assertEqual(fetcher.get(f"{stub.base}/a"), "A")
        self.assertEqual(fetcher.get(f"{stub.base}/b"), "B")
        self.assertEqual(len(sleeps), 1)
        self.assertGreater(sleeps[0], 1.5)
        self.assertEqual({r["headers"]["User-Agent"] for r in stub.requests}, {"grant-matcher/0.1"})


class LlmClientTest(unittest.TestCase):
    def test_local_style_request_disables_thinking_and_sends_no_key(self) -> None:
        stub = StubServer({}, [VALID_RESULT])
        self.addCleanup(stub.close)
        config = gf.LlmConfig(f"{stub.base}/v1", "qwen-local", None)
        content, _ = gf.chat(config, gf.build_messages("T", "https://u", "tekst", "2026-12-02"))
        self.assertEqual(gf.parse_result(content)["relevant"], 82)
        [request] = stub.posts()
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertNotIn("Authorization", request["headers"])
        self.assertEqual(request["body"]["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(request["body"]["response_format"]["json_schema"]["schema"], gf.RESULT_SCHEMA)
        self.assertEqual(request["body"]["model"], "qwen-local")
        self.assertIn("2026-12-02", request["body"]["messages"][0]["content"])

    def test_openrouter_style_request_sends_bearer_key_from_file(self) -> None:
        stub = StubServer({}, [VALID_RESULT])
        self.addCleanup(stub.close)
        with tempfile.NamedTemporaryFile("w", suffix=".key", delete=False) as key_file:
            key_file.write("sk-or-test-secret\n")
        self.addCleanup(Path(key_file.name).unlink)
        env = {"GRANTS_LLM_BASE_URL": f"{stub.base}/api/v1", "GRANTS_LLM_MODEL": "qwen/qwen3-4b", "GRANTS_LLM_API_KEY_FILE": key_file.name}
        with unittest.mock.patch.dict(gf.os.environ, env):
            config = gf.LlmConfig.from_env()
        # The stub listens on loopback; pretend it is the remote OpenRouter host.
        remote = unittest.mock.patch.object(gf.LlmConfig, "is_local", new=property(lambda _self: False))
        with remote:
            gf.chat(config, gf.build_messages("T", "https://u", "tekst", "2026-12-02"))
        [request] = stub.posts()
        self.assertEqual(request["path"], "/api/v1/chat/completions")
        self.assertEqual(request["headers"]["Authorization"], "Bearer sk-or-test-secret")
        self.assertNotIn("chat_template_kwargs", request["body"])
        self.assertEqual(request["body"]["model"], "qwen/qwen3-4b")

    def test_falls_back_to_plain_text_when_response_format_is_rejected(self) -> None:
        stub = StubServer({}, ["Oto wynik:\n```json\n" + json.dumps(VALID_RESULT) + "\n```"], reject_response_format=True)
        self.addCleanup(stub.close)
        content, _ = gf.chat(gf.LlmConfig(f"{stub.base}/v1", "m", None), [{"role": "user", "content": "x"}])
        self.assertEqual(gf.parse_result(content)["deadline"], "2027-03-31")
        self.assertEqual(["response_format" in r["body"] for r in stub.posts()], [True, False])

    def test_parse_result_rejects_bad_json_and_normalizes_fields(self) -> None:
        for bad in ("brak", "{relevant: 5}", '{"relevant": "dużo"}', '{"relevant": 140}', "[1, 2]"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                gf.parse_result(bad)
        result = gf.parse_result('<think>hmm</think>{"relevant": 55.4, "deadline": "31.03.2027", "tags": "x"}')
        self.assertEqual((result["relevant"], result["deadline"], result["tags"], result["title"]), (55, None, [], ""))


class SeedTest(unittest.TestCase):
    def test_dump_then_load_round_trips_without_model_or_network(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            src, dst, seed = Path(tmp) / "a.db", Path(tmp) / "b.db", Path(tmp) / "grants.jsonl"
            db = gf.open_db(src)
            gf.store_item(db, {"url": "https://a.example/1", "source": "A", "llm_status": "ok", **VALID_RESULT})
            gf.store_item(db, {"url": "https://a.example/2", "source": "A", "llm_status": "imported", "title": "Drugi"})
            db.close()
            self.assertEqual(gf.dump_seed(src, seed), 2)
            with unittest.mock.patch.object(gf, "chat", side_effect=AssertionError("model must not be called")), \
                    unittest.mock.patch.object(gf.urllib.request, "urlopen", side_effect=AssertionError("no network")):
                self.assertEqual(gf.load_seed(dst, seed), 2)
                self.assertEqual(gf.load_seed(dst, seed), 2)  # loading twice adds no duplicates
            db = gf.sqlite3.connect(dst)
            self.addCleanup(db.close)
            self.assertEqual(db.execute("SELECT tags, deadline FROM grants WHERE url = 'https://a.example/1'").fetchone(),
                             ('["oczyszczalnia", "ścieki"]', "2027-03-31"))
            self.assertEqual(gf.search(db, '"oczyszczal"*'), ["https://a.example/1"])


class RunTest(unittest.TestCase):
    def test_run_survives_bad_model_output_records_run_and_never_logs_key(self) -> None:
        pages = {
            "/list": '<a href="/item/1">Pierwsza</a><a href="/item/2">Druga</a><a href="/item/3">Trzecia</a>',
            "/item/1": "<h1>Oczyszczalnie</h1><p>Nabór na przydomowe oczyszczalnie ścieków.</p>",
            "/item/2": "<h1>Coś</h1><p>Inny tekst.</p>",
        }
        stub = StubServer(pages, [VALID_RESULT, "to nie jest JSON"])
        self.addCleanup(stub.close)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        sources = Path(tmp.name) / "sources.json"
        sources.write_text(json.dumps({"sources": [
            {"name": "Stub", "url": f"{stub.base}/list", "link_pattern": r"/item/\d+$"},
            {"name": "Down", "url": "http://127.0.0.1:9/list", "link_pattern": "."},
        ]}), encoding="utf-8")
        db_path = Path(tmp.name) / "grants.db"
        config = gf.LlmConfig(f"{stub.base}/v1", "m", "secret-key-value")
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            result = gf.run(db_path, sources, 10, gf.Fetcher(delay=0), config)

        self.assertEqual(result["new_items"], 3)
        self.assertNotIn("secret-key-value", stderr.getvalue())
        db = gf.sqlite3.connect(db_path)
        self.addCleanup(db.close)
        rows = dict(db.execute("SELECT url, llm_status FROM grants").fetchall())
        self.assertEqual(rows, {
            f"{stub.base}/item/1": "ok",
            f"{stub.base}/item/2": "error",
            f"{stub.base}/item/3": "fetch_error",
        })
        new_items, errors, error_text = db.execute("SELECT new_items, errors, error_text FROM runs").fetchone()
        self.assertEqual((new_items, errors), (3, 3))
        self.assertIn("Down:", error_text)
        self.assertNotIn("secret-key-value", error_text)

        # Second run: every URL is already known, so the model is not asked again.
        posts_before = len(stub.posts())
        with redirect_stderr(io.StringIO()):
            second = gf.run(db_path, sources, 10, gf.Fetcher(delay=0), config)
        self.assertEqual(second["new_items"], 0)
        self.assertEqual(len(stub.posts()), posts_before)


if __name__ == "__main__":
    unittest.main()
