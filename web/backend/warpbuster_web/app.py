"""Web and repair API with public reports and owner-only FIT streaming."""

import asyncio
import hashlib
import hmac
import json
import sqlite3
import time
import uuid
from contextlib import asynccontextmanager
from html import escape
from urllib.parse import urlsplit

from python_multipart.exceptions import MultipartParseError
from starlette.applications import Starlette
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.formparsers import MultiPartException, MultiPartParser
from starlette.middleware import Middleware
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.requests import Request
from starlette.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from .config import WebConfig
from .maps import MAPS_PREFIX, REGION_PREVIEW_CACHE_CONTROL, MapsAPI, maps_error_response
from .maps_store import MapsError
from .metadata import HOME_DESCRIPTION, HOME_TITLE, render_page, result_metadata
from .store import CapacityError, Store, valid_token
from .uploads import fit_zip_upload
from .worker import Worker

REPAIR_API_PREFIX = "/api/repair/v1"
API_DOCS_PATH = "/api/docs"
UPLOAD_PATHS = {"/api/jobs", f"{REPAIR_API_PREFIX}/jobs"}

# Yandex's documented collector hosts; no broad wildcard script permissions.
METRIKA_HOSTS = [
    "mc.yandex." + suffix
    for suffix in (
        "ru",
        "az",
        "by",
        "co.il",
        "com",
        "com.am",
        "com.ge",
        "com.tr",
        "ee",
        "fr",
        "kg",
        "kz",
        "lt",
        "lv",
        "md",
        "tj",
        "tm",
        "uz",
    )
] + ["mc.webvisor.com", "mc.webvisor.org"]
METRIKA_HTTPS = " ".join("https://" + host for host in METRIKA_HOSTS)
METRIKA_CONNECT = METRIKA_HTTPS + " " + " ".join("wss://" + host for host in METRIKA_HOSTS)
CONTENT_SECURITY_POLICY = (
    "default-src 'self'; script-src 'self' https://mc.yandex.ru https://yastatic.net; "
    "style-src 'self'; img-src 'self' data: https://tile.openstreetmap.org "
    + METRIKA_HTTPS
    + "; connect-src 'self' "
    + METRIKA_CONNECT
    + "; frame-src blob: "
    + METRIKA_HTTPS
    + "; child-src blob: "
    + METRIKA_HTTPS
    + "; object-src 'none'; base-uri 'none'; frame-ancestors 'none'"
)
SCALAR_CONTENT_SECURITY_POLICY = (
    "default-src 'none'; script-src 'self' "
    "https://cdn.jsdelivr.net/npm/@scalar/api-reference@1.87.0/dist/browser/standalone.js; "
    "style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
    "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
)


class CanonicalHostMiddleware:
    """Redirect only the configured www alias, preserving escaped path and query."""

    def __init__(self, app, config: WebConfig):
        self.app = app
        self.origin = config.public_origin
        self.alias = "www." + urlsplit(self.origin).hostname

    async def __call__(self, scope, receive, send):
        if scope["type"] == "http" and Request(scope).url.hostname == self.alias:
            path = scope.get("raw_path", scope["path"].encode()).decode("ascii")
            query = scope.get("query_string", b"").decode("ascii")
            response = RedirectResponse(
                self.origin + path + ("?" + query if query else ""), status_code=301
            )
            return await response(scope, receive, send)
        return await self.app(scope, receive, send)


ERROR_MESSAGES = {
    "invalid_fit": "Не удалось прочитать FIT. Экспортируйте оригинальную запись ещё раз.",
    "invalid_gpx": "Не удалось прочитать маршрут GPX. Проверьте файл маршрута.",
    "empty_activity": "В FIT нет записей активности.",
    "too_many_records": "В файлах слишком много точек для этой версии сервиса.",
    "repair_refused": "Не удалось безопасно записать исправленный FIT. Файл не опубликован.",
    "processing_failed": "Обработка не завершилась. Попробуйте загрузить файлы ещё раз.",
    "timeout": "Обработка заняла слишком много времени. Попробуйте другой файл.",
    "interrupted": "Сервис перезапустился во время обработки. Загрузите файлы ещё раз.",
}


@asynccontextmanager
async def multipart_form(request: Request):
    if (
        request.headers.get("content-type", "").split(";")[0].strip().lower()
        != "multipart/form-data"
    ):
        raise HTTPException(400, "Нужны FIT и необязательный GPX в формате multipart/form-data.")
    parser = MultiPartParser(
        request.headers, request.stream(), max_files=2, max_fields=0, max_part_size=1024
    )
    try:
        yield await parser.parse()
    except MultiPartException as error:
        raise HTTPException(400, error.message) from None
    except MultipartParseError:
        raise HTTPException(400, "Не удалось прочитать загрузку.") from None
    finally:
        # Starlette 0.52 closes these on MultiPartException only. Also close on malformed
        # multipart, disconnect and cancellation, before a timeout exits the upload scope.
        # Version is bounded in pyproject; regression tests exercise this cleanup contract.
        for stream in parser._files_to_close_on_error:
            stream.close()


class PrivacyMiddleware:
    def __init__(self, app, config: WebConfig):
        self.app = app
        self.config = config

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        is_upload = scope["path"] in UPLOAD_PATHS
        received = 0
        upload_deadline = time.monotonic() + self.config.upload_timeout_seconds

        async def bounded_receive():
            nonlocal received
            if is_upload:
                try:
                    message = await asyncio.wait_for(
                        receive(), max(0, upload_deadline - time.monotonic())
                    )
                except TimeoutError:
                    raise MultiPartException("upload_timeout") from None
            else:
                message = await receive()
            if is_upload and message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.config.body_limit_bytes:
                    # Starlette's multipart parser closes spooled files for this exception.
                    raise MultiPartException("upload_limit_exceeded")
            return message

        async def private_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", []))
                policy = (
                    SCALAR_CONTENT_SECURITY_POLICY
                    if scope["path"] == API_DOCS_PATH
                    else CONTENT_SECURITY_POLICY
                )
                headers.extend(
                    [
                        (b"referrer-policy", b"no-referrer"),
                        (b"x-content-type-options", b"nosniff"),
                        (b"content-security-policy", policy.encode("ascii")),
                    ]
                )
                if scope["path"].startswith(("/api/", "/res/")):
                    public_preview = (
                        scope["path"].startswith(f"{MAPS_PREFIX}/regions/")
                        and (b"cache-control", REGION_PREVIEW_CACHE_CONTROL.encode("ascii"))
                        in headers
                    )
                    if not public_preview:
                        headers.append((b"cache-control", b"private, no-store"))
                    headers.append((b"x-robots-tag", b"noindex, nofollow, noarchive"))
                elif scope["path"].startswith("/assets/"):
                    cache_control = b"no-cache"
                    if scope["path"].startswith("/assets/optimized/") and message["status"] in (
                        200,
                        206,
                        304,
                    ):
                        cache_control = b"public, max-age=31536000, immutable"
                    headers.append((b"cache-control", cache_control))
                message = {**message, "headers": headers}
            await send(message)

        await self.app(scope, bounded_receive, private_send)


def create_app(config: WebConfig | None = None, *, start_worker: bool = True):
    config = config or WebConfig.from_environment()
    store = Store(config)
    worker = Worker(store)
    maps = MapsAPI(config)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            worker.start()
        try:
            if start_worker:
                maps.start()
            yield
        finally:
            if start_worker:
                await asyncio.to_thread(maps.stop)
                await asyncio.to_thread(worker.stop)

    def check_origin(request: Request):
        if request.headers.get("origin", config.public_origin) != config.public_origin:
            raise HTTPException(403, "Недопустимый источник запроса.")

    def require_same_origin(request: Request):
        if request.headers.get("x-warpbuster-request") != "1":
            raise HTTPException(403, "Запрос должен быть отправлен со страницы WarpBuster.")
        check_origin(request)

    def job_for(request: Request):
        job = store.get(request.path_params["uid"])
        if not job:
            raise HTTPException(404, "Результат не найден. Проверьте ссылку.")
        if job["expires"] <= time.time() or job["status"] == "expired":
            raise HTTPException(410, "Срок хранения результата истёк. Загрузите файлы заново.")
        return job

    def owns(owner: str | None, job) -> bool:
        return bool(owner and hmac.compare_digest(owner, job["owner"]))

    def browser_owner(request: Request) -> str | None:
        return store.owner(request.cookies.get(config.cookie_name))

    def api_owner(request: Request) -> str | None:
        values = request.headers.getlist("authorization")
        if len(values) != 1:
            return None
        scheme, _, token = values[0].partition(" ")
        return store.owner(token, api=True) if scheme.lower() == "bearer" else None

    def require_api_owner(request: Request) -> str:
        owner = api_owner(request)
        if not owner:
            raise HTTPException(
                401, "Нужен действующий Bearer-токен API.", headers={"WWW-Authenticate": "Bearer"}
            )
        return owner

    async def session(request):
        require_same_origin(request)
        token = request.cookies.get(config.cookie_name)
        response = JSONResponse(
            {
                "file_limit_bytes": config.file_limit_bytes,
                "retention_days": config.retention_seconds / 86400,
            }
        )
        if not store.owner(token):
            token = store.new_session()
            response.set_cookie(
                config.cookie_name,
                token,
                max_age=config.session_seconds,
                secure=config.secure_cookie,
                httponly=True,
                samesite="lax",
                path="/",
            )
        return response

    async def health(request):
        database_ok = False
        try:
            with store.connect() as database:
                database_ok = database.execute("SELECT 1").fetchone()[0] == 1
        except OSError, sqlite3.Error:
            pass
        worker_ok = not start_worker or bool(worker.thread and worker.thread.is_alive())
        available = database_ok and worker_ok
        return JSONResponse(
            {"status": "ok" if available else "unavailable"},
            status_code=200 if available else 503,
            headers={"Cache-Control": "no-store"},
        )

    def check_upload_length(request: Request):
        length = request.headers.get("content-length")
        if length:
            try:
                if int(length) < 0 or int(length) > config.body_limit_bytes:
                    raise HTTPException(413, "Файлы превышают допустимый размер.")
            except ValueError:
                raise HTTPException(400, "Некорректная длина запроса.") from None

    async def submit(request):
        require_same_origin(request)
        owner = browser_owner(request)
        if not owner:
            raise HTTPException(401, "Сессия не найдена. Разрешите cookie и обновите страницу.")
        check_upload_length(request)
        submission_key = request.headers.get("x-warpbuster-upload-id", "")
        try:
            if str(uuid.UUID(submission_key)) != submission_key:
                raise ValueError
        except ValueError:
            raise HTTPException(400, "Обновите страницу перед отправкой файлов.") from None
        uid = await queue_upload(request, owner, submission_key)
        return JSONResponse({"uid": uid, "url": f"/res/{uid}"}, status_code=202)

    async def queue_upload(request: Request, owner: str, submission_key: str) -> str:
        uid, created = store.reserve(owner, submission_key)
        if not created:
            existing = store.get(uid)
            store.events.write("upload_reused", uid, status=existing["status"])
            if existing["expires"] <= time.time():
                raise HTTPException(
                    410, "Срок хранения этой загрузки истёк. Выберите файлы заново."
                )
            if existing["status"] == "uploading":
                raise HTTPException(409, "Эта загрузка ещё идёт. Подождите и повторите запрос.")
            return uid
        directory = config.data_dir / uid
        inputs = store.uploads_dir / uid
        committed = False
        failure_reason = "interrupted"
        try:
            store.events.write("upload_started", uid)
            directory.mkdir(mode=0o700)
            inputs.mkdir(mode=0o700)
            async with asyncio.timeout(config.upload_timeout_seconds):
                async with multipart_form(request) as form:
                    parts = form.multi_items()
                    keys = [key for key, _ in parts]
                    if (
                        len(keys) != len(set(keys))
                        or "activity" not in keys
                        or not set(keys) <= {"activity", "course"}
                    ):
                        raise HTTPException(
                            400, "Нужны FIT-запись и, при наличии, один GPX маршрута."
                        )
                    has_course = "course" in keys
                    for key, filename, extensions in (
                        ("activity", "original.fit", (".fit", ".zip")),
                        ("course", "course.gpx", (".gpx",)),
                    ):
                        if key == "course" and not has_course:
                            continue
                        upload = form[key]
                        if not isinstance(upload, UploadFile) or not (
                            upload.filename or ""
                        ).lower().endswith(extensions):
                            raise HTTPException(
                                400, "Проверьте форматы: запись .fit или .zip с FIT, маршрут .gpx."
                            )
                        if not upload.size:
                            raise HTTPException(400, "Один из файлов пустой.")
                        if upload.size > config.file_limit_bytes:
                            raise HTTPException(413, "Файл превышает допустимый размер.")
                        destination = inputs / filename
                        digest = hashlib.sha256()
                        size_bytes = 0
                        with (
                            fit_zip_upload(
                                upload,
                                config.file_limit_bytes,
                                max_entries=config.zip_max_entries,
                                max_directory_bytes=config.zip_max_directory_bytes,
                            ) as source,
                            destination.open("xb") as stream,
                        ):
                            destination.chmod(0o600)
                            while chunk := await source.read(64 * 1024):
                                size_bytes += len(chunk)
                                if size_bytes > config.file_limit_bytes:
                                    raise HTTPException(413, "Файл превышает допустимый размер.")
                                stream.write(chunk)
                                digest.update(chunk)
                        store.events.write(
                            "file_uploaded",
                            uid,
                            role=key,
                            file=filename,
                            size_bytes=size_bytes,
                            sha256=digest.hexdigest(),
                        )
            store.events.write("upload_completed", uid)
            store.state(uid, "queued", has_course=has_course)
            committed = True
            return uid
        except TimeoutError:
            failure_reason = "timeout"
            raise HTTPException(
                408, "Загрузка заняла слишком много времени. Повторите попытку."
            ) from None
        except HTTPException as error:
            failure_reason = (
                "timeout" if error.detail == "upload_timeout" else f"http_{error.status_code}"
            )
            if error.detail == "upload_timeout":
                raise HTTPException(
                    408, "Загрузка заняла слишком много времени. Повторите попытку."
                ) from None
            if error.detail == "upload_limit_exceeded":
                raise HTTPException(413, "Файлы превышают допустимый размер.") from None
            if error.status_code == 400 and not str(error.detail).startswith(
                ("Нужны", "Проверьте", "Один")
            ):
                raise HTTPException(
                    400, "Не удалось прочитать загрузку. Выберите FIT и необязательный GPX ещё раз."
                ) from None
            raise
        finally:
            if not committed:
                store.discard(uid)
                store.events.write("upload_failed", uid, reason=failure_reason)

    def status_data(job, owner: str | None):
        is_owner = owns(owner, job)
        return {
            "status": job["status"],
            "is_owner": is_owner,
            "can_download": job["status"] == "ready" and bool(job["has_fit"]) and is_owner,
            "expires_at": job["expires"],
            "message": ERROR_MESSAGES.get(job["error"], "") if job["status"] == "failed" else "",
        }

    async def status(request):
        return JSONResponse(status_data(job_for(request), browser_owner(request)))

    async def result(request):
        return FileResponse(ready_report_path(job_for(request)), media_type="application/json")

    def ready_report_path(job):
        if job["status"] != "ready":
            raise HTTPException(409, "Результат ещё не готов.")
        return config.data_dir / job["uid"] / "result.json"

    async def download(request):
        job = job_for(request)
        if not owns(browser_owner(request), job):
            raise HTTPException(
                403, "Скачать FIT может только загрузивший файлы — в исходном браузере."
            )
        return corrected_fit(job)

    def corrected_fit(job):
        if job["status"] != "ready" or not job["has_fit"]:
            raise HTTPException(409, "Исправленный FIT недоступен для этого результата.")
        return FileResponse(
            config.data_dir / job["uid"] / "corrected.fit",
            media_type="application/octet-stream",
            filename="warpbuster-corrected.fit",
        )

    def api_links(uid: str):
        status_url = f"{config.public_origin}{REPAIR_API_PREFIX}/jobs/{uid}"
        return {
            "uid": uid,
            "web_url": f"{config.public_origin}/res/{uid}",
            "status_url": status_url,
            "report_url": f"{status_url}/report",
            "fit_url": f"{status_url}/fit",
        }

    async def api_session(request):
        check_origin(request)
        return JSONResponse(
            {
                "access_token": store.new_session(api=True),
                "token_type": "Bearer",
                "expires_in": config.session_seconds,
                "file_limit_bytes": config.file_limit_bytes,
                "retention_seconds": config.retention_seconds,
            },
            status_code=201,
        )

    async def api_submit(request):
        owner = require_api_owner(request)
        check_upload_length(request)
        uid = await queue_upload(request, owner, str(uuid.uuid4()))
        links = api_links(uid)
        return JSONResponse(links, status_code=202, headers={"Location": links["status_url"]})

    async def api_status(request):
        job = job_for(request)
        return JSONResponse(
            {
                **api_links(job["uid"]),
                **status_data(job, api_owner(request)),
                "error_code": job["error"] if job["error"] in ERROR_MESSAGES else None,
            },
            headers={"Retry-After": "5"} if job["status"] in {"queued", "processing"} else None,
        )

    def api_report(request):
        job = job_for(request)
        payload = json.loads(ready_report_path(job).read_bytes())
        web_url = api_links(job["uid"])["web_url"]
        payload["web_url"] = web_url
        payload["expires_at"] = job["expires"]
        return JSONResponse(
            payload,
            headers={
                "Content-Disposition": 'attachment; filename="warpbuster-report.json"',
                "Link": f'<{web_url}>; rel="alternate"; type="text/html"',
            },
        )

    async def api_fit(request):
        job = job_for(request)
        if not owns(require_api_owner(request), job):
            raise HTTPException(403, "Скачать FIT может только API-сессия загрузившего.")
        return corrected_fit(job)

    async def api_docs(request):
        return FileResponse(config.static_dir / "api-docs" / "index.html")

    async def repair_docs(request):
        return RedirectResponse(f"{API_DOCS_PATH}?section=repair", status_code=302)

    async def repair_openapi(request):
        return FileResponse(
            config.static_dir / "api-docs" / "repair.openapi.json", media_type="application/json"
        )

    async def favicon(request):
        return FileResponse(config.static_dir / "favicon.png", media_type="image/png")

    async def robots(request):
        rules = (config.static_dir / "robots.txt").read_text(encoding="utf-8").rstrip()
        return PlainTextResponse(f"{rules}\n\nSitemap: {config.public_origin}/sitemap.xml\n")

    async def sitemap(request):
        # Only canonical, indexable pages; never publish result identifiers here.
        urls = "".join(
            f"  <url><loc>{escape(config.public_origin + route)}</loc></url>\n"
            for route in ("/", "/fix", "/faq")
        )
        return Response(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n' + urls + "</urlset>\n",
            media_type="application/xml",
        )

    def page_response(page: str, *, status_code: int = 200, headers=None):
        counter_id = config.yandex_metrika_id
        analytics = ""
        if counter_id:
            analytics = (
                f'<script src="/assets/metrika.js" data-counter-id="{counter_id}" defer></script>'
                '<noscript><div><img class="metrika-pixel" role="presentation" '
                f'src="https://mc.yandex.ru/watch/{counter_id}" alt=""></div></noscript>'
            )
        return HTMLResponse(
            page.replace("<!-- analytics -->", analytics), status_code=status_code, headers=headers
        )

    async def home(request):
        return page_response(
            render_page(
                config.static_dir / "index.html",
                origin=config.public_origin,
                route="/",
                title=HOME_TITLE,
                description=HOME_DESCRIPTION,
            )
        )

    async def fix(request):
        return page_response(
            render_page(
                config.static_dir / "fix" / "index.html",
                origin=config.public_origin,
                route="/fix",
                title="Исправить GPS-трек из FIT онлайн | WarpBuster",
                description=(
                    "Загрузи FIT-запись пробежки или ZIP с одним FIT. "
                    "Добавь GPX маршрута, если он есть, и проверь трек на GPS-сбои."
                ),
            )
        )

    async def faq(request):
        return page_response(
            render_page(
                config.static_dir / "faq" / "index.html",
                origin=config.public_origin,
                route="/faq",
                title="FAQ: экспорт FIT и восстановление GPS-трека | WarpBuster",
                description=(
                    "Как WarpBuster восстанавливает GPS-трек, сохраняет исходные данные "
                    "и защищает файлы. Этапы обработки и доступ по публичной ссылке."
                ),
            )
        )

    async def result_page(request):
        uid = request.path_params["uid"]
        if not valid_token(uid):
            raise HTTPException(404, "Результат не найден.")
        job = store.get(uid)
        code = 200
        if not job:
            code = 404
            title, description = (
                "Результат не найден — WarpBuster",
                "Проверьте ссылку на результат.",
            )
        elif job["expires"] <= time.time() or job["status"] == "expired":
            code = 410
            title = "Срок хранения результата истёк — WarpBuster"
            description = "Этот результат больше недоступен."
        elif job["status"] == "ready":
            title, description = await asyncio.to_thread(
                result_metadata, config.data_dir / uid / "result.json"
            )
        elif job["status"] == "failed":
            title = "Обработка не завершилась — WarpBuster"
            description = "Не удалось подготовить результат обработки трека."
        else:
            title = "Трек обрабатывается — WarpBuster"
            description = (
                "После обработки здесь появятся карта, показатели забега и сравнение треков."
            )
        return page_response(
            render_page(
                config.static_dir / "res" / "index.html",
                origin=config.public_origin,
                route=f"/res/{uid}",
                title=title,
                description=description,
            ),
            status_code=code,
        )

    async def http_error(request, error):
        if request.url.path == MAPS_PREFIX or request.url.path.startswith(MAPS_PREFIX + "/"):
            return maps_error_response(error)
        if error.status_code == 404 and not request.url.path.startswith("/api/"):
            return page_response(
                (config.static_dir / "404" / "index.html").read_text(encoding="utf-8"),
                status_code=404,
                headers={"X-Robots-Tag": "noindex, nofollow"},
            )
        return JSONResponse(
            {"detail": error.detail}, status_code=error.status_code, headers=error.headers
        )

    async def capacity_error(request, error):
        return JSONResponse(
            {"detail": "Сервис занят или достигнут лимит результатов. Попробуйте позже."},
            status_code=429,
            headers={"Retry-After": "60"},
        )

    async def internal_error(request, error):
        # No exception text or debug traceback is ever returned to a public visitor.
        if request.url.path.startswith(MAPS_PREFIX + "/"):
            response = maps_error_response(MapsError(503, "SERVICE_UNAVAILABLE"))
            response.headers["Cache-Control"] = "private, no-store"
            return response
        return JSONResponse(
            {"detail": "Сервис временно недоступен. Попробуйте позже."},
            status_code=503,
            headers={"Cache-Control": "private, no-store"},
        )

    app = Starlette(
        lifespan=lifespan,
        routes=[
            Route("/", home),
            Route("/robots.txt", robots),
            Route("/sitemap.xml", sitemap),
            Route("/favicon.png", favicon),
            Route("/health", health),
            Route("/fix", fix),
            Route("/faq", faq),
            Route("/res/{uid}", result_page),
            Route("/api/session", session),
            Route("/api/jobs", submit, methods=["POST"]),
            Route("/api/results/{uid}/status", status),
            Route("/api/results/{uid}", result),
            Route("/api/results/{uid}/download", download),
            Route(API_DOCS_PATH, api_docs),
            Route(f"{REPAIR_API_PREFIX}/docs", repair_docs),
            Route(f"{REPAIR_API_PREFIX}/openapi.json", repair_openapi),
            Route(f"{REPAIR_API_PREFIX}/sessions", api_session, methods=["POST"]),
            Route(f"{REPAIR_API_PREFIX}/jobs", api_submit, methods=["POST"]),
            Route(f"{REPAIR_API_PREFIX}/jobs/{{uid}}", api_status),
            Route(f"{REPAIR_API_PREFIX}/jobs/{{uid}}/report", api_report),
            Route(f"{REPAIR_API_PREFIX}/jobs/{{uid}}/fit", api_fit),
            Mount(MAPS_PREFIX, routes=maps.routes()),
            Mount("/assets", StaticFiles(directory=config.static_dir / "assets")),
        ],
        middleware=[
            Middleware(PrivacyMiddleware, config=config),
            Middleware(CanonicalHostMiddleware, config=config),
            Middleware(
                TrustedHostMiddleware, allowed_hosts=[urlsplit(config.public_origin).hostname]
            ),
        ],
        exception_handlers={
            HTTPException: http_error,
            CapacityError: capacity_error,
            Exception: internal_error,
        },
    )
    app.state.store = store
    app.state.worker = worker
    app.state.maps = maps
    app.state.config = config
    return app
