"""
Tests for rule-coverage, ignore patterns and auto-fix features.
"""
import json
import yaml
from click.testing import CliRunner

from factorylint.cli import cli
from factorylint.core import linter
from factorylint.core.linter import ADFResourceType
from factorylint.core.validators import (
    DatasetValidator,
    IntegrationRuntimeValidator,
    LinkedServiceValidator,
    PipelineValidator,
)
from factorylint.tests.test_cli import _minimal_rules_config, _write_pipeline


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def _rules(**sections):
    rules = _minimal_rules_config()
    rules["resources"]["integration_runtimes"] = {
        "enabled": True,
        "naming": {"prefix": "IR_", "case": "upper", "separator": "_",
                   "allowed_types": ["SHIR", "AZURE"], "min_separated_parts": 2},
    }
    for key, value in sections.items():
        rules["resources"][key].update(value)
    return rules


class TestIntegrationRuntime:
    def test_detected_by_type(self):
        assert linter.identify_adf_resource(
            {"type": "Microsoft.DataFactory/factories/integrationruntimes"}
        ) == ADFResourceType.INTEGRATION_RUNTIME

    def test_detected_by_properties(self):
        assert linter.identify_adf_resource(
            {"properties": {"type": "SelfHosted"}}
        ) == ADFResourceType.INTEGRATION_RUNTIME

    def test_valid_and_invalid(self, tmp_path):
        ok = _write(tmp_path / "ok.json", {"name": "IR_SHIR_MAIN"})
        bad = _write(tmp_path / "bad.json", {"name": "IR_VM_MAIN"})
        validator = IntegrationRuntimeValidator(_rules())
        assert validator.validate(ok)[0] == []
        assert any("invalid type" in e for e in validator.validate(bad)[0])


    def test_missing_config_block_is_skipped(self, tmp_path):
        path = _write(tmp_path / "ir.json", {"name": "anything"})
        rules = _minimal_rules_config()
        assert linter.lint_resource(path, ADFResourceType.INTEGRATION_RUNTIME, rules) == ([], [])


class TestActivityNames:
    def test_nested_activity_names_checked(self, tmp_path):
        rules = _rules(pipelines={"activities": {
            "enabled": True, "naming": {"case": "lower", "pattern": "^[a-z_]+$"}}})
        path = _write(tmp_path / "p.json", {
            "name": "PL_A_B_INGEST",
            "properties": {"activities": [
                {"name": "ok_outer", "typeProperties": {"activities": [{"name": "BadInner"}]}},
            ]},
        })
        errors, _ = PipelineValidator(rules).validate(path)
        assert any("BadInner" in e for e in errors)
        assert not any("ok_outer" in e for e in errors)


class TestKeyVault:
    def _ls(self, tmp_path, type_props, ls_type="AzureSqlDatabase"):
        return _write(tmp_path / "ls.json", {
            "name": "LS_ASQL_MAIN", "properties": {"type": ls_type, "typeProperties": type_props}})

    def test_inline_secret_flagged(self, tmp_path):
        rules = _rules(linked_services={"require_key_vault_secrets": True})
        path = self._ls(tmp_path, {"password": {"type": "SecureString", "value": "x"}})
        errors, _ = LinkedServiceValidator(rules).validate(path)
        assert any("password" in e and "AzureKeyVaultSecret" in e for e in errors)

    def test_key_vault_reference_passes(self, tmp_path):
        rules = _rules(linked_services={"require_key_vault_secrets": True})
        path = self._ls(tmp_path, {"password": {"type": "AzureKeyVaultSecret", "secretName": "s"}})
        errors, _ = LinkedServiceValidator(rules).validate(path)
        assert not any("AzureKeyVaultSecret" in e for e in errors)


class TestDatasetFormat:
    def test_format_type_mismatch(self, tmp_path):
        rules = _rules(datasets={"naming": {**_rules()["resources"]["datasets"]["naming"],
                                            "check_format_matches_type": True}})
        path = _write(tmp_path / "d.json", {
            "name": "DS_ADLS_SALES_CSV", "properties": {"type": "Parquet"}})
        errors, _ = DatasetValidator(rules).validate(path)
        assert any("does not match dataset type" in e for e in errors)


class TestTriggerReferences:
    def test_unknown_pipeline_reported(self):
        rules = _rules(triggers={"validate_pipeline_references": True})
        triggers = {"trigger/t.json": {"name": "TR_A", "properties": {"pipelines": [
            {"pipelineReference": {"referenceName": "PL_MISSING"}}]}}}
        result = linter.check_trigger_references(rules, {"PL_OTHER"}, triggers)
        assert "PL_MISSING" in result["trigger/t.json"][0]

    def test_disabled_by_default(self):
        triggers = {"t": {"name": "TR_A", "properties": {"pipelines": [
            {"pipelineReference": {"referenceName": "X"}}]}}}
        assert linter.check_trigger_references(_rules(), set(), triggers) == {}


class TestCliIgnoreAndFix:
    def _setup(self, tmp_path, rules=None):
        config = tmp_path / "config.yml"
        config.write_text(yaml.dump(rules or _rules()), encoding="utf-8")
        return config, tmp_path / "res"

    def test_ignore_pattern_skips_resource(self, tmp_path):
        config, res = self._setup(tmp_path)
        _write_pipeline(res, name="bad_name")
        runner = CliRunner()
        with runner.isolated_filesystem(temp_dir=tmp_path):
            failing = runner.invoke(cli, ["lint", "--config", str(config), "--resources", str(res)])
            ignored = runner.invoke(cli, ["lint", "--config", str(config), "--resources", str(res),
                                          "--ignore", "pipeline/bad_*"])
        assert failing.exit_code == 1
        assert ignored.exit_code == 0

    def test_fix_renames_file_and_references(self, tmp_path):
        config, res = self._setup(tmp_path)
        _write_pipeline(res, name="PL_MES_ORDERS_INGEST")
        lower = "pl_mes_orders_load"
        _write(res / "pipeline" / f"{lower}.json", {
            "name": lower, "type": "Microsoft.DataFactory/factories/pipelines",
            "properties": {"activities": [], "description": "d"}})
        _write(res / "trigger" / "t.json", {
            "name": "TR_SCHEDULE_DAILY_X", "type": "Microsoft.DataFactory/factories/triggers",
            "properties": {"pipelines": [{"pipelineReference": {"referenceName": lower}}]}})
        runner = CliRunner()
        with runner.isolated_filesystem(temp_dir=tmp_path):
            dry = runner.invoke(cli, ["lint", "--config", str(config), "--resources", str(res),
                                      "--fix", "--dry-run"])
            assert (res / "pipeline" / f"{lower}.json").exists()
            runner.invoke(cli, ["lint", "--config", str(config), "--resources", str(res), "--fix"])
        assert "Would fix" in dry.output
        assert "PL_MES_ORDERS_LOAD" in (res / "pipeline" / "PL_MES_ORDERS_LOAD.json").read_text(encoding="utf-8")
        assert "PL_MES_ORDERS_LOAD" in (res / "trigger" / "t.json").read_text(encoding="utf-8")
