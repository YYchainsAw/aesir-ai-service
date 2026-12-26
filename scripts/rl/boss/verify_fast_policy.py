"""Compare a shipped WindowsFast helper to pinned CPU PPO policies over loopback.

Run from the AI repository with the Boss inference dependencies installed:
python -m scripts.rl.boss.verify_fast_policy BOSS_POLICY_DIR --exe-sha256 EXE_PIN
    --manifest-sha256 MANIFEST_PIN [--episode UE_EPISODE.json ...] [--report report.json]

For the frozen release replace BOTH hashes with --ue-project UE_ROOT to
verify the complete folder against windows_fast.lock.json and Build.cs first.
Pass UE_ROOT/ThirdParty/BossPolicy/WindowsFast before staging, then repeat
with Windows/AesirWarden/Binaries/Win64/BossPolicy from the final build.
No training or external network service is involved.
"""
from __future__ import annotations

import argparse
from collections import Counter
from contextlib import contextmanager
from hashlib import sha256
from http.client import HTTPConnection
import json
import math
from pathlib import Path
import re
import socket
import subprocess
import time

from rl.boss.contract import (
    ACTION_COUNT, FEATURE_NAMES, SCHEMA_VERSION, make_action_mask, make_observation,
)
from rl.boss.inference import BossPolicyRuntime, UNREAL_ACTION_NAMES
from rl.boss.inference_app import PROTOCOL_VERSION
from rl.boss.release import DEFAULT_STYLE, POLICY_STYLES, default_model_path
from scripts.rl.boss.release_entry import file_sha256


def inventory_digest(bundle: Path, count: int) -> str:
    """Cover the onedir dependencies and license files as well as the embedded actors."""
    files = {}
    for path in bundle.rglob("*"):
        if path.is_symlink() or not path.resolve().is_relative_to(bundle):
            raise ValueError(f"linked release entry: {path.name}")
        if path.is_file():
            files[path.relative_to(bundle).as_posix()] = path
            if len(files) > count:
                raise ValueError("unexpected extra files in WindowsFast bundle")
    if len(files) != count:
        raise ValueError(f"incomplete WindowsFast bundle: expected {count}, found {len(files)} files")
    hashes = {key: file_sha256(path) for key, path in files.items()}
    return sha256(json.dumps(hashes, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def check_candidate(bundle: Path, project: Path, lock: dict) -> None:
    """Fail before running any helper if the selected revision has drifted."""
    build = (project / "Source/AesirWarden/AesirWarden.Build.cs").read_text(encoding="utf-8-sig")
    for name, key in (("EXE", "exe_sha256"), ("MANIFEST", "manifest_sha256")):
        pattern = rf'^\s*PrivateDefinitions\.Add\("AESIR_BOSS_FAST_{name}=\\"([a-f0-9]+)\\""\);'
        if re.findall(pattern, build, re.MULTILINE) != [lock[key]]:
            raise ValueError(f"unexpected Build.cs WindowsFast {name} pin")
    if inventory_digest(bundle, lock["file_count"]) != lock["inventory_sha256"]:
        raise ValueError("WindowsFast file inventory mismatch")
    manifest = json.loads((bundle / "release-manifest.json").read_text(encoding="utf-8"))
    for key in ("source_commit", "source_manifest_sha256", "actor_runtime"):
        if manifest.get(key) != lock[key]:
            raise ValueError(f"unexpected actor provenance: {key}")
    if file_sha256(project / "Scripts/Boss/fast_policy.py") != manifest["runtime_source_sha256"]:
        raise ValueError("UE actor runtime source mismatch")


def mask_probes():
    """Exercise every 9-bit pattern, including both locked states and reserved ID 6."""
    for bits in range(1 << ACTION_COUNT):
        # Vary health across probes while exhausting the raw nine-bit mask.
        features = [0.3 if bits & 1 else 0.9, 1, 0.17, 0.9, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0.2, 0, 0, 0.5]
        yield features + [(bits >> i) & 1 for i in range(ACTION_COUNT)]


def episode_probes(path: Path, policies):
    data = json.loads(path.read_text(encoding="utf-8-sig"))
    if (data.get("observation_schema_version") != SCHEMA_VERSION
            or data.get("observation_feature_names") != list(FEATURE_NAMES)
            or not isinstance(data.get("decisions"), list)):
        raise ValueError(f"{path.name}: expected a schema-v4 UE episode in contract order")
    rows = data["decisions"]
    observations = [list(make_observation(row["observation"])) for row in rows]
    summary = data["episode"]
    source = summary["policy_source"]
    if source not in {"ReinforcementLearning", "BehaviorTree", "Fallback"} or summary["decision_count"] != len(rows):
        raise ValueError(f"{path.name}: unknown policy or truncated decisions")
    style = summary.get("style_id")
    # A failure before the first decision creates an empty RL segment and a
    # separate fallback episode. Account for both without claiming a replay.
    if not rows and (source != "ReinforcementLearning" or summary.get("result") != "Aborted"):
        raise ValueError(f"{path.name}: unexpected empty episode")
    if rows and source == "ReinforcementLearning":
        if style not in policies or summary["policy_identifier"] != policies[style].model_id:
            raise ValueError(f"{path.name}: unexpected episode model")
        for i, (row, obs) in enumerate(zip(rows, observations)):
            # UE can turn an out-of-range area attack into an approach. Compare
            # the original suggestion, not an action later substituted by UE.
            action = policies[style].decide(obs).action
            if (action is None or type(row.get("model_action_id")) is not int
                    or row["model_action_id"] != action or row.get("model_action") != UNREAL_ACTION_NAMES[action]):
                raise ValueError(f"{path.name}: model replay mismatch at decision {i}")
    return observations, {
        "sha256": file_sha256(path), "observations": len(rows), "source": source,
        "style": style, "result": summary.get("result"), "replayed_actions": len(rows) if source == "ReinforcementLearning" else 0,
    }


def request(port: int, body: dict | None = None):
    conn = HTTPConnection("127.0.0.1", port, timeout=2)
    try:
        if body is None:
            conn.request("GET", "/health")
        else:
            conn.request("POST", "/v1/boss/policy/decide", json.dumps(body, allow_nan=False),
                         {"Content-Type": "application/json"})
        response = conn.getresponse()
        raw = response.read()
        if response.status != 200:
            raise ValueError(f"unexpected HTTP {response.status}")
        return json.loads(raw)
    finally:
        conn.close()


@contextmanager
def running_helper(exe: Path):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        if port < 1024 or port == 8012:
            raise RuntimeError("no suitable ephemeral port")
    start = time.perf_counter()
    with subprocess.Popen(
        [str(exe), "--host", "127.0.0.1", "--port", str(port)], cwd=exe.parent,
        stdout=subprocess.DEVNULL, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ) as process:
        try:
            while True:
                if process.poll() is not None:
                    raise RuntimeError(f"helper exited with code {process.returncode}")
                if time.perf_counter() - start > 20:
                    raise TimeoutError("helper failed to start")
                try:
                    health = request(port)
                    break
                except OSError:
                    time.sleep(0.05)
            yield port, health, time.perf_counter() - start
            if process.poll() is not None:
                raise RuntimeError("helper exited during verification")
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()


def check_health(health, models):
    if (health.get("status") != "ok" or health.get("service") != "aesir-boss-policy-service"
            or health.get("protocol_version") != PROTOCOL_VERSION
            or set(health.get("styles", {})) != set(POLICY_STYLES)):
        raise ValueError("unexpected health or style catalogue")
    for style, meta in models.items():
        expected = dict(meta, loaded=True, style_id=style)
        if (health["styles"][style] != expected or
                (style == DEFAULT_STYLE and not expected.items() <= health.items())):
            raise ValueError(f"{style}: runtime identity mismatch")


def check_response(reply, query, meta, action):
    """Match both model identity and the raw action, before any UE tactical override."""
    legal = make_action_mask(query["observation"], allow_locked_placeholder=False)
    if (action is None and any(legal)) or (action is not None and not (0 <= action < ACTION_COUNT and legal[action])):
        raise ValueError("reference policy violates the action mask")
    expected = {k: query[k] for k in ("request_id", "sequence", "protocol_version", "schema_version")}
    expected.update({k: meta[k] for k in ("release_id", "model_id", "model_sha256")})
    expected.update(
        style_id=query.get("style_id", DEFAULT_STYLE),
        actionable=action is not None,
        action_id=int(action) if action is not None else None,
        action_name=UNREAL_ACTION_NAMES[action] if action is not None else None,
        reason="state_locked" if action is None else "policy_selected",
    )
    for key, value in expected.items():
        if key not in reply or type(reply[key]) is not type(value) or reply[key] != value:
            raise ValueError(f"{query['request_id']}: unexpected {key}, expected {value!r}, got {reply.get(key)!r}")
    elapsed = reply.get("inference_milliseconds")
    if type(elapsed) not in (int, float) or not math.isfinite(elapsed) or elapsed < 0:
        raise ValueError("invalid inference timing")


def verify(bundle: Path, exe_pin: str, manifest_pin: str, episodes: list[Path]):
    exe = bundle / "aesir-boss-policy.exe"
    manifest_file = bundle / "release-manifest.json"
    for file, pin in ((exe, exe_pin), (manifest_file, manifest_pin)):
        if file_sha256(file) != pin.lower():
            raise ValueError(f"pin mismatch: {file.name}")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    models = {}
    policies = {}
    for style in POLICY_STYLES:
        policy = BossPolicyRuntime(default_model_path(style), style_id=style)
        policy.load()  # validates ZIP, selection, training manifest and model spaces
        models[style] = policy.provenance
        policies[style] = policy
    if manifest.get("styles") != models or manifest.get("model") != models[DEFAULT_STYLE]:
        raise ValueError("shipping manifest disagrees with the reference archive")

    probes = list(mask_probes())
    report = {
        "exe_sha256": exe_pin.lower(), "manifest_sha256": manifest_pin.lower(),
        "source_commit": manifest["source_commit"], "models": models,
        "mask_patterns": len(probes), "episodes": [], "styles": {},
    }
    for path in episodes:
        rows, evidence = episode_probes(path, policies)
        probes.extend(rows)
        report["episodes"].append(evidence)
    with running_helper(exe) as (port, health, startup):
        check_health(health, models)
        report.update(port=port, startup_seconds=startup)
        for style, policy in policies.items():
            actions, elapsed = [], []
            for index, obs in enumerate(probes):
                action = policy.decide(obs).action
                query = dict(request_id=f"{style}-{index}", sequence=index, observation=obs,
                             protocol_version=PROTOCOL_VERSION, schema_version=SCHEMA_VERSION, style_id=style)
                for _ in range(2):
                    start = time.perf_counter()
                    reply = request(port, query)
                    elapsed.append(1000 * (time.perf_counter() - start))
                    check_response(reply, query, models[style], action)
                actions.append(reply["action_name"] or "state_locked")
            report["styles"][style] = {
                "requests": len(elapsed), "matched_probes": len(actions),
                "action_counts": dict(Counter(actions)),
                "ordered_actions_sha256": sha256(json.dumps(actions).encode()).hexdigest(),
                "http_p95_ms": sorted(elapsed)[math.ceil(len(elapsed) * 0.95) - 1],
            }
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("bundle", type=Path)
    parser.add_argument("--exe-sha256")
    parser.add_argument("--manifest-sha256")
    parser.add_argument("--ue-project", type=Path, help="Validate the frozen release using the UE project root")
    parser.add_argument("--episode", action="append", default=[], type=Path)
    parser.add_argument("--report", type=Path)
    args = parser.parse_args()
    bundle = args.bundle.resolve(strict=True)
    if args.ue_project:
        if args.exe_sha256 or args.manifest_sha256:
            parser.error("the frozen release does not allow pin overrides")
        lock = json.loads(Path(__file__).with_name("windows_fast.lock.json").read_text(encoding="utf-8"))
        check_candidate(bundle, args.ue_project, lock)
        report = verify(bundle, lock["exe_sha256"], lock["manifest_sha256"], args.episode)
        report["candidate"] = {k: lock[k] for k in (
            "candidate", "inventory_sha256", "file_count", "actor_runtime", "source_manifest_sha256",
        )}
    else:
        if not (args.exe_sha256 and args.manifest_sha256):
            parser.error("provide --ue-project or both --exe-sha256 and --manifest-sha256")
        report = verify(bundle, args.exe_sha256, args.manifest_sha256, args.episode)
    text = json.dumps(report, indent=2)
    if args.report:
        args.report.write_text(text + "\n", encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
