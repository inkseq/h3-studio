# Live switches (#1360)

The on/off and mode switches of the platform: what each does, where the code
reads it, its default, and its state on staging and production. Tunable
numbers (limits, prices, timeouts) are not listed.

- **Reviewed at each promotion**, with the entry in [RELEASES.md](RELEASES.md).
  Every row has the same review-or-remove date: at that date, re-read the row
  or retire the switch.
- **State columns.** `to read` means the value has not been read from the host
  for this table yet. A state is written here only when it was read from the
  host, or when the repository itself fixes it (then the file is named).
  The host files were last read on 2026-12-15, with production on
  `3295ac1f`. The database rows and the values inside the routing and
  profile files have not been read yet.
- **Owner** is `platform` for every row; no switch names another owner in code
  or documents.
- The repository is public: write states (`on`, `off`, a mode name), never a
  credential, an account or a host detail.

## Where a switch lives

| Short name | Meaning |
| --- | --- |
| paths | A key of `environment` in the protected host file `migration/paths.json`. The key set is closed (`deploy/dstack/maintenance.py`); `deploy/dstack/platform-overlay.yaml` passes the values to the containers. |
| site | A key of the host's `site.env` (`deploy/platform/release.py`). |
| target | The root-owned `deployment-target.json` (`deploy/platform/deployment_target.py`). |
| file | A JSON file the host installs under `runtime-secrets/` in the data volume. The feature is on when the file is present and valid. |
| operator config | The protected dstack operator configuration file the app and controller read through `DSTACK_OPERATOR_CONFIG`. |
| database | A row an administrator changes through the named route. `GET /v1/admin/settings-inventory` (`studio_platform/settings_inventory.py`) reads several of these back. |
| code | Fixed in source; changing it is a code change. |

The containers get only the variables the two compose files name
(`deploy/platform/compose.yaml`, `deploy/dstack/platform-overlay.yaml`). A
variable the code reads but neither file passes keeps its code default on both
hosts; those rows say so.

Read-only places to check a state without the host: `/healthz` reports
`generation_enabled` and `render_enabled`; `/v1/capabilities` reports
`story_film` and `enhance`; the settings inventory reports the voice, story
picture, charging, Stripe mode and content policy values.

## Generation and rendering

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `SIXNINE_MIGRATION_GENERATION_ENABLED` and `SIXNINE_MIGRATION_EXECUTION_BACKEND` (paths), passed as `SIXNINE_GENERATION_ENABLED` and `SIXNINE_EXECUTION_BACKEND` | Video generation on or off, and the engine. Only off with `disabled`, or on with the one engine `deploy/dstack/maintenance.py` accepts. | `studio_platform/settings.py` (`from_environment`) | `0` / `disabled` | on, `wangp-worker` | on, `wangp-worker` | platform | 2027-03-16 |
| `INKSEQ_FILM_ENABLED` (paths), passed as `SIXNINE_RENDER_ENABLED` | Chapter render and story film (export). Needs the `dbos` queue. | `studio_platform/settings.py`; used in `film_routes.py`, `capabilities.py`, `execution_policy.py` | `0` | on | on | platform | 2027-03-16 |
| `INKSEQ_GENERATION_QUEUE` (paths) | Job queue engine: `postgres` or `dbos`. | `studio_platform/settings.py` | `postgres` | `dbos` | `dbos` | platform | 2027-03-16 |
| `enabled` of each entry in the execution profiles file (paths: `SIXNINE_EXECUTION_PROFILES_SECRET_FILE`) | Admits one generation recipe on one machine profile. An entry also lapses when its qualification expires. | `studio_platform/execution_profiles.py`, `studio_platform/execution_policy.py` | off without an entry | to read | to read | platform | 2027-03-16 |
| `INKSEQ_ENHANCE_ENABLED`, else file `runpod-enhance.json` | Enhance a finished take to 1080P or 2K. The variable is not passed by compose, so the file decides. | `studio_platform/settings.py` (`enhance_switch`) | off without the file | on: file present | on: file present | platform | 2027-03-16 |

## Hosted video (the EveryFrame API route)

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `INKSEQ_EVERYFRAME_ENABLED`, else file `everyframe.json` | Lets jobs go to the hosted API at all. The variable is not passed by compose, so the file decides. | `studio_platform/settings.py` (`everyframe_switch`) | off without the file | on: file present | on: file present | platform | 2027-03-16 |
| file `everyframe-routing.json`: `tiers`, `per_window` | Which tiers may go to the hosted API, and how many jobs per window. Read at each decision; no restart. | `studio_platform/scheduling/rebind.py` (`routing`) | no tiers, window 0 | to read | to read | platform | 2027-03-16 |
| file `everyframe-routing.json`: `hosted_first` | A job a hosted model can take is routed there at once, and no machine of ours starts for it. | `studio_platform/scheduling/rebind.py` (`hosted_first`) | `false` | to read | to read | platform | 2027-03-16 |
| file `everyframe-replay.json`: `owners` | The listed accounts get recorded vendor answers in place of real hosted renders. | `studio_platform/providers/everyframe_replay.py` | off without the file | on: file present | off: staging target and origin are required in code (same file) | platform | 2027-03-16 |

## Story chat, Inky and voice

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `INKSEQ_STORY_CHAT` | Story chat; `0` turns it off. It also needs the title text credential (`SIXNINE_TITLE_CONFIG_FILE`). | `studio_platform/settings.py`; used in `story_chat_routes.py` | on | on: code default, compose does not pass the variable | on: code default, compose does not pass the variable | platform | 2027-03-16 |
| database `story_chat.pictures_enabled` (`PUT /v1/admin/story-chat/settings`) | Pictures on story chat cards. | `studio_platform/story_chat_settings.py` | `false` | to read | to read | platform | 2027-03-16 |
| `INKSEQ_INKY_CONFIG_FILE` (paths), else file `inky.json` | Inky advice and its judgements. | `studio_platform/settings.py` (`inky_file`), `studio_platform/inky_runtime.py` | off without either | on: paths key set | paths key must be empty (`deployment_target.inky_environment`); file: to read | platform | 2027-03-16 |
| database `speech.voice_enabled` (`PUT /v1/admin/speech/settings`) | Shows voices and allows making a line, in "Say a line" and in Edit's voice-over. | `studio_platform/speech_settings.py`; used in `speech_routes.py`, `catalog_voice.py`, `voice_design_routes.py` | `false` | to read | to read | platform | 2027-03-16 |
| database `speech.free_while_testing` (same route) | Voice makes no charge while charging is on. | `studio_platform/speech_settings.py`, `studio_platform/speech_routes.py` | `false` | to read | off: refused outside staging (`speech_settings.py`) | platform | 2027-03-16 |
| file `speech.json` | The speech vendor credential; without it no line can be made. | `studio_platform/speech_provider.py` (`configured`) | off without the file | present | present | platform | 2027-03-16 |
| file `voice-design.json` | Designing a voice from words. | `studio_platform/voice_design.py` (`configured`) | off without the file | present | off: no file | platform | 2027-03-16 |

## Money

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| database `credits.charging_enabled` (`POST /v1/admin/credits/policy`) | Customer charging in credits: holds, captures and admission by balance. | `studio_platform/credits.py` (`credit_policy`) | `false` | to read | to read | platform | 2027-03-16 |
| `INKSEQ_STRIPE_MODE` (paths), with `INKSEQ_STRIPE_CONFIG_FILE` | Checkout: `off`, `test` or `live`. `test` is accepted only on staging and `live` only on production. | `studio_platform/settings.py`; used in `payments_routes.py`, `stripe_client.py` | `off` | `test` | `live` | platform | 2027-03-16 |

## Capacity

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| operator config `policy.enabled` | Our own machine rental through dstack at all. | `studio_platform/dstack_operator.py` (`from_environment`) | off unless `true` | on | on | platform | 2027-03-16 |
| database demand start (`PUT /v1/operator/dstack/admin/demand-start`) | Automatic start of machines for queued jobs. Off stops only new automatic starts. | `studio_platform/dstack_demand_policy.py` | off without a row | to read | to read | platform | 2027-03-16 |
| operator config `policy.demand_start.profile_ids` | The machine profiles automatic start may use. Empty or absent means none. | `studio_platform/dstack_demand.py` (`demand_configuration`) | absent | 9 profiles | 16 profiles | platform | 2027-03-16 |
| operator config `policy.demand_start.lookahead_version` | Lookahead planning of starts and idle stops; `1` is on. | `studio_platform/capacity_lookahead_runtime.py` (`enabled`) | absent (off) | `1` (on) | absent (off) | platform | 2027-03-16 |
| operator config `serverless_file` | The RunPod Serverless lane beside dstack. | `studio_platform/dstack_operator.py` (`from_environment`) | absent (off) | on | absent (off) | platform | 2027-03-16 |
| operator config `modal_dialout_file` | The Modal lane running the same dial-out worker. | `studio_platform/dstack_operator.py` (`from_environment`) | absent (off) | on | absent (off) | platform | 2027-03-16 |
| operator config profile `transport` | How a machine profile's worker connects: `ssh` or `dialout`. | `studio_platform/dstack_inventory.py` | `ssh` | to read | to read | platform | 2027-03-16 |
| `modal.json` in the controller work directory: `enabled` | The older Modal sandbox-host lane. | `studio_platform/modal_controller.py` (`load_extension`) | off without the file | to read | to read | platform | 2027-03-16 |
| database spending settings `fair_share` (`PUT /v1/operator/admin/spending-settings`) | Fair sharing of the queue between accounts, once the capacity policy is adopted. | `studio_platform/queue_fairness.py` | `true` | to read | to read | platform | 2027-03-16 |

## Accounts and access

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `INKSEQ_WORKOS_CONFIG_FILE` (paths) | Hosted sign-in; off without it. | `studio_platform/workos_auth.py` | absent (off) | on | on | platform | 2027-03-16 |
| `SIXNINE_AUTH_MODE` | `password`, or `local-test` for local development only. | `studio_platform/settings.py` | `password` | `password` (`deploy/platform/compose.yaml`) | `password` (`deploy/platform/compose.yaml`) | platform | 2027-03-16 |
| `SIXNINE_OPERATOR_CAPACITY_OWNERS` (paths) | Fallback list of operator capacity accounts, used for an account that has no database identity. | `studio_platform/settings.py`; used in `identity.py` | empty | set | set | platform | 2027-03-16 |
| `SIXNINE_OPERATOR_ADMIN_OWNERS` (paths) | Fallback list of operator administrators, used the same way; a subset of the row above. | `studio_platform/settings.py`; used in `identity.py`, `quality_http.py` | empty | set | set | platform | 2027-03-16 |
| `SIXNINE_STORYBOARD_OWNERS` (paths) | Accounts whose sign-in answer carries `features.storyboard_workspace`. | `studio_platform/settings.py`; used in `auth_routes.py` | empty | set | set | platform | 2027-03-16 |
| `INKSEQ_ACCOUNT_DELETION_TEST_OWNERS` | Test accounts that may be deleted. | `studio_platform/account_deletion.py` (`enabled`) | empty (off) | off: compose does not pass the variable | off: staging target is required in code, and compose does not pass the variable | platform | 2027-03-16 |

## Monitoring

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `INKSEQ_SENTRY_DSN` (site, paths), with `INKSEQ_DEPLOYMENT_TARGET` | Backend error reporting from the app and the controller. Sends only when both are set. #1356 tracks production. | `studio_platform/settings.py`, `studio_platform/error_monitoring.py` | empty (off) | on | off (#1356) | platform | 2027-03-16 |
| code: web error reporting and product analytics | The web app reports errors and usage only on the two deployed hostnames. No variable. | `inkseq-web/src/monitoring.js` (`monitoringEnvironment`), `inkseq-web/src/analytics.js` | off on any other host | on (fixed by hostname in code) | on (fixed by hostname in code) | platform | 2027-03-16 |
| `INKSEQ_LANGFUSE_CONFIG_FILE`, else file `langfuse.json` | Tracing of model calls. The variable is not passed by compose, so the file decides. | `studio_platform/llm_tracing.py` (`configure`) | off without the file | on: file present | on: file present | platform | 2027-03-16 |
| `SIXNINE_STAGE_QUERY_CONFIG_FILE` (paths) | Log queries in the operator console; empty turns them off. | `studio_platform/dstack_preview.py`, `dstack_workspace_routes.py`, `operator_host_routes.py` | absent (off) | off | on | platform | 2027-03-16 |
| file `feedback-mail.json` | Emails a web problem report to the team. | `studio_platform/feedback_mail.py` (`load_config`) | off without the file | present | present | platform | 2027-03-16 |
| database `content.policy` `moderation.enabled` (`POST /v1/admin/content-policy`) | Content screening of prompts and outputs. | `studio_platform/content_policy.py` | `false` | to read | to read | platform | 2027-03-16 |

## Deployment

| Name | What it does | Where it is read | Default in code | Staging | Production | Owner | Review or remove |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `INKSEQ_DEPLOYMENT_TARGET` (site, paths; sealed by target) | `staging` or `production`. Selects origin, storage identity and resource profile, and gates the staging-only switches above. | `studio_platform/settings.py`, `deploy/platform/deployment_target.py` | `production` | to read | to read | platform | 2027-03-16 |
| target `database` (passed as `INKSEQ_DATABASE_MODE`) | Database on the host (`local`) or managed (`rds`). | `deploy/platform/deployment_target.py` (`database`) | `local` | `local` | `rds` | platform | 2027-03-16 |
| `SIXNINE_STORAGE_PROVIDER` (paths) | Where media is stored: `local`, `r2`, `s3` or `hippius`. | `studio_platform/settings.py` | `local` | `r2` | `r2` | platform | 2027-03-16 |
| target `resource_profile` (passed as `INKSEQ_RESOURCE_PROFILE`) | The small staging memory profile in place of the standard one. | `deploy/platform/deployment_target.py` (`resources`) | standard | small staging profile | standard | platform | 2027-03-16 |
| `INKSEQ_LEGACY_REDIRECT` (site) | Redirects the old domains to the new one. | `deploy/platform/Caddyfile`, `deploy/platform/release.py` | `0` | `0`: `1` is refused on staging (`deploy/platform/release.py`) | `1` | platform | 2027-03-16 |
| `SIXNINE_CLOUD_CREATION_ENABLED` | Nothing: no code reads it. | none | none | `0` (`deploy/platform/compose.yaml`) | `0` (`deploy/platform/compose.yaml`) | platform | 2027-03-16 |

## Candidates to retire

No code is removed by this list; each line gives the evidence for a later
decision.

- **`SIXNINE_CLOUD_CREATION_ENABLED`.** Set to `0` in
  `deploy/platform/compose.yaml` and required to be `0` by
  `deploy/platform/check_config.py`, but `git grep` finds no reader under
  `studio_platform/`. `/healthz` reports `cloud_creation_enabled: false` as a
  constant (`studio_platform/api.py`).
- **`INKSEQ_ENHANCE_ENABLED`, `INKSEQ_EVERYFRAME_ENABLED` and
  `INKSEQ_LANGFUSE_CONFIG_FILE`.** Read only in `studio_platform/settings.py`;
  neither compose file passes them and they are not in the closed
  `paths.json` key set, so on the hosts the credential file is the only
  switch. The variable form is used by tests only.
- **`INKSEQ_STORY_CHAT`.** Read in `studio_platform/settings.py`; passed by
  neither compose file, so story chat is on wherever the title credential
  exists and cannot be turned off without a compose change. Either pass it or
  drop it.
- **`INKSEQ_ACCOUNT_DELETION_TEST_OWNERS`.** Read in
  `studio_platform/settings.py`; passed by neither compose file, so account
  deletion is off on both hosts.
- **`SIXNINE_RECOVERY_BACKENDS`.** Read in `studio_platform/settings.py` and
  checked in `studio_platform/fleet.py`; no file under `deploy/` sets it.
- **`H3_OPERATOR_RUNTIME_CONFIG` and `H3_OPERATOR_CAPACITY_REGISTRY`.** Read
  in `studio_platform/operator_capacity_contract.py`; set only by the older
  helper `deploy/platform/operator_capacity.py`.
  [RUNTIME-INVENTORY.md](RUNTIME-INVENTORY.md) records that the deployed
  overlay does not configure them.
- **`SIXNINE_STORYBOARD_OWNERS`.** Its only effect is
  `features.storyboard_workspace`, which the web app reads in one place
  (`inkseq-web/src/SeriesApp.jsx`, `openStoryboard`). Check whether that
  account list still decides anything.
- **`modal.json` (the Modal sandbox-host lane).**
  [CAPACITY-LANES.md](CAPACITY-LANES.md) plans to retire the sandbox-host
  modules once the dial-out lane (`modal_dialout_file`) has carried
  production. Check which of the two is in use before the next review.

## Not in this table

- Local development only, refused or unused on a public deployment:
  `SIXNINE_TITLE_USE_CENTRAL`, `SIXNINE_LOCAL_UI_ORIGINS`.
- Limits, prices and timeouts: the spending settings, the start rules, credit
  prices and packs, and host policy are in
  `GET /v1/admin/settings-inventory` and
  [CAPACITY-SETTINGS.md](CAPACITY-SETTINGS.md).
