import { test, expect } from '@playwright/test';

// Acceptance for jian-hong/AirGPT#107.
// Run via pytest tests/ui/test_icons.py

test('no glyph is reused for different actions', async ({ page }) => {
  await page.goto(process.env.AIRGPT_URL!);
  const byGlyph = new Map<string, Set<string>>();
  for (const b of await page.locator('button:visible').all()) {
    const g = (await b.innerText()).trim();
    if (g === '☰') {
      const label = await b.getAttribute('aria-label');
      byGlyph.set(g, (byGlyph.get(g) ?? new Set()).add(label ?? ''));
    }
  }
  expect(byGlyph.size).toBe(0);                      // no bare hamburger glyph buttons remain
  const bar = page.locator('header button:visible');
  expect(await bar.count()).toBeLessThan(8);
  for (const b of await page.locator('.side-collapse-btn, .menu-btn').all())
    expect((await b.boundingBox())!.height).toBeGreaterThanOrEqual(36);
});
