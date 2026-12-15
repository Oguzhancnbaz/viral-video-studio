# Viral Video Stüdyosu

Referans videoları izleyip analiz eden, aynı alan/niş ve görsel dilde ama **kendini tekrarlamayan** özgün kısa videolar üreten; şifreli, canlı takipli (SSE) ve yeniden başlatma korumalı web paneli otomasyonu.

## Özellikler

- **Şifreli Panel & Kalıcı Oturum (`auth.py`, `db.py`):** `scrypt` tuzlu şifre hashleme, 30 günlük SQLite oturum çerezi (`vp_session`) ve hatalı giriş hız sınırlaması.
- **Canlı 7 Aşamalı Üretim Hattı (`pipeline.py`, `events.py`):**
  1. `upload` — Video doğrulama ve kapak karesi çıkarma
  2. `inspect` — Sahne geçiş hızı, anahtar kare ve renk paleti analizi
  3. `viral_decode` — Gemini Multimodal (`gemini-2.5-flash` / `gemini-2.5-pro`) ile videoyu izleyip konu, görsel format ve viral kanca formülünü çözme
  4. `script` — SQLite'taki son 30 üretimi kontrol ederek aynı alanda ama tekrar etmeyen özgün senaryo + sahne planı üretimi
  5. `assets` — Edge-TTS seslendirme + Veo AI hareketli video (`veo-2.0-generate-001` / `veo-3.0-generate-preview`) veya Gemini/Imagen AI sahne görselleri
  6. `compose` — FFmpeg ile hareketli kurgu, dinamik `.ass` viral altyazı yakma ve H.264/AAC MP4 render
  7. `ready` — Panel içi Range (`206`) akış oynatıcısı ve tek tıkla MP4 indirme
- **Tek Tıkla Yeni Varyasyon (`POST /api/jobs/{id}/variation`):** Aynı referans videodan birbirini tekrarlamayan yeni alt konularla ardışık videolar üretir.
- **Çökme & Yeniden Başlatma Koruması (`watchdog.py`, `scripts/`):** Tekil örnek kilitli (`127.0.0.1:18766`) watchdog servisi sunucuyu izler ve çökmelerde otomatik yeniden başlatır; Windows Başlangıç `.vbs` + `HKCU\...\Run` kaydı ile yeniden başlatma sonrasında panel otomatik açılır.

## Gereksinimler

- **Python** 3.11+ (`python` ve `pythonw` PATH'te olmalı)
- **FFmpeg** ve **FFprobe** (`ffmpeg` ve `ffprobe` PATH'te olmalı)
- **Gemini API Anahtarı** ([Google AI Studio](https://aistudio.google.com/apikey)) — Paneldeki **Ayarlar** menüsünden veya `.env` dosyasından tanımlanabilir.

## Kurulum ve Çalıştırma

```powershell
# 1. Bağımlılıkları yükleyin
pip install -r requirements.txt

# 2. (İsteğe bağlı) Ortam değişkenlerini ayarlayın
copy .env.example .env

# 3. Sunucuyu watchdog ile başlatın
python watchdog.py
```

Panel varsayılan olarak **`http://localhost:8765`** adresinde açılır. İlk çalıştırmada otomatik oluşturulan başlangıç şifresi `data/initial_password.txt` dosyasına yazılır (Ayarlar'dan değiştirilebilir).

## Windows Otomatik Başlatma

Bilgisayar yeniden başlatıldığında panelin arka planda sessizce açılması için:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\install_autostart.ps1
```

Durdurmak için:

```powershell
powershell -ExecutionPolicy Bypass -File scripts\stop_panel.ps1
```

## Uçtan Uca Test

```powershell
python tests/verify_e2e.py
```

## Proje Yapısı

```text
├── config.py                  # Yol ve port yapılandırması
├── db.py                      # SQLite (WAL) kalıcılık katmanı
├── auth.py                    # scrypt kimlik doğrulama ve rate-limit
├── events.py                  # Gerçek zamanlı SSE event bus
├── gemini_client.py           # Gemini Files API, Analiz, Senaryo, Imagen & Veo istemcisi
├── pipeline.py                # 7 aşamalı arka plan video üretim motoru
├── server.py                  # aiohttp web & API sunucusu
├── watchdog.py                # Çökme korumalı süreç yöneticisi
├── static/                    # Modern Türkçe stüdyo arayüzü (HTML/CSS/JS)
├── scripts/                   # Windows otomatik başlatma & durdurma betikleri
└── tests/verify_e2e.py        # Otomatik uçtan uca doğrulama paketi
```
