from typing import Any

import numpy as np
from tests.fixtures.proto_mapper.matching_builders import simple_signature, simple_workspace
from tests.fixtures.proto_mapper.signatures import builder_function_access_signature

from DBDofusUnity.proto_mapper_assembly.interfaces.assembly_access import AccessTraceDocument
from DBDofusUnity.proto_mapper_assembly.affinities.callee_affinity import build_callee_affinity
from DBDofusUnity.proto_mapper_assembly.interfaces.affinity import AffinityResult, AffinitySignalInputs
from DBDofusUnity.proto_mapper_assembly.interfaces.matching import MatchingWorkspace
from DBDofusUnity.proto_mapper_assembly.matching.workspace import build_matching_workspace

_OBF_CLASSES = ("obf_achievement", "obf_chat", "obf_silent")
_NON_OBF_CLASSES = ("AchievementEvent", "ChatEvent", "SilentEvent")

_COMMON = "mscorlib.dll/System/String::IsNullOrEmpty/1"
_ACHIEVEMENT = "Ankama.Dofus.Core.DataCenter.dll/Core/DataCenter/DataCenterModule::get_achievements/0"
_CHAT = "Core.Localization.dll/Core/Localization/LocalizedStringUtilities::GetLocalized/2"


def _access_trace(callees_by_function: dict[str, tuple[list[str], list[str]]]) -> AccessTraceDocument:
    functions_by_address: dict[str, Any] = {}
    for function_address, (touched_classes, stable_callees) in callees_by_function.items():
        functions_by_address[function_address] = {
            "start_address": int(function_address, 16),
            "end_address": int(function_address, 16) + 1,
            "size": 1,
            "access_infos": [
                {
                    "type": "typeinfo",
                    "access_kind": "load",
                    "cls": touched_class,
                    "index_in_function": index,
                    "instruction_address": int(function_address, 16) + index,
                    "target_address": index,
                }
                for index, touched_class in enumerate(touched_classes)
            ],
            "opcode_histogram": {},
            "aliases": [],
            "stable_callees": stable_callees,
            "cfg_stats": {
                "basic_block_count": 1,
                "edge_count": 0,
                "back_edge_count": 0,
                "max_block_depth": 1,
            },
        }
    return AccessTraceDocument.model_validate(
        {"functions_by_address": functions_by_address, "operand_observations_by_message": {}}
    )


def _callee_affinity(
    *,
    workspace: MatchingWorkspace,
    obf_access_trace: AccessTraceDocument,
    non_obf_access_trace: AccessTraceDocument,
    overridden_non_obf_classes: frozenset[str] = frozenset(),
) -> AffinityResult:
    return build_callee_affinity(
        AffinitySignalInputs(
            workspace=workspace,
            base_scores_matrix=np.zeros((len(workspace.non_obf_signatures), len(workspace.obf_signatures))),
            obf_access_trace=obf_access_trace,
            non_obf_access_trace=non_obf_access_trace,
            overridden_non_obf_classes=overridden_non_obf_classes,
        )
    )


class TestBuildCalleeAffinity:
    def test_overridden_messages_use_exported_callees(self) -> None:
        achievement = simple_signature("AchievementEvent")
        achievement.function_signatures.append(
            builder_function_access_signature(stable_callees=[_ACHIEVEMENT, _COMMON])
        )
        workspace = build_matching_workspace(
            obf_signatures=[simple_signature(name) for name in _OBF_CLASSES],
            non_obf_signatures=[achievement, simple_signature("ChatEvent"), simple_signature("SilentEvent")],
            obf_messages_by_cls={},
            non_obf_messages_by_cls={},
        )

        affinity, mask = _callee_affinity(
            workspace=workspace,
            obf_access_trace=_access_trace(
                {"0x1": (["obf_achievement"], [_ACHIEVEMENT, _COMMON]), "0x2": (["obf_chat"], [_CHAT, _COMMON])}
            ),
            non_obf_access_trace=_access_trace(
                {"0x11": (list(_NON_OBF_CLASSES), [_CHAT, _COMMON])}
            ),
            overridden_non_obf_classes=frozenset({"AchievementEvent", "SilentEvent"}),
        )

        assert affinity[0, 0] > affinity[0, 1]
        assert affinity[1, 1] > affinity[1, 0]
        assert not mask[2].any()

    def test_rare_shared_callee_separates_otherwise_identical_messages(self) -> None:
        workspace = simple_workspace(obf_classes=_OBF_CLASSES, non_obf_classes=_NON_OBF_CLASSES)
        obf_trace = _access_trace(
            {
                "0x1": (["obf_achievement"], [_ACHIEVEMENT, _COMMON]),
                "0x2": (["obf_chat"], [_CHAT, _COMMON]),
            }
        )
        non_obf_trace = _access_trace(
            {
                "0x11": (["AchievementEvent"], [_ACHIEVEMENT, _COMMON]),
                "0x12": (["ChatEvent"], [_CHAT, _COMMON]),
            }
        )

        affinity, mask = _callee_affinity(
            workspace=workspace,
            obf_access_trace=obf_trace,
            non_obf_access_trace=non_obf_trace,
        )

        achievement_row = _NON_OBF_CLASSES.index("AchievementEvent")
        assert mask[achievement_row, _OBF_CLASSES.index("obf_achievement")]
        assert (
            affinity[achievement_row, _OBF_CLASSES.index("obf_achievement")]
            > affinity[achievement_row, _OBF_CLASSES.index("obf_chat")]
        )

    def test_ubiquitous_callee_alone_does_not_separate(self) -> None:
        workspace = simple_workspace(obf_classes=_OBF_CLASSES, non_obf_classes=_NON_OBF_CLASSES)
        everywhere = {
            "0x1": (["obf_achievement"], [_COMMON]),
            "0x2": (["obf_chat"], [_COMMON]),
            "0x3": (["obf_silent"], [_COMMON]),
        }
        mirrored = {
            "0x11": (["AchievementEvent"], [_COMMON]),
            "0x12": (["ChatEvent"], [_COMMON]),
            "0x13": (["SilentEvent"], [_COMMON]),
        }

        affinity, _mask = _callee_affinity(
            workspace=workspace,
            obf_access_trace=_access_trace(everywhere),
            non_obf_access_trace=_access_trace(mirrored),
        )

        achievement_row = _NON_OBF_CLASSES.index("AchievementEvent")
        assert np.allclose(affinity[achievement_row], affinity[achievement_row][0])
