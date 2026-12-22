"""
Runs handler.py as a plain HTTP server, for trying the backend without AWS.

Point it at any S3-compatible store, for example MinIO:

    BUCKET_NAME=peershare-local AWS_ENDPOINT_URL_S3=http://localhost:9000 \
    AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin AWS_REGION=us-east-1 \
    ALLOWED_ORIGIN=http://localhost:3000 python local_server.py

Then run the UI with NEXT_PUBLIC_API_URL=http://localhost:8080. The store needs
CORS allowing PUT and GET from http://localhost:3000.
"""
import os
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit

import handler
from handler import lambda_handler

PORT = int(os.environ.get("PORT", "8080"))


class LambdaProxy(BaseHTTPRequestHandler):
    """Turns each request into an API Gateway HTTP API (payload 2.0) event."""

    def _invoke(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode("utf-8") if length else None
        event = {
            "rawPath": urlsplit(self.path).path,
            "requestContext": {"http": {"method": self.command, "sourceIp": self.client_address[0]}},
            "headers": {k.lower(): v for k, v in self.headers.items()},
            "body": body,
            "isBase64Encoded": False,
        }
        result = lambda_handler(event, None)
        if result["statusCode"] == 409:
            # On AWS, S3 tells the Lambda about each finished upload. Local stores
            # don't, so look for the files here and pass them on the same way.
            self._report_uploads(event["rawPath"])
            result = lambda_handler(event, None)
        payload = (result.get("body") or "").encode("utf-8")
        self.send_response(result["statusCode"])
        for name, value in result.get("headers", {}).items():
            self.send_header(name, value)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    @staticmethod
    def _report_uploads(path):
        code = path.strip("/").split("/")[1].upper()
        listing = handler.s3.list_objects_v2(Bucket=handler.BUCKET_NAME, Prefix=f"{code}/")
        records = [{"s3": {"object": {"key": obj["Key"], "size": obj["Size"]}}}
                   for obj in listing.get("Contents", [])]
        handler.handle_s3_event({"Records": records})

    do_GET = do_POST = do_OPTIONS = _invoke


if __name__ == "__main__":
    print(f"peershare Lambda running locally on http://localhost:{PORT}")
    ThreadingHTTPServer(("", PORT), LambdaProxy).serve_forever()
