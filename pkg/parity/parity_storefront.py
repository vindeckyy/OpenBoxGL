"""Storefront catalog browse and uninstalled import."""

from __future__ import annotations

import json
import re
import shutil
from pathlib import Path

from importers import heroic_bases, import_heroic, import_lutris, import_steam, steam_roots
from pkg.platform_compat import flatpak_app_installed, join_command, url_opener_command

LUTRIS_FLATPAK_APP_ID = "net.lutris.Lutris"


def storefront_opener():
    """Return the platform URL opener, or raise when the host has none."""
    opener = url_opener_command()
    if not opener:
        raise FileNotFoundError("A browser or URL handler is required to browse storefront entries.")
    return opener


def steam_owned_app_ids(home=None):
    home = home or Path.home()
    app_ids = set()
    for root in steam_roots(home):
        userdata = root / "userdata"
        if not userdata.is_dir():
            continue
        try:
            accounts = list(userdata.iterdir())
        except OSError:
            continue
        for account in accounts:
            localconfig = account / "config/localconfig.vdf"
            try:
                if not localconfig.is_file():
                    continue
                text = localconfig.read_text(encoding="utf-8", errors="replace")
            except OSError:
                # One unreadable account must not lose the rest of the library.
                continue
            for app_id in re.findall(r'"(\d{1,8})"\s*\{', text):
                if app_id.isdigit() and int(app_id) > 0:
                    app_ids.add(app_id)
    return app_ids


def heroic_library_records(base):
    records = []
    candidates = (
        base / "store_cache/legendaryLibrary.json",
        base / "store_cache/gog_library.json",
        base / "store_cache/nileLibrary.json",
        base / "store_cache/gameDB.json",
        base / "GamesConfig/legendary.json",
    )
    for path in candidates:
        if not path.is_file():
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if isinstance(payload, dict):
            for key, value in payload.items():
                if isinstance(value, dict):
                    records.append((key, value))
        elif isinstance(payload, list):
            for index, value in enumerate(payload):
                if isinstance(value, dict):
                    records.append((str(index), value))
    return records


def catalog_steam(home=None):
    home = home or Path.home()
    discovered = {game["steam_app_id"]: game for game in import_steam(home)}
    installed = {
        app_id: game for app_id, game in discovered.items()
        if game.get("store_installed")
    }
    owned = steam_owned_app_ids(home) or set(discovered)
    opener = storefront_opener()
    catalog = []
    for app_id in sorted((value for value in owned if str(value).isdigit()), key=int):
        game = installed.get(app_id)
        record = discovered.get(app_id)
        catalog.append({
            "id": app_id,
            "name": record["name"] if record else f"Steam App {app_id}",
            "source": "Steam",
            "installed": game is not None,
            "install_uri": f"steam://store/{app_id}" if game else f"steam://install/{app_id}",
            "repair_uri": f"steam://validate/{app_id}",
            "path": game["path"] if game else opener,
            "launch": game["launch"] if game else join_command([opener, f"steam://store/{app_id}"]),
            "steam_app_id": app_id,
            "install_dir": record.get("install_dir", "") if record else "",
        })
    return catalog


def catalog_heroic(home=None):
    home = home or Path.home()
    installed = {
        (game.get("source"), game.get("heroic_app_id")): game
        for game in import_heroic(home)
    }
    opener = storefront_opener()
    catalog = []
    seen = set()
    for base in heroic_bases(home):
        for key, record in heroic_library_records(base):
            source = str(record.get("store") or record.get("store_name") or record.get("platform") or "Epic")
            if source.casefold() in {"epic", "legendary"}:
                source = "Epic"
            elif source.casefold() == "gog":
                source = "GOG"
            elif source.casefold() in {"amazon", "nile"}:
                source = "Amazon"
            elif "xbox" in source.casefold() or "game pass" in source.casefold():
                source = "Xbox"
            app_id = str(
                record.get("app_name") or record.get("appName") or record.get("product_id")
                or record.get("id") or key
            )
            title = record.get("title") or record.get("app_title") or record.get("name")
            if not title or (source, app_id) in seen:
                continue
            seen.add((source, app_id))
            runner = {"Epic": "legendary", "GOG": "gog", "Amazon": "nile", "Xbox": "xbox"}.get(source, "legendary")
            installed_game = installed.get((source, app_id))
            catalog.append({
                "id": app_id,
                "name": str(title),
                "source": source,
                "installed": installed_game is not None,
                "install_uri": f"heroic://install/{runner}/{app_id}",
                "path": installed_game["path"] if installed_game else opener,
                "launch": installed_game["launch"] if installed_game else join_command([opener, f"heroic://install/{runner}/{app_id}"]),
                "heroic_app_id": app_id,
                "install_dir": installed_game.get("install_dir", "") if installed_game else "",
            })
    if not catalog:
        for game in import_heroic(home):
            runner = {"Epic": "legendary", "GOG": "gog", "Amazon": "nile", "Xbox": "xbox"}.get(
                str(game.get("source") or ""), "legendary"
            )
            catalog.append({
                "id": game["heroic_app_id"],
                "name": game["name"],
                "source": game["source"],
                "installed": True,
                # A URI, not the launcher's shell command: `install_uri` is opened
                # with the URL handler, and the old value was `xdg-open ...` (or an
                # empty string on Windows).
                "install_uri": f"heroic://launch/{runner}/{game['heroic_app_id']}",
                "path": game["path"],
                "launch": game["launch"],
                "heroic_app_id": game["heroic_app_id"],
                "install_dir": game.get("install_dir", ""),
            })
    return catalog


def _json_payload(output):
    """Decode the first JSON array/object in *output*, skipping log noise.

    ``output.find("[")`` matched a bracketed log prefix such as
    ``[INFO] Starting Lutris`` before the payload, so the slice started mid-log
    and failed to decode. Scanning for the first position that actually decodes
    skips those prefixes without guessing at the log format.
    """
    decoder = json.JSONDecoder()
    text = str(output or "")
    for index, char in enumerate(text):
        if char not in "[{":
            continue
        try:
            value, _end = decoder.raw_decode(text, index)
        except json.JSONDecodeError:
            continue
        if isinstance(value, (list, dict)):
            return value
    raise ValueError("Lutris returned an invalid game list.")


def catalog_lutris(home=None, run=None, which=shutil.which):
    home = home or Path.home()
    run = run or __import__("subprocess").run
    if binary := which("lutris"):
        command = [binary]
    elif binary := which("flatpak"):
        # `flatpak` being on PATH says nothing about Lutris being installed: the
        # fallback used to run on every host that has Flatpak (Steam Deck included)
        # and failed with CalledProcessError when the app was not there.
        if not flatpak_app_installed(LUTRIS_FLATPAK_APP_ID, run=run, flatpak=binary):
            raise FileNotFoundError(
                "Lutris is not installed, and the Lutris Flatpak is not installed either."
            )
        command = [binary, "run", LUTRIS_FLATPAK_APP_ID]
    else:
        raise FileNotFoundError("Lutris or Flatpak is required to browse the Lutris catalog.")
    result = run(
        command + ["--list-games", "--json"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", check=True, timeout=30,
    )
    records = _json_payload(result.stdout or "")
    if isinstance(records, dict):
        records = records.get("games", [])
    if not isinstance(records, list):
        raise ValueError("Lutris returned an invalid game list.")
    installed_games = {game["lutris_id"]: game for game in import_lutris(home, run=run, which=which)}
    catalog = []
    for record in records:
        if not isinstance(record, dict):
            continue
        game_id = str(record.get("id", "")).strip()
        name = str(record.get("name", "")).strip()
        if not game_id.isdigit() or not name:
            continue
        origin = " ".join(str(record.get(key, "")) for key in ("service", "source")).lower()
        if "xbox" in origin or "game pass" in origin:
            source = "Xbox"
        elif "origin" in origin or "ea app" in origin:
            source = "EA"
        elif "ubisoft" in origin or "uplay" in origin:
            source = "Ubisoft"
        else:
            source = "Lutris"
        installed = record.get("installed") is True or game_id in installed_games
        installed_game = installed_games.get(game_id)
        catalog.append({
            "id": game_id,
            "name": name,
            "source": source,
            "installed": installed,
            "install_uri": f"lutris:rungameid/{game_id}",
            "path": installed_game["path"] if installed_game else command[0],
            "launch": installed_game["launch"] if installed_game else join_command(command + [f"lutris:rungameid/{game_id}"]),
            "lutris_id": game_id,
            "install_dir": installed_game.get("install_dir", "") if installed_game else "",
        })
    return catalog


def storefront_catalog(source, home=None, run=None, which=shutil.which, settings=None):
    source = str(source or "").strip().casefold()
    if source == "steam":
        return catalog_steam(home)
    if source == "heroic":
        return catalog_heroic(home)
    if source == "lutris":
        return catalog_lutris(home, run=run, which=which)
    if source == "gameyfin":
        from pkg.parity.parity_gameyfin import catalog_gameyfin
        catalog, _providers = catalog_gameyfin(settings or {})
        return catalog
    raise ValueError("Storefront source must be steam, heroic, lutris, or gameyfin.")


def catalog_entries_to_games(entries, *, uninstalled_only=False, installed_only=False):
    games = []
    for entry in entries:
        installed = bool(entry.get("installed"))
        if uninstalled_only and installed:
            continue
        if installed_only and not installed:
            continue
        source = entry.get("source", "")
        platform = entry.get("platform") or (
            "PC" if source in {"Steam", "Epic", "GOG", "Amazon", "EA", "Ubisoft", "Xbox", "Lutris", "Gameyfin"} else "Windows"
        )
        game = {
            "name": entry["name"],
            "platform": platform,
            "source": source,
            "collection": source,
            "path": entry["path"],
            "launch": entry["launch"],
            "install_dir": entry.get("install_dir", ""),
            "store_catalog": True,
            "store_installed": installed,
            "owned": True,
            "description": entry.get("description", ""),
            "install_uri": entry.get("install_uri", ""),
            "repair_uri": entry.get("repair_uri", ""),
        }
        if entry.get("steam_app_id"):
            game["steam_app_id"] = entry["steam_app_id"]
        if entry.get("heroic_app_id"):
            game["heroic_app_id"] = entry["heroic_app_id"]
        if entry.get("lutris_id"):
            game["lutris_id"] = entry["lutris_id"]
        if entry.get("gameyfin_id"):
            game["gameyfin_id"] = entry["gameyfin_id"]
            game["gameyfin_provider"] = entry.get("gameyfin_provider", "")
        if not installed:
            game["notes"] = entry.get("notes") or f"Owned via {source}. Install or open the storefront page to get files locally."
        games.append(game)
    return games
