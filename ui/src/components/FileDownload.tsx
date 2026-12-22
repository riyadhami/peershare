'use client';

import { useState } from 'react';
import { FiDownload } from 'react-icons/fi';
import FileList from '@/components/FileList';
import { Share, downloadUrl, errorMessage, getShare } from '@/lib/api';
import { formatExpiry, formatSize } from '@/lib/format';

export default function FileDownload() {
  const [inviteCode, setInviteCode] = useState('');
  const [share, setShare] = useState<Share | null>(null);
  const [isLoading, setIsLoading] = useState(false);
  const [error, setError] = useState('');

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError('');
    setShare(null);
    setIsLoading(true);
    try {
      setShare(await getShare(inviteCode.trim()));
    } catch (err) {
      setError(errorMessage(err, 'Could not reach the server. Please try again.'));
    } finally {
      setIsLoading(false);
    }
  };

  return (
    <div className="space-y-4">
      <div className="bg-blue-50 p-4 rounded-lg border border-blue-100">
        <h3 className="text-lg font-medium text-blue-800 mb-2">Receive Files</h3>
        <p className="text-sm text-blue-600 mb-0">
          Enter the invite code shared with you to see and download the files.
        </p>
      </div>

      <form onSubmit={handleSubmit} className="space-y-4">
        <div>
          <label htmlFor="inviteCode" className="block text-sm font-medium text-gray-700 mb-1">
            Invite Code
          </label>
          <input
            type="text"
            id="inviteCode"
            value={inviteCode}
            onChange={(e) => setInviteCode(e.target.value.toUpperCase())}
            placeholder="For example K7M2QX"
            className="input-field font-mono"
            autoComplete="off"
            disabled={isLoading}
            required
          />
          {error && <p role="alert" className="mt-1 text-sm text-red-600">{error}</p>}
        </div>

        <button type="submit" className="btn-primary w-full" disabled={isLoading || !inviteCode.trim()}>
          {isLoading ? 'Looking up...' : 'Find Files'}
        </button>
      </form>

      {share && (
        <div className="space-y-3">
          <FileList
            files={share.files}
            renderAction={(index) => (
              // A plain link lets the browser download straight from S3, with its own progress display.
              <a
                href={downloadUrl(share.code, index)}
                download
                className="p-1 text-blue-500 hover:text-blue-700"
                aria-label={`Download ${share.files[index].name}`}
              >
                <FiDownload className="w-5 h-5" />
              </a>
            )}
          />
          <p className="text-xs text-gray-500">
            {share.files.length} {share.files.length === 1 ? 'file' : 'files'}, {formatSize(share.totalSize)} in
            total. Available until {formatExpiry(share.expiresAt)}.
          </p>
        </div>
      )}
    </div>
  );
}
