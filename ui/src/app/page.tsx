'use client';

import { useEffect, useState } from 'react';
import FileUpload from '@/components/FileUpload';
import FileDownload from '@/components/FileDownload';

const TABS = [
  { id: 'upload', label: 'Share Files' },
  { id: 'download', label: 'Receive Files' },
] as const;

type TabId = (typeof TABS)[number]['id'];

export default function Home() {
  const [activeTab, setActiveTab] = useState<TabId>('upload');
  const [openedLink, setOpenedLink] = useState('');

  // A share link carries its key after "#"; open it on the Receive tab.
  useEffect(() => {
    const open = () => {
      if (window.location.hash.length > 1) {
        setOpenedLink(window.location.href);
        setActiveTab('download');
      }
    };
    open();
    window.addEventListener('hashchange', open);
    return () => window.removeEventListener('hashchange', open);
  }, []);

  return (
    <div className="container mx-auto px-4 py-8 max-w-4xl">
      <header className="text-center mb-12">
        <h1 className="text-4xl font-bold text-blue-600 mb-2">peershare</h1>
        <p className="text-xl text-gray-600">Share files with an encrypted link</p>
      </header>

      <div className="bg-white rounded-lg shadow-lg p-6">
        <div className="flex border-b mb-6">
          {TABS.map((tab) => (
            <button
              key={tab.id}
              type="button"
              className={`px-4 py-2 font-medium ${
                activeTab === tab.id
                  ? 'text-blue-600 border-b-2 border-blue-600'
                  : 'text-gray-500 hover:text-gray-700'
              }`}
              onClick={() => setActiveTab(tab.id)}
            >
              {tab.label}
            </button>
          ))}
        </div>

        {/* Both stay mounted, so switching tabs does not interrupt an upload or lose the share link. */}
        <div className={activeTab === 'upload' ? '' : 'hidden'}>
          <FileUpload />
        </div>
        <div className={activeTab === 'download' ? '' : 'hidden'}>
          <FileDownload initialLink={openedLink} />
        </div>
      </div>

      <footer className="mt-12 text-center text-gray-500 text-sm">
        <p>peershare &copy; {new Date().getFullYear()}</p>
      </footer>
    </div>
  );
}
