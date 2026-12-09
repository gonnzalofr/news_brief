"""The brief as a page. Editorial: one serif, a letterspaced nameplate, a hairline index.

Every size, the fonts, the accent's hue, the spacing and the motion come from custom
properties on :root, so the tweaks bar (BRIEF_TWEAKS=1) can turn them without a rebuild.
"""

from __future__ import annotations

from datetime import date, datetime
from html import escape
import json
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .feeds import PAYWALLED, UNLOCKED
from .model import Brief, Story, related

FONTS_URL = "https://fonts.googleapis.com/css2?family=EB+Garamond:ital,wght@0,400;0,500;0,600;1,400&display=swap"
TWEAK_FONTS_URL = (
    "https://fonts.googleapis.com/css2?family=Cormorant+Garamond:ital,wght@0,400;0,500;0,600;1,400"
    "&family=Libre+Caslon+Text:ital,wght@0,400;0,700;1,400&family=Newsreader:ital,opsz,wght@0,6..72,400;0,6..72,500;0,6..72,600;1,6..72,400"
    "&family=Source+Serif+4:ital,opsz,wght@0,8..60,400;0,8..60,600;1,8..60,400&family=Fraunces:ital,opsz,wght@0,9..144,400;0,9..144,500;0,9..144,600;1,9..144,400&display=swap"
)

THEME_LIGHT = "#faf7f2"
THEME_DARK = "#161513"

CSS = f"""
/* Layout: one centred reading column, 720px; the nameplate, the lead, then a hairline index. */
:root {{
  --font-display: "EB Garamond", Garamond, "Times New Roman", serif;
  --font-body: "EB Garamond", Garamond, "Times New Roman", serif;
  --font-ui: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
  --scale: 1; --density: 1; --motion: 1; --weight-head: 500; --accent-h: 183;
  --bg: {THEME_LIGHT}; --surface: #f2ede4; --ink: #1c1a17; --ink-2: #413c35; --muted: #6a6258;
  --visited: #3f3a33; --line: #ddd5c9; --empty: #bfb5a5;
  --accent: hsl(var(--accent-h) 42% 32%); --flash: hsl(var(--accent-h) 34% 88%);
  --s-lead: calc(clamp(34px, 7.5vw, 54px) * var(--scale));
  --s-head: calc(clamp(21px, 4.2vw, 25px) * var(--scale));
  --s-body: calc(18px * var(--scale));
  --s-meta: calc(15px * var(--scale));
  --s-plate: calc(clamp(20px, 5vw, 34px) * var(--scale));
  --row: calc(22px * var(--density)); --section: calc(56px * var(--density)); --num-col: 56px;
  /* The outlet beside each headline: free to read, opened by the reader's subscription (FT Edit), paywalled. */
  --src-size: calc(11px * var(--scale)); --src-track: 0.12em; --src-ink: var(--ink-2); --src-line: var(--line);
  --src-open: var(--accent); --src-shut: var(--muted);
  /* The Auto / Light / Dark switch, top right of every page. */
  --theme-size: 11px; --theme-track: 0.14em; --theme-ink: var(--muted); --theme-on: var(--ink); --theme-line: var(--line);
  color-scheme: light;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
    --bg: {THEME_DARK}; --surface: #211f1c; --ink: #ebe6dc; --ink-2: #c8c1b5; --muted: #989083;
    --visited: #b5aea2; --line: #302c26; --empty: #554f45;
    --accent: hsl(var(--accent-h) 35% 62%); --flash: hsl(var(--accent-h) 24% 21%); color-scheme: dark;
  }}
}}
:root[data-theme="dark"] {{
  --bg: {THEME_DARK}; --surface: #211f1c; --ink: #ebe6dc; --ink-2: #c8c1b5; --muted: #989083;
  --visited: #b5aea2; --line: #302c26; --empty: #554f45;
  --accent: hsl(var(--accent-h) 35% 62%); --flash: hsl(var(--accent-h) 24% 21%); color-scheme: dark;
}}
@media (max-width: 560px) {{
  :root {{ --num-col: 38px; }}
}}
* {{ box-sizing: border-box; }}
html {{ -webkit-text-size-adjust: 100%; }}
body {{ margin: 0; background: var(--bg); color: var(--ink); font-family: var(--font-body); font-size: var(--s-body); line-height: 1.5;
  font-feature-settings: "kern" 1, "liga" 1; font-kerning: normal;
  padding-left: max(16px, env(safe-area-inset-left, 0px)); padding-right: max(16px, env(safe-area-inset-right, 0px)); }}
a {{ color: inherit; }}
a:focus-visible, button:focus-visible, summary:focus-visible, input:focus-visible, select:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 2px; }}
.skip {{ position: absolute; left: -9999px; top: max(12px, env(safe-area-inset-top, 0px)); z-index: 20;
  padding: 8px 14px; background: var(--bg); color: var(--ink); border: 1px solid var(--accent); border-radius: 2px;
  font: 500 13px/1.2 var(--font-ui); text-decoration: none; }}
.skip:focus {{ left: max(16px, env(safe-area-inset-left, 0px)); }}
.sheet {{ max-width: 720px; margin: 0 auto;
  padding-top: max(calc(64px * var(--density)), calc(68px + env(safe-area-inset-top, 0px)));
  padding-bottom: calc(72px * var(--density)); }}

.plate {{ text-align: center; display: grid; gap: 10px; margin-bottom: calc(var(--section) * 0.72); }}
.archive .plate {{ margin-bottom: var(--section); }}
.plate .k {{ font-family: var(--font-display); font-size: 15px; letter-spacing: 0.42em; font-variant-caps: all-small-caps;
  color: var(--muted); padding-left: 0.42em; }}
.plate .n {{ font-family: var(--font-display); font-weight: 400; margin: 0; font-size: var(--s-plate);
  letter-spacing: 0.62em; text-transform: uppercase; padding-left: 0.62em; line-height: 1.2; }}
.plate .by {{ font-style: italic; font-size: 16px; color: var(--muted); font-variant-numeric: tabular-nums; }}
.key {{ display: inline-flex; gap: 8px; align-items: center; justify-content: center; font-style: italic; font-size: 14px; color: var(--muted); margin-top: 4px; }}
@media (max-width: 560px) {{ .plate .n {{ letter-spacing: 0.34em; padding-left: 0.34em; }} }}
@media (max-width: 400px) {{ .plate .n {{ letter-spacing: 0.24em; padding-left: 0.24em; }} }}

.bar {{ display: flex; flex-wrap: wrap; align-items: center; justify-content: space-between; gap: 8px 16px;
  border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); padding-block: 9px; margin-bottom: calc(var(--section) * 0.68); }}
.bar[hidden] {{ display: none; }}
.audio-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 10px 16px;
  border-top: 1px solid var(--line); border-bottom: 1px solid var(--line); padding-block: 10px; margin-bottom: calc(var(--section) * 0.52); }}
.audio-bar + .bar {{ border-top: 0; margin-top: calc(var(--section) * -0.52); }}
.audio-bar .audio-label {{ font-size: calc(var(--s-meta) - 1px); letter-spacing: 0.12em; font-variant-caps: all-small-caps; color: var(--muted); white-space: nowrap; }}
.audio-bar audio {{ flex: 1 1 240px; min-width: 0; height: 34px; }}
.audio-bar .rss-link {{ font-size: var(--s-meta); font-style: italic; color: var(--accent); text-decoration: none; white-space: nowrap; }}
.audio-bar .rss-link:hover {{ text-decoration: underline; text-underline-offset: 3px; }}
.jump {{ display: flex; flex-wrap: wrap; align-items: center; font-size: var(--s-meta); font-style: italic; color: var(--muted); }}
.jump a {{ text-decoration: none; color: var(--ink-2); }}
.jump a:hover {{ color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }}
.jump .sep {{ color: var(--muted); margin-inline: 0.55em; font-style: normal; }}
.impact {{ display: inline-flex; border: 1px solid var(--line); border-radius: 2px; margin-left: auto; }}
.impact[hidden] {{ display: none; }}
.impact button {{ font: 500 var(--theme-size)/1 var(--font-body); letter-spacing: 0.1em; font-variant-caps: all-small-caps;
  color: var(--muted); background: none; border: 0; padding: 6px 10px; min-height: 28px; cursor: pointer; }}
.impact button + button {{ border-left: 1px solid var(--line); }}
.impact button[aria-pressed="true"] {{ color: var(--ink); background: var(--surface); }}
.impact button:hover {{ color: var(--ink); }}
.bar-tools {{ display: inline-flex; flex-wrap: wrap; align-items: center; gap: 8px; margin-left: auto; }}
.bar-tools .impact {{ margin-left: 0; }}
.copy-md-btn {{ font: 500 var(--theme-size)/1 var(--font-body); letter-spacing: 0.1em; font-variant-caps: all-small-caps;
  color: var(--muted); background: none; border: 1px solid var(--line); border-radius: 2px;
  padding: 6px 10px; min-height: 28px; cursor: pointer; }}
.copy-md-btn[hidden] {{ display: none; }}
.copy-md-btn:hover {{ color: var(--ink); border-color: var(--ink); }}
.copy-md-btn[data-copied="true"] {{ color: var(--accent); border-color: var(--accent); background: var(--surface); }}
.save-btn, .read-btn {{ display: inline-flex; align-items: center; gap: 4px; background: none; border: 0; padding: 0;
  font: 500 calc(var(--s-meta) - 2px)/1.2 var(--font-body); letter-spacing: 0.08em; font-variant-caps: all-small-caps;
  color: var(--muted); cursor: pointer; vertical-align: baseline; }}
.save-btn[hidden], .read-btn[hidden] {{ display: none; }}
.save-btn svg {{ width: 11px; height: 13px; flex-shrink: 0; fill: none; stroke: currentColor; stroke-width: 1.5; }}
.read-btn svg {{ width: 12px; height: 12px; flex-shrink: 0; fill: none; stroke: currentColor; stroke-width: 1.6; stroke-linecap: round; stroke-linejoin: round; }}
.save-btn:hover, .read-btn:hover {{ color: var(--accent); }}
.save-btn[aria-pressed="true"], .read-btn[aria-pressed="true"] {{ color: var(--accent); }}
.save-btn[aria-pressed="true"] svg {{ fill: currentColor; }}
.sub .save-btn {{ margin-left: 8px; }}
.actions {{ flex-basis: 100%; display: flex; flex-wrap: wrap; align-items: center; gap: 4px 14px; }}
.actions:not(:has(> :not([hidden]))) {{ display: none; }}
.save-status {{ font-style: italic; font-size: var(--s-meta); color: var(--muted); margin: 0 0 16px; }}
.save-status[hidden] {{ display: none; }}
.save-status[data-error="true"] {{ color: var(--accent); }}

.filter-bar {{ display: flex; flex-wrap: wrap; align-items: center; gap: 8px 12px;
  margin-bottom: calc(var(--section) * 0.48); font-size: var(--s-meta); color: var(--muted); }}
.bar + .filter-bar {{ margin-top: calc(var(--section) * -0.42); }}
.filter-bar[hidden] {{ display: none; }}
.pill {{ display: inline-flex; align-items: center; gap: 6px; padding: 3px 10px; border: 1px solid var(--accent); border-radius: 2px;
  background: var(--surface); color: var(--accent); font: 500 calc(var(--s-meta) - 2px)/1.2 var(--font-body);
  letter-spacing: 0.08em; font-variant-caps: all-small-caps; cursor: pointer; }}
.pill[hidden] {{ display: none; }}
.pill:hover {{ background: var(--bg); }}
.filter-count {{ font-style: italic; font-variant-numeric: tabular-nums; }}
.link-btn {{ background: none; border: 0; padding: 0; font: inherit; color: var(--accent); text-decoration: underline;
  text-underline-offset: 3px; cursor: pointer; }}

.meter {{ display: inline-flex; gap: 3px; align-items: flex-end; vertical-align: -1px; }}
.meter i {{ width: 3px; height: 12px; background: var(--empty); display: block; }}
.meter i.on {{ background: var(--ink); }}
.meter.lg {{ gap: 4px; }}
.meter.lg i {{ width: 4px; height: 16px; }}

.notice {{ border-top: 1px solid var(--ink); border-bottom: 1px solid var(--line); padding-block: 14px; margin-bottom: var(--section); font-size: var(--s-meta); color: var(--ink-2); }}
.notice p {{ margin: 0; }}
.notice details {{ margin-top: 6px; color: var(--muted); }}
.notice summary {{ cursor: pointer; font-style: italic; }}
.notice ul {{ margin: 6px 0 0; padding-left: 18px; }}

.lead {{ scroll-margin-top: 24px; }}
.lead[hidden] {{ display: none; }}
.lead .top {{ display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin-bottom: 12px; }}
.lead .top .src {{ margin-left: 0; vertical-align: 0; }}
.lead .meta {{ font-style: italic; color: var(--accent); font-size: 16px; }}
.lead h2 {{ font-family: var(--font-display); font-weight: 400; font-size: var(--s-lead); line-height: 1.08; letter-spacing: -0.01em; margin: 0 0 18px; text-wrap: balance; }}
.lead p {{ font-size: calc(var(--s-body) + 2px); line-height: 1.55; margin: 0; max-width: 60ch; }}
h2 a, h3 a {{ text-decoration: none; }}
h2 a:hover, h3 a:hover {{ text-decoration: underline; text-underline-offset: 3px; text-decoration-thickness: 1px; }}
h2 a:visited, h3 a:visited, .sub a:visited {{ color: var(--visited); }}
.see a[target="_blank"]:visited {{ color: var(--visited); }}

.rel {{ margin-top: 10px; font-size: var(--s-meta); color: var(--muted); display: flex; flex-wrap: wrap; gap: 4px 12px; align-items: baseline; }}
.topics {{ font-size: calc(var(--s-meta) - 1px); letter-spacing: 0.08em; font-variant-caps: all-small-caps; color: var(--ink-2);
  display: inline-flex; flex-wrap: wrap; align-items: baseline; }}
.topics .sep {{ color: var(--muted); letter-spacing: 0; margin-inline: 0.42em; }}
.topic {{ background: none; border: 0; padding: 0; font: inherit; letter-spacing: inherit; font-variant-caps: inherit;
  color: inherit; cursor: pointer; text-decoration: none; }}
.topic:hover {{ color: var(--accent); text-decoration: underline; text-underline-offset: 3px; }}
.topic[aria-pressed="true"] {{ color: var(--accent); text-decoration: underline; text-underline-offset: 3px; font-weight: 600; }}
.see, .when {{ font-style: italic; }}
time, .when, .sub .t, .archive .d, .foot {{ font-variant-numeric: tabular-nums; }}
.src {{ display: inline-block; vertical-align: 0.22em; margin-left: 0.45em; padding: 0.3em 0.55em 0.22em; line-height: 1; white-space: nowrap;
  font-family: var(--font-body); font-style: normal; font-weight: 500; font-size: var(--src-size); letter-spacing: var(--src-track);
  text-transform: uppercase; color: var(--src-ink); border: 1px solid var(--src-line); border-radius: 2px; }}
.src.open {{ color: var(--src-open); border-color: var(--src-open); }}
.src.shut {{ color: var(--src-shut); border-style: dashed; }}
.see a {{ color: var(--accent); text-decoration: none; }}
.see a:hover {{ text-decoration: underline; }}

.lead.is-read h2, .lead.is-read p, .item.is-read h3, .item.is-read p {{ opacity: 0.72; transition: opacity calc(240ms * var(--motion)); }}

@keyframes target-flash {{
  0% {{ background-color: var(--flash); }}
  35% {{ background-color: var(--flash); }}
  100% {{ background-color: transparent; }}
}}

.idx {{ margin-top: var(--section); border-top: 1px solid var(--ink); scroll-margin-top: 24px; }}
.idx[hidden] {{ display: none; }}
.sheet.is-lead-hidden .idx {{ margin-top: 0; }}
.item {{ display: grid; grid-template-columns: var(--num-col) minmax(0, 1fr); gap: 0 16px; padding-block: var(--row); border-bottom: 1px solid var(--line);
  scroll-margin-top: 24px; }}
.item[hidden] {{ display: none; }}
.item .no {{ font-style: italic; font-size: 15px; color: var(--muted); padding-top: 4px; display: grid; gap: 8px; align-content: start; justify-items: start;
  font-variant-numeric: tabular-nums; }}
.item h3 {{ font-family: var(--font-display); font-weight: var(--weight-head); font-size: var(--s-head); line-height: 1.25; margin: 0 0 6px; text-wrap: balance; }}
.item p {{ margin: 0; font-size: var(--s-body); line-height: 1.5; color: var(--ink-2); }}
.item:target, .lead:target {{ animation: target-flash calc(2400ms * var(--motion)) ease-out 1; }}
@media (max-width: 560px) {{ .item {{ gap: 0 10px; }} }}

.sub {{ margin-top: var(--section); display: grid; gap: 8px; scroll-margin-top: 24px; }}
.sub h2 {{ font-family: var(--font-display); font-style: italic; font-weight: 400; font-size: 18px; color: var(--muted); margin: 0 0 4px; }}
.sub ul {{ list-style: none; margin: 0; padding: 0; display: grid; gap: 8px; font-size: var(--s-body); line-height: 1.45; }}
.sub a {{ text-decoration-color: var(--line); text-underline-offset: 3px; }}
.sub .w {{ color: var(--muted); }}
.sub .t {{ font-style: italic; color: var(--muted); font-size: var(--s-meta); white-space: nowrap; }}
.empty {{ font-style: italic; color: var(--muted); text-align: center; }}
.filter-empty[hidden] {{ display: none; }}

.foot {{ margin-top: var(--section); text-align: center; font-style: italic; font-size: 15px; color: var(--muted); display: grid; gap: 10px; }}
.foot p {{ margin: 0; }}
.foot nav {{ display: flex; justify-content: center; gap: 20px; flex-wrap: wrap; font-style: normal; }}
.foot nav a {{ color: var(--accent); text-decoration: none; }}
.foot nav a:hover {{ text-decoration: underline; }}

.theme {{ position: absolute; top: max(14px, calc(env(safe-area-inset-top, 0px) + 6px)); right: max(16px, env(safe-area-inset-right, 0px));
  display: flex; border: 1px solid var(--theme-line); border-radius: 2px; }}
.theme[hidden] {{ display: none; }}
.theme button {{ font: 500 var(--theme-size)/1 var(--font-body); letter-spacing: var(--theme-track); text-transform: uppercase; color: var(--theme-ink);
  background: none; border: 0; padding: 7px 9px 6px; min-height: 28px; cursor: pointer; }}
.theme button + button {{ border-left: 1px solid var(--theme-line); }}
.theme button[aria-pressed="true"] {{ color: var(--theme-on); background: var(--surface); }}
.theme button:hover {{ color: var(--theme-on); }}
.theme button:focus-visible {{ outline: 2px solid var(--accent); outline-offset: 1px; }}

.archive ol {{ list-style: none; margin: 0; padding: 0; border-top: 1px solid var(--ink); }}
.archive li a {{ display: grid; grid-template-columns: 9em minmax(0, 1fr); gap: 4px 16px; padding-block: 14px; border-bottom: 1px solid var(--line); text-decoration: none; }}
.archive .d {{ font-style: italic; color: var(--muted); }}
.archive li a:hover .h {{ text-decoration: underline; }}
@media (max-width: 560px) {{ .archive li a {{ grid-template-columns: minmax(0, 1fr); }} }}

@media (max-width: 560px), (pointer: coarse) {{
  .theme button {{ min-height: 40px; padding: 10px 11px; }}
  .rel {{ align-items: center; row-gap: 0; }}
  .see a {{ display: inline-flex; align-items: center; min-height: 40px; padding-inline: 2px; }}
  .foot nav a {{ display: inline-flex; align-items: center; min-height: 40px; padding-inline: 6px; }}
  .jump a, .impact button, .pill, .topic, .copy-md-btn, .save-btn, .read-btn, .audio-bar .rss-link {{ display: inline-flex; align-items: center; min-height: 40px; }}
}}

@media (prefers-reduced-motion: reduce) {{
  * {{ animation-duration: 0.01ms !important; animation-iteration-count: 1 !important; transition: none !important; scroll-behavior: auto !important; }}
}}

@media print {{
  @page {{ margin: 16mm 18mm; }}
  :root, :root[data-theme="dark"] {{
    --bg: #ffffff; --surface: #ffffff; --ink: #111111; --ink-2: #2c2c2c; --muted: #555555;
    --visited: #111111; --line: #cccccc; --empty: #dddddd; --accent: #111111; --flash: transparent;
  }}
  body {{ background: #ffffff !important; color: #111111 !important; padding: 0; font-size: 11pt; line-height: 1.45; }}
  .sheet {{ max-width: none; padding-block: 0; }}
  .theme, .skip, .bar, .audio-bar, .filter-bar, .filter-empty, .read-btn, .save-btn, .save-status, .copy-md-btn, .tw, .foot nav, .notice details {{ display: none !important; }}
  .plate {{ margin-bottom: 24pt; }}
  .lead, .item, .sub li, .plate {{ break-inside: avoid; page-break-inside: avoid; }}
  .sub h2 {{ break-after: avoid; page-break-after: avoid; }}
  .lead[hidden] {{ display: block !important; }}
  .idx[hidden] {{ display: block !important; }}
  .item[hidden] {{ display: grid !important; }}
  .lead.is-read h2, .lead.is-read p, .item.is-read h3, .item.is-read p {{ opacity: 1 !important; }}
  .meter i {{ print-color-adjust: exact; -webkit-print-color-adjust: exact; }}
  .src {{ border-color: #999999; color: #222222; }}
  a {{ text-decoration: none; }}
}}
"""

# The tweaks bar: development only (BRIEF_TWEAKS=1). Each control writes one custom property.
TWEAKS_CSS = """
.tw { position: fixed; z-index: 10; right: max(12px, env(safe-area-inset-right, 0px)); bottom: max(12px, env(safe-area-inset-bottom, 0px));
  width: min(340px, calc(100vw - 24px)); font: 13px/1.4 var(--font-ui); color: var(--ink); background: var(--bg);
  border: 1px solid var(--line); box-shadow: 0 6px 24px hsl(var(--accent-h) 20% 10% / 0.16); }
.tw summary { cursor: pointer; padding: 10px 12px; font-weight: 600; list-style: none; display: flex; justify-content: space-between; }
.tw summary::after { content: "Show"; font-weight: 400; color: var(--muted); }
.tw[open] summary::after { content: "Hide"; }
.tw .body { padding: 0 12px 12px; display: grid; gap: 10px; max-height: 70vh; overflow: auto; }
.tw label { display: grid; grid-template-columns: 7.5em minmax(0, 1fr) 3.2em; gap: 8px; align-items: center; }
.tw output { text-align: right; font-variant-numeric: tabular-nums; color: var(--muted); }
.tw select, .tw input[type=range] { width: 100%; min-height: 28px; }
.tw .row { display: flex; gap: 8px; }
.tw button { font: inherit; padding: 6px 10px; border: 1px solid var(--line); background: var(--bg); color: var(--ink); cursor: pointer; }
.tw button:hover { border-color: var(--ink); }
.tw textarea { width: 100%; height: 110px; font: 12px/1.4 ui-monospace, Menlo, monospace; color: var(--ink); background: var(--bg); border: 1px solid var(--line); }
"""

TWEAKS = """
<details class="tw" id="tw" open>
  <summary>Tweaks</summary>
  <div class="body">
    <label>Display font <select id="tw-display" data-prop="--font-display"></select><span></span></label>
    <label>Body font <select id="tw-body" data-prop="--font-body"></select><span></span></label>
    <label>Type scale <input id="tw-scale" type="range" min="0.8" max="1.3" step="0.02" data-prop="--scale"><output></output></label>
    <label>Headline weight <input id="tw-weight" type="range" min="400" max="600" step="100" data-prop="--weight-head"><output></output></label>
    <label>Accent hue <input id="tw-hue" type="range" min="0" max="359" step="1" data-prop="--accent-h"><output></output></label>
    <label>Density <input id="tw-density" type="range" min="0.6" max="1.4" step="0.05" data-prop="--density"><output></output></label>
    <label>Motion <input id="tw-motion" type="range" min="0" max="2" step="0.25" data-prop="--motion"><output></output></label>
    <div class="row"><button type="button" id="tw-copy">Show values</button><button type="button" id="tw-reset">Reset</button></div>
    <textarea id="tw-out" readonly hidden aria-label="Current values as CSS"></textarea>
  </div>
</details>
<script>
(() => {
  const serif = ', Garamond, "Times New Roman", serif';
  const FONTS = ["EB Garamond", "Cormorant Garamond", "Libre Caslon Text", "Newsreader", "Source Serif 4", "Fraunces"];
  const root = document.documentElement, KEY = "brief-tweaks";
  const controls = [...document.querySelectorAll(".tw [data-prop]")];
  const base = Object.fromEntries(controls.map(c => [c.dataset.prop, getComputedStyle(root).getPropertyValue(c.dataset.prop).trim()]));
  for (const sel of document.querySelectorAll(".tw select")) for (const f of FONTS) sel.add(new Option(f, '"' + f + '"' + serif));
  let saved = {};
  try { saved = JSON.parse(localStorage.getItem(KEY) || "{}"); } catch (e) {}
  const show = c => { const o = c.parentElement.querySelector("output"); if (o) o.value = c.value; };
  const apply = (c, v) => { root.style.setProperty(c.dataset.prop, v); c.value = v; show(c); };
  for (const c of controls) {
    let v = saved[c.dataset.prop] || base[c.dataset.prop];
    if (c.tagName === "SELECT" && ![...c.options].some(o => o.value === v)) v = c.options[0].value;
    apply(c, v);
    c.addEventListener("input", () => {
      apply(c, c.value);
      saved[c.dataset.prop] = c.value;
      try { localStorage.setItem(KEY, JSON.stringify(saved)); } catch (e) {}
    });
  }
  document.getElementById("tw-reset").addEventListener("click", () => {
    saved = {};
    try { localStorage.removeItem(KEY); } catch (e) {}
    for (const c of controls) { root.style.removeProperty(c.dataset.prop); apply(c, base[c.dataset.prop] || c.value); }
  });
  document.getElementById("tw-copy").addEventListener("click", () => {
    const out = document.getElementById("tw-out");
    out.value = ":root {\\n" + controls.map(c => "  " + c.dataset.prop + ": " + c.value + ";").join("\\n") + "\\n}";
    out.hidden = false; out.select();
  });
})();
</script>
"""


def e(text: object) -> str:
    return escape(str(text), quote=True)


def safe_url(url: object) -> str:
    """Allow only http(s) URLs with a host; return "" for anything else (blocks javascript:, data:, etc.)."""
    if not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned or any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned):
        return ""
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        return ""
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc or not parts.hostname:
        return ""
    return cleaned


def _ext_link(url: object, text: object) -> str:
    href = safe_url(url)
    if not href:
        return e(text)
    return f'<a href="{e(href)}" target="_blank" rel="noopener">{e(text)}</a>'


def _local(iso: str, tz: ZoneInfo) -> datetime:
    return datetime.fromisoformat(iso).astimezone(tz)


def _when(iso: str, tz: ZoneInfo) -> str:
    return _local(iso, tz).strftime("%a %H:%M")


def _time(iso: str, tz: ZoneInfo, cls: str = "") -> str:
    dt = _local(iso, tz)
    c = f' class="{cls}"' if cls else ""
    return f'<time{c} datetime="{e(dt.isoformat(timespec="seconds"))}">{e(dt.strftime("%a %H:%M"))}</time>'


def short_date(d: date, with_year: bool = False) -> str:
    """British unpadded short date: '22 Nov' (or '22 Nov 2026' with_year=True)."""
    return f"{d.day} {d.strftime('%b %Y')}" if with_year else f"{d.day} {d.strftime('%b')}"


def _long_date(d: date) -> str:
    return f"{d.day} {d.strftime('%B')}"


def meter(weight: int, large: bool = False) -> str:
    if not weight:
        return ""
    bars = "".join(f'<i class="{"on" if i <= weight else ""}"></i>' for i in range(1, 6))
    return f'<span class="meter{" lg" if large else ""}" role="img" aria-label="Weight {weight} of 5">{bars}</span>'


def _short(s: Story) -> str:
    """A few words that name a story in an "Also here" link."""
    if s.place:
        return s.place
    words = s.headline.split()
    return " ".join(words[:4]) + ("…" if len(words) > 4 else "")


def src(label: str, access: str) -> str:
    """The outlet beside a headline: "BBC", "FT Edit" (opens through the subscription), "FT · paywalled"."""
    kind = {UNLOCKED: " open", PAYWALLED: " shut"}.get(access, "")
    hint = {UNLOCKED: "Opens with your subscription", PAYWALLED: "Paywalled: will not open in full"}.get(access, "Free to read")
    title = f' title="{hint}"' if access else ""
    return f'<span class="src{kind}"{title}>{e(label)}</span>'


_CHECK_SVG = '<svg viewBox="0 0 12 12" aria-hidden="true"><path d="M2 6.5L4.8 9.2L10 3"/></svg>'


def _read_btn(s: Story) -> str:
    return (
        f'<button type="button" class="read-btn" hidden data-read="{e(s.id)}"'
        f' aria-pressed="false" aria-label="Mark as read: {e(s.headline)}">'
        f"{_CHECK_SVG}<span>Mark read</span></button>"
    )


def _also(s: Story) -> str:
    """The other reports of a story, one name per outlet: "Guardian, CNBC (1, 2), FT · paywalled"."""
    groups: dict[str, list[str]] = {}
    for a in s.also:
        href = safe_url(a.url)
        if href:
            groups.setdefault(a.label, []).append(href)
    return ", ".join(
        _ext_link(urls[0], name) if len(urls) == 1 else f"{e(name)} ({', '.join(_ext_link(u, str(n)) for n, u in enumerate(urls, 1))})"
        for name, urls in groups.items()
    )


_BOOKMARK_SVG = '<svg viewBox="0 0 12 14" aria-hidden="true"><path d="M2 1.25h8v11.5L6 9.9 2 12.75z"/></svg>'


def _save_btn(
    item_id: str,
    url: object,
    headline: str,
    summary: str,
    source: str,
    via: str,
    brief_date: str,
    kind: str,
    topics: list[str],
) -> str:
    href = safe_url(url)
    if not href:
        return ""
    from . import saved

    try:
        canon_url = saved.canonical_url(href)
    except saved.ValidationError:
        canon_url = href
    canon_id = saved.normalise_id(item_id, canon_url)
    topics_json = json.dumps(list(topics), ensure_ascii=False)
    return (
        '<button type="button" class="save-btn" hidden data-save-btn'
        f' data-id="{e(canon_id)}" data-url="{e(canon_url)}" data-headline="{e(headline)}"'
        f' data-summary="{e(summary)}" data-source="{e(source)}" data-via="{e(via)}"'
        f' data-brief-date="{e(brief_date)}" data-kind="{e(kind)}" data-topics="{e(topics_json)}"'
        f' aria-pressed="false" aria-label="Save: {e(headline)}">'
        f"{_BOOKMARK_SVG}<span>Save</span></button>"
    )


def _rel(i: int, stories: list[Story], links: list[list[int]], prefix: str = "", suffix: str = "") -> str:
    s = stories[i]
    parts = [prefix] if prefix else []
    if s.topics:
        btns = '<span class="sep" aria-hidden="true">·</span>'.join(
            f'<button type="button" class="topic" data-topic="{e(t.lower())}" aria-pressed="false">{e(t)}</button>'
            for t in s.topics
        )
        parts.append(f'<span class="topics">{btns}</span>')
    if links[i]:
        refs = ", ".join(
            f'<a href="#s{j + 1}" title="{e(stories[j].headline)}">#{j + 1:02d} {e(_short(stories[j]))}</a>' for j in links[i]
        )
        parts.append(f'<span class="see">Also here: {refs}</span>')
    also_html = _also(s)
    if also_html:
        parts.append(f'<span class="see">Also reported by {also_html}</span>')
    if suffix:
        parts.append(suffix)
    return f'<div class="rel">{"".join(parts)}</div>' if parts else ""


def _minutes(b: Brief) -> int:
    words = sum(len(s.headline.split()) + len(s.summary.split()) for s in b.stories)
    words += sum(len(x.text.split()) for x in b.lines) + sum(len(r.headline.split()) + len(r.note.split()) for r in b.reads)
    return max(1, round(words / 230))


# Light or dark by choice, remembered in this browser; "auto" (nothing stored) follows the device.
# THEME_EARLY runs in <head>, so a chosen theme is there before the first paint.
THEME_KEY = "brief-theme"
THEME_EARLY = (
    '<script>try{var t=localStorage.getItem("%s");if(t==="light"||t==="dark")document.documentElement.dataset.theme=t}catch(e){}</script>'
    % THEME_KEY
)
THEME_SWITCH = """
<div class="theme" role="group" aria-label="Colour theme" hidden>
<button type="button" data-theme-choice="auto" title="Follow the device">Auto</button><button type="button" data-theme-choice="light">Light</button><button type="button" data-theme-choice="dark">Dark</button>
</div>
<script>
(() => {
  const root = document.documentElement, KEY = "%s", COLOR = {light: "%s", dark: "%s"};
  const box = document.querySelector(".theme"), metas = document.querySelectorAll('meta[name="theme-color"]');
  const show = () => {
    const now = root.dataset.theme || "auto";
    for (const b of box.querySelectorAll("button")) b.setAttribute("aria-pressed", String(b.dataset.themeChoice === now));
    for (const m of metas) m.content = COLOR[root.dataset.theme] || COLOR[m.media.includes("dark") ? "dark" : "light"];
  };
  box.addEventListener("click", ev => {
    const choice = ev.target.closest("button")?.dataset.themeChoice;
    if (!choice) return;
    if (choice === "auto") delete root.dataset.theme; else root.dataset.theme = choice;
    try { choice === "auto" ? localStorage.removeItem(KEY) : localStorage.setItem(KEY, choice); } catch (e) {}
    show();
  });
  box.hidden = false;
  show();
})();
</script>
""" % (THEME_KEY, THEME_LIGHT, THEME_DARK)

# Progressive reading UX on brief pages: topic filter, high-impact quick-scan, and per-brief read marks.
READER_JS = """
<script>
(() => {
  const main = document.querySelector("[data-brief-date]");
  if (!main) return;
  const stories = [...main.querySelectorAll("[data-story]")];
  if (!stories.length) return;
  const idx = main.querySelector(".idx");
  const bar = main.querySelector(".bar");
  const impactBox = main.querySelector(".impact");
  const filterBar = main.querySelector(".filter-bar");
  const pill = main.querySelector("[data-clear-topic]");
  const countEl = main.querySelector(".filter-count");
  const emptyEl = main.querySelector(".filter-empty");
  const READ_KEY = "brief-read:" + main.dataset.briefDate;
  let read = new Set();
  try {
    const raw = JSON.parse(localStorage.getItem(READ_KEY) || "[]");
    if (Array.isArray(raw)) read = new Set(raw.filter(x => typeof x === "string"));
  } catch (e) {}
  const syncRead = (btn, art, headline, on) => {
    btn.setAttribute("aria-pressed", String(on));
    const span = btn.querySelector("span");
    if (span) span.textContent = on ? "Read" : "Mark read";
    btn.setAttribute("aria-label", (on ? "Mark as unread: " : "Mark as read: ") + headline);
    art.classList.toggle("is-read", on);
  };
  for (const btn of main.querySelectorAll("button.read-btn[data-read]")) {
    const art = btn.closest("[data-story]");
    if (!art) continue;
    const id = btn.dataset.read || "";
    const headline = (btn.getAttribute("aria-label") || "").replace(/^Mark as (?:un)?read:\\s*/, "");
    syncRead(btn, art, headline, read.has(id));
    btn.hidden = false;
    const setRead = next => {
      if (next) read.add(id); else read.delete(id);
      syncRead(btn, art, headline, next);
      try { read.size ? localStorage.setItem(READ_KEY, JSON.stringify([...read])) : localStorage.removeItem(READ_KEY); } catch (e) {}
    };
    btn.addEventListener("click", () => setRead(!read.has(id)));
    // Opening a story's article marks it read (never the reverse; the button still toggles).
    art.addEventListener("click", ev => {
      const a = ev.target.closest("a[href]");
      if (!a || !art.contains(a) || (a.getAttribute("href") || "").startsWith("#")) return;
      if (!read.has(id)) setRead(true);
    });
    art.addEventListener("auxclick", ev => {
      if (ev.button !== 1) return;
      const a = ev.target.closest("a[href]");
      if (!a || !art.contains(a) || (a.getAttribute("href") || "").startsWith("#")) return;
      if (!read.has(id)) setRead(true);
    });
  }
  let activeTopic = "", activeLabel = "", highOnly = false;
  const apply = () => {
    let shown = 0, idxShown = 0;
    for (const el of stories) {
      const topics = [...el.querySelectorAll(".topic")].map(b => b.dataset.topic);
      const weight = Number(el.dataset.weight || "0");
      const ok = (!activeTopic || topics.includes(activeTopic)) && (!highOnly || weight >= 4);
      el.hidden = !ok;
      if (ok) {
        shown++;
        if (el.classList.contains("item")) idxShown++;
      }
    }
    if (idx) idx.hidden = idxShown === 0;
    const lead = main.querySelector(".lead");
    main.classList.toggle("is-lead-hidden", Boolean(lead && lead.hidden));
    for (const b of main.querySelectorAll(".topic")) b.setAttribute("aria-pressed", String(b.dataset.topic === activeTopic));
    if (impactBox) {
      for (const b of impactBox.querySelectorAll("button")) b.setAttribute("aria-pressed", String((b.dataset.impact === "high") === highOnly));
    }
    const filtering = Boolean(activeTopic || highOnly);
    if (filterBar) filterBar.hidden = !filtering;
    if (pill) {
      pill.hidden = !activeTopic;
      if (activeTopic) pill.textContent = "Topic: " + activeLabel + " ×";
    }
    if (countEl) countEl.textContent = filtering ? (shown + " of " + stories.length + (stories.length === 1 ? " story" : " stories")) : "";
    if (emptyEl) emptyEl.hidden = shown > 0;
  };
  if (impactBox) {
    if (bar) bar.hidden = false;
    impactBox.hidden = false;
    impactBox.addEventListener("click", ev => {
      const btn = ev.target.closest("button[data-impact]");
      if (!btn) return;
      highOnly = btn.dataset.impact === "high";
      apply();
    });
  }
  main.addEventListener("click", ev => {
    const topicBtn = ev.target.closest("button.topic");
    if (topicBtn) {
      const t = topicBtn.dataset.topic || "";
      if (activeTopic === t) { activeTopic = ""; activeLabel = ""; }
      else { activeTopic = t; activeLabel = topicBtn.textContent.trim(); }
      apply();
      return;
    }
    if (ev.target.closest("[data-clear-topic]")) { activeTopic = ""; activeLabel = ""; apply(); return; }
    if (ev.target.closest("[data-clear-all]")) { activeTopic = ""; activeLabel = ""; highOnly = false; apply(); }
  });
  window.addEventListener("hashchange", () => {
    const id = location.hash.slice(1);
    if (!id) return;
    const target = document.getElementById(id);
    if (target && target.matches("[data-story]") && target.hidden) {
      activeTopic = ""; activeLabel = ""; highOnly = false;
      apply();
      target.scrollIntoView();
    }
  });
})();
</script>
"""

# Synced reading list bookmark toggles and 1-click Obsidian Markdown copy on brief pages.
SAVE_JS = """
<script>
(() => {
  const main = document.querySelector("[data-brief-date]");
  if (!main) return;
  const bar = main.querySelector(".bar");
  const copyBtn = main.querySelector("[data-copy-brief-md]");
  const saveBtns = [...main.querySelectorAll("[data-save-btn]")];
  const statusEl = main.querySelector("[data-save-status]");
  const isHttp = location.protocol === "http:" || location.protocol === "https:";
  const say = (msg, isError) => {
    if (!statusEl) return;
    statusEl.textContent = msg || "";
    statusEl.hidden = !msg;
    if (isError) statusEl.dataset.error = "true"; else delete statusEl.dataset.error;
  };

  const copyText = async text => {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(text);
      return;
    }
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.style.position = "fixed";
    ta.style.left = "-9999px";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    if (!ok) throw new Error("copy failed");
  };

  const slug = s => s.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const escMd = s => String(s || "").replace(/[\\r\\n]+/g, " ").replace(/\\[/g, "\\\\[").replace(/\\]/g, "\\\\]");

  const buildFallbackMd = day => {
    const topicSet = [];
    const storyLines = [];
    const readLines = [];
    let n = 0;
    for (const b of saveBtns) {
      const kind = b.dataset.kind || "story";
      const headline = b.dataset.headline || "";
      const url = b.dataset.url || "";
      const summary = b.dataset.summary || "";
      const label = b.dataset.via || b.dataset.source || "";
      let topics = [];
      try { topics = JSON.parse(b.dataset.topics || "[]"); } catch (e) {}
      for (const t of topics) {
        const sl = slug(t);
        if (sl && !topicSet.includes(sl)) topicSet.push(sl);
      }
      if (kind === "story") {
        n++;
        let block = "### " + n + ". [" + escMd(headline) + "](" + url + ")" + (label ? " — " + label : "");
        if (summary) block += "\\n\\n" + summary;
        storyLines.push(block);
      } else if (kind === "read") {
        readLines.push("- **[" + escMd(headline) + "](" + url + ")**" + (label ? " (" + label + ")" : "") + (summary ? " — " + summary : ""));
      }
    }
    const MONTHS = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"];
    const dp = day.split("-");
    const niceDate = dp.length === 3 && MONTHS[Number(dp[1]) - 1] ? (Number(dp[2]) + " " + MONTHS[Number(dp[1]) - 1] + " " + dp[0]) : day;
    const parts = [
      "---\\ntitle: " + JSON.stringify("Morning Brief — " + niceDate) + "\\ntype: reference\\nstatus: active\\ntopic: [" + topicSet.join(", ") + "]\\ndate: " + day + "\\nsource: news-brief\\n---",
      "# Morning Brief — " + niceDate,
    ];
    if (storyLines.length) parts.push("## Stories\\n\\n" + storyLines.join("\\n\\n"));
    if (readLines.length) parts.push("## For later\\n\\n" + readLines.join("\\n"));
    return parts.join("\\n\\n") + "\\n";
  };

  if (copyBtn) {
    if (bar) bar.hidden = false;
    copyBtn.hidden = false;
    const day = main.dataset.briefDate || "";
    let prefetchedMd = "";
    const fetchCanonicalMd = () => {
      if (!isHttp || !day) return Promise.resolve("");
      return fetch("/api/brief/" + encodeURIComponent(day) + ".md", {
        credentials: "same-origin",
        headers: {Accept: "text/markdown, text/plain"},
      }).then(r => r.ok ? r.text() : "").then(t => {
        if (t) prefetchedMd = t;
        return t;
      }).catch(() => "");
    };
    const prefetchPromise = isHttp && day ? fetchCanonicalMd() : null;
    copyBtn.addEventListener("click", () => {
      const done = () => {
        say("");
        const prev = copyBtn.dataset.origLabel || copyBtn.textContent;
        copyBtn.dataset.origLabel = prev;
        copyBtn.textContent = "Copied";
        copyBtn.dataset.copied = "true";
        window.setTimeout(() => { copyBtn.textContent = prev; delete copyBtn.dataset.copied; }, 1800);
      };
      const fail = () => { say("Could not copy Markdown to clipboard.", true); };
      if (prefetchedMd) {
        copyText(prefetchedMd).then(done, fail);
        return;
      }
      if (isHttp && day && navigator.clipboard && navigator.clipboard.write && typeof ClipboardItem === "function") {
        const mdBlobPromise = (prefetchPromise || fetchCanonicalMd())
          .then(t => new Blob([t || buildFallbackMd(day)], {type: "text/plain"}));
        navigator.clipboard.write([new ClipboardItem({"text/plain": mdBlobPromise})]).then(done, () => {
          copyText(prefetchedMd || buildFallbackMd(day)).then(done, fail);
        });
        return;
      }
      copyText(buildFallbackMd(day)).then(done, fail);
    });
  }

  if (!saveBtns.length || !isHttp) return;
  const setState = (btn, savedId) => {
    const on = Boolean(savedId);
    btn.setAttribute("aria-pressed", String(on));
    const span = btn.querySelector("span");
    if (span) span.textContent = on ? "Saved" : "Save";
    const headline = btn.dataset.headline || "";
    btn.setAttribute("aria-label", (on ? "Remove from saved: " : "Save: ") + headline);
    if (on) btn.dataset.savedId = savedId; else delete btn.dataset.savedId;
  };

  fetch("/api/saved?status=active", {credentials: "same-origin", headers: {Accept: "application/json"}})
    .then(r => r.ok ? r.json() : null)
    .then(data => {
      const byUrl = new Map(), byId = new Map();
      if (data && Array.isArray(data.items)) {
        for (const it of data.items) {
          if (it && it.url) byUrl.set(it.url, it.id);
          if (it && it.id) byId.set(it.id, it.id);
        }
      }
      for (const btn of saveBtns) {
        const match = byUrl.get(btn.dataset.url || "") || byId.get(btn.dataset.id || "") || "";
        setState(btn, match);
        btn.hidden = false;
      }
    })
    .catch(() => {
      for (const btn of saveBtns) btn.hidden = false;
    });

  main.addEventListener("click", async ev => {
    const btn = ev.target.closest("[data-save-btn]");
    if (!btn || btn.disabled) return;
    btn.disabled = true;
    try {
      if (btn.getAttribute("aria-pressed") === "true" && btn.dataset.savedId) {
        const res = await fetch("/api/saved/" + encodeURIComponent(btn.dataset.savedId), {
          method: "DELETE",
          credentials: "same-origin",
          headers: {Accept: "application/json"},
        });
        if (res.ok || res.status === 404) {
          setState(btn, "");
          say("");
        } else {
          say("Could not remove this item from Saved just now.", true);
        }
      } else {
        let topics = [];
        try { topics = JSON.parse(btn.dataset.topics || "[]"); } catch (e) {}
        const res = await fetch("/api/saved", {
          method: "POST",
          credentials: "same-origin",
          headers: {"Content-Type": "application/json", Accept: "application/json"},
          body: JSON.stringify({
            id: btn.dataset.id || "",
            url: btn.dataset.url || "",
            headline: btn.dataset.headline || "",
            summary: btn.dataset.summary || "",
            source: btn.dataset.source || "",
            via: btn.dataset.via || "",
            brief_date: btn.dataset.briefDate || "",
            kind: btn.dataset.kind || "story",
            topics,
          }),
        });
        if (res.ok) {
          const data = await res.json();
          if (data && data.item && data.item.id) {
            setState(btn, data.item.id);
            say("");
          } else {
            say("Could not save this item just now.", true);
          }
        } else {
          say("Could not save this item just now.", true);
        }
      }
    } catch (e) {
      const removing = btn.getAttribute("aria-pressed") === "true";
      say(removing ? "Could not remove this item from Saved just now." : "Could not save this item just now.", true);
    } finally {
      btn.disabled = false;
    }
  });
})();
</script>
"""


_NAV_ITEMS: tuple[tuple[str, str], ...] = (
    ("/", "Latest brief"),
    ("/archive", "All briefs"),
    ("/weekly", "Weekly"),
    ("/topics", "Topics"),
    ("/search", "Search"),
    ("/saved", "Saved"),
    ("/feed.xml", "Atom"),
    ("/podcast.xml", "Podcast"),
)


def footer_nav(
    current: str = "",
    prev_link: tuple[str, str] | None = None,
    next_link: tuple[str, str] | None = None,
) -> str:
    """Unified broadsheet footer navigation across every page."""
    links: list[str] = []
    if prev_link:
        links.append(f'<a href="{e(prev_link[0])}">{e(prev_link[1])}</a>')
    for href, label_text in _NAV_ITEMS:
        if href == current:
            continue
        links.append(f'<a href="{href}">{label_text}</a>')
    if next_link:
        links.append(f'<a href="{e(next_link[0])}">{e(next_link[1])}</a>')
    return f'<nav aria-label="Brief navigation">{"".join(links)}</nav>'


def _page(title: str, body: str, tweaks: bool, extra_css: str = "") -> str:
    fonts = f'<link rel="stylesheet" href="{FONTS_URL}">' + (f'<link rel="stylesheet" href="{TWEAK_FONTS_URL}">' if tweaks else "")
    css_parts = [part.strip() for part in (extra_css, TWEAKS_CSS if tweaks else "") if part and part.strip()]
    extra_style = ("\n<style>\n" + "\n".join(css_parts) + "\n</style>") if css_parts else ""
    return (
        '<!doctype html>\n<html lang="en-GB">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">\n'
        f"<title>{e(title)}</title>\n"
        '<link rel="icon" href="/favicon.svg" type="image/svg+xml">\n<link rel="icon" href="/favicon-32.png" type="image/png" sizes="32x32">\n'
        '<link rel="icon" href="/icon-192.png" type="image/png" sizes="192x192">\n<link rel="apple-touch-icon" href="/apple-touch-icon.png">\n'
        '<link rel="alternate" type="application/atom+xml" title="Morning Brief (Atom)" href="/feed.xml">\n'
        '<link rel="alternate" type="application/feed+json" title="Morning Brief (JSON Feed)" href="/feed.json">\n'
        '<link rel="alternate" type="application/rss+xml" title="Morning Brief Podcast" href="/podcast.xml">\n'
        f'<meta name="theme-color" content="{THEME_LIGHT}" media="(prefers-color-scheme: light)">\n'
        f'<meta name="theme-color" content="{THEME_DARK}" media="(prefers-color-scheme: dark)">\n'
        f"{THEME_EARLY}\n"
        '<meta name="apple-mobile-web-app-title" content="Brief">\n'
        '<link rel="preconnect" href="https://fonts.googleapis.com">\n<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>\n'
        f"{fonts}\n<style>{CSS}</style>{extra_style}\n</head>\n<body>\n"
        '<a class="skip" href="#content">Skip to content</a>\n'
        f"{THEME_SWITCH}{body}\n{TWEAKS if tweaks else ''}\n</body>\n</html>\n"
    )


def brief_page(
    b: Brief,
    tz: ZoneInfo,
    prev_date: str | None = None,
    next_date: str | None = None,
    tweaks: bool = False,
    audio_url: str = "",
) -> str:
    day = date.fromisoformat(b.date)
    weekend = day.weekday() >= 5
    stories, links = b.stories, related(b.stories)
    weighed = any(s.weight for s in stories)

    every = [*stories, *b.lines, *b.reads]
    outlets = sorted({x.source for x in every})
    if outlets and not any(x.access for x in every):
        frm = "from the Financial Times, "  # briefs from before 0.3.0 had only the FT
    elif outlets:
        frm = f"from {len(outlets)} outlets, " if len(outlets) > 1 else f"from {outlets[0]}, "
    else:
        frm = ""
    plate = (
        f'<header class="plate"><div class="k">{e(day.strftime("%A"))}</div><h1 class="n">Morning Brief</h1>'
        f'<div class="by">{e(frm)}{e(_long_date(day))}</div>'
        + (f'<div class="key">{meter(3)} <span>weight, two to five</span></div>' if weighed else "")
        + "</header>"
    )

    audio_bar = ""
    if audio_url:
        cleaned_audio = audio_url.strip()
        if cleaned_audio.startswith("/audio/") and not any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in cleaned_audio):
            safe_audio = cleaned_audio
        else:
            safe_audio = safe_url(cleaned_audio)
        if safe_audio:
            audio_bar = (
                '<section class="audio-bar" aria-label="Morning audio briefing">'
                '<span class="audio-label">Listen</span>'
                f'<audio controls preload="none" src="{e(safe_audio)}"></audio>'
                '<a class="rss-link" href="/podcast.xml">Podcast RSS</a>'
                "</section>"
            )

    notice = ""
    if not b.writer and stories:
        items = "".join(f"<li>{e(f)}</li>" for f in b.failures)
        notice = (
            '<section class="notice"><p>No model could write this brief, so these are the outlets’ own headlines and '
            "standfirsts, newest first, with no weights or topics, and the same news may appear more than once.</p>"
            f"<details><summary>What failed</summary><ul>{items}</ul></details></section>"
        )

    jumps: list[str] = []
    if stories:
        jumps.append('<a href="#s1">Lead</a>')
    if len(stories) > 1:
        jumps.append('<a href="#stories">Stories</a>')
    if b.lines:
        jumps.append('<a href="#also">Also</a>')
    if b.reads:
        jumps.append('<a href="#later">For later</a>')

    controls = ""
    if len(jumps) > 1 or weighed or stories or b.reads:
        jump_html = (
            '<nav class="jump" aria-label="Sections">'
            + '<span class="sep" aria-hidden="true">·</span>'.join(jumps)
            + "</nav>"
            if len(jumps) > 1
            else ""
        )
        impact_html = (
            '<div class="impact" role="group" aria-label="Filter stories by weight" hidden>'
            '<button type="button" data-impact="all" aria-pressed="true">All</button>'
            '<button type="button" data-impact="high" aria-pressed="false">High impact (4–5)</button>'
            "</div>"
            if weighed
            else ""
        )
        copy_html = '<button type="button" class="copy-md-btn" data-copy-brief-md hidden>Copy as Markdown</button>'
        bar_hidden = " hidden" if not jump_html else ""
        controls += f'<div class="bar"{bar_hidden}>{jump_html}<div class="bar-tools">{impact_html}{copy_html}</div></div>'
    if stories:
        controls += (
            '<div class="filter-bar" hidden>'
            '<button type="button" class="pill" data-clear-topic hidden aria-label="Clear topic filter"></button>'
            '<span class="filter-count" aria-live="polite"></span>'
            "</div>"
        )
    if stories or b.reads:
        controls += '<p class="save-status" data-save-status role="status" aria-live="polite" hidden></p>'

    body = ""
    if stories:
        lead = stories[0]
        meta = ", ".join(x for x in (lead.topics[0] if lead.topics else "", lead.place) if x)
        meta = f"{e(meta)} · " if meta else ""
        lead_save = _save_btn(lead.id, lead.url, lead.headline, lead.summary, lead.source, lead.via, b.date, "story", lead.topics)
        lead_actions = f'<div class="actions">{lead_save}{_read_btn(lead)}</div>'
        body += (
            f'<article class="lead" id="s1" data-story data-weight="{lead.weight}">'
            f'<div class="top">{meter(lead.weight, True)}'
            f'<span class="meta">{meta}{_time(lead.published, tz, "when")}</span>'
            f"{src(lead.label, lead.access)}</div>"
            f'<h2>{_ext_link(lead.url, lead.headline)}</h2>'
            f"<p>{e(lead.summary)}</p>{_rel(0, stories, links, suffix=lead_actions)}</article>"
        )
        rows = []
        for i, s in enumerate(stories[1:], 1):
            when_html = _time(s.published, tz)
            where = f"{e(s.place)} · {when_html}" if s.place else when_html
            story_save = _save_btn(s.id, s.url, s.headline, s.summary, s.source, s.via, b.date, "story", s.topics)
            story_actions = f'<div class="actions">{story_save}{_read_btn(s)}</div>'
            rows.append(
                f'<article class="item" id="s{i + 1}" data-story data-weight="{s.weight}">'
                f'<div class="no"><span>#{i + 1:02d}</span>{meter(s.weight)}</div>'
                f'<div><h3>{_ext_link(s.url, s.headline)}{src(s.label, s.access)}</h3>'
                + (f"<p>{e(s.summary)}</p>" if s.summary else "")
                + f'{_rel(i, stories, links, prefix=f"<span class=\"when\">{where}</span>", suffix=story_actions)}</div></article>'
            )
        if rows:
            body += f'<div class="idx" id="stories">{"".join(rows)}</div>'
        body += (
            '<p class="empty filter-empty" hidden>No stories match this filter. '
            '<button type="button" class="link-btn" data-clear-all>Show all</button></p>'
        )
    else:
        body += '<p class="empty">Nothing new since the last brief.</p>'

    if b.lines:
        lis = "".join(
            f'<li>{_ext_link(x.url, x.text)}{src(x.label, x.access)} {_time(x.published, tz, "t")}</li>'
            for x in b.lines
        )
        body += f'<section class="sub" id="also"><h2>Also</h2><ul>{lis}</ul></section>'
    if b.reads:
        lis = "".join(
            f'<li>{_ext_link(r.url, r.headline)}{src(r.label, r.access)} <span class="w">{e(r.note)}</span>'
            f'{_save_btn(r.id, r.url, r.headline, r.note, r.source, r.via, b.date, "read", [])}</li>'
            for r in b.reads
        )
        body += f'<section class="sub" id="later"><h2>{"For the weekend" if weekend else "For later"}</h2><ul>{lis}</ul></section>'

    count = f"{len(stories)} {'story' if len(stories) == 1 else 'stories'}"
    by = f"Written by {e(b.writer)}." if b.writer else "Not written by a model."
    prev_link = None
    if prev_date:
        pd = date.fromisoformat(prev_date)
        prev_link = (f"/{prev_date}", f"‹ {pd.strftime('%A')} {short_date(pd)}")
    next_link = None
    if next_date:
        nd = date.fromisoformat(next_date)
        next_link = (f"/{next_date}", f"{nd.strftime('%A')} {short_date(nd)} ›")
    current_route = "" if next_date else "/"
    foot = (
        f'<footer class="foot"><p>About {_minutes(b)} minute{"s" if _minutes(b) != 1 else ""}. {count} from {b.candidates} items, '
        f'{_time(b.window_start, tz)} to {_time(b.window_end, tz)} ({e(tz.key)}). {by}</p>'
        f"{footer_nav(current=current_route, prev_link=prev_link, next_link=next_link)}</footer>"
    )
    page_body = (
        f'<main class="sheet" id="content" data-brief-date="{e(b.date)}">'
        f"{plate}{audio_bar}{notice}{controls}{body}{foot}</main>{READER_JS if stories else ''}{SAVE_JS if (stories or b.reads) else ''}"
    )
    return _page(f"Morning Brief, {day.strftime('%a')} {short_date(day)}", page_body, tweaks)


def archive_page(entries: list[tuple[str, str, int]], tweaks: bool = False) -> str:
    """entries: (date, lead headline, story count), newest first."""
    items: list[str] = []
    for d, h, n in entries:
        dt = date.fromisoformat(d)
        label_date = f"{dt.strftime('%a')} {short_date(dt, with_year=True)}"
        items.append(
            f'<li><a href="/{e(d)}"><time class="d" datetime="{e(d)}">{e(label_date)}</time>'
            f'<span><span class="h">{e(h)}</span> <span class="d">· {n} {"story" if n == 1 else "stories"}</span></span></a></li>'
        )
    lis = "".join(items)
    body = (
        '<main class="sheet archive" id="content"><header class="plate"><div class="k">All</div><h1 class="n">Briefs</h1></header>'
        + (f"<ol>{lis}</ol>" if lis else '<p class="empty">No briefs yet. The first one arrives at the next run.</p>')
        + f'<footer class="foot">{footer_nav(current="/archive")}</footer></main>'
    )
    return _page("Morning Brief archive", body, tweaks)
