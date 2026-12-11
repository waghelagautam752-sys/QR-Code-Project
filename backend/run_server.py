"""Local FastAPI server runner for Envision (uses uvicorn if installed, else asyncio + h11 ASGI)."""

import asyncio
import os
from pathlib import Path
import sys
from urllib.parse import unquote

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))


async def _handle_http_client(reader: asyncio.StreamReader, writer: asyncio.StreamWriter, app) -> None:
    import h11

    conn = h11.Connection(h11.SERVER)
    peer = writer.get_extra_info("peername")
    client_addr = (peer[0], peer[1]) if peer else ("127.0.0.1", 0)

    try:
        while True:
            event = conn.next_event()
            if event is h11.NEED_DATA:
                data = await reader.read(65536)
                if not data:
                    break
                conn.receive_data(data)
                continue

            if isinstance(event, h11.Request):
                body_chunks: list[bytes] = []
                while True:
                    ev = conn.next_event()
                    if ev is h11.NEED_DATA:
                        data = await reader.read(65536)
                        if not data:
                            break
                        conn.receive_data(data)
                    elif isinstance(ev, h11.Data):
                        body_chunks.append(bytes(ev.data))
                    elif isinstance(ev, h11.EndOfMessage):
                        break

                raw_target = event.target.decode("ascii", errors="replace")
                path, _, query = raw_target.partition("?")
                scope = {
                    "type": "http",
                    "asgi": {"version": "3.0", "spec_version": "2.3"},
                    "http_version": event.http_version.decode("ascii"),
                    "method": event.method.decode("ascii"),
                    "scheme": "http",
                    "path": unquote(path),
                    "raw_path": path.encode("ascii"),
                    "query_string": query.encode("ascii"),
                    "headers": [(bytes(k).lower(), bytes(v)) for k, v in event.headers],
                    "client": client_addr,
                    "server": ("127.0.0.1", 8000),
                }

                req_body = b"".join(body_chunks)
                body_sent = False

                async def receive():
                    nonlocal body_sent
                    if not body_sent:
                        body_sent = True
                        return {"type": "http.request", "body": req_body, "more_body": False}
                    return {"type": "http.disconnect"}

                async def send(message):
                    if message["type"] == "http.response.start":
                        headers = [
                            (k if isinstance(k, bytes) else k.encode("latin-1"),
                             v if isinstance(v, bytes) else v.encode("latin-1"))
                            for k, v in message.get("headers", [])
                        ]
                        res = h11.Response(status_code=message["status"], headers=headers)
                        writer.write(conn.send(res))
                    elif message["type"] == "http.response.body":
                        chunk = message.get("body", b"")
                        if chunk:
                            writer.write(conn.send(h11.Data(data=chunk)))
                        if not message.get("more_body", False):
                            writer.write(conn.send(h11.EndOfMessage()))
                            await writer.drain()

                await app(scope, receive, send)

                if conn.our_state is h11.MUST_CLOSE:
                    break
                conn.start_next_cycle()
            elif isinstance(event, h11.ConnectionClosed):
                break
    except Exception:
        pass
    finally:
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:
            pass


async def _serve_h11(app, host: str = "127.0.0.1", port: int = 8000) -> None:
    server = await asyncio.start_server(
        lambda r, w: _handle_http_client(r, w, app),
        host,
        port,
    )
    print(f"Envision FastAPI server running at http://{host}:{port}", flush=True)
    async with server:
        await server.serve_forever()


def main() -> None:
    host = os.getenv("HOST", "127.0.0.1")
    port = int(os.getenv("PORT", "8000"))
    try:
        import uvicorn  # type: ignore

        uvicorn.run(
            "backend.app.main:app",
            host=host,
            port=port,
            reload=False,
            proxy_headers=True,
            forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"),
        )
    except ImportError:
        from backend.app.main import app

        asyncio.run(_serve_h11(app, host=host, port=port))


if __name__ == "__main__":
    main()
