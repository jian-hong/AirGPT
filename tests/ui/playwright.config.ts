import { defineConfig } from '@playwright/test';

// Viewport > 1400 so the left rail starts open (index.html syncSideForViewport).
export default defineConfig({
  testDir: '.',
  use: {
    baseURL: process.env.AIRGPT_URL,
    viewport: { width: 1440, height: 900 },
  },
});
