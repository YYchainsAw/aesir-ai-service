"""Scoped NPC endpoints for the UE client."""

from fastapi import APIRouter

from . import combat, context, dialogue, memory, recovery, requests, speech

router = APIRouter(prefix="/v1/scoped", tags=["scoped-v0.4"])
router.include_router(context.router)
router.include_router(dialogue.router)
router.include_router(speech.router)
router.include_router(combat.router)
router.include_router(memory.router)
router.include_router(requests.router)
router.include_router(recovery.router)
