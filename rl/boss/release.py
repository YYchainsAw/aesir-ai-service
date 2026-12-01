"""Verify the reviewed frozen releases before deserializing model archives.

The descriptor is part of the trusted application release. Sidecars beside a
model cannot nominate their own replacement hash. Model archives can contain
Python serialized objects, so only pinned releases are ever loaded.
"""

from hashlib import sha256
import json
from pathlib import Path
import sys
from typing import Literal, get_args

from rl.boss.contract import ACTION_COUNT, BossAction, FEATURE_NAMES, SCHEMA_VERSION
from rl.boss.rewards import REWARD_REVISION
from rl.boss.sim import SIMULATION_REVISION

PolicyStyle = Literal["balanced", "aggressive", "defensive"]
DEFAULT_STYLE: PolicyStyle = "balanced"
POLICY_STYLES = get_args(PolicyStyle)
ARTIFACT_FILE_KEYS = ("model_file", "selection_file", "training_file")


def release_descriptor_path() -> Path:
    return Path(__file__).with_name("deployment.json")


def load_release_descriptor() -> dict[str, object]:
    descriptor = _read_object(release_descriptor_path())
    _validate_descriptor(descriptor)
    return descriptor


def _validate_descriptor(descriptor: dict[str, object]) -> None:
    expected = {
        "schema_version": SCHEMA_VERSION,
        "simulation_revision": SIMULATION_REVISION,
        "reward_revision": REWARD_REVISION,
    }
    if any(descriptor.get(key) != value for key, value in expected.items()):
        raise ValueError("frozen release descriptor does not match the runtime contract")
    for key in ("model_sha256", "selection_sha256", "training_sha256"):
        digest = descriptor.get(key)
        if (not isinstance(digest, str) or len(digest) != 64
                or any(character not in "0123456789abcdef" for character in digest)):
            raise ValueError(f"invalid frozen release digest: {key}")
    for key in ARTIFACT_FILE_KEYS:
        name = descriptor.get(key)
        if (not isinstance(name, str) or not name or name in {".", ".."}
                or Path(name).name != name or any(character in name for character in "/\\:")):
            raise ValueError(f"invalid frozen release filename: {key}")
    for key in ("release_id", "model_id"):
        identity = descriptor.get(key)
        if not isinstance(identity, str) or not identity.strip():
            raise ValueError("frozen release identity is missing")
    if type(descriptor.get("source_seed")) is not int:
        raise ValueError("invalid frozen release source seed")


def load_style_descriptors() -> dict[PolicyStyle, dict[str, object]]:
    balanced = load_release_descriptor()
    extras = balanced.get("styles", {})
    if not isinstance(extras, dict) or extras.keys() - set(POLICY_STYLES[1:]):
        raise ValueError("invalid frozen release style archive")
    descriptors: dict[PolicyStyle, dict[str, object]] = {DEFAULT_STYLE: balanced}
    for style_id in POLICY_STYLES[1:]:
        if style_id not in extras:
            continue
        descriptor = extras[style_id]
        if not isinstance(descriptor, dict):
            raise ValueError(f"invalid frozen release style: {style_id}")
        _validate_descriptor(descriptor)
        descriptors[style_id] = descriptor
    filenames = [str(descriptor[key]).casefold()
                 for descriptor in descriptors.values() for key in ARTIFACT_FILE_KEYS]
    model_ids = {str(descriptor["model_id"]).casefold() for descriptor in descriptors.values()}
    if len(set(filenames)) != len(filenames) or len(model_ids) != len(descriptors):
        raise ValueError("frozen release styles must have distinct filenames and model IDs")
    return descriptors


def _style_descriptor(style_id: PolicyStyle) -> dict[str, object]:
    if style_id == DEFAULT_STYLE:
        return load_release_descriptor()
    try:
        return load_style_descriptors()[style_id]
    except KeyError as exc:
        raise ValueError(f"frozen release style is not configured: {style_id}") from exc


def default_model_path(style_id: PolicyStyle = DEFAULT_STYLE) -> Path:
    model_file = str(_style_descriptor(style_id)["model_file"])
    relative = Path("models") / "rl" / "boss" / "deployment" / model_file
    if getattr(sys, "frozen", False):
        roots = [Path(sys.executable).resolve().parent]
        if getattr(sys, "_MEIPASS", None):
            roots.append(Path(sys._MEIPASS))
        return next((root / relative for root in roots if (root / relative).is_file()),
                    roots[0] / relative)
    return Path(__file__).resolve().parents[2] / relative


def _read_object(path: Path) -> dict[str, object]:
    try:
        value = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read frozen release material: {path.name}") from exc
    if not isinstance(value, dict):
        raise ValueError(f"frozen release material is not an object: {path.name}")
    return value


def _verify_hash(path: Path, expected: str) -> None:
    if not path.is_file():
        raise FileNotFoundError(f"frozen release material is missing: {path.name}")
    actual = sha256(path.read_bytes()).hexdigest()
    if actual != expected:
        raise ValueError(f"frozen release SHA256 mismatch: {path.name}")


def validate_frozen_artifact(
    model_path: Path, style_id: PolicyStyle = DEFAULT_STYLE,
) -> dict[str, object]:
    """Return provenance only after checking pinned bytes and semantic contracts."""
    descriptor = _style_descriptor(style_id)
    if model_path.name != descriptor["model_file"]:
        raise ValueError("model filename is not the reviewed frozen release")
    _verify_hash(model_path, str(descriptor["model_sha256"]))
    selection_path = model_path.with_name(str(descriptor["selection_file"]))
    training_path = model_path.with_name(str(descriptor["training_file"]))
    _verify_hash(selection_path, str(descriptor["selection_sha256"]))
    _verify_hash(training_path, str(descriptor["training_sha256"]))
    selection = _read_object(selection_path)
    training = _read_object(training_path)
    for material in (selection, training):
        for key in ("schema_version", "simulation_revision", "reward_revision"):
            if material.get(key) != descriptor[key]:
                raise ValueError(f"frozen release {key} mismatch")
    if selection.get("artifact_type") != "frozen_boss_policy":
        raise ValueError("selection material is not a frozen policy")
    if selection.get("sha256") != descriptor["model_sha256"]:
        raise ValueError("selection model digest differs from the trusted release")
    if (selection.get("style_id", DEFAULT_STYLE) != style_id
            or training.get("reward_style", DEFAULT_STYLE) != style_id):
        raise ValueError("frozen release policy style mismatch")
    if (selection.get("source_seed") != descriptor["source_seed"]
            or training.get("seed") != descriptor["source_seed"]):
        raise ValueError("frozen release source seed mismatch")
    source_model = str(selection.get("source_model", "")).replace("\\", "/")
    training_model = str(training.get("model", "")).replace("\\", "/")
    if not source_model or source_model != training_model:
        raise ValueError("training and selection source models differ")
    if training.get("feature_names") != list(FEATURE_NAMES):
        raise ValueError("frozen release ordered observation features mismatch")
    if training.get("actions") != {action.name: int(action) for action in BossAction}:
        raise ValueError("frozen release action mapping mismatch")
    return {
        "source_seed": descriptor["source_seed"],
        "source_model": source_model,
        "training_total_timesteps": training.get("total_timesteps"),
        "training_episode_seed_strategy": training.get("episode_seed_strategy"),
        "release_id": descriptor["release_id"],
        "model_id": descriptor["model_id"],
        "model_sha256": descriptor["model_sha256"],
        "selection_sha256": descriptor["selection_sha256"],
        "training_sha256": descriptor["training_sha256"],
        "schema_version": SCHEMA_VERSION,
        "simulation_revision": SIMULATION_REVISION,
        "reward_revision": REWARD_REVISION,
        "observation_dimension": len(FEATURE_NAMES),
        "action_count": ACTION_COUNT,
    }
