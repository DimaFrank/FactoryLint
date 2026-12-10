from enum import Enum
from pathlib import Path
from typing import List, Tuple
from .validators import (
    DatasetValidator,
    PipelineValidator,
    LinkedServiceValidator,
    TriggerValidator,
    IntegrationRuntimeValidator,
)


class ADFResourceType(Enum):
    PIPELINE = "Pipeline"
    DATASET = "Dataset"
    LINKED_SERVICE = "LinkedService"
    TRIGGER = "Trigger"
    INTEGRATION_RUNTIME = "IntegrationRuntime"
    UNKNOWN = "Unknown"


def identify_adf_resource(resource_json: dict) -> ADFResourceType:
    """
    Identify the type of Azure Data Factory resource from its JSON.
    """

    top_type = resource_json.get("type", "").lower()

    if top_type.endswith("/pipelines"):
        return ADFResourceType.PIPELINE
    if top_type.endswith("/datasets"):
        return ADFResourceType.DATASET
    if top_type.endswith("/linkedservices"):
        return ADFResourceType.LINKED_SERVICE
    if top_type.endswith("/triggers"):
        return ADFResourceType.TRIGGER
    if top_type.endswith("/integrationruntimes"):
        return ADFResourceType.INTEGRATION_RUNTIME

    props = resource_json.get("properties", {})

    if props.get("type") in ("SelfHosted", "Managed") and "activities" not in props:
        return ADFResourceType.INTEGRATION_RUNTIME
    if "activities" in props:
        return ADFResourceType.PIPELINE
    if "typeProperties" in props and "linkedServiceName" in props:
        return ADFResourceType.DATASET
    if "connectVia" in props and "type" in props:
        return ADFResourceType.LINKED_SERVICE
    if "pipelines" in props and "type" in props:
        return ADFResourceType.TRIGGER

    return ADFResourceType.UNKNOWN


def lint_resource(
    resource_path: str,
    resource_type: ADFResourceType,
    rules: dict,
) -> Tuple[List[str], List[str]]:
    """
    Lint a single ADF resource using provided rules
    """

    resource_path = Path(resource_path)

    match resource_type:
        case ADFResourceType.PIPELINE:
            validator = PipelineValidator(rules)
            return validator.validate(str(resource_path))

        case ADFResourceType.DATASET:
            validator = DatasetValidator(rules)
            return validator.validate(str(resource_path))

        case ADFResourceType.LINKED_SERVICE:
            validator = LinkedServiceValidator(rules)
            return validator.validate(str(resource_path))

        case ADFResourceType.TRIGGER:
            validator = TriggerValidator(rules)
            return validator.validate(str(resource_path))

        case ADFResourceType.INTEGRATION_RUNTIME:
            # Configs written before IR support have no block; don't fail them
            if "integration_runtimes" not in rules.get("resources", {}):
                return [], []
            validator = IntegrationRuntimeValidator(rules)
            return validator.validate(str(resource_path))

        case _:
            return [f"Unknown resource type for {resource_path.name}"]


def check_trigger_references(rules: dict, pipeline_names: set, triggers: dict) -> dict:
    """
    Cross-resource check: every pipeline a trigger references must exist.

    triggers maps a display path to the parsed trigger JSON.
    Returns {display_path: [errors]}; empty unless
    resources.triggers.validate_pipeline_references is true.
    """
    trigger_rules = rules.get("resources", {}).get("triggers", {})
    if not trigger_rules.get("enabled", True) or not trigger_rules.get("validate_pipeline_references", False):
        return {}

    results: dict = {}
    for path, trigger in triggers.items():
        name = trigger.get("name", "")
        for ref in trigger.get("properties", {}).get("pipelines", []) or []:
            target = (ref.get("pipelineReference") or {}).get("referenceName")
            if target and target not in pipeline_names:
                results.setdefault(path, []).append(
                    f"Trigger '{name}' references unknown pipeline '{target}'"
                )
    return results
