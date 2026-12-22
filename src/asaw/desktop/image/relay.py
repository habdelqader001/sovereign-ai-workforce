"""Joins the desktop's loopback ports to Unix sockets in a shared folder. The container has no network interface, so
these sockets are the only way in (the two controllers) and, when a run may reach web sites, the only way out (the
proxy on the host that lets listed sites through). Nothing here decides anything: it only copies bytes."""
import asyncio
import os
import sys


async def pump(reader, writer):
    try:
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.CancelledError):
        pass
    finally:
        writer.close()


def joined(open_other):
    async def serve(reader, writer):
        try:
            other_reader, other_writer = await open_other()
        except OSError:
            writer.close()
            return
        await asyncio.gather(pump(reader, other_writer), pump(other_reader, writer))
    return serve


async def main(given, folder):
    servers = []
    for name, port in (("computer", 8000), ("browser", 8001)):
        path = os.path.join(folder, name + ".sock")
        servers.append(await asyncio.start_unix_server(joined(lambda p=port: asyncio.open_connection("127.0.0.1", p)), path))
        os.chmod(path, 0o600)
    if os.path.exists(os.path.join(given, "egress.sock")):
        out = os.path.join(given, "egress.sock")
        servers.append(await asyncio.start_server(joined(lambda: asyncio.open_unix_connection(out)), "127.0.0.1", 3128))
    await asyncio.gather(*(s.serve_forever() for s in servers))


asyncio.run(main(sys.argv[1], sys.argv[2]))
