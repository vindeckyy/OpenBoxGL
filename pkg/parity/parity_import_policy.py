"""Import exclusion list for storefront rescans."""


def exclusion_key(game):
    if game.get("steam_app_id"):
        return ("steam", str(game["steam_app_id"]))
    if game.get("heroic_app_id"):
        # A cross-source merged game keeps its primary `source` ("Steam") and
        # records the storefront it came from in `heroic_source`, so keying only
        # on `source` missed the exclusion the import recorded (PP-241).
        return (
            "heroic",
            str(game.get("heroic_source") or game.get("source", "")),
            str(game["heroic_app_id"]),
        )
    if game.get("lutris_id"):
        return ("lutris", str(game["lutris_id"]))
    if game.get("gameyfin_id"):
        return ("gameyfin", str(game["gameyfin_id"]))
    if game.get("gog_id"):
        return ("gog", str(game["gog_id"]))
    if game.get("ea_id"):
        return ("ea", str(game["ea_id"]))
    if game.get("ubisoft_id"):
        return ("ubisoft", str(game["ubisoft_id"]))
    # Arcade sets are identified by their source plus ROM name, so the same
    # (source, external_id) exclusion entry can skip one. Without this an
    # arcade import had no key to match and always slipped through.
    rom_name = str(game.get("rom_name") or "").strip()
    source = str(game.get("source") or "").strip()
    if rom_name and source:
        return (source, rom_name)
    return None


def _settings_dict(state):
    """The state's settings mapping, creating or replacing a non-dict value.

    ``state == {"settings": None}`` used to raise `AttributeError` on the read
    path and `TypeError` on `setdefault`, so a corrupt/hand-written state file
    crashed every exclusion call (PP-241).
    """
    from collections.abc import Mapping, MutableMapping

    if not isinstance(state, Mapping):
        raise ValueError("State must be an object.")
    settings = state.get("settings")
    if isinstance(settings, MutableMapping):
        return settings
    # `load_state_readonly()` hands out a mappingproxy; reads still work and a
    # detached dict is returned for callers that inspect defaults.
    settings = dict(settings) if isinstance(settings, Mapping) else {}
    if isinstance(state, MutableMapping):
        state["settings"] = settings
    return settings


def list_exclusions(state):
    items = _settings_dict(state).get("import_exclusions", [])
    return items if isinstance(items, list) else []


def exclusion_set(state):
    blocked = set()
    for item in list_exclusions(state):
        if not isinstance(item, dict):
            continue
        source = str(item.get("source", "")).strip().casefold()
        external_id = str(item.get("external_id", "")).strip()
        if source and external_id:
            blocked.add((source, external_id))
        heroic = item.get("heroic")
        if isinstance(heroic, (list, tuple)) and len(heroic) == 3:
            blocked.add(tuple(str(part) for part in heroic))
    return blocked


def add_exclusion(state, source, external_id, heroic_source=""):
    source_key = str(source).strip().casefold()
    external_id = str(external_id).strip()
    if not source_key or not external_id:
        raise ValueError("Source and external id are required.")
    entry = {"source": source_key, "external_id": external_id}
    if heroic_source:
        entry["heroic"] = ["heroic", str(heroic_source).strip().casefold(), external_id]
    items = list_exclusions(state)
    if any(
        isinstance(item, dict)
        and str(item.get("source", "")).casefold() == source_key
        and str(item.get("external_id", "")) == external_id
        for item in items
    ):
        return entry
    items.append(entry)
    _settings_dict(state)["import_exclusions"] = items
    return entry


def remove_exclusion(state, source, external_id):
    source_key = str(source).strip().casefold()
    external_id = str(external_id).strip()
    before = list_exclusions(state)
    items = [
        item for item in before
        if not (
            isinstance(item, dict)
            and str(item.get("source", "")).casefold() == source_key
            and str(item.get("external_id", "")) == external_id
        )
    ]
    removed = len(before) - len(items)
    if removed:
        _settings_dict(state)["import_exclusions"] = items
    return removed


def is_excluded(game, blocked) -> bool:
    """Whether *game* matches one of *blocked*.

    The case normalization lives here so `filter_imported` and the Setup Center's
    ``"exclusions"`` group always agree: a game must never be hidden by one and
    shown as an addition by the other.
    """
    key = exclusion_key(game)
    if not key:
        return False
    normalized = tuple(
        str(part).casefold() if index == 0 or (len(key) == 3 and index == 1) else str(part)
        for index, part in enumerate(key)
    )
    return normalized in blocked or (
        len(normalized) >= 2 and (normalized[0], normalized[1]) in blocked
    )


def filter_imported(imported, state):
    blocked = exclusion_set(state)
    if not blocked:
        return imported
    return [game for game in imported if not is_excluded(game, blocked)]


def main():
    state = {"settings": {"import_exclusions": [{"source": "steam", "external_id": "570"}]}}
    assert remove_exclusion(state, "steam", "570") == 1
    assert remove_exclusion(state, "steam", "999") == 0
    print("import-policy self-test: ok")


if __name__ == "__main__":
    main()
