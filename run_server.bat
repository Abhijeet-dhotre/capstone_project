@echo off
cd /d "%~dp0"

if not exist ".env" (
    copy ".env.example" ".env" >nul
    echo Created .env from .env.example. Please add your GROQ_API_KEY in .env and re-run!
    notepad ".env"
    pause
    exit /b
)

echo Checking Python dependencies...
python -c "import waitress, jwt, cryptography, groq, edge_tts" >nul 2>&1
if errorlevel 1 (
    echo Installing required packages...
    pip install -r requirements.txt
)

echo Checking edge-tts version...
python -c "import importlib.metadata, sys; v=tuple(map(int, importlib.metadata.version('edge-tts').split('.')[:3])); sys.exit(0 if v >= (7, 3, 1) else 1)" >nul 2>&1
if errorlevel 1 (
    pip install --upgrade edge-tts
)

echo Starting SafeToy Multilingual TTS Server (127.0.0.1:8000)...
start "SafeToy TTS" cmd /k "python tts_server.py"

timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:5050"

echo Starting SafeToy Production Server (Waitress on port 5050)...
python server.py

pause
