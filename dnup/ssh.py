"""SSH transport for the dnup multi-game server."""

from __future__ import annotations

import asyncio
import codecs
import os
import socket
import sys
import threading
from pathlib import Path
from typing import TYPE_CHECKING

import asyncssh

from .render import ALT_SCREEN_OFF, ALT_SCREEN_ON, CLEAR

if TYPE_CHECKING:
    from .cli import Server


def default_host_key_path() -> Path:
    base = Path(os.environ.get("XDG_CONFIG_HOME") or Path.home() / ".config")
    return base / "dnup" / "host_key"


def load_or_create_host_key(path: Path | str | None = None) -> asyncssh.SSHKey:
    key_path = Path(path) if path is not None else default_host_key_path()
    if key_path.exists():
        return asyncssh.read_private_key(str(key_path))
    key_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(key_path.parent, 0o700)
    except OSError:
        pass
    key = asyncssh.generate_private_key("ssh-ed25519")
    key.write_private_key(str(key_path))
    try:
        os.chmod(key_path, 0o600)
    except OSError:
        pass
    print(f"created SSH host key at {key_path}", file=sys.stderr)
    return key


class _DnupSSHServer(asyncssh.SSHServer):
    def begin_auth(self, username: str) -> bool:
        return False


class SSHTransport:
    """Runs an asyncssh server in a background thread and bridges sessions to Server."""

    def __init__(
        self,
        server: Server,
        host: str,
        port: int,
        host_key: asyncssh.SSHKey,
    ):
        self.server = server
        self.host = host
        self.port = port
        self.host_key = host_key
        self._loop: asyncio.AbstractEventLoop | None = None
        self._acceptor: asyncssh.SSHAcceptor | None = None
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self.bound_port: int = port

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run_loop, daemon=True)
        self._thread.start()
        self._ready.wait()
        if self._error is not None:
            raise self._error

    def close(self) -> None:
        loop = self._loop
        if loop is not None and loop.is_running():
            fut = asyncio.run_coroutine_threadsafe(self._shutdown(), loop)
            try:
                fut.result(timeout=3.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if self._thread is not None:
            self._thread.join(timeout=3.0)

    def _run_loop(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        self._loop = loop
        try:
            loop.run_until_complete(self._start_server())
        except BaseException as exc:
            self._error = exc
            self._ready.set()
            loop.close()
            return
        self._ready.set()
        try:
            loop.run_forever()
        finally:
            pending = asyncio.all_tasks(loop)
            for task in pending:
                task.cancel()
            if pending:
                loop.run_until_complete(asyncio.gather(*pending, return_exceptions=True))
            loop.close()

    async def _start_server(self) -> None:
        self._acceptor = await asyncssh.create_server(
            _DnupSSHServer,
            self.host,
            self.port,
            server_host_keys=[self.host_key],
            process_factory=self._handle_process,
            line_editor=True,
            keepalive_interval=30,
            keepalive_count_max=3,
        )
        if self._acceptor.sockets:
            self.bound_port = self._acceptor.sockets[0].getsockname()[1]

    async def _shutdown(self) -> None:
        if self._acceptor is not None:
            self._acceptor.close()
            await self._acceptor.wait_closed()
            self._acceptor = None

    async def _handle_process(self, process: asyncssh.SSHServerProcess[str]) -> None:
        if process.command is not None:
            process.stderr.write("dnup only supports interactive ssh sessions\n")
            process.exit(1)
            return

        loop = asyncio.get_running_loop()
        peer = process.get_extra_info("peername") or ("?", 0)
        addr = (str(peer[0]), int(peer[1])) if len(peer) >= 2 else ("?", 0)
        ssh_user = (process.get_extra_info("username") or "").strip()
        use_alt_screen = process.get_terminal_type() is not None and "bot" not in ssh_user.lower()
        if use_alt_screen:
            try:
                process.stdout.write(ALT_SCREEN_ON + CLEAR)
                await process.stdout.drain()
            except (asyncssh.Error, OSError):
                return

        app_sock, bridge_sock = socket.socketpair()
        bridge_sock.setblocking(False)
        self.server.add_connection(app_sock, addr, default_name=ssh_user)

        async def ssh_to_sock() -> bool:
            try:
                while True:
                    try:
                        line = await process.stdin.readline()
                    except asyncssh.TerminalSizeChanged:
                        continue
                    if not line:
                        try:
                            bridge_sock.shutdown(socket.SHUT_WR)
                        except OSError:
                            pass
                        return False
                    await loop.sock_sendall(bridge_sock, line.encode("utf-8"))
            except (asyncssh.BreakReceived, asyncssh.Error, OSError, asyncio.CancelledError):
                return True

        async def sock_to_ssh() -> None:
            decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
            try:
                while True:
                    data = await loop.sock_recv(bridge_sock, 4096)
                    if not data:
                        tail = decoder.decode(b"", final=True)
                        if tail:
                            process.stdout.write(tail)
                            await process.stdout.drain()
                        return
                    text = decoder.decode(data)
                    if text:
                        process.stdout.write(text)
                        await process.stdout.drain()
            except (asyncssh.Error, OSError, asyncio.CancelledError):
                return

        t_in = asyncio.create_task(ssh_to_sock())
        t_out = asyncio.create_task(sock_to_ssh())
        try:
            done, pending = await asyncio.wait({t_in, t_out}, return_when=asyncio.FIRST_COMPLETED)
            if t_in in done and not t_in.cancelled() and not t_in.result() and t_out in pending:
                # Clean stdin EOF: half-closed write side, wait briefly for remaining output.
                try:
                    await asyncio.wait_for(t_out, timeout=1.0)
                except (TimeoutError, asyncio.CancelledError):
                    t_out.cancel()
                    await asyncio.gather(t_out, return_exceptions=True)
            else:
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            try:
                bridge_sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                bridge_sock.close()
            except OSError:
                pass
            if use_alt_screen and not process.is_closing():
                try:
                    process.stdout.write(ALT_SCREEN_OFF)
                    await process.stdout.drain()
                except (asyncssh.Error, OSError):
                    pass
            if not process.is_closing():
                process.exit(0)
