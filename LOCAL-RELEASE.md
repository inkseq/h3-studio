# Staging release without GitHub Actions

A fallback for when GitHub Actions cannot run (the organization was flagged on
2026-11-23 and Actions created no runs). It replaces the `containers`,
`publish-*`, `deploy-staging-aws` and `journeys-staging` jobs for **staging
only**. First used on 2026-12-01.

When Actions works, do not use this: merge to `main` and let CI release.

## Rules

- Staging only. A locally built commit is never promoted to production. After
  GitHub is back, CI builds `main` again and production is promoted from that.
- The commit needs a passing local CI receipt; `build` refuses without one.
- Published objects are create-only, as in CI. A commit released here cannot be
  published again by CI (the image bytes differ), so make sure the next commit
  pushed to `main` is a new one.
- The candidate carries `run_id` 1: it marks a local build, not a GitHub run.

## Steps

The operator is a session with the AWS MCP server (account 829135631045,
region ap-southeast-1). The build machine needs WSL with Docker, Node 22 and
`~/h3venv`; it holds no AWS credentials.

1. **Commit and test.** Put the work on a local integration branch on top of
   `origin/main`, then run `wsl.exe -e bash tools/local_ci.sh --full`.
2. **Read the staging baseline.** On the staging host
   (`i-07805df7bd6984bd9`, SSM `AWS-RunShellScript`), read `current` from
   `/srv/sixnine/release-state.json`.
3. **Native sources** (platform releases only). Download the two object versions
   named in `deploy/dstack/native-retention.json` with pre-signed GET URLs
   (`s3_params: {"VersionId": ...}`) into one directory. `build` checks their
   size and SHA-256 against that file.
4. **Build.**
   `wsl.exe -e bash tools/local_ci.sh release build --baseline <current> --retained <dir>`
   The kind follows CI's rule: platform changes since the baseline make a
   platform candidate, otherwise frontend changes make a frontend one. The
   artifacts stay in `~/h3-local-ci/<checkout>/local-release/<sha12>/`; the plan
   is copied back to `local-release/<sha12>/plan.json`. A first platform build
   takes about 10 minutes and produces about 1 GB.
5. **Upload.** Request one pre-signed PUT URL per object in the plan, signed
   with `s3_params: {"IfNoneMatch": "*", "ServerSideEncryption": "AES256"}`.
   URLs from one request differ only in path and signature, so save them as
   `{"query": "<shared query without X-Amz-Signature>", "signatures": {"<key>": "<signature>"}}`
   and run, on the Linux side:
   `~/h3venv/bin/python tools/local_release.py upload local-release/<sha12>/plan.json urls.json`
   A URL must still be valid when its upload starts (15 minutes at most), so
   give each large image its own file and run those in parallel. Leave
   `staging-candidates/<sha>.json` for a last request, after `HeadObject`
   shows every other object with the planned size: the host acts on the
   candidate.
6. **Add the `sha256` metadata.** The publication tools set `sha256` user
   metadata on every object, and host retention refuses to remove a local
   bundle unless its objects carry it (`release_retention.remote_proof`). A
   pre-signed PUT cannot set it here, so for each uploaded object: `CopyObject`
   onto itself with `MetadataDirective=REPLACE`, `Metadata={"sha256": <plan sha256>}`
   and `ServerSideEncryption=AES256`; check size, metadata, encryption and an
   unchanged ETag; then delete the superseded version by its version ID (the
   bucket is versioned, so the copy leaves the same bytes twice). The candidate
   written by `PutObject` already has it.
7. **Deploy.** `ssm:SendCommand` with document `Inkseq-DeployStagingRelease`,
   version `1`, parameter `Commit`, to the staging host. Poll
   `GetCommandInvocation` with plugin `deployStagingCommit`. Success prints
   `{"state": "staging_release_healthy", "commit": ..., "candidate_sha256": ...}`.
   A failure prints one closed code; `environment_release_lock_busy_before_change`
   means nothing changed and the same command can be sent again. These are the
   checks `tools/deploy_aws_release.py` makes.
8. **Check the host.** `X-Sixnine-Frontend-Commit` on `https://staging.inkseq.com/`
   is the commit, `/healthz` is ok, and the controller's restart count stays
   at 0 for two minutes.
9. **Journeys.** From a checkout of inkseq-design `main`, in `studio-app`:
   `JOURNEY_BASE=https://staging.inkseq.com QA_ACCOUNTS_FILE=<h3-studio>/.local/staging-qa-accounts.json node tools/journeys.mjs`

## What differs from CI

| | CI | Here |
| --- | --- | --- |
| Who publishes | `sixnine-github-publish`, assumed by a `main` push through OIDC | the operator's own AWS session, one pre-signed URL per object |
| Who deploys | `SixnineGitHubStagingDeploy`, same fixed document and host | the operator's own AWS session, same fixed document and host |
| Provenance | built on a GitHub runner from `main` | built on this machine from a local commit |
| Object metadata | `sha256` user metadata set by the upload | added after the upload by a copy in place (step 6) |

No IAM role, trust policy or bucket setting changes for this path.

Release images older than 14 days move to S3 Glacier Instant Retrieval by a
bucket lifecycle rule (2026-12-02). They read back at once through the same
calls; nothing is deleted.
