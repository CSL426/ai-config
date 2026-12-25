import path from "node:path";
import { defineConfig } from "vite";

export default defineConfig({
  root: path.resolve(__dirname, "reader"),
  base: "./",
  build: {
    outDir: path.resolve(__dirname, "../ai_config/site_assets"),
    emptyOutDir: true,
  },
});
