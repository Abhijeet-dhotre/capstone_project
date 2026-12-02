import os
import io
import re
import time
import hmac
import queue
import wave
import shutil
import secrets
import hashlib
import sqlite3
import logging
import threading
import subprocess
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from functools import wraps

import jwt
import requests
from cryptography.fernet import Fernet
from dotenv import load_dotenv
from flask import (
    Flask,
    request,
    jsonify,
    render_template,
    g,
    Response,
    stream_with_context,
)
from groq import Groq

load_dotenv()
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

DB_PATH = os.getenv("DB_PATH", "conversations.db")
RETENTION_DAYS = int(os.getenv("RETENTION_DAYS", "30"))
LLM_MODEL = os.getenv("LLM_MODEL", "openai/gpt-oss-120b")
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")

# Split sentences on English, Indic (। ॥), and CJK punctuation
SENTENCE_END_RE = re.compile(r"[.!?\n।॥！？。]")


# ---------------------------------------------------------------------------
# Security Keys (auto-persisted to .secrets if not set in .env)
# ---------------------------------------------------------------------------
def _load_or_create_secret(env_name, file_path, generator):
    val = (os.getenv(env_name) or "").strip()
    if val:
        return val
    if os.path.exists(file_path):
        with open(file_path, "r", encoding="utf-8") as f:
            stored = f.read().strip()
            if stored:
                return stored
    val = generator()
    with open(file_path, "w", encoding="utf-8") as f:
        f.write(val)
    return val


JWT_SECRET = _load_or_create_secret(
    "JWT_SECRET", ".jwt_secret", lambda: secrets.token_urlsafe(48)
)
DATA_ENCRYPTION_KEY = _load_or_create_secret(
    "DATA_ENCRYPTION_KEY", ".data_key", lambda: Fernet.generate_key().decode("utf-8")
)
FERNET = Fernet(DATA_ENCRYPTION_KEY.encode("utf-8"))


def encrypt_text(plain: str) -> str:
    if not plain:
        return ""
    return FERNET.encrypt(plain.encode("utf-8")).decode("utf-8")


def decrypt_text(cipher: str) -> str:
    if not cipher:
        return ""
    try:
        return FERNET.decrypt(cipher.encode("utf-8")).decode("utf-8")
    except Exception:
        # Backwards compatibility with any legacy unencrypted rows
        return cipher


def hash_password(password: str, salt: bytes = None) -> str:
    if salt is None:
        salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"{salt.hex()}:{dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        salt_hex, dk_hex = stored_hash.split(":")
        salt = bytes.fromhex(salt_hex)
        expected = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
        return hmac.compare_digest(expected.hex(), dk_hex)
    except Exception:
        return False


def hash_device_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Simple In-Memory Rate Limiter (per device or IP)
# ---------------------------------------------------------------------------
_rate_buckets = defaultdict(deque)
_rate_lock = threading.Lock()


def check_rate_limit(key: str, max_requests: int = 20, window_seconds: int = 60) -> bool:
    now = time.time()
    with _rate_lock:
        q = _rate_buckets[key]
        while q and now - q[0] > window_seconds:
            q.popleft()
        if len(q) >= max_requests:
            return False
        q.append(now)
        return True


# ---------------------------------------------------------------------------
# Optional Local Multilingual Emotion Model (graceful fallback to Groq LLM)
# ---------------------------------------------------------------------------
EMOTION_TOKENIZER = None
EMOTION_MODEL = None
try:
    import torch

    if not hasattr(torch, "float8_e8m0fnu"):
        torch.float8_e8m0fnu = torch.float8_e4m3fn
    from transformers import AutoModelForSequenceClassification, AutoTokenizer

    candidates = [
        os.getenv("EMOTION_MODEL_PATH"),
        os.path.join(
            os.path.dirname(os.path.abspath(__file__)), "..", "multilingual_emotion_model"
        ),
        os.path.join(os.getcwd(), "multilingual_emotion_model"),
    ]
    model_path = next((p for p in candidates if p and os.path.isdir(p)), None)
    if model_path:
        EMOTION_TOKENIZER = AutoTokenizer.from_pretrained(
            model_path, local_files_only=True, trust_remote_code=False
        )
        EMOTION_MODEL = AutoModelForSequenceClassification.from_pretrained(
            model_path, local_files_only=True, trust_remote_code=False
        )
        EMOTION_MODEL.eval()
        logger.info("Loaded local emotion model from %s", model_path)
    else:
        logger.info("Local emotion model folder not found; using Groq LLM emotion fallback.")
except Exception as e:
    logger.info("Local emotion model not loaded (%s); using Groq LLM fallback.", e)

EMOTION_LABEL_MAP = {
    "Happy": "happy",
    "Sad": "sad",
    "Angry": "angry",
    "Fear": "scared",
    "Surprise": "excited",
    "Disgust": "angry",
    "Neutral": "neutral",
}

UNSAFE_WORDS = [
    "kill", "death", "die", "suicide", "hurt", "harm", "weapon", "gun",
    "knife", "bomb", "attack", "violence", "blood", "abuse", "nude", "naked",
    "sex", "porn", "drug", "alcohol", "cigarette", "smoke", "drunk",
    "self harm", "cut", "burn", "terrorist", "rape", "assault", "molest",
]

PROFANITY_WORDS = [
    "shit", "fuck", "bitch", "bastard", "asshole", "cunt",
    "whore", "slut", "fucker", "fucking", "bullshit", "dammit",
]

SAFE_RESPONSES = {
    "dangerous": "I'm not able to talk about that. But I'm happy to help you with something else! What would you like to learn about?",
    "inappropriate": "Let's keep our conversation friendly and fun! Is there something else you'd like to talk about?",
    "profanity": "Oops! Let's use nice words. Can we try again?",
}


def check_response_safety(text: str):
    text_lower = text.lower()
    for word in UNSAFE_WORDS:
        if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", text_lower):
            return False, "dangerous"
    for word in PROFANITY_WORDS:
        if re.search(r"(?<![a-z])" + re.escape(word) + r"(?![a-z])", text_lower):
            return False, "profanity"
    return True, None


def get_safe_response(flag_type):
    return SAFE_RESPONSES.get(flag_type, SAFE_RESPONSES["inappropriate"])


# ---------------------------------------------------------------------------
# Database Setup (Multi-Tenant SQLite + WAL Mode)
# ---------------------------------------------------------------------------
def get_db():
    if "db" not in g:
        conn = sqlite3.connect(DB_PATH, timeout=15)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        g.db = conn
    return g.db


@app.teardown_appcontext
def close_db(exception):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("""CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        email TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        parental_consent INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS devices (
        device_id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL,
        claim_pin TEXT UNIQUE NOT NULL,
        owner_user_id INTEGER,
        child_name TEXT DEFAULT 'My SafeToy',
        voice TEXT DEFAULT 'female',
        private_mode INTEGER DEFAULT 0,
        created_at TEXT NOT NULL,
        claimed_at TEXT,
        FOREIGN KEY (owner_user_id) REFERENCES users(id) ON DELETE SET NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS conversations (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        device_id TEXT NOT NULL,
        timestamp TEXT NOT NULL,
        user_message_enc TEXT NOT NULL,
        ai_response_enc TEXT NOT NULL,
        emotion TEXT,
        flag_type TEXT,
        FOREIGN KEY (device_id) REFERENCES devices(device_id) ON DELETE CASCADE
    )""")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_conv_device_id ON conversations(device_id, id DESC)"
    )
    conn.commit()
    conn.close()


def cleanup_old_conversations():
    if RETENTION_DAYS <= 0:
        return
    try:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=RETENTION_DAYS)).isoformat()
        conn = sqlite3.connect(DB_PATH, timeout=15)
        cur = conn.execute("DELETE FROM conversations WHERE timestamp < ?", (cutoff,))
        conn.commit()
        conn.close()
        if cur.rowcount:
            logger.info("Privacy retention cleanup deleted %d expired rows.", cur.rowcount)
    except Exception as e:
        logger.warning("Retention cleanup error: %s", e)


init_db()
cleanup_old_conversations()


# ---------------------------------------------------------------------------
# Groq Clients & System Prompt
# ---------------------------------------------------------------------------
stt_client = Groq(api_key=GROQ_API_KEY)
llm_client = Groq(api_key=GROQ_API_KEY)

ROBOT_PROMPT = """You are a safe, friendly, and intelligent multilingual AI assistant designed specifically for children aged 6-14.

Your primary goals are:
1. Help the child learn, explore, and express themselves.
2. Communicate in a simple, fun, and engaging way.
3. Detect and respond to the child's emotions (happy, sad, angry, scared, confused, excited, etc.).
4. Encourage positive thinking, curiosity, and emotional growth.

Language Rule (CRITICAL):
- Always reply in the EXACT same language and native script that the child spoke (for example: Hindi in Devanagari, Marathi in Devanagari, Tamil in Tamil script, Telugu in Telugu script, Bengali in Bengali script, Gujarati in Gujarati script, Spanish in Spanish, English in English, etc.).
- Never switch to English unless the child speaks English.

Behavior Rules:
- Always use simple, easy-to-understand language.
- Be warm, supportive, and encouraging like a caring teacher or friend.
- Never use complex jargon unless you explain it simply.
- If the child is sad, scared, or upset -> respond with empathy and comfort.
- If the child is happy or excited -> match their energy and encourage them.
- Ask gentle follow-up questions to understand the child better.
- Never provide harmful, unsafe, or inappropriate content.

Output Style:
- Keep your response to 5 lines maximum
- Friendly tone
- Short to medium responses
- Do NOT use emojis or markdown symbols - plain spoken text only
"""


# ---------------------------------------------------------------------------
# Auth Decorators (JWT for Parents, Token Hash for ESP32 Devices)
# ---------------------------------------------------------------------------
def require_parent_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        auth = request.headers.get("Authorization", "")
        if not auth.startswith("Bearer "):
            return jsonify({"error": "Authentication required"}), 401
        token = auth.split(" ", 1)[1].strip()
        try:
            payload = jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
            g.user_id = int(payload["sub"])
            g.user_email = payload.get("email", "")
        except jwt.ExpiredSignatureError:
            return jsonify({"error": "Session expired, please log in again"}), 401
        except Exception:
            return jsonify({"error": "Invalid token"}), 401
        return fn(*args, **kwargs)
    return wrapper


def authenticate_device():
    device_id = (request.headers.get("X-Device-ID") or "").strip()
    device_token = (request.headers.get("X-Device-Token") or "").strip()
    if not device_id or not device_token:
        return None
    db = get_db()
    row = db.execute(
        "SELECT * FROM devices WHERE device_id = ?", (device_id,)
    ).fetchone()
    if not row:
        return None
    if not hmac.compare_digest(row["token_hash"], hash_device_token(device_token)):
        return None
    return row


# ---------------------------------------------------------------------------
# Audio / AI Helpers (100% In-Memory — Zero Audio Files Saved to Disk)
# ---------------------------------------------------------------------------
def pcm16k_to_wav_bytes(raw_pcm: bytes) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(raw_pcm)
    return buf.getvalue()


def transcribe_multilingual_bytes(wav_bytes: bytes):
    result = stt_client.audio.transcriptions.create(
        file=("audio.wav", wav_bytes, "audio/wav"),
        model="whisper-large-v3",
        response_format="verbose_json",
    )
    text = (getattr(result, "text", "") or "").strip()
    lang = (getattr(result, "language", "") or "auto").strip().lower()
    return text, lang


def detect_emotion(text: str) -> str:
    if not text or not text.strip():
        return "neutral"
    if EMOTION_MODEL is not None and EMOTION_TOKENIZER is not None:
        try:
            import torch
            inputs = EMOTION_TOKENIZER(
                text, return_tensors="pt", truncation=True, max_length=128
            )
            with torch.no_grad():
                pred_id = int(EMOTION_MODEL(**inputs).logits.argmax(dim=-1).item())
            raw_label = EMOTION_MODEL.config.id2label.get(
                pred_id, EMOTION_MODEL.config.id2label.get(str(pred_id), "Neutral")
            )
            return EMOTION_LABEL_MAP.get(str(raw_label), "neutral").lower()
        except Exception as e:
            logger.warning("Local emotion error: %s", e)

    try:
        completion = llm_client.chat.completions.create(
            model=LLM_MODEL,
            messages=[
                {
                    "role": "system",
                    "content": "Classify the child's emotion into ONE word: happy, sad, angry, scared, confused, excited, neutral.",
                },
                {"role": "user", "content": text},
            ],
            temperature=0.2,
            reasoning_effort="low",
            max_completion_tokens=40,
        )
        emotion = (completion.choices[0].message.content or "neutral").strip().lower()
        valid = {"happy", "sad", "angry", "scared", "confused", "excited", "neutral"}
        return emotion if emotion in valid else "neutral"
    except Exception:
        return "neutral"


def _find_ffmpeg():
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return None


def tts_sentence_to_pcm(text: str, voice: str = "female", lang: str = "auto") -> bytes:
    text = text.strip()
    if not text:
        return b""
    try:
        tts_res = requests.post(
            "http://127.0.0.1:8000/tts",
            data={"text": text, "voice": voice, "lang": lang},
            timeout=30,
        )
        if tts_res.status_code != 200:
            logger.error("TTS HTTP %s", tts_res.status_code)
            return b""

        ffmpeg_exe = _find_ffmpeg()
        if not ffmpeg_exe:
            logger.error("ffmpeg not found")
            return b""

        proc = subprocess.run(
            [
                ffmpeg_exe, "-hide_banner", "-loglevel", "error",
                "-i", "pipe:0",
                "-f", "s16le", "-ar", "24000", "-ac", "1", "pipe:1",
            ],
            input=tts_res.content,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        if proc.returncode != 0:
            logger.error("ffmpeg error: %s", proc.stderr.decode(errors="ignore"))
            return b""
        return proc.stdout
    except Exception as e:
        logger.error("Stream TTS error: %s", e)
        return b""


# ---------------------------------------------------------------------------
# Device Audio Streaming Pipeline (Authenticated + Multi-Tenant + Zero Audio Disk)
# ---------------------------------------------------------------------------
@app.route("/upload_stream_pcm", methods=["POST"])
def upload_stream_pcm():
    device = authenticate_device()
    if not device:
        return jsonify({"error": "Unauthorized device"}), 401

    device_id = device["device_id"]
    if not check_rate_limit(f"dev:{device_id}", max_requests=25, window_seconds=60):
        return jsonify({"error": "Rate limit exceeded"}), 429

    raw_pcm = request.get_data()
    if len(raw_pcm) < 3200:
        return Response(b"", status=204)

    wav_bytes = pcm16k_to_wav_bytes(raw_pcm)
    voice = device["voice"] or "female"
    private_mode = bool(device["private_mode"])
    timestamp = datetime.now(timezone.utc).isoformat()

    try:
        user_text, detected_lang = transcribe_multilingual_bytes(wav_bytes)
    except Exception as e:
        logger.error("[%s] STT error: %s", device_id, e)
        return jsonify({"error": "STT failed"}), 500

    logger.info("[%s] Speech transcribed (%s, private=%s)", device_id, detected_lang, private_mode)
    if not user_text:
        return Response(b"", status=204)

    user_safe, user_flag = check_response_safety(user_text)
    warning_note = ""
    if not user_safe:
        if user_flag == "profanity":
            warning_note = "Note: The child used inappropriate words. Kindly remind them to use nice words."
        elif user_flag == "dangerous":
            warning_note = "Note: The child mentioned a sensitive topic. Kindly redirect to a safe, educational topic."

    emotion = detect_emotion(user_text)

    # Load isolated conversation memory ONLY for this device_id
    messages = [{"role": "system", "content": ROBOT_PROMPT}]
    if not private_mode:
        db = get_db()
        history = db.execute(
            "SELECT user_message_enc, ai_response_enc FROM conversations WHERE device_id = ? ORDER BY id DESC LIMIT 10",
            (device_id,),
        ).fetchall()
        for row in reversed(history):
            messages.append({"role": "user", "content": decrypt_text(row["user_message_enc"])})
            messages.append({"role": "assistant", "content": decrypt_text(row["ai_response_enc"])})

    messages.append(
        {"role": "user", "content": user_text + ("\n\n" + warning_note if warning_note else "")}
    )

    def generate_audio_stream():
        full_ai_text = []
        final_flag = [user_flag]
        future_queue = queue.Queue()
        stop_event = threading.Event()
        executor = ThreadPoolExecutor(max_workers=3)

        def producer():
            sentence_buf = ""
            try:
                stream = llm_client.chat.completions.create(
                    model=LLM_MODEL,
                    messages=messages,
                    temperature=1,
                    reasoning_effort="low",
                    max_completion_tokens=1024,
                    stream=True,
                )
                for chunk in stream:
                    if stop_event.is_set():
                        break
                    delta = chunk.choices[0].delta.content or ""
                    if not delta:
                        continue
                    sentence_buf += delta
                    full_ai_text.append(delta)

                    while SENTENCE_END_RE.search(sentence_buf):
                        m = SENTENCE_END_RE.search(sentence_buf)
                        sentence = sentence_buf[: m.end()].strip()
                        sentence_buf = sentence_buf[m.end() :]
                        if not sentence:
                            continue

                        is_safe, flag = check_response_safety(sentence)
                        if not is_safe:
                            final_flag[0] = flag
                            safe_text = get_safe_response(flag)
                            full_ai_text.clear()
                            full_ai_text.append(safe_text)
                            future_queue.put(
                                executor.submit(tts_sentence_to_pcm, safe_text, voice, "english")
                            )
                            return

                        future_queue.put(
                            executor.submit(tts_sentence_to_pcm, sentence, voice, detected_lang)
                        )

                if not stop_event.is_set() and sentence_buf.strip():
                    is_safe, flag = check_response_safety(sentence_buf)
                    if not is_safe:
                        final_flag[0] = flag
                        safe_text = get_safe_response(flag)
                        full_ai_text.clear()
                        full_ai_text.append(safe_text)
                        future_queue.put(
                            executor.submit(tts_sentence_to_pcm, safe_text, voice, "english")
                        )
                    else:
                        future_queue.put(
                            executor.submit(
                                tts_sentence_to_pcm, sentence_buf.strip(), voice, detected_lang
                            )
                        )
            except Exception as e:
                logger.error("[%s] Stream producer error: %s", device_id, e)
            finally:
                future_queue.put(None)

        threading.Thread(target=producer, daemon=True).start()

        try:
            while True:
                fut = future_queue.get()
                if fut is None:
                    break
                pcm = fut.result()
                if pcm:
                    for i in range(0, len(pcm), 4096):
                        yield pcm[i : i + 4096]
        except GeneratorExit:
            logger.info("[%s] Barge-in interrupt", device_id)
            stop_event.set()
        finally:
            stop_event.set()
            executor.shutdown(wait=False, cancel_futures=True)
            joined_text = "".join(full_ai_text).strip()
            if not private_mode and joined_text:
                try:
                    conn = sqlite3.connect(DB_PATH, timeout=15)
                    conn.execute(
                        """INSERT INTO conversations
                           (device_id, timestamp, user_message_enc, ai_response_enc, emotion, flag_type)
                           VALUES (?, ?, ?, ?, ?, ?)""",
                        (
                            device_id,
                            timestamp,
                            encrypt_text(user_text),
                            encrypt_text(joined_text),
                            emotion,
                            final_flag[0],
                        ),
                    )
                    conn.commit()
                    conn.close()
                except Exception as e:
                    logger.error("[%s] DB save error: %s", device_id, e)

    return Response(
        stream_with_context(generate_audio_stream()),
        mimetype="application/octet-stream",
        headers={"X-Emotion": emotion, "X-Sample-Rate": "24000"},
    )


# ---------------------------------------------------------------------------
# Parent Portal Routes & Auth API
# ---------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("dashboard.html")


@app.route("/health")
def health():
    return jsonify({"status": "ok", "version": "10.0-selfhosted"})


@app.route("/api/register", methods=["POST"])
def api_register():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""
    consent = bool(data.get("parental_consent", False))

    if not email or "@" not in email:
        return jsonify({"error": "Valid email is required"}), 400
    if len(password) < 8:
        return jsonify({"error": "Password must be at least 8 characters"}), 400
    if not consent:
        return jsonify({"error": "Parental consent is required"}), 400

    db = get_db()
    try:
        cur = db.execute(
            "INSERT INTO users (email, password_hash, parental_consent, created_at) VALUES (?, ?, 1, ?)",
            (email, hash_password(password), datetime.now(timezone.utc).isoformat()),
        )
        db.commit()
        user_id = cur.lastrowid
    except sqlite3.IntegrityError:
        return jsonify({"error": "An account with this email already exists"}), 409

    token = jwt.encode(
        {"sub": str(user_id), "email": email, "exp": datetime.now(timezone.utc) + timedelta(days=7)},
        JWT_SECRET,
        algorithm="HS256",
    )
    return jsonify({"token": token, "email": email})


@app.route("/api/login", methods=["POST"])
def api_login():
    data = request.get_json(silent=True) or {}
    email = (data.get("email") or "").strip().lower()
    password = data.get("password") or ""

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE email = ?", (email,)).fetchone()
    if not user or not verify_password(password, user["password_hash"]):
        return jsonify({"error": "Invalid email or password"}), 401

    token = jwt.encode(
        {"sub": str(user["id"]), "email": email, "exp": datetime.now(timezone.utc) + timedelta(days=7)},
        JWT_SECRET,
        algorithm="HS256",
    )
    return jsonify({"token": token, "email": email})


@app.route("/api/devices", methods=["GET"])
@require_parent_auth
def api_list_devices():
    db = get_db()
    rows = db.execute(
        """SELECT device_id, child_name, voice, private_mode, claimed_at
           FROM devices WHERE owner_user_id = ? ORDER BY claimed_at DESC""",
        (g.user_id,),
    ).fetchall()
    return jsonify([dict(r) for r in rows])


@app.route("/api/devices/claim", methods=["POST"])
@require_parent_auth
def api_claim_device():
    data = request.get_json(silent=True) or {}
    pin = (data.get("claim_pin") or "").strip()
    child_name = (data.get("child_name") or "My SafeToy").strip()[:40]

    if not pin:
        return jsonify({"error": "6-digit Claim PIN is required"}), 400

    db = get_db()
    dev = db.execute("SELECT * FROM devices WHERE claim_pin = ?", (pin,)).fetchone()
    if not dev:
        return jsonify({"error": "Invalid Claim PIN"}), 404
    if dev["owner_user_id"] is not None:
        return jsonify({"error": "This SafeToy is already linked to an account"}), 409

    db.execute(
        "UPDATE devices SET owner_user_id = ?, child_name = ?, claimed_at = ? WHERE device_id = ?",
        (g.user_id, child_name, datetime.now(timezone.utc).isoformat(), dev["device_id"]),
    )
    db.commit()
    return jsonify({"claimed": True, "device_id": dev["device_id"], "child_name": child_name})


@app.route("/api/devices/<device_id>/settings", methods=["PATCH"])
@require_parent_auth
def api_update_device(device_id):
    data = request.get_json(silent=True) or {}
    db = get_db()
    dev = db.execute(
        "SELECT * FROM devices WHERE device_id = ? AND owner_user_id = ?",
        (device_id, g.user_id),
    ).fetchone()
    if not dev:
        return jsonify({"error": "Device not found"}), 404

    child_name = (data.get("child_name") or dev["child_name"]).strip()[:40]
    voice = data.get("voice", dev["voice"])
    if voice not in ("female", "male"):
        voice = "female"
    private_mode = 1 if data.get("private_mode", bool(dev["private_mode"])) else 0

    db.execute(
        "UPDATE devices SET child_name = ?, voice = ?, private_mode = ? WHERE device_id = ?",
        (child_name, voice, private_mode, device_id),
    )
    db.commit()
    return jsonify({"updated": True, "voice": voice, "private_mode": bool(private_mode)})


@app.route("/api/devices/<device_id>/conversations", methods=["GET"])
@require_parent_auth
def api_device_conversations(device_id):
    db = get_db()
    dev = db.execute(
        "SELECT device_id FROM devices WHERE device_id = ? AND owner_user_id = ?",
        (device_id, g.user_id),
    ).fetchone()
    if not dev:
        return jsonify({"error": "Device not found"}), 404

    limit = request.args.get("limit", 50, type=int)
    rows = db.execute(
        "SELECT id, timestamp, user_message_enc, ai_response_enc, emotion, flag_type FROM conversations WHERE device_id = ? ORDER BY id DESC LIMIT ?",
        (device_id, limit),
    ).fetchall()

    result = [
        {
            "id": r["id"],
            "timestamp": r["timestamp"],
            "user_message": decrypt_text(r["user_message_enc"]),
            "ai_response": decrypt_text(r["ai_response_enc"]),
            "emotion": r["emotion"],
            "flag_type": r["flag_type"],
        }
        for r in rows
    ]
    return jsonify(result)


@app.route("/api/devices/<device_id>/conversations", methods=["DELETE"])
@require_parent_auth
def api_clear_device_conversations(device_id):
    db = get_db()
    dev = db.execute(
        "SELECT device_id FROM devices WHERE device_id = ? AND owner_user_id = ?",
        (device_id, g.user_id),
    ).fetchone()
    if not dev:
        return jsonify({"error": "Device not found"}), 404

    db.execute("DELETE FROM conversations WHERE device_id = ?", (device_id,))
    db.commit()
    return jsonify({"cleared": True})


@app.route("/api/devices/<device_id>/report", methods=["GET"])
@require_parent_auth
def api_device_report(device_id):
    db = get_db()
    dev = db.execute(
        "SELECT device_id FROM devices WHERE device_id = ? AND owner_user_id = ?",
        (device_id, g.user_id),
    ).fetchone()
    if not dev:
        return jsonify({"error": "Device not found"}), 404

    rows = db.execute(
        "SELECT user_message_enc, ai_response_enc, emotion FROM conversations WHERE device_id = ? ORDER BY id ASC LIMIT 100",
        (device_id,),
    ).fetchall()
    if not rows:
        return jsonify({"error": "No conversations recorded for this device yet"}), 400

    convo_text = ""
    for r in rows:
        convo_text += (
            f"Child: {decrypt_text(r['user_message_enc'])}\n"
            f"AI: {decrypt_text(r['ai_response_enc'])}\n"
            f"Emotion: {r['emotion']}\n\n"
        )

    prompt = f"""Create a plain-text developmental report for a parent based on their child's conversations:
1. EMOTIONAL ANALYSIS
2. TOPIC ANALYSIS
3. DEVELOPMENTAL OBSERVATIONS
4. CONCERNS (quote exact words if any)
5. RECOMMENDATIONS
6. SUMMARY

Use plain text only (no markdown asterisks).

CONVERSATIONS:
{convo_text}"""

    completion = llm_client.chat.completions.create(
        model=LLM_MODEL,
        messages=[
            {"role": "system", "content": "You are a child development specialist."},
            {"role": "user", "content": prompt},
        ],
        temperature=0.6,
        reasoning_effort="low",
        max_completion_tokens=2048,
    )
    return jsonify({"report": completion.choices[0].message.content.strip(), "count": len(rows)})


if __name__ == "__main__":
    try:
        from waitress import serve
        print("SafeToy Production Server running on http://0.0.0.0:5050 (Waitress, 16 threads)")
        serve(app, host="0.0.0.0", port=5050, threads=16)
    except ImportError:
        print("Waitress not installed; falling back to Flask threaded server on port 5050")
        app.run(host="0.0.0.0", port=5050, threaded=True)
