# STATUS

**Hard cap: 60 lines.** Older narrative moves to CHANGELOG.md.

## Now

0. **Do not kill leftover listeners.** On 2026-10-05 nothing was listening
   on `:8765`, `:8011`, `:5000` or `:8010` (checked twice). Start AirGPT with
   `python clipdrop.py`; the Cortex engine and OpenVault are separate.
1. **S1 passcode is set.** Local host 200. Phone API without a join token
   is 401 `auth required`. Probe stays 200. Not download-safe.
2. **Scheduler.** GitHub list + review (`rt-483c184a`), AirGPT ship-gate
   (`rt-18d64fc7` FAIL-closed unseen), OpenForge 3d (`rt-dcb70626` PASS)
   run as `scheduled_work`. Digest `rt-547f4184` waits on a Google App
   Password. FreeRoute brief is `openvault_vault_sealed`. **NO** AirGPT
   PRD-002.
3. **Research (D11).** Live artifact GET 200 for three packaged runs
   (md/docx/pdf/tex; stages named). Background `deep_research`
   `wf_a563c9a4cb1d` shows 4 `think` rows on `:8765`. Not arXiv.
   `GET /api/update` = `no_update_server`.
4. **Connect.** Settings Network only. Chat grid is side+main. LTX2 mock
   outputs are gitignored so CI can run `test_apps_hub_ltx2.py`.

5. **Wave Bound-2 (2026-10-06).** Five commits on
   `fix/guest-boundary-and-phone-shell`, local only, each verified by a
   different run: S1-02 (guest can no longer read `env.local`/tokens or start
   the keylogger), SHELL-04/05 (phone layout, p2p injection), D12 legal
   surface (`/legal/*`, clickwrap, 18+ box, true `privacy.md`), D13 DeepSeek
   lane. Full suite 989 pass / 1 env fail (live OpenVault handshake). Not
   pushed, not merged. Intake rows F91-F106 in PRD-001; findings in
   `docs/subagents_findings/2026-10-05_ship-whole-airgpt-intake.md`.

## Next

0. Founder: accept or reject D10/D09/D12/D13, then push + PR the branch.
   Decide F92b, F93/F106 behaviours, F105 (Google id), F95-F98.
1. Do not kill `:8765`. Create a Google App Password (16 chars) and
   put it in Crew Gmail keys, then re-run `rt-547f4184`.
2. Unseal OpenVault for FreeRoute briefs.

## WIP

Reopened, COMPLETE pending merge + founder acceptance: D10 #71 (S1-02 #77),
D09 #56 (#78, #79). New, COMPLETE pending the same: D12 #80 (#86-#89),
D13 #81 (#82-#85). Closed: D03 #26/#69, D05 #55, D06 #37, D07 #36, D08 #38,
D11 #72/#73 (research). Parked leftover:
D04 #22, P11 #9/#10, D01 #6, HOST-DEMO-02 #42.

## Later

- P1 50GB / P2 Meta SIRA / P4 vault-first / P7 NVIDIA
- F86 phone DISTILL after D10. F88 CF Containers = OV. F89 AGI dump refused.
- DR-0007 accepted: marketplace is catalog+recipe, not a serving plane.

## Demo open

- `tests/RAG/DEMO_RAG.md`. Build tab: Copilot pack + Ops card.
