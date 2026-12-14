# Spark AI

A fast, mobile-friendly AI chat web application and standalone Windows desktop launcher built with **Python Flask**, **HTML/CSS/JavaScript**, **SQLite**, and the **Gemini API**.

## Features

- **Real-Time Streaming Chat:** Streams AI responses token-by-token via Server-Sent Events (`POST /api/chat`) in a spacious ChatGPT-style prompt box.
- **3-Way Language Matching:** Replies naturally in **Tamil script**, **English**, or **Tanglish** (Tamil written in English letters) matching the user's message style via `system_prompt.txt`.
- **Persistent Chat History & Memory:** Uses SQLite (`spark_history.db`) for a collapsible left sidebar with auto-generated titles, rename/delete actions, and multi-turn conversation context (`GET/POST/PATCH/DELETE /chats`).
- **Smart Voice Input (Speech-to-Text):** Browser `MediaRecorder` + Gemini transcription (`POST /transcribe`) supporting **Auto**, **தமிழ்**, **English**, and **Tanglish** modes.
- **Natural Voice Output (Text-to-Speech):** Backend `POST /tts` using `edge-tts` (`ta-IN-PallaviNeural` / `en-IN-NeerjaNeural`) with automatic `gTTS` fallback.
- **Multimodal Uploads & Custom Avatar:** `+` attachment menu to upload photos, videos (via Gemini Files API), PDFs, and code/text files, plus a custom `localStorage` user avatar.
- **Live Web Search Grounding:** Toggleable `Web: Auto / On / Off` mode using Gemini Google Search grounding with clickable source links.
- **Message Action Bar:** Like, Dislike, Retry (regenerates in place), Share, Copy, and Listen buttons under every AI response.
- **Silent Multi-Key & Model Fallback:** Automatically rotates across comma-separated `GEMINI_API_KEYS` and fallback models on `429` quota or rate-limit errors.
- **Standalone Windows Launcher:** Double-click launcher (`launch_spark_ai.pyw`) to run Spark AI in a dedicated Chrome/Edge app window without opening an IDE or terminal.

## Tech Stack

- **Backend:** Python, Flask, SQLite (`sqlite3`), Requests, `python-dotenv`, `edge-tts`, `gTTS`, Pillow
- **Frontend:** Vanilla HTML5, CSS3, JavaScript (SSE streaming, `MediaRecorder`, `FormData`, HTML5 `Audio`)

## Project Structure

- `app.py` — Flask server, SQLite persistence, `/api/chat`, `/chats`, `/transcribe`, `/tts`, and silent API key rotation
- `templates/index.html` — Main Spark AI chat interface and sidebar
- `static/style.css` — Responsive styles for desktop and mobile
- `static/app.js` — Streaming client, voice input/output, attachments, and chat history management
- `system_prompt.txt` — Persona and Tamil/English/Tanglish language rules
- `launch_spark_ai.pyw` — Standalone Windows Desktop launcher
- `.env.example` — Environment variable template
- `requirements.txt` — Python dependencies

## Setup & Run

1. Create a virtual environment and install dependencies:
   ```powershell
   python -m venv venv
   .\venv\Scripts\Activate.ps1
   pip install -r requirements.txt
   ```
2. Copy `.env.example` to `.env` and add your Gemini API key(s) in `GEMINI_API_KEYS`:
   ```env
   GEMINI_API_KEYS=key1,key2,key3,key4,key5
   ```
3. Start the server:
   ```powershell
   python app.py
   ```
4. Open `http://127.0.0.1:5000` in your browser (or run `launch_spark_ai.pyw`).
