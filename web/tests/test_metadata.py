"""Social crawlers get public previews without JavaScript or an owner cookie."""

import json
import secrets
import time
import uuid
import xml.etree.ElementTree as ET
from html.parser import HTMLParser

import pytest
from starlette.testclient import TestClient
from warpbuster_web.app import create_app
from warpbuster_web.config import WebConfig
from warpbuster_web.metadata import render_page, result_metadata

ORIGIN = "https://trail.example"


class Head(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.nodes = []
        self.feed(html.split("</head>")[0])

    def handle_starttag(self, tag, attrs):
        self.nodes.append((tag, dict(attrs)))

    def meta(self, key):
        values = [
            attrs["content"]
            for tag, attrs in self.nodes
            if tag == "meta" and key in (attrs.get("name"), attrs.get("property"))
        ]
        assert len(values) == 1, (key, values)
        return values[0]


@pytest.fixture
def app(tmp_path):
    return create_app(
        WebConfig(data_dir=tmp_path / "private", public_origin=ORIGIN), start_worker=False
    )


def ready_job(app):
    store = app.state.store
    token = store.new_session()
    uid, _ = store.reserve(store.owner(token), str(uuid.uuid4()))
    directory = app.state.config.data_dir / uid
    directory.mkdir()
    (directory / "result.json").write_text(
        json.dumps(
            {
                "outcome": "repaired",
                "partial": True,
                "performance": {
                    "distance_m": 12340,
                    "timer_duration_seconds": 3723,
                    "average_pace_seconds_per_km": 301,
                    "total_ascent_m": 420,
                    "distance_quality": "uncertain",
                },
                "source_path": "SECRET.fit",
                "athlete": '<script>alert("SECRET")</script>',
                "tracks": {"original": [[[55.123456, 37.654321]]]},
            }
        )
    )
    store.state(uid, "ready", has_fit=True)
    return uid, token


def test_home_has_unique_complete_metadata_and_public_image(app):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/?utm_source=ignored", headers={"X-Forwarded-Host": "evil.example"})
        head = Head(response.text)
        assert response.status_code == 200
        assert "text/html" in response.headers["content-type"]
        assert "Strava" in head.meta("description")
        assert head.meta("og:description") == head.meta("description")
        assert head.meta("twitter:title") == head.meta("og:title")
        assert head.meta("twitter:card") == "summary_large_image"
        assert head.meta("og:type") == "website"
        assert head.meta("og:locale") == "ru_RU"
        assert head.meta("og:url") == ORIGIN + "/"
        assert sum(tag == "title" for tag, _ in head.nodes) == 1
        assert ("link", {"rel": "canonical", "href": ORIGIN + "/"}) in head.nodes
        assert "evil.example" not in response.text
        image = client.get(head.meta("og:image"))
        assert image.status_code == 200
        assert image.headers["content-type"] == "image/jpeg"
        assert image.content[:3] == b"\xff\xd8\xff"
        assert len(image.content) < 400_000
        # Baseline JPEG SOF0 holds precision, height and width.
        frame = image.content.index(b"\xff\xc0")
        height = int.from_bytes(image.content[frame + 5 : frame + 7])
        width = int.from_bytes(image.content[frame + 7 : frame + 9])
        assert (width, height) == (
            int(head.meta("og:image:width")),
            int(head.meta("og:image:height")),
        )
        assert head.meta("twitter:image") == head.meta("og:image")
        assert head.meta("og:image:alt")
        assert "set-cookie" not in response.headers


def test_faq_is_public_without_javascript_and_has_canonical_metadata(app):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/faq/")
        assert response.status_code == 200
        assert response.url.path == "/faq"
        head = Head(response.text)
        assert head.meta("og:url") == ORIGIN + "/faq"
        assert head.meta("og:title").startswith("FAQ")
        assert head.meta("description") == head.meta("og:description")
        assert "set-cookie" not in response.headers
        assert not any(tag == "script" for tag, _ in head.nodes)
        page = Head(response.text.replace("</head>", ""))
        ids = {attrs.get("id") for _, attrs in page.nodes}
        assert {"algorithm", "privacy", "sharing", "stages", "api"} <= ids
        links = {attrs.get("href") for tag, attrs in page.nodes if tag == "a"}
        assert {"#api", "/api/docs"} <= links
        assert client.get("/api/docs").status_code == 200
        assert sum(tag == "h3" for tag, _ in page.nodes) == 8


def test_ready_preview_is_server_rendered_and_identical_for_owner_and_crawler(app):
    uid, token = ready_job(app)
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get(f"/res/{uid}", headers={"User-Agent": "TelegramBot"})
        head = Head(response.text)
        assert response.status_code == 200
        assert "12,34 км" in head.meta("og:title")
        assert "Трек обработан" in head.meta("og:title")
        description = head.meta("og:description")
        for value in ("1:02:03", "5:01 мин/км", "420 м", "неточными", "невосстановленной"):
            assert value in description
        assert head.meta("description") == head.meta("twitter:description") == description
        assert head.meta("og:url") == ORIGIN + f"/res/{uid}"
        for private in (token, "SECRET", "55.123456", "37.654321", str(app.state.config.data_dir)):
            assert private not in response.text
        assert "no-store" in response.headers["cache-control"]
        assert "noindex" in response.headers["x-robots-tag"]
        assert "set-cookie" not in response.headers
        assert client.head(f"/res/{uid}").status_code == 200
        assert client.get(f"/api/results/{uid}/download").status_code == 403
        client.cookies.set(app.state.config.cookie_name, token)
        assert client.get(f"/res/{uid}").text == response.text


@pytest.mark.parametrize(
    ("status", "expired", "code", "title"),
    [
        ("uploading", False, 200, "обрабатывается"),
        ("queued", False, 200, "обрабатывается"),
        ("processing", False, 200, "обрабатывается"),
        ("failed", False, 200, "не завершилась"),
        ("expired", False, 410, "истёк"),
        ("ready", True, 410, "истёк"),
    ],
)
def test_non_ready_previews_never_include_stored_metrics(app, status, expired, code, title):
    uid, _ = ready_job(app)
    store = app.state.store
    store.state(uid, status)
    if expired:
        with store.connect() as db:
            db.execute("UPDATE jobs SET expires=? WHERE uid=?", (time.time() - 1, uid))
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get(f"/res/{uid}")
        assert response.status_code == code
        head = Head(response.text)
        assert title in head.meta("og:title")
        assert "12,34" not in response.text
        assert "SECRET" not in response.text


def test_missing_result_has_generic_metadata_and_404(app):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get(f"/res/{secrets.token_urlsafe(32)}")
        assert response.status_code == 404
        assert "не найден" in Head(response.text).meta("og:title")


@pytest.mark.parametrize("outcome", ["unchanged", "unresolved"])
def test_no_repair_and_missing_metrics_are_not_advertised_as_repaired(tmp_path, outcome):
    path = tmp_path / "result.json"
    path.write_text(json.dumps({"outcome": outcome, "performance": {"distance_m": None}}))
    title, description = result_metadata(path)
    assert "Трек обработан" not in title
    assert "0,00 км" not in title
    assert "Темп" not in description
    path.write_text("{incomplete")
    assert result_metadata(path)[0] == "Результат обработки трека — WarpBuster"


def test_metadata_escapes_html_and_does_not_add_tags(app):
    hostile = '"><script>alert("test")</script>&'
    html = render_page(
        app.state.config.static_dir / "index.html",
        origin=ORIGIN,
        route="/",
        title=hostile,
        description=hostile,
    )
    head = Head(html)
    assert head.meta("og:title") == hostile
    assert head.meta("description") == hostile
    assert not any(tag == "script" for tag, _ in head.nodes)


def test_robots_allows_pages_and_previews_but_blocks_api(app):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/robots.txt")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "Allow: /" in response.text
        assert f"Sitemap: {ORIGIN}/sitemap.xml" in response.text
        assert "Disallow: /api/" in response.text
        assert "Disallow: /res" not in response.text
        assert "x-robots-tag" not in client.get("/").headers
        assert "noindex" in client.get("/api/results/missing/download").headers["x-robots-tag"]
        assert client.head("/robots.txt").status_code == 200


@pytest.mark.parametrize("route", ["/", "/fix", "/faq", "/missing-page", "/res/invalid"])
def test_pages_disable_counter_by_default_and_keep_telegram_link(app, route):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get(route)
        html = response.text
        assert "/assets/metrika.js" not in html
        assert "https://mc.yandex.ru/watch/" not in html
        assert 'href="https://t.me/taraskozlov"' in html
        assert 'aria-label="Тарас Козлов в Telegram"' in html
        csp = response.headers["content-security-policy"]
        assert "script-src 'self' https://mc.yandex.ru https://yastatic.net;" in csp
        assert "https://mc.webvisor.org" in csp
        assert "frame-src blob:" in csp
        assert "'unsafe-inline'" not in csp


def test_unknown_page_has_real_404_and_api_keeps_json(app):
    with TestClient(app, base_url=ORIGIN) as client:
        for route in ("/missing", "/res/invalid", "/assets/missing.css"):
            response = client.get(route)
            assert response.status_code == 404
            assert "Здесь тропа заканчивается" in response.text
            assert "noindex" in response.headers["x-robots-tag"]
            assert client.head(route).status_code == 404
        response = client.get("/api/missing")
        assert response.status_code == 404
        assert response.json() == {"detail": "Not Found"}


@pytest.mark.parametrize("method", ["get", "head", "post"])
def test_www_redirect_returns_301_and_preserves_path_query(app, method):
    with TestClient(app, base_url="https://www.trail.example") as client:
        response = getattr(client, method)("/res/a%20b?source=tg&x=1", follow_redirects=False)
        assert response.status_code == 301
        assert response.headers["location"] == ORIGIN + "/res/a%20b?source=tg&x=1"
        assert "set-cookie" not in response.headers
        assert client.get(ORIGIN + "/").status_code == 200
        assert client.get("https://evil.example/").status_code == 400


@pytest.mark.parametrize("counter_id", ["12345678", "87654321"])
def test_configured_counter_on_every_page_and_result_state(tmp_path, counter_id):
    app = create_app(
        WebConfig(
            data_dir=tmp_path / "private", public_origin=ORIGIN, yandex_metrika_id=counter_id
        ),
        start_worker=False,
    )
    with TestClient(app, base_url=ORIGIN) as client:
        uid, _ = ready_job(app)
        for route in ("/", "/fix", "/faq", "/missing", "/res/invalid", f"/res/{uid}"):
            response = client.get(route)
            assert response.status_code == (404 if route in ("/missing", "/res/invalid") else 200)
            assert response.text.count('src="/assets/metrika.js"') == 1
            assert f'data-counter-id="{counter_id}"' in response.text
            assert f"https://mc.yandex.ru/watch/{counter_id}" in response.text
        assert "metrika.js" not in client.get("/api/results/missing/status").text


def test_ready_result_has_no_counter_by_default(app):
    with TestClient(app, base_url=ORIGIN) as client:
        uid, _ = ready_job(app)
        response = client.get(f"/res/{uid}")
        assert response.status_code == 200
        html = response.text
        assert "/assets/metrika.js" not in html
        assert "https://mc.yandex.ru/watch/" not in html


def test_favicon_is_public_png_120px(app):
    with TestClient(app, base_url=ORIGIN) as client:
        response = client.get("/favicon.png")
        assert response.status_code == 200
        assert response.headers["content-type"] == "image/png"
        assert "x-robots-tag" not in response.headers
        assert response.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(response.content[16:20], "big") == 120
        assert int.from_bytes(response.content[20:24], "big") == 120
        assert client.head("/favicon.png").status_code == 200
        for route in ("/", "/fix", "/faq", "/res/invalid", "/missing"):
            assert 'href="/favicon.png" type="image/png" sizes="120x120"' in client.get(route).text


@pytest.mark.parametrize("origin", [ORIGIN, "https://another.example"])
def test_sitemap_contains_only_public_canonical_pages(tmp_path, origin):
    app = create_app(
        WebConfig(data_dir=tmp_path / "private", public_origin=origin), start_worker=False
    )
    with TestClient(app, base_url=origin) as client:
        ready_job(app)
        response = client.get("/sitemap.xml", headers={"X-Forwarded-Host": "untrusted.example"})
        assert response.status_code == 200
        assert response.headers["content-type"] == "application/xml"
        assert "x-robots-tag" not in response.headers
        root = ET.fromstring(response.content)
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        assert root.tag == ns + "urlset"
        urls = [node.text for node in root.findall(f"{ns}url/{ns}loc")]
        assert urls == [origin + route for route in ("/", "/fix", "/faq")]
        for url in urls:
            page = client.get(url)
            assert page.status_code == 200
            assert "noindex" not in page.headers.get("x-robots-tag", "")
            assert 'name="robots" content="noindex' not in page.text
        assert client.head("/sitemap.xml").status_code == 200
        robots = client.get("/robots.txt")
        assert robots.text.count("Sitemap:") == 1
        assert f"Sitemap: {origin}/sitemap.xml" in robots.text
