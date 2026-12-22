"""JSON compatibility and TOML profile files with preserved user comments."""

import json
from collections.abc import MutableMapping
from pathlib import Path


def _tomlkit():
    try:
        import tomlkit
    except ImportError as error:
        raise ValueError("Для TOML нужен tomlkit: установи scripts/requirements.txt "
                         "в виртуальное окружение и запускай чтец из него") from error
    return tomlkit


def load_profile(path: Path) -> dict:
    if path.suffix.lower() == ".toml":
        kit = _tomlkit()
        try:
            return kit.parse(path.read_text(encoding="utf-8-sig")).unwrap()
        except kit.exceptions.TOMLKitError as error:
            raise ValueError(f"Некорректный TOML {path}: {error}") from error
    if path.suffix.lower() != ".json":
        raise ValueError("Профиль должен иметь расширение .toml или .json")
    with path.open(encoding="utf-8-sig") as source:
        profile = json.load(source)
    if not isinstance(profile, dict):
        raise ValueError("Корень профиля должен быть объектом/таблицей")
    return profile


def _merge_document(document, values):
    kit = _tomlkit()
    for key, value in values.items():
        if key == "channels" and key in document:
            # Match by channel number, so channel order and comments are retained.
            existing = {item["channel"]: item for item in document[key]}
            for item in value:
                channel = item["channel"]
                if channel in existing:
                    _merge_document(existing[channel], item)
                else:
                    document[key].append(kit.item(item))
        elif key == "programs" and key in document:
            # PC-only id wins over the wire name, so renaming keeps comments.
            entries = list(document[key])
            by_name = {item["name"]: item for item in entries}
            by_id = {item.get("id"): item for item in entries if item.get("id")}
            used = set()
            programs = kit.aot()
            for index, item in enumerate(value):
                previous = by_id.get(item.get("id")) if item.get("id") else None
                if previous is None:
                    previous = by_name.get(item["name"])
                if previous is None and index < len(entries) and id(entries[index]) not in used:
                    # First save of an old file: ids exist only in memory, and the
                    # program may have been renamed, so position is the only link.
                    previous = entries[index]
                if previous is None:
                    programs.append(kit.item(item))
                else:
                    used.add(id(previous))
                    if "control" in previous and "control" not in item:
                        del previous["control"]
                    if "trip_c" in previous and "trip_c" not in item:
                        del previous["trip_c"]
                    _merge_document(previous, item)
                    programs.append(previous)
            document[key] = programs
        elif key == "steps" and key in document:
            previous = list(document[key])
            steps = kit.aot()
            for index, item in enumerate(value):
                if index < len(previous):
                    _merge_document(previous[index], item)
                    steps.append(previous[index])
                else:
                    steps.append(kit.item(item))
            document[key] = steps
        elif key == "analysis":
            # This report is regenerated. Manual notes belong to oven/channels.
            document[key] = kit.item(_analysis_values(value))
        elif isinstance(value, dict) and key in document and isinstance(document[key], MutableMapping):
            _merge_document(document[key], value)
        else:
            document[key] = kit.item(value)


def _analysis_values(value):
    """TOML has no null; omit unknown values only in the generated analysis report."""
    if isinstance(value, dict):
        return {key: _analysis_values(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_analysis_values(item) for item in value]
    return value


def save_profile(path: Path, profile: dict, template: Path | None = None, *,
                 overwrite: bool = False) -> None:
    """Write a profile; overwrite keeps comments of the previous version as a template."""
    if path.suffix.lower() not in (".json", ".toml"):
        raise ValueError("Профиль должен иметь расширение .toml или .json")
    if template and (template.suffix.lower() != ".toml" or path.suffix.lower() != ".toml"):
        raise ValueError("Шаблон и выходной файл должны быть TOML")
    if path.suffix.lower() == ".toml":
        kit = _tomlkit()
        source = template
        if source is None and overwrite and path.exists():
            source = path
        if source:
            try:
                document = kit.parse(source.read_text(encoding="utf-8-sig"))
            except kit.exceptions.TOMLKitError as error:
                if template:
                    raise ValueError(f"Некорректный шаблон TOML: {error}") from error
                raise ValueError(f"Некорректный существующий TOML {path}: {error}") from error
        else:
            document = kit.document()
            document.add(kit.comment("Профиль печи. Неизвестные параметры оставляй незаполненными."))
        _merge_document(document, profile)
        content = kit.dumps(document)
    else:
        content = json.dumps(profile, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w" if overwrite else "x", encoding="utf-8") as output:
        output.write(content)
