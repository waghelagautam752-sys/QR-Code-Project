"""Run the Freefall brain on an ephemeral loopback port with no hosted services."""

import asyncio
import sys

from freefall.config import Config
from freefall.server import Hub
from websockets.asyncio.server import serve


async def main():
    cfg = Config(provider="fake:rehearsal", decider="local", stt="fake:search",
                 data_dir=sys.argv[1])
    hub = Hub(cfg)
    async with serve(hub.websocket, "127.0.0.1", 0, max_size=8 << 20, origins=[None]) as server:
        print(server.sockets[0].getsockname()[1], flush=True)
        await asyncio.Future()


if __name__ == "__main__":
    asyncio.run(main())
