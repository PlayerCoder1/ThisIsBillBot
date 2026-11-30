from bisect import bisect_left
from collections.abc import Mapping
from dataclasses import dataclass, field

import numpy as np

from DBDofusUnity.proto_mapper_assembly.interfaces.matching import MatchingWorkspace
from DBDofusUnity.proto_mapper_assembly.interfaces.pinned_pairs import PinnedPairsConfig
from DBDofusUnity.proto_mapper_assembly.runtime.runtime_store import CaptureSequencesBySession, RuntimeDataStore

type Cell = tuple[int, int]


@dataclass(frozen=True)
class SequenceMessage:
    position: int
    message_cls: str
    non_obf_index: int


@dataclass(frozen=True)
class Assignment:
    position: int
    obf_index: int
    non_obf_index: int


@dataclass(frozen=True)
class BeamState:
    assignments: tuple[Assignment, ...]
    objective: float
    order_evidence_count: int
    strength_by_obf_index: Mapping[int, float]
    assigned_obf_indexes: tuple[int, ...] = ()


@dataclass(frozen=True)
class OrderEvidence:
    confidences: tuple[float, ...]
    strength_by_obf_index: Mapping[int, float]


@dataclass(frozen=True)
class CaptureOrderIndex:
    capture_sequences_by_obf_index: Mapping[int, CaptureSequencesBySession]
    captured_obf_indexes: frozenset[int]
    """Includes legacy captures without a session or sequence."""
    pinned_obf_indexes: frozenset[int]
    pinned_non_obf_message_classes: frozenset[str]
    confidence_by_obf_pair: dict[Cell, float | None] = field(default_factory=dict[Cell, float | None])

    @classmethod
    def build(
        cls,
        *,
        workspace: MatchingWorkspace,
        pinned_pairs_config: PinnedPairsConfig,
        runtime_data_store: RuntimeDataStore,
    ) -> "CaptureOrderIndex":
        # Root obfuscated classes have no namespace; nested classes are not capture hint targets.
        obf_index_by_cls = workspace.signature_indexes.obf_index_by_cls
        return cls(
            capture_sequences_by_obf_index={
                obf_index: sequences_by_session
                for runtime_key, sequences_by_session in (
                    runtime_data_store.capture_sequences_by_session_by_name.items()
                )
                if (obf_index := obf_index_by_cls.get(runtime_key)) is not None
            },
            captured_obf_indexes=frozenset(
                obf_index
                for runtime_key in runtime_data_store.content_by_name.root
                if (obf_index := obf_index_by_cls.get(runtime_key)) is not None
            ),
            pinned_obf_indexes=frozenset(
                obf_index
                for obf_message_cls in pinned_pairs_config.pinned_pair_msg_by_obf
                if (obf_index := obf_index_by_cls.get(obf_message_cls)) is not None
            ),
            pinned_non_obf_message_classes=frozenset(pinned_pairs_config.pinned_pair_msg_by_non_obf),
        )

    def order_confidence(self, *, before_index: int, after_index: int) -> float | None:
        """Return None when the messages share no capture session."""
        pair_key = (before_index, after_index)
        if pair_key in self.confidence_by_obf_pair:
            return self.confidence_by_obf_pair[pair_key]
        before_by_session = self.capture_sequences_by_obf_index.get(before_index, {})
        after_by_session = self.capture_sequences_by_obf_index.get(after_index, {})
        session_scores = [
            _local_order_confidence(before_sequences, after_sequences)
            # Sort to keep floating-point accumulation deterministic across processes.
            for session_id in sorted(before_by_session.keys() & after_by_session.keys())
            if (before_sequences := before_by_session[session_id])
            and (after_sequences := after_by_session[session_id])
        ]
        confidence = (sum(session_scores) + 0.5) / (len(session_scores) + 1) if session_scores else None
        self.confidence_by_obf_pair[pair_key] = confidence
        return confidence


def _local_order_confidence(before: tuple[int, ...], after: tuple[int, ...]) -> float:
    if len(before) < len(after):
        return _nearest_follows_fraction(before, after)
    if len(after) < len(before):
        return 1.0 - _nearest_follows_fraction(after, before)
    return (_nearest_follows_fraction(before, after) + 1.0 - _nearest_follows_fraction(after, before)) / 2


def _nearest_follows_fraction(anchors: tuple[int, ...], candidates: tuple[int, ...]) -> float:
    score = 0.0
    for anchor in anchors:
        right = bisect_left(candidates, anchor)
        if right < len(candidates) and candidates[right] == anchor:
            score += 0.5
            continue
        distance_before = anchor - candidates[right - 1] if right else float("inf")
        distance_after = candidates[right] - anchor if right < len(candidates) else float("inf")
        if distance_after < distance_before:
            score += 1.0
        elif distance_after == distance_before:
            score += 0.5
    return score / len(anchors)


@dataclass(frozen=True)
class OrderContext:
    workspace: MatchingWorkspace
    scores_matrix: np.ndarray
    capture_order_index: CaptureOrderIndex

    @property
    def capture_sequences_by_obf_index(self) -> Mapping[int, CaptureSequencesBySession]:
        return self.capture_order_index.capture_sequences_by_obf_index

    @property
    def captured_obf_indexes(self) -> frozenset[int]:
        return self.capture_order_index.captured_obf_indexes

    def is_pinned_obf(self, obf_index: int) -> bool:
        return obf_index in self.capture_order_index.pinned_obf_indexes

    def is_pinned_non_obf(self, non_obf_message_cls: str) -> bool:
        return non_obf_message_cls in self.capture_order_index.pinned_non_obf_message_classes

    def scores_row(self, non_obf_index: int) -> list[float]:
        row: list[float] = self.scores_matrix[non_obf_index].tolist()
        return row

    def order_confidence(self, *, before_index: int, after_index: int) -> float | None:
        return self.capture_order_index.order_confidence(before_index=before_index, after_index=after_index)

    def order_evidence(
        self, *, position: int, candidate_index: int, assignments: tuple[Assignment, ...]
    ) -> OrderEvidence:
        confidences: list[float] = []
        strength_by_obf_index: dict[int, float] = {}
        for assignment in assignments:
            if assignment.obf_index == candidate_index:
                continue
            before_index, after_index = (
                (assignment.obf_index, candidate_index)
                if assignment.position < position
                else (candidate_index, assignment.obf_index)
            )
            confidence = self.order_confidence(before_index=before_index, after_index=after_index)
            if confidence is not None:
                confidences.append(confidence)
                strength = 2.0 * confidence - 1.0
                if strength > 0.0:
                    for index in (before_index, after_index):
                        strength_by_obf_index[index] = max(strength_by_obf_index.get(index, 0.0), strength)
        return OrderEvidence(
            confidences=tuple(confidences), strength_by_obf_index=strength_by_obf_index
        )
