"""Upload-forward behavior: the frontend proxies HRF uploads to the backend.

These tests pin the contract of the upload-forward code in `app.py`:

- An upload POSTs the augmented JSON to `UPLOAD_URL` with the `x-api-key` header.
- Service-token (`CF-Access-*`) headers are attached when configured.
- The forwarded body carries the `_hrf_submission` envelope of submitter metadata.
- Only a 200 with `"ok": true` counts as stored; redirects are never followed.
- Backend failures (unconfirmed responses or transport errors) surface to the user without
  raising — the request still ends in a redirect.
- Source labels that could identify a scan never reach the backend or the notification email.
"""

from __future__ import annotations

import email.parser
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import requests
import responses
from responses import matchers

UPLOAD_URL = "https://backend.example/upload_json"
API_KEY = "backend-key-abc123"


def _patch_app_config(monkeypatch, flask_app):
    monkeypatch.setattr(flask_app, "UPLOAD_URL", UPLOAD_URL)
    monkeypatch.setattr(flask_app, "API_KEY", API_KEY)


@responses.activate
def test_upload_forwards_to_backend_with_api_key(monkeypatch, client, flask_app, sample_upload):
    """A successful upload makes exactly one call to UPLOAD_URL with the x-api-key."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(
        responses.POST, UPLOAD_URL,
        match=[matchers.header_matcher({"x-api-key": API_KEY})],
        json={"ok": True}, status=200,
    )

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302  # redirect back to upload page
    assert len(responses.calls) == 1
    assert responses.calls[0].request.url.startswith(UPLOAD_URL)


@responses.activate
def test_cf_access_headers_propagated_to_backend(monkeypatch, client, flask_app, sample_upload):
    """When the service-token env vars are set, the CF-Access headers are
    attached to the forwarded request — they're the edge auth that gates the
    backend path."""
    _patch_app_config(monkeypatch, flask_app)
    monkeypatch.setattr(flask_app, "ACCESS_CLIENT_ID", "fake-id-123")
    monkeypatch.setattr(flask_app, "ACCESS_CLIENT_SECRET", "fake-secret-456")
    responses.add(responses.POST, UPLOAD_URL, json={"ok": True}, status=200)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert len(responses.calls) == 1
    sent = responses.calls[0].request
    assert sent.headers["CF-Access-Client-Id"] == "fake-id-123"
    assert sent.headers["CF-Access-Client-Secret"] == "fake-secret-456"


def _extract_json_file_from_multipart(request_body_bytes: bytes, content_type: str) -> dict:
    """Parse the `jsonFile` part out of a multipart/form-data request body.

    Tests need to assert what JSON the frontend actually forwarded to the
    backend (e.g., that the `_hrf_submission` envelope is present). The
    `responses` library exposes the raw request body; we use stdlib's
    `email` module to parse the multipart since it's already in the stdlib.
    """
    # Build a synthetic email-style envelope so email.parser can split parts.
    header_blob = f"Content-Type: {content_type}\r\n\r\n".encode()
    parser = email.parser.BytesParser()
    msg = parser.parsebytes(header_blob + request_body_bytes)
    for part in msg.walk():
        # The jsonFile part has Content-Disposition: form-data; name="jsonFile"
        disposition = part.get("Content-Disposition", "")
        if 'name="jsonFile"' in disposition:
            payload = part.get_payload(decode=True)
            return json.loads(payload.decode("utf-8"))
    raise AssertionError("no jsonFile part found in multipart body")


@responses.activate
def test_backend_receives_hrf_submission_envelope(monkeypatch, client, flask_app, sample_upload):
    """The forwarded body carries the `_hrf_submission` envelope with submitter
    metadata, original_filename, stored_filename, and uploaded_at."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, json={"ok": True}, status=200)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert len(responses.calls) == 1
    body = _extract_json_file_from_multipart(
        responses.calls[0].request.body, responses.calls[0].request.headers["Content-Type"]
    )

    envelope = body["_hrf_submission"]
    assert envelope["study"] == "test-study"
    assert envelope["email"] == "test@example.com"
    assert envelope["doi"] == "10.1000/test.0001"
    assert envelope["original_filename"].endswith(".json")
    assert envelope["stored_filename"].startswith("study_2026-05-11")
    assert envelope["uploaded_at"].startswith("20")  # ISO date with 4-digit year


def _flashes(client):
    """Read pending flash messages out of the session without rendering them.

    The view redirects without following, so flashes stay in the session as
    (category, message) tuples. Asserting on them pins that the 302 came from
    the backend-failure path specifically, not an earlier guard that also
    redirects (rate-limit, bad file, bad JSON)."""
    with client.session_transaction() as sess:
        return sess.get("_flashes", [])


@responses.activate
def test_backend_non_200_surfaces_to_user(monkeypatch, client, flask_app, sample_upload):
    """A backend rejection (non-200) is flashed to the user but doesn't raise —
    the request still ends in the normal redirect."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, body="Invalid API key", status=401)

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302  # frontend still redirects (with an error flash)
    assert len(responses.calls) == 1
    assert any(cat == "error" and "Upload failed" in msg for cat, msg in _flashes(client))


@responses.activate
def test_backend_transport_exception_handled(monkeypatch, client, flask_app, sample_upload):
    """If the backend call raises (e.g., connection refused), the error is
    caught, flashed, and the user sees the normal redirect rather than a 500."""
    _patch_app_config(monkeypatch, flask_app)
    # No mock registered for UPLOAD_URL → responses raises ConnectionError when
    # the forward fires. The view catches it and flashes an error.

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302  # user sees normal redirect, no exception escapes
    assert any(cat == "error" and "Error contacting API" in msg for cat, msg in _flashes(client))
    assert len(responses.calls) == 1, "only a timeout is tried again"


@responses.activate
def test_unset_upload_url_fails_gracefully(monkeypatch, client, flask_app, sample_upload):
    """HRFUNC_UPLOAD_URL is now required (no default). When unset, the forward
    posts to None and raises, which the view catches and flashes — no 500."""
    monkeypatch.setattr(flask_app, "UPLOAD_URL", None)
    monkeypatch.setattr(flask_app, "API_KEY", API_KEY)

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302
    assert any(cat == "error" and "Error contacting API" in msg for cat, msg in _flashes(client))


# ---- Success means the backend confirmed it stored the file ----

LOGIN_URL = "https://login.example/login?token=secret-in-query"


def _record_emails(monkeypatch, flask_app):
    """Replace both success emails with recorders; returns the list of sends."""
    sent = []
    monkeypatch.setattr(
        flask_app, "send_confirmation_email", lambda *a, **k: sent.append("confirmation")
    )
    monkeypatch.setattr(
        flask_app, "send_submission_notification", lambda *a, **k: sent.append("notification")
    )
    return sent


def _assert_reported_as_failure(client, emails):
    flashes = _flashes(client)
    assert [cat for cat, _ in flashes] == ["error"], f"expected one error flash, got {flashes}"
    assert "Upload failed" in flashes[0][1]
    assert "<" not in flashes[0][1], "a web page was shown to the researcher"
    assert emails == [], "the submitter was told the upload was received"


@responses.activate
def test_confirmed_upload_is_reported_as_success(monkeypatch, client, flask_app, sample_upload):
    """The backend's real success body: flash success and send both emails."""
    _patch_app_config(monkeypatch, flask_app)
    emails = _record_emails(monkeypatch, flask_app)
    responses.add(
        responses.POST, UPLOAD_URL,
        json={"ok": True, "id": 7, "stored_filename": "study.json"}, status=200,
    )

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert [cat for cat, _ in _flashes(client)] == ["success"]
    assert emails == ["confirmation", "notification"]


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
@responses.activate
def test_redirect_is_a_failure_and_is_not_followed(
    monkeypatch, client, flask_app, sample_upload, caplog, status
):
    """An access gate can answer with a redirect to its login page. Following
    it turns the POST into a GET that returns 200, so nothing is stored while the
    researcher is told it was. It would also send the API key to another host."""
    _patch_app_config(monkeypatch, flask_app)
    emails = _record_emails(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, status=status, headers={"Location": LOGIN_URL})
    for method in (responses.GET, responses.POST):
        responses.add(method, LOGIN_URL, body="<html>Sign in</html>", content_type="text/html")

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert [c.request.url for c in responses.calls] == [UPLOAD_URL]
    # The operator can see where it pointed, without the query string.
    assert f"status={status} redirect_host=login.example" in caplog.text
    assert "secret-in-query" not in caplog.text
    _assert_reported_as_failure(client, emails)


@pytest.mark.parametrize(
    "reply",
    [
        {"body": "<html>Sign in</html>", "content_type": "text/html"},
        {"body": "", "content_type": "text/plain"},
        {"json": {"ok": False}},
        {"json": {"id": 7}},
        {"json": {"ok": "true"}},
        {"json": ["ok"]},
    ],
    ids=["login-page", "empty", "ok-false", "ok-missing", "ok-string", "not-an-object"],
)
@responses.activate
def test_200_without_confirmation_is_a_failure(
    monkeypatch, client, flask_app, sample_upload, reply
):
    """A 200 alone doesn't prove the backend answered; only `"ok": true` does."""
    _patch_app_config(monkeypatch, flask_app)
    emails = _record_emails(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, status=200, **reply)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    _assert_reported_as_failure(client, emails)


@responses.activate
def test_error_status_is_a_failure_even_if_the_body_says_ok(
    monkeypatch, client, flask_app, sample_upload
):
    _patch_app_config(monkeypatch, flask_app)
    emails = _record_emails(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, json={"ok": True}, status=500)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    _assert_reported_as_failure(client, emails)


@pytest.mark.parametrize(("status", "body"), [(200, "OK"), (502, " ")])
@responses.activate
def test_unhelpful_plain_text_is_replaced(
    monkeypatch, client, flask_app, sample_upload, status, body
):
    """A reason of "OK", or a blank one, would only confuse the researcher."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, body=body, status=status, content_type="text/plain")

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    [(category, message)] = _flashes(client)
    assert category == "error"
    assert "did not confirm that it stored your file" in message


@responses.activate
def test_html_error_page_is_not_shown_to_the_researcher(
    monkeypatch, client, flask_app, sample_upload
):
    """The backend's errors are plain text, written to be shown. A gateway's are pages."""
    _patch_app_config(monkeypatch, flask_app)
    emails = _record_emails(monkeypatch, flask_app)
    responses.add(
        responses.POST, UPLOAD_URL, status=502,
        body="<html>Bad gateway</html>", content_type="text/html",
    )

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    _assert_reported_as_failure(client, emails)


@responses.activate
def test_backend_reason_is_shown_to_the_researcher(monkeypatch, client, flask_app, sample_upload):
    """The backend's plain-text reason still reaches the user verbatim."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(
        responses.POST, UPLOAD_URL, status=503,
        body="Node is not the write primary", content_type="text/plain; charset=utf-8",
    )

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert _flashes(client) == [("error", "Upload failed: Node is not the write primary")]


@pytest.mark.parametrize(
    ("configured", "expected"),
    [
        (UPLOAD_URL, UPLOAD_URL),
        (UPLOAD_URL + "/", UPLOAD_URL),  # the backend answers this with a redirect
        ("", "None"),
    ],
)
def test_upload_url_is_normalized_at_startup(configured, expected):
    """Read in a child process, because the URL is resolved when app.py loads."""
    result = subprocess.run(
        [sys.executable, "-c", "import app; print(app.UPLOAD_URL)"],
        cwd=Path(__file__).resolve().parent.parent,
        env={**os.environ, "HRFUNC_UPLOAD_URL": configured},
        capture_output=True, text=True, check=True, timeout=30,
    )
    assert result.stdout.strip() == expected


def _upload_and_capture(monkeypatch, client, flask_app, sample_upload, content):
    """Upload `content`; return the JSON sent to the backend and the JSON emailed."""
    _patch_app_config(monkeypatch, flask_app)
    monkeypatch.setenv("SUBMISSIONS_NOTIFY_EMAIL", "team@example.com")
    monkeypatch.setenv("SMTP_FROM_EMAIL", "site@example.com")
    sent = []
    monkeypatch.setattr(flask_app, "_send_email", sent.append)
    responses.add(responses.POST, UPLOAD_URL, json={"ok": True}, status=200)

    client.post(
        "/upload_json", data=sample_upload(json.dumps(content).encode()),
        content_type="multipart/form-data",
    )

    request = responses.calls[0].request
    forwarded = _extract_json_file_from_multipart(request.body, request.headers["Content-Type"])
    attachments = [part for msg in sent for part in msg.iter_attachments()]
    assert len(attachments) == 1
    return forwarded, json.loads(attachments[0].get_content())


@responses.activate
def test_identifying_source_labels_are_replaced(monkeypatch, client, flask_app, sample_upload):
    """Paths and participant IDs are replaced in the forwarded and the emailed copy,
    with one number per label across channels. Everything else is unchanged."""
    content = {
        "S1_D1-hbo-x": {
            "estimates": [[1.0], [2.0], [3.0]],
            "estimate_sources": ["/Users/a/P01.snirf", "C:\\data\\P02.snirf", None],
        },
        "S1_D1-hbr-x": {"estimates": [[4.0], [5.0]], "estimate_sources": ["C:\\data\\P02.snirf", "P03"]},
    }
    forwarded, emailed = _upload_and_capture(monkeypatch, client, flask_app, sample_upload, content)

    assert emailed == forwarded
    del forwarded["_hrf_submission"]
    content["S1_D1-hbo-x"]["estimate_sources"] = ["source_1", "source_2", None]
    content["S1_D1-hbr-x"]["estimate_sources"] = ["source_2", "source_3"]
    assert forwarded == content


@responses.activate
def test_source_labels_in_a_list_upload_are_replaced(monkeypatch, client, flask_app, sample_upload):
    """A file whose root is a list is wrapped in `hrf_payload`; its labels are replaced too."""
    forwarded, emailed = _upload_and_capture(
        monkeypatch, client, flask_app, sample_upload, [{"estimate_sources": ["/home/a/P01.snirf"]}]
    )
    assert emailed == forwarded
    assert forwarded["hrf_payload"] == [{"estimate_sources": ["source_1"]}]


@responses.activate
def test_neutral_source_labels_keep_their_numbers(monkeypatch, client, flask_app, sample_upload):
    """Numbers can have gaps (an excluded scan), so neutral labels aren't renumbered."""
    content = {"ch": {"estimate_sources": ["source_3", "source_1"]}}
    forwarded, _ = _upload_and_capture(monkeypatch, client, flask_app, sample_upload, content)
    assert forwarded["ch"] == content["ch"]


@responses.activate
def test_timeout_is_tried_once_more_with_the_same_upload(
    monkeypatch, client, flask_app, sample_upload
):
    """The backend may have stored the upload and been slow to answer. Sending the very
    same bytes under the same name lets it answer with the row it already has; a new
    name would store the upload twice."""
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, body=requests.exceptions.ReadTimeout("slow"))
    responses.add(
        responses.POST,
        UPLOAD_URL,
        json={"ok": True, "id": 7, "stored_filename": "x.json"},
        status=200,
    )

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302
    assert len(responses.calls) == 2
    first, second = (
        _extract_json_file_from_multipart(call.request.body, call.request.headers["Content-Type"])
        for call in responses.calls
    )
    assert first == second, "same content, and the same stored_filename inside it"
    assert first["_hrf_submission"]["stored_filename"]
    assert any(cat == "success" for cat, _ in _flashes(client))
    assert not any(cat == "error" for cat, _ in _flashes(client))


@responses.activate
def test_two_timeouts_are_reported_and_not_tried_a_third_time(
    monkeypatch, client, flask_app, sample_upload
):
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, body=requests.exceptions.ReadTimeout("slow"))
    responses.add(responses.POST, UPLOAD_URL, body=requests.exceptions.ReadTimeout("slow"))

    response = client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert response.status_code == 302
    assert len(responses.calls) == 2
    assert any(cat == "error" and "Error contacting API" in msg for cat, msg in _flashes(client))


@responses.activate
def test_refusal_is_not_tried_again(monkeypatch, client, flask_app, sample_upload):
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, body="Server is busy.", status=503)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert len(responses.calls) == 1


@responses.activate
def test_upload_over_the_limit_once_details_are_added_is_not_forwarded(
    monkeypatch, client, flask_app, sample_upload
):
    """The limit is on what the backend receives. A file just under it grows past it when
    the form's details are added, and the backend would refuse it after the wait."""
    _patch_app_config(monkeypatch, flask_app)
    body = b'{"some": "hrf-content"}'
    monkeypatch.setattr(flask_app, "MAX_UPLOAD_BYTES", len(body) + 10)

    response = client.post(
        "/upload_json", data=sample_upload(body), content_type="multipart/form-data"
    )

    assert response.status_code == 302
    assert len(responses.calls) == 0
    assert any(cat == "error" and "File too large" in msg for cat, msg in _flashes(client))


@responses.activate
def test_upload_at_the_limit_is_forwarded(monkeypatch, client, flask_app, sample_upload):
    _patch_app_config(monkeypatch, flask_app)
    responses.add(responses.POST, UPLOAD_URL, json={"ok": True, "id": 1}, status=200)
    monkeypatch.setattr(flask_app, "MAX_UPLOAD_BYTES", 5000)

    client.post("/upload_json", data=sample_upload(), content_type="multipart/form-data")

    assert len(responses.calls) == 1


def test_request_larger_than_flask_accepts_gets_the_form_back_with_a_reason(
    monkeypatch, client, flask_app, sample_upload
):
    monkeypatch.setitem(flask_app.app.config, "MAX_CONTENT_LENGTH", 200)

    response = client.post(
        "/upload_json", data=sample_upload(b'{"a": "' + b"x" * 500 + b'"}'),
        content_type="multipart/form-data",
    )

    assert response.status_code == 302
    assert any(cat == "error" and "File too large" in msg for cat, msg in _flashes(client))
