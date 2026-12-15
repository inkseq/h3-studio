"""Build this commit's staging release on this Linux/WSL machine, without GitHub Actions.

A fallback for when GitHub Actions cannot run. `build` runs the build steps of
the `frontend` and `containers` jobs in `.github/workflows/ci.yml`, then asks the
publication tools themselves (with a recording S3 client) which objects they
would write and saves that list as `local-release/<sha12>/plan.json`.

Nothing here holds AWS credentials. The operator gets one short-lived
pre-signed URL per listed object, `upload` sends the files, and the operator
then sends the fixed staging SSM document (LOCAL-RELEASE.md has the steps).
Staging only: a locally built commit is never promoted to production.

    python tools/local_release.py build --baseline STAGING_PLATFORM_COMMIT [--retained DIR]
    python tools/local_release.py upload local-release/<sha12>/plan.json URLS.json
"""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "tools")]
import ci_changes  # noqa: E402
import local_ci  # noqa: E402

# A candidate names the GitHub run that built it. No run built this one.
LOCAL_RUN_ID, LOCAL_RUN_ATTEMPT = 1, 1
BINDING = ROOT / "deploy/dstack/native-retention.json"
# The pre-signed URLs must be signed with these two headers (S3 parameters
# IfNoneMatch="*" and ServerSideEncryption="AES256"), as the publication tools send them.
UPLOAD_REGION = "ap-southeast-1"
UPLOAD_HEADERS = {"If-None-Match": "*", "x-amz-server-side-encryption": "AES256"}
IMAGE_CHECK = (
    "import studio_platform.postgres_dispatch, studio_platform.dstack_controller, "
    "studio_platform.dstack_factory, studio_platform.telemetry; import importlib.metadata as m; "
    'assert m.version("opentelemetry-sdk")=="1.45.0"'
)
HARDENED = ["docker", "run", "--rm", "--network", "none", "--read-only", "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true"]


def sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def selections():
    """The profile:mode list of the containers job, so the two cannot drift."""
    text = (ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8")
    found = list(dict.fromkeys(re.findall(r"--migration-selection (\S+:\w+)", text)))
    if not found:
        raise SystemExit("no --migration-selection in ci.yml")
    return found


def retained(source, out):
    """Copy the two reviewed native source objects after checking size and SHA-256."""
    binding = json.loads(BINDING.read_text(encoding="utf-8"))
    target = out / "retained-migration"
    target.mkdir()
    for name, item in binding["objects"].items():
        path = Path(source) / name
        if not path.is_file() or path.stat().st_size != item["size"] or sha256(path) != item["sha256"]:
            raise SystemExit(f"{name} in {source} is not the object bound in {BINDING.name}")
        shutil.copyfile(path, target / name)
    return target, binding


def frontend_steps(sha, python, out):
    web, npm, dist = "inkseq-web", local_ci.npm_path(), str(out / "web-dist")
    return [
        ([python, "tools/sync_web_source.py", "--verify-snapshot"], None),
        ([npm, "ci", "--ignore-scripts"], web),
        ([npm, "run", "build", "--", "--base", "/", "--outDir", dist], web),
        ([python, "tools/build_frontend_release.py", sha, dist, str(out / "frontend-release")], None),
        ([python, "tools/check_frontend_bundle.py", sha, str(out / "frontend-release")], None),
    ]


def platform_steps(sha, python, out, native, binding):
    label = ["--label", f"org.opencontainers.image.revision={sha}"]
    platform, dispatch, dstack = (f"inkseq-{name}:{sha}" for name in ("platform", "dispatch", "dstack"))
    check = f"type=bind,source={ROOT}/tools/check_platform_container.py,target=/check_platform_container.py,readonly"
    package = [python, "tools/build_platform_release.py", sha, str(out / "platform-release"),
               "--migration-destination", str(out / "migration-release")]
    for selection in selections():
        package += ["--migration-selection", selection]
    package += ["--retain-native-sources-directory", str(native),
                "--retain-native-sources-commit", binding["commit"],
                "--retain-native-sources-index-sha256", binding["index_sha256"],
                "--retain-native-sources-from-git"]
    return [
        (["docker", "buildx", "build", "--load", "--platform", "linux/amd64", "--provenance=false",
          "-f", "Dockerfile.platform", "-t", platform, *label, "."], None),
        ([*HARDENED, "--memory", "1g", "--cpus", "2",
          "--tmpfs", "/data:size=268435456,uid=10001,gid=10001,mode=0700", "--tmpfs", "/tmp:size=134217728,mode=1777",
          "--mount", check, platform, "python", "/check_platform_container.py"], None),
        ([python, "tools/fetch_chisel.py", "--cache", ".build-cache", "--cache-only"], None),
        (["docker", "build", "--build-arg", f"PLATFORM_IMAGE={platform}", "-f", "Dockerfile.dispatch",
          *label, "-t", dispatch, "."], None),
        ([*HARDENED, "--tmpfs", "/tmp:size=134217728,mode=1777", "--memory", "1g", "--cpus", "2",
          dispatch, "python", "-c", IMAGE_CHECK], None),
        (["docker", "build", "--build-arg", f"SOURCE_COMMIT={sha}", "-f", "deploy/dstack/Dockerfile.server-vast",
          *label, "-t", dstack, "."], None),
        ([python, "-m", "unittest", "deploy.dstack.test_native_vast_safety", "-v"], None),
        ([*HARDENED, "--memory", "512m", "--cpus", "1",
          "--mount", f"type=bind,source={ROOT}/deploy/dstack,target=/checks,readonly",
          "--entrypoint", "/root/.local/share/uv/tools/dstack/bin/python", dstack,
          "-B", "/checks/test_native_runpod_safety.py", "--installed-root",
          "/root/.local/share/uv/tools/dstack/lib/python3.11/site-packages", "-v"], None),
        (package, None),
        ([python, "tools/check_platform_bundle.py", sha, str(out / "platform-release")], None),
    ]


class Recorder:
    """Stands in for the S3 client: notes each object instead of sending it."""

    def __init__(self, out):
        self.out, self.objects = out, []

    def put_object(self, *, Bucket, Key, Body, **_):
        if isinstance(Body, bytes):
            path = self.out / "objects" / Key.replace("/", "__")
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(Body)
        else:
            path = Path(Body.name)
        self.objects.append({"bucket": Bucket, "key": Key, "file": str(path),
                             "size": path.stat().st_size, "sha256": sha256(path)})


def publication_plan(sha, kind, out):
    """What the publication jobs would write, in their order: bundles, then the candidate."""
    from tools import publish_aws_release, publish_frontend_release, publish_staging_candidate
    recorder = Recorder(out)
    paths = {"frontend": str(out / "frontend-release")}
    if kind == "platform":
        paths.update(platform=str(out / "platform-release"), migration=str(out / "migration-release"))
        real = publish_aws_release.boto3.client
        publish_aws_release.boto3.client = lambda *_, **__: recorder
        try:
            publish_aws_release.publish(sha, paths["platform"])
        finally:
            publish_aws_release.boto3.client = real
        publish_aws_release.publish_migration(sha, paths["migration"], api=recorder)
    publish_frontend_release.publish(sha, paths["frontend"], client=recorder)
    candidate = publish_staging_candidate.build(sha, kind, LOCAL_RUN_ID, LOCAL_RUN_ATTEMPT, **paths)
    publish_staging_candidate.publish(candidate, api=recorder)
    return {"commit": sha, "kind": kind, "candidate": candidate, "objects": recorder.objects,
            "built": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}


def release_kind(baseline, sha):
    """CI's rule for a push to main: platform changes since the platform that
    staging runs make a platform candidate, otherwise frontend changes a frontend one."""
    chosen = ci_changes.classify(ci_changes.git_changes(ROOT, baseline, sha))
    if chosen["containers"]:
        return "platform"
    if chosen["frontend"]:
        return "frontend"
    raise SystemExit(f"nothing to release: no platform or frontend change since {baseline[:12]}")


def build(baseline, native_source):
    sha = local_ci.git("rev-parse", "HEAD")
    if local_ci.git("status", "--porcelain"):
        raise SystemExit("commit everything first: a release is one exact commit")
    problem = local_ci.receipt_problem(sha)
    if problem:
        raise SystemExit(f"{problem}: run tools/local_ci.sh for {sha[:12]} first")
    kind = release_kind(baseline, sha)
    out = ROOT / "local-release" / sha[:12]
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    steps = frontend_steps(sha, sys.executable, out)
    if kind == "platform":
        if not native_source:
            raise SystemExit("a platform release needs --retained DIR (see LOCAL-RELEASE.md)")
        steps += platform_steps(sha, sys.executable, out, *retained(native_source, out))
    with (out / "build.log").open("w", encoding="utf-8") as log:
        for command, cwd in steps:
            print("$ " + " ".join(command)[:150], flush=True)
            log.write("$ " + " ".join(command) + "\n")
            log.flush()
            done = subprocess.run(command, cwd=ROOT / cwd if cwd else ROOT, env=local_ci.base_env(),
                                  stdout=log, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL)
            if done.returncode:
                raise SystemExit(f"step failed (exit {done.returncode}); see {out / 'build.log'}")
    plan = publication_plan(sha, kind, out)
    (out / "plan.json").write_text(json.dumps(plan, indent=1) + "\n", encoding="utf-8")
    total = sum(item["size"] for item in plan["objects"])
    print(f"built {kind} release {sha[:12]}: {len(plan['objects'])} objects, {total / 1e6:.0f} MB; "
          f"plan {out / 'plan.json'}")
    return 0


def upload(plan_file, urls_file):
    """PUT planned files to pre-signed URLs, in plan order (so the candidate goes last).

    URLs signed in one request share everything but the path and the signature:
        {"query": "<their query string without X-Amz-Signature>",
         "signatures": {"<object key>": "<X-Amz-Signature>", ...}}
    Only objects that have a signature are sent, so large files can go in
    parallel batches. Every PUT is create-only: S3 refuses an existing object.
    """
    plan = json.loads(Path(plan_file).read_text(encoding="utf-8"))
    signed = json.loads(Path(urls_file).read_text(encoding="utf-8"))
    unknown = set(signed["signatures"]) - {item["key"] for item in plan["objects"]}
    if unknown or not signed["signatures"]:
        raise SystemExit(f"signatures must name planned objects; not in the plan: {sorted(unknown)}")
    for item in plan["objects"]:
        signature = signed["signatures"].get(item["key"])
        if signature is None:
            continue
        if not re.fullmatch(r"[0-9a-f]{64}", signature) or "X-Amz-Signature" in signed["query"]:
            raise SystemExit(f"{item['key']}: not a bare SigV4 signature and shared query")
        if sha256(item["file"]) != item["sha256"]:
            raise SystemExit(f"{item['key']}: file changed since the plan was written")
        url = (f"https://{item['bucket']}.s3.{UPLOAD_REGION}.amazonaws.com/{item['key']}"
               f"?{signed['query']}&X-Amz-Signature={signature}")
        command = ["curl", "--fail", "--silent", "--show-error", "--request", "PUT", "--upload-file", item["file"]]
        for name, value in UPLOAD_HEADERS.items():
            command += ["--header", f"{name}: {value}"]
        done = subprocess.run([*command, url], capture_output=True, text=True)
        if done.returncode:
            # Never echo the URL or curl's output: the URL is a short-lived credential.
            # curl exit 22 is an HTTP error: 412 the object exists, 403 the URL expired.
            raise SystemExit(f"{item['key']}: upload failed (curl exit {done.returncode})")
        print(f"uploaded {item['key']} ({item['size']} bytes)", flush=True)
    return 0


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    builder = commands.add_parser("build")
    builder.add_argument("--baseline", required=True, help="platform commit staging runs now (release-state.json current)")
    builder.add_argument("--retained", help="directory holding the two bound native source objects")
    uploader = commands.add_parser("upload")
    uploader.add_argument("plan")
    uploader.add_argument("urls")
    args = parser.parse_args(argv)
    return build(args.baseline, args.retained) if args.command == "build" else upload(args.plan, args.urls)


if __name__ == "__main__":
    raise SystemExit(main())
