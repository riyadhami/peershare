/**
 * End-to-end encryption, done entirely in the browser with the Web Crypto API.
 *
 * Each share gets a random 256-bit AES-GCM key. Files and their names are
 * encrypted with it before upload, and it travels only in the share link
 * after the "#", which browsers never send to any server. The backend, S3 and
 * AWS store ciphertext they cannot read.
 *
 * Encrypted layout: 12-byte random IV, then ciphertext with its 16-byte tag.
 * GCM's tag also detects any change to the stored bytes.
 */

const IV_BYTES = 12;
/** IV + GCM tag. The server uses the same number to check sizes. */
export const ENCRYPTION_OVERHEAD = IV_BYTES + 16;

export interface FileMeta {
  name: string;
  type: string;
}

function toBase64Url(bytes: Uint8Array): string {
  let binary = '';
  bytes.forEach((byte) => (binary += String.fromCharCode(byte)));
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
}

function fromBase64Url(text: string): Uint8Array {
  const padded = text.replace(/-/g, '+').replace(/_/g, '/') + '='.repeat((4 - (text.length % 4)) % 4);
  return Uint8Array.from(atob(padded), (char) => char.charCodeAt(0));
}

function requireCrypto(): SubtleCrypto {
  if (!globalThis.crypto?.subtle) {
    throw new Error('Encryption needs a secure (https) connection and a current browser.');
  }
  return globalThis.crypto.subtle;
}

export async function generateKey(): Promise<CryptoKey> {
  return requireCrypto().generateKey({ name: 'AES-GCM', length: 256 }, true, ['encrypt', 'decrypt']);
}

export async function exportKey(key: CryptoKey): Promise<string> {
  return toBase64Url(new Uint8Array(await requireCrypto().exportKey('raw', key)));
}

export async function importKey(text: string): Promise<CryptoKey> {
  const raw = fromBase64Url(text);
  if (raw.length !== 32) throw new Error('This link is incomplete.');
  return requireCrypto().importKey('raw', raw, { name: 'AES-GCM' }, false, ['decrypt']);
}

async function encrypt(key: CryptoKey, data: BufferSource): Promise<Uint8Array> {
  const iv = crypto.getRandomValues(new Uint8Array(IV_BYTES));
  const ciphertext = new Uint8Array(await requireCrypto().encrypt({ name: 'AES-GCM', iv }, key, data));
  const out = new Uint8Array(IV_BYTES + ciphertext.length);
  out.set(iv);
  out.set(ciphertext, IV_BYTES);
  return out;
}

async function decrypt(key: CryptoKey, data: Uint8Array): Promise<ArrayBuffer> {
  try {
    return await requireCrypto().decrypt(
      { name: 'AES-GCM', iv: data.subarray(0, IV_BYTES) },
      key,
      data.subarray(IV_BYTES),
    );
  } catch {
    throw new Error('These files could not be decrypted. Check that you have the whole link.');
  }
}

export async function encryptFile(key: CryptoKey, file: File): Promise<Blob> {
  return new Blob([await encrypt(key, await file.arrayBuffer())], { type: 'application/octet-stream' });
}

export async function decryptFile(key: CryptoKey, data: ArrayBuffer): Promise<ArrayBuffer> {
  return decrypt(key, new Uint8Array(data));
}

/** File names can be long; this keeps the encrypted metadata within the server's limit. */
const MAX_NAME_LENGTH = 200;

export async function encryptMeta(key: CryptoKey, meta: FileMeta): Promise<string> {
  let name = meta.name;
  if (name.length > MAX_NAME_LENGTH) {
    const dot = name.lastIndexOf('.');
    const extension = dot > 0 && name.length - dot <= 16 ? name.slice(dot) : '';
    name = name.slice(0, MAX_NAME_LENGTH - extension.length) + extension;
  }
  const json = JSON.stringify({ name, type: meta.type.slice(0, 100) });
  return toBase64Url(await encrypt(key, new TextEncoder().encode(json)));
}

export async function decryptMeta(key: CryptoKey, text: string): Promise<FileMeta> {
  const parsed = JSON.parse(new TextDecoder().decode(await decrypt(key, fromBase64Url(text))));
  return {
    name: typeof parsed.name === 'string' && parsed.name ? parsed.name : 'file',
    type: typeof parsed.type === 'string' ? parsed.type : '',
  };
}
