"""OpenSSH ProxyCommand transport. Credentials and endpoints arrive through the child environment."""

import asyncio
import base64
import ipaddress
import json
import os
import ssl
import sys


class ProxyFailure(Exception):
    pass


async def _connect_http(reader, writer, host, port, username, password):
    authority = f"[{host}]:{port}" if ":" in host else f"{host}:{port}"
    headers = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
    if username or password:
        if ":" in username:
            raise ProxyFailure("authentication is invalid")
        auth = base64.b64encode(f"{username}:{password}".encode()).decode("ascii")
        headers.append(f"Proxy-Authorization: Basic {auth}")
    writer.write(("\r\n".join(headers) + "\r\n\r\n").encode("ascii"))
    await writer.drain()
    headers = await reader.readuntil(b"\r\n\r\n")
    status = headers.split(b"\r\n", 1)[0].split()
    if len(status) < 2 or status[0] not in (b"HTTP/1.0", b"HTTP/1.1"):
        raise ProxyFailure("invalid CONNECT response")
    if status[1] == b"407":
        raise ProxyFailure("authentication failed")
    if len(status[1]) != 3 or not status[1].isdigit() or status[1][:1] != b"2":
        raise ProxyFailure("CONNECT was refused")


async def _connect_socks5(reader, writer, host, port, username, password):
    method = b"\x02" if username or password else b"\x00"
    writer.write(b"\x05\x01" + method)
    await writer.drain()
    if await reader.readexactly(2) != b"\x05" + method:
        raise ProxyFailure("authentication negotiation failed")
    if method == b"\x02":
        user, secret = username.encode(), password.encode()
        if not 1 <= len(user) <= 255 or not 1 <= len(secret) <= 255:
            raise ProxyFailure("authentication is invalid")
        writer.write(b"\x01" + bytes([len(user)]) + user + bytes([len(secret)]) + secret)
        await writer.drain()
        if await reader.readexactly(2) != b"\x01\x00":
            raise ProxyFailure("authentication failed")

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        domain = host.encode("ascii")
        if not 1 <= len(domain) <= 255:
            raise ProxyFailure("invalid target host") from None
        target = b"\x03" + bytes([len(domain)]) + domain
    else:
        target = (b"\x01" if address.version == 4 else b"\x04") + address.packed
    writer.write(b"\x05\x01\x00" + target + port.to_bytes(2, "big"))
    await writer.drain()
    version, reply, reserved, address_type = await reader.readexactly(4)
    if version != 5 or reply or reserved:
        raise ProxyFailure("CONNECT was refused")
    length = {1: 4, 4: 16}.get(address_type)
    if address_type == 3:
        length = (await reader.readexactly(1))[0]
    if not length:
        raise ProxyFailure("invalid SOCKS5 response")
    await reader.readexactly(length + 2)


class OutputPipe(asyncio.Protocol):
    def __init__(self):
        self.ready = asyncio.Event()
        self.ready.set()
        self.closed = asyncio.get_running_loop().create_future()

    def pause_writing(self):
        self.ready.clear()

    def resume_writing(self):
        self.ready.set()

    def connection_lost(self, _error):
        if not self.closed.done():
            self.closed.set_result(None)
        self.ready.set()


async def _relay(reader, writer):
    loop = asyncio.get_running_loop()
    incoming = asyncio.StreamReader()
    pipe_in, _ = await loop.connect_read_pipe(lambda: asyncio.StreamReaderProtocol(incoming), sys.stdin.buffer)
    try:
        pipe_out, protocol = await loop.connect_write_pipe(OutputPipe, sys.stdout.buffer)

        async def send():
            while block := await incoming.read(65536):
                writer.write(block)
                await writer.drain()
            if writer.can_write_eof():
                writer.write_eof()

        async def receive():
            while not protocol.closed.done() and (block := await reader.read(65536)):
                pipe_out.write(block)
                await protocol.ready.wait()

        sender = asyncio.create_task(send())
        receiver = asyncio.create_task(receive())
        finished = False
        try:
            done, _ = await asyncio.wait((sender, receiver), return_when=asyncio.FIRST_COMPLETED)
            for operation in done:
                operation.result()
            if receiver not in done and writer.can_write_eof():
                await receiver
            finished = True
        finally:
            sender.cancel()
            receiver.cancel()
            if finished:
                pipe_out.close()
                await protocol.closed
            else:
                pipe_out.abort()
            await asyncio.gather(sender, receiver, return_exceptions=True)
    finally:
        pipe_in.close()


async def _run(config):
    scheme = config["scheme"]
    if scheme not in ("http", "https", "socks5"):
        raise ProxyFailure("unsupported protocol")
    tls = ssl.create_default_context(cafile=os.environ.get("GIT_PROXY_SSL_CAINFO") or None) if scheme == "https" else None
    async with asyncio.timeout(config["timeout"]):
        reader, writer = await asyncio.open_connection(config["host"], config["port"], ssl=tls)
        try:
            connect = _connect_socks5 if scheme == "socks5" else _connect_http
            await connect(
                reader, writer, config["target_host"], config["target_port"], config["username"], config["password"],
            )
            await _relay(reader, writer)
        finally:
            writer.close()


def main():
    try:
        asyncio.run(_run(json.loads(os.environ["RELEASE_SENTINEL_SSH_PROXY_CONFIG"])))
    except ProxyFailure as error:
        message = str(error)
    except TimeoutError:
        message = "connection timed out"
    except ssl.SSLCertVerificationError:
        message = "TLS verification failed"
    except (OSError, ValueError, KeyError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
        message = "connection failed"
    else:
        return 0
    print(f"release-sentinel ssh proxy: {message}", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
