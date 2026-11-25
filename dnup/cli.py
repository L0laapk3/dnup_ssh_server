"""Command line front end: play locally against bots, or host games over SSH."""

from __future__ import annotations

import argparse
import os
import random
import select
import socket
import sys
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field

from . import bot
from .engine import MAX_PLAYERS, MIN_PLAYERS, Action, Add, Game, Illegal, Play, Rotate, Take
from .render import BOLD, COLORS, Painter

BOT_NAMES = ["Ada", "Basil", "Cleo", "Dex", "Echo", "Fig"]
MAX_NAME = 16

HELP = """\
commands (cards are numbered as shown above your hand, sets by their letter):
  play 3 4 5     play cards 3, 4 and 5 as a set (ranges work too: play 3-5)
  add B 2        add card 2 to the set labelled B
  take B         take the set labelled B into your hand, rotating it
  rotate         rotate every card in your hand
  board          show the table again
  help           show this help
the letter or card can be left out of add and take when there is only one choice.
"""

LOBBY_HELP = """\
lobby commands:
  new            create a new game room
  join [id]      join an open game (or rejoin an in-progress game you are in)
  list           show current games
  help           show this help
  quit           disconnect
"""

ROOM_HELP = """\
room commands:
  start          start the game (needs 2-5 total players)
  bot [n]        add a bot, or set the number of bots to n
  unbot          remove a bot
  who            show players in this room
  leave          return to the main lobby
  help           show this help
  quit           disconnect
"""


class Disconnected(Exception):
    def __init__(self, generation: int = 0):
        super().__init__()
        self.generation = generation


class Reconnected(Exception):
    pass


def _close_quietly(conn: socket.socket) -> None:
    try:
        conn.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        conn.close()
    except OSError:
        pass


def _enable_keepalive(conn: socket.socket) -> None:
    try:
        conn.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        if hasattr(socket, "TCP_KEEPIDLE"):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 30)
        if hasattr(socket, "TCP_KEEPINTVL"):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 10)
        if hasattr(socket, "TCP_KEEPCNT"):
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
    except OSError:
        pass


class Seat:
    is_bot = False
    can_reconnect = False
    generation = 0

    def __init__(self, name: str):
        self.name = name

    def send(self, text: str) -> None:
        pass

    def ask(self, prompt: str, expected_gen: int | None = None) -> str:
        raise NotImplementedError

    def wait_reconnect(self, after_gen: int) -> None:
        raise Disconnected(after_gen)


class BotSeat(Seat):
    is_bot = True


class TerminalSeat(Seat):
    def send(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    def ask(self, prompt: str, expected_gen: int | None = None) -> str:
        try:
            return input(prompt)
        except EOFError:
            raise Disconnected from None


class SocketSeat(Seat):
    can_reconnect = True

    def __init__(self, conn: socket.socket, buf: bytearray | None = None):
        super().__init__("")
        self._lock = threading.Lock()
        self._reconnected = threading.Event()
        self._generation = 0
        self._closed = False
        self._buf = bytearray()
        self.conn: socket.socket | None = None
        self.attach(conn, buf)

    @property
    def generation(self) -> int:
        with self._lock:
            return self._generation

    def attach(self, conn: socket.socket, buf: bytearray | None = None) -> None:
        _enable_keepalive(conn)
        conn.settimeout(None)
        with self._lock:
            if self._closed:
                old: socket.socket | None = conn
            else:
                old = self.conn
                self.conn = conn
                self._buf = bytearray(buf) if buf else bytearray()
                self._generation += 1
                self._reconnected.set()
        if old is not None:
            _close_quietly(old)

    def _mark_disconnected(self, gen: int) -> None:
        with self._lock:
            if self._generation != gen or self.conn is None:
                return
            old = self.conn
            self.conn = None
            self._reconnected.clear()
        _close_quietly(old)

    def is_connected(self) -> bool:
        with self._lock:
            conn = self.conn
            gen = self._generation
        if conn is None:
            return False
        if hasattr(socket, "MSG_DONTWAIT"):
            try:
                data = conn.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
            except BlockingIOError:
                return True
            except OSError:
                self._mark_disconnected(gen)
                with self._lock:
                    return self.conn is not None
            if not data:
                self._mark_disconnected(gen)
                with self._lock:
                    return self.conn is not None
        return True

    def send(self, text: str) -> None:
        data = text.encode("utf-8")
        with self._lock:
            conn = self.conn
            gen = self._generation
        if conn is None:
            return
        try:
            conn.sendall(data)
        except OSError:
            self._mark_disconnected(gen)

    def ask(self, prompt: str, expected_gen: int | None = None) -> str:
        with self._lock:
            if expected_gen is not None and self._generation != expected_gen:
                raise Reconnected
            conn = self.conn
            gen = self._generation
            buf = self._buf
        if conn is None:
            raise Disconnected(gen)
        try:
            conn.sendall(prompt.encode("utf-8"))
            while b"\n" not in buf:
                chunk = conn.recv(4096)
                if not chunk:
                    raise OSError("eof")
                buf += chunk
        except OSError:
            with self._lock:
                if self._generation != gen:
                    raise Reconnected from None
            self._mark_disconnected(gen)
            raise Disconnected(gen) from None
        nl = buf.index(b"\n")
        line = bytes(buf[:nl])
        del buf[: nl + 1]
        return line.decode("utf-8", errors="replace").rstrip("\r")

    def wait_reconnect(self, after_gen: int) -> None:
        while True:
            with self._lock:
                if self._closed:
                    raise Disconnected(self._generation)
                if self.conn is not None and self._generation > after_gen:
                    return
            self._reconnected.wait(timeout=0.5)

    def detach(self) -> tuple[socket.socket, bytearray] | None:
        with self._lock:
            self._closed = True
            conn = self.conn
            buf = self._buf
            self.conn = None
            self._buf = bytearray()
            self._reconnected.set()
        if conn is None:
            return None
        return conn, buf

    def close(self) -> None:
        with self._lock:
            self._closed = True
            old = self.conn
            self.conn = None
            self._reconnected.set()
        if old is not None:
            _close_quietly(old)


def parse_indices(tokens: Sequence[str], hand_size: int) -> list[int]:
    out = []
    for tok in " ".join(tokens).replace(",", " ").split():
        lo, sep, hi = tok.partition("-")
        if not lo.isdigit() or (sep and not hi.isdigit()):
            raise Illegal(f"malformed card number {tok!r}")
        first, last = int(lo), int(hi) if sep else int(lo)
        if first > last:
            first, last = last, first
        for i in range(first, last + 1):
            if not 1 <= i <= hand_size:
                raise Illegal(f"there is no card {i} in your hand")
            out.append(i - 1)
    return out


def parse(line: str, game: Game) -> Action | str:
    """Turn a command into an action, or a meta command name like 'help'."""
    tokens = line.split()
    if not tokens:
        raise Illegal("type a command, or 'help'")
    verb, args = tokens[0].lower(), tokens[1:]
    hand = game.hands[game.active]

    if verb in ("help", "h", "?"):
        return "help"
    if verb in ("board", "b", "look"):
        return "board"
    if verb in ("rotate", "r", "flip"):
        if args:
            raise Illegal("rotate takes no arguments")
        return Rotate()
    if verb in ("play", "p"):
        indices = parse_indices(args, len(hand))
        if not indices:
            raise Illegal("which cards? e.g. play 2 3")
        return Play(tuple(hand[i] for i in dict.fromkeys(indices)))

    if verb in ("add", "a", "take", "t"):
        labels = [t for t in args if t.isalpha()]
        numbers = [t for t in args if not t.isalpha()]
        if len(labels) > 1:
            raise Illegal("name just one set")
        targets = [a for a in game.areas if a.cards and a.owner != game.active]
        adding = verb in ("add", "a")
        if adding:
            targets = [a for a in targets if any(c.top == a.value for c in hand)]

        if labels:
            target = game.area(labels[0])
            if target is None:
                raise Illegal(f"no set labelled {labels[0].upper()}")
        elif len(targets) == 1:
            target = targets[0]
        elif not targets:
            raise Illegal("there is no opponent set you can use")
        else:
            raise Illegal(f"which set? {' or '.join(a.label for a in targets)}")

        if not adding:
            if numbers:
                raise Illegal("take only needs a set letter")
            return Take(target.label)

        indices = parse_indices(numbers, len(hand))
        if len(indices) > 1:
            raise Illegal("you can add exactly one card")
        if indices:
            return Add(target.label, hand[indices[0]])
        if not target.cards:
            raise Illegal(f"there is no set at {target.label}")
        matching = [i for i, c in enumerate(hand) if c.top == target.value]
        if not matching:
            raise Illegal(f"you have no card of value {target.value}")
        if len(matching) > 1:
            raise Illegal(f"which card? {' or '.join(str(i + 1) for i in matching)}")
        return Add(target.label, hand[matching[0]])

    raise Illegal(f"unknown command {verb!r}, try 'help'")


class Match:
    def __init__(self, seats: list[Seat], rng: random.Random, painter: Painter, delay: float):
        self.seats = seats
        self.rng = rng
        self.painter = painter
        self.delay = delay
        self.game = Game([s.name for s in seats], rng, painter.cards_inline)
        self._lock = threading.Lock()
        self._turn_seat: Seat | None = None
        self._waiting_for: Seat | None = None
        self._closed = False

    @property
    def humans(self) -> list[tuple[int, Seat]]:
        return [(i, s) for i, s in enumerate(self.seats) if not s.is_bot]

    def broadcast(self, lines: Sequence[str] | str) -> None:
        text = lines if isinstance(lines, str) else "".join(f"{line}\n" for line in lines)
        if text:
            for s in self.seats:
                s.send(text)

    def show_board(self) -> None:
        with self._lock:
            boards = [(s, self.painter.board(self.game, i)) for i, s in self.humans]
        for s, text in boards:
            s.send(text)

    def close(self) -> None:
        with self._lock:
            self._closed = True
        for s in self.seats:
            if isinstance(s, SocketSeat):
                s.close()

    def detach_humans(self) -> list[tuple[str, socket.socket, bytearray]]:
        with self._lock:
            self._closed = True
        out: list[tuple[str, socket.socket, bytearray]] = []
        for _, seat in self.humans:
            if isinstance(seat, SocketSeat):
                if seat.is_connected():
                    detached = seat.detach()
                    if detached is not None:
                        out.append((seat.name, *detached))
                else:
                    seat.close()
        return out

    def reattach(self, seat: SocketSeat, conn: socket.socket, buf: bytearray | None = None) -> bool:
        idx = self.seats.index(seat)
        with self._lock:
            if self._closed:
                return False
            is_turn = self._turn_seat is seat
            parts = [f"reconnected as {seat.name}!\n"]
            if not is_turn:
                if self.game.round and not self.game.round_over:
                    parts.append(self.painter.board(self.game, idx))
                if self._waiting_for is not None:
                    parts.append(f"waiting for {self._waiting_for.name} to reconnect...\n")
                elif self._turn_seat is not None:
                    parts.append(f"{self._turn_seat.name} is playing{self._where()}...\n")
            conn.settimeout(5.0)
            try:
                conn.sendall("".join(parts).encode("utf-8"))
            except OSError:
                _close_quietly(conn)
                return True
            seat.attach(conn, buf)
            others = [s for _, s in self.humans if s is not seat]

        if not is_turn:
            print(f"{seat.name} reconnected", file=sys.stderr)
            for s in others:
                s.send(f"{seat.name} reconnected\n")
        return True

    def run(self) -> int:
        game = self.game
        while not game.game_over:
            with self._lock:
                round_msgs = game.new_round()
            header = round_msgs[0].replace("★", self.painter.style("★", COLORS[6], BOLD))
            self.broadcast(["", self.painter.style(header, BOLD), *round_msgs[1:]])
            while not game.round_over:
                with self._lock:
                    msgs = game.begin_turn()
                    seat = self.seats[game.active]
                self.broadcast(msgs)
                if seat.is_bot:
                    if self.delay:
                        time.sleep(self.delay)
                    with self._lock:
                        action = bot.choose(game, self.rng)
                else:
                    action = self.human_turn(seat)
                with self._lock:
                    applied = game.apply(action)
                self.broadcast(applied)
            self.broadcast(self.standings())

        winner = game.names[game.winner]
        self.broadcast(["", self.painter.style(f"winner: {winner}", BOLD), ""])
        return game.winner

    def standings(self) -> list[str]:
        g = self.game
        w = max(len(n) for n in g.names)
        lines = ["", f"{'':>{w}}  {'rounds' if g.two_player else 'tokens'}"]
        for p, name in enumerate(g.names):
            lines.append(f"{name:>{w}}  {self.painter.tokens(g, p)}")
        return lines

    def _where(self) -> str:
        if not self.game.two_player:
            return ""
        return f" ({self.game.slot_desc(self.game.current_area)})"

    def _prompt_turn(self, seat: Seat) -> None:
        seat.send(f"your turn{self._where()}: play, add, take or rotate ('help' for details)\n")

    def human_turn(self, seat: Seat) -> Action:
        game = self.game
        others = [s for _, s in self.humans if s is not seat]
        where = self._where()
        with self._lock:
            self._turn_seat = seat
            gen = seat.generation
        try:
            self.show_board()
            for s in others:
                s.send(f"{seat.name} is playing{where}...\n")
            self._prompt_turn(seat)

            while True:
                try:
                    line = seat.ask("> ", expected_gen=gen)
                except Reconnected:
                    gen = seat.generation
                    print(f"{seat.name} reconnected", file=sys.stderr)
                    for s in others:
                        s.send(f"{seat.name} reconnected\n")
                    seat.send(self.painter.board(game, game.active))
                    self._prompt_turn(seat)
                    continue
                except Disconnected as e:
                    if not seat.can_reconnect or self._closed:
                        raise
                    with self._lock:
                        self._waiting_for = seat
                    print(f"{seat.name} disconnected; waiting for them to reconnect", file=sys.stderr)
                    for s in others:
                        s.send(f"{seat.name} disconnected; waiting for them to reconnect...\n")
                    try:
                        seat.wait_reconnect(e.generation)
                    finally:
                        with self._lock:
                            self._waiting_for = None
                    gen = seat.generation
                    print(f"{seat.name} reconnected", file=sys.stderr)
                    for s in others:
                        s.send(f"{seat.name} reconnected\n")
                    seat.send(self.painter.board(game, game.active))
                    self._prompt_turn(seat)
                    continue

                try:
                    action = parse(line, game)
                    if action == "help":
                        seat.send(HELP)
                        continue
                    if action == "board":
                        seat.send(self.painter.board(game, game.active))
                        continue
                    game.validate(action)
                except Illegal as e:
                    seat.send(f"illegal action: {e}\n")
                    continue
                return action
        finally:
            with self._lock:
                self._turn_seat = None


def bot_names(taken: Sequence[str], count: int) -> list[str]:
    free = [n for n in BOT_NAMES if n.lower() not in {t.lower() for t in taken}]
    return free[:count]


def unique_name(name: str, taken: Sequence[str]) -> str:
    name = (name.strip() or "player")[:MAX_NAME]
    base, k = name, 2
    while name.lower() in {t.lower() for t in taken}:
        name = f"{base[: MAX_NAME - 2]}{k}"
        k += 1
    return name


def play_local(args: argparse.Namespace, rng: random.Random, painter: Painter) -> None:
    you = TerminalSeat(unique_name(args.name or os.environ.get("USER", "you"), []))
    seats: list[Seat] = [you] + [BotSeat(n) for n in bot_names([you.name], args.players - 1)]
    rng.shuffle(seats)
    you.send(
        f"dnup: {', '.join(s.name for s in seats)}. type 'help' on your turn for the commands.\n"
    )
    while True:
        Match(seats, rng, painter, args.delay).run()
        if you.ask("play again? [y/N] ").strip().lower() not in ("y", "yes"):
            return


@dataclass
class LobbyClient:
    conn: socket.socket
    addr: tuple[str, int]
    buf: bytearray = field(default_factory=bytearray)
    name: str = ""
    default_name: str = ""
    room: Room | None = None
    default_reconnect: tuple[Room, SocketSeat] | None = None

    def send(self, text: str) -> bool:
        try:
            self.conn.sendall(text.encode("utf-8"))
            return True
        except OSError:
            return False


class Room:
    def __init__(self, room_id: int):
        self.id = room_id
        self.clients: list[LobbyClient] = []
        self.bots: int = 0
        self.match: Match | None = None
        self.thread: threading.Thread | None = None

    @property
    def is_playing(self) -> bool:
        return self.match is not None

    @property
    def total_players(self) -> int:
        return len(self.clients) + self.bots


class Server:
    def __init__(
        self,
        rng: random.Random,
        painter: Painter,
        delay: float,
        listener: socket.socket | None = None,
    ):
        self.listener = listener
        self.rng = rng
        self.painter = painter
        self.delay = delay
        self.clients: dict[socket.socket, LobbyClient] = {}
        self.rooms: dict[int, Room] = {}
        self._next_room_id = 1
        self._lock = threading.Lock()
        self._closed = False
        self._incoming: list[tuple[socket.socket, tuple[str, int], str]] = []
        self._finished: list[tuple[Room, list[tuple[str, socket.socket, bytearray]]]] = []
        self._wake_r, self._wake_w = socket.socketpair()
        self._wake_r.setblocking(False)
        self._wake_w.setblocking(False)

    def add_connection(
        self,
        conn: socket.socket,
        addr: tuple[str, int],
        default_name: str = "",
    ) -> None:
        with self._lock:
            if self._closed:
                _close_quietly(conn)
                return
            self._incoming.append((conn, addr, default_name))
        self._wake()

    def _wake(self) -> None:
        try:
            self._wake_w.send(b"x")
        except OSError:
            pass

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self._wake()

    def _is_closed(self) -> bool:
        with self._lock:
            return self._closed

    def _disconnected_seats(self) -> list[tuple[Room, SocketSeat]]:
        out: list[tuple[Room, SocketSeat]] = []
        for room in self.rooms.values():
            if room.match is not None:
                for _, seat in room.match.humans:
                    if isinstance(seat, SocketSeat) and not seat.is_connected():
                        out.append((room, seat))
        return out

    def _room_summary(self, room: Room) -> str:
        parts = [c.name for c in room.clients]
        if room.bots:
            parts.append(f"{room.bots} bot" + ("s" if room.bots != 1 else ""))
        roster = ", ".join(parts) if parts else "(empty)"
        total = room.total_players
        if total >= MIN_PLAYERS:
            hint = "ready! type 'start' to begin"
        else:
            hint = f"need at least {MIN_PLAYERS} players (wait for others or type 'bot')"
        return f"game #{room.id} ({total}/{MAX_PLAYERS}): {roster} — {hint}"

    def _games_listing(self) -> str:
        if not self.rooms:
            return "no games yet. type 'new' to create one, or 'help'.\n"
        lines = ["games:"]
        for room in self.rooms.values():
            if room.match is not None:
                players: list[str] = []
                for _, seat in room.match.humans:
                    if isinstance(seat, SocketSeat) and not seat.is_connected():
                        players.append(f"{seat.name} (disconnected)")
                    else:
                        players.append(seat.name)
                for seat in room.match.seats:
                    if seat.is_bot:
                        players.append(f"{seat.name} (bot)")
                lines.append(f"  #{room.id}  in progress: {', '.join(players)}")
            else:
                parts = [c.name for c in room.clients]
                if room.bots:
                    parts.append(f"{room.bots} bot" + ("s" if room.bots != 1 else ""))
                lines.append(f"  #{room.id}  open ({room.total_players}/{MAX_PLAYERS}): {', '.join(parts)}")
        open_rooms = [r for r in self.rooms.values() if not r.is_playing and r.total_players < MAX_PLAYERS]
        if len(open_rooms) == 1:
            lines.append(f"type 'join' (or 'join {open_rooms[0].id}'), 'new', 'list', or 'help'.")
        elif open_rooms:
            lines.append("type 'join <id>', 'new', 'list', or 'help'.")
        else:
            lines.append("type 'new' to create a game, 'join <id>' to rejoin, 'list', or 'help'.")
        return "\n".join(lines) + "\n"

    def _prompt(self, client: LobbyClient) -> str:
        if not client.name:
            if client.default_reconnect is not None:
                return f"name [{client.default_reconnect[1].name}]: "
            if client.default_name:
                return f"name [{client.default_name}]: "
            return "name: "
        if client.room is not None:
            return f"room #{client.room.id}> "
        return "lobby> "

    def _send_prompt(self, client: LobbyClient) -> None:
        if not client.send(self._prompt(client)):
            self._drop_client(client)

    def _broadcast_room(self, room: Room, text: str, exclude: LobbyClient | None = None) -> None:
        for other in list(room.clients):
            if other is exclude:
                continue
            if not other.send(f"\n{text}\nroom #{room.id}> "):
                self._drop_client(other)

    def _drop_client(self, client: LobbyClient) -> None:
        if client.conn in self.clients:
            del self.clients[client.conn]
        room = client.room
        if room is not None:
            client.room = None
            if client in room.clients:
                room.clients.remove(client)
            if room.clients:
                print(f"{client.name} left game #{room.id}", file=sys.stderr)
                self._broadcast_room(room, f"{client.name} left {self._room_summary(room)}")
            elif not room.is_playing:
                self.rooms.pop(room.id, None)
                print(f"closed empty game #{room.id}", file=sys.stderr)
        _close_quietly(client.conn)

    def _register_client(
        self,
        conn: socket.socket,
        addr: tuple[str, int],
        default_name: str = "",
    ) -> None:
        print(f"connected client at {addr[0]}:{addr[1]}", file=sys.stderr)
        _enable_keepalive(conn)
        default_name = default_name.strip()[:MAX_NAME]
        client = LobbyClient(conn, addr, default_name=default_name)
        disconnected = self._disconnected_seats()
        matching_disc = (
            [(r, s) for r, s in disconnected if s.name.lower() == default_name.lower()]
            if default_name
            else []
        )
        if len(matching_disc) == 1:
            room, seat = matching_disc[0]
            client.default_reconnect = (room, seat)
            if len(disconnected) == 1:
                header = f"welcome to dnup! ({seat.name} disconnected from game #{room.id})"
            else:
                who = ", ".join(f"{s.name} (#{r.id})" for r, s in disconnected)
                header = f"welcome to dnup! (disconnected: {who})"
        elif len(disconnected) == 1:
            room, seat = disconnected[0]
            client.default_reconnect = (room, seat)
            header = f"welcome to dnup! ({seat.name} disconnected from game #{room.id})"
        elif disconnected:
            who = ", ".join(f"{seat.name} (#{room.id})" for room, seat in disconnected)
            header = f"welcome to dnup! (disconnected: {who})"
        else:
            header = "welcome to dnup!"
        if not client.send(f"{header}\n{self._prompt(client)}"):
            _close_quietly(conn)
            return
        self.clients[conn] = client

    def _accept_client(self) -> None:
        assert self.listener is not None
        try:
            conn, addr = self.listener.accept()
        except OSError:
            return
        self._register_client(conn, addr)

    def _drain_incoming(self) -> None:
        with self._lock:
            incoming, self._incoming = self._incoming, []
        for conn, addr, default_name in incoming:
            self._register_client(conn, addr, default_name)

    def _reattach_client(self, client: LobbyClient, room: Room, seat: SocketSeat) -> bool:
        match = room.match
        if match is None:
            return False
        self.clients.pop(client.conn, None)
        if not match.reattach(seat, client.conn, client.buf):
            self.clients[client.conn] = client
            return False
        print(f"reconnecting {seat.name} to game #{room.id} from {client.addr[0]}:{client.addr[1]}", file=sys.stderr)
        return True

    def _handle_name(self, client: LobbyClient, raw: str) -> None:
        choice = raw.strip()
        if not choice and client.default_reconnect is not None:
            room, seat = client.default_reconnect
            client.default_reconnect = None
            if room.match is not None and self._reattach_client(client, room, seat):
                return
            client.send("that game already ended.\n")
            self._send_prompt(client)
            return

        client.default_reconnect = None
        name = (choice or client.default_name or "player")[:MAX_NAME]

        # Auto-reconnect if there is a unique disconnected seat with this name.
        matches = [
            (r, s)
            for r, s in self._disconnected_seats()
            if s.name.lower() == name.lower()
        ]
        if len(matches) == 1:
            room, seat = matches[0]
            if self._reattach_client(client, room, seat):
                return

        client.name = name
        if not client.send(f"welcome, {client.name}!\n" + self._games_listing()):
            self._drop_client(client)
            return
        self._send_prompt(client)

    def _join_room(self, client: LobbyClient, room: Room) -> None:
        if room.is_playing:
            assert room.match is not None
            seat = next(
                (
                    s
                    for _, s in room.match.humans
                    if isinstance(s, SocketSeat) and s.name.lower() == client.name.lower()
                ),
                None,
            )
            if seat is None:
                client.send(f"game #{room.id} is already in progress\n")
                self._send_prompt(client)
                return
            if self._reattach_client(client, room, seat):
                return
            client.send(f"game #{room.id} just finished\n")
            self._send_prompt(client)
            return

        if room.total_players >= MAX_PLAYERS:
            client.send(f"game #{room.id} is full ({MAX_PLAYERS}/{MAX_PLAYERS})\n")
            self._send_prompt(client)
            return

        taken = [c.name for c in room.clients]
        new_name = unique_name(client.name, taken)
        if new_name != client.name:
            client.name = new_name
            client.send(f"you are named {client.name} in game #{room.id}\n")

        room.clients.append(client)
        client.room = room
        summary = self._room_summary(room)
        print(f"{client.name} joined game #{room.id}", file=sys.stderr)
        self._broadcast_room(room, f"{client.name} joined {summary}", exclude=client)
        client.send(f"joined {summary}\ncommands: start, bot [n], unbot, who, leave, quit, help\n")
        self._send_prompt(client)

    def _handle_lobby(self, client: LobbyClient, raw: str) -> None:
        tokens = raw.split()
        if not tokens:
            self._send_prompt(client)
            return
        cmd, args = tokens[0].lower(), tokens[1:]

        if cmd in ("help", "h", "?"):
            client.send(LOBBY_HELP)
            self._send_prompt(client)
            return
        if cmd in ("list", "games", "ls", "l"):
            client.send(self._games_listing())
            self._send_prompt(client)
            return
        if cmd in ("quit", "q", "exit"):
            client.send("bye!\n")
            self._drop_client(client)
            return
        if cmd in ("new", "create", "n"):
            room = Room(self._next_room_id)
            self._next_room_id += 1
            self.rooms[room.id] = room
            room.clients.append(client)
            client.room = room
            print(f"{client.name} created game #{room.id}", file=sys.stderr)
            client.send(
                f"created {self._room_summary(room)}\n"
                "commands: start, bot [n], unbot, who, leave, quit, help\n"
            )
            self._send_prompt(client)
            return
        if cmd.isdigit():
            args = [cmd]
            cmd = "join"
        if cmd in ("join", "j", "rejoin"):
            if args:
                raw_id = args[0].lstrip("#")
                if not raw_id.isdigit():
                    client.send(f"invalid game id {args[0]!r}\n")
                    self._send_prompt(client)
                    return
                room = self.rooms.get(int(raw_id))
                if room is None:
                    client.send(f"no game #{raw_id}\n")
                    self._send_prompt(client)
                    return
                self._join_room(client, room)
                return

            open_rooms = [
                r for r in self.rooms.values() if not r.is_playing and r.total_players < MAX_PLAYERS
            ]
            if len(open_rooms) == 1:
                self._join_room(client, open_rooms[0])
                return
            if len(open_rooms) > 1:
                client.send("which game? e.g. 'join 1'\n" + self._games_listing())
                self._send_prompt(client)
                return
            rejoinable = [
                r
                for r in self.rooms.values()
                if r.match is not None
                and any(
                    isinstance(s, SocketSeat) and s.name.lower() == client.name.lower()
                    for _, s in r.match.humans
                )
            ]
            if len(rejoinable) == 1:
                self._join_room(client, rejoinable[0])
                return
            client.send("no open games. type 'new' to create one.\n")
            self._send_prompt(client)
            return

        client.send(f"unknown command {cmd!r}, try 'help'\n")
        self._send_prompt(client)

    def _start_room(self, room: Room) -> None:
        members = list(room.clients)
        room.clients = []
        seats: list[Seat] = []
        human_names: list[str] = []
        for c in members:
            self.clients.pop(c.conn, None)
            c.room = None
            seat = SocketSeat(c.conn, c.buf)
            seat.name = c.name
            seats.append(seat)
            human_names.append(c.name)

        seats += [BotSeat(n) for n in bot_names(human_names, room.bots)]
        match_rng = random.Random(self.rng.randrange(1 << 64))
        match_rng.shuffle(seats)
        match = Match(seats, match_rng, self.painter, self.delay)
        room.match = match
        thread = threading.Thread(
            target=self._run_room_match,
            args=(room, match),
            daemon=True,
        )
        room.thread = thread
        thread.start()

    def _run_room_match(self, room: Room, match: Match) -> None:
        print(f"starting game #{room.id}: {', '.join(s.name for s in match.seats)}", file=sys.stderr)
        match.broadcast(
            f"\ndnup game #{room.id}: {', '.join(s.name for s in match.seats)}. type 'help' on your turn.\n"
        )
        try:
            match.run()
        except Disconnected:
            pass
        finally:
            self._finish_room_match(room, match)

    def _finish_room_match(self, room: Room, match: Match) -> None:
        returning = match.detach_humans()
        with self._lock:
            if self._closed:
                for _, conn, _ in returning:
                    _close_quietly(conn)
                return
            self._finished.append((room, returning))
        self._wake()

    def _drain_finished(self) -> None:
        with self._lock:
            finished, self._finished = self._finished, []
        for room, returning in finished:
            room.match = None
            room.thread = None
            if not returning:
                self.rooms.pop(room.id, None)
                print(f"game #{room.id} finished with no players remaining", file=sys.stderr)
                continue
            room.clients = []
            for name, conn, buf in returning:
                conn.settimeout(None)
                c = LobbyClient(conn, ("", 0), buf=buf, name=name, room=room)
                room.clients.append(c)
                self.clients[conn] = c
            room.bots = min(room.bots, MAX_PLAYERS - len(room.clients))
            summary = self._room_summary(room)
            print(f"game #{room.id} finished; {len(room.clients)} player(s) back in room", file=sys.stderr)
            for c in list(room.clients):
                if not c.send(
                    f"back in {summary}\n"
                    "type 'start' to play again, 'bot'/'unbot', 'leave' for lobby, or 'quit'.\n"
                    f"room #{room.id}> "
                ):
                    self._drop_client(c)
                elif b"\n" in c.buf:
                    self._process_lines(c)

    def _handle_room(self, client: LobbyClient, raw: str) -> None:
        room = client.room
        assert room is not None
        tokens = raw.split()
        if not tokens:
            self._send_prompt(client)
            return
        cmd, args = tokens[0].lower(), tokens[1:]

        if cmd in ("help", "h", "?"):
            client.send(ROOM_HELP)
            self._send_prompt(client)
            return
        if cmd in ("who", "status", "info"):
            client.send(self._room_summary(room) + "\n")
            self._send_prompt(client)
            return
        if cmd in ("leave", "back"):
            room.clients.remove(client)
            client.room = None
            if room.clients:
                self._broadcast_room(room, f"{client.name} left {self._room_summary(room)}")
            else:
                self.rooms.pop(room.id, None)
            client.send(f"left game #{room.id}.\n" + self._games_listing())
            self._send_prompt(client)
            return
        if cmd in ("quit", "q", "exit"):
            client.send("bye!\n")
            self._drop_client(client)
            return
        if cmd in ("bot", "bots", "addbot"):
            max_bots = MAX_PLAYERS - len(room.clients)
            if args:
                if not args[0].isdigit():
                    client.send("usage: bot [count]\n")
                    self._send_prompt(client)
                    return
                count = int(args[0])
                if not 0 <= count <= max_bots:
                    client.send(f"bots must be between 0 and {max_bots}\n")
                    self._send_prompt(client)
                    return
                room.bots = count
            else:
                if room.bots >= max_bots:
                    client.send(f"game #{room.id} is already full ({MAX_PLAYERS}/{MAX_PLAYERS})\n")
                    self._send_prompt(client)
                    return
                room.bots += 1
            summary = self._room_summary(room)
            self._broadcast_room(room, f"{client.name} updated {summary}", exclude=client)
            client.send(summary + "\n")
            self._send_prompt(client)
            return
        if cmd in ("unbot", "rmbot"):
            if room.bots == 0:
                client.send(f"there are no bots in game #{room.id}\n")
                self._send_prompt(client)
                return
            room.bots -= 1
            summary = self._room_summary(room)
            self._broadcast_room(room, f"{client.name} updated {summary}", exclude=client)
            client.send(summary + "\n")
            self._send_prompt(client)
            return
        if cmd in ("start", "s", "go"):
            if room.total_players < MIN_PLAYERS:
                client.send(f"need at least {MIN_PLAYERS} players to start (wait for others or type 'bot')\n")
                self._send_prompt(client)
                return
            self._start_room(room)
            return

        client.send(f"unknown command {cmd!r}, try 'help'\n")
        self._send_prompt(client)

    def _process_lines(self, client: LobbyClient) -> None:
        while b"\n" in client.buf and client.conn in self.clients:
            nl = client.buf.index(b"\n")
            line = bytes(client.buf[:nl]).decode("utf-8", errors="replace").rstrip("\r")
            del client.buf[: nl + 1]
            if not client.name:
                self._handle_name(client, line)
            elif client.room is not None:
                self._handle_room(client, line)
            else:
                self._handle_lobby(client, line)

    def run(self) -> None:
        if self.listener is not None:
            self.listener.settimeout(None)
        try:
            while not self._is_closed():
                self._drain_incoming()
                self._drain_finished()
                watch: list[socket.socket] = [self._wake_r, *self.clients.keys()]
                if self.listener is not None:
                    watch.append(self.listener)
                readable, _, _ = select.select(watch, [], [], 0.5)
                for sock in readable:
                    if sock is self._wake_r:
                        try:
                            self._wake_r.recv(4096)
                        except OSError:
                            pass
                        continue
                    if self.listener is not None and sock is self.listener:
                        self._accept_client()
                        continue
                    client = self.clients.get(sock)
                    if client is None:
                        continue
                    try:
                        chunk = sock.recv(4096)
                    except OSError:
                        chunk = b""
                    if not chunk:
                        self._drop_client(client)
                        continue
                    client.buf += chunk
                    self._process_lines(client)
        finally:
            with self._lock:
                self._closed = True
                incoming, self._incoming = self._incoming, []
            for conn, _, _ in incoming:
                _close_quietly(conn)
            if self.listener is not None:
                _close_quietly(self.listener)
            _close_quietly(self._wake_r)
            _close_quietly(self._wake_w)
            for client in list(self.clients.values()):
                _close_quietly(client.conn)
            self.clients.clear()
            threads: list[threading.Thread] = []
            for room in list(self.rooms.values()):
                if room.match is not None:
                    room.match.close()
                if room.thread is not None:
                    threads.append(room.thread)
            for t in threads:
                t.join(timeout=2.0)


def serve(args: argparse.Namespace, rng: random.Random, painter: Painter) -> None:
    from .ssh import SSHTransport, load_or_create_host_key

    host, _, port = args.serve.rpartition(":")
    bind_host = host or "0.0.0.0"
    host_key = load_or_create_host_key(args.host_key)
    server = Server(rng, painter, args.delay)
    transport = SSHTransport(server, bind_host, int(port), host_key)
    transport.start()
    print(
        f"listening for SSH on {bind_host}:{transport.bound_port} "
        f"(connect with: ssh <host> -p {transport.bound_port})",
        file=sys.stderr,
    )
    try:
        server.run()
    finally:
        transport.close()


def main(argv: Sequence[str] | None = None) -> None:
    ap = argparse.ArgumentParser(
        prog="dnup",
        description="dnup, the card game, in your terminal. "
        "Plays against computer opponents unless --serve is given.",
    )
    ap.add_argument(
        "-p", "--players", type=int, default=3,
        help=f"number of players in a local game, {MIN_PLAYERS}-{MAX_PLAYERS} (default 3)",
    )
    ap.add_argument("--name", help="your name in a local game")
    ap.add_argument(
        "--serve", metavar="HOST:PORT",
        help="host a multi-game SSH server; players join with e.g. `ssh HOST -p PORT`",
    )
    ap.add_argument(
        "--host-key", metavar="PATH",
        help="SSH host private key path (auto-generated in ~/.config/dnup/host_key if omitted)",
    )
    ap.add_argument("--seed", type=int, help="random seed")
    ap.add_argument(
        "--delay", type=float, default=None,
        help="seconds to pause before each computer move (default 0.7 locally, 0 when serving)",
    )
    ap.add_argument("--no-color", action="store_true", help="disable colors")
    args = ap.parse_args(argv)

    if not args.serve and not MIN_PLAYERS <= args.players <= MAX_PLAYERS:
        ap.error(f"--players must be between {MIN_PLAYERS} and {MAX_PLAYERS}")
    if args.delay is None:
        args.delay = 0.0 if args.serve else 0.7

    rng = random.Random(args.seed)
    color = not args.no_color and "NO_COLOR" not in os.environ
    painter = Painter(color)

    try:
        if args.serve:
            serve(args, rng, painter)
        else:
            play_local(args, rng, painter)
    except (KeyboardInterrupt, Disconnected):
        print()


if __name__ == "__main__":
    main()
