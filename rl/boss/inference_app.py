"""Standalone FastAPI app for frozen Boss policy inference."""

from collections.abc import Mapping
from contextlib import asynccontextmanager
from math import isfinite
from typing import Literal

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, field_validator

from rl.boss.contract import OBSERVATION_DIM, SCHEMA_VERSION
from rl.boss.inference import (
    UNREAL_ACTION_NAMES,
    BossPolicyRuntime,
    load_policy_archive,
    runtime_metadata,
)
from rl.boss.release import DEFAULT_STYLE, PolicyStyle

PROTOCOL_VERSION = "1.0"


class BossPolicyRequest(BaseModel):
    model_config = ConfigDict(allow_inf_nan=False)

    protocol_version: Literal["1.0"] = PROTOCOL_VERSION
    request_id: str = Field(min_length=1, max_length=128)
    schema_version: Literal[4] = SCHEMA_VERSION
    sequence: int = Field(ge=0, strict=True)
    observation: list[float]
    style_id: PolicyStyle = DEFAULT_STYLE

    @field_validator("observation")
    @classmethod
    def validate_observation(cls, values: list[float]) -> list[float]:
        if len(values) != OBSERVATION_DIM:
            raise ValueError(
                f"schema v{SCHEMA_VERSION} requires {OBSERVATION_DIM} values"
            )
        if any(not isfinite(value) or value < 0.0 or value > 1.0 for value in values):
            raise ValueError("observation values must be within [0, 1]")
        return values


class BossPolicyResponse(BaseModel):
    protocol_version: Literal["1.0"] = PROTOCOL_VERSION
    request_id: str
    schema_version: Literal[4] = SCHEMA_VERSION
    sequence: int
    style_id: PolicyStyle
    model_id: str
    model_sha256: str
    release_id: str
    actionable: bool
    action_id: int | None = Field(default=None, ge=0, le=8)
    action_name: str | None = None
    reason: str
    inference_milliseconds: float = Field(ge=0.0)


def create_app(
    runtime: BossPolicyRuntime | Mapping[PolicyStyle, BossPolicyRuntime] | None = None,
) -> FastAPI:
    if runtime is None:
        archive = load_policy_archive()
    elif isinstance(runtime, Mapping):
        archive = dict(runtime)
    else:
        archive = {DEFAULT_STYLE: runtime}
    if DEFAULT_STYLE not in archive or any(style_id != policy.style_id for style_id, policy in archive.items()):
        raise ValueError("Boss policy archive must contain balanced and match runtime styles")

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        for policy in archive.values():
            policy.load()
        yield

    app = FastAPI(
        title="Aesir Boss Policy Service",
        version=PROTOCOL_VERSION,
        description="Frozen high-level Boss policy inference. GAS remains authoritative.",
        lifespan=lifespan,
    )

    @app.exception_handler(RequestValidationError)
    async def validation_error(_request, exc: RequestValidationError):
        # Raw non-finite inputs cannot be echoed through a JSON error response.
        return JSONResponse(status_code=422, content={
            "detail": [{key: error[key] for key in ("type", "loc", "msg")}
                       for error in exc.errors()]
        })

    @app.get("/health", tags=["system"])
    def health() -> dict[str, object]:
        return {
            "status": "ok" if all(policy.is_loaded for policy in archive.values()) else "not_loaded",
            "service": "aesir-boss-policy-service",
            "protocol_version": PROTOCOL_VERSION,
            **runtime_metadata(archive[DEFAULT_STYLE]),
            "styles": {style_id: runtime_metadata(policy) for style_id, policy in archive.items()},
        }

    @app.post(
        "/v1/boss/policy/decide",
        response_model=BossPolicyResponse,
        tags=["boss-policy"],
    )
    def decide(request: BossPolicyRequest) -> BossPolicyResponse:
        policy_runtime = archive.get(request.style_id)
        if policy_runtime is None:
            raise HTTPException(status_code=503, detail=f"policy style is not loaded: {request.style_id}")
        try:
            decision = policy_runtime.decide(request.observation)
        except (FileNotFoundError, RuntimeError, ValueError) as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc

        return BossPolicyResponse(
            request_id=request.request_id,
            sequence=request.sequence,
            style_id=request.style_id,
            model_id=policy_runtime.model_id,
            model_sha256=str(policy_runtime.provenance.get("model_sha256", "")),
            release_id=str(policy_runtime.provenance.get("release_id", "")),
            actionable=decision.actionable,
            action_id=int(decision.action) if decision.action is not None else None,
            action_name=(
                UNREAL_ACTION_NAMES[decision.action]
                if decision.action is not None
                else None
            ),
            reason=decision.reason,
            inference_milliseconds=decision.inference_milliseconds,
        )

    return app


app = create_app()
