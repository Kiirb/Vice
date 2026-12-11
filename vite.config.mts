import {defineConfig} from 'vite';
import react from '@vitejs/plugin-react-swc';

// share.py serves UI assets through _resolve_ui_asset, which rejects any name
// containing a path separator and only knows the fonts/styles/scripts kinds.
// Chunks must be flat (no path separator) and have stable names (no hash).
// hls.js is split to scripts/hls.js so it is not bundled for local users.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: 'vice/ui',
    // fonts/ and index.html live here already and are not ours to delete.
    emptyOutDir: false,
    target: 'es2020',
    cssCodeSplit: false,
    sourcemap: false,
    rollupOptions: {
      input: 'ui-src/main.tsx',
      output: {
        entryFileNames: 'scripts/app.js',
        assetFileNames: 'styles/app.css',
        chunkFileNames: 'scripts/[name].js',
        manualChunks: (id) => id.includes('hls.js') ? 'hls' : undefined,
      },
    },
  },
});
