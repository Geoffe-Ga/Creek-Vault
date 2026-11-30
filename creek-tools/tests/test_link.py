"""Tests for creek.link module — component linkers.

Tests cover EmbeddingLinker, ThreadDetector and EddyDetector. The temporal
linker and its scoring tests were deleted with it (#2159). Orchestration is
covered against the one surviving orchestrator, ``creek.link.link_engine.run_link``, in
``tests/test_link_engine.py`` — the count-only ``LinkingPipeline`` that
used to be exercised here was deleted in #1303.
"""

import logging
from datetime import datetime, timedelta

from creek.config import EmbeddingsConfig
from creek.link import (
    EddyDetector,
    EmbeddingLinker,
    ThreadDetector,
)
from creek.link.eddies import EddyDetector as EddyDetectorDirect
from creek.link.embeddings import EmbeddingLinker as EmbeddingLinkerDirect
from creek.link.threads import ThreadDetector as ThreadDetectorDirect
from creek.models import (
    Fragment,
    FragmentSource,
    Frequency,
    FrequencyClassification,
    Mode,
    Phase,
    SourcePlatform,
    Thread,
    ThreadStatus,
    WavelengthClassification,
)

_TOPIC_VECTORS: dict[str, list[float]] = {}
"""A fake embedder's answers, filled by :func:`_make_fragment` (#2159).

Threads join on embedding similarity only, so a detector needs vectors. Each
classified fragment gets the unit vector of its primary frequency, standing
in for "these notes mean the same thing"; an unclassified one gets none. The
frequency is only the test's way of naming a topic: the detector never reads
it to join, it reads these vectors.
"""

_FREQUENCY_AXES: tuple[Frequency, ...] = tuple(
    f for f in Frequency if f is not Frequency.UNCLASSIFIED
)


def _topic_vector(primary: Frequency) -> list[float]:
    """Return the fake embedder's unit vector for *primary*."""
    index = _FREQUENCY_AXES.index(primary)
    return [1.0 if axis == index else 0.0 for axis in range(len(_FREQUENCY_AXES))]


def _make_fragment(
    title: str = "Test Fragment",
    platform: SourcePlatform = SourcePlatform.CLAUDE,
    created: datetime | None = None,
    primary_freq: Frequency = Frequency.UNCLASSIFIED,
    secondary_freqs: list[Frequency] | None = None,
    phase: Phase = Phase.UNCLASSIFIED,
    mode: Mode = Mode.UNCLASSIFIED,
    emotional_texture: list[str] | None = None,
    fid: str | None = None,
) -> Fragment:
    """Create a Fragment for testing with configurable classification fields.

    The supplied ``created`` is mirrored into ``ingested`` so the
    FEAT-031 ``effective_authored_at`` helper — which falls back to
    ``ingested`` when ``authored_at`` is unset — sees the time the
    test cares about. Without this mirror, every test fragment would
    bucket at construction-time wall-clock and time-window assertions
    would collapse.
    """
    from creek.models import synthetic_fragment_id

    timestamp = created or datetime.now()
    fragment = Fragment(
        id=fid if fid is not None else synthetic_fragment_id(),
        title=title,
        source=FragmentSource(platform=platform),
        created=timestamp,
        ingested=timestamp,
        frequency=FrequencyClassification(
            primary=primary_freq,
            secondary=secondary_freqs or [],
        ),
        wavelength=WavelengthClassification(phase=phase, mode=mode),
        emotional_texture=emotional_texture or [],
    )
    if primary_freq is not Frequency.UNCLASSIFIED:
        _TOPIC_VECTORS[fragment.id] = _topic_vector(primary_freq)
    return fragment


# ---- Package __init__ re-exports ----


class TestPackageExports:
    """Tests that creek.link.__init__ re-exports all public classes."""

    def test_embedding_linker_reexported(self) -> None:
        """EmbeddingLinker should be importable from creek.link."""
        assert EmbeddingLinker is EmbeddingLinkerDirect

    def test_thread_detector_reexported(self) -> None:
        """ThreadDetector should be importable from creek.link."""
        assert ThreadDetector is ThreadDetectorDirect

    def test_eddy_detector_reexported(self) -> None:
        """EddyDetector should be importable from creek.link."""
        assert EddyDetector is EddyDetectorDirect

    def test_deleted_orchestrator_is_not_reexported(self) -> None:
        """``creek.link`` must not resurrect the count-only orchestrator.

        ``LinkingPipeline``/``LinkingResult`` computed the whole link graph
        and returned counts without writing a byte, while ``creek process``
        printed those counts as ``Links found: N`` (#1303). Re-exporting
        either name would mean a second linking code path had come back.
        """
        import creek.link as link_pkg

        assert not hasattr(link_pkg, "LinkingPipeline")
        assert not hasattr(link_pkg, "LinkingResult")
        assert "LinkingPipeline" not in link_pkg.__all__
        assert "LinkingResult" not in link_pkg.__all__


# ---- EmbeddingLinker Tests ----


class TestEmbeddingLinker:
    """Tests for the EmbeddingLinker class."""

    def test_init_stores_config(self) -> None:
        """EmbeddingLinker should store the provided EmbeddingsConfig."""
        config = EmbeddingsConfig(model="test-model", similarity_threshold=0.8)
        linker = EmbeddingLinker(config=config)
        assert linker.config is config

    def test_generate_embeddings_returns_dict(self) -> None:
        """generate_embeddings should return a dict keyed by fragment IDs."""
        config = EmbeddingsConfig()
        linker = EmbeddingLinker(config=config)
        fragments = [_make_fragment("A"), _make_fragment("B")]
        result = linker.generate_embeddings(fragments)
        assert isinstance(result, dict)
        assert len(result) == 2

    def test_generate_embeddings_empty_input(self) -> None:
        """generate_embeddings with empty list should return empty dict."""
        config = EmbeddingsConfig()
        linker = EmbeddingLinker(config=config)
        result = linker.generate_embeddings([])
        assert result == {}

    def test_find_resonances_below_threshold_returns_empty(self) -> None:
        """find_resonances should return empty for dissimilar vectors."""
        config = EmbeddingsConfig(similarity_threshold=0.99)
        linker = EmbeddingLinker(config=config)
        embeddings: dict[str, list[float]] = {
            "frag-1": [1.0, 0.0, 0.0],
            "frag-2": [0.0, 1.0, 0.0],
        }
        result = linker.find_resonances(embeddings)
        assert result == []
        assert isinstance(result, list)

    def test_find_resonances_empty_input(self) -> None:
        """find_resonances with empty dict should return empty list."""
        config = EmbeddingsConfig()
        linker = EmbeddingLinker(config=config)
        result = linker.find_resonances({})
        assert result == []

    def test_generate_embeddings_logs_message(self, caplog) -> None:
        """generate_embeddings should log an info message."""
        config = EmbeddingsConfig()
        linker = EmbeddingLinker(config=config)
        fragments = [_make_fragment("A")]
        with caplog.at_level(logging.INFO, logger="creek.link.embeddings"):
            linker.generate_embeddings(fragments)
        assert any("embedding" in r.message.lower() for r in caplog.records)

    def test_find_resonances_logs_message(self, caplog) -> None:
        """find_resonances should log an info message."""
        config = EmbeddingsConfig()
        linker = EmbeddingLinker(config=config)
        with caplog.at_level(logging.INFO, logger="creek.link.embeddings"):
            linker.find_resonances({"frag-1": [0.1], "frag-2": [0.2]})
        assert any("resonance" in r.message.lower() for r in caplog.records)


# ---- ThreadDetector Tests ----


class TestThreadDetector:
    """Tests for the ThreadDetector class (sliding window + topic consistency)."""

    def test_detect_threads_below_min_fragments_returns_empty_list(self) -> None:
        """Two fragments with default ``min_fragments=3`` yield no threads."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        fragments = [_make_fragment("A"), _make_fragment("B")]
        result = detector.detect_threads(fragments)
        assert result == []
        assert isinstance(result, list)

    def test_detect_threads_empty_input(self) -> None:
        """detect_threads with empty list should return empty list."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        result = detector.detect_threads([])
        assert result == []

    def test_detect_threads_logs_message(self, caplog) -> None:
        """detect_threads should log an info message."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        fragments = [_make_fragment("A")]
        with caplog.at_level(logging.INFO, logger="creek.link.threads"):
            detector.detect_threads(fragments)
        assert any("thread" in r.message.lower() for r in caplog.records)

    def test_detect_threads_simple_cluster(self) -> None:
        """Three frequency-aligned fragments in window form one thread."""
        now = datetime(2026, 4, 1, 12, 0, 0)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "Reading Practice",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F4,
            ),
            _make_fragment(
                "Reading Habits",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F4,
            ),
            _make_fragment(
                "Reading Notes",
                created=now - timedelta(days=1),
                primary_freq=Frequency.F4,
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        thread = result[0]
        assert thread.fragment_count == 3
        assert thread.first_seen == (now - timedelta(days=10)).date()
        assert thread.last_seen == (now - timedelta(days=1)).date()

    def test_detect_threads_respects_min_fragments_argument(self) -> None:
        """min_fragments=2 admits clusters with two members."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "Hiking Logs",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F2,
            ),
            _make_fragment(
                "Hiking Trips",
                created=now - timedelta(days=2),
                primary_freq=Frequency.F2,
            ),
        ]
        result = detector.detect_threads(fragments, min_fragments=2)
        assert len(result) == 1
        assert result[0].fragment_count == 2

    def test_detect_threads_excludes_unconnected_fragments(self) -> None:
        """Fragments with non-overlapping frequencies stay separate."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "Topic A One",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Topic A Two",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Topic A Three",
                created=now - timedelta(days=1),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Different",
                created=now - timedelta(days=2),
                primary_freq=Frequency.F9,
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].fragment_count == 3

    def test_detect_threads_outside_window_does_not_link(self) -> None:
        """Fragments separated by more than window_days are not linked directly."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=10)
        fragments = [
            _make_fragment(
                "A",
                created=now - timedelta(days=100),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "B",
                created=now - timedelta(days=80),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "C",
                created=now - timedelta(days=60),
                primary_freq=Frequency.F1,
            ),
        ]
        result = detector.detect_threads(fragments)
        assert result == []

    def test_detect_threads_chains_via_union_find_across_windows(self) -> None:
        """Overlapping windows transitively merge clusters via union-find."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=20)
        # Fragments at days -40, -25, -10 — A↔B (15d apart) and B↔C (15d
        # apart) both within the 20-day window, but A↔C (30d) would not
        # connect on its own. Union-find must chain them via B.
        fragments = [
            _make_fragment(
                "Anchor One",
                created=now - timedelta(days=40),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Anchor Two",
                created=now - timedelta(days=25),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Anchor Three",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F1,
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].fragment_count == 3

    def test_detect_threads_status_active(self) -> None:
        """Last seen within ACTIVE_DAYS yields ACTIVE status."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Recent {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].status == ThreadStatus.ACTIVE.value

    def test_detect_threads_status_dormant(self) -> None:
        """Last seen between 30 and 180 days yields DORMANT status."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=60)
        fragments = [
            _make_fragment(
                f"Older {i}",
                created=now - timedelta(days=120 - i * 10),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].status == ThreadStatus.DORMANT.value

    def test_detect_threads_status_resolved(self) -> None:
        """Last seen more than 180 days ago yields RESOLVED status."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=120)
        fragments = [
            _make_fragment(
                f"Ancient {i}",
                created=now - timedelta(days=400 - i * 30),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].status == ThreadStatus.RESOLVED.value

    def test_detect_threads_title_is_the_structural_placeholder(self) -> None:
        """No word of a title names the thread: source and span do (#2159)."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "The Garden Project Begins",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Garden Update Notes",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Garden Harvest Reflection",
                created=now - timedelta(days=1),
                primary_freq=Frequency.F1,
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert result[0].title == "Claude, Mar 2026"

    def test_detect_threads_frequency_affinity_picks_most_common(self) -> None:
        """Frequency affinity reflects the dominant primary frequency(s)."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "One",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F2,
                secondary_freqs=[Frequency.F7],
            ),
            _make_fragment(
                "Two",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F2,
                secondary_freqs=[Frequency.F7],
            ),
            _make_fragment(
                "Three",
                created=now - timedelta(days=1),
                primary_freq=Frequency.F2,
                secondary_freqs=[Frequency.F7],
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        assert Frequency.F2.value in result[0].frequency_affinity

    def test_detect_threads_uses_embeddings_when_provided(self) -> None:
        """High-similarity embeddings link frequency-aligned fragments."""
        now = datetime(2026, 4, 1)
        embeddings = {
            "frag-1": [1.0, 0.0, 0.0],
            "frag-2": [1.0, 0.0, 0.0],
            "frag-3": [1.0, 0.0, 0.0],
        }
        detector = ThreadDetector(embeddings=embeddings, now=now)
        fragments = [
            Fragment(
                id="frag-1",
                title="Embeds One",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=10),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
            Fragment(
                id="frag-2",
                title="Embeds Two",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=5),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
            Fragment(
                id="frag-3",
                title="Embeds Three",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=1),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 1

    def test_detect_threads_low_embedding_similarity_blocks_link(self) -> None:
        """Orthogonal embeddings prevent topic consistency even with shared freq."""
        now = datetime(2026, 4, 1)
        embeddings = {
            "frag-1": [1.0, 0.0, 0.0],
            "frag-2": [0.0, 1.0, 0.0],
            "frag-3": [0.0, 0.0, 1.0],
        }
        detector = ThreadDetector(embeddings=embeddings, now=now)
        fragments = [
            Fragment(
                id="frag-1",
                title="Alpha",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=10),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
            Fragment(
                id="frag-2",
                title="Beta",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=5),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
            Fragment(
                id="frag-3",
                title="Gamma",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=now - timedelta(days=1),
                frequency=FrequencyClassification(primary=Frequency.F1),
            ),
        ]
        result = detector.detect_threads(fragments)
        assert result == []

    def test_detect_threads_fragments_without_vectors_join_nothing(self) -> None:
        """A fragment with no embedding joins no thread (#2159).

        The fake embedder gives an unclassified fragment no vector, so this
        is the no-vector case; no label agreement stands in for similarity.
        """
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Unclassified {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.UNCLASSIFIED,
            )
            for i in range(3)
        ]
        result = detector.detect_threads(fragments)
        assert result == []

    def test_detect_threads_threads_sorted_by_first_seen(self) -> None:
        """Returned threads are ordered by ``first_seen`` ascending."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=10)
        fragments = [
            # Cluster A around -100 days (frequency F1)
            _make_fragment(
                f"Old A {i}",
                created=now - timedelta(days=100 - i),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ] + [
            # Cluster B around -10 days (frequency F2)
            _make_fragment(
                f"New B {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F2,
            )
            for i in range(3)
        ]
        result = detector.detect_threads(fragments)
        assert len(result) == 2
        assert result[0].first_seen < result[1].first_seen

    def test_thread_members_property_exposes_membership(self) -> None:
        """The ``thread_members`` property reports detected memberships."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Member {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        threads = detector.detect_threads(fragments)
        assert len(threads) == 1
        members = detector.thread_members[threads[0].id]
        assert set(members) == {f.id for f in fragments}

    def test_thread_members_resets_on_new_detection(self) -> None:
        """A fresh detect_threads run replaces any prior membership map."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        first = [
            _make_fragment(
                f"First {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        detector.detect_threads(first)
        # Second run with too few fragments should clear membership
        detector.detect_threads([_make_fragment("Solo")])
        assert detector.thread_members == {}

    def test_detect_threads_buckets_by_authored_at_not_created(self) -> None:
        """FEAT-031: bucketing uses ``authored_at`` when present.

        Three fragments share the same ``created`` (the wall-clock moment
        Creek ingested them) but carry ``authored_at`` values spread
        across two years. With a 30-day window, bucketing on ``created``
        would happily fold them into one thread; bucketing on
        ``authored_at`` correctly leaves them too far apart to link.
        """
        now = datetime(2026, 4, 1)
        ingest_moment = now - timedelta(hours=1)
        # All three appear at the same "ingested" wall-clock moment, but
        # were authored years apart.
        authored_dates = [
            datetime(2024, 1, 15, 9, 0, 0),
            datetime(2025, 2, 10, 9, 0, 0),
            datetime(2026, 3, 20, 9, 0, 0),
        ]
        fragments = [
            Fragment(
                id=f"frag-feat031-thr-{i}",
                title=f"Reading Practice {i}",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=ingest_moment,
                ingested=ingest_moment,
                authored_at=authored,
                frequency=FrequencyClassification(primary=Frequency.F4),
                wavelength=WavelengthClassification(phase=Phase.UNCLASSIFIED),
            )
            for i, authored in enumerate(authored_dates)
        ]
        detector = ThreadDetector(_TOPIC_VECTORS, now=now, window_days=30)
        result = detector.detect_threads(fragments)
        # Spread across years; window is 30 days → no thread forms.
        assert result == []

    def test_detect_threads_first_last_seen_use_authored_at(self) -> None:
        """FEAT-031: thread ``first_seen``/``last_seen`` use ``authored_at``.

        Three fragments share the same ingest wall-clock but their
        ``authored_at`` values span ~20 days, all within the 30-day
        window so they unite into a single thread. The thread bounds
        must reflect the authored dates, not the (identical) ingested
        timestamp.
        """
        now = datetime(2026, 4, 1)
        ingest_moment = now - timedelta(hours=1)
        # Earliest authored 25 days ago, latest 5 days ago (within window).
        authored_dates = [
            now - timedelta(days=25),
            now - timedelta(days=15),
            now - timedelta(days=5),
        ]
        fragments = [
            Fragment(
                id=f"frag-feat031-bounds-{i}",
                title=f"Reading {i}",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=ingest_moment,
                ingested=ingest_moment,
                authored_at=authored,
                frequency=FrequencyClassification(primary=Frequency.F4),
                wavelength=WavelengthClassification(phase=Phase.UNCLASSIFIED),
            )
            for i, authored in enumerate(authored_dates)
        ]
        vectors = {f.id: _topic_vector(Frequency.F4) for f in fragments}
        detector = ThreadDetector(vectors, now=now, window_days=30)
        result = detector.detect_threads(fragments)
        assert len(result) == 1
        thread = result[0]
        # If bucketing used ``created``, both bounds would equal
        # ingest_moment.date() — i.e. they would be equal. The authored
        # range must surface explicit min/max separation.
        assert thread.first_seen == authored_dates[0].date()
        assert thread.last_seen == authored_dates[-1].date()


class TestThreadAssignment:
    """Tests for assign_fragments_to_threads."""

    def test_assignment_adds_wikilinks(self) -> None:
        """Fragments belonging to a thread receive a wiki-link."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                "Garden Notes A",
                created=now - timedelta(days=10),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Garden Notes B",
                created=now - timedelta(days=5),
                primary_freq=Frequency.F1,
            ),
            _make_fragment(
                "Garden Notes C",
                created=now - timedelta(days=1),
                primary_freq=Frequency.F1,
            ),
        ]
        threads = detector.detect_threads(fragments)
        updated = detector.assign_fragments_to_threads(fragments, threads)
        assert len(threads) == 1
        wikilink = f"[[{threads[0].title}]]"
        for frag in updated:
            assert wikilink in frag.threads

    def test_assignment_updates_thread_fragment_count(self) -> None:
        """assign_fragments_to_threads refreshes each thread's fragment_count."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Pebbles {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F3,
            )
            for i in range(3)
        ]
        threads = detector.detect_threads(fragments)
        # Mutate count to ensure it's reset
        threads[0].fragment_count = 0
        detector.assign_fragments_to_threads(fragments, threads)
        assert threads[0].fragment_count == 3

    def test_assignment_skips_unassigned_fragments(self) -> None:
        """Fragments not in any thread are returned unchanged."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        cluster = [
            _make_fragment(
                f"Topic {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F1,
            )
            for i in range(3)
        ]
        loner = _make_fragment(
            "Loner",
            created=now - timedelta(days=2),
            primary_freq=Frequency.F9,
        )
        fragments = [*cluster, loner]
        threads = detector.detect_threads(fragments)
        updated = detector.assign_fragments_to_threads(fragments, threads)
        loner_updated = next(f for f in updated if f.id == loner.id)
        assert loner_updated is loner
        assert loner_updated.threads == []

    def test_assignment_does_not_duplicate_existing_links(self) -> None:
        """Pre-existing wiki-links are not duplicated."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Tea Ceremony {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F4,
            )
            for i in range(3)
        ]
        threads = detector.detect_threads(fragments)
        wikilink = f"[[{threads[0].title}]]"
        # Pre-add the wikilink to one fragment
        fragments[0] = fragments[0].model_copy(update={"threads": [wikilink]})
        detector._thread_members[threads[0].id] = [f.id for f in fragments]
        updated = detector.assign_fragments_to_threads(fragments, threads)
        assert updated[0].threads.count(wikilink) == 1

    def test_assignment_returns_new_fragment_instances(self) -> None:
        """Assigned fragments are returned as fresh copies (no mutation)."""
        now = datetime(2026, 4, 1)
        detector = ThreadDetector(_TOPIC_VECTORS, now=now)
        fragments = [
            _make_fragment(
                f"Sourdough {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F5,
            )
            for i in range(3)
        ]
        threads = detector.detect_threads(fragments)
        updated = detector.assign_fragments_to_threads(fragments, threads)
        for original, new in zip(fragments, updated, strict=True):
            assert original.threads == []
            assert new.threads != []


class TestThreadMergeSuggestions:
    """Tests for the suggest_merges heuristic."""

    def test_suggest_merges_flags_overlapping_titles(self) -> None:
        """Threads with shared title words and frequencies are flagged."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        thread_a = Thread(
            title="Garden Project",
            frequency_affinity=[Frequency.F2],
        )
        thread_b = Thread(
            title="Garden Updates",
            frequency_affinity=[Frequency.F2],
        )
        suggestions = detector.suggest_merges([thread_a, thread_b])
        assert len(suggestions) == 1
        assert suggestions[0] == (thread_a, thread_b)

    def test_suggest_merges_ignores_disjoint_titles(self) -> None:
        """Threads with no shared content words are not suggested."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        thread_a = Thread(
            title="Apple Pie Recipe",
            frequency_affinity=[Frequency.F1],
        )
        thread_b = Thread(
            title="Mountain Hike",
            frequency_affinity=[Frequency.F1],
        )
        suggestions = detector.suggest_merges([thread_a, thread_b])
        assert suggestions == []

    def test_suggest_merges_requires_frequency_overlap(self) -> None:
        """Identical titles with disjoint frequency affinities don't merge."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        thread_a = Thread(
            title="Cooking Notes",
            frequency_affinity=[Frequency.F1],
        )
        thread_b = Thread(
            title="Cooking Notes",
            frequency_affinity=[Frequency.F9],
        )
        suggestions = detector.suggest_merges([thread_a, thread_b])
        assert suggestions == []

    def test_suggest_merges_empty_input(self) -> None:
        """Empty thread list returns no suggestions."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        assert detector.suggest_merges([]) == []

    def test_suggest_merges_skips_titles_without_content_words(self) -> None:
        """Single-letter titles produce no merges."""
        detector = ThreadDetector(_TOPIC_VECTORS)
        thread_a = Thread(title="X", frequency_affinity=[Frequency.F1])
        thread_b = Thread(title="X", frequency_affinity=[Frequency.F1])
        assert detector.suggest_merges([thread_a, thread_b]) == []


# ---- EddyDetector Tests ----


def _eddy_fragment(
    frag_id: str,
    title: str,
    *,
    created: datetime,
    threads: list[str] | None = None,
) -> Fragment:
    """Build a Fragment with an explicit ID (needed to match embeddings).

    Mirrors ``created`` into ``ingested`` so the FEAT-031
    ``effective_authored_at`` helper — which falls back to ``ingested``
    when ``authored_at`` is unset — sees the time the test cares about.
    Without the mirror, eddy formation dates would anchor to
    construction-time wall-clock instead of the configured offsets.
    """
    return Fragment(
        id=frag_id,
        title=title,
        source=FragmentSource(platform=SourcePlatform.CLAUDE),
        created=created,
        ingested=created,
        frequency=FrequencyClassification(primary=Frequency.F1),
        wavelength=WavelengthClassification(phase=Phase.UNCLASSIFIED),
        threads=threads or [],
    )


def _dense_embeddings(ids: list[str]) -> dict[str, list[float]]:
    """Return tight-cluster embeddings (all nearly identical)."""
    return {fid: [1.0, 0.0, 0.0] for fid in ids}


class TestEddyDetector:
    """Tests for the density-clustering EddyDetector."""

    def test_detect_eddies_without_embeddings_returns_empty(self) -> None:
        """No embeddings supplied → no eddies can be detected."""
        detector = EddyDetector()
        fragments = [_make_fragment(f"F{i}") for i in range(6)]
        assert detector.detect_eddies(fragments) == []

    def test_detect_eddies_empty_input(self) -> None:
        """detect_eddies with empty list should return empty list."""
        detector = EddyDetector()
        result = detector.detect_eddies([])
        assert result == []
        assert isinstance(result, list)

    def test_detect_eddies_below_min_fragments_returns_empty(self) -> None:
        """Fewer embedded fragments than min_fragments yields no eddies."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-e{i}" for i in range(3)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        fragments = [
            _eddy_fragment(fid, f"Ceramics {i}", created=now - timedelta(days=i))
            for i, fid in enumerate(ids)
        ]
        assert detector.detect_eddies(fragments) == []

    def test_detect_eddies_logs_message(self, caplog) -> None:
        """detect_eddies should log an info message."""
        detector = EddyDetector()
        fragments = [_make_fragment("A")]
        with caplog.at_level(logging.INFO, logger="creek.link.eddies"):
            detector.detect_eddies(fragments)
        assert any("edd" in r.message.lower() for r in caplog.records)

    def test_detect_eddies_dense_scattered_cluster_detected(self) -> None:
        """Dense cluster of temporally scattered fragments forms one eddy."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-s{i}" for i in range(6)]
        # Spread fragments across 2 years so temporal direction
        # is diluted vs their near-identical embeddings.
        day_offsets = [600, 45, 400, 120, 500, 15]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        fragments = [
            _eddy_fragment(
                fid,
                "Identity Work",
                created=now - timedelta(days=day_offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        eddy = result[0]
        assert eddy.fragment_count == 6
        assert eddy.title != ""

    def test_detect_eddies_filters_out_directional_clusters(self) -> None:
        """Clusters whose drift grows monotonically with time are threads."""
        now = datetime(2026, 4, 1)
        n = 8
        ids = [f"frag-d{i}" for i in range(n)]
        # Embeddings that drift steadily along x-axis with chronological
        # order — produces a Spearman correlation of 1.0.
        embeddings = {fid: [1.0 - 0.05 * i, 0.05 * i, 0.0] for i, fid in enumerate(ids)}
        detector = EddyDetector(
            embeddings=embeddings,
            eps=0.9,  # large neighbourhood so all land in one cluster
            min_samples=3,
        )
        fragments = [
            _eddy_fragment(
                fid,
                f"Drift {i}",
                created=now - timedelta(days=(n - i) * 5),
            )
            for i, fid in enumerate(ids)
        ]
        assert detector.detect_eddies(fragments) == []

    def test_detect_eddies_sparse_points_return_empty(self) -> None:
        """Orthogonal embeddings leave every point a DBSCAN noise entry."""
        now = datetime(2026, 4, 1)
        embeddings = {
            "frag-x0": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
            "frag-x1": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0],
            "frag-x2": [0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
            "frag-x3": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0],
            "frag-x4": [0.0, 0.0, 0.0, 0.0, 1.0, 0.0],
            "frag-x5": [0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
        }
        detector = EddyDetector(embeddings=embeddings)
        fragments = [
            _eddy_fragment(fid, f"Loner {i}", created=now - timedelta(days=i * 30))
            for i, fid in enumerate(embeddings)
        ]
        assert detector.detect_eddies(fragments) == []

    def test_detect_eddies_ignores_fragments_without_embeddings(self) -> None:
        """Fragments without an embedding entry are skipped during clustering."""
        now = datetime(2026, 4, 1)
        embedded_ids = [f"frag-m{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(embedded_ids))
        day_offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Creative Practice",
                created=now - timedelta(days=day_offsets[i]),
            )
            for i, fid in enumerate(embedded_ids)
        ]
        # Add loose fragments with no embeddings — they must not crash
        # detection nor become members.
        fragments.extend(
            [
                _make_fragment("Loose 1", created=now - timedelta(days=1)),
                _make_fragment("Loose 2", created=now - timedelta(days=2)),
            ],
        )
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        assert result[0].fragment_count == 6

    def test_detect_eddies_separates_distinct_topic_clusters(self) -> None:
        """Two disjoint dense clusters yield two eddies."""
        now = datetime(2026, 4, 1)
        cluster_a = [f"frag-a{i}" for i in range(6)]
        cluster_b = [f"frag-b{i}" for i in range(6)]
        embeddings = {fid: [1.0, 0.0, 0.0] for fid in cluster_a}
        embeddings.update({fid: [0.0, 1.0, 0.0] for fid in cluster_b})
        detector = EddyDetector(embeddings=embeddings)
        offsets_a = [600, 45, 400, 120, 500, 15]
        offsets_b = [700, 30, 300, 200, 550, 90]
        fragments = [
            _eddy_fragment(
                fid,
                "Contemplation",
                created=now - timedelta(days=offsets_a[i]),
            )
            for i, fid in enumerate(cluster_a)
        ]
        fragments.extend(
            _eddy_fragment(
                fid,
                "Craftsmanship",
                created=now - timedelta(days=offsets_b[i]),
            )
            for i, fid in enumerate(cluster_b)
        )
        result = detector.detect_eddies(fragments)
        assert len(result) == 2
        members = sorted(sorted(ids) for ids in detector.eddy_members.values())
        assert members == [sorted(cluster_a), sorted(cluster_b)]

    def test_detect_eddies_title_is_the_structural_placeholder(self) -> None:
        """No title word names the eddy; its source and span do (#2159)."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-t{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        titles = [
            "Garden Journal Monday",
            "Garden Notes",
            "Garden Reflection",
            "Garden Planning",
            "Garden Harvest",
            "Garden Weekend",
        ]
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(fid, titles[i], created=now - timedelta(days=offsets[i]))
            for i, fid in enumerate(ids)
        ]
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        assert result[0].title == "Claude, Aug 2024-Mar 2026"

    def test_detect_eddies_formed_date_uses_median_created(self) -> None:
        """Eddy.formed is the median fragment creation date."""
        now = datetime(2026, 4, 1, 12, 0, 0)
        ids = [f"frag-f{i}" for i in range(5)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        # Offsets sorted asc: 5, 100, 250, 400, 700 → median index 2 → 250 days ago.
        offsets = [400, 5, 700, 250, 100]
        fragments = [
            _eddy_fragment(
                fid,
                "Voicework Study",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        assert result[0].formed == (now - timedelta(days=250)).date()

    def test_detect_eddies_flowing_threads_identified(self) -> None:
        """Threads wiki-linked on member fragments flow through the eddy."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-fl{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                ids[0],
                "Teaching Philosophy",
                created=now - timedelta(days=offsets[0]),
                threads=["[[Teaching]]"],
            ),
            _eddy_fragment(
                ids[1],
                "Teaching Voice",
                created=now - timedelta(days=offsets[1]),
                threads=["[[Teaching]]", "[[Voice]]"],
            ),
            _eddy_fragment(
                ids[2],
                "Teaching Reflection",
                created=now - timedelta(days=offsets[2]),
                threads=["[[Voice]]"],
            ),
        ]
        fragments.extend(
            _eddy_fragment(
                ids[i],
                "Teaching Notes",
                created=now - timedelta(days=offsets[i]),
            )
            for i in range(3, 6)
        )
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        assert result[0].threads == ["[[Teaching]]", "[[Voice]]"]

    def test_detect_eddies_sorted_by_formed_ascending(self) -> None:
        """Multiple eddies are returned sorted by formation date ascending."""
        now = datetime(2026, 4, 1)
        # Cluster A: all old (formed earliest median), cluster B: all recent.
        cluster_a = [f"frag-oa{i}" for i in range(5)]
        cluster_b = [f"frag-ob{i}" for i in range(5)]
        embeddings = {fid: [1.0, 0.0, 0.0] for fid in cluster_a}
        embeddings.update({fid: [0.0, 1.0, 0.0] for fid in cluster_b})
        detector = EddyDetector(embeddings=embeddings)
        offsets_old = [800, 650, 700, 720, 680]
        offsets_new = [30, 15, 60, 90, 45]
        fragments = [
            _eddy_fragment(
                fid,
                "Ancient Theme",
                created=now - timedelta(days=offsets_old[i]),
            )
            for i, fid in enumerate(cluster_a)
        ]
        fragments.extend(
            _eddy_fragment(
                fid,
                "Recent Theme",
                created=now - timedelta(days=offsets_new[i]),
            )
            for i, fid in enumerate(cluster_b)
        )
        result = detector.detect_eddies(fragments)
        assert len(result) == 2
        assert result[0].formed < result[1].formed

    def test_eddy_members_property_reports_membership(self) -> None:
        """The eddy_members property exposes detected memberships."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-mem{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Somatic Work",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        eddies = detector.detect_eddies(fragments)
        assert len(eddies) == 1
        members = detector.eddy_members[eddies[0].id]
        assert set(members) == set(ids)

    def test_eddy_members_resets_on_new_detection(self) -> None:
        """A fresh detect_eddies run replaces any prior membership map."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-r{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        first = [
            _eddy_fragment(
                fid,
                "Silent Work",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        detector.detect_eddies(first)
        # Second call with empty fragments clears membership map.
        detector.detect_eddies([])
        assert detector.eddy_members == {}

    def test_detect_eddies_formed_uses_authored_at_not_created(self) -> None:
        """FEAT-031: ``Eddy.formed`` is the median ``authored_at`` date.

        All six fragments share the same ``created`` (single ingest
        moment) but were authored on widely separated dates. Bucketing
        on ``created`` would put the formation date at "today"; correct
        FEAT-031 behaviour anchors it to the median authored date.
        """
        now = datetime(2026, 4, 1, 12, 0, 0)
        ingest_moment = now - timedelta(hours=1)
        ids = [f"frag-feat031-eddy-{i}" for i in range(5)]
        # Offsets sorted ascending: 5, 100, 250, 400, 700 days ago.
        # Median index 2 → 250 days ago = expected ``formed`` date.
        authored_offsets = [400, 5, 700, 250, 100]
        fragments = [
            Fragment(
                id=fid,
                title="Voicework Study",
                source=FragmentSource(platform=SourcePlatform.CLAUDE),
                created=ingest_moment,
                ingested=ingest_moment,
                authored_at=now - timedelta(days=authored_offsets[i]),
                frequency=FrequencyClassification(primary=Frequency.F1),
                wavelength=WavelengthClassification(phase=Phase.UNCLASSIFIED),
            )
            for i, fid in enumerate(ids)
        ]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        result = detector.detect_eddies(fragments)
        assert len(result) == 1
        # Without FEAT-031 the median would be ingest_moment.date(); the
        # correct answer is 250 days before ``now``.
        assert result[0].formed == (now - timedelta(days=250)).date()
        assert result[0].formed != ingest_moment.date()


class TestEddyAssignment:
    """Tests for assign_fragments_to_eddies."""

    def test_assignment_adds_wikilinks(self) -> None:
        """Fragments belonging to an eddy receive a wiki-link."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-aa{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Rest Practice",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        eddies = detector.detect_eddies(fragments)
        updated = detector.assign_fragments_to_eddies(fragments, eddies)
        assert len(eddies) == 1
        wikilink = f"[[{eddies[0].title}]]"
        for frag in updated:
            assert wikilink in frag.eddies

    def test_assignment_updates_eddy_fragment_count(self) -> None:
        """assign_fragments_to_eddies refreshes each eddy's fragment_count."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-ac{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Ritual Work",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        eddies = detector.detect_eddies(fragments)
        eddies[0].fragment_count = 0
        detector.assign_fragments_to_eddies(fragments, eddies)
        assert eddies[0].fragment_count == 6

    def test_assignment_skips_unassigned_fragments(self) -> None:
        """Fragments not in any eddy are returned unchanged."""
        now = datetime(2026, 4, 1)
        member_ids = [f"frag-am{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(member_ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Nature Study",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(member_ids)
        ]
        loner = _make_fragment("Loner", created=now - timedelta(days=1))
        fragments.append(loner)
        eddies = detector.detect_eddies(fragments)
        updated = detector.assign_fragments_to_eddies(fragments, eddies)
        loner_updated = next(f for f in updated if f.id == loner.id)
        assert loner_updated is loner
        assert loner_updated.eddies == []

    def test_assignment_does_not_duplicate_existing_links(self) -> None:
        """Pre-existing wiki-links are not duplicated."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-ad{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Reflection",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        eddies = detector.detect_eddies(fragments)
        wikilink = f"[[{eddies[0].title}]]"
        fragments[0] = fragments[0].model_copy(update={"eddies": [wikilink]})
        updated = detector.assign_fragments_to_eddies(fragments, eddies)
        assert updated[0].eddies.count(wikilink) == 1

    def test_assignment_returns_new_fragment_instances(self) -> None:
        """Assigned fragments are returned as fresh copies (no mutation)."""
        now = datetime(2026, 4, 1)
        ids = [f"frag-an{i}" for i in range(6)]
        detector = EddyDetector(embeddings=_dense_embeddings(ids))
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(
                fid,
                "Solitude Work",
                created=now - timedelta(days=offsets[i]),
            )
            for i, fid in enumerate(ids)
        ]
        eddies = detector.detect_eddies(fragments)
        updated = detector.assign_fragments_to_eddies(fragments, eddies)
        for original, new in zip(fragments, updated, strict=True):
            assert original.eddies == []
            assert new.eddies != []


# ---- Issue #880: bounded, honestly-named clusters ----


class TestIssue880Detectors:
    """Regression tests for message-stream cluster degeneration (#880)."""

    @staticmethod
    def _embedded_pair_corpus() -> tuple[list[Fragment], dict[str, list[float]]]:
        """Return three F1 fragments where only two carry an embedding.

        Returns:
            The fragments and a partial embedding map — the shape of a
            vault whose embedding cache is mid-rebuild.
        """
        now = datetime(2026, 4, 1)
        fragments = [
            _make_fragment(
                f"Kiln notes {i}",
                created=now - timedelta(days=10 - i),
                primary_freq=Frequency.F1,
                fid=f"frag-880t-{i}",
            )
            for i in range(3)
        ]
        return fragments, {
            "frag-880t-0": [1.0, 0.0, 0.0],
            "frag-880t-1": [1.0, 0.0, 0.0],
        }

    def test_eddy_id_is_stable_across_runs(self) -> None:
        """Re-detecting the same cluster yields the same eddy id.

        A random uuid meant every ``creek link`` run rewrote every eddy page
        under a fresh filename. Segmentation and splitting produce many more,
        smaller eddies, which multiplies that churn — so eddy identity now
        mirrors the content-stable thread identity from #718.
        """
        now = datetime(2026, 4, 1)
        ids = [f"frag-880e-{i}" for i in range(6)]
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(fid, "Kiln firing log", created=now - timedelta(days=off))
            for fid, off in zip(ids, offsets, strict=True)
        ]
        embeddings = _dense_embeddings(ids)

        first = EddyDetector(embeddings=embeddings).detect_eddies(fragments)
        second = EddyDetector(embeddings=embeddings).detect_eddies(fragments)

        assert len(first) == 1
        assert [e.id for e in first] == [e.id for e in second]
        assert first[0].id.startswith("eddy-")

    def test_eddy_and_thread_pages_carry_a_description(self) -> None:
        """Generated clusters never ship the empty description they used to.

        Neither detector ever passed ``description``, so 212 of 214
        linker-written pages in the demo vault shipped ``description: ''``.
        """
        now = datetime(2026, 4, 1)
        ids = [f"frag-880d-{i}" for i in range(6)]
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(fid, "Kiln firing log", created=now - timedelta(days=off))
            for fid, off in zip(ids, offsets, strict=True)
        ]
        eddies = EddyDetector(embeddings=_dense_embeddings(ids)).detect_eddies(
            fragments,
        )
        assert eddies
        assert all(eddy.description.strip() for eddy in eddies)

        thread_frags, _ = self._embedded_pair_corpus()
        threads = ThreadDetector(_TOPIC_VECTORS, now=now).detect_threads(thread_frags)
        assert threads
        assert all(thread.description.strip() for thread in threads)

    def test_missing_embedding_does_not_union_on_an_embedded_corpus(self) -> None:
        """The fail-open is closed: an unembedded fragment does not chain.

        ``_topic_consistent`` returned ``True`` on frequency overlap alone
        whenever either embedding was absent, so a partially-embedded vault
        unioned far more aggressively than its similarity gate implied. Two
        of these three fragments are embedded; the third must not join them.
        """
        now = datetime(2026, 4, 1)
        fragments, embeddings = self._embedded_pair_corpus()

        threads = ThreadDetector(
            embeddings=embeddings,
            now=now,
        ).detect_threads(fragments, min_fragments=3)

        assert threads == []

    def test_colliding_titles_are_disambiguated_within_a_run(self) -> None:
        """Two clusters that would share a title get distinct wiki-link names.

        ``assign_fragments_to_eddies`` interpolates the title straight into
        ``[[...]]``, so a collision sends both memberships to whichever page
        resolves first.
        """
        now = datetime(2026, 4, 1)
        cluster_a = [f"frag-880u-a{i}" for i in range(6)]
        cluster_b = [f"frag-880u-b{i}" for i in range(6)]
        embeddings = {fid: [1.0, 0.0, 0.0] for fid in cluster_a}
        embeddings.update({fid: [0.0, 1.0, 0.0] for fid in cluster_b})
        offsets = [600, 45, 400, 120, 500, 15]
        fragments = [
            _eddy_fragment(fid, "Kiln firing log", created=now - timedelta(days=off))
            for fid, off in zip(cluster_a, offsets, strict=True)
        ]
        fragments.extend(
            _eddy_fragment(fid, "Kiln firing log", created=now - timedelta(days=off))
            for fid, off in zip(cluster_b, offsets, strict=True)
        )

        eddies = EddyDetector(embeddings=embeddings).detect_eddies(fragments)

        assert len(eddies) == 2
        assert len({eddy.title for eddy in eddies}) == 2
