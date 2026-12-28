"""Run a disposable MySQL 8.4 + Redis + HTTP recovery drill, never a configured instance.

python -m scripts.verification.verify_sql_recovery --mysqld PATH --redis-server PATH [--restore]
Use local test binaries. All state lives under a new temporary directory. Only
test-generated database and player credentials are used. The JSON report contains no credentials or text.
Add --ue-editor PATH --ue-project PATH for the in-game bridge drill, optionally
with --live-llm to send its test prompts to the LLM configured in .env.
--restore additionally runs mysqldump and mysql from the supplied server's bin
directory and boots a worker against a fresh database and an empty Redis index.
"""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlencode
from uuid import uuid4


def port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


@contextmanager
def local_process(args, work, *, env=None):
    with subprocess.Popen(args, cwd=work, env=env, stdout=subprocess.DEVNULL,
                          stderr=subprocess.DEVNULL,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)) as proc:
        try:
            yield proc
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=8)
                except subprocess.TimeoutExpired:
                    proc.kill()


def ready(proc, probe):
    limit = time.monotonic() + 35
    while proc.poll() is None and time.monotonic() < limit:
        try:
            if probe():
                return
        except (ConnectionError, OSError):
            pass
        time.sleep(0.1)
    raise RuntimeError(f"{Path(proc.args[0]).name} did not become ready, exit={proc.poll()}")


@contextmanager
def databases(work, mysqld, redis_server, *, provision_clone=False):
    import pymysql
    import redis

    mysql_port = port()
    password = secrets.token_hex(24)
    init = work / "init.sql"
    init.write_text(
        f"ALTER USER 'root'@'localhost' IDENTIFIED BY '{secrets.token_hex(24)}';\n"
        "CREATE DATABASE alice_test CHARACTER SET utf8mb4;\n"
        f"CREATE USER 'probe'@'127.0.0.1' IDENTIFIED BY '{password}';\n"
        "GRANT ALL PRIVILEGES ON alice_test.* TO 'probe'@'127.0.0.1';\n", encoding="ascii")
    if provision_clone:
        with init.open("a", encoding="ascii") as statements:
            statements.write("CREATE DATABASE alice_restored CHARACTER SET utf8mb4;\n"
                             "GRANT ALL PRIVILEGES ON alice_restored.* TO 'probe'@'127.0.0.1';\n")
        (work / "client.cnf").write_text(
            f"[client]\nprotocol=tcp\nhost=127.0.0.1\nport={mysql_port}\nuser=probe\npassword={password}\n",
            encoding="ascii")
    args = [str(mysqld), "--no-defaults", f"--basedir={mysqld.parent.parent}",
            f"--datadir={work / 'db'}", "--mysqlx=OFF", "--secure-file-priv=NULL",
            "--innodb-buffer-pool-size=64M", "--skip-log-bin"]
    subprocess.run([*args, "--initialize-insecure"], cwd=work, timeout=60, check=True,
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    server = [*args, "--bind-address=127.0.0.1", f"--port={mysql_port}", f"--init-file={init}"]

    # Windows mysqld normally forks a monitored child. Own the server process
    # directly so cleanup also works on exceptions and releases the temp files.
    if os.name == "nt":
        server.append("--no-monitor")

    def connected():
        try:
            with pymysql.connect(host="127.0.0.1", port=mysql_port, user="probe", password=password,
                                 database="alice_test", connect_timeout=2) as db:
                return db.open
        except pymysql.OperationalError:
            return False

    with local_process(server, work) as mysql:
        ready(mysql, connected)
        redis_port, secret = port(), secrets.token_hex(24)
        conf = work / "redis.conf"
        conf.write_text(f'bind 127.0.0.1\nport {redis_port}\nrequirepass {secret}\nsave ""\n', encoding="ascii")
        with local_process([str(redis_server), str(conf)], work) as cache:
            url = f"redis://:{secret}@127.0.0.1:{redis_port}/0?protocol=2"
            client = redis.Redis.from_url(url, socket_connect_timeout=1, socket_timeout=2)
            ready(cache, client.ping)
            os.environ.update(AESIR_SCOPE_DATABASE_URL=f"mysql+pymysql://probe:{password}@127.0.0.1:{mysql_port}/alice_test",
                              AESIR_COORDINATION_REDIS_URL=url)
            yield client.info("server")["redis_version"]


def restore_to_empty(work, mysql_bin):
    """Only use the credentials created in databases(), never client login profiles."""
    suffix = ".exe" if os.name == "nt" else ""
    flags = [f"--defaults-file={work / 'client.cnf'}", "--no-login-paths"]
    dump = work / "backup.sql"
    opts = dict(cwd=work, timeout=60, check=True, stderr=subprocess.DEVNULL,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    with dump.open("xb") as out:
        subprocess.run([str(mysql_bin / ("mysqldump" + suffix)), *flags, "--single-transaction",
                        "--no-tablespaces", "--set-gtid-purged=OFF", "--hex-blob", "alice_test"],
                       stdout=out, **opts)
    start = time.monotonic()
    with dump.open("rb") as source:
        subprocess.run([str(mysql_bin / ("mysql" + suffix)), *flags, "alice_restored"],
                       stdin=source, stdout=subprocess.DEVNULL, **opts)
    return dict(restore_sql_ms=round(1000 * (time.monotonic() - start)), backup_bytes=dump.stat().st_size)


def http(address, path, token=None, body=None, *, status=200):
    conn = HTTPConnection("127.0.0.1", address, timeout=10)
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    try:
        conn.request("POST" if body is not None else "GET", path,
                     json.dumps(body) if body is not None else None, headers)
        response = conn.getresponse()
        data = response.read()
        if response.status != status:
            raise RuntimeError(f"{path.partition('?')[0]} expected {status}, got {response.status}")
        return json.loads(data)
    finally:
        conn.close()


@contextmanager
def service(**options):
    address = port()
    repo = Path(__file__).resolve().parents[2]
    args = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
            "--port", str(address), "--no-access-log"]
    with local_process(args, repo, env={**os.environ, **options}) as proc:
        ready(proc, lambda: http(address, "/health"))
        yield address


def exercise(redis_version, *, restore=None):
    from app.persistence import auth
    from app.persistence.database import database_for_initialization, reset_database
    from app.persistence.journal import operations
    from sqlalchemy import select

    db = database_for_initialization()
    db.initialize_schema()
    reset_database(db)
    player, other, save = uuid4(), uuid4(), uuid4()
    for identity in (player, other):
        auth.register_player("aesir", identity)
        auth.grant_save("aesir", identity, save)
    token = auth.issue_token("aesir", player, permissions=("npc:use", "memory:reset"))
    unrelated = auth.issue_token("aesir", other)
    revoked = auth.issue_token("aesir", player)
    auth.revoke_token(auth.token_id(revoked))
    expired = auth.issue_token("aesir", player, ttl_seconds=0.01)
    scope = dict(save_id=str(save), companion_id="companion.alice")
    run = str(uuid4())
    root = "/v1/scoped/"
    context = root + "context?" + urlencode(scope)
    forbidden = context.replace(str(save), str(uuid4()))
    state = root + "sync/state?" + urlencode(scope)
    submit = root + "companion/chat"

    def bind(address, bearer):
        ctx = http(address, context, bearer)
        http(address, root + "runs/bind", bearer, dict(
            protocol_version="0.4", request_id=str(uuid4()), save_id=str(save), run_id=run,
            expected_control_revision=ctx["control_revision"], expected_run_id=ctx["run_id"],
            service_instance_id=ctx["service_instance_id"]))
        bound = http(address, context, bearer)
        return {**scope, **{k: bound[k] for k in ("service_instance_id", "run_id", "run_binding_id", "memory_epoch")}}

    def check(address, bound, bearer=token, status=200):
        query = urlencode({**bound, "operation": "chat"})
        return http(address, root + "requests/" + request_id + "?" + query, bearer, status=status)

    def chat(address, bound, bearer):
        body = dict(bound, protocol_version="0.5", request_id=request_id, text="Hello Alice",
                    timing=dict(capture_age_ms=0, request_age_ms=0,
                                max_snapshot_age_ms=30000, max_request_age_ms=30000))
        http(address, submit, bearer, body, status=202)
        for _ in range(100):
            polled = check(address, bound, bearer)
            if polled["state"] == "completed":
                return body, polled["result"]
            if polled["state"] not in ("running", "queued"):
                raise RuntimeError(f"poll ended with {polled['state']}")
            time.sleep(.05)
        raise RuntimeError("async response timed out")

    def snapshot():
        with db.engine.connect() as conn:
            return conn.execute(select(operations.c.state, operations.c.confirmed_version)
                                .where(operations.c.request_id == request_id)).one()

    with service(AESIR_SCOPE_IDENTITY_BACKEND="development", AESIR_SCOPE_DEV_PLAYER_ID=str(uuid4()),
                 AESIR_SCOPE_DEV_SAVE_IDS=json.dumps([str(save)])) as addr:
        http(addr, context)
        http(addr, forbidden, status=403)
    with service() as addr:
        http(addr, context, status=401)
        http(addr, context, revoked, status=401)
        http(addr, context, expired, status=401)
        http(addr, forbidden, token, status=403)
        bound = bind(addr, token)
        request_id = str(uuid4())
        body, result = chat(addr, bound, token)
        assert result["scope"]["player_id"] == str(player)
        before = snapshot()
        assert before.state == "complete" and before.confirmed_version is not None
        assert http(addr, submit, token, body) == result
        http(addr, submit, token, dict(body, text="Changed payload"), status=409)
        assert snapshot() == before
        sync = http(addr, state, token)
        item = dict(origin_run_id=run, origin_memory_epoch=bound["memory_epoch"], source="ue",
                    event=dict(event_id=str(uuid4()), event_type="gift_given", occurred_at="2026-10-22T00:00:00Z",
                               sequence=1, details={"item_name": "test"}))
        batch = dict(scope, protocol_version="0.4", request_id=str(uuid4()), facts=[item],
                     save_generation=sync["save_generation"], expected_state_version=sync["state_version"])
        ack = http(addr, root + "sync/facts", token, batch)
        assert not ack["acknowledgements"][0]["duplicate"]
        after = http(addr, state, token)
    with service() as addr:
        check(addr, bound, status=409)
        new = bind(addr, token)
        assert new["service_instance_id"] != bound["service_instance_id"]
        assert new["run_binding_id"] != bound["run_binding_id"]
        assert new["memory_epoch"] == bound["memory_epoch"] and new["run_id"] == run
        recovered = check(addr, new)
        assert recovered["state"] == "completed" and recovered["result"] == result
        assert snapshot() == before
        check(addr, bind(addr, unrelated), unrelated, status=404)
        assert http(addr, state, unrelated)["save_generation"] != sync["save_generation"]
        duplicate = http(addr, root + "sync/facts", token, batch)
        assert duplicate["acknowledgements"][0] == dict(ack["acknowledgements"][0], duplicate=True)
        assert http(addr, state, token) == after
        auth.grant_save("aesir", player, save, active=False)
        check(addr, new, status=403)
        auth.grant_save("aesir", player, save)
        assert check(addr, new)["result"] == result
    recovery = {}
    if restore:
        recovery = restore()
        start = time.monotonic()
        mysql = os.environ["AESIR_SCOPE_DATABASE_URL"].rsplit("/", 1)[0]
        redis = os.environ["AESIR_COORDINATION_REDIS_URL"].rsplit("/", 1)[0]
        with service(AESIR_SCOPE_DATABASE_URL=mysql + "/alice_restored",
                     AESIR_COORDINATION_REDIS_URL=redis + "/1?protocol=2") as addr:
            check(addr, new, status=409)
            restored = bind(addr, token)
            assert check(addr, restored)["result"] == result
            assert http(addr, state, token) == after
            recovery.update(restore_boot_and_read_ms=round(1000 * (time.monotonic() - start)),
                            restored_from_backup=True, restored_version=after["state_version"])
            peer = bind(addr, unrelated)
            check(addr, peer, unrelated, status=404)
            # Same save, run, companion and request ID. Only the player differs.
            _, other_result = chat(addr, peer, unrelated)
            assert other_result["scope"]["player_id"] == str(other)
            assert check(addr, restored)["result"] == result
            assert http(addr, state, token) == after
            assert snapshot() == before  # The original DB still has exactly one such ID.
            recovery.update(same_id_distinct_players=True)
    version = db.engine.dialect.server_version_info
    reset_database()
    return {"mysql": ".".join(map(str, version)), "redis": redis_version, "chat": "mock",
            "development_cross_save": 403, "bearer_missing_or_revoked": 401, "bearer_expired": 401,
            "bearer_cross_save": 403, "save_grant_revoked": 403, "changed_payload": 409,
            "same_save_other_player": 404, "stale_binding": 409, "request_id": request_id,
            "restored_original_chat": True, "confirmed_version": before.confirmed_version,
            "fact_replay_duplicate": True, "unchanged_state_version": after["state_version"], **recovery}


def validate_bridge(log, completed, *, live):
    """Correlate player replies (not heartbeats) with the durable journal."""
    for marker in ("COMPANION_CHAT_SMOKE_PASS", "BRIDGE_RECOVERY_PASS", "BRIDGE_SMOKE_PASS"):
        if marker not in log:
            raise RuntimeError(f"missing UE check: {marker}")
    requests = re.findall(r"Companion scoped response: request=([\da-fA-F-]+) .*origin=player_command", log)
    if len(set(requests)) != 3 or len(requests) != 3 or not set(requests) <= completed:
        raise RuntimeError("expected three distinct confirmed player requests")
    if live and not re.search(r"Companion chat reply: source=llm chars=[1-9]\d* action=none", log):
        raise RuntimeError("no live LLM reply from the UE dialogue")
    return {"confirmed_player_requests": len(requests), "fresh_binding_after_retry": True,
            "live_llm_verified": live}


def exercise_bridge(work, editor, project, *, live):
    from app.persistence import auth
    from app.persistence.database import database_for_initialization, reset_database
    from app.persistence.journal import operations
    from sqlalchemy import select

    options = {}
    if live:
        from dotenv import dotenv_values
        settings = dotenv_values(Path(__file__).resolve().parents[2] / ".env")
        if settings.get("AESIR_COMPANION_BACKEND") != "llm" or not settings.get("LLM_API_KEY"):
            raise RuntimeError("live LLM is not configured")
        options = {k: settings[k] for k in ("AESIR_COMPANION_BACKEND", "LLM_API_KEY", "LLM_BASE_URL",
                   "LLM_MODEL", "LLM_TIMEOUT_SECONDS", "LLM_THINKING_MODE") if settings.get(k)}

    db = database_for_initialization()
    reset_database(db)
    try:
        player, save = uuid4(), uuid4()
        auth.register_player("aesir", player)
        auth.grant_save("aesir", player, save)
        # Neither service secrets nor the developer's usual save should reach this process.
        client = {k: v for k, v in os.environ.items() if not k.startswith(("AESIR_", "LLM_"))}
        log = work / "bridge.log"
        with service(**options) as address:
            client.update(AESIR_NPC_BASE_URL=f"http://127.0.0.1:{address}",
                          AESIR_NPC_SAVE_ID=str(save), AESIR_NPC_BEARER_TOKEN=auth.issue_token("aesir", player))
            args = [str(editor.resolve()), str(project.resolve()), "/Game/Main", "-game", "-unattended",
                    "-DisablePython", "-NoSplash", "-nop4", "-nosound", "-RenderOffscreen", "-windowed",
                    "-ForceRes", "-ResX=1280", "-ResY=720", f"-UserDir={work / 'client'}", f"-AbsLog={log}",
                    "-ExecCmds=t.IdleWhenNotForeground 0,t.MaxFPS 60,r.ScreenPercentage 50,Aesir.Bridge.Smoke",
                    "-AesirBossPolicy=BT",
                    "-AesirLiveChatProbe", "-AesirBridgeRetryProbe", "-AesirRecoveryProbe"]
            subprocess.run(args, env=client, timeout=900, check=True, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        with db.engine.connect() as conn:
            completed = set(conn.scalars(select(operations.c.request_id).where(
                operations.c.state == "complete", operations.c.confirmed_version.is_not(None))))
        return validate_bridge(log.read_text(encoding="utf-8", errors="replace"), completed, live=live)
    finally:
        reset_database()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", type=Path, required=True)
    parser.add_argument("--redis-server", type=Path, required=True)
    parser.add_argument("--restore", action="store_true", help="Restore the test dump to an empty database.")
    parser.add_argument("--ue-editor", type=Path, help="Also run the UE bridge recovery test via UnrealEditor-Cmd.exe.")
    parser.add_argument("--ue-project", type=Path, help="AesirWarden.uproject with a compiled Development Editor.")
    parser.add_argument("--live-llm", action="store_true", help="Send the UE test prompts to the LLM configured in .env.")
    args = parser.parse_args()
    if bool(args.ue_editor) != bool(args.ue_project) or (args.live_llm and not args.ue_editor):
        parser.error("the UE probe requires both --ue-editor and --ue-project")
    if not __debug__:
        parser.error("run without -O to enable assertions")
    for key in list(os.environ):
        if key.startswith(("AESIR_", "LLM_")):
            del os.environ[key]
    with tempfile.TemporaryDirectory(prefix="alice-drill-") as temp:
        work = Path(temp)
        os.environ.update(PYTHON_DOTENV_DISABLED="1", AESIR_SCOPE_IDENTITY_BACKEND="bearer",
                          AESIR_SCOPE_STORAGE_BACKEND="sql", AESIR_COORDINATION_BACKEND="redis",
                          AESIR_COMPANION_BACKEND="mock")
        for name in ("DIALOGUE_SIGNALS_DIR", "REQUEST_TRACES_DIR", "MEMORY_ROOT",
                     "AGENT_STEPS_DIR", "EVENT_SIGNALS_DIR", "RECEIPTS_DIR", "RELATIONSHIP_ROOT"):
            os.environ["AESIR_" + name] = str(work / name)
        mysqld = args.mysqld.resolve()
        with databases(work, mysqld, args.redis_server.resolve(), provision_clone=args.restore) as version:
            restore = (lambda: restore_to_empty(work, mysqld.parent)) if args.restore else None
            report = exercise(version, restore=restore)
            if args.ue_editor:
                report["bridge"] = exercise_bridge(work, args.ue_editor, args.ue_project, live=args.live_llm)
            print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
