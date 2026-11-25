import itertools
import math
import random
from collections import Counter

import pytest

from dnup import bot
from dnup.engine import (
    Add,
    Card,
    Game,
    Illegal,
    Play,
    Rotate,
    Take,
    deck_for,
    STAR,
)
from dnup.cli import parse
from dnup.render import Painter


def C(top, bottom):
    return Card(top, bottom)


def setup(n, hands, sets=None, active=0, slot=0):
    """A game mid-round with the given hands and {label: cards} sets on the table."""
    g = Game([f"p{i}" for i in range(n)], random.Random(0))
    g.orders = [tuple(range(n))]
    g.new_round()
    g.hands = [sorted(h) for h in hands]
    for a in g.areas:
        a.cards = list((sets or {}).get(a.label, []))
    g.active, g.slot, g._started = active, slot, True
    return g


@pytest.mark.parametrize("n,size,per", [(2, 26, 13), (3, 30, 10), (4, 36, 9), (5, 40, 8)])
def test_deck_sizes(n, size, per):
    deck = deck_for(n)
    assert len(deck) == size == per * n
    assert all(1 <= a < b <= 10 for a, b in deck)
    assert sum(frozenset(pair) == STAR for pair in deck) == 1


def test_deck_value_distribution():
    expected = {
        2: {1: 7, 2: 7, 3: 6, 4: 6, 5: 6, 6: 6, 7: 6, 8: 4, 9: 3, 10: 1},
        3: {1: 8, 2: 8, 3: 7, 4: 7, 5: 7, 6: 7, 7: 6, 8: 5, 9: 3, 10: 2},
        4: {1: 10, 2: 10, 3: 9, 4: 8, 5: 8, 6: 8, 7: 7, 8: 6, 9: 4, 10: 2},
        5: {1: 10, 2: 10, 3: 10, 4: 9, 5: 9, 6: 9, 7: 8, 8: 7, 9: 5, 10: 3},
    }
    for n, counts in expected.items():
        faces = Counter(v for pair in deck_for(n) for v in pair)
        assert faces == counts


def test_duplicate_cards_in_hand_can_be_played_together():
    g = setup(3, [[C(1, 7), C(1, 7), C(4, 6)], [C(9, 9)], [C(9, 9)]], {"B": [C(1, 6)]})
    pair = Play((C(1, 7), C(1, 7)))
    assert g.is_legal(pair)
    assert not g.is_legal(Play((C(1, 7), C(1, 7), C(1, 7))))
    assert parse("play 1 2", g) == pair
    assert parse("add b", g) == Add("B", C(1, 7))
    legal = g.legal_actions()
    assert len(legal) == len(set(legal))
    assert pair in legal
    g.apply(pair)
    assert g.area("A").cards == [C(1, 7), C(1, 7)]
    assert g.hands[0] == [C(4, 6)]


def test_rulebook_play_example():
    # A 1-card set of 7 and a 3-card set of 6 are on the table.
    hand = [C(1, 5), C(1, 7), C(1, 10), C(3, 7), C(5, 2), C(5, 7), C(8, 2), C(9, 3)]
    g = setup(3, [hand, [C(2, 2)] * 3, [C(4, 4)]],
              {"B": [C(7, 4)], "C": [C(6, 1), C(6, 2), C(6, 3)]})
    assert not g.is_legal(Play((C(1, 5), C(1, 7), C(1, 10))))
    assert not g.is_legal(Play((C(3, 7),)))
    assert g.is_legal(Play((C(5, 2), C(5, 7))))
    assert g.is_legal(Play((C(8, 2),)))
    assert g.is_legal(Play((C(9, 3),)))
    assert not g.is_legal(Play((C(5, 2),)))
    assert not g.is_legal(Play((C(5, 2), C(8, 2))))


def test_beaten_set_returns_rotated():
    g = setup(3, [[C(8, 2), C(1, 1)], [C(2, 2)], [C(4, 4)]], {"B": [C(7, 4)]})
    g.apply(Play((C(8, 2),)))
    assert g.area("A").cards == [C(8, 2)]
    assert g.area("B").cards == []
    assert C(4, 7) in g.hands[1]


def test_equal_value_does_not_beat():
    g = setup(3, [[C(7, 2), C(1, 1)], [C(2, 2)], [C(4, 4)]], {"B": [C(7, 4)]})
    with pytest.raises(Illegal):
        g.validate(Play((C(7, 2),)))


def test_rulebook_add_examples():
    hand = [C(3, 7), C(5, 2), C(1, 1)]
    g = setup(3, [hand, [C(9, 9)], [C(9, 9)]],
              {"B": [C(5, 4), C(5, 8)], "C": [C(3, 4)]})
    # Adding a 3 would make a size-2 set of 3 next to a size-2 set of 5.
    assert not g.is_legal(Add("C", C(3, 7)))

    g = setup(3, [hand, [C(9, 9)], [C(9, 9)]],
              {"B": [C(5, 8)], "C": [C(3, 4), C(3, 6)]})
    g.apply(Add("B", C(5, 2)))
    assert [c.top for c in g.area("B").cards] == [5, 5]
    assert g.area("C").cards == []
    assert C(4, 3) in g.hands[2] and C(6, 3) in g.hands[2]


def test_add_needs_matching_value_and_opponent():
    g = setup(3, [[C(4, 1), C(5, 1)], [C(9, 9)], [C(9, 9)]],
              {"A": [C(5, 2)], "B": [C(5, 3)]})
    assert not g.is_legal(Add("B", C(4, 1)))
    assert not g.is_legal(Add("A", C(5, 1)))
    assert g.is_legal(Add("B", C(5, 1)))
    assert not g.is_legal(Take("A"))


def test_take_and_rotate():
    g = setup(3, [[C(1, 9)], [C(9, 9)], [C(9, 9)]], {"B": [C(2, 5), C(2, 7), C(2, 9)]})
    g.apply(Take("B"))
    assert sorted(c.top for c in g.hands[0]) == [1, 5, 7, 9]
    g.active = 0
    g.apply(Rotate())
    assert sorted(c.top for c in g.hands[0]) == [2, 2, 2, 9]


def test_three_player_round_end():
    g = setup(3, [[C(9, 1)], [C(2, 3), C(4, 4)], [C(6, 1), C(6, 2), C(8, 8)]])
    g.apply(Play((C(9, 1),)))
    assert g.tokens == [2, 0, 0] and g.finished == [0] and not g.round_over

    g.begin_turn()
    assert g.active == 1
    g.apply(Rotate())
    g.begin_turn()
    assert g.active == 2
    g.apply(Play((C(6, 1), C(6, 2))))
    # Player 0 is out: their set is discarded and their turn skipped.
    g.begin_turn()
    assert g.active == 1 and g.area("A").cards == []

    g.apply(Play((C(4, 4),)))
    g.begin_turn()
    g.apply(Play((C(8, 8),)))
    assert g.round_over and g.tokens == [2, 0, 1]
    assert C(4, 4) in g.hands[1]


def test_finished_players_beaten_set_is_discarded():
    g = setup(3, [[C(5, 1)], [C(7, 3), C(1, 1)], [C(2, 2)]])
    g.apply(Play((C(5, 1),)))
    g.begin_turn()
    g.apply(Play((C(7, 3),)))
    assert g.area("A").cards == [] and g.hands[0] == []


def test_reaching_four_tokens_wins_immediately():
    g = setup(3, [[C(5, 1)], [C(7, 3)], [C(2, 2)]])
    g.tokens = [2, 3, 0]
    g.apply(Play((C(5, 1),)))
    assert g.winner == 0 and g.round_over


def test_two_player_turn_order():
    g = Game(["a", "b"], random.Random(3))
    g.new_round()
    order = []
    for _ in range(5):
        g.begin_turn()
        order.append((g.active, g.slot))
        g.apply(Rotate())
    s, o = g.starter, 1 - g.starter
    assert order == [(s, 1), (o, 0), (o, 1), (s, 0), (s, 1)]


def test_two_player_own_sets_conflict():
    # FAQ: playing your last card in area 2 can bounce your own area 1 set back.
    g = setup(2, [[C(6, 2)], [C(9, 9)]], {"A": [C(3, 8)]}, active=0, slot=1)
    g.apply(Play((C(6, 2),)))
    assert g.hands[0] == [C(8, 3)] and not g.round_over

    g = setup(2, [[C(6, 2)], [C(9, 9)]], {"A": [C(8, 3)]}, active=0, slot=1)
    assert not g.is_legal(Play((C(6, 2),)))


def test_two_player_add_and_take_own_other_area():
    # In 2-player mode, while acting in area 2 [B], you can add to or take from your own area 1 [A].
    g = setup(
        2,
        [[C(5, 7), C(1, 2)], [C(9, 9)]],
        {"A": [C(5, 4)], "C": [C(3, 6), C(3, 8)]},
        active=0,
        slot=1,
    )
    add_own = Add("A", C(5, 7))
    assert g.is_legal(add_own)
    assert add_own in g.legal_actions()
    assert parse("add", g) == add_own
    assert parse("add A 2", g) == add_own
    msgs = g.apply(add_own)
    assert "area 1 [A]" in msgs[0]
    assert [c.top for c in g.area("A").cards] == [5, 5]
    # Growing area 1 to size 2 of 5s beats opponent's size-2 set of 3s.
    assert g.area("C").cards == []
    assert C(6, 3) in g.hands[1] and C(8, 3) in g.hands[1]

    # Blocked if growing your own area would clash with a higher/equal set of the new size.
    g2 = setup(
        2,
        [[C(5, 7), C(1, 2)], [C(9, 9)]],
        {"A": [C(5, 4)], "C": [C(7, 6), C(7, 8)]},
        active=0,
        slot=1,
    )
    assert not g2.is_legal(Add("A", C(5, 7)))

    # You can also take from your own other play area, rotating the cards into your hand.
    g3 = setup(2, [[C(1, 2)], [C(9, 9)]], {"A": [C(5, 4)]}, active=0, slot=1)
    assert g3.is_legal(Take("A"))
    assert Take("A") in g3.legal_actions()
    assert parse("take", g3) == Take("A")
    g3.apply(Take("A"))
    assert g3.area("A").cards == []
    assert C(4, 5) in g3.hands[0]

    # You still cannot add to or take from the active play area itself.
    g4 = setup(2, [[C(5, 7)], [C(9, 9)]], {"B": [C(5, 4)]}, active=0, slot=1)
    assert not g4.is_legal(Add("B", C(5, 7)))
    assert not g4.is_legal(Take("B"))


def test_two_player_round_win():
    g = setup(2, [[C(6, 2)], [C(9, 9)]], active=0, slot=1)
    g.apply(Play((C(6, 2),)))
    assert g.round_over and g.tokens == [1, 0] and g.winner is None
    g.tokens = [1, 0]
    g = setup(2, [[C(6, 2)], [C(9, 9)]], active=0, slot=1)
    g.tokens = [1, 0]
    g.apply(Play((C(6, 2),)))
    assert g.winner == 0


def test_two_player_area_and_slot_display():
    g = setup(2, [[C(6, 2), C(1, 5)], [C(3, 8), C(9, 9)]], {"C": [C(4, 7)]}, active=1, slot=1)
    board = Painter(color=False).board(g, viewer=1)
    assert "area 1 [A], area 2 [B]" in board
    assert "area 1 [C], area 2 [D]  ◂ playing area 2 [D]" in board
    assert "C p1 (area 1)" in board

    play_msgs = g.apply(Play((C(9, 9),)))
    assert "area 2 [D]" in play_msgs[0]
    assert "area 1 [C]" in play_msgs[1]

    g.area("A").cards = [C(2, 5)]
    discard_msgs = g.begin_turn()
    assert "from area 1 [A]" in discard_msgs[0]


@pytest.mark.parametrize("n", [2, 3, 4, 5])
def test_player_order_permutations_loop_each_round(n):
    g = Game([f"p{i}" for i in range(n)], random.Random(42))
    expected_all = {(0, *p) for p in itertools.permutations(range(1, n))}
    assert len(g.orders) == math.factorial(n - 1)
    assert set(g.orders) == expected_all

    # Every cyclic rotation is unique, and rounds step through all (n-1)! then loop back.
    seen = []
    total = len(g.orders) + 3
    for _ in range(total):
        g.new_round()
        seen.append(g.order)
    assert seen == [g.orders[i % len(g.orders)] for i in range(total)]


def test_turn_order_follows_round_permutation():
    g = Game(["alice", "bob", "cleo"], random.Random(0))
    g.orders = [(2, 0, 1), (1, 2, 0)]

    msgs = g.new_round()
    assert g.order == (2, 0, 1)
    assert "cleo → alice → bob" in msgs[1]
    assert [a.owner for a in g.areas] == [2, 0, 1]

    turns = []
    for _ in range(4):
        g.begin_turn()
        turns.append(g.active)
        g.apply(Rotate())
    start_idx = g.order.index(g.starter)
    assert turns == [g.order[(start_idx + k) % 3] for k in range(4)]

    msgs2 = g.new_round()
    assert g.order == (1, 2, 0)
    assert "bob → cleo → alice" in msgs2[1]
    assert [a.owner for a in g.areas] == [1, 2, 0]

    board = Painter(color=False).board(g, viewer=0)
    assert board.index("bob") < board.index("cleo") < board.index("alice")


def test_inline_cards_show_full_card_and_colors():
    cards = [C(6, 4), C(10, 1)]
    plain = Painter(color=False).cards_inline(cards)
    assert plain == "6/4 10/1"

    colored = Painter(color=True).cards_inline([C(6, 4)])
    from dnup.render import BOLD, COLORS, DIM, RESET

    assert colored == (
        f"{COLORS[5]}{BOLD}6{RESET}"
        f"{DIM}/{RESET}"
        f"{COLORS[3]}{DIM}4{RESET}"
    )

    g = setup(2, [[C(6, 4), C(1, 5)], [C(9, 2)]], {"C": [C(4, 7)]}, active=0, slot=0)
    msgs = g.apply(Play((C(6, 4),)))
    assert "6/4" in msgs[0]
    assert "4/7" in msgs[1] and "7/4" in msgs[1]

    colored_game = Game(["alice", "bob"], random.Random(0), Painter(color=True).cards_inline)
    round_msg = colored_game.new_round()[0]
    assert Painter(color=True).cards_inline([C(1, 5)]) in round_msg


def test_finished_player_spectates_all_hands():
    g = setup(
        3,
        [[C(9, 1)], [C(2, 3), C(4, 7)], [C(6, 5), C(8, 10)]],
        active=0,
    )
    g.apply(Play((C(9, 1),)))
    g.begin_turn()
    assert g.finished == [0] and g.active == 1

    painter = Painter(color=False)
    # Finished player (p0) spectates and sees both remaining players' hands.
    spec_board = painter.board(g, viewer=0)
    assert "spectating — all hands" in spec_board
    assert "p1 ◂" in spec_board and "p2" in spec_board
    assert " 1  2 " in spec_board
    assert "│2 │4" in spec_board and "│6 │8" in spec_board

    # Still-active player (p1) only sees their own hand, not p2's.
    active_board = painter.board(g, viewer=1)
    assert "spectating" not in active_board
    assert "your hand" in active_board
    assert "│2 │4" in active_board
    assert "│6 │8" not in active_board


def test_parse_commands():
    g = setup(3, [[C(1, 2), C(3, 4), C(3, 5), C(7, 1)], [C(9, 9)], [C(9, 9)]],
              {"B": [C(3, 9)]})
    assert parse("play 2-3", g) == Play((C(3, 4), C(3, 5)))
    assert parse("p 4", g) == Play((C(7, 1),))
    assert parse("add b 2", g) == Add("B", C(3, 4))
    assert parse("take", g) == Take("B")
    assert parse("rotate", g) == Rotate()
    assert parse("undo", g) == "undo"
    assert parse("u", g) == "undo"
    assert parse("clear", g) == "board"
    assert parse("cls", g) == "board"
    assert parse("exit", g) == "exit"
    assert parse("lobby", g) == "exit"
    with pytest.raises(Illegal):
        parse("undo 1", g)
    with pytest.raises(Illegal):
        parse("exit 1", g)
    with pytest.raises(Illegal):
        parse("sort bottom", g)
    with pytest.raises(Illegal):
        parse("add", g)
    with pytest.raises(Illegal):
        parse("play 9", g)
    with pytest.raises(Illegal, match="more than once"):
        parse("play 2 2", g)
    with pytest.raises(Illegal, match="more than once"):
        parse("play 2-3 3", g)


def test_hand_by_bottom_rendering():
    hand = [C(1, 9), C(3, 2), C(5, 2), C(7, 4)]
    g = setup(3, [hand, [C(9, 9)], [C(9, 9)]])
    board = Painter(color=False).board(g, viewer=0)
    lines = board.splitlines()
    idx = lines.index("sorted by bottom")
    assert lines[idx + 1] == " 2  3  4  1 "
    assert lines[idx + 2] == "┌──┌──┌──┌──"
    assert lines[idx + 3] == "│3 │5 │7 │1 "
    assert lines[idx + 4] == "│2 │2 │4 │9 "
    # Original hand list is untouched.
    assert g.hands[0] == [C(1, 9), C(3, 2), C(5, 2), C(7, 4)]

    from dnup.render import BOLD, COLORS, DIM, RESET

    colored = "\n".join(Painter(color=True).hand_by_bottom_rows([C(7, 4)]))
    assert f"{COLORS[6]}{DIM}7 {RESET}" in colored
    assert f"{COLORS[3]}{BOLD}4 {RESET}" in colored


def table_invariants(g, deck_size):
    sizes = [a.size for a in g.areas if a.cards]
    assert len(sizes) == len(set(sizes)), "two sets of the same size on the table"
    total = sum(map(len, g.hands)) + sum(a.size for a in g.areas) + g.discarded
    assert total == deck_size
    for a in g.areas:
        assert len({c.top for c in a.cards}) <= 1


@pytest.mark.parametrize("n", [2, 3, 4, 5])
def test_bots_finish_games(n):
    for seed in range(15):
        rng = random.Random(seed)
        g = Game([f"bot{i}" for i in range(n)], rng)
        turns = 0
        while not g.game_over:
            g.new_round()
            while not g.round_over:
                g.begin_turn()
                g.apply(bot.choose(g, rng))
                table_invariants(g, len(deck_for(n)))
                turns += 1
                assert turns < 5000, "bots are stuck"
        assert g.tokens[g.winner] >= g.target
