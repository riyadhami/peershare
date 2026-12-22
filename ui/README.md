# peershare UI

This is the frontend UI for the peershare P2P file sharing application. It's built with Next.js, TypeScript, and Tailwind CSS.

## Features

- Drag and drop file upload
- Upload one or more files of any type (images, ZIP, PDF, text...) with progress
- File sharing via six-character invite codes
- Files go straight to S3, never through the backend
- File downloading using invite codes
- Modern, responsive UI

## Prerequisites

- Node.js 18+ and npm
- The backend in [`../lambda_backend`](../lambda_backend), deployed or running locally

## Getting Started

### Install Dependencies

```bash
cd ui
npm install
```

### Development Server

```bash
npm run dev
```

This will start the development server on [http://localhost:3000](http://localhost:3000).

### Build for Production

```bash
npm run build
```

### Start Production Server

```bash
npm start
```

## How to Use

1. **Share Files**:
   - Go to the "Share Files" tab
   - Drag and drop files or click to select them, then click "Share"
   - Once uploaded, you'll receive an invite code
   - Send this code to anyone you want to share the files with

2. **Receive Files**:
   - Go to the "Receive Files" tab
   - Enter the invite code you received and click "Find Files"
   - Download the files you want

## Backend Integration

Requests to `/api/*` are forwarded to `BACKEND_URL` (default `http://localhost:8080`), which is read at build time. See [`../lambda_backend/README.md`](../lambda_backend/README.md) for deploying the backend or running it locally.

## Project Structure

- `src/app`: Next.js app router pages
- `src/components`: React components
- `src/lib`: API calls and formatting helpers
