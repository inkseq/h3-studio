# Production releases (#1360)

One entry for each production promotion, newest first. It answers "what
changed in production on this day?" without reading commit logs.

- Write the entry when the batch is ready. Fill in the date and the commit when
  it is promoted.
- An entry has: date (UTC), promoted commit, what users will notice, what
  changed behind the scenes, checks, and follow-up steps on production.
- "What users will notice" names only what a person can see or feel in the
  product. Everything else is "Behind the scenes".
- Review [SWITCHES.md](SWITCHES.md) at each promotion and update its state
  columns.
- The repository is public: no names, emails, account details, spend or
  secrets here.

Promotions before this file existed are recorded on their promotion issues.

## 2026-12-15: `3295ac1f`

- **Date (UTC):** 2026-12-15, 14:10.
- **Promoted commit:** `3295ac1f7912f07be83fb0d2aff74e54618e7110`
  (platform and its frontend).
- **Production before:** platform
  `98135c987c9d7fad2b6ff05ff0e46a3e0fb23d96`.
- **Range:** `git log --first-parent 98135c98..3295ac1f`. Pull requests
  #1332, #1333, #1336, #1338, #1347, #1351, #1370 (which carries #1348, #1349,
  #1350, #1352, #1353, #1354, #1357, #1362 and two web syncs), #1372, and the
  image digest updates #954 and #956.
- **Record:** the acceptance note on #997, the production receipt on #1300.

### What users will notice

- **Voice-over in Edit (#997).** "Add music / voice" has a new item,
  "Voice-over…". The person writes up to 500 characters, picks a voice (the
  story's own characters first, then the other voices) and how it is said. The
  line becomes a sound block on the sound lane at the playhead, and can be
  moved or trimmed like any sound. The dialog shows the credits usage bar
  before anything is made; the price rule is the one "Say a line" already
  uses. Where voice is switched off (`speech.voice_enabled`), the dialog says
  voices are not available.
- **Story chat answers a message once (#1186).** Sending the same message
  again while the first answer is still being written (a second tab, a manual
  resend) no longer starts a second answer. The page waits for the first one.
  One answer has about 240 seconds in total; after that the page shows the
  existing time-out message.
- **Held credits come back by themselves (#1209).** If a picture or voice
  request was cut off after its credits were held, the hold used to stay. A
  hold older than 30 minutes is now settled by a pass that runs every five
  minutes: charged if the result was delivered, released if nothing was, and
  left open if neither can be proven. A charged picture or voice result that
  arrives more than 10 minutes late is refused and its hold is released.

### Behind the scenes

In the promoted application:

- Hosted video: a submission whose answer was lost is asked about less often
  (30 seconds up to 10 minutes) and logs an error once it is an hour old. The
  path that ends such a job is in place, but the current vendor adapter cannot
  confirm "never received", so no job ends this way yet (#1354).
- Serverless lanes: an automatic start is held idle for at most 300 seconds,
  about its own restart time, not for a rented machine's boot time (#1348).
- Uploads: a new object is proven with one metadata read, not a full
  read-back, and the upload journal is saved fewer times (#1349). This should
  shorten the store step of a small upload; the staging timing has not been
  read yet (#1192).
- Charge inspections write a receipt only when the result changes (#1357). A
  one-off cleanup command for the old repeated receipts ships with it; the
  promotion does not run it.
- Pillow 13 for image decoding, a security update (#1362).
- A late download progress tick no longer overwrites the final download
  receipt (#1350).
- Image digests: Node for the web build (#954), the Python base of the worker
  build image (#956).
- No schema migration in this range.

Host helpers. These are installed on the hosts as root, apart from a
promotion, and were already on production before this entry:

- Retention removes image tags whose bundles are gone, and re-reads one image
  per removal (#1332, #1333). On both hosts since 2026-11-22 (#1331).
- Business backup can record a failed upload so later days run, and removes
  finished transport containers (#1336). On production since 2026-11-22
  (#1335). Not on staging as of 2026-12-15 (#1098).
- A release holds `release.lock` once for the whole run, and retention keeps
  a verified memo of kept bundles (#1347). On both hosts since 2026-11-23
  (#1302).

Tooling and documents, with no effect on production:

- Local CI, the pre-push hook and the `local-ci` status; a staging release
  path without GitHub Actions (#1370, `LOCAL-RELEASE.md`).
- The release wrapper names submission errors and resubmits only on
  `environment_release_lock_busy_before_change` (#1347).
- CI usage: bots run no suite on GitHub, Renovate rebases only on a conflict,
  and a daily usage alarm (#1372).
- Experiment log rows (#1338).

### Checks

Accepted on staging:

- Full local CI passed on the batch head and on #1372 (their `local-ci`
  statuses).
- Staging ran the eight folded pull requests from 2026-12-02. The promoted
  commit itself was built and deployed to staging by CI and its journeys
  passed; the host read back healthy with no restarts.
- Voice-over: the dialog, quote, usage bar and placement were walked as a
  normal test user. One real line was made on the CI-built `9f0be2b7`: the
  block landed on the sound lane, the story kept it after a reload, the audio
  measured as speech, and the credits moved by the quoted amount (#997).
- The one-off receipt cleanup ran on staging on 2026-12-02 (#1098).

Not checked on staging:

- Voice-over in an exported film. Export also renders missing shots, which is
  a paid render; it rides with the next paid export walk (#997, #798).
- The upload store timing after #1349 (#1192).
- The end of a lost hosted submission (#1354): it cannot happen with the
  current vendor adapter.
- The business backup helper of #1336: staging's daily backup is still
  blocked (#1098).

Read back on production after the promotion:

- `app_ready` on the promoted commit; application, controller and capacity
  server healthy with no restarts; the site answers; the frontend reports the
  promoted commit.
- The stale-hold count (#1353): nothing to charge, release or leave open.
- Nothing under "What users will notice" was exercised on production: no
  sign-in, generation, voice or payment was made there.

### Done on production with this promotion

1. **Stale holds counted (#1353)** before and after the promotion: none open
   (#1209).
2. **Lookup indexes adopted (#1300)** under [LOOKUP-INDEXES.md](LOOKUP-INDEXES.md),
   after a manual database snapshot, under the release lock and with no open
   job: revision `20261022_0007` to `20261026_0008` in 8 seconds, schema check
   matching before and after.
3. **Receipt cleanup run (#1357):** the dry run planned 173,067 of 177,732
   inspection receipts (65,445 of them differing only in statement fields);
   `--apply` removed exactly those and a second dry run planned nothing.

### Still to do on production

- **Backend error reporting (#1356)** was not turned on with this promotion.
  It needs its own dry run of `INKSEQ_SENTRY_DSN` and
  `INKSEQ_DEPLOYMENT_TARGET=production` against the production host and takes
  effect at the promotion after that.
- **The length of an invoice pass** after the index and the cleanup has not
  been read yet (#1300).
- **Timing rule for later promotions.** A promotion that finds `release.lock`
  busy is refused before any change and is not resubmitted for production
  (`tools/deploy_aws_release.py`). Daily retention takes the lock at 17:30
  UTC (`deploy/platform/inkseq-release-retention.timer`).
