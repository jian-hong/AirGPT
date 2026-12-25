/**
 * The real page with no internet: starts the app, blocks and records every request to another
 * host, and checks that nothing was tried and that answers still render.
 *   node --test tests/offline_page.test.mjs
 */
import { test, before, after } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import net from "node:net";
import http from "node:http";
import { spawn } from "node:child_process";
import { createRequire } from "node:module";
const { chromium } = createRequire(import.meta.url)("playwright");
const ROOT = path.resolve(new URL("../", import.meta.url).pathname);

const freePort = () => new Promise((res) => { const s = net.createServer(); s.listen(0, "127.0.0.1", () => { const p = s.address().port; s.close(() => res(p)); }); });
async function until(fn, ms = 40000) { const t = Date.now(); for (;;) { try { if (await fn()) return; } catch {} if (Date.now() - t > ms) throw new Error("timed out"); await new Promise((r) => setTimeout(r, 300)); } }

const ANSWER = [
  "Sales rose from $5,000 to $6,200.", "",
  "| Item | Amount |", "|---|---:|", "| Rice | $40 |", "| Oil | $7 |", "",
  "1. Count", "2. Compare", "   - by shop", "", "> Keep one week of stock.", "",
  "```python", "print('ok')", "```", "", "Reorder at $R = d \\times L$.", "",
  "```mermaid", "flowchart LR", "  a[Order] --> b[Pack]", "```", "",
].join("\n");

let app, model, browser, ctx, BASE, tmp;
const outside = [], asked = [];
before(async () => {
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), "offl-"));
  model = http.createServer((req, res) => {
    let b = ""; req.on("data", (d) => (b += d)); req.on("end", () => {
      const j = JSON.parse(b || "{}"); asked.push(JSON.stringify(j.messages || []));
      const small = (j.max_tokens ?? 999) <= 128;
      const text = small ? '{"complexity":"low","needs_sympy":false}' : ANSWER;
      if (j.stream) { res.writeHead(200, { "Content-Type": "text/event-stream" }); res.end(`data: ${JSON.stringify({ choices: [{ delta: { content: text } }] })}\n\ndata: [DONE]\n\n`); }
      else { res.writeHead(200, { "Content-Type": "application/json" }); res.end(JSON.stringify({ choices: [{ message: { role: "assistant", content: text } }] })); }
    });
  });
  const llm = await freePort(), port = await freePort();
  await new Promise((r) => model.listen(llm, "127.0.0.1", r));
  fs.writeFileSync(path.join(tmp, "env.local"), `OLLAMA_BASE_URL=http://127.0.0.1:${llm}\nOLLAMA_MODEL=stub-model\n`);
  // A proxy that refuses everything: the server has no internet either.
  const env = { ...process.env, HTTPS_PROXY: "http://127.0.0.1:9", HTTP_PROXY: "http://127.0.0.1:9", https_proxy: "http://127.0.0.1:9", http_proxy: "http://127.0.0.1:9", NO_PROXY: "127.0.0.1,localhost", no_proxy: "127.0.0.1,localhost", HF_HUB_OFFLINE: "1", TRANSFORMERS_OFFLINE: "1" };
  app = spawn("python3", [path.join(ROOT, "tests/devkit/run_app.py"), "--root", ROOT, "--port", String(port), "--data", path.join(tmp, "data"), "--env", path.join(tmp, "env.local")], { env, stdio: "ignore" });
  BASE = `http://127.0.0.1:${port}`;
  await until(async () => (await fetch(BASE + "/")).ok);
  await fetch(BASE + "/api/legal/accept", { method: "POST", headers: { "Content-Type": "application/json" }, body: '{"age_ok":true}' });
  browser = await chromium.launch();
  ctx = await browser.newContext({ viewport: { width: 1440, height: 900 } });
  await ctx.route((u) => /^(https?|wss?):$/.test(u.protocol) && u.origin !== BASE, (r) => { outside.push(r.request().url()); return r.abort(); });
});
after(async () => {
  try { await browser?.close(); } catch {}
  try { app?.kill("SIGKILL"); } catch {}
  try { model?.close(); model?.closeAllConnections(); } catch {}
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
});

async function open(p = "/") { const page = await ctx.newPage(); await page.goto(BASE + p, { waitUntil: "load" }); await page.waitForTimeout(1500); return page; }
async function ask(page, q) {
  const n = await page.evaluate(() => lastId || 0);
  await page.fill("#input", q);
  await page.click("#sendBtn");
  await page.waitForFunction(() => !document.getElementById("ai-stream") && !aiPending && document.querySelector('#chat .msg.ai-msg[id^="msg-"]'), null, { timeout: 40000 });
  await page.waitForTimeout(900);
  return n;
}

test("opening the page asks no other host for anything, and the fonts are the page's own", async () => {
  const page = await open();
  assert.deepEqual(outside, []);
  const ok = await page.evaluate(async () => { await document.fonts.load("500 14px 'DM Sans'"); await document.fonts.load("14px 'IBM Plex Mono'"); return [...document.fonts].filter((f) => f.status === "loaded").map((f) => f.family.replace(/"/g, "")); });
  assert.ok(ok.includes("DM Sans") && ok.includes("IBM Plex Mono"), ok.join());
  assert.equal(await page.evaluate(() => [window.marked, window.DOMPurify, window.katex, window.html2canvas].every(Boolean)), true);
  assert.equal(await page.evaluate(() => !!window.mermaid || !!window.require), false, "the two big libraries wait until they are needed");
  await page.close();
});

test("a new install shows the business menu, and one switch shows the rest", async () => {
  const page = await open();
  const shown = () => page.evaluate(() => [...document.querySelectorAll("#sideNav .nav-item, #sideNav .nav-label, #sideNav .workspace-switch button")].filter((e) => e.getClientRects().length).map((e) => e.textContent.replace(/[▼▶]|Beta/g, "").trim()));
  assert.deepEqual(await shown(), ["New chat", "Chats", "Projects", "Helpers", "Files", "Apps", "Settings"]);
  await page.click("#navBizApps"); await page.waitForTimeout(700);
  assert.deepEqual(await page.$$eval(".apps-biz h4", (e) => e.map((x) => x.textContent)), ["Netie Crew", "DropConvert"]);
  await page.click("#navBizSettings"); await page.click('.sc-nav-item[data-panel="general"]');
  assert.equal(await page.isVisible('.sc-nav-item[data-panel="git"]'), false);
  await page.check("#setFullMenu"); await page.waitForTimeout(400);
  assert.equal(await page.isVisible('.sc-nav-item[data-panel="git"]'), true);
  await page.evaluate(() => closeSettings());
  const all = await shown();
  assert.ok(all.includes("OpenIDE") && all.includes("Marketplace") && !all.includes("Files"), all.join());
  await page.reload({ waitUntil: "load" }); await page.waitForTimeout(1200);
  assert.ok((await shown()).includes("OpenForge"), "the choice is kept");
  await page.evaluate(() => AirMenu.set(false));
  await page.close();
});

test("tables, lists, code, maths, diagrams and money render with no internet", async () => {
  const page = await open();
  await page.evaluate(() => newChat());
  await ask(page, "hello there, please show me everything you can draw");
  await page.waitForSelector("#chat .mermaid.mm-rendered svg", { timeout: 20000 });
  const r = await page.evaluate(() => {
    const b = [...document.querySelectorAll("#chat .msg.ai-msg .ai-block")].pop();
    return {
      cells: [...b.querySelectorAll("td")].map((x) => x.textContent), right: getComputedStyle(b.querySelectorAll("td")[1]).textAlign,
      items: b.querySelectorAll("ol > li").length, nested: b.querySelectorAll("ol ul li").length, quote: !!b.querySelector("blockquote"),
      code: b.querySelector("pre code")?.textContent.trim(), maths: b.querySelectorAll(".katex").length, text: b.textContent,
    };
  });
  assert.deepEqual(r.cells, ["Rice", "$40", "Oil", "$7"]);
  assert.equal(r.right, "right");
  assert.deepEqual([r.items, r.nested, r.quote, r.code, r.maths], [2, 1, true, "print('ok')", 1]);
  assert.match(r.text, /from \$5,000 to \$6,200\./);
  assert.deepEqual(outside, []);
  await page.close();
});

test("a sheet is totalled over every row, and the reply says which rows", async () => {
  const page = await open();
  await page.evaluate(() => newChat());
  const csv = path.join(tmp, "sales.csv");
  fs.writeFileSync(csv, "Product,Amount\n" + Array.from({ length: 3000 }, (_, i) => `${i % 2 ? "Rice" : "Oil"},${i + 1}`).join("\n"));
  await page.setInputFiles("#fileIn", csv);
  await page.waitForSelector("#stageBar :text('sales.csv')");
  await ask(page, "What is the total amount?");
  const last = page.locator("#chat .msg.ai-msg").last();
  assert.match(await last.innerText(), /Total of Amount: 4,501,500 \(3,000 of 3,000 rows, sales\.csv\)/);
  assert.equal(await last.locator(".src-box summary").innerText(), "1 source");
  await page.close();
});

test("the web is asked only after the exact words were shown and accepted", async () => {
  const page = await open();
  await page.evaluate(() => newChat());
  await ask(page, "Please verify invoice INV-204 for me, RM 8,400, and search again");
  assert.equal(await page.locator("#chat .src-web").count(), 0, "no search ran on its own");
  await page.click(".turn-last-ai .src-askbtn");
  const words = await page.inputValue("#srcWords");
  assert.ok(!/INV-204|8,400/.test(words), words);
  await page.fill("#srcWords", "e-invoice rules Malaysia");
  await page.click(".src-form button[type=submit]");
  await page.waitForFunction(() => /e-invoice rules Malaysia/.test(document.querySelector("#chat .msg.ai-msg:last-of-type .src-web, #chat .turn-last-ai .src-web")?.textContent || ""), null, { timeout: 40000 });
  const said = await page.locator("#chat .turn-last-ai .src-web").innerText();
  assert.match(said, /Tried to search the web for .?e-invoice rules Malaysia[\s\S]*could not be reached/);
  // the first answer is kept as version 1
  assert.equal((await page.locator("#chat .turn-last-ai .ver span").innerText()).replace(/\s/g, ""), "2/2");
  await page.close();
});

test("editing an earlier question keeps both versions, and the arrows switch", async () => {
  const page = await open();
  await page.evaluate(() => newChat());
  await ask(page, "first question about rice"); await ask(page, "second question about oil");
  const mine = () => page.$$eval("#chat .msg.me .body", (e) => e.map((x) => x.innerText.trim()));
  assert.deepEqual(await mine(), ["first question about rice", "second question about oil"]);
  await page.locator(".msg.me .msg-edit").first().click();
  await page.fill("#input", "first question about flour"); await page.click("#sendBtn");
  await page.waitForFunction(() => !aiPending && document.querySelector(".ver"), null, { timeout: 40000 });
  await page.waitForTimeout(800);
  assert.deepEqual(await mine(), ["first question about flour"]);
  await page.locator('.ver button[aria-label="Previous version"]').click(); await page.waitForTimeout(900);
  assert.deepEqual(await mine(), ["first question about rice", "second question about oil"]);
  await page.locator('.ver button[aria-label="Next version"]').click(); await page.waitForTimeout(900);
  assert.deepEqual(await mine(), ["first question about flour"]);
  await page.close();
});

test("on a phone nothing floats over the chat and the version arrows stay on one line", async () => {
  const page = await open();
  await page.setViewportSize({ width: 390, height: 844 });
  await page.evaluate(() => newChat());
  await ask(page, "first question about rice");
  await page.locator(".msg.me .msg-edit").first().click();
  await page.fill("#input", "first question about flour"); await page.click("#sendBtn");
  await page.waitForFunction(() => !aiPending && document.querySelector(".ver"), null, { timeout: 40000 });
  assert.equal(await page.isVisible("#sideCollapseBtn"), false, "the menu button at the top does this job");
  assert.equal(await page.isVisible("#bugReportBtn"), false, "reporting is in Settings");
  assert.equal(await page.isVisible("#menuBtn"), true);
  const h = await page.locator(".ver").first().evaluate((e) => e.getBoundingClientRect().height);
  assert.ok(h <= 30, "arrows are " + h + "px tall");
  await page.close();
});

test("the chat answers from the knowledge space that was picked, with sources that open", async () => {
  const post = (u, b) => fetch(BASE + u, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(b) }).then((r) => r.json());
  for (const [name, text] of [["Leave rules", "Annual leave is 14 days in the first year of work."], ["Stock", "Annual stock count is in June."]]) {
    const f = path.join(tmp, name + ".txt"); fs.writeFileSync(f, text);
    const sp = await post("/api/rag/spaces", { name });
    await post(`/api/rag/spaces/${sp.space.id}/sources`, { paths: [f] });
  }
  const page = await open();
  await page.evaluate(() => newChat());
  await page.evaluate(() => ChatSources.pick());
  await page.click('.src-list button:has-text("Leave rules")');
  // The page reads a chat's settings a moment after it opens; that late answer must not undo the choice.
  await page.evaluate(() => dispatchEvent(new CustomEvent("air:chat-prefs", { detail: { session: 0, space: null } })));
  assert.match(await page.innerText("#spaceChip"), /Leave rules/);
  asked.length = 0;
  await ask(page, "How many days of annual leave?");
  const stray = asked.find((a) => a.includes("stock count"));
  assert.ok(asked.some((a) => a.includes("14 days")) && !stray, "only the picked space was read: " + (stray || "").replace(/^[\s\S]*(.{300}stock count.{100})[\s\S]*$/, "$1"));
  await page.click(".turn-last-ai .src-box summary");
  assert.match(await page.innerText(".turn-last-ai .src-row"), /Leave rules[\s\S]*14 days/);
  await page.reload({ waitUntil: "load" }); await page.waitForTimeout(2500);
  assert.match(await page.innerText("#spaceChip"), /Leave rules/, "the choice stays with the chat");
  await page.close();
});

test("the code editor and the admin page also load from this PC", async () => {
  const page = await open();
  await page.evaluate(async () => {
    showWorkspace("openide");
    await new Promise((r) => setTimeout(r, 800));
    const real = window.api;
    window.api = (u, o) => String(u).startsWith("/api/fs/read") ? Promise.resolve(new Response(JSON.stringify({ content: "hello editor" }))) : real(u, o);
    await openIDEFile("notes.txt");
  });
  await page.waitForSelector("#openideEditor .monaco-editor .view-line", { state: "attached", timeout: 20000 });
  assert.match((await page.textContent("#openideEditor .view-lines")).replace(/\u00a0/g, " "), /hello editor/);
  await page.close();
  await (await open("/admin")).close();
  assert.deepEqual(outside, []);
});
