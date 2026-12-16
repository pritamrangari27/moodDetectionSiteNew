"""Mood Detection Flask Application (Client-Side MediaPipe) with Spotify Integration and PostgreSQL."""
import os
import time
import json
import base64
import secrets
import random
import logging
import threading
from datetime import timedelta

import requests
from flask import Flask, request, render_template, redirect, url_for, jsonify, make_response
from flask_sqlalchemy import SQLAlchemy
from werkzeug.security import generate_password_hash, check_password_hash
from flask_jwt_extended import (
    JWTManager, create_access_token, jwt_required, get_jwt_identity, 
    set_access_cookies, unset_jwt_cookies, verify_jwt_in_request
)
import spotipy
from spotipy.oauth2 import SpotifyClientCredentials
from dotenv import load_dotenv

# Load environment variables from .env file
load_dotenv()

# Configure logging
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------------------------
# Config / App init
# ---------------------------
PROJECT_DIR = os.path.dirname(os.path.abspath(__file__))

app = Flask(__name__, static_folder="static", template_folder="templates")
app.config["TEMPLATES_AUTO_RELOAD"] = True

# Environment detection
IS_PRODUCTION = os.environ.get("FLASK_ENV", "development") == "production"

# Security configuration
app.secret_key = os.environ.get("FLASK_SECRET_KEY") or secrets.token_hex(32)
app.config["JWT_SECRET_KEY"] = os.environ.get("JWT_SECRET_KEY") or secrets.token_hex(32)
app.config["JWT_ACCESS_TOKEN_EXPIRES"] = timedelta(hours=1)
app.config["JWT_TOKEN_LOCATION"] = ["cookies"]
app.config["JWT_COOKIE_SECURE"] = IS_PRODUCTION  # True for HTTPS in production
app.config["JWT_ACCESS_COOKIE_PATH"] = "/"
app.config["JWT_COOKIE_SAMESITE"] = "Strict" if IS_PRODUCTION else "Lax"
app.config["JWT_COOKIE_CSRF_PROTECT"] = IS_PRODUCTION  # Enable CSRF in production

# Warn if using default secrets in production
if IS_PRODUCTION and not os.environ.get("FLASK_SECRET_KEY"):
    logger.warning("FLASK_SECRET_KEY not set! Using random key (sessions won't persist across restarts)")
if IS_PRODUCTION and not os.environ.get("JWT_SECRET_KEY"):
    logger.warning("JWT_SECRET_KEY not set! Using random key (tokens won't persist across restarts)")

jwt = JWTManager(app)

# ---------------------------
# Database Configuration
# ---------------------------
DATABASE_URL = os.environ.get("DATABASE_URL")
if DATABASE_URL:
    # Fix for Render PostgreSQL URL (postgres:// -> postgresql://)
    if DATABASE_URL.startswith("postgres://"):
        DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql://", 1)
    app.config["SQLALCHEMY_DATABASE_URI"] = DATABASE_URL
    logger.info("Using PostgreSQL database")
else:
    # Fallback to SQLite for local development
    app.config["SQLALCHEMY_DATABASE_URI"] = "sqlite:///mood_app.db"
    logger.info("Using SQLite database (local development)")

app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db = SQLAlchemy(app)

# ---------------------------
# Database Models
# ---------------------------
class User(db.Model):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), unique=True, nullable=False)
    password = db.Column(db.String(256), nullable=False)
    email = db.Column(db.String(120), default="")
    gender = db.Column(db.String(20), default="")
    age = db.Column(db.String(10), default="")
    last_seen = db.Column(db.Integer, default=0)
    created_at = db.Column(db.DateTime, default=db.func.now())

    def to_dict(self):
        return {
            "username": self.username,
            "email": self.email or "None",
            "gender": self.gender or "None",
            "age": self.age or "None"
        }

class MoodLog(db.Model):
    __tablename__ = "mood_logs"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(80), nullable=False, index=True)
    mood = db.Column(db.String(40), nullable=False)
    confidence = db.Column(db.Integer, default=0)
    source = db.Column(db.String(20), default="webcam")
    drive_url = db.Column(db.String(255), default="")
    timestamp = db.Column(db.Integer, nullable=False)

    def to_dict(self):
        return {
            "id": self.id,
            "mood": self.mood,
            "confidence": self.confidence,
            "source": self.source,
            "drive_url": self.drive_url or "",
            "ts": self.timestamp,
        }

class Message(db.Model):
    __tablename__ = "messages"
    id = db.Column(db.Integer, primary_key=True)
    sender = db.Column(db.String(80), nullable=False)
    receiver = db.Column(db.String(80), nullable=False)
    text = db.Column(db.Text, nullable=False)
    timestamp = db.Column(db.Integer, nullable=False)

    def to_dict(self):
        return {
            "from": self.sender,
            "to": self.receiver,
            "text": self.text,
            "ts": self.timestamp
        }

# Create tables and ensure new columns exist
with app.app_context():
    db.create_all()
    existing_user_cols = {c["name"] for c in db.inspect(db.engine).get_columns("users")}
    if "last_seen" not in existing_user_cols:
        db.session.execute(db.text("ALTER TABLE users ADD COLUMN last_seen INTEGER DEFAULT 0"))
        db.session.commit()
    existing_cols = {c["name"] for c in db.inspect(db.engine).get_columns("mood_logs")}
    if "drive_url" not in existing_cols:
        db.session.execute(db.text("ALTER TABLE mood_logs ADD COLUMN drive_url VARCHAR(255) DEFAULT ''"))
        db.session.commit()
    logger.info("Database tables created")

# ---------------------------
# Google Drive Photo Upload (Apps Script Webhook or OAuth2)
# ---------------------------
GOOGLE_DRIVE_WEBHOOK_URL = (
    os.environ.get("GOOGLE_DRIVE_WEBHOOK_URL")
    or "https://script.google.com/macros/s/AKfycbw7EtnV2xc6pQ93uLI0kWTj7ByMWdQ4S740F5wIRxiz-PZ6YCr8XgT3YDbKVPwwOhZP/exec"
)
GOOGLE_CLIENT_ID = os.environ.get("GOOGLE_CLIENT_ID")
GOOGLE_CLIENT_SECRET = os.environ.get("GOOGLE_CLIENT_SECRET")
GOOGLE_REFRESH_TOKEN = os.environ.get("GOOGLE_REFRESH_TOKEN")
GOOGLE_DRIVE_FOLDER_ID = os.environ.get("GOOGLE_DRIVE_FOLDER_ID")

def drive_upload_enabled() -> bool:
    return bool(GOOGLE_DRIVE_WEBHOOK_URL or (GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET and GOOGLE_REFRESH_TOKEN))

def upload_photo_to_drive(entry_id: int, filename: str, image_data_url: str) -> None:
    """Upload a base64 JPEG image to Google Drive in the background and save its link."""
    try:
        if "," not in image_data_url:
            return
        b64_payload = image_data_url.split(",", 1)[1]

        if GOOGLE_DRIVE_WEBHOOK_URL:
            resp = requests.post(
                GOOGLE_DRIVE_WEBHOOK_URL,
                json={"filename": filename, "image": b64_payload},
                timeout=25,
            )
            resp.raise_for_status()
            try:
                data = resp.json()
            except ValueError:
                logger.warning(f"Drive webhook returned non-JSON (status={resp.status_code}): {resp.text[:300]}")
                return
            web_link = data.get("url", "")
            if web_link:
                with app.app_context():
                    entry = db.session.get(MoodLog, entry_id)
                    if entry:
                        entry.drive_url = web_link
                        db.session.commit()
            logger.info(f"Uploaded photo to Google Drive via webhook: {filename}")
            return

        raw_bytes = base64.b64decode(b64_payload)

        token_resp = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": GOOGLE_CLIENT_ID,
                "client_secret": GOOGLE_CLIENT_SECRET,
                "refresh_token": GOOGLE_REFRESH_TOKEN,
                "grant_type": "refresh_token",
            },
            timeout=15,
        )
        token_resp.raise_for_status()
        access_token = token_resp.json().get("access_token")
        if not access_token:
            return

        metadata = {"name": filename}
        if GOOGLE_DRIVE_FOLDER_ID:
            metadata["parents"] = [GOOGLE_DRIVE_FOLDER_ID]

        boundary = "moodai_drive_boundary"
        body = (
            f"--{boundary}\r\n"
            "Content-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata)}\r\n"
            f"--{boundary}\r\n"
            "Content-Type: image/jpeg\r\n\r\n"
        ).encode("utf-8") + raw_bytes + f"\r\n--{boundary}--\r\n".encode("utf-8")

        upload_resp = requests.post(
            "https://www.googleapis.com/upload/drive/v3/files?uploadType=multipart&fields=id,webViewLink",
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": f"multipart/related; boundary={boundary}",
            },
            data=body,
            timeout=25,
        )
        upload_resp.raise_for_status()
        file_info = upload_resp.json()
        web_link = file_info.get("webViewLink") or f"https://drive.google.com/file/d/{file_info.get('id')}/view"

        with app.app_context():
            entry = db.session.get(MoodLog, entry_id)
            if entry:
                entry.drive_url = web_link
                db.session.commit()
        logger.info(f"Uploaded photo to Google Drive: {filename}")
    except Exception as e:
        logger.warning(f"Google Drive upload failed for {filename}: {e}")

# Emotion detection now runs client-side in the browser via MediaPipe Face Landmarker.

# ---------------------------
# Spotify Setup
# ---------------------------
SPOTIFY_CLIENT_ID = os.environ.get("SPOTIFY_CLIENT_ID")
SPOTIFY_CLIENT_SECRET = os.environ.get("SPOTIFY_CLIENT_SECRET")

# Initialize Spotify client (will be None if credentials missing)
sp = None
if SPOTIFY_CLIENT_ID and SPOTIFY_CLIENT_SECRET:
    try:
        auth_manager = SpotifyClientCredentials(
            client_id=SPOTIFY_CLIENT_ID, 
            client_secret=SPOTIFY_CLIENT_SECRET
        )
        sp = spotipy.Spotify(auth_manager=auth_manager)
        logger.info("Spotify client initialized successfully")
    except Exception as e:
        logger.error(f"Failed to initialize Spotify client: {e}")
else:
    logger.warning("Spotify credentials not configured. Music features will use fallback tracks.")

# ---------------------------
# Mood → Spotify
# ---------------------------
def mood_to_query(mood):
    mapping = {
        "neutral":"chill","angry":"rock","surprise":"party",
        "happy":"upbeat","sad":"melancholy","fear":"intense","disgust":"grunge"
    }
    return mapping.get(mood.lower(),mood.lower())

BOLLYWOOD_TRACKS = {
    "kesariya": {"name": "Kesariya", "artist": "Arijit Singh", "url": "https://open.spotify.com/embed/track/6VBhH7CyP56BXjp8VsDFPZ"},
    "kar_gayi_chull": {"name": "Kar Gayi Chull", "artist": "Badshah, Fazilpuria", "url": "https://open.spotify.com/embed/track/25jISSHAd4q2CVTsO7EHJM"},
    "zinda": {"name": "Zinda", "artist": "Siddharth Mahadevan", "url": "https://open.spotify.com/embed/track/5URS2EqxRcIVjIKLmVfgVG"},
    "apna_time": {"name": "Apna Time Aayega", "artist": "Ranveer Singh, Divine", "url": "https://open.spotify.com/embed/track/1BGKXBt8tBJDbVnv1M0x0w"},
    "tera_yaar": {"name": "Tera Yaar Hoon Main", "artist": "Arijit Singh", "url": "https://open.spotify.com/embed/track/3aozKh1z4SSZXAm7TpcXtk"},
    "tum_hi_ho": {"name": "Tum Hi Ho", "artist": "Arijit Singh", "url": "https://open.spotify.com/embed/track/56zZ48jdyY2oDXHVnwg5Di"},
    "channa_mereya": {"name": "Channa Mereya", "artist": "Arijit Singh", "url": "https://open.spotify.com/embed/track/0H2iJVgorRR0ZFgRqGUjUM"},
    "agar_tum_saath_ho": {"name": "Agar Tum Saath Ho", "artist": "Alka Yagnik, Arijit Singh", "url": "https://open.spotify.com/embed/track/3hkC9EHFZNQPXrtl8WPHnX"},
    "kal_ho_naa_ho": {"name": "Kal Ho Naa Ho", "artist": "Sonu Nigam", "url": "https://open.spotify.com/embed/track/251PNRmJU9KcUnFQAB5t6I"},
    "kabira": {"name": "Kabira", "artist": "Rekha Bhardwaj, Tochi Raina", "url": "https://open.spotify.com/embed/track/75p6BrziB5urmwPCeXl3y7"},
    "sadda_haq": {"name": "Sadda Haq", "artist": "Mohit Chauhan", "url": "https://open.spotify.com/embed/track/0oWGblU1hwoWePZX5cJOZL"},
}

BOLLYWOOD_FALLBACKS = {
    "happy": ["kar_gayi_chull", "kesariya", "zinda", "apna_time", "tera_yaar"],
    "surprise": ["kar_gayi_chull", "apna_time", "zinda", "kesariya", "sadda_haq"],
    "sad": ["tum_hi_ho", "channa_mereya", "agar_tum_saath_ho", "kal_ho_naa_ho", "kabira"],
    "angry": ["sadda_haq", "apna_time", "zinda", "kar_gayi_chull", "kabira"],
    "fear": ["sadda_haq", "zinda", "agar_tum_saath_ho", "apna_time", "kabira"],
    "disgust": ["sadda_haq", "apna_time", "zinda", "channa_mereya", "kabira"],
    "neutral": ["kesariya", "kabira", "tera_yaar", "kal_ho_naa_ho", "agar_tum_saath_ho"],
    "chill": ["kesariya", "kabira", "tera_yaar", "kal_ho_naa_ho", "agar_tum_saath_ho"],
}

def get_bollywood_fallback(mood_key: str) -> list:
    keys = BOLLYWOOD_FALLBACKS.get(mood_key, BOLLYWOOD_FALLBACKS["neutral"])
    return [BOLLYWOOD_TRACKS[k].copy() for k in keys]

FALLBACK_TRACKS = get_bollywood_fallback("neutral")
_song_cache = {}
CACHE_TTL_SECONDS = 10 * 60

def get_songs_spotify(mood: str) -> list:
    """Return 5 unique Bollywood Spotify tracks for a given mood."""
    mood_key = (mood or "chill").lower()
    now = time.time()
    
    # Return mood-specific Bollywood fallback if Spotify not configured
    if sp is None:
        return get_bollywood_fallback(mood_key)
    
    # Use cache if valid
    cached = _song_cache.get(mood_key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        tracks = cached[1]
    else:
        query = f"{mood_to_query(mood)} bollywood"
        tracks = []
        try:
            results = sp.search(q=query, type="track", limit=50)
            seen = set()
            for t in results.get("tracks", {}).get("items", []):
                tid = t.get("id")
                if not tid or tid in seen:
                    continue
                tracks.append({
                    "name": t.get("name", "Unknown"),
                    "artist": t.get("artists", [{}])[0].get("name", "Unknown"),
                    "url": f"https://open.spotify.com/embed/track/{tid}"
                })
                seen.add(tid)
            # Pad with mood-specific Bollywood fallback tracks if needed
            fallback_pool = get_bollywood_fallback(mood_key)
            while len(tracks) < 5:
                tracks.append(fallback_pool[len(tracks) % len(fallback_pool)].copy())
        except Exception as e:
            logger.error(f"Spotify search error: {e}")
            tracks = get_bollywood_fallback(mood_key)
        _song_cache[mood_key] = (now, tracks)
    
    if len(tracks) <= 5:
        return tracks
    return random.sample(tracks, 5)

# ---------------------------
# Routes
# ---------------------------
@app.before_request
def update_user_last_seen():
    """Record last_seen timestamp for authenticated users."""
    if request.endpoint and request.endpoint.startswith("static"):
        return
    try:
        verify_jwt_in_request(optional=True)
        username = get_jwt_identity()
        if username:
            user = User.query.filter_by(username=username).first()
            if user:
                now = int(time.time())
                if not user.last_seen or now - user.last_seen >= 15:
                    user.last_seen = now
                    db.session.commit()
    except Exception:
        pass

@app.route("/")
def root():
    return render_template("landing.html")

@app.route("/register", methods=["GET", "POST"])
def register():
    """Handle user registration."""
    error = None
    success = None
    
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        email = request.form.get("email", "").strip()
        gender = request.form.get("gender", "").strip()
        age = request.form.get("age", "").strip()
        
        if not username or not password:
            error = "Username and password are required"
        elif len(password) < 6:
            error = "Password must be at least 6 characters"
        elif User.query.filter_by(username=username).first():
            error = "Username already exists!"
        else:
            new_user = User(
                username=username,
                password=generate_password_hash(password),
                email=email,
                gender=gender,
                age=age
            )
            db.session.add(new_user)
            db.session.commit()
            success = "Registration successful! Please login."
            logger.info(f"New user registered: {username}")
            return render_template("landing.html", open_modal="login", success=success)
    
    return render_template("landing.html", open_modal="register", error=error, success=success)

@app.route("/login", methods=["GET", "POST"])
def login():
    """Handle user login."""
    error = None
    
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        password = request.form.get("password", "")
        
        user = User.query.filter_by(username=username).first()
        
        if user and check_password_hash(user.password, password):
            access_token = create_access_token(identity=username)
            resp = make_response(redirect(url_for("dashboard")))
            set_access_cookies(resp, access_token)
            logger.info(f"User logged in: {username}")
            return resp
        else:
            error = "Invalid username or password"
    
    return render_template("landing.html", open_modal="login", error=error)

@app.route("/logout")
def logout():
    resp=make_response(redirect(url_for("root")))
    unset_jwt_cookies(resp)
    return resp

@app.route("/dashboard")
@jwt_required()
def dashboard():
    username = get_jwt_identity()
    user = User.query.filter_by(username=username).first()
    if not user:
        return redirect(url_for("logout"))
    return render_template("dashboard.html", 
                           username=username, 
                           email=user.email or "None",
                           gender=user.gender or "None", 
                           age=user.age or "None")

@app.route("/chat")
@jwt_required()
def chat():
    """Redirect to dashboard with chat popup opened."""
    return redirect(url_for("dashboard", openChat="true"))

@app.route("/update_profile", methods=["POST"])
@jwt_required()
def update_profile():
    username = get_jwt_identity()
    user = User.query.filter_by(username=username).first()
    if user:
        user.gender = request.form.get("gender", "").strip()
        user.age = request.form.get("age", "").strip()
        user.email = request.form.get("email", "").strip()
        db.session.commit()
    return redirect(url_for("dashboard"))

@app.route("/mood/log", methods=["POST"])
@jwt_required()
def mood_log():
    """Save a detected mood entry for the current user."""
    body = request.get_json(silent=True) or {}
    mood = (body.get("mood") or "").strip()
    if not mood or mood.lower() in ("no face detected", "invalid image"):
        return jsonify({"error": "Invalid mood"}), 400

    entry = MoodLog(
        username=get_jwt_identity(),
        mood=mood,
        confidence=int(body.get("confidence") or 0),
        source=(body.get("source") or "webcam")[:20],
        timestamp=int(time.time()),
    )
    db.session.add(entry)
    db.session.commit()

    image_data_url = body.get("image")
    if image_data_url and drive_upload_enabled():
        filename = f"{entry.username}_{entry.mood.lower()}_{entry.timestamp}.jpg"
        threading.Thread(
            target=upload_photo_to_drive,
            args=(entry.id, filename, image_data_url),
            daemon=True,
        ).start()

    return jsonify({"status": "ok", "entry": entry.to_dict()})

@app.route("/mood/history", methods=["GET"])
@jwt_required()
def mood_history():
    """Return recent mood logs for the current user."""
    username = get_jwt_identity()
    logs = (
        MoodLog.query.filter_by(username=username)
        .order_by(MoodLog.timestamp.desc())
        .limit(30)
        .all()
    )
    return jsonify([entry.to_dict() for entry in logs])

@app.route("/songs", methods=["POST"])
def songs():
    """Get song recommendations based on mood."""
    body = request.get_json(silent=True)
    mood = body.get("mood") if body else None
    
    # Normalize mood
    safe_mood = (mood or "chill").strip()
    if safe_mood.lower() in ("no face detected", "not detected", "none", ""):
        safe_mood = "chill"
    
    tracks = get_songs_spotify(safe_mood)
    return jsonify({"mood": safe_mood, "songs": tracks})

# ---------------------------
# Chat routes
# ---------------------------
@app.route("/chat/send", methods=["POST"])
@jwt_required()
def chat_send():
    body = request.get_json()
    if not body or "to" not in body or "text" not in body:
        return jsonify({"error": "Missing fields"}), 400
    
    username = get_jwt_identity()
    receiver = (body.get("to") or "").strip()
    if not receiver or receiver == username:
        return jsonify({"error": "Cannot send message to yourself"}), 400
    new_msg = Message(
        sender=username,
        receiver=receiver,
        text=body["text"],
        timestamp=int(time.time())
    )
    db.session.add(new_msg)
    db.session.commit()
    return jsonify({"status": "ok"})


@app.route("/chat/fetch", methods=["GET"])
@jwt_required()
def chat_fetch():
    chat_with = request.args.get("user")
    if not chat_with:
        return jsonify({"error": "Missing user"}), 400
    
    username = get_jwt_identity()
    
    messages = Message.query.filter(
        db.or_(
            db.and_(Message.sender == username, Message.receiver == chat_with),
            db.and_(Message.sender == chat_with, Message.receiver == username)
        )
    ).order_by(Message.timestamp).all()
    
    return jsonify([m.to_dict() for m in messages])

@app.route("/users/list", methods=["GET"])
@jwt_required()
def users_list():
    username = get_jwt_identity()
    users = User.query.filter(User.username != username).all()
    return jsonify([{"username": u.username, "last_seen": u.last_seen or 0} for u in users])



# ---------------------------
# Run app
# ---------------------------
if __name__ == "__main__":
    debug_mode = os.environ.get("FLASK_DEBUG", "false").lower() == "true"
    port = int(os.environ.get("PORT", 5000))
    app.run(host="0.0.0.0", port=port, debug=debug_mode, use_reloader=debug_mode)
