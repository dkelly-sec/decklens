"""Scouting logic behind the API. Everything here takes already-fetched data or
injected collaborators, so it can be tested without network or database.

All text that came from the Clash Royale API (names, clan names, card names)
is untrusted: it is length-limited here and rendered with textContent in the
browser, never as HTML.
"""

from __future__ import annotations

from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from dataclasses import dataclass
from typing import Any, Callable, Sequence

from ..archetypes import ArchetypeModel
from ..counters import counters_in
from ..rankings import current_season_result, is_ultimate_champion, parse_leaderboard
from ..battles import (
    CHALLENGE_GAME_MODE, EVO_SLOT, FORM_TOKEN, WILD_SLOT, Battle, active_form, form_token,
    form_tokens, is_form_token, is_trophy_road, opt_int, parse_battle_log, parse_battle_time,
)
from ..names import read_score, search_key
from ..features import Matchup
from ..model import LinearMatchupModel, TreeMatchupModel, wilson_interval
from ..validation import InvalidTagError, normalize_tag

# Game modes DeckLens scouts. Checked against a real battle log (Oct 2026):
#   Ranked:            type "pathOfLegend", game mode "Ranked1v1_NewArena"
#   20-win challenge:  type "trail", game mode "Challenge_AllCards_EventDeck_NoSet"
#   Trophy Road:       game mode "Ladder", seen as type "trail" (and "PvP")
# "trail" is shared by Trophy Road, the challenge and friendlies, so modes are
# picked out by their game mode name, not their type.
RANKED = "pathOfLegend"
TOP_RANKS = 10_000  # global ranks shown: the top 10k
MODES = ("ranked", "trophy", "challenge")
SCOUTED_TYPES = frozenset({RANKED, "trail", "PvP"})


def mode_of(battle: Battle) -> str | None:
    """"ranked", "trophy" (Trophy Road), "challenge" (the 20-win challenge) or
    None for anything else (friendlies, other events)."""
    if battle.battle_type == RANKED:
        return "ranked"
    if battle.battle_type == "trail" and battle.game_mode == CHALLENGE_GAME_MODE:
        return "challenge"
    if is_trophy_road(battle.battle_type, battle.game_mode):
        return "trophy"
    return None


def _scouted(battle_log: list[dict[str, Any]]) -> list[Battle]:
    battles, _ = parse_battle_log(battle_log, allow_hidden_card=True, types=SCOUTED_TYPES)
    return [b for b in battles if mode_of(b) is not None]
MIN_GAMES_FOR_CONFIDENCE = 30


def _text(value: Any, limit: int = 64) -> str:
    return str(value)[:limit] if isinstance(value, str) else ""


RARITIES = {"common", "rare", "epic", "legendary", "champion"}

# The game numbers cards by kind: 26xxxxxx troops, 27xxxxxx buildings, 28xxxxxx spells.
CARD_KINDS = {26: "troop", 27: "building", 28: "spell"}


def card_kind(card_id: int) -> str | None:
    return CARD_KINDS.get(card_id // 1_000_000)


def _card(c: dict[str, Any], slot: int) -> dict[str, Any]:
    """One card's display details: only checked, typed values make it through."""
    level, max_level = opt_int(c.get("level")), opt_int(c.get("maxLevel"))
    below_max = max_level - level if level is not None and max_level is not None else None
    elixir = opt_int(c.get("elixirCost"))
    rarity = c.get("rarity")
    return {
        "id": c["id"],
        "name": _text(c.get("name"), 40) or str(c["id"]),
        "kind": card_kind(c["id"]),
        "elixir": elixir if elixir is not None and 0 <= elixir <= 10 else None,
        "rarity": rarity.lower() if isinstance(rarity, str) and rarity.lower() in RARITIES else None,
        "below_max": below_max if below_max is not None and 0 <= below_max <= 20 else None,
        "form": active_form(opt_int(c.get("evolutionLevel")), slot),
    }


HIDDEN_CARD = {"id": None, "name": "Hidden Hero", "kind": "troop", "elixir": None, "rarity": None,
               "below_max": None, "form": "hero", "hidden": True}


def _cards(raw_cards: Any) -> list[dict[str, Any]]:
    """Card details in the game's slot order.

    A 7-card deck means the API left out a Hero sitting in the Hero slot, so a
    placeholder goes back into slot 2 and the other cards keep their real slots.
    """
    valid = [c for c in (raw_cards if isinstance(raw_cards, list) else [])
             if isinstance(c, dict) and opt_int(c.get("id")) is not None]
    if len(valid) == 7:
        out = [_card(valid[0], EVO_SLOT), dict(HIDDEN_CARD)]
        out += [_card(c, slot) for slot, c in enumerate(valid[1:], start=WILD_SLOT)]
        return out
    return [_card(c, slot) for slot, c in enumerate(valid)]


def card_ids(cards: Sequence[dict[str, Any]]) -> list[int]:
    """The known card ids in a deck (a hidden card has none), then a form token for
    each active Evolution or Hero, as the models were trained."""
    known = [c for c in cards if c.get("id") is not None]
    tokens = [form_token(c["id"], c.get("form")) for c in known]
    return [c["id"] for c in known] + sorted(t for t in tokens if t is not None)


def deck_summary(cards: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Average elixir, 4-card cycle, evolutions and heroes, and how many cards are maxed."""
    costs = sorted(c["elixir"] for c in cards if c.get("elixir") is not None)
    levels = [c["below_max"] for c in cards if c.get("below_max") is not None]
    forms = Counter(c.get("form") for c in cards)
    return {
        "avg_elixir": round(sum(costs) / len(costs), 1) if costs else None,
        "cycle": sum(costs[:4]) if len(costs) >= 4 else None,
        "evolutions": forms["evo"],
        "heroes": forms["hero"],
        "either": forms["either"],
        "maxed": sum(1 for b in levels if b == 0) if levels else None,
        "levels_known": len(levels),
        "hidden": sum(1 for c in cards if c.get("hidden")),
    }


def _deck(cards: list[dict[str, Any]], mode: str | None = None) -> dict[str, Any]:
    """Cards plus summary. Challenge games play at levels fixed by the event
    (every card shows the same gap below max), so levels are left out there."""
    if mode == "challenge":
        cards = [{**c, "below_max": None} for c in cards]
    summary = deck_summary(cards)
    if mode == "challenge":
        summary["fixed_levels"] = True
    return {"cards": cards, "summary": summary}


def summarise_player(profile: dict[str, Any]) -> dict[str, Any]:
    clan = profile.get("clan") if isinstance(profile.get("clan"), dict) else {}
    ranked = current_season_result(profile)  # last season's rank left out
    deck = _cards(profile.get("currentDeck"))  # 7 from the API means a hidden Hero
    league = opt_int(ranked.get("leagueNumber"))
    rank = opt_int(ranked.get("rank"))
    return {
        "tag": normalize_tag(profile.get("tag")),
        "name": _text(profile.get("name")),
        "clan": _text(clan.get("name")) or None,
        "league": league,
        "ultimate": is_ultimate_champion(league),
        "rating": opt_int(ranked.get("trophies")),  # Ultimate Champion medals
        "rank": rank if rank is not None and 0 < rank <= TOP_RANKS else None,
        "deck": _deck(deck if len(deck) == 8 else []),
    }


def clan_country(clan: dict[str, Any]) -> tuple[int, str] | None:
    """(location id, name) of a clan's country, or None for a region or no location.
    The API has no country for players, so their clan's stands in for it."""
    loc = clan.get("location") if isinstance(clan, dict) else None
    if not isinstance(loc, dict) or loc.get("isCountry") is not True:
        return None
    loc_id, name = loc.get("id"), _text(loc.get("name"))
    if not isinstance(loc_id, int) or isinstance(loc_id, bool) or not name:
        return None
    return loc_id, name


def rank_on_board(tag: str, board: list[dict[str, Any]]) -> int | None:
    """This player's rank on a leaderboard, if they're on it."""
    tag = normalize_tag(tag)
    for entry in parse_leaderboard(board):
        if entry.tag == tag:
            return entry.rank
    return None


def _side(battle: Battle, tag: str) -> tuple[int, int] | None:
    """(this player's side, opponent's side) in a stored battle, or None."""
    for i, p in enumerate(battle.players):
        if p.tag == tag:
            return i, 1 - i
    return None


def last_opponent(tag: str, battle_log: list[dict[str, Any]]) -> dict[str, Any] | None:
    """The opponent from this player's most recent Ranked, Trophy Road or
    20-win challenge battle (logs are newest first)."""
    tag = normalize_tag(tag)
    for b in _scouted(battle_log):
        sides = _side(b, tag)
        if sides is None:
            continue
        me, them = sides
        opp = b.players[them]
        result = "draw" if b.winner is None else ("won" if b.winner == me else "lost")
        return {
            "tag": opp.tag, "name": opp.name, "clan": opp.clan_name,
            "rank": opp.global_rank, "your_result": result, "mode": mode_of(b),
            "time": b.battle_time.isoformat(),
            "deck": _deck(_cards(list(opp.cards)), mode_of(b)),  # their slots and evolutions
            "your_deck": _deck(_cards(list(b.players[me].cards)), mode_of(b)),
        }
    return None


RECORD_RECENT = 8  # your latest games per archetype, for the row you open


def my_record(games: Sequence[tuple], battle_log: list[dict[str, Any]], tag: str,
              archetypes: ArchetypeModel, since: datetime) -> dict[str, Any]:
    """Your Ranked record against each opponent archetype: stored games (time, won?,
    their card ids, their raw cards) plus anything newer in your battle log. Each
    archetype also carries your latest games against it, with their deck."""
    tag = normalize_tag(tag)
    seen: dict[datetime, tuple[bool | None, tuple[int, ...], list[Any]]] = {}
    for when, won, ids, raw in games:
        seen[when] = (won, tuple(ids) + form_tokens(raw or []), list(raw or []))
    for b in _scouted(battle_log):
        sides = _side(b, tag)
        if sides is None or mode_of(b) != "ranked" or b.battle_time < since:
            continue
        them = b.players[sides[1]]
        seen.setdefault(b.battle_time, (None if b.winner is None else b.winner == sides[0],
                                        them.card_ids + form_tokens(list(them.cards)),
                                        list(them.cards)))
    decided = sorted(((t, won, deck, raw) for t, (won, deck, raw) in seen.items()
                      if won is not None), key=lambda g: g[0], reverse=True)
    rows: dict[str, list[Any]] = {}
    if decided:
        for (when, won, deck, raw), arch in zip(decided, archetypes.labels([g[2] for g in decided])):
            row = rows.setdefault(arch, [0, 0, [], archetypes.family(deck)])
            row[0] += int(won)
            row[1] += 1
            if len(row[2]) < RECORD_RECENT:  # newest first already
                row[2].append({"time": when.isoformat(), "result": "won" if won else "lost",
                               "deck": _deck(_cards(raw), "ranked")})
    out = []
    for arch, (wins, n, recent, family) in sorted(rows.items(), key=lambda kv: -kv[1][1]):
        lo, hi = wilson_interval(wins, n)
        out.append({"archetype": arch, "family": family, "wins": wins, "games": n,
                    "rate": round(wins / n, 3), "range": [round(lo, 3), round(hi, 3)],
                    "recent": recent})
    wins = sum(int(g[1]) for g in decided)
    return {"games": len(decided), "wins": wins, "archetypes": out}


PAST_GAMES_LIMIT = 60   # newest games shown in the past-games view


def past_games(stored: Sequence[tuple], battle_log: list[dict[str, Any]], tag: str,
               since: datetime, limit: int = PAST_GAMES_LIMIT) -> list[dict[str, Any]]:
    """Your Ranked games, newest first: stored rows (see search.past_games) plus
    anything newer in your battle log. Each game carries both decks for display,
    and "ids": (your deck, their deck) as card ids plus form tokens, for the odds."""
    tag = normalize_tag(tag)
    seen: dict[datetime, dict[str, Any]] = {}

    def add(when: datetime, won: bool | None, crowns: tuple[int, int], mine: tuple[int, ...],
            my_raw: list[Any], them_tag: str, them_name: str | None, theirs: tuple[int, ...],
            their_raw: list[Any]) -> None:
        seen.setdefault(when, {
            "time": when.isoformat(), "when": when,
            "result": "draw" if won is None else "won" if won else "lost",
            "crowns": list(crowns),
            "opponent": {"tag": them_tag, "name": _text(them_name) or None},
            "my_deck": _deck(_cards(my_raw), "ranked"),
            "their_deck": _deck(_cards(their_raw), "ranked"),
            "ids": (mine, theirs),
        })

    for b in _scouted(battle_log):   # the live log first: it has names for everyone
        sides = _side(b, tag)
        if sides is None or mode_of(b) != "ranked" or b.battle_time < since:
            continue
        me, them = b.players[sides[0]], b.players[sides[1]]
        add(b.battle_time, None if b.winner is None else b.winner == sides[0],
            (me.crowns, them.crowns), me.card_ids + form_tokens(list(me.cards)), list(me.cards),
            them.tag, them.name, them.card_ids + form_tokens(list(them.cards)), list(them.cards))
    for when, won, my_crowns, their_crowns, my_ids, my_raw, them_tag, them_name, their_ids, \
            their_raw in stored:
        if when < since:
            continue
        add(when, won, (my_crowns, their_crowns), tuple(my_ids) + form_tokens(my_raw or []),
            list(my_raw or []), them_tag, them_name,
            tuple(their_ids) + form_tokens(their_raw or []), list(their_raw or []))
    return sorted(seen.values(), key=lambda g: g["when"], reverse=True)[:limit]


SESSION_GAP_MINUTES = 45   # a longer break than this between games ends a session
TILT_STREAK = 3            # this many losses in a row: suggest a break


def session(games: Sequence[tuple[datetime, bool | None]], battle_log: list[dict[str, Any]],
            tag: str) -> dict[str, Any]:
    """Your latest Ranked session: games with no gap over SESSION_GAP_MINUTES, newest
    first. games: stored (time, won?) to add to the battle log (it keeps ~25)."""
    tag = normalize_tag(tag)
    seen: dict[datetime, bool | None] = dict(games)
    for b in _scouted(battle_log):
        sides = _side(b, tag)
        if sides is not None and mode_of(b) == "ranked":
            seen.setdefault(b.battle_time, None if b.winner is None else b.winner == sides[0])
    run: list[tuple[datetime, bool | None]] = []
    for when in sorted(seen, reverse=True):
        if run and (run[-1][0] - when).total_seconds() > SESSION_GAP_MINUTES * 60:
            break
        run.append((when, seen[when]))
    if not run:
        return {"games": 0}
    results = ["draw" if won is None else ("won" if won else "lost") for _, won in run]
    streak = next((i for i, r in enumerate(results) if r != results[0]), len(results))
    return {
        "games": len(run), "wins": results.count("won"), "losses": results.count("lost"),
        "results": results, "started": run[-1][0].isoformat(), "last": run[0][0].isoformat(),
        "streak": {"result": results[0], "games": streak},
        "tilt": results[0] == "lost" and streak >= TILT_STREAK,
    }


def rank_at(history: Sequence[tuple], when: datetime) -> int | None:
    """Your rank from the last snapshot before a time (history oldest first)."""
    before = [rank for t, rank, _ in history if t <= when]
    return before[-1] if before else None


MAX_MEETINGS = 5


def _meeting(when: datetime, mode: str | None, my_crowns: int, their_crowns: int,
             winner_is_me: bool | None, their_cards: list[dict[str, Any]]) -> dict[str, Any]:
    result = "draw" if winner_is_me is None else ("won" if winner_is_me else "lost")
    return {"time": when.isoformat(), "mode": mode, "result": result,
            "crowns": [my_crowns, their_crowns], "deck": _deck(_cards(their_cards), mode)}


def rematches(me: str, them: str, battle_log: list[dict[str, Any]],
              stored: Sequence[tuple]) -> list[dict[str, Any]]:
    """Earlier games between you and this opponent, newest first: from your battle
    log, plus stored battles (time, game mode, my side won?, my crowns, their crowns,
    their raw cards) that reach further back. Same time = same battle."""
    me, them = normalize_tag(me), normalize_tag(them)
    found: dict[datetime, dict[str, Any]] = {}
    for b in _scouted(battle_log):
        sides = _side(b, me)
        if sides is None or b.players[sides[1]].tag != them:
            continue
        mine, theirs = b.players[sides[0]], b.players[sides[1]]
        found[b.battle_time] = _meeting(b.battle_time, mode_of(b), mine.crowns, theirs.crowns,
                                        None if b.winner is None else b.winner == sides[0],
                                        list(theirs.cards))
    for when, ranked, i_won, my_crowns, their_crowns, cards in stored:
        found.setdefault(when, _meeting(when, "ranked" if ranked else "trophy", my_crowns,
                                        their_crowns, i_won, list(cards or [])))
    return [found[t] for t in sorted(found, reverse=True)][:MAX_MEETINGS]


# Our own labels for what a player has been playing (raw API strings are never
# echoed back). Game mode names are more specific than types, so they win.
GAME_MODE_NAMES = {
    "Ranked1v1_NewArena": "Ranked", CHALLENGE_GAME_MODE: "20-win challenge",
    "Ladder": "Trophy Road", "Friendly": "Friendlies", "Showdown_Friendly": "Friendlies",
}
BATTLE_TYPE_NAMES = {
    "pathOfLegend": "Ranked", "PvP": "Trophy Road", "trail": "Other challenges",
    "challenge": "Other challenges", "tournament": "Tournaments",
    "clanMate": "Friendlies", "friendly": "Friendlies", "boatBattle": "Boat battles",
    "riverRacePvP": "River Race", "riverRaceDuel": "River Race duels",
    "riverRaceDuelColosseum": "River Race duels", "quickplay": "Quick play",
}


def battle_mix(battle_log: list[dict[str, Any]]) -> dict[str, int]:
    """What a player has been playing lately, using our own labels only."""
    mix: Counter = Counter()
    for entry in battle_log:
        if not isinstance(entry, dict):
            mix["Other modes"] += 1
            continue
        mode = (entry.get("gameMode") or {}) if isinstance(entry.get("gameMode"), dict) else {}
        kind = entry.get("type")
        label = GAME_MODE_NAMES.get(mode.get("name")) if isinstance(mode.get("name"), str) else None
        if label is None:
            label = BATTLE_TYPE_NAMES.get(kind, "Other modes") if isinstance(kind, str) else "Other modes"
        mix[label] += 1
    return dict(mix.most_common())


def recent_decks(tag: str, battle_log: list[dict[str, Any]], top: int = 3
                 ) -> dict[str, list[dict[str, Any]]]:
    """A player's most recently played decks in each scouted mode (newest
    first), each with how often they played it and their record with it."""
    tag = normalize_tag(tag)
    played: dict[str, Counter] = {m: Counter() for m in MODES}
    won: dict[str, Counter] = {m: Counter() for m in MODES}
    latest: dict[tuple[str, tuple[int, ...]], dict[str, Any]] = {}
    for b in _scouted(battle_log):  # newest first
        sides = _side(b, tag)
        if sides is None:
            continue
        me, _ = sides
        mode, deck = mode_of(b), b.players[me].card_ids
        played[mode][deck] += 1
        won[mode][deck] += int(b.winner == me)
        if (mode, deck) not in latest:  # newest slot order, evolutions and heroes
            latest[(mode, deck)] = {"cards": list(b.players[me].cards),
                                    "last_played": b.battle_time.isoformat()}
    def newest_first(mode: str) -> list[tuple[int, ...]]:
        decks = list(played[mode])
        decks.sort(key=lambda d: latest[(mode, d)]["last_played"], reverse=True)
        return decks[:top]

    return {
        mode: [{"deck": _deck(_cards(latest[(mode, deck)]["cards"]), mode),
                "games": played[mode][deck], "wins": won[mode][deck],
                "last_played": latest[(mode, deck)]["last_played"]}
               for deck in newest_first(mode)]
        for mode in MODES
    }


MIRROR_NOTE = "Mirror match: same archetype on both sides, so it's a coin flip on decks."
HEADLINE_MIN_GAMES = 5   # a level needs this many games (all players) to set the headline
HEADLINE_PULL = 10       # ...and is pulled toward the archetype estimate as if by this many games
LEVEL_WORDS = {"exact": "these exact decks", "7": "decks 7+ of 8 cards the same",
               "6": "decks 6+ of 8 cards the same", "archetype": "the same archetypes"}


def headline(breakdown: dict[str, Any], estimate: float) -> dict[str, Any]:
    """Win chance from the most specific level with enough games (same spells and win
    condition below exact), pulled toward the model's estimate when games are few:
    2 wins in 7 exact games with a 53% estimate gives (2 + 5.3) / 17 = 43%."""
    for level in breakdown["levels"]:
        cell = next(c for c in level["cells"] if c["tier"] is None)
        if cell.get("mirror") or cell["games"] < HEADLINE_MIN_GAMES:
            continue
        chance = (cell["wins"] + HEADLINE_PULL * estimate) / (cell["games"] + HEADLINE_PULL)
        return {"win_chance": round(chance, 3), "estimate_chance": estimate,
                "based_on": {"level": level["level"], "games": cell["games"],
                             "words": LEVEL_WORDS.get(level["level"], level["level"])}}
    return {}


@dataclass
class Predictor:
    archetypes: ArchetypeModel
    linear: LinearMatchupModel | None = None
    tiers: Any = None  # TierStats (records by tier and match level), with a database
    trees: TreeMatchupModel | None = None  # the best predictor, when trained

    def model_chance(self, deck_a: Sequence[int], deck_b: Sequence[int]) -> float | None:
        """Trees' chance that deck_a wins between equally skilled players with equal levels."""
        if self.trees is None:
            return None
        m = Matchup("query", datetime.now(timezone.utc), tuple(deck_a), tuple(deck_b), 0.0, 0.0, 0)
        return float(self.trees.predict_proba([m])[0])

    def known_cards(self) -> set[int]:
        return set(self.archetypes.vocab.card_ids)

    def predict(self, deck_a: Sequence[int], deck_b: Sequence[int]) -> dict[str, Any]:
        model = self.archetypes
        i, j = (int(x) for x in model.assign([tuple(deck_a), tuple(deck_b)]))
        chance, games = model.matchup(i, j)
        label_a, label_b = model.labels([tuple(deck_a), tuple(deck_b)])
        result: dict[str, Any] = {
            "archetype_a": label_a, "archetype_b": label_b,
            "win_chance": round(chance, 3), "games": games, "mirror": i == j,
        }
        trees = self.model_chance(deck_a, deck_b)
        if trees is not None and set(deck_a) != set(deck_b):
            # The trees see every card on both sides (Rocket vs X-Bow), not just the styles.
            result.update(win_chance=round(trees, 3), mirror=False, estimate="model")
        if i != j and games:
            lo, hi = wilson_interval(int(model.wins[i, j]), games)
            result["record"] = {"wins": int(model.wins[i, j]), "games": games,
                                "range": [round(lo, 3), round(hi, 3)]}
        if i == j:
            result["note"] = MIRROR_NOTE
        elif games < MIN_GAMES_FOR_CONFIDENCE:
            result["note"] = (f"Only {games} recorded games between these archetypes, so this "
                              "estimate leans mostly on each archetype's overall record.")
        else:
            result["note"] = (f"Based on {games} ranked games between these archetypes. "
                              "Player skill still decides most games.")
        for deck, whose in ((deck_a, "your deck's"), (deck_b, "their deck's")):
            new = model.unseen_wincon(deck)
            if new:
                result["note"] += (f" No {new} decks were in the training data, so {whose} "
                                   "archetype is only the closest one: retrain once more are collected.")
        if min(len(base_cards(deck_a)), len(base_cards(deck_b))) < 8:
            result["note"] += (" One deck has a Hero the Clash Royale API doesn't show, so "
                               "this is judged on the other seven cards.")
        if result.get("estimate") == "model":
            result["note"] = result["note"].replace(MIRROR_NOTE, (
                "Same archetype on both sides, so this comes from the model, which sees every card."))
        if self.tiers is not None:
            breakdown = self.tiers.matchup(deck_a, deck_b, i, j)
            if breakdown is not None:
                result["breakdown"] = breakdown
                if set(deck_a) != set(deck_b):
                    result.update(headline(breakdown, result["win_chance"]))
                    if "based_on" in result and MIRROR_NOTE in result["note"]:  # same archetype
                        result["mirror"] = False
                        result["note"] = result["note"].replace(MIRROR_NOTE, (
                            "Same archetype on both sides, but the decks differ, so this uses "
                            "games between decks like these."))
        if self.linear is not None:
            result["key_cards"] = self._key_cards(deck_a, deck_b)
        # Too little evidence for this pairing to back a number: no games between
        # decks this alike, and few between the archetypes. The estimate still
        # comes back, but the page says so instead of a confident-looking 51%.
        result["low_data"] = (not result["mirror"] and "based_on" not in result
                              and games < MIN_GAMES_FOR_CONFIDENCE)
        names_a, names_b = self._names(deck_a), self._names(deck_b)
        result["counters"] = {"against_you": counters_in(names_a, names_b),
                              "for_you": counters_in(names_b, names_a)}
        return result

    def _names(self, deck: Sequence[int]) -> list[str]:
        return [self.archetypes.vocab.name(c) for c in base_cards(deck)]

    def _key_cards(self, deck_a: Sequence[int], deck_b: Sequence[int], top: int = 4
                   ) -> list[dict[str, Any]]:
        """Cards with the biggest effect on your chances, and whose deck they're in."""
        vocab, weights = self.linear.vocab, self.linear.card_weights
        parts = []
        for side, sign, deck in (("yours", 1, deck_a), ("theirs", -1, deck_b)):
            for cid in set(deck):
                col = vocab.index.get(cid)
                if col is not None:
                    parts.append({"card": vocab.name(cid), "deck": side,
                                  "effect": round(sign * float(weights[col]), 3)})
        return sorted(parts, key=lambda p: abs(p["effect"]), reverse=True)[:top]


# --- live clan lookup ------------------------------------------------------------
# For opponents who aren't in our index (alts, Trophy Road players): ask the
# API for clans with that name, then list their members, most recently seen
# first. Someone in a match with you right now was seen minutes ago.

CLANS_TO_CHECK = 5
# With a name to look for, more same-named clans are worth checking: common
# names ("YEET") are shared by many clans. Stops early once it finds them.
CLANS_TO_CHECK_WITH_NAME = 40
CLAN_SEARCH_LIMIT = 50
CLANS_AT_ONCE = 8  # member lists fetched in parallel, a batch at a time
STRONG_NAME_MATCH = 0.8
ACTIVE_MINUTES = 15
MAX_LIVE_RESULTS = 10
NAME_MATCH_MIN = 0.6  # how close typed name letters must be (see names.read_score)


def _minutes_ago(raw: Any, now: datetime) -> int | None:
    try:
        seen = parse_battle_time(raw)
    except (TypeError, ValueError):
        return None
    return max(0, int((now - seen).total_seconds() // 60))


def _live_members(members: list[dict[str, Any]], cname: str, name_key: str,
                  now: datetime) -> list[dict[str, Any]]:
    """One clan's members whose names resemble name_key (all of them if no name)."""
    found = []
    for m in members:
        try:
            mtag = normalize_tag(m.get("tag"))
        except InvalidTagError:
            continue
        mname = _text(m.get("name"))
        match = read_score(name_key, search_key(mname)) if name_key else 1.0
        if match < NAME_MATCH_MIN:
            continue  # typed name letters don't resemble this player's name
        minutes = _minutes_ago(m.get("lastSeen"), now)
        found.append({
            "tag": mtag, "name": mname, "clan": cname, "rank": None, "rating": None,
            "trophies": opt_int(m.get("trophies")),
            "last_seen_minutes": minutes,
            "active": minutes is not None and minutes <= ACTIVE_MINUTES,
            "_match": match,
        })
    return found


def live_clan_lookup(clans: list[dict[str, Any]], members_of: Callable[[str], list[dict[str, Any]]],
                     clan_name: str, name: str | None, now: datetime) -> dict[str, Any]:
    """Recently active members of the clans that best match clan_name.

    clans is the API's clan search result; members_of(tag) fetches one clan's
    members, or returns None when the caller's upstream budget is spent (that
    clan isn't counted as checked, and no more clans are asked about). Exact name matches are checked first, at most CLANS_TO_CHECK clans
    (CLANS_TO_CHECK_WITH_NAME when a name was given, fetched CLANS_AT_ONCE at
    a time and stopping after the batch that finds an online member whose name
    matches well).
    """
    want = search_key(clan_name)
    valid = []
    for c in clans:
        try:
            tag, cname = normalize_tag(c.get("tag")), _text(c.get("name"))
        except InvalidTagError:
            continue
        key = search_key(cname)
        score = 1.1 if key == want else max(read_score(want, key), read_score(key, want))
        valid.append((tag, cname, score))
    # Closest clan names first; ties keep the API's own order (stable sort).
    valid.sort(key=lambda t: -round(t[2], 1))
    name_key = search_key(name) if name else ""
    players, checked = [], []
    limit = CLANS_TO_CHECK_WITH_NAME if name_key else CLANS_TO_CHECK
    todo = valid[:limit]
    out_of_budget = False
    with ThreadPoolExecutor(max_workers=CLANS_AT_ONCE) as pool:
        for start in range(0, len(todo), CLANS_AT_ONCE):
            if name_key and any(p["active"] and p["_match"] >= STRONG_NAME_MATCH for p in players):
                break  # found them: no need to ask about more clans
            if out_of_budget:
                break  # this client's upstream budget is spent: stop asking
            batch = todo[start:start + CLANS_AT_ONCE]
            for (tag, cname, _), members in zip(batch, pool.map(lambda c: members_of(c[0]), batch)):
                if members is None:  # not fetched: over the per-client budget
                    out_of_budget = True
                    continue
                checked.append(cname)
                players.extend(_live_members(members, cname, name_key, now))
    # Best name match first (when a name was typed), then most recently online.
    players.sort(key=lambda p: (-round(p["_match"], 1), p["last_seen_minutes"] is None,
                                p["last_seen_minutes"] or 0))
    for p in players:
        del p["_match"]
    return {"clans_checked": checked, "clans_found": len(valid),
            "players": players[:MAX_LIVE_RESULTS], "budget_reached": out_of_budget}


# The game's own copy-deck link (Supercell's blog links decks the same way: card
# ids separated by ";"). Slot order matters: the Evolution slot first, then the
# Hero slot, so a deck's Evos and Heroes come first.
DECK_LINK = "https://link.clashroyale.com/en/?clashroyale://copyDeck?deck="


def deck_link(deck: Sequence[int]) -> str:
    """Link that opens this deck in Clash Royale. deck: validated ids, then form tokens."""
    base = [c for c in deck if not is_form_token(c)]
    evo = {t % FORM_TOKEN["evo"] for t in deck if FORM_TOKEN["evo"] <= t < FORM_TOKEN["hero"]}
    hero = {t % FORM_TOKEN["evo"] for t in deck if t >= FORM_TOKEN["hero"]}
    ordered = sorted(base, key=lambda c: (c not in evo, c not in hero))  # stable otherwise
    return DECK_LINK + ";".join(str(int(c)) for c in ordered)


def qr_rows(text: str) -> list[str]:
    """A QR code as rows of 0/1, to draw as squares (scan it with your phone)."""
    import segno

    return ["".join("1" if dark else "0" for dark in row)
            for row in segno.make(text, error="m").matrix]


MAX_FORMS = 3  # Evolution slot, Hero slot, Wild slot


def base_cards(deck: Sequence[int]) -> list[int]:
    return [c for c in deck if not is_form_token(c)]


def validate_deck(deck: Sequence[Any], known: set[int]) -> tuple[int, ...]:
    """8 different, known card ids (or 7 when the API hid a Hero), plus up to 3 form
    tokens for cards in the deck, or ValueError. Plain ids first, then tokens."""
    if not isinstance(deck, (list, tuple)) or len(deck) > 8 + MAX_FORMS:
        raise ValueError("a deck must have 8 cards (7 if one is a hidden Hero)")
    ids = []
    for c in deck:
        if opt_int(c) is None:
            raise ValueError("card ids must be whole numbers")
        ids.append(c)
    if len(set(ids)) != len(ids):
        raise ValueError("a deck can't contain the same card twice")
    base = base_cards(ids)
    forms = [c for c in ids if is_form_token(c)]
    if len(base) not in (7, 8):
        raise ValueError("a deck must have 8 cards (7 if one is a hidden Hero)")
    if len(forms) > MAX_FORMS or any(t % FORM_TOKEN["evo"] not in base for t in forms):
        raise ValueError("evolutions and heroes must be for cards in the deck")
    unknown = [c for c in base if c not in known]
    if len(unknown) > 2:
        raise ValueError("too many cards the model has never seen")
    return tuple(sorted(base)) + tuple(sorted(forms))


def safe_tag(raw: str) -> str:
    try:
        return normalize_tag(raw)
    except InvalidTagError:
        raise ValueError("that isn't a valid player tag") from None
