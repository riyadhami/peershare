"""
Tests for handler.py against a real S3-compatible store, so that presigned
URLs and their signatures are checked for real.

    docker run -d --name peershare-minio -p 9000:9000 minio/minio server /data
    BUCKET_NAME=peershare-test AWS_ENDPOINT_URL_S3=http://localhost:9000 \
    AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin AWS_REGION=us-east-1 \
    python -m unittest test_handler -v
"""
import json
import os
import re
import threading
import unittest
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

if not os.environ.get("AWS_ENDPOINT_URL_S3"):
    raise unittest.SkipTest("Set AWS_ENDPOINT_URL_S3 to a test S3 store, see the module docstring")

import handler  # noqa: E402  (needs the environment above)

handler.MAX_UPLOAD_BYTES = 1024 * 1024
handler.MAX_FILES = 3


def call(method, path, body=None):
    event = {"rawPath": path, "requestContext": {"http": {"method": method}}}
    if body is not None:
        event["body"] = json.dumps(body)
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
    handler.lambda_handler({"Records": [{"s3": {"object": {"key": key, "size": size}}}]}, None)


def put(upload, content):
    status = http("PUT", upload["url"], content, {"Content-Type": upload["contentType"]})[0]
    if status == 200:  # local stores do not send notifications, so stand in for S3
        notify(re.search(r"[A-Z2-9]{6}/\d+(?=\?)", upload["url"]).group(0), len(content))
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
        handler.DAILY_UPLOAD_BYTES = handler.DAILY_DOWNLOAD_BYTES = 10**9
        handler.DAILY_SHARES = handler.DAILY_DOWNLOADS = 10**6
        handler.s3.delete_object(Bucket=handler.BUCKET_NAME, Key=handler._usage_key())

    def usage(self):
        return json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=handler._usage_key())["Body"].read())

    def share(self, files):
        status, data, _ = call("POST", "/upload", {"files": files})
        self.assertEqual(200, status, data)
        return data

    def test_any_file_type_round_trips(self):
        png = bytes(range(256)) * 1000
        zip_bytes = b"PK\x03\x04" + os.urandom(5000)
        data = self.share([
            {"name": "фото.png", "size": len(png), "contentType": "image/png"},
            {"name": "archive.zip", "size": len(zip_bytes), "contentType": "application/zip"},
            {"name": "empty.txt", "size": 0, "contentType": ""},
        ])
        code = data["code"]
        self.assertRegex(code, r"^[A-Z2-9]{6}$")

        self.assertEqual(409, call("GET", f"/share/{code}")[0], "not uploaded yet")
        self.assertEqual(200, put(data["uploads"][0], png))
        self.assertEqual(200, put(data["uploads"][1], zip_bytes))
        self.assertEqual(200, put(data["uploads"][2], b""))

        status, listing, _ = call("GET", f"/share/{code.lower()}")
        self.assertEqual(200, status)
        self.assertEqual(["фото.png", "archive.zip", "empty.txt"], [f["name"] for f in listing["files"]])
        self.assertEqual("application/octet-stream", listing["files"][2]["contentType"])

        for index, expected in enumerate([png, zip_bytes, b""]):
            status, _, headers = call("GET", f"/download/{code}/{index}")
            self.assertEqual(302, status)
            status, body, s3_headers = http("GET", headers["Location"])
            self.assertEqual((200, expected), (status, body))
            self.assertIn("attachment;", s3_headers["Content-Disposition"])
            if index == 0:
                self.assertIn("%D1%84%D0%BE%D1%82%D0%BE.png", s3_headers["Content-Disposition"])
                self.assertEqual("image/png", s3_headers["Content-Type"])
        self.assertEqual(404, call("GET", f"/download/{code}/3")[0])
        self.assertEqual(404, call("GET", f"/download/{code}/-1")[0])
        self.assertEqual(400, call("GET", f"/download/{code}")[0], "several files need an index")

    def test_upload_urls_only_accept_the_announced_size(self):
        data = self.share([{"name": "a.bin", "size": 10, "contentType": "application/octet-stream"}])
        self.assertNotEqual(200, put(data["uploads"][0], b"x" * 11))
        self.assertNotEqual(200, put(data["uploads"][0], b"x" * 9))
        self.assertEqual(200, put(data["uploads"][0], b"x" * 10))

    def test_single_file_downloads_without_an_index(self):
        data = self.share([{"name": "notes.txt", "size": 2, "contentType": "text/plain"}])
        put(data["uploads"][0], b"hi")
        status, _, headers = call("GET", f"/download/{data['code']}")
        self.assertEqual(302, status)
        self.assertEqual(b"hi", http("GET", headers["Location"])[1])

    def test_limits_are_enforced(self):
        file = {"name": "a", "size": 1, "contentType": "text/plain"}
        self.assertEqual(413, call("POST", "/upload", {"files": [file] * 4})[0])
        self.assertEqual(413, call("POST", "/upload", {"files": [{**file, "size": 1024 * 1024 + 1}]})[0])
        self.assertEqual(200, call("POST", "/upload", {"files": [{**file, "size": 1024 * 1024}]})[0])
        self.assertEqual(400, call("POST", "/upload", {"files": []})[0])
        self.assertEqual(400, call("POST", "/upload", {"files": [{"name": "a", "size": -1}]})[0])
        self.assertEqual(400, call("POST", "/upload", {"files": [{"name": "a", "size": "1"}]})[0])
        self.assertEqual(400, handler.lambda_handler(
            {"rawPath": "/upload", "requestContext": {"http": {"method": "POST"}}, "body": "nope"}, None)["statusCode"])
        status, limits, _ = call("GET", "/limits")
        self.assertEqual((200, 3, 1440), (status, limits["maxFiles"], limits["shareTtlMinutes"]))

    def test_names_are_cleaned_and_made_unique(self):
        data = self.share([
            {"name": "../../etc/passwd", "size": 1},
            {"name": "C:\\Users\\me\\Passwd", "size": 1},
            {"name": "..", "size": 1},
        ])
        self.assertEqual(["passwd", "Passwd (1)", "unnamed-file"], [f["name"] for f in data["files"]])
        self.assertEqual(
            "attachment; filename=\"_ _x.png\"; filename*=UTF-8''%C3%A9%20%22x.png",
            handler.content_disposition('é "x.png'))

    def test_expired_and_unknown_codes_are_rejected(self):
        data = self.share([{"name": "a.txt", "size": 1}])
        put(data["uploads"][0], b"a")
        key = f"{data['code']}/manifest.json"
        manifest = json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=key)["Body"].read())
        manifest["expiresAt"] = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        handler.s3.put_object(Bucket=handler.BUCKET_NAME, Key=key, Body=json.dumps(manifest))

        for path in (f"/share/{data['code']}", f"/download/{data['code']}/0", "/share/ZZZZZZ", "/share/../x"):
            self.assertEqual(404, call("GET", path)[0], path)
        self.assertEqual(404, call("GET", "/nothing")[0])

    def test_previous_frontend_api_is_gone(self):
        status, _, _ = call("POST", "/upload", {"filename": "old.png", "contentType": "image/png"})
        self.assertEqual(410, status, "its upload links had no size limit")
        self.assertEqual(404, call("GET", "/download/53817")[0])

    def test_lookups_never_list_the_bucket(self):
        data = self.share([{"name": "a", "size": 1}, {"name": "b", "size": 2}])
        original = handler.s3.list_objects_v2
        handler.s3.list_objects_v2 = lambda **kwargs: self.fail("listing is billed like a write")
        try:
            self.assertEqual(409, call("GET", f"/share/{data['code']}")[0])
            put(data["uploads"][1], b"bb")
            self.assertEqual(409, call("GET", f"/share/{data['code']}")[0], "one file still missing")
            put(data["uploads"][0], b"a")
            self.assertEqual(200, call("GET", f"/share/{data['code']}")[0])
            self.assertEqual(302, call("GET", f"/download/{data['code']}/1")[0])
        finally:
            handler.s3.list_objects_v2 = original

    def test_upload_notifications_only_count_matching_files(self):
        data = self.share([{"name": "a", "size": 3}])
        code = data["code"]
        notify(f"{code}/0", 2)                 # wrong size
        notify(f"{code}/1", 3)                 # no such file
        notify(f"{code}/manifest.json", 3)     # the manifest itself
        notify("_usage/2026-01-01.json", 3)    # a usage counter
        notify("ZZZZZZ/0", 3)                  # unknown share
        self.assertEqual(409, call("GET", f"/share/{code}")[0])
        notify(f"{code}/0", 3)
        notify(f"{code}/0", 3)                 # S3 may deliver an event twice
        self.assertEqual(200, call("GET", f"/share/{code}")[0])

    def test_files_finishing_together_are_all_recorded(self):
        data = self.share([{"name": str(i), "size": 1} for i in range(3)])
        threads = [threading.Thread(target=notify, args=(f"{data['code']}/{i}", 1)) for i in range(3)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(200, call("GET", f"/share/{data['code']}")[0])

    def test_daily_share_and_download_counts(self):
        handler.DAILY_SHARES, handler.DAILY_DOWNLOADS = 2, 3
        data = self.share([{"name": "a", "size": 0}])
        put(data["uploads"][0], b"")
        self.share([{"name": "b", "size": 0}])
        self.assertEqual(429, call("POST", "/upload", {"files": [{"name": "c", "size": 0}]})[0],
                         "empty files still cost an S3 write per share")
        for _ in range(3):
            self.assertEqual(302, call("GET", f"/download/{data['code']}")[0])
        self.assertEqual(429, call("GET", f"/download/{data['code']}")[0])
        self.assertEqual({"shares": 2, "uploadBytes": 0, "downloads": 3, "downloadBytes": 0}, self.usage())

    def test_daily_upload_cap(self):
        handler.DAILY_UPLOAD_BYTES = 1000
        self.share([{"name": "a", "size": 600}])
        status, data, _ = call("POST", "/upload", {"files": [{"name": "b", "size": 500}]})
        self.assertEqual(429, status)
        self.assertIn("today's upload limit", data["error"])
        self.share([{"name": "c", "size": 400}])
        self.assertEqual(1000, self.usage()["uploadBytes"])

    def test_daily_download_cap(self):
        handler.DAILY_DOWNLOAD_BYTES = 250
        data = self.share([{"name": "a.bin", "size": 100}])
        put(data["uploads"][0], b"x" * 100)
        self.assertEqual(302, call("GET", f"/download/{data['code']}")[0])
        self.assertEqual(302, call("GET", f"/download/{data['code']}")[0])
        status, body, _ = call("GET", f"/download/{data['code']}")
        self.assertEqual(429, status)
        self.assertIn("today's download limit", body["error"])
        self.assertEqual(200, self.usage()["downloadBytes"])

    def test_concurrent_requests_are_all_counted(self):
        handler.DAILY_UPLOAD_BYTES = 30
        results = []
        def upload():
            results.append(call("POST", "/upload", {"files": [{"name": "a", "size": 1}]})[0])
        threads = [threading.Thread(target=upload) for _ in range(40)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        self.assertEqual(30, results.count(200), results)
        self.assertEqual(10, results.count(429), results)
        self.assertEqual(30, self.usage()["uploadBytes"])

    def test_abandoned_uploads_stop_showing_as_in_progress(self):
        data = self.share([{"name": "a.txt", "size": 1}])
        key = f"{data['code']}/manifest.json"
        manifest = json.loads(handler.s3.get_object(Bucket=handler.BUCKET_NAME, Key=key)["Body"].read())
        manifest["createdAt"] = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        handler.s3.put_object(Bucket=handler.BUCKET_NAME, Key=key, Body=json.dumps(manifest))
        status, body, _ = call("GET", f"/share/{data['code']}")
        self.assertEqual((404, "These files were never fully uploaded"), (status, body["error"]))

if __name__ == "__main__":
    unittest.main()
