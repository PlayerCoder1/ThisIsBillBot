from bisect import bisect_right
from collections.abc import Iterable
from pathlib import Path

from DBDofusUnity.proto_mapper_assembly.interfaces.dump_cs_message import DumpCSMessage
from DBDofusUnity.proto_mapper_assembly.interfaces.field_category import FieldCategoryEnum
from DBDofusUnity.proto_mapper_assembly.parsers._dump_cs_structure import (
    declarations,
    modifiers,
    node_text,
    parse_source,
)
from DBDofusUnity.proto_mapper_assembly.parsers._message_body_scan import parse_message_body
from DBDofusUnity.proto_mapper_assembly.parsers._scoped_field_types import resolve_scoped_field_types

_TRACKING_CS_NAMES = (
    "Ankama.Dofus.Protocol.Connection.cs",
    "Ankama.Dofus.Protocol.Game.cs",
    "Core.cs",
)


def parse_messages(dump_cs_path: str) -> list[DumpCSMessage]:
    return _parse_dump(dump_cs_path, messages_only=True)


def load_tracking_types(base_dir: Path) -> list[DumpCSMessage]:
    return [item for path in iter_tracking_cs_paths(base_dir / "cs") for item in parse_types(str(path))]


def iter_tracking_cs_paths(cs_dir: Path) -> Iterable[Path]:
    for name in _TRACKING_CS_NAMES:
        path = cs_dir / name
        if path.is_file():
            yield path


def parse_types(dump_cs_path: str) -> list[DumpCSMessage]:
    return _parse_dump(dump_cs_path, messages_only=False)


def _parse_dump(path: str, *, messages_only: bool) -> list[DumpCSMessage]:
    source = Path(path).read_text(encoding="utf-8", errors="ignore").encode()
    items = list(declarations(source, parse_source(source)))
    enum_names = frozenset(item.name for item in items if item.index is None)
    categories = {
        item.scope: FieldCategoryEnum.ENUM if item.index is None else FieldCategoryEnum.MESSAGE
        for item in items
    }
    markers = sorted(
        (item.index, item.name)
        for item in items
        if item.index is not None
        and item.node.type == "class_declaration"
        and "static" in modifiers(source, item.node)
        and any(
            b"FileDescriptor" in source[child.start_byte : child.end_byte]
            for child in item.body.named_children
            if child.type not in {"class_declaration", "struct_declaration", "enum_declaration"}
        )
    )
    marker_indices = [index for index, _ in markers]
    result: list[DumpCSMessage] = []
    for item in items:
        if item.index is None:
            continue
        base_list = next((child for child in item.node.named_children if child.type == "base_list"), None)
        bases = (
            [node_text(source, child) for child in base_list.named_children if child.type != "comment"]
            if base_list
            else []
        )
        if messages_only and not any("IMessage" in base for base in bases):
            continue
        fields, properties = parse_message_body(source, item.body, enum_names)
        marker_position = max(0, bisect_right(marker_indices, item.index) - 1)
        result.append(
            DumpCSMessage(
                file_descriptor=markers[marker_position][1] if markers else item.name,
                name=item.name,
                fields=resolve_scoped_field_types(fields, item.scope, categories),
                properties=properties,
                namespace=item.namespace,
                parent_name=item.parent,
                base_class_name=bases[0].split("<", 1)[0].strip() if bases else None,
            )
        )
    return result
