"""Rules engine for dnup (Kei Kajino & Gilles-Romain Fonteny)."""

from __future__ import annotations

import itertools
import random
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

LETTERS = "DNUP"
TOKENS_TO_WIN = 4
ROUNDS_TO_WIN_2P = 2
MIN_PLAYERS, MAX_PLAYERS = 2, 5

# Official 40-card deck grouped by setup symbol (3-, 4-, and 5-dot markers):
#   2 players: 26 cards (13 each) — no setup symbol
#   3 players: 30 cards (10 each) — add 3-dot cards
#   4 players: 36 cards (9 each)  — add 4-dot cards
#   5 players: 40 cards (8 each)  — add 5-dot cards
# Some value pairs appear twice across the deck; only the single 1/5 card is starred.
DECK: dict[int, list[tuple[int, int]]] = {
    # No setup symbol, used at every player count (26 cards).
    2: [
        (1, 5), (1, 6), (1, 6), (1, 7), (1, 7), (1, 8), (1, 9),
        (2, 4), (2, 4), (2, 5), (2, 5), (2, 6), (2, 9), (2, 10),
        (3, 4), (3, 5), (3, 6), (3, 7), (3, 8), (3, 9),
        (4, 6), (4, 7), (4, 8), (5, 7), (5, 8), (6, 7),
    ],
    # 3-dot setup symbol (4 cards).
    3: [(1, 10), (2, 8), (3, 6), (4, 5)],
    # 4-dot setup symbol (6 cards).
    4: [(1, 8), (1, 9), (2, 6), (2, 7), (3, 4), (3, 5)],
    # 5-dot setup symbol (4 cards).
    5: [(3, 10), (4, 9), (5, 8), (6, 7)],
}
STAR = frozenset((1, 5))


def deck_for(players: int) -> list[tuple[int, int]]:
    if players == 2:
        return list(DECK[2])
    return [pair for symbol, pairs in DECK.items() if symbol <= players for pair in pairs]


@dataclass(frozen=True, order=True)
class Card:
    top: int
    bottom: int

    @property
    def star(self) -> bool:
        return frozenset((self.top, self.bottom)) == STAR

    def rotated(self) -> Card:
        return Card(self.bottom, self.top)


def rotate_all(cards: Sequence[Card]) -> list[Card]:
    return [c.rotated() for c in cards]


@dataclass
class Area:
    label: str
    owner: int
    slot: int
    cards: list[Card] = field(default_factory=list)

    @property
    def value(self) -> int:
        return self.cards[0].top

    @property
    def size(self) -> int:
        return len(self.cards)


@dataclass(frozen=True)
class Play:
    cards: tuple[Card, ...]


@dataclass(frozen=True)
class Add:
    label: str
    card: Card


@dataclass(frozen=True)
class Take:
    label: str


@dataclass(frozen=True)
class Rotate:
    pass


Action = Play | Add | Take | Rotate


class Illegal(Exception):
    pass


def plain_cards(cards: Sequence[Card]) -> str:
    return " ".join(f"{c.top}/{c.bottom}" for c in cards)


class Game:
    def __init__(
        self,
        names: Sequence[str],
        rng: random.Random,
        fmt: Callable[[Sequence[Card]], str] = plain_cards,
    ):
        if not MIN_PLAYERS <= len(names) <= MAX_PLAYERS:
            raise ValueError(f"dnup needs {MIN_PLAYERS}-{MAX_PLAYERS} players")
        self.names = list(names)
        self.n = len(names)
        self.two_player = self.n == 2
        self.rng = rng
        self.fmt = fmt
        # Letter tokens with 3+ players, round wins with 2.
        self.tokens = [0] * self.n
        self.round = 0
        self.orders: list[tuple[int, ...]] = [
            (0, *p) for p in itertools.permutations(range(1, self.n))
        ]
        self.rng.shuffle(self.orders)
        self.order: tuple[int, ...] = self.orders[0]
        self.winner: int | None = None
        self.round_over = True
        self.hands: list[list[Card]] = [[] for _ in range(self.n)]
        self.areas: list[Area] = []
        self.finished: list[int] = []
        self.discarded = 0
        self.starter = 0
        self.active = 0
        self.slot = 0
        self._started = False

    @property
    def game_over(self) -> bool:
        return self.winner is not None

    @property
    def target(self) -> int:
        return ROUNDS_TO_WIN_2P if self.two_player else TOKENS_TO_WIN

    def clone(self) -> Game:
        g = object.__new__(Game)
        g.__dict__.update(self.__dict__)
        g.tokens = list(self.tokens)
        g.hands = [list(h) for h in self.hands]
        g.areas = [Area(a.label, a.owner, a.slot, list(a.cards)) for a in self.areas]
        g.finished = list(self.finished)
        g.fmt = plain_cards
        return g

    # Setup and turn order

    def new_round(self) -> list[str]:
        self.round += 1
        self.order = self.orders[(self.round - 1) % len(self.orders)]
        cards = [Card(a, b) if self.rng.random() < 0.5 else Card(b, a) for a, b in deck_for(self.n)]
        self.rng.shuffle(cards)
        per = len(cards) // self.n
        self.hands = [sorted(cards[i * per : (i + 1) * per]) for i in range(self.n)]

        slots = 2 if self.two_player else 1
        self.areas = [
            Area(chr(ord("A") + i * slots + s), p, s)
            for i, p in enumerate(self.order)
            for s in range(slots)
        ]
        self.finished = []
        self.discarded = 0
        self.round_over = False
        self._started = False
        self.starter = next(p for p, h in enumerate(self.hands) if any(c.star for c in h))

        msg = f"round {self.round}: {self.names[self.starter]} holds the ★ {self.fmt([Card(1, 5)])} and starts"
        if self.two_player:
            start_area = self.area_of(self.starter, 1)
            msg += f" with a single turn in {self.slot_desc(start_area)}"
        order_str = " → ".join(self.names[p] for p in self.order)
        return [msg, f"turn order: {order_str}"]

    def area(self, label: str) -> Area | None:
        label = label.upper()
        return next((a for a in self.areas if a.label == label), None)

    def area_of(self, player: int, slot: int = 0) -> Area:
        return next(a for a in self.areas if a.owner == player and a.slot == slot)

    @property
    def current_area(self) -> Area:
        return self.area_of(self.active, self.slot)

    def slot_desc(self, a: Area) -> str:
        return f"area {a.slot + 1} [{a.label}]"

    def area_name(self, a: Area) -> str:
        name = self.names[a.owner]
        return f"{name}'s {self.slot_desc(a)}" if self.two_player else name

    def set_name(self, a: Area) -> str:
        where = f" in {self.slot_desc(a)}" if self.two_player else ""
        return f"{self.names[a.owner]}'s set{where}"

    def _advance(self) -> None:
        if not self._started:
            self._started = True
            self.active = self.starter
            self.slot = 1 if self.two_player else 0
        elif self.two_player:
            if self.slot == 0:
                self.slot = 1
            else:
                idx = self.order.index(self.active)
                self.active, self.slot = self.order[(idx + 1) % self.n], 0
        else:
            idx = self.order.index(self.active)
            self.active = self.order[(idx + 1) % self.n]

    def begin_turn(self) -> list[str]:
        """Move to the next turn and perform its discard step."""
        msgs = []
        while True:
            self._advance()
            area = self.current_area
            if area.cards:
                where = f" from {self.slot_desc(area)}" if self.two_player else ""
                msgs.append(f"{self.names[self.active]} discards {self.fmt(area.cards)}{where}")
                self.discarded += area.size
                area.cards = []
            if self.active not in self.finished:
                return msgs

    # Validation

    def _clash(self, size: int, exclude: Area) -> Area | None:
        return next((a for a in self.areas if a is not exclude and a.size == size), None)

    def validate(self, action: Action) -> Area | None:
        """Raise Illegal if the action is not allowed; return the set it would beat."""
        if self.round_over:
            raise Illegal("the round is over")
        hand = self.hands[self.active]

        match action:
            case Play(cards):
                if not cards:
                    raise Illegal("play no cards")
                if not (Counter(cards) <= Counter(hand)):
                    raise Illegal("play cards not in hand")
                value = cards[0].top
                if any(c.top != value for c in cards):
                    raise Illegal("a set must be cards of the same value")
                own = self.current_area
                clash = self._clash(len(cards), own)
                if clash and clash.value >= value:
                    raise Illegal(
                        f"{self.area_name(clash)} already has a set of {clash.size} "
                        f"with value {clash.value}; yours must be higher"
                    )
                return clash

            case Add(label, card):
                target = self._target_set(label)
                if card not in hand:
                    raise Illegal("add a card not in hand")
                if card.top != target.value:
                    raise Illegal(f"the card must match the set's value ({target.value})")
                clash = self._clash(target.size + 1, target)
                if clash and clash.value >= target.value:
                    raise Illegal(
                        f"the set would grow to {target.size + 1} cards, but "
                        f"{self.area_name(clash)} has a set of {clash.size} "
                        f"with value {clash.value}"
                    )
                return clash

            case Take(label):
                self._target_set(label)
                return None

            case Rotate():
                return None

        raise Illegal("unknown action")

    def _target_set(self, label: str) -> Area:
        target = self.area(label)
        if target is None:
            raise Illegal(f"no set labelled {label.upper()}")
        if not target.cards:
            raise Illegal(f"there is no set at {target.label}")
        if target is self.current_area:
            raise Illegal(
                "you cannot use the active play area's own set"
                if self.two_player
                else "that set is yours; you can only use an opponent's set"
            )
        return target

    def is_legal(self, action: Action) -> bool:
        try:
            self.validate(action)
        except Illegal:
            return False
        return True

    def legal_actions(self) -> list[Action]:
        hand = self.hands[self.active]
        actions: list[Action] = [Rotate()]
        for _, group in itertools.groupby(hand, key=lambda c: c.top):
            group = list(group)
            for k in range(1, len(group) + 1):
                actions += [Play(combo) for combo in itertools.combinations(group, k)]
        for a in self.areas:
            if a.cards and a is not self.current_area:
                actions.append(Take(a.label))
                actions += [Add(a.label, c) for c in hand if c.top == a.value]
        return [a for a in dict.fromkeys(actions) if self.is_legal(a)]

    # Applying actions

    def apply(self, action: Action) -> list[str]:
        clash = self.validate(action)
        p = self.active
        name = self.names[p]
        hand = self.hands[p]
        msgs = []

        match action:
            case Play(cards):
                for c in cards:
                    hand.remove(c)
                self.current_area.cards = list(cards)
                where = f" in {self.slot_desc(self.current_area)}" if self.two_player else ""
                msgs.append(f"{name} plays {self.fmt(cards)}{where}")
            case Add(label, card):
                target = self.area(label)
                hand.remove(card)
                target.cards.append(card)
                msgs.append(f"{name} adds {self.fmt([card])} to {self.set_name(target)}")
            case Take(label):
                target = self.area(label)
                taken, target.cards = target.cards, []
                hand += rotate_all(taken)
                msgs.append(
                    f"{name} takes {self.fmt(taken)} from {self.set_name(target)}, "
                    f"turning them into {self.fmt(rotate_all(taken))}"
                )
            case Rotate():
                self.hands[p] = rotate_all(hand)
                msgs.append(f"{name} rotates their whole hand")

        if clash:
            msgs.append(self._beat(clash))
        for h in self.hands:
            h.sort()
        msgs += self._check_finish(p)
        return msgs

    def _beat(self, area: Area) -> str:
        owner = area.owner
        cards, area.cards = area.cards, []
        label = f"{self.names[owner]}'s {self.fmt(cards)}"
        if self.two_player:
            label += f" ({self.slot_desc(area)})"
        if owner in self.finished:
            self.discarded += len(cards)
            return f"  {label} is beaten and discarded"
        self.hands[owner] += rotate_all(cards)
        return f"  {label} is beaten and goes back to their hand as {self.fmt(rotate_all(cards))}"

    def _check_finish(self, p: int) -> list[str]:
        if self.hands[p]:
            return []
        name = self.names[p]

        if self.two_player:
            self.tokens[p] += 1
            self.round_over = True
            if self.tokens[p] >= ROUNDS_TO_WIN_2P:
                self.winner = p
            return [f"{name} played their last card and wins the round ({self.tokens[p]}/2)"]

        self.finished.append(p)
        if len(self.finished) == 1:
            self.tokens[p] += 2
            msg = f"{name} played their last card first: +2 letter tokens"
        else:
            self.tokens[p] += 1
            self.round_over = True
            msg = f"{name} played their last card second: +1 letter token, the round is over"
        if self.tokens[p] >= TOKENS_TO_WIN:
            self.winner = p
            self.round_over = True
        return [msg]
