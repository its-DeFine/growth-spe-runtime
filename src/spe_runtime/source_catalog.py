"""Public feed catalogs shipped with this runtime."""

import json
from pathlib import Path
from urllib.parse import urlsplit

PACKAGED = Path(__file__).parent / "source_lists"
DEFAULT_CATALOG = "livepeer-7"
ECOSYSTEM_CATALOG = "ecosystem-25"
GPU_MARKET_CATALOG = "gpu-market-v1"
LEGACY_SOURCES = ("forum", "docs", "releases", "chain", "forum-demand", "forum-yield", "forum-survey")
# Order is part of the rights pin recorded by every enrolled cycle.
ECOSYSTEM_SOURCES = (*LEGACY_SOURCES, "node", "livepeer-blog", "venice", "bittensor", "akash", "ionet",
                     "render", "aethir", "nosana", "lambda", "runpod", "coreweave", "together", "fal",
                     "replicate", "hn-inference", "hn-video", "arxiv")
GPU_MARKET_EDITORIAL_SOURCES = frozenset({"akash-news", "coreweave-news", "silicondata-market", "hpcwire-gpu", "amd-news"})
GPU_MARKET_SOURCES = (
    *(name for name in ECOSYSTEM_SOURCES if name != "arxiv"),
    "arxiv-serving", "arxiv-video-serving", "akash-news", "coreweave-news",
    "silicondata-market", "hpcwire-gpu", "amd-news",
)
FILES = {
    "livepeer": "livepeer",
    "competitors": "market_competitor",
    "world_technology": "world_technology",
}


def load_sources():
    root = PACKAGED
    sources = {}
    for filename, desk in FILES.items():
        for entry in json.loads((root / f"{filename}.json").read_text()):
            name = entry["id"]
            url = urlsplit(entry["url"])
            if (
                not name
                or name in sources
                or entry["desk"] != desk
                or url.scheme != "https"
                or not url.hostname
                or url.username
                or url.password
                or entry["kind"] not in {"json", "rss", "atom", "github_releases", "html_text", "jsonrpc"}
                or type(entry["max_items"]) is not int
                or not 1 <= entry["max_items"] <= 100
                or not entry["what_to_watch"].strip()
            ):
                raise ValueError(f"Invalid source entry in {filename}.json: {name}")
            sources[name] = entry
    return sources


SOURCES = load_sources()
ENDPOINTS = {name: entry["url"] for name, entry in SOURCES.items()}


def source_ids(catalog=DEFAULT_CATALOG):
    if catalog == DEFAULT_CATALOG:
        return LEGACY_SOURCES
    if catalog == ECOSYSTEM_CATALOG:
        return ECOSYSTEM_SOURCES
    if catalog == GPU_MARKET_CATALOG:
        return GPU_MARKET_SOURCES
    raise ValueError(f"Unknown public source catalog: {catalog}")
