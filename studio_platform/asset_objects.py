"""Physical roles owned by the original asset receipt (not model inputs)."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import hashlib

ASSET_OBJECT_ROLES = ("original", "model", "thumb", "preview")


def _together(function, roles):
    """{role: result or the exception it raised}, every call finished."""
    if not roles:
        return {}
    with ThreadPoolExecutor(len(roles)) as pool:
        waiting = {role: pool.submit(function, role) for role in roles}
    results = {}
    for role, item in waiting.items():
        try:
            results[role] = item.result()
        except Exception as error:
            results[role] = error
    return results


class _MD5Sink:
    def __init__(self):
        self.md5 = hashlib.md5(usedforsecurity=False)

    def write(self, value):
        self.md5.update(value)
        return len(value)


def digest_for_put(service, path):
    """Size, SHA-256 and the hex MD5 a single PUT's ETag must equal."""
    from .storage import _copy

    sink = _MD5Sink()
    with path.open("rb") as source:
        size, checksum = _copy(source, sink, service.max_bytes, None)
    return size, checksum, sink.md5.hexdigest()


def confirm_put(service, spec, written, md5):
    """Prove an object this request just created with one HEAD (#1192).

    written is what the store returned for our own conditional PUT in this
    request; anything else (an unknown outcome, an existing key, a stop before)
    is read back in full. The PUT carried Content-MD5, so the store refused
    any body that differed from the bytes we hashed. The HEAD must then show
    the size, media type and SHA-256 we recorded, and an ETag that is the MD5
    of those bytes: the store's own checksum of what it kept. An ETag that is
    not a plain MD5 (multipart, a store encrypting with its own keys) or a
    missing SHA-256 falls back to the full read-back.
    """
    from .storage import IntegrityError, ObjectInfo

    provider = getattr(getattr(service.store, "config", None), "provider", None)
    if written is None or provider not in ("r2", "aws-s3"):
        return service._verify_stored(spec)
    info = service.store.stat(spec["key"])
    if (
        info.size_bytes != spec["size_bytes"]
        or info.content_type != spec["content_type"]
        or info.sha256 not in (None, spec["sha256"])
    ):
        raise IntegrityError("存储对象与素材上传记录不符")
    etags = {(value or "").strip('"') for value in (info.etag, written.etag)}
    if info.sha256 is None or etags != {md5}:
        return service._verify_stored(spec, info)
    return ObjectInfo(
        info.provider,
        info.key,
        info.size_bytes,
        spec["sha256"],
        info.content_type,
        info.etag,
        info.version_id,
    )


def write_objects(service, receipt, *, interrupted=False):
    """Store the receipt's objects: the original, then its copies together.

    Returns the keys this call itself checked (a HEAD proof or a full read),
    never a multipart object `complete()` may return from its record. The
    caller saves the receipt next (as ready, or as failed), so the last
    verified state rides on that save.

    One object was a conditional put, a head and a read-back, about 2 s to the
    object store from the app, and a picture has four: 6 to 8 s one after
    another (staging, 2026-11-19, #1301). A put made by this request is now
    proven by one head (`confirm_put`, #1192). The original still goes first
    and alone: while its outcome is unknown nothing else is written. Its copies
    (model, thumb, preview) then go together, in the order of record
    `_write_object` keeps for one object: every intent is saved before any
    put, and what was read back before the receipt says verified. Threads only
    talk to the store; the receipt is changed and saved by the caller's thread.
    An object that needs a multipart session keeps every object on the
    one-by-one path.
    """
    roles = [role for role in ASSET_OBJECT_ROLES if role in receipt["objects"]]
    fresh = set()
    if "original" in roles:
        # A single PUT's verified state is saved with the copies' intents (or
        # as ready); a multipart original is saved verified at once.
        fresh.add(
            service._write_object(
                receipt, "original", interrupted=interrupted, defer_save=True
            )
        )
    copies = [r for r in roles if r != "original"]
    fresh.update(_write_copies(service, receipt, copies, interrupted))
    return frozenset(key for key in fresh if key)


def _write_copies(service, receipt, roles, interrupted):
    from .storage import (
        IntegrityError,
        ObjectAlreadyExists,
        StorageWriteUncertain,
        make_object_key,
    )

    objects, save = receipt["objects"], service.journal.save
    paths, md5s, fresh = {}, {}, set()
    for role in roles:
        spec = objects[role]
        if spec["phase"] == "verified":
            continue
        paths[role] = service._file(receipt, spec["filename"])
        size, checksum, md5s[role] = digest_for_put(service, paths[role])
        if size != spec["size_bytes"] or checksum != spec["sha256"]:
            raise IntegrityError("素材暂存副本已变化，不会提交不同内容")
        if service.multipart and size > service.store.config.max_single_put_bytes:
            for each in roles:
                fresh.add(service._write_object(receipt, each, interrupted=interrupted))
            return fresh

    def settle(names, prove):
        # Not saved here: the next save (intents, ready or failed) carries it,
        # and a stop before then leaves these objects to be read back again.
        read = _together(prove, names)
        for role in names:
            if isinstance(read[role], Exception):
                continue
            fresh.add(objects[role]["key"])
            if role in paths:
                receipt["asset"][role] = asdict(read[role])
                objects[role]["phase"] = "verified"
        for role in names:
            if isinstance(read[role], Exception):
                raise read[role]

    planned = [role for role in paths if objects[role]["phase"] == "planned"]
    # A copy whose earlier outcome is unknown is settled before a new one is put.
    # Unknown outcomes only read back the existing key. Never new-key retry.
    settle(
        [role for role in roles if role not in planned],
        lambda role: service._verify_stored(objects[role]),
    )
    if not planned:
        return fresh
    for role in planned:
        objects[role].update(
            key=make_object_key(
                receipt["owner"], receipt["id"], objects[role]["filename"]
            ),
            phase="putting",
        )
    save(receipt)  # Intents committed before the first possible object write.

    def put(role):
        spec = objects[role]
        try:
            with paths[role].open("rb") as source:
                return service.store.put(
                    spec["key"],
                    source,
                    content_type=spec["content_type"],
                    max_bytes=service.max_bytes,
                    expected_sha256=spec["sha256"],
                )
        except ObjectAlreadyExists:
            return None  # Not ours to vouch for: read back in full.

    outcome = _together(put, planned)
    unknown = [role for role in planned if isinstance(outcome[role], Exception)]
    for role in planned:
        objects[role]["phase"] = "put_unknown" if role in unknown else "verifying"
    if unknown:
        save(receipt)
        raise StorageWriteUncertain(objects[unknown[0]]["key"]) from None
    settle(
        planned,
        lambda role: confirm_put(service, objects[role], outcome[role], md5s[role]),
    )
    return fresh
