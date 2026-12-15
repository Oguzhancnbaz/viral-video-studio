"""End-to-end verification suite for Viral Video Stüdyosu."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import config  # noqa: E402
import server  # noqa: E402


async def run_e2e() -> None:
    os.environ["VIRAL_SKIP_NETWORK_TTS"] = "1"
    os.environ["VIRAL_TEST_ALLOW_LOCAL"] = "1"
    tmp_root = Path(tempfile.mkdtemp(prefix="viral_e2e_"))
    try:
        # Point runtime data dirs to isolated temporary directory
        config.DATA_DIR = tmp_root / "data"
        config.UPLOADS_DIR = config.DATA_DIR / "uploads"
        config.OUTPUTS_DIR = config.DATA_DIR / "outputs"
        config.WORK_DIR = config.DATA_DIR / "work"
        config.LOGS_DIR = config.DATA_DIR / "logs"
        config.DB_PATH = config.DATA_DIR / "viral.db"
        config.INITIAL_PASSWORD_PATH = config.DATA_DIR / "initial_password.txt"
        config.SERVER_PID_PATH = config.DATA_DIR / "server.pid"
        config.WATCHDOG_PID_PATH = config.DATA_DIR / "watchdog.pid"

        test_port = 18765
        app = server.create_app(port=test_port, db_path=config.DB_PATH)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", test_port)
        await site.start()

        # Extract initial password written by DB bootstrap
        pw_text = config.INITIAL_PASSWORD_PATH.read_text(encoding="utf-8")
        password = pw_text.split(":", 1)[1].strip()
        base = f"http://127.0.0.1:{test_port}"

        # Create a 3.5-second synthetic reference MP4 via ffmpeg
        sample_mp4 = tmp_root / "sample_ref.mp4"
        proc = subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=3.5:size=720x1280:rate=30",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=3.5",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                str(sample_mp4),
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.returncode == 0 and sample_mp4.is_file()

        jar = aiohttp.CookieJar(unsafe=True)
        async with aiohttp.ClientSession(cookie_jar=jar) as client:
            # 1. Health check (unauthenticated)
            async with client.get(f"{base}/api/health") as r:
                assert r.status == 200
                h = await r.json()
                assert h["status"] == "ok"

            # 2. Unauthenticated protection checks
            async with client.get(f"{base}/api/jobs") as r:
                assert r.status == 401
            async with client.get(f"{base}/", allow_redirects=False) as r:
                assert r.status == 302
                assert r.headers.get("Location") == "/login"

            # 3. Login failure + success
            async with client.post(f"{base}/api/login", json={"password": "wrong-password"}) as r:
                assert r.status == 401
            async with client.post(f"{base}/api/login", json={"password": password}) as r:
                assert r.status == 200

            # 4. Subscribe to SSE stream and upload video
            seen_stages: list[str] = []

            async def watch_sse(target_job_id_future: asyncio.Future[str]) -> dict:
                async with client.get(f"{base}/api/events") as sse_resp:
                    assert sse_resp.status == 200
                    cur_event = ""
                    while True:
                        raw_line = await sse_resp.content.readline()
                        if not raw_line:
                            break
                        line = raw_line.decode("utf-8").rstrip("\r\n")
                        if line.startswith("event: "):
                            cur_event = line[7:]
                        elif line.startswith("data: "):
                            payload = json.loads(line[6:])
                            if cur_event == "job_update":
                                jid = target_job_id_future.result() if target_job_id_future.done() else payload.get("id")
                                if payload.get("id") == jid:
                                    st = payload.get("stage", "")
                                    if st and (not seen_stages or seen_stages[-1] != st):
                                        seen_stages.append(st)
                                    if payload.get("status") == "completed":
                                        return payload
                                    if payload.get("status") == "failed":
                                        raise AssertionError(f"Job failed: {payload.get('error_message')}")
                raise AssertionError("SSE stream ended before completion")

            jid_fut: asyncio.Future[str] = asyncio.get_running_loop().create_future()
            sse_task = asyncio.create_task(watch_sse(jid_fut))
            await asyncio.sleep(0.2)

            form = aiohttp.FormData()
            form.add_field(
                "video",
                sample_mp4.read_bytes(),
                filename="test_viral.mp4",
                content_type="video/mp4",
            )
            form.add_field("user_prompt", "Yapay zeka ile üretkenlik sırları")
            form.add_field("aspect_ratio", "9:16")
            form.add_field("voice", "tr-TR-AhmetNeural")
            form.add_field("language", "tr")
            form.add_field("mode", "auto")

            async with client.post(f"{base}/api/jobs", data=form) as up_resp:
                assert up_resp.status == 201, await up_resp.text()
                created = await up_resp.json()
                job_id = created["job"]["id"]
                jid_fut.set_result(job_id)

            completed_job = await asyncio.wait_for(sse_task, timeout=120.0)
            assert completed_job["status"] == "completed"
            assert completed_job["progress"] == 100
            assert "ready" in seen_stages
            assert len(seen_stages) >= 5, f"Expected multi-stage SSE progression, got {seen_stages}"

            # 5. HTTP 206 Range streaming test
            async with client.get(
                f"{base}/api/jobs/{job_id}/media/output",
                headers={"Range": "bytes=0-1023"},
            ) as media_r:
                assert media_r.status == 206, f"Expected 206, got {media_r.status}"
                chunk = await media_r.read()
                assert len(chunk) == 1024

            # 6. Download MP4 & verify streams with ffprobe
            dl_file = tmp_root / "downloaded.mp4"
            async with client.get(f"{base}/api/jobs/{job_id}/download") as dl_r:
                assert dl_r.status == 200
                assert "attachment" in dl_r.headers.get("Content-Disposition", "")
                dl_file.write_bytes(await dl_r.read())

            probe = subprocess.run(
                [
                    "ffprobe",
                    "-v",
                    "quiet",
                    "-print_format",
                    "json",
                    "-show_streams",
                    str(dl_file),
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            streams = json.loads(probe.stdout)["streams"]
            v_streams = [s for s in streams if s["codec_type"] == "video"]
            a_streams = [s for s in streams if s["codec_type"] == "audio"]
            assert len(v_streams) == 1 and v_streams[0]["width"] == 1080 and v_streams[0]["height"] == 1920
            assert len(a_streams) == 1 and a_streams[0]["codec_name"] == "aac"

            # 7. Verify needs_api_key guard when VIRAL_TEST_ALLOW_LOCAL is disabled and no Gemini key exists
            os.environ["VIRAL_TEST_ALLOW_LOCAL"] = "0"
            async with client.post(f"{base}/api/jobs/{job_id}/variation", json={}) as var_r:
                assert var_r.status == 201, await var_r.text()
                var_id = (await var_r.json())["job"]["id"]
            for _ in range(30):
                async with client.get(f"{base}/api/jobs/{var_id}") as vr:
                    vjob = (await vr.json())["job"]
                    if vjob["status"] == "needs_api_key":
                        break
                    assert vjob["status"] != "completed", "Should not fabricate local video when API key is missing!"
                await asyncio.sleep(0.3)
            else:
                raise AssertionError("Variation job did not reach needs_api_key status")

        await runner.cleanup()
        print(f"STAGES_OBSERVED={seen_stages}")
        print("ALL_E2E_CHECKS_PASSED")
    finally:
        shutil.rmtree(tmp_root, ignore_errors=True)


if __name__ == "__main__":
    asyncio.run(run_e2e())
