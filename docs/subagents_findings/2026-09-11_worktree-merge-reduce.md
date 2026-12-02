keywords: [worktree, merge, branch-reduce, archive-tag, connect-column, ltx2, stash-eol]
main_idea: AirGPT extra checkouts were leftover branches not extra trees. Land unique CSS on current master, archive-tag superseded tips, then delete. Do not merge dirty unique work in Cortex/DMS/OpenVault.

# Worktree merge reduce

AirGPT had two isolation worktrees plus 12 branches. Nine branches were already
in `origin/master`. Three more were alternative commits whose identifiers already
exist on master (D09 shell gate, HOST-DEMO-02 handshake, skill fixtures). Unique
work that was not on master was the Connect-column CSS plus LTX2 gitignore/CI.

## Method

1. `git worktree list` then `git branch -r --merged origin/master`.
2. Three-dot `git log origin/master..branch` plus identifier grep on master.
   `--merged` is not enough when the same feature landed reworded.
3. Archive-tag the leftover tip (`archive/<name>`) and push the tag before
   `git branch -D` / `git push origin --delete`.
4. Stash that is 1:1 insert/delete is CRLF. Confirm with
   `git stash show -p --ignore-space-at-eol` empty, then drop.
5. Isolation worktrees on D: (exFAT) need `safe.directory`. Prefer judging in
   the existing checkout; do not spawn a sixth tree for a diff.

## Verify

```bash
git worktree list
git branch -vv
git ls-remote --heads origin
git stash list
```

AirGPT after this pass: one worktree (`D:/AirGPT` on `master`), origin heads
= `master` only. Connect grid is two tracks (`rightGap=0`). CI suite on PR #76
passed.

## Estate (2026-09-11 lanes)

- Cortex: removed `rsf-04` + `engine-8010`. Primary `chore/consolidate-cortex`
  dirty + 10 unique commits. Seven other WTs HOLD unique. Do not squash-delete
  unmerged `origin/cursor/*` on identifier grep alone
  (`2026-09-06_worktree-sweep-squash-merge-trap.md`).
- DMS: removed temp `mainwt` + `serve-main`. Primary `feat/sqlsrc-08` stays.
  Merged-but-dirty: `DMS-vq-verify`, `DMS-wt/sqlsrc-06` (no `--force`).
- OpenVault: merge-wave FF to `origin/main` at `4f491457b`. Primary is `main`.
  `OpenVault-wt-3010` tip is merged but dirty (9+3 web files) -- HOLD.
- Netie / Netie-KB / OpenForge / Cortex-crew / NetieControl-wt: HOLD primaries.
  Do not delete local `main` just because it has no unique commits.
