'use client';

import { useCallback, useEffect, useState } from 'react';
import { FiDownload } from 'react-icons/fi';
import FileList from '@/components/FileList';
import { Share, downloadFile, errorMessage, getShare, parseShareLink } from '@/lib/api';
import { formatExpiry, formatSize } from '@/lib/format';

interface FileDownloadProps {
  /** A link opened from the address bar, looked up straight away. */
  initialLink?: string;
}

export default function FileDownload({ initialLink = '' }: FileDownloadProps) {
  const [link, setLink] = useState(initialLink);
  const [share, setShare] = useState<Share | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState('');
  const [progress, setProgress] = useState<Record<number, number>>({});

  const lookUp = useCallback(async (text: string) => {
    setError('');
    setShare(null);
    const parsed = parseShareLink(text);
    if (!parsed) {
      setError('Paste the whole link you were sent, including the part after "#".');
      return;
    }
    setIsLoading(true);
    try {
      setShare(await getShare(parsed.id, parsed.key));
    } catch (err) {
      setError(errorMessage(err, 'Could not reach the server. Please try again.'));
    } finally {
      setIsLoading(false);
    }
  }, []);

  useEffect(() => {
    if (initialLink) {
      setLink(initialLink);
      lookUp(initialLink);
    }
  }, [initialLink, lookUp]);

  const handleDownload = async (index: number) => {
    if (!share) return;
    setError('');
    setProgress((current) => ({ ...current, [index]: 0 }));
    try {
      await downloadFile(share, index, (percent) => setProgress((current) => ({ ...current, [index]: percent })));
    } catch (err) {
      setError(errorMessage(err, 'The download failed. Please try again.'));
    } finally {
      setProgress(({ [index]: _, ...rest }) => rest);
    }
  };

  const totalSize = share?.files.reduce((sum, file) => sum + file.size, 0) ?? 0;

  return (
    <div className="space-y-4">
      <div className="bg-blue-50 p-4 rounded-lg border border-blue-100">
        <h3 className="text-lg font-medium text-blue-800 mb-2">Receive Files</h3>
        <p className="text-sm text-blue-600 mb-0">
          Open the link you were sent, or paste it here. Files are decrypted in your browser.
        </p>
      </div>

      <form
        onSubmit={(e) => {
          e.preventDefault();
          lookUp(link);
        }}
        className="space-y-4"
      >
        <div>
          <label htmlFor="shareLink" className="block text-sm font-medium text-gray-700 mb-1">
            Share link
          </label>
          <input
            type="text"
            id="shareLink"
            value={link}
            onChange={(e) => setLink(e.target.value)}
            placeholder="https://…/#ABCDEFGH23.…"
            className="input-field font-mono text-sm"
            autoComplete="off"
            spellCheck={false}
            disabled={isLoading}
            required
          />
          {error && <p role="alert" className="mt-1 text-sm text-red-600">{error}</p>}
        </div>

        <button type="submit" className="btn-primary w-full" disabled={isLoading || !link.trim()}>
          {isLoading ? 'Looking up...' : 'Find Files'}
        </button>
      </form>

      {share && (
        <div className="space-y-3">
          <FileList
            files={share.files}
            renderAction={(index) =>
              index in progress ? (
                <span className="text-sm text-gray-500 w-12 text-right" role="status">
                  {progress[index]}%
                </span>
              ) : (
                <button
                  type="button"
                  onClick={() => handleDownload(index)}
                  className="p-1 text-blue-500 hover:text-blue-700"
                  aria-label={`Download ${share.files[index].name}`}
                >
                  <FiDownload className="w-5 h-5" />
                </button>
              )
            }
          />
          <p className="text-xs text-gray-500">
            {share.files.length} {share.files.length === 1 ? 'file' : 'files'}, {formatSize(totalSize)} in total.
            Available until {formatExpiry(share.expiresAt)}.
          </p>
        </div>
      )}
    </div>
  );
}
