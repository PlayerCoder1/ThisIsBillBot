import re
from collections.abc import Iterator
from dataclasses import dataclass

from tree_sitter import Language, Node, Parser
from tree_sitter_c_sharp import language

_LANGUAGE = Language(language())
_GENERATED_NAMESPACE = re.compile(
    rb"(?m)^(\s*namespace )(<PrivateImplementationDetails>\{[0-9a-fA-F-]+\})(?=\r?$)"
)
_TYPE_INDEX = re.compile(rb"//\s*TypeDefIndex:\s*(\d+)")
_TYPES = {"class_declaration", "struct_declaration", "interface_declaration"}
_NAMESPACE_TRANSLATION = bytes.maketrans(b"<>{}-", b"_____")


@dataclass(frozen=True, slots=True)
class Declaration:
    node: Node
    body: Node
    name: str
    namespace: str | None
    parent: str | None
    index: int | None

    @property
    def scope(self) -> str:
        return ".".join(part for part in (self.namespace, self.parent, self.name) if part)


def parse_source(source: bytes) -> Node:
    normalized = _GENERATED_NAMESPACE.sub(
        lambda match: match[1] + match[2].translate(_NAMESPACE_TRANSLATION), source
    )
    return Parser(_LANGUAGE).parse(normalized).root_node


def node_text(source: bytes, node: Node) -> str:
    return source[node.start_byte : node.end_byte].decode("utf-8")


def modifiers(source: bytes, node: Node) -> set[str]:
    return {node_text(source, child) for child in node.named_children if child.type == "modifier"}


def declarations(
    source: bytes, root: Node, namespace: str | None = None, parent: str | None = None
) -> Iterator[Declaration]:
    for node in root.named_children:
        body = node.child_by_field_name("body")
        name_node = node.child_by_field_name("name")
        if body is None or name_node is None:
            continue
        name = node_text(source, name_node)
        if node.type == "namespace_declaration":
            scope = namespace
            if not name.startswith("<PrivateImplementationDetails>"):
                scope = f"{namespace}.{name}" if namespace else name
            yield from declarations(source, body, scope, parent)
        elif node.type in _TYPES or node.type == "enum_declaration":
            match = _TYPE_INDEX.search(source[name_node.end_byte : body.start_byte])
            index = int(match[1]) if match else None
            flags = modifiers(source, node)
            if node.type == "enum_declaration":
                if "public" in flags:
                    yield Declaration(node, body, name, namespace, parent, None)
                continue
            child_parent = parent
            is_generic = any(child.type == "type_parameter_list" for child in node.named_children)
            if (
                index is not None
                and not is_generic
                and flags & {"public", "private", "internal", "protected"}
            ):
                yield Declaration(node, body, name, namespace, parent, index)
                child_parent = f"{parent}.{name}" if parent else name
            yield from declarations(source, body, namespace, child_parent)


def parse_enum_member_values(code: str) -> dict[str, dict[str, int]]:
    source = code.encode()
    result: dict[str, dict[str, int]] = {}
    for declaration in declarations(source, parse_source(source)):
        if declaration.node.type != "enum_declaration":
            continue
        members: dict[str, int] = {}
        for member in declaration.body.named_children:
            if member.type != "enum_member_declaration":
                continue
            name = member.child_by_field_name("name")
            value = member.child_by_field_name("value")
            if name is not None and value is not None:
                literal = node_text(source, value)
                if re.fullmatch(r"-?\d+", literal):
                    members[node_text(source, name)] = int(literal)
        if members:
            result[declaration.name] = members
    return result
