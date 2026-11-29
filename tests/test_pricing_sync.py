"""Official price sync: parsers, merge rules, and the CLI.

The network is never used. Every official page is a fixture, so a new
model can be shown to land (and a fictional name that is not on the page
can be shown not to) without depending on whatever a vendor published
today.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import tempfile
import unittest
from decimal import Decimal
from pathlib import Path
from unittest import mock

from agent_token_radar import cli
from agent_token_radar.i18n import STRINGS
from agent_token_radar.pricing_sync import (
    OfficialModel,
    SourceResult,
    VENDOR_SOURCES,
    format_report,
    merge_into,
    parse_anthropic,
    parse_deepseek,
    parse_kimi,
    parse_money,
    parse_openai,
    parse_qwen,
    parse_zhipu,
    sync_prices,
)

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = ROOT / "tests" / "fixtures" / "official_prices"


def _fx(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


def _local_copy(dest: Path) -> Path:
    src = FIXTURES / "local_pricing.json"
    path = dest / "pricing.json"
    shutil.copy(src, path)
    return path


class ParseMoneyTests(unittest.TestCase):
    def test_plain_and_mtok(self) -> None:
        self.assertEqual(parse_money("$2.00 / MTok"), Decimal("2.00"))
        self.assertEqual(parse_money("0.113"), Decimal("0.113"))
        self.assertEqual(parse_money("$0.003"), Decimal("0.003"))

    def test_missing_is_not_zero(self) -> None:
        for cell in ("", "-", "—", "Free", "Limited-time Free", "$0", "$0.00", None):
            self.assertIsNone(parse_money(cell), cell)


class OpenAIParserTests(unittest.TestCase):
    def test_standard_short_context_and_a_new_model(self) -> None:
        models = {m.model_id: m for m in parse_openai(_fx("openai.md"))}
        self.assertIn("gpt-6.2-sol", models)
        self.assertEqual(models["gpt-6.2-sol"].input, Decimal("2.00"))
        self.assertEqual(models["gpt-6.2-sol"].output, Decimal("10.00"))
        self.assertEqual(models["gpt-6.2-sol"].cache_read, Decimal("0.10"))
        # A model that is on the official Standard table is picked up, even
        # if the local table has never heard of it. The name is deliberately
        # a fixture id, not a real (or fictional-user) model.
        self.assertEqual(models["gpt-9-fixture"].input, Decimal("3.00"))
        self.assertEqual(models["gpt-9-fixture"].output, Decimal("12.00"))

    def test_batch_prices_are_ignored(self) -> None:
        models = {m.model_id: m for m in parse_openai(_fx("openai.md"))}
        # If the Batch table leaked, gpt-6.2-sol would be $1 / $5.
        self.assertEqual(models["gpt-6.2-sol"].input, Decimal("2.00"))
        self.assertEqual(models["gpt-9-fixture"].input, Decimal("3.00"))

    def test_fictional_name_is_not_invented(self) -> None:
        models = parse_openai(_fx("openai.md"))
        ids = {m.model_id.lower() for m in models}
        self.assertNotIn("gpt7 sol", ids)
        self.assertNotIn("gpt-7-sol", ids)
        self.assertNotIn("gpt7-sol", ids)


class AnthropicParserTests(unittest.TestCase):
    def test_slug_and_5m_cache_write(self) -> None:
        models = {m.model_id: m for m in parse_anthropic(_fx("anthropic.md"))}
        s = models["claude-sonnet-5-5"]
        self.assertEqual((s.input, s.output, s.cache_read, s.cache_write),
                         (Decimal("2"), Decimal("10"), Decimal("0.10"), Decimal("2.50")))
        s5 = models["claude-sonnet-5"]
        self.assertEqual(s5.cache_read, Decimal("0.20"))

    def test_second_tier_does_not_overwrite_the_default(self) -> None:
        models = {m.model_id: m for m in parse_anthropic(_fx("anthropic.md"))}
        # The over-100k Haiku 5.5 row slugs to the same id; the default
        # (up-to-100k / short) row must be the one that is kept.
        h = models["claude-haiku-5-5"]
        self.assertEqual(h.input, Decimal("0.10"))
        self.assertEqual(h.output, Decimal("0.50"))


class DeepSeekParserTests(unittest.TestCase):
    def test_peak_and_offpeak(self) -> None:
        models = {m.model_id: m for m in parse_deepseek(_fx("deepseek.html"))}
        flash = models["deepseek-flash"]
        self.assertEqual(flash.input, Decimal("0.3"))
        self.assertEqual(flash.output, Decimal("1.2"))
        self.assertEqual(flash.cache_read, Decimal("0.006"))
        self.assertEqual(flash.offpeak["input"], Decimal("0.15"))
        self.assertEqual(flash.offpeak["output"], Decimal("0.6"))
        self.assertEqual(flash.offpeak["cache_read"], Decimal("0.003"))
        self.assertEqual(flash.matched, "DeepSeek-V4.1-Flash-1017")
        pro = models["deepseek-v4-pro"]
        self.assertEqual(pro.input, Decimal("1.32"))
        self.assertEqual(pro.output, Decimal("3.96"))


class KimiParserTests(unittest.TestCase):
    def test_rows_and_a_new_model(self) -> None:
        models = {m.model_id: m for m in parse_kimi(_fx("kimi.html"))}
        pro = models["kimi-k3.1-pro"]
        self.assertEqual((pro.input, pro.output, pro.cache_read, pro.cache_write),
                         (Decimal("2.00"), Decimal("10.00"), Decimal("0.20"), Decimal("2.00")))
        self.assertEqual(models["kimi-k3"].input, Decimal("3.00"))
        # New official id from the fixture, not a hallucinated name.
        self.assertEqual(models["kimi-k4-fixture"].input, Decimal("1.25"))
        self.assertEqual(models["kimi-k4-fixture"].output, Decimal("6.00"))

    def test_markdown_mirror_has_the_tables_stubbed_out(self) -> None:
        """Kimi's `.md` mirror is NOT a usable source, so ask for HTML.

        Mintlify renders the pricing rows in JSX, and its markdown mirror keeps
        the tables as empty ``<table><thead /><tbody /></table>`` stubs. A sync
        that asked for ``text/markdown`` first therefore parsed zero Kimi
        models and reported that vendor as a failed source, every time. This
        fixture is the live mirror captured on 2026-11-29; it must stay
        unparseable so the HTML-first request is not "simplified" back.
        """
        self.assertEqual(parse_kimi(_fx("kimi_markdown_mirror.html")), [])


class FetchRequestTests(unittest.TestCase):
    def _captured_headers(self) -> dict:
        from agent_token_radar import pricing_sync

        captured: dict[str, str] = {}

        class _FakeOpener:
            def open(self, req, timeout=None):  # noqa: ANN001, ANN202
                captured.update({k.lower(): v for k, v in req.header_items()})
                raise OSError("stop here")

        with mock.patch.object(pricing_sync.urllib.request, "build_opener",
                               return_value=_FakeOpener()):
            with self.assertRaises(pricing_sync.SyncError):
                pricing_sync.default_fetch("https://platform.kimi.ai/docs/pricing/chat")
        return captured

    def test_html_is_preferred_over_markdown(self) -> None:
        """Asking for markdown first loses Kimi's rows entirely (see above)."""
        accept = self._captured_headers().get("accept", "")
        self.assertTrue(accept.startswith("text/html"), accept)
        # The markdown mirror may still be offered as a lower-priority type.
        html_at = accept.find("text/html")
        md_at = accept.find("text/markdown")
        self.assertTrue(html_at != -1)
        if md_at != -1:
            self.assertLess(html_at, md_at)

class ZhipuParserTests(unittest.TestCase):
    def test_latest_models_and_skips_free(self) -> None:
        models = {m.model_id: m for m in parse_zhipu(_fx("zhipu.md"))}
        self.assertEqual(models["glm-5.3"].input, Decimal("1.4"))
        self.assertEqual(models["glm-5.3"].output, Decimal("4.4"))
        self.assertEqual(models["glm-5.3"].cache_read, Decimal("0.26"))
        self.assertEqual(models["glm-6-fixture"].input, Decimal("0.80"))
        self.assertNotIn("glm-4.7-flash", models)


class QwenParserTests(unittest.TestCase):
    def test_beijing_prices_not_context_limits(self) -> None:
        models = parse_qwen(_fx("qwen.html"))
        self.assertEqual(len(models), 1)
        m = models[0]
        self.assertEqual(m.model_id, "qwen3.8-flash")
        self.assertEqual(m.input, Decimal("0.113"))
        self.assertEqual(m.output, Decimal("0.382"))
        self.assertEqual(m.cache_read, Decimal("0.014"))
        self.assertEqual(m.cache_write, Decimal("0.177"))
        # Must not pick up the context-window figures, or Singapore's list.
        self.assertNotEqual(m.input, Decimal("991808"))
        self.assertNotEqual(m.input, Decimal("0.15"))


class MergeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.data = json.loads(_fx("local_pricing.json"))

    def _ok(self, vendor: str, models: list[OfficialModel], discovers: bool = True) -> SourceResult:
        page = next(s["page_url"] for s in VENDOR_SOURCES if s["vendor"] == vendor)
        return SourceResult(vendor=vendor, page_url=page, ok=True,
                            models=models, discovers_new=discovers)

    def test_new_model_and_price_are_added(self) -> None:
        official = OfficialModel(
            vendor="openai", model_id="gpt-9-fixture",
            input=Decimal("3.00"), output=Decimal("12.00"),
            cache_read=Decimal("0.30"), note="Standard, short context.",
        )
        report = merge_into(self.data, [self._ok("openai", [
            OfficialModel(vendor="openai", model_id="gpt-6.2-sol",
                          input=Decimal("2.00"), output=Decimal("10.00"),
                          cache_read=Decimal("0.10")),
            official,
        ])], read_date="2026-11-29")
        self.assertIn("gpt-9-fixture", report.added)
        self.assertIn("gpt-9-fixture", self.data["models"])
        entry = self.data["models"]["gpt-9-fixture"]
        self.assertEqual(entry["input"], 3.0)
        self.assertEqual(entry["output"], 12.0)
        self.assertEqual(entry["cache_read"], 0.3)
        self.assertEqual(self.data["sources"]["openai"]["read"], "2026-11-29")
        # Existing unchanged price is not rewritten as a change.
        self.assertFalse(any(c.model == "gpt-6.2-sol" for c in report.updated))
        self.assertIn("gpt-6.2-sol", report.unchanged)

    def test_existing_price_is_updated(self) -> None:
        report = merge_into(self.data, [self._ok("openai", [
            OfficialModel(vendor="openai", model_id="gpt-6.2-sol",
                          input=Decimal("3.00"), output=Decimal("11.00"),
                          cache_read=Decimal("0.15")),
        ])], read_date="2026-11-29")
        fields = {(c.model, c.field): (c.old, c.new) for c in report.updated}
        self.assertEqual(fields[("gpt-6.2-sol", "input")], ("2", "3"))
        self.assertEqual(self.data["models"]["gpt-6.2-sol"]["input"], 3)
        self.assertEqual(self.data["models"]["gpt-6.2-sol"]["output"], 11)

    def test_parse_failure_keeps_old_prices(self) -> None:
        failed = SourceResult(
            vendor="openai",
            page_url="https://developers.openai.com/api/docs/pricing",
            ok=False, error="parsed no priced models",
        )
        before = json.dumps(self.data["models"]["gpt-6.2-sol"], sort_keys=True)
        report = merge_into(self.data, [failed], read_date="2026-11-29")
        after = json.dumps(self.data["models"]["gpt-6.2-sol"], sort_keys=True)
        self.assertEqual(before, after)
        self.assertEqual(report.failed_sources[0]["vendor"], "openai")
        self.assertFalse(report.updated)
        self.assertFalse(report.added)
        # A failed source must not stamp a new read date as if it succeeded.
        self.assertEqual(self.data["sources"]["openai"]["read"], "2026-11-22")

    def test_missing_price_is_not_written_as_zero(self) -> None:
        # Official row without cache_read must not invent 0, and must not
        # wipe an existing cache_read either.
        report = merge_into(self.data, [self._ok("openai", [
            OfficialModel(vendor="openai", model_id="gpt-6.2-sol",
                          input=Decimal("2.00"), output=Decimal("10.00"),
                          cache_read=None),
        ])], read_date="2026-11-29")
        self.assertEqual(self.data["models"]["gpt-6.2-sol"]["cache_read"], 0.10)
        self.assertFalse(any(c.field == "cache_read" for c in report.updated))

    def test_gateway_alias_is_updated_with_the_official_id(self) -> None:
        report = merge_into(self.data, [self._ok("kimi", [
            OfficialModel(vendor="kimi", model_id="kimi-k3.1-pro",
                          input=Decimal("2.50"), output=Decimal("12.00"),
                          cache_read=Decimal("0.25"), cache_write=Decimal("2.50")),
        ])], read_date="2026-11-29")
        keys = {c.model for c in report.updated}
        self.assertIn("kimi-k3.1-pro", keys)
        self.assertIn("workbuddy/kimi-k3.1-pro", keys)
        self.assertEqual(self.data["models"]["workbuddy/kimi-k3.1-pro"]["input"], 2.5)

    def test_unlisted_local_row_is_kept(self) -> None:
        report = merge_into(self.data, [self._ok("kimi", [
            OfficialModel(vendor="kimi", model_id="kimi-k3.1-pro",
                          input=Decimal("2.00"), output=Decimal("10.00"),
                          cache_read=Decimal("0.20"), cache_write=Decimal("2.00")),
        ])], read_date="2026-11-29")
        # space-bunny is another vendor; kimi-only fetch shouldn't list it.
        self.assertNotIn("space-bunny", report.kept_unlisted)
        self.assertIn("space-bunny", self.data["models"])
        self.assertEqual(self.data["models"]["space-bunny"]["input"], 9.99)

    def test_qwen_does_not_add_unknown_ids(self) -> None:
        report = merge_into(self.data, [self._ok("qwen", [
            OfficialModel(vendor="qwen", model_id="qwen9-fixture",
                          input=Decimal("1.00"), output=Decimal("2.00")),
        ], discovers=False)], read_date="2026-11-29")
        self.assertNotIn("qwen9-fixture", self.data["models"])
        self.assertFalse(report.added)
        self.assertIn("qwen", report.no_auto_discover)

    def test_fictional_gpt7_sol_is_not_added_when_absent(self) -> None:
        report = merge_into(self.data, [self._ok("openai", [
            OfficialModel(vendor="openai", model_id="gpt-6.2-sol",
                          input=Decimal("2.00"), output=Decimal("10.00"),
                          cache_read=Decimal("0.10")),
        ])], read_date="2026-11-29")
        self.assertNotIn("gpt7 sol", report.added)
        self.assertNotIn("gpt-7-sol", self.data["models"])
        self.assertNotIn("gpt7-sol", self.data["models"])


class SyncWriteTests(unittest.TestCase):
    def test_dry_run_does_not_write(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = _local_copy(Path(raw))
            before = path.read_text(encoding="utf-8")

            def fetch(url: str) -> str:
                if "openai" in url:
                    return _fx("openai.md")
                raise Exception("unexpected " + url)

            # Restrict to the openai source so other vendors are not "failed"
            # in a way that complicates the assertion.
            sources = [s for s in VENDOR_SOURCES if s["vendor"] == "openai"]
            report = sync_prices(dry_run=True, path=path, fetch=fetch,
                                 sources=sources, read_date="2026-11-29")
            self.assertTrue(report.dry_run)
            self.assertFalse(report.wrote)
            self.assertIn("gpt-9-fixture", report.added)
            self.assertEqual(path.read_text(encoding="utf-8"), before)
            # And the fictional name is still absent.
            self.assertNotIn("gpt-7-sol", report.added)

    def test_write_persists_a_new_model(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = _local_copy(Path(raw))

            def fetch(url: str) -> str:
                if "openai" in url:
                    return _fx("openai.md")
                raise Exception("unexpected " + url)

            sources = [s for s in VENDOR_SOURCES if s["vendor"] == "openai"]
            report = sync_prices(dry_run=False, path=path, fetch=fetch,
                                 sources=sources, read_date="2026-11-29")
            self.assertTrue(report.wrote)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertIn("gpt-9-fixture", data["models"])
            self.assertEqual(data["models"]["gpt-9-fixture"]["input"], 3)
            self.assertEqual(data["models"]["gpt-9-fixture"]["output"], 12)
            self.assertEqual(data["_updated"], "2026-11-29")
            self.assertNotIn("gpt-7-sol", data["models"])
            # A failed parse of some other vendor cannot have happened: we
            # only fetched OpenAI.
            self.assertEqual(report.source_coverage, "1/1")

    def test_failed_fetch_does_not_blank_the_file(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = _local_copy(Path(raw))
            before = json.loads(path.read_text(encoding="utf-8"))

            def fetch(url: str) -> str:
                raise Exception("network down")

            sources = [s for s in VENDOR_SOURCES if s["vendor"] == "openai"]
            report = sync_prices(dry_run=False, path=path, fetch=fetch,
                                 sources=sources, read_date="2026-11-29")
            self.assertFalse(report.wrote)
            self.assertEqual(report.failed_count if hasattr(report, "failed_count") else len(report.failed_sources), 1)
            after = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(after, before)

    def test_report_mentions_coverage_and_zone(self) -> None:
        report = merge_into(json.loads(_fx("local_pricing.json")), [
            SourceResult(vendor="openai", page_url="https://example.invalid",
                         ok=False, error="boom"),
        ], read_date="2026-11-29")
        zh = format_report(report, lang="zh")
        en = format_report(report, lang="en")
        self.assertIn("来源覆盖率：0/1", zh)
        self.assertIn("Asia/Shanghai", zh)
        self.assertIn("Source coverage: 0/1", en)
        self.assertIn("Asia/Shanghai", en)
        self.assertNotIn("来源覆盖率", en)


class CliTests(unittest.TestCase):
    def test_parser_accepts_pricing_sync_and_dry_run(self) -> None:
        parser = cli.build_parser()
        args = parser.parse_args(["pricing-sync", "--dry-run"])
        self.assertEqual(args.command, "pricing-sync")
        self.assertTrue(args.dry_run)
        self.assertEqual(args.func, cli.cmd_pricing_sync)

    def test_chinese_output(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            path = _local_copy(Path(raw))

            def fetch(url: str) -> str:
                if "openai" in url:
                    return _fx("openai.md")
                raise Exception("no")

            sources = [s for s in VENDOR_SOURCES if s["vendor"] == "openai"]
            args = cli.build_parser().parse_args(
                ["pricing-sync", "--dry-run", "--lang", "zh", "--path", str(path)]
            )
            # The CLI reaches the network through sync_prices; patch the
            # sources and fetcher at the command's call site via the
            # function defaults by stubbing sync_prices.
            captured = {}

            def fake_sync(**kwargs):
                captured.update(kwargs)
                return sync_prices(
                    dry_run=True, path=path, fetch=fetch,
                    sources=sources, read_date="2026-11-29",
                )

            buf = []
            with mock.patch.object(cli, "sync_prices", fake_sync):
                with mock.patch("builtins.print", side_effect=lambda *a, **k: buf.append(" ".join(str(x) for x in a))):
                    rc = cli.cmd_pricing_sync(args)
            self.assertEqual(rc, 0)
            self.assertTrue(captured.get("dry_run"))
            text = "\n".join(buf)
            self.assertIn("官网价格同步", text)
            self.assertIn("gpt-9-fixture", text)
            self.assertNotIn("Official price sync", text)



class PricingSyncUiTests(unittest.TestCase):
    """The footer control: strings in both languages, and a redrawable status."""

    def setUp(self) -> None:
        self.js = (ROOT / "agent_token_radar" / "static" / "app.js").read_text(
            encoding="utf-8")
        self.html = (ROOT / "agent_token_radar" / "static" / "index.html").read_text(
            encoding="utf-8")

    def test_the_button_is_in_the_footer_with_a_translated_label(self) -> None:
        self.assertIn('id="pricingSyncBtn"', self.html)
        self.assertIn('data-i18n="pricing.sync"', self.html)
        # The hint has to say the network is only touched on click: that is the
        # whole reason a sync path is acceptable in a local usage tool.
        self.assertIn('data-i18n="pricing.syncHint"', self.html)

    def test_every_pricing_key_has_a_sentence_in_both_languages(self) -> None:
        keys = sorted(set(re.findall(r'"pricing\.[a-zA-Z]+"', self.js + self.html)))
        keys = [k.strip('"') for k in keys]
        self.assertTrue(keys, "no pricing keys referenced")
        for key in keys:
            for lang in ("zh", "en"):
                self.assertIn(key, STRINGS[lang], f"{key} missing from {lang}")
                self.assertTrue(STRINGS[lang][key].strip(), f"{key} blank in {lang}")
            self.assertRegex(STRINGS["zh"][key], r"[\u4e00-\u9fff]")
            self.assertNotRegex(STRINGS["en"][key], r"[\u4e00-\u9fff]",
                                f"{key} leaks Chinese into en")

    def test_the_status_sentence_can_be_redrawn_after_a_language_switch(self) -> None:
        """The result is stored as data and rendered by renderSyncStatus().

        setLang() translates data-i18n nodes, but the sync result is a composed
        sentence. Writing the finished text straight into the node left an
        English page showing the Chinese result -- verified in a browser before
        the fix. So the report goes into state and the sentence is built on
        every render, and setLang() has to call that renderer.
        """
        self.assertIn("state.syncReport = r;", self.js)
        self.assertIn("state.syncError =", self.js)
        start = self.js.index("async function setLang(lang)")
        end = self.js.index("\n  }", start)
        body = self.js[start:end]
        self.assertIn("renderSyncStatus()", body)

    def test_a_rejected_sync_shows_the_reason_not_the_status_line(self) -> None:
        """api() throws "409 Conflict"; the body carries the actual reason."""
        start = self.js.index("async function syncOfficialPrices()")
        end = self.js.index("\n  }", start)
        body = self.js[start:end]
        self.assertIn('fetch("/api/pricing/sync"' , body)
        self.assertIn("resp.json()", body)
        self.assertIn("r.error", body)

    def test_a_long_model_list_is_summarized(self) -> None:
        """44 new Models must not turn the footer into a wall of text."""
        node = shutil.which("node")
        if not node:
            self.skipTest("node not available")
        start = self.js.index("function summarizeList(items, limit = 6)")
        end = self.js.index("\n  }", start) + 4
        script = "\n".join([
            self.js[start:end],
            "console.log(JSON.stringify([",
            "  summarizeList([\"a\", \"b\"]),",
            "  summarizeList([\"a\", \"b\", \"c\", \"d\", \"e\", \"f\", \"g\"]),",
            "  summarizeList([\"a\", \"b\"], 1),",
            "]));",
        ])
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False,
                                         encoding="utf-8") as fh:
            fh.write(script)
            path = fh.name
        try:
            res = subprocess.run([node, path], capture_output=True, text=True,
                                 encoding="utf-8", timeout=30)
        finally:
            Path(path).unlink(missing_ok=True)
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(json.loads(res.stdout),
                         ["a, b", "a, b, c, d, e, f (+1)", "a (+1)"])

if __name__ == "__main__":
    unittest.main()
