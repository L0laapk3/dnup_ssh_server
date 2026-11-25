"""A simple heuristic computer player."""

from __future__ import annotations

import random
from collections.abc import Sequence

from .engine import Action, Card, Game, Play, rotate_all

WIN = -1000.0


def _spread(cards: Sequence[Card]) -> float:
    # Each distinct value needs at least one turn to shed; extra cards are a mild burden.
    return len({c.top for c in cards}) + 0.2 * len(cards)


def hand_cost(cards: Sequence[Card]) -> float:
    if not cards:
        return 0.0
    return min(_spread(cards), _spread(rotate_all(cards)) + 1)


def _beat_chance(game: Game, value: int, size: int) -> float:
    """Rough odds that a freshly played set gets beaten before it is discarded."""
    if game.two_player:
        threats = 2
    else:
        threats = sum(1 for p in range(game.n) if p != game.active and p not in game.finished)
    higher = (10 - value) / 9
    per_size = {1: 0.6, 2: 0.35, 3: 0.15}.get(size, 0.05)
    return 1 - (1 - higher * per_size) ** threats


def evaluate(game: Game, action: Action) -> float:
    me = game.active
    sim = game.clone()
    sim.apply(action)
    hand = sim.hands[me]

    if not hand:
        return WIN

    cost = hand_cost(hand)
    if isinstance(action, Play):
        risk = _beat_chance(game, action.cards[0].top, len(action.cards))
        cost = (1 - risk) * cost + risk * hand_cost(hand + rotate_all(action.cards))

    for p in range(game.n):
        if p != me:
            cost -= 0.4 * (len(sim.hands[p]) - len(game.hands[p]))
    return cost


def choose(game: Game, rng: random.Random) -> Action:
    actions = game.legal_actions()
    return min(actions, key=lambda a: evaluate(game, a) + rng.uniform(0, 0.15))
