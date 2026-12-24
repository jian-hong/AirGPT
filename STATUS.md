# STATUS

**Hard cap: 60 lines.** Older narrative moves to CHANGELOG.md.

## Now

0. **Do not kill leftover listeners.** Live: AirGPT `:8765`, Cortex
   constructor `:8010`, engine `:8011` (`PACK=dms`), OpenVault `:5000`.
1. **S1 passcode is set.** Local host 200. Phone without a join token is
   401. Probe stays 200. Default bind is 127.0.0.1 and the public tunnel
   is off unless you opt in (`python -m bundle.launch`). Signed EXE is
   still not download-safe.
2. **Scheduler.** GitHub list + review (`rt-483c184a`), AirGPT ship-gate
   (`rt-18d64fc7` FAIL-closed unseen), OpenForge 3d (`rt-dcb70626` PASS)
   run as `scheduled_work`. Digest `rt-547f4184` waits on a Google App
   Password. FreeRoute brief is `openvault_vault_sealed`. **NO** AirGPT
   PRD-002.
3. **Research (D11).** Live artifact GET 200 for three packaged runs
   (md/docx/pdf/tex; stages named). Not arXiv. `GET /api/update` =
   `no_update_server`.
4. **Connect.** Settings Network only. Chat grid is side+main. LTX2 mock
   outputs are gitignored so CI can run `test_apps_hub_ltx2.py`.
5. **UI (#106-#108).** Stopped Apps cards show the reason. One icon
   per action. Styles live in `ui/*.css`. `index.html` has no style tag.
6. **RAG benches (#93).** Paraphrase success@5 64/64. File types 480/480.
   Real-doc 120/200 at 1 and 5, nDCG@10 0.6. primary50 hybrid 320/320,
   sira 44/320. Oracle stamp is `bd68822` (`3d48b3d` was never pushed).
7. **CU-01 (#94).** `AIRGPT_DESKTOP_SCALE` default off. Screenshot
   (640, 360) of 2560x1440 at 1280x720 maps to (1280, 720). Bench:
   flag off 0/50, flag on 50/50, at 100% and at 150%.
8. **BROWSER-01 (#99).** Host-only Playwright, flag default off. A new
   origin needs `confirmed=true`. One thread closes the browser.
9. **RAG sources (#97).** Flags `AIRGPT_RAG_SOURCES_GITHUB` and
   `AIRGPT_RAG_CRAWL`, both default off.
10. **Also here.** S1-02, SHELL-04/05, D12, D13, phone push, rerank,
    cite-ground (all off). `/data/` Range 206/416. Open in Space host-only.
11. **Refresh 2026-12-25** (`claude/airgpt-refresh`, draft PR): model ids in
    `model_table.py`, `#send=` link, Netie card :8020, LTX-2 now :8041.
    Real keys, phone, Windows not tried. `docs/research/2026-12-peers.md`.

## Next

0. Founder: accept or reject D10/D09/D12/D13. Decide F92b, F93/F106,
   F105 (Google id), F95-F98.
1. Do not kill `:8765`. Create a Google App Password (16 chars) and
   put it in Crew Gmail keys, then re-run `rt-547f4184`.
2. Unseal OpenVault for FreeRoute briefs.
3. NEEDS-YOU: confirm `pypdf`; decide P22-P36. Fork NVIDIA/auto-ontology
   by hand (session scope blocked it).

## WIP

Combined here: UI-01/02/03, READY-03, push #105, guest/legal/model,
RAG #95/#96. D09 #56, D10 #71 may show OPEN. Parked: D04 #22, P11 #9/#10,
D01 #6, HOST-DEMO-02 #42. Closed: D03, D05-D08, D11.
## Later

- P1 50GB / P2 Meta SIRA / P4 vault-first / P7 NVIDIA
- F86 phone DISTILL after D10. F88 CF Containers = OV. F89 AGI dump refused.
- DR-0007 accepted: marketplace is catalog+recipe, not a serving plane. Demo: `tests/RAG/DEMO_RAG.md`.
