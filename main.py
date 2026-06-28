"""
PulseDownload - yt-dlp backend
Deploy on Railway or Render.
Requires: yt-dlp, ffmpeg (installed in environment)
"""

import os
import json
import uuid
import hashlib
import subprocess
import tempfile
import re
from pathlib import Path
from flask import Flask, request, jsonify, send_file
from flask_cors import CORS

app = Flask(__name__)
CORS(app, origins=["https://pulsedownload.vercel.app", "http://localhost:3000"])

DOWNLOAD_DIR = Path(tempfile.gettempdir()) / "pulsedownload"
DOWNLOAD_DIR.mkdir(exist_ok=True)

QUALITY_MAP = {
    "1080p": "bestvideo[height<=1080][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=1080]+bestaudio/best[height<=1080]/best",
    "720p":  "bestvideo[height<=720][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=720]+bestaudio/best[height<=720]/best",
    "480p":  "bestvideo[height<=480][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=480]+bestaudio/best[height<=480]/best",
    "360p":  "bestvideo[height<=360][ext=mp4]+bestaudio[ext=m4a]/bestvideo[height<=360]+bestaudio/best[height<=360]/best",
    "best":  "bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo+bestaudio/best",
}


def get_ytdlp_version():
    try:
        result = subprocess.run(["yt-dlp", "--version"], capture_output=True, text=True, timeout=5)
        return result.stdout.strip()
    except Exception:
        return "unknown"


def get_ffmpeg_present():
    try:
        subprocess.run(["ffmpeg", "-version"], capture_output=True, timeout=5)
        return True
    except Exception:
        return False


@app.route("/health", methods=["GET"])
def health():
    return jsonify({
        "status": "ok",
        "yt_dlp_version": get_ytdlp_version(),
        "ffmpeg": get_ffmpeg_present(),
    })


@app.route("/api/metadata", methods=["POST"])
def metadata():
    data = request.get_json(force=True)
    url = data.get("url", "").strip()
    if not url:
        return jsonify({"error": "Missing URL"}), 400

    try:
        result = subprocess.run(
            ["yt-dlp", "--dump-json", "--no-playlist", "--skip-download", url],
            capture_output=True, text=True, timeout=30
        )
        if result.returncode != 0:
            err = result.stderr.strip()
            return jsonify({"error": _classify_error(err)}), 422

        info = json.loads(result.stdout.splitlines()[0])

        # Detect platform
        extractor = info.get("extractor_key", "").lower()
        platform_map = {
            "youtube": "youtube", "tiktok": "tiktok", "instagram": "instagram",
            "twitter": "twitter", "soundcloud": "soundcloud", "vimeo": "vimeo",
            "dailymotion": "dailymotion", "facebook": "facebook",
        }
        platform = next((v for k, v in platform_map.items() if k in extractor), extractor)

        return jsonify({
            "title": info.get("title", "Untitled"),
            "thumbnail": info.get("thumbnail", ""),
            "duration": int(info.get("duration", 0) or 0),
            "uploader": info.get("uploader", info.get("channel", "")),
            "platform": platform,
            "video_id": info.get("id", ""),
        })
    except subprocess.TimeoutExpired:
        return jsonify({"error": "Metadata fetch timed out. Try again."}), 504
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/download", methods=["POST"])
def download():
    data = request.get_json(force=True)
    url = data.get("url", "").strip()
    fmt = data.get("format", "mp4").lower()
    quality = data.get("quality", "best")

    if not url:
        return jsonify({"error": "Missing URL"}), 400
    if fmt not in ("mp4", "mp3"):
        return jsonify({"error": "Format must be mp4 or mp3"}), 400

    job_id = str(uuid.uuid4())[:8]
    out_dir = DOWNLOAD_DIR / job_id
    out_dir.mkdir(exist_ok=True)

    try:
        if fmt == "mp3":
            cmd = [
                "yt-dlp",
                "--extract-audio",
                "--audio-format", "mp3",
                "--audio-quality", "0",
                "--no-playlist",
                "--output", str(out_dir / "%(title)s.%(ext)s"),
                "--ffmpeg-location", _find_ffmpeg(),
                url,
            ]
        else:
            format_str = QUALITY_MAP.get(quality, QUALITY_MAP["best"])
            cmd = [
                "yt-dlp",
                "-f", format_str,
                "--merge-output-format", "mp4",
                "--no-playlist",
                "--output", str(out_dir / "%(title)s.%(ext)s"),
                "--ffmpeg-location", _find_ffmpeg(),
                url,
            ]

        result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if result.returncode != 0:
            err = result.stderr.strip()
            return jsonify({"error": _classify_error(err)}), 422

        # Find the output file
        files = list(out_dir.iterdir())
        if not files:
            return jsonify({"error": "No output file produced"}), 500

        out_file = files[0]

        # Return a temporary download URL via the /serve endpoint
        serve_token = hashlib.sha256(str(out_file).encode()).hexdigest()[:16]
        _serve_registry[serve_token] = str(out_file)

        base_url = os.environ.get("BASE_URL", "https://pulsedownload-backend.railway.app")
        return jsonify({
            "download_url": f"{base_url}/serve/{serve_token}",
            "filename": out_file.name,
            "platform": data.get("platform", ""),
            "video_id": data.get("video_id", ""),
        })

    except subprocess.TimeoutExpired:
        return jsonify({"error": "Download timed out. Try a lower quality or shorter video."}), 504
    except Exception as e:
        return jsonify({"error": str(e)}), 500


_serve_registry: dict[str, str] = {}


@app.route("/serve/<token>", methods=["GET"])
def serve_file(token: str):
    path = _serve_registry.get(token)
    if not path or not Path(path).exists():
        return jsonify({"error": "File not found or expired"}), 404
    return send_file(path, as_attachment=True)


def _find_ffmpeg() -> str:
    for candidate in ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg", "ffmpeg"]:
        try:
            subprocess.run([candidate, "-version"], capture_output=True, timeout=3)
            return candidate
        except Exception:
            pass
    return "ffmpeg"


def _classify_error(stderr: str) -> str:
    checks = [
        ("Unsupported URL", "Unsupported URL — this platform may not be supported."),
        ("Video unavailable", "This video is unavailable or has been deleted."),
        ("Private video", "This video is private."),
        ("HTTP Error 429", "Rate-limited by the platform. Please wait and retry."),
        ("ffmpeg", "ffmpeg is required but not found on the backend."),
        ("Sign in to confirm", "This video requires authentication — not supported."),
        ("Unable to extract", "Extractor error — yt-dlp may need an update."),
    ]
    for pattern, message in checks:
        if pattern.lower() in stderr.lower():
            return message
    return f"Download error: {stderr[:300]}"


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
