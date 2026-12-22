import { ReactNode } from 'react';
import { FiArchive, FiFile, FiFileText, FiFilm, FiImage, FiMusic } from 'react-icons/fi';
import { formatSize } from '@/lib/format';

interface FileListProps {
  files: { name: string; size: number; contentType: string }[];
  renderAction?: (index: number) => ReactNode;
}

function iconFor(name: string, contentType: string) {
  if (contentType.startsWith('image/')) return FiImage;
  if (contentType.startsWith('video/')) return FiFilm;
  if (contentType.startsWith('audio/')) return FiMusic;
  if (/\.(zip|rar|7z|tar|gz|tgz)$/i.test(name)) return FiArchive;
  if (contentType.startsWith('text/') || /\.(pdf|docx?|md)$/i.test(name)) return FiFileText;
  return FiFile;
}

export default function FileList({ files, renderAction }: FileListProps) {
  return (
    <ul className="border border-gray-200 rounded-md divide-y divide-gray-200">
      {files.map((file, index) => {
        const Icon = iconFor(file.name, file.contentType);
        return (
          <li key={index} className="flex items-center gap-3 p-3">
            <Icon className="w-5 h-5 text-blue-500 flex-shrink-0" />
            <span className="flex-1 min-w-0 truncate text-sm font-medium" title={file.name}>
              {file.name}
            </span>
            <span className="text-sm text-gray-500 whitespace-nowrap">{formatSize(file.size)}</span>
            {renderAction?.(index)}
          </li>
        );
      })}
    </ul>
  );
}
