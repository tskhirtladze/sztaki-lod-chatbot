import os
import re
import uuid
import json
import sqlite3
import requests
from dotenv import load_dotenv
load_dotenv()
from collections import Counter
from typing import Annotated, TypedDict

from functools import wraps
from flask import Flask, render_template, request, jsonify, Response, session, stream_with_context, url_for, abort
from langchain_anthropic import ChatAnthropic
from langchain_core.messages import BaseMessage, HumanMessage, AIMessage, SystemMessage
from langgraph.graph import StateGraph, START, END
from langgraph.graph.message import add_messages
import io
import base64
import hashlib
import threading
from concurrent.futures import ThreadPoolExecutor
import time as _time
from datetime import datetime
import matplotlib
matplotlib.use("Agg")  # headless — this runs inside a Flask server process, no display
from knowledge_graph import *
from pdf_export import build_chat_pdf


try:
    from langgraph.checkpoint.sqlite import SqliteSaver
except ModuleNotFoundError:
    from langgraph.checkpoint.memory import MemorySaver as SqliteSaver

app = Flask(__name__)


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


# ── DEPLOYMENT FLAGS ──────────────────────────────────────────────────────────
# One codebase, two deployments. Each instance is configured purely through
# environment variables (see deploy/*.env.example).
#
#   ENABLE_VISUALIZATION  true  -> full VAC: chart pipeline + /graph explorer
#                         false -> chat-only: Claude + SZTAKI LOD chat, export
#   APP_PREFIX            URL path prefix, e.g. /vac or /novac ("" = site root)
#   SESSION_COOKIE_NAME   must differ per instance (cookies are shared per host)
#   MEMORY_DB             must differ per instance (separate conversation stores)
#   SECRET_KEY_FILE       must differ per instance if FLASK_SECRET_KEY is unset
#   DELETE_ON_RESET       false -> "New conversation" keeps the stored thread
DEBUG_SPARQL         = _env_bool("DEBUG_SPARQL", False)   # print every query + raw response
ENABLE_VISUALIZATION = _env_bool("ENABLE_VISUALIZATION", True)
DELETE_ON_RESET      = _env_bool("DELETE_ON_RESET", True)
APP_PREFIX           = ("/" + os.environ.get("APP_PREFIX", "").strip("/")) if os.environ.get("APP_PREFIX", "").strip("/") else ""


class _PrefixMiddleware:
    """
    Serve the app under APP_PREFIX. Works whether the reverse proxy strips the
    prefix before forwarding (proxy_pass http://host:port/;) or passes it
    through unchanged. Sets SCRIPT_NAME so url_for(), redirects and
    request.script_root are all prefixed correctly.
    """
    def __init__(self, wsgi, prefix: str):
        self.wsgi, self.prefix = wsgi, prefix

    def __call__(self, environ, start_response):
        path = environ.get("PATH_INFO", "")
        if path == self.prefix or path.startswith(self.prefix + "/"):
            path = path[len(self.prefix):] or "/"
        environ["PATH_INFO"] = path
        environ["SCRIPT_NAME"] = self.prefix
        return self.wsgi(environ, start_response)


if APP_PREFIX:
    app.wsgi_app = _PrefixMiddleware(app.wsgi_app, APP_PREFIX)

# Two instances on one host share cookies per domain, so give each its own
# cookie name and scope it to its own path prefix.
app.config["SESSION_COOKIE_NAME"] = os.environ.get("SESSION_COOKIE_NAME", "session")
app.config["SESSION_COOKIE_PATH"] = APP_PREFIX or "/"


@app.context_processor
def inject_flags():
    return {"viz_enabled": ENABLE_VISUALIZATION}


def viz_only(view):
    """Routes that only exist in the full VAC. 404 in chat-only mode."""
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not ENABLE_VISUALIZATION:
            abort(404)
        return view(*args, **kwargs)
    return wrapper

# ── CONFIG ────────────────────────────────────────────────────────────────────
FUSEKI_ENDPOINT = os.environ.get("FUSEKI_ENDPOINT", "https://lod.sztaki.hu/sparql")
FUSEKI_TIMEOUT  = int(os.environ.get("FUSEKI_TIMEOUT", "75"))
MAX_TOKENS      = int(os.environ.get("LLM_MAX_TOKENS", "1200"))
DB_PATH         = os.environ.get("MEMORY_DB", "memory.db")


def _load_or_create_secret_key() -> bytes:
    """
    FLASK_SECRET_KEY should be set explicitly in production. If it isn't, the
    previous fallback (os.urandom(24) evaluated once at import time) generates
    a NEW random key every time the process starts — under any multi-worker
    deployment (e.g. gunicorn with >1 worker), each worker gets its own key,
    so a session cookie signed by one worker is rejected by another, silently
    resetting the user's thread_id/conversation mid-session. Persisting an
    auto-generated key to a local file keeps it stable across restarts and
    workers on the same host. (Still not a substitute for setting
    FLASK_SECRET_KEY yourself in a real multi-host deployment.)
    """
    env_key = os.environ.get("FLASK_SECRET_KEY")
    if env_key:
        return env_key.encode()
    key_path = os.environ.get("SECRET_KEY_FILE", ".flask_secret_key")
    try:
        if os.path.exists(key_path):
            with open(key_path, "rb") as f:
                return f.read()
        key = os.urandom(24)
        with open(key_path, "wb") as f:
            f.write(key)
        return key
    except OSError:
        # Read-only filesystem or similar — fall back to a per-process key,
        # same as the previous behavior.
        return os.urandom(24)


SECRET_KEY = _load_or_create_secret_key()

app.secret_key = SECRET_KEY

# ── LLM ───────────────────────────────────────────────────────────────────────
# Requires ANTHROPIC_API_KEY in the environment.
# NOTE: temperature/top_p/top_k are deprecated on Opus 4.7+ (including 4.8) and
# now return a 400 if set to any value, including 0. Previously this app relied
# on temperature=0 (+ a fixed seed under Ollama) for deterministic SPARQL output;
# that knob no longer exists here. Determinism now comes entirely from the
# STRICT INSTRUCTIONS blocks in the prompts (generate_sparql, check_data_availability)
# — if you notice more output variance than before, tighten those instructions
# rather than trying to re-add a sampling parameter.
llm = ChatAnthropic(model="claude-opus-4-8", max_tokens=MAX_TOKENS)

# ── PROMPT CACHING ──────────────────────────────────────────────────────────
# CURATED_SCHEMA + ENDPOINT_FACTS (~3,500 tokens) is identical on every call to
# check_data_availability() AND generate_sparql(). QUERY_EXAMPLES (~2,450 tokens)
# is additionally identical across every generate_sparql() call, including retries.
# Both blocks are marked as cache breakpoints below (max 4 allowed per request).
# First call in a session pays full input price and writes the cache; every call
# within the ~5 min TTL after that reads these blocks at ~10% of input price.
_SCHEMA_BLOCK    = CURATED_SCHEMA + "\n\n" + ENDPOINT_FACTS
_EXAMPLES_BLOCK  = SPARQL_PREFIXES + "\n\n" + QUERY_EXAMPLES

def _cached(text: str) -> dict:
    return {"type": "text", "text": text, "cache_control": {"type": "ephemeral"}}

_REQUIRED  = re.compile(r'\bSELECT\b.+\bWHERE\b.+\{', re.DOTALL | re.IGNORECASE)
_WRITE_OPS = re.compile(r'\b(INSERT|DELETE|DROP|CLEAR|LOAD|CREATE)\b', re.IGNORECASE)

def validate_sparql(query: str) -> tuple[bool, str]:
    if not query.strip():
        return False, "Empty query."
    if not _REQUIRED.search(query):
        return False, "Query must contain SELECT … WHERE { … }."
    if _WRITE_OPS.search(query):
        return False, "Only SELECT queries are allowed."
    return True, ""



def check_data_availability(user_query: str) -> dict:
    """
    Runs BEFORE any SPARQL is written. Asks the LLM whether the user's question
    maps to concepts that actually exist in this knowledge graph's schema —
    nothing else. This stops the app from ever generating a query for something
    the dataset simply doesn't track (weather, stock prices, unrelated topics).

    The LLM is only shown the schema, and is explicitly told to explain itself
    using ONLY the schema's own class/property names — it must not repeat or
    "validate" any keyword from the user's question that isn't part of that
    vocabulary, so an unavailable request doesn't come back sounding like an
    endorsement of whatever the user happened to ask for.
    """
    instructions = f"""You are checking whether a user's question can be answered using ONLY the
classes and properties listed in the schema above — nothing else.

User question: "{user_query}"

Respond with ONLY a JSON object, no markdown, no extra text:
{{"available": true or false, "reason": "one short sentence"}}

Rules for "reason":
- Refer ONLY to class/property names that appear in the schema above
  (e.g. dcterms:subject, dbo:Work, dcmitype:Sound, foaf:name).
- NEVER repeat, name, or "confirm" any topic/entity from the user's question
  that is not itself part of the schema above.
- If unavailable, just state that the schema has no matching class or
  property — do not guess what the user might have meant.
"""
    messages = [
        SystemMessage(content=[_cached(_SCHEMA_BLOCK)]),
        HumanMessage(content=instructions),
    ]
    try:
        raw = llm.invoke(messages).content.strip()
        raw = re.sub(r"```[a-zA-Z]*", "", raw).replace("```", "").strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        parsed = json.loads(match.group(0) if match else raw)
        return {
            "available": bool(parsed.get("available", True)),
            "reason": str(parsed.get("reason", ""))[:200],
        }
    except Exception as e:
        print(f"[AVAILABILITY CHECK ERROR] {e}")
        # Fail CLOSED. This used to fail open ("a parsing hiccup shouldn't
        # block a legitimate query"), but the actual downstream effect of
        # letting an unverifiable question through is worse: generate_sparql
        # has its own safety-net fallback (a generic "list 15 works" query)
        # for when it can't produce anything meaningful, and summarize_node
        # will happily narrate whatever rows come back as if they answer the
        # question. A question we couldn't verify against the schema should
        # surface as "couldn't verify," not risk being answered with
        # unrelated data. This only fires on a parsing/LLM error, which is
        # rare — legitimate in-schema questions are unaffected.
        return {
            "available": False,
            "reason": "Could not verify this question against the schema right now.",
        }


def _ensure_graph_scope(body: str) -> str:
    """
    Safety net: guarantee the query's WHERE body is wrapped in
    GRAPH <http://lod.sztaki.hu/nda> { ... }, regardless of whether the LLM
    actually included it. This endpoint hosts several unrelated named graphs
    that reuse the same property names as this dataset, so an unscoped query
    can silently mix in data from a totally different graph — this must never
    be allowed through even if the prompt instruction gets ignored.
    """
    match = re.search(r"\bWHERE\s*\{", body, re.IGNORECASE)
    if not match:
        return body  # can't locate a WHERE block — leave as-is, execute_sparql will reject it

    start = match.end()  # position right after the opening "{"
    # Already scoped? (allow leading whitespace before GRAPH)
    if re.match(r"\s*GRAPH\s+<", body[start:], re.IGNORECASE):
        return body

    # Find the matching closing brace via depth counting
    depth = 1
    i = start
    while i < len(body) and depth > 0:
        if body[i] == "{":
            depth += 1
        elif body[i] == "}":
            depth -= 1
        i += 1
    if depth != 0:
        return body  # unbalanced braces — leave as-is, execute_sparql will reject it
    inner_end = i - 1  # index of the matching "}"

    inner = body[start:inner_end]
    wrapped_inner = f" GRAPH <{NDA_GRAPH}> {{{inner}}} "
    return body[:start] + wrapped_inner + body[inner_end + 1:]


def resolve_entities(user_query: str) -> str:
    """
    Entity-resolution pass, run BEFORE SPARQL generation. Free-text SPARQL
    generation fails silently when the user names something in a different
    language or spelling than what's actually stored in the graph — e.g.
    "Hungarian Central Statistical Office" vs. the graph's real stored value
    "Központi Statisztikai Hivatal". Rather than trust the generator to guess
    the exact stored string, this:
      1. Asks the LLM for a few candidate search terms — including a
         Hungarian translation/transliteration guess, since names in this
         graph are almost entirely Hungarian.
      2. Runs a real, cheap regex lookup against the graph for each candidate,
         across every literal name-bearing property.
      3. Returns whichever candidates actually matched something real, with
         their exact stored string — THIS is what generate_sparql should
         search for, not the user's original wording.
    Returns grounding text to inject into the SPARQL prompt, or "" if nothing
    matched (generate_sparql then falls back to the user's own wording).
    """
    prompt = f"""The user asked: "{user_query}"

If this question names a specific entity (a person, organization, publisher,
or work title), list up to 3 short candidate search terms for how it might
actually be stored in a Hungarian cultural-heritage database — include a
Hungarian translation/transliteration guess if it has an obvious Hungarian
name, plus the original term as given.

Respond with ONLY a JSON array of strings, no markdown, e.g.
["Központi Statisztikai Hivatal", "Statisztikai Hivatal", "Central Statistical Office"]

If no specific named entity is mentioned, respond with exactly: []
"""
    try:
        raw = llm.invoke(prompt).content.strip()
        raw = re.sub(r"```[a-zA-Z]*", "", raw).replace("```", "").strip()
        match = re.search(r"\[.*\]", raw, re.DOTALL)
        candidates = json.loads(match.group(0) if match else raw)
        candidates = [c.strip() for c in candidates if isinstance(c, str) and c.strip()][:3]
    except Exception as e:
        print(f"[ENTITY CANDIDATES ERROR] {e}")
        return ""

    if not candidates:
        return ""

    found = []
    for term in candidates:
        # Keep the regex literal safe — strip characters that would break out
        # of the quoted regex argument or have special regex meaning we don't want.
        safe_term = re.sub(r'["\\.*+?()\[\]{}|^$]', " ", term).strip()
        if not safe_term:
            continue
        lookup = SPARQL_PREFIXES + f"""
SELECT DISTINCT ?label WHERE {{
  GRAPH <{NDA_GRAPH}> {{
    {{ ?s foaf:name ?label }}
    UNION {{ ?s dcterms:alternative ?label }}
    UNION {{ ?s dcterms:title ?label }}
    UNION {{ ?s dcterms:publisher ?label }}
    FILTER(regex(?label, "{safe_term}", "i"))
  }}
}} LIMIT 5
"""
        rows = execute_sparql(lookup)
        if isinstance(rows, list):
            for row in rows:
                lbl = row.get("label")
                if lbl and lbl not in found:
                    found.append(lbl)

    if not found:
        return ""

    return ("ENTITY RESOLUTION — these exact strings were found already stored "
            "in the graph and match the user's question. Write your regex/exact "
            f"match against THESE strings, not the user's original wording: {found[:5]}")


def generate_sparql(user_query: str, entity_context: str = "", retry_hint: str = "") -> str:
    context = f"\n{entity_context}\n" if entity_context else ""
    prevAttempt = "\nPREVIOUS ATTEMPT FAILED — " + retry_hint + "\n" if retry_hint else ""
    instructions = f"""You are a SPARQL expert for the SZTAKI LOD knowledge graph.

Generate ONE valid SPARQL SELECT query for this question:
"{user_query}"
{context}{prevAttempt}
STRICT INSTRUCTIONS:
- ALWAYS write SELECT DISTINCT (never plain SELECT — data has duplicate triples)
- ALWAYS wrap the query body in GRAPH <http://lod.sztaki.hu/nda> {{ ... }} — this
  endpoint hosts other unrelated named graphs that reuse the same property names
- ONLY use classes and properties from the schema above
- Use dbo:Work to filter works
- Use dcterms:title for titles
- Use dcterms:date for dates
- Use foaf:name for author names via JOIN on dcterms:creator
- DO NOT invent properties
- NEVER use BIND(), CONTAINS(), STRSTARTS(), LCASE(), SUBSTR() — this endpoint is SPARQL 1.0 only
- PREFER exact matching over filtering: for known value sets (content type, language) use
  an exact triple pattern or equality (?type = dcmitype:Sound), not a FILTER at all
- For multi-valued properties (format, type, identifier), fetch the property
  unfiltered with OPTIONAL — do NOT add a FILTER just to isolate one value
- For year/date-range questions (e.g. "published in 2003", "between 2000 and 2005"),
  DO filter directly in SPARQL using plain comparison operators on the string-typed
  date, which are core SPARQL 1.0 and NOT in the banned function list above:
  FILTER(?date >= "2003" && ?date < "2004")
  This works correctly even when ?date holds a full timestamp (e.g. "2003-03-13
  06:00:00+01"), because ISO-style date strings sort lexically in chronological
  order. Never use STRSTARTS/SUBSTR for this — plain >= / < is sufficient and allowed.
- ONLY use regex() as a last-resort fallback, and only for genuine free-text keyword
  search on a user-supplied term (title/subject/description/author name substring
  search) where no exact-match alternative exists: regex(?var, "keyword", "i")


OUTPUT RULES:
- ONLY the raw SPARQL query
- No markdown, no explanation
- Start directly with SELECT DISTINCT (do NOT include PREFIX lines — added automatically)
- End with LIMIT 200
"""
    messages = [
        SystemMessage(content=[_cached(_SCHEMA_BLOCK), _cached(_EXAMPLES_BLOCK)]),
        HumanMessage(content=instructions),
    ]
    raw = llm.invoke(messages).content.strip()

    # Strip markdown fences
    raw = re.sub(r"```[a-zA-Z]*", "", raw).replace("```", "").strip()

    # Strip ALL prefix/define lines the LLM may have output
    # This handles PREFIX, define sql:, #comment lines at the top
    lines = raw.splitlines()
    clean_lines = []
    skip_header = True
    for line in lines:
        stripped = line.strip()
        if skip_header:
            if (stripped.upper().startswith("PREFIX") or
                stripped.startswith("define ") or
                stripped.startswith("#")):
                continue  # drop these lines
            else:
                skip_header = False  # first real line reached
        clean_lines.append(line)

    body = "\n".join(clean_lines).strip()

    # Safety fallback — if body is empty or has no SELECT, use a default query
    if not body or "SELECT" not in body.upper():
        body = f"""SELECT DISTINCT ?item ?title WHERE {{
  GRAPH <{NDA_GRAPH}> {{
    ?item rdf:type dbo:Work ;
          dcterms:title ?title .
  }}
}} LIMIT 15"""

    # Safety net — guarantee graph scoping even if the LLM forgot it
    body = _ensure_graph_scope(body)

    return SPARQL_PREFIXES + "\n\n" + body


_last_error = threading.local()   # endpoint's own error text, for the retry hint only


def _dbg(*args):
    if DEBUG_SPARQL:
        print(*args)


def execute_sparql(sparql: str) -> list | str:
    ok, err = validate_sparql(sparql)
    if not ok:
        print(f"[SPARQL VALIDATION ERROR] {err}")
        return f"VALIDATION_ERROR: {err}"
    try:
        _last_error.msg = ""
        _dbg(f"[SPARQL QUERY]\n{sparql}\n")
        resp = requests.get(
            FUSEKI_ENDPOINT,
            params={"query": sparql},
            headers={"Accept": "application/sparql-results+json"},
            timeout=FUSEKI_TIMEOUT,
        )
        _dbg(f"[HTTP STATUS] {resp.status_code}")
        _dbg(f"[RAW RESPONSE] {resp.text[:1000]}")  # first 1000 chars

        if resp.status_code != 200:
            _last_error.msg = resp.text[:300]
            print(f"[SPARQL] HTTP {resp.status_code}: {resp.text[:200]!r}")
            return f"DATABASE_ERROR: HTTP {resp.status_code}"
        bindings = resp.json().get("results", {}).get("bindings", [])
        _dbg(f"[BINDINGS COUNT] {len(bindings)}")
        if not bindings:
            return "DATABASE_EMPTY"
        # SAFETY_ROW_CAP guards against a pathological response (e.g. a generated
        # query missing its LIMIT clause), NOT a display/aggregation cap — every
        # generated query already carries "LIMIT 200" per generate_sparql's
        # instructions, so this cap is set well above that on purpose. Capping
        # this at 15 (as before) silently threw away up to ~185 rows before the
        # chart or the summary ever saw them, producing wrong aggregate counts
        # and breakdowns for any list-style (non-GROUP-BY) query.
        SAFETY_ROW_CAP = 500
        return [{k: v["value"] for k, v in row.items()} for row in bindings[:SAFETY_ROW_CAP]]
    except requests.exceptions.ConnectionError as e:
        print(f"[CONNECTION ERROR] {e}")
        return f"ENDPOINT_UNREACHABLE: Cannot connect to {FUSEKI_ENDPOINT}"
    except requests.exceptions.Timeout:
        print(f"[TIMEOUT]")
        return f"TIMEOUT: No response after {FUSEKI_TIMEOUT}s"
    except Exception as e:
        print(f"[SYSTEM ERROR] {e}")
        return f"SYSTEM_ERROR: {e}"


# ── VISUALIZATION ───────────────────────────────────────────────────────────
def _is_numeric(val) -> bool:
    try:
        float(val)
        return True
    except Exception:
        return False


def _clean_label(val, fallback: str) -> str:
    """Turn a raw cell value into a short, readable chart label."""
    lbl = str(val) if val not in (None, "") else fallback
    if lbl.startswith("http"):
        lbl = lbl.rstrip("/").split("/")[-1].replace("_", " ")
    return lbl[:50]


def _plan_visualization(data: list, user_query: str, keys: list) -> dict | None:
    """
    Step 3 of the pipeline: after the SPARQL results come back, ask the LLM to
    decide HOW to visualize them — whether a chart is even worth showing, what
    chart type fits, which column is the category axis, which is the numeric
    axis, and (step 4) a short caption describing what the chart shows.

    Returns None if the LLM says a chart wouldn't add anything, or if its
    answer can't be trusted (bad JSON, columns that don't actually exist).
    """
    sample = data[:8]
    prompt = f"""You are deciding how to visualize the results of a knowledge-graph query.

User question: "{user_query}"

Result columns: {keys}
Sample rows (JSON): {json.dumps(sample, ensure_ascii=False)}

If a chart would meaningfully help answer the question, respond with ONLY this
JSON object (no markdown, no extra text):
{{"visualize": true, "chart_type": "bar" or "pie" or "line",
  "label_column": "<one of the result columns above>",
  "value_column": "<one of the result columns above holding real numbers, OR the literal string \\"COUNT\\">",
  "title": "<short, human-readable chart title — e.g. 'Works Published by Year', never a raw column/variable name like 'pubYear'>",
  "x_label": "<human-readable axis label for label_column — e.g. 'Year', 'Creator', 'Format'>",
  "y_label": "<human-readable axis label for value_column — e.g. 'Number of Works' when value_column is COUNT, or a readable version of the real column name otherwise>",
  "description": "one short plain-English sentence describing what the chart shows"}}

Most result sets are one row per item (e.g. one row per work) with no numeric
column at all — that's normal, not a reason to skip the chart. In that case set
value_column to the literal string "COUNT" and pick whichever label_column would
group the rows into a meaningful breakdown (e.g. count of works per publisher,
per content type, per year) — NOT a column where almost every row is unique
(e.g. title, or a full timestamp), since that produces a flat, uninformative
chart. Only use an actual column name for value_column when the data already
contains real numbers to plot.

If the data is not meaningfully chartable (e.g. a plain text list with no
numeric or countable dimension), respond with ONLY:
{{"visualize": false}}
"""
    try:
        raw = llm.invoke(prompt).content.strip()
        raw = re.sub(r"```[a-zA-Z]*", "", raw).replace("```", "").strip()
        match = re.search(r"\{.*\}", raw, re.DOTALL)
        plan = json.loads(match.group(0) if match else raw)
    except Exception as e:
        print(f"[VIZ PLAN ERROR] {e}")
        return None

    if not plan.get("visualize"):
        return None
    if plan.get("label_column") not in keys:
        return None  # LLM hallucinated a column that isn't actually in the results
    if plan.get("value_column") != "COUNT" and plan.get("value_column") not in keys:
        return None  # same, for the value column — unless it's the COUNT sentinel
    if plan.get("chart_type") not in ("bar", "pie", "line"):
        plan["chart_type"] = "bar"
    # title/x_label/y_label are optional — try_build_visualization falls back
    # to sensible defaults built from the column names if the LLM omitted them
    # or returned something empty/non-string.
    for field in ("title", "x_label", "y_label"):
        if not isinstance(plan.get(field), str) or not plan[field].strip():
            plan[field] = None
    return plan



MAX_CHART_BUCKETS = 15   # bar/line: readable ceiling on distinct categories
MAX_PIE_SLICES     = 7    # pie: fewer slices stay legible; rest folds into "Other"

# Columns that plausibly identify the underlying entity a row is about (?item /
# ?work are what every example query in knowledge_graph.py names its subject
# variable). Used to de-duplicate rows before counting — see _count_by_label.
_ENTITY_KEY_CANDIDATES = ("item", "work", "s", "subject", "uri", "entity")


def _entity_key_column(data: list, keys: list) -> str | None:
    """
    Find the column that identifies "one row per real-world entity" (typically
    ?item/?work), so COUNT-style aggregation can count DISTINCT entities rather
    than raw result rows.

    This matters because several documented properties in this dataset are
    multi-valued per item (dcterms:format has a MIME type AND a duration,
    dcterms:type has a dcmitype URI AND a plain-text label, dcterms:identifier
    sometimes repeats) and the recommended query pattern is to OPTIONAL-fetch
    them unfiltered. Any query that joins one of those alongside a groupable
    column produces 2+ SPARQL rows per real item — counting rows directly would
    silently double/triple that bucket's count.
    """
    for name in _ENTITY_KEY_CANDIDATES:
        for k in keys:
            if k.lower() == name:
                vals = [row.get(k) for row in data if row.get(k) not in (None, "")]
                if vals:
                    return k
    return None


def _count_by_label(data: list, label_key: str, keys: list) -> Counter:
    """
    Build a Counter of label -> count that reflects DISTINCT entities per
    bucket, not raw rows, so multi-valued OPTIONAL columns elsewhere in the
    row don't inflate the numbers (see _entity_key_column).
    """
    entity_key = _entity_key_column(data, keys)
    if entity_key and entity_key != label_key:
        seen = {}
        for row in data:
            label = _clean_label(row.get(label_key), "")
            if not label:
                continue
            seen.setdefault(label, set()).add(row.get(entity_key))
        return Counter({label: len(ids) for label, ids in seen.items()})

    # No entity-id column available — fall back to de-duplicating whole rows
    # (removes exact duplicate triples, which the dataset is known to contain)
    # before counting. This won't catch every multi-value inflation case, but
    # it's strictly more accurate than counting raw rows.
    dedup_rows = {tuple(sorted(row.items())) for row in data}
    return Counter(
        _clean_label(dict(row).get(label_key), "")
        for row in dedup_rows
    )


def _best_count_column(data: list, keys: list) -> str | None:
    """
    Pick the categorical column that produces the most meaningful COUNT
    breakdown, for use when no numeric column exists at all (the common case —
    one row per item, e.g. one row per work).

    Skips columns where every value is unique (e.g. title, a full timestamp) —
    those produce a flat "1 each" chart that says nothing. Prefers columns with
    fewer distinct buckets relative to the row count, since that's what makes a
    COUNT breakdown actually informative (e.g. 13 works split 11/2 across two
    publishers, rather than 13 works each on their own distinct date).
    """
    best_key, best_score = None, 0
    for k in sorted(keys):  # deterministic tie-breaking, not set-hash order
        vals = [row.get(k) for row in data if row.get(k) not in (None, "")]
        if not vals:
            continue
        counts = Counter(_clean_label(v, "") for v in vals)
        distinct = len(counts)
        if distinct < 2 or distinct == len(vals):
            continue  # one bucket only, or every value is unique — no real repeats
        score = len(vals) / distinct
        if score > best_score:
            best_key, best_score = k, score
    return best_key


# Preferred label columns when picking an axis for a genuinely numeric value
# column — favors human-readable descriptive fields over IDs/timestamps/URLs.
_PREFERRED_LABEL_NAMES = (
    "title", "name", "label", "publisher", "authorname", "author",
    "subject", "type", "series", "date",
)


def _best_label_column(data: list, keys: list, exclude: str) -> str:
    """
    Deterministically choose a label/axis column to pair with a known numeric
    value column, instead of taking whichever key happened to come out first
    from Python's (unordered) set() — that could pair a count with something
    meaningless like a raw identifier URL.

    Preference order: 1) a recognizably descriptive column name, 2) the column
    with the best repeat-to-distinct ratio (same scoring as _best_count_column,
    which also works fine for per-item-unique labels), 3) the first column
    alphabetically as a last, fully deterministic resort.
    """
    candidates = [k for k in keys if k != exclude]
    if not candidates:
        return exclude

    for name in _PREFERRED_LABEL_NAMES:
        for k in sorted(candidates):
            if k.lower() == name:
                return k

    scored = _best_count_column(data, candidates)
    if scored:
        return scored

    return sorted(candidates)[0]


def _render_matplotlib_chart(labels: list, values: list, chart_type: str, title: str,
                              x_label: str | None = None, y_label: str | None = None) -> str:
    """Render the chart with Matplotlib and return it as a base64 PNG data URI."""
    import matplotlib.pyplot as plt  # lazy: not loaded at all in chat-only mode
    fig, ax = plt.subplots(figsize=(7.5, 4.5), dpi=130)

    if chart_type == "pie":
        ax.pie(values, labels=labels, autopct="%1.1f%%", startangle=90,
               textprops={"fontsize": 8})
        ax.axis("equal")
    elif chart_type == "line":
        ax.plot(labels, values, marker="o", color="#4d9fff")
        ax.set_ylabel(y_label or "Value")
        if x_label:
            ax.set_xlabel(x_label)
        plt.setp(ax.get_xticklabels(), rotation=40, ha="right", fontsize=8)
    else:  # bar — go horizontal for many/long labels so they stay readable
        horizontal = len(labels) > 6 or max((len(l) for l in labels), default=0) > 14
        if horizontal:
            ax.barh(labels, values, color="#f0c040")
            ax.invert_yaxis()
            # barh swaps the axes: categories run along y, values along x —
            # so the labels need to swap too, or they'd describe the wrong axis.
            if x_label:
                ax.set_ylabel(x_label)
            if y_label:
                ax.set_xlabel(y_label)
        else:
            ax.bar(labels, values, color="#f0c040")
            if x_label:
                ax.set_xlabel(x_label)
            if y_label:
                ax.set_ylabel(y_label)
            plt.setp(ax.get_xticklabels(), rotation=30, ha="right", fontsize=8)

    ax.set_title(title, fontsize=11, fontweight="bold")
    fig.tight_layout()

    buf = io.BytesIO()
    fig.savefig(buf, format="png")
    plt.close(fig)  # always free the figure — this runs inside a live server
    buf.seek(0)
    encoded = base64.b64encode(buf.read()).decode("ascii")
    return f"data:image/png;base64,{encoded}"


def _cap_buckets(counts: Counter, chart_type: str) -> tuple[list, list, bool]:
    """
    Cap a label->value Counter to a readable number of buckets. Anything
    beyond the cap is folded into an explicit "Other" bucket instead of just
    being dropped — dropping it silently (the previous behavior) makes a pie
    chart's slices sum to 100% of only the shown subset, implying completeness
    the data doesn't have. Returns (labels, values, was_truncated).
    """
    cap = MAX_PIE_SLICES if chart_type == "pie" else MAX_CHART_BUCKETS
    top = counts.most_common()
    if len(top) <= cap:
        labels = [k for k, _ in top]
        values = [float(v) for _, v in top]
        return labels, values, False

    shown = top[:cap]
    rest_total = sum(v for _, v in top[cap:])
    labels = [k for k, _ in shown] + ["Other"]
    values = [float(v) for _, v in shown] + [float(rest_total)]
    return labels, values, True


def _is_sequential_label_set(labels: list) -> bool:
    """
    True when every label (aside from a possible "Other" truncation bucket)
    is itself numeric — years, ages, decades, etc. — meaning the natural
    reading order is ascending along the axis, not "biggest value first" or
    "most common first". Category names (formats, creators, subjects) fail
    this check and keep whatever order they already had.
    """
    real_labels = [l for l in labels if l != "Other"]
    if not real_labels:
        return False
    for l in real_labels:
        try:
            float(l)
        except (TypeError, ValueError):
            return False
    return True


def _sort_by_label_ascending(labels: list, values: list) -> tuple[list, list]:
    """
    Sorts (label, value) pairs by label ascending. An "Other" truncation
    bucket, if present, isn't part of the sequence, so it's kept pinned at
    the end rather than sorted in with the numeric labels.
    """
    other_idx = next((i for i, l in enumerate(labels) if l == "Other"), None)
    pairs = [(l, v) for i, (l, v) in enumerate(zip(labels, values)) if i != other_idx]
    pairs.sort(key=lambda p: float(p[0]))
    if other_idx is not None:
        pairs.append((labels[other_idx], values[other_idx]))
    return [p[0] for p in pairs], [p[1] for p in pairs]


def try_build_visualization(data: list, user_query: str) -> dict | None:
    """
    Decide whether the retrieved rows are worth charting, and if so, render an
    actual image with Matplotlib — not just a chart-library config blob.

    Flow:
      1. Cheap guard rail — need a list of at least 2 rows to chart anything.
      2. Ask the LLM which columns to use and whether a chart is worth it at
         all (_plan_visualization). Falls back to a simple numeric-column
         heuristic only when there's an unambiguous numeric/aggregate column,
         so genuinely non-chartable text lists still return None.
      3. Build clean label/value arrays from the columns chosen, counting
         DISTINCT entities (not raw rows) and capping bucket count honestly.
      4. Render with Matplotlib → base64 PNG.
      5. Package the image together with the LLM's short description.
    """
    if not isinstance(data, list) or len(data) < 2:
        return None

    keys = sorted({k for row in data for k in row.keys()})  # deterministic order
    plan = _plan_visualization(data, user_query, keys)

    if plan is None:
        numeric_keys = [
            k for k in keys
            if sum(1 for r in data if _is_numeric(r.get(k))) >= max(1, len(data) // 2)
        ]
        aggregate_keys = [k for k in keys if k.lower() in
                           ("count", "total", "score", "num", "amount", "freq", "n")]
        value_key = (numeric_keys or aggregate_keys or [None])[0]
        if value_key:
            label_key = _best_label_column(data, keys, exclude=value_key)
            plan = {
                "chart_type": "bar",
                "label_column": label_key,
                "value_column": value_key,
                "description": f"Shows {value_key} broken down by {label_key}.",
            }
        else:
            # No numeric column at all — the common case, one row per item.
            # Fall back to counting rows per category on whichever column
            # actually groups meaningfully, instead of giving up entirely.
            count_key = _best_count_column(data, keys)
            if not count_key:
                return None  # nothing numeric AND nothing groupable — truly not chartable
            plan = {
                "chart_type": "bar",
                "label_column": count_key,
                "value_column": "COUNT",
                "description": f"Shows how many results share each {count_key}.",
            }

    label_key   = plan["label_column"]
    value_key   = plan["value_column"]
    chart_type  = plan.get("chart_type", "bar")
    description = plan.get("description") or f"Shows {value_key} by {label_key}."

    truncated = False
    if value_key == "COUNT":
        counts = _count_by_label(data, label_key, keys)
        labels, values, truncated = _cap_buckets(counts, chart_type)
        fallback_title = f"Count by {label_key}"
    else:
        # Real numeric column: dedupe by entity id (if we can identify one) so
        # a multi-valued OPTIONAL join doesn't plot the same item's value twice.
        entity_key = _entity_key_column(data, keys)
        seen_entities = set()
        raw_pairs = []
        for i, row in enumerate(data):
            try:
                val = float(row.get(value_key))
            except Exception:
                continue
            if entity_key:
                eid = row.get(entity_key)
                if eid in seen_entities:
                    continue
                seen_entities.add(eid)
            raw_pairs.append((_clean_label(row.get(label_key), f"Item {i+1}"), val))

        cap = MAX_PIE_SLICES if chart_type == "pie" else MAX_CHART_BUCKETS
        if len(raw_pairs) > cap:
            raw_pairs.sort(key=lambda p: p[1], reverse=True)
            shown, rest = raw_pairs[:cap], raw_pairs[cap:]
            if chart_type == "pie":
                # Fold the remainder into "Other" so slices still sum honestly
                # to the true total rather than only the shown subset.
                shown.append(("Other", sum(v for _, v in rest)))
            raw_pairs = shown
            truncated = True
        labels = [p[0] for p in raw_pairs]
        values = [p[1] for p in raw_pairs]
        fallback_title = f"{label_key} · {value_key}"

    if len(labels) < 2:
        return None
    if chart_type in ("line", "bar") and _is_sequential_label_set(labels):
        labels, values = _sort_by_label_ascending(labels, values)
    if truncated:
        description = description.rstrip(".") + f" (showing the top {len(labels)} categories; smaller ones are grouped)."

    # Prefer the LLM's human-readable title/axis labels; fall back to the
    # raw-column-name versions built above only if it didn't provide them.
    title   = plan.get("title") or fallback_title
    x_label = plan.get("x_label") or label_key
    y_label = plan.get("y_label") or ("Count" if value_key == "COUNT" else value_key)

    try:
        image = _render_matplotlib_chart(labels, values, chart_type, title, x_label, y_label)
    except Exception as e:
        print(f"[MATPLOTLIB RENDER ERROR] {e}")
        return None

    return {
        "is_visual":   True,
        "type":        chart_type,
        "title":       title,
        "x_label":     x_label,
        "y_label":     y_label,
        "description": description,   # short caption, per requirement 4
        "image":       image,         # data:image/png;base64,... — render with <img>
        "labels":      labels,
        "values":      values,
    }


# ══════════════════════════════════════════════════════════════════════════════
# LANGGRAPH STATE + GRAPH
# ══════════════════════════════════════════════════════════════════════════════

# ── State ───────────────────────────────────────────────────

class ResearchState(TypedDict):
    # Conversation history — accumulated with the add_messages reducer
    messages:    Annotated[list[BaseMessage], add_messages]
    # Filled by kg_query_node
    sparql_query: str | None
    raw_results:  list | str | None
    # Filled by visualize_node
    viz:          dict | None

# ── Node: knowledge-graph query ──────────
# No more intent classification / casual-chat branch — every message goes
# straight through the knowledge-graph pipeline. There is nothing for this
# app to say that isn't grounded in a real (attempted) query against the
# schema, so a chit-chat shortcut that could assert unverified "facts" is
# no longer on the table.
def kg_query_node(state: ResearchState) -> ResearchState:
    """Check the question is grounded in the schema → resolve entities → generate SPARQL → execute (with one bounded retry on empty) → store raw results."""
    last_human = next(
        (m.content for m in reversed(state["messages"]) if isinstance(m, HumanMessage)),
        ""
    )

    # Step 2 of the pipeline: recognize whether the data even exists in this
    # graph BEFORE spending an LLM call writing SPARQL for it.
    availability = check_data_availability(last_human)
    if not availability["available"]:
        reason = availability["reason"] or "The schema has no matching class or property for that."
        return {"sparql_query": None, "raw_results": f"NOT_IN_SCHEMA: {reason}"}

    # Entity resolution — ground any named entity in the question against
    # what's actually stored in the graph before generation, rather than
    # trusting the generator to guess the right language/spelling.
    entity_context = resolve_entities(last_human)

    sparql  = generate_sparql(last_human, entity_context)
    results = execute_sparql(sparql)

    # Bounded retry (one extra attempt only): an empty result on the first
    # try is often just a too-narrow query (wrong property, wrong wording),
    # not genuine absence of data. Ask once for a broader approach before
    # reporting nothing found.
    rejected = isinstance(results, str) and results.startswith(("DATABASE_ERROR", "VALIDATION_ERROR"))
    if results == "DATABASE_EMPTY" or rejected:
        if rejected:
            err = getattr(_last_error, "msg", "") or results
            sr319 = (" SR319 means a text column (a name or title) was carried through "
                     "GROUP BY / ORDER BY: group by the entity URI ONLY and do not select "
                     "names in that query — the application adds names afterwards."
                     if "SR319" in err else "")
            hint = ("Your previous query was REJECTED by the endpoint (" + err + "). "
                    "Rewrite the query without the construct the error points at. RAND() and "
                    "VALUES are known NOT to work on this endpoint; follow the supported-feature "
                    "notes in the schema." + sr319 + f" Previous query was: {sparql}")
        else:
            hint = ("Your previous query returned zero results. Try a genuinely "
                    "different approach this time: search a different property, "
                    "drop an overly-specific filter, or broaden the keyword match. "
                    f"Previous query was: {sparql}")
        retry_sparql = generate_sparql(last_human, entity_context, retry_hint=hint)
        retry_results = execute_sparql(retry_sparql)
        if isinstance(retry_results, list):
            return {"sparql_query": retry_sparql, "raw_results": _enrich_labels(retry_results)}
        # retry also came back empty/failed — keep the original attempt, it's
        # no worse and avoids masking a genuinely-empty result with a second error

    return {"sparql_query": sparql, "raw_results": _enrich_labels(results)}

def _enrich_labels(rows):
    """
    Ranked/aggregate queries return bare URIs (the endpoint cannot carry a name
    string through GROUP BY — Virtuoso SR319). Look the names up separately for
    the few URIs returned and add them as <column>Name, so the answer can say
    who the author is instead of "Author 313653". Never raises; on any problem
    the original rows are returned unchanged.
    """
    try:
        if not isinstance(rows, list) or not rows or len(rows) > 25:
            return rows
        keys = list(rows[0].keys())
        if any(("name" in k.lower() or "label" in k.lower()) for k in keys):
            return rows                       # the query already returned names
        uri_cols = [k for k in keys
                    if all(str(r.get(k, "")).startswith("http://lod.sztaki.hu/data/")
                           and "/item/" not in str(r.get(k, "")) for r in rows)]
        if not uri_cols:
            return rows
        uris = sorted({r[k] for r in rows for k in uri_cols})
        if len(uris) > 25:
            return rows
        rank = {"name": 0, "label": 1, "title": 2, "alternative": 3}
        best = {}
        for r in _graph_props(uris, _NAME_KEYS):
            k = rank.get(r["p"]["value"].rsplit("/", 1)[-1].rsplit("#", 1)[-1], 9)
            if r["o"]["type"] != "uri":
                u = r["s"]["value"]
                if u not in best or k < best[u][0]:
                    best[u] = (k, r["o"]["value"])
        if not best:
            return rows
        out = []
        for r in rows:
            r = dict(r)
            for k in uri_cols:
                if r[k] in best:
                    r[k + "Name"] = best[r[k]][1]
            out.append(r)
        return out
    except Exception as e:
        print(f"[labels] enrichment skipped: {e}")
        return rows


# ── Node: visualize ───────────────────────
def visualize_node(state: ResearchState) -> ResearchState:
    """Decide whether the results are visualizable and build a chart config."""
    last_human = next(
        (m.content for m in reversed(state["messages"]) if isinstance(m, HumanMessage)),
        ""
    )
    results = state.get("raw_results")
    viz = try_build_visualization(results, last_human) if isinstance(results, list) else None
    return {"viz": viz}

# ── Node: summarize ────────────────────────────────────────
def summarize_node(state: ResearchState) -> ResearchState:
    """Turn raw SPARQL results into a natural-language answer."""
    last_human = next(
        (m.content for m in reversed(state["messages"]) if isinstance(m, HumanMessage)),
        ""
    )
    results = state.get("raw_results")

    if isinstance(results, str):
        if "DATABASE_EMPTY" in results:
            context = "The database returned no results for this query."
        elif results.startswith("NOT_IN_SCHEMA:"):
            # Covers both genuinely out-of-scope questions AND greetings/chit-chat,
            # since there's no separate casual-chat path anymore. The prompt below
            # asks the model to word this invitingly rather than like an error.
            context = ("This question doesn't map to anything in this knowledge "
                       f"graph's schema. {results.split(':', 1)[1].strip()}")
        else:
            context = f"The query failed: {results}"
    else:
        SUMMARY_ROW_CAP = 15
        total_rows = len(results)
        clean = [
            {k: (v.split("/")[-1].replace("_", " ") if str(v).startswith("http") else v)
             for k, v in row.items()}
            for row in results[:SUMMARY_ROW_CAP]
        ]
        context = json.dumps(clean, ensure_ascii=False, indent=2)
        if total_rows > SUMMARY_ROW_CAP:
            chart_note = (" the full set is reflected in the chart above, if one was generated."
                          if ENABLE_VISUALIZATION else "")
            context += (
                f"\n\n(Showing {SUMMARY_ROW_CAP} of {total_rows} total matching rows —"
                f"{chart_note} "
                "Mention the total count in your answer rather than listing every row.)"
            )

    viz = state.get("viz")
    if not ENABLE_VISUALIZATION:
        chart_instruction = (
            "This assistant does not produce charts or visualisations. Do NOT "
            "mention, offer or describe charts — answer with the facts in plain prose."
        )
    else:
      chart_instruction = (
        "A chart has already been generated from this data and will be shown "
        "directly below your answer as an actual image. Do NOT describe, draw, "
        "or narrate the chart yourself — no ASCII/markdown tables standing in "
        "for it, no 'here is a bar chart showing...', and no disclaimers about "
        "it not being displayed. Just summarize the findings in prose; the "
        "image speaks for itself."
        if viz else
        "No chart was generated for this answer. Do NOT claim you made one, "
        "describe what a chart 'would' look like, or apologize for a missing "
        "chart — just answer with the facts in plain prose."
      )

    prompt = f"""You are a helpful assistant for the SZTAKI LOD Hungarian cultural heritage database.
This assistant ONLY answers questions using this knowledge graph — it does not do
general chit-chat. If the message was a greeting or off-topic, say briefly and
warmly that you're here to help explore this knowledge graph specifically, and
give one or two examples of things you can look up (e.g. works by an author,
radio shows from a given year, works by content type).

User question: {last_human}

Query results from the knowledge graph:
{context}

{chart_instruction}

Write a clear, concise answer in plain English.
- Summarise what was found (titles, dates, counts, etc.)
- If no results, say so politely
- Do NOT mention SPARQL, JSON, or technical terms
- Do NOT invent data
- Keep it under 120 words
"""
    response = llm.invoke(prompt)
    # Attach this turn's SPARQL/chart directly to the message via
    # additional_kwargs, which the checkpointer persists along with it.
    # sparql_query/viz on ResearchState get overwritten by the very next
    # turn, so if we don't stamp them onto the message here, they're gone
    # for good the moment the person asks a second question — this is what
    # was making earlier charts vanish after navigating away and back.
    response.additional_kwargs = {
        **(response.additional_kwargs or {}),
        "sparql_query": state.get("sparql_query"),
        "viz": state.get("viz") if ENABLE_VISUALIZATION else None,
    }
    return {"messages": [response]}

# ── Build the StateGraph ─────────────────────────────────────────────
def build_graph(checkpointer):
    g = StateGraph(ResearchState)

    # Add nodes
    g.add_node("kg_query",    kg_query_node)
    g.add_node("summarize",   summarize_node)
    g.add_edge(START,         "kg_query")

    if ENABLE_VISUALIZATION:
        # Full VAC: query → visualize → summarize → END
        g.add_node("visualize", visualize_node)
        g.add_edge("kg_query",  "visualize")
        g.add_edge("visualize", "summarize")
    else:
        # Chat-only: query → summarize → END (no chart planning, no extra LLM call)
        g.add_edge("kg_query",  "summarize")

    g.add_edge("summarize",   END)

    return g.compile(checkpointer=checkpointer)

# ── Instantiate with SqliteSaver ─────────────────────────────────────
_sqlite_conn = sqlite3.connect(DB_PATH, check_same_thread=False)
_checkpointer = SqliteSaver(_sqlite_conn)
langgraph_app = build_graph(_checkpointer)

# ══════════════════════════════════════════════════════════════════════════════
# FLASK ROUTES
# ══════════════════════════════════════════════════════════════════════════════

@app.route("/")
def index():
    if "thread_id" not in session:
        session["thread_id"] = str(uuid.uuid4())
    return render_template("index.html")


@app.route("/chat/stream", methods=["POST"])
def chat_stream():
    user_input = (request.json or {}).get("message", "").strip()
    if not user_input:
        return jsonify({"error": "Empty message"}), 400

    thread_id = session.get("thread_id", "default")
    config    = {"configurable": {"thread_id": thread_id}}

    def generate():
        def sse(event: str, data: dict) -> str:
            return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

        try:
            final_state = None

            for chunk in langgraph_app.stream(
                {"messages": [HumanMessage(content=user_input)]},
                config=config,
                stream_mode="updates",
            ):
                for node_name, update in chunk.items():
                    # Send status SSE for each node that fires
                    label = {
                        "kg_query":    "Querying knowledge graph…",
                        "visualize":   "Analysing results…",
                        "summarize":   "Writing summary…",
                    }.get(node_name, f"Running {node_name}…")

                    yield sse("status", {"text": label})
                    final_state = update   # keep last meaningful update

            # Get the final full state
            full_state = langgraph_app.get_state(config)
            state_vals = full_state.values if full_state else {}

            # Extract the last AI message
            messages = state_vals.get("messages", [])
            last_ai  = next(
                (m.content for m in reversed(messages) if isinstance(m, AIMessage)),
                "No response generated."
            )

            yield sse("done", {
                "response":    last_ai,
                "sparql_query": state_vals.get("sparql_query"),
                "viz":          state_vals.get("viz") if ENABLE_VISUALIZATION else None,
            })

        except Exception as e:
            yield sse("error", {"text": str(e)})

    return Response(
        stream_with_context(generate()),
        content_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/chat", methods=["POST"])
def chat():
    """Non-streaming fallback."""
    user_input = (request.json or {}).get("message", "").strip()
    thread_id  = session.get("thread_id", "default")
    config     = {"configurable": {"thread_id": thread_id}}

    try:
        langgraph_app.invoke(
            {"messages": [HumanMessage(content=user_input)]},
            config=config,
        )
        full_state = langgraph_app.get_state(config)
        state_vals = full_state.values if full_state else {}
        messages   = state_vals.get("messages", [])
        last_ai    = next(
            (m.content for m in reversed(messages) if isinstance(m, AIMessage)),
            "No response."
        )
        return jsonify({
            "response":     last_ai,
            "sparql_query": state_vals.get("sparql_query"),
            "viz":          state_vals.get("viz") if ENABLE_VISUALIZATION else None,
        })
    except Exception as e:
        return jsonify({"response": str(e)}), 500


@app.route("/history", methods=["GET"])
def history():
    """
    Return the conversation saved for the current session's thread, so the
    frontend can rebuild the chat log after a page reload or navigating away
    and back — the LangGraph checkpointer already persists this server-side,
    the UI just never asked for it before.

    Each assistant message carries its own sparql_query/viz in
    additional_kwargs (stamped on in summarize_node), so every past turn
    keeps its own chart — these are no longer read from the top-level state,
    which only ever reflects the most recent turn.
    """
    return jsonify({"messages": _load_history_messages()})


def _load_history_messages() -> list:
    """Messages saved for the current session's thread, as plain dicts."""
    thread_id = session.get("thread_id")
    if not thread_id:
        return []

    config = {"configurable": {"thread_id": thread_id}}
    try:
        full_state = langgraph_app.get_state(config)
    except Exception:
        return []

    state_vals = full_state.values if full_state else {}
    raw_messages = state_vals.get("messages", [])

    out = []
    for m in raw_messages:
        if isinstance(m, HumanMessage):
            out.append({"role": "user", "content": m.content})
        elif isinstance(m, AIMessage):
            kwargs = m.additional_kwargs or {}
            out.append({
                "role": "assistant",
                "content": m.content,
                "sparql_query": kwargs.get("sparql_query"),
                "viz": kwargs.get("viz") if ENABLE_VISUALIZATION else None,
            })

    return out


@app.route("/export/pdf", methods=["GET"])
def export_pdf():
    """Download the current conversation (answers + charts) as a PDF."""
    messages = _load_history_messages()
    if not messages:
        return jsonify({"error": "There is no conversation to export yet."}), 404
    try:
        pdf_bytes = build_chat_pdf(messages)
    except Exception as e:
        print(f"[PDF EXPORT ERROR] {e}")
        return jsonify({"error": "Could not build the PDF."}), 500

    filename = f"nda-conversation-{datetime.now().strftime('%Y-%m-%d-%H%M')}.pdf"
    return Response(
        pdf_bytes,
        mimetype="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


@app.route("/reset", methods=["POST"])
def reset():
    old = session.get("thread_id")
    session["thread_id"] = str(uuid.uuid4())
    if old and DELETE_ON_RESET:
        try:
            _sqlite_conn.execute("DELETE FROM checkpoints WHERE thread_id=?", (old,))
            _sqlite_conn.commit()
        except Exception:
            pass
    return jsonify({"status": "ok"})


@app.route("/graph")
@viz_only
def graph():
    return render_template("graph.html")


# ── Graph explorer data ───────────────────────────────────────────────────────
# The explorer is meant to show what the archive's information LOOKS LIKE as a
# graph, not to dump a slice of triples. So instead of "the first N triples"
# (which was almost all rdf:type links into dbo:Work — one giant hub, two
# categories), we build a small, connected, representative sample:
#
#   1. seed works of each content type (sound / text / image / film)
#   2. their properties, creators, series and subjects
#   3. a few more works by the same creators and in the same series, so the
#      clusters actually connect to each other
#
# Node colour = category (work / sound / person / series / subject). Generic
# links (rdf:type, language, publisher) are shown as properties, NOT edges —
# they would turn into huge hubs that all the other nodes hang off.
# The sample is the same for every visitor, so it is built once and cached.
GRAPH_SEEDS = [  # (dcmitype URI, how many seed works)
    ("http://purl.org/dc/dcmitype/Sound",       8),
    ("http://purl.org/dc/dcmitype/Text",        8),
    ("http://purl.org/dc/dcmitype/Image",       8),
    ("http://purl.org/dc/dcmitype/MovingImage", 6),
]
GRAPH_MAX_SIBLINGS = 60
GRAPH_CACHE_TTL    = int(os.environ.get("GRAPH_CACHE_TTL", "3600"))
_graph_cache = {"at": 0.0, "payload": None}
_graph_lock  = threading.Lock()
GRAPH_CACHE_FILE = os.environ.get("GRAPH_CACHE_FILE", "graph_sample_cache.json")


def _load_graph_cache():
    try:
        with open(GRAPH_CACHE_FILE, encoding="utf-8") as f:
            saved = json.load(f)
        if saved.get("payload", {}).get("nodes"):
            _graph_cache.update(at=saved["at"], payload=saved["payload"])
    except Exception:
        pass


def _save_graph_cache():
    try:
        tmp = GRAPH_CACHE_FILE + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"at": _graph_cache["at"], "payload": _graph_cache["payload"]}, f)
        os.replace(tmp, GRAPH_CACHE_FILE)
    except Exception as e:
        print(f"[graph] could not write cache file: {e}")


_load_graph_cache()

_CONTENT_TYPE_LABELS = {"Sound": "Sound", "Text": "Text", "Image": "Image", "MovingImage": "Film"}
_WORK_KEYS = {"title", "creator", "subject", "isPartOf", "date", "publisher",
              "type", "language", "description"}
_NAME_KEYS = {"name", "label", "title", "alternative"}


def _graph_sparql(q):
    try:
        r = requests.get(
            FUSEKI_ENDPOINT,
            params={"query": q},
            headers={"Accept": "application/sparql-results+json"},
            timeout=FUSEKI_TIMEOUT,
        )
        if r.status_code == 200:
            return r.json().get("results", {}).get("bindings", [])
        print(f"[graph] SPARQL HTTP {r.status_code}: {r.text[:300]!r}")
    except Exception as e:
        print(f"[graph] SPARQL query failed: {e}")
    return []


def _uris(items):
    return " ".join(f"<{u}>" for u in items)


def _graph_seed_works():
    """seed URI -> dcmitype URI, a few per content type, preferring works that are in a series."""
    def pick(task):
        type_uri, want, with_series = task
        series = "?w dcterms:isPartOf ?series ." if with_series else ""
        rows = _graph_sparql(SPARQL_PREFIXES + f"""
SELECT DISTINCT ?w WHERE {{
  GRAPH <{NDA_GRAPH}> {{
    ?w a dbo:Work ; dcterms:type <{type_uri}> ; dcterms:creator ?c ; dcterms:title ?t .
    {series}
  }}
}} LIMIT {want}""")
        return [r["w"]["value"] for r in rows]

    seeds = {}
    with ThreadPoolExecutor(max_workers=8) as pool:
        strict = list(pool.map(pick, [(t, n, True) for t, n in GRAPH_SEEDS]))
        for (t, n), found in zip(GRAPH_SEEDS, strict):
            for w in found[:n]:
                seeds[w] = t
        # types with too few series-members: top up without the series requirement
        short = [(t, n) for (t, n), found in zip(GRAPH_SEEDS, strict) if len(found) < n]
        for (t, n), found in zip(short, pool.map(pick, [(t, n, False) for t, n in short])):
            have = sum(1 for v in seeds.values() if v == t)
            for w in found:
                if have >= n:
                    break
                if w not in seeds:
                    seeds[w] = t; have += 1
    return seeds


def _graph_props(subjects, keep, per_subject_limit=200):
    """
    Triples (s, p, o) for each subject, keeping only predicates whose local name
    is in `keep`. One plain query per subject, run in parallel: the endpoint
    answers HTTP 400 to VALUES blocks, and `<s> ?p ?o` is the cheapest lookup
    there is.
    """
    def one(subject):
        found = _graph_sparql(SPARQL_PREFIXES + f"""
SELECT DISTINCT ?p ?o WHERE {{ GRAPH <{NDA_GRAPH}> {{ <{subject}> ?p ?o . }} }} LIMIT {per_subject_limit}""")
        return [{"s": {"value": subject, "type": "uri"}, "p": r["p"], "o": r["o"]}
                for r in found
                if "rdf-syntax-ns#" not in r["p"]["value"]
                and r["p"]["value"].rsplit("/", 1)[-1].rsplit("#", 1)[-1] in keep]
    subjects = list(subjects)
    if not subjects:
        return []
    with ThreadPoolExecutor(max_workers=8) as pool:
        return [row for part in pool.map(one, subjects) for row in part]


def _graph_related_works(pairs, per_anchor):
    """Works linked to each (predicate, anchor) pair — a few per anchor, all in parallel."""
    def one(pair):
        predicate, anchor = pair
        return [r["w"]["value"] for r in _graph_sparql(SPARQL_PREFIXES + f"""
SELECT DISTINCT ?w WHERE {{ GRAPH <{NDA_GRAPH}> {{
  ?w {predicate} <{anchor}> ; dcterms:title ?t . }} }} LIMIT {per_anchor}""")]
    if not pairs:
        return []
    with ThreadPoolExecutor(max_workers=12) as pool:
        return [w for part in pool.map(one, pairs) for w in part]


def _build_graph_sample():
    t0 = _time.time()
    seeds = _graph_seed_works()
    if not seeds:
        return None
    rows = _graph_props(list(seeds), _WORK_KEYS)

    def targets(rows, pred):
        return {r["o"]["value"] for r in rows
                if r["p"]["value"].endswith(pred) and r["o"]["type"] == "uri"}

    creators = targets(rows, "/creator")
    series   = targets(rows, "/isPartOf")

    # More works by the same creators / in the same series → connected clusters.
    pairs = ([("dcterms:isPartOf", x) for x in sorted(series)[:15]] +
             [("dcterms:creator",  x) for x in sorted(creators)[:20]])
    siblings = set(_graph_related_works(pairs, 3)) - set(seeds)
    siblings = set(sorted(siblings)[:GRAPH_MAX_SIBLINGS])
    rows += _graph_props(sorted(siblings), _WORK_KEYS)

    creators = targets(rows, "/creator")
    series   = targets(rows, "/isPartOf")
    name_rows = _graph_props(sorted(creators | series), _NAME_KEYS)

    nodes, edges, seen_edges = {}, [], set()
    work_ids = set(seeds) | siblings

    def node(nid, ntype, label=None):
        if nid not in nodes:
            nodes[nid] = {"id": nid, "type": ntype,
                          "label": label or nid.rstrip("/").split("/")[-1], "props": {}}
        return nodes[nid]

    def edge(s, rel, t):
        if (s, rel, t) not in seen_edges:
            seen_edges.add((s, rel, t))
            edges.append({"s": s, "rel": rel, "t": t})

    for w in work_ids:
        node(w, "work")
    subjects_per_work = Counter()
    creators_per_work = Counter()

    for r in rows:
        s, p, o = r["s"]["value"], r["p"]["value"], r["o"]["value"]
        if s not in work_ids:
            continue
        w, key, is_uri = nodes[s], p.rsplit("/", 1)[-1], r["o"]["type"] == "uri"
        if key == "title" and not is_uri:
            w["label"] = o
        elif key == "creator" and is_uri:
            if creators_per_work[s] < 3:
                creators_per_work[s] += 1
                node(o, "person"); edge(s, "created by", o)
        elif key == "isPartOf" and is_uri:
            node(o, "series", o.rstrip("/").split("/")[-1].replace("_", " ")); edge(s, "part of", o)
        elif key == "subject" and not is_uri and o.strip():
            if subjects_per_work[s] < 2:          # keep the picture readable
                subjects_per_work[s] += 1
                cid = "concept_" + hashlib.md5(o.strip().encode("utf-8")).hexdigest()[:12]
                node(cid, "concept", o.strip()); edge(s, "about", cid)
        elif key == "type":
            if is_uri and o.startswith("http://purl.org/dc/dcmitype/"):
                ct = o.rsplit("/", 1)[-1]
                w["props"]["Content type"] = _CONTENT_TYPE_LABELS.get(ct, ct)
                if ct == "Sound":
                    w["type"] = "sound"
            elif not is_uri:
                w["props"]["Genre"] = o
        elif key == "date" and not is_uri:
            w["props"]["Date"] = o[:10]
        elif key == "publisher" and not is_uri:
            w["props"]["Publisher"] = o
        elif key == "language":
            w["props"]["Language"] = o.rsplit("/", 1)[-1]
        elif key == "description" and not is_uri:
            w["props"]["Description"] = (o[:197] + "…") if len(o) > 200 else o

    # Human-readable names for people and series (first value found wins,
    # preferring foaf:name / rdfs:label / title over the Hungarian-order alternative).
    rank = {"name": 0, "label": 1, "title": 2, "alternative": 3}
    best = {}
    for r in name_rows:
        s, o = r["s"]["value"], r["o"]["value"]
        k = rank.get(r["p"]["value"].rsplit("/", 1)[-1].rsplit("#", 1)[-1], 9)
        if s in nodes and r["o"]["type"] != "uri" and (s not in best or k < best[s][0]):
            best[s] = (k, o)
    for s, (_, label) in best.items():
        nodes[s]["label"] = label

    print(f"[graph] sample: {len(nodes)} nodes, {len(edges)} edges "
          f"({len(seeds)} seeds, {len(siblings)} siblings) in {_time.time()-t0:.1f}s")
    return {
        "nodes": list(nodes.values()),
        "edges": edges,
        "truncated": True,
        "note": "Illustrative sample of the archive — not the complete graph.",
    }


def _get_graph_sample(force=False):
    now = _time.time()
    with _graph_lock:
        if not force and _graph_cache["payload"] and now - _graph_cache["at"] < GRAPH_CACHE_TTL:
            return _graph_cache["payload"]
        payload = _build_graph_sample()
        if payload and payload["nodes"]:
            _graph_cache.update(at=now, payload=payload)   # never cache a failed build
            _save_graph_cache()
        return payload or _graph_cache["payload"]


@app.route("/graph/data")
@viz_only
def graph_data():
    payload = _get_graph_sample()
    if not payload:
        return jsonify({"nodes": [], "edges": [], "truncated": False,
                        "note": "The archive endpoint did not respond."}), 200
    return jsonify(payload)


if ENABLE_VISUALIZATION:
    # Build the sample in the background at start-up so the first visitor
    # doesn't wait for it.
    threading.Thread(target=_get_graph_sample, daemon=True).start()


@app.route("/about")
def about():
    return render_template(
        'about.html',
        endpoint=FUSEKI_ENDPOINT,
        graph_uri=NDA_GRAPH,
        work_count="807,878",
        person_count="37,777",
    )


if __name__ == "__main__":
    app.run(debug=_env_bool("FLASK_DEBUG", False),
            port=int(os.environ.get("PORT", "5001")))