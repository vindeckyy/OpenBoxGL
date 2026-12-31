"""Tests for pkg/parity/parity_dna.py — Game DNA search (Flagship 9).

Standalone-script style (``python3 -B tests/test_parity_dna.py``).
"""

from __future__ import annotations

import glob
import os
import random
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "app"))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "pkg", "parity"))
import pkg.parity  # noqa: E402,F401  (registers the flat parity_* MetaPathFinder)

import pkg.parity.parity_dna as dna  # noqa: E402


STARDEW = {
    "game_id": "g-stardew",
    "name": "Stardew Valley",
    "genre": "Simulation",
    "tags": ["farming", "cozy", "pixel-art"],
    "description": "A relaxing farming sim: grow crops, raise animals, befriend wholesome villagers.",
    "developer": "ConcernedApe",
    "platform": "PC",
    "user_rating": 5,
    "progress": "Unplayed",
    "time_to_beat_hours": 60,
}
DOOM = {
    "game_id": "g-doom",
    "name": "DOOM",
    "genre": "Shooter",
    "tags": ["fps", "demons"],
    "description": "Rip and tear through hordes of demons in this intense, fast-paced shooter.",
    "developer": "id Software",
    "platform": "PC",
    "user_rating": 4,
    "progress": "Beaten",
}
HOLLOW = {
    "game_id": "g-hollow",
    "name": "Hollow Knight",
    "genre": "Metroidvania",
    "tags": ["metroidvania", "soulslike", "hand-drawn"],
    "description": "A punishing 2D adventure: stamina-based combat, interconnected caverns, tough bosses.",
    "developer": "Team Cherry",
    "platform": "PC",
}
CELESTE = {
    "game_id": "g-celeste",
    "name": "Celeste",
    "genre": "Platformer",
    "tags": ["platformer", "pixel-art"],
    "description": "A challenging precision platformer about climbing a mountain; heartfelt story.",
    "platform": "PC",
}
FIXTURE_GAMES = [STARDEW, DOOM, HOLLOW, CELESTE]


class TokenizerTests(unittest.TestCase):
    def test_basic(self):
        self.assertEqual(dna.tokenize("Hollow Knight!"), ["hollow", "knight"])

    def test_unicode_aware(self):
        tokens = dna.tokenize("Pokémon café naïve")
        self.assertIn("pokémon", tokens)
        self.assertIn("café", tokens)
        self.assertIn("naïve", tokens)

    def test_min_length_two(self):
        self.assertNotIn("a", dna.tokenize("a bb ccc"))

    def test_stopwords_english(self):
        self.assertEqual(dna.tokenize("the game of the year"), ["year"])

    def test_stopwords_per_locale(self):
        self.assertEqual(dna.tokenize("das Spiel ist gut", "de"), ["gut"])
        self.assertEqual(dna.tokenize("el juego es bueno", "es"), ["bueno"])
        self.assertEqual(dna.tokenize("le jeu est bon", "fr"), ["bon"])
        self.assertEqual(dna.tokenize("o jogo é bom", "pt"), ["bom"])

    def test_unknown_locale_falls_back_to_english(self):
        self.assertIs(dna.stopwords_for("xx"), dna.STOPWORDS["en"])
        self.assertEqual(dna.tokenize("the game", "xx"), [])


class CorpusTests(unittest.TestCase):
    def test_field_weights(self):
        vector = dna.build_vector({"name": "Doom", "description": "doom"}, "en")
        # name^3 beats description^1 for the same term
        self.assertGreater(vector["doom"], 3.5)

    def test_list_fields(self):
        vector = dna.build_vector({"tags": ["Cozy", "Farming"]}, "en")
        self.assertIn("cozy", vector)
        self.assertIn("farming", vector)

    def test_term_cap(self):
        game = {"name": "X", "description": " ".join(f"word{i}" for i in range(2000))}
        vector = dna.build_vector(game, "en")
        self.assertLessEqual(len(vector), dna.TERMS_PER_GAME_CAP)

    def test_corpus_hash_detects_change(self):
        game = {"game_id": "g1", "name": "A", "description": "hello"}
        before = dna.corpus_hash(game)
        game["description"] = "world"
        self.assertNotEqual(before, dna.corpus_hash(game))

    def test_doc_id_prefers_game_id(self):
        self.assertEqual(dna.doc_id_for({"game_id": "abc"}), "abc")

    def test_doc_id_stable_fallback(self):
        game = {"name": "No Id Game", "platform": "PC"}
        self.assertEqual(dna.doc_id_for(game), dna.doc_id_for(dict(game)))


class ConceptTests(unittest.TestCase):
    def test_lexicon_size(self):
        self.assertGreaterEqual(len(dna.CONCEPTS), 100)

    def test_soulslike_expansion(self):
        extra, chips = dna.expand_concepts(["soulslike"], "en")
        # Hollow Knight's description says "punishing stamina-based" but never "soulslike"
        self.assertIn("punishing", extra)
        self.assertIn("stamina", extra)
        self.assertTrue(any("soulslike →" in chip for chip in chips))

    def test_expansion_weight_lower_than_literal(self):
        extra, _chips = dna.expand_concepts(["cozy"], "en")
        self.assertEqual(extra.get("relaxing"), dna.CONCEPT_WEIGHT)
        self.assertLess(dna.CONCEPT_WEIGHT, 1.0)

    def test_locale_overlay(self):
        extra, chips = dna.expand_concepts(["gemütlich"], "de")
        self.assertIn("relaxing", extra)
        self.assertTrue(any("gemütlich →" in chip for chip in chips))

    def test_unknown_term_no_expansion(self):
        extra, chips = dna.expand_concepts(["zxqv"], "en")
        self.assertEqual(extra, {})
        self.assertEqual(chips, [])


class Bm25Tests(unittest.TestCase):
    def setUp(self):
        self.index = dna.rebuild_index(FIXTURE_GAMES, "en")

    def test_cozy_farming_ranks_stardew_first(self):
        result = dna.parse_dna_query("cozy farming", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(result["branch"], "bm25")
        self.assertEqual(result["results"][0]["game_id"], "g-stardew")

    def test_soulslike_matches_without_literal_word(self):
        result = dna.parse_dna_query("soulslike", FIXTURE_GAMES, self.index, "en")
        ids = [row["game_id"] for row in result["results"]]
        self.assertIn("g-hollow", ids)
        self.assertNotIn("g-stardew", ids)

    def test_why_chips_present(self):
        result = dna.parse_dna_query("cozy farming", FIXTURE_GAMES, self.index, "en")
        top = result["results"][0]
        self.assertTrue(top["why"], "every result must carry why-chips")
        self.assertTrue(any("→" in chip for chip in top["why"]))
        self.assertIn("5★ rated", top["why"])
        self.assertIn("~60h to beat", top["why"])

    def test_taste_boost_applies_rating(self):
        # Same query, rating 5 vs rating 0: boosted score must be higher.
        rated = dict(STARDEW, user_rating=5)
        unrated = dict(STARDEW, user_rating=0)
        boosted_rated, _ = dna.taste_boost(rated, 1.0)
        boosted_unrated, _ = dna.taste_boost(unrated, 1.0)
        self.assertGreater(boosted_rated, boosted_unrated)
        self.assertAlmostEqual(boosted_rated, 1.0 * 1.75 * 1.25)

    def test_taste_boost_neutral_without_f4_fields(self):
        # F4 not landed yet: stub games without progress/user_rating must not crash.
        boosted, chips = dna.taste_boost({"name": "Plain"}, 2.0)
        self.assertEqual(boosted, 2.0 * 1.0 * 1.25)  # novelty for unknown progress
        self.assertEqual(chips, [])

    def test_determinism(self):
        first = dna.parse_dna_query("cozy farming adventure", FIXTURE_GAMES, self.index, "en")
        second = dna.parse_dna_query("cozy farming adventure", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(
            [r["game_id"] for r in first["results"]],
            [r["game_id"] for r in second["results"]],
        )
        self.assertEqual(
            [r["score"] for r in first["results"]],
            [r["score"] for r in second["results"]],
        )

    def test_predicates_filter_before_ranking(self):
        # "under 10 hours" is a structured predicate; Stardew (60h) must be excluded.
        result = dna.parse_dna_query("cozy farming under 10 hours", FIXTURE_GAMES, self.index, "en")
        ids = [row["game_id"] for row in result["results"]]
        self.assertNotIn("g-stardew", ids)

    def test_genre_word_in_natural_query_is_soft(self):
        # "adventure" parses as rules["genre"], but DNA search is semantic:
        # it must rank, not hard-filter (Stardew is Simulation, not Adventure).
        result = dna.parse_dna_query("cozy farming adventure", FIXTURE_GAMES, self.index, "en")
        ids = [row["game_id"] for row in result["results"]]
        self.assertIn("g-stardew", ids)
        self.assertEqual(ids[0], "g-stardew")
        top = result["results"][0]
        self.assertTrue(any(chip.startswith("genre:") for chip in top["why"]))

    def test_bare_genre_word_ranks(self):
        result = dna.parse_dna_query("adventure", FIXTURE_GAMES, self.index, "en")
        ids = [row["game_id"] for row in result["results"]]
        self.assertIn("g-hollow", ids)  # description mentions "adventure"

    def test_empty_query(self):
        result = dna.parse_dna_query("", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(result["results"], [])


class SimilarityTests(unittest.TestCase):
    def setUp(self):
        self.index = dna.rebuild_index(FIXTURE_GAMES, "en")

    def test_like_hollow_knight_surfaces_metroidvanias(self):
        result = dna.parse_dna_query("games like Hollow Knight", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(result["branch"], "similarity")
        self.assertEqual(result["anchor"]["game_id"], "g-hollow")
        ids = [row["game_id"] for row in result["results"]]
        self.assertNotIn("g-hollow", ids)  # anchor never surfaces itself
        # Celeste shares platformer/2D/hand-drawn DNA; Doom shares nothing.
        self.assertIn("g-celeste", ids)

    def test_like_chip(self):
        result = dna.parse_dna_query("like Hollow Knight", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(result["branch"], "similarity")
        top = result["results"][0]
        self.assertIn("like Hollow Knight", top["why"])

    def test_unresolvable_anchor_falls_back(self):
        result = dna.parse_dna_query("games like Zxqvnoth", FIXTURE_GAMES, self.index, "en")
        self.assertEqual(result["branch"], "bm25-unresolved-anchor")
        self.assertIsNone(result["anchor"])

    def test_anchor_patterns(self):
        for query in ("like Hollow Knight", "similar to Hollow Knight", "more like Hollow Knight"):
            self.assertEqual(dna.extract_anchor_title(query), "Hollow Knight")
        self.assertIsNone(dna.extract_anchor_title("cozy farming"))
        self.assertIsNone(dna.extract_anchor_title("I like cozy games"))

    def test_similarity_determinism(self):
        first = dna.parse_dna_query("games like Hollow Knight", FIXTURE_GAMES, self.index, "en")
        second = dna.parse_dna_query("games like Hollow Knight", FIXTURE_GAMES, self.index, "en")
        self.assertEqual([r["game_id"] for r in first["results"]], [r["game_id"] for r in second["results"]])


class IndexIoTests(unittest.TestCase):
    def test_atomic_write_crash_safety(self):
        with tempfile.TemporaryDirectory() as tmp:
            index = dna.rebuild_index(FIXTURE_GAMES, "en")
            dna.save_index_atomic(index, tmp)
            # Simulate a crash mid-write: garbage left in a temp file must not
            # touch the committed index. save_index_atomic writes to a
            # per-write sibling, so the leftover has to be named like one.
            tmp_path = f"{dna.index_path(tmp)}.{os.getpid()}.{threading.get_ident()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as handle:
                handle.write("{not valid json")
            loaded = dna.load_index(tmp)
            self.assertIsNotNone(loaded)
            self.assertEqual(loaded["doc_count"], 4)
            self.assertNotIn("_hashed", loaded)

    def test_concurrent_writers_and_readers_never_collide(self):
        # The background rebuild job, in-flight reconciles and imports all
        # write the same index from threads in one process, while searches
        # read it. A single shared temp name let one writer's rename move the
        # file out from under another, which surfaced to users as a 400 from
        # an unrelated search. Each write now gets its own temp name, and the
        # rename rides out a reader still holding the previous index open --
        # that reader hold is the only thing the retry is for, so readers
        # must keep working throughout the writes.
        errors: list[BaseException] = []

        def writer(tmp: str) -> None:
            try:
                for _ in range(20):
                    dna.save_index_atomic(dna.rebuild_index(FIXTURE_GAMES, "en"), tmp)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        def reader(tmp: str) -> None:
            try:
                for _ in range(20):
                    dna.load_index(tmp)
            except BaseException as exc:  # noqa: BLE001 - reported below
                errors.append(exc)

        with tempfile.TemporaryDirectory() as tmp:
            dna.save_index_atomic(dna.rebuild_index(FIXTURE_GAMES, "en"), tmp)
            threads = [threading.Thread(target=writer, args=(tmp,)) for _ in range(6)]
            threads += [threading.Thread(target=reader, args=(tmp,)) for _ in range(6)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=60)
            for thread in threads:
                self.assertFalse(thread.is_alive(), "a writer or reader deadlocked")
            self.assertEqual([], [str(error) for error in errors])
            self.assertEqual(4, dna.load_index(tmp)["doc_count"])
            self.assertEqual([], glob.glob(os.path.join(tmp, "*.tmp")))

    def test_temp_file_is_removed_when_the_replace_never_succeeds(self):
        # If the rename cannot complete, the half-written temp file must not
        # be left behind: it is a full-looking index sitting next to the real
        # one, and the next write would carry it forward.
        index = dna.rebuild_index(FIXTURE_GAMES, "en")
        with tempfile.TemporaryDirectory() as tmp:
            dna.save_index_atomic(index, tmp)
            with mock.patch("os.replace", side_effect=PermissionError(13, "held open")):
                with self.assertRaises(PermissionError):
                    dna.save_index_atomic(index, tmp)
            self.assertEqual([], glob.glob(os.path.join(tmp, "*.tmp")))
            # The previously committed index is untouched by the failed write.
            self.assertEqual(4, dna.load_index(tmp)["doc_count"])

    def test_temp_cleanup_tolerates_a_vanished_temp_file(self):
        # The cleanup unlink can lose its own race (another writer, or an
        # external delete). That must not mask the write failure that caused
        # the cleanup in the first place.
        index = dna.rebuild_index(FIXTURE_GAMES, "en")
        with tempfile.TemporaryDirectory() as tmp:
            state = {"calls": 0}

            def replace_then_vanish(src, dst, _unlink=os.unlink):
                # Hold the target for the whole retry budget, then take the
                # temp file away as well -- the cleanup unlink then loses its
                # own race, which is what the tolerance is for. The real
                # unlink is a default so the later patch cannot shadow it.
                state["calls"] += 1
                if state["calls"] >= dna._REPLACE_ATTEMPTS:
                    _unlink(src)
                raise PermissionError(13, "held open")

            with mock.patch("os.replace", side_effect=replace_then_vanish), \
                 mock.patch("time.sleep"), \
                 mock.patch("os.unlink", side_effect=FileNotFoundError("gone")) as unlink:
                with self.assertRaises(PermissionError):
                    dna.save_index_atomic(index, tmp)
            self.assertEqual(dna._REPLACE_ATTEMPTS, state["calls"])
            self.assertTrue(unlink.called, "the cleanup must have tried to remove the temp file")
            self.assertEqual([], glob.glob(os.path.join(tmp, "*.tmp")))

    def test_load_missing_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertIsNone(dna.load_index(tmp))

    def test_load_corrupt_returns_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            with open(dna.index_path(tmp), "w", encoding="utf-8") as handle:
                handle.write("garbage{{{")
            self.assertIsNone(dna.load_index(tmp))

    def test_format_and_version(self):
        index = dna.rebuild_index(FIXTURE_GAMES, "en")
        self.assertEqual(index["format"], 1)
        self.assertEqual(index["lexicon_version"], dna.LEXICON_VERSION)

    def test_incremental_upsert_and_remove(self):
        index = dna.rebuild_index(FIXTURE_GAMES, "en")
        new_game = {
            "game_id": "g-new",
            "name": "Farm Together",
            "description": "cozy farming multiplayer",
            "tags": ["cozy"],
        }
        dna.note_game_upserted(index, new_game, "en")
        self.assertEqual(index["doc_count"], 5)
        result = dna.parse_dna_query("cozy farming", FIXTURE_GAMES + [new_game], index, "en")
        ids = [row["game_id"] for row in result["results"]]
        self.assertIn("g-new", ids)
        dna.note_game_removed(index, "g-new")
        self.assertEqual(index["doc_count"], 4)
        self.assertNotIn("g-new", index["games"])

    def test_df_deltas_approximate(self):
        index = dna.rebuild_index(FIXTURE_GAMES, "en")
        before = index["df"].get("farming", 0)
        dna.note_game_upserted(index, {"game_id": "g-x", "name": "X", "description": "farming farming"}, "en")
        self.assertEqual(index["df"].get("farming", 0), before + 1)
        dna.note_game_removed(index, "g-x")
        self.assertEqual(index["df"].get("farming", 0), before)

    def test_signature_mismatch_detected(self):
        index = dna.rebuild_index(FIXTURE_GAMES, "en", state_signature=(1, 2, 3))
        self.assertTrue(dna.signature_matches(index, (1, 2, 3)))
        self.assertFalse(dna.signature_matches(index, (9, 9, 9)))

    def test_index_lives_next_to_data_dir(self):
        # OPENBOX_DATA_DIR (openbox.APP_DIR) is bound at import; the sidecar
        # path must resolve against it — and honor an explicit override.
        import openbox

        self.assertEqual(
            dna.index_path(),
            os.path.join(str(openbox.APP_DIR), dna.INDEX_FILENAME),
        )
        self.assertEqual(
            dna.index_path("/tmp/custom-data"),
            os.path.join("/tmp/custom-data", dna.INDEX_FILENAME),
        )


class CloudSyncTests(unittest.TestCase):
    def test_index_excluded_from_cloud_sync(self):
        path = os.path.join(os.path.dirname(__file__), "..", "app", "cloud_sync.py")
        with open(path, encoding="utf-8") as handle:
            source = handle.read()
        self.assertNotIn("dna_index", source)


class LatencyTests(unittest.TestCase):
    @staticmethod
    def _synthetic_corpus(count):
        rng = random.Random(42)
        words = [f"word{i}" for i in range(2000)]
        games = []
        for i in range(count):
            desc = " ".join(rng.choice(words) for _ in range(40))
            games.append(
                {
                    "game_id": f"g{i}",
                    "name": f"Game {i}",
                    "genre": rng.choice(["RPG", "Shooter", "Puzzle"]),
                    "description": desc,
                    "tags": [rng.choice(words)],
                }
            )
        return games

    def _timed_runs(self, func, warmup=2, measured=7):
        # Discard warm-up (cold caches, noisy neighbors), then take the best
        # of the measured runs: this tests what the code can do, not the
        # machine's current mood. Budgets below assume a quiet Deck-class CPU.
        for _ in range(warmup):
            func()
        best = None
        for _ in range(measured):
            start = time.perf_counter()
            func()
            elapsed = (time.perf_counter() - start) * 1000.0
            best = elapsed if best is None else min(best, elapsed)
        return best

    def test_20k_bm25_latency_budget(self):
        games = self._synthetic_corpus(20000)
        index = dna.rebuild_index(games, "en")

        def run():
            dna.parse_dna_query("cozy farming adventure", games, index, "en", limit=20)

        best = self._timed_runs(run)
        # Contract: < 150 ms on Deck-class CPU; generous CI margin here.
        self.assertLess(best, 300.0, f"best {best:.1f} ms exceeds budget")

    def test_20k_similarity_latency_budget(self):
        games = self._synthetic_corpus(20000)
        index = dna.rebuild_index(games, "en")

        def run():
            return dna.parse_dna_query("games like Game 500", games, index, "en", limit=20)

        result = run()  # warm the hashed-vector cache
        self.assertEqual(result["branch"], "similarity")
        best = self._timed_runs(run, warmup=2, measured=5)
        self.assertLess(best, 1500.0, f"similarity {best:.1f} ms exceeds budget")

    def test_incremental_update_under_50ms(self):
        games = self._synthetic_corpus(2000)
        index = dna.rebuild_index(games, "en")
        game = {"game_id": "g-new", "name": "New Game", "description": "a brand new cozy adventure"}
        start = time.perf_counter()
        dna.note_game_upserted(index, game, "en")
        elapsed = (time.perf_counter() - start) * 1000.0
        # Contract: < 50 ms per game event; generous CI margin.
        self.assertLess(elapsed, 250.0)

    def test_index_json_roundtrip(self):
        with tempfile.TemporaryDirectory() as tmp:
            index = dna.rebuild_index(FIXTURE_GAMES, "en")
            dna.save_index_atomic(index, tmp)
            loaded = dna.load_index(tmp)
            self.assertEqual(loaded["doc_count"], index["doc_count"])
            self.assertEqual(loaded["df"], index["df"])


class RegressionTests(unittest.TestCase):
    """RH-158 / RH-159 regressions."""

    def test_hyphenated_concepts_are_reachable(self):
        # `tokenize` splits on "-", so a hyphenated CONCEPTS key can only match
        # as an adjacent bigram.
        terms = dna.tokenize("open world", "en")
        self.assertEqual(terms, ["open", "world"])
        extra, chips = dna.expand_concepts(terms, "en")
        self.assertTrue(any(chip.startswith("open-world") for chip in chips), chips)
        self.assertTrue(extra)
        # Expansion targets are hyphenated too, and must land on index tokens.
        self.assertTrue(all("-" not in term for term in extra), list(extra))

    def test_taste_boost_applies_before_limit(self):
        games = [
            {"game_id": f"g{i}", "name": f"Cozy Farm {i}",
             "description": "cozy farming valley", "user_rating": 0}
            for i in range(6)
        ]
        games.append({"game_id": "loved", "name": "Cozy Farm Loved",
                      "description": "cozy farming valley", "user_rating": 5,
                      "progress": "Unplayed", "time_to_beat_hours": "nan"})
        index = dna.rebuild_index(games, "en", None)
        result = dna.parse_dna_query("cozy farming", games, index, "en", 1)
        self.assertEqual([r["game_id"] for r in result["results"]], ["loved"])
        self.assertFalse(any("nan" in chip for chip in result["results"][0]["why"]))
        wider = dna.parse_dna_query("cozy farming", games, index, "en", 10)
        scores = [r["score"] for r in wider["results"]]
        self.assertEqual(scores, sorted(scores, reverse=True))


class AvgLenGuardTests(unittest.TestCase):
    """PP-214: `avg_len` must never go negative, and a negative cache is ignored."""

    def test_upsert_of_existing_doc_never_drives_avg_len_negative(self):
        games = [{"game_id": "g1", "name": "Super Mario World", "platform": "SNES",
                  "genre": "Platformer"}]
        index = dna.rebuild_index(games, "en", None)
        index.pop("avg_len", None)  # legacy / partial snapshot
        index["doc_count"] = 2
        dna.note_game_upserted(index, games[0], "en")
        self.assertGreaterEqual(index["avg_len"], 0.0)
        self.assertGreater(dna._avg_doc_len(index), 0.0)

    def test_first_upsert_into_an_empty_index_matches_a_rebuild(self):
        """RH-198: the seeded `avg_len = 1.0` must not be added as a document."""
        game = {"game_id": "g1", "name": "Super Mario World", "platform": "SNES",
                "genre": "Platformer", "description": "jump and run"}
        index = dna.rebuild_index([], "en", None)
        self.assertEqual(index["doc_count"], 0)
        self.assertEqual(index["avg_len"], 1.0)
        dna.note_game_upserted(index, game, "en")
        rebuilt = dna.rebuild_index([game], "en", None)
        self.assertAlmostEqual(index["avg_len"], rebuilt["avg_len"])
        self.assertEqual(index["doc_count"], rebuilt["doc_count"])

    def test_negative_cached_avg_len_is_recomputed(self):
        games = [{"game_id": "g1", "name": "Super Mario World", "platform": "SNES",
                  "genre": "Platformer"}]
        index = dna.rebuild_index(games, "en", None)
        index["avg_len"] = -50.0
        self.assertGreater(dna._avg_doc_len(index), 0.0)

class DnaIncrementalLocaleTests(unittest.TestCase):
    """PP-272: the incremental hook must tokenize with the configured locale."""

    def test_the_library_hook_passes_the_configured_locale(self):
        from handlers import library as library_handlers

        index = {"df": {}, "games": {}}
        state = {"settings": {"locale": "de"}}
        with mock.patch.object(dna, "load_index", return_value=index), \
                mock.patch.object(dna, "note_game_upserted", return_value=index) as note, \
                mock.patch.object(dna, "save_index_atomic"):
            with mock.patch.object(library_handlers, "load_state_readonly", return_value=state):
                library_handlers._dna_note_upserted([{"game_id": "g1", "name": "Spiel"}])
        self.assertEqual(note.call_args.args[2], "de", note.call_args)


if __name__ == "__main__":
    unittest.main(verbosity=2)
