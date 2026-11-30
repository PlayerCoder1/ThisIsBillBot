from collections.abc import Callable
from pathlib import Path

from DBDofusUnity.proto_mapper_assembly.parsers.dump_cs_parser import parse_types

CODE = (
    "public class fal // TypeDefIndex: 1\n"
    "{\n"
    "    private struct _DelayPlacementDisplay_d__10 : IAsyncStateMachine"
    " // TypeDefIndex: 2\n"
    "    {\n"
    "        public fal __4__this; // 0x10\n"
    "        public jcm message; // 0x18\n"
    "    }\n"
    "}\n"
    "\n"
    "public class Child : fal, IDisposable // TypeDefIndex: 4\n"
    "{\n"
    "}\n"
    "\n"
    "public sealed class jcm : IMessage<jcm>, IBufferMessage // TypeDefIndex: 3\n"
    "{\n"
    "    private int value_; // 0x18\n"
    "}\n"
)


class TestParseTypes:
    def test_nested_fields_keep_their_owning_type(self, dump_cs: Callable[[str], Path]) -> None:
        code = """
namespace <PrivateImplementationDetails>{66F8E3B4-D04C-4897-AA34-6EE877B1A301}
{
    public class Parent // TypeDefIndex: 1
    {
        public int first; // 0x10
        public class Nested // TypeDefIndex: 2
        {
            public int child; // 0x10
        }
        public int last; // 0x14
    }
}
"""
        parent, nested = parse_types(str(dump_cs(code)))
        assert parent.namespace is None
        assert [field.field_name for field in parent.fields] == ["first", "last"]
        assert nested.composed_name == "Parent.Nested"
        assert [field.field_name for field in nested.fields] == ["child"]

    def test_member_syntax_distinguishes_fields_from_event_accessors(
        self, dump_cs: Callable[[str], Path]
    ) -> None:
        code = """
namespace Example
{
    public class Container // TypeDefIndex: 1
    {
        private string label = "}";
        protected internal bool enabled; // 0x18
        public event Action Clicked { add; // 0x1234-0x1235
            remove; // 0x1235-0x1236
        }
    }
}
"""
        (container,) = parse_types(str(dump_cs(code)))
        assert container.namespace == "Example"
        assert [(field.field_name, field.normalized_type) for field in container.fields] == [
            ("enabled", "bool")
        ]

    def test_private_state_machine_keeps_message_field(self, dump_cs: Callable[[str], Path]) -> None:
        path = str(dump_cs(CODE))
        parsed_types = parse_types(path)

        state_machine = next(
            current_type
            for current_type in parsed_types
            if current_type.composed_name == "fal._DelayPlacementDisplay_d__10"
        )
        message_field = next(
            (field for field in state_machine.fields if field.field_name == "message"),
            None,
        )

        assert message_field is not None
        assert message_field.normalized_type == "jcm"
        assert message_field.memory_offset == 0x18

    def test_type_base_class_name_is_parsed_from_first_base_clause_entry(
        self, dump_cs: Callable[[str], Path]
    ) -> None:
        path = str(dump_cs(CODE))
        parsed_types = parse_types(path)

        child = next(current_type for current_type in parsed_types if current_type.composed_name == "Child")

        assert child.base_class_name == "fal"
