import asyncio
import argparse
import contextlib
from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import html as html_lib
import json
import logging
import re
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Dict, List, Optional

import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates


_BASE_DIR = Path(__file__).resolve().parent
_DEFAULT_OUTPUT = _BASE_DIR / "bond_yield_news.json"
_TEMPLATES_DIR = _BASE_DIR / "templates"
_REFRESH_INTERVAL_SECONDS = 3600
_LIMIT_PER_QUERY = 10
_logger = logging.getLogger(__name__)
_templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))
_data_cache: Dict[str, Any] | None = None
_refresh_lock = asyncio.Lock()

_TAGS_RE = re.compile(r"<[^>]+>")


def _strip_html(value: Optional[str]) -> str:
    if not value:
        return ""
    return _TAGS_RE.sub("", html_lib.unescape(str(value))).strip()


def _to_iso(value: Any) -> Optional[str]:
    if value is None:
        return None
    try:
        if isinstance(value, dt.datetime):
            dt_value = value
        else:
            dt_value = dt.datetime(*value[:6])
        if dt_value.tzinfo is None:
            dt_value = dt_value.replace(tzinfo=dt.timezone.utc)
        return dt_value.isoformat()
    except Exception:
        return None


def _build_queries() -> List[str]:
    return [
        "US Treasury yield",
        "10 year Treasury yield",
        "2 year Treasury yield",
        "30 year Treasury yield",
        "US bond yield",
        "US government bond yield",
        "long bond yield",
        "Treasury yield curve",
        "Fed bond yield",
    ]


def fetch_google_news(query: str, limit: int = 10) -> List[Dict[str, Any]]:
    query_enc = urllib.parse.quote_plus(query)
    url = (
        "https://news.google.com/rss/search?"
        f"q={query_enc}&hl=en-US&gl=US&ceid=US:en"
    )
    articles: List[Dict[str, Any]] = []
    seen: set[str] = set()

    try:
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=20) as response:
            xml_text = response.read().decode("utf-8", errors="replace")
    except Exception as error:
        _logger.warning("Google News fetch failed for query %r: %s", query, error)
        return articles

    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError as error:
        _logger.warning("Google News returned invalid RSS for query %r: %s", query, error)
        return articles

    for item in root.findall("./channel/item")[:limit]:
        title = _strip_html(item.findtext("title", default=""))
        link = item.findtext("link", default="")
        summary = _strip_html(item.findtext("description", default=""))
        pub_date = item.findtext("pubDate", default="")
        key = (link or title).strip()
        if not key or key in seen:
            continue
        seen.add(key)

        published = None
        if pub_date:
            try:
                published = dt.datetime.strptime(pub_date, "%a, %d %b %Y %H:%M:%S %Z")
            except ValueError:
                try:
                    published = dt.datetime.strptime(pub_date, "%a, %d %b %Y %H:%M:%S GMT")
                except ValueError:
                    published = None

        articles.append(
            {
                "title": title,
                "summary": summary,
                "link": link,
                "source": "Google News",
                "query": query,
                "published": _to_iso(published),
                "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
            }
        )

    return articles


def fetch_bond_yield_news(limit_per_query: int = 10) -> List[Dict[str, Any]]:
    queries = _build_queries()
    with ThreadPoolExecutor(max_workers=len(queries)) as executor:
        results = executor.map(
            lambda query: fetch_google_news(query, limit=limit_per_query),
            queries,
        )
        collected = [article for articles in results for article in articles]

    seen: set[str] = set()
    unique: List[Dict[str, Any]] = []
    for article in collected:
        key = (article.get("link") or article.get("title") or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        unique.append(article)

    unique.sort(
        key=lambda x: x.get("published") or "1970-01-01T00:00:00+00:00",
        reverse=True,
    )
    return unique


def fetch_us_bond_yields() -> Dict[str, float]:
    symbols = {
        "US 13W": "^IRX",
        "US 5Y": "^FVX",
        "US 10Y": "^TNX",
        "US 30Y": "^TYX",
    }
    def fetch_yield(item: tuple[str, str]) -> tuple[str, float | None]:
        label, symbol = item
        url = f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}?range=1d&interval=1m"
        try:
            request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(request, timeout=20) as response:
                data = json.loads(response.read().decode("utf-8", errors="replace"))
            result = data.get("chart", {}).get("result", [{}])[0]
            meta = result.get("meta", {})
            value = meta.get("regularMarketPrice")
            if value is not None:
                return label, float(value)
        except Exception as error:
            _logger.warning("Could not fetch %s Treasury yield: %s", label, error)
        return label, None

    with ThreadPoolExecutor(max_workers=len(symbols)) as executor:
        results = dict(
            (label, value)
            for label, value in executor.map(fetch_yield, symbols.items())
            if value is not None
        )
    return results


def collect_data(limit_per_query: int = 10) -> Dict[str, Any]:
    """Fetch bond-yield news and current yield values."""
    articles = fetch_bond_yield_news(limit_per_query=limit_per_query)
    return {
        "agent": "us_bond_yield_news_agent",
        "fetched_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        "count": len(articles),
        "articles": articles,
        "bond_yields": fetch_us_bond_yields(),
    }


def _write_payload(payload: Dict[str, Any], output_file: str | Path) -> None:
    output_path = Path(output_file)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def run_once(output_file: str | Path = _DEFAULT_OUTPUT, limit_per_query: int = 10) -> Dict[str, Any]:
    payload = collect_data(limit_per_query=limit_per_query)
    _write_payload(payload, output_file)
    articles = payload["articles"]

    print("U.S. Treasury bond yields:")
    yields = payload["bond_yields"]
    if yields:
        for label, value in yields.items():
            print(f"- {label}: {value:.3f}%")
    else:
        print("- No live yield data available right now")

    print(f"\nFetched {len(articles)} U.S. bond-yield news items")
    for article in articles[:5]:
        print(f"- {article.get('title')} | {article.get('source')} | {article.get('published')}")
    return payload


async def _refresh_data(limit_per_query: int = 10) -> Dict[str, Any]:
    """Refresh and cache data, serializing concurrent refresh requests."""
    global _data_cache
    async with _refresh_lock:
        payload = await asyncio.to_thread(collect_data, limit_per_query)
        await asyncio.to_thread(_write_payload, payload, _DEFAULT_OUTPUT)
        _data_cache = payload
        return payload


async def _refresh_loop(interval_seconds: int | None = None) -> None:
    refresh_interval = (
        _REFRESH_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
    )
    while True:
        try:
            await _refresh_data(_LIMIT_PER_QUERY)
        except Exception:
            _logger.exception("Scheduled bond-yield refresh failed")
        await asyncio.sleep(refresh_interval)


@contextlib.asynccontextmanager
async def lifespan(_: FastAPI):
    refresh_task = asyncio.create_task(_refresh_loop())
    try:
        yield
    finally:
        refresh_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await refresh_task


api = FastAPI(
    title="U.S. Bond Yield News Agent",
    description="U.S. Treasury yield quotes and related news.",
    version="1.0.0",
    lifespan=lifespan,
)


@api.get("/", response_class=HTMLResponse)
async def dashboard(request: Request):
    return _templates.TemplateResponse(
        request,
        "bond_yield_dashboard.html",
        {"fetched_at": (_data_cache or {}).get("fetched_at")},
    )


@api.get("/api/data")
async def get_dashboard_data() -> Dict[str, Any]:
    if _data_cache is not None:
        return _data_cache
    try:
        return await _refresh_data(_LIMIT_PER_QUERY)
    except Exception as error:
        _logger.exception("Initial bond-yield data fetch failed")
        raise HTTPException(
            status_code=503,
            detail=f"Could not fetch bond-yield data: {error}",
        ) from error


@api.post("/api/refresh")
async def refresh_dashboard_data() -> Dict[str, Any]:
    try:
        return await _refresh_data(_LIMIT_PER_QUERY)
    except Exception as error:
        _logger.exception("Requested bond-yield refresh failed")
        raise HTTPException(
            status_code=503,
            detail=f"Could not refresh bond-yield data: {error}",
        ) from error


def main() -> None:
    parser = argparse.ArgumentParser(description="U.S. bond-yield news dashboard")
    parser.add_argument("--run-once", action="store_true", help="Fetch once, write JSON, and exit")
    parser.add_argument("--serve", action="store_true", help="Start the FastAPI browser dashboard")
    parser.add_argument("--host", default="127.0.0.1", help="Host for the web server")
    parser.add_argument("--port", type=int, default=8001, help="Port for the web server")
    parser.add_argument("--interval-hours", type=float, default=1.0, help="Scheduled refresh interval in hours")
    parser.add_argument("--limit-per-query", type=int, default=10, help="Max items per Google News query")
    parser.add_argument("--output", type=str, default=str(_DEFAULT_OUTPUT), help="JSON output file path")
    args = parser.parse_args()

    if args.run_once:
        run_once(output_file=args.output, limit_per_query=args.limit_per_query)
        return

    if args.interval_hours <= 0:
        parser.error("--interval-hours must be greater than zero")

    global _REFRESH_INTERVAL_SECONDS, _LIMIT_PER_QUERY
    _REFRESH_INTERVAL_SECONDS = max(60, int(args.interval_hours * 3600))
    _LIMIT_PER_QUERY = args.limit_per_query
    uvicorn.run(api, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
