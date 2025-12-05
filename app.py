# =========================
# G-SCHOOLS CONNECT BACKEND
# =========================

from flask import Flask, request, jsonify, render_template, session, redirect, url_for
from flask_cors import CORS
import json, os, time, sqlite3, traceback, uuid, re
from urllib.parse import urlparse
from datetime import datetime
from collections import defaultdict
from image_filter_ai import classify_image as _gschool_classify_image

# ---------------------------
# Flask App Initialization
# ---------------------------
app = Flask(__name__, static_url_path="/static", static_folder="static", template_folder="templates")
app.secret_key = os.environ.get("SECRET_KEY", "dev_secret_key")
CORS(app, resources={r"/api/*": {"origins": "*"}})

# Register AI blueprint (AI category classifier & chat)
try:
    from ai_routes import ai as ai_blueprint
    app.register_blueprint(ai_blueprint)
except Exception as e:
    print("[WARN] Failed to register AI blueprint:", e)


def _ice_servers():
    # Always include Google STUN
    servers = [{"urls": ["stun:stun.l.google.com:19302"]}]
    # Optional TURN from env
    turn_url = os.environ.get("TURN_URL")
    turn_user = os.environ.get("TURN_USER")
    turn_pass = os.environ.get("TURN_PASS")
    if turn_url and turn_user and turn_pass:
        servers.append({
            "urls": [turn_url],
            "username": turn_user,
            "credential": turn_pass
        })
    return servers


ROOT = os.path.dirname(__file__)
DATA_PATH = os.path.join(ROOT, "data.json")
DB_PATH = os.path.join(ROOT, "gschool.db")
SCENES_PATH = os.path.join(ROOT, "scenes.json")


# =========================
# Helpers: Data & Database
# =========================

def db():
    """Open sqlite connection (row factory stays default to keep light)."""
    con = sqlite3.connect(DB_PATH)
    return con

def _init_db():
    """Create tables if missing; repair structure when possible."""
    con = db()
    cur = con.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS settings (
            k TEXT PRIMARY KEY,
            v TEXT
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            email TEXT PRIMARY KEY,
            password TEXT,
            role TEXT
        );
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS chat_messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            room TEXT,
            user_id TEXT,
            role TEXT,
            text TEXT,
            ts INTEGER
        );
    """)
    con.commit()
    con.close()

_init_db()

def _safe_default_data():
    return {
        "settings": {"chat_enabled": False},
        "classes": {
            "period1": {
                "name": "Period 1",
                "active": False,
                "focus_mode": False,
                "paused": False,
                "allowlist": [],
                "teacher_blocks": [],
                "students": [],
                "owner": None,
                "schedule": {}
            }
        },
        "categories": {},
        "pending_commands": {},
        "pending_per_student": {},
        "presence": {},
        "history": {},
        "screenshots": {},
        "dm": {},
        "alerts": [],
        "audit": []
    }

def _coerce_to_dict(obj):
    """If file accidentally became a list or invalid type, coerce to default dict."""
    if isinstance(obj, dict):
        return obj
    # Attempt to stitch a list of dict fragments
    if isinstance(obj, list):
        d = _safe_default_data()
        for item in obj:
            if isinstance(item, dict):
                d.update(item)
        return d
    return _safe_default_data()

def load_data():
    """Load JSON with self-repair for common corruption patterns."""
    if not os.path.exists(DATA_PATH):
        d = _safe_default_data()
        save_data(d)
        return d
    try:
        with open(DATA_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
            return ensure_keys(_coerce_to_dict(obj))
    except json.JSONDecodeError as e:
        # Try simple auto-repair: merge stray blocks like "} {"
        try:
            text = open(DATA_PATH, "r", encoding="utf-8").read().strip()
            # Fix common '}{' issues
            text = re.sub(r"}\s*{", "},{", text)
            if not text.startswith("["):
                text = "[" + text
            if not text.endswith("]"):
                text = text + "]"
            arr = json.loads(text)
            obj = _coerce_to_dict(arr)
            save_data(obj)
            return ensure_keys(obj)
        except Exception:
            print("[FATAL] data.json unrecoverable; starting fresh:", e)
            obj = _safe_default_data()
            save_data(obj)
            return obj
    except Exception as e:
        print("[WARN] load_data failed; using defaults:", e)
        return ensure_keys(_safe_default_data())

def save_data(d):
    d = ensure_keys(_coerce_to_dict(d))
    with open(DATA_PATH, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=2)

def get_setting(key, default=None):
    con = db(); cur = con.cursor()
    cur.execute("SELECT v FROM settings WHERE k=?", (key,))
    row = cur.fetchone()
    con.close()
    if not row:
        return default
    try:
        return json.loads(row[0])
    except Exception:
        return row[0]

def set_setting(key, value):
    con = db(); cur = con.cursor()
    cur.execute("REPLACE INTO settings (k, v) VALUES (?,?)", (key, json.dumps(value)))
    con.commit(); con.close()

def current_user():
    return session.get("user")

def ensure_keys(d):
    d.setdefault("settings", {}).setdefault("chat_enabled", False)

    # Ensure classes dict exists and normalize all class sessions
    classes = d.setdefault("classes", {})
    classes.setdefault("period1", {
        "name": "Period 1",
        "active": False,
        "focus_mode": False,
        "paused": False,
        "allowlist": [],
        "teacher_blocks": [],
        "students": [],
        "owner": None,
        "schedule": {},
    })

    for cid, cls in list(classes.items()):
        if not isinstance(cls, dict):
            classes[cid] = {
                "name": str(cls),
                "active": False,
                "focus_mode": False,
                "paused": False,
                "allowlist": [],
                "teacher_blocks": [],
                "students": [],
                "owner": None,
                "schedule": {},
            }
            cls = classes[cid]

        cls.setdefault("name", cid)
        cls.setdefault("active", False)
        cls.setdefault("focus_mode", False)
        cls.setdefault("paused", False)
        cls.setdefault("allowlist", [])
        cls.setdefault("teacher_blocks", [])
        cls.setdefault("students", [])
        cls.setdefault("owner", None)
        cls.setdefault("schedule", {})

    d.setdefault("categories", {})
    d.setdefault("pending_commands", {})
    d.setdefault("pending_per_student", {})
    d.setdefault("student_scenes", {})
    d.setdefault("presence", {})
    d.setdefault("history", {})
    d.setdefault("screenshots", {})
    d.setdefault("alerts", [])
    d.setdefault("dm", {})
    d.setdefault("audit", [])
    # Policy system
    #   policies:           id -> policy object
    #   policy_assignments: { "users": {email: policy_id}, "groups": {group_id: policy_id} }
    #   default_policy_id:  policy to use when user has no explicit group/user policy
    d.setdefault("policies", {})
    d.setdefault("policy_assignments", {}).setdefault("users", {})
    d.setdefault("policy_assignments", {}).setdefault("groups", {})
    d.setdefault("default_policy_id", None)
    # also carry feature flags
    d.setdefault("extension_enabled", True)
    return d


def log_action(entry):
    try:
        d = ensure_keys(load_data())
        log = d.setdefault("audit", [])
        entry = dict(entry or {})
        entry["ts"] = int(time.time())
        log.append(entry)
        d["audit"] = log[-500:]
        save_data(d)
    except Exception:
        pass


# =========================
# Guest handling helper
# =========================
_GUEST_TOKENS = ("guest", "anon", "anonymous", "trial", "temp")

def _is_guest_identity(email: str, name: str) -> bool:
    """Heuristic: treat empty email or names/emails containing guest-like tokens as guest."""
    e = (email or "").strip().lower()
    n = (name or "").strip().lower()
    if not e:
        return True
    if any(t in e for t in _GUEST_TOKENS):
        return True
    if any(t in n for t in _GUEST_TOKENS):
        return True
    return False


# =========================
# Scenes Helpers
# =========================
def _load_scenes():
    try:
        with open(SCENES_PATH, "r", encoding="utf-8") as f:
            obj = json.load(f)
    except Exception:
        obj = {"allowed": [], "blocked": [], "current": []}
    obj.setdefault("allowed", [])
    obj.setdefault("blocked", [])
    cur = obj.get("current")
    # Normalize current to a list
    if cur is None:
        obj["current"] = []
    elif isinstance(cur, dict):
        obj["current"] = [cur]
    elif isinstance(cur, list):
        obj["current"] = [c for c in cur if c]
    else:
        obj["current"] = []
    return obj

def _save_scenes(obj):
    obj = obj or {}
    obj.setdefault("allowed", [])
    obj.setdefault("blocked", [])
    cur = obj.get("current")
    if cur is None:
        obj["current"] = []
    elif isinstance(cur, dict):
        obj["current"] = [cur]
    elif isinstance(cur, list):
        obj["current"] = [c for c in cur if c]
    else:
        obj["current"] = []
    with open(SCENES_PATH, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2)


def ai_get_categories():
    u = current_user()
    if not u or u["role"] != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403
        
    d = ensure_keys(load_data())

    out = []
    for name, c in d.get("categories", {}).items():
        out.append({
            "id": name,
            "name": name,
            "urls": c.get("urls", []),
            "ai_labels": c.get("ai_labels", []),
            "blockPage": c.get("blockPage", "")
        })

    return jsonify({"ok": True, "categories": out})


# # ------------------------------------------
# # SAVE an AI category (used by Admin)
# # ------------------------------------------
# @ai.route("/api/ai/category/save", methods=["POST"])
# def ai_category_save():
#     u = current_user()
#     if not u or u["role"] != "admin":
#         return jsonify({"ok": False, "error": "forbidden"}), 403
# 
#     body = request.json or {}
#     name = body.get("name")
#     urls = body.get("urls") or []
#     bp = body.get("blockPage") or ""
# 
#     if not name:
#         return jsonify({"ok": False, "error": "name required"}), 400
# 
#     d = ensure_keys(load_data())
#     d["categories"][name] = {
#         "urls": urls,
#         "ai_labels": body.get("ai_labels", []),
#         "blockPage": bp
#     }
# 
#     save_data(d)
#     return jsonify({"ok": True})
# 
# 
# # ------------------------------------------
# # DELETE AI category
# # ------------------------------------------
# @ai.route("/api/ai/delete", methods=["POST"])
# def ai_category_delete():
#     u = current_user()
#     if not u or u["role"] != "admin":
#         return jsonify({"ok": False, "error": "forbidden"}), 403
# 
#     body = request.json or {}
#     name = body.get("name")
# 
#     d = ensure_keys(load_data())
#     if name in d["categories"]:
#         del d["categories"][name]
#         save_data(d)
# 
#     return jsonify({"ok": True})
# 
# 
# # ------------------------------------------
# # EXTENSION → classify URL against categories
# # ------------------------------------------
# @ai.route("/api/ai/classify", methods=["POST"])
# def ai_classify():
#     body = request.json or {}
#     url = (body.get("url") or "").strip()
# 
#     if not url:
#         return jsonify({"ok": False, "error": "no url"}), 400
# 
#     d = ensure_keys(load_data())
#     cats = d.get("categories", {})
# 
#     matched = None
#     reason = None
# 
#     for name, cat in cats.items():
#         for pat in cat.get("urls", []):
#             if pat and pat.lower() in url.lower():
#                 matched = name
#                 reason = f"Matched pattern: {pat}"
#                 break
#         if matched:
#             break
# 
#     if not matched:
#         return jsonify({"ok": True, "blocked": False})
# 
#     block_page = cats[matched].get("blockPage") or "category_block"
# 
#     params = {
#         "url": url,
#         "policy": matched,
#         "rule": matched,
#         "path": block_page,
#         "bypass": 1
#     }
# 
#     block_url = "https://blocked.gdistrict.org/Gschool%20block?" + urlencode(params)
# 
#     return jsonify({
#         "ok": True,
#         "blocked": True,
#         "category": matched,
#         "reason": reason,
#         "redirect": block_url
#     })
# 
# =========================
# Pages
# =========================
@app.route("/")
def index():
    u = current_user()
    if not u:
        return redirect(url_for("login_page"))
    return redirect(url_for("teacher_page" if u["role"] != "admin" else "admin_page"))

@app.route("/login")
def login_page():
    return render_template("login.html")

@app.route("/admin")
def admin_page():
    u = current_user()
    if not u or u["role"] != "admin":
        return redirect(url_for("login_page"))
    return render_template("admin.html", data=load_data(), user=u)

@app.route("/teacher")
def teacher_page():
    """Landing page for teachers: choose or manage class sessions."""
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return redirect(url_for("login_page"))

    d = ensure_keys(load_data())
    email = (u.get("email") or "").strip().lower()
    class_items = _get_teacher_classes(d, email)

    # Sort by name for stable ordering
    class_items.sort(key=lambda x: str(x[1].get("name", "")))
    return render_template("teacher_classes.html", user=u, classes=class_items)


@app.route("/teacher/class/<cid>")
def teacher_class_page(cid):
    """Per-session teacher dashboard that reuses teacher.html."""
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return redirect(url_for("login_page"))

    d = ensure_keys(load_data())
    classes = d.get("classes") or {}
    cls = classes.get(cid)
    email = (u.get("email") or "").strip().lower()

    if cls is None:
        # Auto-create a new session shell
        cls = {
            "name": cid,
            "active": False,
            "focus_mode": False,
            "paused": False,
            "allowlist": [],
            "teacher_blocks": [],
            "students": [],
            "owner": email,
            "schedule": {},
        }
        classes[cid] = cls
        save_data(d)
    else:
        owner = (cls.get("owner") or "").strip().lower()
        if owner and owner != email and u.get("role") != "admin":
            # Not your class → redirect back
            return redirect(url_for("teacher_page"))
        if not owner:
            cls["owner"] = email
            save_data(d)

    return render_template("teacher.html", data=d, user=u, class_id=cid)

@app.route("/teacher/create_class", methods=["POST"])
def create_class_session():
    u = current_user()
    if not u or u.get("role") not in ("teacher", "admin"):
        return redirect(url_for("login_page"))

    name = (request.form.get("name") or "").strip() or "New Class"
    students_raw = request.form.get("students") or ""
    window = (request.form.get("window") or "").strip()

    students = []
    for line in students_raw.splitlines():
        for part in line.replace(",", " ").split():
            if "@" in part:
                students.append(part.strip())

    d = ensure_keys(load_data())
    classes = d.setdefault("classes", {})

    base = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower()) or "class"
    cid = base
    suffix = 1
    while cid in classes:
        cid = f"{base}-{suffix}"
        suffix += 1

    email = (u.get("email") or "").strip().lower()

    classes[cid] = {
        "name": name,
        "active": False,
        "focus_mode": False,
        "paused": False,
        "allowlist": [],
        "teacher_blocks": [],
        "students": students,
        "owner": email,
        "schedule": {"window": window} if window else {},
    }
    save_data(d)
    return redirect(url_for("teacher_class_page", cid=cid))


@app.route("/teacher/class/<cid>/edit", methods=["POST"])
def edit_class_session(cid):
    u = current_user()
    if not u or u.get("role") not in ("teacher", "admin"):
        return redirect(url_for("login_page"))

    name = (request.form.get("name") or "").strip()
    students_raw = request.form.get("students") or ""
    window = (request.form.get("window") or "").strip()

    d = ensure_keys(load_data())
    classes = d.setdefault("classes", {})
    cls = classes.get(cid)
    if not cls:
        return redirect(url_for("teacher_page"))

    email = (u.get("email") or "").strip().lower()
    owner = (cls.get("owner") or "").strip().lower()
    if owner and owner != email and u.get("role") != "admin":
        return redirect(url_for("teacher_page"))

    if name:
        cls["name"] = name

    if students_raw:
        students = []
        for line in students_raw.splitlines():
            for part in line.replace(",", " ").split():
                if "@" in part:
                    students.append(part.strip())
        cls["students"] = students

    if window:
        cls.setdefault("schedule", {})["window"] = window

    save_data(d)
    return redirect(url_for("teacher_page"))


@app.route("/teacher/class/<cid>/delete", methods=["POST"])
def delete_class_session(cid):
    u = current_user()
    if not u or u.get("role") not in ("teacher", "admin"):
        return redirect(url_for("login_page"))

    d = ensure_keys(load_data())
    classes = d.setdefault("classes", {})
    cls = classes.get(cid)
    if not cls:
        return redirect(url_for("teacher_page"))

    email = (u.get("email") or "").strip().lower()
    owner = (cls.get("owner") or "").strip().lower()
    if owner and owner != email and u.get("role") != "admin":
        return redirect(url_for("teacher_page"))

    # Delete the class session
    classes.pop(cid, None)
    save_data(d)
    return redirect(url_for("teacher_page"))


@app.route("/logout")
def logout():
    session.pop("user", None)
    return redirect(url_for("login_page"))


# =========================
# Teacher Presentation (WebRTC signaling via REST polling)
# =========================

PRESENT = defaultdict(lambda: {
    "offers": {},
    "answers": {},
    "cand_v": defaultdict(list),
    "cand_t": defaultdict(list),
    "updated": int(time.time()),
    "active": False
})

def _clean_room(room):
    r = PRESENT.get(room)
    if not r:
        return
    now = int(time.time())
    r["updated"] = now

@app.route("/teacher/present")
def teacher_present_page():
    u = session.get("user")
    if not u:
        return redirect(url_for("login_page"))
    # room id based on teacher email (stable across session)
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', (u.get("email") or "classroom").split("@")[0])
    return render_template(
        "teacher_present.html",
        data=load_data(),
        ice_servers=_ice_servers(),
        user=u,
        room=room,
    )

@app.route("/present/<room>")
def student_present_view(room):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    return render_template("present.html", room=room, ice_servers=_ice_servers())

@app.route("/api/present/<room>/start", methods=["POST"])
def api_present_start(room):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    PRESENT[room]["active"] = True
    PRESENT[room]["updated"] = int(time.time())
    return jsonify({"ok": True, "room": room})

@app.route("/api/present/<room>/end", methods=["POST"])
def api_present_end(room):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    PRESENT[room] = {
        "offers": {},
        "answers": {},
        "cand_v": defaultdict(list),
        "cand_t": defaultdict(list),
        "updated": int(time.time()),
        "active": False
    }
    return jsonify({"ok": True})

@app.route("/api/present/<room>/status", methods=["GET"])
def api_present_status(room):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    r = PRESENT.get(room) or {}
    return jsonify({"ok": True, "active": bool(r.get("active"))})

# Viewer posts offer and polls for answer
@app.route("/api/present/<room>/viewer/offer", methods=["POST"])
def api_present_viewer_offer(room):
    body = request.json or {}
    sdp = body.get("sdp")
    client_id = body.get("client_id") or str(uuid.uuid4())
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    r = PRESENT[room]
    r["offers"][client_id] = sdp
    r["updated"] = int(time.time())
    return jsonify({"ok": True, "client_id": client_id})

@app.route("/api/present/<room>/offers", methods=["GET"])
def api_present_offers(room):
    # Teacher polls for pending offers
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    offers = PRESENT[room]["offers"]
    return jsonify({"ok": True, "offers": offers})

@app.route("/api/present/<room>/answer/<client_id>", methods=["POST", "GET"])
def api_present_answer(room, client_id):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    client_id = re.sub(r'[^a-zA-Z0-9_-]+', '', client_id)
    r = PRESENT[room]
    if request.method == "POST":
        body = request.json or {}
        sdp = body.get("sdp")
        r["answers"][client_id] = sdp
        # once answered, remove offer (optional)
        if client_id in r["offers"]:
            del r["offers"][client_id]
        r["updated"] = int(time.time())
        return jsonify({"ok": True})
    else:
        ans = r["answers"].get(client_id)
        return jsonify({"ok": True, "answer": ans})

# ICE candidates (trickle)
@app.route("/api/present/<room>/candidate/<side>/<client_id>", methods=["POST", "GET"])
def api_present_candidate(room, side, client_id):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    client_id = re.sub(r'[^a-zA-Z0-9_-]+', '', client_id)
    side = "viewer" if side.lower().startswith("v") else "teacher"
    r = PRESENT[room]
    bucket_from = r["cand_v"] if side == "viewer" else r["cand_t"]
    bucket_to = r["cand_t"] if side == "viewer" else r["cand_v"]
    if request.method == "POST":
        body = request.json or {}
        cands = body.get("candidates") or []
        if cands:
            bucket_from[client_id].extend(cands)
        r["updated"] = int(time.time())
        return jsonify({"ok": True})
    else:
        # GET fetch and clear incoming candidates for this side
        cands = bucket_to.get(client_id, [])
        bucket_to[client_id] = []
        return jsonify({"ok": True, "candidates": cands})

@app.route("/api/present/<room>/diag", methods=["GET"])
def api_present_diag(room):
    room = re.sub(r'[^a-zA-Z0-9_-]+', '', room)
    r = PRESENT.get(room) or {"offers": {}, "answers": {}, "cand_v": {}, "cand_t": {}, "active": False}
    return jsonify({
        "ok": True,
        "active": bool(r.get("active")),
        "offers": len(r.get("offers", {})),
        "answers": len(r.get("answers", {})),
        "cand_v": {k: len(v) for k, v in (r.get("cand_v") or {}).items()},
        "cand_t": {k: len(v) for k, v in (r.get("cand_t") or {}).items()},
    })

# =========================
# User Admin (create/list/delete)
# =========================
@app.route("/api/users", methods=["GET", "POST"])
def api_users():
    u = current_user()
    # only admins can manage users
    if not u or u.get("role") != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403

    con = db()
    cur = con.cursor()

    if request.method == "GET":
        # (not used by the simplified admin.html, but handy for future)
        cur.execute("SELECT email, role FROM users ORDER BY email ASC")
        rows = cur.fetchall()
        con.close()
        return jsonify({"ok": True, "users": [{"email": r[0], "role": r[1]} for r in rows]})

    # POST: create or update a user
    body = request.json or {}
    email = (body.get("email") or "").strip().lower()
    password = body.get("password") or ""
    role = (body.get("role") or "teacher").strip().lower()

    if not email:
        con.close()
        return jsonify({"ok": False, "error": "email required"}), 400
    if not password:
        # allow role-only updates if needed
        cur.execute("SELECT email FROM users WHERE email=?", (email,))
        if not cur.fetchone():
            con.close()
            return jsonify({"ok": False, "error": "password required for new user"}), 400

    if password:
        cur.execute(
            "REPLACE INTO users (email, password, role) VALUES (?,?,?)",
            (email, password, role)
        )
    else:
        cur.execute("UPDATE users SET role=? WHERE email=?", (role, email))

    con.commit()
    con.close()
    return jsonify({"ok": True})

@app.route("/api/users/delete", methods=["POST"])
def api_users_delete():
    u = current_user()
    if not u or u.get("role") != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403

    body = request.json or {}
    email = (body.get("email") or "").strip().lower()
    if not email:
        return jsonify({"ok": False, "error": "email required"}), 400

    con = db()
    cur = con.cursor()
    cur.execute("DELETE FROM users WHERE email=?", (email,))
    con.commit()
    con.close()
    return jsonify({"ok": True})

# =========================
# Auth
# =========================
@app.route("/api/login", methods=["POST"])
def api_login():
    body = request.json or request.form
    email = (body.get("email") or "").strip().lower()
    pw = body.get("password") or ""
    con = db(); cur = con.cursor()
    cur.execute("SELECT email,role FROM users WHERE email=? AND password=?", (email, pw))
    row = cur.fetchone()
    con.close()
    if row:
        session["user"] = {"email": row[0], "role": row[1]}
        return jsonify({"ok": True, "role": row[1]})
    return jsonify({"ok": False, "error": "Invalid credentials"}), 401



# -------------------------
# Class-session helpers
# -------------------------
def _get_teacher_classes(d, teacher_email):
    """Return (cid, cls) for sessions owned by this teacher."""
    classes = d.get("classes") or {}
    out = []
    for cid, cls in classes.items():
        if not isinstance(cls, dict):
            continue
        owner = (cls.get("owner") or "").strip().lower()
        if not owner and teacher_email:
            # Backfill legacy sessions to first teacher who opens them
            cls["owner"] = teacher_email
            owner = teacher_email
        if owner == teacher_email:
            out.append((cid, cls))
    return out


def _get_active_class_for_student(d, student_email):
    """Find an active session this student belongs to (if any)."""
    classes = d.get("classes") or {}
    matches = []
    for cid, cls in classes.items():
        if not isinstance(cls, dict):
            continue
        if not cls.get("active"):
            continue
        students = cls.get("students") or []
        if student_email and student_email not in students:
            continue
        matches.append((cid, cls))
    if not matches:
        return None, None
    matches.sort(key=lambda x: (str(x[1].get("name", "")), str(x[0])))
    return matches[0]

# =========================
# Core Data & Settings
# =========================
@app.route("/api/data")
def api_data():
    """Compatibility wrapper used by teacher.html's loadData().

    Accepts an optional ?class_id=XYZ to support multiple sessions.
    """
    d = ensure_keys(load_data())
    cid = request.args.get("class_id") or "period1"
    classes = d.get("classes") or {}
    cls = classes.get(cid) or classes.get("period1") or {}

    return jsonify({
        "settings": {
            "chat_enabled": bool(d.get("settings", {}).get("chat_enabled", True)),
            "youtube_mode": get_setting("youtube_mode", "normal"),
        },
        "lists": {
            "teacher_blocks": get_setting("teacher_blocks", []),
            "teacher_allow": get_setting("teacher_allow", []),
        },
        "classes": {
            cid: {
                "name": cls.get("name", "Class Session"),
                "active": bool(cls.get("active", False)),
                "focus_mode": bool(cls.get("focus_mode", False)),
                "paused": bool(cls.get("paused", False)),
                "allowlist": list(cls.get("allowlist", [])),
                "teacher_blocks": list(cls.get("teacher_blocks", [])),
                "students": list(cls.get("students", [])),
            }
        }
    })
@app.route("/api/settings", methods=["POST"])
def api_settings():
    u = current_user()
    if not u or u["role"] != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403
    d = ensure_keys(load_data())
    b = request.json or {}

    # existing settings
    if "blocked_redirect" in b:
        d["settings"]["blocked_redirect"] = b["blocked_redirect"]
    if "chat_enabled" in b:
        d["settings"]["chat_enabled"] = bool(b["chat_enabled"])
        set_setting("chat_enabled", bool(b["chat_enabled"]))
    if "passcode" in b and b["passcode"]:
        d["settings"]["passcode"] = b["passcode"]

    # NEW: global bypass settings
    if "bypass_enabled" in b:
        d["settings"]["bypass_enabled"] = bool(b["bypass_enabled"])
        set_setting("bypass_enabled", bool(b["bypass_enabled"]))
    if "bypass_code" in b:
        d["settings"]["bypass_code"] = b["bypass_code"]
    if "bypass_ttl_minutes" in b:
        try:
            ttl = int(b["bypass_ttl_minutes"])
        except Exception:
            ttl = 10
        if ttl < 1:
            ttl = 1
        if ttl > 1440:
            ttl = 1440
        d["settings"]["bypass_ttl_minutes"] = ttl

    save_data(d)
    return jsonify({"ok": True, "settings": d["settings"]})

@app.route("/api/categories", methods=["POST"])
def api_categories():
    u = current_user()
    if not u or u["role"] != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403

    d = ensure_keys(load_data())
    b = request.json or {}
    name = b.get("name")
    urls = b.get("urls", [])
    bp = b.get("blockPage", "")
    if not name:
        return jsonify({"ok": False, "error": "name required"}), 400

    d["categories"][name] = {"urls": urls, "blockPage": bp}

    # Policy changed → force refresh for all extensions
    d.setdefault("pending_commands", {}).setdefault("*", []).append({
        "type": "policy_refresh"
    })

    save_data(d)
    log_action({"event": "categories_update", "name": name})
    return jsonify({"ok": True})

@app.route("/api/categories/delete", methods=["POST"])
def api_categories_delete():
    u = current_user()
    if not u or u["role"] != "admin":
        return jsonify({"ok": False, "error": "forbidden"}), 403

    d = ensure_keys(load_data())
    name = (request.json or {}).get("name")
    if name in d["categories"]:
        del d["categories"][name]

        # Policy changed → force refresh
        d.setdefault("pending_commands", {}).setdefault("*", []).append({
            "type": "policy_refresh"
        })

        save_data(d)
        log_action({"event": "categories_delete", "name": name})
    return jsonify({"ok": True})


# # =========================
# # AI Category Helpers
# # =========================
# @app.route("/api/ai/categories", methods=["GET"])
# def api_ai_categories():
#     u = current_user()
#     if not u or u["role"] != "admin":
#         return jsonify({"ok": False, "error": "forbidden"}), 403
#     d = ensure_keys(load_data())
#     cats = []
#     for name, cat in d.get("categories", {}).items():
#         cats.append({
#             "id": name,
#             "name": name,
#             "ai_labels": cat.get("ai_labels", []),
#             "urls": cat.get("urls", []),
#             "blockPage": cat.get("blockPage", "")
#         })
#     return jsonify({"ok": True, "categories": cats})
# 
# @app.route("/api/ai/classify", methods=["POST"])
# def api_ai_classify():
#     body = request.json or {}
#     url = (body.get("url") or "").strip()
#     if not url:
#         return jsonify({"ok": False, "error": "no url"}), 400
# 
#     d = ensure_keys(load_data())
#     cats = d.get("categories", {})
# 
#     label = None
#     reason = None
#     matched_cat = None
# 
#     # Simple pattern-based match against category URL patterns
#     for name, cat in cats.items():
#         for pat in cat.get("urls", []):
#             if pat and pat.lower() in url.lower():
#                 label = name
#                 reason = f"Matched category pattern: {pat}"
#                 matched_cat = cat
#                 break
#         if label:
#             break
# 
#     if not label:
#         # Not blocked by AI / category patterns
#         return jsonify({"ok": True, "blocked": False})
# 
#     # Build block page URL using blockPage (your block page path) if set
#     path = (matched_cat or {}).get("blockPage") or f"category_{label}"
#     params = {
#         "url": url,
#         "policy": label,
#         "rule": label,
#         "path": path,
#     }
#     q = urlencode(params)
#     block_url = f"https://blocked.gdistrict.org/Gschool%20block?{q}"
# 
#     return jsonify({
#         "ok": True,
#         "blocked": True,
#         "label": label,
#         "reason": reason,
#         "block_url": block_url
#     })
# 
# 
# =========================
# Class / Teacher Controls
# =========================
@app.route("/api/announce", methods=["POST"])
def api_announce():
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    d = ensure_keys(load_data())
    body = request.json or {}

    msg = (
        (body.get("message") or "").strip()
        or (body.get("text") or "").strip()
        or (body.get("announcement") or "").strip()
    )

    d["announcements"] = msg

    # Tell all extensions to re-fetch /api/policy so they see the new announcement
    d.setdefault("pending_commands", {}).setdefault("*", []).append({
        "type": "policy_refresh"
    })

    save_data(d)
    log_action({"event": "announce", "message": msg})
    return jsonify({"ok": True})

@app.route("/api/class/set", methods=["GET", "POST"])
def api_class_set():
    d = ensure_keys(load_data())
    classes = d.setdefault("classes", {})

    if request.method == "GET":
        cid = request.args.get("class_id") or "period1"
        cls = classes.get(cid) or classes.get("period1", {})
        return jsonify({"class": cls, "settings": d["settings"]})

    body = request.json or {}
    cid = body.get("class_id") or "period1"
    cls = classes.get(cid)
    if cls is None:
        cls = {
            "name": body.get("name") or cid,
            "active": False,
            "focus_mode": False,
            "paused": False,
            "allowlist": [],
            "teacher_blocks": [],
            "students": [],
            "owner": None,
            "schedule": {},
        }
        classes[cid] = cls

    prev_active = bool(cls.get("active", False))

    if "teacher_blocks" in body:
        set_setting("teacher_blocks", body["teacher_blocks"])
        cls["teacher_blocks"] = list(body["teacher_blocks"])
    else:
        cls.setdefault("teacher_blocks", [])

    if "allowlist" in body:
        set_setting("teacher_allow", body["allowlist"])
        cls["allowlist"] = list(body["allowlist"])
    else:
        cls.setdefault("allowlist", [])

    # Optional chat toggle
    if "chat_enabled" in body:
        d.setdefault("settings", {})["chat_enabled"] = bool(body["chat_enabled"])
        set_setting("chat_enabled", body["chat_enabled"])

    # Optional active toggle
    if "active" in body:
        cls["active"] = bool(body["active"])

    # Optional schedule
    if isinstance(body.get("schedule"), dict):
        cls["schedule"] = body["schedule"]

    # Optional students list
    if isinstance(body.get("students"), list):
        cls["students"] = [s.strip() for s in body["students"] if s and isinstance(s, str)]

    # Optional passcode remains global
    if "passcode" in body and body["passcode"]:
        d.setdefault("settings", {})["passcode"] = body["passcode"]

    # Notify students when a class becomes active
    if not prev_active and cls.get("active"):
        # Instead of a global '*', we enqueue per-student commands so nothing is cross-class.
        for student in cls.get("students", []):
            d.setdefault("pending_commands", {}).setdefault(student, []).append({
                "type": "notify",
                "title": "Class session is active",
                "message": "Please join and stay until dismissed.",
            })

    # Force extensions to refresh /api/policy, but we can rely on their periodic poll;
    # we keep a no-op global 'policy_refresh' for backward compatibility.
    d.setdefault("pending_commands", {}).setdefault("_meta", []).append({
        "type": "policy_refresh"
    })

    save_data(d)
    log_action({"event": "class_set", "class_id": cid, "active": cls.get("active", False)})
    return jsonify({"ok": True, "class": cls, "settings": d["settings"]})
@app.route("/api/class/toggle", methods=["POST"])
def api_class_toggle():
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    d = ensure_keys(load_data())
    b = request.json or {}
    cid = b.get("class_id", "period1")
    key = b.get("key")
    val = bool(b.get("value"))

    classes = d.get("classes") or {}
    if cid in classes and key in ("focus_mode", "paused", "active"):
        classes[cid][key] = val
        save_data(d)
        log_action({"event": "class_toggle", "class_id": cid, "key": key, "value": val})
        return jsonify({"ok": True, "class": classes[cid]})

    return jsonify({"ok": False, "error": "invalid"}), 400

@app.route("/api/open_tabs", methods=["POST"])
def api_open_tabs():
    """Teacher request to open one or more URLs on student devices.

    If a student email is provided, only that student is targeted.
    Otherwise, a class_id must be provided and only students in that
    class session receive the command. No truly global commands.
    """
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    b = request.json or {}
    urls = b.get("urls") or []
    student = (b.get("student") or "").strip()
    class_id = (b.get("class_id") or "").strip()

    if not urls:
        return jsonify({"ok": False, "error": "urls required"}), 400

    d = ensure_keys(load_data())
    d.setdefault("pending_commands", {})

    if student:
        arr = d["pending_commands"].setdefault(student, [])
        arr.append({"type": "open_tabs", "urls": urls, "ts": int(time.time())})
    elif class_id:
        classes = d.get("classes") or {}
        cls = classes.get(class_id, {})
        for s in cls.get("students", []):
            arr = d["pending_commands"].setdefault(s, [])
            arr.append({"type": "open_tabs", "urls": urls, "ts": int(time.time())})
    else:
        return jsonify({"ok": False, "error": "missing student or class_id"}), 400

    save_data(d)
    return jsonify({"ok": True})

@app.route("/api/exam", methods=["POST"])
def api_exam():
    """Start or end an exam for a specific class session only."""
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    body = request.json or {}
    action = (body.get("action") or "").strip()
    url = (body.get("url") or "").strip()
    class_id = (body.get("class_id") or "").strip()

    if not class_id:
        return jsonify({"ok": False, "error": "class_id required"}), 400

    d = ensure_keys(load_data())
    d.setdefault("pending_commands", {})
    classes = d.get("classes") or {}
    cls = classes.get(class_id, {})
    students = cls.get("students", [])

    if action == "start":
        if not url:
            return jsonify({"ok": False, "error": "url required"}), 400
        for s in students:
            d["pending_commands"].setdefault(s, []).append({"type": "exam_start", "url": url})
        save_data(d)
        log_action({"event": "exam", "action": "start", "class_id": class_id, "url": url})
        return jsonify({"ok": True})
    elif action == "end":
        for s in students:
            d["pending_commands"].setdefault(s, []).append({"type": "exam_end"})
        save_data(d)
        log_action({"event": "exam", "action": "end", "class_id": class_id})
        return jsonify({"ok": True})

    return jsonify({"ok": False, "error": "invalid action"}), 400

# =========================
# Commands
# =========================
@app.route("/api/command", methods=["POST"])
def api_command():
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    d = ensure_keys(load_data())
    b = request.json or {}
    cmd = b.get("command")
    if not cmd or "type" not in cmd:
        return jsonify({"ok": False, "error": "invalid"}), 400

    student = (b.get("student") or "").strip()
    class_id = (b.get("class_id") or "").strip()

    d.setdefault("pending_commands", {})

    if student:
        # Direct student-targeted command
        d["pending_commands"].setdefault(student, []).append(cmd)
        target_desc = student
    elif class_id:
        # Fan out to all students in this class session
        classes = d.get("classes") or {}
        cls = classes.get(class_id, {})
        students = cls.get("students") or []
        for s in students:
            d["pending_commands"].setdefault(s, []).append(cmd)
        target_desc = f"class:{class_id}"
    else:
        # No global commands — every command must be tied to a session or student.
        return jsonify({"ok": False, "error": "missing student or class_id"}), 400

    save_data(d)
    log_action({"event": "command", "target": target_desc, "type": cmd.get("type")})
    return jsonify({"ok": True})


@app.route("/api/commands/<student>", methods=["GET", "POST"])
def api_commands(student):
    d = ensure_keys(load_data())

    if request.method == "GET":
        # Only deliver commands explicitly queued for this student.
        cmds = d.get("pending_commands", {}).get(student, [])
        d.setdefault("pending_commands", {})[student] = []
        save_data(d)
        return jsonify({"commands": cmds})

    # POST (push from teacher to a single student)
    u = current_user()
    if not u or u["role"] not in ("teacher", "admin"):
        return jsonify({"ok": False, "error": "forbidden"}), 403

    b = request.json or {}
    if not b.get("type"):
        return jsonify({"ok": False, "error": "missing type"}), 400

    d.setdefault("pending_commands", {}).setdefault(student, []).append(b)
    save_data(d)
    log_action({"event": "command_sent", "to": student, "cmd": b.get("type")})
    return jsonify({"ok": True})


# =========================
# Run
# =========================
if __name__ == "__main__":
    # Ensure data.json exists and is sane on boot
    save_data(ensure_keys(load_data()))
    app.run(host="0.0.0.0", port=5000, debug=True)
