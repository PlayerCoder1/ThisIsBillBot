from collections.abc import Sequence

import numpy as np
from Bio.Align import PairwiseAligner


def align_sequences_monotonically(
    *,
    non_obf_indexes: Sequence[int],
    obf_indexes: Sequence[int],
    scores_matrix: np.ndarray,
    gap_penalty: float,
) -> tuple[tuple[int, int], ...]:
    """Return the paired positions from the first optimal global alignment."""
    left_count = len(non_obf_indexes)
    right_count = len(obf_indexes)
    if left_count == 0 or right_count == 0:
        return ()

    alphabet_size = left_count + right_count
    substitution_matrix = np.zeros((alphabet_size, alphabet_size))
    substitution_matrix[:left_count, left_count:] = scores_matrix[np.ix_(non_obf_indexes, obf_indexes)]
    left = np.arange(left_count, dtype=np.int32)
    right = np.arange(left_count, alphabet_size, dtype=np.int32)
    aligner = PairwiseAligner(
        mode="global",
        gap_score=gap_penalty,
        substitution_matrix=substitution_matrix,
        epsilon=1e-12,
    )
    left_positions, right_positions = aligner.align(left, right)[0].indices
    return tuple(
        (non_obf_indexes[left_position], obf_indexes[right_position])
        for left_position, right_position in zip(left_positions, right_positions, strict=True)
        if left_position >= 0 and right_position >= 0
    )
