"""
Tests for handler.py against a real S3-compatible store, so that signed URLs
and conditional writes are checked for real.

    docker run -d --name peershare-minio -p 9000:9000 minio/minio server /data
    BUCKET_NAME=peershare-test AWS_ENDPOINT_URL_S3=http://localhost:9000 \\
    AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin AWS_REGION=us-east-1 \\
    python -m unittest test_handler -v

The server only ever sees encrypted bytes, so the tests use random bytes as
"files" and random base64url text as encrypted metadata.
"""
import base64
import json
import os
import re
import secrets
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

if not os.environ.get("AWS_ENDPOINT_URL_S3"):
    raise unittest.SkipTest("Set AWS_ENDPOINT_URL_S3 to a test S3 store, see the module docstring")

os.environ.setdefault("ALLOWED_ORIGIN", "https://peershare.example")
os.environ.setdefault("IP_HASH_SECRET", "test-secret")
import handler  # noqa: E402  (needs the environment above)

handler.MAX_UPLOAD_BYTES = 1024 * 1024
handler.MAX_FILES = 3
OVERHEAD = handler.ENCRYPTION_OVERHEAD


def meta():
    """Stands in for an encrypted file name and type."""
    return base64.urlsafe_b64encode(secrets.token_bytes(60)).decode().rstrip("=")


def call(method, path, body=None, ip="198.51.100.1"):
    event = {"rawPath": path, "requestContext": {"http": {"method": method, "sourceIp": ip}}}
    if body is not None:
        event["body"] = body if isinstance(body, str) else json.dumps(body)
    result = handler.lambda_handler(event, None)
    data = json.loads(result["body"]) if result["body"] else None
    return result["statusCode"], data, result["headers"]


def http(method, url, data=None, headers=None):
    request = urllib.request.Request(url, data=data, method=method, headers=headers or {})
    try:
        with urllib.request.urlopen(request) as response:
            return response.status, response.read(), response.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read(), e.headers


def notify(key, size):
    """What S3 sends the Lambda when an object is written (deploy.sh sets this up)."""
    handler.lambda_handler({"Records": [{"eventSource": "aws:s3", "s3": {"object": {"key": key, "size": size}}}]}, None)


def put(url, content):
    status = http("PUT", url, content, {"Content-Type": "application/octet-stream"})[0]
    if status == 200:  # local stores do not send notifications, so stand in for S3
        notify(re.search(r"[A-Z2-9]{10}/\d+(?=\?)", url).group(0), len(content))
    return status


class HandlerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        try:
            handler.s3.create_bucket(Bucket=handler.BUCKET_NAME)
        except handler.s3.exceptions.BucketAlreadyOwnedByYou:
            pass

    def setUp(self):
        # A fresh daily counter per test, with room for everything but the cap tests.
        for limits in (handler.DAILY_LIMITS, handler.VISITOR_DAILY_LIMITS):
            for counter in limits:
                limits[counter] = 10**12
        handler.s3.delete_object(Bucket=handler.BUCKET_NAME, Key=handler._usage_key())

    def usage(self):
        return json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=handler._usage_key())["Body"].read())

    def share(self, sizes, ip="198.51.100.1"):
        status, data, _ = call("POST", "/upload", {"files": [{"size": s, "meta": meta()} for s in sizes]}, ip)
        self.assertEqual(200, status, data)
        return data

    def uploaded_share(self, contents, ip="198.51.100.1"):
        data = self.share([len(c) for c in contents], ip)
        for url, content in zip(data["uploads"], contents):
            self.assertEqual(200, put(url, content))
        return data

    # ---- sharing ---------------------------------------------------------

    def test_encrypted_files_round_trip(self):
        contents = [secrets.token_bytes(5000), secrets.token_bytes(OVERHEAD)]
        files = [{"size": len(c), "meta": meta()} for c in contents]
        status, data, headers = call("POST", "/upload", {"files": files})
        self.assertEqual(200, status, data)
        self.assertRegex(data["id"], r"^[A-HJ-NP-Z2-9]{10}$")
        self.assertEqual("https://peershare.example", headers["Access-Control-Allow-Origin"])
        self.assertEqual("no-store", headers["Cache-Control"])
        for url, content in zip(data["uploads"], contents):
            self.assertEqual(200, put(url, content))

        status, view, _ = call("GET", f"/share/{data['id']}")
        self.assertEqual(200, status, view)
        self.assertEqual(files, view["files"], "the server hands back exactly what it was given")
        self.assertEqual(data["expiresAt"], view["expiresAt"])

        for index, content in enumerate(contents):
            status, body, _ = call("GET", f"/download/{data['id']}/{index}")
            self.assertEqual(200, status, body)
            status, downloaded, s3_headers = http("GET", body["url"])
            self.assertEqual((200, content), (status, downloaded))
            self.assertEqual("application/octet-stream", s3_headers["Content-Type"])
            self.assertEqual("attachment", s3_headers["Content-Disposition"])

    def test_upload_urls_only_accept_the_announced_size(self):
        data = self.share([OVERHEAD + 10])
        self.assertNotEqual(200, put(data["uploads"][0], b"x" * (OVERHEAD + 11)))
        self.assertNotEqual(200, put(data["uploads"][0], b"x" * (OVERHEAD + 9)))
        self.assertEqual(200, put(data["uploads"][0], b"x" * (OVERHEAD + 10)))

    def test_requests_are_validated(self):
        limit = handler.MAX_UPLOAD_BYTES
        cases = {
            "no files": ({"files": []}, 400),
            "not a list": ({"files": "x"}, 400),
            "missing meta": ({"files": [{"size": 100}]}, 400),
            "plain file name as meta": ({"files": [{"size": 100, "meta": "holiday photo.png"}]}, 400),
            "meta too long": ({"files": [{"size": 100, "meta": "a" * 1025}]}, 400),
            "smaller than encryption adds": ({"files": [{"size": OVERHEAD - 1, "meta": meta()}]}, 400),
            "size not a number": ({"files": [{"size": "100", "meta": meta()}]}, 400),
            "size is a boolean": ({"files": [{"size": True, "meta": meta()}]}, 400),
            "too many files": ({"files": [{"size": 100, "meta": meta()}] * 4}, 413),
            "too large": ({"files": [{"size": limit + OVERHEAD + 1, "meta": meta()}]}, 413),
            "old frontend": ({"filename": "a.png"}, 410),
        }
        for name, (body, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(expected, call("POST", "/upload", body)[0])
        self.assertEqual(200, call("POST", "/upload", {"files": [{"size": limit + OVERHEAD, "meta": meta()}]})[0],
                         "the limit applies to the files, not the encryption overhead")
        self.assertEqual(400, call("POST", "/upload", "not json")[0])
        self.assertEqual(413, call("POST", "/upload", "x" * 70000)[0])
        self.assertEqual(1, self.usage()["total"]["shares"], "rejected requests are not counted")

    def test_unknown_expired_and_malformed_links_are_rejected(self):
        data = self.uploaded_share([b"x" * OVERHEAD])
        share_id = data["id"]
        for path in ["/share/ABCDEFGH23", "/share/53817", "/share/../limits", f"/download/{share_id}/1",
                     f"/download/{share_id}/-1", f"/download/{share_id}", "/download/53817", "/nothing"]:
            with self.subTest(path):
                self.assertEqual(404, call("GET", path)[0])

        key = handler._manifest_key(share_id)
        manifest = json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=key)["Body"].read())
        manifest["expiresAt"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        handler.s3.put_object(Bucket=handler.BUCKET_NAME, Key=key, Body=json.dumps(manifest))
        self.assertEqual(404, call("GET", f"/share/{share_id}")[0])
        self.assertEqual(404, call("GET", f"/download/{share_id}/0")[0])

    def test_abandoned_uploads_stop_showing_as_in_progress(self):
        data = self.share([OVERHEAD])
        self.assertEqual(409, call("GET", f"/share/{data['id']}")[0])
        self.assertEqual(409, call("GET", f"/download/{data['id']}/0")[0])
        key = handler._manifest_key(data["id"])
        manifest = json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=key)["Body"].read())
        manifest["createdAt"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        handler.s3.put_object(Bucket=handler.BUCKET_NAME, Key=key, Body=json.dumps(manifest))
        self.assertEqual(404, call("GET", f"/share/{data['id']}")[0])

    def test_server_errors_do_not_leak_details(self):
        original = handler.s3.get_object
        handler.s3.get_object = lambda **kwargs: (_ for _ in ()).throw(RuntimeError("secret internals"))
        try:
            status, body, _ = call("GET", "/share/ABCDEFGH23")
        finally:
            handler.s3.get_object = original
        self.assertEqual((500, {"error": "Something went wrong on the server"}), (status, body))

    # ---- upload notifications --------------------------------------------

    def test_lookups_never_list_the_bucket(self):
        original = handler.s3.list_objects_v2
        handler.s3.list_objects_v2 = lambda **kwargs: self.fail("listing is billed like a write")
        try:
            data = self.share([OVERHEAD + 1, OVERHEAD + 2])
            self.assertEqual(409, call("GET", f"/share/{data['id']}")[0])
            put(data["uploads"][1], b"b" * (OVERHEAD + 2))
            self.assertEqual(409, call("GET", f"/share/{data['id']}")[0], "one file still missing")
            put(data["uploads"][0], b"a" * (OVERHEAD + 1))
            self.assertEqual(200, call("GET", f"/share/{data['id']}")[0])
            self.assertEqual(200, call("GET", f"/download/{data['id']}/1")[0])
        finally:
            handler.s3.list_objects_v2 = original

    def test_upload_notifications_only_count_matching_files(self):
        data = self.share([OVERHEAD + 3])
        share_id = data["id"]
        notify(f"{share_id}/0", OVERHEAD + 2)       # wrong size
        notify(f"{share_id}/1", OVERHEAD + 3)       # no such file
        notify(f"{share_id}/manifest.json", 3)      # the manifest itself
        notify("_usage/2026-01-01.json", 3)         # a usage counter
        notify("ZZZZZZZZZZ/0", OVERHEAD + 3)        # unknown share
        self.assertEqual(409, call("GET", f"/share/{share_id}")[0])
        notify(f"{share_id}/0", OVERHEAD + 3)
        notify(f"{share_id}/0", OVERHEAD + 3)       # S3 may deliver an event twice
        self.assertEqual(200, call("GET", f"/share/{share_id}")[0])

    def test_files_finishing_together_are_all_recorded(self):
        data = self.share([OVERHEAD] * 3)
        threads = [threading.Thread(target=notify, args=(f"{data['id']}/{i}", OVERHEAD)) for i in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(200, call("GET", f"/share/{data['id']}")[0])

    # ---- cost caps -------------------------------------------------------

    def test_daily_totals_are_capped(self):
        limits = handler.DAILY_LIMITS
        limits.update(shares=2, uploadBytes=3 * OVERHEAD, downloads=3, downloadBytes=10**12)
        data = self.uploaded_share([b"x" * OVERHEAD], ip="198.51.100.1")
        self.share([OVERHEAD], ip="198.51.100.2")
        status, body, _ = call("POST", "/upload", {"files": [{"size": OVERHEAD, "meta": meta()}]}, "198.51.100.3")
        self.assertEqual(429, status)
        self.assertIn("peershare has reached", body["error"])

        for ip in ("198.51.100.4", "198.51.100.5", "198.51.100.6"):
            self.assertEqual(200, call("GET", f"/download/{data['id']}/0", ip=ip)[0])
        self.assertEqual(429, call("GET", f"/download/{data['id']}/0", ip="198.51.100.7")[0])
        self.assertEqual({"shares": 2, "uploadBytes": 2 * OVERHEAD, "downloads": 3, "downloadBytes": 3 * OVERHEAD},
                         self.usage()["total"])

    def test_daily_bytes_are_capped(self):
        handler.DAILY_LIMITS.update(uploadBytes=OVERHEAD + 100, downloadBytes=2 * (OVERHEAD + 50))
        data = self.uploaded_share([b"x" * (OVERHEAD + 50)])
        self.assertEqual(429, call("POST", "/upload", {"files": [{"size": OVERHEAD + 51, "meta": meta()}]})[0])
        self.assertEqual(200, call("GET", f"/download/{data['id']}/0")[0])
        self.assertEqual(200, call("GET", f"/download/{data['id']}/0", ip="203.0.113.9")[0])
        self.assertEqual(429, call("GET", f"/download/{data['id']}/0", ip="203.0.113.10")[0])

    def test_each_visitor_has_their_own_limit(self):
        handler.VISITOR_DAILY_LIMITS.update(shares=2, downloads=2)
        data = self.uploaded_share([b"x" * OVERHEAD], ip="198.51.100.1")
        self.share([OVERHEAD], ip="198.51.100.1")
        status, body, _ = call("POST", "/upload", {"files": [{"size": OVERHEAD, "meta": meta()}]}, "198.51.100.1")
        self.assertEqual(429, status)
        self.assertIn("You have reached", body["error"])
        self.share([OVERHEAD], ip="198.51.100.2")

        for _ in range(2):
            self.assertEqual(200, call("GET", f"/download/{data['id']}/0", ip="198.51.100.1")[0])
        self.assertEqual(429, call("GET", f"/download/{data['id']}/0", ip="198.51.100.1")[0])
        self.assertEqual(200, call("GET", f"/download/{data['id']}/0", ip="198.51.100.2")[0])

        stored = json.dumps(self.usage())
        self.assertNotIn("198.51.100", stored, "IP addresses are only stored as keyed hashes")
        self.assertEqual(2, len(self.usage()["visitors"]))

    def test_concurrent_requests_are_all_counted(self):
        handler.DAILY_LIMITS["shares"] = 30
        results = []
        lock = threading.Lock()

        def create(n):
            status = call("POST", "/upload", {"files": [{"size": OVERHEAD, "meta": meta()}]}, f"10.0.0.{n}")[0]
            with lock:
                results.append(status)

        threads = [threading.Thread(target=create, args=(n,)) for n in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(30, results.count(200), results)
        self.assertEqual(10, results.count(429), results)
        self.assertEqual(30, self.usage()["total"]["shares"])


if __name__ == "__main__":
    unittest.main()
