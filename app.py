from flask import Flask, request, redirect, url_for, flash, render_template, jsonify, session, Response, has_request_context
from werkzeug.utils import secure_filename
import os, re, json, requests, smtplib, secrets, logging
from email.message import EmailMessage
from datetime import datetime, timezone
from threading import Lock
from time import time
from urllib.parse import urlsplit

app = Flask(__name__)
# The backend stores at most this much JSON per upload, counted after the submission
# details are added to it.
MAX_UPLOAD_BYTES = 5 * 1024 * 1024
# The whole request is a little larger than the file: the form's other fields travel with it.
app.config['MAX_CONTENT_LENGTH'] = MAX_UPLOAD_BYTES + 64 * 1024
TOO_LARGE_MESSAGE = "File too large. Max 5MB, including the submission details added to it."

# app.logger defaults to WARNING under gunicorn in production; bump to INFO so the
# per-upload forward outcome (logged below) is visible in the production log stream.
if not app.debug:
    app.logger.setLevel(logging.INFO)

API_KEY = os.environ.get("HRFUNC_API_KEY")
ACCESS_CLIENT_ID = os.environ.get("HRFUNC_ACCESS_CLIENT_ID")
ACCESS_CLIENT_SECRET = os.environ.get("HRFUNC_ACCESS_CLIENT_SECRET")
app.secret_key = os.environ.get("SECRET_KEY")
# No trailing slash: the backend redirects "/upload_json/" to "/upload_json", and
# redirects are treated as failures (see forward_to_backend).
UPLOAD_URL = (os.environ.get("HRFUNC_UPLOAD_URL") or "").strip().rstrip("/") or None
TIMESTAMP_SUFFIX_FORMAT = "%Y-%m-%d_%H-%M-%S"
RATE_LIMIT_SECONDS = 5
_last_upload_attempt = {}
_rate_limit_lock = Lock()

if not UPLOAD_URL:
    # Fail loud at startup: with no backend URL, every upload posts to None and
    # dies in the forward try/except below with only a generic flash and no log.
    # This surfaces the misconfig once at boot so an operator notices on deploy.
    app.logger.warning(
        "HRFUNC_UPLOAD_URL is not set — uploads will fail until it is configured."
    )


@app.context_processor
def inject_seo_defaults():
    """Provide canonical URL and home URL helpers to templates."""
    if not has_request_context():
        return {}
    base_url = request.url_root.rstrip("/")
    canonical = f"{base_url}{request.path}"
    return {
        "default_canonical": canonical,
        "site_home_url": url_for("home", _external=True),
    }


@app.route("/robots.txt")
def robots_txt():
    """Expose robots.txt directing crawlers to the sitemap."""
    sitemap_url = url_for("sitemap_xml", _external=True)
    lines = [
        "User-agent: *",
        "Allow: /",
        "Disallow: /QA",
        f"Sitemap: {sitemap_url}",
    ]
    return Response("\n".join(lines), mimetype="text/plain")


@app.route("/sitemap.xml")
def sitemap_xml():
    """Dynamic sitemap so search engines prioritize the homepage."""
    # Order matters: index first, then high-value sections.
    endpoints = [
        ("home", "1.0"),
        ("hrfunc_guide", "0.9"),
        ("hrtree_guide", "0.9"),
        ("hrf_upload", "0.9"),
        ("developers", "0.4"),
        ("experimental_contexts", "0.6"),
        ("about", "0.4"),
        ("contact", "0.4"),
    ]
    url_entries = []
    lastmod = datetime.now(timezone.utc).date().isoformat()
    for endpoint, priority in endpoints:
        try:
            loc = url_for(endpoint, _external=True)
        except Exception:
            continue
        url_entries.append(
            f"""
    <url>
        <loc>{loc}</loc>
        <lastmod>{lastmod}</lastmod>
        <changefreq>weekly</changefreq>
        <priority>{priority}</priority>
    </url>"""
        )

    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
        f'{"".join(url_entries)}\n'
        "</urlset>"
    )
    return Response(xml, mimetype="application/xml")


def _send_email(msg):
    """Deliver a pre-built EmailMessage via the configured SMTP server."""
    smtp_host = os.environ.get("SMTP_HOST")
    smtp_port = int(os.environ.get("SMTP_PORT", "587"))
    smtp_user = os.environ.get("SMTP_USER")
    smtp_password = os.environ.get("SMTP_PASSWORD")

    if not smtp_host:
        app.logger.warning("Skipping email send, SMTP_HOST not configured.")
        return

    try:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=10) as server:
            if smtp_user and smtp_password:
                server.starttls()
                server.login(smtp_user, smtp_password)
            server.send_message(msg)
    except OSError:
        app.logger.exception("Unable to send email.")


def send_confirmation_email(recipient, submission_metadata):
    """Send a confirmation email acknowledging receipt of the HRF submission."""
    if not recipient:
        return

    from_email = os.environ.get("SMTP_FROM_EMAIL")
    if not from_email:
        app.logger.warning("Skipping confirmation email, SMTP_FROM_EMAIL not configured.")
        return

    msg = EmailMessage()
    msg["Subject"] = "HRF Submission Received"
    msg["From"] = from_email
    msg["To"] = recipient

    subset_value = (submission_metadata.get("dataset_subset") or "").strip().lower()
    if subset_value == "no":
        extra_note = (
            "We noticed this upload represents your full dataset. "
            "If you have the time, we encourage estimating HRFs from meaningful subsets "
            "(e.g., by demographic or condition) and sharing these estimated as well. These "
            "HRFs estimated from subsets help improve their representaiton in science through "
            "higher accuracy neural activity representation and improve downstream analyses."
        )
    elif subset_value == "yes":
        extra_note = (
            "Thank you for going the extra mile to estimate HRFs from a subset of your data. "
            "These nuanced contributions deepen our shared understanding of variability and improves "
            "representation in science of subjects estimated from through enhanced neural activity "
            "estimation."
        )
    else:
        extra_note = ""

    extra_note_block = f"{extra_note}\n\n" if extra_note else ""

    body = (
        f"Hello {submission_metadata.get('name', 'researcher')},\n\n"
        "Thank you for submitting your HRF estimates to HRfunc. We truly appreciate your "
        "contributions to the HRtree! Each HRF you share helps us understand hemodynamic "
        "response variability and supports more accurate neural activity estimation.\n\n"
        f"We successfully received your file '{submission_metadata.get('stored_filename')}'. "
        "At your earliest convenience, please review the details below and let us know at "
        "help@hrfunc.org if anything needs correction.\n\n"
        "Submission details:\n"
        f"  Study: {submission_metadata.get('study', 'N/A')}\n"
        f"  Area Codes: {submission_metadata.get('area_codes', 'N/A')}\n"
        f"  DOI: {submission_metadata.get('doi', 'N/A')}\n"
        f"  Email: {submission_metadata.get('email', 'N/A')}\n"
        f"  Phone Number: {submission_metadata.get('phone', 'N/A')}\n"
        f"  Dataset Ownership: {submission_metadata.get('dataset_ownership', 'N/A')}\n"
        f"  Dataset Permission: {submission_metadata.get('dataset_permission', 'N/A')}\n"
        f"  Dataset Owner: {submission_metadata.get('dataset_owner', 'N/A')}\n"
        f"  Dataset Owner Email: {submission_metadata.get('dataset_contact', 'N/A')}\n"
        f"  Used Unaltered HRfunc: {submission_metadata.get('hrfunc_standard', 'N/A')}\n"
        f"  Dataset Subset: {submission_metadata.get('dataset_subset', 'N/A')}\n"
        f"  HRfunc Modifications: {submission_metadata.get('hrfunc_modifications', 'N/A') or 'N/A'}\n"
        f"  Uploaded at (UTC): {submission_metadata.get('uploaded_at', 'N/A')}\n\n"
        "HRF experimental context:\n"
        f"  Task: {submission_metadata.get('task', 'N/A')}\n"
        f"  Condition(s): {submission_metadata.get('conditions', 'N/A')}\n"
        f"  Stimuli: {submission_metadata.get('stimuli', 'N/A')}\n"
        f"  Stimuli Medium: {submission_metadata.get('medium', 'N/A')}\n"
        f"  Stimuli Intensity: {submission_metadata.get('intensity', 'N/A')}\n"
        f"  Protocol: {submission_metadata.get('protocol', 'N/A')}\n"
        f"  Age: {submission_metadata.get('age', 'N/A')}\n"
        f"  Demographics: {submission_metadata.get('demographics', 'N/A')}\n"
        f"  Health Status: {submission_metadata.get('health-status', 'N/A')}\n"
        f"  Additional Comment: {submission_metadata.get('comment', 'N/A') or 'N/A'}\n\n"
        f"{extra_note_block}"
        "We greatly appreciate your contribution to the HRfunc community and "
        "cannot wait to hear about the insights you uncover!\n\n"
        "Best,\n"
        "The HRfunc Team"
    )
    msg.set_content(body)
    _send_email(msg)


def send_submission_notification(submission_metadata, payload_bytes):
    """Notify the HRfunc team of a new submission and attach the JSON as a fail-safe.

    The attached payload is the augmented body (raw HRF data + `_hrf_submission`
    envelope), so even if both upload backends ever drop the file we still have
    a complete copy in the inbox.
    """
    recipient = os.environ.get("SUBMISSIONS_NOTIFY_EMAIL")
    from_email = os.environ.get("SMTP_FROM_EMAIL")
    if not recipient or not from_email:
        return

    stored_filename = submission_metadata.get("stored_filename") or "hrf_submission.json"
    study = submission_metadata.get("study") or "unknown study"

    msg = EmailMessage()
    msg["Subject"] = f"New HRF submission: {study}"
    msg["From"] = from_email
    msg["To"] = recipient

    body = (
        "A new HRF submission was received.\n\n"
        "Submitter:\n"
        f"  Name: {submission_metadata.get('name', 'N/A')}\n"
        f"  Email: {submission_metadata.get('email', 'N/A')}\n"
        f"  Phone: {submission_metadata.get('phone', 'N/A')}\n\n"
        "Study:\n"
        f"  Study: {submission_metadata.get('study', 'N/A')}\n"
        f"  Area Codes: {submission_metadata.get('area_codes', 'N/A')}\n"
        f"  DOI: {submission_metadata.get('doi', 'N/A')}\n"
        f"  Dataset Ownership: {submission_metadata.get('dataset_ownership', 'N/A')}\n"
        f"  Dataset Permission: {submission_metadata.get('dataset_permission', 'N/A')}\n"
        f"  Dataset Owner: {submission_metadata.get('dataset_owner', 'N/A')}\n"
        f"  Dataset Owner Email: {submission_metadata.get('dataset_contact', 'N/A')}\n"
        f"  Used Unaltered HRfunc: {submission_metadata.get('hrfunc_standard', 'N/A')}\n"
        f"  HRfunc Modifications: {submission_metadata.get('hrfunc_modifications', 'N/A') or 'N/A'}\n"
        f"  Dataset Subset: {submission_metadata.get('dataset_subset', 'N/A')}\n\n"
        "Experimental context:\n"
        f"  Task: {submission_metadata.get('task', 'N/A')}\n"
        f"  Condition(s): {submission_metadata.get('conditions', 'N/A')}\n"
        f"  Stimuli: {submission_metadata.get('stimuli', 'N/A')}\n"
        f"  Stimuli Medium: {submission_metadata.get('medium', 'N/A')}\n"
        f"  Stimuli Intensity: {submission_metadata.get('intensity', 'N/A')}\n"
        f"  Protocol: {submission_metadata.get('protocol', 'N/A')}\n"
        f"  Age: {submission_metadata.get('age', 'N/A')}\n"
        f"  Demographics: {submission_metadata.get('demographics', 'N/A')}\n"
        f"  Health Status: {submission_metadata.get('health-status', 'N/A')}\n"
        f"  Additional Comment: {submission_metadata.get('comment', 'N/A') or 'N/A'}\n\n"
        "Upload:\n"
        f"  Original Filename: {submission_metadata.get('original_filename', 'N/A')}\n"
        f"  Stored Filename: {stored_filename}\n"
        f"  Uploaded at (UTC): {submission_metadata.get('uploaded_at', 'N/A')}\n\n"
        "The full augmented HRF JSON (data + submission envelope) is attached.\n"
    )
    msg.set_content(body)
    msg.add_attachment(
        payload_bytes,
        maintype="application",
        subtype="json",
        filename=stored_filename,
    )
    _send_email(msg)


def forward_to_backend(url, filename, payload_bytes):
    """POST the augmented HRF JSON to the configured upload backend.

    Redirects are not followed. An access gate can redirect to a login page:
    following it would turn the POST into a GET that returns 200, and would send
    the API key to another host.
    """
    headers = {"x-api-key": API_KEY}
    if ACCESS_CLIENT_ID and ACCESS_CLIENT_SECRET:
        headers["CF-Access-Client-Id"] = ACCESS_CLIENT_ID
        headers["CF-Access-Client-Secret"] = ACCESS_CLIENT_SECRET
    return requests.post(
        url,
        files={"jsonFile": (filename, payload_bytes)},
        headers=headers,
        timeout=10,
        allow_redirects=False,
    )


def backend_confirmed(resp):
    """True only if the backend says it stored the upload.

    The backend answers a stored upload with 200 and {"ok": true, ...}. A 200 alone
    isn't enough: a proxy or login page can return one too.
    """
    if resp.status_code != 200:
        return False
    try:
        body = resp.json()
    except ValueError:
        return False
    return isinstance(body, dict) and body.get("ok") is True


def failure_reason(resp):
    """What to tell the researcher about an upload that wasn't confirmed.

    The backend's own errors are plain text written to be shown. Anything else (a
    gateway error or login page, an unexpected body) is not for users.
    """
    is_plain_text = resp.headers.get("Content-Type", "").startswith("text/plain")
    if resp.status_code >= 400 and is_plain_text and resp.text.strip():
        return resp.text
    return (
        "the upload service did not confirm that it stored your file. "
        "Please try again later, or contact us if this keeps happening."
    )


@app.route("/")
def home():
    return render_template("index.html")

@app.route("/developers")
def developers():
    return render_template("developers.html")

@app.route("/contact")
def contact():
    return render_template("contact.html")

@app.route("/about")
def about():
    return render_template("about.html")

@app.route("/hrfunc_paper")
def hrfunc_paper():
    return render_template("hrfunc_paper.html")

@app.route("/hrfunc_guide")
def hrfunc_guide():
    return render_template("hrfunc_guide.html")

@app.route("/hrtree_guide")
def hrtree_guide():
    return render_template("hrtree_guide.html")

@app.route("/QA")
def QA():
    return render_template("QA.html")

@app.route("/experimental_contexts")
def experimental_contexts():
    return render_template("experimental_contexts.html")

@app.route("/hrf_upload")
def hrf_upload():
    return render_template("hrf_upload.html")

def neutralize_sources(data):
    """Replace identifying `estimate_sources` labels in parsed HRF JSON, in place.

    HRfunc 1.3.1 labels each estimate with the scan's full local path, and scripts
    can use any label, such as a participant ID. Each distinct label becomes
    `source_N`, the same one throughout the file, so the number of subjects stays
    visible. Labels that are all `source_N` already are kept.
    """
    label_lists = []
    pending = [data]
    while pending:
        value = pending.pop()
        if isinstance(value, dict):
            children = []
            for key, child in value.items():
                if key == "estimate_sources" and isinstance(child, list):
                    label_lists.append(child)
                else:
                    children.append(child)
            pending.extend(reversed(children))
        elif isinstance(value, list):
            pending.extend(reversed(value))

    labels = dict.fromkeys(str(x) for group in label_lists for x in group if x is not None)
    if all(re.fullmatch(r"source_[0-9]+", label) for label in labels):
        return
    neutral = {label: f"source_{i}" for i, label in enumerate(labels, start=1)}
    for group in label_lists:
        group[:] = [None if x is None else neutral[str(x)] for x in group]


@app.errorhandler(413)
def request_too_large(_error):
    """An upload over the size limit gets the form back with a reason, not a bare error page."""
    flash(TOO_LARGE_MESSAGE, "error")
    return redirect(url_for("hrf_upload"))


@app.route("/upload_json", methods=["POST"])
def upload_json():
    # ---- Simple per-client rate limit ----
    client_id = (request.headers.get("X-Forwarded-For") or request.remote_addr or "unknown").split(",")[0].strip()
    now = time()
    last_attempt_session = session.get("last_upload_attempt")
    if last_attempt_session and (now - last_attempt_session) < RATE_LIMIT_SECONDS:
        wait_remaining = RATE_LIMIT_SECONDS - (now - last_attempt_session)
        flash(f"Please wait {wait_remaining:.1f} more seconds before uploading another file.", "error")
        return redirect(url_for("hrf_upload"))

    with _rate_limit_lock:
        last_attempt = _last_upload_attempt.get(client_id)
        if last_attempt and (now - last_attempt) < RATE_LIMIT_SECONDS:
            wait_remaining = RATE_LIMIT_SECONDS - (now - last_attempt)
            flash(f"Please wait {wait_remaining:.1f} more seconds before uploading another file.", "error")
            return redirect(url_for("hrf_upload"))
        _last_upload_attempt[client_id] = now
    session["last_upload_attempt"] = now

    # ---- Extract file ----
    file = request.files.get("jsonFile")
    if not file or not file.filename.lower().endswith(".json"):
        flash("Invalid file. Must be a .json.", "error")
        return redirect(url_for("hrf_upload"))  # redirect to your upload page

    original_filename = secure_filename(file.filename)
    name_root, ext = os.path.splitext(original_filename or "hrf_upload.json")
    ext = ext or ".json"
    if not name_root:  # in case secure_filename strips everything
        name_root = "hrf_upload"
        ext = ".json"
    uploaded_at = datetime.now(timezone.utc)
    timestamp_suffix = uploaded_at.strftime(TIMESTAMP_SUFFIX_FORMAT)
    filename = f"{name_root}_{timestamp_suffix}_{secrets.token_hex(4)}{ext}"

    # ---- Read bytes and validate JSON ----
    original_bytes = file.read()
    try:
        data = json.loads(original_bytes.decode("utf-8"))
    except json.JSONDecodeError:
        flash("Invalid JSON content.", "error")
        return redirect(url_for("hrf_upload"))

    # Before anything is forwarded or emailed: the labels can hold local file paths.
    neutralize_sources(data)

    # ---- Merge submission metadata into payload ----
    submission = request.form.to_dict(flat=True)
    submission.setdefault("area_codes", request.form.get("area-codes", ""))

    submission["hrfunc_modifications"] = request.form.get("hrfunc_extension", "").strip()
    submission["comment"] = request.form.get("comment", "").strip()
    uploaded_at_iso = uploaded_at.isoformat()
    submission_metadata = {
        **submission,
        "uploaded_at": uploaded_at_iso,
        "original_filename": original_filename,
        "stored_filename": filename,
    }

    if isinstance(data, dict):
        data["_hrf_submission"] = submission_metadata
    else:
        data = {
            "hrf_payload": data,
            "_hrf_submission": submission_metadata,
        }

    augmented_bytes = json.dumps(data, separators=(",", ":")).encode("utf-8")

    # Measured on what is sent, not on what was uploaded: the backend counts these bytes,
    # and would refuse the upload only after the researcher had waited for it.
    if len(augmented_bytes) > MAX_UPLOAD_BYTES:
        flash(TOO_LARGE_MESSAGE, "error")
        return redirect(url_for("hrf_upload"))

    # optional: validate structure
    if not isinstance(data, (dict, list)):
        flash("Unexpected JSON structure.", "error")
        return redirect(url_for("hrf_upload"))

    # ---- Forward to API ----
    try:
        try:
            resp = forward_to_backend(UPLOAD_URL, filename, augmented_bytes)
        except requests.exceptions.Timeout:
            # The backend may have stored the upload and only been slow to say so. Sending
            # the same bytes under the same name again is safe: the backend then answers
            # with the row it already has. Reporting a failure here instead would have the
            # researcher submit again under a new name, and the upload stored twice.
            app.logger.warning("upload forward timed out, trying once more filename=%s", filename)
            resp = forward_to_backend(UPLOAD_URL, filename, augmented_bytes)
    except Exception as e:
        # Transport-level failure (DNS, refused, timeout, unset URL). Log it —
        # otherwise the only trace is a flash the operator never sees.
        app.logger.warning("upload forward failed filename=%s error=%s", filename, e)
        flash(f"Error contacting API: {e}", "error")
        return redirect(url_for("hrf_upload"))

    # ---- Handle response ----
    if backend_confirmed(resp):
        app.logger.info("upload forwarded OK filename=%s status=200", filename)
        try:
            send_confirmation_email(submission_metadata.get("email"), submission_metadata)
            send_submission_notification(submission_metadata, augmented_bytes)
            flash(
                f"HRFs '{filename}' from the {submission.get('study', 'unknown')} study "
                f"uploaded successfully, thank you {submission.get('name', 'researcher')}! We will reach out to you as soon as we are able to confirm upload details and confirm HRFs integration into the HRtree.",
                "success",
            )
        except Exception as e:
            app.logger.warning(f"Email send failed for {filename}: {e}")
    else:
        # Not confirmed as stored: a rejection (401/403 from the access gate, 5xx),
        # a redirect to a login page, or a 200 that didn't come from the backend.
        # Only the redirect's host is logged; its query string can carry tokens.
        app.logger.warning(
            "backend rejected upload filename=%s status=%s redirect_host=%s body=%.200s",
            filename, resp.status_code,
            urlsplit(resp.headers.get("Location", "")).netloc or "-", resp.text,
        )
        flash(f"Upload failed: {failure_reason(resp)}", "error")

    return redirect(url_for("hrf_upload"))

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8000))
    app.run(host="0.0.0.0", port=port)
