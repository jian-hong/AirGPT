/**
 * The switcher at the top left, the look it follows, and work that goes from a chat to Netie Crew (ui/suite.js, ui/theme.js,
 * ui/helpers.js). The real app in a real browser, and a small stand-in for Netie Crew.
 *   node --test tests/suite_bar.test.mjs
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
const WIDE = { viewport: { width: 1440, height: 900 } }, PHONE = { viewport: { width: 390, height: 844 }, isMobile: true, hasTouch: true };
const SAY = "Order 40 tins & \u6e05\u5355 + 100% #1";

let crew, app, browser, BASE, CREW, tmp, file, S, ctx, sid;
const got = [];
const APPS = () => [
  { id: "crew", name: "Crew", url: CREW + "/app", viewers: true }, { id: "airgpt", name: "AirGPT", url: BASE + "/" },
  { id: "deck", name: "Deck Studio", url: "http://127.0.0.1:9/" }, { id: "vault", name: "OpenVault", url: "javascript:window.pwned=1" }];
const list = (apps) => fs.writeFileSync(file, apps === null ? "" : JSON.stringify({ apps }));
function answer(p) {
  if (p === "/crew/health") return { chosen: { path: "direct" } };
  if (p === "/crew/suite") return { apps: [{ id: "crew", needs: S.needs }] };
  if (p === "/crew/questions") return S.signin ? 401 : [];
  if (p === "/crew/bots/status") return { routines_on: true };
  if (p === "/crew/web/state") return { search: { ready: true } };
  if (p === "/crew/bots/propose") return { kind: "", name: "x", routines: [] };
  if (p === "/crew/bots") return [{ id: "aaa001", name: "My assistant", job: "Helps" }];
  if (p === "/crew/jobs") return S.jobs;
  return null;
}
const job = (id, state, more = {}) => ({ id, title: "Job " + id, state, now: "", why: "", progress: { done: 1, all: 4 }, open: "jobs/" + id, ...more });

before(async () => {
  S = {};
  crew = http.createServer((q, r) => {
    if (q.method !== "GET") got.push([q.method, q.url]);
    if (q.url.startsWith("/app")) { r.writeHead(200, { "Content-Type": "text/html" }); return r.end("<!doctype html><title>Crew</title><p>Crew</p>"); }
    const out = answer(q.url), code = out === null ? 404 : typeof out === "number" ? out : 200;
    r.writeHead(code, { "Content-Type": "application/json" }); r.end(JSON.stringify(code === 200 ? out : { detail: "no" }));
  });
  const cp = await freePort(), port = await freePort();
  await new Promise((r) => crew.listen(cp, "127.0.0.1", r));
  tmp = fs.mkdtempSync(path.join(os.tmpdir(), "suite-")); file = path.join(tmp, "suite.json");
  CREW = `http://127.0.0.1:${cp}`; BASE = `http://127.0.0.1:${port}`;
  fs.writeFileSync(path.join(tmp, "env.local"), `AIRGPT_SUITE_FILE=${file}\n`);
  app = spawn("python3", [path.join(ROOT, "tests/devkit/run_app.py"), "--root", ROOT, "--port", String(port), "--data", path.join(tmp, "data"), "--env", path.join(tmp, "env.local")], { env: { ...process.env, AIRGPT_CREW_URL: CREW, AIRGPT_SUITE_FILE: "" }, stdio: "ignore" });
  await until(async () => (await fetch(BASE + "/")).ok);
  const post = (p, body) => fetch(BASE + p, { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) }).then((r) => r.json());
  await post("/api/legal/accept", { age_ok: true });
  sid = (await post("/api/sessions", { title: "Tiles" })).session.id;
  for (const text of [SAY, "Every weekday at 8:30 list what is open"]) await post("/api/messages", { text, session_id: sid });
  browser = await chromium.launch();
});
after(async () => {
  try { await browser?.close(); } catch {}
  try { app?.kill("SIGKILL"); } catch {}
  try { crew?.close(); crew?.closeAllConnections(); } catch {}
  try { fs.rmSync(tmp, { recursive: true, force: true }); } catch {}
});
beforeEach(() => { got.length = 0; S = { needs: 3, signin: false, jobs: { jobs: [], counts: {} } }; list(APPS()); });

async function open(size = WIDE, { chat = false, before = null, wait = "#netieSwitch[data-on]", ...more } = {}) {
  await ctx?.close(); ctx = await browser.newContext({ ...size, ...more });
  const page = await ctx.newPage(); page.errors = []; page.on("pageerror", (e) => page.errors.push(String(e)));
  if (chat) await page.addInitScript((id) => { try { localStorage.setItem("clipdrop_session", String(id)); } catch {} }, sid);
  if (before) await before(page);
  await page.goto(BASE + "/"); if (wait) await page.waitForSelector(wait);
  if (chat) await page.waitForSelector(".msg-hand");
  return page;
}
/* The page draws its first screen again when its chats have come, so a page that is opened before that would go. */
async function helpers(page, wait) { await page.waitForSelector("#historyDays :is(.hist-day,.session-item)"); await page.waitForTimeout(500); await page.evaluate(() => AirHelpers.open()); await page.waitForSelector(wait); }
const TILE = "#netieSwitch >> button.open";
const rows = (page) => page.evaluate(() => [...document.querySelector("#netieSwitch").shadowRoot.querySelectorAll(".row")].map((r) => [r.dataset.id, r.innerText.replace(/\s+/g, " ").trim(), r.getAttribute("href")]));
const wider = (page) => page.evaluate(() => document.documentElement.scrollWidth - innerWidth);

for (const [name, size] of [["laptop", WIDE], ["phone", PHONE]]) test(`${name}: the other apps are one press away at the top left`, async () => {
  const page = await open(size), go = size === PHONE ? "tap" : "click";
  const [tile, title, menu] = await Promise.all([TILE, "#appTitle", "#menuBtn"].map((s) => page.locator(s).boundingBox()));
  assert.ok(menu.x < tile.x && tile.x < 80 && tile.x + tile.width <= title.x && title.x < 130, JSON.stringify([menu, tile, title]));
  assert.equal(await page.isVisible(".brand-mark"), false, "one mark, not two");
  assert.ok(await page.isVisible("#appTitle"), "and the name of this app beside it, on a phone too");
  await page.locator(TILE)[go](); await page.waitForSelector("#netieSwitch >> .is-open .row"); await page.waitForTimeout(350);
  assert.deepEqual(await rows(page), [["crew", "Crew 3 3 need you", CREW + "/app"], ["airgpt", "AirGPT", null], ["deck", "Deck Studio Not answering", "http://127.0.0.1:9/"]]);
  const box = await page.locator("#netieSwitch >> .menu").boundingBox();
  if (size === PHONE) assert.ok(box.x === 0 && box.width === 390 && Math.abs(box.y + box.height - 844) < 2, "a sheet from below: " + JSON.stringify(box));
  else assert.ok(box.y >= tile.y + tile.height && box.x < tile.x + 10 && box.width < 300, JSON.stringify(box));
  await page.keyboard.press("Escape"); await page.waitForSelector("#netieSwitch >> .layer", { state: "hidden" });
  assert.ok((await wider(page)) <= 0);
  await page.locator(TILE)[go](); await page.locator("#netieSwitch >> [data-id=crew]").click();
  await page.waitForURL(CREW + "/app"); assert.deepEqual(got, []);
});

test("without a list AirGPT stands as it always did", async () => {
  for (const apps of [null, [], APPS().slice(1, 2)]) {
    list(apps);
    const page = await open(WIDE, { wait: "#sideNav" }); await page.waitForTimeout(700);
    assert.equal(await page.locator("#netieSwitch[data-on]").count(), 0);
    assert.ok(await page.isVisible(".brand-mark"));
    const [menu, mark] = await Promise.all(["#menuBtn", ".brand-mark"].map((s) => page.locator(s).boundingBox()));
    assert.equal(mark.x - (menu.x + menu.width), 12, "no gap is left for it");
    assert.deepEqual(page.errors, []);
  }
});

test("nothing moves when the list comes, from the second visit on", async () => {
  const page = await open(); const left = () => page.evaluate(() => document.querySelector("#appTitle").getBoundingClientRect().left), rest = await left();
  await page.route("**/suite.json", async (r) => { await new Promise((ok) => setTimeout(ok, 1500)); await r.continue(); });
  await page.reload({ waitUntil: "domcontentloaded" });
  assert.equal(await left(), rest);
});

test("a chat that was shared by link is not told about the apps", async () => {
  let asked = 0;
  const page = await open(WIDE, { wait: "#sideNav", before: async (p) => {
    p.on("request", (r) => { if (r.url().endsWith("/suite.json")) asked++; });
    await p.addInitScript(() => { let ui; Object.defineProperty(window, "AirUI", { get: () => ui, set: (v) => { ui = v; v.shareAcl = () => "view"; } }); });
  } });
  await page.waitForTimeout(800);
  assert.equal(asked, 0); assert.equal(await page.locator("#netieSwitch[data-on]").count(), 0);
});

/* ---- the look ---- */

test("a new browser looks like the computer, and follows it", async () => {
  let page = await open(WIDE, { colorScheme: "light" });
  const look = () => page.evaluate(() => [document.body.className.match(/theme-\w+/)?.[0] || "", getComputedStyle(document.body).getPropertyValue("--bg").trim(), document.querySelector("#netieSwitch").getAttribute("look"), document.querySelector("#setTheme").value]);
  assert.deepEqual(await look(), ["theme-light", "#fff", "light", "auto"]);
  await page.emulateMedia({ colorScheme: "dark" }); await page.waitForFunction(() => document.body.classList.contains("theme-dark"));
  assert.deepEqual(await look(), ["theme-dark", "#171a19", "dark", "auto"]);
  await page.evaluate(() => applyTheme("light")); assert.deepEqual(await look(), ["theme-light", "#fff", "light", "light"]);
  await page.emulateMedia({ colorScheme: "light" }); await page.emulateMedia({ colorScheme: "dark" }); await page.waitForTimeout(200);
  assert.equal((await look())[0], "theme-light", "what a person chose stays");
  await page.route("**/ui/suite.js", (r) => r.abort()); await page.reload({ waitUntil: "commit" }); await page.waitForFunction(() => document.querySelector("#shell"));
  assert.equal(await page.evaluate(() => document.body.classList.contains("theme-light")), true, "the right ground from the first picture on");
  page = await open(WIDE, { colorScheme: "light", before: (p) => p.addInitScript(() => localStorage.setItem("airgpt_theme", "glass")) });
  assert.deepEqual(await look(), ["", "#171a19", "dark", "glass"], "whoever has the dark glass keeps it");
  page = await open(WIDE, { colorScheme: "light", before: (p) => p.addInitScript(() => localStorage.setItem("airgpt_theme", "constructor")) });
  assert.equal((await look())[0], "theme-light");
});

test("the type is the one of all Netie apps, from this PC", async () => {
  const page = await open(); await page.evaluate(() => document.fonts.ready);
  assert.ok(await page.evaluate(() => [...document.fonts].some((f) => f.family.replace(/"/g, "") === "Inter Crew" && f.status === "loaded")));
  for (const s of ["#navHelpers", ".hero-title", "#input", ".project-dd-btn"]) assert.match(await page.evaluate((q) => getComputedStyle(document.querySelector(q)).fontFamily, s), /^"Inter Crew"/, s);
});

/* ---- work for Crew ---- */

const press = (page, n = 0) => page.locator(".msg-hand").nth(n).click();

test("Crew on this PC takes a message from here, with the words of the message", async () => {
  const page = await open(WIDE, { chat: true });
  assert.deepEqual(await page.$$eval(".msg-hand", (b) => b.map((x) => x.textContent)), ["Give to a helper", "Do this on a schedule"]);
  await press(page); await page.waitForSelector(".hp-dialog[open]");
  assert.equal(await page.inputValue(".hp-dialog textarea"), SAY);
  assert.equal(page.url(), BASE + "/"); assert.deepEqual(page.errors, []);
});

for (const [name, size] of [["laptop", WIDE], ["phone", PHONE]]) test(`${name}: a Crew with a sign-in gets the message in its own box, and nothing is sent`, async () => {
  S.signin = true;
  const page = await open(size, { chat: true }); await page.waitForFunction(() => !document.querySelector(".msg-hand.on"));
  assert.deepEqual(await page.$$eval(".msg-hand", (b) => b.map((x) => x.textContent)), ["Give to a helper", "Give to a helper"], "a schedule is not promised where it cannot be made");
  got.length = 0; await press(page); await page.waitForURL(CREW + "/app#/jobs*");
  const to = new URL(page.url()), q = new URLSearchParams(to.hash.split("?")[1]);
  assert.deepEqual([to.hash.split("?")[0], q.get("new"), q.get("from"), q.get("ref")], ["#/jobs", SAY, "airgpt", BASE + "/"]);
  assert.deepEqual(got, [], "Crew is only opened"); assert.equal(to.search, "", "and its server is told nothing");
});

test("somebody on a phone, who may not use the link of this PC, still gets to Crew", async () => {
  const guard = (p) => p.route("**/api/crew**", (r) => r.fulfill({ status: 403, json: { error: "host only" } }));
  let page = await open(PHONE, { chat: true, before: guard });
  await press(page); await page.waitForURL(CREW + "/app#/jobs*");
  page = await open(PHONE, { before: guard }); await helpers(page, ".hp a:has-text('Open Crew')");
  assert.equal(await page.getAttribute(".hp a:has-text('Open Crew')", "href"), CREW + "/app");
  list(APPS().slice(1)); page = await open(PHONE, { chat: true, before: guard });
  await press(page); await page.waitForSelector(".hp-dialog[open]"); await page.waitForSelector("text=Helpers can only be used on the PC that runs AirGPT.");
});

test("a text that is too long for the box stays here and says so", async () => {
  S.signin = true;
  const page = await open(); await page.evaluate(() => AirHelpers.hand("x".repeat(4001)));
  await page.waitForSelector("text=Shorten it to 4,000 characters"); assert.equal(page.url(), BASE + "/");
  await page.evaluate(() => AirHelpers.hand("\u{1F9F1}".repeat(4000))); await page.waitForURL(CREW + "/app#/jobs*");
  assert.equal(new URLSearchParams(new URL(page.url()).hash.split("?")[1]).get("new"), "\u{1F9F1}".repeat(4000));
});

test("the Helpers page has Crew's jobs, the ones that wait for the person first", async () => {
  S.jobs = { jobs: [job("a1", "working", { now: "Writer is reading late.csv" }), job("a2", "done"),
    job("a3", "needs_you", { title: '<img src=x onerror="window.pwned=1">' + "long ".repeat(60), why: "A question", progress: { done: 0, all: 3 } }),
    job("a4", "ready", { progress: { done: 1, all: 1 }, open: "javascript:window.pwned=1" })], counts: {} };
  for (const size of [WIDE, PHONE]) {
    const page = await open(size); await helpers(page, ".hp-job");
    assert.deepEqual(await page.$$eval(".hp-job", (n) => n.map((x) => [x.querySelector("small").textContent, x.getAttribute("href")])),
      [["Needs you \u00b7 3 steps \u00b7 A question", CREW + "/app#/jobs/a3"], ["Ready \u00b7 1 of 1 step", CREW + "/app#/jobs"], ["Working \u00b7 1 of 4 steps \u00b7 Writer is reading late.csv", CREW + "/app#/jobs/a1"]]);
    assert.equal(await page.textContent(".hp-head a"), "All 4 in Crew"); assert.equal(await page.textContent("#navHelpers .hp-badge"), "1");
    assert.equal(await page.evaluate(() => window.pwned), undefined); assert.ok((await wider(page)) <= 0);
    assert.ok((await page.locator(".hp-job").first().boundingBox()).height >= 44);
  }
  S.jobs = null; const page = await open(); await helpers(page, ".hp-row");
  assert.equal(await page.locator(".hp-head").count(), 0, "a Crew from before Jobs shows the page as it was");
});

test("a list that an owner sends over from Crew elsewhere is shown, and kept after a press", async () => {
  const own = path.join(tmp, "data", "suite.json"), env = path.join(tmp, "env.local"), was = fs.readFileSync(env, "utf8");
  fs.writeFileSync(env, ""); // the list of this PC is in the data folder, no setting names one
  try {
    const apps = [...APPS().slice(0, 3).map((a) => ({ ...a })), { id: "dms", name: '<img src=x onerror="window.pwned=1">', url: "https://nas.example:8090/x" }, { id: "bank", url: "https://evil.example/" }];
    const over = "#apps=" + encodeURIComponent(JSON.stringify({ apps }));
    for (const size of [PHONE, WIDE]) {
      const page = await open(size, { wait: "#sideNav", before: (p) => p.addInitScript((h) => { if (!sessionStorage.seen) { sessionStorage.seen = 1; location.hash = h; } }, over) });
      await page.waitForSelector(".hp-dialog[open]"); assert.equal(new URL(page.url()).hash, "", "a reload does not ask again");
      assert.deepEqual(await page.$$eval(".hp-dialog .hp-main", (n) => n.map((x) => [x.querySelector("b").textContent, x.querySelector("small").textContent])),
        [["Crew", CREW.slice(7) + "/app"], ["AirGPT", BASE.slice(7)], ["Deck Studio", "127.0.0.1:9"], ['<img src=x onerror="window.pwned=1">', "nas.example:8090/x"]]);
      assert.equal(await page.evaluate(() => window.pwned), undefined); assert.ok((await wider(page)) <= 0);
      await page.keyboard.press("Enter"); await page.waitForTimeout(200); assert.ok(await page.isVisible(".hp-dialog"), "Enter alone does not take it");
      await page.click(".hp-dialog >> text=Cancel"); await page.waitForSelector(".hp-dialog", { state: "detached" });
      assert.equal(fs.existsSync(own), false, "looking at it keeps nothing"); assert.equal(await page.locator("#netieSwitch[data-on]").count(), 0);
      if (size === PHONE) continue;
      await page.evaluate((h) => { location.hash = h; }, over); await page.click(".hp-dialog >> text=Use them");
      await page.waitForSelector("#netieSwitch[data-on]"); await page.waitForSelector(".hp-dialog", { state: "detached" });
      assert.deepEqual(JSON.parse(fs.readFileSync(own, "utf8")).apps.map((a) => a.id), ["crew", "airgpt", "deck", "dms"]);
      await page.evaluate((h) => { location.hash = h; }, over); await page.waitForSelector("text=AirGPT has this list already.");
      await page.evaluate(() => { location.hash = "#apps=%7Bnothing"; }); await page.waitForSelector("text=There is no list of Netie apps in this link.");
      assert.deepEqual(page.errors, []);
    }
  } finally { fs.writeFileSync(env, was); fs.rmSync(own, { force: true }); fs.rmSync(own + ".before", { force: true }); }
});
