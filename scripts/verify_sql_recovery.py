"""Run a disposable MySQL 8.4 + Redis + HTTP recovery drill, never a configured instance.

python -m scripts.verify_sql_recovery --mysqld PATH --redis-server PATH
Use local test binaries. All state lives under a new temporary directory. Only
test-generated secrets are used. The JSON report contains no credentials or text.
"""
import argparse
from contextlib import contextmanager
from http.client import HTTPConnection
import json
import os
from pathlib import Path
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
def databases(work, mysqld, redis_server):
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
    repo = Path(__file__).resolve().parents[1]
    args = [sys.executable, "-m", "uvicorn", "app.main:app", "--host", "127.0.0.1",
            "--port", str(address), "--no-access-log"]
    with local_process(args, repo, env={**os.environ, **options}) as proc:
        ready(proc, lambda: http(address, "/health"))
        yield address


def exercise(redis_version):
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
        http(addr, forbidden, token, status=403)
        bound = bind(addr, token)
        request_id = str(uuid4())
        body = dict(bound, protocol_version="0.5", request_id=request_id, text="Hello Alice",
                    timing=dict(capture_age_ms=0, request_age_ms=0,
                                max_snapshot_age_ms=30000, max_request_age_ms=30000))
        http(addr, submit, token, body, status=202)
        for _ in range(100):
            polled = check(addr, bound)
            if polled["state"] == "completed":
                break
            if polled["state"] not in ("running", "queued"):
                raise RuntimeError(f"poll ended with {polled['state']}")
            time.sleep(.05)
        else:
            raise RuntimeError("async response timed out")
        result = polled["result"]
        before = snapshot()
        assert before.state == "complete" and before.confirmed_version is not None
        assert http(addr, submit, token, body) == result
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
    version = db.engine.dialect.server_version_info
    reset_database()
    return {"mysql": ".".join(map(str, version)), "redis": redis_version, "chat": "mock",
            "development_cross_save": 403, "bearer_missing_or_revoked": 401, "bearer_cross_save": 403,
            "same_save_other_player": 404, "stale_binding": 409, "request_id": request_id,
            "restored_original_chat": True, "confirmed_version": before.confirmed_version,
            "fact_replay_duplicate": True, "unchanged_state_version": after["state_version"]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mysqld", type=Path, required=True)
    parser.add_argument("--redis-server", type=Path, required=True)
    args = parser.parse_args()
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
        with databases(work, args.mysqld.resolve(), args.redis_server.resolve()) as version:
            print(json.dumps(exercise(version), indent=2))


if __name__ == "__main__":
    main()
