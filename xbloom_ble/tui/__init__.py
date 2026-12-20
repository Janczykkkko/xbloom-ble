"""Interactive terminal UI for xbloom-ble (optional extra: ``pip install xbloom-ble[tui]``).

``xbloom`` with no subcommand — or ``xbloom tui`` — launches it.
"""

from __future__ import annotations

import os
import sys


def _interactive() -> bool:
    """True only on a real terminal (both ends) outside CI — never prompt otherwise."""
    return sys.stdin.isatty() and sys.stdout.isatty() and not os.environ.get("CI")


def offer_init(address: str | None = None) -> bool:
    """On the first launch (no config file yet), offer to run ``xbloom init``.

    Asked once: answering *no* saves the defaults, so later launches don't ask again
    (``xbloom init`` stays available any time). Without a TTY it does nothing at all.
    Returns True if the setup wizard ran.
    """
    from .. import config as cfgmod
    from .. import paths

    if cfgmod.exists() or not _interactive():
        return False
    ans = input("No xbloom config yet. Run first-time setup (`xbloom init`) now? [Y/n]: ")
    if ans.strip().lower() in ("n", "no"):
        cfgmod.save(cfgmod.Config())
        print(f"Skipped — defaults saved to {paths.config_file()}. Run `xbloom init` any time.")
        return False
    import argparse

    from ..cli import _cmd_init
    _cmd_init(argparse.Namespace(address=address, email=None, no_scan=False, no_cloud=False))
    return True


def run_tui(
    *,
    recipes_dir: str | None = None,
    address: str | None = None,
    demo: bool = False,
    auto_brew: bool = False,
    debug: bool = False,
    auto_connect: bool | None = None,
) -> int:
    """Build the store + controller and run the app. Returns a process exit code.

    Persistence resolution:

    * **``--recipes DIR`` given** → recipes live there, and the dial-preset + history files stay
      *adjacent* (``DIR/../xbloom-{slots,history}.json``) — the long-standing layout, kept so
      external drivers that point at their own generated recipe dir don't break.
    * **not given** → recipes come from the config (or the per-user data dir), and slots/history/
      token go to the per-user **state** dir. The saved machine address (config) is used when none
      is passed, so later launches skip the scan.
    """
    try:
        from .app import XBloomApp
    except ModuleNotFoundError as exc:  # textual not installed
        print(
            "The TUI needs extra packages. Install them with:\n"
            "  pip install 'xbloom-ble[tui]'\n"
            f"(missing: {exc.name})"
        )
        return 1

    from .. import config as cfgmod
    from .. import paths
    from .controller import FakeController, RealController
    from .history import HistoryStore
    from .slots import SlotStore
    from .store import RecipeStore

    if not demo:          # the simulator needs no setup
        offer_init(address)
    cfg = cfgmod.load()
    if recipes_dir:
        store = RecipeStore(recipes_dir)
        slots = SlotStore(store.dir.parent / "xbloom-slots.json")
        history = HistoryStore(store.dir.parent / "xbloom-history.json")
    else:
        store = RecipeStore(cfg.resolved_recipes_dir)
        slots = SlotStore(paths.slots_file())
        history = HistoryStore(paths.history_file())
        address = address or cfg.address or None
    store.ensure()

    # auto_connect: explicit arg (e.g. --no-auto-connect) wins, else the saved config default.
    ac = cfg.auto_connect if auto_connect is None else auto_connect
    controller = FakeController(speed=0.2, auto_start=1.5) if demo else RealController(address)
    XBloomApp(store, controller, auto_brew=auto_brew, debug=debug,
              history=history, slots=slots, auto_connect=ac).run()
    return 0
