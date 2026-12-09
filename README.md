# grant-matcher

Silnik, który dla danej firmy wybiera z bazy naborów dotacje, pożyczki i ulgi, a potem układa je w ranking. Platforma wysyła profil firmy, a API zwraca listę otwartych naborów: najlepsze dopasowanie na początku, przy każdym naborze powody oceny i link do źródła.

Rejestrację, płatności i okres dostępu (jednorazowy, subskrypcja, dostęp na stałe) obsługuje platforma przed API. Platforma woła `/api/match` dla użytkownika, który ma dostęp.

## Szybki start

Wymagany jest Python 3.11 lub nowszy. Projekt nie ma zależności, wystarcza biblioteka standardowa.

```sh
python -m grant_matcher.collector --load-seed      # baza z data/grants.jsonl (421 naborów), bez sieci
python -m grant_matcher.matcher examples/profile.json
python -m grant_matcher.server                     # API na 127.0.0.1:8080
python -m unittest discover -s tests -t .          # 21 testów
```

Docker:

```sh
docker build -t grant-matcher .
docker run -p 8080:8080 -e GRANT_MATCHER_API_KEY=<klucz> -v grants:/data grant-matcher
```

Przy pierwszym starcie z pustą bazą serwer sam ładuje seed. Na adresie innym niż localhost serwer nie wystartuje bez `GRANT_MATCHER_API_KEY`.

## API

| Metoda | Ścieżka | Opis |
|---|---|---|
| GET | `/health` | `{"ok": true, "grants": 421}` |
| POST | `/api/match` | Profil firmy w JSON. Odpowiedź: `{"count": N, "results": [...]}` |

Nagłówek `Authorization: Bearer <GRANT_MATCHER_API_KEY>` jest wymagany, gdy klucz jest ustawiony. Treść zapytania ma limit 16 KB. Błąd profilu daje kod 400 z polem `error`.

```sh
curl -H "Authorization: Bearer $KEY" --data-binary @examples/profile.json http://127.0.0.1:8080/api/match
```

### Profil firmy

| Pole | Typ | Opis |
|---|---|---|
| `industry` | tekst | Branża, np. `"agroturystyka"` |
| `investments` | lista tekstów | Planowane inwestycje, np. `["pompa ciepła", "domki"]` |
| `keywords` | lista tekstów | Dodatkowe słowa kluczowe |
| `legal_form` | tekst | `jdg`, `spolka`, `rolnik`, `ngo`, `jst`, `osoba_fizyczna` |
| `voivodeship` | tekst | Województwo małymi literami, np. `"mazowieckie"` |
| `name` | tekst | Nazwa firmy (tylko do oceny przez model) |
| `limit` | liczba | Liczba wyników od 1 do 100, domyślnie 20 |
| `rerank` | bool | `true`: model językowy ocenia 10 najlepszych wyników jeszcze raz |

Profil musi mieć co najmniej 1 z pól: `industry`, `investments` albo `keywords`.

### Wynik

Każdy wynik ma pola: `score` (0–100), `title`, `funder`, `beneficiary`, `amount`, `deadline` (`null` oznacza nabór ciągły albo brak terminu w źródle), `url`, `summary`, `source`, `verified` i `reasons`.

## Jak liczona jest ocena

| Składnik | Punkty |
|---|---|
| Słowa z profilu w treści naboru | do 60 |
| Beneficjent obejmuje formę prawną firmy | +25 (inny typ podmiotu: −15) |
| Nabór dla województwa firmy | +15 (nabór bez ograniczenia regionu: +10) |

Silnik pomija nabory zamknięte (termin przed dniem zapytania) i nabory, które wymieniają tylko inne województwa. Przy `rerank: true` ocena końcowa to średnia oceny z reguł i oceny modelu.

## Aktualizacja bazy

`collector` pobiera listy ogłoszeń ze źródeł w `grant_matcher/grant-sources.json` (ARiMR, NFOŚiGW, WFOŚiGW, Fundusze Europejskie). Dla nowych stron model językowy wyciąga fundatora, beneficjenta, kwotę, termin i tagi. Uruchamiaj raz dziennie, np. z crona:

```sh
GRANTS_LLM_BASE_URL=https://openrouter.ai/api/v1 GRANTS_LLM_MODEL=<model> \
GRANTS_LLM_API_KEY_FILE=/run/secrets/llm_key python -m grant_matcher.collector
```

Model musi mieć API zgodne z OpenAI (`/chat/completions`). Bez zmiennych zbieracz używa lokalnego serwera `llama-server` na `127.0.0.1:8091` (ścieżka modelu w `GRANTS_LLAMA_MODEL_PATH`).

| Zmienna | Domyślnie | Opis |
|---|---|---|
| `GRANTS_DB` | `data/grants.db` | Ścieżka bazy SQLite |
| `GRANTS_LLM_BASE_URL` | `http://127.0.0.1:8091/v1` | Endpoint modelu |
| `GRANTS_LLM_MODEL` | `local` | Nazwa modelu |
| `GRANTS_LLM_API_KEY_FILE` | brak | Plik z kluczem API modelu |
| `GRANT_MATCHER_HOST` / `_PORT` | `127.0.0.1` / `8080` | Adres API |
| `GRANT_MATCHER_API_KEY` | brak | Klucz wymagany przez `/api/match` |

`python -m grant_matcher.collector --dump-seed` zapisuje bazę z powrotem do `data/grants.jsonl`.

## Dane

`data/grants.jsonl` ma stan z 9 grudnia 2026: 84 nabory zebrane ze stron instytucji i 337 pozycji z researchu programów wsparcia (źródło `sb-research-2026-09`). Pozycja z `verified: false` wymaga sprawdzenia w regulaminie. Przed złożeniem wniosku zawsze sprawdź termin i warunki w źródle.
