"""Sync official list prices into ``pricing.json``.

This is the optional, user-triggered counterpart to the hand-maintained
price table. It never runs at process start and never talks to the network
unless the operator asks (the ``pricing-sync`` CLI command, or the dashboard
button that posts to ``/api/pricing/sync``).

Rules, the same ones that govern the hand-edited table:

* A model with no parseable official price is left alone. Missing is not
  written as 0, and an unpriced local entry is never deleted just because
  a fetch failed or the vendor page omitted it this time.
* New models are added only when an official source gives both a name and
  a parseable input and output price. A name with no numbers is not enough.
* Only official vendor pages (or their first-party markdown mirrors) are
  consulted. Third-party aggregators are not a source.
* Time-of-day prices (DeepSeek) keep their peak / off-peak split. Flat-rate
  models are recorded at the Standard / short-context / 5-minute-cache
  list, matching the hand-maintained convention.
* Vendors without a reliable machine-readable catalogue cannot discover
  new models automatically. Today that is Qwen: the official page we can
  parse is per-model, so a sync can refresh ``qwen3.8-flash`` but will not
  invent other Qwen rows.

The write still lands in ``pricing.json`` (or, on an installed / frozen
build that cannot write the packaged file, a documented per-user overlay
that :func:`pricing.default_pricing_path` reads back).
"""

from __future__ import annotations

import json
import logging
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone, timedelta
from decimal import Decimal, InvalidOperation
from html import unescape
from pathlib import Path
from typing import Any, Callable, Iterable, Mapping, Sequence

from . import pricing as pricing_mod
from .paths import _running_installed, user_state_dir
from .pricing import BUCKETS, PRICING_PATH, PriceTable, default_pricing_path as _packaged_default_pricing_path

logger = logging.getLogger(__name__)

#: Asia/Shanghai (UTC+8). All "read at" dates in the table are calendar dates
#: in this zone, not UTC.
_SHANGHAI = timezone(timedelta(hours=8), name="Asia/Shanghai")

_USER_AGENT = (
    "agent-token-radar-pricing-sync/1 "
    "(+https://github.com/Zhucy123/agent-token-radar)"
)
_TIMEOUT_SECONDS = 20

Fetcher = Callable[[str], str]


class SyncError(Exception):
    """A fetch or write problem that should be reported, not swallowed."""


class _HttpsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Follow redirects, but never onto a non-HTTPS URL."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: ANN001
        if not str(newurl).lower().startswith("https://"):
            raise SyncError(f"refusing non-HTTPS redirect to {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def today_shanghai() -> str:
    """Today's calendar date in Asia/Shanghai (UTC+8)."""
    return datetime.now(_SHANGHAI).strftime("%Y-%m-%d")


def now_shanghai_label() -> str:
    """A short timestamp with an explicit zone label, for reports."""
    return datetime.now(_SHANGHAI).strftime("%Y-%m-%d %H:%M Asia/Shanghai (UTC+8)")


# ------------------------------------------------------------------ sources

#: Human pricing page (stored in pricing.json) and the URL(s) we actually
#: fetch. First-party markdown mirrors are preferred when a vendor publishes
#: them, because they parse more stably than a JS-rendered HTML shell.
#: ``discovers_new`` is False when the fetchable page is a single known
#: model, not a catalogue.
VENDOR_SOURCES: tuple[dict[str, Any], ...] = (
    {
        "vendor": "openai",
        "page_url": "https://developers.openai.com/api/docs/pricing",
        "fetch_urls": (
            "https://developers.openai.com/api/docs/pricing.md",
            "https://developers.openai.com/api/docs/pricing",
        ),
        "parser": "openai",
        "discovers_new": True,
    },
    {
        "vendor": "anthropic",
        "page_url": "https://platform.claude.com/docs/en/about-claude/pricing",
        "fetch_urls": (
            "https://platform.claude.com/docs/en/about-claude/pricing.md",
            "https://platform.claude.com/docs/en/about-claude/pricing",
        ),
        "parser": "anthropic",
        "discovers_new": True,
    },
    {
        "vendor": "deepseek",
        "page_url": "https://api-docs.deepseek.com/quick_start/pricing",
        "fetch_urls": (
            "https://api-docs.deepseek.com/quick_start/pricing",
        ),
        "parser": "deepseek",
        "discovers_new": True,
    },
    {
        "vendor": "kimi",
        "page_url": "https://platform.kimi.ai/docs/pricing/chat",
        "fetch_urls": (
            "https://platform.kimi.ai/docs/pricing/chat",
        ),
        "parser": "kimi",
        "discovers_new": True,
    },
    {
        "vendor": "zhipu",
        "page_url": "https://docs.z.ai/guides/overview/pricing",
        "fetch_urls": (
            "https://docs.z.ai/guides/overview/pricing.md",
            "https://docs.z.ai/guides/overview/pricing",
        ),
        "parser": "zhipu",
        "discovers_new": True,
    },
    {
        "vendor": "qwen",
        "page_url": "https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash",
        "fetch_urls": (
            "https://www.alibabacloud.com/help/en/model-studio/qwen3-8-flash",
        ),
        "parser": "qwen",
        # The official page is one model at a time; there is no stable
        # machine-readable catalogue of every Qwen row we can trust.
        "discovers_new": False,
    },
)


@dataclass
class OfficialModel:
    """One official list-price row, amounts per 1M tokens in USD."""

    vendor: str
    model_id: str
    input: Decimal
    output: Decimal
    cache_read: Decimal | None = None
    cache_write: Decimal | None = None
    offpeak: dict[str, Decimal] | None = None
    matched: str = ""
    note: str = ""


@dataclass
class SourceResult:
    vendor: str
    page_url: str
    ok: bool
    models: list[OfficialModel] = field(default_factory=list)
    error: str = ""
    discovers_new: bool = True


@dataclass
class FieldChange:
    model: str
    field: str
    old: str
    new: str


@dataclass
class SyncReport:
    """What a sync did (or would do, when dry-run is set)."""

    dry_run: bool
    read_at: str
    written_path: str
    updated: list[FieldChange] = field(default_factory=list)
    added: list[str] = field(default_factory=list)
    unchanged: list[str] = field(default_factory=list)
    kept_unlisted: list[str] = field(default_factory=list)
    skipped_unpriced: list[str] = field(default_factory=list)
    failed_sources: list[dict[str, str]] = field(default_factory=list)
    source_ok: list[str] = field(default_factory=list)
    source_total: int = 0
    discovers_new: list[str] = field(default_factory=list)
    no_auto_discover: list[str] = field(default_factory=list)
    wrote: bool = False

    @property
    def source_coverage(self) -> str:
        ok = len(self.source_ok)
        return f"{ok}/{self.source_total}"

    def as_dict(self) -> dict[str, Any]:
        return {
            "dry_run": self.dry_run,
            "read_at": self.read_at,
            "written_path": self.written_path,
            "wrote": self.wrote,
            "updated": [asdict(c) for c in self.updated],
            "added": list(self.added),
            "unchanged": list(self.unchanged),
            "kept_unlisted": list(self.kept_unlisted),
            "skipped_unpriced": list(self.skipped_unpriced),
            "failed_sources": list(self.failed_sources),
            "source_ok": list(self.source_ok),
            "source_total": self.source_total,
            "source_coverage": self.source_coverage,
            "discovers_new": list(self.discovers_new),
            "no_auto_discover": list(self.no_auto_discover),
            "updated_count": len(self.updated),
            "added_count": len(self.added),
            "failed_count": len(self.failed_sources),
        }


# ------------------------------------------------------------------ fetch

def default_fetch(url: str) -> str:
    """GET an HTTPS URL and return the response body as text."""
    if not url.lower().startswith("https://"):
        raise SyncError(f"only HTTPS sources are accepted: {url}")
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _USER_AGENT,
            # HTML first, on purpose. Mintlify-hosted docs (Kimi) answer
            # ``Accept: text/markdown`` with their machine-readable mirror,
            # and that mirror carries the pricing table as empty
            # ``<table><thead /><tbody /></table>`` stubs because the rows are
            # rendered by JSX on the HTML page. Asking for HTML first returns
            # the page that actually contains the numbers; the parsers strip
            # tags themselves, and every vendor's ``.md`` URL still answers
            # with markdown by extension, so nothing else changes.
            "Accept": "text/html, application/xhtml+xml, text/plain;q=0.8, */*;q=0.5",
        },
        method="GET",
    )
    https = urllib.request.HTTPSHandler(context=ssl.create_default_context())
    opener = urllib.request.build_opener(_HttpsRedirectHandler(), https)
    try:
        with opener.open(req, timeout=_TIMEOUT_SECONDS) as resp:
            final = str(getattr(resp, "geturl", lambda: url)())
            if not final.lower().startswith("https://"):
                raise SyncError(f"refusing non-HTTPS final URL {final}")
            raw = resp.read()
    except SyncError:
        raise
    except urllib.error.HTTPError as exc:
        raise SyncError(f"HTTP {exc.code} for {url}") from exc
    except Exception as exc:  # noqa: BLE001
        raise SyncError(f"{type(exc).__name__}: {exc}") from exc
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


def fetch_source(spec: Mapping[str, Any], fetch: Fetcher) -> tuple[str, str]:
    """Try each fetch URL; return ``(url_used, body)`` or raise SyncError."""
    errors: list[str] = []
    for url in spec["fetch_urls"]:
        try:
            body = fetch(url)
        except SyncError as exc:
            errors.append(f"{url}: {exc}")
            continue
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{url}: {type(exc).__name__}: {exc}")
            continue
        if body and body.strip():
            return url, body
        errors.append(f"{url}: empty body")
    raise SyncError("; ".join(errors) or "no fetch URLs")


# ------------------------------------------------------------------ numbers

def parse_money(cell: Any) -> Decimal | None:
    """Parse a USD amount from a table cell.

    ``Free``, blank, a dash, or a literal 0 are all treated as *missing*,
    never as a price of zero: the table's contract is that an unknown is
    left blank so it cannot be mistaken for a free model. A real $0.003
    (DeepSeek cache-hit) is kept, because it is not zero.
    """
    if cell is None:
        return None
    text = unescape(str(cell)).strip()
    if not text:
        return None
    if re.search(r"\bfree\b", text, re.I):
        return None
    if text in {"-", "—", "–", "N/A", "n/a", "NA", "/"}:
        return None
    m = re.search(r"([0-9]+(?:\.[0-9]+)?)", text.replace(",", ""))
    if not m:
        return None
    try:
        value = Decimal(m.group(1))
    except InvalidOperation:
        return None
    if value == 0:
        return None
    return value


def _dec_str(value: Decimal | None) -> str:
    if value is None:
        return ""
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _json_number(value: Decimal) -> float | int:
    """JSON-friendly number that keeps a useful number of decimals."""
    as_int = int(value)
    if value == as_int:
        return as_int
    return float(value)


def _same_amount(left: Any, right: Any) -> bool:
    a, b = parse_money(left), parse_money(right) if right is not None else None
    # parse_money rejects 0, so compare via Decimal directly when both present
    def _to_dec(raw: Any) -> Decimal | None:
        if raw is None or raw == "":
            return None
        try:
            return Decimal(str(raw))
        except InvalidOperation:
            return parse_money(raw)

    da, db = _to_dec(left), _to_dec(right)
    if da is None and db is None:
        return True
    if da is None or db is None:
        return False
    return da == db


# ------------------------------------------------------------------ parsers

def _markdown_tables(text: str) -> list[list[list[str]]]:
    """Split GitHub-style markdown tables into rows of cells."""
    tables: list[list[list[str]]] = []
    current: list[list[str]] = []
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("|") and line.endswith("|"):
            cells = [c.strip() for c in line.strip("|").split("|")]
            # Skip the |---|---| separator row.
            if cells and all(re.fullmatch(r":?-{3,}:?", c) for c in cells):
                continue
            current.append(cells)
            continue
        if current:
            if len(current) >= 2:
                tables.append(current)
            current = []
    if len(current) >= 2:
        tables.append(current)
    return tables


def _html_to_text(html: str) -> str:
    text = re.sub(r"<script[^>]*>.*?</script>", " ", html, flags=re.I | re.S)
    text = re.sub(r"<style[^>]*>.*?</style>", " ", text, flags=re.I | re.S)
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.I)
    text = re.sub(r"</(?:p|tr|h[1-6])>", "\n", text, flags=re.I)
    text = re.sub(r"<[^>]+>", " ", text)
    text = unescape(text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text


def parse_openai(text: str) -> list[OfficialModel]:
    """Standard / short-context (or flat Input/Output) tables only.

    Batch, fine-tuning, and other product tables are ignored so a sync cannot
    quietly overwrite a Standard row with a half-price Batch figure.
    """
    models: list[OfficialModel] = []
    seen: set[str] = set()
    lower = text.lower()
    # Cut off at the first Batch / Fine-tuning heading so those tables
    # cannot leak into the Standard parse.
    cut = len(text)
    for marker in ("\n### Batch", "\n## Batch", "\n### Fine-tuning", "\n## Fine-tuning"):
        idx = text.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    # If the word "Batch" appears as a section heading earlier in a
    # different spelling, also stop at a line that is just "Batch".
    for m in re.finditer(r"^(?:#{1,6}\s+)?Batch\s*$", text, re.M):
        cut = min(cut, m.start())
        break
    body = text[:cut]
    # If we accidentally cut before any Standard table (some pages lead
    # with a Batch tab), fall back to the full text but skip tables whose
    # heading line above them contains "batch".
    tables = _markdown_tables(body) or _markdown_tables(text)
    for table in tables:
        header = [h.lower() for h in table[0]]
        if not header or "model" not in header[0]:
            continue
        heading_blob = " ".join(header)
        if "training" in heading_blob or "batch" in heading_blob:
            continue
        # Identify columns. Prefer "short context" names.
        def _col(*needles: str) -> int | None:
            for i, h in enumerate(header):
                if all(n in h for n in needles):
                    return i
            return None

        input_i = _col("short context input") or _col("input")
        output_i = _col("short context output") or _col("output")
        cache_i = (
            _col("short context cached input")
            or _col("cached input")
            or _col("cache")
        )
        if input_i is None or output_i is None:
            continue
        # A Batch table we failed to cut still has "short context" columns;
        # reject it if a nearby caption (first cell of a previous 1-col
        # idea) isn't available -- the cut above is the real guard.
        for row in table[1:]:
            if not row or not row[0]:
                continue
            model_id = row[0].strip().strip("`")
            # Drop parenthetical qualifications ("gpt-5.5 (<272K ...)").
            model_id = re.sub(r"\s*\(.*?\)\s*$", "", model_id).strip()
            if not model_id or model_id.lower() in seen:
                continue
            inp = parse_money(row[input_i] if input_i < len(row) else "")
            out = parse_money(row[output_i] if output_i < len(row) else "")
            if inp is None or out is None:
                continue
            cache = None
            if cache_i is not None and cache_i < len(row):
                cache = parse_money(row[cache_i])
            seen.add(model_id.lower())
            models.append(OfficialModel(
                vendor="openai",
                model_id=model_id,
                input=inp,
                output=out,
                cache_read=cache,
                note="Standard, short context.",
            ))
    return models


def _anthropic_slug(name: str) -> str | None:
    """'Claude Sonnet 5.5' -> 'claude-sonnet-5-5'. Conservative."""
    # Turn [text](url) into text so a "limited availability" or "retired"
    # annotation does not leak a URL into the slug.
    base = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", name)
    base = re.sub(r"<sup>.*?</sup>", " ", base, flags=re.I | re.S)
    base = re.sub(r"\s*\(.*?\)\s*", " ", base).strip()
    base = re.sub(r"^Claude\s+", "", base, flags=re.I).strip()
    if not base:
        return None
    slug = base.lower().replace(".", "-")
    slug = re.sub(r"[\s_]+", "-", slug)
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if not re.fullmatch(r"[a-z0-9-]+", slug):
        return None
    if not slug.startswith("claude-"):
        slug = "claude-" + slug
    return slug


def parse_anthropic(text: str) -> list[OfficialModel]:
    models: list[OfficialModel] = []
    seen: set[str] = set()
    for table in _markdown_tables(text):
        header = [h.lower() for h in table[0]]
        if not header or "model" not in header[0]:
            continue
        def _col(*needles: str) -> int | None:
            for i, h in enumerate(header):
                if all(n in h for n in needles):
                    return i
            return None

        input_i = _col("base input") or _col("input")
        output_i = _col("output")
        cache_r = _col("cache hits") or _col("cache hit")
        cache_w = _col("5m cache") or _col("5-min") or _col("5m")
        if input_i is None or output_i is None:
            continue
        for row in table[1:]:
            if not row or not row[0]:
                continue
            display = row[0].strip()
            slug = _anthropic_slug(display)
            if not slug or slug in seen:
                # A second tier of the same slug (Haiku 5.5 over 100k) is
                # skipped rather than overwriting the default / short tier.
                if slug and slug in seen:
                    continue
                continue
            inp = parse_money(row[input_i] if input_i < len(row) else "")
            out = parse_money(row[output_i] if output_i < len(row) else "")
            if inp is None or out is None:
                continue
            cache = parse_money(row[cache_r]) if cache_r is not None and cache_r < len(row) else None
            write = parse_money(row[cache_w]) if cache_w is not None and cache_w < len(row) else None
            seen.add(slug)
            note = "5m cache write." if write is not None else ""
            models.append(OfficialModel(
                vendor="anthropic",
                model_id=slug,
                input=inp,
                output=out,
                cache_read=cache,
                cache_write=write,
                note=note,
            ))
    return models


def parse_deepseek(text: str) -> list[OfficialModel]:
    """Peak / off-peak list prices for the current DeepSeek API models."""
    # Prefer a text form: the official page is an HTML table that also
    # survives conversion to a single paragraph of numbers.
    blob = text
    if "<html" in text.lower() or "<table" in text.lower():
        blob = _html_to_text(text)
    # Model ids as advertised for the API.
    ids = []
    for m in re.finditer(r"\b(deepseek-flash|deepseek-v4-pro|deepseek-[a-z0-9._-]+)\b", blob, re.I):
        name = m.group(1).lower()
        if name not in ids and name not in {
            "deepseek-v4-flash", "deepseek-v4-flash-vision-exp",
        }:
            # Legacy names are aliases of flash, not their own official rows.
            ids.append(name)
    # Keep the two current API names first when present; ignore search/tts etc.
    preferred = [n for n in ids if n in {"deepseek-flash", "deepseek-v4-pro"}]
    if len(preferred) >= 2:
        ids = preferred
    elif preferred:
        # If the page only lists one of the two plus extras, still just use
        # the known API names we actually found.
        ids = preferred

    def _money_seq(label: str) -> list[Decimal]:
        # e.g. "CACHE HIT ... OFF-PEAK $0.003 $0.022" or "OFF-PEAK $0.003 $0.022"
        pattern = re.compile(
            label + r".{0,80}?\$?\s*([0-9]+(?:\.[0-9]+)?)\s+\$?\s*([0-9]+(?:\.[0-9]+)?)",
            re.I | re.S,
        )
        m = pattern.search(blob)
        if not m:
            return []
        out = []
        for g in m.groups():
            val = parse_money(g)
            if val is None:
                return []
            out.append(val)
        return out

    # The published table is two columns (flash, pro) in that order.
    hit_off = _money_seq(r"CACHE HIT\)?\s*(?:TOKENS)?\s*OFF-PEAK") or _money_seq(
        r"1M INPUT TOKENS \(CACHE HIT\)\s*OFF-PEAK"
    )
    hit_peak = _money_seq(r"CACHE HIT\)?\s*(?:TOKENS)?\s*PEAK") or _money_seq(
        r"1M INPUT TOKENS \(CACHE HIT\)\s*PEAK"
    )
    miss_off = _money_seq(r"CACHE MISS\)?\s*(?:TOKENS)?\s*OFF-PEAK") or _money_seq(
        r"1M INPUT TOKENS \(CACHE MISS\)\s*OFF-PEAK"
    )
    miss_peak = _money_seq(r"CACHE MISS\)?\s*(?:TOKENS)?\s*PEAK") or _money_seq(
        r"1M INPUT TOKENS \(CACHE MISS\)\s*PEAK"
    )
    out_off = _money_seq(r"OUTPUT TOKENS\s*OFF-PEAK")
    out_peak = _money_seq(r"OUTPUT TOKENS\s*PEAK")

    # A looser fallback: find the first run of eight money values after
    # "PRICING" in the order the official table uses (hit-off, hit-peak,
    # miss-off, miss-peak, out-off, out-peak) × 2 models... actually the
    # page lists both models as sibling cells per row:
    #   CACHE HIT OFF-PEAK  flash_off  pro_off
    #   CACHE HIT PEAK      flash_peak pro_peak
    # so each _money_seq already returns [flash, pro].
    if not (miss_peak and out_peak and ids):
        # One more attempt with a compacted label search on the whole blob.
        compact = re.sub(r"\s+", " ", blob)
        row = re.search(
            r"CACHE HIT[^\d$]{0,40}OFF-PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)\s+"
            r"PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)\s+"
            r".*?CACHE MISS[^\d$]{0,40}OFF-PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)\s+"
            r"PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)\s+"
            r".*?OUTPUT TOKENS\s+OFF-PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)\s+"
            r"PEAK\s+\$?([0-9.]+)\s+\$?([0-9.]+)",
            compact,
            re.I,
        )
        if row:
            nums = [parse_money(g) for g in row.groups()]
            if all(n is not None for n in nums):
                hit_off = [nums[0], nums[1]]  # type: ignore[list-item]
                hit_peak = [nums[2], nums[3]]  # type: ignore[list-item]
                miss_off = [nums[4], nums[5]]  # type: ignore[list-item]
                miss_peak = [nums[6], nums[7]]  # type: ignore[list-item]
                out_off = [nums[8], nums[9]]  # type: ignore[list-item]
                out_peak = [nums[10], nums[11]]  # type: ignore[list-item]

    versions = {}
    for m in re.finditer(
        r"(DeepSeek-V[0-9.]+-[A-Za-z0-9-]+)",
        blob,
    ):
        ver = m.group(1)
        low = ver.lower()
        if "flash" in low and "flash" not in versions:
            versions["flash"] = ver
        elif "pro" in low and "pro" not in versions:
            versions["pro"] = ver

    models: list[OfficialModel] = []
    if not (ids and miss_peak and out_peak):
        return models
    n = min(len(ids), len(miss_peak), len(out_peak))
    for i in range(n):
        mid = ids[i]
        inp = miss_peak[i]
        out = out_peak[i]
        cache = hit_peak[i] if hit_peak and i < len(hit_peak) else None
        off: dict[str, Decimal] = {}
        if miss_off and i < len(miss_off):
            off["input"] = miss_off[i]
        if out_off and i < len(out_off):
            off["output"] = out_off[i]
        if hit_off and i < len(hit_off):
            off["cache_read"] = hit_off[i]
        kind = "flash" if "flash" in mid else ("pro" if "pro" in mid else "")
        matched = versions.get(kind, "")
        models.append(OfficialModel(
            vendor="deepseek",
            model_id=mid,
            input=inp,
            output=out,
            cache_read=cache,
            offpeak=off or None,
            matched=matched,
            note="Peak rate; offpeak half.",
        ))
    return models


_KIMI_ROW_RE = re.compile(
    r"(?:children|code):`?(kimi-[a-z0-9][a-z0-9._-]*)`?"
    r"(?:\}\)|</(?:code|a)>)?"
    r"[,\]\)]{0,6}"
    r"(?:[,]\s*`\$?([0-9]+(?:\.[0-9]+)?)\s*/\s*MTok`\s*){2,5}",
    re.I,
)


def parse_kimi(text: str) -> list[OfficialModel]:
    """Kimi's Mintlify page embeds the table as JS row literals or HTML."""
    models: list[OfficialModel] = []
    seen: set[str] = set()

    # Preferred: the compiled JS rows
    #   children:`kimi-k3.1-pro`}),`$2.00 / MTok`,`$10.00 / MTok`,...
    row_re = re.compile(
        r"(?:children|`|code>):`?(kimi-[a-z0-9][a-z0-9._-]*)`?\s*"
        r"(?:\}\)|</(?:code|a)>)?"
        r"\s*(?:,\s*\$?`?\$?([0-9]+(?:\.[0-9]+)?)\s*/\s*MTok`?){2,6}",
        re.I,
    )
    # The regex above with a repeated capturing group only keeps the last
    # amount. Pull each row out, then extract every amount inside it.
    finder = re.compile(
        r"(?:children:`|`|>)(kimi-[a-z0-9][a-z0-9._-]*)`?"
        r"((?:[^`]{0,20}`\$[0-9.]+ / MTok`){2,6})",
        re.I,
    )
    for m in finder.finditer(text):
        mid = m.group(1).lower()
        amounts = [parse_money(x) for x in re.findall(r"\$([0-9]+(?:\.[0-9]+)?)", m.group(2))]
        amounts = [a for a in amounts if a is not None]
        if mid in seen or len(amounts) < 2:
            continue
        seen.add(mid)
        inp, out = amounts[0], amounts[1]
        cache = amounts[2] if len(amounts) >= 3 else None
        write = amounts[3] if len(amounts) >= 4 else None  # 5m writes, not 1h
        models.append(OfficialModel(
            vendor="kimi",
            model_id=mid,
            input=inp,
            output=out,
            cache_read=cache,
            cache_write=write,
            note="5m cache write." if write is not None else "",
        ))

    if models:
        return models

    # Fallback: markdown-style or HTML-stripped tables.
    blob = _html_to_text(text) if "<" in text else text
    for table in _markdown_tables(blob):
        header = [h.lower() for h in table[0]]
        if not header:
            continue
        if not any("model" in h or "kimi" in h for h in header):
            continue
        input_i = next((i for i, h in enumerate(header) if h == "input" or h.startswith("input")), 1)
        output_i = next((i for i, h in enumerate(header) if h.startswith("output")), 2)
        for row in table[1:]:
            mid = re.sub(r"[^a-z0-9._-]", "", (row[0] if row else "").lower())
            if not mid.startswith("kimi-") or mid in seen:
                continue
            inp = parse_money(row[input_i] if input_i < len(row) else "")
            out = parse_money(row[output_i] if output_i < len(row) else "")
            if inp is None or out is None:
                continue
            seen.add(mid)
            models.append(OfficialModel(
                vendor="kimi", model_id=mid, input=inp, output=out,
            ))
    return models


def _zhipu_slug(name: str) -> str | None:
    base = re.sub(r"\s*\(.*?\)\s*", " ", name).strip()
    slug = base.lower().replace(" ", "-")
    slug = re.sub(r"-{2,}", "-", slug).strip("-")
    if not re.fullmatch(r"[a-z0-9.+-]+", slug):
        return None
    return slug


def parse_zhipu(text: str) -> list[OfficialModel]:
    models: list[OfficialModel] = []
    seen: set[str] = set()
    body = text
    if "<html" in text.lower():
        body = _html_to_text(text)
        # Also try to keep any markdown tables already in the source.
        body = text + "\n" + body
    for table in _markdown_tables(body):
        header = [h.lower() for h in table[0]]
        if not header or "model" not in header[0]:
            continue
        if "input" not in " ".join(header) or "output" not in " ".join(header):
            continue

        def _col(*needles: str) -> int | None:
            for i, h in enumerate(header):
                if all(n in h for n in needles):
                    return i
            return None

        input_i = _col("input")
        output_i = _col("output")
        cache_i = _col("cached input") or _col("cache")
        # "Cached Input Storage" is a different column; do not use it as
        # cache_read. Prefer the earlier "Cached Input" hit.
        if cache_i is not None and "storage" in header[cache_i]:
            cache_i = next(
                (i for i, h in enumerate(header)
                 if "cached input" in h and "storage" not in h),
                None,
            )
        if input_i is None or output_i is None:
            continue
        # Image / per-video tables have a "price" column and no input --
        # already skipped by the input/output check.
        for row in table[1:]:
            if not row or not row[0]:
                continue
            slug = _zhipu_slug(row[0])
            if not slug or slug in seen:
                continue
            inp = parse_money(row[input_i] if input_i < len(row) else "")
            out = parse_money(row[output_i] if output_i < len(row) else "")
            if inp is None or out is None:
                # Official "Free" rows are skipped, not recorded as $0.
                continue
            cache = parse_money(row[cache_i]) if cache_i is not None and cache_i < len(row) else None
            seen.add(slug)
            models.append(OfficialModel(
                vendor="zhipu",
                model_id=slug,
                input=inp,
                output=out,
                cache_read=cache,
                note="Z.AI international (USD) list.",
            ))
    return models


def parse_qwen(text: str) -> list[OfficialModel]:
    """Beijing-region USD list for the model documented on this page.

    New Qwen models are not discovered here: the official help centre is
    organised as one page per model, and there is no stable catalogue we
    can parse without guessing.
    """
    blob = _html_to_text(text) if "<" in text else text
    # Start at the Pricing section. The same page lists context-window
    # limits (Max Input Length 991808, ...) earlier, and a loose "Input"
    # search would treat those as dollar amounts.
    priced = re.search(r"\bPricing\b", blob)
    body = blob[priced.start():] if priced else blob
    m = re.search(
        r"China\s*\(\s*Beijing\s*\)(.{0,2000}?)(?:\n\s*Singapore\b|\n\s*Hong Kong\b|\n\s*Germany\b|\n\s*Japan\b|\n\s*US\s*\(|\Z)",
        body,
        re.I | re.S,
    )
    region = m.group(1) if m else body

    def _item(*labels: str) -> Decimal | None:
        for label in labels:
            pat = re.compile(
                re.escape(label) + r"\s+([0-9]+(?:\.[0-9]+)?)\s+Per\s+1M\s+tokens",
                re.I,
            )
            found = pat.search(region)
            if found:
                val = parse_money(found.group(1))
                if val is not None:
                    return val
        return None

    inp = _item("Input")
    out = _item("Output")
    cache = _item("Input(Implicit Cache)", "Implicit Cache", "Explicit Cache Read")
    write = _item("Explicit Cache Creation", "Cache Creation")
    if inp is None or out is None:
        return []
    # The documented model id on this page is qwen3.8-flash.
    mid = "qwen3.8-flash"
    named = re.search(r"\b(qwen[0-9][a-z0-9.]*(?:-[a-z0-9.]+)?)\b", blob, re.I)
    if named:
        mid = named.group(1).lower()
    return [OfficialModel(
        vendor="qwen",
        model_id=mid,
        input=inp,
        output=out,
        cache_read=cache,
        cache_write=write,
        note="China (Beijing) region, USD list.",
    )]


PARSERS: dict[str, Callable[[str], list[OfficialModel]]] = {
    "openai": parse_openai,
    "anthropic": parse_anthropic,
    "deepseek": parse_deepseek,
    "kimi": parse_kimi,
    "zhipu": parse_zhipu,
    "qwen": parse_qwen,
}


# ------------------------------------------------------------------ merge

def collect_official(
    fetch: Fetcher,
    sources: Sequence[Mapping[str, Any]] | None = None,
) -> list[SourceResult]:
    results: list[SourceResult] = []
    for spec in sources or VENDOR_SOURCES:
        vendor = str(spec["vendor"])
        page = str(spec["page_url"])
        discovers = bool(spec.get("discovers_new", True))
        try:
            _, body = fetch_source(spec, fetch)
            parser = PARSERS[str(spec["parser"])]
            models = parser(body)
            if not models:
                results.append(SourceResult(
                    vendor=vendor, page_url=page, ok=False,
                    error="parsed no priced models",
                    discovers_new=discovers,
                ))
                continue
            results.append(SourceResult(
                vendor=vendor, page_url=page, ok=True,
                models=models, discovers_new=discovers,
            ))
        except SyncError as exc:
            results.append(SourceResult(
                vendor=vendor, page_url=page, ok=False,
                error=str(exc), discovers_new=discovers,
            ))
        except Exception as exc:  # noqa: BLE001
            logger.exception("parser failed for %s", vendor)
            results.append(SourceResult(
                vendor=vendor, page_url=page, ok=False,
                error=f"{type(exc).__name__}: {exc}",
                discovers_new=discovers,
            ))
    return results


def _local_keys_for(official: OfficialModel, models: Mapping[str, Any]) -> list[str]:
    """Existing table keys that should share this official row's price.

    Matching is conservative: an exact (case-insensitive) key, a gateway
    prefix (``workbuddy/official-id``), or a DeepSeek-style ``matched``
    version id. Similar names are never collapsed.
    """
    keys: list[str] = []
    oid = official.model_id.lower()
    matched = (official.matched or "").lower()
    for key, entry in models.items():
        if not isinstance(entry, Mapping):
            continue
        if str(entry.get("vendor") or "").lower() != official.vendor:
            continue
        low = key.lower()
        if low == oid or low.endswith("/" + oid):
            keys.append(key)
            continue
        if matched and str(entry.get("matched") or "").lower() == matched:
            keys.append(key)
    return keys


def _apply_fields(entry: dict[str, Any], official: OfficialModel) -> list[tuple[str, str, str]]:
    """Write official amounts onto one local entry. Returns field changes."""
    changes: list[tuple[str, str, str]] = []

    def maybe(field_name: str, new_val: Decimal | None) -> None:
        if new_val is None:
            return
        old = entry.get(field_name)
        if _same_amount(old, new_val):
            return
        changes.append((field_name, _dec_str(parse_money(old) or (Decimal(str(old)) if old not in (None, "") else None)), _dec_str(new_val)))
        # If old was None, still a change (filling a previously missing
        # official field is allowed; filling a missing one with 0 is not,
        # and parse_money already rejected 0).
        entry[field_name] = _json_number(new_val)

    maybe("input", official.input)
    maybe("output", official.output)
    maybe("cache_read", official.cache_read)
    maybe("cache_write", official.cache_write)
    if official.offpeak:
        existing = entry.get("offpeak")
        if not isinstance(existing, dict):
            existing = {}
            entry["offpeak"] = existing
        for bucket, amount in official.offpeak.items():
            if bucket not in BUCKETS and bucket not in {"input", "output", "cache_read", "cache_write"}:
                continue
            old = existing.get(bucket)
            if _same_amount(old, amount):
                continue
            changes.append((f"offpeak.{bucket}", _dec_str(parse_money(old) or None) if old is not None else "", _dec_str(amount)))
            existing[bucket] = _json_number(amount)
    if official.matched and not entry.get("matched"):
        entry["matched"] = official.matched
    if official.note and not entry.get("note"):
        entry["note"] = official.note
    if "currency" not in entry:
        entry["currency"] = "USD"
    if "vendor" not in entry:
        entry["vendor"] = official.vendor
    return changes


def merge_into(
    data: dict[str, Any],
    results: Sequence[SourceResult],
    *,
    read_date: str,
) -> SyncReport:
    """Apply official rows to a pricing.json-shaped dict. Never deletes."""
    models: dict[str, Any] = dict(data.get("models") or {})
    data["models"] = models
    sources = dict(data.get("sources") or {})
    data["sources"] = sources

    report = SyncReport(
        dry_run=False,
        read_at=read_date,
        written_path="",
        source_total=len(results),
    )
    official_ids_by_vendor: dict[str, set[str]] = {}
    matched_vendors: set[str] = set()

    for result in results:
        if result.discovers_new:
            report.discovers_new.append(result.vendor)
        else:
            report.no_auto_discover.append(result.vendor)
        if not result.ok:
            report.failed_sources.append({
                "vendor": result.vendor,
                "url": result.page_url,
                "error": result.error,
            })
            continue
        report.source_ok.append(result.vendor)
        official_ids_by_vendor.setdefault(result.vendor, set())
        src = dict(sources.get(result.vendor) or {})
        src["url"] = result.page_url
        src["currency"] = src.get("currency") or "USD"
        src["read"] = read_date
        sources[result.vendor] = src

        for official in result.models:
            official_ids_by_vendor[result.vendor].add(official.model_id.lower())
            keys = _local_keys_for(official, models)
            if keys:
                matched_vendors.add(result.vendor)
                any_change = False
                for key in keys:
                    entry = dict(models[key])
                    changes = _apply_fields(entry, official)
                    models[key] = entry
                    if changes:
                        any_change = True
                        for field_name, old, new in changes:
                            report.updated.append(FieldChange(key, field_name, old, new))
                    else:
                        if key not in report.unchanged:
                            report.unchanged.append(key)
                if not any_change and official.model_id not in report.unchanged and official.model_id.lower() not in {k.lower() for k in report.unchanged}:
                    pass
                continue
            if not result.discovers_new:
                # A per-model page that named something we do not already
                # carry is not added: we would be guessing the local key.
                report.skipped_unpriced.append(
                    f"{result.vendor}:{official.model_id} (no catalogue for new models)"
                )
                continue
            # Brand-new official model, with a parseable input and output.
            entry: dict[str, Any] = {
                "vendor": official.vendor,
                "currency": "USD",
                "input": _json_number(official.input),
                "output": _json_number(official.output),
            }
            if official.cache_read is not None:
                entry["cache_read"] = _json_number(official.cache_read)
            if official.cache_write is not None:
                entry["cache_write"] = _json_number(official.cache_write)
            if official.offpeak:
                entry["offpeak"] = {k: _json_number(v) for k, v in official.offpeak.items()}
            if official.matched:
                entry["matched"] = official.matched
            if official.note:
                entry["note"] = official.note
            models[official.model_id] = entry
            report.added.append(official.model_id)

    # Local rows whose vendor was fetched successfully but that did not
    # appear on the official list: keep them, and say so.
    for key, entry in models.items():
        if not isinstance(entry, Mapping):
            continue
        vendor = str(entry.get("vendor") or "")
        if vendor not in official_ids_by_vendor:
            continue  # vendor failed, or is not in this sync
        ids = official_ids_by_vendor[vendor]
        low = key.lower()
        tail = low.split("/")[-1]
        matched = str(entry.get("matched") or "").lower()
        listed = (
            low in ids
            or tail in ids
            or (matched and any(
                (m.matched or "").lower() == matched
                for res in results if res.vendor == vendor
                for m in res.models
            ))
        )
        if not listed and key not in report.added:
            if key not in report.kept_unlisted and key not in report.unchanged:
                report.kept_unlisted.append(key)

    if report.source_ok:
        data["_updated"] = read_date
    return report


# ------------------------------------------------------------------ write path

def default_pricing_path() -> Path:
    """The price table the running process should read. See pricing.py."""
    return _packaged_default_pricing_path()


def resolve_write_path(preferred: Path | None = None) -> Path:
    """Where a sync should persist the table."""
    if preferred is not None:
        return preferred
    if _running_installed():
        return user_state_dir() / "pricing.json"
    if _can_write(PRICING_PATH):
        return PRICING_PATH
    return user_state_dir() / "pricing.json"


def _can_write(path: Path) -> bool:
    try:
        if path.is_file():
            return os_access_write(path)
        parent = path.parent
        return parent.is_dir() and os_access_write(parent)
    except OSError:
        return False


def os_access_write(path: Path) -> bool:
    import os
    return os.access(path, os.W_OK)


def dump_pricing(data: Mapping[str, Any], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, ensure_ascii=False, indent=2)
    if not text.endswith("\n"):
        text += "\n"
    path.write_text(text, encoding="utf-8")


def load_pricing_data(path: Path | None = None) -> tuple[dict[str, Any], Path]:
    p = path or default_pricing_path()
    with open(p, encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise SyncError(f"pricing table at {p} is not an object")
    return data, p


def sync_prices(
    *,
    dry_run: bool = False,
    path: Path | None = None,
    fetch: Fetcher | None = None,
    sources: Sequence[Mapping[str, Any]] | None = None,
    read_date: str | None = None,
) -> SyncReport:
    """Fetch official pages, merge, and optionally write the table.

    ``fetch`` is injected by tests so a fixture can stand in for the
    network. Production uses :func:`default_fetch`.
    """
    data, read_path = load_pricing_data(path)
    results = collect_official(fetch or default_fetch, sources)
    report = merge_into(data, results, read_date=read_date or today_shanghai())
    write_to = resolve_write_path(path)
    report.written_path = str(write_to)
    report.dry_run = dry_run
    if dry_run:
        return report
    if not report.source_ok and not report.updated and not report.added:
        # Nothing trustworthy to persist. Leave the file alone.
        return report
    dump_pricing(data, write_to)
    report.wrote = True
    return report


def format_report(report: SyncReport, *, lang: str = "zh") -> str:
    """A human-readable summary of a sync, in Chinese or English."""
    zh = lang == "zh"
    lines: list[str] = []
    if zh:
        lines.append(f"官网价格同步（查看时间 {report.read_at}，Asia/Shanghai UTC+8）")
        if report.dry_run:
            lines.append("（试运行，未写入文件）")
        lines.append(f"来源覆盖率：{report.source_coverage}")
        if report.wrote:
            lines.append(f"已写入：{report.written_path}")
        elif not report.dry_run:
            lines.append("未写入文件（没有可采信的来源结果，或无需改动）。")
        if report.updated:
            lines.append(f"更新了 {len(report.updated)} 项价格：")
            for c in report.updated:
                lines.append(f"  - {c.model} {c.field}: {c.old or '（空）'} → {c.new}")
        else:
            lines.append("现有条目的价格没有变化。")
        if report.added:
            lines.append("新增 Model：")
            for name in report.added:
                lines.append(f"  - {name}")
        else:
            lines.append("没有新增 Model。")
        if report.kept_unlisted:
            lines.append(
                "以下本地条目本次未出现在已成功读取的官网列表中，已保留原价（未删除）："
            )
            for name in report.kept_unlisted:
                lines.append(f"  - {name}")
        if report.failed_sources:
            lines.append("失败的来源（对应本地价格未改动）：")
            for item in report.failed_sources:
                lines.append(f"  - {item['vendor']}: {item['error']}")
        if report.no_auto_discover:
            lines.append(
                "不会自动发现新 Model 的厂商（无稳定的机器可读目录）："
                + "、".join(report.no_auto_discover)
            )
        lines.append("查不到的价格不会写成 0；未覆盖的用量仍以覆盖率显示。")
    else:
        lines.append(f"Official price sync (read {report.read_at}, Asia/Shanghai UTC+8)")
        if report.dry_run:
            lines.append("(dry run, nothing was written)")
        lines.append(f"Source coverage: {report.source_coverage}")
        if report.wrote:
            lines.append(f"Wrote: {report.written_path}")
        elif not report.dry_run:
            lines.append("Did not write (no trusted source result, or nothing to change).")
        if report.updated:
            lines.append(f"Updated {len(report.updated)} price field(s):")
            for c in report.updated:
                lines.append(f"  - {c.model} {c.field}: {c.old or '(empty)'} -> {c.new}")
        else:
            lines.append("No existing price fields changed.")
        if report.added:
            lines.append("New models:")
            for name in report.added:
                lines.append(f"  - {name}")
        else:
            lines.append("No new models were added.")
        if report.kept_unlisted:
            lines.append(
                "Local entries not on a successfully fetched official list were kept:"
            )
            for name in report.kept_unlisted:
                lines.append(f"  - {name}")
        if report.failed_sources:
            lines.append("Failed sources (local prices for those vendors were left alone):")
            for item in report.failed_sources:
                lines.append(f"  - {item['vendor']}: {item['error']}")
        if report.no_auto_discover:
            lines.append(
                "Vendors that cannot auto-discover new models (no stable machine-readable catalogue): "
                + ", ".join(report.no_auto_discover)
            )
        lines.append("A price that cannot be read is never written as 0; coverage still shows the gap.")
    return "\n".join(lines)
