from collections import Counter
from math import log

import numpy as np
from scipy.sparse import csr_array

from DBDofusUnity.proto_mapper_assembly.interfaces.affinity import AffinityResult, AffinitySignalInputs
from DBDofusUnity.proto_mapper_assembly.interfaces.assembly_access import AccessTraceDocument

_SMOOTHING = 1e-9


def build_callee_affinity(signal_inputs: AffinitySignalInputs, /) -> AffinityResult:
    """Return affinity and evidence mask from shared callees, weighted by rarity across both builds."""
    workspace = signal_inputs.workspace
    obf_access_trace = signal_inputs.obf_access_trace
    non_obf_access_trace = signal_inputs.non_obf_access_trace

    obf_callees_by_cls = _collect_callees_by_cls(obf_access_trace)
    non_obf_callees_by_cls = _collect_callees_by_cls(non_obf_access_trace)
    for signature in workspace.non_obf_signatures:
        if signature.message_cls in signal_inputs.overridden_non_obf_classes:
            non_obf_callees_by_cls[signature.message_cls] = Counter(
                callee
                for function_signature in signature.function_signatures
                for callee in function_signature.stable_callees
            )

    obf_classes = [signature.message_cls for signature in workspace.obf_signatures]
    non_obf_classes = [signature.message_cls for signature in workspace.non_obf_signatures]

    left_frequency = _document_frequency(non_obf_callees_by_cls, non_obf_classes)
    right_frequency = _document_frequency(obf_callees_by_cls, obf_classes)
    vocabulary = tuple(sorted(left_frequency.keys() & right_frequency.keys()))
    if not vocabulary:
        affinity = np.zeros((len(non_obf_classes), len(obf_classes)))
        return AffinityResult(affinity, np.zeros_like(affinity, dtype=bool))

    weight_by_callee = {
        callee: log(
            2.0
            / (
                left_frequency[callee] / len(non_obf_classes)
                + right_frequency[callee] / len(obf_classes)
                + _SMOOTHING
            )
        )
        for callee in vocabulary
    }
    non_obf_vectors = _build_weighted_vectors(
        classes=non_obf_classes,
        callees_by_cls=non_obf_callees_by_cls,
        vocabulary=vocabulary,
        weight_by_callee=weight_by_callee,
    )
    obf_vectors = _build_weighted_vectors(
        classes=obf_classes,
        callees_by_cls=obf_callees_by_cls,
        vocabulary=vocabulary,
        weight_by_callee=weight_by_callee,
    )
    affinity = (non_obf_vectors @ obf_vectors.T).toarray()
    applicable_mask = (np.diff(non_obf_vectors.indptr) > 0)[:, None] & (np.diff(obf_vectors.indptr) > 0)[
        None, :
    ]
    return AffinityResult(affinity, applicable_mask)


def _collect_callees_by_cls(access_trace: AccessTraceDocument) -> dict[str, Counter[str]]:
    callees_by_cls: dict[str, Counter[str]] = {}
    for traced_function in access_trace.functions_by_address.values():
        stable_callees = traced_function.stable_callees
        if not stable_callees:
            continue
        touched_classes = {
            access_entry.cls for access_entry in traced_function.access_infos if access_entry.cls
        }
        for message_cls in touched_classes:
            callees_by_cls.setdefault(message_cls, Counter()).update(stable_callees)
    return callees_by_cls


def _document_frequency(callees_by_cls: dict[str, Counter[str]], classes: list[str]) -> Counter[str]:
    document_frequency: Counter[str] = Counter()
    for message_cls in classes:
        document_frequency.update(callees_by_cls.get(message_cls, Counter()).keys())
    return document_frequency


def _build_weighted_vectors(
    *,
    classes: list[str],
    callees_by_cls: dict[str, Counter[str]],
    vocabulary: tuple[str, ...],
    weight_by_callee: dict[str, float],
) -> csr_array:
    column_by_callee = {callee: column for column, callee in enumerate(vocabulary)}
    rows: list[int] = []
    columns: list[int] = []
    weights: list[float] = []
    for row, message_cls in enumerate(classes):
        for callee, count in callees_by_cls.get(message_cls, Counter()).items():
            column = column_by_callee.get(callee)
            if column is None:
                continue
            rows.append(row)
            columns.append(column)
            weights.append((1.0 + log(count)) * weight_by_callee[callee])
    vectors = csr_array((weights, (rows, columns)), shape=(len(classes), len(vocabulary)))
    norms = np.sqrt(vectors.multiply(vectors).sum(axis=1))
    scales = np.divide(1.0, norms, out=np.zeros_like(norms), where=norms > 0.0)
    vectors = vectors.multiply(scales[:, None]).tocsr()
    vectors.eliminate_zeros()
    return vectors
