"""Shared post-write readback. This module cannot issue control requests."""

import asyncio

from astrbot.api import logger


async def review_states(client, did, targets, *, expected_model, authorized):
    """Read the batch once. Retry only mismatched reads and never retry writes."""
    async def read(rows):
        try:
            if authorized():
                states = await client.verify_property_states(
                    did, rows, expected_model=expected_model, authorization_guard=authorized,
                )
                if (authorized() and isinstance(states, list) and len(states) == len(rows)
                        and all(x in ("matched", "different", "unavailable") for x in states)):
                    return states
        except Exception as exc:
            logger.debug("[MiHome] 状态复核未完成：%s", type(exc).__name__)
        return ["unavailable"] * len(rows)

    states = await read(targets)
    retry = [i for i, state in enumerate(states) if state == "different"]
    if retry:
        await asyncio.sleep(0.8)
        for i, state in zip(retry, await read([targets[i] for i in retry])):
            states[i] = state
    for (_, _, plan), state in zip(targets, states):
        receipt = getattr(plan, "receipt", None)
        if isinstance(receipt, dict):
            receipt["readback"] = state
    return states
