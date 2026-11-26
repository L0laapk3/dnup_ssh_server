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
from .render import ALT_SCREEN_OFF, ALT_SCREEN_ON, BOLD, CLEAR, COLORS, Painter

BOT_NAMES = ["Ada", "Basil", "Cleo", "Dex", "Echo", "Fig"]
MAX_NAME = 16

HELP = """\
commands (cards are numbered as shown above your hand, sets by their letter):
  play 3 4 5     play cards 3, 4 and 5 as a set (ranges work too: play 3-5)
  add B 2        add card 2 to the set labelled B
  take B         take the set labelled B into your hand, rotating it
  rotate         rotate every card in your hand
  undo           request to undo the last move (all players must agree)
  exit           request to return to the lobby (all players must agree)
  board / clear  clear the screen and show the table again
  help           show this help
the letter or card can be left out of add and take when there is only one choice.
"""

LOBBY_HELP = """\
lobby commands:
  new            create a new game room
  join [id]      join an open game (or rejoin an in-progress game you are in)
  spectate [id]  spectate any game (open or in progress)
  list           show current games
  help           show this help
  quit           disconnect
"""

ROOM_HELP = """\
room commands:
  start          start the game (needs 2-5 total players)
  bot [n]        add a bot, or set the number of bots to n
  unbot [n]      remove a bot, or remove n bots
  who            show players in this room
  spectate [id]  switch to spectating (this room or another game)
  leave          return to the main lobby
  help           show this help
  quit           disconnect
"""

SPECTATE_HELP = """\
spectator commands:
  board / clear  clear the screen and show the table again
  play / join    join this room as a player (when not in progress)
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

    @property
    def bot_mode(self) -> bool:
        return not self.is_bot and "bot" in self.name.lower()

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

    @staticmethod
    def _pop_line(buf: bytearray) -> str:
        nl = buf.index(b"\n")
        line = bytes(buf[:nl])
        del buf[: nl + 1]
        return line.decode("utf-8", errors="replace").rstrip("\r")

    def socket_and_gen(self) -> tuple[socket.socket | None, int]:
        with self._lock:
            return self.conn, self._generation

    def has_line(self) -> bool:
        with self._lock:
            return b"\n" in self._buf

    def try_read_line(self, expected_gen: int | None = None) -> str | None:
        with self._lock:
            if expected_gen is not None and self._generation != expected_gen:
                raise Reconnected
            conn = self.conn
            gen = self._generation
            buf = self._buf
            if conn is None:
                raise Disconnected(gen)
            if b"\n" in buf:
                return self._pop_line(buf)
        flags = getattr(socket, "MSG_DONTWAIT", 0)
        try:
            chunk = conn.recv(4096, flags)
        except BlockingIOError:
            return None
        except OSError:
            with self._lock:
                if self._generation != gen:
                    raise Reconnected from None
            self._mark_disconnected(gen)
            raise Disconnected(gen) from None
        if not chunk:
            with self._lock:
                if self._generation != gen:
                    raise Reconnected
            self._mark_disconnected(gen)
            raise Disconnected(gen)
        with self._lock:
            if self._generation != gen:
                raise Reconnected
            buf += chunk
            if b"\n" in buf:
                return self._pop_line(buf)
        return None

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
        return self._pop_line(buf)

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
    if verb in ("board", "b", "look", "clear", "cls"):
        return "board"
    if verb in ("undo", "u"):
        if args:
            raise Illegal("undo takes no arguments")
        return "undo"
    if verb in ("exit", "lobby"):
        if args:
            raise Illegal("exit takes no arguments")
        return "exit"
    if verb in ("rotate", "r", "flip"):
        if args:
            raise Illegal("rotate takes no arguments")
        return Rotate()
    if verb in ("play", "p"):
        indices = parse_indices(args, len(hand))
        if not indices:
            raise Illegal("which cards? e.g. play 2 3")
        seen: set[int] = set()
        for i in indices:
            if i in seen:
                raise Illegal(f"card {i + 1} was listed more than once")
            seen.add(i)
        return Play(tuple(hand[i] for i in indices))

    if verb in ("add", "a", "take", "t"):
        labels = [t for t in args if t.isalpha()]
        numbers = [t for t in args if not t.isalpha()]
        if len(labels) > 1:
            raise Illegal("name just one set")
        targets = [a for a in game.areas if a.cards and a is not game.current_area]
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
            raise Illegal("there is no set on the table you can use")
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
        if len({hand[i] for i in matching}) > 1:
            raise Illegal(f"which card? {' or '.join(str(i + 1) for i in matching)}")
        return Add(target.label, hand[matching[0]])

    raise Illegal(f"unknown command {verb!r}, try 'help'")


@dataclass
class _Snapshot:
    game: Game
    rng_state: object
    banner: list[str]
    last_events: dict[int, list[str]]
    turn_discards: list[str]
    last_actor: int | None
    summaries: list[str] = field(default_factory=list)
    bot_moves: int = 0

    @property
    def description(self) -> str:
        base = "; ".join(self.summaries)
        if self.bot_moves == 1:
            return f"{base} + 1 bot move"
        if self.bot_moves > 1:
            return f"{base} + {self.bot_moves} bot moves"
        return base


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
        self._voting = False
        self._closed = False
        self._banner: list[str] = []
        self._last_events: dict[int, list[str]] = {}
        self._turn_discards: list[str] = []
        self._last_actor: int | None = None
        self._history: list[_Snapshot] = []
        self._spectators: list[LobbyClient] = []

    @property
    def humans(self) -> list[tuple[int, Seat]]:
        return [(i, s) for i, s in enumerate(self.seats) if not s.is_bot]

    def _snapshot(self) -> _Snapshot:
        return _Snapshot(
            game=self.game.clone(),
            rng_state=self.rng.getstate(),
            banner=list(self._banner),
            last_events={p: list(evs) for p, evs in self._last_events.items()},
            turn_discards=list(self._turn_discards),
            last_actor=self._last_actor,
        )

    def _restore(self, snap: _Snapshot) -> None:
        g = snap.game
        g.fmt = self.painter.cards_inline
        g.rng = self.rng
        self.game = g
        self.rng.setstate(snap.rng_state)
        self._banner = list(snap.banner)
        self._last_events = {p: list(evs) for p, evs in snap.last_events.items()}
        self._turn_discards = list(snap.turn_discards)
        self._last_actor = snap.last_actor

    def _send_spectators(self, text: str, include_bots: bool = False) -> None:
        if not text:
            return
        with self._lock:
            specs = [c for c in self._spectators if include_bots or not c.bot_mode]
        dead: list[LobbyClient] = []
        for c in specs:
            if not c.send(text):
                dead.append(c)
        if dead:
            with self._lock:
                for c in dead:
                    if c in self._spectators:
                        self._spectators.remove(c)

    def _bot_state(self, viewer: int | None, marker: str = "end") -> str:
        g = self.game
        active_name = g.names[g.active]
        active_area = g.current_area.label
        lines = [f"state {g.n} {active_name} {active_area}"]
        spectating = viewer is None or viewer in g.finished
        for p in g.order:
            hand = g.hands[p]
            if spectating or p == viewer:
                if hand:
                    cards = " ".join(f"{c.top}/{c.bottom}" for c in hand)
                    lines.append(f"{g.names[p]} {cards}")
                else:
                    lines.append(f"{g.names[p]} 0")
            else:
                lines.append(f"{g.names[p]} {len(hand)}")
        for a in g.areas:
            if a.cards:
                cards = " ".join(f"{c.top}/{c.bottom}" for c in a.cards)
                lines.append(f"area {a.label} {g.names[a.owner]} {cards}")
            else:
                lines.append(f"area {a.label} {g.names[a.owner]}")
        scores = " ".join(f"{g.names[p]}:{g.tokens[p]}" for p in g.order)
        lines.append(f"scores {scores}")
        lines.append(marker)
        return "\n".join(lines) + "\n"

    def _spectator_screen_locked(self, note: str | None = None, bot_mode: bool = False) -> str:
        if bot_mode:
            if self.game.round and not self.game.round_over:
                return self._bot_state(None, marker="end")
            return ""
        parts = [self._screen(None, note=note)]
        if self._waiting_for is not None:
            parts.append(f"waiting for {self._waiting_for.name} to reconnect...\n")
        elif self._turn_seat is not None:
            parts.append(f"{self._turn_seat.name} is playing{self._where()}...\n")
        return "".join(parts)

    def spectator_screen(self, note: str | None = None, bot_mode: bool = False) -> str:
        with self._lock:
            return self._spectator_screen_locked(note=note, bot_mode=bot_mode)

    def _announce_spectator(self, text: str, exclude: LobbyClient | None = None) -> None:
        for _, s in self.humans:
            if not s.bot_mode:
                s.send(text)
        with self._lock:
            specs = [c for c in self._spectators if c is not exclude and not c.bot_mode]
        dead: list[LobbyClient] = []
        for c in specs:
            if not c.send(text):
                dead.append(c)
        if dead:
            with self._lock:
                for c in dead:
                    if c in self._spectators:
                        self._spectators.remove(c)

    def add_spectator(
        self, client: LobbyClient, note: str | None = None, announce: bool = False
    ) -> bool:
        with self._lock:
            if self._closed:
                return False
            if client not in self._spectators:
                self._spectators.append(client)
            screen = (
                self._spectator_screen_locked(note=note, bot_mode=client.bot_mode)
                if note is not None
                else None
            )
        if screen:
            if not client.send(screen):
                self.remove_spectator(client)
                return False
        if announce:
            self._announce_spectator(f"{client.name} is now spectating\n", exclude=client)
        return True

    def remove_spectator(self, client: LobbyClient, announce: bool = False) -> None:
        with self._lock:
            removed = client in self._spectators
            if removed:
                self._spectators.remove(client)
            closed = self._closed
        if removed and announce and not closed:
            self._announce_spectator(f"{client.name} stopped spectating\n", exclude=client)

    def broadcast(self, lines: Sequence[str] | str, bot_text: str | None = None) -> None:
        text = lines if isinstance(lines, str) else "".join(f"{line}\n" for line in lines)
        for s in self.seats:
            if s.bot_mode:
                if bot_text:
                    s.send(bot_text)
            elif text:
                s.send(text)
        if text:
            self._send_spectators(text, include_bots=False)
        if bot_text:
            with self._lock:
                bot_specs = [c for c in self._spectators if c.bot_mode]
            dead: list[LobbyClient] = []
            for c in bot_specs:
                if not c.send(bot_text):
                    dead.append(c)
            if dead:
                with self._lock:
                    for c in dead:
                        if c in self._spectators:
                            self._spectators.remove(c)

    def _expire_skipped(self, prev_active: int) -> None:
        order = self.game.order
        idx = (order.index(prev_active) + 1) % len(order)
        while order[idx] != self.game.active:
            self._last_events.pop(order[idx], None)
            idx = (idx + 1) % len(order)

    def _recent_lines(self) -> list[str]:
        lines = list(self._banner)
        for p, evs in self._last_events.items():
            if p != self.game.active or p == self._last_actor:
                lines.extend(evs)
        lines.extend(self._turn_discards)
        return lines

    def _screen(self, viewer: int | None, note: str | None = None) -> str:
        parts = [CLEAR]
        if note:
            parts.append(f"{note}\n")
        recent = self._recent_lines()
        if recent:
            parts.append("".join(f"{line}\n" for line in recent))
        if self.game.round and not self.game.round_over:
            parts.append(self.painter.board(self.game, viewer))
        return "".join(parts)

    def show_screen(self, status: str | None = None, note: str | None = None) -> None:
        suffix = f"{status}\n" if status else ""
        with self._lock:
            human_out: list[tuple[Seat, str]] = []
            for i, s in self.humans:
                if s.bot_mode:
                    marker = "turn" if self._turn_seat is s else "end"
                    human_out.append((s, self._bot_state(i, marker=marker)))
                else:
                    human_out.append((s, self._screen(i, note=note) + suffix))
            has_normal_specs = any(not c.bot_mode for c in self._spectators)
            has_bot_specs = any(c.bot_mode for c in self._spectators)
            spec_screen = (self._screen(None, note=note) + suffix) if has_normal_specs else None
            bot_spec_screen = self._bot_state(None, marker="end") if has_bot_specs else None
            bot_specs = [c for c in self._spectators if c.bot_mode] if has_bot_specs else []
        for s, text in human_out:
            s.send(text)
        if spec_screen is not None:
            self._send_spectators(spec_screen, include_bots=False)
        if bot_spec_screen is not None:
            dead: list[LobbyClient] = []
            for c in bot_specs:
                if not c.send(bot_spec_screen):
                    dead.append(c)
            if dead:
                with self._lock:
                    for c in dead:
                        if c in self._spectators:
                            self._spectators.remove(c)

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
            if not is_turn:
                if seat.bot_mode:
                    payload = (
                        self._bot_state(idx, marker="end")
                        if self.game.round and not self.game.round_over
                        else ""
                    )
                else:
                    parts = [self._screen(idx, note=f"reconnected as {seat.name}!")]
                    if not self._voting:
                        if self._waiting_for is not None:
                            parts.append(f"waiting for {self._waiting_for.name} to reconnect...\n")
                        elif self._turn_seat is not None:
                            parts.append(f"{self._turn_seat.name} is playing{self._where()}...\n")
                    payload = "".join(parts)
                if payload:
                    conn.settimeout(5.0)
                    try:
                        conn.sendall(payload.encode("utf-8"))
                    except OSError:
                        _close_quietly(conn)
                        return True
            seat.attach(conn, buf)
            others = [s for _, s in self.humans if s is not seat]

        if not is_turn:
            print(f"{seat.name} reconnected", file=sys.stderr)
            for s in others:
                if not s.bot_mode:
                    s.send(f"{seat.name} reconnected\n")
            self._send_spectators(f"{seat.name} reconnected\n")
        return True

    def run(self) -> int | None:
        game = self.game
        prev_round_end: list[str] = []
        while not game.game_over:
            with self._lock:
                round_msgs = game.new_round()
                header = round_msgs[0].replace("★", self.painter.style("★", COLORS[6], BOLD))
                self._banner = [*prev_round_end, self.painter.style(header, BOLD), *round_msgs[1:]]
                self._last_events.clear()
                self._turn_discards = []
                self._last_actor = None
                self._history.clear()
                prev_round_end = []
            restored_note: str | None = None
            while not game.round_over:
                with self._lock:
                    if restored_note is None:
                        prev_started = game._started
                        prev_active = game.active
                        self._turn_discards = game.begin_turn()
                        if prev_started and not game.two_player:
                            self._expire_skipped(prev_active)
                    actor = game.active
                    seat = self.seats[actor]
                note = restored_note
                restored_note = None
                if seat.is_bot:
                    if self.delay:
                        self.show_screen(status=f"{seat.name} is playing{self._where()}...")
                        time.sleep(self.delay)
                    with self._lock:
                        action = bot.choose(game, self.rng)
                else:
                    with self._lock:
                        snap = self._snapshot()
                    result = self.human_turn(seat, note=note)
                    if result == "exit":
                        self.broadcast(CLEAR + "game ended — returning to lobby.\n", bot_text="exited\n")
                        return None
                    if result == "undo":
                        with self._lock:
                            undone = self._history.pop()
                            self._restore(undone)
                            game = self.game
                        restored_note = f"undid: {undone.description}"
                        continue
                    assert not isinstance(result, str)
                    action = result
                with self._lock:
                    applied = game.apply(action)
                    if seat.is_bot:
                        if self._history:
                            self._history[-1].bot_moves += 1
                    else:
                        move_summary = applied[0] if applied else f"{seat.name}'s move"
                        if (
                            game.two_player
                            and self._last_actor == actor
                            and self._history
                            and self._history[-1].bot_moves == 0
                        ):
                            self._history[-1].summaries.append(move_summary)
                        else:
                            snap.summaries.append(move_summary)
                            self._history.append(snap)
                    self._banner = []
                    events = [*self._turn_discards, *applied]
                    if game.round_over:
                        prev_round_end = list(applied)
                    elif self._last_actor == actor:
                        self._last_events[actor].extend(events)
                    else:
                        self._last_events.pop(actor, None)
                        self._last_events[actor] = events
                    self._last_actor = actor
                    self._turn_discards = []

        winner = game.names[game.winner]
        end_lines = [
            *prev_round_end,
            *self.standings(),
            "",
            self.painter.style(f"winner: {winner}", BOLD),
            "",
        ]
        bot_scores = " ".join(f"{game.names[p]}:{game.tokens[p]}" for p in game.order)
        self.broadcast(
            CLEAR + "".join(f"{line}\n" for line in end_lines),
            bot_text=f"gameover {winner} {bot_scores}\n",
        )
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
        if not seat.bot_mode:
            seat.send(f"your turn{self._where()}: play, add, take or rotate ('help' for details)\n")

    def _send_turn_screen(self, seat: Seat, note: str | None = None) -> None:
        with self._lock:
            if seat.bot_mode:
                text = self._bot_state(self.game.active, marker="turn")
            else:
                text = self._screen(self.game.active, note=note)
        seat.send(text)
        self._prompt_turn(seat)

    def _read_any_human(
        self, active_seat: SocketSeat, active_gen: int, send_prompt: bool
    ) -> tuple[SocketSeat, str]:
        others = [s for _, s in self.humans if s is not active_seat and isinstance(s, SocketSeat)]
        if send_prompt and not active_seat.bot_mode:
            conn, gen = active_seat.socket_and_gen()
            if gen != active_gen:
                raise Reconnected
            if conn is None:
                raise Disconnected(active_gen)
            try:
                conn.sendall(b"> ")
            except OSError:
                if active_seat.generation != active_gen:
                    raise Reconnected from None
                active_seat._mark_disconnected(active_gen)
                raise Disconnected(active_gen) from None

        while True:
            if self._closed:
                raise Disconnected(active_gen)
            conn, gen = active_seat.socket_and_gen()
            if gen != active_gen:
                raise Reconnected
            if conn is None:
                raise Disconnected(active_gen)
            if active_seat.has_line():
                line = active_seat.try_read_line(active_gen)
                if line is not None:
                    return active_seat, line

            watch: list[tuple[socket.socket, SocketSeat]] = []
            if conn.fileno() >= 0:
                watch.append((conn, active_seat))

            for s in others:
                if s.has_line():
                    try:
                        line = s.try_read_line()
                    except (Disconnected, Reconnected):
                        continue
                    if line is not None:
                        return s, line
                s_conn, _ = s.socket_and_gen()
                if s_conn is not None and s_conn.fileno() >= 0:
                    watch.append((s_conn, s))

            if not watch:
                time.sleep(0.05)
                continue
            try:
                readable, _, _ = select.select([c for c, _ in watch], [], [], 0.2)
            except (ValueError, OSError):
                continue

            sock_to_seat = dict(watch)
            for sock in readable:
                s = sock_to_seat[sock]
                if s is active_seat:
                    line = active_seat.try_read_line(active_gen)
                    if line is not None:
                        return active_seat, line
                else:
                    try:
                        line = s.try_read_line()
                    except (Disconnected, Reconnected):
                        continue
                    if line is not None:
                        return s, line

    def _vote(
        self,
        requester: Seat,
        active_seat: Seat,
        label: str,
        prompt_action: str,
        detail: str | None = None,
    ) -> str:
        """Run a unanimous vote across other humans. Returns 'agreed', 'declined', or 'not_started'."""
        pending = [s for _, s in self.humans if s is not requester]
        if not pending:
            return "agreed"

        for s in pending:
            if isinstance(s, SocketSeat) and not s.is_connected():
                if requester.bot_mode:
                    requester.send(f"error cannot {label} while {s.name} is disconnected\n")
                else:
                    requester.send(f"cannot {label} while {s.name} is disconnected\n")
                return "not_started"

        desc = f" ({detail})" if detail else ""
        prompt = f"{requester.name} wants to {prompt_action}{desc}. agree? [y/n] "
        bot_prompt = f"vote {label} {requester.name}\n"
        if not requester.bot_mode:
            requester.send(
                f"{label} requested{desc} — waiting for {', '.join(s.name for s in pending)} to vote...\n"
            )
        with self._lock:
            self._voting = True
        try:
            if not all(isinstance(s, SocketSeat) for s in pending):
                for s in pending:
                    while True:
                        try:
                            p_text = bot_prompt if s.bot_mode else f"\n{prompt}"
                            ans = s.ask(p_text).strip().lower()
                        except Disconnected:
                            self.broadcast(f"{s.name} disconnected — {label} cancelled\n")
                            return "declined"
                        if ans in ("y", "yes"):
                            self.broadcast(f"{s.name} agreed to {label}\n")
                            break
                        if ans in ("n", "no"):
                            self.broadcast(f"{s.name} declined {label} — continuing\n")
                            return "declined"
                        s.send("error answer y or n\n" if s.bot_mode else "please answer 'y' or 'n': ")
                return "agreed"

            voters: list[SocketSeat] = [s for s in pending if isinstance(s, SocketSeat)]
            voter_gens: dict[SocketSeat, int] = {}
            for s in voters:
                voter_gens[s] = s.generation
                s.send(bot_prompt if s.bot_mode else f"\n{prompt}")

            while voters:
                if self._closed:
                    raise Disconnected
                watch: list[tuple[socket.socket, SocketSeat]] = []
                for s in list(voters):
                    conn, gen = s.socket_and_gen()
                    if gen != voter_gens[s]:
                        voter_gens[s] = gen
                        self._reprompt_voter(s, active_seat, bot_prompt if s.bot_mode else prompt)
                        conn, gen = s.socket_and_gen()
                    if conn is None:
                        self.broadcast(f"{s.name} disconnected — {label} cancelled\n")
                        return "declined"
                    if s.has_line():
                        v_prompt = bot_prompt if s.bot_mode else prompt
                        decision = self._poll_voter(s, voter_gens, active_seat, v_prompt, label)
                        if decision is False:
                            return "declined"
                        if decision is True:
                            voters.remove(s)
                            if not voters:
                                return "agreed"
                        continue
                    if conn.fileno() >= 0:
                        watch.append((conn, s))

                if not voters:
                    return "agreed"
                if not watch:
                    time.sleep(0.05)
                    continue
                try:
                    readable, _, _ = select.select([c for c, _ in watch], [], [], 0.2)
                except (ValueError, OSError):
                    continue

                sock_to_voter = dict(watch)
                for sock in readable:
                    s = sock_to_voter[sock]
                    if s not in voters:
                        continue
                    v_prompt = bot_prompt if s.bot_mode else prompt
                    decision = self._poll_voter(s, voter_gens, active_seat, v_prompt, label)
                    if decision is False:
                        return "declined"
                    if decision is True:
                        voters.remove(s)
                        if not voters:
                            return "agreed"
            return "agreed"
        finally:
            with self._lock:
                self._voting = False

    def _vote_undo(self, requester: Seat, active_seat: Seat) -> str:
        if not self._history:
            requester.send("error nothing to undo\n" if requester.bot_mode else "nothing to undo\n")
            return "not_started"
        return self._vote(requester, active_seat, "undo", "undo", self._history[-1].description)

    def _vote_exit(self, requester: Seat, active_seat: Seat) -> str:
        return self._vote(requester, active_seat, "exit", "exit to the lobby")

    def _reprompt_voter(self, voter: SocketSeat, active_seat: Seat, prompt: str) -> None:
        if voter is active_seat:
            print(f"{voter.name} reconnected", file=sys.stderr)
            for _, other in self.humans:
                if other is not voter and not other.bot_mode:
                    other.send(f"{voter.name} reconnected\n")
            if voter.bot_mode:
                voter.send(prompt)
                return
            with self._lock:
                text = self._screen(self.game.active, note=f"reconnected as {voter.name}!")
            voter.send(text + prompt)
        else:
            voter.send(prompt)

    def _poll_voter(
        self,
        voter: SocketSeat,
        voter_gens: dict[SocketSeat, int],
        active_seat: Seat,
        prompt: str,
        label: str,
    ) -> bool | None:
        """Read one line from a voter. Returns True=agreed, False=cancelled, None=keep waiting."""
        try:
            line = voter.try_read_line(voter_gens[voter])
        except Reconnected:
            voter_gens[voter] = voter.generation
            self._reprompt_voter(voter, active_seat, prompt)
            return None
        except Disconnected:
            self.broadcast(f"{voter.name} disconnected — {label} cancelled\n")
            return False
        if line is None:
            return None
        ans = line.strip().lower()
        if ans in ("y", "yes"):
            self.broadcast(f"{voter.name} agreed to {label}\n")
            return True
        if ans in ("n", "no"):
            self.broadcast(f"{voter.name} declined {label} — continuing\n")
            return False
        voter.send("error answer y or n\n" if voter.bot_mode else "please answer 'y' or 'n': ")
        return None

    def human_turn(self, seat: Seat, note: str | None = None) -> Action | str:
        game = self.game
        others = [s for _, s in self.humans if s is not seat]
        all_sockets = len(self.humans) > 1 and all(isinstance(s, SocketSeat) for _, s in self.humans)
        where = self._where()
        with self._lock:
            self._turn_seat = seat
            gen = seat.generation
        try:
            self.show_screen(note=note)
            for s in others:
                if not s.bot_mode:
                    s.send(f"{seat.name} is playing{where}...\n")
            self._send_spectators(f"{seat.name} is playing{where}...\n")
            self._prompt_turn(seat)

            need_prompt = True
            while True:
                try:
                    if all_sockets and isinstance(seat, SocketSeat):
                        speaker, line = self._read_any_human(seat, gen, send_prompt=need_prompt)
                        need_prompt = speaker is seat
                    else:
                        speaker = seat
                        line = seat.ask("" if seat.bot_mode else "> ", expected_gen=gen)
                        need_prompt = True
                except Reconnected:
                    gen = seat.generation
                    print(f"{seat.name} reconnected", file=sys.stderr)
                    for s in others:
                        if not s.bot_mode:
                            s.send(f"{seat.name} reconnected\n")
                    self._send_spectators(f"{seat.name} reconnected\n")
                    self._send_turn_screen(seat, note=f"reconnected as {seat.name}!")
                    need_prompt = True
                    continue
                except Disconnected as e:
                    if not seat.can_reconnect or self._closed:
                        raise
                    with self._lock:
                        self._waiting_for = seat
                    print(f"{seat.name} disconnected; waiting for them to reconnect", file=sys.stderr)
                    for s in others:
                        if not s.bot_mode:
                            s.send(f"{seat.name} disconnected; waiting for them to reconnect...\n")
                    self._send_spectators(f"{seat.name} disconnected; waiting for them to reconnect...\n")
                    try:
                        seat.wait_reconnect(e.generation)
                    finally:
                        with self._lock:
                            self._waiting_for = None
                    gen = seat.generation
                    print(f"{seat.name} reconnected", file=sys.stderr)
                    for s in others:
                        if not s.bot_mode:
                            s.send(f"{seat.name} reconnected\n")
                    self._send_spectators(f"{seat.name} reconnected\n")
                    self._send_turn_screen(seat, note=f"reconnected as {seat.name}!")
                    need_prompt = True
                    continue

                if speaker is not seat:
                    tokens = line.split()
                    if not tokens:
                        continue
                    verb = tokens[0].lower()
                    if verb in ("undo", "u"):
                        if len(tokens) > 1:
                            speaker.send(
                                "error undo takes no arguments\n"
                                if speaker.bot_mode
                                else "illegal action: undo takes no arguments\n"
                            )
                            continue
                        outcome = self._vote_undo(speaker, seat)
                        if outcome == "agreed":
                            return "undo"
                        if outcome == "declined":
                            if seat.generation != gen:
                                gen = seat.generation
                                self._send_turn_screen(seat)
                            elif seat.bot_mode:
                                self._send_turn_screen(seat)
                            need_prompt = True
                    elif verb in ("exit", "lobby"):
                        if len(tokens) > 1:
                            speaker.send(
                                "error exit takes no arguments\n"
                                if speaker.bot_mode
                                else "illegal action: exit takes no arguments\n"
                            )
                            continue
                        outcome = self._vote_exit(speaker, seat)
                        if outcome == "agreed":
                            return "exit"
                        if outcome == "declined":
                            if seat.generation != gen:
                                gen = seat.generation
                                self._send_turn_screen(seat)
                            elif seat.bot_mode:
                                self._send_turn_screen(seat)
                            need_prompt = True
                    elif verb in ("help", "h", "?"):
                        if not speaker.bot_mode:
                            speaker.send(HELP)
                    elif verb in ("board", "b", "look", "clear", "cls"):
                        idx = self.seats.index(speaker)
                        with self._lock:
                            if speaker.bot_mode:
                                text = self._bot_state(idx, marker="end")
                            else:
                                text = self._screen(idx) + f"{seat.name} is playing{where}...\n"
                        speaker.send(text)
                    else:
                        if speaker.bot_mode:
                            speaker.send("error not your turn\n")
                        else:
                            speaker.send(
                                f"not your turn — {seat.name} is playing (type 'undo' or 'exit' to vote)\n"
                            )
                    continue

                try:
                    action = parse(line, game)
                    if action == "help":
                        if not seat.bot_mode:
                            seat.send(HELP)
                        continue
                    if action == "board":
                        self._send_turn_screen(seat)
                        continue
                    if action == "undo":
                        outcome = self._vote_undo(seat, seat)
                        if outcome == "agreed":
                            return "undo"
                        if seat.generation != gen:
                            gen = seat.generation
                            self._send_turn_screen(seat)
                        elif outcome == "declined" and seat.bot_mode:
                            self._send_turn_screen(seat)
                        continue
                    if action == "exit":
                        outcome = self._vote_exit(seat, seat)
                        if outcome == "agreed":
                            return "exit"
                        if seat.generation != gen:
                            gen = seat.generation
                            self._send_turn_screen(seat)
                        elif outcome == "declined" and seat.bot_mode:
                            self._send_turn_screen(seat)
                        continue
                    assert not isinstance(action, str)
                    game.validate(action)
                except Illegal as e:
                    if seat.bot_mode:
                        seat.send(f"error {e}\n")
                    else:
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
    tty = sys.stdout.isatty()
    if tty:
        you.send(ALT_SCREEN_ON + CLEAR)
    try:
        you.send(
            f"dnup: {', '.join(s.name for s in seats)}. type 'help' on your turn for the commands.\n"
        )
        while True:
            if Match(seats, rng, painter, args.delay).run() is None:
                return
            if you.ask("play again? [y/N] ").strip().lower() not in ("y", "yes"):
                return
    finally:
        if tty:
            you.send(ALT_SCREEN_OFF)


@dataclass
class LobbyClient:
    conn: socket.socket
    addr: tuple[str, int]
    buf: bytearray = field(default_factory=bytearray)
    name: str = ""
    default_name: str = ""
    room: Room | None = None
    spectating: Room | None = None
    default_reconnect: tuple[Room, SocketSeat] | None = None
    _send_lock: threading.Lock = field(default_factory=threading.Lock, repr=False)

    @property
    def bot_mode(self) -> bool:
        return "bot" in self.name.lower()

    def send(self, text: str) -> bool:
        data = text.encode("utf-8")
        with self._send_lock:
            try:
                self.conn.sendall(data)
                return True
            except OSError:
                return False


class Room:
    def __init__(self, room_id: int):
        self.id = room_id
        self.clients: list[LobbyClient] = []
        self.spectators: list[LobbyClient] = []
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
        self._finished: list[tuple[Room, list[tuple[str, socket.socket, bytearray]], bool]] = []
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
        spec = f", {len(room.spectators)} spectating" if room.spectators else ""
        if total >= MIN_PLAYERS:
            hint = "ready! type 'start' to begin"
        else:
            hint = f"need at least {MIN_PLAYERS} players (wait for others or type 'bot')"
        return f"game #{room.id} ({total}/{MAX_PLAYERS}{spec}): {roster} — {hint}"

    def _games_listing(self) -> str:
        if not self.rooms:
            return "no games yet. type 'new' to create one, or 'help'.\n"
        lines = ["games:"]
        for room in self.rooms.values():
            spec = f" ({len(room.spectators)} spectating)" if room.spectators else ""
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
                lines.append(f"  #{room.id}  in progress: {', '.join(players)}{spec}")
            else:
                parts = [c.name for c in room.clients]
                if room.bots:
                    parts.append(f"{room.bots} bot" + ("s" if room.bots != 1 else ""))
                lines.append(f"  #{room.id}  open ({room.total_players}/{MAX_PLAYERS}): {', '.join(parts)}{spec}")
        open_rooms = [r for r in self.rooms.values() if not r.is_playing and r.total_players < MAX_PLAYERS]
        if len(open_rooms) == 1:
            lines.append(
                f"type 'join' (or 'join {open_rooms[0].id}'), 'spectate [id]', 'new', 'list', or 'help'."
            )
        elif open_rooms:
            lines.append("type 'join <id>', 'spectate <id>', 'new', 'list', or 'help'.")
        else:
            lines.append("type 'new' to create a game, 'spectate [id]' to watch, 'join <id>' to rejoin, or 'help'.")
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
        if client.spectating is not None:
            if client.spectating.is_playing:
                return ""
            return f"spectating #{client.spectating.id}> "
        return "lobby> "

    def _send_prompt(self, client: LobbyClient) -> None:
        prompt = self._prompt(client)
        if prompt and not client.send(prompt):
            self._drop_client(client)

    def _broadcast_room(self, room: Room, text: str, exclude: LobbyClient | None = None) -> None:
        for other in list(room.clients):
            if other is exclude:
                continue
            if not other.send(f"\n{text}\nroom #{room.id}> "):
                self._drop_client(other)
        if not room.is_playing:
            for spec in list(room.spectators):
                if spec is exclude:
                    continue
                if not spec.send(f"\n{text}\nspectating #{room.id}> "):
                    self._drop_client(spec)

    def _close_open_room(self, room: Room) -> None:
        self.rooms.pop(room.id, None)
        specs = list(room.spectators)
        room.spectators.clear()
        if specs:
            listing = self._games_listing()
            for spec in specs:
                spec.spectating = None
                if not spec.send(f"\ngame #{room.id} closed (no players left).\n" + listing + "lobby> "):
                    self._drop_client(spec)

    def _drop_client(self, client: LobbyClient) -> None:
        if client.conn in self.clients:
            del self.clients[client.conn]
        spec_room = client.spectating
        if spec_room is not None:
            client.spectating = None
            if client in spec_room.spectators:
                spec_room.spectators.remove(client)
            if spec_room.match is not None:
                spec_room.match.remove_spectator(client, announce=True)
            elif spec_room.clients or spec_room.spectators:
                self._broadcast_room(
                    spec_room, f"{client.name} stopped spectating {self._room_summary(spec_room)}"
                )
        room = client.room
        if room is not None:
            client.room = None
            if client in room.clients:
                room.clients.remove(client)
            if room.clients:
                print(f"{client.name} left game #{room.id}", file=sys.stderr)
                self._broadcast_room(room, f"{client.name} left {self._room_summary(room)}")
            elif not room.is_playing:
                self._close_open_room(room)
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
                client.send(f"game #{room.id} is already in progress (type 'spectate {room.id}' to watch)\n")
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

    def _spectate_room(self, client: LobbyClient, room: Room) -> None:
        if room.is_playing:
            assert room.match is not None
            note = f"spectating game #{room.id} (type 'leave' to return to lobby, 'help' for commands)"
            if not room.match.add_spectator(client, note=note, announce=True):
                client.send(f"game #{room.id} just finished\n")
                self._send_prompt(client)
                return
            if client not in room.spectators:
                room.spectators.append(client)
            client.spectating = room
            print(f"{client.name} spectating game #{room.id}", file=sys.stderr)
            return

        if client not in room.spectators:
            room.spectators.append(client)
        client.spectating = room
        summary = self._room_summary(room)
        print(f"{client.name} spectating open game #{room.id}", file=sys.stderr)
        self._broadcast_room(room, f"{client.name} is spectating {summary}", exclude=client)
        client.send(
            f"spectating {summary}\n"
            "commands: play, who, leave, quit, help\n"
        )
        self._send_prompt(client)

    def _resolve_spectate_target(self, client: LobbyClient, args: list[str]) -> Room | None:
        if args:
            raw_id = args[0].lstrip("#")
            if not raw_id.isdigit():
                client.send(f"invalid game id {args[0]!r}\n")
                self._send_prompt(client)
                return None
            room = self.rooms.get(int(raw_id))
            if room is None:
                client.send(f"no game #{raw_id}\n")
                self._send_prompt(client)
                return None
            return room

        if len(self.rooms) == 1:
            return next(iter(self.rooms.values()))
        playing = [r for r in self.rooms.values() if r.is_playing]
        if len(playing) == 1:
            return playing[0]
        if not self.rooms:
            client.send("no games to spectate. type 'new' to create one.\n")
            self._send_prompt(client)
            return None
        client.send("which game? e.g. 'spectate 1'\n" + self._games_listing())
        self._send_prompt(client)
        return None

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
        if cmd in ("spectate", "spec", "watch", "w"):
            target = self._resolve_spectate_target(client, args)
            if target is not None:
                self._spectate_room(client, target)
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
        for spec in list(room.spectators):
            match.add_spectator(spec)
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
        exited = False
        try:
            exited = match.run() is None
        except Disconnected:
            pass
        finally:
            self._finish_room_match(room, match, to_lobby=exited)

    def _finish_room_match(self, room: Room, match: Match, to_lobby: bool = False) -> None:
        returning = match.detach_humans()
        with self._lock:
            if self._closed:
                for _, conn, _ in returning:
                    _close_quietly(conn)
                return
            self._finished.append((room, returning, to_lobby))
        self._wake()

    def _drain_finished(self) -> None:
        with self._lock:
            finished, self._finished = self._finished, []
        for room, returning, to_lobby in finished:
            room.match = None
            room.thread = None
            if not returning:
                self.rooms.pop(room.id, None)
                specs = list(room.spectators)
                room.spectators.clear()
                if specs:
                    listing = self._games_listing()
                    for spec in specs:
                        spec.spectating = None
                        if not spec.send(f"game #{room.id} ended.\n" + listing + "lobby> "):
                            self._drop_client(spec)
                print(f"game #{room.id} finished with no players remaining", file=sys.stderr)
                continue
            if to_lobby:
                self.rooms.pop(room.id, None)
                print(f"game #{room.id} exited; {len(returning)} player(s) back in lobby", file=sys.stderr)
                returned: list[LobbyClient] = []
                for name, conn, buf in returning:
                    conn.settimeout(None)
                    c = LobbyClient(conn, ("", 0), buf=buf, name=name, room=None)
                    self.clients[conn] = c
                    returned.append(c)
                specs = list(room.spectators)
                room.spectators.clear()
                for spec in specs:
                    spec.spectating = None
                    returned.append(spec)
                listing = self._games_listing()
                for c in returned:
                    if not c.send(listing + "lobby> "):
                        self._drop_client(c)
                    elif b"\n" in c.buf:
                        self._process_lines(c)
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
            for spec in list(room.spectators):
                if not spec.send(
                    f"game #{room.id} finished — spectating {summary}\n"
                    "type 'play' to join next game, 'leave' for lobby, or 'quit'.\n"
                    f"spectating #{room.id}> "
                ):
                    self._drop_client(spec)
                elif b"\n" in spec.buf:
                    self._process_lines(spec)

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
                self._close_open_room(room)
            client.send(f"left game #{room.id}.\n" + self._games_listing())
            self._send_prompt(client)
            return
        if cmd in ("spectate", "spec", "watch", "w"):
            if args:
                raw_id = args[0].lstrip("#")
                if not raw_id.isdigit():
                    client.send(f"invalid game id {args[0]!r}\n")
                    self._send_prompt(client)
                    return
                target = self.rooms.get(int(raw_id))
                if target is None:
                    client.send(f"no game #{raw_id}\n")
                    self._send_prompt(client)
                    return
            else:
                target = room
            if target is room and len(room.clients) == 1:
                client.send(f"you are the only player in game #{room.id}\n")
                self._send_prompt(client)
                return
            room.clients.remove(client)
            client.room = None
            if room.clients:
                self._broadcast_room(room, f"{client.name} left {self._room_summary(room)}")
            else:
                self._close_open_room(room)
            self._spectate_room(client, target)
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
            if args:
                if args[0].lower() == "all":
                    count = room.bots
                elif not args[0].isdigit() or int(args[0]) < 1:
                    client.send("usage: unbot [count]\n")
                    self._send_prompt(client)
                    return
                else:
                    count = int(args[0])
            else:
                count = 1
            if room.bots == 0:
                client.send(f"there are no bots in game #{room.id}\n")
                self._send_prompt(client)
                return
            room.bots = max(0, room.bots - count)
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

    def _handle_spectating(self, client: LobbyClient, raw: str) -> None:
        room = client.spectating
        assert room is not None
        tokens = raw.split()
        if not tokens:
            self._send_prompt(client)
            return
        cmd = tokens[0].lower()

        if cmd in ("help", "h", "?"):
            client.send(SPECTATE_HELP)
            self._send_prompt(client)
            return
        if cmd in ("board", "b", "look", "clear", "cls"):
            if room.match is not None:
                client.send(room.match.spectator_screen(bot_mode=client.bot_mode))
            else:
                client.send(self._room_summary(room) + "\n")
                self._send_prompt(client)
            return
        if cmd in ("who", "status", "info"):
            if room.match is not None:
                names = [s.name + (" (bot)" if s.is_bot else "") for s in room.match.seats]
                specs = [c.name for c in room.spectators]
                line = f"game #{room.id} in progress: {', '.join(names)}"
                if specs:
                    line += f" | spectating: {', '.join(specs)}"
                client.send(line + "\n")
            else:
                client.send(self._room_summary(room) + "\n")
                self._send_prompt(client)
            return
        if cmd in ("leave", "back", "exit", "lobby"):
            client.spectating = None
            if client in room.spectators:
                room.spectators.remove(client)
            if room.match is not None:
                room.match.remove_spectator(client, announce=True)
            else:
                self._broadcast_room(room, f"{client.name} stopped spectating {self._room_summary(room)}")
            prefix = CLEAR if room.is_playing else ""
            client.send(f"{prefix}stopped spectating game #{room.id}.\n" + self._games_listing())
            self._send_prompt(client)
            return
        if cmd in ("play", "join", "j"):
            if room.is_playing:
                client.send(
                    f"game #{room.id} is already in progress — you can join once it finishes, or type 'leave'\n"
                )
                return
            if room.total_players >= MAX_PLAYERS:
                client.send(f"game #{room.id} is full ({MAX_PLAYERS}/{MAX_PLAYERS})\n")
                self._send_prompt(client)
                return
            client.spectating = None
            if client in room.spectators:
                room.spectators.remove(client)
            self._join_room(client, room)
            return
        if cmd in ("quit", "q"):
            client.send("bye!\n")
            self._drop_client(client)
            return

        client.send("spectating — type 'leave' for lobby, 'clear' to redraw, or 'help'\n")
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
            elif client.spectating is not None:
                self._handle_spectating(client, line)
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
