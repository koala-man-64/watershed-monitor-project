import react from "@vitejs/plugin-react";
import { defineConfig } from "vitest/config";

const LOCAL_API_TARGET = "http://localhost:9091";

export default defineConfig({
  plugins: [react()],
  server: {
    // The local Azure Maps allow-list only contains http://localhost:3000, so
    // fail on a busy port instead of moving to one where the basemap is denied.
    port: Number(process.env.PORT) || 3000,
    strictPort: true,
    proxy: {
      "/api": { target: LOCAL_API_TARGET, changeOrigin: false, secure: false },
    },
  },
  build: {
    // Azure Static Web Apps deploys client/build, and staticwebapp.config.json
    // keeps /static/* out of the navigation fallback.
    outDir: "build",
    assetsDir: "static",
    sourcemap: true,
  },
  test: {
    environment: "jsdom",
    globals: true,
    setupFiles: "./src/setupTests.ts",
    mockReset: true,
    unstubEnvs: true,
  },
});
