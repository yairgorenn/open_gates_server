from flask import Flask, request, jsonify
import os, time, json
import logging
from urllib.parse import urlsplit
from datetime import datetime
import redis
import requests
import uuid
from zoneinfo import ZoneInfo

app = Flask(__name__)
app.logger.setLevel(logging.INFO)

# =========================
# ENV
# =========================
DEVICE_SECRET = os.getenv("DEVICE_SECRET")
REDIS_URL = os.getenv("REDIS_URL")
WAKE_MODE = os.getenv("WAKE_MODE", "polling").strip().lower()
WEBHOOK_URL = os.getenv("WEBHOOK_URL", "").strip()

if WAKE_MODE not in ("webhook", "polling"):
    raise ValueError("WAKE_MODE must be webhook or polling")
if WAKE_MODE == "webhook":
    parsed = urlsplit(WEBHOOK_URL)
    if parsed.scheme != "https" or not parsed.hostname:
        raise ValueError("WEBHOOK_URL must be a valid HTTPS URL in webhook mode")

app.logger.info("OpenGate wake mode: %s", WAKE_MODE)

USERS_JSON = os.getenv("USERS_JSON")
if not USERS_JSON:
    raise ValueError("USERS_JSON missing")

USERS = json.loads(USERS_JSON)
rdb = redis.from_url(REDIS_URL, decode_responses=True)

# =========================
# CONFIG
# =========================
TASK_TTL = 35        # Max lifetime of a task (seconds)
CLIENT_TIMEOUT = 25  # Client-side timeout (seconds)
RESULT_TTL = 10      # Result retention time (seconds)

K_TASK   = "gate:task"
K_RESULT = "gate:result"
K_LOCK   = "gate:lock"

# =========================
# GATES
# =========================
GATES = [
    {"name": "Main",      "phone_number": "972505471743", "open_hours": [{"from":"00:00","to":"23:59"}]},
    {"name": "Gay",       "phone_number": "972503403742", "open_hours": [{"from":"00:00","to":"23:59"}]},
    {"name": "Enter",     "phone_number": "972503924081", "open_hours": [{"from":"05:20","to":"21:00"}]},
    {"name": "Exit",      "phone_number": "972503924106", "open_hours": [{"from":"05:20","to":"21:00"}]},
    {"name": "EinCarmel", "phone_number": "972542688743", "open_hours": [{"from":"00:00","to":"23:59"}]},
    {"name": "Almagor",   "phone_number": "972503817647", "open_hours": [{"from":"00:00","to":"23:59"}]},
    {"name": "DombiBack", "phone_number": "972546913811", "open_hours": [{"from":"00:00","to":"23:59"}]},
]


def get_gate(name):
    """Return gate definition by name."""
    return next((g for g in GATES if g["name"] == name), None)


def gate_is_open_now(name):
    """Check if gate is currently within allowed opening hours (Israel time)."""
    gate = get_gate(name)
    if not gate:
        return False

    now = datetime.now(ZoneInfo("Asia/Jerusalem")).time()

    for r in gate["open_hours"]:
        start = datetime.strptime(r["from"], "%H:%M").time()
        end = datetime.strptime(r["to"], "%H:%M").time()

        if start <= now <= end:
            return True

    return False


def wake_phone():
    """Notify MacroDroid that a task exists; never send gate data."""
    if WAKE_MODE == "polling":
        return

    try:
        response = requests.get(
            WEBHOOK_URL,
            timeout=(1, 2),
            allow_redirects=False
        )
        if 200 <= response.status_code < 300:
            app.logger.info("Webhook accepted (HTTP %s)", response.status_code)
        else:
            app.logger.warning("Webhook rejected (HTTP %s); task remains pending",
                               response.status_code)
    except requests.RequestException as exc:
        # Do not log the URL: it contains the MacroDroid webhook secret.
        # Delivery may have occurred even if the HTTP response was lost.
        app.logger.warning("Webhook request failed (%s); task remains pending",
                           type(exc).__name__)


def send_pushbullet(title, body):
    """
    Send a Pushbullet notification.
    Best-effort only (failures are ignored).
    """
    api_key = os.getenv("PUSHBULLET_API_KEY")
    if not api_key:
        return

    try:
        requests.post(
            "https://api.pushbullet.com/v2/pushes",
            headers={
                "Access-Token": api_key,
                "Content-Type": "application/json"
            },
            json={
                "type": "note",
                "title": title,
                "body": body
            },
            timeout=5
        )
    except Exception:
        # Never break main flow because of notification failure
        pass


def log_gate_open(user, token, gate_name):
    """
    Store a gate open log entry in Redis.

    Each log is stored as a standalone key with a 30-day TTL.
    This function must NEVER affect the main flow.
    """
    try:
        ts = int(time.time())
        log_key = f"gate:log:{ts}:{uuid.uuid4().hex[:6]}"

        log_entry = {
            "user": user.get("name", "unknown"),
            "token": token,
            "gate": gate_name,
            "time": ts
        }

        rdb.setex(
            log_key,
            30 * 24 * 3600,  # 30 days
            json.dumps(log_entry)
        )

    except Exception:
        # Logging must never break the system
        pass

# =========================
# ROUTES
# =========================

@app.route("/", methods=["GET"])
def home():
    """Health check."""
    return jsonify({"status": "ok"}), 200


@app.route("/allowed_gates", methods=["GET"])
def allowed_gates():
    """Return gates allowed for the given user token."""
    token = request.args.get("token")
    user = next((u for u in USERS if u["token"] == token), None)
    if not user:
        return jsonify({"error": "invalid token"}), 401

    if user["allowed_gates"] == "ALL":
        return jsonify({"allowed": [g["name"] for g in GATES]}), 200

    return jsonify({"allowed": user["allowed_gates"]}), 200


@app.route("/open", methods=["POST"])
def open_gate():
    """
    Create a new gate open task.
    Redis lock acquisition is atomic, so repeated/parallel button presses
    cannot create or overwrite more than one active task.
    """
    data = request.get_json(force=True) or {}
    token = data.get("token")
    gate_name = data.get("gate")

    if not token or not gate_name:
        return jsonify({"error": "token and gate required"}), 400

    user = next((u for u in USERS if u["token"] == token), None)
    if not user:
        return jsonify({"error": "invalid token"}), 401

    if user["allowed_gates"] != "ALL" and gate_name not in user["allowed_gates"]:
        return jsonify({"error": "not allowed"}), 403

    if not gate_is_open_now(gate_name):
        return jsonify({"error": "gate closed"}), 403

    gate = get_gate(gate_name)
    if not gate:
        return jsonify({"error": "unknown gate"}), 400

    # Do not start a new task while a previous result is waiting for the client.
    if rdb.exists(K_RESULT):
        return jsonify({"error": "device busy"}), 409

    # Atomic lock: only the first simultaneous request can continue.
    lock_acquired = rdb.set(
        K_LOCK,
        "1",
        nx=True,
        ex=TASK_TTL
    )

    if not lock_acquired:
        return jsonify({"error": "device busy"}), 409

    # Defensive check for an already existing task.
    if rdb.exists(K_TASK):
        rdb.delete(K_LOCK)
        return jsonify({"error": "device busy"}), 409

    task = {
        "task": "open",
        "gate": gate["name"],
        "phone_number": gate["phone_number"],
        "created_at": time.time()
    }

    try:
        rdb.setex(K_TASK, TASK_TTL, json.dumps(task))
    except Exception:
        # Do not leave a stale lock if task creation fails.
        rdb.delete(K_LOCK)
        raise

    # Store audit log after the task was created successfully.
    log_gate_open(user, token, gate_name)

    # Wake only after the task is stored and available to the phone.
    wake_phone()

    return jsonify({"status": "task_created"}), 200


@app.route("/phone_task", methods=["GET"])
def phone_task():
    """
    Called by the phone after a webhook or during polling mode.
    Returns an open task if available, otherwise 'none'.
    """
    secret = request.args.get("device_secret")
    if secret != DEVICE_SECRET:
        return jsonify({"error": "unauthorized"}), 403

    task = rdb.get(K_TASK)
    if not task:
        return jsonify({"task": "none"}), 200

    return jsonify(json.loads(task)), 200


@app.route("/confirm", methods=["POST"])
def confirm():
    """
    Called by the phone after execution.
    Closes the task and publishes a short-lived result.
    """
    data = request.get_json(force=True) or {}

    if data.get("device_secret") != DEVICE_SECRET:
        return jsonify({"error": "unauthorized"}), 401

    status = data.get("status")
    gate = data.get("gate")

    if status not in ("success", "failed"):
        return jsonify({"error": "invalid status"}), 400

    result = {
        "status": "opened" if status == "success" else "failed",
        "gate": gate,
        "created_at": time.time()
    }

    rdb.delete(K_TASK)
    rdb.delete(K_LOCK)
    rdb.setex(K_RESULT, RESULT_TTL, json.dumps(result))

    return jsonify({"ok": True}), 200


@app.route("/status", methods=["GET"])
def status():
    """
    Client status endpoint.
    Handles result delivery, timeout detection, and readiness.
    """
    now = time.time()

    res = rdb.get(K_RESULT)
    if res:
        result = json.loads(res)
        rdb.delete(K_RESULT)
        return jsonify(result), 200

    task_json = rdb.get(K_TASK)
    if task_json:
        task = json.loads(task_json)

        if now - task["created_at"] > CLIENT_TIMEOUT:
            fail = {
                "status": "failed",
                "gate": task["gate"],
                "reason": "phone_timeout"
            }

            send_pushbullet(
                title="OpenGate - Phone Timeout",
                body=f"Gate '{task['gate']}' was NOT opened.\nReason: phone did not respond within {CLIENT_TIMEOUT}s."
            )

            rdb.delete(K_TASK)
            rdb.delete(K_LOCK)
            rdb.setex(K_RESULT, RESULT_TTL, json.dumps(fail))

            return jsonify(fail), 200

        return jsonify({"status": "pending"}), 200

    return jsonify({"status": "ready"}), 200


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 8080)))
