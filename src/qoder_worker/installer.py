"""Install, uninstall, and diagnose qoder-worker for Antigravity and Codex."""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import tomlkit

from .cli_backend import get_cli_status

PLUGIN_NAME = "qoder-worker"
CODEX_SERVER_KEY = "qoder_worker"
ANTIGRAVITY_SERVER_KEY = "qoder-worker"


def repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def default_python_exe(root: Path) -> Path:
    win_py = root / ".venv" / "Scripts" / "python.exe"
    if win_py.is_file():
        return win_py.resolve()
    posix_py = root / ".venv" / "bin" / "python"
    if posix_py.is_file():
        return posix_py.resolve()
    return Path(sys.executable).resolve()


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        os.replace(tmp_path, path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _toml_path_string(value: str) -> Any:
    if "'" not in value and "\n" not in value:
        return tomlkit.string(value, literal=True)
    return tomlkit.string(value)


def install_antigravity(
    *,
    root: Path,
    python_exe: Path,
    plugin_dir: Path,
    default_model: str | None = None,
    cli_bin: str | None = None,
) -> dict[str, Any]:
    src_ag = root / "integrations" / "antigravity"
    src_skill = root / "integrations" / "skill" / "SKILL.md"
    if not (src_ag / "plugin.json").is_file() or not src_skill.is_file():
        raise FileNotFoundError(f"Missing integration source files under {root / 'integrations'}")

    config_path = plugin_dir / "mcp_config.json"
    mcp_config = json.loads(config_path.read_text("utf-8")) if config_path.is_file() else {}
    server_entry = mcp_config.setdefault("mcpServers", {}).setdefault(ANTIGRAVITY_SERVER_KEY, {})
    plugin_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_ag / "plugin.json", plugin_dir / "plugin.json")

    assets_src = src_ag / "assets"
    if assets_src.is_dir():
        assets_dst = plugin_dir / "assets"
        assets_dst.mkdir(parents=True, exist_ok=True)
        for item in assets_src.iterdir():
            if item.is_file():
                shutil.copy2(item, assets_dst / item.name)

    skill_dst = plugin_dir / "skills" / PLUGIN_NAME / "SKILL.md"
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_skill, skill_dst)

    server_entry.update(
        {
            "command": str(python_exe),
            "args": ["-m", "qoder_worker.server"],
        }
    )
    env: dict[str, str] = {}
    if default_model:
        env["QODER_WORKER_MODEL"] = default_model
    if cli_bin:
        env["QODER_CLI_BIN"] = cli_bin
    if env:
        server_entry.setdefault("env", {}).update(env)

    _atomic_write_text(plugin_dir / "mcp_config.json", json.dumps(mcp_config, indent=2) + "\n")

    return {
        "plugin_dir": str(plugin_dir),
        "mcp_config": str(plugin_dir / "mcp_config.json"),
        "skill": str(skill_dst),
    }


def install_codex(
    *,
    root: Path,
    python_exe: Path,
    codex_dir: Path,
    default_model: str | None = None,
    cli_bin: str | None = None,
    tool_timeout_sec: int | None = None,
) -> dict[str, Any]:
    src_skill = root / "integrations" / "skill" / "SKILL.md"
    if not src_skill.is_file():
        raise FileNotFoundError(f"Missing skill file: {src_skill}")

    codex_dir.mkdir(parents=True, exist_ok=True)
    config_path = codex_dir / "config.toml"
    backup_path = codex_dir / "config.toml.qoder-worker.bak"

    if config_path.is_file():
        raw = config_path.read_text(encoding="utf-8")
        if not backup_path.exists():
            shutil.copy2(config_path, backup_path)
        doc = tomlkit.parse(raw)
    else:
        doc = tomlkit.document()

    if "mcp_servers" not in doc:
        doc["mcp_servers"] = tomlkit.table(is_super_table=True)

    servers = doc["mcp_servers"]
    if CODEX_SERVER_KEY not in servers:
        servers[CODEX_SERVER_KEY] = tomlkit.table()
    entry = servers[CODEX_SERVER_KEY]
    entry["command"] = _toml_path_string(str(python_exe))
    args_arr = tomlkit.array()
    args_arr.extend(["-m", "qoder_worker.server"])
    entry["args"] = args_arr
    entry.setdefault("startup_timeout_sec", 30)
    if tool_timeout_sec is not None or "tool_timeout_sec" not in entry:
        entry["tool_timeout_sec"] = int(tool_timeout_sec or 1800)

    env: dict[str, str] = {}
    if default_model:
        env["QODER_WORKER_MODEL"] = default_model
    if cli_bin:
        env["QODER_CLI_BIN"] = cli_bin
    if env:
        if "env" not in entry:
            entry["env"] = tomlkit.table()
        for k, v in env.items():
            entry["env"][k] = v

    _atomic_write_text(config_path, tomlkit.dumps(doc))

    skill_dst = codex_dir / "skills" / PLUGIN_NAME / "SKILL.md"
    skill_dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_skill, skill_dst)

    return {
        "config_toml": str(config_path),
        "backup": str(backup_path) if backup_path.exists() else None,
        "server_key": CODEX_SERVER_KEY,
        "skill": str(skill_dst),
    }


def uninstall_antigravity(plugin_dir: Path) -> bool:
    if plugin_dir.exists() and plugin_dir.name == PLUGIN_NAME:
        shutil.rmtree(plugin_dir)
        return True
    return False


def uninstall_codex(codex_dir: Path) -> dict[str, bool]:
    removed_mcp = False
    removed_skill = False
    config_path = codex_dir / "config.toml"
    if config_path.is_file():
        doc = tomlkit.parse(config_path.read_text(encoding="utf-8"))
        servers = doc.get("mcp_servers")
        if isinstance(servers, dict) and CODEX_SERVER_KEY in servers:
            del servers[CODEX_SERVER_KEY]
            _atomic_write_text(config_path, tomlkit.dumps(doc))
            removed_mcp = True

    skill_dir = codex_dir / "skills" / PLUGIN_NAME
    if skill_dir.exists():
        shutil.rmtree(skill_dir)
        removed_skill = True

    return {"removed_mcp": removed_mcp, "removed_skill": removed_skill}


async def _probe_server(py):
    from mcp.client.session import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    from . import __version__

    params = StdioServerParameters(command=str(py), args=["-m", "qoder_worker.server"], cwd=str(Path.home()))
    async with asyncio.timeout(30):
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            init = await session.initialize()
            names = sorted(t.name for t in (await session.list_tools()).tools)
            expected = {
                "qoder_ask",
                "qoder_run",
                "qoder_start",
                "qoder_compare",
                "qoder_job_cancel",
                "qoder_job_extend",
                "qoder_job_finish",
                "qoder_job_wait",
                "qoder_status",
                "qoder_stats",
            }
            version = init.server_info.version
            return {
                "ok": set(names) == expected and version == __version__,
                "tools": names,
                "version": version,
            }


def doctor(
    *,
    root: Path,
    plugin_dir: Path,
    codex_dir: Path,
) -> dict[str, Any]:
    py = default_python_exe(root)
    report: dict[str, Any] = {
        "repo_root": str(root),
        "python_exe": str(py),
        "python_exists": py.is_file(),
        "mcp_importable": bool(importlib.util.find_spec("mcp")),
        "tomlkit_importable": bool(importlib.util.find_spec("tomlkit")),
        "qoder_cli": get_cli_status(),
    }

    try:
        report["mcp_handshake"] = asyncio.run(_probe_server(py))
    except Exception as exc:  # noqa: BLE001 - diagnostics must continue for both hosts
        report["mcp_handshake"] = {"ok": False, "error": str(exc)}
    expected_skill = (root / "integrations" / "skill" / "SKILL.md").read_bytes()

    def matches(entry, skill):
        return (
            entry.get("command") == str(py)
            and entry.get("args") == ["-m", "qoder_worker.server"]
            and skill.is_file()
            and skill.read_bytes() == expected_skill
        )

    ag_manifest = plugin_dir / "plugin.json"
    ag_mcp = plugin_dir / "mcp_config.json"
    ag_skill = plugin_dir / "skills" / PLUGIN_NAME / "SKILL.md"
    ag_info: dict[str, Any] = {
        "plugin_dir": str(plugin_dir),
        "installed": ag_manifest.is_file() and ag_mcp.is_file() and ag_skill.is_file(),
        "manifest_valid": False,
        "mcp_config_valid": False,
        "skill_exists": ag_skill.is_file(),
    }
    if ag_manifest.is_file():
        try:
            json.loads(ag_manifest.read_text(encoding="utf-8"))
            ag_info["manifest_valid"] = True
        except (ValueError, OSError, AttributeError, TypeError, tomlkit.exceptions.TOMLKitError) as exc:
            ag_info["manifest_error"] = str(exc)
    if ag_mcp.is_file():
        try:
            parsed = json.loads(ag_mcp.read_text(encoding="utf-8"))
            srv = parsed.get("mcpServers", {}).get(ANTIGRAVITY_SERVER_KEY, {})
            ag_info["mcp_config_valid"] = isinstance(srv.get("command"), str)
            ag_info["command"] = srv.get("command")
            ag_info["matches_source"] = matches(srv, ag_skill)
        except (ValueError, OSError, AttributeError, TypeError, tomlkit.exceptions.TOMLKitError) as exc:
            ag_info["mcp_config_error"] = str(exc)
    report["antigravity"] = ag_info

    codex_cfg = codex_dir / "config.toml"
    codex_skill = codex_dir / "skills" / PLUGIN_NAME / "SKILL.md"
    cx_info: dict[str, Any] = {
        "config_toml": str(codex_cfg),
        "mcp_registered": False,
        "skill_exists": codex_skill.is_file(),
    }
    if codex_cfg.is_file():
        try:
            doc = tomlkit.parse(codex_cfg.read_text(encoding="utf-8"))
            srv = doc.get("mcp_servers", {}).get(CODEX_SERVER_KEY)
            if srv:
                cx_info["mcp_registered"] = True
                cx_info["matches_source"] = matches(srv, codex_skill)
                cx_info["enabled"] = srv.get("enabled", True)
                cx_info["command"] = str(srv.get("command", ""))
                cx_info["tool_timeout_sec"] = int(srv.get("tool_timeout_sec", 0))
        except (ValueError, OSError, AttributeError, TypeError, tomlkit.exceptions.TOMLKitError) as exc:
            cx_info["config_error"] = str(exc)
    report["codex"] = cx_info
    return report


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description="Manage qoder-worker installation for Antigravity and Codex."
    )
    sub = parser.add_subparsers(dest="command", required=True)

    default_ag = Path.home() / ".gemini" / "config" / "plugins" / PLUGIN_NAME
    default_cx = Path.home() / ".codex"

    p_inst = sub.add_parser("install", help="Install plugin/MCP/skill into Antigravity and Codex.")
    p_inst.add_argument("--antigravity-dir", type=Path, default=default_ag)
    p_inst.add_argument("--codex-dir", type=Path, default=default_cx)
    p_inst.add_argument("--skip-antigravity", action="store_true")
    p_inst.add_argument("--skip-codex", action="store_true")
    p_inst.add_argument("--default-model", type=str, default=None)
    p_inst.add_argument("--cli-bin", type=str, default=None)
    p_inst.add_argument("--tool-timeout-sec", type=int)

    p_un = sub.add_parser("uninstall", help="Remove qoder-worker from Antigravity and Codex.")
    p_un.add_argument("--antigravity-dir", type=Path, default=default_ag)
    p_un.add_argument("--codex-dir", type=Path, default=default_cx)
    p_un.add_argument("--skip-antigravity", action="store_true")
    p_un.add_argument("--skip-codex", action="store_true")

    p_doc = sub.add_parser("doctor", help="Verify installation and Qoder CLI status.")
    p_doc.add_argument("--antigravity-dir", type=Path, default=default_ag)
    p_doc.add_argument("--codex-dir", type=Path, default=default_cx)

    args = parser.parse_args(argv)
    root = repo_root()

    if args.command == "install":
        py = default_python_exe(root)
        result: dict[str, Any] = {"ok": True, "python_exe": str(py)}
        if not args.skip_antigravity:
            result["antigravity"] = install_antigravity(
                root=root,
                python_exe=py,
                plugin_dir=args.antigravity_dir,
                default_model=args.default_model,
                cli_bin=args.cli_bin,
            )
        if not args.skip_codex:
            result["codex"] = install_codex(
                root=root,
                python_exe=py,
                codex_dir=args.codex_dir,
                default_model=args.default_model,
                cli_bin=args.cli_bin,
                tool_timeout_sec=args.tool_timeout_sec,
            )
        result["qoder_cli"] = get_cli_status(binary=args.cli_bin)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "uninstall":
        result = {"ok": True}
        if not args.skip_antigravity:
            result["antigravity_removed"] = uninstall_antigravity(args.antigravity_dir)
        if not args.skip_codex:
            result["codex"] = uninstall_codex(args.codex_dir)
        print(json.dumps(result, ensure_ascii=False, indent=2))
    elif args.command == "doctor":
        print(
            json.dumps(
                doctor(root=root, plugin_dir=args.antigravity_dir, codex_dir=args.codex_dir),
                ensure_ascii=False,
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
