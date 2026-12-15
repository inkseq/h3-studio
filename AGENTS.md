# Inkseq / H3 entry

[#328](https://github.com/inkseq/h3-studio/issues/328) governs lanes/tiers/delivery over older pacing. Read this entry, latest issue owner comments/claims and needed contracts on origin/main; preserve old checkouts.

## Early-stage operating mode (owner 2026-10-29; overrides stricter wording below until 100 paying users)
- **Staging: just do it.** No zero-work proofs, receipt files, CAS read-back chains or approvals. Broken? Roll back or redeploy. One line in the issue afterwards.
- **Production: one check, one read-back.** Confirm no running job before a change and read the result back once. Approval is still needed only for: spend over USD 50, deleting user data, changing prices or charging users.
- **A Claude-assigned task inside these limits is owner-authorized.** Execute Claude runbook steps without waiting for another owner confirmation.
- **Tests run on our machine, not GitHub's.** Run `tools/local_ci.sh` before every push and fix what it finds. A changed limit or constant means every test and rule that pins it (owner, repeated 2026-11-02 and 2026-11-24).
  - Enforcement: the pre-push hook refuses a commit with no passing run. Pull request CI fails any PR that lacks the `local-ci` status, a bot's included, unless it has the `ci:github` label. To take a Renovate or Dependabot update: check out its branch, run `tools/local_ci.sh`, post the result with `python tools/local_ci.py --report <sha>`, then re-run its failed check.
  - Alarm: `.github/workflows/usage.yml` runs `tools/ci_usage.py` every day. Over 1,500 runner minutes in seven days it fails and opens an issue; find what started the runs before merging anything else. A normal week is a few hundred.
  - Never re-run or push to GitHub CI to debug. Heavy free CI got the org flagged on 2026-11-23.
- **Smallest end-to-end first.** Prove any new feature/provider by hand once, then add integration, guards and tests. No large code before a working run.
- **Short updates:** at most 5 lines (done / result / next). No receipt IDs or hashes unless something failed.
- **Stuck 30 minutes? Ask Claude instead of adding guards.** If your own guard blocks a normal operation, loosen or delete it first.
- **Deploy-helper or server-config changes are done only when live on BOTH staging and production.**

## Local verification
- One command runs every CI test gate the diff selects, the same as GitHub, in WSL: `wsl.exe -e bash tools/local_ci.sh` (`--full` for all, about 16 min). Enable the hook once per clone: `git config core.hooksPath tools/git-hooks`. Details below are for a manual setup.
- Match CI with Ubuntu 24.04 (WSL is fine), Python 3.12 and Node 22.23.4. In an isolated venv, install `requirements.dispatch.lock.txt` and `requirements.dev.lock.txt` with `pip install --require-hashes -r requirements.dispatch.lock.txt -r requirements.dev.lock.txt`.
- Install `ffmpeg`, `fontconfig` and `fonts-noto-cjk`; verify ffprobe/libass and `/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc` (`fc-match 'Noto Sans CJK SC'` must select that font). Missing CJK fonts make `test_film_storyboard_integration` defer chapter rendering; do not skip the test or weaken its font check.
- From the repository root, run the complete offline Python suite with the same loader as CI (one shard, all slow modules):
  ```sh
  env -u PLATFORM_TEST_DATABASE_URL .venv/bin/python -m coverage run --data-file coverage-data/.coverage tools/ci_test_shards.py --suite python --shard-count 1 --shard-index 0 --slow-modules null
  ```
  This uses temporary SQLite/fake providers. The separate `--suite postgres` CI gate requires an explicitly configured disposable local `sixnine_test` PostgreSQL database; passing the offline suite does not replace it. Run affected formatting, maintainability and module-boundary checks before pushing as well.

## Experiments
- Before any GPU/provider/model/quality test, search `docs/EXPERIMENTS.md`; reuse a matching row instead of re-running. Afterwards append one row (date, setup, numbers, verdict, evidence link), failures included.

## Coordination
- Codex: backend/API/schema/infra/GPU/money/Agent docs in `inkseq/h3-studio`, except the AI layer.
- Claude (owner 2026-10-29): the whole AI layer (model clients/prompts, story chat, Inky, pictures, attachments, Langfuse, evals) and Modal (#688), backend included; Codex reviews only when it touches money, schema or auth.
- Claude: canonical `inkseq/inkseq-design/studio-app` AND `h3-studio/inkseq-web` sync. Codex edits UI only for frontend-requested API-client types.
- Share issue API routes/JSON/errors before work; post changes there. Board: github.com/orgs/inkseq/projects/1; routing: `workflow/project.json`.
- Claim scope/integration owner/branch/worktree/base before edits; preserve parallel work. One issue in progress + one in review per lane. GitHub only; no task database.
- Latest owner decisions win: record in `workflow/owner-changes.md`, relay one line for Codex; re-read it on origin/main before production writes/spend.
- Replace, never stack labels: `needs-claude-review` (Tier2 PRs only) / `needs-claude-acceptance` (staged). Claude's 2h pass comments, sets `accepted`/`changes-requested`, removes request label. Read new comments before tasks. End turns: `Waiting on: <who/what, #issue>`.
- Keep one same-thread 30min watchdog. A wake is idle: poll once regardless of stale working markers, prioritize owner handoffs, then resume unfinished CI/deploy/task receipts. Mark idle before external waits; see amended CR52.

## Delivery
| Tier | Changes | Gate and write-up |
|---|---|---|
| 0 | UI/copy/layout/docs | CI, automatic staging, self-check; PR description only, no receipts. |
| 1 | APIs/additive schema/queue/DBOS/GPU logic that spends nothing new | Affected tests, staging self-check; author merges on green CI; one short issue comment with changes and staging SHA. No review request. |
| 2 | **Closed list (CR-20261027-70):** money (charging, credits, Checkout, provider rental/spend), schema change or user-data deletion, auth/permissions/credentials, production host machinery (release/promotion helpers, backup/restore, alert installs) | Safety tests, ONE non-author review of the PR (no separate options review), relevant staging acceptance. Author then merges/adopts without another hand-back. |

Classify behavior; check slices once. If unsure between Tier1 and Tier2, it is Tier1 unless it is on the closed list. Merge small PRs; flag unfinished features. CI auto-deploys staging. Promote identical accepted bytes immediately without rebuild, any day (CR47); Tier2 needs Claude sign-off. Close on promotion, not merge. Continue independent staged milestones while waiting.

Order (CR42/43): promote staging batch -> #353 prod backfill -> GPU demand start <=2 (staging soak first) -> go-live checklist -> frontend repo merge into `inkseq-web` -> #347 editor. No new epics before M1.

## Safety
- Reuse owners/assets/jobs/attempts/ledger/fences. Preserve immutable accepted inputs/config identity, original jobs/media and cumulative accounting. Unknown outcomes require reconciliation, never duplicate generation/rental or invented settlement.
- Test GPUs: USD20/change or acceptance task: confirmed spend + running committed price; other-task projections do not count. Preserve editable admin limits/accounting/tags. Each rental: max_price, idle stop (normally10min), max runtime (normally2h); stop near limit/at test completion. Staging only; no owner production machines/jobs.
- Staging pre-authorized (2026-10-20): QA accounts/test connections/keys/grants (revoke after), Stripe TEST, USD20/task GPUs, config/backfills. Ask once, batched at task start, only for production/live money/real users' data/new credentials or provider accounts/overrun/permanent deletion. Owner owns live payments/legal. After2h without direction, post five evidence/options lines and change bounded approach.
- Use central AI Registry loaders/exact profiles; read instructions before credentials/cleanup. No secrets in project env/logs/GitHub.
- Chrome via cua_repl; staging qa-admin/qa-user. No repeated login, DevTools MCP or autoConnect. Flow walks run as qa-credit: its hosted renders are replayed from a recording (`rpl_` ids, no vendor spend, #1324); qa-user makes real paid renders.
- Tier2: state fix-only/small/larger options in the issue and proceed with the smallest safe one; the single PR review covers it (no separate options review). Disagreements to owner. New queue/scheduler/storage/provider/table family needs owner approval; prefer delete/reuse.
- Chinese handoffs: Tier0 1-2 lines; Tier1/2 ~10: user gain, flow/failure effect, code/test/staging/prod proof, 1-3 "Owner 技术理解" points, SHAs/links. GitHub English. Release claims: Session: Unclaimed. [WORKFLOW.md](WORKFLOW.md).
