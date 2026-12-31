#!/usr/bin/env python3
"""PLE harness entry point: a WebSocket server speaking serve protocol v1.

The evaluator opens one connection per task, sends the task message, and
executes the requests this server sends back (see docs/protocol.md in the
competition kit). The agent loop lives in agent.py; model access in model.py.
"""

import asyncio
import json
import os

import websockets

from agent import Agent


async def session(ws):
    try:
        task = json.loads(await ws.recv())
    except Exception:
        return
    if task.get("type") != "task":
        return
    await Agent(ws, task).run()


async def main():
    port = int(os.environ["PORT"])
    async with websockets.serve(
        session, "0.0.0.0", port, max_size=16 * 2**20, ping_interval=None
    ):
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
