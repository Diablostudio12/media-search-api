import logging
import os
from urllib.parse import urljoin, urlparse, urlunparse, urlencode

import cloudscraper
import requests
from bs4 import BeautifulSoup
from flask import Flask, request, jsonify
from flask_cors import CORS

# Keep the active mirror first. Render's render.yaml uses the same order.
DEFAULT_BASE_URL = "https://animesalt.at"
DEFAULT_BASE_URLS = (
    "https://animesalt.at,"
    "https://animesalt.me,"
    "https://animesalttv.to,"
    "https://animesalt.cx"
)
BASE_URL = os.getenv("BASE_URL", DEFAULT_BASE_URL).strip().rstrip("/")
_configured_urls = os.getenv("BASE_URLS", DEFAULT_BASE_URLS)
SITE_BASE_URLS = list(dict.fromkeys(
    [DEFAULT_BASE_URL, BASE_URL] + [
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
REQUEST_TIMEOUT = max(1, int(os.getenv("REQUEST_TIMEOUT", "20")))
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


class PageFetchError(Exception):
    def __init__(
        self, message, status_code=502, source_status_code=None, retryable=False
    ):
        super().__init__(message)
        self.status_code = status_code
        self.source_status_code = source_status_code
        self.retryable = retryable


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
                if response.status_code >= 400:
                    status = 404 if response.status_code == 404 else 502
                    raise PageFetchError(
                        f"Source website returned HTTP {response.status_code}.",
                        status,
                        source_status_code=response.status_code,
                        retryable=response.status_code in (403, 404),
                    )

                content_type = response.headers.get("Content-Type", "")
                if "text/html" not in content_type.lower():
                    raise PageFetchError(
                        "The requested resource is not an HTML page.", 415
                    )

                content = bytearray()
                for chunk in response.iter_content(chunk_size=8192):
                    if not chunk:
                        continue
                    content.extend(chunk)
                    if len(content) > MAX_RESPONSE_SIZE:
                        raise PageFetchError(
                            "Source page exceeds the 10 MB response limit.", 413
                        )

                return BeautifulSoup(bytes(content), "html.parser")
            finally:
                response.close()
    except PageFetchError:
        raise
    except requests.exceptions.Timeout as exc:
        logger.warning("Source page timed out: %s", url)
        raise PageFetchError(
            f"Source website did not respond within {REQUEST_TIMEOUT} seconds.",
            504,
            retryable=True,
        ) from exc
    except requests.exceptions.RequestException as exc:
        logger.warning("Source connection failed for %s: %s", url, exc)
        raise PageFetchError(
            "Could not connect to the source website.", 502
        ) from exc
    except Exception as exc:
        logger.exception("Unexpected page-fetch failure: %s", url)
        raise PageFetchError(
            "Unable to fetch or parse the source page.", 502
        ) from exc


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
        "article", ".post", ".post-item", ".movie-item",
        ".video-item", ".search-result", ".result-item", ".item",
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
        if not link or not link.get("href"):
            continue

        page_url = urljoin(site_base_url + "/", link["href"])
        if urlparse(page_url).hostname != base_host or page_url in seen_urls:
            continue

        title = (
            link.get("title")
            or link.get("aria-label")
            or link.get_text(" ", strip=True)
        )
        if not title:
            heading = element.select_one("h1, h2, h3, h4, .title")
            title = heading.get_text(" ", strip=True) if heading else ""
        if not title:
            continue

        poster = extract_poster(element, site_base_url) or extract_poster(
            link, site_base_url
        )
        results.append({
            "title": title.strip(),
            "url": page_url,
            "poster": poster,
        })
        seen_urls.add(page_url)

    return results


def extract_page_title(soup):
    for selector in ("h1", ".entry-title", ".post-title", ".title"):
        element = soup.select_one(selector)
        if element:
            title = element.get_text(" ", strip=True)
            if title:
                return title
    if soup.title:
        return soup.title.get_text(" ", strip=True)
    return ""


def extract_episodes(soup, page_url):
    episodes = []
    seen_urls = set()
    selectors = [
        ".episodes a[href]", ".episode-list a[href]",
        ".episodelist a[href]", ".episode-listing a[href]",
        ".episodes-list a[href]", ".playlist a[href]",
        ".seasons a[href]", ".eplister a[href]",
        ".episodios a[href]", ".watch-list a[href]",
        ".download-links a[href]",
    ]

    elements = []
    for selector in selectors:
        elements.extend(soup.select(selector))

    if not elements:
        for link in soup.select("a[href]"):
            label = link.get_text(" ", strip=True).lower()
            if any(word in label for word in (
                "episode", "episodio", "season", "watch"
            )):
                elements.append(link)

    base_host = urlparse(page_url).hostname
    for element in elements:
        href = element.get("href")
        if not href:
            continue
        episode_url = urljoin(page_url, href)
        episode_path = urlparse(episode_url).path.lower()
        if (
            urlparse(episode_url).hostname != base_host
            or "/episode/" not in episode_path
            or "/series/" in episode_path
            or episode_url in seen_urls
        ):
            continue

        title = (
            element.get_text(" ", strip=True)
            or element.get("title", "")
            or element.get("aria-label", "")
        )
        if not title:
            continue
        episodes.append({"title": title.strip(), "url": episode_url})
        seen_urls.add(episode_url)

    return episodes


def fetch_details_page(page_url):
    """Fetch a details page, retrying retryable failures on configured mirrors."""
    requested = urlparse(page_url)
    candidates = [page_url]

    for site_base_url in SITE_BASE_URLS:
        mirror = urlparse(site_base_url)
        if mirror.hostname == requested.hostname:
            continue
        candidates.append(urlunparse((
            mirror.scheme,
            mirror.netloc,
            requested.path or "/",
            requested.params,
            requested.query,
            requested.fragment,
        )))

    last_error = None
    for index, candidate_url in enumerate(candidates):
        try:
            return fetch_page(candidate_url), candidate_url
        except PageFetchError as exc:
            last_error = exc
            has_more_mirrors = index < len(candidates) - 1
            if not exc.retryable or not has_more_mirrors:
                raise
            logger.warning(
                "Details fetch failed for %s; retrying the same path on the next mirror.",
                candidate_url,
            )

    if last_error:
        raise last_error
    raise PageFetchError("No configured source mirrors are available.", 502)


def extract_iframes(soup, page_url):
    embeds = []
    seen_urls = set()

    for iframe in soup.select("iframe"):
        for attribute in ("src", "data-src"):
            raw_url = iframe.get(attribute)
            if not raw_url:
                continue
            embed_url = urljoin(page_url, raw_url.strip())
            parsed = urlparse(embed_url)
            if parsed.scheme not in ("http", "https"):
                continue
            if embed_url not in seen_urls:
                embeds.append(embed_url)
                seen_urls.add(embed_url)

    return embeds


@app.route("/api/search", methods=["GET"])
def search():
    query = request.args.get("q", "").strip()
    if not query:
        return jsonify({"success": False, "error": "Search query is required."}), 400
    if len(query) > 200:
        return jsonify({"success": False, "error": "Search query is too long."}), 400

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
        except PageFetchError:
            logger.warning("Search failed for source: %s", site_base_url, exc_info=True)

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
    try:
        page_url = validate_page_url(request.args.get("url", "").strip())
        soup, fetched_url = fetch_details_page(page_url)
        episodes = extract_episodes(soup, fetched_url)
        embeds = extract_iframes(soup, fetched_url)

        return jsonify({
            "success": True,
            "url": page_url,
            "title": extract_page_title(soup),
            "episodes": episodes,
            "embeds": embeds,
        }), 200
    except ValueError as exc:
        return jsonify({"success": False, "error": str(exc)}), 400
    except PageFetchError as exc:
        return jsonify({"success": False, "error": str(exc)}), exc.status_code
    except Exception:
        logger.exception("Details endpoint failed")
        return jsonify({
            "success": False,
            "error": "An unexpected error occurred while reading page details.",
        }), 500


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
