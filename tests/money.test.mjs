/**
 * Dollar amounts in an answer keep their dollar signs; real formulas are still drawn.
 *   node --test tests/money.test.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import { createRequire } from "node:module";
const { chromium } = createRequire(import.meta.url)("playwright");
const html = fs.readFileSync(process.env.INDEX_HTML || new URL("../index.html", import.meta.url), "utf8");
const lib = (u) => fileURLToPath(new URL("../ui/vendor/" + u, import.meta.url));

function grab(name) {
  const m = new RegExp("^(async )?function " + name + "\\(", "m").exec(html);
  assert.ok(m, name + " not found");
  // top-level functions in index.html close with a brace in the first column
  return html.slice(m.index, html.indexOf("\n}\n", m.index) + 2);
}
let browser, page;
before(async () => {
  browser = await chromium.launch();
  page = await browser.newPage();
  await page.setContent('<!doctype html><body><div id="chat"></div></body>');
  for (const u of ["dompurify/purify.min.js", "marked/marked.min.js", "katex/katex.min.js"]) await page.addScriptTag({ path: lib(u) });
  const head = /^const _KATEX_SAFE=[\s\S]*?^function texOk.*$/m.exec(html)[0];
  await page.addScriptTag({ content: 'window.esc=s=>String(s).replace(/[&<>"]/g,c=>({"&":"&amp;","<":"&lt;",">":"&gt;",\'"\':"&quot;"}[c]));\n'
    + head + "\n" + ["sanitizeHtml", "mdFallback", "renderMd"].map(grab).join("\n") + "\nwindow.renderMd=renderMd;" });
});
after(async () => { await browser.close(); });

const show = (md) => page.evaluate((md) => {
  const c = document.getElementById("chat");
  c.innerHTML = renderMd(md);
  const maths = c.querySelectorAll(".katex").length;
  c.querySelectorAll(".katex").forEach((e) => e.replaceWith("[maths]"));
  return { maths, text: c.innerText.replace(/\s+/g, " ").trim() };
}, md);

const MONEY = [
  "Sales rose from $5,000 to $6,200 in May.",
  "S$40 each, was S$45.",
  "US$1,200/US$1,500 and RM 8,400",
  "Between $5-$10k, or $5M, then $7M.",
  "Price (US$) and cost (US$)",
  "It is $5 and $10.",
  "It costs $1,200 (was RM5,000$).",
  "Bought AAPL and MSFT for $300, sold for $350: profit $50.",
  "Pay 5$ now and 6$ later.",
  "=SUM($A$1:$A$10) and =VLOOKUP(A2,$B$2:$D$9,3) and $A:$A",
];
for (const t of MONEY) test("kept as money: " + t, async () => {
  const r = await show(t);
  assert.equal(r.maths, 0);
  assert.equal(r.text, t);
});

test("bold prices and prices in a table keep their signs", async () => {
  assert.equal((await show("From **$5,000** to **$6,200**.")).text, "From $5,000 to $6,200.");
  assert.equal((await show("| Item | May | June |\n|---|---|---|\n| Rice | $40 | $45 |\n| Oil | $7 | $8 |")).text, "Item May June Rice $40 $45 Oil $7 $8");
});

test("code is never searched for maths", async () => {
  assert.equal((await show("Run `echo $HOME$PATH` or `$x$`")).text, "Run echo $HOME$PATH or $x$");
  const r = await show("```bash\ncost=$a$\necho $$ $$\n```");
  assert.equal(r.maths, 0);
  assert.equal(r.text, "cost=$a$ echo $$ $$");
});

for (const [t, want] of [
  ["Euler wrote $e^{i\\pi}+1=0$ once.", "Euler wrote [maths] once."],
  ["If $x$ and $y$ grow, $2x+1$ grows.", "If [maths] and [maths] grow, [maths] grows."],
  ["The $n$th term, $Na^+$ ions, ($a_1$).", "The [maths]th term, [maths] ions, ([maths])."],
  ["Take $5 \\text{ kg}$ of it for $20.", "Take [maths] of it for $20."],
  ["$$\\frac{a}{b}$$", "[maths]"],
]) test("still maths: " + t, async () => assert.equal((await show(t)).text, want));
