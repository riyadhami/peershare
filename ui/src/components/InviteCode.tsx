'use client';

import { useState } from 'react';
import { FiCheck, FiCopy, FiLock } from 'react-icons/fi';
import FileList from '@/components/FileList';
import { Share, shareLink } from '@/lib/api';
import { formatExpiry } from '@/lib/format';

interface InviteCodeProps {
  share: Share;
  onReset: () => void;
}

export default function InviteCode({ share, onReset }: InviteCodeProps) {
  const [copied, setCopied] = useState(false);
  const link = shareLink(share);

  const copyToClipboard = async () => {
    try {
      await navigator.clipboard.writeText(link);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Clipboard access can be refused; the link can still be selected by hand.
    }
  };

  return (
    <div className="space-y-4">
      <div className="p-4 bg-green-50 border border-green-200 rounded-lg">
        <h3 className="text-lg font-medium text-green-800">Ready to Share!</h3>
        <p className="text-sm text-green-600 mb-3">Send this link to the people who should get the files:</p>

        <div className="flex items-stretch">
          <input
            readOnly
            value={link}
            onFocus={(e) => e.currentTarget.select()}
            className="flex-1 min-w-0 bg-white p-3 rounded-l-md border border-r-0 border-gray-300 font-mono text-sm"
            aria-label="Share link"
          />
          <button
            type="button"
            onClick={copyToClipboard}
            className="p-3 bg-blue-500 hover:bg-blue-600 text-white rounded-r-md transition-colors"
            aria-label="Copy share link"
          >
            {copied ? <FiCheck className="w-5 h-5" /> : <FiCopy className="w-5 h-5" />}
          </button>
        </div>

        <p className="mt-3 text-xs text-gray-600 flex items-start gap-1">
          <FiLock className="w-3 h-3 mt-0.5 flex-shrink-0" />
          <span>
            The key that unlocks the files is part of this link and never reaches our servers. Anyone with the
            whole link can download the files until {formatExpiry(share.expiresAt)}; after that they are deleted.
          </span>
        </p>
      </div>

      <FileList files={share.files} />

      <button type="button" onClick={onReset} className="btn-secondary w-full">
        Share more files
      </button>
    </div>
  );
}
