"""
peershare backend, AWS Lambda + S3 edition.

Lambda never touches file bytes. It hands out short-lived, signed S3 URLs and
keeps a small manifest per share:

  GET  /limits                   -> upload limits, so the UI can show them.
  POST /upload                   -> {"files": [{"name", "size", "contentType"}, ...]}
                                    Picks an invite code, writes the manifest and
                                    returns one presigned PUT URL per file.
  GET  /share/{code}             -> file list and expiry time.
  GET  /download/{code}/{index}  -> 302 to a presigned GET URL for one file.
  GET  /download/{code}          -> the same for a share with a single file.

S3 layout, all under the code's prefix so there is no database:

  {code}/manifest.json   names, types, sizes and expiry time
  {code}/{index}         the files themselves, keyed by position

Each presigned PUT URL is signed for the exact size the browser announced, so
the limits cannot be bypassed by uploading something bigger.

Cost is capped by daily totals across all users: bytes uploaded, bytes
downloaded, shares created and downloads started. They are kept in
_usage/{date}.json and updated with conditional writes, so concurrent Lambdas
cannot lose each other's counts. Every paid S3 write or listing happens only
after a counter allows it; requests beyond the caps cost one S3 read.

The previous frontend's API (5-digit codes) is no longer served: its upload
links had no size limit, and its lookups cost an S3 listing per request.
"""
import base64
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
MB = 1024 * 1024
GB = 1024 * MB
MAX_UPLOAD_BYTES = int(os.environ.get("MAX_UPLOAD_MB", "100")) * MB
MAX_FILES = int(os.environ.get("MAX_FILES", "20"))
# deploy.sh sets the bucket's lifecycle rule from this, so files outlive their code.
SHARE_TTL_HOURS = max(1, min(int(os.environ.get("SHARE_TTL_HOURS", "24")), 7 * 24))
# Totals per UTC day across all users. They cap storage, data transfer and
# S3 request charges. Kept low on purpose; raise them only if people hit them.
DAILY_UPLOAD_BYTES = int(float(os.environ.get("MAX_DAILY_UPLOAD_GB", "1")) * GB)
DAILY_DOWNLOAD_BYTES = int(float(os.environ.get("MAX_DAILY_DOWNLOAD_GB", "2")) * GB)
DAILY_SHARES = int(os.environ.get("MAX_DAILY_SHARES", "50"))
DAILY_DOWNLOADS = int(os.environ.get("MAX_DAILY_DOWNLOADS", "200"))

# Signature is checked when a transfer starts, so this only has to cover
# the time until the browser begins the last of its uploads.
UPLOAD_URL_EXPIRES_IN = 3600
# Kept as short as possible: a signed link can be fetched again until it
# expires, and each fetch is data transfer you pay for. The browser follows
# the redirect immediately, and S3 only checks expiry when a transfer starts.
DOWNLOAD_URL_EXPIRES_IN = 10

# No 0/O or 1/I/L, which are easily confused when read out.
CODE_ALPHABET = "ABCDEFGHJKMNPQRSTUVWXYZ23456789"
CODE_LENGTH = 6
CODE_PATTERN = re.compile(rf"[{CODE_ALPHABET}]{{{CODE_LENGTH}}}")
CONTENT_TYPE_PATTERN = re.compile(r"[\w.+-]+/[\w.+-]+")
DEFAULT_CONTENT_TYPE = "application/octet-stream"
MAX_NAME_LENGTH = 200

s3 = boto3.client("s3", config=Config(signature_version="s3v4"))


class HttpError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


# ---- responses ---------------------------------------------------------

def _response(status: int, body, extra_headers: dict | None = None) -> dict:
    headers = {
        "Access-Control-Allow-Origin": "*",
        "Content-Type": "application/json",
        "Cache-Control": "no-store",
    }
    if extra_headers:
        headers.update(extra_headers)
    return {
        "statusCode": status,
        "headers": headers,
        "body": body if isinstance(body, str) else json.dumps(body),
    }


def _redirect(url: str) -> dict:
    return {
        "statusCode": 302,
        "headers": {"Location": url, "Access-Control-Allow-Origin": "*", "Cache-Control": "no-store"},
        "body": "",
    }


# ---- helpers -----------------------------------------------------------

def sanitize_filename(raw: str) -> str:
    """Drops any folder part and characters that are unsafe in file names."""
    name = re.split(r"[/\\]", raw)[-1]
    name = re.sub(r'[\x00-\x1f\x7f"<>:|?*]', "_", name).strip()
    if name in ("", ".", ".."):
        return "unnamed-file"
    if len(name) > MAX_NAME_LENGTH:
        stem, dot, extension = name.rpartition(".")
        if dot and stem and len(extension) <= 20:
            name = stem[: MAX_NAME_LENGTH - len(extension) - 1] + "." + extension
        else:
            name = name[:MAX_NAME_LENGTH]
    return name


def make_unique(name: str, taken: set) -> str:
    """Returns name, or "name (1).ext" and so on if that is taken (ignoring case)."""
    stem, dot, extension = name.rpartition(".")
    if not dot or not stem:
        stem, extension = name, ""
    suffix = f".{extension}" if extension else ""
    candidate, number = name, 1
    while candidate.lower() in taken:
        candidate = f"{stem} ({number}){suffix}"
        number += 1
    taken.add(candidate.lower())
    return candidate


def content_disposition(name: str) -> str:
    """Attachment header with an ASCII fallback and the exact UTF-8 name (RFC 6266)."""
    ascii_name = re.sub(r'[^\x20-\x7e]|["\\%]', "_", name)
    encoded = urllib.parse.quote(name, safe="")
    return f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{encoded}"


def _content_type(value) -> str:
    if isinstance(value, str) and CONTENT_TYPE_PATTERN.fullmatch(value):
        return value
    return DEFAULT_CONTENT_TYPE


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _manifest_key(code: str) -> str:
    return f"{code}/manifest.json"


def _file_key(code: str, index: int) -> str:
    return f"{code}/{index}"


def _parse_json_body(event: dict) -> dict:
    body = event.get("body") or "{}"
    if event.get("isBase64Encoded"):
        body = base64.b64decode(body).decode("utf-8")
    try:
        payload = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise HttpError(400, "Bad Request: body must be JSON")
    if not isinstance(payload, dict):
        raise HttpError(400, "Bad Request: body must be a JSON object")
    return payload


# ---- daily usage --------------------------------------------------------


def _usage_key() -> str:
    return f"_usage/{_now().date().isoformat()}.json"


def _consume(amounts: dict[str, int], limits: dict[str, int], message: str) -> None:
    """Adds amounts to today's counters, or raises 429 if any would pass its limit.

    The read-modify-write is retried on conflict: S3 only accepts the write if
    the object is still the version that was read (If-Match), or still absent
    (If-None-Match).
    """
    key = _usage_key()
    for _ in range(20):
        try:
            current = s3.get_object(Bucket=BUCKET_NAME, Key=key)
            usage, condition = json.loads(current["Body"].read()), {"IfMatch": current["ETag"]}
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("NoSuchKey", "404"):
                raise
            usage, condition = {}, {"IfNoneMatch": "*"}

        for counter, amount in amounts.items():
            if usage.get(counter, 0) + amount > limits[counter]:
                raise HttpError(429, message)
        for counter, amount in amounts.items():
            usage[counter] = usage.get(counter, 0) + amount

        params = {"Bucket": BUCKET_NAME, "Key": key, "Body": json.dumps(usage), "ContentType": "application/json"}
        try:
            try:
                s3.put_object(**params, **condition)
            except ParamValidationError:
                s3.put_object(**params)  # boto3 older than 1.35: counts may be slightly low under load
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in (
                    "PreconditionFailed", "ConditionalRequestConflict", "412", "409"):
                raise
    raise HttpError(503, "The server is busy. Please try again in a moment.")


# ---- shares ------------------------------------------------------------

def _validate_files(files) -> list[dict]:
    if not isinstance(files, list) or not files:
        raise HttpError(400, "No files were given")
    if len(files) > MAX_FILES:
        raise HttpError(413, f"A share can hold at most {MAX_FILES} files")

    validated, taken, total = [], set(), 0
    for item in files:
        if not isinstance(item, dict):
            raise HttpError(400, "Each file needs a name and a size")
        size = item.get("size")
        if not isinstance(size, int) or isinstance(size, bool) or size < 0:
            raise HttpError(400, "Each file needs a name and a size")
        total += size
        name = make_unique(sanitize_filename(str(item.get("name") or "")), taken)
        validated.append({"name": name, "contentType": _content_type(item.get("contentType")), "size": size})

    if total > MAX_UPLOAD_BYTES:
        raise HttpError(413, f"A share can be at most {MAX_UPLOAD_BYTES // (1024 * 1024)} MB")
    return validated


def _claim_code(manifest: dict) -> str:
    """Writes the manifest under a new random code. The write only succeeds
    if no object exists there yet, so two uploads can never share a code."""
    body = json.dumps(manifest).encode("utf-8")
    for _ in range(5):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
        params = {"Bucket": BUCKET_NAME, "Key": _manifest_key(code), "Body": body, "ContentType": "application/json"}
        try:
            try:
                s3.put_object(**params, IfNoneMatch="*")
            except ParamValidationError:
                # boto3 older than 1.35 cannot send conditional writes. With
                # about 890 million codes, check-then-write is safe enough.
                if _object_exists(params["Key"]):
                    continue
                s3.put_object(**params)
            return code
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in ("PreconditionFailed", "ConditionalRequestConflict"):
                raise
    raise RuntimeError("Could not allocate a free invite code")


def _object_exists(key: str) -> bool:
    try:
        s3.head_object(Bucket=BUCKET_NAME, Key=key)
        return True
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("404", "NoSuchKey", "NotFound"):
            return False
        raise


def _load_share(code: str) -> dict:
    code = code.strip().upper()
    if not CODE_PATTERN.fullmatch(code):
        raise HttpError(404, "This invite code is invalid or has expired")
    try:
        manifest = json.loads(s3.get_object(Bucket=BUCKET_NAME, Key=_manifest_key(code))["Body"].read())
    except ClientError as e:
        if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            raise HttpError(404, "This invite code is invalid or has expired")
        raise
    # S3 lifecycle rules only delete objects roughly a day later, so check here.
    if datetime.fromisoformat(manifest["expiresAt"]) <= _now():
        raise HttpError(404, "This invite code is invalid or has expired")
    manifest["code"] = code
    return manifest


def _require_uploaded(share: dict) -> None:
    """Raises while the sender's browser is still uploading. Costs no S3 request:
    S3 reports each finished upload (see handle_s3_event), which marks the manifest."""
    if share.get("complete"):
        return
    if _now() - datetime.fromisoformat(share["createdAt"]) > timedelta(seconds=UPLOAD_URL_EXPIRES_IN):
        # The upload links have expired, so the missing files can never arrive.
        raise HttpError(404, "These files were never fully uploaded")
    raise HttpError(409, "These files are still being uploaded. Please try again in a moment.")


def _mark_uploaded(code: str, index: int, size: int) -> None:
    """Records one finished file in the manifest, and marks the share complete
    once all are there. Retried on conflict, as several files can finish at once."""
    key = _manifest_key(code)
    for _ in range(20):
        try:
            current = s3.get_object(Bucket=BUCKET_NAME, Key=key)
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return
            raise
        manifest = json.loads(current["Body"].read())
        uploaded = set(manifest.get("uploaded", []))
        if index in uploaded or index >= len(manifest["files"]) or manifest["files"][index]["size"] != size:
            return
        uploaded.add(index)
        manifest["uploaded"] = sorted(uploaded)
        manifest["complete"] = len(uploaded) == len(manifest["files"])
        try:
            try:
                s3.put_object(Bucket=BUCKET_NAME, Key=key, Body=json.dumps(manifest),
                              ContentType="application/json", IfMatch=current["ETag"])
            except ParamValidationError:
                s3.put_object(Bucket=BUCKET_NAME, Key=key, Body=json.dumps(manifest), ContentType="application/json")
            return
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") not in (
                    "PreconditionFailed", "ConditionalRequestConflict", "412", "409"):
                raise
    raise RuntimeError(f"Could not update manifest {key}")


FILE_KEY_PATTERN = re.compile(rf"({CODE_PATTERN.pattern})/(\d+)")


def handle_s3_event(event: dict) -> None:
    """Called by S3 for every object written to the bucket (set up by deploy.sh)."""
    for record in event.get("Records", []):
        obj = record.get("s3", {}).get("object", {})
        match = FILE_KEY_PATTERN.fullmatch(urllib.parse.unquote_plus(obj.get("key", "")))
        if match:  # manifests and usage counters are ignored
            _mark_uploaded(match.group(1), int(match.group(2)), obj.get("size", -1))


def _public_view(share: dict) -> dict:
    return {
        "code": share["code"],
        "files": share["files"],
        "totalSize": share["totalSize"],
        "expiresAt": share["expiresAt"],
    }


def handle_limits() -> dict:
    return _response(200, {
        "maxUploadBytes": MAX_UPLOAD_BYTES,
        "maxFiles": MAX_FILES,
        "shareTtlMinutes": SHARE_TTL_HOURS * 60,
    })


def handle_upload(event: dict) -> dict:
    payload = _parse_json_body(event)
    if "files" not in payload and "filename" in payload:
        raise HttpError(410, "This page is out of date. Please reload it and try again.")

    files = _validate_files(payload.get("files"))
    # Counted when the links are handed out, because nothing can stop the upload after that.
    _consume({"shares": 1, "uploadBytes": sum(f["size"] for f in files)},
             {"shares": DAILY_SHARES, "uploadBytes": DAILY_UPLOAD_BYTES},
             "peershare has reached today's upload limit. Please try again tomorrow.")
    now = _now()
    manifest = {
        "version": 1,
        "files": files,
        "totalSize": sum(f["size"] for f in files),
        "createdAt": now.isoformat(),
        "expiresAt": (now + timedelta(hours=SHARE_TTL_HOURS)).isoformat(),
    }
    code = _claim_code(manifest)

    uploads = []
    for index, file in enumerate(files):
        url = s3.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": BUCKET_NAME,
                "Key": _file_key(code, index),
                "ContentType": file["contentType"],
                "ContentLength": file["size"],
            },
            ExpiresIn=UPLOAD_URL_EXPIRES_IN,
        )
        uploads.append({"url": url, "contentType": file["contentType"]})

    manifest["code"] = code
    return _response(200, {**_public_view(manifest), "uploads": uploads})


def handle_share(code: str) -> dict:
    share = _load_share(code)
    _require_uploaded(share)
    return _response(200, _public_view(share))


def handle_download(code: str, index_str: str | None) -> dict:
    share = _load_share(code)
    if index_str is None:
        if len(share["files"]) != 1:
            raise HttpError(400, "This share has several files. Download them one at a time.")
        index = 0
    elif index_str.isdigit() and int(index_str) < len(share["files"]):
        index = int(index_str)
    else:
        raise HttpError(404, "File not found")
    _require_uploaded(share)

    file = share["files"][index]
    _consume({"downloads": 1, "downloadBytes": file["size"]},
             {"downloads": DAILY_DOWNLOADS, "downloadBytes": DAILY_DOWNLOAD_BYTES},
             "peershare has reached today's download limit. Please try again tomorrow.")
    url = s3.generate_presigned_url(
        "get_object",
        Params={
            "Bucket": BUCKET_NAME,
            "Key": _file_key(share["code"], index),
            # Always "attachment", so a shared HTML or SVG file is saved, never opened.
            "ResponseContentDisposition": content_disposition(file["name"]),
            "ResponseContentType": file["contentType"],
        },
        ExpiresIn=DOWNLOAD_URL_EXPIRES_IN,
    )
    return _redirect(url)


# ---- routing -----------------------------------------------------------

def _route(method: str, parts: list[str], event: dict) -> dict:
    if method == "GET" and parts == ["limits"]:
        return handle_limits()
    if method == "POST" and parts == ["upload"]:
        return handle_upload(event)
    if method == "GET" and len(parts) == 2 and parts[0] == "share":
        return handle_share(parts[1])
    if method == "GET" and len(parts) in (2, 3) and parts[0] == "download":
        return handle_download(parts[1], parts[2] if len(parts) == 3 else None)
    raise HttpError(404, "Not Found")


def lambda_handler(event: dict, context) -> dict | None:
    if "Records" in event:
        return handle_s3_event(event)
    method = event.get("requestContext", {}).get("http", {}).get("method", "GET")
    path = urllib.parse.unquote(event.get("rawPath", "/"))
    parts = [part for part in path.split("/") if part]

    if method == "OPTIONS":
        return _response(204, "", {
            "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
            "Access-Control-Allow-Headers": "Content-Type",
        })
    try:
        return _route(method, parts, event)
    except HttpError as e:
        return _response(e.status, {"error": str(e)})
    except Exception as e:  # noqa: BLE001 - never leak internals to the client
        print(f"Unhandled error for {method} {path}: {e!r}")
        return _response(500, {"error": "Something went wrong on the server"})
