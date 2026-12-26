"""Fetch pinned public data for the manual Windows packaging check only."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import shutil
import subprocess
import sys
from urllib.request import urlopen

from chatcopilot.core.install_artifacts import download
from chatcopilot.core.langdetect_wheel import ORIGINAL_FILENAME, SOURCE_FILENAME
from chatcopilot.deployment import windows_mcp_inputs as mcp
from chatcopilot.deployment import windows_plugin_inputs as plugin
from chatcopilot.deployment import windows_python_inputs as python
from chatcopilot.deployment import windows_wheels as host


def _wheels(rows, directory, cache):
    def fetch(row):
        source = download(row["url"], row["sha256"], cache)
        shutil.copyfile(source, directory / row["filename"])

    directory.mkdir(exist_ok=True)
    with ThreadPoolExecutor(max_workers=6) as pool:
        list(pool.map(fetch, rows))
    return directory


def _plugin_archives(build, cache, output, package):
    source = output / "source"
    policy = json.loads((source / plugin.LOCK).read_bytes())
    inputs = json.loads(plugin.build_plugin_inputs(output, package["source_manifest"], package["bot_relative"]))
    dependencies = inputs["dependencies"]
    wheels, projects, sources = (build / name for name in ("plugin-wheels", "plugin-projects", "plugin-sources"))
    for directory in (wheels, projects, sources):
        directory.mkdir(exist_ok=True)

    # langdetect's original Python 2 wheel and sdist must be audited as a pair, never built by pip.
    pair = dependencies["source_builds"]["langdetect"]
    with urlopen(f"https://pypi.org/pypi/langdetect/{pair['version']}/json", timeout=30) as response:
        urls = {entry["digests"]["sha256"]: entry["url"] for entry in json.load(response)["urls"]}
    for pin, path in ((pair["source_sha256"], sources / SOURCE_FILENAME),
                      (pair["original_wheel_sha256"], wheels / ORIGINAL_FILENAME)):
        shutil.copyfile(download(urls[pin], pin, cache), path)

    requirements = build / "plugin-wheels.txt"
    requirements.write_text("".join(
        row["original"] + "".join(" --hash=sha256:" + pin for pin in row["hashes"]) + "\n"
        for row in dependencies["locked"] if row["name"] != "langdetect"
    ), encoding="ascii")
    subprocess.run([
        sys.executable, "-m", "pip", "--isolated", "--disable-pip-version-check", "download",
        "--index-url", "https://pypi.org/simple", "--require-hashes", "--only-binary=:all:", "--no-deps",
        "--platform", "win_amd64", "--implementation", "cp", "--python-version", dependencies["python_version"],
        "--dest", str(wheels), "-r", str(requirements),
    ], check=True)
    artifacts = json.loads((source / policy["artifacts"]).read_bytes())
    for name in ("backend", "frontend"):
        row = artifacts[name]
        shutil.copyfile(download(row["url"], row["sha256"], cache), projects / (name + ".tar.gz"))
    return plugin.prepare_native_plugin_inputs(
        output, package["source_manifest"], package["bot_relative"],
        wheel_cache=wheels, source_cache=sources, project_cache=projects,
    )


def prepare_ci_inputs(build: Path, output: Path, package: dict) -> dict[str, str]:
    """Stage data on a fresh runner. The production validators still consume every original byte."""
    source, cache = output / "source", build / "downloads"
    manifest = package["source_manifest"]
    table = json.loads((source / python.LOCK).read_bytes())["source"]
    files = python.prepare_native_python_inputs(
        output, manifest, metadata=download(table["url"], table["sha256"], cache),
    )
    pin = json.loads((output / python.MEMBER).read_bytes())["archives"]["windows_mcp_python"]
    policy = json.loads((source / mcp.LOCK).read_bytes())
    archive = download(policy["archive_url"], policy["archive_sha256"], cache)
    interpreter = download(pin["url"], pin["sha256"], cache)
    plan = json.loads(mcp.build_mcp_inputs(output, manifest, archive.read_bytes(), interpreter.read_bytes()))
    files.update(mcp.prepare_native_mcp_inputs(
        output, manifest, package["bot_relative"], source_archive=archive, python_archive=interpreter,
        wheel_cache=_wheels(plan["dependency_inputs"]["selected"], build / "mcp-wheels", cache),
    ))
    wheels = host.host_wheel_inputs(source, manifest)["wheels"]
    files.update(host.prepare_host_wheels(output, manifest, cache=_wheels(wheels, build / "host-wheels", cache)))
    files.update(_plugin_archives(build, cache, output, package))
    report = json.loads((output / plugin.MEMBER).read_bytes())
    if not report["wheel_closure_verified"] or not report.get("project_sources_verified"):
        raise ValueError("Plugin original wheels and patched project sources are incomplete")
    if not {mcp.LAYOUT, host.VERIFIED, host.LAYOUT}.issubset(files):
        raise ValueError("Native package requires verified MCP and host wheel layouts")
    return files
