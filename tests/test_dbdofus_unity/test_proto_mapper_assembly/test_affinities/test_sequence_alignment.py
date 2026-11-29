import numpy as np

from DBDofusUnity.proto_mapper_assembly.affinities._sequence_alignment import align_sequences_monotonically

_GAP_PENALTY = -0.3


def test_absorbs_an_insertion_in_the_middle() -> None:
    scores_matrix = np.zeros((3, 4))
    scores_matrix[0, 0] = 1.0
    scores_matrix[2, 3] = 1.0

    aligned = align_sequences_monotonically(
        non_obf_indexes=[0, 1, 2],
        obf_indexes=[0, 1, 2, 3],
        scores_matrix=scores_matrix,
        gap_penalty=_GAP_PENALTY,
    )

    assert aligned[0] == (0, 0)
    assert aligned[-1] == (2, 3)
    assert [non_obf_index for non_obf_index, _ in aligned] == sorted(
        non_obf_index for non_obf_index, _ in aligned
    )
    assert [obf_index for _, obf_index in aligned] == sorted(obf_index for _, obf_index in aligned)


def test_never_crosses_even_when_scores_reward_it() -> None:
    scores_matrix = np.array([[0.0, 1.0], [1.0, 0.0]])

    aligned = align_sequences_monotonically(
        non_obf_indexes=[0, 1],
        obf_indexes=[0, 1],
        scores_matrix=scores_matrix,
        gap_penalty=_GAP_PENALTY,
    )

    assert aligned in {((0, 1),), ((1, 0),)}


def test_tied_matches_keep_the_optimal_score() -> None:
    assert align_sequences_monotonically(
        non_obf_indexes=[0],
        obf_indexes=[0, 1],
        scores_matrix=np.zeros((1, 2)),
        gap_penalty=_GAP_PENALTY,
    ) in {((0, 0),), ((0, 1),)}
