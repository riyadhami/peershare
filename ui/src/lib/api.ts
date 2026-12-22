import axios from 'axios';
import {
  ENCRYPTION_OVERHEAD,
  FileMeta,
  decryptFile,
  decryptMeta,
  encryptFile,
  encryptMeta,
  exportKey,
  generateKey,
  importKey,
} from '@/lib/crypto';

// The browser calls the API directly, so the backend sees each visitor's own
// address for its per-visitor limits. Set NEXT_PUBLIC_API_URL at build time.
const API_BASE = (process.env.NEXT_PUBLIC_API_URL || 'http://localhost:8080').replace(/\/+$/, '');

// Files are encrypted and sent straight to S3, a few at a time.
const PARALLEL_UPLOADS = 3;

export interface SharedFile extends FileMeta {
  size: number;
}

export interface Share {
  id: string;
  /** The secret part of the link. Never sent to a server. */
  key: string;
  files: SharedFile[];
  expiresAt: string;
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

const SHARE_ID = /^[A-HJ-NP-Z2-9]{10}$/;

export function shareLink(share: Pick<Share, 'id' | 'key'>): string {
  return `${window.location.origin}/#${share.id}.${share.key}`;
}

/** Accepts a whole link, or just the part after "#". */
export function parseShareLink(text: string): { id: string; key: string } | null {
  const fragment = text.trim().split('#').pop() ?? '';
  const [id, key] = fragment.split('.');
  return id && key && SHARE_ID.test(id) ? { id, key } : null;
}

export async function getLimits(): Promise<Limits> {
  const { data } = await axios.get<Limits>(`${API_BASE}/limits`);
  return data;
}

/**
 * 1. Encrypts the file names and asks the backend for a share ID and one signed
 *    S3 upload URL per file, each only valid for the encrypted file's exact size.
 * 2. Encrypts each file and uploads it straight to S3.
 */
export async function uploadFiles(files: File[], onProgress: (percent: number) => void): Promise<Share> {
  const cryptoKey = await generateKey();
  const metas = files.map((file) => ({ name: file.name, type: file.type }));
  const { data } = await axios.post<{ id: string; expiresAt: string; uploads: string[] }>(`${API_BASE}/upload`, {
    files: await Promise.all(
      files.map(async (file, i) => ({
        size: file.size + ENCRYPTION_OVERHEAD,
        meta: await encryptMeta(cryptoKey, metas[i]),
      })),
    ),
  });

  const totalBytes = Math.max(1, files.reduce((sum, file) => sum + file.size + ENCRYPTION_OVERHEAD, 0));
  const sentBytes = files.map(() => 0);
  const report = () => onProgress(Math.round((sentBytes.reduce((a, b) => a + b, 0) / totalBytes) * 100));

  let next = 0;
  const worker = async () => {
    while (next < files.length) {
      const index = next++;
      const encrypted = await encryptFile(cryptoKey, files[index]);
      await axios.put(data.uploads[index], encrypted, {
        // Must match what the URL was signed for.
        headers: { 'Content-Type': 'application/octet-stream' },
        onUploadProgress: ({ loaded }) => {
          sentBytes[index] = loaded;
          report();
        },
      });
      sentBytes[index] = encrypted.size;
      report();
    }
  };
  await Promise.all(Array.from({ length: Math.min(PARALLEL_UPLOADS, files.length) }, worker));

  return {
    id: data.id,
    key: await exportKey(cryptoKey),
    files: files.map((file, i) => ({ ...metas[i], size: file.size })),
    expiresAt: data.expiresAt,
  };
}

export async function getShare(id: string, key: string): Promise<Share> {
  const cryptoKey = await importKey(key);
  const { data } = await axios.get<{ files: { size: number; meta: string }[]; expiresAt: string }>(
    `${API_BASE}/share/${encodeURIComponent(id)}`,
  );
  const files = await Promise.all(
    data.files.map(async (file) => ({
      ...(await decryptMeta(cryptoKey, file.meta)),
      size: file.size - ENCRYPTION_OVERHEAD,
    })),
  );
  return { id, key, files, expiresAt: data.expiresAt };
}

/** Downloads one encrypted file from S3, decrypts it here, and saves it. */
export async function downloadFile(
  share: Share,
  index: number,
  onProgress: (percent: number) => void,
): Promise<void> {
  const cryptoKey = await importKey(share.key);
  const { data } = await axios.get<{ url: string }>(
    `${API_BASE}/download/${encodeURIComponent(share.id)}/${index}`,
  );
  const encrypted = await axios.get<ArrayBuffer>(data.url, {
    responseType: 'arraybuffer',
    onDownloadProgress: ({ loaded, total }) => total && onProgress(Math.round((loaded / total) * 100)),
  });
  const file = share.files[index];
  // Saved as a generic download whatever the stated type, so nothing opens or runs in the page.
  const blob = new Blob([await decryptFile(cryptoKey, encrypted.data)], { type: 'application/octet-stream' });

  const url = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = url;
  link.download = file.name.replace(/[\\/:*?"<>|\x00-\x1f]/g, '_') || 'file';
  link.rel = 'noopener';
  document.body.appendChild(link);
  link.click();
  link.remove();
  setTimeout(() => URL.revokeObjectURL(url), 60_000);
}

export function errorMessage(error: unknown, fallback: string): string {
  if (axios.isAxiosError(error)) {
    if (typeof error.response?.data?.error === 'string') return error.response.data.error;
    if (error.response?.status === 429) return 'Too many requests. Please wait a moment and try again.';
    return fallback;
  }
  return error instanceof Error && error.message ? error.message : fallback;
}
