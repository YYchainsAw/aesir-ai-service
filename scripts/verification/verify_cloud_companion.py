"""Smoke-test a committed Alice build against the site's LLM, without touching live saves.

python -m scripts.verification.verify_cloud_companion --host baota-server --output <new folder>
Run the UE bridge probe with the two environment variables in client.json.
Create a STOP file there to end the isolated session early. No API keys are copied.
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
from pathlib import Path
import select
import shlex
import socket
import subprocess
import sys
import tarfile
import tempfile
import time
from urllib.parse import urlencode
from urllib.request import Request, build_opener, ProxyHandler
from uuid import uuid4


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def http(base, path, body=None):
    request = Request(base + path, data=json.dumps(body).encode() if body else None,
                      headers={"Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(request, timeout=12) as response:
        return json.load(response)


def sample(base, player, save):
    """Bind an independent run. Avoid replaying a prior result or consuming the UE run."""
    root = base + "/v1/scoped/"
    scope = dict(save_id=save, companion_id="companion.alice")
    path = "context?" + urlencode(scope)
    ctx = http(root, path)
    if ctx["scope"] != dict(scope, player_id=player, game_id="aesir"):
        raise RuntimeError("Refusing to bind outside the disposable test account")
    if ctx["run_id"] is not None:
        raise RuntimeError("Refusing to take over an existing run")
    run = str(uuid4())
    http(root, "runs/bind", dict(protocol_version="0.4", request_id=str(uuid4()),
                                 save_id=save, run_id=run, expected_run_id=None,
                                 expected_control_revision=ctx["control_revision"],
                                 service_instance_id=ctx["service_instance_id"]))
    ctx = http(root, path)
    if ctx["run_id"] != run:
        raise RuntimeError("Incorrect scoped run")
    request_id = str(uuid4())
    payload = dict(scope, protocol_version="0.4", request_id=request_id, run_id=run,
                   service_instance_id=ctx["service_instance_id"], run_binding_id=ctx["run_binding_id"],
                   memory_epoch=ctx["memory_epoch"], text="过桥前，你最担心什么？",
                   timing=dict(capture_age_ms=0, request_age_ms=0,
                               max_snapshot_age_ms=8000, max_request_age_ms=8000))
    start = time.monotonic()
    reply = http(root, "companion/chat", payload)
    if reply["request_id"] != request_id or reply["run_id"] != run or reply["scope"] != ctx["scope"]:
        raise RuntimeError("Incorrect scoped response")
    return dict(source=reply["source"], chars=len(reply["reply_text"].strip()),
                elapsed_ms=round(1000 * (time.monotonic() - start)))


def summary(work, saves):
    """Report only synthetic probe activity. No dialogue, secrets or identities."""
    clients = dict(zip(saves, ("api", "ue"), strict=True))
    result = {}
    for directory, fields in (
        ("DIALOGUE_SIGNALS_DIR", ("source", "fallback_reason")),
        ("AGENT_STEPS_DIR", ("observability_source", "action", "directive_action_type", "degraded")),
    ):
        rows = []
        for file in sorted((work / directory).rglob("*.jsonl")):
            for raw in file.read_bytes().splitlines():
                try:
                    row = json.loads(raw)
                except ValueError:
                    continue  # writer still flushing
                client = clients.get(row.get("save_id"))
                if not client:
                    continue
                if directory == "AGENT_STEPS_DIR" and row.get("action") == "none":
                    # An exploration chat can speak without issuing a directive.
                    if "CHITCHAT_DIALOGUE" not in row.get("reason_codes", []):
                        continue
                rows.append(dict(client=client, **{field: row.get(field) for field in fields}))
        result[directory] = rows
    return result


def remote():
    """Run via SSH stdin. The browser-facing service and its data are never modified."""
    from dotenv import dotenv_values

    options = json.loads(sys.stdin.buffer.readline())
    settings = dotenv_values(".env")
    if settings.get("AESIR_COMPANION_BACKEND") != "llm" or not settings.get("LLM_API_KEY"):
        raise RuntimeError("LLM not configured")
    env = {"PATH": os.environ["PATH"], "PYTHONUTF8": "1", "PYTHON_DOTENV_DISABLED": "1"}
    for key in ("AESIR_PARSER_BACKEND", "AESIR_INTENT_BACKEND", "AESIR_TACTICAL_POLICY",
                "LLM_API_KEY", "LLM_BASE_URL", "LLM_MODEL", "LLM_TIMEOUT_SECONDS", "LLM_THINKING_MODE"):
        if settings.get(key):
            env[key] = settings[key]
    env.update(AESIR_SCOPE_IDENTITY_BACKEND="development", AESIR_SCOPE_DEV_PLAYER_ID=options["player"],
               AESIR_SCOPE_DEV_SAVE_IDS=json.dumps(options["saves"]), AESIR_COORDINATION_BACKEND="memory",
               AESIR_SCOPE_STORAGE_BACKEND="json", AESIR_COMPANION_BACKEND="llm")
    with tempfile.TemporaryDirectory(prefix="alice-live-") as temp:
        work = Path(temp)
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(sys.stdin.buffer.readline()))) as archive:
            archive.extractall(work, filter="data")
        for key in ("DIALOGUE_SIGNALS_DIR", "AGENT_STEPS_DIR", "RECEIPTS_DIR", "REQUEST_TRACES_DIR",
                    "MEMORY_ROOT", "RELATIONSHIP_ROOT", "EVENT_SIGNALS_DIR"):
            env["AESIR_" + key] = str(work / key)
        port = str(options["port"])
        args = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
                "--port", port, "--no-access-log"]
        with subprocess.Popen(args, env=env, cwd=work, stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL) as proc:
            try:
                limit = time.monotonic() + options["seconds"]
                last = None
                while proc.poll() is None and time.monotonic() < limit:
                    if select.select([sys.stdin.buffer], [], [], 1)[0]:
                        break  # STOP or disconnected client
                    status = summary(work, options["saves"])
                    if status != last:
                        print(json.dumps(status), flush=True)
                        last = status
                if proc.poll() is not None:
                    raise RuntimeError("Isolated worker exited")
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    proc.kill()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", required=True)
    parser.add_argument("--site", default="/www/wwwroot/aesir-ai-service")
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--seconds", type=int, default=1800)
    args = parser.parse_args()
    args.output.mkdir(parents=True)
    root = Path(__file__).resolve().parents[2]
    rev = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=root, text=True).strip()
    archive = subprocess.check_output(["git", "archive", "--format=tar.gz", rev, "app",
                                       "data/games", "data/lore", "data/personas", "data/policy", "data/world"], cwd=root)
    target, local = free_port(), free_port()
    base = f"http://127.0.0.1:{local}"
    saves = [str(uuid4()), str(uuid4())]
    options = dict(port=target, player=str(uuid4()), saves=saves, seconds=args.seconds)
    forward = f"127.0.0.1:{local}:127.0.0.1:{target}"
    runner = "import base64,sys;exec(base64.b64decode(sys.stdin.buffer.readline()));remote()"
    command = f"cd {shlex.quote(args.site)} && exec .venv/bin/python -B -c {shlex.quote(runner)}"
    call = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
            "-o", "ConnectTimeout=10", "-L", forward, "--", args.host, command]
    with (args.output / "signals.jsonl").open("wb") as output, subprocess.Popen(
            call, stdin=subprocess.PIPE, stdout=output,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        try:
            source = Path(__file__).read_bytes().split(b"\nif __name__ ==")[0]
            proc.stdin.write(base64.b64encode(source) + b"\n" + json.dumps(options).encode()
                             + b"\n" + base64.b64encode(archive) + b"\n")
            proc.stdin.flush()
            for _ in range(45):
                if proc.poll() is not None:
                    raise RuntimeError("SSH connection ended prematurely")
                time.sleep(1)
                try:
                    if http(base, "/health")["status"] == "ok":
                        break
                except OSError:
                    continue
            else:
                raise TimeoutError("Cloud probe startup timed out")
            result = sample(base, options["player"], saves[0])
            report = json.dumps(dict(commit=rev, **result))
            (args.output / "sample.json").write_text(report, encoding="utf-8")
            print(report, flush=True)
            if result["source"] != "llm" or not result["chars"]:
                raise RuntimeError("A real LLM response was not observed")
            config = dict(AESIR_NPC_SAVE_ID=saves[1], AESIR_NPC_BASE_URL=base)
            (args.output / "client.json").write_text(json.dumps(config), encoding="utf-8")
            while proc.poll() is None and not (args.output / "STOP").exists():
                time.sleep(1)
        finally:
            # Never leave a stale loopback port available for a later test.
            (args.output / "client.json").unlink(missing_ok=True)
            proc.stdin.close()
            try:
                proc.wait(timeout=20)
            except subprocess.TimeoutExpired:
                proc.kill()
                raise
    return proc.returncode


if __name__ == "__main__":
    raise SystemExit(main())
