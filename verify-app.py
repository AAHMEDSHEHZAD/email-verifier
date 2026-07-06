import csv
import io
import re
import uuid
import threading
import smtplib
import dns.resolver
from flask import Flask, request, jsonify, Response
from flask_cors import CORS
from tempfile import NamedTemporaryFile
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import wraps

app = Flask(__name__)
CORS(app)

print("🔥 VERIFIER RUNNING - Email Verifier 🔥")

# ---------------- CONFIG ----------------
API_KEY = "1122334455667788"  # <-- Your API key here
EMAIL_REGEX = re.compile(r"[^@]+@[^@]+\.[^@]+")
DISPOSABLE_DOMAINS = {"mailinator.com", "10minutemail.com", "guerrillamail.com"}
ROLE_BASED_PREFIXES = {"info", "support", "admin", "sales", "contact"}

data = {}
MX_CACHE = {}

from flask import render_template

@app.route("/")
def home():
    return render_template("index.html")


# ---------------- API KEY DECORATOR ----------------
def require_api_key(func):
    @wraps(func)
    def wrapper(*args, **kwargs):
        key = request.headers.get("x-api-key")
        if key != API_KEY:
            return jsonify({"error": "Unauthorized"}), 401
        return func(*args, **kwargs)
    return wrapper

# ---------------- MX LOOKUP ----------------
def get_mx(domain):
    if domain in MX_CACHE:
        return MX_CACHE[domain]
    records = dns.resolver.resolve(domain, "MX")
    mx = str(records[0].exchange)
    MX_CACHE[domain] = mx
    return mx

# ---------------- EMAIL CHECK ----------------
def check_email(email):
    if not EMAIL_REGEX.match(email):
        return "invalid", "bad_syntax"

    local, domain = email.split("@", 1)

    if domain.lower() in DISPOSABLE_DOMAINS:
        return "invalid", "disposable_domain"

    if local.lower() in ROLE_BASED_PREFIXES:
        return "invalid", "role_based"

    try:
        mx_record = get_mx(domain)
    except Exception:
        return "invalid", "no_mx"

    def smtp_rcpt(address):
        try:
            server = smtplib.SMTP(timeout=4)
            server.connect(mx_record)
            server.helo("example.com")
            server.mail("verifier@example.com")
            code, _ = server.rcpt(address)
            server.quit()
            return code
        except Exception:
            return None

    # Catch-all test
    fake_code = smtp_rcpt(f"doesnotexist123@{domain}")
    if fake_code == 250:
        return "risky", "catch_all_domain"

    # Real email test
    code = smtp_rcpt(email)

    if code == 250:
        return "valid", "smtp_ok"
    if code is None:
        return "risky", "smtp_timeout"
    if code in [421, 450, 451, 452, 503]:
        return "risky", f"smtp_soft_fail_{code}"
    if code == 550:
        return "invalid", "smtp_reject"

    return "invalid", f"smtp_{code}"

# ---------------- VERIFY ROUTE ----------------
@app.route("/verify", methods=["POST"])
@require_api_key
def verify():
    if 'file' not in request.files:
        return jsonify({"error": "No file uploaded"}), 400

    file = request.files["file"]
    content = file.read().decode("utf-8")

    rows = list(csv.DictReader(io.StringIO(content)))
    total = len(rows)
    email_field = next((f for f in rows[0].keys() if f.lower() == "email"), None)

    output = io.StringIO()
    fieldnames = list(rows[0].keys()) + ["status", "reason"]
    writer = csv.DictWriter(output, fieldnames=fieldnames)
    writer.writeheader()

    job_id = str(uuid.uuid4())
    data[job_id] = {
        "progress": 0,
        "row": 0,
        "total": total,
        "log": "",
        "cancel": False,
        "output": output,
        "writer": writer,
        "filename": file.filename
    }

    def run():
        def process(args):
            i, row = args
            if data[job_id]["cancel"]:
                return None

            email = (row.get(email_field) or "").strip()
            if not email:
                status, reason = "invalid", "empty_email"
            else:
                status, reason = check_email(email)

            row["status"] = status
            row["reason"] = reason
            return i, row, email, status, reason

        with ThreadPoolExecutor(max_workers=6) as executor:
            futures = {executor.submit(process, (i, row)): i for i, row in enumerate(rows, start=1)}
            for future in as_completed(futures):
                result = future.result()
                if not result:
                    break
                i, row, email, status, reason = result
                writer.writerow(row)
                percent = int((i / total) * 100)
                data[job_id].update({
                    "progress": percent,
                    "row": i,
                    "log": f"✅ {email} → {status} ({reason})"
                })

        output.seek(0)
        temp = NamedTemporaryFile(delete=False, suffix=".csv", mode="w+", newline="")
        temp.write(output.read())
        temp.flush()
        data[job_id]["file_path"] = temp.name

    threading.Thread(target=run).start()
    return jsonify({"job_id": job_id})

# ---------------- PROGRESS ----------------
@app.route("/progress")
@require_api_key
def progress():
    job_id = request.args.get("job_id")
    d = data.get(job_id, {})
    return jsonify({
        "percent": d.get("progress", 0),
        "row": d.get("row", 0),
        "total": d.get("total", 0)
    })

# ---------------- LOG ----------------
@app.route("/log")
@require_api_key
def log():
    job_id = request.args.get("job_id")
    return Response(data.get(job_id, {}).get("log", ""), mimetype="text/plain")

# ---------------- CANCEL ----------------
@app.route("/cancel", methods=["POST"])
@require_api_key
def cancel():
    job_id = request.args.get("job_id")
    if job_id in data:
        data[job_id]["cancel"] = True
    return "", 204

# ---------------- DOWNLOAD ----------------
@app.route("/download")
@require_api_key
def download():
    job_id = request.args.get("job_id")
    filter_type = request.args.get("type", "all")
    job = data.get(job_id)

    if not job:
        return "Invalid job ID", 404

    job["output"].seek(0)
    reader = list(csv.DictReader(job["output"]))

    if filter_type == "valid":
        filtered = [r for r in reader if r["status"] == "valid"]
    elif filter_type == "risky":
        filtered = [r for r in reader if r["status"] == "risky"]
    elif filter_type == "risky_invalid":
        filtered = [r for r in reader if r["status"] in ("risky", "invalid")]
    else:
        filtered = reader

    output = io.StringIO()
    writer = csv.DictWriter(output, fieldnames=reader[0].keys())
    writer.writeheader()
    writer.writerows(filtered)

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="text/csv",
        headers={"Content-Disposition": f"attachment; filename={filter_type}-galadon-{job['filename']}"}
    )

# ---------------- RUN ----------------
if __name__ == "__main__":
    app.run(debug=True, port=5050)
