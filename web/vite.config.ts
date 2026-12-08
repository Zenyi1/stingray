import react from '@vitejs/plugin-react';
import {defineConfig} from 'vite';

// The built UI is served by the Python bot (src/stingray/web.py) from
// src/stingray/static. In development, `npm run dev` proxies the API to a
// bot running locally on port 8080.
export default defineConfig({
  plugins: [react()],
  build: {
    outDir: '../src/stingray/static',
    emptyOutDir: true,
  },
  server: {
    proxy: {'/api': 'http://127.0.0.1:8080'},
  },
});
