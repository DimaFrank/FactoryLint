"""Auto-fix support: rename resources whose names only violate the configured case rule."""
import json
from collections import Counter
from pathlib import Path
from typing import Dict, List, Tuple

from .resources import ResourceType

_TYPE_TO_RESOURCE = {
    "Pipeline": ResourceType.PIPELINE,
    "Dataset": ResourceType.DATASET,
    "LinkedService": ResourceType.LINKED_SERVICE,
    "Trigger": ResourceType.TRIGGER,
    "IntegrationRuntime": ResourceType.INTEGRATION_RUNTIME,
}


def _fixed_name(name: str, case: str) -> str:
    if case == "upper":
        return name.upper()
    if case == "lower":
        return name.lower()
    return name


def plan_renames(resources: List[Tuple[Path, str, dict]], rules: dict) -> Dict[str, str]:
    """
    Build an old-name -> new-name map from (path, adf_type_value, json) tuples.

    Names that are shared by several resources are skipped because references
    to them cannot be rewritten unambiguously.
    """
    counts = Counter(res.get("name", "") for _, _, res in resources)
    renames: Dict[str, str] = {}

    for _, adf_type, res in resources:
        rtype = _TYPE_TO_RESOURCE.get(adf_type)
        name = res.get("name", "")
        if not rtype or not name or counts[name] > 1:
            continue
        cfg = rules.get("resources", {}).get(rtype.value, {})
        if not cfg.get("enabled", True):
            continue
        new_name = _fixed_name(name, cfg.get("naming", {}).get("case"))
        if new_name != name and new_name not in counts:
            renames[name] = new_name

    return renames


def apply_renames(files: List[Path], renames: Dict[str, str], dry_run: bool = False) -> List[str]:
    """Rewrite references in every file and rename files named after the resource."""
    actions: List[str] = []

    for path in files:
        text = path.read_text(encoding="utf-8")
        new_text = text
        for old, new in renames.items():
            new_text = new_text.replace(json.dumps(old), json.dumps(new))

        if new_text != text:
            actions.append(f"rewrite references in {path.name}")
            if not dry_run:
                path.write_text(new_text, encoding="utf-8")

        if path.stem in renames:
            target = path.with_name(renames[path.stem] + path.suffix)
            actions.append(f"rename {path.name} -> {target.name}")
            if not dry_run:
                # Two-step rename so case-only changes work on case-insensitive filesystems
                tmp = path.with_name(path.name + ".fl-tmp")
                path.rename(tmp)
                tmp.rename(target)

    return actions
