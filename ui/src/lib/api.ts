import axios from 'axios';

// Requests go to /api on this site and are forwarded to the backend by next.config.js.
// Set NEXT_PUBLIC_API_URL to have the browser call the backend directly instead.
const API_BASE = (process.env.NEXT_PUBLIC_API_URL || '/api').replace(/\/+$/, '');

// Files are sent straight to S3, a few at a time.
const PARALLEL_UPLOADS = 3;

export interface SharedFile {
  name: string;
  contentType: string;
  size: number;
}

export interface Share {
  code: string;
  files: SharedFile[];
  totalSize: number;
  expiresAt: string;
}

interface CreatedShare extends Share {
  uploads: { url: string; contentType: string }[];
}

export interface Limits {
  maxUploadBytes: number;
  maxFiles: number;
  shareTtlMinutes: number;
}

/** Shown until the server's own limits have loaded. The server enforces the real ones. */
export const DEFAULT_LIMITS: Limits = {
  maxUploadBytes: 100 * 1024 * 1024,
  maxFiles: 20,
  shareTtlMinutes: 24 * 60,
};

export async function getLimits(): Promise<Limits> {
  const { data } = await axios.get<Limits>(`${API_BASE}/limits`);
  return data;
}

/**
 * Step 1: the backend picks an invite code and returns one signed S3 upload URL per file.
 * Step 2: the browser uploads each file straight to S3. No file bytes pass through the backend.
 */
export async function uploadFiles(files: File[], onProgress: (percent: number) => void): Promise<Share> {
  const { data } = await axios.post<CreatedShare>(`${API_BASE}/upload`, {
    files: files.map((file) => ({ name: file.name, size: file.size, contentType: file.type })),
  });

  const totalBytes = Math.max(1, files.reduce((sum, file) => sum + file.size, 0));
  const sentBytes = files.map(() => 0);
  const report = () => onProgress(Math.round((sentBytes.reduce((a, b) => a + b, 0) / totalBytes) * 100));

  let next = 0;
  const worker = async () => {
    while (next < files.length) {
      const index = next++;
      const { url, contentType } = data.uploads[index];
      await axios.put(url, files[index], {
        // Must match what the URL was signed for.
        headers: { 'Content-Type': contentType },
        onUploadProgress: ({ loaded }) => {
          sentBytes[index] = loaded;
          report();
        },
      });
      sentBytes[index] = files[index].size;
      report();
    }
  };
  await Promise.all(Array.from({ length: Math.min(PARALLEL_UPLOADS, files.length) }, worker));

  const { uploads, ...share } = data;
  return share;
}

export async function getShare(code: string): Promise<Share> {
  const { data } = await axios.get<Share>(`${API_BASE}/share/${encodeURIComponent(code)}`);
  return data;
}

/** Redirects to a short-lived S3 link that downloads the file. */
export function downloadUrl(code: string, index: number): string {
  return `${API_BASE}/download/${encodeURIComponent(code)}/${index}`;
}

export function errorMessage(error: unknown, fallback: string): string {
  if (axios.isAxiosError(error) && typeof error.response?.data?.error === 'string') {
    return error.response.data.error;
  }
  return fallback;
}
