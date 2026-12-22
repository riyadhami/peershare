# peershare frontend

Next.js app that encrypts files in the browser ([`src/lib/crypto.ts`](src/lib/crypto.ts)),
uploads them straight to S3, and decrypts them on download. See the
[main README](../README.md) for how it fits together.

| File | Purpose |
|---|---|
| `src/lib/crypto.ts` | AES-GCM encryption of files and names, key in the link |
| `src/lib/api.ts` | Calls to the backend and S3 |
| `src/components/` | Share and receive screens |
| `next.config.js` | Security headers (CSP, HSTS, no framing) |

`NEXT_PUBLIC_API_URL` must be set at build time to the API Gateway address
that `lambda_backend/deploy.sh` prints. On Vercel, set it in the project's
environment variables and redeploy.

```bash
npm install
NEXT_PUBLIC_API_URL=http://localhost:8080 npm run dev
```
