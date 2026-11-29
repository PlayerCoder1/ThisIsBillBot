import numpy as np
from scipy.optimize import Bounds, LinearConstraint, milp
from scipy.sparse import coo_array

from DBDofusUnity.proto_mapper_assembly.field_mapping.field_constraints import (
    GLOBAL_VALIDATOR_FIELD_GROUPS,
    SET_VALIDATOR_FIELD_GROUPS,
    iter_forbidden_field_assignments,
)
from DBDofusUnity.proto_mapper_assembly.interfaces.field_mapping import PreparedFieldMappingContext
from DBDofusUnity.proto_mapper_assembly.interfaces.runtime_data import NormalizedRuntimeInstance


def solve_field_mapping_ilp(
    *,
    context: PreparedFieldMappingContext,
    similarity_matrix: np.ndarray,
    runtime_instances: tuple[NormalizedRuntimeInstance, ...],
) -> tuple[np.ndarray, np.ndarray] | None:
    """Return an optimal field assignment, or None if the solver fails."""
    rows, cols = similarity_matrix.shape
    if not rows or not cols:
        return np.empty(0, dtype=np.intp), np.empty(0, dtype=np.intp)

    variables = np.arange(rows * cols).reshape(rows, cols)
    constraints = [tuple(row) for row in variables] + [tuple(col) for col in variables.T]
    upper_bounds = [1] * (rows + cols)
    for group in (*SET_VALIDATOR_FIELD_GROUPS, *GLOBAL_VALIDATOR_FIELD_GROUPS):
        if group.message_short_name != context.non_obf_signature.dump_cs_msg.name:
            continue
        for assignment in iter_forbidden_field_assignments(
            group=group,
            non_obf_fields=context.non_obf.fields,
            obf_fields=context.obf.fields,
            runtime_instances=runtime_instances,
        ):
            constraints.append(assignment)
            upper_bounds.append(len(assignment) - 1)

    row_indices = np.repeat(np.arange(len(constraints)), [len(row) for row in constraints])
    column_indices = [index for row in constraints for index in row]
    matrix = coo_array(
        (np.ones(len(column_indices)), (row_indices, column_indices)),
        shape=(len(constraints), rows * cols),
    ).tocsc()
    result = milp(
        -similarity_matrix.ravel().astype(np.float64, copy=False),
        integrality=np.ones(rows * cols, dtype=np.uint8),
        bounds=Bounds(0, 1),
        constraints=LinearConstraint(matrix, -np.inf, upper_bounds),
        options={"mip_rel_gap": 0.0},
    )
    if not result.success or result.x is None:
        return None
    return np.nonzero(result.x.reshape(rows, cols) > 0.5)
