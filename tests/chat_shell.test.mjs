/**
 * Behaviour tests for small pieces of the main chat shell in index.html.
 *
 * The page is one big inline script, so each test pulls one top-level function out of
 * the file and runs it against stand-in globals. Run with:
 *   node --test tests/chat_shell.test.mjs
 */
import { test } from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import vm from "node:vm";

const html = fs.readFileSync(new URL("../index.html", import.meta.url), "utf8");
// AIRGPT-UI-03 (#108) moved every style rule out of index.html into ui/*.css. Style
// assertions read the stylesheet that holds the rule; markup and script stay on html.
const baseCss = fs.readFileSync(new URL("../ui/base.css", import.meta.url), "utf8");

test("index.html links ui/base.css, so the style checks below reach the page", () => {
  assert.match(html, /<link rel="stylesheet" href="\/ui\/base\.css"\/>/);
});

/** Source of one top-level function, found by name and cut at its closing brace. */
function grab(name) {
  const m = new RegExp("^(async )?function " + name + "\\(", "m").exec(html);
  assert.ok(m, "function " + name + " not found in index.html");
  let i = html.indexOf("{", m.index);
  let depth = 0;
  for (let j = i; j < html.length; j++) {
    if (html[j] === "{") depth++;
    else if (html[j] === "}" && --depth === 0) return html.slice(m.index, j + 1);
  }
  throw new Error("unbalanced braces in " + name);
}

function load(names, globals) {
  const ctx = vm.createContext(globals);
  vm.runInContext(names.map(grab).join("\n"), ctx);
  return ctx;
}

function fakeImg() {
  const img = { style: {}, dataset: {}, srcSets: 0, _src: "" };
  Object.defineProperty(img, "src", { get() { return this._src; }, set(v) { this._src = v; this.srcSets++; } });
  return img;
}

test("setQR leaves the picture alone while the link is unchanged", () => {
  const ctx = load(["setQR"], { qrSrc: (u) => "/api/qr.png?data=" + u, toast() {}, Date });
  const img = fakeImg();
  ctx.setQR(img, "http://a/b");
  ctx.setQR(img, "http://a/b");
  ctx.setQR(img, "http://a/b");
  assert.equal(img.srcSets, 1, "the sync poll must not reload the QR image every time");
  ctx.setQR(img, "http://a/c");
  assert.equal(img.srcSets, 2, "a new link must load a new picture");
});

test("setQR shows the picture again after the link was cleared", () => {
  const ctx = load(["setQR"], { qrSrc: (u) => "/api/qr.png?data=" + u, toast() {}, Date });
  const img = fakeImg();
  ctx.setQR(img, "http://a/b");
  ctx.setQR(img, "—");
  assert.equal(img.style.display, "none");
  ctx.setQR(img, "http://a/b");
  assert.equal(img.style.display, "block");
  assert.equal(img.srcSets, 2);
});

test("setQR tells the user in words when the QR cannot be made", () => {
  const made = [];
  const document = {
    createElement() { const n = { classList: { contains: () => true }, hidden: true, textContent: "" }; made.push(n); return n; },
  };
  const ctx = load(["setQR"], { qrSrc: (u) => "/x?" + u, toast() {}, Date, document });
  const img = fakeImg();
  img.after = (n) => { img.nextElementSibling = n; };
  ctx.setQR(img, "http://a/b");
  img.onerror();
  assert.equal(img.style.display, "none", "no broken-image icon");
  assert.equal(made.length, 1);
  assert.match(made[0].textContent, /could not be drawn/i);
  assert.equal(made[0].hidden, false);
});

function bodyWith(...classes) {
  const set = new Set(classes);
  return { classList: { add: (c) => set.add(c), remove: (c) => set.delete(c), contains: (c) => set.has(c) }, set };
}

test("a chat becoming current ends the home state and refreshes the header", () => {
  for (const already of [false, true]) {
    const body = bodyWith("claude-home");
    let synced = 0;
    const ctx = load(["adoptSessionId"], {
      document: { body },
      currentSession: already ? 7 : 0,
      aiPending: false,
      streamSessionGen: 0,
      sessionGen: 0,
      localStorage: { setItem() {} },
      syncChatTitleBar: () => { synced++; },
      parseInt,
    });
    ctx.adoptSessionId(7);
    assert.equal(body.set.has("claude-home"), false, "claude-home must not outlive the first chat (already=" + already + ")");
    assert.ok(synced >= 1, "the chat header must be re-evaluated");
  }
});

test("search project filter also applies to message hits", async () => {
  let painted = null;
  const ctx = load(["runSearch"], {
    _searchProjectFilter: "engineering",
    _searchSort: "relevance",
    _searchResultCache: new Map(),
    cachedSessions: [
      { id: 1, category: "general" },
      { id: 2, category: "engineering" },
    ],
    $: () => ({ value: "plan", innerHTML: "" }),
    api: async () => ({
      json: async () => ({
        sessions: [],
        messages: [
          { id: 10, session_id: 1, text: "plan A" },
          { id: 11, session_id: 2, text: "plan B" },
        ],
      }),
    }),
    renderSearchHits: (hits) => { painted = hits; },
  });
  await ctx.runSearch("plan", [], "k");
  assert.deepEqual(Array.from(painted.map((h) => h.id)), [11]);
});

test("the search chips come from the same project list as the rest of the app", () => {
  const made = [];
  const box = {
    appended: [],
    querySelectorAll: () => ({ forEach() {} }),
    appendChild(b) { this.appended.push(b); },
  };
  const ctx = load(["buildSearchChips"], {
    MODES: ["general", "engineering", "finance", "ml"],
    MODE_LABELS: { general: "General", engineering: "Engineering", finance: "Finance", ml: "Machine Learning" },
    _searchProjectFilter: "all",
    $: () => box,
    document: {
      createElement: () => {
        const b = { dataset: {}, classList: { toggle() {} }, addEventListener() {} };
        made.push(b);
        return b;
      },
    },
  });
  ctx.buildSearchChips();
  assert.deepEqual(Array.from(box.appended.map((b) => b.dataset.proj)), ["general", "engineering", "finance", "ml"]);
  assert.equal(box.appended[3].textContent, "Machine Learning");
});

test("the duplicate controls and dead rules are gone", () => {
  assert.equal((html.match(/^function showLogin\(/gm) || []).length, 1, "showLogin declared once");
  for (const gone of ["navAllAgents", 'data-wired="0"']) {
    assert.ok(!html.includes(gone), gone + " should be removed");
  }
  assert.ok(!/onclick="event\.stopPropagation\(\);addProject\(\)">\+ Project/.test(html), "second New project button");
  assert.ok(!/\.banner-x\{[^}]*color:#fff/.test(html), "banner close button must follow the theme colour");
});

test("the sidebar can be opened from the top bar and from the edge tab", () => {
  // One top-bar control (menu-btn) plus the edge tab. The old pair of hamburgers
  // (sideToggleTop + menu-btn) is gone: both called the same toggle.
  assert.ok(/id="menuBtn"[^>]*onclick="toggleSideCollapsed\(\)"/.test(html), "top-bar sidebar button");
  assert.ok(!html.includes('id="sideToggleTop"'), "duplicate top-bar hamburger removed");
  assert.ok(html.includes('id="sideCollapseBtn"'), "edge tab");
});

test("Connectors opens the panel it names", () => {
  assert.ok(!/Settings → Integrations/.test(html));
  assert.ok(/Tools & MCPs'\);\s*openSettings\('tools'\)/.test(html));
});

test("the chat header is re-checked whenever the side view changes", () => {
  assert.ok(grab("updateSideNav").includes("syncChatTitleBar"), "updateSideNav must hide the chat header on Cortex and Projects");
});

test("sidebar preview turns Markdown into plain words", () => {
  const ctx = load(["mdPlain"], {});
  assert.equal(
    ctx.mdPlain("## Launch plan\n\nHere is a **short** plan with `code`.\n\n1. Draft [the outline](https://x.y).\n| A | B |\n|---|---|\n> Keep it small."),
    "Launch plan Here is a short plan with code. Draft the outline. A B Keep it small.",
  );
  assert.equal(ctx.mdPlain("```js\nlet a=1\n```\nAfter the code"), "After the code");
  assert.equal(ctx.mdPlain(""), "");
  assert.equal(ctx.mdPlain("Rename file_name to my_var"), "Rename file_name to my_var", "underscores inside words stay");
  assert.equal(ctx.mdPlain("2*3*4 = 24"), "2*3*4 = 24");
  assert.equal(ctx.mdPlain("an *italic* and _under_ and ~~old~~ word"), "an italic and under and old word");
});

test("chat titles are plain words too", () => {
  const ctx = load(["mdPlain", "summarizeChatTitle"], {});
  assert.equal(ctx.summarizeChatTitle("Say **hi** to `Aina`"), "Say hi to Aina");
});

test("a dropped connection never offers Try again (the reply is still coming)", () => {
  // grab() stops at the "{}" default argument, so cut sendStream out by its neighbours.
  const start = html.indexOf("async function sendStream(");
  const body = html.slice(start, html.indexOf("window.openItem=", start));
  assert.ok(body.length > 2000, "sendStream found");
  const c = body.slice(body.lastIndexOf("}catch(e){"));
  assert.ok(c.includes("AbortError"), "this is the catch after the stream");
  assert.ok(!/noteSendFailure/.test(c), "the catch after the stream opened must not raise a failure card");
});

test("the failure card is styled", () => {
  for (const sel of [".send-fail{", ".send-fail-head{", ".send-fail-ico{", ".send-fail-acts{"]) assert.ok(baseCss.includes(sel), sel);
});

test("Escape closes Settings only when nothing is open on top of it", () => {
  assert.ok(/settingsModal'\)\?\.classList\.contains\('open'\)&&!document\.querySelector\('\.modal\.open:not\(#settingsModal\)'\)/.test(html));
});

test("a failed reply says what to do next in plain words", () => {
  const host = load(["sendFailureCopy"], { isLocalHost: () => true });
  const noKey = host.sendFailureCopy("No text LLM available (ollama(down) -> Groq(no key))");
  assert.equal(noKey.title, "No AI model is ready");
  assert.equal(noKey.key, true, "the host is offered the API key settings");
  assert.match(host.sendFailureCopy("HTTP 429 rate limit").title, /busy/);
  assert.match(host.sendFailureCopy("Empty reply from the model.").title, /nothing/);
  assert.match(host.sendFailureCopy("socket hang up").title, /did not answer/);
  const guest = load(["sendFailureCopy"], { isLocalHost: () => false });
  const g = guest.sendFailureCopy("No text LLM available");
  assert.ok(!g.key, "a remote device is not sent to settings it cannot change");
  assert.match(g.body, /owner/);
});

test("user messages render Markdown without a blank trailing line", () => {
  assert.ok(html.includes('inner=`<div class="user-md">${renderMd(m.text)}</div>`'));
  assert.match(baseCss, /\.user-md\{white-space:normal\}/);
});

test("a hidden toast is moved up by its own height, not a fixed 80px", () => {
  assert.match(baseCss, /\.toast\{[^}]*translateY\(calc\(-100% - 24px\)\)/);
});

test("code blocks name their language", () => {
  const src = fs.readFileSync(new URL("../ui/codeblocks.js", import.meta.url), "utf8");
  const ctx = vm.createContext({ document: { readyState: "complete", getElementById: () => null }, window: {}, requestAnimationFrame() {} });
  ctx.window = ctx;
  vm.runInContext(src, ctx);
  assert.equal(ctx.CodeBlocks.lang({ className: "language-python" }), "python");
  assert.equal(ctx.CodeBlocks.lang({ className: "hljs language-c++" }), "c++");
  assert.equal(ctx.CodeBlocks.lang({ className: "" }), "");
  assert.equal(ctx.CodeBlocks.lang({ className: 'language-x"><img' }), "x", "only the plain name is taken");
});

test("Enter never sends while an input method is composing", () => {
  const ctx = load(["imeBusy"], {});
  assert.equal(ctx.imeBusy({ isComposing: true, keyCode: 13 }), true);
  assert.equal(ctx.imeBusy({ isComposing: false, keyCode: 229 }), true, "Safari marks the confirming Enter with 229");
  assert.equal(ctx.imeBusy({ isComposing: false, keyCode: 13 }), false);
  // Every Enter handler on a text box goes through it. The exceptions are not text
  // boxes: the copy-link boxes and chat rows are buttons, and the notes recorder
  // records keys rather than acting on them.
  const sites = [...html.matchAll(/key===['"]Enter['"]/g)].map((m) => html.slice(Math.max(0, m.index - 120), m.index + 160));
  assert.ok(sites.length >= 8, "found the handlers");
  const notText = /url-box|openSession\(id\)|ch='\\n'/;
  const bad = sites.filter((s) => !notText.test(s) && !/imeBusy\((e|event)\)/.test(s));
  assert.deepEqual(bad, [], "an Enter handler that ignores input-method composition");
});
