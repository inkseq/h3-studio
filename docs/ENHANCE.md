# Enhance a finished take to 1080P / 2K (#795)

Owner 2026-10-30: build enhance end to end now; prices fixed on #795; keep the ComfyUI pipeline (#866 A/B).

## User flow
1. On a finished video take: **提升清晰度 / Enhance**, then choose 1080P or 2K.
2. The confirmation shows the credits **usage bar only**, never a per-clip price.
3. Progress is shown while it runs. The result is a new version next to the original, which is kept; the user can switch between them.

## Shape: a job like chapter render, with a serverless backend
Enhance reuses the existing plan → job → worker → collection path, so holds, capture, release, spending limits, the content policy, output validation and the artifact writer stay the reviewed code. Only these parts are new:

| piece | where | notes |
|---|---|---|
| recipe `enhance-v1` | `enhance_plans.py` | Body `{client_ref: {project_id, entity_id}, tier: "1080p"\|"2k"}`. The source is resolved with the render source resolver (owner/project checked, immutable object) and must be a generated take: not an enhance or chapter-render output, ≤ 15 s, both sides ≤ 1536. The job carries the source take's `shot_id`, so the result is listed as a new take of that shot. Output spec: 1920×1080 or 2560×1440, same frames and fps as the source |
| plan route | `POST /v1/enhance-plans` | Same as `/v1/render-plans`: compile → policy → `credits_pricing.quote` → `create_plan`. The job then starts through the normal `/v1/jobs` with `plan_id` |
| price | `credits_pricing` | Enhance branch (owner 2026-10-30): 1080P 100 credits per 5 s clip +10 per extra s; 2K 150 +30. Rounded up per started second. Never shown as money |
| policy | `execution_policy.evaluate` | Pool `enhance`, backend `runpod-enhance`. Blocked unless `settings.enhance_enabled` and an enhance worker is registered |
| backend | `enhance_backend.py` | RunPod Serverless: `prepare` presigns the source GET and a temp output PUT; `submit` → `/run`; `poll` → `/status`; `cancel` → `/cancel`; `fetch` downloads the temp output into the target dir. The worker never holds storage or RunPod credentials |
| worker | controller | Three CPU `WorkerRunner` slots on pool `enhance` with the `runpod-enhance` backend, registered while `enhance_enabled` |
| frontend | studio-app → inkseq-web | Enhance action, usage-bar confirm, progress, version switcher |

## Worker contract (exists: `deploy/enhance/handler.py`)
- Input: `{video_url, res: "1080"|"2k", steps, sigma, audio: "draft", unet: "int8", output_put_url}`.
- Output: `{seconds, bytes, uploaded: true}`.
- Tiers:
  - 1080P = steps 2, sigma 0;
  - 2K = steps 3, sigma 0.8.
- Attention: sage on sm120, otherwise sdpa at 2K (sage2 int8 QK blurs on sm89/sm90).

## Lanes
- Primary: RunPod Serverless RTX PRO 6000. Network volumes in 2–3 datacenters; idle timeout 60 s, up to 3 workers, so a batch of clips runs side by side and a later clip reuses a warm worker.
- Second: Modal RTX PRO 6000, after it is measured.
- 5090: 1080P only.
- H100/L40S: backstop only, sdpa at 2K.

## Safety
- The source must be the caller's own immutable video, size-capped like render (≤ 512 MiB).
- The output is validated as for generation: dimensions, duration within a frame, audio present. It is written by the artifact writer under a fixed key.
- Failure or cancel releases the hold; success captures. Uncertain RunPod outcomes keep the original RunPod job id and never resubmit blindly.
- Supplier cost per job comes from the RunPod status (`executionTime` + `delayTime`) and is logged for margin review against the ≥ 2.5x cold-start basis.

## Endpoint scaled to zero by RunPod (#1369)
RunPod lowers `workersMax` on an endpoint that gets no requests: to 2 after three days and to 0 after seven. At 0 nothing runs.
- Before `/run` the backend reads the endpoint's `workersMax` from RunPod's GraphQL API with the same key (`providers/runpod_endpoints.py`; kept 5 minutes, 30 seconds while it is 0, 5 second timeout). At 0 no job is sent: the job fails with `serverless_endpoint_scaled_to_zero`, at no cost, and its credit hold is released. A `/run` answered 409 is a refusal too (`submission_rejected`).
- A read that fails changes nothing: the last known limit stays, and with none known the job is submitted. A 0 that no read has confirmed for 2 minutes stops refusing, so a restored endpoint is not held back while RunPod's API cannot be read; `/run` then answers for itself.
- The health sweep reads the same limit for every configured lane and raises `capacity_serverless_endpoint_zero` (detail `enhance` or `generation`) once each time an endpoint goes to 0. A restarted controller continues the stored episode for an endpoint it has only read at 0, so one left at 0 on purpose does not alert at every restart.
- The platform never changes the endpoint. An operator raises max workers in the RunPod console, to `SLOTS` in `enhance_plans.py` for enhance; through GraphQL, `saveEndpoint` replaces the whole endpoint, so every field read must be sent back. Enhance accepts jobs again at the next read, within 30 seconds when RunPod's API answers.

## PR order
- A: recipe, plan route, price, policy (flag off).
- B: RunPod backend and controller slot.
- C: frontend.
- D: staging acceptance (1080P and 2K, frame check, credit and RunPod cost reconciliation), then production.
