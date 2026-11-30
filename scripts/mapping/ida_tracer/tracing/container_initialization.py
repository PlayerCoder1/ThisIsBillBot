import re
from collections.abc import Iterator

import idaapi

from DBDofusUnity.proto_mapper_assembly.interfaces.dump_cs_message import DumpCSMessageField
from DBDofusUnity.proto_mapper_assembly.interfaces.field_category import FieldCategoryEnum
from DBDofusUnity.proto_mapper_assembly.interfaces.il2cpp_json import AddressMap, MethodDefinition
from scripts.mapping.ida_tracer.core.operands import is_register_operand
from scripts.mapping.ida_tracer.lookups.name_resolution import resolve_owner_class_name
from scripts.mapping.ida_tracer.simulation.constants import RAX_REG, RCX_REG, RDX_REG
from scripts.mapping.ida_tracer.simulation.scan_engine import build_function_scan_plan
from scripts.mapping.ida_tracer.state.basic_block import DecodedInstruction, FunctionScanCache

_CONSTRUCTOR = re.compile(r"\b\w+__+ctor\(")
_COLLECTION_GROUP_PREFIX = "Google.Protobuf.dll/Google/Protobuf/Collections/"


def build_empty_container_store_addresses(
    address_map: AddressMap,
    proto_message_type_lookup: dict[str, str],
    proto_fields_by_class_and_offset: dict[str, dict[int, DumpCSMessageField]],
    function_scan_cache: FunctionScanCache,
) -> frozenset[int]:
    container_constructors: dict[int, FieldCategoryEnum] = {}
    for method in address_map.constructed_generic_methods:
        if not method.group.startswith(_COLLECTION_GROUP_PREFIX) or not _is_parameterless_constructor(method):
            continue
        group = method.group.removeprefix(_COLLECTION_GROUP_PREFIX)
        if group.startswith("MapField`2["):
            container_constructors[int(method.virtual_address, 16)] = FieldCategoryEnum.MAP
        elif group.startswith("RepeatedField`1["):
            container_constructors[int(method.virtual_address, 16)] = FieldCategoryEnum.REPEATED
    store_addresses: set[int] = set()
    for method in address_map.method_definitions:
        if not _is_parameterless_constructor(method):
            continue
        owner = resolve_owner_class_name(method, proto_message_type_lookup)
        fields = proto_fields_by_class_and_offset.get(owner, {}) if owner is not None else {}
        if not any(field.category in container_constructors.values() for field in fields.values()):
            continue
        func = idaapi.get_func(int(method.virtual_address, 16))
        if func is None:
            continue
        plan = build_function_scan_plan(func, function_scan_cache)
        for instructions in plan.instructions_by_block.values():
            for store, category in _find_container_stores(instructions, container_constructors):
                field = fields.get(store.ops[0].addr)
                if field is not None and field.category == category:
                    store_addresses.add(store.ea)
    return frozenset(store_addresses)


def _is_parameterless_constructor(method: MethodDefinition) -> bool:
    signature = method.dot_net_signature
    return signature is not None and signature.endswith("()") and bool(_CONSTRUCTOR.search(method.signature))


def _find_container_stores(
    instructions: tuple[DecodedInstruction, ...], container_constructors: dict[int, FieldCategoryEnum]
) -> Iterator[tuple[DecodedInstruction, FieldCategoryEnum]]:
    for index, call in enumerate(instructions[2:-1], start=2):
        if call.mnemonic != "call" or call.direct_call_target_addr not in container_constructors:
            continue
        receiver, saved = instructions[index - 2 : index]
        if not (
            receiver.mnemonic == saved.mnemonic == "mov"
            and is_register_operand(receiver.ops[0], RCX_REG)
            and is_register_operand(receiver.ops[1], RAX_REG)
            and saved.ops[0].type == idaapi.o_reg
            and is_register_operand(saved.ops[1], RAX_REG)
        ):
            continue
        store_index = index + 1
        after_call = instructions[store_index]
        if (
            after_call.mnemonic == "xor"
            and all(is_register_operand(operand, RDX_REG) for operand in after_call.ops[:2])
            and store_index + 1 < len(instructions)
        ):
            store_index += 1
        store = instructions[store_index]
        if (
            store.mnemonic == "mov"
            and store.ops[0].type == idaapi.o_displ
            and is_register_operand(store.ops[1], saved.ops[0].reg)
        ):
            yield store, container_constructors[call.direct_call_target_addr]
