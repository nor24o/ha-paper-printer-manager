"""Validate all JSON manifests, YAML configs, and Python syntax across Add-on and HA Integration."""

from __future__ import annotations

import ast
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def test_all_json_files_valid() -> None:
    json_files = [
        ROOT / "hacs.json",
        ROOT / "paper_printer_manager" / "app" / "static" / "manifest.json",
        ROOT / "custom_components" / "paper_printer_manager" / "manifest.json",
        ROOT / "custom_components" / "paper_printer_manager" / "strings.json",
        ROOT / "custom_components" / "paper_printer_manager" / "translations" / "en.json",
    ]
    for path in json_files:
        assert path.exists(), f"Missing JSON file: {path}"
        data = json.loads(path.read_text(encoding="utf-8"))
        assert isinstance(data, dict)

    ha_manifest = json.loads((ROOT / "custom_components" / "paper_printer_manager" / "manifest.json").read_text("utf-8"))
    assert ha_manifest["domain"] == "paper_printer_manager"
    assert ha_manifest["config_flow"] is True


def test_all_python_files_parse_cleanly() -> None:
    py_files = list((ROOT / "paper_printer_manager" / "app").rglob("*.py")) + list(
        (ROOT / "custom_components" / "paper_printer_manager").rglob("*.py")
    )
    assert len(py_files) >= 15
    for path in py_files:
        source = path.read_text(encoding="utf-8")
        ast.parse(source, filename=str(path))


def test_addon_config_yaml_contains_required_keys() -> None:
    import yaml

    yaml_files = [
        ROOT / "repository.yaml",
        ROOT / "docker-compose.yml",
        ROOT / "paper_printer_manager" / "config.yaml",
        ROOT / "paper_printer_manager" / "build.yaml",
        ROOT / "custom_components" / "paper_printer_manager" / "services.yaml",
    ]
    for path in yaml_files:
        assert path.exists(), f"Missing YAML file: {path}"
        parsed = yaml.safe_load(path.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict), f"Expected YAML mapping in {path}"

    cfg = yaml.safe_load((ROOT / "paper_printer_manager" / "config.yaml").read_text(encoding="utf-8"))
    assert cfg["host_network"] is True
    assert cfg["ingress"] is True
    assert cfg["ingress_port"] == 0
    assert "share:rw" in cfg["map"]
    assert "media:rw" in cfg["map"]
    assert set(cfg["options"].keys()) == set(cfg["schema"].keys())
