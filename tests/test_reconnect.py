import asyncio
import random
import threading
import time
from pathlib import Path

import asyncssh

from dnup import bot
from dnup.cli import Server
from dnup.render import Painter
from dnup.ssh import SSHTransport, load_or_create_host_key


class SSHClient:
    """Synchronous test client talking over a real asyncssh connection."""

    def __init__(
        self,
        loop: asyncio.AbstractEventLoop,
        port: int,
        username: str = "player",
        term_type: str | None = None,
    ):
        self._loop = loop
        self.buf = ""
        self._conn, self._proc = asyncio.run_coroutine_threadsafe(
            self._open(port, username, term_type), loop
        ).result(timeout=5.0)

    @staticmethod
    async def _open(port: int, username: str, term_type: str | None):
        conn = await asyncssh.connect(
            "127.0.0.1", port, username=username, known_hosts=None
        )
        proc = await conn.create_process(term_type=term_type)
        return conn, proc

    def read_until(self, needle: str, timeout: float = 5.0) -> str:
        async def _read():
            deadline = time.monotonic() + timeout
            while needle not in self.buf:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"timed out waiting for {needle!r}; got:\n{self.buf!r}")
                chunk = await asyncio.wait_for(self._proc.stdout.read(4096), timeout=remaining)
                if not chunk:
                    raise EOFError(f"EOF waiting for {needle!r}; got:\n{self.buf!r}")
                self.buf += chunk
            idx = self.buf.index(needle) + len(needle)
            out = self.buf[:idx]
            self.buf = self.buf[idx:]
            return out

        return asyncio.run_coroutine_threadsafe(_read(), self._loop).result(timeout=timeout + 1.0)

    def send(self, text: str) -> None:
        async def _write():
            self._proc.stdin.write(text)

        asyncio.run_coroutine_threadsafe(_write(), self._loop).result(timeout=3.0)

    def expect_eof(self, timeout: float = 5.0) -> str:
        async def _eof():
            deadline = time.monotonic() + timeout
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise TimeoutError(f"expected EOF; got:\n{self.buf!r}")
                chunk = await asyncio.wait_for(self._proc.stdout.read(4096), timeout=remaining)
                if not chunk:
                    break
                self.buf += chunk
            out, self.buf = self.buf, ""
            return out

        return asyncio.run_coroutine_threadsafe(_eof(), self._loop).result(timeout=timeout + 1.0)

    def close(self) -> None:
        async def _close():
            try:
                self._proc.close()
            except Exception:
                pass
            try:
                self._conn.close()
                await asyncio.wait_for(self._conn.wait_closed(), timeout=1.0)
            except Exception:
                pass

        if self._loop.is_running():
            try:
                asyncio.run_coroutine_threadsafe(_close(), self._loop).result(timeout=2.0)
            except Exception:
                pass


class ServerFixture:
    def __init__(self, seed: int = 0):
        self.server = Server(random.Random(seed), Painter(color=False), delay=0.0)
        self.host_key = asyncssh.generate_private_key("ssh-ed25519")
        self.transport = SSHTransport(self.server, "127.0.0.1", 0, self.host_key)
        self.clients: list[SSHClient] = []
        self.error: list[BaseException] = []
        self.thread: threading.Thread | None = None
        self._client_loop: asyncio.AbstractEventLoop | None = None
        self._client_thread: threading.Thread | None = None
        self.port = 0

    def __enter__(self) -> "ServerFixture":
        self._client_loop = asyncio.new_event_loop()
        ready = threading.Event()

        def run_client_loop():
            assert self._client_loop is not None
            asyncio.set_event_loop(self._client_loop)
            ready.set()
            self._client_loop.run_forever()
            self._client_loop.close()

        self._client_thread = threading.Thread(target=run_client_loop, daemon=True)
        self._client_thread.start()
        ready.wait()

        self.transport.start()
        self.port = self.transport.bound_port

        def target():
            try:
                self.server.run()
            except BaseException as exc:
                self.error.append(exc)

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        return self

    def connect(self, username: str = "guest", term_type: str | None = None) -> SSHClient:
        assert self._client_loop is not None
        c = SSHClient(self._client_loop, self.port, username=username, term_type=term_type)
        self.clients.append(c)
        return c

    def login(self, name: str) -> SSHClient:
        c = self.connect(username=name)
        c.read_until(f"name [{name}]: ")
        c.send("\n")
        c.read_until("lobby> ")
        return c

    def __exit__(self, *exc) -> None:
        for c in self.clients:
            c.close()
        self.server.close()
        self.transport.close()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
        if self._client_loop is not None and self._client_loop.is_running():
            self._client_loop.call_soon_threadsafe(self._client_loop.stop)
        if self._client_thread is not None:
            self._client_thread.join(timeout=3.0)
        assert not self.error, f"server raised: {self.error[0]!r}"


def _start_two_player_game(srv: ServerFixture, p1: str = "alice", p2: str = "bob"):
    c1 = srv.login(p1)
    c1.send("new\n")
    c1.read_until("room #")
    c1.read_until("> ")

    c2 = srv.login(p2)
    c2.send("join\n")
    c2.read_until("> ")
    c1.read_until(f"{p2} joined")

    c1.send("start\n")
    return _active_and_waiting(p1, c1, p2, c2)


def _active_and_waiting(
    name1: str, c1: SSHClient, name2: str, c2: SSHClient
) -> tuple[str, SSHClient, str, SSHClient]:
    line = c1.read_until("\n")
    while "round 1:" not in line:
        line = c1.read_until("\n")
    starter = name1 if f"{name1} holds" in line else name2
    if starter == name1:
        c1.read_until("> ")
        c2.read_until(f"{name1} is playing")
        return name1, c1, name2, c2
    c2.read_until("> ")
    c1.read_until(f"{name2} is playing")
    return name2, c2, name1, c1


def test_host_key_persists(tmp_path: Path):
    key_path = tmp_path / "sub" / "host_key"
    k1 = load_or_create_host_key(key_path)
    assert key_path.exists()
    k2 = load_or_create_host_key(key_path)
    assert k1.get_fingerprint() == k2.get_fingerprint()


def test_ssh_pty_line_editor_and_ctrl_c():
    with ServerFixture(seed=0) as srv:
        # PTY mode supports backspace editing and Ctrl-C disconnect.
        c = srv.connect(username="kris", term_type="xterm")
        c.read_until("name [kris]: ")
        c.send("alix\x7fce\r")
        c.read_until("welcome, alice!")
        c.read_until("lobby> ")
        c.send("\x03")
        c.expect_eof()


def test_start_whenever_two_or_three_players():
    with ServerFixture(seed=1) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")

        alice.send("start\n")
        alice.read_until("need at least 2 players")
        alice.read_until("room #1> ")

        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")

        cleo = srv.login("cleo")
        cleo.send("join 1\n")
        cleo.read_until("room #1> ")

        cleo.send("start\n")
        for c in (alice, bob, cleo):
            c.read_until("dnup game #1:")
            c.read_until("round 1:")


def test_multiple_concurrent_games():
    with ServerFixture(seed=2) as srv:
        a_name, a_active, b_name, b_wait = _start_two_player_game(srv, "alice", "bob")

        cleo = srv.login("cleo")
        cleo.send("list\n")
        listing = cleo.read_until("lobby> ")
        assert "#1  in progress:" in listing

        cleo.send("new\n")
        cleo.read_until("room #2> ")

        dex = srv.login("dex")
        dex.send("join 2\n")
        dex.read_until("room #2> ")
        cleo.read_until("dex joined")

        dex.send("start\n")
        c_name, c_active, d_name, d_wait = _active_and_waiting("cleo", cleo, "dex", dex)

        a_active.send("rotate\n")
        b_wait.read_until(f"{a_name} rotates their whole hand")
        b_wait.read_until("> ")

        c_active.send("rotate\n")
        d_wait.read_until(f"{c_name} rotates their whole hand")
        d_wait.read_until("> ")


def test_rematch_after_game_ends():
    with ServerFixture(seed=3) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        alice.send("bot\n")
        alice.read_until("1 bot")
        alice.read_until("room #1> ")
        alice.send("start\n")

        alice.read_until("dnup game #1:")
        room = srv.server.rooms[1]
        assert room.match is not None
        match = room.match
        while True:
            chunk = alice.read_until("> ", timeout=5.0)
            if "room #1>" in chunk:
                assert "winner:" in chunk
                assert "back in game #1" in chunk
                break
            action = bot.choose(match.game, random.Random(0))
            hand = match.game.hands[match.game.active]
            name = type(action).__name__
            if name == "Rotate":
                alice.send("rotate\n")
            elif name == "Take":
                alice.send(f"take {action.label}\n")
            elif name == "Add":
                idx = hand.index(action.card) + 1
                alice.send(f"add {action.label} {idx}\n")
            else:
                idxs = " ".join(str(hand.index(c) + 1) for c in action.cards)
                alice.send(f"play {idxs}\n")

        alice.send("start\n")
        alice.read_until("dnup game #1:")
        alice.read_until("> ")


def test_bots_and_unbot_in_room():
    with ServerFixture(seed=4) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        alice.send("bot\n")
        alice.read_until("1 bot")
        alice.read_until("room #1> ")
        alice.send("bot\n")
        alice.read_until("2 bots")
        alice.read_until("room #1> ")
        alice.send("unbot\n")
        alice.read_until("1 bot")
        alice.read_until("room #1> ")
        alice.send("bots 2\n")
        alice.read_until("2 bots")
        alice.read_until("room #1> ")
        alice.send("start\n")
        alice.read_until("dnup game #1:")
        alice.read_until("> ")
        alice.send("rotate\n")
        alice.read_until("alice rotates their whole hand")


def test_reconnect_on_own_turn_with_default_enter():
    with ServerFixture(seed=5) as srv:
        active_name, active, _, other = _start_two_player_game(srv)

        active.close()
        other.read_until(f"{active_name} disconnected; waiting for them to reconnect...")

        rejoined = srv.connect(username="someone_else")
        rejoined.read_until(f"name [{active_name}]: ")
        rejoined.send("\n")
        msg = rejoined.read_until("> ")
        assert f"reconnected as {active_name}!" in msg
        assert "your hand" in msg
        assert "your turn" in msg

        other.read_until(f"{active_name} reconnected")

        rejoined.send("rotate\n")
        other.read_until(f"{active_name} rotates their whole hand")
        other.read_until("> ")


def test_reconnect_on_opponents_turn():
    with ServerFixture(seed=6) as srv:
        active_name, active, waiting_name, waiting = _start_two_player_game(srv)

        waiting.close()
        rejoined = srv.connect(username=waiting_name)
        rejoined.read_until(f"name [{waiting_name}]: ")
        rejoined.send("\n")
        caught_up = rejoined.read_until(f"{active_name} is playing")
        assert f"reconnected as {waiting_name}!" in caught_up
        assert "your hand" in caught_up

        active.read_until(f"{waiting_name} reconnected")

        active.send("rotate\n")
        rejoined.read_until("> ")
        rejoined.send("rotate\n")
        rejoined.read_until("rotates their whole hand")


def test_half_open_takeover_replaces_stale_socket():
    with ServerFixture(seed=7) as srv:
        active_name, active, _, other = _start_two_player_game(srv)

        rejoined = srv.login(active_name)
        rejoined.send("join 1\n")

        active.expect_eof()
        msg = rejoined.read_until("> ")
        assert f"reconnected as {active_name}!" in msg
        assert "your hand" in msg
        other.read_until(f"{active_name} reconnected")

        rejoined.send("rotate\n")
        other.read_until("> ")


def test_both_players_disconnect_and_reconnect():
    with ServerFixture(seed=8) as srv:
        active_name, active, waiting_name, waiting = _start_two_player_game(srv)

        active.close()
        waiting.read_until(f"{active_name} disconnected; waiting for them to reconnect...")
        waiting.close()

        # SSH username matching waiting_name selects waiting_name as default!
        w2 = srv.connect(username=waiting_name)
        prompt = w2.read_until(f"name [{waiting_name}]: ")
        assert active_name in prompt and waiting_name in prompt
        w2.send("\n")
        w2.read_until(f"waiting for {active_name} to reconnect...")

        a2 = srv.connect(username=active_name)
        a2.read_until(f"name [{active_name}]: ")
        a2.send("\n")
        a2.read_until("> ")
        w2.read_until(f"{active_name} reconnected")

        a2.send("rotate\n")
        w2.read_until("> ")


def test_stranger_cannot_join_in_progress_game():
    with ServerFixture(seed=9) as srv:
        active_name, active, _, other = _start_two_player_game(srv)

        stranger = srv.login("charlie")
        stranger.send("join 1\n")
        stranger.read_until("game #1 is already in progress")
        stranger.read_until("lobby> ")
        stranger.send("quit\n")
        stranger.expect_eof()

        active.send("rotate\n")
        other.read_until(f"{active_name} rotates their whole hand")
        other.read_until("> ")


def test_open_room_disconnect_and_leave():
    with ServerFixture(seed=10) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        alice.close()

        bob = srv.login("bob")
        bob.send("list\n")
        out = bob.read_until("lobby> ")
        assert "no games yet" in out

        bob.send("new\n")
        bob.read_until("room #2> ")
        cleo = srv.login("cleo")
        cleo.send("join 2\n")
        cleo.read_until("room #2> ")
        bob.read_until("cleo joined")

        cleo.send("leave\n")
        cleo.read_until("left game #2.")
        cleo.read_until("lobby> ")
        bob.read_until("cleo left")
