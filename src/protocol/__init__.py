import sys
from importlib import import_module
from pathlib import Path
from threading import Lock

lazy from DBDofusUnity.consts import PROTOS_ROOT

_initialization_lock = Lock()
_initialized = False


def _import_proto_modules(folder: Path) -> None:
    sys.path.append(str(folder))
    for path in folder.rglob("*.py"):
        if not path.name.startswith("__") and path.is_file():
            module_name = ".".join(path.relative_to(folder).with_suffix("").parts)
            import_module(module_name)


def initialize_protocol() -> None:
    global _initialized
    if _initialized:
        return
    with _initialization_lock:
        if _initialized:
            return
        for folder in ("obf/game", "non_obf/game", "non_obf/connection"):
            _import_proto_modules(PROTOS_ROOT / folder)
        _initialized = True
