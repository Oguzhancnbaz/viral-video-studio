"""Async Google Gemini REST API client for multimodal video analysis and generation."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
from typing import Any

import aiohttp

BASE_URL = "https://generativelanguage.googleapis.com"


class GeminiError(RuntimeError):
    """Raised when a Gemini API call fails."""


def _extract_text_from_response(data: dict[str, Any]) -> str:
    candidates = data.get("candidates") or []
    if not candidates:
        raise GeminiError("Gemini yanıtında aday içerik bulunamadı.")
    parts = candidates[0].get("content", {}).get("parts", [])
    chunks = [p.get("text", "") for p in parts if isinstance(p, dict) and p.get("text")]
    text = "".join(chunks).strip()
    if not text:
        raise GeminiError("Gemini metin çıktısı boş döndü.")
    return text


def _parse_json_relaxed(raw: str) -> dict[str, Any]:
    cleaned = raw.strip()
    if cleaned.startswith("```"):
        lines = cleaned.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        cleaned = "\n".join(lines).strip()
    return json.loads(cleaned)


async def test_api_key(api_key: str) -> tuple[bool, str]:
    """Validate a Gemini API key via GET /v1beta/models."""
    key = api_key.strip()
    if not key:
        return False, "API anahtarı boş olamaz."
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.get(
                f"{BASE_URL}/v1beta/models",
                params={"pageSize": "5", "key": key},
            ) as resp:
                body = await resp.json(content_type=None)
                if resp.status == 200:
                    models = [m.get("name", "") for m in body.get("models", [])]
                    return True, f"Bağlantı başarılı ({len(models)} örnek model doğrulandı)."
                msg = body.get("error", {}).get("message") or f"HTTP {resp.status}"
                return False, f"Doğrulama başarısız: {msg}"
        except Exception as exc:
            return False, f"Bağlantı hatası: {exc}"


async def upload_video_file(
    api_key: str,
    file_path: str | Path,
    mime_type: str = "video/mp4",
    display_name: str = "reference-video",
) -> dict[str, Any]:
    """Upload a video via Gemini resumable Files API and wait until ACTIVE."""
    path = Path(file_path)
    num_bytes = path.stat().st_size
    timeout = aiohttp.ClientTimeout(total=300)

    async with aiohttp.ClientSession(timeout=timeout) as session:
        init_headers = {
            "X-Goog-Upload-Protocol": "resumable",
            "X-Goog-Upload-Command": "start",
            "X-Goog-Upload-Header-Content-Length": str(num_bytes),
            "X-Goog-Upload-Header-Content-Type": mime_type,
            "Content-Type": "application/json",
        }
        async with session.post(
            f"{BASE_URL}/upload/v1beta/files",
            params={"key": api_key},
            headers=init_headers,
            json={"file": {"display_name": display_name}},
        ) as init_resp:
            if init_resp.status not in (200, 201):
                err = await init_resp.text()
                raise GeminiError(f"Dosya yükleme başlatılamadı ({init_resp.status}): {err[:300]}")
            upload_url = init_resp.headers.get("X-Goog-Upload-URL")
            if not upload_url:
                raise GeminiError("Gemini upload URL başlığı alınamadı.")

        with path.open("rb") as fh:
            upload_headers = {
                "Content-Length": str(num_bytes),
                "X-Goog-Upload-Offset": "0",
                "X-Goog-Upload-Command": "upload, finalize",
            }
            async with session.post(upload_url, headers=upload_headers, data=fh) as up_resp:
                if up_resp.status not in (200, 201):
                    err = await up_resp.text()
                    raise GeminiError(f"Video Gemini'ye yüklenemedi ({up_resp.status}): {err[:300]}")
                payload = await up_resp.json(content_type=None)

        file_info = payload.get("file", payload)
        file_name = file_info.get("name", "")
        if not file_name:
            raise GeminiError("Gemini dosya adı döndürmedi.")

        deadline = asyncio.get_running_loop().time() + 180.0
        while True:
            state = file_info.get("state", "ACTIVE")
            if state == "ACTIVE":
                return file_info
            if state == "FAILED":
                raise GeminiError("Gemini video dosyası işlenemedi (state=FAILED).")
            if asyncio.get_running_loop().time() >= deadline:
                raise GeminiError("Gemini video işleme zaman aşımına uğradı (180s).")
            await asyncio.sleep(2.5)
            async with session.get(
                f"{BASE_URL}/v1beta/{file_name}",
                params={"key": api_key},
            ) as poll_resp:
                if poll_resp.status == 200:
                    file_info = await poll_resp.json(content_type=None)


async def delete_uploaded_file(api_key: str, file_name: str) -> None:
    """Best-effort cleanup of temporary uploaded Gemini file."""
    if not api_key or not file_name:
        return
    timeout = aiohttp.ClientTimeout(total=15)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        try:
            async with session.delete(
                f"{BASE_URL}/v1beta/{file_name}",
                params={"key": api_key},
            ):
                pass
        except Exception:
            pass


async def analyze_video(
    api_key: str,
    file_uri: str,
    mime_type: str,
    model: str,
    tech_meta: dict[str, Any],
) -> dict[str, Any]:
    """Watch the uploaded reference video with Gemini and extract its topic, visual format, and viral formula."""
    prompt = (
        "Sen bir viral kısa video stratejisti ve görsel yönetmensin. Bu referans videoyu baştan sona dikkatlice izle "
        "(hem ekranda tam olarak ne olduğunu, görsel tarzını, renkleri/grafikleri hem de izleyici psikolojisini analiz et).\n"
        f"Teknik bilgiler: süre={tech_meta.get('duration_sec')}sn, çözünürlük={tech_meta.get('width')}x{tech_meta.get('height')}, "
        f"kesim hızı={tech_meta.get('cuts_per_min')} kesim/dk.\n\n"
        "Aşağıdaki JSON şemasına tam uyan Türkçe bir analiz döndür:\n"
        "{\n"
        '  "domain_topic": "Videonun ait olduğu ana alan/niş (örn: Boks kafa hareketi ve refleks antrenmanı, Evde hızlı kahve tarifi vb.)",\n'
        '  "exact_subject": "Referans videoda tam olarak yapılan spesifik egzersiz/konu/olay (örn: Yeşil çemberi takip ederek 360 derece boks slip ve bob-weave kafa hareketi)",\n'
        '  "visual_format": "Videonun görsel biçimi ve sahne tasarımı (örn: Siyah stüdyo arka planda kırmızı eldivenli 3D gri manken figür + yeşil/beyaz hedef çemberi takibi)",\n'
        '  "audio_style": "Müzik, vuruş/ritim veya seslendirme tarzı",\n'
        '  "hook_strategy": "İlk 3 saniyede dikkati nasıl yakaladığı",\n'
        '  "viral_formula": "Videonun paylaşım, tekrar izleme ve kaydetme formülü",\n'
        '  "pacing_style": "Kurgu temposu ve hareket/sahne ritmi",\n'
        '  "visual_style": "Renk, kadraj, ışık, grafik/yazı estetik dili",\n'
        '  "target_emotion": "Tetiklenen ana duygu (challenge, merak, şaşkınlık vb.)",\n'
        '  "summary": "Videonun kısa ve net özeti",\n'
        '  "recommended_structure": "Aynı nişte ama FARKLI bir alt konuyla üretilecek yeni videonun 4-5 sahnelik yapısı",\n'
        '  "language": "tr"\n'
        "}"
    )
    body = {
        "contents": [
            {
                "role": "user",
                "parts": [
                    {"fileData": {"mimeType": mime_type, "fileUri": file_uri}},
                    {"text": prompt},
                ],
            }
        ],
        "generationConfig": {
            "temperature": 0.35,
            "responseMimeType": "application/json",
        },
    }
    timeout = aiohttp.ClientTimeout(total=120)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            f"{BASE_URL}/v1beta/models/{model}:generateContent",
            params={"key": api_key},
            json=body,
        ) as resp:
            payload = await resp.json(content_type=None)
            if resp.status != 200:
                msg = payload.get("error", {}).get("message") or f"HTTP {resp.status}"
                raise GeminiError(f"Video analizi hatası: {msg}")
            text = _extract_text_from_response(payload)
            result = _parse_json_relaxed(text)
            result["engine"] = "gemini"
            result["model"] = model
            return result


async def generate_viral_script(
    api_key: str,
    model: str,
    analysis: dict[str, Any],
    user_prompt: str,
    language: str,
    aspect_ratio: str,
    previous_concepts: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """Generate an original, non-repeating viral video script in the SAME domain & visual style."""
    lang_label = "Türkçe" if language == "tr" else "English"
    topic_note = user_prompt.strip() or (
        "Kullanıcı ekstra konu yazmadı; referans videoyla AYNI niş ve görsel tarzda ama FARKLI bir egzersiz/alt konu/senaryo seç."
    )
    prior_list = previous_concepts or []

    prompt = (
        f"Aşağıdaki referans video analizini temel alarak {aspect_ratio} formatında yeni, özgün ve birbirini TEKRARLAMAYAN "
        "bir kısa video konsepti ve senaryosu yaz.\n\n"
        f"Dil: {lang_label}\n"
        f"Referans Ana Alan / Niş (domain_topic): {analysis.get('domain_topic', '')}\n"
        f"Referanstaki Tam İçerik (exact_subject): {analysis.get('exact_subject', '')}\n"
        f"Referans Görsel Format (visual_format): {analysis.get('visual_format', '')}\n"
        f"Kullanıcı Ek Yönlendirmesi: {topic_note}\n"
        f"Tüm Analiz: {json.dumps(analysis, ensure_ascii=False)}\n\n"
        f"ÖNCEKİ ÜRETİLENLER (ASLA TEKRARLAMA — aynı alt konuyu, aynı başlığı veya aynı egzersizi bir daha seçme):\n"
        f"{json.dumps(prior_list, ensure_ascii=False)}\n\n"
        "KESİN KURALLAR:\n"
        "1. AYNI NİŞ VE AYNI GÖRSEL DİL: Üretilecek video mutlaka referans videonun 'domain_topic' alanında ve 'visual_format' görsel estetiğinde olmalı. ASLA alakasız genel konulara (algoritma, sosyal medya tüyoları vb.) sapma.\n"
        "2. TEKRAR YOK: Hem referanstaki 'exact_subject'ten hem de ÖNCEKİ ÜRETİLENLER listesindeki tüm konulardan FARKLI, taze bir alt konu/varyasyon seç (örneğin referans boks çember kafa kaçışı ise; sen boks çift kroşe-slip kombinasyonu, hız refleks çizgisi takibi, sağ-sol omuz feint drill'i vb. farklı bir boks drili üret).\n"
        "3. Tam 4 veya 5 vurucu sahne üret. İlk sahne 2-3 saniyelik güçlü bir kanca/meydan okuma olsun.\n"
        "4. Her sahnede: 'narration' (8-16 kelime, doğal konuşma dili), 'on_screen_caption' (ekranda büyük yazılacak 3-5 kelime), "
        "'visual_prompt' (referans videonun visual_format stilini birebir koruyan İngilizce sahne görseli tarifi, metin/yazı olmasın) ve 'accent_color' (hex) olsun.\n"
        "5. 'veo_video_prompt': Referans videonun visual_format stilinde, yeni seçtiğin 'sub_topic' aksiyonunu sergileyen 8 saniyelik akıcı, tek parça İngilizce AI video üretim promptu yaz.\n\n"
        "Sadece aşağıdaki JSON şemasını döndür:\n"
        "{\n"
        '  "title": "Video başlığı",\n'
        '  "sub_topic": "Seçilen yeni ve özgün alt konu / drill",\n'
        '  "hook_text": "İlk kanca cümlesi",\n'
        '  "cta": "Son harekete geçirici mesaj",\n'
        '  "hashtags": ["#etiket1", "#etiket2"],\n'
        '  "veo_video_prompt": "Detailed English video generation prompt preserving exact reference visual style with the new sub-topic action, no text overlays",\n'
        '  "scenes": [\n'
        "    {\n"
        '      "narration": "Seslendirme cümlesi",\n'
        '      "on_screen_caption": "EKRAN METNİ",\n'
        '      "visual_prompt": "English scene visual prompt matching reference visual_format, no text",\n'
        '      "accent_color": "#6366F1"\n'
        "    }\n"
        "  ]\n"
        "}"
    )
    body = {
        "contents": [{"role": "user", "parts": [{"text": prompt}]}],
        "generationConfig": {
            "temperature": 0.9,
            "responseMimeType": "application/json",
        },
    }
    timeout = aiohttp.ClientTimeout(total=90)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(
            f"{BASE_URL}/v1beta/models/{model}:generateContent",
            params={"key": api_key},
            json=body,
        ) as resp:
            payload = await resp.json(content_type=None)
            if resp.status != 200:
                msg = payload.get("error", {}).get("message") or f"HTTP {resp.status}"
                raise GeminiError(f"Senaryo üretimi hatası: {msg}")
            text = _extract_text_from_response(payload)
            script = _parse_json_relaxed(text)
            scenes = script.get("scenes") or []
            if not scenes:
                raise GeminiError("Senaryo sahne listesi boş döndü.")
            script["engine"] = "gemini"
            return script


async def generate_scene_image(
    api_key: str,
    prompt: str,
    aspect_ratio: str,
    out_path: str | Path,
) -> bool:
    """Attempt AI scene artwork via Gemini image model or Imagen 3; return False to fall back gracefully."""
    if not api_key:
        return False
    model = os.getenv("GEMINI_IMAGE_MODEL", "gemini-2.5-flash-image")
    ratio_hint = "vertical 9:16 portrait composition" if aspect_ratio == "9:16" else "wide 16:9 cinematic composition"
    full_prompt = f"{prompt}. {ratio_hint}, ultra crisp modern visual, moody studio lighting, no text, no watermark."
    body = {
        "contents": [{"role": "user", "parts": [{"text": full_prompt}]}],
        "generationConfig": {
            "responseModalities": ["IMAGE"],
        },
    }
    timeout = aiohttp.ClientTimeout(total=45)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{BASE_URL}/v1beta/models/{model}:generateContent",
                params={"key": api_key},
                json=body,
            ) as resp:
                if resp.status == 200:
                    payload = await resp.json(content_type=None)
                    candidates = payload.get("candidates") or []
                    for cand in candidates:
                        for part in cand.get("content", {}).get("parts", []):
                            inline = part.get("inlineData") or part.get("inline_data")
                            if inline and inline.get("data"):
                                Path(out_path).write_bytes(base64.b64decode(inline["data"]))
                                return True

            # Secondary attempt: Imagen 3 predict endpoint
            imagen_model = os.getenv("IMAGEN_MODEL", "imagen-3.0-generate-002")
            imagen_body = {
                "instances": [{"prompt": full_prompt}],
                "parameters": {"sampleCount": 1, "aspectRatio": aspect_ratio},
            }
            async with session.post(
                f"{BASE_URL}/v1beta/models/{imagen_model}:predict",
                params={"key": api_key},
                json=imagen_body,
            ) as im_resp:
                if im_resp.status == 200:
                    im_payload = await im_resp.json(content_type=None)
                    preds = im_payload.get("predictions") or []
                    for pred in preds:
                        b64 = pred.get("bytesBase64Encoded")
                        if b64:
                            Path(out_path).write_bytes(base64.b64decode(b64))
                            return True
    except Exception:
        return False
    return False


async def generate_veo_video(
    api_key: str,
    prompt: str,
    aspect_ratio: str,
    out_path: str | Path,
    model: str = "veo-2.0-generate-001",
) -> tuple[bool, str]:
    """Generate a motion AI video clip via Gemini Veo predictLongRunning API."""
    if not api_key or not prompt.strip():
        return False, "API anahtarı veya video promptu eksik."

    body = {
        "instances": [{"prompt": prompt.strip()}],
        "parameters": {"aspectRatio": aspect_ratio, "sampleCount": 1},
    }
    timeout = aiohttp.ClientTimeout(total=240)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(
                f"{BASE_URL}/v1beta/models/{model}:predictLongRunning",
                params={"key": api_key},
                json=body,
            ) as init_resp:
                payload = await init_resp.json(content_type=None)
                if init_resp.status not in (200, 201):
                    msg = payload.get("error", {}).get("message") or f"HTTP {init_resp.status}"
                    return False, f"Veo başlatılamadı ({msg})"
                op_name = payload.get("name", "")
                if not op_name:
                    return False, "Veo işlem kimliği (operation name) döndürmedi."

            deadline = asyncio.get_running_loop().time() + 180.0
            op_data: dict[str, Any] = payload
            while not op_data.get("done"):
                if asyncio.get_running_loop().time() >= deadline:
                    return False, "Veo video üretimi zaman aşımına uğradı (180s)."
                await asyncio.sleep(5.0)
                async with session.get(
                    f"{BASE_URL}/v1beta/{op_name}",
                    params={"key": api_key},
                ) as poll_resp:
                    if poll_resp.status == 200:
                        op_data = await poll_resp.json(content_type=None)

            if op_data.get("error"):
                err_msg = op_data["error"].get("message") or str(op_data["error"])
                return False, f"Veo hatası: {err_msg}"

            resp_obj = op_data.get("response", {})
            samples = (
                resp_obj.get("generateVideoResponse", {}).get("generatedSamples")
                or resp_obj.get("generatedSamples")
                or []
            )
            if not samples:
                return False, "Veo yanıtında video örneği bulunamadı."
            vid_obj = samples[0].get("video", samples[0])
            uri = vid_obj.get("uri", "")
            b64_bytes = vid_obj.get("bytesBase64Encoded")
            if b64_bytes:
                Path(out_path).write_bytes(base64.b64decode(b64_bytes))
                return True, "Veo video üretildi."
            if not uri:
                return False, "Veo video indirme bağlantısı bulunamadı."

            async with session.get(uri, headers={"x-goog-api-key": api_key}) as dl_resp:
                if dl_resp.status != 200:
                    return False, f"Veo videosu indirilemedi (HTTP {dl_resp.status})"
                Path(out_path).write_bytes(await dl_resp.read())
                return True, "Veo video üretildi."
    except Exception as exc:
        return False, f"Veo istisnası: {exc}"
