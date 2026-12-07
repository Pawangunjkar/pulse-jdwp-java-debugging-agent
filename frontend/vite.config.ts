import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";

// When the API runs with PULSE_API_TOKEN, the dev proxy adds it to every /api call,
// so the console needs no sign-in form. The token never reaches the browser.
const token = process.env.PULSE_API_TOKEN || "";

export default defineConfig({
  plugins: [react()],
  server: {
    proxy: {
      "/api": {
        target: "http://127.0.0.1:8099",
        headers: token ? { Authorization: `Bearer ${token}` } : {},
      },
    },
  },
});
