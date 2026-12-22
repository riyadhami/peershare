# peershare

Share files of any type (images, ZIP, PDF, video…) through an end-to-end
encrypted link. Up to 20 files and 100 MB per share; links expire after 24 hours.

- **Frontend:** Next.js on Vercel ([`ui/`](ui))
- **Backend:** one Python 3.12 AWS Lambda behind API Gateway, files in S3 ([`lambda_backend/`](lambda_backend))

## How it works

1. **Sharing.** The browser creates a random 256-bit key and encrypts every
   file and file name with it (AES-GCM). It asks the Lambda for a share ID and
   one signed upload link per file, then uploads the encrypted files straight
   to S3. The sender gets a link like `https://site/#K7M2QXAB9P.<key>`.
2. **Receiving.** Opening the link loads the encrypted file list, and each
   download comes straight from S3 and is decrypted in the browser.

The key is only ever in the part of the link after `#`, which browsers never
send to a server. Vercel, the Lambda, S3 and AWS only ever see encrypted
bytes, so a leaked bucket, log or AWS account reveals no file contents or names.

## Security

| Risk | Protection |
|---|---|
| Someone reads the stored files | End-to-end encryption in the browser; the server never has the key. S3 also encrypts at rest. |
| Someone guesses a link | 10-character random share IDs, and a 256-bit key on top. |
| Files changed in storage | AES-GCM detects any change; the download fails instead of returning altered files. |
| Uploading more than announced | Each upload link only accepts the exact size it was signed for, and expires after an hour. |
| Running up the AWS bill | Daily caps per visitor and in total, request throttling, at most 3 Lambda copies at once, files deleted after expiry, budget email. See [cost](lambda_backend/README.md#cost). |
| Other sites using the API or bucket | CORS only allows your site. |
| Plain HTTP | The bucket refuses non-HTTPS requests; the site sends HSTS. |
| Malicious shared files (HTML, SVG) | Always saved as downloads, never opened in the page. |
| Script injection, clickjacking | Content Security Policy limits where the page can connect; the site cannot be framed. |
| Leaking internals | Errors return a generic message; visitor IPs are stored only as keyed hashes. |

What it cannot protect against: anyone who has the whole link can download the
files until they expire, so share links only with the intended people.

## Deploy

1. **Backend** (needs the AWS CLI, signed in):
   ```bash
   cd lambda_backend
   SITE_URL=https://your-site.vercel.app BUDGET_EMAIL=you@example.com ./deploy.sh
   ```
   It prints the API address at the end.
2. **Frontend:** on Vercel, set `NEXT_PUBLIC_API_URL` to that address (no
   trailing slash) and redeploy. The project's root directory is `ui`.

Re-running `deploy.sh` is safe. Details, settings and the cost table are in
[lambda_backend/README.md](lambda_backend/README.md).

## Develop locally

See [lambda_backend/README.md](lambda_backend/README.md#testing-locally) for
running the backend against a local S3 store, then:

```bash
cd ui && npm install && NEXT_PUBLIC_API_URL=http://localhost:8080 npm run dev
```
