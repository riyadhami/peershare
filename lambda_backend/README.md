# peershare backend — AWS Lambda + S3 edition

A second, alternative backend for peershare (the original raw-socket version in
[`../p2p`](../p2p) still exists and still works for local/VM hosting — this is
for when you want the frontend on Vercel and a pay-per-request AWS backend
instead of an always-on VM).

## Why this looks different from the socket version

Lambda can't keep a `socket.listen()` open between requests, and each
invocation may run on a different machine with no shared memory or disk —
see the conversation that led here for the full reasoning. So the design
changes from "raw TCP P2P transfer" to "stateless signed-URL handoff":

| Request | What happens |
|---|---|
| `GET /limits` | Returns the upload limits, so the UI can show them. |
| `POST /upload` | Body `{"files": [{"name", "size", "contentType"}, ...]}`. Lambda picks a six-character invite code, writes a small manifest to S3 and returns one **presigned S3 PUT URL** per file. The browser uploads each file **directly to S3**, bypassing Lambda's ~6MB payload limit entirely. |
| `GET /share/{code}` | Returns the file names, sizes and expiry time. Answers 409 while the sender is still uploading. |
| `GET /download/{code}/{index}` | **302-redirects** to a presigned GET URL for one file, counted from 0. The browser downloads straight from S3. |
| `GET /download/{code}` | The same, for a share with a single file. |

Any file type works (images, ZIP, PDF, text, video...). Downloads are always
sent as attachments, so a shared HTML or SVG file is saved, never opened in the browser.

Each share lives under its code's S3 prefix: `{code}/manifest.json` plus
`{code}/0`, `{code}/1`, ... — that's the entire "database," and it's why this
works statelessly across however many parallel Lambda instances AWS decides
to run.

**Limits.** Each upload URL is signed for the exact size the browser announced,
so S3 rejects anything bigger and the limits below cannot be bypassed. The
manifest records an expiry time that Lambda checks; the bucket's lifecycle
rule removes the objects afterwards.

**Finished uploads.** S3 notifies the Lambda each time a file is written, and
the Lambda marks it in the manifest. Looking up a share therefore only reads
the manifest; it never lists the bucket, which S3 bills like a write.

**Older frontend.** Its API (5-digit codes) is no longer served: its upload
links had no size limit, and its lookups listed the bucket on every request.
Its upload call answers "please reload the page".

The bucket stays **private** (default S3 "block public access" settings are
untouched). The only way to read or write an object is with a valid,
time-limited, cryptographically signed URL — there is no public bucket
policy.

## What you need

- An AWS account, with the **AWS CLI v2** installed and authenticated
  (`aws configure`, or `aws sso login`, or env vars — whatever you normally use).
  Run `aws sts get-caller-identity` to confirm it's working.
- `zip` available on your PATH (already present on macOS/Linux; on Windows,
  Git Bash includes it).
- IAM permissions to create S3 buckets, IAM roles, and Lambda functions.

## Deploy

```bash
cd lambda_backend
./deploy.sh
```

Optional environment variables (all have defaults):

| Variable | Default | Purpose |
|---|---|---|
| `AWS_REGION` | `us-east-1` | Region for everything |
| `BUCKET_NAME` | see below | Must be globally unique across all of S3 |
| `FUNCTION_NAME` | `peershare-backend` | Lambda function name |
| `ROLE_NAME` | `peershare-lambda-role` | IAM role name |
| `API_NAME` / `API_ID` | `peershare-api` | HTTP API to add the routes to |
| `MAX_UPLOAD_MB` | `100` | Total size of one share |
| `MAX_FILES` | `20` | Files in one share |
| `SHARE_TTL_HOURS` | `24` | How long an invite code works, 1 to 168. The bucket's lifecycle rule is set to match. |
| `MAX_DAILY_UPLOAD_GB` | `1` | Total uploads per UTC day, all users together |
| `MAX_DAILY_DOWNLOAD_GB` | `2` | Total downloads per UTC day, all users together |
| `MAX_DAILY_SHARES` | `50` | Shares created per UTC day |
| `MAX_DAILY_DOWNLOADS` | `200` | Downloads started per UTC day |
| `THROTTLE_RATE` / `THROTTLE_BURST` | `2` / `5` | API Gateway requests per second, all callers together |
| `LAMBDA_CONCURRENCY` | `3` | Copies of the function that may run at once |
| `LAMBDA_TIMEOUT` / `LAMBDA_MEMORY_MB` | `5` / `128` | Seconds and memory per run |
| `LOG_RETENTION_DAYS` | `3` | Days Lambda logs are kept (the default is forever) |
| `BUDGET_EMAIL` / `BUDGET_USD` | not set / `1` | Email alerts when the month's AWS bill heads past this amount |

`BUCKET_NAME` defaults to the bucket the function already uses, or a new
`peershare-files-<timestamp>` on the first deploy.

The script is safe to re-run — it skips creating resources that already
exist, and always re-uploads the latest `handler.py`.

It also adds any missing routes to the API Gateway HTTP API and, at the end, prints its URL, e.g.:

```
https://abc123xyz.execute-api.us-east-1.amazonaws.com
```

## Wire it up to the Vercel frontend

```bash
cd ../ui
vercel env add BACKEND_URL production
# paste the URL printed above (no trailing slash)
vercel --prod
```

`next.config.js` forwards everything under `/api/` to `BACKEND_URL`.

Deploy the backend first, then the frontend: the new frontend needs the new
routes, while the old one keeps working with the new backend.

## Cost

Normal use stays at $0 within AWS's free tiers. Every paid part has a hard
cap, so even someone deliberately hammering the site all month costs little:

| What you pay for | Price (us-east-1) | Guardrail | Worst case per month |
|---|---|---|---|
| S3 storage | $0.023 per GB-month | 1 GB uploaded per day, deleted after 1–2 days | ~$0.05 |
| Downloads out of S3 | $0.09 per GB after 100 GB free | 2 GB and 200 downloads per day = at most 60 GB | $0 |
| S3 writes | $0.005 per 1,000 | 50 shares and 200 downloads per day; no bucket listings | ~$0.35 |
| S3 reads | $0.0004 per 1,000 | Throttling (requests beyond the caps cost one read) | ~$4 |
| API Gateway | $1 per million | Throttled to 2 requests/second for everyone together | ~$5 |
| Lambda | $0.20 per million, plus free compute | 3 copies at most, 5 s and 128 MB each | ~$1 |
| CloudWatch logs | $0.50 per GB stored | Deleted after 3 days | under $1 |
| Unfinished multipart uploads, old file versions | storage price | Lifecycle rule removes them after a day | $0 |

The last four rows only reach those numbers if someone sends 2 requests every
second for the whole month. Set `BUDGET_EMAIL` and you get an email well before
that: the budget defaults to $1. A budget only alerts; the caps are what stop
spending.

When a cap is reached, uploads or downloads answer "try again tomorrow" until
midnight UTC. With the defaults that allows about 10 full-size shares and 20
full-size downloads per day; raise the caps if real use hits them.

What the caps cannot fully cover:

- A signed download link can be fetched again until it expires. Links last
  only 10 seconds; the browser uses them immediately.
- The caps and throttling are shared by everyone, so one heavy user can use up
  the day for all. HTTP APIs do not support AWS WAF, which is how per-visitor
  limits are normally added.

## Testing locally

The tests run against a local S3-compatible store, so presigned URLs are
checked for real. With Docker:

```bash
docker run -d --name peershare-minio -p 9000:9000 \
  -e MINIO_ROOT_USER=minioadmin -e MINIO_ROOT_PASSWORD=minioadmin \
  bitnamilegacy/minio:2025.7.23
export BUCKET_NAME=peershare-test AWS_ENDPOINT_URL_S3=http://localhost:9000 \
  AWS_ACCESS_KEY_ID=minioadmin AWS_SECRET_ACCESS_KEY=minioadmin AWS_REGION=us-east-1
pip install boto3
python -m unittest test_handler -v
```

With the same variables, `python local_server.py` serves the API on
http://localhost:8080 for running the UI against (create the bucket first, for
example by running the tests once). Local stores do not send upload
notifications, so the tests and the local server pass them on themselves.

## Updating the function after editing `handler.py`

Just re-run `./deploy.sh` — it detects the function already exists and runs
`update-function-code` instead of `create-function`.

## Tearing it down

```bash
aws lambda delete-function --function-name peershare-backend --region us-east-1
aws iam delete-role-policy --role-name peershare-lambda-role --policy-name peershare-s3-access
aws iam detach-role-policy --role-name peershare-lambda-role --policy-arn arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole
aws iam delete-role --role-name peershare-lambda-role
aws s3 rm s3://<your-bucket-name> --recursive
aws s3api delete-bucket --bucket <your-bucket-name> --region us-east-1
```
