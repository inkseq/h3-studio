"""HTTP routes for chat-first story building (#422). See story_chat.py for the rules."""

from __future__ import annotations

import time
import uuid

from pathlib import Path

from fastapi import HTTPException, Request
from fastapi.responses import FileResponse

from .google_chat import ChatError, GoogleChatClient
from . import inky_fix_guide, llm_tracing, story_chat_advice, story_chat_claim
from . import story_chat_undo
from .repository import Conflict
from .story_chat_photos import shown, with_photos
from .story_chat import (
    INKY_DAILY_TURNS,
    INKY_FOCUS,
    INKY_NOTE,
    inky_plan,
    INSTRUCTION,
    THINKING,
    LANGUAGES,
    MAX_SCRIPT_ACTIONS,
    MAX_SCRIPT_CHARS,
    MAX_TEXT_CHARS,
    SCRIPT_NOTE,
    MAX_TURNS,
    MODEL,
    TURN_ID,
    StoryChatError,
    append_turn,
    apply_plan,
    cards,
    chat_of,
    iso_seconds,
    new_story,
    prompt_messages,
    snapshot,
    stored_turn,
    _parse,
    open_actions,
)


def configured_client(settings):
    """Reuse the existing Google text credential (titles); no new secret."""
    import httpx

    timeout = httpx.Timeout(90, connect=10)
    if settings.title_use_central:
        return GoogleChatClient(timeout=timeout)
    if settings.title_config_file is None:
        return None
    from .google_title_config import GoogleTitleConfigError, runtime_config

    try:
        config = runtime_config(settings.title_config_file)
    except GoogleTitleConfigError:
        return None
    if config is None:
        return None
    return GoogleChatClient(loader=lambda: config, timeout=timeout)


STARTER_PICTURES = {
    "alien",
    "coffee",
    "fox",
    "look-film",
    "look-anime",
    "look-watercolor",
    "look-noir",
    "look-soft3d",
    "look-storybook",
}


def _fail(code, status, **detail):
    raise HTTPException(status, {"code": code, **detail})


def register_story_chat_routes(app, *, client=None, image_client=None, billing=None):
    settings = app.state.settings
    enabled = settings.story_chat_enabled
    holder = {"client": client, "image": image_client}
    from .story_chat_images import ServiceCreditBilling

    # Audited story-image credits (#463): hold before Google, capture after attachment.
    charges = billing or ServiceCreditBilling(app)

    def model_client():
        if holder["client"] is None:
            holder["client"] = configured_client(settings)
        if holder["client"] is None:
            _fail("assistant_unavailable", 503)
        return holder["client"]

    # Agent and Telegram connections drive the same story chat as the website (#531).
    # Card pictures stay browser-only until their own paid-admission review (#511 S2).
    MACHINE_SCOPES = {
        "read": {"projects:read"},
        "write": {"projects:read", "projects:write"},
        "create": {"projects:read", "projects:write", "projects:create"},
    }

    def principal_of(request, need="read", browser_only=False):
        if not enabled:
            _fail("story_chat_disabled", 404)
        principal = request.state.principal
        if principal.machine and (
            browser_only or not MACHINE_SCOPES[need].issubset(principal.scopes)
        ):
            _fail(
                "story_chat_browser_only" if browser_only else "story_chat_scope", 403
            )
        return principal

    def inky_turns_today(principal):
        """Typed messages to Inky in the last 24 h, across the owner's stories."""
        since = time.time() - 86400
        rows = app.state.repository.list_documents(
            app.state.generation_access.project_scope(principal),
            "project",
            limit=100,
            exclude_managed=True,
            story_chat=True,
        )
        return sum(
            1
            for row in rows
            for message in chat_of(row["payload"]).get("messages", [])
            if message.get("via") == "inky"
            and message.get("role") == "user"
            and iso_seconds(message.get("at")) >= since
        )

    def ensure_inky_chat(principal, project_id):
        """A story with no chat gets one that stays out of the Quick Create list."""
        for _attempt in range(3):
            row = app.state.authorized_project(principal, project_id, "projects:write")
            project = row["payload"]
            if project.get("journey", {}).get("storyChat") is not None:
                return read(principal, project_id, "projects:write")
            actions = open_actions(project, "zh")
            actions[-1]["patch"]["storyChat"]["hidden"] = True
            try:
                app.state.guided.mutate(
                    principal,
                    project_id,
                    {"expected_version": row["version"], "actions": actions},
                )
            except Conflict as error:
                if str(error) != "document_version_conflict":
                    raise
        _fail("document_version_conflict", 409, nothing_written=True)

    def connection_turns_today(principal):
        """Chat turns this connection sent in the last 24 h, across the owner's stories."""
        since = time.time() - 86400
        rows = app.state.repository.list_documents(
            app.state.generation_access.project_scope(principal),
            "project",
            limit=100,
            exclude_managed=True,
            story_chat=True,
        )
        count = 0
        for row in rows:
            for message in chat_of(row["payload"]).get("messages", []):
                if (
                    message.get("role") == "user"
                    and message.get("actor") == principal.actor_id
                    and iso_seconds(message.get("at")) >= since
                ):
                    count += 1
        return count

    def view(row, principal=None):
        project = row["payload"]
        chat = chat_of(project)
        undo = (
            story_chat_undo.available(app, principal, row)
            if principal is not None
            else None
        )
        return {
            "undo_turn_id": undo["turn_id"] if undo else None,
            "project_id": project["id"],
            "version": row["version"],
            "title": project.get("title"),
            "logline": project.get("logline", ""),
            "language": chat.get("language", "zh"),
            "turns": chat.get("turns", 0),
            "max_turns": MAX_TURNS,
            "messages": present_messages(chat.get("messages", []), project),
            "cards": cards(project, chat),
            # Picture requests that already started, so a reloaded confirm stays settled.
            "image_requests": sorted(chat.get("imageRequests", {})),
        }

    def present_messages(messages, project):
        from .story_risk import presented_proposal

        cache = {}
        lookup = {entity["id"]: entity for entity in project.get("entities", [])}
        return [
            {
                **message,
                "proposal": presented_proposal(
                    message["proposal"], project, cache=cache
                ),
            }
            if isinstance(message.get("proposal"), dict)
            else shown(message, lookup)
            for message in messages
        ]

    def read(principal, project_id, scope="projects:read"):
        row = app.state.authorized_project(principal, project_id, scope)
        try:
            chat_of(row["payload"])
        except StoryChatError as error:
            _fail(error.code, error.status)
        if scope == "projects:write":
            # Same gate as /v1/projects/{id}/actions: managed projects are not edited here.
            from .generation_admission import reject_managed

            reject_managed(row["payload"])
        return row

    def read_photos(principal, project_id, project, ids, use):
        """Owned, ready photo previews for a turn or a picture; refuses before any write."""
        from .story_chat_photos import PhotoError, read

        try:
            return read(app.state.assets, principal, project_id, project, ids, use)
        except PhotoError as error:
            _fail(
                error.code,
                error.status,
                **{"nothing_written" if use == "turn" else "nothing_charged": True},
                **error.detail,
            )

    def pictures_enabled():
        from .story_chat_settings import read as read_settings

        with app.state.repository.engine.connect() as connection:
            return read_settings(connection, settings.tenant_id)["pictures_enabled"]

    def require_admin(request):
        from .identity import is_admin

        principal = request.state.principal
        if not is_admin(principal, app.state.repository, settings):
            _fail("admin_required", 403)
        return principal

    @app.get("/v1/admin/story-chat/settings")
    def get_story_chat_settings(request: Request):
        from .story_chat_settings import read as read_settings

        require_admin(request)
        with app.state.repository.engine.connect() as connection:
            return read_settings(connection, settings.tenant_id)

    @app.put("/v1/admin/story-chat/settings")
    def put_story_chat_settings(request: Request, body: dict):
        from .story_chat_settings import StoryChatSettingsError, write

        principal = require_admin(request)
        repo = app.state.repository
        try:
            with repo.transaction() as connection:
                return write(
                    connection, settings.tenant_id, principal, body, repo.clock()
                )
        except StoryChatSettingsError as error:
            _fail(error.code, error.status)

    @app.get("/v1/story-chats/config")
    def story_chat_config(request: Request):
        if holder["client"] is None and enabled:
            holder["client"] = configured_client(settings)
        return {
            "enabled": enabled and not request.state.principal.machine,
            # False means the text credential is missing: turns would answer 503.
            "assistant_ready": holder["client"] is not None,
            # Admin switch (default off): whether card pictures may be drawn here.
            "pictures_enabled": enabled and pictures_enabled(),
            # Credits per card picture from the server's price revision; null while
            # charging is off or no image price is published (then pictures are free/refused).
            "image_credits": (charges.price(settings.tenant_id) or {}).get("credits")
            if hasattr(charges, "price")
            else None,
            "model": MODEL,
            "max_text_chars": MAX_TEXT_CHARS,
            "max_script_chars": MAX_SCRIPT_CHARS,
            "max_turns": MAX_TURNS,
        }

    @app.get("/v1/story-chats/starter-pictures/{name}")
    def starter_picture(name: str):
        # A closed list, so a request never names a path. Our own pictures, drawn once.
        if name not in STARTER_PICTURES:
            _fail("story_chat_starter_missing", 404)
        return FileResponse(
            Path(__file__).parent / "starter_pictures" / f"{name}.webp",
            media_type="image/webp",
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.get("/v1/story-chats")
    def list_story_chats(request: Request, limit: int = 50):
        principal = principal_of(request, "read")
        if type(limit) is not int or not 1 <= limit <= 100:
            _fail("story_chat_invalid", 422, field="limit")
        rows = app.state.repository.list_documents(
            app.state.generation_access.project_scope(principal),
            "project",
            limit=limit,
            summary=True,
            exclude_managed=True,
            story_chat=True,
        )
        return {
            "story_chats": [
                {
                    "project_id": row["document_id"],
                    "title": row["payload"]["title"],
                    "version": row["version"],
                    "updated_at": row["updated_at"],
                }
                for row in rows
            ]
        }

    @app.patch("/v1/story-chats/{project_id}")
    def update_story_chat(project_id: str, request: Request, body: dict):
        """Rename a chat (= its story) or remove it from Quick Create; the story stays."""
        principal = principal_of(request, "write")
        if not isinstance(body, dict) or not body or set(body) - {"title", "hidden"}:
            _fail("story_chat_invalid", 422, field="body")
        title = body.get("title")
        if "title" in body and (
            not isinstance(title, str) or not title.strip() or len(title) > 160
        ):
            _fail("story_chat_invalid", 422, field="title")
        if "hidden" in body and type(body["hidden"]) is not bool:
            _fail("story_chat_invalid", 422, field="hidden")
        for _attempt in range(3):
            row = read(principal, project_id, "projects:write")
            chat = chat_of(row["payload"])
            actions = []
            if "title" in body:
                actions.append(
                    {"op": "project.update", "patch": {"title": title.strip()}}
                )
            if "hidden" in body and bool(chat.get("hidden")) != body["hidden"]:
                value = {k: v for k, v in chat.items() if k != "hidden"}
                if body["hidden"]:
                    value["hidden"] = True
                actions.append({"op": "journey.update", "patch": {"storyChat": value}})
            if not actions:
                return view(row)
            try:
                app.state.guided.mutate(
                    principal,
                    project_id,
                    {"expected_version": row["version"], "actions": actions},
                )
            except Conflict as error:
                if str(error) != "document_version_conflict":
                    raise
                continue
            return view(read(principal, project_id))
        _fail("story_chat_busy", 409)

    @app.post("/v1/story-chats", status_code=201)
    def create_story_chat(request: Request, body: dict | None = None):
        principal = principal_of(request, "create")
        body = body or {}
        if set(body) - {"title", "language"}:
            _fail("story_chat_invalid", 422, field="body")
        language = body.get("language", "zh")
        if language not in LANGUAGES:
            _fail("story_chat_invalid", 422, field="language")
        title = body.get("title") or ("New story" if language == "en" else "新故事")
        if not isinstance(title, str) or not title.strip() or len(title) > 160:
            _fail("story_chat_invalid", 422, field="title")
        project = new_story("project-" + uuid.uuid4().hex, title.strip(), language)
        app.state.guided.mutate(principal, project["id"], project, None, create=True)
        return view(read(principal, project["id"]))

    @app.post("/v1/story-chats/{project_id}/open")
    def open_story_chat(project_id: str, request: Request, body: dict | None = None):
        """Continue an existing story in the chat (owner, 2026-10-23). Idempotent."""
        principal = principal_of(request, "write")
        body = body or {}
        language = body.get("language", "zh")
        # A shot picture needs the chat's receipts but must not list the story in Quick Create.
        stay_hidden = body.get("hidden") is True
        if set(body) - {"language", "hidden"} or language not in LANGUAGES:
            _fail("story_chat_invalid", 422, field="body")
        if "hidden" in body and not stay_hidden:
            _fail("story_chat_invalid", 422, field="hidden")
        for _attempt in range(3):
            row = app.state.authorized_project(principal, project_id, "projects:write")
            project = row["payload"]
            if project.get("journey", {}).get("storyChat") is not None:
                try:
                    chat_of(project)
                except StoryChatError:
                    # Present but not a chat this version reads: never replace it.
                    _fail("story_chat_unsupported", 409)
                chat = project["journey"]["storyChat"]
                if stay_hidden or not chat.get("hidden"):
                    return view(row)
                # Continuing a removed chat from Works brings it back to Quick Create.
                value = {k: v for k, v in chat.items() if k != "hidden"}
                try:
                    app.state.guided.mutate(
                        principal,
                        project_id,
                        {
                            "expected_version": row["version"],
                            "actions": [
                                {"op": "journey.update", "patch": {"storyChat": value}}
                            ],
                        },
                    )
                except Conflict as error:
                    if str(error) != "document_version_conflict":
                        raise
                    continue
                return view(read(principal, project_id))
            from .generation_admission import reject_managed

            reject_managed(project)
            if project.get("schemaVersion") != 4:
                _fail("story_chat_unsupported_story", 422)
            actions = open_actions(project, language)
            if stay_hidden:
                patch = actions[-1]["patch"]
                patch["storyChat"] = {**patch["storyChat"], "hidden": True}
            try:
                app.state.guided.mutate(
                    principal,
                    project_id,
                    {
                        "expected_version": row["version"],
                        "actions": actions,
                    },
                )
            except Conflict as error:
                if str(error) != "document_version_conflict":
                    raise
                continue
            return view(read(principal, project_id))
        _fail("story_chat_busy", 409)

    @app.get("/v1/story-chats/{project_id}")
    def get_story_chat(project_id: str, request: Request):
        principal = principal_of(request, "read")
        return view(read(principal, project_id), principal)

    @app.post("/v1/story-chats/{project_id}/undo")
    def undo_story_chat(project_id: str, request: Request, body: dict):
        """Undo the latest turn while nothing has changed the story since."""
        principal = principal_of(request, "write")
        if not isinstance(body, dict) or set(body) != {"turn_id"}:
            _fail("story_chat_invalid", 422, field="body")
        row = read(principal, project_id, "projects:write")
        saved = story_chat_undo.available(app, principal, row)
        if not saved or saved["turn_id"] != body["turn_id"]:
            _fail("story_chat_undo_unavailable", 409)
        try:
            app.state.guided.save(
                principal,
                project_id,
                story_chat_undo.restored(saved, chat_of(row["payload"])),
                row["version"],
            )
        except Conflict:
            _fail("story_chat_undo_unavailable", 409)
        story_chat_undo.forget(app, principal, project_id)
        return view(read(principal, project_id), principal)

    @app.post("/v1/story-chats/{project_id}/turns")
    def story_chat_turn(project_id: str, request: Request, body: dict):
        principal = principal_of(request, "write")
        return run_turn(principal, project_id, checked_turn(principal, body))

    @app.post("/v1/story-chats/{project_id}/turns/stream")
    def story_chat_turn_stream(project_id: str, request: Request, body: dict):
        """Same turn as POST .../turns, as server-sent events (#1083)."""
        from fastapi.responses import StreamingResponse
        from .story_chat_stream import stream_turn

        principal = principal_of(request, "write")
        turn = checked_turn(principal, body)  # Invalid bodies still fail as HTTP.
        return StreamingResponse(
            stream_turn(
                lambda progress: run_turn(principal, project_id, turn, progress)
            ),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-store", "X-Accel-Buffering": "no"},
        )

    def checked_turn(principal, body):
        if (
            not isinstance(body, dict)
            or not {"turn_id", "text"} <= set(body)
            or set(body) - {"turn_id", "text", "script", "inky", "photos"}
            or body.get("script", True) is not True
        ):
            _fail("story_chat_invalid", 422, field="body")
        turn_id, text = body["turn_id"], body["text"]
        inky = body.get("inky")
        if "inky" in body and (
            principal.machine
            or "script" in body
            or "photos" in body
            or not isinstance(inky, dict)
            or set(inky) != {"shot_id"}
            or not (inky["shot_id"] is None or isinstance(inky["shot_id"], str))
        ):
            _fail("story_chat_invalid", 422, field="inky")
        is_script = "script" in body
        most = MAX_SCRIPT_CHARS if is_script else MAX_TEXT_CHARS
        if not isinstance(turn_id, str) or not TURN_ID.fullmatch(turn_id):
            _fail("story_chat_invalid", 422, field="turn_id")
        if not isinstance(text, str) or not text.strip() or len(text) > most:
            _fail("story_chat_invalid", 422, field="text", max=most)
        return turn_id, text.strip(), inky, is_script, body.get("photos")

    def answer(principal, turn_id, row, messages):
        result = view(row, principal)
        messages = present_messages(messages, row["payload"])
        assistant = next(m for m in messages if m["role"] == "assistant")
        return {
            **result,
            "turn": {
                "turn_id": turn_id,
                "messages": messages,
                "changes": assistant.get("changes", []),
                "proposal": assistant.get("proposal"),
                "chips": assistant.get("chips", []),
            },
        }

    def run_turn(principal, project_id, turn, progress=None):
        turn_id, inky = turn[0], turn[2]
        row = (
            ensure_inky_chat(principal, project_id)
            if inky is not None
            else read(principal, project_id, "projects:write")
        )
        # A replayed turn returns what was stored and never calls the model twice.
        prior = stored_turn(chat_of(row["payload"]), turn_id)
        if prior:
            return answer(principal, turn_id, row, prior)
        # While the model writes, the turn id is claimed: a resend or a second tab gets
        # a retryable 409 story_chat_turn_in_progress, not a second model call (#1186).
        token = story_chat_claim.claim(app, principal, project_id, turn_id)
        try:
            # Read again under the claim: the request that held it may have just stored.
            row = read(principal, project_id, "projects:write")
            prior = stored_turn(chat_of(row["payload"]), turn_id)
            if prior:
                return answer(principal, turn_id, row, prior)
            return new_turn(principal, project_id, turn, row, progress)
        finally:
            story_chat_claim.release(app, principal, project_id, turn_id, token)

    def new_turn(principal, project_id, turn, row, progress):
        turn_id, text, inky, is_script, photo_ids = turn
        chat = chat_of(row["payload"])
        seen, seen_version = snapshot(row["payload"]), row["version"]
        if chat.get("turns", 0) >= MAX_TURNS:
            _fail("story_chat_turn_limit", 429, max_turns=MAX_TURNS)
        note = ""
        if inky is not None:
            if inky_turns_today(principal) >= INKY_DAILY_TURNS:
                _fail(
                    "inky_daily_limit",
                    429,
                    limit=INKY_DAILY_TURNS,
                    nothing_written=True,
                )
            shots = {e["id"] for e in row["payload"]["entities"] if e["type"] == "shot"}
            note = INKY_NOTE
            if inky["shot_id"] in shots:
                note += INKY_FOCUS.format(shot=inky["shot_id"])
        # A complaint about a finished take brings our recorded fixes for it (#1227).
        fixes = (
            inky_fix_guide.match(text)
            if not is_script and inky_fix_guide.has_take(cards(row["payload"], chat))
            else []
        )
        note += inky_fix_guide.note(fixes)
        if principal.machine:
            limit = settings.story_chat_connection_daily_turns
            if connection_turns_today(principal) >= limit:
                _fail("story_chat_connection_daily_limit", 429, limit=limit)
        # The person's own pictures, seen by the model as bounded previews (#726).
        attached = read_photos(principal, project_id, row["payload"], photo_ids, "turn")
        chat = story_chat_advice.turn_chat(chat, text)
        with llm_tracing.observe(
            "story-chat-turn",
            user=llm_tracing.person(principal.owner),
            session=project_id,
            # One tag per matched lesson, so its complaints can be counted (#1237).
            tags=[
                "story-chat",
                chat.get("language", "zh"),
                *(f"pitfall:{row['id']}" for row in fixes),
            ],
            input=llm_tracing.clip(text),
            metadata={
                "machine": principal.machine,
                "prompt": "story_assistant",
                "prompt_version": llm_tracing.digest(INSTRUCTION),
                "photos": len(attached),
                "fixes": [row["id"] for row in fixes],
            },
        ) as traced:
            try:
                messages = with_photos(
                    prompt_messages(
                        row["payload"],
                        chat,
                        SCRIPT_NOTE + text if is_script else note + text,
                    ),
                    attached,
                )
                client = model_client()
                call = (
                    MODEL,
                    messages,
                    story_chat_advice.instruction(INSTRUCTION, pictures_enabled()),
                )
                # A whole script can come back as dozens of shots.
                options = {
                    "max_tokens": 16384 if is_script else 4096,
                    "json_mode": True,
                    "thinking": THINKING,
                }
                from .story_chat_stream import TURN_SECONDS, planned

                size = {"max_actions": MAX_SCRIPT_ACTIONS} if is_script else {}
                plan = planned(
                    client,
                    call,
                    options,
                    progress,
                    lambda text: _parse(text, **size),
                    # One limit for the whole model phase, both attempts (#1186).
                    deadline=time.monotonic() + TURN_SECONDS,
                )
            except ChatError as error:
                # Nothing was written; the person can simply send again.
                _fail(
                    "assistant_" + error.code, error.http_status, message=error.message
                )
            except StoryChatError as error:
                _fail(error.code, error.status, **error.detail)
            if inky is not None:
                plan = inky_plan(plan)
            traced.update(
                output={
                    "reply": llm_tracing.clip(plan["reply"], 2000),
                    "actions": len(plan["actions"]),
                    "chips": plan["chips"],
                }
            )
        if progress is not None:
            progress("progress", step="applying")
        # A card edit during the model call bumps the version: re-apply the same plan once
        # on the new version, or refuse if a card it names is gone.
        for _attempt in range(2):
            project, version = row["payload"], row["version"]
            chat = story_chat_advice.turn_chat(chat_of(project), text)
            prior = stored_turn(chat, turn_id)
            if prior:
                return answer(principal, turn_id, row, prior)
            try:
                actions, changes, proposal, touched = apply_plan(
                    project, chat, plan, model_fresh=version == seen_version
                )
            except StoryChatError as error:
                _fail(error.code, error.status, nothing_written=True, **error.detail)
            if version != seen_version:
                # The person edited during the model call. Re-apply only if none of the
                # cards this plan writes changed; never overwrite their newer edit.
                now = snapshot(project)
                changed = sorted(i for i in touched if now.get(i) != seen.get(i))
                if changed:
                    _fail(
                        "story_chat_card_changed",
                        409,
                        nothing_written=True,
                        cards=changed,
                    )
            try:
                advice, proposal = story_chat_advice.guard(
                    app.state.guided,
                    settings,
                    project,
                    actions,
                    plan,
                    proposal,
                    enabled=pictures_enabled(),
                    lang=chat["language"],
                )
            except ValueError as error:
                _fail(
                    "story_chat_plan_rejected",
                    502,
                    nothing_written=True,
                    reason=str(error)[:300],
                )
            value = append_turn(
                chat,
                turn_id,
                text,
                advice,
                changes,
                proposal,
                actor=principal.actor_id if principal.machine else None,
                via="inky" if inky is not None else None,
                photos=[photo["id"] for photo in attached],
            )
            story_chat_undo.remember(
                app, principal, project_id, turn_id, version, project
            )
            from .catalog_voice import with_samples

            # After the plan was checked: a voice the assistant named gets its sample
            # in this same write, so undoing the turn takes it back as well.
            written = with_samples(
                app, principal, project_id, project, actions, chat["language"]
            )
            try:
                app.state.guided.mutate(
                    principal,
                    project_id,
                    {
                        "expected_version": version,
                        "actions": written
                        + [{"op": "journey.update", "patch": {"storyChat": value}}],
                    },
                )
            except Conflict as error:
                if str(error) != "document_version_conflict":
                    raise
                row = read(principal, project_id, "projects:write")
                continue
            except ValueError as error:
                # The plan produced a document the existing validator refuses.
                _fail(
                    "story_chat_plan_rejected",
                    502,
                    nothing_written=True,
                    reason=str(error)[:300],
                )
            row = read(principal, project_id)
            return answer(
                principal, turn_id, row, stored_turn(chat_of(row["payload"]), turn_id)
            )
        _fail("document_version_conflict", 409, nothing_written=True)

    @app.post("/v1/story-chats/{project_id}/images")
    def story_chat_image(project_id: str, request: Request, body: dict):
        import copy

        from .story_chat import now_iso
        from .story_chat_images import (
            KINDS,
            PICTURE_COMMIT_TRIES,
            REQUEST_ID,
            ImageError,
            aspect_for,
            attach_actions,
            configured_image_client,
            load_pictures,
            prompt_for,
            reference_cards,
            store_picture,
            style_card,
        )

        principal = principal_of(request, browser_only=True)
        if (
            not isinstance(body, dict)
            or not {"request_id", "card_id"} <= set(body)
            or set(body) - {"request_id", "card_id", "instruction", "photo_ids"}
        ):
            _fail("story_chat_invalid", 422, field="body")
        request_id, card_id = body["request_id"], body["card_id"]
        instruction = body.get("instruction", "")
        # Attached photos used as material for this picture (#726); part of its hash.
        photo_ids = body.get("photo_ids") or []
        if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
            _fail("story_chat_invalid", 422, field="request_id")
        if (
            not isinstance(card_id, str)
            or not isinstance(instruction, str)
            or len(instruction) > 1000
        ):
            _fail("story_chat_invalid", 422, field="card_id")

        def card_in(project):
            card = next((e for e in project["entities"] if e["id"] == card_id), None)
            if card is None or card["type"] == "shot":
                return card
            if card["type"] not in KINDS or card["parentId"] is not None:
                return None
            return card

        from sqlalchemy import select

        from .credits import CreditError
        from .guided import receipts
        from .story_chat_images import (
            RELEASE_REASON,
            attach_deadline,
            input_hash,
            older_settings_in_use,
        )

        def credit_fail(error):
            _fail(error.code, error.status, **getattr(error, "data", {}))

        start_key = "story-chat-image-start-" + request_id
        attach_key = "story-chat-image-" + request_id

        def receipt(key):
            # Immutable edit receipts survive a later whole-project save; the editable
            # journey map alone is never proof that a request did or did not run.
            with app.state.repository.engine.connect() as connection:
                return connection.execute(
                    select(receipts.c.response).where(
                        receipts.c.tenant == settings.tenant_id,
                        receipts.c.owner == principal.owner,
                        receipts.c.actor == principal.actor_id,
                        receipts.c.project_id == project_id,
                        receipts.c.key == key,
                    )
                ).scalar_one_or_none()

        def recorded_image(response):
            try:
                return response["project"]["journey"]["storyChat"]["images"][request_id]
            except (KeyError, TypeError):
                return None

        row = read(principal, project_id, "projects:write")
        card = card_in(row["payload"])
        started, attached = receipt(start_key), receipt(attach_key)
        if card is None and attached is None:
            _fail("story_chat_card_missing", 404, ref=card_id)
        if started is None and attached is None and not pictures_enabled():
            # Admin switch off: no new picture, before any hold or provider call. Requests
            # that already started still settle their original outcome below.
            _fail("story_chat_pictures_disabled", 403)
        if started is None and attached is None and card and card["type"] == "shot":
            # A picture would cost this shot its older settings: refuse before any spending.
            if older_settings_in_use(row["payload"], card):
                _fail(
                    "story_chat_shot_settings_invalid",
                    409,
                    ref=card_id,
                    nothing_charged=True,
                )
        # Read the material before any hold: an unusable photo charges nothing.
        sources = (
            read_photos(principal, project_id, row["payload"], photo_ids, "picture")
            if started is None and attached is None
            else []
        )
        reference = "story_chat_image:" + request_id
        scope = app.state.scope(principal, project_id)
        original = None
        if started is not None or attached is not None:
            # Any recovery needs the validated original decision. An attachment without a
            # valid start receipt (legacy or incomplete history) is never charged anew.
            try:
                original = started["project"]["journey"]["storyChat"]["imageRequests"][
                    request_id
                ]
                snapshot_card = card_in(started["project"])
            except (KeyError, TypeError):
                original, snapshot_card = None, None
            if (
                not isinstance(original, dict)
                or type(original.get("charged")) is not bool
                or not isinstance(original.get("input_hash"), str)
                or len(original["input_hash"]) != 64
                or original.get("card_id") != card_id
                or snapshot_card is None
            ):
                if isinstance(original, dict) and original.get("card_id") not in (
                    None,
                    card_id,
                ):
                    _fail("story_chat_image_request_conflict", 409, field="card_id")
                _fail("story_chat_image_outcome_unconfirmed", 502)
            # Same request id, same request: the incoming instruction must reproduce the
            # original hash against the IMMUTABLE start snapshot (not today's edited card).
            if (
                input_hash(started["project"], snapshot_card, instruction, photo_ids)
                != original["input_hash"]
            ):
                _fail("story_chat_image_request_conflict", 409, field="instruction")
        binding = {
            "tenant": scope.tenant_id,
            "owner": scope.owner_id,
            "project_id": project_id,
            "card_id": card_id,
            "request_id": request_id,
            # The material the original request froze; replays never re-derive it.
            "input_hash": original["input_hash"]
            if original
            else input_hash(row["payload"], card or {}, instruction, photo_ids),
            "actor_id": scope.actor_id,
        }
        # The style reference this request was priced with; used for the fence check
        # and the drawing even if a sibling picture lands first (#1246).
        style = (
            style_card(row["payload"], card)
            if card is not None and card["type"] != "shot"
            else None
        )

        def finish(response):
            # Charge only once the picture is durably on the card (attachment receipt).
            if held is not None:
                try:
                    charges.capture(scope, reference, binding)
                except CreditError as error:
                    credit_fail(error)
            current = read(principal, project_id)
            return {**view(current), "image": recorded_image(response)}

        # The original request's charging decision is final: a request that started while
        # charging was off is never charged later, and a charged one is always settled.
        held, deadline = None, attach_deadline(app.state.repository)
        if (
            original is not None
            and original["charged"]
            and not charges.has_hold(scope, reference)
        ):
            # A start marker is project data a client can also write; only real ledger
            # evidence may be recovered. Never admit a new paid hold on a replay.
            _fail("story_chat_image_outcome_unconfirmed", 502)
        if original is None or original["charged"]:
            try:
                held = charges.hold(scope, reference, binding)
            except CreditError as error:
                credit_fail(error)
            if original is not None and (held is None or held["created"]):
                _fail("story_chat_image_outcome_unconfirmed", 502)
        if attached is not None:
            # A replay of a delivered picture never draws again; it settles the original hold.
            return finish(attached)
        if held is not None and not held["created"]:
            if held["terminal"] is not None:
                _fail("story_chat_image_released", 409)
            # Another request owns this open hold: it may be drawing right now. Never
            # draw again and never release a hold this request did not create.
            _fail("story_chat_image_in_progress", 409)
        if started is not None:
            # Running now (another tab, a double click) or an unknown outcome such as an
            # upstream timeout: never resubmit the same request to the provider.
            _fail("story_chat_image_in_progress", 409)
        if getattr(app.state, "generation_admission", None) is not None:
            # While this picture is drawn, cut the voice excerpts the shots' price
            # check would otherwise wait for (#1258). A head start only.
            from .generation_admission import warm_excerpts_soon

            try:
                warm_excerpts_soon(
                    app.state.generation_admission, principal, project_id
                )
            except Exception:
                pass  # never in the way of this picture or its credit hold

        def release(reason):
            """True when nothing is charged for this request: no hold, or it is released."""
            # Only the request that created the hold may release it.
            if held is None:
                return True
            if not held["created"]:
                return False
            try:
                charges.release(scope, reference, binding, reason)
            except CreditError:
                # An unconfirmed attachment outcome keeps the hold for receipt recovery.
                return False
            return True

        if holder["image"] is None:
            holder["image"] = configured_image_client(settings)
        if holder["image"] is None:
            release("provider_failed")
            _fail("assistant_unavailable", 503)
        # Fence the request durably BEFORE the provider call: whoever commits this keyed
        # receipt first owns the request; everyone else sees it in progress.
        fenced = False
        # Pictures of one confirm are drawn a few at a time (#1246); their fences and
        # attachments commit around this one, so a version conflict is retried a few times.
        for _attempt in range(PICTURE_COMMIT_TRIES):
            chat_now = chat_of(row["payload"])
            try:
                app.state.guided.mutate(
                    principal,
                    project_id,
                    {
                        "expected_version": row["version"],
                        "actions": [
                            {
                                "op": "journey.update",
                                "patch": {
                                    "storyChat": {
                                        **chat_now,
                                        "imageRequests": {
                                            **chat_now.get("imageRequests", {}),
                                            request_id: {
                                                "card_id": card_id,
                                                "at": now_iso(),
                                                "input_hash": binding["input_hash"],
                                                "charged": held is not None,
                                            },
                                        },
                                    }
                                },
                            }
                        ],
                    },
                    start_key,
                )
                fenced = True
                break
            except Conflict as error:
                if str(error) != "document_version_conflict" or receipt(start_key):
                    break  # another request committed the fence first
                row = read(principal, project_id, "projects:write")
                card = card_in(row["payload"])
                if card is None:
                    release("card_missing")
                    _fail(
                        "story_chat_card_missing",
                        409,
                        ref=card_id,
                        nothing_charged=True,
                    )
                if (
                    input_hash(
                        row["payload"],
                        card,
                        instruction,
                        photo_ids,
                        style_reference=style,
                        frozen=True,
                    )
                    != binding["input_hash"]
                ):
                    # The card changed after the price was frozen: draw nothing rather
                    # than a picture of different material than was agreed.
                    release("version_conflict")
                    _fail(
                        "story_chat_card_changed",
                        409,
                        cards=[card_id],
                        nothing_charged=True,
                    )
        if not fenced:
            # Lost the race or could not fence: never call the provider on a guess.
            release("version_conflict")
            _fail("story_chat_image_in_progress", 409)
        try:
            rows = (
                reference_cards(row["payload"], card)
                if card["type"] == "shot"
                else [style]
            )
            pictures = load_pictures(
                app.state.assets, principal, project_id, [r for r in rows if r]
            )
            mime, data = holder["image"].generate(
                prompt_for(row["payload"], card, instruction, pictures, sources),
                aspect_for(card),
                [*pictures, *sources],
            )
        except ImageError as error:
            release(RELEASE_REASON.get(error.code, "provider_failed"))
            _fail(error.code, error.status, nothing_charged=True, **error.detail)
        try:
            suffix = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp"}[
                mime
            ]
            asset = store_picture(
                app.state.assets,
                principal.owner,
                project_id,
                data,
                "story-picture" + suffix,
                "story-chat-image:" + request_id,
            )
            if asset.get("status") != "ready":
                raise ImageError("image_store_failed", 502)
        except Exception as error:
            release("store_failed")
            if isinstance(error, ImageError):
                _fail(error.code, error.status, nothing_charged=True)
            raise
        image_id = "image-" + request_id
        # Checked inside the attach transaction, under the lock recovery takes: a
        # charged picture never lands after its deadline or after its hold ended.
        # A billing without attach_guard fails here, never attaches unfenced.
        guard = (
            None if held is None else charges.attach_guard(scope, reference, deadline)
        )
        for _attempt in range(PICTURE_COMMIT_TRIES):
            row = read(principal, project_id, "projects:write")
            project = row["payload"]
            chat = chat_of(project)
            current = card_in(project)
            if current is None:
                release("card_missing")
                _fail("story_chat_card_missing", 409, ref=card_id, nothing_charged=True)
            # Settings saved while the picture was drawn: they win, and nothing is charged.
            if current["type"] == "shot" and older_settings_in_use(project, current):
                release("version_conflict")
                _fail(
                    "story_chat_shot_settings_invalid",
                    409,
                    ref=card_id,
                    nothing_charged=True,
                )
            # Exactly the receipt shape the credit capture verifies.
            record = {
                "card_id": card_id,
                "asset_id": asset["asset_id"],
                "entity_id": image_id,
                "at": now_iso(),
            }
            value = copy.deepcopy(chat)
            value["images"] = {**value.get("images", {}), request_id: record}
            try:
                response = app.state.guided.mutate(
                    principal,
                    project_id,
                    {
                        "expected_version": row["version"],
                        "actions": attach_actions(
                            project, current, asset["asset_id"], image_id
                        )
                        + [{"op": "journey.update", "patch": {"storyChat": value}}],
                    },
                    # The immutable edit receipt is the attachment proof capture verifies.
                    attach_key,
                    guard=guard,
                )
            except CreditError as error:
                if error.code != "credit_attach_closed":
                    _fail("story_chat_image_outcome_unconfirmed", 502)
                # Too late: recovery may settle this hold, so never deliver it.
                released = release("stale_unattached")
                _fail(
                    "image_upstream_timeout",
                    504,
                    **({"nothing_charged": True} if released else {}),
                )
            except Conflict as error:
                if str(error) != "document_version_conflict":
                    _fail("story_chat_image_outcome_unconfirmed", 502)
                continue
            except Exception:
                # Unknown commit outcome: never release blindly; a replay reads the receipt.
                _fail("story_chat_image_outcome_unconfirmed", 502)
            return finish(response)
        release("version_conflict")
        _fail("document_version_conflict", 409, nothing_charged=True)
