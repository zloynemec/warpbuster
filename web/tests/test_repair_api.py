"""Public repair API exercises the same queue, worker and report as the browser."""

import hashlib
import io
import time
from zipfile import ZipFile

import pytest
from starlette.testclient import TestClient
from tests.fit_factory import write_trajectory_activity
from tests.test_repair_cli import _repairable_fixture
from warpbuster.pipeline import DEMMode, OSMMode
from warpbuster_web.app import create_app
from warpbuster_web.config import WebConfig

ORIGIN = "http://127.0.0.1:8000"
BASE = "/api/repair/v1"


def offline_app(path, **limits):
    return create_app(
        WebConfig(
            data_dir=path,
            osm_mode=OSMMode.DISABLED,
            approximate_osm=False,
            dem_mode=DEMMode.DISABLED,
            complete_missing_altitude=False,
            **limits,
        ),
        start_worker=False,
    )


def api_headers(client):
    response = client.post(f"{BASE}/sessions")
    assert response.status_code == 201
    assert "set-cookie" not in response.headers
    assert response.headers["cache-control"] == "private, no-store"
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


@pytest.mark.parametrize("archive", [False, True], ids=["fit", "zip"])
@pytest.mark.parametrize("with_course", [False, True], ids=["fit-only", "with-gpx"])
def test_repair_api_matches_browser_report_and_protects_download(tmp_path, archive, with_course):
    app = offline_app(tmp_path / "data")
    fit, gpx = _repairable_fixture(tmp_path)
    original = fit.read_bytes()
    activity = ("private-name.fit", original)
    if archive:
        buffer = io.BytesIO()
        with ZipFile(buffer, "w") as zipped:
            zipped.writestr("nested/private-name.fit", original)
        activity = ("private-name.zip", buffer.getvalue())
    files = {"activity": activity}
    if with_course:
        files["course"] = ("private-route.gpx", gpx.read_bytes())

    with TestClient(app, base_url=ORIGIN) as client:
        owner_headers = api_headers(client)
        response = client.post(f"{BASE}/jobs", headers=owner_headers, files=files)
        assert response.status_code == 202, response.text
        links = response.json()
        uid = links["uid"]
        web_url, status_url = links["web_url"], links["status_url"]
        report_url, fit_url = links["report_url"], links["fit_url"]
        assert web_url == f"{ORIGIN}/res/{uid}"
        assert status_url == response.headers["location"] == f"{ORIGIN}{BASE}/jobs/{uid}"
        assert client.get(web_url).status_code == 200
        queued = client.get(status_url, headers=owner_headers)
        assert queued.json()["status"] == "queued"
        assert queued.json()["is_owner"] and not queued.json()["can_download"]
        assert queued.headers["retry-after"] == "5"
        assert client.get(report_url).status_code == 409
        assert client.get(fit_url, headers=owner_headers).status_code == 409

        store = app.state.store
        assert (store.uploads_dir / uid / "original.fit").read_bytes() == original
        assert bool(store.get(uid)["has_course"]) == with_course
        assert store.claim() == uid
        assert client.get(status_url).json()["status"] == "processing"
        app.state.worker.process(uid)
        ready = client.get(status_url, headers=owner_headers).json()
        assert ready["status"] == "ready", ready
        assert ready["error_code"] is None and ready["expires_at"] > time.time()
        assert ready["can_download"]
        assert not client.get(status_url).json()["can_download"]

        report = client.get(report_url)
        assert report.status_code == 200
        assert report.headers["content-type"] == "application/json"
        assert (
            report.headers["content-disposition"] == 'attachment; filename="warpbuster-report.json"'
        )
        assert report.headers["link"] == f'<{web_url}>; rel="alternate"; type="text/html"'
        assert report.headers["cache-control"] == "private, no-store"
        payload = report.json()
        assert payload.pop("web_url") == web_url
        assert payload.pop("expires_at") == ready["expires_at"]
        assert payload == client.get(f"/api/results/{uid}").json()
        assert payload["mode"] == ("fit_with_course" if with_course else "fit_only")
        assert payload["performance"] and payload["tracks"]["original"]
        assert "private-name" not in report.text and "private-route" not in report.text

        wrong_owner = api_headers(client)
        assert client.get(fit_url).status_code == 401
        assert client.head(fit_url, headers=wrong_owner).status_code == 403
        assert client.get(fit_url, headers={**wrong_owner, "Range": "bytes=0-9"}).status_code == 403
        output = client.get(fit_url, headers=owner_headers)
        assert payload["fit_diff"]["timestamps_unchanged"] and payload["gaps"]
        assert output.status_code == 200
        assert output.headers["content-type"] == "application/octet-stream"
        assert 'filename="warpbuster-corrected.fit"' in output.headers["content-disposition"]
        assert output.content == (app.state.config.data_dir / uid / "corrected.fit").read_bytes()
        assert client.head(fit_url, headers=owner_headers).headers["content-length"] == str(
            len(output.content)
        )
        partial = client.get(fit_url, headers={**owner_headers, "Range": "bytes=0-9"})
        assert partial.status_code == 206 and partial.content == output.content[:10]


def test_unchanged_fit_has_an_api_report_without_a_download(tmp_path):
    app = offline_app(tmp_path / "data")
    fit = tmp_path / "clean.fit"
    write_trajectory_activity(fit, [(index, 44.0, 33.0 + index * 0.00002) for index in range(33)])
    with TestClient(app, base_url=ORIGIN) as client:
        headers = api_headers(client)
        response = client.post(
            f"{BASE}/jobs", headers=headers, files={"activity": ("clean.fit", fit.read_bytes())}
        )
        assert response.status_code == 202
        links = response.json()
        assert app.state.store.claim() == links["uid"]
        app.state.worker.process(links["uid"])
        status = client.get(links["status_url"], headers=headers).json()
        assert status["status"] == "ready" and not status["can_download"]
        report = client.get(links["report_url"]).json()
        assert report["outcome"] == "unchanged" and report["fit_diff"] is None
        assert client.get(links["fit_url"], headers=headers).status_code == 409


def test_api_credentials_failures_and_expiry(tmp_path):
    app = offline_app(tmp_path / "data")
    with TestClient(app, base_url=ORIGIN) as client:
        assert (
            client.post(f"{BASE}/sessions", headers={"Origin": "https://other.test"}).status_code
            == 403
        )
        browser_headers = {"X-WarpBuster-Request": "1", "Origin": ORIGIN}
        assert client.get("/api/session", headers=browser_headers).status_code == 200
        cookie_name = app.state.config.cookie_name
        web_token = client.cookies[cookie_name]
        assert client.post(f"{BASE}/jobs").status_code == 401
        assert (
            client.post(
                f"{BASE}/jobs", headers={"Authorization": f"Bearer {web_token}"}
            ).status_code
            == 401
        )

        owner_headers = api_headers(client)
        token = owner_headers["Authorization"].split()[1]
        client.cookies.set(cookie_name, token)
        assert client.post("/api/jobs", headers=browser_headers).status_code == 401
        submitted = client.post(
            f"{BASE}/jobs", headers=owner_headers, files={"activity": ("broken.fit", b"bad FIT")}
        )
        assert submitted.status_code == 202
        links = submitted.json()
        uid = links["uid"]
        store = app.state.store
        assert store.get(uid)["owner"] == hashlib.sha256(token.encode()).hexdigest()
        assert store.claim() == uid
        app.state.worker.process(uid)
        failed = client.get(links["status_url"]).json()
        assert failed["status"] == "failed" and failed["error_code"] == "invalid_fit"
        assert failed["message"] and not failed["can_download"]
        assert client.get(links["report_url"]).status_code == 409

        with store.connect() as db:
            db.execute("UPDATE jobs SET expires=? WHERE uid=?", (time.time() - 1, uid))
        for link in ("status_url", "report_url", "fit_url", "web_url"):
            assert client.get(links[link], headers=owner_headers).status_code == 410


def test_api_upload_validation_and_capacity(tmp_path):
    app = offline_app(tmp_path / "data", body_limit_bytes=1024, max_pending_jobs=1)
    with TestClient(app, base_url=ORIGIN) as client:
        headers = api_headers(client)
        jobs = f"{BASE}/jobs"
        bad_zip = client.post(jobs, headers=headers, files={"activity": ("bad.zip", b"bad ZIP")})
        assert bad_zip.status_code == 400
        assert "ZIP" in bad_zip.json()["detail"]
        body = (
            b'--b\r\nContent-Disposition: form-data; name="activity"; filename="a.fit"\r\n\r\n',
            b"x" * 1024,
            b"\r\n--b--\r\n",
        )
        large = client.post(
            jobs,
            headers={**headers, "Content-Type": "multipart/form-data; boundary=b"},
            content=iter(body),
        )
        assert large.status_code == 413
        assert not list(app.state.store.uploads_dir.iterdir())
        files = {"activity": ("ok.fit", b"queued FIT")}
        assert client.post(jobs, headers=headers, files=files).status_code == 202
        full = client.post(jobs, headers=headers, files=files)
        assert full.status_code == 429 and full.headers["retry-after"] == "60"


def test_scalar_docs_and_public_openapi_document(tmp_path):
    with TestClient(offline_app(tmp_path / "data"), base_url=ORIGIN) as client:
        entry = client.get(f"{BASE}/docs", follow_redirects=False)
        assert entry.status_code == 302
        assert entry.headers["location"] == "/api/docs?section=repair"
        assert "cdn.jsdelivr.net" not in entry.headers["content-security-policy"]
        page = client.get("/api/docs")
        assert page.status_code == 200
        assert page.headers["content-type"].startswith("text/html")
        assert "<title>WarpBuster API</title>" in page.text
        assert f'href="{BASE}/openapi.json" data-openapi="repair"' in page.text
        assert 'href="/api/maps/v1/openapi.json" data-openapi="maps"' in page.text
        assert 'src="/assets/api-docs.js"' in page.text
        assert 'integrity="sha384-' in page.text and 'crossorigin="anonymous"' in page.text
        assert client.get("/assets/api-docs.js").status_code == 200
        assert (
            page.headers["content-security-policy"]
            == client.get(entry.headers["location"]).headers["content-security-policy"]
        )
        assert "cdn.jsdelivr.net" in page.headers["content-security-policy"]
        response = client.get(f"{BASE}/openapi.json")
    assert response.status_code == 200
    assert "cdn.jsdelivr.net" not in response.headers["content-security-policy"]
    spec = response.json()
    assert spec["servers"] == [{"url": BASE}]
    assert set(spec["paths"]) == {
        "/sessions",
        "/jobs",
        "/jobs/{uid}",
        "/jobs/{uid}/fit",
        "/jobs/{uid}/report",
    }
