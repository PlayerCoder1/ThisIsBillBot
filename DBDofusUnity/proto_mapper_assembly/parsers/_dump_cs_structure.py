import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

from tree_sitter import Language, Node, Parser
from tree_sitter_c_sharp import language

_LANGUAGE = Language(language())
_GENERATED_NAMESPACE = re.compile(
    rb"(?m)^(\s*namespace )(<PrivateImplementationDetails>\{[0-9a-fA-F-]+\})(?=\r?$)"
)
_TYPE_INDEX = re.compile(rb"//\s*TypeDefIndex:\s*(\d+)")
_TYPES = {"class_declaration", "struct_declaration", "interface_declaration"}
_NAMESPACE_TRANSLATION = bytes.maketrans(b"<>{}-", b"_____")
_METHOD_ADDRESS = re.compile(rb"//\s*(0x[0-9A-Fa-f]+)-0x[0-9A-Fa-f]+\s*$")
_METHOD_NODES = {
    "method_declaration",
    "constructor_declaration",
    "destructor_declaration",
    "operator_declaration",
    "conversion_operator_declaration",
}
_PARAMETER_MODIFIERS = {"ref", "out", "in", "params", "this", "scoped", "readonly"}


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


def trailing_comment(source: bytes, node: Node) -> bytes:
    sibling = node.next_named_sibling
    if sibling is None or sibling.type != "comment" or sibling.start_point.row != node.end_point.row:
        return b""
    return source[sibling.start_byte : sibling.end_byte]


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


def read_method_signatures(path: Path) -> dict[int, str]:
    source = path.read_text(encoding="utf-8", errors="ignore").encode()
    stack = [parse_source(source)]
    signatures: dict[int, str] = {}
    while stack:
        node = stack.pop()
        if node.type not in _METHOD_NODES:
            if node.type in {
                "compilation_unit",
                "namespace_declaration",
                "declaration_list",
                "class_declaration",
                "struct_declaration",
                "interface_declaration",
                "ERROR",
            }:
                stack.extend(reversed(node.named_children))
            continue
        address = _METHOD_ADDRESS.fullmatch(trailing_comment(source, node))
        parameters = node.child_by_field_name("parameters")
        if address is None or parameters is None or node.children[-1].type != ";":
            continue
        head = next(
            child for child in node.children if child.type not in {"modifier", "attribute_list", "comment"}
        )
        declaration = source[head.start_byte : parameters.start_byte].decode()
        parameter_types = [
            _parameter_type(source, parameter, parameter.child_by_field_name("name"))
            for parameter in parameters.named_children
            if parameter.type == "parameter"
        ]
        if (params_name := parameters.child_by_field_name("name")) is not None:
            children = parameters.children
            last_separator = max(index for index, child in enumerate(children) if child.type in {"(", ","})
            first = children[last_separator + 1]
            parameter_types.append(_parameter_type(source, first, params_name))
        if any(not value for value in parameter_types):
            continue
        signatures[int(address[1], 16)] = f"{' '.join(declaration.split())}({', '.join(parameter_types)})"
    return signatures


def _parameter_type(source: bytes, node: Node, name: Node | None) -> str:
    if name is None or name.start_byte == name.end_byte:
        return ""
    end = name.end_byte if source[name.start_byte : name.start_byte + 1] == b"@" else name.start_byte
    tokens = source[node.start_byte : end].decode().split("=", 1)[0].split()
    while tokens and tokens[0] in _PARAMETER_MODIFIERS:
        tokens.pop(0)
    return " ".join(tokens)
