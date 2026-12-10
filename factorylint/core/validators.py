import yaml
import json
import re
from factorylint.core.resources import ResourceType
from typing import Tuple, List


def _validate_annotations(annotations: List[str], rules: dict) -> List[str]:
    """
    Validate a list of ADF annotation strings against the top-level annotations config.

    Each annotation is a full string like "domain:finance" or "owner:bob-smith".
    Categories are matched by their configured prefix (e.g. "domain:").
    """
    errors = []

    if not rules.get("enabled", False):
        return errors

    categories: dict = rules.get("categories", {})
    applies_to = rules.get("applies_to", [])  # checked by callers before calling this

    # ---- min_count ----
    min_count = rules.get("min_count", 0)
    if len(annotations) < min_count:
        errors.append(
            f"Resource must have at least {min_count} annotation(s), found {len(annotations)}"
        )

    # Build a map of prefix -> list of matching annotations for quick lookup
    known_prefixes = {cfg["prefix"]: cat_name for cat_name, cfg in categories.items() if "prefix" in cfg}
    prefix_to_annotations: dict[str, List[str]] = {p: [] for p in known_prefixes}
    unknown: List[str] = []

    for annotation in annotations:
        matched = False
        for prefix in known_prefixes:
            if annotation.startswith(prefix):
                prefix_to_annotations[prefix].append(annotation)
                matched = True
                break
        if not matched:
            unknown.append(annotation)

    if unknown:
        errors.append(f"Unknown annotation(s) not matching any configured category: {unknown}")

    # ---- Per-category validation ----
    for cat_name, cat_cfg in categories.items():
        prefix = cat_cfg.get("prefix", "")
        required = cat_cfg.get("required", False)
        allowed_values = cat_cfg.get("allowed_values", [])
        pattern = cat_cfg.get("pattern")

        matches = prefix_to_annotations.get(prefix, [])

        if required and not matches:
            errors.append(
                f"Required annotation category '{cat_name}' (prefix '{prefix}') is missing"
            )
            continue

        if len(matches) > 1:
            errors.append(
                f"Annotation category '{cat_name}' must appear exactly once, found {len(matches)}: {matches}"
            )
            continue

        for annotation in matches:
            if allowed_values and annotation not in allowed_values:
                errors.append(
                    f"Annotation '{annotation}' is not an allowed value for category '{cat_name}'. "
                    f"Allowed: {allowed_values}"
                )
            if pattern and not re.match(pattern, annotation):
                errors.append(
                    f"Annotation '{annotation}' does not match pattern '{pattern}' for category '{cat_name}'"
                )

    return errors


def _validate_names(names: List[str], naming: dict, entity_type: str) -> List[str]:
    """Validate a list of names against a flat naming config (pattern, case, prefix)."""
    errors = []
    pattern = naming.get("pattern")
    case = naming.get("case")
    prefix = naming.get("prefix")
    for name in names:
        if pattern and not re.match(pattern, name):
            errors.append(f"{entity_type} '{name}' does not match pattern '{pattern}'")
        if case == "upper" and name != name.upper():
            errors.append(f"{entity_type} '{name}' must be uppercase")
        elif case == "lower" and name != name.lower():
            errors.append(f"{entity_type} '{name}' must be lowercase")
        if prefix and not name.startswith(prefix):
            errors.append(f"{entity_type} '{name}' must start with prefix '{prefix}'")
    return errors


SECRET_PROPERTY_NAMES = {
    "password", "connectionstring", "accountkey", "sastoken", "serviceprincipalkey",
    "secretaccesskey", "apikey", "accesstoken", "clientsecret", "sasuri",
}

DATASET_TYPE_TO_FORMAT = {
    "parquet": "PARQUET",
    "delimitedtext": "CSV",
    "json": "JSON",
    "excel": "EXCEL",
    "avro": "AVRO",
    "binary": "BIN",
    "xml": "XML",
    "orc": "ORC",
}


def _iter_activities(activities: list):
    """Yield every activity, descending into nested ForEach/If/Switch/Until containers."""
    for activity in activities or []:
        if not isinstance(activity, dict):
            continue
        yield activity
        tp = activity.get("typeProperties", {}) or {}
        nested = [tp.get("activities"), tp.get("ifTrueActivities"), tp.get("ifFalseActivities")]
        default = tp.get("defaultActivities")
        nested.append(default)
        for case in tp.get("cases", []) or []:
            nested.append(case.get("activities"))
        for group in nested:
            if group:
                yield from _iter_activities(group)


def _find_plaintext_secrets(node, path: str = "") -> List[str]:
    """Return paths of secret-like properties that are not Key Vault references."""
    found = []
    if isinstance(node, dict):
        for key, value in node.items():
            child = f"{path}.{key}" if path else key
            if key.lower() in SECRET_PROPERTY_NAMES:
                if isinstance(value, dict):
                    if value.get("type") != "AzureKeyVaultSecret":
                        found.append(child)
                elif isinstance(value, str) and value.strip():
                    found.append(child)
            elif isinstance(value, dict):
                found.extend(_find_plaintext_secrets(value, child))
    return found


# =====================================================
# Base Validator
# =====================================================
class BaseValidator:
    """Base class for resource validators"""

    def __init__(self, resource_type: ResourceType, rules: dict):
        self.rules = rules['resources'][resource_type.value]

    def get_all_rules(self) -> dict:
        """Return rules as formatted JSON string"""
        return json.dumps(self.rules, indent=4)

    def load_resource(self, resource_path: str) -> dict:
        """Load resource from a YAML or JSON file (UTF-8 enforced)"""
        try:
            with open(resource_path, "r", encoding="utf-8") as file:
                if resource_path.endswith((".yaml", ".yml")):
                    return yaml.safe_load(file)
                elif resource_path.endswith(".json"):
                    return json.load(file)
                else:
                    raise ValueError(f"Unsupported file format: {resource_path}")
        except UnicodeDecodeError as e:
            raise ValueError(
                f"File is not valid UTF-8: {resource_path}"
            ) from e


# =====================================================
# Dataset Validator
# =====================================================
class DatasetValidator(BaseValidator):
    """Validate dataset names"""

    def __init__(self, rules: dict):
        super().__init__(ResourceType.DATASET, rules)
        self.naming = self.rules.get("naming", {})
        self.enabled = self.rules.get("enabled", True)
        self.description = self.rules.get("description", "")
        self.param_rules = rules.get("parameters", {})

    def validate(self, dataset_file_path: str) -> Tuple[List[str], List[str]]:
        errors = []
        skipped = []

        if not self.enabled:
            return errors, skipped

        dataset = self.load_resource(dataset_file_path)
        name = dataset.get("name", "")

        # -----------------------
        # Description Requirement
        # -----------------------
        desc_required = self.naming.get("description_required", False)
        description = dataset.get("properties", {}).get("description")
        if desc_required and (not description or not str(description).strip()):
            errors.append(f"Dataset '{name}' must have a non-empty description")

        # -----------------------
        # Check pattern
        # -----------------------
        pattern = self.naming.get("pattern")
        if pattern and not re.match(pattern, name):
            errors.append(f"Dataset '{name}' does not match pattern '{pattern}'")

        # -----------------------
        # Check case
        # -----------------------
        case_rule = self.naming.get("case")
        if case_rule == "lower" and name != name.lower():
            errors.append(f"Dataset '{name}' must be lowercase")
        elif case_rule == "upper" and name != name.upper():
            errors.append(f"Dataset '{name}' must be uppercase")

        # -----------------------
        # Check prefix
        # -----------------------
        prefix = self.naming.get("prefix")
        if prefix and not name.startswith(prefix):
            errors.append(f"Dataset '{name}' must start with prefix '{prefix}'")

        # -----------------------
        # Check allowed formats
        # -----------------------
        allowed_formats = self.naming.get("allowed_formats", [])

        if allowed_formats:
            sep = self.naming.get("separator", "_")
            parts = name.split(sep)
            if len(parts) == 0:
                errors.append(f"Dataset '{name}' has no format part")
            else:
                format_part = parts[-1]

                if format_part not in allowed_formats:
                    errors.append(
                        f"Dataset '{name}' has invalid format '{format_part}'. "
                        f"Allowed formats: {allowed_formats}"
                    )

        # -----------------------
        # Split by separator to check min/max parts
        # -----------------------
        sep = self.naming.get("separator")
        if sep:
            parts = name.split(sep)
            min_parts = self.naming.get("min_separated_parts", 0)
            max_parts = self.naming.get("max_separated_parts", float("inf"))
            if len(parts) < min_parts or len(parts) > max_parts:
                errors.append(
                    f"Dataset '{name}' should have between {min_parts} and {max_parts} parts separated by '{sep}'"
                )

            # -----------------------
            # Check allowed sources
            # -----------------------
            allowed_sources = self.naming.get("allowed_source_abbreviations", {})
            source_pos = self.naming.get("required_source_position", 2) - 1
            if allowed_sources and len(parts) > source_pos:
                if parts[source_pos] not in allowed_sources.values():
                    errors.append(
                        f"Dataset '{name}' has invalid source abbreviation '{parts[source_pos]}'. "
                        f"Allowed: {list(allowed_sources.values())}"
                    )

        # -----------------------
        # Parameters
        # -----------------------
        if self.param_rules.get("enabled", False):
            params = dataset.get("properties", {}).get("parameters", {})
            errors.extend(_validate_names(list(params.keys()), self.param_rules.get("naming", {}), "Parameter"))

        # -----------------------
        # Format token must match dataset type
        # -----------------------
        if self.naming.get("check_format_matches_type", False):
            ds_type = str(dataset.get("properties", {}).get("type", "")).lower()
            expected = DATASET_TYPE_TO_FORMAT.get(ds_type)
            sep = self.naming.get("separator", "_")
            format_part = name.split(sep)[-1] if name else ""
            known_formats = set(DATASET_TYPE_TO_FORMAT.values())
            if expected and format_part in known_formats and format_part != expected:
                errors.append(
                    f"Dataset '{name}' format '{format_part}' does not match dataset type "
                    f"'{dataset['properties']['type']}' (expected '{expected}')"
                )

        return errors, skipped


# =====================================================
# Pipeline Validator
# =====================================================
class PipelineValidator(BaseValidator):
    """Validate pipeline names"""

    def __init__(self, rules: dict):
        super().__init__(ResourceType.PIPELINE, rules)
        self.naming = self.rules.get("naming", {})
        self.enabled = self.rules.get("enabled", True)
        self.param_rules = rules.get("parameters", {})
        self.var_rules = rules.get("variables", {})
        self.annotation_rules = rules.get("annotations", {})

    def validate(self, pipeline_file_path: str) -> Tuple[List[str], List[str]]:

        errors = []
        skipped = []

        if not self.enabled:
            return errors, skipped

        pipeline = self.load_resource(pipeline_file_path)
        name = pipeline.get("name", "")

        # -----------------------
        # Ignore folder
        # -----------------------
        ignore_folder = self.naming.get("ignore_folder")
        folder_path = pipeline.get('properties', {}).get('folder', {}).get('name')
        if ignore_folder and folder_path and ignore_folder in folder_path:
            skipped.append(name)
            return errors, skipped

        # -----------------------
        # Description Requirement
        # -----------------------
        desc_required = self.naming.get("description_required", False)
        description = pipeline.get("properties", {}).get("description")
        if desc_required and (not description or not str(description).strip()):
            errors.append(f"Pipeline '{name}' must have a non-empty description")

        # -----------------------
        # Pattern
        # -----------------------
        pattern = self.naming.get("pattern")
        if pattern and not re.match(pattern, name):
            errors.append(f"Pipeline '{name}' does not match pattern '{pattern}'")

        # -----------------------
        # Case
        # -----------------------
        case = self.naming.get("case")
        if case == "upper" and name != name.upper():
            errors.append(f"Pipeline '{name}' must be uppercase")
        elif case == "lower" and name != name.lower():
            errors.append(f"Pipeline '{name}' must be lowercase")

        # -----------------------
        # Prefix
        # -----------------------
        prefix = self.naming.get("prefix")
        if prefix and not name.startswith(prefix):
            errors.append(f"Pipeline '{name}' must start with prefix '{prefix}'")

        # -----------------------
        # Separator / parts count
        # -----------------------
        sep = self.naming.get("separator", "_")
        parts = name.split(sep)
        min_parts = self.naming.get("min_separated_parts", 0)
        max_parts = self.naming.get("max_separated_parts", float("inf"))
        if not (min_parts <= len(parts) <= max_parts):
            errors.append(
                f"Pipeline '{name}' must have between {min_parts} and {max_parts} parts separated by '{sep}'"
            )

        # -----------------------
        # Allowed actions (last segment)
        # -----------------------
        allowed_actions = self.naming.get("allowed_actions", [])
        if allowed_actions and parts:
            action = parts[-1]
            if action not in allowed_actions:
                errors.append(
                    f"Pipeline '{name}' has invalid action '{action}'. "
                    f"Allowed: {allowed_actions}"
                )

        # -----------------------
        # Parameters
        # -----------------------
        if self.param_rules.get("enabled", False):
            params = pipeline.get("properties", {}).get("parameters", {})
            errors.extend(_validate_names(list(params.keys()), self.param_rules.get("naming", {}), "Parameter"))

        # -----------------------
        # Variables
        # -----------------------
        if self.var_rules.get("enabled", False):
            variables = pipeline.get("properties", {}).get("variables", {})
            errors.extend(_validate_names(list(variables.keys()), self.var_rules.get("naming", {}), "Variable"))

        # -----------------------
        # Activity names
        # -----------------------
        activity_rules = self.rules.get("activities", {})
        if activity_rules.get("enabled", False):
            activity_names = [
                a.get("name", "") for a in _iter_activities(pipeline.get("properties", {}).get("activities", []))
            ]
            errors.extend(_validate_names(activity_names, activity_rules.get("naming", {}), "Activity"))

        # -----------------------
        # Annotations
        # -----------------------
        applies_to = self.annotation_rules.get("applies_to", [])
        if self.annotation_rules.get("enabled", False) and "pipelines" in applies_to:
            annotations = pipeline.get("properties", {}).get("annotations", [])
            errors.extend(_validate_annotations(annotations, self.annotation_rules))

        return errors, skipped
 

# =====================================================
# Linked Service Validator
# =====================================================
class LinkedServiceValidator(BaseValidator):
    """Validate Linked Service names"""

    def __init__(self, rules: dict):
        super().__init__(ResourceType.LINKED_SERVICE, rules)
        self.naming = self.rules.get("naming", {})
        self.enabled = self.rules.get("enabled", True)

    def validate(self, linked_service_file_path: str) -> Tuple[List[str], List[str]]:

        errors = []
        skipped = []

        if not self.enabled:
            return errors, skipped
    
        linked_service = self.load_resource(linked_service_file_path)
        name = linked_service.get("name", "")

        if not name:
            return ["Linked Service name is missing"], skipped

        # -----------------------
        # Description Requirement
        # -----------------------
        desc_required = self.naming.get("description_required", False)
        description = linked_service.get("properties", {}).get("description")
        if desc_required and (not description or not str(description).strip()):
            errors.append(f"Linked Service '{name}' must have a non-empty description")

        # -----------------------
        # Prefix
        # -----------------------
        prefix = self.naming.get("prefix")
        if prefix and not name.startswith(prefix):
            errors.append(f"Linked Service '{name}' must start with prefix '{prefix}'")

        # -----------------------
        # Case
        # -----------------------
        case = self.naming.get("case")
        if case == "upper" and name != name.upper():
            errors.append(f"Linked Service '{name}' must be uppercase")
        elif case == "lower" and name != name.lower():
            errors.append(f"Linked Service '{name}' must be lowercase")

        # -----------------------
        # Pattern
        # -----------------------
        pattern = self.naming.get("pattern")
        if pattern and not re.match(pattern, name):
            errors.append(
                f"Linked Service '{name}' does not match pattern '{pattern}'"
            )

        # -----------------------
        # Split checks
        # -----------------------
        sep = self.naming.get("separator", "_")
        parts = name.split(sep)

        min_parts = self.naming.get("min_separated_parts", 0)
        max_parts = self.naming.get("max_separated_parts", float("inf"))

        if not (min_parts <= len(parts) <= max_parts):
            errors.append(
                f"Linked Service '{name}' must have between {min_parts} and {max_parts} parts separated by '{sep}'"
            )

        # -----------------------
        # Allowed abbreviations
        # -----------------------
        allowed_abbr = self.naming.get("allowed_abbreviations", [])
        if allowed_abbr and len(parts) > 1:
            abbr = parts[1]
            if abbr not in allowed_abbr:
                errors.append(
                    f"Linked Service '{name}' has invalid abbreviation '{abbr}'. "
                    f"Allowed: {allowed_abbr}"
                )

        # -----------------------
        # Key Vault secrets
        # -----------------------
        if self.rules.get("require_key_vault_secrets", False):
            ls_type = str(linked_service.get("properties", {}).get("type", ""))
            if ls_type != "AzureKeyVault":
                type_props = linked_service.get("properties", {}).get("typeProperties", {})
                for secret_path in _find_plaintext_secrets(type_props):
                    errors.append(
                        f"Linked Service '{name}' stores '{secret_path}' inline; use an AzureKeyVaultSecret reference"
                    )

        return errors, skipped
    

# =====================================================
# Trigger Validator
# =====================================================
class TriggerValidator(BaseValidator):
    """Validate Trigger names"""

    def __init__(self, rules: dict):
        super().__init__(ResourceType.TRIGGER, rules)
        self.naming = self.rules.get("naming", {})
        self.enabled = self.rules.get("enabled", True)
        self.annotation_rules = rules.get("annotations", {})

    def validate(self, trigger_file_path: str) -> Tuple[List[str], List[str]]:
        errors = []
        skipped = []

        if not self.enabled:
            return errors, skipped

        trigger = self.load_resource(trigger_file_path)
        name = trigger.get("name", "")

        if not name:
            errors.append("Trigger name is missing")
            return errors, skipped

        # -----------------------
        # Description Requirement
        # -----------------------
        desc_required = self.naming.get("description_required", False)
        description = trigger.get("properties", {}).get("description")
        if desc_required and (not description or not str(description).strip()):
            errors.append(f"Trigger '{name}' must have a non-empty description")

        # -----------------------
        # Prefix
        # -----------------------
        prefix = self.naming.get("prefix")
        if prefix and not name.startswith(prefix):
            errors.append(f"Trigger '{name}' must start with prefix '{prefix}'")

        # -----------------------
        # Case
        # -----------------------
        case = self.naming.get("case")
        if case == "upper" and name != name.upper():
            errors.append(f"Trigger '{name}' must be uppercase")

        # -----------------------
        # Pattern
        # -----------------------
        pattern = self.naming.get("pattern")
        if pattern and not re.match(pattern, name):
            errors.append(f"Trigger '{name}' does not match pattern '{pattern}'")

        # -----------------------
        # Split checks
        # -----------------------
        sep = self.naming.get("separator", "_")
        parts = name.split(sep)

        min_parts = self.naming.get("min_separated_parts", 0)
        max_parts = self.naming.get("max_separated_parts", float("inf"))
        if not (min_parts <= len(parts) <= max_parts):
            errors.append(
                f"Trigger '{name}' must have between {min_parts} and {max_parts} parts separated by '{sep}'"
            )

        # -----------------------
        # Allowed trigger types
        # -----------------------
        allowed_types = self.naming.get("allowed_types", [])
        if allowed_types and len(parts) > 1:
            if parts[1] not in allowed_types:
                errors.append(
                    f"Trigger '{name}' has invalid type '{parts[1]}'. "
                    f"Allowed: {allowed_types}"
                )

        # -----------------------
        # Allowed frequencies
        # -----------------------
        allowed_frequencies = self.naming.get("allowed_frequencies", [])
        if allowed_frequencies and len(parts) > 2:
            if parts[2] not in allowed_frequencies:
                errors.append(
                    f"Trigger '{name}' has invalid frequency '{parts[2]}'. "
                    f"Allowed: {allowed_frequencies}"
                )

        # -----------------------
        # Annotations
        # -----------------------
        applies_to = self.annotation_rules.get("applies_to", [])
        if self.annotation_rules.get("enabled", False) and "triggers" in applies_to:
            annotations = trigger.get("properties", {}).get("annotations", [])
            errors.extend(_validate_annotations(annotations, self.annotation_rules))

        return errors, skipped


# =====================================================
# Integration Runtime Validator
# =====================================================
class IntegrationRuntimeValidator(BaseValidator):
    """Validate Integration Runtime names"""

    def __init__(self, rules: dict):
        super().__init__(ResourceType.INTEGRATION_RUNTIME, rules)
        self.naming = self.rules.get("naming", {})
        self.enabled = self.rules.get("enabled", True)

    def validate(self, runtime_file_path: str) -> Tuple[List[str], List[str]]:
        errors = []
        skipped = []

        if not self.enabled:
            return errors, skipped

        runtime = self.load_resource(runtime_file_path)
        name = runtime.get("name", "")

        if not name:
            return ["Integration Runtime name is missing"], skipped

        errors.extend(_validate_names([name], self.naming, "Integration Runtime"))

        sep = self.naming.get("separator", "_")
        parts = name.split(sep)
        min_parts = self.naming.get("min_separated_parts", 0)
        max_parts = self.naming.get("max_separated_parts", float("inf"))
        if not (min_parts <= len(parts) <= max_parts):
            errors.append(
                f"Integration Runtime '{name}' must have between {min_parts} and {max_parts} parts separated by '{sep}'"
            )

        allowed_types = self.naming.get("allowed_types", [])
        if allowed_types and len(parts) > 1 and parts[1] not in allowed_types:
            errors.append(
                f"Integration Runtime '{name}' has invalid type '{parts[1]}'. Allowed: {allowed_types}"
            )

        return errors, skipped