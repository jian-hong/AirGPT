# keywords
PRD, Mode B, F91, F92, F93, F94, F95, F96, F97, F98, F99, F100, F101, F102, F103, ship, EXE, installer, legal, clickwrap, terms, privacy, age gate, sign-in, pricing, email opt-in, DeepSeek, harness, prompts, API check, scale, UI, phone layout, p2p, host-only, export, env.local, input_notes, keylogger, /data, SECURITY_HARDENING, DR-0003, D09, D10, NEXT_UPDATE, F61, F64, F85, F86

# main_idea
The 2026-10-05 "ship whole airgpt" dump is thirteen asks, not one epic (F91-F103). Six read-only audits ran in parallel. Baseline is green (705 pytest pass, 0 fail, 8 deliberate skips; node 15/15; CI green at 704) but the product is not shippable and three things are worse than the dump assumed: (1) the host-only gate is a deny-list with holes, so any joined guest can pull `env.local` API keys, auth tokens and the passcode hash, and can start a system-wide keystroke recorder; (2) the running app has no legal surface at all and `legal/privacy.md` makes claims the code contradicts; (3) the last merged commit (8dba1a80, PR #76) left the phone layout blank at <=760px. Age verification, sign-in, pricing and email opt-in are absent and each needs a founder policy call; Stripe/hosted Personal stays refused. Nothing was built. No GitHub tickets were filed. No epic was opened.

# analog
Same shape as the 2026-09-05 EXE/safety intake (F59-F66) and F89 mega-dump refusal: split the dump into ledger rows, route each, refuse the part that collides with NEXT_UPDATE, name what may be built. The difference this time is that WIP is 0 of 2 (D10 #71 and D11 #72 are closed), so a reopen of a closed epic is possible, but it still needs a founder YES.

# nearness (artifacts named)
Read: CLAUDE.md, STATUS.md, docs/ACTIVE.md, PARKING_LOT.md, NEXT_UPDATE.md, PRD-001 sections 1-7 (ledger tail F60-F90), `D:\Netie` is absent on this machine; the Netie repo is at `E:\Netie`. `Software Blueprint/AirGPT/` exists only there, not on GitHub. The `prd-agent` is a prompt in `Internal/Agents/AGENT_SYSTEM.md`, not an installed agent type; this intake follows that prompt. Six `general-purpose` Sonnet subagents audited: auth/legal, privacy truth, engine/harness, UI (static + browser), tests/ship, security/scale.

Read by me, not just reported: `clipdrop.py` 970-1000 (host-only list has 17 prefixes, none of export/input-notes/netie/license), 1353-1365 (`_export_package` zips `data/` and `env.local`), 2633-2637 (`_auth_ok` returns True for `/api/netie/*`), 3794-3830 (`/api/export`, `/api/license`, `/api/netie/account` handlers), 3942-3978 (`/data/*` has the IP download-approval gate and no sensitive-file blocklist); `index.html` 60-68, 198-202, 1048-1052 (grid clash); `p2p-drop.html` 125-132 (`innerHTML` with peer data); `data/` listing (auth_tokens.json, join_codes.json, license.json, workspace.json, clipdrop.db exist); `Netie` ledger header and tail. Everything else below is a subagent's read-only report, not independently re-run.

# state facts that changed
- `STATUS.md` line 7 says `:8765`, `:8011`, `:5000` are live. On 2026-10-05 none was listening (two agents checked independently). The UI audit ran on a byte-copy served from the scratchpad.
- Docs say `clipdrop.db` is WAL. It is a rollback journal (`db.py`); `agents.db` and rag are WAL.

# ledger appended
PRD-001 feedback ledger F91-F103, append-only, in `E:\Netie\Software Blueprint\AirGPT\PRD-001-local-assistant-vault-first.md`. Not committed (the Netie checkout is on `docs/foundation-tas-prd-secrets-runbook` with other uncommitted work).

# collisions
- NEXT_UPDATE.md and PRD Bound-1 OOS: Stripe / pay-to-continue / hosted Personal / EXE signing / F19 email connectors.
- F64: "our server on the internet" = hosted account backend; not unparked by "sign in".
- F85: no AirGPT PRD-002; Cortex `scheduled_work` owns mail.
- DR-0003 is `proposed`; building the positive allowlist is blocked on it. The deny-list additions in F92a do not need it.
- DR-0002 section 3: AirGPT does not grow `agent_runtime` / queue / `subagent_dispatch`. "DeepSeek drives the agent loop" is Cortex's.
- PRD section 4 (no path bypasses OpenVault/Cortex) is currently false for the direct cascade; F1 exempts only the RAG demo path.
- Legal text is counsel's: agents may correct false claims, not author policy. `terms.md` says "Counsel must review".

# what may be built now
Nothing, until the founder answers. Candidates, smallest first, each with the epic it would live under:
1. F92a deny-list batch (S): add `/api/export`, `/api/input-notes`, `/api/netie`, `/api/license` (POST) to `_HOST_ONLY_PREFIXES`; block `auth_tokens.json`, `join_codes.json`, `workspace.json`, `license.json`, `*.db`, `audit.jsonl` and `env.local` from `/data/` and from the export; give PATCH the S1 and host gates; add tests that pin each. Reopen EPIC-D10 #71 (boundary class). No DR-0003.
2. F102a (S): `.app>.main{grid-column:1}` inside the <=760 rule, plus escape `name`/`dataUrl` in `p2p-drop.html:129`. Reopen EPIC-D09 #56.
3. F99a (S): replace hard-coded retired DeepSeek ids, give `_reasoning_llm` a timeout and a fallback that keeps the draft, classify provider errors. Needs the F99 decision first.

# founder decisions (binding)
1. Reopen D10 #71 for F92a now? (recommended: yes; it is a hole in the gate S1 was meant to close.)
2. Reopen D09 #56 for F102a (phone layout + p2p XSS)? (recommended: yes.)
3. F92b: Host/Origin check, tokenless loopback, join-code strength, `ALLOWED` extensions, DR-0003 allowlist flip. Which, and when?
4. F93: per claim, change behaviour or reword: tunnel default off and Cloudflare-only; `AI_AUTO` screenshots and chat tools per-provider consent; self-host CDN assets; keep or remove the keystroke recorder.
5. F94/F96: acceptance in installer only or in-app; minimum age and whether self-attestation is enough; contact address; jurisdiction. Counsel reviews.
6. F95: "sign in" means local passcode only? (then delete the fake `login_online`) or a hosted account (F64 collision, not now).
7. F97: names and prices of paid tiers (Business / Pro / Netie Engine / Premium); license offline fail-open acceptable?
8. F98: is any email ever sent to users? Today none is.
9. F99: is the Cortex-direct cascade a sanctioned offline mode? Does DeepSeek live only behind OpenVault/Cortex? Narrow the chat tool allowlist (`memory_add`, `web_search`, read tools)?
10. F101: home epic for single-process hardening (body cap, socket timeout, write-on-GET, long-poll wait)?
11. F91: F61 distribution clause still NEEDS-YOU; EXE, signing and update channel are not started.

# outcome (2026-10-06)
Founder answered four questions YES (ledger F104, PRD-001 Wave Bound-2). Built in dependency order, one writer and a different verifier per lane, five local commits on `fix/guest-boundary-and-phone-shell` (05170eef SHELL-04, 672d72f5 SHELL-05, 3c5050e0 S1-02, 081b9da6 D13, ebcb30b6 D12). Full suite on the combined tree: 989 passed, 8 skipped, 1 failed (`test_openvault_mesh` live handshake, a running OpenVault on :5000). Node motion 15/15. Nothing pushed, no PR, no epic closed (founder accepts epics).

Verification found real problems in the writers' first pass, which is why the loop exists: D13's `Retry-After: inf` aborted the whole cascade and a cooldown lost its cause, and the 45 s "timeout" was only an idle timeout (now a 90 s wall-clock deadline); D12's privacy notice still had three false or overstated statements and several omissions, and the renderer stalled 50 s on `'['*40000`. All fixed and re-verified.

New facts surfaced during the build, not authorized and routed as ledger F105/F106: the direct Google id `gemini-2.0-flash` is reported shut down; a joined guest can trigger `pip`/`npm` installs (`/api/marketplace/install`, `/api/optimizers/install`) and Idea-to-Paper runs because those routes are not host-only; AirGPT applies firewall rules and switches every connected network to Private on every start; the tunnel starts on every launch once a passcode exists, has no off switch and is not stopped when AirGPT closes; OpenVault's `providers.py` still lists the retired `deepseek-v4-flash` alias.
