from DBDofusUnity.proto_mapper_assembly.interfaces.dump_cs_message import DumpCSMessageField
from DBDofusUnity.proto_mapper_assembly.interfaces.field_category import FieldCategoryEnum
from DBDofusUnity.proto_mapper_assembly.parsers._clr_type_utils import (
    extract_map_inner_types,
    extract_repeated_inner_type,
)


def resolve_scoped_field_types(
    fields: list[DumpCSMessageField],
    scope: str,
    categories: dict[str, FieldCategoryEnum],
) -> list[DumpCSMessageField]:
    resolved: list[DumpCSMessageField] = []
    for field in fields:
        map_types = extract_map_inner_types(field.normalized_type)
        value_type = (
            map_types[1]
            if map_types
            else extract_repeated_inner_type(field.normalized_type) or field.normalized_type
        )
        value_category = _resolve_category(value_type, scope, categories)
        key_category = _resolve_category(map_types[0], scope, categories) if map_types else None
        category = field.category
        if category in {FieldCategoryEnum.MESSAGE, FieldCategoryEnum.ENUM} and value_category is not None:
            category = value_category
        resolved.append(
            field.model_copy(
                update={
                    "category": category,
                    "enum_value_type": _enum_name(value_type, value_category, field.enum_value_type),
                    "enum_key_type": (
                        _enum_name(map_types[0], key_category, field.enum_key_type) if map_types else None
                    ),
                }
            )
        )
    return resolved


def _resolve_category(
    type_name: str,
    scope: str,
    categories: dict[str, FieldCategoryEnum],
) -> FieldCategoryEnum | None:
    # Resolve relative CLR names from the enclosing type outward before considering global names.
    while scope:
        category = categories.get(f"{scope}.{type_name}")
        if category is not None:
            return category
        scope = scope.rpartition(".")[0]
    return categories.get(type_name)


def _enum_name(type_name: str, category: FieldCategoryEnum | None, previous: str | None) -> str | None:
    if category is None:
        return previous
    return type_name.rsplit(".", maxsplit=1)[-1] if category == FieldCategoryEnum.ENUM else None
