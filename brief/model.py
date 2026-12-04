"""The brief as data: what the page shows and what is stored, one JSON file a day."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field, fields
from datetime import datetime

from . import prompt
from .feeds import PAYWALLED, UNLOCKED, Article

# Briefs saved before 0.3.0 had only the FT, and no access: they keep showing "FT".
OLD_SOURCE = "FT"


def _known(cls: type, d: dict) -> dict:
    """Keep only fields that `cls` knows, so briefs written by newer versions still load."""
    names = {f.name for f in fields(cls)}
    return {k: v for k, v in d.items() if k in names}


def _origin_defaults(known: dict) -> dict:
    """Coerces explicit JSON null values on origin fields to safe string defaults."""
    if "source" in known and known["source"] is None:
        known["source"] = OLD_SOURCE
    if "access" in known and known["access"] is None:
        known["access"] = ""
    if "via" in known and known["via"] is None:
        known["via"] = ""
    return known


def label(source: str, access: str, via: str = "") -> str:
    """What the page shows beside an item: "BBC", "FT Edit", "FT · paywalled"."""
    if access == UNLOCKED:
        return via or source
    if access == PAYWALLED:
        return f"{source} · paywalled"
    return source


@dataclass
class Also:
    """Another outlet's (or the same one's) report of a story's event."""

    url: str
    source: str = OLD_SOURCE
    access: str = ""
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)

    @classmethod
    def from_dict(cls, d: dict | str) -> "Also":
        return cls(url=d) if isinstance(d, str) else cls(**_origin_defaults(_known(cls, d)))


@dataclass
class Story:
    id: str
    url: str
    headline: str
    summary: str
    weight: int  # 2-5; 0 when no model wrote the brief
    topics: list[str]
    place: str
    published: str  # ISO 8601, UTC
    also: list[Also] = field(default_factory=list)  # other reports of the same event
    source: str = OLD_SOURCE
    access: str = ""  # free, unlocked or paywalled; "" in briefs from before 0.3.0
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)


@dataclass
class Line:
    id: str
    url: str
    text: str
    published: str
    source: str = OLD_SOURCE
    access: str = ""
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)

    @classmethod
    def from_dict(cls, d: dict) -> "Line":
        return cls(**_origin_defaults(_known(cls, d)))


@dataclass
class Read:
    id: str
    url: str
    headline: str
    note: str
    published: str
    source: str = OLD_SOURCE
    access: str = ""
    via: str = ""

    @property
    def label(self) -> str:
        return label(self.source, self.access, self.via)

    @classmethod
    def from_dict(cls, d: dict) -> "Read":
        return cls(**_origin_defaults(_known(cls, d)))


def _story(d: dict) -> Story:
    known = _origin_defaults(_known(Story, d))
    also = [Also.from_dict(a) for a in (known.pop("also", None) or [])]
    if known.get("topics") is None:
        known["topics"] = []
    if known.get("place") is None:
        known["place"] = ""
    return Story(**known, also=also)


def _origin(a: Article) -> dict:
    return {"source": a.source, "access": a.access, "via": a.via}


@dataclass
class Brief:
    date: str  # the local day it is for, YYYY-MM-DD
    issued: str  # ISO 8601 with offset
    window_start: str
    window_end: str
    candidates: int
    stories: list[Story]
    lines: list[Line]
    reads: list[Read]
    writer: str  # "claude-opus-5-5 (Claude)", or "" when no model could write it
    failures: list[str] = field(default_factory=list)  # one line per provider or feed that failed

    def to_dict(self) -> dict:
        return asdict(self)

    @classmethod
    def from_dict(cls, d: dict) -> "Brief":
        top = {k: v for k, v in _known(cls, d).items() if k not in {"stories", "lines", "reads"}}
        if top.get("failures") is None:
            top["failures"] = []
        if top.get("writer") is None:
            top["writer"] = ""
        return cls(
            **top,
            stories=[_story(s) for s in (d.get("stories") or [])],
            lines=[Line.from_dict(x) for x in (d.get("lines") or [])],
            reads=[Read.from_dict(r) for r in (d.get("reads") or [])],
        )


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="seconds")


def from_model(data: dict, candidates: list[Article]) -> tuple[list[Story], list[Line], list[Read]]:
    """Checks a model's answer against the articles it was given and keeps only what holds up.

    Unknown ids, repeats and empty text are dropped, weights are kept in 2-5 and topics to
    three. The reader gets only what they can open: a story whose id is paywalled links to a
    readable item in its `also` instead, or is dropped when there is none; a paywalled line or
    read is dropped, and so are paywalled `also` links. Source and access always come from the
    items, never from the answer.
    Raises ValueError when nothing usable is left, so the next provider gets a turn.
    """
    if not isinstance(data, dict):
        raise ValueError("answer is not a JSON object")
    for sec in ("stories", "lines", "reads"):
        val = data.get(sec)
        if val is not None and not isinstance(val, list):
            raise ValueError(f"{sec} must be a list")
    by_id = {a.id: a for a in candidates}
    used: set[str] = set()

    def take(item_id: object) -> Article | None:
        if not isinstance(item_id, str) or item_id not in by_id or item_id in used:
            return None
        used.add(item_id)
        return by_id[item_id]

    def text(value: object) -> str:
        return " ".join(value.split()) if isinstance(value, str) else ""

    stories: list[Story] = []
    for s in data.get("stories") or []:
        if not isinstance(s, dict):
            continue
        summary = text(s.get("summary"))
        if not summary:
            continue
        a = take(s.get("id"))
        if not a:
            continue
        raw_weight = s.get("weight", 2)
        if isinstance(raw_weight, bool):
            weight = 2
        else:
            try:
                weight = min(5, max(2, int(raw_weight)))
            except (TypeError, ValueError):
                weight = 2
        topics: list[str] = []
        raw_topics = s.get("topics")
        for t in raw_topics if isinstance(raw_topics, list) else []:
            t = text(t)
            if t and t.lower() not in {x.lower() for x in topics}:
                topics.append(t)
        raw_also = s.get("also")
        others = [by_id[x] for x in (raw_also if isinstance(raw_also, list) else []) if take(x)]
        if not a.readable:
            # The link goes to a version the reader can open, or the story is left out.
            open_ = next((o for o in others if o.readable), None)
            if not open_:
                continue
            others, a = [o for o in others if o is not open_], open_
        headline = text(s.get("headline")) or a.title
        also = [Also(o.url, **_origin(o)) for o in others if o.readable]
        stories.append(Story(a.id, a.url, headline, summary, weight, topics[:3], text(s.get("place")), iso(a.published), also,
                             **_origin(a)))
    if not stories:
        raise ValueError("no usable stories in the answer")
    # Most important first; the model's own order breaks ties.
    stories.sort(key=lambda s: -s.weight)

    lines = [
        Line(a.id, a.url, text(x.get("text")), iso(a.published), **_origin(a))
        for x in data.get("lines") or []
        if isinstance(x, dict) and text(x.get("text")) and (a := take(x.get("id"))) and a.readable
    ]
    reads = [
        Read(a.id, a.url, a.title, note, iso(a.published), **_origin(a))
        for x in data.get("reads") or []
        if isinstance(x, dict) and (note := text(x.get("note"))) and (a := take(x.get("id"))) and a.readable
    ][:prompt.MAX_READS]
    return stories, lines, reads


def _kind(v: object) -> str:
    if v is None:
        return "null"
    if isinstance(v, bool):
        return "true or false"
    return {str: "a string", int: "a number", float: "a number", list: "a list", dict: "an object"}.get(type(v), type(v).__name__)


def _fits(v: object, spec: dict) -> bool:
    kind = spec.get("type")
    if kind == "string":
        return isinstance(v, str)
    if kind == "integer":
        return isinstance(v, int) and not isinstance(v, bool) and v in spec.get("enum", [v])
    if kind == "array":
        return isinstance(v, list) and all(_fits(x, spec["items"]) for x in v)
    return True


def _wanted(spec: dict) -> str:
    if "enum" in spec:
        return "one of " + ", ".join(map(str, spec["enum"]))
    if spec.get("type") == "array":
        return "a list of strings"
    return "a string"


def problems(data: object, candidates: list[Article]) -> list[str]:
    """Every way an answer breaks prompt.SCHEMA or the rules in prompt.SYSTEM, one line each; [] when none.

    Stricter than from_model, which quietly drops what doesn't hold up: this is for a writer
    that can fix its answer and send it again (`python -m brief ingest`). An answer with no
    problems loses nothing in from_model.
    """
    if not isinstance(data, dict):
        return [f"the answer must be a JSON object, not {_kind(data)}"]
    out: list[str] = []
    by_id = {a.id: a for a in candidates}
    ids = set(by_id)
    used: dict[str, str] = {}
    sections = prompt.SCHEMA["properties"]
    for key in sorted(data.keys() - sections.keys()):
        out.append(f"unknown top-level key {key!r}: the answer has only stories, lines and reads")
    for key, section in sections.items():
        if key not in data:
            out.append(f"{key!r} is missing: use [] when there are none")
            continue
        items = data[key]
        if not isinstance(items, list):
            out.append(f"{key} must be a list, not {_kind(items)}")
            continue
        spec = section["items"]
        for i, item in enumerate(items):
            at = f"{key}[{i}]"
            if not isinstance(item, dict):
                out.append(f"{at} must be an object, not {_kind(item)}")
                continue
            out += [f"{at} has no {k!r}" for k in spec["required"] if k not in item]
            out += [f"{at} has an unknown key {k!r}" for k in sorted(item.keys() - spec["properties"].keys())]
            for k, prop in spec["properties"].items():
                if k in item and not _fits(item[k], prop):
                    got = item[k] if isinstance(item[k], int) and not isinstance(item[k], bool) else _kind(item[k])
                    out.append(f"{at}.{k} must be {_wanted(prop)}, not {got}")
            for k in ("headline", "summary", "text", "note"):
                if isinstance(item.get(k), str) and not item[k].strip():
                    out.append(f"{at}.{k} is empty")
            if key == "lines" and isinstance(item.get("text"), str):
                words = len(item["text"].split())
                if words > 20:
                    out.append(f"{at}.text has {words} words; at most 20")
            topics = item.get("topics")
            if key == "stories" and isinstance(topics, list):
                if not 1 <= len(topics) <= 3:
                    out.append(f"{at}.topics must hold one to three topics, not {len(topics)}")
                if any(isinstance(t, str) and not t.strip() for t in topics):
                    out.append(f"{at}.topics has an empty topic")
                seen_topics: dict[str, str] = {}
                for t in topics:
                    if not isinstance(t, str):
                        continue
                    parts = t.split()
                    if not parts:
                        continue
                    if len(parts) > 2:
                        out.append(f"{at}.topics has {t!r} ({len(parts)} words); at most two words each")
                    norm = " ".join(parts).lower()
                    if norm in seen_topics:
                        first = seen_topics[norm]
                        detail = f" (matches {first!r})" if first != t else ""
                        out.append(f"{at}.topics has a duplicate topic {t!r}{detail}")
                    else:
                        seen_topics[norm] = t
            own = by_id.get(item.get("id")) if isinstance(item.get("id"), str) else None
            given = item.get("source")
            if own and isinstance(given, str) and " ".join(given.split()).lower() != own.source.lower():
                out.append(f"{at}.source must be {own.source!r}, the source of its id, not {given!r}")
            if own and not own.readable:
                also = item.get("also") if key == "stories" and isinstance(item.get("also"), list) else []
                j = next((j for j, x in enumerate(also) if isinstance(x, str) and x in by_id and by_id[x].readable), None)
                if j is not None:
                    out.append(f"{at}.id {own.id!r} is paywalled but also[{j}] ({by_id[also[j]].source}, {by_id[also[j]].access}) "
                               "can be opened: make that one the id and put the paywalled one in also")
                elif key == "stories":
                    out.append(f"{at}.id {own.id!r} is paywalled and the reader can't open it: make the id a free or "
                               "unlocked item on the same event, with this one in also, or leave the story out")
                else:
                    out.append(f"{at}.id {own.id!r} is paywalled and the reader can't open it: leave it out")
            refs = [("id", item.get("id"))]
            if key == "stories" and isinstance(item.get("also"), list):
                refs += [(f"also[{j}]", x) for j, x in enumerate(item["also"])]
            for where, ref in refs:
                if not isinstance(ref, str):
                    continue  # the wrong type is already reported
                if ref not in ids:
                    out.append(f"{at}.{where} {ref!r} is not the id of any item")
                elif ref in used:
                    out.append(f"{at}.{where} {ref!r} is already used at {used[ref]}; each id goes in one place only")
                else:
                    used[ref] = f"{at}.{where}"
    if data.get("stories") == []:
        out.append("stories is empty: a brief needs at least one story")
    if isinstance(data.get("reads"), list) and len(data["reads"]) > prompt.MAX_READS:
        out.append(f"reads holds {len(data['reads'])} items; at most {prompt.MAX_READS}")
    return out


def digest(b: Brief, base_url: str = "") -> dict:
    """The brief as another reader wants it: `python -m brief latest --json`, /api/latest.json."""
    origin = lambda x: {"source": x.source, "access": x.access, "label": x.label}  # noqa: E731
    story = lambda s: {"headline": s.headline, "summary": s.summary, "weight": s.weight, "topics": s.topics,  # noqa: E731
                       "place": s.place, "url": s.url, "published": s.published, **origin(s),
                       "also": [{"url": a.url, **origin(a)} for a in s.also]}
    return {
        "date": b.date,
        "issued": b.issued,
        "page": f"{base_url}/{b.date}" if base_url else "",
        "writer": b.writer,
        "by_model": bool(b.writer),
        "window_start": b.window_start,
        "window_end": b.window_end,
        "candidates": b.candidates,
        "lead": story(b.stories[0]) if b.stories else None,
        "top_headlines": [s.headline for s in b.stories[:3]],
        "stories": [story(s) for s in b.stories],
        "lines": [{"text": x.text, "url": x.url, "published": x.published, **origin(x)} for x in b.lines],
        "reads": [{"headline": r.headline, "note": r.note, "url": r.url, "published": r.published, **origin(r)} for r in b.reads],
    }


def without_model(candidates: list[Article]) -> list[Story]:
    """When no model answers: every item the reader can open, as its outlet wrote it, newest first, with no weights."""
    return [
        Story(a.id, a.url, a.title, a.standfirst, 0, [], "", iso(a.published), [], **_origin(a))
        for a in sorted(candidates, key=lambda a: a.published, reverse=True)
        if a.readable
    ]


def related(stories: list[Story], limit: int = 5) -> list[list[int]]:
    """For each story, the indexes of other stories sharing a topic, ranked by shared count then order."""
    keys = [{" ".join(t.lower().split()) for t in s.topics if t and t.strip()} for s in stories]
    out: list[list[int]] = []
    for i in range(len(stories)):
        matches = [(len(keys[i] & keys[j]), j) for j in range(len(stories)) if j != i and keys[i] & keys[j]]
        matches.sort(key=lambda pair: (-pair[0], pair[1]))
        out.append([j for _, j in matches[:limit]])
    return out
