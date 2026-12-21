"""Brew confirmation gate — an explicit choice before hot water.

Pressing brew opens this modal. It offers two ways to brew (both stream the live
graph + save to history), plus cancel:

* **Load only** — stage the recipe; the machine arms and you approve *on the
  machine* to start. Safest — you're physically there.
* **Start** — stage *and* start remotely (commit + start); the machine brews
  without you touching it.

Dismisses ``"load"``, ``"start"``, or ``None`` (cancel). Cancel is the default
focus, so a stray Enter never brews.
"""

from __future__ import annotations

from rich.text import Text
from textual.app import ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical
from textual.screen import ModalScreen
from textual.widgets import Button, Static

from ..recipe import Recipe


class ConfirmBrewScreen(ModalScreen[str]):
    """Ask how to brew. Dismisses ``"load"``, ``"start"``, or ``None`` (cancel)."""

    DEFAULT_CSS = """
    ConfirmBrewScreen { align: center middle; }
    ConfirmBrewScreen > #dialog {
        width: 68; height: auto; max-height: 90%; padding: 1 2;
        background: $panel; border: heavy $warning;
    }
    ConfirmBrewScreen #cb-title { text-style: bold; color: $warning; }
    ConfirmBrewScreen #cb-detail { margin: 1 0 0 0; }
    ConfirmBrewScreen #cb-ask { margin: 1 0; }
    ConfirmBrewScreen #cb-buttons { height: auto; align-horizontal: center; }
    ConfirmBrewScreen Button { margin: 0 1; }
    """

    BINDINGS = [
        Binding("left,up", "nav_prev", show=False),
        Binding("right,down", "nav_next", show=False),
        Binding("l,o", "load", "load only", show=True),
        Binding("s,y", "start", "start", show=True),
        Binding("n,escape", "cancel", "cancel", show=True),
        # (enter presses the focused button — Button binds it natively)
    ]

    def __init__(self, recipe: Recipe) -> None:
        super().__init__()
        self._recipe = recipe

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("🔥 Start brew?", id="cb-title")
            yield Static(self._detail(), id="cb-detail")
            yield Static(
                Text.assemble(
                    ("Beans in, cup/dripper in place? ", "bold #ffb300"),
                    ("Load only", "bold white"),
                    (" arms the machine (approve on it); ", "dim"),
                    ("Start", "bold white"),
                    (" brews remotely — both dispense hot water.", "dim"),
                ),
                id="cb-ask",
            )
            with Horizontal(id="cb-buttons"):
                yield Button("Cancel", variant="default", id="cancel")
                yield Button("Load only", variant="primary", id="load")
                yield Button("🔥 Start", variant="warning", id="start")

    def _detail(self) -> Text:
        """The recipe, so you can confirm what you're about to brew before hot water."""
        r = self._recipe
        t = Text()
        t.append(f"{r.name}\n", style="bold #d78700")
        grind = "no-grind" if r.no_grind else str(r.grind)
        water = r.water_ml or r.total_water_ml
        line = f"{r.dose_g} g · 1:{r.effective_ratio:g} · grind {grind} · {water} ml"
        if r.dripper:
            line += f" · {r.dripper}"
        t.append(line + "\n", style="dim")
        t.append(f"stage temps {r.stage_temps[0]:g} / {r.stage_temps[1]:g} °C\n", style="dim")
        t.append("\nPours\n", style="bold")
        for i, p in enumerate(r.pours, 1):
            label = p.label or f"Pour {i}"
            t.append(f" {i} ", style="cyan")
            t.append(f"{label:<8}", style="white")
            t.append(f"{p.ml:>3} ml  {p.temp_c}°  {p.pattern}", style="dim")
            extras = []
            if p.pause_s:
                extras.append(f"{p.pause_s}s")
            sent = p.to_protocol_dict()
            if sent["agitation"]:
                extras.append("agit")
            if extras:
                t.append(f"  {' '.join(extras)}", style="yellow")
            t.append("\n")
        warnings = r.ble_warnings()
        if warnings:
            t.append("\nNot sent over BLE (kept in the recipe/cloud):\n", style="bold yellow")
            for w in warnings:
                t.append(f" ⚠ {w}\n", style="yellow")
        return t

    def on_mount(self) -> None:
        # Default focus on Cancel: a stray Enter cancels, never starts.
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        # Enter/click on a button: cancel → None, load → "load", start → "start".
        self.dismiss(None if event.button.id == "cancel" else event.button.id)

    def action_nav_prev(self) -> None:
        self.focus_previous()

    def action_nav_next(self) -> None:
        self.focus_next()

    def action_load(self) -> None:
        self.dismiss("load")

    def action_start(self) -> None:
        self.dismiss("start")

    def action_cancel(self) -> None:
        self.dismiss(None)


class ConfirmCloudPushScreen(ModalScreen[str]):
    """Gate before writing to the xBloom app account.

    Dismisses ``"push"`` (add or update each recipe as ``AUTO <name>``), ``"mirror"``
    (push, then DELETE every other ``AUTO …`` recipe in the account), ``"own"`` (add or
    update each recipe under its OWN name — like ``xbloom cloud sync-all`` — overwriting a
    same-named recipe in the account), or ``None``. Nothing outside the pushed names is
    changed, and only ``AUTO …`` recipes are ever deleted. Cancel has the default focus, so a
    stray Enter never writes.
    """

    DEFAULT_CSS = """
    ConfirmCloudPushScreen { align: center middle; }
    ConfirmCloudPushScreen > #dialog {
        width: 72; height: auto; max-height: 90%; padding: 1 2;
        background: $panel; border: heavy $warning;
    }
    ConfirmCloudPushScreen #cp-title { text-style: bold; color: $warning; }
    ConfirmCloudPushScreen #cp-detail { margin: 1 0; }
    ConfirmCloudPushScreen #cp-buttons { height: auto; align-horizontal: center; }
    ConfirmCloudPushScreen Button { margin: 0 1; }
    """

    BINDINGS = [
        Binding("left,up", "nav_prev", show=False),
        Binding("right,down", "nav_next", show=False),
        Binding("p,y", "push", "push", show=True),
        Binding("m", "mirror", "push + prune", show=True),
        Binding("o", "own", "own names", show=True),
        Binding("n,escape", "cancel", "cancel", show=True),
    ]

    def __init__(self, names: list[str], prefix: str) -> None:
        super().__init__()
        self._names = names
        self._prefix = prefix

    def compose(self) -> ComposeResult:
        with Vertical(id="dialog"):
            yield Static("☁ Push recipes to your xBloom app account?", id="cp-title")
            yield Static(self._detail(), id="cp-detail")
            with Horizontal(id="cp-buttons"):
                yield Button("Cancel", variant="default", id="cancel")
                yield Button("Push", variant="primary", id="push")
                yield Button("Push + prune", variant="warning", id="mirror")
                yield Button("Own names", variant="warning", id="own")

    def _detail(self) -> Text:
        t = Text()
        t.append(f"{len(self._names)} recipe(s) will be added or updated as ", style="dim")
        t.append(f"'{self._prefix}<name>'", style="bold white")
        t.append(":\n", style="dim")
        shown = self._names[:12]
        for n in shown:
            t.append(f"  {self._prefix}{n}\n", style="cyan")
        if len(self._names) > len(shown):
            t.append(f"  … and {len(self._names) - len(shown)} more\n", style="dim")
        t.append("\nPush + prune", style="bold white")
        t.append(f" also DELETES every other '{self._prefix}…' recipe in the account. ",
                 style="dim")
        t.append("Your own recipes (any other name) are never changed.", style="dim")
        t.append("\nOwn names", style="bold white")
        t.append(" pushes each recipe under its own name instead (no prefix), OVERWRITING a "
                 "recipe of the same name in the account; it deletes nothing.", style="dim")
        t.append("\nUses the unofficial xBloom cloud API.", style="dim italic")
        return t

    def on_mount(self) -> None:
        self.query_one("#cancel", Button).focus()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        self.dismiss(None if event.button.id == "cancel" else event.button.id)

    def action_nav_prev(self) -> None:
        self.focus_previous()

    def action_nav_next(self) -> None:
        self.focus_next()

    def action_push(self) -> None:
        self.dismiss("push")

    def action_mirror(self) -> None:
        self.dismiss("mirror")

    def action_own(self) -> None:
        self.dismiss("own")

    def action_cancel(self) -> None:
        self.dismiss(None)
