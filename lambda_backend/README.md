# peershare backend: AWS Lambda + S3

One Python Lambda that hands out short-lived signed S3 links. It never
handles file contents, and everything it stores is already encrypted by the
browser (see the [main README](../README.md)).

| Request | What happens |
|---|---|
| `GET /limits` | The upload limits, so the UI can show them. |
| `POST /upload` | Body `{"files": [{"size", "meta"}, ...]}`: encrypted sizes and encrypted names. Returns a 10-character share ID and one signed S3 upload URL per file, each accepting only that exact size. |
| `GET /share/{id}` | The encrypted file list and expiry time. 409 while the sender is still uploading. |
| `GET /download/{id}/{index}` | `{"url": ...}`, a signed S3 link to one encrypted file, valid for 10 seconds. |

S3 layout, which is the whole "database":

```
{id}/manifest.json    encrypted names, sizes, expiry, which files arrived
{id}/0, {id}/1, ...   the encrypted files
_usage/{date}.json    today's usage counters, in total and per visitor
```

**Finished uploads.** S3 notifies the Lambda each time a file is written, and
the Lambda marks it in the manifest. Looking up a share therefore only reads
the manifest; it never lists the bucket, which S3 bills like a write.

**Visitors** are told apart by a keyed hash of their IP address, as API
Gateway sees it. The browser calls the API directly for this reason; behind a
proxy every visitor would look the same.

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
SITE_URL=https://your-site.vercel.app ./deploy.sh
```

`SITE_URL` is required: only that site may call the API and the bucket from a
browser. The other settings have defaults:

| Variable | Default | Purpose |
|---|---|---|
| `AWS_REGION` | `us-east-1` | Region for everything |
| `BUCKET_NAME` | see below | Must be globally unique across all of S3 |
| `FUNCTION_NAME` | `peershare-backend` | Lambda function name |
| `ROLE_NAME` | `peershare-lambda-role` | IAM role name |
| `API_NAME` / `API_ID` | `peershare-api` | HTTP API to add the routes to |
| `MAX_UPLOAD_MB` | `100` | Total size of one share |
| `MAX_FILES` | `20` | Files in one share |
| `SHARE_TTL_HOURS` | `24` | How long a link works, 1 to 168. The bucket's lifecycle rule is set to match. |
| `MAX_DAILY_UPLOAD_GB` | `1` | Total uploads per UTC day, all users together |
| `MAX_DAILY_DOWNLOAD_GB` | `2` | Total downloads per UTC day, all users together |
| `MAX_DAILY_SHARES` | `50` | Shares created per UTC day |
| `MAX_DAILY_DOWNLOADS` | `200` | Downloads started per UTC day |
| `MAX_VISITOR_DAILY_UPLOAD_MB` / `_DOWNLOAD_MB` | `250` / `500` | The same per visitor |
| `MAX_VISITOR_DAILY_SHARES` / `_DOWNLOADS` | `10` / `40` | The same per visitor |
| `THROTTLE_RATE` / `THROTTLE_BURST` | `2` / `5` | API Gateway requests per second, all callers together |
| `LAMBDA_CONCURRENCY` | `3` | Copies of the function that may run at once |
| `LAMBDA_TIMEOUT` / `LAMBDA_MEMORY_MB` | `5` / `128` | Seconds and memory per run |
| `LOG_RETENTION_DAYS` | `3` | Days Lambda logs are kept (the default is forever) |
| `BUDGET_EMAIL` / `BUDGET_USD` | not set / `1` | Email alerts when the month's AWS bill heads past this amount |

`BUCKET_NAME` defaults to the bucket the function already uses, or a new
`peershare-files-<timestamp>` on the first deploy.

Besides the function, the script makes sure that:

- the bucket blocks public access, encrypts at rest, refuses plain HTTP and
  allows CORS from `SITE_URL` only;
- the function's role can only read and write objects in that bucket;
- the API allows CORS from `SITE_URL` only, has only the routes above, and is
  throttled; the function has no second, direct URL;
- a secret for hashing visitor IPs exists (kept across deploys).

The script is safe to re-run — it skips creating resources that already
exist, and always re-uploads the latest `handler.py`.

At the end it prints the API address. On Vercel, set `NEXT_PUBLIC_API_URL` to
it and redeploy the frontend.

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
- Per-visitor caps go by IP address, so someone with many addresses can still
  use up the day's total. The total caps still bound the bill.
- Throttling is shared by everyone, so a flood of requests can make the site
  slow for others for as long as it lasts.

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
example by running the tests once), with `ALLOWED_ORIGIN=http://localhost:3000`.
Local stores do not send upload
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
