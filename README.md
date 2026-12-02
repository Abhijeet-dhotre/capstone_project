# SafeToy v10 — Self-Hosted Production Package

Everything you need to run SafeToy on your Windows PC as a multi-user, authenticated, privacy-hardened server.

## Folder Contents
- `server.py` — Multi-tenant Waitress/Flask server (AES-encrypted SQLite WAL DB, JWT parent auth, SHA-256 ESP32 auth, zero audio disk storage, rate limiting).
- `tts_server.py` — Localhost-only (`127.0.0.1:8000`) natural multilingual `edge-tts` server.
- `manage_devices.py` — Factory CLI to create unique ESP32 credentials and 6-digit customer Claim PINs.
- `templates/dashboard.html` — Parent Portal (sign up/in, pair toys, Private Mode, voice toggle, delete history, AI Report).
- `SafeToy_v10_Production/SafeToy_v10_Production.ino` — XIAO ESP32-S3 firmware (auth headers, HTTPS toggle, watchdog, 10s boot Wi-Fi reset).
- `run_server.bat` — One-click Windows launcher.
- `requirements.txt` & `.env.example` — Dependencies and environment template.

## Quick Start (Windows)
1. Extract `SafeToy-Production.zip`.
2. Double-click `run_server.bat` — it will create `.env` and open it in Notepad. Paste your `GROQ_API_KEY`, save, and run `run_server.bat` again.
3. Open a terminal in this folder and provision your first toy:
   ```powershell
   python manage_devices.py create
   ```
4. Copy the printed `DEVICE_ID` and `DEVICE_TOKEN` into `SafeToy_v10_Production/SafeToy_v10_Production.ino` (also set `SERVER_HOST` to your PC's IP or Cloudflare Tunnel domain) and flash the ESP32-S3.
5. Open `http://127.0.0.1:5050` in your browser, create a parent account, and enter the 6-digit **Claim PIN** to link your toy.

## Making It Work Over the Internet (Free HTTPS)
1. Install Cloudflare Tunnel (`winget install Cloudflare.cloudflared`).
2. Run: `cloudflared tunnel --url http://127.0.0.1:5050` (or bind a permanent custom domain in Cloudflare Zero Trust).
3. In `SafeToy_v10_Production.ino`, set `#define USE_HTTPS 1`, `SERVER_HOST = "your-tunnel-domain"`, and `SERVER_PORT = 443`.
