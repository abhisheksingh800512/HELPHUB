"""
HelpHub backend  (Python + Flask + SQLite)

How to run:
    1. pip install flask
    2. python app.py
    3. Open http://127.0.0.1:5000 in your browser

What this file does, in plain words:
    - It creates a small database file called database.db (the first time it runs).
    - It listens for requests from the website (index.html) and saves / reads
      help requests in that database.
"""

import math
import os
import secrets
import sqlite3
from datetime import datetime, timezone

from flask import Flask, jsonify, request, send_from_directory

# ---------------------------------------------------------------------------
# 1. Basic setup
# ---------------------------------------------------------------------------

# The folder where app.py lives. We keep database.db and index.html here too.
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.path.join(BASE_DIR, "database.db")

app = Flask(__name__)

# The only statuses we allow. A request starts at the first one and moves
# forward step by step. "Cancelled" is an extra one used by the Cancel button.
STATUSES = [
    "Searching for help",
    "Helper Found",
    "On The Way",
    "Help Started",
    "Completed",
    "Cancelled",
]
URGENCIES = ["Can wait", "Soon", "Urgent"]
FINISHED = ["Completed", "Cancelled"]


# ---------------------------------------------------------------------------
# 2. Database helpers
# ---------------------------------------------------------------------------

def get_db():
    """Open a connection to database.db."""
    conn = sqlite3.connect(DB_PATH)
    # This makes each row behave like a dictionary: row["name"]
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    """Create the 'requests' table if it does not exist yet."""
    conn = get_db()
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS requests (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            name        TEXT NOT NULL,
            phone       TEXT NOT NULL,
            problem     TEXT NOT NULL,
            description TEXT,
            location    TEXT NOT NULL,
            urgency     TEXT NOT NULL DEFAULT 'Soon',
            status      TEXT NOT NULL DEFAULT 'Searching for help',
            created_at  TEXT NOT NULL,
            helper_name    TEXT,
            helper_phone   TEXT,
            helper_vehicle TEXT,
            accepted_at    TEXT,
            latitude       REAL,
            longitude      REAL,
            access_token   TEXT
        )
        """
    )
    migrate_db(conn)
    conn.commit()
    conn.close()


# Columns that were added after the first version of HelpHub.
NEW_COLUMNS = {
    "helper_name": "TEXT",
    "helper_phone": "TEXT",
    "helper_vehicle": "TEXT",
    "accepted_at": "TEXT",
    "latitude": "REAL",        # user's GPS position (optional)
    "longitude": "REAL",
    "access_token": "TEXT",    # secret that lets the OWNER of a request see its GPS position
}


def migrate_db(conn):
    """
    Safely upgrade an OLD database.
    If a column is missing we add it with ALTER TABLE. Existing rows are kept,
    nothing is deleted. If the columns are already there, this does nothing.
    """
    existing = {row["name"] for row in conn.execute("PRAGMA table_info(requests)")}
    for column, column_type in NEW_COLUMNS.items():
        if column not in existing:
            conn.execute(f"ALTER TABLE requests ADD COLUMN {column} {column_type}")
            print(f"[HelpHub] Database upgraded: added column '{column}'")


def row_to_dict(row):
    """Turn a database row into a normal dictionary (so it can become JSON)."""
    return dict(row)


# ---------------------------------------------------------------------------
# Privacy: who may see the GPS position of a request?
#   - the person who created it  (their browser sends the secret X-Access-Token
#     that the server gave them when the request was created)
#   - the helper who accepted it (their browser sends X-Helper-Phone, which must
#     match the phone saved when they accepted)
# Everybody else gets latitude/longitude = null. The secret token is never sent
# back to anyone after the request is created.
# ---------------------------------------------------------------------------

def can_see_location(row):
    token = request.headers.get("X-Access-Token", "").strip()
    if token and row["access_token"] and secrets.compare_digest(token, row["access_token"]):
        return True
    helper_phone = request.headers.get("X-Helper-Phone", "").strip()
    if helper_phone and row["helper_phone"] and helper_phone == row["helper_phone"]:
        return True
    return False


def public_dict(row, show_location):
    """Row -> dictionary for JSON, without secrets and (usually) without GPS."""
    data = dict(row)
    data.pop("access_token", None)
    data["has_location"] = data.get("latitude") is not None
    if not show_location:
        data["latitude"] = None
        data["longitude"] = None
    return data


def read_coordinate(value, low, high, label):
    """Return a float in [low, high], or None if value is empty. Raises ValueError if bad."""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ValueError(label + " must be a number")
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise ValueError(label + " must be a number")
    if math.isnan(number) or math.isinf(number) or not (low <= number <= high):
        raise ValueError(label + " is out of range")
    return number


# ---------------------------------------------------------------------------
# 3. Allow the page to talk to the server even if index.html was opened by
#    double-clicking it (browsers block this unless the server says it's OK).
# ---------------------------------------------------------------------------

@app.after_request
def add_cors_headers(response):
    response.headers["Access-Control-Allow-Origin"] = "*"
    response.headers["Access-Control-Allow-Headers"] = "Content-Type, X-Access-Token, X-Helper-Phone"
    response.headers["Access-Control-Allow-Methods"] = "GET, POST, PUT, DELETE, OPTIONS"
    return response


# ---------------------------------------------------------------------------
# 4. Routes (the "API endpoints")
# ---------------------------------------------------------------------------

@app.route("/")
def home():
    """Show the website when you visit http://127.0.0.1:5000"""
    return send_from_directory(BASE_DIR, "index.html")


@app.route("/api/requests", methods=["POST"])
def create_request():
    """Create a new help request."""
    data = request.get_json(silent=True) or {}

    # Read each field and remove extra spaces.
    name = str(data.get("name", "")).strip()
    phone = str(data.get("phone", "")).strip()
    problem = str(data.get("problem", "")).strip()
    description = str(data.get("description", "")).strip()
    location = str(data.get("location", "")).strip()
    urgency = str(data.get("urgency", "Soon")).strip() or "Soon"

    # Check the required fields. If something is wrong, reply with code 400.
    missing = [f for f, v in [("name", name), ("phone", phone),
                              ("problem", problem), ("location", location)] if not v]
    if missing:
        return jsonify({"error": "Missing required field(s): " + ", ".join(missing)}), 400
    if urgency not in URGENCIES:
        return jsonify({"error": "urgency must be one of: " + ", ".join(URGENCIES)}), 400

    # GPS position is optional, but if it is sent it must be valid (and come as a pair).
    try:
        latitude = read_coordinate(data.get("latitude"), -90, 90, "latitude")
        longitude = read_coordinate(data.get("longitude"), -180, 180, "longitude")
    except ValueError as error:
        return jsonify({"error": str(error)}), 400
    if (latitude is None) != (longitude is None):
        return jsonify({"error": "latitude and longitude must be sent together"}), 400

    access_token = secrets.token_urlsafe(16)
    created_at = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    # The ? marks are placeholders. They keep user input safe from SQL injection.
    cursor = conn.execute(
        """
        INSERT INTO requests (name, phone, problem, description, location, urgency, status, created_at,
                              latitude, longitude, access_token)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (name, phone, problem, description, location, urgency, STATUSES[0], created_at,
         latitude, longitude, access_token),
    )
    conn.commit()
    new_id = cursor.lastrowid
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (new_id,)).fetchone()
    conn.close()

    # This line appears in the terminal where you ran "python app.py".
    # (We do not print the GPS numbers - they are private.)
    print(f"[HelpHub] NEW request #{new_id} saved: {problem} | {location} | {urgency} | GPS: {'yes' if latitude is not None else 'no'}")

    # The creator gets the secret token ONCE, here. Their browser keeps it.
    result = public_dict(row, True)
    result["access_token"] = access_token
    return jsonify(result), 201  # 201 means "created"


@app.route("/api/requests", methods=["GET"])
def list_requests():
    """Return all help requests, newest first."""
    conn = get_db()
    rows = conn.execute("SELECT * FROM requests ORDER BY id DESC").fetchall()
    conn.close()
    # The public list never contains GPS positions.
    return jsonify([public_dict(r, False) for r in rows])


@app.route("/api/requests/<int:request_id>", methods=["GET"])
def get_request(request_id):
    """Return one request by its id."""
    conn = get_db()
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    conn.close()
    if row is None:
        return jsonify({"error": "Request not found"}), 404
    return jsonify(public_dict(row, can_see_location(row)))


@app.route("/api/requests/<int:request_id>/status", methods=["PUT"])
def update_status(request_id):
    """Change the status of a request. Send JSON like {"status": "Completed"}."""
    data = request.get_json(silent=True) or {}
    status = str(data.get("status", "")).strip()

    if status not in STATUSES:
        return jsonify({"error": "status must be one of: " + ", ".join(STATUSES)}), 400

    conn = get_db()
    existing = conn.execute("SELECT status FROM requests WHERE id = ?", (request_id,)).fetchone()
    if existing is None:
        conn.close()
        return jsonify({"error": "Request not found"}), 404
    # A finished request (Completed / Cancelled) can't be changed any more.
    if existing["status"] in FINISHED and existing["status"] != status:
        conn.close()
        return jsonify({"error": "This request is already " + existing["status"] + " and can't be changed."}), 409
    # Status only moves forward: Searching -> Helper Found -> On The Way -> Help Started -> Completed.
    if STATUSES.index(status) < STATUSES.index(existing["status"]):
        conn.close()
        return jsonify({"error": "Status can't go back from " + existing["status"] + " to " + status + "."}), 409
    conn.execute("UPDATE requests SET status = ? WHERE id = ?", (status, request_id))
    conn.commit()
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    conn.close()
    print(f"[HelpHub] Request #{request_id} status changed to: {status}")
    return jsonify(public_dict(row, can_see_location(row)))


@app.route("/api/requests/open", methods=["GET"])
def open_requests():
    """
    For the Helper Dashboard: every request that is still 'Searching for help'.
    Most urgent first, then oldest first. The user's phone number is NOT included
    here - a helper only gets it after accepting the request.
    """
    conn = get_db()
    rows = conn.execute(
        """
        SELECT * FROM requests
        WHERE status = ?
        ORDER BY CASE urgency WHEN 'Urgent' THEN 0 WHEN 'Soon' THEN 1 ELSE 2 END, id ASC
        """,
        (STATUSES[0],),
    ).fetchall()
    conn.close()
    result = []
    for r in rows:
        item = public_dict(r, False)      # GPS stays hidden until a helper accepts
        item.pop("phone", None)
        result.append(item)
    return jsonify(result)


@app.route("/api/requests/mine", methods=["GET"])
def my_jobs():
    """
    For the Helper Dashboard: the jobs THIS helper accepted that are not finished yet.
    Call it like: /api/requests/mine?helper_phone=9876500001
    """
    phone = request.args.get("helper_phone", "").strip()
    if not phone:
        return jsonify({"error": "helper_phone is required"}), 400
    conn = get_db()
    rows = conn.execute(
        """
        SELECT * FROM requests
        WHERE helper_phone = ? AND status NOT IN ('Completed', 'Cancelled')
        ORDER BY id DESC
        """,
        (phone,),
    ).fetchall()
    conn.close()
    # These rows belong to this helper, so they may see the GPS position.
    return jsonify([public_dict(r, True) for r in rows])


@app.route("/api/requests/<int:request_id>/accept", methods=["PUT"])
def accept_request(request_id):
    """
    A helper accepts a request.
    Send JSON like: {"helper_name": "...", "helper_phone": "...", "helper_vehicle": "..."}
    The status becomes 'Helper Found'.
    """
    data = request.get_json(silent=True) or {}
    helper_name = str(data.get("helper_name", "")).strip()
    helper_phone = str(data.get("helper_phone", "")).strip()
    helper_vehicle = str(data.get("helper_vehicle", "")).strip()

    if not helper_name or not helper_phone:
        return jsonify({"error": "helper_name and helper_phone are required"}), 400

    accepted_at = datetime.now(timezone.utc).isoformat()

    conn = get_db()
    # "WHERE status = 'Searching for help'" means only ONE helper can win a request,
    # even if two helpers press Accept at the same moment.
    cursor = conn.execute(
        """
        UPDATE requests
        SET status = ?, helper_name = ?, helper_phone = ?, helper_vehicle = ?, accepted_at = ?
        WHERE id = ? AND status = ?
        """,
        (STATUSES[1], helper_name, helper_phone, helper_vehicle, accepted_at, request_id, STATUSES[0]),
    )
    conn.commit()
    row = conn.execute("SELECT * FROM requests WHERE id = ?", (request_id,)).fetchone()
    conn.close()

    if cursor.rowcount == 0:
        if row is None:
            return jsonify({"error": "Request not found"}), 404
        return jsonify({"error": "This request is no longer open (it is already " + row["status"] + ")."}), 409

    print(f"[HelpHub] Request #{request_id} ACCEPTED by {helper_name}")
    return jsonify(public_dict(row, True))   # the helper who just accepted may see the position


@app.route("/api/requests", methods=["DELETE"])
def delete_all_requests():
    """Extra: delete every request (used by 'Clear request history' in Profile)."""
    conn = get_db()
    conn.execute("DELETE FROM requests")
    conn.commit()
    conn.close()
    return jsonify({"message": "All requests deleted"})


# ---------------------------------------------------------------------------
# 5. Start the server
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    init_db()  # make sure database.db and the table exist
    # debug=True restarts the server automatically when you edit this file.
    app.run(host="127.0.0.1", port=5000, debug=True)
