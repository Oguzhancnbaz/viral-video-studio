"""7-stage background viral video analysis and generation pipeline."""

from __future__ import annotations

import asyncio
import math
import mimetypes
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import edge_tts
import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

import config
import gemini_client
from db import Database, utc_now_iso
from events import EventBus

STAGES = [
    ("upload", "Video Alındı", 5),
    ("inspect", "Kare & Ritim Analizi", 20),
    ("viral_decode", "Viral Mantık Çözümü", 38),
    ("script", "Özgün Senaryo Yazımı", 54),
    ("assets", "Ses & Sahne Görselleri", 72),
    ("compose", "Kurgu, Altyazı & Render", 90),
    ("ready", "Video Hazır", 100),
]

FONT_CANDIDATES_BOLD = [
    r"C:\Windows\Fonts\bahnschrift.ttf",
    r"C:\Windows\Fonts\arialbd.ttf",
    r"C:\Windows\Fonts\calibrib.ttf",
    r"C:\Windows\Fonts\impact.ttf",
]
FONT_CANDIDATES_REGULAR = [
    r"C:\Windows\Fonts\segoeui.ttf",
    r"C:\Windows\Fonts\arial.ttf",
    r"C:\Windows\Fonts\calibri.ttf",
]


def _pick_font(candidates: list[str], size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in candidates:
        if os.path.isfile(p):
            try:
                return ImageFont.truetype(p, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _hex_to_rgb(hex_color: str, fallback: tuple[int, int, int] = (124, 92, 255)) -> tuple[int, int, int]:
    cleaned = hex_color.strip().lstrip("#")
    if len(cleaned) == 6:
        try:
            return (int(cleaned[0:2], 16), int(cleaned[2:4], 16), int(cleaned[4:6], 16))
        except ValueError:
            pass
    return fallback


async def _run_proc(cmd: list[str], cwd: Path | None = None, timeout_sec: float = 180.0) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        cwd=str(cwd) if cwd else None,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=timeout_sec)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.communicate()
        raise RuntimeError(f"Komut zaman aşımına uğradı ({timeout_sec}s): {cmd[0]}")
    return (
        proc.returncode or 0,
        stdout_b.decode("utf-8", errors="replace"),
        stderr_b.decode("utf-8", errors="replace"),
    )


async def probe_media(path: Path) -> dict[str, Any]:
    """Inspect video/audio metadata via ffprobe."""
    import json

    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(path),
    ]
    rc, out, err = await _run_proc(cmd, timeout_sec=30.0)
    if rc != 0:
        raise RuntimeError(f"ffprobe başarısız: {err.strip()[:300]}")
    data = json.loads(out or "{}")
    streams = data.get("streams", [])
    fmt = data.get("format", {})
    video_s = next((s for s in streams if s.get("codec_type") == "video"), None)
    audio_s = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or (video_s or {}).get("duration") or 0.0)
    fps = 30.0
    if video_s and video_s.get("r_frame_rate"):
        num, _, den = str(video_s["r_frame_rate"]).partition("/")
        try:
            fps = round(float(num) / float(den or 1), 2)
        except (ValueError, ZeroDivisionError):
            fps = 30.0

    return {
        "duration_sec": round(duration, 2),
        "width": int((video_s or {}).get("width") or 0),
        "height": int((video_s or {}).get("height") or 0),
        "fps": fps,
        "video_codec": (video_s or {}).get("codec_name", ""),
        "audio_codec": (audio_s or {}).get("codec_name", ""),
        "has_audio": audio_s is not None,
        "size_bytes": path.stat().st_size if path.is_file() else 0,
    }


def _extract_palette(frame_paths: list[Path]) -> list[str]:
    """Compute dominant accent colors from extracted reference frames."""
    default_palette = ["#7C5CFF", "#00D4FF", "#FF4D8D", "#FFB800"]
    if not frame_paths:
        return default_palette
    samples: list[tuple[int, int, int]] = []
    for fp in frame_paths[:4]:
        try:
            with Image.open(fp) as img:
                small = img.convert("RGB").resize((24, 24))
                arr = np.asarray(small, dtype=np.uint8).reshape(-1, 3)
                # Prefer vibrant mid-bright pixels over pure black/white
                brightness = arr.mean(axis=1)
                spread = arr.max(axis=1).astype(int) - arr.min(axis=1).astype(int)
                mask = (brightness > 40) & (brightness < 230) & (spread > 28)
                chosen = arr[mask] if mask.any() else arr
                med = np.median(chosen, axis=0).astype(int)
                samples.append((int(med[0]), int(med[1]), int(med[2])))
        except Exception:
            continue
    if not samples:
        return default_palette
    hexes = [f"#{r:02X}{g:02X}{b:02X}" for r, g, b in samples]
    while len(hexes) < 3:
        hexes.append(default_palette[len(hexes)])
    return hexes


def _build_local_analysis(meta: dict[str, Any], cuts_count: int, palette: list[str]) -> dict[str, Any]:
    """Build a structured viral technical profile when Gemini API is not configured."""
    dur = max(float(meta.get("duration_sec") or 10.0), 1.0)
    cuts_per_min = round((cuts_count / dur) * 60.0, 1)
    avg_shot = round(dur / max(cuts_count + 1, 1), 2)
    orientation = "Dikey 9:16" if meta.get("height", 0) >= meta.get("width", 0) else "Yatay 16:9"
    pace_label = (
        "Çok Hızlı / Yüksek Dopamin" if cuts_per_min >= 24 else "Dinamik Kısa Video" if cuts_per_min >= 10 else "Hikaye Odaklı Akıcı"
    )
    return {
        "engine": "local",
        "hook_strategy": f"İlk 2.5 saniyede yüksek görsel kontrast + {orientation} kadrajda anında merak boşluğu (curiosity gap) açılışı.",
        "viral_formula": "Kısa Kanca (0-3s) -> Tempo Yükselten Bilgi/Hikaye Katmanları -> Net Payoff & CTA Döngüsü.",
        "pacing_style": f"{pace_label} (~{cuts_per_min} kesim/dk, ortalama sahne süresi {avg_shot}s)",
        "visual_style": f"{meta.get('width', 1080)}x{meta.get('height', 1920)} çözünürlük, baskın renk paleti {', '.join(palette[:3])}, yüksek kontrastlı kalın altyazı.",
        "target_emotion": "Merak, şaşkınlık ve paylaşma isteği (Yüksek Tamamlama Oranı)",
        "summary": (
            f"Referans video {dur:.1f}s uzunluğunda, {cuts_count} belirgin sahne geçişi içeriyor. "
            "Yerel teknik analiz motoru sahne temposu, renk kimliği ve görsel ritmi çözerek yeni özgün kurgu şablonunu hazırladı."
        ),
        "recommended_structure": "1. Şok/Soru Kancası -> 2. Problemin Derinleştirilmesi -> 3. Beklenmedik Çarpıcı Gerçek -> 4. Hızlı Uygulanabilir Çözüm -> 5. Kaydet/Paylaş Kapanışı",
        "cuts_count": cuts_count,
        "cuts_per_min": cuts_per_min,
        "avg_shot_sec": avg_shot,
        "palette": palette,
        "language": "tr",
    }


def _build_local_script(
    analysis: dict[str, Any],
    user_prompt: str,
    language: str,
    palette: list[str],
) -> dict[str, Any]:
    """Craft an original high-retention viral script when Gemini API is unavailable."""
    topic = user_prompt.strip()
    c1, c2, c3 = (palette + ["#7C5CFF", "#00D4FF", "#FF4D8D"])[:3]

    if language == "en":
        subject = topic or "the 3-second retention secret top creators never skip"
        return {
            "engine": "local",
            "title": f"Original Viral Cut: {subject[:46]}",
            "hook_text": "Stop scrolling — this changes everything in 15 seconds.",
            "cta": "Save this before it disappears from your feed.",
            "hashtags": ["#viral", "#shorts", "#fyp", "#creator"],
            "scenes": [
                {
                    "narration": f"Most people completely miss the hidden rule behind {subject}.",
                    "on_screen_caption": "THE HIDDEN 3-SECOND RULE",
                    "visual_prompt": "Dramatic studio spotlight over futuristic glass prism",
                    "accent_color": c1,
                },
                {
                    "narration": "Within the first two seconds, your brain decides whether to stay or swipe away.",
                    "on_screen_caption": "2 SECONDS TO HOOK",
                    "visual_prompt": "Glowing neon pulse waves moving through dark space",
                    "accent_color": c2,
                },
                {
                    "narration": "The secret is pairing fast rhythm shifts with one bold visual payoff.",
                    "on_screen_caption": "RHYTHM + BOLD PAYOFF",
                    "visual_prompt": "Vibrant geometric energy burst on dark obsidian canvas",
                    "accent_color": c3,
                },
                {
                    "narration": "Apply this exact structure to your next clip and save this for later.",
                    "on_screen_caption": "SAVE & TRY THIS NOW",
                    "visual_prompt": "Sleek minimalist creator studio glow",
                    "accent_color": c1,
                },
            ],
        }

    subject = topic or "algoritmayı kilitleyen 3 saniyelik viral kurgu formülü"
    short_title = subject[:48] + ("..." if len(subject) > 48 else "")
    return {
        "engine": "local",
        "title": f"Özgün Viral Kurgu: {short_title}",
        "hook_text": "Bunu ilk 3 saniyede fark etmeyen herkes izlenmeleri kaçırıyor.",
        "cta": "Kaydet ve bir sonraki videonda mutlaka uygula!",
        "hashtags": ["#viral", "#kesfet", "#reels", "#icerikureticisi"],
        "scenes": [
            {
                "narration": f"Çoğu kişi {subject} konusundaki en kritik detayı tamamen gözden kaçırıyor.",
                "on_screen_caption": "İLK 3 SANİYE KANCASI",
                "visual_prompt": "Dramatic neon spotlight in dark studio",
                "accent_color": c1,
            },
            {
                "narration": "İzleyicinin ilk iki saniyede durması için ritim, kontrast ve merak aynı anda başlamalı.",
                "on_screen_caption": "MERAK + YÜKSEK RİTİM",
                "visual_prompt": "Electric cyan waves across dark geometric horizon",
                "accent_color": c2,
            },
            {
                "narration": "Her yeni cümlede görsel vurgu değiştiğinde izlenme tamamlama oranı iki katına çıkıyor.",
                "on_screen_caption": "TAMAMLAMA ORANINI KATLAMA",
                "visual_prompt": "Futuristic kinetic light streaks over obsidian glass",
                "accent_color": c3,
            },
            {
                "narration": "Bu özgün yapıyı kendi içeriğine uyarla; videoyu kaydetmeyi ve paylaşmayı unutma.",
                "on_screen_caption": "KAYDET VE HEMEN UYGULA",
                "visual_prompt": "Sleek glowing badge on deep violet backdrop",
                "accent_color": c1,
            },
        ],
    }


def _wrap_lines(draw: ImageDraw.ImageDraw, text: str, font: ImageFont.FreeTypeFont | ImageFont.ImageFont, max_w: int) -> list[str]:
    words = text.split()
    if not words:
        return []
    lines: list[str] = []
    cur = words[0]
    for w in words[1:]:
        candidate = f"{cur} {w}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_w:
            cur = candidate
        else:
            lines.append(cur)
            cur = w
    lines.append(cur)
    return lines


def _render_pillow_scene(
    out_path: Path,
    width: int,
    height: int,
    scene_idx: int,
    total_scenes: int,
    caption: str,
    title: str,
    accent_hex: str,
    ref_frame: Path | None,
) -> None:
    """Render a high-craft cinematic scene image using Pillow + NumPy."""
    ar, ag, ab = _hex_to_rgb(accent_hex)
    # Build smooth vertical radial/diagonal gradient using NumPy
    yy = np.linspace(0.0, 1.0, height, dtype=np.float32)[:, None]
    xx = np.linspace(0.0, 1.0, width, dtype=np.float32)[None, :]

    cx = 0.25 + 0.5 * ((scene_idx % 3) / 2.0)
    cy = 0.30 + 0.15 * (scene_idx % 2)
    dist = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)
    glow = np.exp(-dist * 2.8)

    base_r = 10 + 18 * (1.0 - yy) + glow * (ar * 0.55)
    base_g = 12 + 16 * yy + glow * (ag * 0.55)
    base_b = 22 + 30 * (1.0 - xx * 0.4) + glow * (ab * 0.55)

    # Subtle film grain for texture
    rng = np.random.default_rng(seed=100 + scene_idx)
    noise = rng.normal(0.0, 3.2, size=(height, width, 1))
    rgb = np.clip(np.stack([base_r, base_g, base_b], axis=-1) + noise, 0, 255).astype(np.uint8)
    canvas = Image.fromarray(rgb, mode="RGB").convert("RGBA")

    # Blend subtle blurred reference frame texture at low opacity for visual continuity
    if ref_frame and ref_frame.is_file():
        try:
            with Image.open(ref_frame) as rf:
                rf_rgb = rf.convert("RGB").resize((width, height), Image.Resampling.LANCZOS)
                rf_blur = rf_rgb.filter(ImageFilter.GaussianBlur(radius=28)).convert("RGBA")
                rf_blur.putalpha(55)
                canvas = Image.alpha_composite(canvas, rf_blur)
        except Exception:
            pass

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)

    # Decorative luminous rings
    ring_r = int(min(width, height) * 0.36)
    rx = int(width * (0.78 if scene_idx % 2 == 0 else 0.22))
    ry = int(height * 0.28)
    draw.ellipse((rx - ring_r, ry - ring_r, rx + ring_r, ry + ring_r), outline=(ar, ag, ab, 65), width=4)
    draw.ellipse(
        (rx - ring_r // 2, ry - ring_r // 2, rx + ring_r // 2, ry + ring_r // 2),
        outline=(255, 255, 255, 35),
        width=2,
    )

    # Top progress segments
    margin_x = int(width * 0.08)
    bar_y = int(height * 0.07)
    gap = 12
    seg_w = (width - 2 * margin_x - gap * (total_scenes - 1)) // max(total_scenes, 1)
    for i in range(total_scenes):
        x0 = margin_x + i * (seg_w + gap)
        fill = (ar, ag, ab, 235) if i <= scene_idx else (255, 255, 255, 45)
        draw.rounded_rectangle((x0, bar_y, x0 + seg_w, bar_y + 8), radius=4, fill=fill)

    # Badge pill
    badge_font = _pick_font(FONT_CANDIDATES_BOLD, max(24, int(width * 0.026)))
    badge_text = f"SAHNE {scene_idx + 1}/{total_scenes}" if scene_idx > 0 else "VİRAL KANCA"
    bb = draw.textbbox((0, 0), badge_text, font=badge_font)
    bw = (bb[2] - bb[0]) + 40
    bh = (bb[3] - bb[1]) + 24
    bx = (width - bw) // 2
    by = int(height * 0.14)
    draw.rounded_rectangle((bx, by, bx + bw, by + bh), radius=bh // 2, fill=(ar, ag, ab, 210))
    draw.text((bx + 20, by + 10), badge_text, font=badge_font, fill=(255, 255, 255, 255))

    # Central kinetic accent card
    card_pad_x = int(width * 0.08)
    card_top = int(height * 0.25)
    card_bot = int(height * 0.56)
    draw.rounded_rectangle(
        (card_pad_x, card_top, width - card_pad_x, card_bot),
        radius=36,
        fill=(14, 18, 28, 170),
        outline=(ar, ag, ab, 130),
        width=3,
    )

    headline_font = _pick_font(FONT_CANDIDATES_BOLD, max(44, int(width * 0.055)))
    lines = _wrap_lines(draw, caption.upper(), headline_font, width - card_pad_x * 2 - 70)[:4]
    line_heights = []
    for ln in lines:
        b = draw.textbbox((0, 0), ln, font=headline_font)
        line_heights.append((b[2] - b[0], b[3] - b[1]))
    total_th = sum(h for _, h in line_heights) + max(0, len(lines) - 1) * 18
    cur_y = card_top + ((card_bot - card_top) - total_th) // 2
    for ln, (lw, lh) in zip(lines, line_heights):
        tx = (width - lw) // 2
        draw.text((tx + 3, cur_y + 3), ln, font=headline_font, fill=(0, 0, 0, 180))
        draw.text((tx, cur_y), ln, font=headline_font, fill=(255, 255, 255, 255))
        cur_y += lh + 18

    # Subtle bottom title watermark
    sub_font = _pick_font(FONT_CANDIDATES_REGULAR, max(20, int(width * 0.022)))
    title_trim = title[:54] + ("..." if len(title) > 54 else "")
    tb = draw.textbbox((0, 0), title_trim, font=sub_font)
    draw.text(
        ((width - (tb[2] - tb[0])) // 2, int(height * 0.89)),
        title_trim,
        font=sub_font,
        fill=(210, 220, 240, 150),
    )

    final_img = Image.alpha_composite(canvas, overlay).convert("RGB")
    final_img.save(out_path, format="PNG")


def _fit_image_to_canvas(img_path: Path, width: int, height: int) -> None:
    """Center-crop and resize an AI-generated image cleanly to exact output dimensions."""
    with Image.open(img_path) as im:
        src = im.convert("RGB")
        sw, sh = src.size
        target_ratio = width / height
        src_ratio = sw / max(sh, 1)
        if src_ratio > target_ratio:
            new_w = int(sh * target_ratio)
            left = (sw - new_w) // 2
            src = src.crop((left, 0, left + new_w, sh))
        else:
            new_h = int(sw / target_ratio)
            top = (sh - new_h) // 2
            src = src.crop((0, top, sw, top + new_h))
        resized = src.resize((width, height), Image.Resampling.LANCZOS)
        resized.save(img_path, format="PNG")


def _format_ass_time(seconds: float) -> str:
    cs = max(0, int(round(seconds * 100)))
    h = cs // 360000
    cs %= 360000
    m = cs // 6000
    cs %= 6000
    s = cs // 100
    c = cs % 100
    return f"{h}:{m:02d}:{s:02d}.{c:02d}"


def _escape_ass_text(text: str) -> str:
    return text.replace("\\", "\\\\").replace("{", "(").replace("}", ")").replace("\n", "\\N")


def _write_ass_subtitles(
    ass_path: Path,
    width: int,
    height: int,
    timings: list[tuple[float, float, str]],
) -> None:
    """Create crisp viral-style ASS subtitles positioned in the lower-middle safe zone."""
    font_size = 58 if height > width else 48
    margin_v = int(height * 0.20)
    header = (
        "[Script Info]\n"
        "ScriptType: v4.00+\n"
        f"PlayResX: {width}\n"
        f"PlayResY: {height}\n"
        "WrapStyle: 2\n"
        "ScaledBorderAndShadow: yes\n\n"
        "[V4+ Styles]\n"
        "Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, "
        "Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, "
        "Alignment, MarginL, MarginR, MarginV, Encoding\n"
        f"Style: Viral,Arial,{font_size},&H00FFFFFF,&H0000D4FF,&H000A0A12,&H80000000,"
        f"-1,0,0,0,100,100,0,0,1,4,2,2,60,60,{margin_v},1\n\n"
        "[Events]\n"
        "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
    )
    events: list[str] = []
    for start_t, end_t, narration in timings:
        words = narration.strip().split()
        if not words:
            continue
        # Chunk into 3-4 word bursts for high-energy viral readability
        chunks = [" ".join(words[i : i + 4]) for i in range(0, len(words), 4)]
        span = max(end_t - start_t, 0.5)
        per_chunk = span / len(chunks)
        for idx, chunk in enumerate(chunks):
            c_start = start_t + idx * per_chunk
            c_end = start_t + (idx + 1) * per_chunk
            styled = _escape_ass_text(chunk.upper())
            if idx == 0:
                styled = r"{\c&H0000D8FF&}" + styled
            events.append(
                f"Dialogue: 0,{_format_ass_time(c_start)},{_format_ass_time(c_end)},Viral,,0,0,0,,{styled}"
            )
    ass_path.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


async def _synthesize_tts_or_fallback(
    text: str,
    voice: str,
    out_audio: Path,
    work_dir: Path,
    allow_tts: bool = True,
) -> tuple[float, bool]:
    """Generate voiceover via edge-tts; fall back to offline synthesized ambient tone on failure."""
    if allow_tts and os.getenv("VIRAL_SKIP_NETWORK_TTS") != "1":
        try:
            communicate = edge_tts.Communicate(text=text, voice=voice, rate="+6%")
            await asyncio.wait_for(communicate.save(str(out_audio)), timeout=8.0)
            if out_audio.is_file() and out_audio.stat().st_size > 400:
                meta = await probe_media(out_audio)
                if meta["duration_sec"] > 0.3:
                    return meta["duration_sec"], True
        except Exception:
            pass

    # Offline fallback: pleasant soft pulse chime/bed timed to word count
    word_count = max(len(text.split()), 5)
    target_dur = round(min(max(word_count * 0.42, 2.8), 5.5), 2)
    cmd = [
        "ffmpeg",
        "-y",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=220:sample_rate=44100:duration={target_dur}",
        "-f",
        "lavfi",
        "-i",
        f"sine=frequency=330:sample_rate=44100:duration={target_dur}",
        "-filter_complex",
        "[0:a][1:a]amix=inputs=2:duration=shortest,volume=0.06,afade=t=in:d=0.15,afade=t=out:st="
        f"{max(0.1, target_dur - 0.25)}:d=0.25[aout]",
        "-map",
        "[aout]",
        "-c:a",
        "libmp3lame",
        "-q:a",
        "4",
        out_audio.name,
    ]
    rc, _, err = await _run_proc(cmd, cwd=work_dir, timeout_sec=30.0)
    if rc != 0:
        raise RuntimeError(f"Ses sentezi yedek adımı başarısız: {err[:200]}")
    return target_dur, False


class JobWorker:
    """Sequential async worker processing uploaded video jobs with live SSE telemetry."""

    def __init__(self, db: Database, bus: EventBus) -> None:
        self.db = db
        self.bus = bus
        self.queue: asyncio.Queue[str] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        self._running = False

    async def start(self) -> None:
        self._running = True
        requeued = self.db.recover_stale_jobs()
        for jid in requeued:
            await self.queue.put(jid)
        self._task = asyncio.create_task(self._worker_loop(), name="viral-job-worker")

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def enqueue(self, job_id: str) -> None:
        await self.queue.put(job_id)

    def _emit_stage(
        self,
        job_id: str,
        stage: str,
        progress: int,
        message: str,
        status: str = "processing",
        level: str = "info",
        **extra_fields: Any,
    ) -> dict[str, Any] | None:
        log_entry = self.db.add_log(job_id, stage, message, level=level)
        job = self.db.update_job(job_id, stage=stage, progress=progress, status=status, **extra_fields)
        self.bus.publish("job_log", log_entry)
        if job:
            self.bus.publish("job_update", job)
        return job

    async def _worker_loop(self) -> None:
        while self._running:
            try:
                job_id = await self.queue.get()
            except asyncio.CancelledError:
                break
            try:
                await self._process_job(job_id)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                err_text = str(exc)[:600]
                self.db.add_log(job_id, "error", f"İşlem hatası: {err_text}", level="error")
                job = self.db.update_job(
                    job_id,
                    status="failed",
                    error_message=err_text,
                )
                if job:
                    self.bus.publish("job_update", job)
            finally:
                self.queue.task_done()

    async def _process_job(self, job_id: str) -> None:
        job = self.db.get_job(job_id)
        if not job:
            return
        source_path = Path(job["source_path"])
        if not source_path.is_file():
            raise RuntimeError("Kaynak video dosyası diskte bulunamadı.")

        work_dir = config.WORK_DIR / job_id
        frames_dir = work_dir / "frames"
        output_dir = config.OUTPUTS_DIR / job_id
        for d in (work_dir, frames_dir, output_dir):
            d.mkdir(parents=True, exist_ok=True)

        # Stage 1: Upload verification & thumbnail
        self._emit_stage(job_id, "upload", 5, "Kaynak video doğrulanıyor ve kapak görseli çıkarılıyor...")
        source_meta = await probe_media(source_path)
        source_thumb = config.UPLOADS_DIR / f"{job_id}_thumb.jpg"
        thumb_seek = min(1.0, max(0.0, source_meta["duration_sec"] * 0.2))
        rc, _, _ = await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-ss",
                f"{thumb_seek:.2f}",
                "-i",
                str(source_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=640:-2",
                str(source_thumb),
            ],
            timeout_sec=30.0,
        )
        thumb_val = str(source_thumb) if (rc == 0 and source_thumb.is_file()) else ""
        self._emit_stage(
            job_id,
            "upload",
            12,
            f"Video doğrulandı: {source_meta['width']}x{source_meta['height']}, {source_meta['duration_sec']}sn, {source_meta['fps']} FPS.",
            source_meta=source_meta,
            source_thumb=thumb_val,
        )

        # Stage 2: Frame & pacing inspection
        self._emit_stage(job_id, "inspect", 20, "Sahne kesimleri, görsel ritim ve renk paleti çıkarılıyor...")
        dur = max(float(source_meta.get("duration_sec") or 4.0), 1.0)
        # Extract up to 6 evenly spaced keyframes using relative output path inside work_dir
        interval = max(dur / 6.0, 0.5)
        await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-i",
                str(source_path),
                "-vf",
                f"fps=1/{interval:.3f},scale=640:-2",
                "-frames:v",
                "6",
                "frames/frame_%02d.jpg",
            ],
            cwd=work_dir,
            timeout_sec=60.0,
        )
        frame_files = sorted(frames_dir.glob("frame_*.jpg"))
        if not frame_files and thumb_val:
            fallback_f = frames_dir / "frame_01.jpg"
            shutil.copyfile(source_thumb, fallback_f)
            frame_files = [fallback_f]

        # Scene cut detection via ffmpeg showinfo on scene filter
        _, _, sc_stderr = await _run_proc(
            [
                "ffmpeg",
                "-i",
                str(source_path),
                "-vf",
                "select='gt(scene,0.35)',showinfo",
                "-f",
                "null",
                "-",
            ],
            cwd=work_dir,
            timeout_sec=60.0,
        )
        cuts_count = len(re.findall(r"pts_time:", sc_stderr))
        palette = _extract_palette(frame_files)
        tech_meta = {
            **source_meta,
            "cuts_count": cuts_count,
            "cuts_per_min": round((cuts_count / dur) * 60.0, 1),
            "palette": palette,
        }
        self._emit_stage(
            job_id,
            "inspect",
            30,
            f"{len(frame_files)} anahtar kare ve {cuts_count} sahne geçişi tespit edildi. Renk paleti: {', '.join(palette[:3])}.",
            source_meta=tech_meta,
        )

        # Stage 3: Viral Logic Decode (Gemini multimodal required in production; local allowed only in test mode)
        api_key = (self.db.get_setting("gemini_api_key", "") or "").strip()
        model = self.db.get_setting("gemini_model", config.DEFAULT_GEMINI_MODEL) or config.DEFAULT_GEMINI_MODEL
        use_ai_images = self.db.get_setting("use_ai_images", "true") == "true"
        video_engine = (self.db.get_setting("video_engine", "auto") or "auto").strip()
        veo_model = (self.db.get_setting("veo_model", "veo-2.0-generate-001") or "veo-2.0-generate-001").strip()
        allow_local = os.getenv("VIRAL_TEST_ALLOW_LOCAL") == "1"

        analysis: dict[str, Any]
        if api_key:
            self._emit_stage(
                job_id,
                "viral_decode",
                38,
                f"Video Gemini ({model}) multimodal motoruna yüklenip izleniyor...",
            )
            uploaded_name = ""
            try:
                mime_type = mimetypes.guess_type(str(source_path))[0] or "video/mp4"
                file_info = await gemini_client.upload_video_file(
                    api_key, source_path, mime_type=mime_type, display_name=job["source_filename"]
                )
                uploaded_name = file_info.get("name", "")
                file_uri = file_info.get("uri", "")
                analysis = await gemini_client.analyze_video(
                    api_key, file_uri, mime_type, model, tech_meta
                )
                analysis["palette"] = palette
                analysis["cuts_count"] = cuts_count
                analysis["cuts_per_min"] = tech_meta["cuts_per_min"]
                domain_lbl = analysis.get("domain_topic") or "-"
                subj_lbl = analysis.get("exact_subject") or "-"
                self._emit_stage(
                    job_id,
                    "viral_decode",
                    48,
                    f"Referans izlendi · Konu: {domain_lbl} ({subj_lbl}).",
                    analysis=analysis,
                )
            finally:
                if uploaded_name:
                    await gemini_client.delete_uploaded_file(api_key, uploaded_name)
        elif allow_local:
            self._emit_stage(
                job_id,
                "viral_decode",
                38,
                "Yerel test analiz profili çıkarılıyor...",
            )
            analysis = _build_local_analysis(source_meta, cuts_count, palette)
            self._emit_stage(
                job_id,
                "viral_decode",
                48,
                "Yerel viral analiz profili oluşturuldu.",
                analysis=analysis,
            )
        else:
            analysis = {
                "engine": "none",
                "palette": palette,
                "cuts_count": cuts_count,
                "cuts_per_min": tech_meta["cuts_per_min"],
                "summary": "Referans videonun konusunu ve görsellerini izleyip benzer ama özgün yeni videolar üretmek için Gemini API anahtarı gerekiyor.",
            }
            self._emit_stage(
                job_id,
                "viral_decode",
                35,
                "Gemini API anahtarı tanımlı değil! Rastgele alakasız video üretilmemesi için işlem duraklatıldı. Ayarlar'dan Gemini API anahtarı girip 'Yeniden Üret'e basın.",
                status="needs_api_key",
                level="warn",
                analysis=analysis,
            )
            return

        if job.get("mode") == "analyze_only":
            self._emit_stage(
                job_id,
                "viral_decode",
                50,
                "Analiz tamamlandı. 'Sadece Analiz' modu seçildiği için üretim aşaması kullanıcı onayını bekliyor.",
                status="awaiting_generation",
            )
            return

        # Stage 4: Original, reference-grounded, non-repeating script generation
        language = job.get("language") or config.DEFAULT_LANGUAGE
        aspect_ratio = job.get("aspect_ratio") or config.DEFAULT_ASPECT_RATIO
        user_prompt = job.get("user_prompt") or ""

        self._emit_stage(
            job_id,
            "script",
            54,
            "Önceki videolar kontrol edilerek referansla aynı alanda ama tekrar etmeyen özgün senaryo yazılıyor...",
        )
        if api_key and analysis.get("engine") == "gemini":
            previous_concepts = self.db.get_recent_concepts(exclude_job_id=job_id, limit=30)
            script = await gemini_client.generate_viral_script(
                api_key,
                model,
                analysis,
                user_prompt,
                language,
                aspect_ratio,
                previous_concepts=previous_concepts,
            )
        else:
            script = _build_local_script(analysis, user_prompt, language, palette)

        scenes = script.get("scenes") or []
        new_title = script.get("title") or job["title"]
        sub_topic = script.get("sub_topic") or ""
        topic_msg = f" Seçilen yeni alt konu: {sub_topic}." if sub_topic else ""
        self._emit_stage(
            job_id,
            "script",
            62,
            f"'{new_title}' için {len(scenes)} sahnelik özgün senaryo hazır.{topic_msg}",
            title=new_title,
            script=script,
        )

        # Stage 5: Voiceover & Scene Visuals (or Veo AI Video)
        self._emit_stage(job_id, "assets", 72, "Sahne seslendirmeleri ve referans stile uygun görseller üretiliyor...")
        width, height = (1080, 1920) if aspect_ratio == "9:16" else (1920, 1080)
        voice = job.get("voice") or config.DEFAULT_VOICE

        scene_clips: list[tuple[Path, Path, float, str]] = []
        tts_used_count = 0
        ai_img_count = 0
        allow_tts = True

        # Generate voiceovers for all scenes first (shared by both Veo and Image pipelines)
        audio_entries: list[tuple[Path, float, str, dict[str, Any]]] = []
        for idx, sc in enumerate(scenes):
            narration = str(sc.get("narration") or "").strip() or "Bu detayı mutlaka izle."
            audio_file = work_dir / f"voice_{idx}.mp3"
            dur_sec, used_tts = await _synthesize_tts_or_fallback(
                narration, voice, audio_file, work_dir, allow_tts=allow_tts
            )
            if used_tts:
                tts_used_count += 1
            else:
                allow_tts = False
            audio_entries.append((audio_file, dur_sec, narration, sc))

        veo_video_path = work_dir / "veo_raw.mp4"
        used_veo = False
        veo_prompt = str(script.get("veo_video_prompt") or "").strip()
        if api_key and video_engine in ("auto", "veo") and veo_prompt:
            self.db.add_log(
                job_id,
                "assets",
                f"Veo ({veo_model}) ile hareketli AI video üretimi deneniyor...",
            )
            ok_veo, veo_msg = await gemini_client.generate_veo_video(
                api_key, veo_prompt, aspect_ratio, veo_video_path, model=veo_model
            )
            if ok_veo and veo_video_path.is_file() and veo_video_path.stat().st_size > 10_000:
                used_veo = True
                self.db.add_log(job_id, "assets", "Veo AI hareketli video başarıyla üretildi!")
            elif video_engine == "veo":
                raise RuntimeError(f"Veo video üretimi başarısız oldu: {veo_msg}")
            else:
                self.db.add_log(
                    job_id,
                    "assets",
                    f"Veo kullanılamadı ({veo_msg}); Gemini AI sahne görsellerine geçiliyor.",
                    level="warn",
                )

        if used_veo:
            self._emit_stage(
                job_id,
                "assets",
                82,
                f"Veo AI videosu ve {len(audio_entries)} seslendirme hazır (TTS: {tts_used_count}/{len(audio_entries)}).",
            )
            self._emit_stage(job_id, "compose", 90, "Veo AI videosu seslendirme ve altyazılarla birleştiriliyor...")
            audio_concat_txt = work_dir / "audio_concat.txt"
            audio_concat_txt.write_text(
                "\n".join(f"file '{af.name}'" for af, _, _, _ in audio_entries) + "\n",
                encoding="utf-8",
            )
            merged_audio = work_dir / "merged_voice.mp3"
            rc, _, err = await _run_proc(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    audio_concat_txt.name,
                    "-c:a",
                    "libmp3lame",
                    "-q:a",
                    "3",
                    merged_audio.name,
                ],
                cwd=work_dir,
                timeout_sec=60.0,
            )
            if rc != 0:
                raise RuntimeError(f"Ses birleştirme hatası: {err[-300:]}")

            timings: list[tuple[float, float, str]] = []
            cursor = 0.0
            for _, dur_sec, narration, _ in audio_entries:
                timings.append((cursor, cursor + dur_sec, narration))
                cursor += dur_sec
            total_dur = max(cursor, 2.0)

            ass_file = work_dir / "subs.ass"
            _write_ass_subtitles(ass_file, width, height, timings)
            final_local = work_dir / "final_viral.mp4"
            vf_chain = (
                f"scale={width}:{height}:force_original_aspect_ratio=increase,"
                f"crop={width}:{height},ass={ass_file.name},format=yuv420p"
            )
            rc, _, err = await _run_proc(
                [
                    "ffmpeg",
                    "-y",
                    "-stream_loop",
                    "-1",
                    "-i",
                    veo_video_path.name,
                    "-i",
                    merged_audio.name,
                    "-t",
                    f"{total_dur:.2f}",
                    "-vf",
                    vf_chain,
                    "-map",
                    "0:v:0",
                    "-map",
                    "1:a:0",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    "19",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    final_local.name,
                ],
                cwd=work_dir,
                timeout_sec=180.0,
            )
            if rc != 0:
                raise RuntimeError(f"Veo video birleştirme hatası: {err[-400:]}")
        else:
            for idx, (audio_file, dur_sec, narration, sc) in enumerate(audio_entries):
                caption = str(sc.get("on_screen_caption") or narration[:28]).strip()
                visual_prompt = str(sc.get("visual_prompt") or caption)
                accent_color = str(sc.get("accent_color") or palette[idx % len(palette)])

                img_file = work_dir / f"scene_{idx}.png"
                got_ai_img = False
                if api_key and use_ai_images:
                    got_ai_img = await gemini_client.generate_scene_image(
                        api_key, visual_prompt, aspect_ratio, img_file
                    )
                    if got_ai_img and img_file.is_file():
                        try:
                            _fit_image_to_canvas(img_file, width, height)
                            ai_img_count += 1
                        except Exception:
                            got_ai_img = False

                if not got_ai_img:
                    ref_f = frame_files[idx % len(frame_files)] if frame_files else None
                    _render_pillow_scene(
                        img_file,
                        width=width,
                        height=height,
                        scene_idx=idx,
                        total_scenes=len(scenes),
                        caption=caption,
                        title=new_title,
                        accent_hex=accent_color,
                        ref_frame=ref_f,
                    )

                scene_clips.append((img_file, audio_file, dur_sec, narration))

            self._emit_stage(
                job_id,
                "assets",
                82,
                f"{len(scene_clips)} sahne materyali hazır (TTS seslendirme: {tts_used_count}/{len(scene_clips)}, AI görsel: {ai_img_count}/{len(scene_clips)}).",
            )

            # Stage 6: FFmpeg Composition, Motion, Subtitles & Encoding
            self._emit_stage(job_id, "compose", 90, "Sahneler canlandırılıyor, dinamik altyazılar yakılıyor ve MP4 render alınıyor...")
            segment_files: list[Path] = []
            timings = []
            cursor = 0.0

            for idx, (img_file, audio_file, dur_sec, narration) in enumerate(scene_clips):
                seg_file = work_dir / f"seg_{idx}.mp4"
                frames_cnt = max(25, int(math.ceil(dur_sec * 30)))
                zoom_expr = (
                    "zoompan=z='min(zoom+0.0012,1.12)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
                    f"d={frames_cnt}:s={width}x{height}:fps=30"
                )
                cmd = [
                    "ffmpeg",
                    "-y",
                    "-i",
                    img_file.name,
                    "-i",
                    audio_file.name,
                    "-vf",
                    f"{zoom_expr},format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-ar",
                    "44100",
                    "-ac",
                    "2",
                    "-t",
                    f"{dur_sec:.2f}",
                    "-shortest",
                    seg_file.name,
                ]
                rc, _, err = await _run_proc(cmd, cwd=work_dir, timeout_sec=120.0)
                if rc != 0:
                    raise RuntimeError(f"Sahne {idx + 1} render hatası: {err[-400:]}")
                seg_meta = await probe_media(seg_file)
                real_dur = max(float(seg_meta.get("duration_sec") or dur_sec), 0.5)
                timings.append((cursor, cursor + real_dur, narration))
                cursor += real_dur
                segment_files.append(seg_file)

            concat_txt = work_dir / "concat.txt"
            concat_txt.write_text(
                "\n".join(f"file '{seg.name}'" for seg in segment_files) + "\n",
                encoding="utf-8",
            )
            merged_mp4 = work_dir / "merged.mp4"
            rc, _, err = await _run_proc(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    concat_txt.name,
                    "-c",
                    "copy",
                    merged_mp4.name,
                ],
                cwd=work_dir,
                timeout_sec=90.0,
            )
            if rc != 0:
                raise RuntimeError(f"Video birleştirme hatası: {err[-400:]}")

            ass_file = work_dir / "subs.ass"
            _write_ass_subtitles(ass_file, width, height, timings)

            final_local = work_dir / "final_viral.mp4"
            rc, _, err = await _run_proc(
                [
                    "ffmpeg",
                    "-y",
                    "-i",
                    merged_mp4.name,
                    "-vf",
                    f"ass={ass_file.name},format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "medium",
                    "-crf",
                    "19",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "192k",
                    "-movflags",
                    "+faststart",
                    final_local.name,
                ],
                cwd=work_dir,
                timeout_sec=180.0,
            )
            if rc != 0:
                raise RuntimeError(f"Altyazı yakma/son render hatası: {err[-400:]}")

        final_output = output_dir / "viral_output.mp4"
        shutil.move(str(final_local), str(final_output))

        out_thumb = output_dir / "output_thumb.jpg"
        await _run_proc(
            [
                "ffmpeg",
                "-y",
                "-ss",
                "0.6",
                "-i",
                final_output.name,
                "-frames:v",
                "1",
                "-vf",
                "scale=640:-2",
                out_thumb.name,
            ],
            cwd=output_dir,
            timeout_sec=30.0,
        )
        output_meta = await probe_media(final_output)

        # Stage 7: Ready!
        self._emit_stage(
            job_id,
            "ready",
            100,
            f"Özgün viral video başarıyla üretildi ({output_meta['duration_sec']}sn, {output_meta['width']}x{output_meta['height']}). İzlemeye ve indirmeye hazır!",
            status="completed",
            output_path=str(final_output),
            output_thumb=str(out_thumb) if out_thumb.is_file() else "",
            output_meta=output_meta,
            completed_at=utc_now_iso(),
        )
