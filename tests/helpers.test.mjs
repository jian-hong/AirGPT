/**
 * The Helpers screen (ui/helpers.js) in a real browser: the real app, and a small stand-in for
 * Netie Crew that speaks its addresses.
 *   node --test tests/helpers.test.mjs
 */
import { test, before, after, beforeEach } from "node:test";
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

let crew, app, browser, BASE, tmp, S;
const got = [];
function fresh() {
  got.length = 0;
  S = { armed: true, bots: [{ id: "aaa001", name: "Scout", job: "Reads", last_message: "Hi", needs_you: 1, questions: 0, routines: 1 }],
    plans: [{ id: "bbb001", name: "Brief", at: "08:00", days: [], enabled: true, next_run: new Date(Date.now() + 36e5).toISOString(), last_run: null, last_status: null }],
    asks: [{ id: "ccc001", title: "Scout wants to send a mail", lines: ["to: a@b.co", "<img src=x onerror=window.__xss=1>"], yes: "Allow", no: "Do not allow" }],
    questions: [{ id: "ddd001", space_id: "aaa001", who: "Scout", state: "open", kind: "ask", question: "Which one?", many: false, other: true, options: [{ id: "1", label: "Short", hint: "" }, { id: "2", label: "Long", hint: "all" }] }],
    items: [{ kind: "said", text: "**Done**\n\n<img src=x onerror=\"window.__xss=1\"><script>window.__xss=1</script>", results: [{ text: "Saved r.md", ok: true }], files: [{ name: "r.md", path: "r.md" }] }] };
}
function answer(m, p, b) {
  if (p === "/crew/health") return { chosen: { path: "freeroute" } };
  if (p === "/crew/freeroute") return { armed: S.armed };
  if (p === "/crew/bots/status") return { routines_on: true };
  if (p === "/crew/web/state") return { search: { ready: false } };
  if (p === "/crew/questions") return S.questions;
  if (p === "/crew/bots/propose") return { kind: "", name: "Every weekday at", job: b.need, uses: ["files"], routines: [{ name: "x", at: "08:30", days: ["mon", "tue", "wed", "thu", "fri"], instruction: b.need, yours: true }] };
  if (p === "/crew/bots" && m === "POST") { const r = { id: "eee001", name: b.name }; S.bots.push({ ...r, routines: 0 }); return r; }
  if (p === "/crew/bots") return S.bots;
  if (/\/chat$/.test(p)) return { id: "aaa001", name: "Scout", items: S.items, asks: S.asks, busy: false };
  if (/\/routines$/.test(p) && m === "POST") return { id: "fff001", ...b };
  if (/\/routines$/.test(p)) return S.plans;
  if (/\/routines\/bbb001$/.test(p) && m === "PATCH") return Object.assign(S.plans[0], b);
  if (/\/confirms\//.test(p)) { S.asks = []; S.bots[0].needs_you = 0; return { ok: true }; }
  if (/\/answer$/.test(p)) { S.questions = []; return { problem: "" }; }
  if (/\/messages$/.test(p)) return { run_id: "abc123" };
  return null;
}
before(async () => {
  fresh();
  crew = http.createServer((q, r) => { let t = ""; q.on("data", (d) => (t += d)); q.on("end", () => {
    const b = t ? JSON.parse(t) : null; if (q.method !== "GET") got.push([q.method, q.url, b]);
    const out = answer(q.method, q.url, b); r.writeHead(out === null ? 404 : 200, { "Content-Type": "application/json" }); r.end(JSON.stringify(out ?? {})); }); });
  const cp = await freePort(), port = await freePort();
  await new Promise((r) => crew.listen(cp, "127.0.0.1", r));
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), "help-"));
  fs.writeFileSync(path.join(tmp, "env.local"), "");
  app = spawn("python3", [path.join(ROOT, "tests/devkit/run_app.py"), "--root", ROOT, "--port", String(port), "--data", path.join(tmp, "data"), "--env", path.join(tmp, "env.local")], { env: { ...process.env, AIRGPT_CREW_URL: `http://127.0.0.1:${cp}` }, stdio: "ignore" });
  BASE = `http://127.0.0.1:${port}`;
  await until(async () => (await fetch(BASE + "/")).ok);
  await fetch(BASE + "/api/legal/accept", { method: "POST", headers: { "Content-Type": "application/json" }, body: '{"age_ok":true}' });
  browser = await chromium.launch();
});
after(async () => {
  try { await browser?.close(); } catch {}
  try { app?.kill("SIGKILL"); } catch {}
  try { crew?.close(); crew?.closeAllConnections(); } catch {}
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
});
beforeEach(fresh);

const WIDE = { width: 1280, height: 860 }, PHONE = { width: 390, height: 844 };
async function helpers(viewport = WIDE) {
  const page = await browser.newContext({ viewport, hasTouch: viewport === PHONE, timezoneId: "Asia/Kuala_Lumpur" }).then((c) => c.newPage());
  page.setDefaultTimeout(15000); page.errors = []; page.on("pageerror", (e) => page.errors.push(e.message)); page.on("dialog", (d) => d.accept());
  await page.goto(BASE + "/"); await page.waitForTimeout(1200);
  await page.evaluate(() => AirHelpers.open()); await page.waitForSelector("#hpNeed");
  return page;
}
const last = () => got[got.length - 1];

test("one sentence becomes a helper with a schedule, and nothing is made before the button", async () => {
  const page = await helpers();
  await page.fill("#hpNeed", "Every weekday at 8:30 tell me the AI news"); await page.keyboard.press("Enter");
  await page.waitForSelector("#hpPlan .hp-name");
  assert.equal(await page.inputValue("#hpPlan .hp-name"), "Tell me the AI news");
  assert.ok(!got.some((g) => g[1] === "/crew/bots"));
  assert.ok(await page.isVisible("text=Web search is not set up"), "a news helper without search says so first");
  await page.fill("#hpPlan .hp-time", "07:15"); await page.uncheck("#hpPlan .hp-day input[value=fri]", { force: true });
  await page.click("text=Make it and switch it on");
  await until(() => got.some((g) => g[1] === "/crew/bots"));
  const made = got.find((g) => g[1] === "/crew/bots")[2];
  assert.deepEqual(made.routines[0], { name: "Tell me the AI news", instruction: "Tell me the AI news", at: "07:15", days: ["mon", "tue", "wed", "thu"], tz: "Asia/Kuala_Lumpur", enabled: true });
  assert.ok(made.uses.includes("web"));
  assert.deepEqual(page.errors, []);
});

test("what waits for the person comes first, and is answered from here", async () => {
  const page = await helpers();
  assert.equal(await page.textContent("#navHelpers .hp-badge"), "2");
  assert.deepEqual((await page.$$eval(".hp h3", (n) => n.map((x) => x.textContent))), ["Waiting for you", "On a schedule", "Your helpers"]);
  await page.click(".hp-wait >> text=Do not allow");
  await until(() => last()?.[1] === "/crew/confirms/ccc001"); assert.deepEqual(last()[2], { approved: false });
  await page.click(".hp-opt >> nth=1");
  await until(() => last()?.[1] === "/crew/questions/ddd001/answer"); assert.deepEqual(last()[2].picks, ["2"]);
  await page.waitForFunction(() => !document.querySelector(".hp-wait"));
  await page.click(".hp-row [role=switch]");
  await page.waitForSelector(".hp-row.off"); assert.deepEqual(last(), ["PATCH", "/crew/bots/aaa001/routines/bbb001", { enabled: false }]);
});

test("a refresh does not wipe what the person is typing", async () => {
  const page = await helpers();
  await page.fill("#hpNeed", "half a sentence"); S.bots[0].last_message = "changed";
  await page.click(".hp-need > .hp-acts .btn"); await page.waitForSelector("#hpPlan .hp-name"); await page.fill("#hpPlan .hp-name", "My own name");
  await page.waitForSelector("text=changed", { timeout: 20000 });
  assert.equal(await page.inputValue("#hpPlan .hp-name"), "My own name", "a plan on screen stays too");
  assert.equal(await page.inputValue("#hpNeed"), "half a sentence");
});

test("text from a helper cannot run", async () => {
  const page = await helpers();
  await page.click(".hp-row .hp-main >> nth=1"); await page.waitForSelector(".hp-said strong");
  await page.waitForTimeout(400);
  assert.equal(await page.evaluate(() => window.__xss), undefined);
  assert.equal(await page.evaluate(() => document.querySelectorAll(".hp script,.hp [onerror]").length), 0);
});

test("a chat message goes to a helper, and one that names a time opens on the schedule", async () => {
  const page = await helpers();
  await page.evaluate(() => AirHelpers.hand("Every weekday at 8:30 list my tasks"));
  await page.waitForFunction(() => document.querySelector(".hp-dialog .hp-time")?.value === "08:30");
  assert.ok(await page.isChecked(".hp-dialog input[value=plan]"));
  await page.click("text=Give it to the helper");
  await until(() => last()?.[1]?.endsWith("/routines")); assert.equal(last()[2].instruction, "List my tasks"); assert.equal(last()[2].at, "08:30");
  await page.waitForSelector(".hp-dialog", { state: "detached" });
  await page.evaluate(() => AirHelpers.hand("Write it up")); await page.waitForSelector(".hp-dialog[open]");
  assert.ok(await page.isChecked(".hp-dialog input[value=now]"));
  await page.click("text=Give it to the helper"); await until(() => last()?.[1]?.endsWith("/messages")); assert.deepEqual(last()[2], { text: "Write it up" });
  const labels = await page.evaluate(() => ["每天早上8点总结", "setiap pagi", "every Friday send it", "daily report please", "Thanks", "everyone is here"].map(AirHelpers.repeats));
  assert.deepEqual(labels, [true, true, true, true, false, false]);
});

test("no model: it says what to do, and the helpers stay readable", async () => {
  S.armed = false;
  const page = await helpers();
  assert.match(await page.textContent(".hp-note"), /OpenVault/);
  assert.ok(await page.isVisible("text=Scout"));
});

for (const [name, size] of [["desktop", WIDE], ["phone", PHONE]]) test(`${name}: nothing runs off the screen and the dialog is centred`, async () => {
  const page = await helpers(size);
  const wide = () => page.evaluate(() => document.documentElement.scrollWidth - innerWidth);
  assert.ok((await wide()) <= 0);
  await page.fill("#hpNeed", "Every weekday at 8:30 tell me the AI news"); await page.click(".hp-need > .hp-acts .btn"); await page.waitForSelector("#hpPlan .hp-name"); assert.ok((await wide()) <= 0);
  await page.evaluate(() => AirHelpers.hand("x", "", true)); await page.waitForSelector(".hp-dialog[open]");
  const b = await page.locator(".hp-dialog").boundingBox();
  assert.ok(b.x >= 0 && b.x + b.width <= size.width && Math.abs(b.x * 2 + b.width - size.width) < 4 && b.y > 0, JSON.stringify(b));
  if (size === PHONE) {
    const small = await page.$$eval(".hp-dialog .btn,.hp-dialog .hp-day span", (n) => n.map((x) => x.getBoundingClientRect().height).filter((h) => h < 43));
    assert.deepEqual(small, []);
  }
});
