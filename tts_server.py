import io
import re
import logging
import asyncio
from flask import Flask, request, send_file
import edge_tts

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

app = Flask(__name__)

# Natural multilingual neural voices (speak English, Hindi, Marathi, Hinglish, and 40+ languages naturally)
MULTILINGUAL_VOICES = {
    "female": "en-US-AvaMultilingualNeural",
    "male": "en-US-AndrewMultilingualNeural",
}

# Regional fallback voices for scripts where a dedicated Indian voice is preferred
REGIONAL_VOICES = {
    "bengali":   {"female": "bn-IN-TanishaaNeural", "male": "bn-IN-BashkarNeural"},
    "gujarati":  {"female": "gu-IN-DhwaniNeural",   "male": "gu-IN-NiranjanNeural"},
    "tamil":     {"female": "ta-IN-PallaviNeural",  "male": "ta-IN-ValluvarNeural"},
    "telugu":    {"female": "te-IN-ShrutiNeural",   "male": "te-IN-MohanNeural"},
    "kannada":   {"female": "kn-IN-SapnaNeural",    "male": "kn-IN-GaganNeural"},
    "malayalam": {"female": "ml-IN-SobhanaNeural",  "male": "ml-IN-MidhunNeural"},
    "urdu":      {"female": "ur-IN-GulNeural",      "male": "ur-IN-SalmanNeural"},
}


def pick_voice(text, voice="female", lang_hint="auto"):
    gender = "male" if (voice or "").strip().lower() == "male" else "female"

    # Use dedicated regional voices for non-Devanagari Indian scripts
    if re.search(r"[\u0980-\u09FF]", text):
        return REGIONAL_VOICES["bengali"][gender]
    if re.search(r"[\u0A80-\u0AFF]", text):
        return REGIONAL_VOICES["gujarati"][gender]
    if re.search(r"[\u0B80-\u0BFF]", text):
        return REGIONAL_VOICES["tamil"][gender]
    if re.search(r"[\u0C00-\u0C7F]", text):
        return REGIONAL_VOICES["telugu"][gender]
    if re.search(r"[\u0C80-\u0CFF]", text):
        return REGIONAL_VOICES["kannada"][gender]
    if re.search(r"[\u0D00-\u0D7F]", text):
        return REGIONAL_VOICES["malayalam"][gender]
    if re.search(r"[\u0600-\u06FF]", text) and (lang_hint or "").lower() != "arabic":
        return REGIONAL_VOICES["urdu"][gender]

    # For English, Hindi, Marathi, Hinglish, Spanish, French, etc., Ava/Andrew Multilingual sound most natural
    return MULTILINGUAL_VOICES[gender]


async def generate_speech(text, voice="female", lang_hint="auto"):
    voice_name = pick_voice(text, voice, lang_hint)
    logger.info(f"TTS: voice={voice_name} (hint={lang_hint}) | {text[:50]}...")

    communicate = edge_tts.Communicate(text, voice_name)
    audio_buffer = io.BytesIO()
    async for chunk in communicate.stream():
        if chunk["type"] == "audio":
            audio_buffer.write(chunk["data"])

    audio_buffer.seek(0)
    return audio_buffer


@app.route("/tts", methods=["POST"])
def tts():
    try:
        text = request.form.get("text", "").strip()
        voice = request.form.get("voice", "female")
        lang = request.form.get("lang", "auto")

        if not text:
            return "No text provided", 400

        audio_buffer = asyncio.run(generate_speech(text, voice, lang))
        return send_file(audio_buffer, mimetype="audio/mpeg", as_attachment=False)
    except Exception as e:
        logger.error(f"TTS error: {e}")
        return str(e), 500


if __name__ == "__main__":
    print("TTS Server running on http://127.0.0.1:8000 (multilingual + threaded)")
    app.run(host="127.0.0.1", port=8000, threaded=True)
