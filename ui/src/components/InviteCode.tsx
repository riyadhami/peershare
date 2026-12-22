'use client';

import { useState } from 'react';
import { FiCheck, FiCopy } from 'react-icons/fi';
import FileList from '@/components/FileList';
import { Share } from '@/lib/api';
import { formatExpiry } from '@/lib/format';

interface InviteCodeProps {
  share: Share;
  onReset: () => void;
}

export default function InviteCode({ share, onReset }: InviteCodeProps) {
  const [copied, setCopied] = useState(false);

  const copyToClipboard = async () => {
    try {
      await navigator.clipboard.writeText(share.code);
      setCopied(true);
      setTimeout(() => setCopied(false), 2000);
    } catch {
      // Not available on plain HTTP; the code can still be selected by hand.
    }
  };

  return (
    <div className="space-y-4">
      <div className="p-4 bg-green-50 border border-green-200 rounded-lg">
        <h3 className="text-lg font-medium text-green-800">Ready to Share!</h3>
        <p className="text-sm text-green-600 mb-3">
          Anyone with this invite code can download the files:
        </p>

        <div className="flex items-center">
          <div className="flex-1 bg-white p-3 rounded-l-md border border-r-0 border-gray-300 font-mono text-lg tracking-widest">
            {share.code}
          </div>
          <button
            type="button"
            onClick={copyToClipboard}
            className="p-3 bg-blue-500 hover:bg-blue-600 text-white rounded-r-md transition-colors"
            aria-label="Copy invite code"
          >
            {copied ? <FiCheck className="w-5 h-5" /> : <FiCopy className="w-5 h-5" />}
          </button>
        </div>

        <p className="mt-3 text-xs text-gray-500">
          The code works until {formatExpiry(share.expiresAt)}. After that the files are deleted.
        </p>
      </div>

      <FileList files={share.files} />

      <button type="button" onClick={onReset} className="btn-secondary w-full">
        Share more files
      </button>
    </div>
  );
}
