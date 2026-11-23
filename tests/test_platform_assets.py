"""Private assets and crash recovery using temporary DBs, CPU media and fake storage."""

from __future__ import annotations

import hashlib
import io
import json
import socket
from pathlib import Path
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest import mock

from PIL import Image
from sqlalchemy import create_engine, insert, inspect, select

from studio_platform import media
from studio_platform.assets import (
    AssetService,
    AssetConflict,
    AssetNotFound,
    AssetQuotaExceeded,
    asset_table,
    metadata,
)
from studio_platform.storage import (
    IntegrityError,
    LocalObjectStore,
    ObjectNotFound,
    S3ObjectStore,
    StorageWriteUncertain,
)
from studio_platform.storage_asset_journal import receipts, quotas
from studio_platform.storage_multipart import MultipartOutcomeUnknown
from test_platform_storage import FakeS3, OfflineTest, config
from test_platform_storage_multipart import FakeMultipartS3, ProcessStopped

MIB = 1024 * 1024


def png(color="navy"):
    output = io.BytesIO()
    Image.new("RGB", (256, 256), color).save(output, format="PNG")
    return output.getvalue()


class FaultStore(LocalObjectStore):
    def __init__(self, root):
        super().__init__(root)
        self.calls = []
        self.failure = None

    def put(self, key, source, **kwargs):
        self.calls.append(key)
        failure = self.failure
        if isinstance(failure, tuple):
            number, kind = failure
            # A file name picks one object: an asset's copies are put together.
            if not (
                key.endswith(number)
                if isinstance(number, str)
                else len(self.calls) == number
            ):
                return super().put(key, source, **kwargs)
            failure = kind
        self.failure = None
        if failure == "before":
            raise StorageWriteUncertain(key)
        result = super().put(key, source, **kwargs)
        if failure == "after":
            raise StorageWriteUncertain(key)
        if failure == "crash":
            raise ProcessStopped()
        return result


class AssetTests(OfflineTest):
    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.engine = create_engine("sqlite:///" + (self.root / "assets.db").as_posix())
        self.addCleanup(self.engine.dispose)
        self.store = FaultStore(self.root / "objects")
        self.service = self.make_service()

    def make_service(self, **options):
        return AssetService(
            self.engine, self.store, self.root, max_bytes=2 * MIB, **options
        )

    def upload(self, body=None, owner="owner", project="project", client="local-image"):
        return self.service.upload(
            owner,
            project,
            io.BytesIO(png() if body is None else body),
            "人像.png",
            client_asset_id=client,
        )

    def only_asset(self):
        return self.service.list("owner", "project")[0]

    def test_ready_retries_reuse_asset_without_duplicate_objects_or_quota_growth(self):
        first = self.upload()
        used = self.service.usage("owner")["accounted_bytes"]
        second = self.upload()
        self.assertEqual(first["id"], second["id"])
        self.assertEqual(len(self.store.calls), 4)
        self.assertEqual(len(self.service.list("owner", "project")), 1)
        self.assertEqual(self.service.usage("owner")["accounted_bytes"], used)
        self.assertEqual(self.service.usage("owner")["active_uploads"], 0)
        restarted = self.make_service()
        self.assertEqual(restarted.resume("owner", first["id"])["status"], "ready")
        self.assertEqual(restarted.usage("owner")["accounted_bytes"], used)

    def test_each_upload_logs_where_its_time_went_and_nothing_else(self):
        # #1192: one line per upload with phase durations only.
        with self.assertLogs("studio_platform.assets", level="INFO") as logs:
            first = self.upload()
            self.upload()
        lines = [line for line in logs.output if "asset_upload_timing" in line]
        self.assertEqual(len(lines), 2)
        self.assertRegex(
            lines[0],
            r"asset_upload_timing kind=image status=ready bytes=\d+ total_ms=\d+ "
            r"create_ms=\d+ receive_ms=\d+ bind_ms=\d+ admission_ms=\d+ "
            r"prepare_ms=\d+ store_ms=\d+ finish_ms=\d+$",
        )
        # The same file again is a duplicate: received and matched, not stored.
        self.assertRegex(
            lines[1],
            r"kind=image status=duplicate bytes=\d+ total_ms=\d+ "
            r"create_ms=\d+ receive_ms=\d+ bind_ms=\d+$",
        )
        for line in lines:
            self.assertNotIn(first["id"], line)
            self.assertNotIn("owner", line)

    def test_frontend_composite_client_id_is_distinct_from_storage_paths(self):
        client_id = "shot-one:file_1234-abcd"
        first = self.upload(client=client_id)
        self.assertEqual(self.upload(client=client_id)["id"], first["id"])
        self.assertEqual(first["client_asset_id"], client_id)
        record = self.service.get("owner", first["id"])
        self.assertNotIn(client_id, record["original"]["key"])
        self.assertEqual(self.upload(client="CON")["status"], "ready")
        for bad in ("x" * 129, "../escape", "x/y", "x\\y", "%2e%2e", "x\x00y", "x\ny"):
            with self.subTest(client_id=bad), self.assertRaises(ValueError):
                self.upload(client=bad)

    def test_http_frontend_client_id_upload_and_retry(self):
        from fastapi.testclient import TestClient
        from studio_platform.api import create_app
        from studio_platform.settings import Settings
        from test_platform_api import project

        app = create_app(Settings(self.root / "http", auth_mode="local-test"))
        self.addCleanup(app.state.repository.close)
        # Windows asyncio constructs its internal socketpair over loopback.
        # Allow only that; the HTTP client itself uses in-process ASGI transport.
        self.network.stop()
        original_connect = socket.socket.connect

        def local_connect(sock, address):
            if isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}:
                return original_connect(sock, address)
            raise AssertionError("External networking forbidden")

        with (
            mock.patch.object(socket.socket, "connect", local_connect),
            TestClient(app) as client,
        ):
            self.assertEqual(
                client.post(
                    "/api/auth/login", json={"username": "superdan"}
                ).status_code,
                200,
            )
            self.assertEqual(
                client.post("/v1/projects", json={"project": project()}).status_code,
                201,
            )

            def upload(identifier):
                return client.post(
                    "/v1/assets",
                    data={
                        "client_project_id": "story-one",
                        "client_asset_id": identifier,
                    },
                    files={"file": ("reference.png", png(), "image/png")},
                )

            identifier = "result-01234567-89ab-cdef-0123-456789abcdef:cloud_artifact_01234567-89ab-cdef-0123-456789abcdef"
            first = upload(identifier)
            self.assertEqual(first.status_code, 201, first.text)
            retry = upload(identifier)
            self.assertEqual(retry.status_code, 201, retry.text)
            self.assertEqual(first.json()["id"], retry.json()["id"])
            for bad in ("x" * 129, "../escape", "file/key"):
                self.assertEqual(upload(bad).status_code, 422)

    def test_changed_content_under_same_client_id_is_a_conflict_not_old_asset(self):
        first = self.upload()
        with self.assertRaises(AssetConflict):
            self.upload(png("red"))
        self.assertEqual(len(self.store.calls), 4)
        with self.engine.connect() as conn:
            failed = conn.execute(
                select(asset_table.c.id).where(asset_table.c.status == "failed")
            ).scalar_one()
        with self.assertRaises(AssetConflict):
            self.service.resume("owner", failed)
        self.assertEqual(self.service.get("owner", first["id"])["status"], "ready")

    def test_owner_and_project_separate_dedup_and_private_status(self):
        first = self.upload()
        other_owner = self.upload(owner="other")
        other_project = self.upload(project="other-project")
        self.assertEqual(len({a["id"] for a in (first, other_owner, other_project)}), 3)
        with self.assertRaises(AssetNotFound):
            self.service.resume("other", first["id"])
        serialized = json.dumps(first)
        for word in (
            "object_key",
            "owners/",
            "stage_id",
            "operation_id",
            "session_id",
            str(self.root),
        ):
            self.assertNotIn(word, serialized)

    def test_lost_put_response_keeps_key_and_staging_then_recovers_without_rewrite(
        self,
    ):
        self.store.failure = "after"
        with self.assertRaises(StorageWriteUncertain) as caught:
            self.upload()
        asset = self.only_asset()
        self.assertEqual(asset["status"], "storage_unknown")
        receipt = self.service.journal.get("owner", asset["id"])
        spec = receipt["objects"]["original"]
        self.assertEqual(spec["key"], caught.exception.key)
        self.assertTrue(self.service._file(receipt, "source.png").exists())
        self.assertEqual(spec["sha256"], hashlib.sha256(png()).hexdigest())
        replay = self.upload()
        self.assertEqual(replay["id"], asset["id"])
        self.assertEqual(len(self.store.calls), 1)
        recovered = self.make_service().resume("owner", asset["id"])
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(
            len(self.store.calls), 4
        )  # Original, model and two display copies once each.

    def test_missing_unknown_object_never_causes_blind_retry(self):
        self.store.failure = "before"
        with self.assertRaises(StorageWriteUncertain):
            self.upload()
        asset = self.only_asset()
        self.assertEqual(self.service.usage("owner")["accounted_bytes"], 8 * MIB)
        for _ in range(2):
            with self.assertRaises(ObjectNotFound):
                self.service.resume("owner", asset["id"])
        self.assertEqual(len(self.store.calls), 1)
        self.assertEqual(self.service.usage("owner")["active_uploads"], 0)
        self.assertEqual(
            self.service.get("owner", asset["id"])["status"], "storage_unknown"
        )

    def test_the_copies_are_stored_together_after_the_original(self):
        # #1301: an object is about 2 s to the object store; four in a row
        # made a drawn picture take 6 to 8 s to store.
        gate, order, put = threading.Barrier(3, timeout=10), [], self.store.put

        def together(key, source, **kwargs):
            order.append(key)
            if not key.endswith("source.png"):
                gate.wait()  # Passes only with all three copies in flight.
            return put(key, source, **kwargs)

        self.store.put = together
        self.assertEqual(self.upload()["status"], "ready")
        self.assertTrue(order[0].endswith("source.png"), order)
        self.assertEqual(len(order), 4)

    def phases(self, asset):
        objects = self.service.journal.get("owner", asset["id"])["objects"]
        return {role: spec["phase"] for role, spec in objects.items()}

    def test_a_copy_never_written_is_read_back_and_nothing_is_put_again(self):
        self.store.failure = ("thumb-v1.webp", "before")
        with self.assertRaises(StorageWriteUncertain):
            self.upload()
        asset = self.only_asset()
        self.assertEqual(self.phases(asset)["thumb"], "put_unknown")
        for _ in range(2):
            with self.assertRaises(ObjectNotFound):
                self.make_service().resume("owner", asset["id"])
        # Its siblings were settled; the missing one is never put under a new key.
        self.assertEqual(
            self.phases(asset),
            {
                "original": "verified",
                "model": "verified",
                "thumb": "put_unknown",
                "preview": "verified",
            },
        )
        self.assertEqual(len(self.store.calls), 4)
        self.assertEqual(self.only_asset()["status"], "storage_unknown")

    def test_an_unknown_copy_is_settled_before_any_other_copy_is_put(self):
        # A receipt left by the one-by-one path: the model copy's put is unknown
        # and its object is missing; thumb and preview were never started.
        def one_by_one(service, receipt, *, interrupted=False):
            for role in ("original", "model", "thumb", "preview"):
                service._write_object(receipt, role, interrupted=interrupted)

        self.store.failure = ("normalized.png", "before")
        with mock.patch("studio_platform.assets.write_objects", one_by_one):
            with self.assertRaises(StorageWriteUncertain):
                self.upload()
        asset = self.only_asset()
        self.assertEqual(self.phases(asset)["thumb"], "planned")
        with self.assertRaises(ObjectNotFound):
            self.make_service().resume("owner", asset["id"])
        self.assertEqual(len(self.store.calls), 2)
        self.assertEqual(self.phases(asset)["preview"], "planned")

    def test_a_failed_read_back_keeps_its_siblings_and_recovers_without_a_put(self):
        real, failed = self.service._verify_stored, []

        def verify(spec):
            if spec["filename"] == "preview-v1.webp" and not failed:
                failed.append(spec["key"])
                raise IntegrityError("read-back failed once")
            return real(spec)

        with mock.patch.object(self.service, "_verify_stored", verify):
            with self.assertRaises(IntegrityError):
                self.upload()
        asset = self.only_asset()
        self.assertEqual(self.phases(asset)["preview"], "verifying")
        self.assertEqual(self.phases(asset)["thumb"], "verified")
        recovered = self.make_service().resume("owner", asset["id"])
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(len(self.store.calls), 4)

    def test_a_stop_during_the_copies_recovers_by_read_back_only(self):
        self.store.failure = ("thumb-v1.webp", "crash")
        with self.assertRaises(ProcessStopped):
            self.upload()
        asset = self.only_asset()
        self.assertEqual(
            {self.phases(asset)[role] for role in ("model", "thumb", "preview")},
            {"putting"},
        )
        recovered = self.make_service().reconcile(
            "owner", asset["id"], interrupted=True
        )
        self.assertEqual(recovered["status"], "ready")
        self.assertEqual(len(self.store.calls), 4)

    def test_second_model_write_can_recover_without_reuploading_either_copy(self):
        self.store.failure = ("normalized.png", "after")
        with self.assertRaises(StorageWriteUncertain):
            self.upload()
        asset = self.only_asset()
        internal = self.service.get("owner", asset["id"])
        self.assertIn("original", internal)
        self.assertNotIn("model", internal)
        self.assertEqual(
            self.make_service().resume("owner", asset["id"])["status"], "ready"
        )
        self.assertEqual(len(self.store.calls), 4)

    def test_upload_receipt_and_quotas_are_added_without_mutating_legacy_schema(self):
        columns = {
            column["name"]
            for column in inspect(self.engine).get_columns("platform_assets")
        }
        self.assertEqual(
            columns,
            {"id", "tenant", "owner", "project_id", "status", "created", "record"},
        )
        self.assertIn(
            "platform_asset_storage_quota", inspect(self.engine).get_table_names()
        )

    def test_recovery_cannot_switch_the_storage_root(self):
        self.store.failure = "before"
        with self.assertRaises(StorageWriteUncertain):
            self.upload()
        ident = self.only_asset()["id"]
        self.store = FaultStore(self.root / "different-objects")
        with self.assertRaises(AssetConflict):
            self.make_service().resume("owner", ident)
        self.assertEqual(self.store.calls, [])

    def test_crash_requires_fencing_then_uses_the_recorded_key(self):
        self.store.failure = "crash"
        with self.assertRaises(ProcessStopped):
            self.upload()
        asset = self.only_asset()
        self.assertEqual(self.service.usage("owner")["active_uploads"], 1)
        resumed = self.make_service()
        with self.assertRaises(AssetConflict):
            resumed.resume("owner", asset["id"])
        self.assertEqual(
            resumed.reconcile("owner", asset["id"], interrupted=True)["status"], "ready"
        )
        self.assertEqual(len(self.store.calls), 4)
        self.assertEqual(resumed.usage("owner")["active_uploads"], 0)

    def test_cpu_preparation_failure_preserves_source_and_can_resume(self):
        with mock.patch.object(
            media, "normalize", side_effect=media.MediaError("temporary CPU failure")
        ):
            with self.assertRaises(media.MediaError):
                self.upload()
        asset = self.only_asset()
        receipt = self.service.journal.get("owner", asset["id"])
        self.assertEqual(self.service._file(receipt, "source.png").read_bytes(), png())
        self.assertEqual(self.service.usage("owner")["accounted_bytes"], len(png()))
        self.assertEqual(self.service.resume("owner", asset["id"])["status"], "ready")

    def test_retained_source_mutation_fails_closed(self):
        with mock.patch.object(
            media, "normalize", side_effect=media.MediaError("temporary")
        ):
            with self.assertRaises(media.MediaError):
                self.upload()
        asset = self.only_asset()
        receipt = self.service.journal.get("owner", asset["id"])
        self.service._file(receipt, "source.png").write_bytes(png("red"))
        with self.assertRaises(IntegrityError):
            self.service.resume("owner", asset["id"])
        self.assertEqual(self.store.calls, [])

    def test_atomic_quota_rejects_before_receiving_body(self):
        service = self.make_service(owner_quota_bytes=4 * MIB)
        source = mock.Mock()
        with self.assertRaises(AssetQuotaExceeded):
            service.upload("owner", "project", source, "source.png")
        source.read.assert_not_called()
        self.assertEqual(service.usage("owner")["accounted_bytes"], 0)
        self.assertEqual(service.usage("owner")["active_uploads"], 0)

    def test_global_and_per_owner_concurrency_are_durable(self):
        self.service = self.make_service(max_active_per_owner=1, max_active_total=1)
        entered, release = threading.Event(), threading.Event()

        class SlowSource(io.BytesIO):
            def read(self, n=-1):
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("test barrier expired")
                return super().read(n)

        with ThreadPoolExecutor(max_workers=2) as pool:
            future = pool.submit(
                self.service.upload, "owner", "project", SlowSource(png()), "source.png"
            )
            self.assertTrue(entered.wait(3))
            try:
                with self.assertRaises(AssetQuotaExceeded):
                    self.upload(owner="other")
                with self.assertRaises(AssetQuotaExceeded):
                    self.upload()
            finally:
                release.set()
            self.assertEqual(future.result()["status"], "ready")
        self.assertEqual(self.service.usage("owner")["active_uploads"], 0)

    def test_concurrent_same_input_claims_one_asset(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            result = list(pool.map(lambda _: self.upload(), range(2)))
        self.assertEqual(result[0]["id"], result[1]["id"])
        self.assertEqual(len(self.store.calls), 4)
        self.assertEqual(len(self.service.list("owner", "project")), 1)
        self.assertEqual(self.service.usage("owner")["active_uploads"], 0)

    def test_s3_large_object_uses_durable_multipart_and_unknown_completion_recovers(
        self,
    ):
        selected = config(max_single_put_bytes=100)
        fake = FakeMultipartS3(selected)
        self.store = S3ObjectStore(selected, client=fake)
        self.service = self.make_service()
        fake.failure = ("complete", "after")
        with self.assertRaises(MultipartOutcomeUnknown):
            self.upload()
        asset = self.only_asset()
        self.assertEqual(asset["status"], "storage_unknown")
        result = self.make_service().resume("owner", asset["id"])
        self.assertEqual(result["status"], "ready")
        self.assertEqual(sum(op == "create" for op, _ in fake.calls), 4)
        self.assertEqual(sum(op == "complete" for op, _ in fake.calls), 4)
        self.assertEqual(sum(op == "put" for op, _ in fake.calls), 0)

    def test_existing_assets_are_not_recreated_and_known_legacy_bytes_are_accounted(
        self,
    ):
        # Separate temporary DB represents an existing preview schema with no new tables.
        engine = create_engine("sqlite:///" + (self.root / "legacy.db").as_posix())
        self.addCleanup(engine.dispose)
        metadata.create_all(engine)
        raw = png()
        original = self.store.write_new(
            "owner",
            "legacy",
            io.BytesIO(raw),
            filename="source.png",
            content_type="image/png",
        )
        from dataclasses import asdict

        asset = dict(
            id="legacy",
            asset_id="legacy",
            project_id="project",
            client_asset_id="local-image",
            status="ready",
            file_name="legacy.png",
            kind="image",
            mime="image/png",
            created_at=1,
            metadata={"sha256": hashlib.sha256(raw).hexdigest(), "bytes": len(raw)},
            original=asdict(original),
        )
        with engine.begin() as conn:
            conn.execute(
                insert(asset_table).values(
                    id="legacy",
                    tenant="sixnine",
                    owner="owner",
                    project_id="project",
                    status="ready",
                    created=1,
                    record=json.dumps(asset),
                )
            )
        service = AssetService(engine, self.store, self.root, max_bytes=2 * MIB)
        self.assertEqual(service.usage("owner")["accounted_bytes"], len(raw))
        result = service.upload(
            "owner",
            "project",
            io.BytesIO(raw),
            "same.png",
            client_asset_id="local-image",
        )
        self.assertEqual(result["id"], "legacy")
        self.assertEqual(service.get("owner", "legacy"), asset)
        self.assertIn(
            "platform_asset_upload_receipts", inspect(engine).get_table_names()
        )
        self.assertEqual(service.usage("owner")["accounted_bytes"], len(raw))


class StoreCallTests(OfflineTest):
    """#1192: what one upload costs the object store and the journal on R2."""

    def setUp(self):
        super().setUp()
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.engine = create_engine("sqlite:///" + (self.root / "assets.db").as_posix())
        self.addCleanup(self.engine.dispose)
        self.fake = FakeS3(config())
        self.store = S3ObjectStore(config(), client=self.fake)
        self.service = self.make_service()

    def make_service(self):
        service = AssetService(self.engine, self.store, self.root, max_bytes=2 * MIB)
        self.saves, save = [], service.journal._save

        def counted(receipt, **options):
            self.saves.append({r: s["phase"] for r, s in receipt["objects"].items()})
            return save(receipt, **options)

        service.journal._save = counted
        return service

    def upload(self):
        return self.service.upload(
            "owner", "project", io.BytesIO(png()), "a.png", client_asset_id="c1"
        )

    def ops(self, name):
        return sum(op == name for op, _ in self.fake.calls)

    def phases(self, ident):
        objects = self.service.journal.get("owner", ident)["objects"]
        return {role: spec["phase"] for role, spec in objects.items()}

    def test_a_small_picture_is_four_puts_four_heads_and_nine_saves(self):
        # Before: 4 puts, 8 heads, 8 full reads and 14 saves (each object read
        # back after its put and again before the scratch copies were removed).
        result = self.upload()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(
            (self.ops("put"), self.ops("head"), self.ops("get")), (4, 4, 0)
        )
        self.assertEqual(len(self.saves), 9)
        receipt = self.service.journal.get("owner", result["id"])
        self.assertEqual(receipt["scratch_cleanup"]["phase"], "complete")
        self.assertFalse((self.root / "asset-staging" / result["id"]).exists())
        stored = self.service.get("owner", result["id"])
        for role, spec in receipt["objects"].items():
            self.assertEqual(spec["phase"], "verified")
            self.assertEqual(stored[role]["sha256"], spec["sha256"])
            body = self.fake.objects[spec["key"]]["body"]
            self.assertEqual(hashlib.sha256(body).hexdigest(), spec["sha256"])
        # Every intent is saved before its put; nothing is put twice.
        self.assertEqual(self.saves[3]["original"], "putting")
        self.assertEqual(
            self.saves[4],
            {
                "original": "verified",
                "model": "putting",
                "thumb": "putting",
                "preview": "putting",
            },
        )

    def corrupt_kept_bytes(self, filename):
        # A store that ignores Content-MD5 and keeps other bytes: its ETag is
        # then the MD5 of what it kept, which is not ours.
        put = self.fake.put_object

        def put_object(**kwargs):
            if not kwargs["Key"].endswith(filename):
                return put(**kwargs)
            kwargs.pop("ContentMD5")
            body = bytearray(kwargs["Body"].read())
            body[-1] ^= 1
            return put(**{**kwargs, "Body": io.BytesIO(bytes(body))})

        self.fake.put_object = put_object

    def test_kept_bytes_that_differ_are_still_refused(self):
        for filename in ("source.png", "thumb-v1.webp"):
            with self.subTest(filename=filename):
                self.setUp()
                self.corrupt_kept_bytes(filename)
                with self.assertRaises(IntegrityError):
                    self.upload()
                asset = self.service.list("owner", "project")[0]
                self.assertEqual(asset["status"], "storage_unknown")
                role = "original" if filename == "source.png" else "thumb"
                self.assertEqual(self.phases(asset["id"])[role], "verifying")
                self.assertGreaterEqual(self.ops("get"), 1)  # Fell back to a read.

    def test_a_head_that_disagrees_is_refused_without_a_read(self):
        for field, value in (
            ("ContentLength", 1),
            ("ContentType", "image/gif"),
            ("Metadata", {"sha256": "0" * 64}),
        ):
            with self.subTest(field=field):
                self.setUp()
                head = self.fake.head_object

                def head_object(**kwargs):
                    return {**head(**kwargs), field: value}

                self.fake.head_object = head_object
                with self.assertRaises(IntegrityError):
                    self.upload()
                self.assertEqual(self.ops("get"), 0)
                self.assertEqual(self.ops("put"), 1)  # Its copies were never put.

    def test_a_head_without_a_plain_md5_proof_falls_back_to_a_full_read(self):
        # A store encrypting with its own keys, a multipart-style ETag, or no
        # SHA-256 metadata: each object is proven by reading it back.
        for name, change in (
            ("opaque", lambda head: {**head, "ETag": '"opaque-etag"'}),
            ("multipart", lambda head: {**head, "ETag": head["ETag"][:-1] + '-2"'}),
            ("no sha256", lambda head: {**head, "Metadata": {}}),
        ):
            with self.subTest(name=name):
                self.setUp()
                head = self.fake.head_object
                self.fake.head_object = lambda change=change, head=head, **kw: change(
                    head(**kw)
                )
                self.assertEqual(self.upload()["status"], "ready")
                self.assertEqual((self.ops("put"), self.ops("get")), (4, 4))

    def test_a_put_answer_with_another_etag_falls_back_to_a_read(self):
        # The HEAD matches our MD5 but the PUT response did not: read it back.
        put = self.fake.put_object

        def put_object(**kwargs):
            answer = put(**kwargs)
            if kwargs["Key"].endswith("thumb-v1.webp"):
                answer = {**answer, "ETag": '"' + "0" * 32 + '"'}
            return answer

        self.fake.put_object = put_object
        self.assertEqual(self.upload()["status"], "ready")
        self.assertEqual((self.ops("put"), self.ops("get")), (4, 1))
        thumb = [args["Key"] for op, args in self.fake.calls if op == "get"]
        self.assertTrue(thumb[0].endswith("thumb-v1.webp"))

    def test_a_recovered_multipart_object_is_checked_before_scratch_goes(self):
        # complete() may answer a finished session from its record without
        # reading the object, so that key is never treated as checked here.
        selected = config(max_single_put_bytes=100)
        self.fake = FakeMultipartS3(selected)
        self.store = S3ObjectStore(selected, client=self.fake)
        self.service = self.make_service()
        save = self.service.journal._save

        def stop_after_original(receipt, **options):
            if receipt["objects"].get("model", {}).get("phase") == "multipart":
                raise ProcessStopped()
            return save(receipt, **options)

        self.service.journal._save = stop_after_original
        with self.assertRaises(ProcessStopped):
            self.upload()
        ident = self.service.list("owner", "project")[0]["id"]
        key = self.service.journal.get("owner", ident)["objects"]["original"]["key"]
        before = len(self.fake.calls)
        result = self.make_service().reconcile("owner", ident, interrupted=True)
        self.assertEqual(result["status"], "ready")
        receipt = self.service.journal.get("owner", ident)
        self.assertEqual(receipt["scratch_cleanup"]["phase"], "complete")
        reads = [
            op
            for op, args in self.fake.calls[before:]
            if op in ("head", "get") and args.get("Key") == key
        ]
        self.assertIn("get", reads)  # Read back before its scratch was removed.

    def test_bytes_damaged_on_the_way_are_never_kept_or_retried(self):
        put = self.fake.put_object

        def damaged(**kwargs):
            body = bytearray(kwargs["Body"].read())
            body[0] ^= 1
            return put(**{**kwargs, "Body": io.BytesIO(bytes(body))})

        self.fake.put_object = damaged
        with self.assertRaises(StorageWriteUncertain):
            self.upload()
        self.assertEqual(self.fake.objects, {})  # Refused as a bad digest.
        asset = self.service.list("owner", "project")[0]
        self.assertEqual(asset["status"], "storage_unknown")
        self.fake.put_object = put
        with self.assertRaises(ObjectNotFound):
            self.make_service().resume("owner", asset["id"])
        self.assertEqual(self.ops("put"), 1)

    def test_a_stop_before_the_original_is_saved_verified_reads_it_back(self):
        # The original's verified state rides on the copies' intent save. A
        # stop before that save leaves it putting, so recovery reads it back.
        save = self.service.journal._save

        def stop_at_intents(receipt, **options):
            if receipt["objects"].get("thumb", {}).get("phase") == "putting":
                raise ProcessStopped()
            return save(receipt, **options)

        self.service.journal._save = stop_at_intents
        with self.assertRaises(ProcessStopped):
            self.upload()
        ident = self.service.list("owner", "project")[0]["id"]
        self.assertEqual(self.phases(ident)["original"], "putting")
        self.assertEqual((self.ops("put"), self.ops("get")), (1, 0))
        resumed = self.make_service()
        result = resumed.reconcile("owner", ident, interrupted=True)
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.ops("put"), 4)  # The original was not put again.
        self.assertEqual(self.ops("get"), 1)  # Only the original was read back.

    def test_a_later_cleanup_verifies_every_object_again(self):
        # Skipping the second check is only for this request's own objects.
        with mock.patch(
            "studio_platform.scratch_retention.remove_manifest",
            side_effect=OSError("disk busy"),
        ):
            result = self.upload()
        self.assertEqual(result["status"], "ready")
        self.assertEqual(self.ops("get"), 0)
        receipt = self.service.journal.get("owner", result["id"])
        self.assertEqual(receipt["scratch_cleanup"]["phase"], "pending")
        self.service.reconcile("owner", result["id"])
        receipt = self.service.journal.get("owner", result["id"])
        self.assertEqual(receipt["scratch_cleanup"]["phase"], "complete")
        self.assertEqual((self.ops("head"), self.ops("get")), (8, 4))


if __name__ == "__main__":
    unittest.main()
