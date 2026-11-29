from pathlib import Path

from DBDofusUnity.proto_mapper_assembly.interfaces.assembly_access import (
    AccessTraceDocument,
)


def parse_access_trace_document(path: str) -> AccessTraceDocument:
    with Path(path).open(encoding="utf-8") as file:
        return AccessTraceDocument.model_validate_json(file.read())
