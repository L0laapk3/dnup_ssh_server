import random
import socket
import threading
import time

from dnup import bot
from dnup.cli import Server
from dnup.render import Painter


class Client:
    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=3.0)
        self.sock.settimeout(3.0)
        self.buf = ""

    def read_until(self, needle: str, timeout: float = 3.0) -> str:
        deadline = time.monotonic() + timeout
        while needle not in self.buf:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"timed out waiting for {needle!r}; got:\n{self.buf!r}")
            self.sock.settimeout(remaining)
            chunk = self.sock.recv(4096)
            if not chunk:
                raise EOFError(f"EOF waiting for {needle!r}; got:\n{self.buf!r}")
            self.buf += chunk.decode("utf-8", errors="replace")
        idx = self.buf.index(needle) + len(needle)
        out = self.buf[:idx]
        self.buf = self.buf[idx:]
        return out

    def send(self, text: str) -> None:
        self.sock.sendall(text.encode("utf-8"))

    def expect_eof(self, timeout: float = 3.0) -> str:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError(f"expected EOF; got:\n{self.buf!r}")
            self.sock.settimeout(remaining)
            try:
                chunk = self.sock.recv(4096)
            except ConnectionResetError:
                break
            if not chunk:
                break
            self.buf += chunk.decode("utf-8", errors="replace")
        out, self.buf = self.buf, ""
        return out

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


class ServerFixture:
    def __init__(self, seed: int = 0):
        self.listener = socket.create_server(("127.0.0.1", 0))
        self.port = self.listener.getsockname()[1]
        self.server = Server(
            self.listener,
            random.Random(seed),
            Painter(color=False),
            delay=0.0,
        )
        self.clients: list[Client] = []
        self.error: list[BaseException] = []
        self.thread: threading.Thread | None = None

    def __enter__(self) -> "ServerFixture":
        def target():
            try:
                self.server.run()
            except BaseException as exc:
                self.error.append(exc)

        self.thread = threading.Thread(target=target, daemon=True)
        self.thread.start()
        return self

    def connect(self) -> Client:
        c = Client(self.port)
        self.clients.append(c)
        return c

    def login(self, name: str) -> Client:
        c = self.connect()
        c.read_until("name: ")
        c.send(f"{name}\n")
        c.read_until("lobby> ")
        return c

    def __exit__(self, *exc) -> None:
        self.server.close()
        for c in self.clients:
            c.close()
        if self.thread is not None:
            self.thread.join(timeout=3.0)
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
    name1: str, c1: Client, name2: str, c2: Client
) -> tuple[str, Client, str, Client]:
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


def test_start_whenever_two_or_three_players():
    with ServerFixture(seed=1) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")

        # Cannot start alone without bots.
        alice.send("start\n")
        alice.read_until("need at least 2 players")
        alice.read_until("room #1> ")

        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")

        cleo = srv.login("cleo")
        cleo.send("join 1\n")
        cleo.read_until("room #1> ")

        # Any player in the room can start whenever (3 players here).
        cleo.send("start\n")
        for c in (alice, bob, cleo):
            c.read_until("dnup game #1:")
            c.read_until("round 1:")


def test_multiple_concurrent_games():
    with ServerFixture(seed=2) as srv:
        a_name, a_active, b_name, b_wait = _start_two_player_game(srv, "alice", "bob")

        # Second pair connects while game #1 is active, sees it listed, and starts game #2.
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

        # Both games advance independently.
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

        # Play out game #1 using the bot heuristic for alice's turns.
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

        # Start a second game right away in the same room!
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

        rejoined = srv.connect()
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
        rejoined = srv.connect()
        rejoined.read_until(f"name [{waiting_name}]: ")
        rejoined.send(f"{waiting_name}\n")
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

        # Old socket stays open (simulating a half-open Wi-Fi drop).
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

        w2 = srv.connect()
        prompt = w2.read_until("name: ")
        assert active_name in prompt and waiting_name in prompt
        w2.send(f"{waiting_name}\n")
        w2.read_until(f"waiting for {active_name} to reconnect...")

        a2 = srv.connect()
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

        # Room #1 should be cleaned up automatically once empty.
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
