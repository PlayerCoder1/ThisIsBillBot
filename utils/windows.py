import sys


def require_windows() -> None:
    if sys.platform != "win32":
        raise RuntimeError("This program requires Windows.")


def is_league_match_running() -> bool:
    import psutil

    return any(
        (process.info["name"] or "").casefold() == "league of legends.exe"
        for process in psutil.process_iter(["name"])
    )
