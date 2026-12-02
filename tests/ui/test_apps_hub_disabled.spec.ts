import { test, expect } from '@playwright/test';

// Acceptance for jian-hong/AirGPT#106.
// Run via pytest tests/ui/test_apps_hub_disabled.py (starts the stub host)
// or: AIRGPT_URL=http://127.0.0.1:PORT npx playwright test tests/ui/test_apps_hub_disabled.spec.ts

test('stopped app explains itself', async ({ page }) => {
  await page.goto(process.env.AIRGPT_URL!);
  await page.getByRole('button', { name: /Apps/ }).click();
  const card = page.locator('.apps-hub-card[data-app="openforge"]');
  await expect(card.locator('button:disabled')).toHaveCount(0);
  await expect(card.getByText(/not running/i)).toBeVisible();
  await card.getByRole('button', { name: 'Check again' }).click();
  await expect(card.locator('.ah-dot')).toHaveAttribute('title', /.+/);
});
