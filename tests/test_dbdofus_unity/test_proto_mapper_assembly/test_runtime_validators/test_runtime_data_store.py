import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from tests.fixtures.proto_mapper.message_builders import root_message
from tests.fixtures.proto_mapper.runtime_builders import runtime_entry
from google.protobuf.empty_pb2 import Empty

from DBDofusUnity.proto_mapper_assembly.interfaces.dump_cs_message import DumpCSMessage
from DBDofusUnity.proto_mapper_assembly.runtime.runtime_store import RuntimeDataStore
from utils.singleton import Singleton


def _reload_capture() -> RuntimeDataStore:
    Singleton._instances.pop(RuntimeDataStore)
    return RuntimeDataStore()


def _write_runtime_capture(
    path: Path, schema_fingerprint: str, root: dict[str, list[dict[str, object]]]
) -> None:
    path.parent.mkdir(exist_ok=True)
    path.write_text(
        json.dumps({"schema_fingerprint": schema_fingerprint, "root": root}),
        encoding="utf-8",
    )


class TestRuntimeDataStore:
    @pytest.mark.parametrize("from_server", [True, False])
    def test_game_message_capture_stores_unpacked_obfuscated_payload(
        self,
        runtime_data_store: RuntimeDataStore,
        from_server: bool,
    ) -> None:
        from DBDofusUnity.datas.protos.non_obf.game.game_message_pb2 import Event
        from DBDofusUnity.datas.protos.non_obf.game.spell_pb2 import SpellItem, SpellsEvent
        from src.protocol.protocol_game import (
            get_game_msg,
            get_mapping_proto_to_obf,
            get_obf_game_message_from_msg,
        )

        spells = SpellsEvent(
            human_spells=[SpellItem(spell_id=13108, spell_level=1)], spell_visualisation=True
        )
        packed = get_obf_game_message_from_msg(Event.DESCRIPTOR.full_name, spells)
        assert packed is not None
        game_message, _ = packed
        spell_event_name, spell_fields = get_mapping_proto_to_obf()[SpellsEvent.DESCRIPTOR.full_name]
        spell_item_name, _ = get_mapping_proto_to_obf()[SpellItem.DESCRIPTOR.full_name]

        get_game_msg(game_message.SerializeToString(), do_dump_values=True, from_server=from_server)
        runtime_data_store.write_captured_content()

        captured_messages = _reload_capture().content_by_name
        assert captured_messages.root[spell_event_name][0].from_server is from_server
        assert captured_messages.root[game_message.DESCRIPTOR.full_name][0].from_server is None
        assert captured_messages.root[spell_item_name][0].from_server is None
        captured_spells = captured_messages.root[spell_event_name][0].model_extra
        assert captured_spells is not None
        assert captured_spells[spell_fields["human_spells"]]
        assert captured_spells[spell_fields["mutant_spells"]] == []

    def test_game_message_capture_skips_root_and_payload_when_disabled(
        self,
        runtime_data_store: RuntimeDataStore,
    ) -> None:
        from DBDofusUnity.datas.protos.non_obf.game.game_message_pb2 import Event
        from DBDofusUnity.datas.protos.non_obf.game.spell_pb2 import SpellItem, SpellsEvent
        from src.protocol.protocol_game import get_game_msg, get_obf_game_message_from_msg

        spells = SpellsEvent(
            human_spells=[SpellItem(spell_id=13108, spell_level=1)], spell_visualisation=True
        )
        packed = get_obf_game_message_from_msg(Event.DESCRIPTOR.full_name, spells)
        assert packed is not None
        game_message, _ = packed

        get_game_msg(game_message.SerializeToString(), do_dump_values=False, from_server=True)
        runtime_data_store.write_captured_content()

        assert not _reload_capture().content_by_name.root

    def test_capture_rejects_root_payload_without_direction(
        self, runtime_data_store: RuntimeDataStore
    ) -> None:
        with pytest.raises(ValidationError, match="Captured root payloads require from_server"):
            runtime_data_store.add_msg(Empty(), from_server=None, is_game_msg=False)
        runtime_data_store.write_captured_content()
        assert not _reload_capture().content_by_name.root

    def test_loading_capture_rejects_root_payload_without_direction(
        self, runtime_data_store: RuntimeDataStore, tmp_path: Path
    ) -> None:
        _write_runtime_capture(
            tmp_path / "captures" / "seed.json",
            runtime_data_store.schema_fingerprint,
            {"Alpha": [runtime_entry({}) | {"from_server": None}]},
        )
        with pytest.raises(ValidationError, match="Captured root payloads require from_server"):
            _ = runtime_data_store.content_by_name

    def test_start_connection_capture_sequence_resets_runtime_capture_index(
        self,
        runtime_data_store: RuntimeDataStore,
    ) -> None:
        runtime_data_store.start_connection_capture_sequence()
        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.start_connection_capture_sequence()
        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.write_captured_content()

        runtime_root = _reload_capture().content_by_name
        assert [instance.capture_sequence for instance in runtime_root.root["google.protobuf.Empty"]] == [
            0,
            0,
            1,
        ]
        session_ids = [instance.capture_session_id for instance in runtime_root.root["google.protobuf.Empty"]]
        assert session_ids[0] != session_ids[1]
        assert session_ids[1] == session_ids[2]

    def test_add_msg_without_active_capture_sequence_stores_no_order_metadata(
        self,
        runtime_data_store: RuntimeDataStore,
    ) -> None:
        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.write_captured_content()

        runtime_root = _reload_capture().content_by_name
        instance = runtime_root.root["google.protobuf.Empty"][0]
        assert instance.capture_sequence is None
        assert instance.capture_session_id is None

    def test_capture_sequences_are_grouped_by_session_and_ignore_legacy_samples(
        self,
        runtime_data_store: RuntimeDataStore,
        tmp_path: Path,
    ) -> None:
        _write_runtime_capture(
            tmp_path / "captures" / "seed.json",
            runtime_data_store.schema_fingerprint,
            {
                "Alpha": [
                    runtime_entry({"value": 1}, capture_sequence=9),
                    runtime_entry({"value": 2}, capture_sequence=4, capture_session_id="session-a"),
                    runtime_entry({"value": 3}, capture_sequence=2, capture_session_id="session-a"),
                    runtime_entry({"value": 4}, capture_sequence=1, capture_session_id="session-b"),
                ]
            },
        )
        message = root_message("Alpha")

        assert runtime_data_store.get_capture_sequences_by_session_for_obf_message(
            message=message,
            obf_messages_by_cls={"Alpha": message},
        ) == {"session-a": (2, 4), "session-b": (1,)}

    def test_checkpoints_only_save_new_entries(
        self, runtime_data_store: RuntimeDataStore, tmp_path: Path
    ) -> None:
        name = Empty.DESCRIPTOR.full_name
        runtime_data_store.start_connection_capture_sequence()
        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.write_captured_content()
        (first_batch,) = (tmp_path / "captures").glob("*.json")
        original = first_batch.read_bytes()

        runtime_data_store.add_msg(Empty(), from_server=True, is_game_msg=False)
        runtime_data_store.write_captured_content()
        runtime_data_store.write_captured_content()

        assert first_batch.read_bytes() == original
        assert len(list((tmp_path / "captures").glob("*.json"))) == 2
        entries = _reload_capture().content_by_name.root[name]
        assert [entry.capture_sequence for entry in entries] == [0, 1]

    def test_runtime_data_store_ignores_capture_from_another_schema(
        self,
        runtime_data_store: RuntimeDataStore,
        tmp_path: Path,
    ) -> None:
        store_path = tmp_path / "captures" / "seed.json"
        _write_runtime_capture(
            store_path,
            "different-schema-fingerprint",
            {"Alpha": [runtime_entry({"value": 1})]},
        )
        message = root_message("Alpha")

        assert (
            runtime_data_store.get_normalized_content_for_obf_message(
                message=message,
                obf_messages_by_cls={"Alpha": message},
            )
            == ()
        )
        assert store_path.exists()

    def test_runtime_data_store_caps_per_name(
        self,
        runtime_data_store: RuntimeDataStore,
        tmp_path: Path,
    ) -> None:
        cap = 1_500
        oversized = [{"i": index} for index in range(cap + 50)]
        _write_runtime_capture(
            tmp_path / "captures" / "seed.json",
            runtime_data_store.schema_fingerprint,
            {"Big": [runtime_entry(payload) for payload in oversized]},
        )
        message = root_message("Big")

        assert (
            len(
                runtime_data_store.get_normalized_content_for_obf_message(
                    message=message, obf_messages_by_cls={"Big": message}
                )
            )
            == cap + 50
        )

    def test_runtime_data_store_reads_only_filtered_alias_for_nested_obf_message(
        self,
        runtime_data_store: RuntimeDataStore,
        tmp_path: Path,
    ) -> None:
        _write_runtime_capture(
            tmp_path / "captures" / "seed.json",
            runtime_data_store.schema_fingerprint,
            {
                "kmv.kmt": [runtime_entry({"value": 1})],
                "kmv.kmu.kmt": [runtime_entry({"value": 999})],
            },
        )
        obf_root = DumpCSMessage(file_descriptor="GameReflection", name="kmv", namespace="kmv")
        obf_container = DumpCSMessage(
            file_descriptor="GameReflection",
            name="kmu",
            namespace="kmv",
            parent_name="kmv",
        )
        obf_message = DumpCSMessage(
            file_descriptor="GameReflection",
            name="kmt",
            namespace="kmv",
            parent_name="kmv.kmu",
        )
        messages_by_cls = {
            "kmv": obf_root,
            "kmv.kmu": obf_container,
            "kmv.kmu.kmt": obf_message,
        }

        assert runtime_data_store.get_normalized_content_for_obf_message(
            message=obf_message, obf_messages_by_cls=messages_by_cls
        ) == ({"value": 1, "from_server": False, "is_game_msg": False, "is_root_msg": True},)
