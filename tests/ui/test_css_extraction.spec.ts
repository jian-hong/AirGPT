import { test, expect } from '@playwright/test';

// Acceptance for jian-hong/AirGPT#108 (AIRGPT-UI-03 phase 1).
// Pixel check is the ticket's screenshot gate. Structural checks also live in
// tests/ui/test_css_extraction.py so they run without a browser.

for (const [name, vp] of [['desktop', { width: 1440, height: 900 }], ['phone', { width: 390, height: 844 }]] as const) {
  test(`home renders identically after extraction (${name})`, async ({ page }) => {
    await page.setViewportSize(vp);
    await page.goto(process.env.AIRGPT_URL!);
    await expect(page).toHaveScreenshot(`home-${name}.png`, { maxDiffPixelRatio: 0.001 });
  });
}
test('no inline style blocks remain in index.html', async ({ page }) => {
  const html = await (await page.request.get(process.env.AIRGPT_URL!)).text();
  expect((html.match(/<style[ >]/g) ?? []).length).toBe(0);
});
test('every button still has a handler', async ({ page }) => {
  await page.goto(process.env.AIRGPT_URL!);
  // The ticket regex takes the first call in the attribute. Several controls
  // are `event.stopPropagation()`, `event.preventDefault()`, `document.getElementById(...)`
  // or `if(...)`, which are not page globals. Skip a dotted method and `if`.
  // Every other callee must still be a global function.
  const missing = await page.evaluate(() => [...document.querySelectorAll('[onclick]')]
    .flatMap(e => {
      const raw = e.getAttribute('onclick') || '';
      const names: string[] = [];
      const re = /([A-Za-z_]\w*)\s*\(/g;
      let m: RegExpExecArray | null;
      while ((m = re.exec(raw))) {
        if (raw[m.index - 1] === '.') continue;
        if (m[1] === 'if') continue;
        names.push(m[1]);
      }
      return names.filter(fn => typeof (window as any)[fn] !== 'function');
    }));
  expect(missing).toEqual([]);
});
