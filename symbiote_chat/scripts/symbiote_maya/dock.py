"""The docked Symbiote chat pane and the Symbiote menu.

Maya docks a pane in a workspace control named after the widget, so the pane ``symbioteChat`` lives in
``symbioteChatWorkspaceControl``. The control's ``uiScript`` rebuilds the pane when Maya restarts with the
pane in its layout (measured: it re-runs after a full relaunch). Maya runs it behind the splash screen, before its
main window is on screen, and a web view made in a docked control then crashes Maya in ``QWidget::createWinId``
(measured: Maya 2026, Rocky 9). So ``restore()`` waits for the main window, floating or docked: no floating
crash was seen in five starts, too few to rule one out.

Closing the pane must shut its panel down, as closing Houdini's pane tab does. Maya reaches
``dockCloseEventTriggered`` only for a pane the mixin's ``show()`` built (``mayaMixin.workspaceControlClosed``
dispatches to the controls ``show()`` registered); a pane ``restore()`` rebuilt was never shown, so the control's
``closeCommand`` (``CLOSE_SCRIPT``) closes it. A pane ``show()`` built gets both; ``closed`` makes them one shutdown.
"""

from __future__ import annotations

from typing import Any

import maya.cmds as cmds
from maya.app.general.mayaMixin import MayaQWidgetDockableMixin
from maya.OpenMayaUI import MQtUtil
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QVBoxLayout, QWidget
from symbiote_dcc.panel import SymbioteChatPanel

from symbiote_maya.adapter import MAYA
from symbiote_maya.ui import main_window_visible

OBJECT_NAME = "symbioteChat"
CONTROL = OBJECT_NAME + "WorkspaceControl"
MENU = "symbioteMenu"
MAIN_WINDOW = "MayaWindow"
# A constant, not built from anything: Maya runs it as Python when it restores the layout.
RESTORE_SCRIPT = "import symbiote_maya.dock as d; d.restore()"
# The same kind of constant: Maya runs it when the artist closes the pane.
CLOSE_SCRIPT = "import symbiote_maya.dock as d; d.on_close()"
MAIN_WINDOW_POLL_MS = 250


class ChatDock(MayaQWidgetDockableMixin, QWidget):
    """The pane: the shared chat panel, shut down once when Maya closes the dock."""

    def __init__(self, parent: Any = None) -> None:
        super().__init__(parent=parent)
        self.setObjectName(OBJECT_NAME)
        self.setWindowTitle("Symbiote Chat")
        self.panel = SymbioteChatPanel(MAYA)
        self.closed = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.panel)

    def dockCloseEventTriggered(self) -> None:
        if not self.closed:
            self.closed = True
            self.panel.shutdown()


class _Live:
    """The one pane that is open, if any, and the timer of a restore waiting for Maya's main window."""

    dock: ChatDock | None = None
    waiting: QTimer | None = None


def live_dock() -> ChatDock | None:
    dock = _Live.dock
    return dock if dock is not None and not dock.closed else None


def _stop_waiting() -> None:
    if _Live.waiting is not None:
        _Live.waiting.stop()
        _Live.waiting = None


def open_chat(*_unused: Any) -> None:
    """Show the pane: restore the docked control when its pane is live, else dock a new pane.

    A control can outlive its pane (whether Maya deletes it on close isn't measured, and a layout-restored pane's
    retain flag comes from the saved workspace), so a control around a pane that was shut down is replaced.
    """
    _stop_waiting()
    if cmds.workspaceControl(CONTROL, exists=True):
        if live_dock() is not None:
            cmds.workspaceControl(CONTROL, e=True, restore=True)
            return
        cmds.deleteUI(CONTROL)
    dock = ChatDock()
    _Live.dock = dock
    dock.show(dockable=False, retain=False, uiScript=RESTORE_SCRIPT, closeCallback=CLOSE_SCRIPT)


def _control_pointer(name: str) -> int:
    """Qt's pointer to the control ``name``; findControl answers None for a control Maya doesn't have."""
    pointer = MQtUtil.findControl(name)
    if pointer is None:
        raise RuntimeError(f"Maya has no control named {name!r} to put the Symbiote pane into.")
    return int(pointer)


def restore() -> None:
    """Maya's layout restore (``RESTORE_SCRIPT``): put a pane into the control Maya made, unless one is open.

    While Maya's main window is hidden (it can stay on its Home screen for hours) the control is left empty.
    """
    if live_dock() is not None or _Live.waiting is not None:
        return
    if main_window_visible():
        _fill_control()
        return
    if cmds.workspaceControl(CONTROL, exists=True):
        # Closing the empty control must end the wait, and a retained control outlives its close.
        cmds.workspaceControl(CONTROL, e=True, closeCommand=CLOSE_SCRIPT)
    timer = QTimer()
    timer.timeout.connect(_restore_when_shown)
    _Live.waiting = timer
    timer.start(MAIN_WINDOW_POLL_MS)


def _restore_when_shown() -> None:
    try:
        gone = not cmds.workspaceControl(CONTROL, exists=True)
        shown = not gone and main_window_visible()
    except Exception:
        _stop_waiting()  # once, not four times a second
        raise
    if gone:
        _stop_waiting()
    elif shown:
        _stop_waiting()
        _fill_control()


def _fill_control() -> None:
    dock = ChatDock()
    _Live.dock = dock
    MQtUtil.addWidgetToMayaLayout(_control_pointer(dock.objectName()), _control_pointer(CONTROL))
    # Set here, not trusted to the saved layout: the mixin never registered this pane, so this is its only close.
    cmds.workspaceControl(CONTROL, e=True, closeCommand=CLOSE_SCRIPT)


def on_close() -> None:
    """Maya's close of the pane (``CLOSE_SCRIPT``): shut the open pane's panel down, once."""
    _stop_waiting()
    dock = live_dock()
    if dock is not None:
        dock.dockCloseEventTriggered()


def forget_layout(*_unused: Any) -> None:
    """Close the pane and drop it from the layout, so Maya doesn't try to rebuild it once the plugin is gone.

    Maya has a saved state only for a control that isn't open, and saves an open control again when it quits.
    """
    on_close()
    if cmds.workspaceControl(CONTROL, exists=True):
        cmds.deleteUI(CONTROL)
    if cmds.workspaceControlState(CONTROL, exists=True):
        cmds.workspaceControlState(CONTROL, remove=True)


def install_menu() -> None:
    """Add the top-level Symbiote menu, replacing an earlier one. A batch or farm Maya has no menus."""
    if cmds.about(batch=True):
        return
    if cmds.menu(MENU, exists=True):
        cmds.deleteUI(MENU, menu=True)
    cmds.menu(MENU, label="Symbiote", parent=MAIN_WINDOW, tearOff=False)
    cmds.menuItem(label="Symbiote Chat", command=open_chat, parent=MENU)
    cmds.menuItem(divider=True, parent=MENU)
    cmds.menuItem(label="Remove Symbiote Chat from the layout", command=forget_layout, parent=MENU)
