"""Runs in native Windows Python; extends the pinned MCP with primary-screen observation."""
from __future__ import annotations

import importlib.metadata
import json
import os
import subprocess
import sys

TOOLS = ("ObservePrimary", "ObserveDisplay", "Snapshot", "Screenshot", "DisplayInventory", "App", "Click", "Type",
         "Scroll", "Move", "Shortcut", "WaitFor", "ControlStatus")
UPSTREAM_VERSION = "0.8.8"


def _external_app_lifetime():
    """Keep user target applications outside the pet's owned backend job.

    Windows-MCP 0.8.8's strict executable launch keeps all its own resolution and
    argument validation. Only the process lifetime differs in our native host.
    Start-menu launches are delegated to the desktop shell by upstream already.
    """
    from windows_mcp.tools import app

    def launch(executable, args, cwd):
        resolved = app._resolve_executable(executable)
        directory = app._resolve_cwd(cwd)
        arguments = app._as_args(args)
        process = subprocess.Popen([str(resolved), *arguments],
            cwd=str(directory) if directory is not None else None, shell=False,
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            close_fds=True, creationflags=subprocess.CREATE_BREAKAWAY_FROM_JOB)
        return json.dumps({"pid": process.pid, "executable": str(resolved), "args": arguments,
                           "cwd": str(directory) if directory is not None else None}, indent=2)

    app._launch_executable = launch


def main():
    if sys.platform != "win32" or sys.version_info[:2] != (3, 14):
        raise RuntimeError("Desktop MCP requires its native Windows Python 3.14 environment")
    if importlib.metadata.version("windows-mcp") != UPSTREAM_VERSION:
        raise RuntimeError("Windows-MCP does not match the application's pinned version")
    _external_app_lifetime()
    os.environ["ANONYMIZED_TELEMETRY"] = "false"
    # Screens are sampled only by explicit tools or the user's perception toggle.
    os.environ["WINDOWS_MCP_WATCHDOG"] = "false"
    from windows_mcp import __main__ as upstream
    from windows_mcp.tools import control_policy
    from windows_mcp.tools._snapshot_helpers import capture_desktop_state
    from fastmcp.utilities.types import Image
    from mcp.types import ToolAnnotations

    observers = {"ObservePrimary", "ObserveDisplay"}
    control_policy.OTHER = control_policy.OTHER | observers
    control_policy.CLASSIFIED_TOOLS = control_policy.CLASSIFIED_TOOLS | observers
    server = upstream._build_mcp()

    def capture_display(desktop, display, tool_name):
        rect = display.rect
        region = [rect.left, rect.top, rect.right, rect.bottom]
        capture = capture_desktop_state(desktop, use_vision=True, use_dom=False, use_annotation=False,
            use_ui_tree=False, width_reference_line=None, height_reference_line=None,
            display=[display.index], region=region, tool_name=tool_name)
        pixels = capture["screenshot_bytes"]
        if not pixels:
            raise RuntimeError("Display capture returned no image")
        image = Image(data=pixels, format="png").to_image_content()
        image = image.model_copy(update={"meta": {"agentstrata/desktop-region": region}})
        return [json.dumps({"display": display.index, "primary": display.primary, "region": region,
                            "coordinate_space": "physical virtual-desktop pixels"}),
                image]

    read_only = ToolAnnotations(readOnlyHint=True, destructiveHint=False, openWorldHint=False)

    @server.tool(name="ObservePrimary", description="Observe only the primary display and its physical bounds.", annotations=read_only)
    def observe_primary():
        desktop = upstream._get_desktop()
        primary = next(display for display in desktop.get_displays() if display.primary)
        return capture_display(desktop, primary, "ObservePrimary")

    @server.tool(name="ObserveDisplay", description="Observe one display by DisplayInventory index, with its physical bounds.",
                 annotations=read_only)
    def observe_display(index: int):
        desktop = upstream._get_desktop()
        display = next((item for item in desktop.get_displays() if item.index == index), None)
        if display is None:
            raise ValueError("Display index is not in the current inventory")
        return capture_display(desktop, display, "ObserveDisplay")

    upstream.main(args=["serve", "--transport", "stdio", "--tools", ",".join(TOOLS),
                        "--control-policy", "relaxed"], prog_name="agentstrata-desktop-mcp")


if __name__ == "__main__":
    main()
