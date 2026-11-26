import asyncio
import random
import threading
import time
from pathlib import Path

import asyncssh

from dnup import bot
from dnup.cli import Server
from dnup.engine import Card
from dnup.render import ALT_SCREEN_OFF, ALT_SCREEN_ON, CLEAR, Painter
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
        # PTY mode enters alternate screen (no scrollback), supports backspace editing,
        # and restores the normal screen on Ctrl-C disconnect.
        c = srv.connect(username="kris", term_type="xterm")
        banner = c.read_until("name [kris]: ")
        assert ALT_SCREEN_ON in banner
        c.send("alix\x7fce\r")
        c.read_until("welcome, alice!")
        c.read_until("lobby> ")
        c.send("\x03")
        c.read_until(ALT_SCREEN_OFF)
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
                used: set[int] = set()
                chosen = []
                for c in action.cards:
                    idx = next(i for i, hc in enumerate(hand) if hc == c and i not in used)
                    used.add(idx)
                    chosen.append(str(idx + 1))
                alice.send(f"play {' '.join(chosen)}\n")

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
        alice.send("bots 4\n")
        alice.read_until("4 bots")
        alice.read_until("room #1> ")
        alice.send("unbot 3\n")
        alice.read_until("1 bot")
        alice.read_until("room #1> ")
        alice.send("bots 2\n")
        alice.read_until("2 bots")
        alice.read_until("room #1> ")
        alice.send("start\n")
        alice.read_until("dnup game #1:")
        alice.read_until("> ")
        alice.send("rotate\n")
        screen = alice.read_until("> ")
        assert CLEAR in screen
        assert "Ada " in screen and "Basil " in screen
        assert "alice rotates their whole hand" not in screen


def test_screen_clears_history_and_shows_only_other_players_last_turn():
    with ServerFixture(seed=11) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")
        cleo = srv.login("cleo")
        cleo.send("join 1\n")
        cleo.read_until("room #1> ")
        alice.send("start\n")

        clients = {"alice": alice, "bob": bob, "cleo": cleo}
        for c in clients.values():
            c.read_until("dnup game #1:")
        room = srv.server.rooms[1]
        assert room.match is not None
        game = room.match.game

        # Wait for round 1 turn 1 prompt on the starter.
        p1 = game.names[game.active]
        for name, c in clients.items():
            if name == p1:
                s = c.read_until("> ")
            else:
                s = c.read_until(f"{p1} is playing...")
            assert CLEAR in s

        # Turn 1: p1 rotates -> on Turn 2 (p2), only p1's last event is shown.
        clients[p1].send("rotate\n")
        p2 = game.names[game.order[(game.order.index(game.names.index(p1)) + 1) % 3]]
        s2 = clients[p2].read_until("> ")
        assert CLEAR in s2
        assert f"{p1} rotates their whole hand" in s2
        assert f"{p2} rotates" not in s2

        # Turn 2: p2 rotates -> on Turn 3 (p3), p1 and p2's last events are shown.
        clients[p2].send("rotate\n")
        p3 = game.names[game.order[(game.order.index(game.names.index(p2)) + 1) % 3]]
        s3 = clients[p3].read_until("> ")
        assert CLEAR in s3
        assert f"{p1} rotates their whole hand" in s3
        assert f"{p2} rotates their whole hand" in s3

        # Turn 3: p3 rotates -> back to Turn 4 (p1): p1's old turn is excluded, only p2 & p3 shown!
        clients[p3].send("rotate\n")
        s4 = clients[p1].read_until("> ")
        assert CLEAR in s4
        visible_s4 = s4.rsplit(CLEAR, 1)[-1]
        assert f"{p1} rotates their whole hand" not in visible_s4
        assert f"{p2} rotates their whole hand" in visible_s4
        assert f"{p3} rotates their whole hand" in visible_s4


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


def test_undo_requires_unanimous_vote_three_players():
    with ServerFixture(seed=12) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")
        cleo = srv.login("cleo")
        cleo.send("join 1\n")
        cleo.read_until("room #1> ")
        alice.send("start\n")

        clients = {"alice": alice, "bob": bob, "cleo": cleo}
        for c in clients.values():
            c.read_until("dnup game #1:")
        room = srv.server.rooms[1]
        assert room.match is not None
        game = room.match.game

        p1 = game.names[game.active]
        p1_idx = game.active
        order_pos = game.order.index(p1_idx)
        p2 = game.names[game.order[(order_pos + 1) % 3]]
        p3 = game.names[game.order[(order_pos + 2) % 3]]

        for name, c in clients.items():
            if name == p1:
                c.read_until("> ")
            else:
                c.read_until(f"{p1} is playing...")

        # Nothing to undo at start of round.
        clients[p1].send("undo\n")
        clients[p1].read_until("nothing to undo")
        clients[p1].read_until("> ")

        orig_hand = list(game.hands[p1_idx])

        # p1 plays card 1; now it's p2's turn.
        clients[p1].send("play 1\n")
        clients[p2].read_until("> ")
        clients[p1].read_until(f"{p2} is playing...")
        clients[p3].read_until(f"{p2} is playing...")
        assert len(game.hands[p1_idx]) == len(orig_hand) - 1

        # Non-active player (p1) requests undo; p3 says yes, p2 says no -> cancelled.
        clients[p1].send("undo\n")
        clients[p1].read_until("waiting for")
        clients[p2].read_until(f"{p1} wants to undo")
        clients[p2].read_until("agree? [y/n] ")
        clients[p3].read_until(f"{p1} wants to undo")
        clients[p3].read_until("agree? [y/n] ")

        clients[p3].send("y\n")
        clients[p1].read_until(f"{p3} agreed to undo")
        clients[p2].send("n\n")
        for c in clients.values():
            c.read_until(f"{p2} declined undo")
        clients[p2].read_until("> ")
        assert len(game.hands[p1_idx]) == len(orig_hand) - 1

        # Now active player (p2) requests undo; p1 gives invalid input then 'y', p3 says 'yes' -> agreed!
        clients[p2].send("undo\n")
        clients[p1].read_until("agree? [y/n] ")
        clients[p3].read_until("agree? [y/n] ")

        clients[p1].send("maybe\n")
        clients[p1].read_until("please answer 'y' or 'n': ")
        clients[p1].send("y\n")
        clients[p3].send("yes\n")

        # Reverted back to p1's exact turn and hand.
        screen = clients[p1].read_until("> ")
        assert "undid:" in screen
        clients[p2].read_until(f"{p1} is playing...")
        clients[p3].read_until(f"{p1} is playing...")

        game = room.match.game
        assert game.active == p1_idx
        assert list(game.hands[p1_idx]) == orig_hand
        assert all(not a.cards for a in game.areas)

        # p1 can now make a different move cleanly.
        clients[p1].send("rotate\n")
        clients[p2].read_until(f"{p1} rotates their whole hand")
        clients[p2].read_until("> ")


def test_undo_single_human_with_bot_and_multi_step_two_player():
    # 1 human + 1 bot -> undo succeeds immediately and reverts intervening bot move too.
    with ServerFixture(seed=13) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        alice.send("bot\n")
        alice.read_until("room #1> ")
        alice.send("start\n")
        alice.read_until("dnup game #1:")
        alice.read_until("> ")

        room = srv.server.rooms[1]
        assert room.match is not None
        g = room.match.game
        alice_idx = g.active
        orig_hand = list(g.hands[alice_idx])
        orig_slot = g.slot

        # Turn 1 (alice area 1) -> bot moves -> Turn 2 (alice area 2).
        alice.send("play 1\n")
        alice.read_until("> ")
        hand_before_turn2 = list(room.match.game.hands[alice_idx])
        slot_before_turn2 = room.match.game.slot

        # Turn 2 (alice area 2) -> bot moves -> Turn 3 (alice area 1).
        alice.send("rotate\n")
        alice.read_until("> ")

        # First undo reverts alice's second move back to hand_before_turn2.
        alice.send("undo\n")
        out = alice.read_until("> ")
        assert "undid:" in out
        assert list(room.match.game.hands[alice_idx]) == hand_before_turn2
        assert room.match.game.slot == slot_before_turn2

        # Second undo reverts alice's first move AND the bot's intervening moves back to orig_hand.
        alice.send("undo\n")
        out2 = alice.read_until("> ")
        assert "undid:" in out2
        assert "bot move" in out or "bot move" in out2
        assert list(room.match.game.hands[alice_idx]) == orig_hand
        assert room.match.game.slot == orig_slot

        # Third undo has nothing left to undo.
        alice.send("undo\n")
        alice.read_until("nothing to undo")
        alice.read_until("> ")


def test_undo_cancelled_if_voter_disconnects():
    with ServerFixture(seed=14) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)

        # p1 rotates -> it becomes p2's turn.
        p1.send("rotate\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing")

        # p2 requests undo -> p1 gets vote prompt, then disconnects -> undo cancelled!
        p2.send("undo\n")
        p1.read_until("agree? [y/n] ")
        p1.close()
        p2.read_until(f"{p1_name} disconnected — undo cancelled")
        p2.read_until("> ")

        # Requesting undo while p1 is still disconnected fails immediately.
        p2.send("undo\n")
        p2.read_until(f"cannot undo while {p1_name} is disconnected")
        p2.read_until("> ")

        # p1 reconnects -> now undo vote succeeds!
        p1_re = srv.connect(username=p1_name)
        p1_re.read_until(f"name [{p1_name}]: ")
        p1_re.send("\n")
        p1_re.read_until(f"{p2_name} is playing")
        p2.read_until(f"{p1_name} reconnected")

        p2.send("undo\n")
        p1_re.read_until("agree? [y/n] ")
        p1_re.send("y\n")
        out = p1_re.read_until("> ")
        assert "undid:" in out
        p2.read_until(f"{p1_name} is playing")


def test_sorted_by_bottom_always_shown_on_board():
    with ServerFixture(seed=15) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)

        p1.send("board\n")
        board1 = p1.read_until("> ")
        assert "your hand\n" in board1
        assert "sorted by bottom" in board1

        p2.send("board\n")
        board2 = p2.read_until(f"{p1_name} is playing")
        assert "your hand\n" in board2
        assert "sorted by bottom" in board2


def test_two_player_shows_first_move_of_two_slot_turn_in_log():
    with ServerFixture(seed=16) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)

        # Starter (p1) plays their single opening slot (area 2).
        p1.send("rotate\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing (area 1")

        # Opponent (p2) makes their first move (area 1): both players must see it immediately!
        p2.send("play 1\n")
        p2_area2 = p2.read_until("> ").rsplit(CLEAR, 1)[-1]
        p1_watch = p1.read_until(f"{p2_name} is playing (area 2").rsplit(CLEAR, 1)[-1]
        assert f"{p2_name} plays " in p2_area2
        assert "in area 1" in p2_area2
        assert f"{p2_name} plays " in p1_watch
        assert "in area 1" in p1_watch

        # Opponent (p2) finishes area 2 -> back to p1 (area 1): p1 sees both of p2's moves, not p1's old move.
        p2.send("rotate\n")
        p1_turn = p1.read_until("> ").rsplit(CLEAR, 1)[-1]
        assert f"{p2_name} plays " in p1_turn
        assert f"{p2_name} rotates their whole hand" in p1_turn
        assert f"{p1_name} rotates their whole hand" not in p1_turn


def test_undo_two_player_undoes_one_or_both_halves():
    with ServerFixture(seed=17) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)
        room = srv.server.rooms[1]
        assert room.match is not None

        # Starter (p1) plays their single opening move (area 2) -> p2's area 1 turn.
        p1.send("rotate\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing (area 1")

        p2_idx = room.match.game.active
        assert room.match.game.slot == 0
        hand_before_p2 = list(room.match.game.hands[p2_idx])

        # Case 1: p2 plays ONLY area 1 (first half), then undoes on area 2 -> reverts just area 1.
        p2.send("play 1\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing (area 2")
        assert room.match.game.active == p2_idx and room.match.game.slot == 1
        assert len(room.match.game.hands[p2_idx]) == len(hand_before_p2) - 1

        p2.send("undo\n")
        p1.read_until("agree? [y/n] ")
        p1.send("y\n")
        out_one = p2.read_until("> ").rsplit(CLEAR, 1)[-1]
        p1.read_until(f"{p2_name} is playing (area 1")
        assert out_one.splitlines()[0].startswith("undid:")
        assert ";" not in out_one.splitlines()[0]
        assert room.match.game.active == p2_idx and room.match.game.slot == 0
        assert list(room.match.game.hands[p2_idx]) == hand_before_p2
        assert all(not a.cards for a in room.match.game.areas)

        # Case 2: p2 plays BOTH area 1 and area 2 -> now p1's turn -> one undo reverts BOTH halves!
        p2.send("play 1\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing (area 2")
        p2.send("rotate\n")
        p1.read_until("> ")
        p2.read_until(f"{p1_name} is playing (area 1")

        p2.send("undo\n")
        vote_prompt = p1.read_until("agree? [y/n] ")
        assert ";" in vote_prompt
        p1.send("y\n")
        out_both = p2.read_until("> ").rsplit(CLEAR, 1)[-1]
        p1.read_until(f"{p2_name} is playing (area 1")
        assert out_both.splitlines()[0].startswith("undid:")
        assert ";" in out_both.splitlines()[0]
        assert room.match.game.active == p2_idx and room.match.game.slot == 0
        assert list(room.match.game.hands[p2_idx]) == hand_before_p2
        assert all(not a.cards for a in room.match.game.areas)


def test_clear_alias_and_exit_to_lobby_with_votes():
    with ServerFixture(seed=18) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)

        # `clear` redraws the cleared board for both active and waiting players.
        p1.send("clear\n")
        cleared1 = p1.read_until("> ")
        assert CLEAR in cleared1 and "your hand" in cleared1

        p2.send("clear\n")
        cleared2 = p2.read_until(f"{p1_name} is playing")
        assert CLEAR in cleared2 and "your hand" in cleared2

        # Waiting player requests `exit`; active player declines -> game continues.
        p2.send("exit\n")
        p2.read_until("exit requested — waiting for")
        p1.read_until(f"{p2_name} wants to exit to the lobby. agree? [y/n] ")
        p1.send("n\n")
        p1.read_until(f"{p1_name} declined exit")
        p1.read_until("> ")
        p2.read_until(f"{p1_name} declined exit")

        # Active player requests `exit`; waiting player agrees -> both return to main lobby.
        p1.send("exit\n")
        p2.read_until(f"{p1_name} wants to exit to the lobby. agree? [y/n] ")
        p2.send("y\n")

        out1 = p1.read_until("lobby> ")
        out2 = p2.read_until("lobby> ")
        assert "returning to lobby" in out1 and "no games yet" in out1
        assert "returning to lobby" in out2 and "no games yet" in out2
        assert 1 not in srv.server.rooms

        # Players can immediately create/join a new game from the lobby.
        p1.send("new\n")
        p1.read_until("room #2> ")


def test_spectator_log_expires_finished_players_move():
    with ServerFixture(seed=19) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")
        cleo = srv.login("cleo")
        cleo.send("join 1\n")
        cleo.read_until("room #1> ")
        alice.send("start\n")

        clients = {"alice": alice, "bob": bob, "cleo": cleo}
        for c in clients.values():
            c.read_until("dnup game #1:")
        room = srv.server.rooms[1]
        assert room.match is not None
        g = room.match.game

        p1_idx = g.active
        pos = g.order.index(p1_idx)
        p1 = g.names[p1_idx]
        p2 = g.names[g.order[(pos + 1) % 3]]
        p3 = g.names[g.order[(pos + 2) % 3]]

        for name, c in clients.items():
            if name == p1:
                c.read_until("> ")
            else:
                c.read_until(f"{p1} is playing...")

        # Give p1 a single card so p1 finishes on Turn 1 and enters spectator mode.
        with room.match._lock:
            g.hands[p1_idx] = [Card(9, 1)]
        clients[p1].send("play 1\n")

        # Turn 2 (p2): p1's finishing move is visible and p1 is spectating with numbered hands.
        s2_spec = clients[p1].read_until(f"{p2} is playing...").rsplit(CLEAR, 1)[-1]
        s2_p2 = clients[p2].read_until("> ").rsplit(CLEAR, 1)[-1]
        clients[p3].read_until(f"{p2} is playing...")
        assert "played their last card first" in s2_spec
        assert "spectating — all hands" in s2_spec
        assert " 1  2 " in s2_spec
        assert "played their last card first" in s2_p2

        # Turn 3 (p3): p1's finishing move is still visible until p1's skipped turn comes around.
        clients[p2].send("rotate\n")
        clients[p1].read_until(f"{p3} is playing...")
        s3_p3 = clients[p3].read_until("> ").rsplit(CLEAR, 1)[-1]
        clients[p2].read_until(f"{p3} is playing...")
        assert "played their last card first" in s3_p3

        # Turn 4 (p2 again — p1 was skipped): p1's old finishing move is expired from the log!
        clients[p3].send("rotate\n")
        s4_spec = clients[p1].read_until(f"{p2} is playing...").rsplit(CLEAR, 1)[-1]
        s4_p2 = clients[p2].read_until("> ").rsplit(CLEAR, 1)[-1]
        clients[p3].read_until(f"{p2} is playing...")
        assert "played their last card first" not in s4_spec
        assert "played their last card first" not in s4_p2
        assert f"{p3} rotates their whole hand" in s4_spec

        # Turn 5 (p3 again): only p2's turn 4 move (and p1's turn-4 discard), never p1's turn-1 finish.
        clients[p2].send("rotate\n")
        s5_spec = clients[p1].read_until(f"{p3} is playing...").rsplit(CLEAR, 1)[-1]
        s5_p3 = clients[p3].read_until("> ").rsplit(CLEAR, 1)[-1]
        assert "played their last card first" not in s5_spec
        assert "played their last card first" not in s5_p3
        assert f"{p2} rotates their whole hand" in s5_spec


def test_spectate_in_progress_game_live_updates_and_leave():
    with ServerFixture(seed=20) as srv:
        p1_name, p1, p2_name, p2 = _start_two_player_game(srv)

        cleo = srv.login("cleo")
        cleo.send("spectate 1\n")
        initial = cleo.read_until(f"{p1_name} is playing")
        assert "spectating game #1" in initial
        assert "spectating — all hands" in initial
        assert " 1  2 " in initial
        p1.read_until("cleo is now spectating")
        p2.read_until("cleo is now spectating")

        # Active player moves -> spectator gets live update automatically.
        p1.send("rotate\n")
        p2.read_until("> ")
        p1.read_until(f"{p2_name} is playing")
        live = cleo.read_until(f"{p2_name} is playing").rsplit(CLEAR, 1)[-1]
        assert f"{p1_name} rotates their whole hand" in live
        assert "spectating — all hands" in live

        # Spectator does NOT block or vote on undo.
        p2.send("undo\n")
        p1.read_until("agree? [y/n] ")
        p1.send("y\n")
        p1.read_until("> ")
        p2.read_until(f"{p1_name} is playing")
        cleo.read_until(f"{p1_name} is playing")

        # Spectator can redraw with `clear` and leave anytime without affecting players.
        cleo.send("clear\n")
        redrawn = cleo.read_until(f"{p1_name} is playing")
        assert CLEAR in redrawn and "spectating — all hands" in redrawn

        cleo.send("leave\n")
        left = cleo.read_until("lobby> ")
        assert "stopped spectating game #1" in left
        p1.read_until("cleo stopped spectating")
        p2.read_until("cleo stopped spectating")

        # Re-spectate with no id (auto-picks only game), then players `exit` -> all return to lobby.
        cleo.send("spectate\n")
        cleo.read_until(f"{p1_name} is playing")
        p1.read_until("cleo is now spectating")
        p2.read_until("cleo is now spectating")

        p1.send("exit\n")
        p2.read_until("agree? [y/n] ")
        p2.send("y\n")
        p1.read_until("lobby> ")
        p2.read_until("lobby> ")
        cleo.read_until("lobby> ")


def test_spectate_open_room_before_start_and_disconnect():
    with ServerFixture(seed=21) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")
        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")
        alice.read_until("bob joined")

        cleo = srv.login("cleo")
        cleo.send("spectate 1\n")
        out = cleo.read_until("spectating #1> ")
        assert "1 spectating" in out
        alice.read_until("cleo is spectating")
        assert srv.server.rooms[1].total_players == 2

        alice.send("start\n")
        alice.read_until("dnup game #1:")
        bob.read_until("dnup game #1:")
        spec_start = cleo.read_until("spectating — all hands")
        assert "dnup game #1:" in spec_start

        room = srv.server.rooms[1]
        assert room.match is not None
        active_name = room.match.game.names[room.match.game.active]
        active = alice if active_name == "alice" else bob
        other = bob if active_name == "alice" else alice
        active.read_until("> ")
        other.read_until(f"{active_name} is playing")
        cleo.read_until(f"{active_name} is playing")

        # Spectator disconnecting announces to players and does NOT pause or disrupt the match.
        cleo.close()
        active.read_until("cleo stopped spectating")
        other.read_until("cleo stopped spectating")
        active.send("rotate\n")
        other.read_until("> ")


def test_bot_mode_minimal_protocol():
    with ServerFixture(seed=22) as srv:
        alice = srv.login("alice")
        alice.send("new\n")
        alice.read_until("room #1> ")

        bob = srv.login("bob")
        bob.send("join 1\n")
        bob.read_until("room #1> ")

        # Headless bot client (no PTY, e.g. `ssh -T mybot@host`).
        mybot = srv.connect(username="mybot")
        welcome = mybot.read_until("name [mybot]: ")
        assert ALT_SCREEN_ON not in welcome
        mybot.send("\n")
        mybot.read_until("lobby> ")
        mybot.send("join 1\n")
        mybot.read_until("room #1> ")

        alice.send("start\n")
        alice.read_until("dnup game #1:")
        bob.read_until("dnup game #1:")

        room = srv.server.rooms[1]
        assert room.match is not None
        g = room.match.game
        humans = {"alice": alice, "bob": bob}

        def read_bot_block(client: SSHClient) -> list[str]:
            buf = ""
            while True:
                buf += client.read_until("\n")
                lines = [ln for ln in buf.splitlines() if ln]
                if lines and lines[-1] in ("turn", "end"):
                    assert "\x1b" not in buf
                    assert "your hand" not in buf
                    assert "is playing" not in buf
                    assert "> " not in buf
                    return lines

        # Advance turns until it is mybot's turn, checking each bot state snapshot.
        while True:
            active_name = g.names[g.active]
            block = read_bot_block(mybot)
            header = block[0].split()
            assert header == ["state", "3", active_name, g.current_area.label]

            # Players in exact turn order: mybot gets cards, opponents get card counts.
            player_lines = block[1:4]
            for line, p in zip(player_lines, g.order):
                parts = line.split()
                assert parts[0] == g.names[p]
                if g.names[p] == "mybot":
                    expected = [f"{c.top}/{c.bottom}" for c in g.hands[p]]
                    assert parts[1:] == expected
                else:
                    assert parts[1:] == [str(len(g.hands[p]))]

            # Areas and scores lines follow.
            assert all(ln.startswith("area ") for ln in block[4:7])
            assert block[7].startswith("scores ")

            if active_name == "mybot":
                assert block[-1] == "turn"
                break
            assert block[-1] == "end"
            humans[active_name].read_until("> ")
            humans[active_name].send("rotate\n")

        # Illegal move gets clean `error ...` without frills; valid move succeeds.
        mybot.send("play 99\n")
        err = mybot.read_until("\n").strip()
        assert err.startswith("error ")
        assert "\x1b" not in err

        mybot.send("play 1\n")
        next_block = read_bot_block(mybot)
        assert next_block[-1] == "end"
        # Played card now appears on mybot's area line.
        mybot_area = next(ln for ln in next_block if ln.startswith("area ") and " mybot " in ln)
        assert len(mybot_area.split()) == 4

        # Bot spectator also receives minimal state with ALL players' cards (and no alt-screen even with PTY).
        specbot = srv.connect(username="SpecBot", term_type="xterm-256color")
        spec_welcome = specbot.read_until("name [SpecBot]: ")
        assert ALT_SCREEN_ON not in spec_welcome
        specbot.send("\n")
        specbot.read_until("lobby> ")
        specbot.send("spectate 1\n")
        specbot.read_until("spectate 1\r\n")
        spec_block = read_bot_block(specbot)
        assert spec_block[-1] == "end"
        for line, p in zip(spec_block[1:4], g.order):
            parts = line.split()
            assert parts[1:] == [f"{c.top}/{c.bottom}" for c in g.hands[p]]

        # Vote protocol for bot: receives `vote exit alice`, responds `y`, gets `exited`.
        alice.send("exit\n")
        vote_line = mybot.read_until("\n").strip()
        assert vote_line == "vote exit alice"
        bob.read_until("agree? [y/n] ")
        mybot.send("y\n")
        bob.send("y\n")
        assert mybot.read_until("exited\n").strip() == "exited"
        assert specbot.read_until("exited").strip() == "exited"
        mybot.read_until("lobby> ")
        alice.read_until("lobby> ")
        bob.read_until("lobby> ")
        specbot.read_until("lobby> ")
