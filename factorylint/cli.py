import click
import fnmatch
import os
import json
import glob
import yaml
from pathlib import Path

from factorylint.core import linter
from factorylint.core import config_validator
from factorylint.core import fixer
from factorylint.core.linter import ADFResourceType

SUBFOLDERS = ["pipeline", "dataset", "linkedService", "trigger", "integrationRuntime"]


def _is_ignored(file_path: Path, root: Path, patterns: list) -> bool:
    """True if the path (relative to root, POSIX style) matches any ignore glob."""
    rel = file_path.relative_to(root).as_posix()
    for pat in patterns:
        if fnmatch.fnmatch(rel, pat) or fnmatch.fnmatch(file_path.name, pat):
            return True
        if pat.endswith("/**") and rel.startswith(pat[:-2]):
            return True
    return False


def load_config(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        if path.endswith((".yml", ".yaml")):
            return yaml.safe_load(f)
        elif path.endswith(".json"):
            return json.load(f)
        else:
            raise ValueError("Config must be .json, .yml or .yaml")


@click.group()
def cli():
    """FactoryLint CLI - Validate ADF resources naming conventions"""
    pass


@cli.command()
def init():
    Path(".adf-linter").mkdir(exist_ok=True)
    click.secho("✅ Initialized .adf-linter directory", fg="green")


@cli.command()
@click.option("--config", "config_path", required=True)
@click.option("--resources", "resources_path", required=True)
@click.option("--fail-fast", is_flag=True)
@click.option("--ignore", "ignore_patterns", multiple=True,
              help="Glob pattern (relative to --resources) to skip; repeatable.")
@click.option("--fix", is_flag=True, help="Rename resources that only violate the case rule.")
@click.option("--dry-run", is_flag=True, help="With --fix, show changes without applying them.")
@click.pass_context
def lint(ctx, config_path, resources_path, fail_fast, ignore_patterns, fix, dry_run):
    """
    Lint Azure Data Factory resources
    """

    config_path = Path(config_path).resolve()
    resources_path = Path(resources_path).resolve()

    if not config_path.exists():
        click.secho(f"❌ Config not found: {config_path}", fg="red")
        ctx.exit(1)

    try:
        rules_config = load_config(str(config_path))
    except Exception as e:
        click.secho(f"❌ Failed to load config: {e}", fg="red")
        ctx.exit(1)

    if not isinstance(rules_config, dict):
        click.secho("❌ Config is empty or invalid", fg="red")
        ctx.exit(1)

    errors = config_validator.validate_rules_config(rules_config)
    if errors:
        for e in errors:
            click.secho(f"❌ {e}", fg="red")
        ctx.exit(1)

    all_ignores = list(rules_config.get("ignore_patterns", []) or []) + list(ignore_patterns)

    def scan() -> list:
        found: list[Path] = []
        for folder in SUBFOLDERS:
            found.extend(resources_path.glob(f"{folder}/**/*.json"))
        return sorted(f for f in found if not _is_ignored(f, resources_path, all_ignores))

    resource_files = scan()

    if not resource_files:
        click.secho("⚠️ No resources found", fg="yellow")
        ctx.exit(0)

    if fix:
        loaded = []
        for fp in resource_files:
            try:
                with open(fp, encoding="utf-8") as f:
                    data = json.load(f)
            except Exception:
                continue
            rtype = linter.identify_adf_resource(data)
            if rtype != ADFResourceType.UNKNOWN:
                loaded.append((fp, rtype.value, data))
        renames = fixer.plan_renames(loaded, rules_config)
        if renames:
            label = "Would fix" if dry_run else "Fixed"
            for old, new in renames.items():
                click.secho(f"🔧 {label}: {old} -> {new}", fg="cyan")
            for action in fixer.apply_renames(resource_files, renames, dry_run=dry_run):
                click.secho(f"   {action}", fg="cyan")
            resource_files = scan()
        else:
            click.secho("🔧 Nothing to fix", fg="cyan")

    all_results: dict = {}
    total_errors = 0
    pipeline_names: set = set()
    trigger_docs: dict = {}

    resource_count = {
        r.value: 0 for r in ADFResourceType if r != ADFResourceType.UNKNOWN
    }
    error_count = dict.fromkeys(resource_count, 0)

    for file_path in resource_files:
        try:
            with open(file_path, encoding="utf-8") as f:
                resource_json = json.load(f)
        except Exception as e:
            click.secho(f"❌ Failed to parse {file_path}: {e}", fg="red")
            continue

        resource_type = linter.identify_adf_resource(resource_json)

        if resource_type == linter.ADFResourceType.UNKNOWN:
            click.secho(f"⚠️  Skipping unrecognized resource: {file_path.relative_to(resources_path)}", fg="yellow")
            continue

        resource_count[resource_type.value] += 1
        relative_path = file_path.relative_to(resources_path)

        if resource_type == ADFResourceType.PIPELINE:
            pipeline_names.add(resource_json.get("name", ""))
        elif resource_type == ADFResourceType.TRIGGER:
            trigger_docs[str(relative_path)] = resource_json

        errors, skipped = linter.lint_resource(
            resource_path=str(file_path),
            resource_type=resource_type,
            rules=rules_config,
        )

        if errors:
            total_errors += len(errors)
            error_count[resource_type.value] += len(errors)
            all_results[str(relative_path)] = errors

            click.secho(f"\n❌ {relative_path}", fg="red", bold=True)
            for err in errors:
                click.secho(f"   - {err}", fg="red")

            if fail_fast:
                ctx.exit(1)
        else:
            for skipped_name in skipped:
                click.secho(f"⚠️ Skipped {skipped_name} due to ignore_folder rule", fg="yellow")
            click.secho(f"✅ {relative_path}", fg="green")

    for rel, errs in linter.check_trigger_references(rules_config, pipeline_names, trigger_docs).items():
        total_errors += len(errs)
        error_count[ADFResourceType.TRIGGER.value] += len(errs)
        all_results.setdefault(rel, []).extend(errs)
        click.secho(f"\n❌ {rel}", fg="red", bold=True)
        for err in errs:
            click.secho(f"   - {err}", fg="red")

    results_file = Path(".adf-linter/linter_results.json")
    results_file.parent.mkdir(parents=True, exist_ok=True)

    with open(results_file, "w", encoding="utf-8") as f:
        json.dump(all_results, f, indent=2)

    click.secho("\n📊 Summary", fg="cyan", bold=True)
    for rtype, count in resource_count.items():
        suffix = f" ({error_count[rtype]} errors)" if error_count[rtype] else ""
        click.secho(f" - {rtype}: {count}{suffix}")

    if total_errors:
        click.secho(f"\n❌ {total_errors} errors found", fg="red", bold=True)
        ctx.exit(1)

    click.secho("\n🎉 All resources passed linting!", fg="green", bold=True)


if __name__ == "__main__":
    cli()
