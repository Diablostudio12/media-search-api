import os
import logging
from urllib.parse import urljoin, urlparse, urlencode

import cloudscraper
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
from flask_cors import CORS

# Configuration
DEFAULT_BASE_URL = "https://animesalt.cx"
DEFAULT_BASE_URLS = (
    "https://animesalt.cx,"
    "https://animesalttv.to,"
    "https://animesalt.at,"
    "https://animesalt.me"
)
BASE_URL = os.getenv("BASE_URL", DEFAULT_BASE_URL).rstrip("/")
_configured_urls = os.getenv("BASE_URLS", DEFAULT_BASE_URLS)
SITE_BASE_URLS = list(dict.fromkeys(
    [BASE_URL] + [
        item.strip().rstrip("/")
        for item in _configured_urls.split(",")
        if item.strip()
    ]
))
ALLOWED_HOSTS = {
    urlparse(site_url).hostname
    for site_url in SITE_BASE_URLS
    if urlparse(site_url).hostname
}
REQUEST_TIMEOUT = int(os.getenv("REQUEST_TIMEOUT", "20"))
MAX_RESPONSE_SIZE = 10 * 1024 * 1024
ALLOWED_ORIGINS = os.getenv("CORS_ORIGINS", "*")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_RESPONSE_SIZE

CORS(
    app,
    resources={
        r"/api/*": {
            "origins": ALLOWED_ORIGINS.split(",")
            if ALLOWED_ORIGINS != "*"
            else "*"
        }
    },
)

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def create_scraper():
    scraper = cloudscraper.create_scraper(
        browser={
            "browser": "chrome",
            "platform": "windows",
            "desktop": True,
        }
    )
    scraper.headers.update({
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        ),
        "Accept": "text/html,application/xhtml+xml",
        "Accept-Language": "en-US,en;q=0.9",
    })
    return scraper


def fetch_page(url):
    try:
        with create_scraper() as scraper:
            response = scraper.get(
                url,
                timeout=REQUEST_TIMEOUT,
                allow_redirects=True,
                stream=True,
            )
            try:
                response.raise_for_status()
                content_type = response.headers.get("Content-Type", "")
                if "text/html" not in content_type.lower():
                    raise ValueError("The requested resource is not HTML.")

                content = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    content.extend(chunk)
                    if len(content) > MAX_RESPONSE_SIZE:
                        raise ValueError(
                            "Response exceeds maximum allowed size."
                        )
                return BeautifulSoup(bytes(content), "html.parser")
            finally:
                response.close()
    except Exception as exc:
        logger.exception("Page fetching failed: %s", url)
        raise RuntimeError("Unable to fetch the requested page.") from exc


def validate_page_url(url):
    if not url:
        raise ValueError("URL parameter is required.")

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Only HTTP and HTTPS URLs are supported.")
    if parsed.hostname not in ALLOWED_HOSTS:
        raise ValueError("URL must belong to one of the configured target hosts.")
    if parsed.port not in (None, 80, 443):
        raise ValueError("Custom ports are not allowed.")
    if parsed.username or parsed.password:
        raise ValueError("Credentials in URLs are not allowed.")

    return url


def extract_poster(element, site_base_url):
    image = element.find("img")
    if not image:
        return None

    for attribute in ("data-src", "data-lazy-src", "data-original", "src"):
        value = image.get(attribute)
        if value and not value.startswith("data:image"):
            return urljoin(site_base_url + "/", value)

    return None


def parse_search_results(soup, site_base_url):
    results = []
    seen_urls = set()

    selectors = [
        "article",
        ".post",
        ".post-item",
        ".movie-item",
        ".video-item",
        ".search-result",
        ".result-item",
        ".item",
    ]

    elements = []
    for selector in selectors:
        elements = soup.select(selector)
        if elements:
            break

    if not elements:
        elements = soup.select("a:has(img)")

    base_host = urlparse(site_base_url).hostname

    for element in elements:
        link = element.select_one("a[href]")
        if element.name == "a" and element.get("href"):
            link = element
        if not link:
            continue

        href = link.get("href")
        if not href:
            continue

        page_url = urljoin(site_base_url + "/", href)
        if urlparse(page_url).hostname != base_host:
            continue
        if page_url in seen_urls:
            continue

        title = (
            link.get("title")
            or link.get("aria-label")
            or link.get_text(" ", strip=True)
        )
        if not title:
            heading = element.select_one("h1, h2, h3, h4, .title")
            if heading:
                title = heading.get_text(" ", strip=True)
        if not title:
            continue

        poster = (
            extract_poster(element, site_base_url)
            or extract_poster(link, site_base_url)
        )
        results.append({
            "title": title.strip(),
            "url": page_url,
            "poster": poster,
        })
        seen_urls.add(page_url)

    return results


def extract_episodes(soup, page_url):
    episodes = []
    seen_urls = set()

    selectors = [
        ".episodes a[href]",
        ".episode-list a[href]",
        ".episodelist a[href]",
        ".episode-listing a[href]",
        ".episodes-list a[href]",
        ".playlist a[href]",
        ".seasons a[href]",
        ".eplister a[href]",
        ".episodios a[href]",
        ".watch-list a[href]",
        ".download-links a[href]",
    ]

    elements = []
    for selector in selectors:
        elements.extend(soup.select(selector))

    if not elements:
        for link in soup.select("a[href]"):
            text = link.get_text(" ", strip=True).lower()
            if any(keyword in text for keyword in (
                "episode", "episodio", "season", "watch"
            )):
                elements.append(link)

    base_host = urlparse(page_url).hostname

    for element in elements:
        href = element.get("href")
        if not href:
            continue

        episode_url = urljoin(page_url, href)
        if urlparse(episode_url).hostname != base_host:
            continue
        if episode_url in seen_urls:
            continue

        title = element.get_text(" ", strip=True) or element.get("title", "")
        episodes.append({
            "title": title.strip(),
            "url": episode_url,
        })
        seen_urls.add(episode_url)

    return episodes


def extract_iframes(soup, page_url):
    embeds = []
    seen_urls = set()

    for iframe in soup.select("iframe[src]"):
        src = iframe.get("src")
        if not src:
            continue

        embed_url = urljoin(page_url, src)
        if embed_url in seen_urls:
            continue

        embeds.append({
            "url": embed_url,
            "title": iframe.get("title", ""),
            "name": iframe.get("name", ""),
        })
        seen_urls.add(embed_url)

    return embeds


@app.route("/api/search", methods=["GET"])
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({
            "success": False,
            "error": "Search query is required.",
        }), 400
    if len(query) > 200:
        return jsonify({
            "success": False,
            "error": "Search query is too long.",
        }), 400

    combined_results = []
    seen_urls = set()
    successful_sources = []

    for site_base_url in SITE_BASE_URLS:
        try:
            search_url = f"{site_base_url}/?{urlencode({'s': query})}"
            soup = fetch_page(search_url)
            site_results = parse_search_results(soup, site_base_url)
            successful_sources.append(site_base_url)

            for item in site_results:
                if item["url"] not in seen_urls:
                    combined_results.append(item)
                    seen_urls.add(item["url"])
        except Exception:
            logger.warning(
                "Search failed for configured source: %s",
                site_base_url,
                exc_info=True,
            )

    if not successful_sources:
        return jsonify({
            "success": False,
            "error": "Search failed on all configured target domains.",
        }), 502

    return jsonify({
        "success": True,
        "query": query,
        "total": len(combined_results),
        "sources_checked": successful_sources,
        "results": combined_results,
    }), 200


@app.route("/api/details", methods=["GET"])
def details():
    page_url = request.args.get("url", "").strip()
    try:
        page_url = validate_page_url(page_url)
        soup = fetch_page(page_url)
        embeds = extract_iframes(soup, page_url)
        episodes = extract_episodes(soup, page_url)

        return jsonify({
            "success": True,
            "url": page_url,
            "total_embeds": len(embeds),
            "total_episodes": len(episodes),
            "embeds": embeds,
            "episodes": episodes,
        }), 200
    except ValueError as exc:
        return jsonify({
            "success": False,
            "error": str(exc),
        }), 400
    except Exception:
        logger.exception("Details endpoint failed")
        return jsonify({
            "success": False,
            "error": "Unable to retrieve page details.",
        }), 502


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "service": "WordPress Media Catalog API",
    }), 200


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.getenv("PORT", 5000)),
        debug=False,
    )
