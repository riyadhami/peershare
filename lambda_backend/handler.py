"""
peershare backend: AWS Lambda + S3.

Files are encrypted in the sender's browser (AES-GCM) before upload, and the
key only ever travels inside the share link, after the "#", which browsers
never send to a server. This Lambda, S3 and AWS only ever hold ciphertext:
not the contents, not the file names, not the file types.

The Lambda never touches file bytes either. It hands out short-lived signed
S3 URLs and keeps a small manifest per share:

  GET  /limits                   -> upload limits, so the UI can show them.
  POST /upload                   -> {"files": [{"size", "meta"}, ...]}
                                    size = encrypted size, meta = encrypted name/type.
                                    Returns a share ID and one signed PUT URL per file.
  GET  /share/{id}               -> encrypted file list and expiry time.
  GET  /download/{id}/{index}    -> {"url": signed GET URL for one encrypted file}.

S3 layout, all under the share ID's prefix so there is no database:

  {id}/manifest.json   sizes, encrypted metadata, expiry, which files arrived
  {id}/{index}         the encrypted files, keyed by position
  _usage/{date}.json   today's usage counters

Guardrails, so nothing costs more than real use:
- Each signed PUT URL only accepts the exact size that was announced.
- Daily caps, for everyone together and per visitor, on shares, downloads
  and bytes. Counters use conditional writes, so concurrent Lambdas cannot
  lose counts. Visitors are identified by a keyed hash of their IP address.
- S3 notifies the Lambda of each finished upload, so lookups only read the
  manifest and never list the bucket.
- Share IDs are 10 random characters (about 49 bits), so they cannot be
  guessed, and are useless without the key anyway.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import urllib.parse
from datetime import datetime, timedelta, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ParamValidationError

BUCKET_NAME = os.environ["BUCKET_NAME"]
# The site allowed to call this API from a browser, e.g. https://peershare.vercel.app
ALLOWED_ORIGIN = os.environ.get("ALLOWED_ORIGIN", "*")
# Secret for hashing visitor IP addresses, so raw addresses are never stored.
IP_HASH_SECRET = os.environ.get("IP_HASH_SECRET", "").encode("utf-8")

MB = 1024 * 1024
GB = 1024 * MB
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "100")) * MB
MAX_FILES = int(os.environ.get("MAX_FILES", "20"))
# deploy.sh sets the bucket's lifecycle rule from this, so files outlive their link.
SHARE_TTL_HOURS = max(1, min(int(os.environ.get("SHARE_TTL_HOURS", "24")), 7 * 24))


def _env_int(name: str, default: float, unit: int = 1) -> int:
    return int(float(os.environ.get(name, str(default))) * unit)


# Totals per UTC day. They cap storage, data transfer and S3 request charges.
DAILY_LIMITS = {
    "shares": _env_int("MAX_DAILY_SHARES", 50),
    "downloads": _env_int("MAX_DAILY_DOWNLOADS", 200),
    "uploadBytes": _env_int("MAX_DAILY_UPLOAD_GB", 1, GB),
    "downloadBytes": _env_int("MAX_DAILY_DOWNLOAD_GB", 2, GB),
}
# The same per visitor, so one person cannot use up the day for everyone.
VISITOR_DAILY_LIMITS = {
    "shares": _env_int("MAX_VISITOR_DAILY_SHARES", 10),
    "downloads": _env_int("MAX_VISITOR_DAILY_DOWNLOADS", 40),
    "uploadBytes": _env_int("MAX_VISITOR_DAILY_UPLOAD_MB", 250, MB),
    "downloadBytes": _env_int("MAX_VISITOR_DAILY_DOWNLOAD_MB", 500, MB),
}

# The browser stores a 12-byte IV and a 16-byte tag with every encrypted file.
ENCRYPTION_OVERHEAD = 28
MAX_META_LENGTH = 1024
META_PATTERN = re.compile(r"[A-Za-z0-9_-]{40,1024}")

# Signature is checked when a transfer starts, so this only has to cover
# the time until the browser begins the last of its uploads.
UPLOAD_URL_EXPIRES_IN = 3600
# A signed link can be fetched again until it expires, and each fetch is data
# transfer you pay for. The browser uses it immediately.
DOWNLOAD_URL_EXPIRES_IN = 10

# No 0/O or 1/I/L, which are easily confused when read out.
ID_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
ID_LENGTH = 10
ID_PATTERN = re.compile(rf"[{ID_ALPHABET}]{{{ID_LENGTH}}}")
FILE_KEY_PATTERN = re.compile(rf"({ID_PATTERN.pattern})/(\d+)")

s3 = boto3.client("s3", config=Config(signature_version="s3v4"))

_CONFLICT_CODES = ("PreconditionFailed", "ConditionalRequestConflict", "412", "409")
_MISSING_CODES = ("NoSuchKey", "404")


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---- responses ---------------------------------------------------------

def _response(status: int, body) -> dict:
    return {
        "statusCode": status,
        "headers": {
            "Access-Control-Allow-Origin": ALLOWED_ORIGIN,
            "Vary": "Origin",
            "Content-Type": "application/json",
            "Cache-Control": "no-store",
            "X-Content-Type-Options": "nosniff",
        },
        "body": body if isinstance(body, str) else json.dumps(body),
    }


# ---- helpers -----------------------------------------------------------

def _now() -> datetime:
    return datetime.now(timezone.utc)


def _manifest_key(share_id: str) -> str:
    return f"{share_id}/manifest.json"


def _file_key(share_id: str, index: int) -> str:
    return f"{share_id}/{index}"


def _error_code(error: ClientError) -> str:
    return error.response.get("Error", {}).get("Code", "")


def _visitor(event: dict) -> str:
    """A keyed hash of the caller's IP address. API Gateway sets sourceIp from
    the network connection, so it cannot be faked with a header."""
    ip = event.get("requestContext", {}).get("http", {}).get("sourceIp", "unknown")
    return hmac.new(IP_HASH_SECRET, ip.encode("utf-8"), hashlib.sha256).hexdigest()[:16]


def _parse_json_body(event: dict) -> dict:
    body = event.get("body") or "{}"
    if len(body) > 64 * 1024:
        raise HttpError(413, "Request too large")
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HttpError(400, "Body must be JSON")
    if not isinstance(payload, dict):
        raise HttpError(400, "Body must be a JSON object")
    return payload


def _put_conditionally(key: str, body: str, condition: dict) -> None:
    params = {"Bucket": BUCKET_NAME, "Key": key, "Body": body, "ContentType": "application/json"}
    try:
        s3.put_object(**params, **condition)
    except ParamValidationError:
        s3.put_object(**params)  # boto3 older than 1.35 cannot send conditions


def _read_json(key: str) -> tuple[dict | None, str | None]:
    """Returns the object's JSON and ETag, or (None, None) if it does not exist."""
    try:
        current = s3.get_object(Bucket=BUCKET_NAME, Key=key)
    except ClientError as e:
        if _error_code(e) in _MISSING_CODES:
            return None, None
        raise
    return json.loads(current["Body"].read()), current["ETag"]


# ---- daily usage --------------------------------------------------------

def _usage_key() -> str:
    return f"_usage/{_now().date().isoformat()}.json"


def _consume(amounts: dict[str, int], visitor: str, kind: str) -> None:
    """Adds amounts to today's counters, for everyone and for this visitor, or
    raises 429 if any would pass its limit. Retried on conflict: S3 only accepts
    the write if the object is still the version that was read."""
    key = _usage_key()
    for _ in range(20):
        usage, etag = _read_json(key)
        usage = usage or {"total": {}, "visitors": {}}
        total, mine = usage["total"], usage["visitors"].setdefault(visitor, {})

        for counter, amount in amounts.items():
            if mine.get(counter, 0) + amount > VISITOR_DAILY_LIMITS[counter]:
                raise HttpError(429, f"You have reached today's {kind} limit. Please try again tomorrow.")
            if total.get(counter, 0) + amount > DAILY_LIMITS[counter]:
                raise HttpError(429, f"peershare has reached today's {kind} limit. Please try again tomorrow.")
        for counter, amount in amounts.items():
            total[counter] = total.get(counter, 0) + amount
            mine[counter] = mine.get(counter, 0) + amount

        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        try:
            _put_conditionally(key, json.dumps(usage), condition)
            return
        except ClientError as e:
            if _error_code(e) not in _CONFLICT_CODES:
                raise
    raise HttpError(503, "The server is busy. Please try again in a moment.")


# ---- shares ------------------------------------------------------------

def _validate_files(files) -> list[dict]:
    if not isinstance(files, list) or not files:
        raise HttpError(400, "No files were given")
    if len(files) > MAX_FILES:
        raise HttpError(413, f"A share can hold at most {MAX_FILES} files")

    validated = []
    for item in files:
        if not isinstance(item, dict):
            raise HttpError(400, "Each file needs a size and encrypted metadata")
        size, meta = item.get("size"), item.get("meta")
        if not isinstance(size, int) or isinstance(size, bool) or size < ENCRYPTION_OVERHEAD:
            raise HttpError(400, "Each file needs a size and encrypted metadata")
        if not isinstance(meta, str) or not META_PATTERN.fullmatch(meta):
            raise HttpError(400, "Each file needs a size and encrypted metadata")
        validated.append({"size": size, "meta": meta})

    plain_total = sum(f["size"] - ENCRYPTION_OVERHEAD for f in validated)
    if plain_total > MAX_UPLOAD_BYTES:
        raise HttpError(413, f"A share can be at most {MAX_UPLOAD_BYTES // MB} MB")
    return validated


def _claim_id(manifest: dict) -> str:
    """Writes the manifest under a new random ID. The write only succeeds if
    nothing exists there yet, so two shares can never get the same ID."""
    body = json.dumps(manifest)
    for _ in range(5):
        share_id = "".join(secrets.choice(ID_ALPHABET) for _ in range(ID_LENGTH))
        try:
            _put_conditionally(_manifest_key(share_id), body, {"IfNoneMatch": "*"})
            return share_id
        except ClientError as e:
            if _error_code(e) not in _CONFLICT_CODES:
                raise
    raise RuntimeError("Could not allocate a free share ID")


def _load_share(share_id: str) -> dict:
    share_id = share_id.strip().upper()
    if not ID_PATTERN.fullmatch(share_id):
        raise HttpError(404, "This link is invalid or has expired")
    manifest, _ = _read_json(_manifest_key(share_id))
    # S3 lifecycle rules only delete objects a day or so later, so check here.
    if manifest is None or datetime.fromisoformat(manifest["expiresAt"]) <= _now():
        raise HttpError(404, "This link is invalid or has expired")
    manifest["id"] = share_id
    return manifest


def _require_uploaded(share: dict) -> None:
    """Raises while the sender's browser is still uploading. Costs no S3 request:
    S3 reports each finished upload (handle_s3_event), which marks the manifest."""
    if share.get("complete"):
        return
    if _now() - datetime.fromisoformat(share["createdAt"]) > timedelta(seconds=UPLOAD_URL_EXPIRES_IN):
        # The upload links have expired, so the missing files can never arrive.
        raise HttpError(404, "These files were never fully uploaded")
    raise HttpError(409, "These files are still being uploaded. Please try again in a moment.")


def _public_view(share: dict) -> dict:
    return {"id": share["id"], "files": share["files"], "expiresAt": share["expiresAt"]}


def handle_limits() -> dict:
    return _response(200, {
        "maxUploadBytes": MAX_UPLOAD_BYTES,
        "maxFiles": MAX_FILES,
        "shareTtlMinutes": SHARE_TTL_HOURS * 60,
    })


def handle_upload(event: dict) -> dict:
    payload = _parse_json_body(event)
    if "files" not in payload:
        raise HttpError(410, "This page is out of date. Please reload it and try again.")

    files = _validate_files(payload["files"])
    # Counted when the links are handed out, because nothing can stop the upload after that.
    _consume({"shares": 1, "uploadBytes": sum(f["size"] for f in files)}, _visitor(event), "upload")

    now = _now()
    manifest = {
        "version": 2,
        "files": files,
        "createdAt": now.isoformat(),
        "expiresAt": (now + timedelta(hours=SHARE_TTL_HOURS)).isoformat(),
    }
    share_id = _claim_id(manifest)

    uploads = [
        s3.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": BUCKET_NAME,
                "Key": _file_key(share_id, index),
                "ContentType": "application/octet-stream",
                "ContentLength": file["size"],
            },
            ExpiresIn=UPLOAD_URL_EXPIRES_IN,
        )
        for index, file in enumerate(files)
    ]
    return _response(200, {"id": share_id, "expiresAt": manifest["expiresAt"], "uploads": uploads})


def handle_share(share_id: str) -> dict:
    share = _load_share(share_id)
    _require_uploaded(share)
    return _response(200, _public_view(share))


def handle_download(event: dict, share_id: str, index_str: str) -> dict:
    share = _load_share(share_id)
    if not index_str.isdigit() or int(index_str) >= len(share["files"]):
        raise HttpError(404, "File not found")
    _require_uploaded(share)

    index = int(index_str)
    size = share["files"][index]["size"]
    _consume({"downloads": 1, "downloadBytes": size}, _visitor(event), "download")
    url = s3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": BUCKET_NAME,
            "Key": _file_key(share["id"], index),
            "ResponseContentType": "application/octet-stream",
            "ResponseContentDisposition": "attachment",
        },
        ExpiresIn=DOWNLOAD_URL_EXPIRES_IN,
    )
    return _response(200, {"url": url})


# ---- upload notifications from S3 ---------------------------------------

def _mark_uploaded(share_id: str, index: int, size: int) -> None:
    """Records one finished file in the manifest, and marks the share complete
    once all are there. Retried on conflict, as several files can finish at once."""
    key = _manifest_key(share_id)
    for _ in range(20):
        manifest, etag = _read_json(key)
        if manifest is None:
            return
        uploaded = set(manifest.get("uploaded", []))
        if index in uploaded or index >= len(manifest["files"]) or manifest["files"][index]["size"] != size:
            return
        uploaded.add(index)
        manifest["uploaded"] = sorted(uploaded)
        manifest["complete"] = len(uploaded) == len(manifest["files"])
        try:
            _put_conditionally(key, json.dumps(manifest), {"IfMatch": etag})
            return
        except ClientError as e:
            if _error_code(e) not in _CONFLICT_CODES:
                raise
    raise RuntimeError(f"Could not update manifest {key}")


def handle_s3_event(event: dict) -> None:
    """Called by S3 for every object written to the bucket (set up by deploy.sh)."""
    for record in event.get("Records", []):
        if record.get("eventSource") not in (None, "aws:s3"):
            continue
        obj = record.get("s3", {}).get("object", {})
        match = FILE_KEY_PATTERN.fullmatch(urllib.parse.unquote_plus(obj.get("key", "")))
        if match:  # manifests and usage counters are ignored
            _mark_uploaded(match.group(1), int(match.group(2)), obj.get("size", -1))


# ---- routing -----------------------------------------------------------

def _route(method: str, parts: list[str], event: dict) -> dict:
    if method == "GET" and parts == ["limits"]:
        return handle_limits()
    if method == "POST" and parts == ["upload"]:
        return handle_upload(event)
    if method == "GET" and len(parts) == 2 and parts[0] == "share":
        return handle_share(parts[1])
    if method == "GET" and len(parts) == 3 and parts[0] == "download":
        return handle_download(event, parts[1], parts[2])
    raise HttpError(404, "Not Found")


def lambda_handler(event: dict, context) -> dict | None:
    if "Records" in event:
        return handle_s3_event(event)

    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = urllib.parse.unquote(event.get("rawPath", "/"))
    parts = [part for part in path.split("/") if part]

    if method == "OPTIONS":
        response = _response(204, "")
        response["headers"].update({
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
            "Access-Control-Max-Age": "3600",
        })
        return response
    try:
        return _route(method, parts, event)
    except HttpError as e:
        return _response(e.status, {"error": str(e)})
    except Exception as e:  # noqa: BLE001 - never leak internals to the client
        print(f"Unhandled error for {method} {parts[:1]}: {type(e).__name__}: {e}")
        return _response(500, {"error": "Something went wrong on the server"})
