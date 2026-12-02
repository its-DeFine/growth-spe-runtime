"""Project public responses into stable, bounded items. No linked document is fetched."""

import json
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from urllib.parse import urljoin
from xml.etree import ElementTree

from .contracts import canonical, digest, safe_url


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.parts = []
        self.hidden = False

    def handle_starttag(self, tag, attrs):
        if tag in {"style", "script"}:
            self.hidden = True

    def handle_endtag(self, tag):
        if tag in {"style", "script"}:
            self.hidden = False

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def plain(text):
    parser = VisibleText()
    parser.feed(text)
    return " ".join(" ".join(parser.parts).split())


def item(key, url, text, stamp=None, **revision):
    link = safe_url(url)
    if len(text) > 8000:
        revision["full_text_sha256"] = digest(text)
    return {
        "id": str(key),
        "url": link,
        "text": text[:8000],
        "source_updated_at": stamp,
        "native_revision": revision,
    }


def feed_items(config, raw):
    if b"<!ENTITY" in raw.upper():
        raise ValueError("XML entities are not accepted")
    try:
        root = ElementTree.fromstring(raw)
    except ElementTree.ParseError as exc:
        raise ValueError("Invalid XML feed") from exc
    atom = config["kind"] == "atom"
    for entry in root.findall("{*}entry" if atom else "./{*}channel/{*}item"):
        if atom:
            link = next(
                (e.get("href") for e in entry.findall("{*}link") if e.get("rel", "alternate") == "alternate"),
                None,
            )
            stamp = entry.findtext("{*}updated") or entry.findtext("{*}published")
            summary = entry.findtext("{*}summary") or entry.findtext("{*}content")
        else:
            link = entry.findtext("link")
            stamp = entry.findtext("{http://www.w3.org/2005/Atom}updated") or entry.findtext("pubDate")
            if stamp and not stamp[:4].isdigit():
                stamp = parsedate_to_datetime(stamp).astimezone(UTC).isoformat()
            summary = entry.findtext("description") or entry.findtext("{*}encoded")
        if link:
            link = urljoin(config["url"], link)
            key = entry.findtext("{*}id" if atom else "guid") or link
            title = plain(entry.findtext("{*}title") or "")
            yield item(key, link, (title + "\n" + plain(summary or "")).strip(), stamp)


class PriceRows(HTMLParser):
    """Lambda's published GPU-hour tables. A quote is identified by its non-price terms."""

    def __init__(self):
        super().__init__()
        self.rows = []
        self.headers = []
        self.cells = []
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == "table":
            self.headers = []
        if tag == "tr":
            self.cells = []
        if tag in {"th", "td"}:
            self.cell = []

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data.strip())

    def handle_endtag(self, tag):
        if tag in {"th", "td"} and self.cell is not None:
            self.cells.append(" ".join(filter(None, self.cell)))
            self.cell = None
        if tag == "tr":
            if any("PRICE/GPU/HR" in col for col in self.cells):
                self.headers = self.cells
            elif self.headers and len(self.cells) == len(self.headers):
                self.rows.append(dict(zip(self.headers, self.cells)))


class ArticleLinks(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.articles = {}
        self.link = None
        self.parts = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            href = urljoin(self.base, dict(attrs).get("href") or "")
            self.link = href if href.startswith("https://aethir.com/blog-posts/") else None
            self.parts = []

    def handle_data(self, data):
        if self.link and data.strip():
            self.parts.append(data.strip())

    def handle_endtag(self, tag):
        if tag == "a" and self.link:
            if self.parts:
                self.articles.setdefault(self.link, self.parts)
            self.link = None


class DatedBlogCards(HTMLParser):
    """Akash and Silicon Data link each dated title in a /blog/ article card."""

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.articles = {}
        self.link = None
        self.field = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "a":
            href = attrs.get("href") or ""
            self.link = urljoin(self.base, href) if href.startswith("/blog/") else None
            self.title = self.summary = self.date = ""
            self.field = None
        elif self.link:
            if tag == "time":
                self.date = attrs.get("datetime") or ""
            if tag in {"h3", "p"}:
                self.field, self.parts = tag, []

    def handle_data(self, data):
        if self.link and self.field:
            self.parts.append(data)

    def handle_endtag(self, tag):
        if not self.link:
            return
        if tag == self.field:
            value = " ".join("".join(self.parts).split())
            if tag == "h3":
                self.title = value
            elif self.title:
                self.summary = value
            elif "•" in value:
                try:
                    day = datetime.strptime(value.rsplit("•", 1)[1].strip(), "%b %d, %Y")
                    self.date = day.replace(tzinfo=UTC).isoformat()
                except ValueError:
                    pass
            self.field = None
        if tag == "a":
            if self.title and self.date:
                self.articles[self.link] = item(self.link, self.link, (self.title + "\n" + self.summary).strip(),
                                                self.date, date_precision="day")
            self.link = None


def arxiv_papers(raw):
    """Use the date of the deposited manuscript version, independent of DOI registration."""
    for row in json.loads(raw)["data"]:
        attrs = row["attributes"]
        link = safe_url(attrs["url"])
        ident = link.removeprefix("https://arxiv.org/abs/")
        if link == ident or not ident or row["id"].lower() != f"10.48550/arxiv.{ident.lower()}":
            raise ValueError("DataCite record does not match its arXiv article")
        submitted = [d["date"] for d in attrs["dates"] if d["dateType"] == "Submitted"]
        latest = max(submitted, key=datetime.fromisoformat) if submitted else None
        first = min(submitted, key=datetime.fromisoformat) if submitted else None
        title = attrs["titles"][0]["title"]
        abstract = next((d["description"] for d in attrs["descriptions"] if d["descriptionType"] == "Abstract"), "")
        yield item(ident, link, title + "\n" + abstract, latest, doi=row["id"], first_submitted_at=first)


def price_terms(prices, path=()):
    if "usd" in prices:
        quote = f"{' '.join(path)} ${prices['usd']}"
        if "diem" in prices:
            quote += f" ({prices['diem']} Diem)"
        yield quote
    else:
        for option, value in sorted(prices.items()):
            if isinstance(value, dict):
                yield from price_terms(value, (*path, option))


def project(config, raw):
    fmt = config.get("parser", config["kind"])
    url = config["url"]
    if fmt in {"rss", "atom"}:
        yield from feed_items(config, raw)
    elif fmt == "dated_blog_cards":
        cards = DatedBlogCards(url)
        cards.feed(raw.decode())
        yield from cards.articles.values()
    elif fmt == "arxiv_datacite":
        yield from arxiv_papers(raw)
    elif fmt == "github_releases":
        for r in json.loads(raw):
            yield item(
                r["id"],
                r["html_url"],
                f"{r['tag_name']}: {r.get('name') or ''}\n{r.get('body') or ''}",
                r.get("published_at"),
                tag=r["tag_name"],
                prerelease=r["prerelease"],
            )
    elif fmt == "hn_stories":
        for story in json.loads(raw)["hits"]:
            key = story["objectID"]
            link = story.get("url") or ""
            if not link.startswith("https://") or "?" in link:
                link = f"https://hn.algolia.com/api/v1/items/{key}"
            yield item(
                key, link, story["title"] + "\n" + plain(story.get("story_text") or ""), story["created_at"]
            )
    elif fmt == "venice_models":
        for model in json.loads(raw)["data"]:
            spec = model["model_spec"]
            prices = spec["pricing"]
            terms = " · ".join(price_terms(prices)) or canonical(prices)
            availability = {True: "offline", False: "available"}.get(
                spec.get("offline"), "availability unknown"
            )
            yield item(model["id"], url, f"{model['id']} · {availability} · {terms}", pricing=prices)
    elif fmt == "lambda_prices":
        table = PriceRows()
        table.feed(raw.decode())
        for row in table.rows:
            price = next((row.pop(k) for k in list(row) if "PRICE/GPU/HR" in k), "")
            row.pop("Action", None)
            if price.startswith("$"):
                terms = ", ".join(f"{k.lower()} {v}" for k, v in row.items())
                yield item(digest(row), url, f"{price}/GPU/hour · {terms}")
    elif fmt == "aethir_articles":
        links = ArticleLinks(url)
        links.feed(raw.decode())
        for href, parts in links.articles.items():
            try:
                day = datetime.strptime(parts[0], "%B %d, %Y").replace(tzinfo=UTC).isoformat()
            except ValueError:
                day = None
            yield item(href, href, " ".join(parts[1:] if day else parts), day)
    elif fmt == "html_text":
        yield item("page", url, plain(raw.decode()))
    elif fmt == "json":
        for row in json.loads(raw):
            yield item(row["id"], row["url"], row["text"], row.get("source_updated_at"))
    else:
        raise ValueError(f"Unknown source parser: {fmt}")
