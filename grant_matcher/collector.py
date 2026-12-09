#!/usr/bin/env python3
"""Grant collector: builds the grants database that matcher.py ranks for each company.

Fetches announcement lists from the sources in grant-sources.json, keeps only
links that are new in the grants database, asks an OpenAI-compatible model to
extract the facts of each new page (funder, beneficiary, amount, deadline, tags)
and stores them in a SQLite database with an FTS5 index.

  python -m grant_matcher.collector                 one collection run (run it daily, e.g. from cron)
  python -m grant_matcher.collector --load-seed     load data/grants.jsonl into an empty database, no network
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

USER_AGENT = "grant-matcher/0.1"
HOST_DELAY_SECONDS = 2.0
FETCH_TIMEOUT_SECONDS = 30
MAX_PAGE_BYTES = 3_000_000
MAX_BODY_CHARS = 6_000
DEFAULT_MAX_NEW_PER_SOURCE = 15
LLM_TIMEOUT_SECONDS = 900
DEFAULT_LLM_BASE_URL = "http://127.0.0.1:8091/v1"
LLAMA_SERVER = os.environ.get("GRANTS_LLAMA_SERVER") or "llama-server"
LLAMA_THREADS = os.environ.get("GRANTS_LLAMA_THREADS") or "4"
SOURCES_FILE = Path(__file__).with_name("grant-sources.json")
SEED_FILE = Path(__file__).resolve().parent.parent / "data" / "grants.jsonl"

RESULT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "relevant": {"type": "integer", "minimum": 0, "maximum": 100},
        "title": {"type": "string"},
        "funder": {"type": "string"},
        "beneficiary": {"type": "string"},
        "amount_text": {"type": "string"},
        "deadline": {"type": ["string", "null"]},
        "tags": {"type": "array", "items": {"type": "string"}},
        "summary": {"type": "string"},
    },
    "required": ["relevant", "title", "funder", "beneficiary", "amount_text", "deadline", "tags", "summary"],
    "additionalProperties": False,
}

SKIPPED_EXTENSIONS = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".zip", ".jpg", ".png")
TRACKING_PARAMS = re.compile(r"^(utm_|fbclid$|gclid$)")
ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def log(message: str) -> None:
    print(f"[collector] {message}", file=sys.stderr, flush=True)


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_db_path() -> Path:
    return Path(os.environ.get("GRANTS_DB") or Path(__file__).resolve().parent.parent / "data" / "grants.db")


def normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower()
    if host.startswith("www.funduszeeuropejskie."):
        host = host[4:]  # the www host redirects to the bare one
    netloc = host if parts.port in (None, 80, 443) else f"{host}:{parts.port}"
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not TRACKING_PARAMS.match(k)])
    path = parts.path.rstrip("/") or "/"
    return urlunsplit((parts.scheme.lower(), netloc, path, query, ""))


class LinkParser(HTMLParser):
    """Collects (href, text). With `container`, only links inside an element whose class contains it."""

    def __init__(self, container: str | None) -> None:
        super().__init__(convert_charrefs=True)
        self.container = container
        self.container_tag: str | None = None
        self.depth = 0
        self.href: str | None = None
        self.text: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        values = dict(attrs)
        if self.container:
            if self.container_tag is None:
                if self.container in (values.get("class") or "").split():
                    self.container_tag, self.depth = tag, 1
            elif tag == self.container_tag:
                self.depth += 1
        if tag == "a" and (self.container is None or self.container_tag is not None):
            self.href, self.text = values.get("href"), []

    def handle_endtag(self, tag: str) -> None:
        if tag == "a" and self.href:
            self.links.append((self.href, " ".join("".join(self.text).split())))
            self.href = None
        if self.container_tag == tag:
            self.depth -= 1
            if self.depth == 0:
                self.container_tag = None

    def handle_data(self, data: str) -> None:
        if self.href is not None:
            self.text.append(data)


def extract_links(html: str, base_url: str, link_pattern: str, container: str | None = None) -> list[tuple[str, str]]:
    """Return unique (normalized_url, link_text) pairs that match the source pattern."""
    parser = LinkParser(container)
    parser.feed(html)
    pattern = re.compile(link_pattern)
    found: dict[str, str] = {}
    for href, text in parser.links:
        url = normalize_url(urljoin(base_url, href))
        if not pattern.search(url) or urlsplit(url).path.lower().endswith(SKIPPED_EXTENSIONS):
            continue
        if len(text) > len(found.get(url, "")):
            found[url] = text
        else:
            found.setdefault(url, text)
    return list(found.items())


class TextParser(HTMLParser):
    SKIP = {"script", "style", "noscript", "nav", "header", "footer", "aside", "form", "svg", "template"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.skip_depth = 0
        self.in_title = False
        self.title = ""
        self.h1 = ""
        self.in_h1 = False
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self.SKIP:
            self.skip_depth += 1
        self.in_title = self.in_title or tag == "title"
        self.in_h1 = self.in_h1 or (tag == "h1" and not self.h1)

    def handle_endtag(self, tag: str) -> None:
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        if tag == "title":
            self.in_title = False
        if tag == "h1":
            self.in_h1 = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title += data
        if self.in_h1:
            self.h1 += data
        if not self.skip_depth:
            self.parts.append(data)


def page_text(html: str) -> tuple[str, str]:
    """Return (title, visible text truncated to MAX_BODY_CHARS)."""
    parser = TextParser()
    parser.feed(html)
    title = " ".join((parser.h1 or parser.title).split())
    return title, " ".join(" ".join(parser.parts).split())[:MAX_BODY_CHARS]


class Fetcher:
    """HTTP GET with a per-host delay so no host sees more than 1 request per HOST_DELAY_SECONDS."""

    def __init__(self, delay: float = HOST_DELAY_SECONDS, sleep: Callable[[float], None] = time.sleep) -> None:
        self.delay = delay
        self.sleep = sleep
        self.last_request: dict[str, float] = {}

    def get(self, url: str) -> str:
        host = urlsplit(url).hostname or ""
        wait = self.last_request.get(host, -1e9) + self.delay - time.monotonic()
        if wait > 0:
            self.sleep(wait)
        self.last_request[host] = time.monotonic()
        request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "text/html"})
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_PAGE_BYTES + 1)
            if len(raw) > MAX_PAGE_BYTES:
                raise ValueError(f"page larger than {MAX_PAGE_BYTES} bytes")
            charset = response.headers.get_content_charset() or "utf-8"
        return raw.decode(charset, errors="replace")


# ---------------------------------------------------------------- database


SCHEMA = """
CREATE TABLE IF NOT EXISTS grants (
  id INTEGER PRIMARY KEY,
  url TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  relevant INTEGER,
  title TEXT NOT NULL DEFAULT '',
  funder TEXT NOT NULL DEFAULT '',
  beneficiary TEXT NOT NULL DEFAULT '',
  amount_text TEXT NOT NULL DEFAULT '',
  deadline TEXT,
  tags TEXT NOT NULL DEFAULT '[]',
  summary TEXT NOT NULL DEFAULT '',
  body_text TEXT NOT NULL DEFAULT '',
  first_seen TEXT NOT NULL,
  last_seen TEXT NOT NULL,
  llm_model TEXT,
  llm_status TEXT NOT NULL
);
CREATE VIRTUAL TABLE IF NOT EXISTS grants_fts USING fts5(
  title, funder, beneficiary, tags, summary, body_text,
  content='grants', content_rowid='id',
  tokenize='unicode61 remove_diacritics 2'
);
CREATE TRIGGER IF NOT EXISTS grants_ai AFTER INSERT ON grants BEGIN
  INSERT INTO grants_fts(rowid, title, funder, beneficiary, tags, summary, body_text)
  VALUES (new.id, new.title, new.funder, new.beneficiary, new.tags, new.summary, new.body_text);
END;
CREATE TRIGGER IF NOT EXISTS grants_ad AFTER DELETE ON grants BEGIN
  INSERT INTO grants_fts(grants_fts, rowid, title, funder, beneficiary, tags, summary, body_text)
  VALUES ('delete', old.id, old.title, old.funder, old.beneficiary, old.tags, old.summary, old.body_text);
END;
CREATE TRIGGER IF NOT EXISTS grants_au AFTER UPDATE ON grants BEGIN
  INSERT INTO grants_fts(grants_fts, rowid, title, funder, beneficiary, tags, summary, body_text)
  VALUES ('delete', old.id, old.title, old.funder, old.beneficiary, old.tags, old.summary, old.body_text);
  INSERT INTO grants_fts(rowid, title, funder, beneficiary, tags, summary, body_text)
  VALUES (new.id, new.title, new.funder, new.beneficiary, new.tags, new.summary, new.body_text);
END;
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY,
  started_at TEXT NOT NULL,
  finished_at TEXT,
  new_items INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  error_text TEXT NOT NULL DEFAULT '',
  llm_model TEXT
);
"""


def open_db(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript(SCHEMA)
    # Added with the SB research import; NULL for scraped items.
    if "verification" not in {row[1] for row in db.execute("PRAGMA table_info(grants)")}:
        db.execute("ALTER TABLE grants ADD COLUMN verification TEXT")
        db.commit()
    return db


def known_urls(db: sqlite3.Connection, urls: list[str]) -> set[str]:
    if not urls:
        return set()
    marks = ",".join("?" * len(urls))
    return {row[0] for row in db.execute(f"SELECT url FROM grants WHERE url IN ({marks})", urls)}


def insert_item(db: sqlite3.Connection, item: dict[str, Any]) -> None:
    """Insert without committing; a URL that is already stored only gets a new last_seen."""
    seen = now_iso()
    db.execute(
        """INSERT INTO grants (url, source, relevant, title, funder, beneficiary, amount_text, deadline,
                               tags, summary, body_text, first_seen, last_seen, llm_model, llm_status, verification)
           VALUES (:url, :source, :relevant, :title, :funder, :beneficiary, :amount_text, :deadline,
                   :tags, :summary, :body_text, :seen, :seen, :llm_model, :llm_status, :verification)
           ON CONFLICT(url) DO UPDATE SET last_seen = excluded.last_seen""",
        {
            "relevant": None, "title": "", "funder": "", "beneficiary": "", "amount_text": "", "deadline": None,
            "summary": "", "body_text": "", "llm_model": None, "verification": None,
            **item,
            "tags": json.dumps(item.get("tags") or [], ensure_ascii=False),
            "seen": seen,
        },
    )


def store_item(db: sqlite3.Connection, item: dict[str, Any]) -> None:
    insert_item(db, item)
    db.commit()


def search(db: sqlite3.Connection, match: str) -> list[str]:
    """Test helper mirroring the API query: return URLs matching an FTS5 expression."""
    return [row[0] for row in db.execute(
        "SELECT g.url FROM grants_fts JOIN grants g ON g.id = grants_fts.rowid WHERE grants_fts MATCH ? ORDER BY g.id",
        (match,),
    )]


# --------------------------------------------------------------------- LLM


class LlmConfig:
    def __init__(self, base_url: str, model: str, api_key: str | None) -> None:
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.api_key = api_key

    @classmethod
    def from_env(cls) -> "LlmConfig":
        key_file = os.environ.get("GRANTS_LLM_API_KEY_FILE")
        api_key = Path(key_file).read_text(encoding="utf-8").strip() if key_file else None
        return cls(
            os.environ.get("GRANTS_LLM_BASE_URL") or DEFAULT_LLM_BASE_URL,
            os.environ.get("GRANTS_LLM_MODEL") or "local",
            api_key or None,
        )

    @property
    def is_local(self) -> bool:
        return urlsplit(self.base_url).hostname in ("127.0.0.1", "localhost", "::1")


def build_messages(title: str, url: str, text: str, today: str) -> list[dict[str, str]]:
    system = (
        "Jesteś asystentem, który czyta ogłoszenia o dotacjach, naborach i programach wsparcia "
        "dla firm, rolników, organizacji i osób w Polsce.\n"
        f"Dzisiejsza data: {today}.\n"
        "Odpowiedz wyłącznie obiektem JSON z polami: relevant (liczba 0–100: jak bardzo strona opisuje "
        "nabór albo program wsparcia, o który można dziś złożyć wniosek; 0 gdy to nie jest nabór ani "
        "dotacja, np. komunikat, wyniki albo artykuł), title, "
        "funder (kto daje pieniądze), beneficiary (kto może składać wnioski), amount_text (kwota lub "
        "poziom dofinansowania, pusty gdy brak), deadline (termin składania wniosków RRRR-MM-DD albo "
        "null), tags (lista krótkich słów kluczowych po polsku), summary (po polsku, najwyżej 2 zdania).\n"
        "Podawaj tylko fakty z tekstu strony. Gdy tekst nie podaje kwoty, terminu albo beneficjenta, "
        "zostaw pole puste (deadline: null). Gdy tekst strony jest pusty lub zawiera tylko menu, "
        "ustaw relevant najwyżej 20."
    )
    user = f"Tytuł: {title}\nURL: {url}\nTekst strony:\n{text[:MAX_BODY_CHARS]}"
    return [{"role": "system", "content": system}, {"role": "user", "content": user}]


def post_json(url: str, payload: dict[str, Any], api_key: str | None) -> dict[str, Any]:
    headers = {"Content-Type": "application/json", "User-Agent": USER_AGENT}
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    request = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST")
    with urllib.request.urlopen(request, timeout=LLM_TIMEOUT_SECONDS) as response:
        return json.loads(response.read().decode("utf-8"))


def chat(config: LlmConfig, messages: list[dict[str, str]],
         schema: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
    """Return (message content, raw response). Falls back to plain text if response_format is rejected."""
    payload: dict[str, Any] = {
        "model": config.model,
        "messages": messages,
        "temperature": 0,
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "grant", "strict": True, "schema": schema or RESULT_SCHEMA},
        },
    }
    if config.is_local:
        payload["chat_template_kwargs"] = {"enable_thinking": False}
    url = f"{config.base_url}/chat/completions"
    try:
        data = post_json(url, payload, config.api_key)
    except urllib.error.HTTPError as error:
        error.close()
        if error.code not in (400, 422):
            raise
        payload.pop("response_format")
        data = post_json(url, payload, config.api_key)
    timings = data.get("timings")  # llama-server only
    if isinstance(timings, dict):
        log(f"model: prompt {timings.get('prompt_n')} tok at {timings.get('prompt_per_second', 0):.1f} tok/s, "
            f"output {timings.get('predicted_n')} tok at {timings.get('predicted_per_second', 0):.1f} tok/s")
    return str(data["choices"][0]["message"].get("content") or ""), data


def parse_result(content: str) -> dict[str, Any]:
    """Extract and validate the model JSON; raise ValueError when it is unusable."""
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("no JSON object in model output")
    data = json.loads(content[start:end + 1])
    if not isinstance(data, dict):
        raise ValueError("model output is not an object")
    relevant = data.get("relevant")
    if isinstance(relevant, bool) or not isinstance(relevant, (int, float)) or not 0 <= relevant <= 100:
        raise ValueError("relevant must be a number 0-100")
    deadline = data.get("deadline")
    if not (isinstance(deadline, str) and ISO_DATE.match(deadline)):
        deadline = None
    tags = data.get("tags")
    text = lambda key, limit: str(data.get(key) or "").strip()[:limit]  # noqa: E731
    return {
        "relevant": int(round(relevant)),
        "title": text("title", 300),
        "funder": text("funder", 200),
        "beneficiary": text("beneficiary", 300),
        "amount_text": text("amount_text", 200),
        "deadline": deadline,
        "tags": [str(tag).strip()[:40] for tag in tags if str(tag).strip()][:10] if isinstance(tags, list) else [],
        "summary": text("summary", 500),
    }


class LocalLlamaServer:
    """Starts llama-server for the run when the local endpoint is down; stops it afterwards."""

    def __init__(self, config: LlmConfig) -> None:
        self.config = config
        self.process: subprocess.Popen[bytes] | None = None

    def is_up(self) -> bool:
        try:
            with urllib.request.urlopen(f"{self.config.base_url}/models", timeout=5):
                return True
        except (OSError, ValueError):
            return False

    def __enter__(self) -> "LocalLlamaServer":
        if not self.config.is_local or self.is_up():
            return self
        parts = urlsplit(self.config.base_url)
        model_path = os.environ.get("GRANTS_LLAMA_MODEL_PATH")
        if not model_path:
            raise RuntimeError(f"model endpoint {self.config.base_url} is down and GRANTS_LLAMA_MODEL_PATH is not set")
        log(f"starting llama-server on port {parts.port}")
        self.process = subprocess.Popen(
            [LLAMA_SERVER, "-m", model_path, "--host", parts.hostname or "127.0.0.1", "--port", str(parts.port or 80),
             "-c", "8192", "-t", LLAMA_THREADS, "-ngl", "0", "-np", "1", "--reasoning", "off"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        )
        for _ in range(180):
            if self.process.poll() is not None:
                raise RuntimeError(f"llama-server exited with code {self.process.returncode}")
            if self.is_up():
                return self
            time.sleep(1)
        self.__exit__(None, None, None)
        raise RuntimeError("llama-server did not start within 180 s")

    def __exit__(self, *_exc: object) -> None:
        if self.process and self.process.poll() is None:
            self.process.terminate()
            try:
                self.process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                self.process.kill()
                self.process.wait()
            log("stopped llama-server")


# -------------------------------------------------------------------- seed

SEED_FIELDS = ("url", "source", "relevant", "title", "funder", "beneficiary", "amount_text", "deadline",
               "tags", "summary", "body_text", "llm_model", "llm_status", "verification")


def load_seed(db_path: Path, seed_path: Path) -> int:
    """Insert every seed row that is not in the database yet (by URL); return the number of grants stored."""
    db = open_db(db_path)
    try:
        with db:
            for line in seed_path.read_text(encoding="utf-8").splitlines():
                if line.strip():
                    row = json.loads(line)
                    insert_item(db, {key: row.get(key) for key in SEED_FIELDS if key in row})
        return db.execute("SELECT COUNT(*) FROM grants").fetchone()[0]
    finally:
        db.close()


def dump_seed(db_path: Path, seed_path: Path) -> int:
    """Write every grant as 1 JSON line, sorted by URL so a diff shows only real changes."""
    db = sqlite3.connect(db_path)
    db.row_factory = sqlite3.Row
    try:
        rows = db.execute(f"SELECT {', '.join(SEED_FIELDS)} FROM grants ORDER BY url").fetchall()
    finally:
        db.close()
    with seed_path.open("w", encoding="utf-8") as out:
        for row in rows:
            item = dict(row)
            item["tags"] = json.loads(item["tags"] or "[]")
            out.write(json.dumps(item, ensure_ascii=False) + "\n")
    return len(rows)


# --------------------------------------------------------------------- run


def collect_candidates(fetcher: Fetcher, db: sqlite3.Connection, sources: list[dict[str, Any]], max_new: int,
                       errors: list[str]) -> list[dict[str, str]]:
    candidates: list[dict[str, str]] = []
    for source in sources:
        try:
            links = extract_links(fetcher.get(source["url"]), source["url"], source["link_pattern"], source.get("container"))
        except Exception as error:  # one broken source must not stop the run
            errors.append(f"{source['name']}: {type(error).__name__}: {error}")
            continue
        # ponytail: every stored URL counts as known, so fetch/model errors are never retried;
        # add a retry counter on llm_status != 'ok' if errors turn out to be transient.
        known = known_urls(db, [url for url, _ in links])
        if known:
            marks = ",".join("?" * len(known))
            db.execute(f"UPDATE grants SET last_seen = ? WHERE url IN ({marks})", [now_iso(), *known])
            db.commit()
        fresh = [(url, text) for url, text in links if url not in known][:max_new]
        log(f"{source['name']}: {len(links)} links, {len(known)} known, {len(fresh)} new to rate")
        candidates += [{"url": url, "link_text": text, "source": source["name"]} for url, text in fresh]
    return candidates


def rate_candidate(fetcher: Fetcher, config: LlmConfig, candidate: dict[str, str], today: str) -> dict[str, Any]:
    item: dict[str, Any] = {"url": candidate["url"], "source": candidate["source"], "title": candidate["link_text"]}
    try:
        page_title, body = page_text(fetcher.get(candidate["url"]))
    except Exception as error:
        return {**item, "llm_status": "fetch_error", "summary": f"{type(error).__name__}: {error}"[:300]}
    title = page_title or candidate["link_text"]
    item.update(title=title, body_text=body, llm_model=config.model)
    try:
        content, _raw = chat(config, build_messages(title, candidate["url"], body, today))
        result = parse_result(content)
    except (ValueError, KeyError, IndexError, TypeError) as error:
        return {**item, "llm_status": "error", "summary": f"invalid model output: {error}"[:300]}
    return {**item, **result, "title": result["title"] or title, "llm_status": "ok"}


def run(db_path: Path, sources_path: Path, max_new: int, fetcher: Fetcher | None = None,
        config: LlmConfig | None = None) -> dict[str, Any]:
    fetcher = fetcher or Fetcher()
    config = config or LlmConfig.from_env()
    sources = json.loads(sources_path.read_text(encoding="utf-8"))["sources"]
    db = open_db(db_path)
    run_id = db.execute("INSERT INTO runs (started_at, llm_model) VALUES (?, ?)", (now_iso(), config.model)).lastrowid
    db.commit()
    errors: list[str] = []
    new_items = 0
    try:
        candidates = collect_candidates(fetcher, db, sources, max_new, errors)
        if candidates:
            with LocalLlamaServer(config):
                today = date.today().isoformat()
                for candidate in candidates:
                    started = time.monotonic()
                    try:
                        item = rate_candidate(fetcher, config, candidate, today)
                    except Exception as error:  # e.g. model endpoint down mid-run: record and keep going
                        item = {"url": candidate["url"], "source": candidate["source"], "title": candidate["link_text"],
                                "llm_status": "error", "summary": f"{type(error).__name__}: {error}"[:300]}
                    store_item(db, item)
                    new_items += 1
                    if item["llm_status"] != "ok":
                        errors.append(f"{candidate['url']}: {item['llm_status']}")
                    log(f"{item['llm_status']} relevant={item.get('relevant')} {time.monotonic() - started:.0f}s {candidate['url']}")
    except Exception as error:
        errors.append(f"run: {type(error).__name__}: {error}")
    finally:
        db.execute(
            "UPDATE runs SET finished_at = ?, new_items = ?, errors = ?, error_text = ? WHERE id = ?",
            (now_iso(), new_items, len(errors), "\n".join(errors)[:4000], run_id),
        )
        db.commit()
        db.close()
    return {"new_items": new_items, "errors": errors}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, default=default_db_path())
    parser.add_argument("--sources", type=Path, default=SOURCES_FILE)
    parser.add_argument("--max-new", type=int, default=DEFAULT_MAX_NEW_PER_SOURCE,
                        help="maximum new items rated per source in one run")
    parser.add_argument("--load-seed", type=Path, nargs="?", const=SEED_FILE, metavar="FILE",
                        help="load grants from a JSONL seed file (no model, no network) and exit")
    parser.add_argument("--dump-seed", type=Path, nargs="?", const=SEED_FILE, metavar="FILE",
                        help="write the database to a JSONL seed file and exit")
    args = parser.parse_args()
    if args.load_seed:
        log(f"database holds {load_seed(args.db, args.load_seed)} grants")
        return 0
    if args.dump_seed:
        log(f"wrote {dump_seed(args.db, args.dump_seed)} grants to {args.dump_seed}")
        return 0
    if args.max_new < 1:
        parser.error("--max-new must be at least 1")
    result = run(args.db, args.sources, args.max_new)
    log(f"done: {result['new_items']} new items, {len(result['errors'])} errors")
    for error in result["errors"]:
        log(f"error: {error}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
