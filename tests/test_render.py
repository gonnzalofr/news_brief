import json
import re
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from brief import render
from brief.model import Also, Brief, Line, Read, Story

TZ = ZoneInfo("Europe/Amsterdam")


def _sample_brief(**overrides) -> Brief:
    base = dict(
        date="2026-11-23",
        issued="2026-11-23T07:00:00+01:00",
        window_start="2026-11-22T07:00:00+01:00",
        window_end="2026-11-23T07:00:00+01:00",
        candidates=42,
        stories=[
            Story(
                id="s-1",
                url="https://www.ft.com/content/11111111-1111-1111-1111-111111111111",
                headline="Lead story headline",
                summary="Lead story summary.",
                weight=5,
                topics=["Climate", "EU"],
                place="Brussels",
                published="2026-11-22T18:07:02+00:00",
                also=[Also("https://www.dw.com/en/a-1", "DW", "free")],
                source="FT",
                access="unlocked",
                via="FT Edit",
            ),
            Story(
                id="s-2",
                url="https://www.bbc.co.uk/news/world-2",
                headline="Second story headline",
                summary="Second story summary.",
                weight=3,
                topics=["EU", "Energy"],
                place="Berlin",
                published="2026-11-22T15:30:00+00:00",
                also=[Also("https://www.theguardian.com/world/2", "Guardian", "free")],
                source="BBC",
                access="free",
            ),
        ],
        lines=[
            Line("l-1", "https://www.politico.eu/article/1", "A short line.", "2026-11-22T12:00:00+00:00", "Politico Europe", "free"),
        ],
        reads=[
            Read("r-1", "https://www.theguardian.com/long-read/1", "A long read", "Why it is worth reading.", "2026-11-22T09:00:00+00:00", "Guardian", "free"),
        ],
        writer="claude-opus-5-5 (Claude)",
        failures=[],
    )
    base.update(overrides)
    return Brief(**base)


class SafeUrlTest(unittest.TestCase):
    def test_accepts_http_and_https_urls(self):
        for url in (
            "https://www.ft.com/content/abc",
            "http://example.com/news?a=1&b=2#top",
            "HTTPS://Example.ORG/path",
            "  https://www.bbc.co.uk/news/world  ",
        ):
            self.assertEqual(render.safe_url(url), url.strip())

    def test_blocks_unsafe_schemes_and_malformed_urls(self):
        for bad in (
            "javascript:alert(1)",
            "JaVaScRiPt:alert(1)",
            "  javascript:alert(1)",
            "java\tscript:alert(1)",
            "java\nscript:alert(1)",
            "javascript://example.com/%0aalert(1)",
            "data:text/html,<script>alert(1)</script>",
            "DATA:text/html;base64,PHNjcmlwdD4=",
            "vbscript:msgbox(1)",
            "file:///etc/passwd",
            "//evil.example/payload",
            "https:///missing-host",
            "http:example.com",
            "",
            "   ",
            None,
        ):
            self.assertEqual(render.safe_url(bad), "", f"should block {bad!r}")

    def test_blocks_javascript_and_data_urls_across_all_brief_render_points(self):
        stories = [
            Story(
                id="bad-1",
                url="javascript:alert('lead')",
                headline="Lead <script>xss</script>",
                summary="Summary",
                weight=5,
                topics=["Security"],
                place="London",
                published="2026-11-22T18:00:00+00:00",
                also=[
                    Also("javascript:alert('also1')", "Evil", "free"),
                    Also("https://www.bbc.co.uk/news/safe", "BBC", "free"),
                ],
                source="BBC",
                access="free",
            ),
            Story(
                id="bad-2",
                url="data:text/html,<script>alert(2)</script>",
                headline="Second story",
                summary="Summary 2",
                weight=3,
                topics=["Security"],
                place="Paris",
                published="2026-11-22T17:00:00+00:00",
                also=[Also("data:text/html,boom", "BadAlso", "free")],
                source="DW",
                access="free",
            ),
        ]
        lines = [Line("l-bad", "javascript:alert('line')", "Line text", "2026-11-22T16:00:00+00:00", "DW", "free")]
        reads = [Read("r-bad", "data:text/html,read", "Read headline", "Read note", "2026-11-22T15:00:00+00:00", "Guardian", "free")]
        page = render.brief_page(_sample_brief(stories=stories, lines=lines, reads=reads), TZ)

        self.assertNotIn("javascript:", page.lower())
        self.assertNotIn("data:text/html", page.lower())
        self.assertIn("Lead &lt;script&gt;xss&lt;/script&gt;", page)
        self.assertIn("Second story", page)
        self.assertIn("Line text", page)
        self.assertIn("Read headline", page)
        # Safe also link is kept, unsafe one is dropped, and story 2's all-unsafe also omits the label
        self.assertIn('href="https://www.bbc.co.uk/news/safe"', page)
        self.assertNotIn("Evil", page)
        self.assertNotIn("BadAlso", page)


class PaletteAndTypographyTest(unittest.TestCase):
    def test_warm_broadsheet_tokens_and_synced_theme_colors(self):
        page = render.brief_page(_sample_brief(), TZ)
        self.assertIn("--bg: #faf7f2;", render.CSS)
        self.assertIn("--bg: #161513;", render.CSS)
        self.assertIn('<meta name="theme-color" content="#faf7f2" media="(prefers-color-scheme: light)">', page)
        self.assertIn('<meta name="theme-color" content="#161513" media="(prefers-color-scheme: dark)">', page)
        self.assertIn('COLOR = {light: "#faf7f2", dark: "#161513"}', page)

    def test_fluid_clamp_sizes_and_opentype_features(self):
        for var in ("--s-plate:", "--s-lead:", "--s-head:"):
            match = re.search(rf"{re.escape(var)}\s*([^;]+);", render.CSS)
            self.assertIsNotNone(match, var)
            self.assertIn("clamp(", match.group(1))
            self.assertIn("var(--scale)", match.group(1))
        self.assertIn('font-feature-settings: "kern" 1, "liga" 1;', render.CSS)
        self.assertIn("font-variant-numeric: tabular-nums;", render.CSS)
        self.assertIn("font-variant-caps: all-small-caps;", render.CSS)

    def test_mobile_safe_area_touch_targets_visited_and_target_keyframes(self):
        self.assertIn("env(safe-area-inset-top, 0px)", render.CSS)
        self.assertIn("min-height: 40px;", render.CSS)
        self.assertIn(":visited", render.CSS)
        self.assertIn("@keyframes target-flash", render.CSS)
        self.assertIn("animation: target-flash", render.CSS)

    def test_print_stylesheet_hides_chrome_and_avoids_item_splits(self):
        self.assertIn("@media print", render.CSS)
        print_css = render.CSS.split("@media print", 1)[1]
        self.assertIn(".theme", print_css)
        self.assertIn(".foot nav", print_css)
        self.assertIn("display: none !important;", print_css)
        self.assertIn(".item", print_css)
        self.assertIn("break-inside: avoid;", print_css)


class LayoutCopyAndAccessibilityTest(unittest.TestCase):
    def test_weight_legend_says_two_to_five(self):
        page = render.brief_page(_sample_brief(), TZ)
        self.assertIn("weight, two to five", page)
        self.assertNotIn("weight, one to five", page)

    def test_lead_source_badge_lives_in_top_not_inside_h2(self):
        page = render.brief_page(_sample_brief(), TZ)
        lead_match = re.search(r'<article class="lead"[^>]*>(.*?)</article>', page, re.S)
        self.assertIsNotNone(lead_match)
        lead_html = lead_match.group(1)
        top_match = re.search(r'<div class="top">(.*?)</div>', lead_html, re.S)
        h2_match = re.search(r"<h2>(.*?)</h2>", lead_html, re.S)
        self.assertIsNotNone(top_match)
        self.assertIsNotNone(h2_match)
        self.assertIn('class="src open"', top_match.group(1))
        self.assertNotIn('class="src', h2_match.group(1))

    def test_index_items_have_single_merged_rel_block(self):
        page = render.brief_page(_sample_brief(), TZ)
        items = re.findall(r'<article class="item"[^>]*>(.*?)</article>', page, re.S)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0].count('<div class="rel">'), 1)
        self.assertIn('class="when"', items[0])
        self.assertIn('class="topics"', items[0])
        self.assertIn("Also here:", items[0])
        self.assertIn("Also reported by", items[0])

    def test_archive_singularisation_and_accessibility(self):
        page = render.archive_page(
            [
                ("2026-11-23", "Only one story", 1),
                ("2026-11-22", "Zero stories", 0),
                ("2026-11-21", "Several stories", 4),
            ]
        )
        self.assertIn("· 1 story</span>", page)
        self.assertNotIn("· 1 stories", page)
        self.assertIn("· 0 stories</span>", page)
        self.assertIn("· 4 stories</span>", page)
        self.assertIn('<time class="d" datetime="2026-11-23">', page)
        self.assertIn('<nav aria-label="Brief navigation">', page)
        self.assertLess(page.index('class="skip"'), page.index('class="theme"'))
        self.assertIn('id="content"', page)

    def test_semantic_time_skip_link_and_footer_nav_aria(self):
        page = render.brief_page(_sample_brief(), TZ, prev_date="2026-11-22", next_date="2026-11-24")
        times = re.findall(r'<time[^>]*datetime="([^"]+)"[^>]*>', page)
        # Lead published, story #02 published, Also line published, footer window start & end
        self.assertGreaterEqual(len(times), 5)
        self.assertIn('<a class="skip" href="#content">Skip to content</a>', page)
        self.assertLess(page.index('class="skip"'), page.index('class="theme"'))
        self.assertIn('<main class="sheet" id="content"', page)
        self.assertIn('<nav aria-label="Brief navigation">', page)

    def test_tweaks_bar_and_page_helper_signature(self):
        plain = render._page("Test title", "<main>Body</main>", False)
        with_tweaks = render._page("Test title", "<main>Body</main>", True)
        self.assertNotIn('class="tw"', plain)
        self.assertNotIn(render.TWEAK_FONTS_URL, plain)
        self.assertIn('class="tw"', with_tweaks)
        self.assertIn(render.TWEAK_FONTS_URL, with_tweaks)
        self.assertIn('id="tw-scale"', with_tweaks)


class ReaderUxTest(unittest.TestCase):
    def test_jump_strip_impact_toggle_topic_buttons_and_read_marks(self):
        page = render.brief_page(_sample_brief(), TZ)
        for href, label in (("#s1", "Lead"), ("#stories", "Stories"), ("#also", "Also"), ("#later", "For later")):
            self.assertIn(f'<a href="{href}">{label}</a>', page)
        self.assertIn('data-impact="all"', page)
        self.assertIn('data-impact="high"', page)
        self.assertIn("High impact (4–5)", page)
        self.assertIn('class="topic" data-topic="eu" aria-pressed="false">EU</button>', page)
        self.assertIn('data-clear-topic', page)
        self.assertIn('data-read="s-1"', page)
        self.assertIn('data-read="s-2"', page)
        self.assertIn('data-brief-date="2026-11-23"', page)
        self.assertIn("brief-read:", page)

    def test_empty_brief_omits_reader_controls(self):
        empty = _sample_brief(stories=[], lines=[], reads=[])
        page = render.brief_page(empty, TZ)
        self.assertIn("Nothing new since the last brief.", page)
        self.assertNotIn('class="bar"', page)
        self.assertNotIn("brief-read:", page)


class SampleBriefRenderTest(unittest.TestCase):
    def test_refreshed_sample_brief_exercises_v050_multi_outlet_features(self):
        path = Path(__file__).resolve().parent.parent / "samples" / "sample-brief.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        brief = Brief.from_dict(data)
        self.assertEqual(brief.to_dict(), data)
        self.assertEqual(len(brief.reads), 6)

        page = render.brief_page(brief, TZ, tweaks=True)
        self.assertIn('<span class="src open" title="Opens with your subscription">FT Edit</span>', page)
        for outlet in ("BBC", "Guardian", "DW", "Politico Europe"):
            self.assertIn(f'<span class="src" title="Free to read">{outlet}</span>', page)
        self.assertIn("Also reported by", page)
        self.assertIn("CNBC (<a", page)
        self.assertIn("Also here:", page)
        self.assertIn("For the weekend", page)
        self.assertIn("Sat 19:07", page)
        self.assertIn('class="tw"', page)


if __name__ == "__main__":
    unittest.main()
