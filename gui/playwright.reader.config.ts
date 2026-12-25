import { defineConfig } from "@playwright/test";

export default defineConfig({
  testDir: "./tests-reader",
  fullyParallel: true,
  workers: 2,
  use: {
    baseURL: "http://127.0.0.1:4174",
    viewport: { width: 1280, height: 800 },
    trace: "retain-on-failure",
  },
  webServer: {
    command: "pnpm run build:reader && node tests-reader/server.mjs",
    url: "http://127.0.0.1:4174",
    reuseExistingServer: false,
  },
});
