"""Rank open grants for one company profile.

  python -m grant_matcher.matcher profile.json [--db data/grants.db]

The score (0-100) has 3 parts, each with a reason in the output:
  text match   up to 60: how many of the profile's terms (industry, investments, keywords) the grant mentions
  beneficiary  +25 if the grant's beneficiary text names the company's legal form, -15 if it names others only
  region       +15 if the grant names the company's voivodeship, +10 if it names none (national);
               a grant that names other voivodeships only is dropped
Closed grants (deadline before today) are dropped. With rerank, a model rescores the best results.
"""
from __future__ import annotations

import argparse
import json
import re
import sqlite3
import sys
from datetime import date
from pathlib import Path
from typing import Any

from grant_matcher import collector

VOIVODESHIPS = {
    "dolnośląskie": "dolnośl", "kujawsko-pomorskie": "kujawsko-pomorsk", "lubelskie": "lubelsk",
    "lubuskie": "lubusk", "łódzkie": "łódzk", "małopolskie": "małopolsk", "mazowieckie": "mazowieck",
    "opolskie": "opolsk", "podkarpackie": "podkarpack", "podlaskie": "podlask", "pomorskie": "pomorsk",
    "śląskie": "śląsk", "świętokrzyskie": "świętokrzysk", "warmińsko-mazurskie": "warmińsko-mazursk",
    "wielkopolskie": "wielkopolsk", "zachodniopomorskie": "zachodniopomorsk",
}
# A stem must not be the tail of a longer name: "pomorsk" in "kujawsko-pomorsk", "śląsk" in "dolnośląsk".
REGION_PATTERNS = {
    name: re.compile(rf"(?<![a-ząćęłńóśźż-]){re.escape(stem)}", re.I) for name, stem in VOIVODESHIPS.items()
}
# Regional sources whose pages often name only the city or the programme, not the voivodeship.
REGION_HINTS = {"warmia.mazury": "warmińsko-mazurskie", "wfosigw.olsztyn": "warmińsko-mazurskie"}
# ponytail: cities ("w Olsztynie") are not mapped to voivodeships; add a city table if regional misses show up.

LEGAL_FORMS = {
    "jdg": ("przedsiębior", "mśp", "msp", "mikro", "firm", "działalnoś"),
    "spolka": ("przedsiębior", "mśp", "msp", "spółk", "firm"),
    "rolnik": ("rolnik", "rolni", "gospodarstw"),
    "ngo": ("organizacj", "stowarzysz", "fundacj", "pozarządow"),
    "jst": ("gmin", "samorząd", "powiat", "jst"),
    "osoba_fizyczna": ("osoby fizyczne", "osób fizycznych", "mieszkańc", "właściciel"),
}
ALL_FORM_WORDS = tuple({word for words in LEGAL_FORMS.values() for word in words})
MAX_TERMS = 30
MAX_TEXT = 300
WORD = re.compile(r"[0-9a-ząćęłńóśźż]+")


class ProfileError(ValueError):
    pass


def validate_profile(raw: Any) -> dict[str, Any]:
    """Return a clean profile or raise ProfileError with a message for the API client."""
    if not isinstance(raw, dict):
        raise ProfileError("profile must be a JSON object")

    def text(key: str) -> str:
        value = raw.get(key, "")
        if not isinstance(value, str):
            raise ProfileError(f"{key} must be a string")
        return value.strip()[:MAX_TEXT]

    def text_list(key: str) -> list[str]:
        value = raw.get(key, [])
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ProfileError(f"{key} must be a list of strings")
        return [item.strip()[:MAX_TEXT] for item in value if item.strip()][:MAX_TERMS]

    profile = {
        "name": text("name"), "industry": text("industry"), "legal_form": text("legal_form"),
        "voivodeship": text("voivodeship").lower(), "investments": text_list("investments"),
        "keywords": text_list("keywords"),
    }
    if profile["legal_form"] and profile["legal_form"] not in LEGAL_FORMS:
        raise ProfileError(f"legal_form must be one of: {', '.join(LEGAL_FORMS)}")
    if profile["voivodeship"] and profile["voivodeship"] not in VOIVODESHIPS:
        raise ProfileError(f"voivodeship must be one of: {', '.join(VOIVODESHIPS)}")
    if not (profile["industry"] or profile["investments"] or profile["keywords"]):
        raise ProfileError("give at least one of: industry, investments, keywords")
    limit = raw.get("limit", 20)
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
        raise ProfileError("limit must be an integer 1-100")
    profile["limit"] = limit
    profile["rerank"] = raw.get("rerank") is True
    return profile


def stem(word: str) -> str:
    # ponytail: crude Polish stemming by prefix; a real stemmer (e.g. Morfologik) would cut fewer false hits.
    return word[:max(4, min(len(word) - 2, 7))] if len(word) > 4 else word


def profile_terms(profile: dict[str, Any]) -> dict[str, str]:
    """Map FTS prefix term -> the profile word it came from (for the reasons)."""
    terms: dict[str, str] = {}
    for phrase in [profile["industry"], *profile["investments"], *profile["keywords"]]:
        for word in WORD.findall(phrase.lower()):
            if len(word) >= 3:
                terms.setdefault(stem(word), word)
    return dict(list(terms.items())[:MAX_TERMS])


def term_hits(db: sqlite3.Connection, terms: dict[str, str]) -> dict[int, list[str]]:
    hits: dict[int, list[str]] = {}
    for term, word in terms.items():
        quoted = '"' + term.replace('"', "") + '"*'
        for (grant_id,) in db.execute("SELECT rowid FROM grants_fts WHERE grants_fts MATCH ?", (quoted,)):
            hits.setdefault(grant_id, []).append(word)
    return hits


def public_url(url: str) -> str | None:
    if url.startswith("sb:"):
        return None  # research row without an official page
    return re.sub(r"#sb-[0-9a-f]{12}$", "", url)


def regions_named(row: sqlite3.Row) -> set[str]:
    blob = " ".join(str(row[key] or "") for key in ("title", "funder", "beneficiary", "summary", "body_text"))
    named = {name for name, pattern in REGION_PATTERNS.items() if pattern.search(blob)}
    named |= {region for hint, region in REGION_HINTS.items() if hint in row["url"]}
    return named


def score_row(row: sqlite3.Row, profile: dict[str, Any], matched: list[str], term_count: int) -> tuple[int, list[str]] | None:
    """Return (score, reasons), or None when the grant does not fit at all."""
    reasons = [f"pasuje: {', '.join(dict.fromkeys(matched))}"]
    score = 60 * min(len(set(matched)) / max(1, min(term_count, 4)), 1)

    region = profile["voivodeship"]
    named = regions_named(row)
    if region and named:
        if region not in named:
            return None
        score += 15
        reasons.append(f"region: {region}")
    elif not named:
        score += 10
        reasons.append("zasięg: cała Polska albo brak ograniczenia w tekście")

    beneficiary = (row["beneficiary"] or "").lower()
    form = profile["legal_form"]
    if form and beneficiary:
        if any(word in beneficiary for word in LEGAL_FORMS[form]):
            score += 25
            reasons.append(f"beneficjent obejmuje: {form}")
        elif any(word in beneficiary for word in ALL_FORM_WORDS):
            score -= 15
            reasons.append("beneficjent: inny typ podmiotu, sprawdź regulamin")
    return max(0, min(100, round(score))), reasons


def match(db: sqlite3.Connection, profile: dict[str, Any], today: str | None = None) -> list[dict[str, Any]]:
    today = today or date.today().isoformat()
    terms = profile_terms(profile)
    hits = term_hits(db, terms)
    if not hits:
        return []
    db.row_factory = sqlite3.Row
    marks = ",".join("?" * len(hits))
    rows = db.execute(
        f"""SELECT id, url, source, title, funder, beneficiary, amount_text, deadline, summary, body_text, verification
            FROM grants WHERE id IN ({marks}) AND llm_status IN ('ok', 'imported')
            AND (deadline IS NULL OR deadline >= ?)""",
        [*hits, today],
    ).fetchall()
    results = []
    for row in rows:
        scored = score_row(row, profile, hits[row["id"]], len(terms))
        if scored is None:
            continue
        score, reasons = scored
        results.append({
            "id": row["id"], "score": score, "title": row["title"], "funder": row["funder"],
            "beneficiary": row["beneficiary"], "amount": row["amount_text"], "deadline": row["deadline"],
            "url": public_url(row["url"]), "summary": row["summary"], "source": row["source"],
            "verified": row["verification"] != "DO POTWIERDZENIA", "reasons": reasons,
        })
    # Best score first; among equal scores the nearest deadline first, open-ended last.
    results.sort(key=lambda r: (-r["score"], r["deadline"] or "9999-12-31", r["id"]))
    return results[:profile["limit"]]


RERANK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"score": {"type": "integer", "minimum": 0, "maximum": 100}, "reason": {"type": "string"}},
    "required": ["score", "reason"],
    "additionalProperties": False,
}
RERANK_TOP = 10


def rerank(results: list[dict[str, Any]], profile: dict[str, Any], config: collector.LlmConfig) -> list[dict[str, Any]]:
    """Ask the model to rescore the best results; a failed call keeps the rule score of that grant."""
    company = json.dumps({k: profile[k] for k in ("name", "industry", "legal_form", "voivodeship", "investments", "keywords")},
                         ensure_ascii=False)
    for result in results[:RERANK_TOP]:
        messages = [
            {"role": "system", "content": (
                "Oceniasz, czy firma może dostać daną dotację i czy dotacja jej się opłaca. "
                "Odpowiedz wyłącznie obiektem JSON: score (0-100), reason (po polsku, 1 zdanie). "
                "0 gdy firma nie jest uprawniona.")},
            {"role": "user", "content": f"Firma: {company}\nDotacja: " + json.dumps(
                {k: result[k] for k in ("title", "funder", "beneficiary", "amount", "deadline", "summary")}, ensure_ascii=False)},
        ]
        try:
            content, _raw = collector.chat(config, messages, RERANK_SCHEMA)
            data = json.loads(content[content.find("{"):content.rfind("}") + 1])
            model_score = int(data["score"])
            if not 0 <= model_score <= 100:
                raise ValueError("score out of range")
        except Exception as error:  # the rule score stays; the client sees why
            result["reasons"].append(f"model: brak oceny ({type(error).__name__})")
            continue
        result["score"] = round((result["score"] + model_score) / 2)
        result["reasons"].append(f"model: {str(data.get('reason', ''))[:300]}")
    results.sort(key=lambda r: (-r["score"], r["deadline"] or "9999-12-31", r["id"]))
    return results


def run(db_path: Path, raw_profile: Any, config: collector.LlmConfig | None = None) -> list[dict[str, Any]]:
    profile = validate_profile(raw_profile)
    db = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        results = match(db, profile)
    finally:
        db.close()
    if profile["rerank"] and results:
        results = rerank(results, profile, config or collector.LlmConfig.from_env())
    return results


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("profile", type=Path, help="company profile JSON (see README)")
    parser.add_argument("--db", type=Path, default=collector.default_db_path())
    args = parser.parse_args()
    try:
        results = run(args.db, json.loads(args.profile.read_text(encoding="utf-8")))
    except (ProfileError, json.JSONDecodeError) as error:
        print(f"error: {error}", file=sys.stderr)
        return 2
    json.dump(results, sys.stdout, ensure_ascii=False, indent=2)
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
