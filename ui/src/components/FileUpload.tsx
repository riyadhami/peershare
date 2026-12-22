'use client';

import { useEffect, useState } from 'react';
import { useDropzone } from 'react-dropzone';
import { FiUpload, FiX } from 'react-icons/fi';
import FileList from '@/components/FileList';
import InviteCode from '@/components/InviteCode';
import { DEFAULT_LIMITS, Share, errorMessage, getLimits, uploadFiles } from '@/lib/api';
import { formatSize } from '@/lib/format';

export default function FileUpload() {
  const [limits, setLimits] = useState(DEFAULT_LIMITS);
  const [files, setFiles] = useState<File[]>([]);
  const [progress, setProgress] = useState<number | null>(null);
  const [share, setShare] = useState<Share | null>(null);
  const [error, setError] = useState('');

  useEffect(() => {
    getLimits().then(setLimits).catch(() => {
      // Keep the defaults; the server still checks every upload.
    });
  }, []);

  const isUploading = progress !== null;
  const totalSize = files.reduce((sum, file) => sum + file.size, 0);
  const limitError =
    files.length > limits.maxFiles
      ? `You can share at most ${limits.maxFiles} files at once.`
      : totalSize > limits.maxUploadBytes
        ? `These files add up to ${formatSize(totalSize)}. The limit is ${formatSize(limits.maxUploadBytes)}.`
        : '';

  const { getRootProps, getInputProps, isDragActive } = useDropzone({
    disabled: isUploading,
    onDrop: (added) => {
      setError('');
      setFiles((current) => [...current, ...added]);
    },
  });

  const handleShare = async () => {
    setError('');
    setProgress(0);
    try {
      setShare(await uploadFiles(files, setProgress));
      setFiles([]);
    } catch (err) {
      setError(errorMessage(err, 'Failed to upload. Please check your connection and try again.'));
    } finally {
      setProgress(null);
    }
  };

  if (share) {
    return <InviteCode share={share} onReset={() => setShare(null)} />;
  }

  return (
    <div className="space-y-4">
      <div
        {...getRootProps()}
        className={`
          w-full p-8 border-2 border-dashed rounded-lg text-center cursor-pointer transition-all
          ${isDragActive
            ? 'border-blue-500 bg-blue-50'
            : 'border-gray-300 hover:border-blue-400 hover:bg-gray-50'
          }
          ${isUploading ? 'opacity-50 pointer-events-none' : ''}
        `}
      >
        <input {...getInputProps()} aria-label="Choose files" />
        <div className="flex flex-col items-center justify-center space-y-3">
          <div className="p-3 bg-blue-100 rounded-full">
            <FiUpload className="w-6 h-6 text-blue-500" />
          </div>
          <p className="text-lg font-medium">Drag & drop files here, or click to select</p>
          <p className="text-sm text-gray-500">
            Images, ZIP, PDF, text or any other type. Up to {limits.maxFiles} files,{' '}
            {formatSize(limits.maxUploadBytes)} in total.
          </p>
          <p className="text-xs text-gray-500">
            Files are encrypted in your browser before upload. Only people with the link can open them.
          </p>
        </div>
      </div>

      {files.length > 0 && (
        <>
          <FileList
            files={files.map((file) => ({ name: file.name, size: file.size, type: file.type }))}
            renderAction={(index) => (
              <button
                type="button"
                onClick={() => setFiles((current) => current.filter((_, i) => i !== index))}
                disabled={isUploading}
                className="p-1 text-gray-400 hover:text-red-600 disabled:opacity-50"
                aria-label={`Remove ${files[index].name}`}
              >
                <FiX className="w-4 h-4" />
              </button>
            )}
          />

          {isUploading ? (
            <div role="status">
              <div className="h-2 bg-gray-200 rounded-full overflow-hidden">
                <div className="h-full bg-blue-500 transition-all" style={{ width: `${progress}%` }} />
              </div>
              <p className="mt-2 text-sm text-center text-gray-600">
                {progress < 100 ? `Encrypting and uploading... ${progress}%` : 'Finishing up...'}
              </p>
            </div>
          ) : (
            <button type="button" onClick={handleShare} disabled={!!limitError} className="btn-primary w-full">
              Share {files.length === 1 ? '1 file' : `${files.length} files`} ({formatSize(totalSize)})
            </button>
          )}
        </>
      )}

      {(limitError || error) && (
        <p role="alert" className="text-sm text-red-600">{limitError || error}</p>
      )}
    </div>
  );
}
