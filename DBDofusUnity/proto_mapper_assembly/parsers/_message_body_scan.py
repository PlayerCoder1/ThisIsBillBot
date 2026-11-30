import re
from dataclasses import dataclass

from tree_sitter import Node

from DBDofusUnity.proto_mapper_assembly.interfaces.dump_cs_message import (
    DumpCSMessageField,
    DumpCSMessageProperty,
)
from DBDofusUnity.proto_mapper_assembly.parsers._clr_type_utils import normalize_clr_type
from DBDofusUnity.proto_mapper_assembly.parsers._dump_cs_structure import (
    modifiers,
    node_text,
    trailing_comment,
)
from DBDofusUnity.proto_mapper_assembly.parsers._message_body_oneof import build_synthetic_oneof_fields
from DBDofusUnity.proto_mapper_assembly.parsers._message_body_reconcile import (
    ExcludedBooleanProperty,
    reconcile_message_body,
)
from DBDofusUnity.proto_mapper_assembly.parsers.clr_types import categorize_field, extract_enum_type_fields

_OFFSET = re.compile(rb"//[ \t]*0x([0-9a-fA-F]+)")
_ADDRESS_RANGE_PATTERN = re.compile(r"0x([0-9a-fA-F]+)-0x[0-9a-fA-F]+")
_PROPERTY_INFRASTRUCTURE_TYPES: frozenset[str] = frozenset({"MessageDescriptor"})
_FIELD_INFRASTRUCTURE_TYPES: frozenset[str] = frozenset({"UnknownFieldSet"})


@dataclass(frozen=True)
class MessageBodyScanData:
    fields: list[DumpCSMessageField]
    field_positions_by_name: dict[str, int]
    properties: list[DumpCSMessageProperty]
    property_positions_by_name: dict[str, int]
    excluded_boolean_properties: list[ExcludedBooleanProperty]
    const_int_positions: list[int]


def parse_message_body(
    source: bytes,
    body: Node,
    enum_names: frozenset[str] = frozenset(),
) -> tuple[list[DumpCSMessageField], list[DumpCSMessageProperty]]:
    scan_data = scan_message_body(source, body, enum_names)
    fields = scan_data.fields
    properties = scan_data.properties
    reconcile_message_body(
        fields=fields,
        properties=properties,
        excluded_boolean_properties=scan_data.excluded_boolean_properties,
        const_int_positions=scan_data.const_int_positions,
        field_positions_by_name=scan_data.field_positions_by_name,
    )
    fields.extend(
        build_synthetic_oneof_fields(
            fields=fields,
            properties=properties,
            property_positions_by_name=scan_data.property_positions_by_name,
            field_positions_by_name=scan_data.field_positions_by_name,
            enum_names=enum_names,
        )
    )
    return fields, properties


def scan_message_body(
    source: bytes,
    body: Node,
    enum_names: frozenset[str] = frozenset(),
) -> MessageBodyScanData:
    data = MessageBodyScanData([], {}, [], {}, [], [])
    for node in body.named_children:
        if node.type == "field_declaration":
            _scan_field(source, node, enum_names, data)
        elif node.type == "property_declaration":
            _scan_property(source, node, data)
    return data


def _scan_field(source: bytes, node: Node, enum_names: frozenset[str], data: MessageBodyScanData) -> None:
    flags = modifiers(source, node)
    declaration = next((child for child in node.named_children if child.type == "variable_declaration"), None)
    if declaration is None:
        return
    type_node = declaration.child_by_field_name("type")
    if type_node is None:
        return
    clr_type = node_text(source, type_node)
    offset = _OFFSET.match(trailing_comment(source, node))
    for variable in declaration.named_children:
        if variable.type != "variable_declarator":
            continue
        name = variable.child_by_field_name("name")
        if name is None:
            continue
        field_name = node_text(source, name)
        if "const" in flags:
            if (
                "public" in flags
                and clr_type == "int"
                and variable.named_children[-1].type == "integer_literal"
            ):
                value = node_text(source, variable.named_children[-1])
                if value.isdecimal():
                    data.const_int_positions.append(node.start_byte)
            continue
        if offset is None or not flags & {"public", "private", "protected"}:
            continue
        data.field_positions_by_name[field_name] = node.start_byte
        normalized_type = normalize_clr_type(clr_type)
        if "static" in flags or normalized_type in _FIELD_INFRASTRUCTURE_TYPES:
            continue
        type_arguments = _container_type_arguments(source, type_node, normalized_type)
        enum_key_type, enum_value_type = extract_enum_type_fields(
            normalized_type, enum_names, type_arguments=type_arguments
        )
        data.fields.append(
            DumpCSMessageField(
                clr_type=clr_type,
                normalized_type=normalized_type,
                category=categorize_field(clr_type, enum_names),
                memory_offset=int(offset[1], 16),
                field_name=field_name,
                is_proto_field=not field_name.startswith("_"),
                enum_key_type=enum_key_type,
                enum_value_type=enum_value_type,
            )
        )


def _container_type_arguments(source: bytes, type_node: Node, normalized_type: str) -> tuple[str, ...]:
    container, _, _ = normalized_type.partition("<")
    argument_count = {"RepeatedField": 1, "MapField": 2}.get(container)
    if argument_count is None or type_node.type != "generic_name":
        return ()
    arguments = next(child for child in type_node.named_children if child.type == "type_argument_list")
    types = tuple(
        normalize_clr_type(node_text(source, child))
        for child in arguments.named_children
        if not child.is_extra
    )
    return types if len(types) == argument_count else ()


def _scan_property(source: bytes, node: Node, data: MessageBodyScanData) -> None:
    flags = modifiers(source, node)
    if "public" not in flags or "static" in flags:
        return
    if any(child.type == "explicit_interface_specifier" for child in node.named_children):
        return
    type_node = node.child_by_field_name("type")
    name_node = node.child_by_field_name("name")
    accessors = node.child_by_field_name("accessors")
    if type_node is None or name_node is None or accessors is None:
        return
    clr_type = node_text(source, type_node)
    name = node_text(source, name_node)
    if clr_type in _PROPERTY_INFRASTRUCTURE_TYPES or clr_type.startswith("MessageParser<"):
        return
    accessor_names = [
        node_text(source, accessor_name)
        for accessor in accessors.named_children
        if (accessor_name := accessor.child_by_field_name("name")) is not None
        and accessor.child_by_field_name("body") is None
        and not any(child.type in {"modifier", "attribute_list"} for child in accessor.named_children)
    ]
    if accessor_names != ["get", "set"]:
        if clr_type == "bool":
            data.excluded_boolean_properties.append(ExcludedBooleanProperty(name, node.start_byte))
        if "RepeatedField<" not in clr_type and "MapField<" not in clr_type:
            return
    getter, setter = _parse_property_addresses(trailing_comment(source, node).decode())
    data.property_positions_by_name[name] = node.start_byte
    data.properties.append(
        DumpCSMessageProperty(
            clr_type=clr_type,
            normalized_type=normalize_clr_type(clr_type),
            property_name=name,
            getter_address=getter,
            setter_address=setter,
        )
    )


def _parse_property_addresses(comment: str) -> tuple[int | None, int | None]:
    matches = _ADDRESS_RANGE_PATTERN.findall(comment)
    if not matches:
        return None, None
    getter_address = int(matches[0], 16)
    setter_address = int(matches[1], 16) if len(matches) > 1 else None
    return getter_address, setter_address
