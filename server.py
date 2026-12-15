"""Main aiohttp web server for Viral Video Stüdyosu."""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import shutil
import time
from pathlib import Path
from typing import Any

from aiohttp import web

import auth
import config
import gemini_client
from db import Database, utc_now_iso
from events import EventBus
from pipeline import JobWorker, probe_media


def _make_job_id() -> str:
    return f"vj_{int(time.time())}_{secrets.token_hex(4)}"


def _safe_filename(name: str) -> str:
    base = Path(name or "video.mp4").name
    cleaned = "".join(c if (c.isalnum() or c in "._- ") else "_" for c in base).strip()
    return cleaned or "video.mp4"


def _job_stats(jobs: list[dict[str, Any]]) -> dict[str, int]:
    total = len(jobs)
    completed = sum(1 for j in jobs if j["status"] == "completed")
    active = sum(1 for j in jobs if j["status"] in ("queued", "processing"))
    failed = sum(1 for j in jobs if j["status"] == "failed")
    return {"total": total, "completed": completed, "active": active, "failed": failed}


def _list_frame_urls(job_id: str) -> list[str]:
    frames_dir = config.WORK_DIR / job_id / "frames"
    if not frames_dir.is_dir():
        return []
    files = sorted(p.name for p in frames_dir.glob("frame_*.jpg"))
    return [f"/api/jobs/{job_id}/media/frame/{fname}" for fname in files]


def _enrich_job(job: dict[str, Any]) -> dict[str, Any]:
    jid = job["id"]
    return {
        **job,
        "frames": _list_frame_urls(jid),
        "source_url": f"/api/jobs/{jid}/media/source" if job.get("has_source") else "",
        "output_url": f"/api/jobs/{jid}/media/output" if job.get("has_output") else "",
        "source_thumb_url": f"/api/jobs/{jid}/media/source_thumb"
        if job.get("source_thumb") and os.path.isfile(job["source_thumb"])
        else "",
        "output_thumb_url": f"/api/jobs/{jid}/media/output_thumb"
        if job.get("output_thumb") and os.path.isfile(job["output_thumb"])
        else "",
        "download_url": f"/api/jobs/{jid}/download" if job.get("has_output") else "",
    }


# ── Page & Auth Handlers ─────────────────────────────────────────────────────


NO_CACHE_HEADERS = {"Cache-Control": "no-store, no-cache, must-revalidate"}


async def handle_index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(config.STATIC_DIR / "index.html", headers=NO_CACHE_HEADERS)


async def handle_login_page(request: web.Request) -> web.StreamResponse:
    db: Database = request.app["db"]
    token = request.cookies.get(config.COOKIE_NAME, "")
    if token and db.validate_session(token):
        raise web.HTTPFound("/")
    return web.FileResponse(config.STATIC_DIR / "login.html", headers=NO_CACHE_HEADERS)


async def handle_health(request: web.Request) -> web.Response:
    uptime = round(time.monotonic() - request.app["started_at"], 1)
    return web.json_response(
        {
            "status": "ok",
            "uptime_sec": uptime,
            "port": request.app["port"],
            "lan_ip": config.get_lan_ip(),
        }
    )


async def handle_login(request: web.Request) -> web.Response:
    limiter: auth.LoginRateLimiter = request.app["rate_limiter"]
    ip = auth.get_client_ip(request)
    blocked, retry_after = limiter.is_blocked(ip)
    if blocked:
        return web.json_response(
            {
                "error": f"Çok fazla hatalı deneme. Lütfen {retry_after} saniye sonra tekrar deneyin.",
            },
            status=429,
        )

    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "Geçersiz istek gövdesi."}, status=400)

    password = str(body.get("password") or "")
    db: Database = request.app["db"]
    stored_hash = db.get_setting("password_hash", "") or ""
    if not auth.verify_password(password, stored_hash):
        limiter.record_failure(ip)
        return web.json_response({"error": "Şifre hatalı."}, status=401)

    limiter.reset(ip)
    ua = request.headers.get("User-Agent", "")
    token = db.create_session(ip=ip, user_agent=ua)
    resp = web.json_response({"ok": True})
    resp.set_cookie(
        config.COOKIE_NAME,
        token,
        max_age=config.SESSION_TTL_SECONDS,
        httponly=True,
        samesite="Lax",
        path="/",
    )
    return resp


async def handle_logout(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    token = request.cookies.get(config.COOKIE_NAME, "")
    db.delete_session(token)
    resp = web.json_response({"ok": True})
    resp.del_cookie(config.COOKIE_NAME, path="/")
    return resp


async def handle_me(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    return web.json_response(
        {
            "authenticated": True,
            "settings": db.get_public_settings(),
            "lan_ip": config.get_lan_ip(),
            "port": request.app["port"],
            "uptime_sec": round(time.monotonic() - request.app["started_at"], 1),
        }
    )


# ── SSE Real-Time Events ─────────────────────────────────────────────────────


async def handle_events(request: web.Request) -> web.StreamResponse:
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]

    resp = web.StreamResponse(
        status=200,
        reason="OK",
        headers={
            "Content-Type": "text/event-stream",
            "Cache-Control": "no-cache, no-transform",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )
    await resp.prepare(request)

    q = bus.subscribe()
    try:
        jobs = [_enrich_job(j) for j in db.list_jobs()]
        snapshot = {
            "jobs": jobs,
            "stats": _job_stats(jobs),
            "settings": db.get_public_settings(),
        }
        await resp.write(
            f"event: snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n".encode("utf-8")
        )
        while True:
            try:
                msg = await asyncio.wait_for(q.get(), timeout=15.0)
                await resp.write(msg.encode("utf-8"))
            except asyncio.TimeoutError:
                await resp.write(b": keepalive\n\n")
    except (asyncio.CancelledError, ConnectionResetError, BrokenPipeError):
        pass
    finally:
        bus.unsubscribe(q)
    return resp


# ── Jobs CRUD & Pipeline Control ─────────────────────────────────────────────


async def handle_list_jobs(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    jobs = [_enrich_job(j) for j in db.list_jobs()]
    return web.json_response({"jobs": jobs, "stats": _job_stats(jobs)})


async def handle_create_job(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    worker: JobWorker = request.app["worker"]

    if not request.content_type.startswith("multipart/"):
        return web.json_response({"error": "Multipart video yüklemesi bekleniyor."}, status=400)

    job_id = _make_job_id()
    reader = await request.multipart()

    fields: dict[str, str] = {}
    saved_path: Path | None = None
    orig_filename = "video.mp4"
    total_bytes = 0

    try:
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "video":
                orig_filename = _safe_filename(part.filename or "referans.mp4")
                ext = Path(orig_filename).suffix.lower() or ".mp4"
                if ext not in config.ALLOWED_VIDEO_EXTS:
                    return web.json_response(
                        {
                            "error": f"Desteklenmeyen dosya uzantısı ({ext}). İzin verilenler: {', '.join(sorted(config.ALLOWED_VIDEO_EXTS))}",
                        },
                        status=400,
                    )
                dest = config.UPLOADS_DIR / f"{job_id}{ext}"
                with dest.open("wb") as fh:
                    while True:
                        chunk = await part.read_chunk(size=1024 * 1024)
                        if not chunk:
                            break
                        total_bytes += len(chunk)
                        if total_bytes > config.MAX_UPLOAD_BYTES:
                            fh.close()
                            dest.unlink(missing_ok=True)
                            return web.json_response(
                                {"error": "Dosya boyutu 1 GB sınırını aşıyor."}, status=413
                            )
                        fh.write(chunk)
                saved_path = dest
            elif part.name:
                val = await part.text()
                fields[part.name] = val.strip()
    except Exception as exc:
        if saved_path and saved_path.exists():
            saved_path.unlink(missing_ok=True)
        return web.json_response({"error": f"Yükleme sırasında hata: {exc}"}, status=400)

    if not saved_path or not saved_path.is_file() or total_bytes == 0:
        if saved_path and saved_path.exists():
            saved_path.unlink(missing_ok=True)
        return web.json_response({"error": "Lütfen geçerli bir video dosyası seçin."}, status=400)

    aspect_ratio = fields.get("aspect_ratio") or config.DEFAULT_ASPECT_RATIO
    if aspect_ratio not in ("9:16", "16:9"):
        aspect_ratio = "9:16"
    language = fields.get("language") or config.DEFAULT_LANGUAGE
    if language not in ("tr", "en"):
        language = "tr"
    voice = fields.get("voice") or (
        "tr-TR-AhmetNeural" if language == "tr" else "en-US-ChristopherNeural"
    )
    mode = fields.get("mode") or "auto"
    if mode not in ("auto", "analyze_only"):
        mode = "auto"
    user_prompt = fields.get("user_prompt", "")[:1200]
    title = Path(orig_filename).stem[:80] or "Referans Video"

    job = db.create_job(
        {
            "id": job_id,
            "title": title,
            "status": "queued",
            "stage": "upload",
            "progress": 5,
            "user_prompt": user_prompt,
            "aspect_ratio": aspect_ratio,
            "voice": voice,
            "language": language,
            "mode": mode,
            "source_filename": orig_filename,
            "source_path": str(saved_path),
        }
    )
    log_entry = db.add_log(
        job_id,
        "upload",
        f"'{orig_filename}' yüklendi ({round(total_bytes / (1024 * 1024), 2)} MB). İşlem sıraya alındı.",
    )
    enriched = _enrich_job(job)
    bus.publish("job_log", log_entry)
    bus.publish("job_update", enriched)
    await worker.enqueue(job_id)

    return web.json_response({"job": enriched}, status=201)


async def handle_get_job(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job:
        return web.json_response({"error": "İş bulunamadı."}, status=404)
    return web.json_response(
        {
            "job": _enrich_job(job),
            "logs": db.get_logs(job_id),
        }
    )


async def handle_retry_job(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    worker: JobWorker = request.app["worker"]

    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job:
        return web.json_response({"error": "İş bulunamadı."}, status=404)
    if job["status"] == "processing":
        return web.json_response({"error": "Bu video şu anda zaten işleniyor."}, status=409)

    try:
        body = await request.json()
    except Exception:
        body = {}

    updates: dict[str, Any] = {
        "status": "queued",
        "stage": "upload",
        "progress": 5,
        "error_message": "",
        "completed_at": "",
    }
    if "user_prompt" in body:
        updates["user_prompt"] = str(body["user_prompt"] or "")[:1200]
    if body.get("aspect_ratio") in ("9:16", "16:9"):
        updates["aspect_ratio"] = body["aspect_ratio"]
    if body.get("language") in ("tr", "en"):
        updates["language"] = body["language"]
    if body.get("voice"):
        updates["voice"] = str(body["voice"])
    if body.get("mode") in ("auto", "analyze_only"):
        updates["mode"] = body["mode"]

    updated = db.update_job(job_id, **updates)
    log_entry = db.add_log(job_id, "upload", "Kullanıcı isteğiyle yeniden üretim kuyruğa alındı.")
    enriched = _enrich_job(updated or job)
    bus.publish("job_log", log_entry)
    bus.publish("job_update", enriched)
    await worker.enqueue(job_id)
    return web.json_response({"job": enriched})


async def handle_create_variation(request: web.Request) -> web.Response:
    """Create a brand-new, non-repeating video job referencing an existing source video."""
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    worker: JobWorker = request.app["worker"]

    src_job_id = request.match_info["id"]
    src_job = db.get_job(src_job_id)
    if not src_job:
        return web.json_response({"error": "Referans iş bulunamadı."}, status=404)
    src_path = Path(str(src_job.get("source_path") or ""))
    if not src_path.is_file():
        return web.json_response({"error": "Referans video dosyası diskte bulunamadı."}, status=404)

    try:
        body = await request.json()
    except Exception:
        body = {}

    new_id = _make_job_id()
    aspect_ratio = body.get("aspect_ratio") or src_job.get("aspect_ratio") or config.DEFAULT_ASPECT_RATIO
    if aspect_ratio not in ("9:16", "16:9"):
        aspect_ratio = "9:16"
    language = body.get("language") or src_job.get("language") or config.DEFAULT_LANGUAGE
    if language not in ("tr", "en"):
        language = "tr"
    voice = str(body.get("voice") or src_job.get("voice") or config.DEFAULT_VOICE)
    user_prompt = str(body.get("user_prompt") if "user_prompt" in body else src_job.get("user_prompt") or "")[:1200]

    src_thumb_copy = ""
    if src_job.get("source_thumb") and os.path.isfile(src_job["source_thumb"]):
        dst_thumb = config.UPLOADS_DIR / f"{new_id}_thumb.jpg"
        try:
            shutil.copyfile(src_job["source_thumb"], dst_thumb)
            src_thumb_copy = str(dst_thumb)
        except OSError:
            src_thumb_copy = ""

    new_job = db.create_job(
        {
            "id": new_id,
            "title": f"{Path(src_job['source_filename']).stem[:65]} (Varyasyon)",
            "status": "queued",
            "stage": "upload",
            "progress": 5,
            "user_prompt": user_prompt,
            "aspect_ratio": aspect_ratio,
            "voice": voice,
            "language": language,
            "mode": "auto",
            "source_filename": src_job["source_filename"],
            "source_path": str(src_path),
            "source_thumb": src_thumb_copy,
        }
    )
    log_entry = db.add_log(
        new_id,
        "upload",
        f"'{src_job['source_filename']}' referans alınarak yeni özgün varyasyon kuyruğa alındı.",
    )
    enriched = _enrich_job(new_job)
    bus.publish("job_log", log_entry)
    bus.publish("job_update", enriched)
    await worker.enqueue(new_id)
    return web.json_response({"job": enriched}, status=201)


async def handle_external_stage(request: web.Request) -> web.Response:
    """Allow an external agent or script to push live stage/progress updates."""
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job:
        return web.json_response({"error": "İş bulunamadı."}, status=404)

    body = await request.json()
    updates: dict[str, Any] = {}
    for k in ("stage", "status", "title", "error_message"):
        if k in body and body[k] is not None:
            updates[k] = str(body[k])
    if "progress" in body and body["progress"] is not None:
        updates["progress"] = max(0, min(100, int(body["progress"])))
    for jk in ("analysis", "script"):
        if jk in body and isinstance(body[jk], dict):
            updates[jk] = body[jk]

    updated = db.update_job(job_id, **updates) if updates else job
    if body.get("message"):
        log_entry = db.add_log(
            job_id,
            str(body.get("stage") or (updated or job)["stage"]),
            str(body["message"]),
            level=str(body.get("level") or "info"),
        )
        bus.publish("job_log", log_entry)
    enriched = _enrich_job(updated or job)
    bus.publish("job_update", enriched)
    return web.json_response({"job": enriched})


async def handle_attach_output(request: web.Request) -> web.Response:
    """Attach an externally generated MP4 video to an existing job."""
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job:
        return web.json_response({"error": "İş bulunamadı."}, status=404)

    output_dir = config.OUTPUTS_DIR / job_id
    output_dir.mkdir(parents=True, exist_ok=True)
    final_output = output_dir / "viral_output.mp4"

    if request.content_type.startswith("multipart/"):
        reader = await request.multipart()
        got_file = False
        while True:
            part = await reader.next()
            if part is None:
                break
            if part.name == "video":
                with final_output.open("wb") as fh:
                    while True:
                        chunk = await part.read_chunk(size=1024 * 1024)
                        if not chunk:
                            break
                        fh.write(chunk)
                got_file = True
        if not got_file:
            return web.json_response({"error": "video alanı bulunamadı."}, status=400)
    else:
        body = await request.json()
        src_path = Path(str(body.get("path") or ""))
        if not src_path.is_file():
            return web.json_response({"error": "Belirtilen çıktı dosyası bulunamadı."}, status=400)
        shutil.copyfile(src_path, final_output)

    meta = await probe_media(final_output)
    out_thumb = output_dir / "output_thumb.jpg"
    proc = await asyncio.create_subprocess_exec(
        "ffmpeg",
        "-y",
        "-ss",
        "0.5",
        "-i",
        final_output.name,
        "-frames:v",
        "1",
        "-vf",
        "scale=640:-2",
        out_thumb.name,
        cwd=str(output_dir),
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    await proc.communicate()

    updated = db.update_job(
        job_id,
        status="completed",
        stage="ready",
        progress=100,
        output_path=str(final_output),
        output_thumb=str(out_thumb) if out_thumb.is_file() else "",
        output_meta=meta,
        completed_at=utc_now_iso(),
    )
    log_entry = db.add_log(job_id, "ready", "Harici üretilen viral video panele eklendi.")
    enriched = _enrich_job(updated or job)
    bus.publish("job_log", log_entry)
    bus.publish("job_update", enriched)
    return web.json_response({"job": enriched})


async def handle_delete_job(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    bus: EventBus = request.app["bus"]
    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job:
        return web.json_response({"error": "İş bulunamadı."}, status=404)
    if job["status"] == "processing":
        return web.json_response({"error": "İşlem devam ederken silinemez."}, status=409)

    for p_str in (job.get("source_path"), job.get("source_thumb")):
        if p_str:
            Path(p_str).unlink(missing_ok=True)
    shutil.rmtree(config.OUTPUTS_DIR / job_id, ignore_errors=True)
    shutil.rmtree(config.WORK_DIR / job_id, ignore_errors=True)
    db.delete_job(job_id)
    bus.publish("job_deleted", {"id": job_id})
    return web.json_response({"ok": True})


# ── Media Streaming & Download ───────────────────────────────────────────────


async def handle_media(request: web.Request) -> web.StreamResponse:
    db: Database = request.app["db"]
    job_id = request.match_info["id"]
    kind = request.match_info["kind"]
    job = db.get_job(job_id)
    if not job:
        raise web.HTTPNotFound(text="İş bulunamadı.")

    path_map = {
        "source": job.get("source_path"),
        "output": job.get("output_path"),
        "source_thumb": job.get("source_thumb"),
        "output_thumb": job.get("output_thumb"),
    }
    target = path_map.get(kind)
    if not target or not os.path.isfile(target):
        raise web.HTTPNotFound(text="Medya dosyası bulunamadı.")
    return web.FileResponse(target)


async def handle_frame_media(request: web.Request) -> web.StreamResponse:
    job_id = request.match_info["id"]
    fname = Path(request.match_info["name"]).name
    if not fname.endswith(".jpg") or ".." in fname:
        raise web.HTTPBadRequest(text="Geçersiz kare adı.")
    target = config.WORK_DIR / job_id / "frames" / fname
    if not target.is_file():
        raise web.HTTPNotFound(text="Kare bulunamadı.")
    return web.FileResponse(target)


async def handle_download(request: web.Request) -> web.StreamResponse:
    db: Database = request.app["db"]
    job_id = request.match_info["id"]
    job = db.get_job(job_id)
    if not job or not job.get("output_path") or not os.path.isfile(job["output_path"]):
        raise web.HTTPNotFound(text="İndirilecek video bulunamadı.")
    safe_stem = "".join(c if (c.isalnum() or c in "-_") else "_" for c in (job["title"] or job_id))[:40]
    filename = f"viral_{safe_stem or job_id}.mp4"
    return web.FileResponse(
        job["output_path"],
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# ── Settings & Password Management ───────────────────────────────────────────


async def handle_get_settings(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    return web.json_response({"settings": db.get_public_settings()})


async def handle_save_settings(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    body = await request.json()
    if "gemini_api_key" in body:
        key_val = str(body["gemini_api_key"] or "").strip()
        if key_val or body.get("clear_key"):
            db.set_setting("gemini_api_key", key_val)
    if body.get("gemini_model"):
        db.set_setting("gemini_model", str(body["gemini_model"]).strip())
    if "use_ai_images" in body:
        db.set_setting("use_ai_images", "true" if body["use_ai_images"] else "false")
    if body.get("video_engine") in ("auto", "images", "veo"):
        db.set_setting("video_engine", str(body["video_engine"]))
    if body.get("veo_model"):
        db.set_setting("veo_model", str(body["veo_model"]).strip())
    return web.json_response({"ok": True, "settings": db.get_public_settings()})


async def handle_test_gemini(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    body = await request.json()
    key = str(body.get("gemini_api_key") or "").strip()
    if not key:
        key = db.get_setting("gemini_api_key", "") or ""
    ok, msg = await gemini_client.test_api_key(key)
    return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 400)


async def handle_change_password(request: web.Request) -> web.Response:
    db: Database = request.app["db"]
    body = await request.json()
    current_pw = str(body.get("current_password") or "")
    new_pw = str(body.get("new_password") or "")
    if len(new_pw) < 6:
        return web.json_response({"error": "Yeni şifre en az 6 karakter olmalıdır."}, status=400)
    stored_hash = db.get_setting("password_hash", "") or ""
    if not auth.verify_password(current_pw, stored_hash):
        return web.json_response({"error": "Mevcut şifre hatalı."}, status=401)
    db.set_setting("password_hash", auth.hash_password(new_pw))
    return web.json_response({"ok": True, "message": "Panel şifresi güncellendi."})


# ── App Factory & Entrypoint ─────────────────────────────────────────────────


def create_app(port: int | None = None, db_path: str | Path | None = None) -> web.Application:
    config.ensure_directories()
    app = web.Application(
        client_max_size=config.MAX_UPLOAD_BYTES,
        middlewares=[auth.auth_middleware],
    )
    db = Database(db_path=db_path)
    bus = EventBus()
    worker = JobWorker(db=db, bus=bus)

    app["db"] = db
    app["bus"] = bus
    app["worker"] = worker
    app["rate_limiter"] = auth.LoginRateLimiter()
    app["started_at"] = time.monotonic()
    app["port"] = port or config.PORT

    app.router.add_get("/", handle_index)
    app.router.add_get("/login", handle_login_page)
    app.router.add_post("/api/login", handle_login)
    app.router.add_post("/api/logout", handle_logout)
    app.router.add_get("/api/me", handle_me)
    app.router.add_get("/api/health", handle_health)
    app.router.add_get("/api/events", handle_events)

    app.router.add_get("/api/jobs", handle_list_jobs)
    app.router.add_post("/api/jobs", handle_create_job)
    app.router.add_get("/api/jobs/{id}", handle_get_job)
    app.router.add_post("/api/jobs/{id}/retry", handle_retry_job)
    app.router.add_post("/api/jobs/{id}/variation", handle_create_variation)
    app.router.add_post("/api/jobs/{id}/stage", handle_external_stage)
    app.router.add_post("/api/jobs/{id}/output", handle_attach_output)
    app.router.add_delete("/api/jobs/{id}", handle_delete_job)
    app.router.add_get("/api/jobs/{id}/media/frame/{name}", handle_frame_media)
    app.router.add_get("/api/jobs/{id}/media/{kind}", handle_media)
    app.router.add_get("/api/jobs/{id}/download", handle_download)

    app.router.add_get("/api/settings", handle_get_settings)
    app.router.add_post("/api/settings", handle_save_settings)
    app.router.add_post("/api/settings/test-gemini", handle_test_gemini)
    app.router.add_post("/api/settings/password", handle_change_password)

    app.router.add_static("/static", config.STATIC_DIR)

    async def on_startup(_app: web.Application) -> None:
        await worker.start()

    async def on_cleanup(_app: web.Application) -> None:
        await worker.stop()
        db.close()

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app


def main() -> None:
    config.ensure_directories()
    try:
        config.SERVER_PID_PATH.write_text(str(os.getpid()), encoding="utf-8")
    except OSError:
        pass
    app = create_app(port=config.PORT)
    web.run_app(app, host=config.HOST, port=config.PORT, access_log=None)


if __name__ == "__main__":
    main()
