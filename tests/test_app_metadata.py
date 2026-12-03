import struct
import tomllib
from pathlib import Path

import yaml
from esbn_to_mqtt import __version__

ROOT = Path(__file__).resolve().parents[1]


def load_yaml(path: Path) -> dict[str, object]:
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.safe_load(handle)
    assert isinstance(data, dict)
    return data


def load_yaml_as_strings(path: Path) -> dict[str, object]:
    with path.open("r", encoding="utf-8") as handle:
        data = yaml.load(handle, Loader=yaml.BaseLoader)
    assert isinstance(data, dict)
    return data


def png_dimensions(path: Path) -> tuple[int, int]:
    with path.open("rb") as handle:
        header = handle.read(24)
    assert header.startswith(b"\x89PNG\r\n\x1a\n")
    return struct.unpack(">II", header[16:24])


def test_repository_metadata() -> None:
    repository = load_yaml(ROOT / "repository.yaml")

    assert repository["name"] == "esbn-to-mqtt Home Assistant app repository"
    assert repository["url"] == "https://github.com/omgapuppy/esbn-to-mqtt"


def test_app_metadata() -> None:
    config = load_yaml(ROOT / "esbn-to-mqtt" / "config.yaml")

    assert config["name"] == "esbn-to-mqtt"
    assert config["version"] == "0.5.2"
    assert config["slug"] == "esbn_to_mqtt"
    assert config["stage"] == "stable"
    assert config["options"]["mqtt_host"] == "core-mosquitto"
    assert config["options"]["mqtt_port"] == 1883
    assert config["options"]["poll_interval_hours"] == 6
    assert config["options"]["captcha_solver"] == "disabled"
    assert "two_captcha_api_key" not in config["options"]
    assert config["options"]["two_captcha_timeout_seconds"] == 120
    assert config["options"]["max_captcha_solves_per_day"] == 4
    assert config["schema"]["max_captcha_solves_per_day"] == "int(0,4)?"
    assert config["options"]["tariff_enabled"] is False
    assert config["homeassistant_api"] is True
    assert config["options"]["hourly_statistics_enabled"] is False
    assert config["schema"]["hourly_statistics_enabled"] == "bool?"
    assert config["options"]["tariff_currency"] == "EUR"
    assert config["options"]["tariff_day_rate_eur_per_kwh"] == 0.0
    assert config["schema"]["tariff_enabled"] == "bool"
    assert config["schema"]["tariff_day_rate_eur_per_kwh"] == "float(0,)"
    assert config["schema"]["tariff_currency"] == "match(^[A-Za-z]{3}$)"
    assert config["schema"]["esbn_password"] == "password"
    assert config["schema"]["mqtt_password"] == "password"
    assert config["schema"]["two_captcha_api_key"] == "password?"
    assert config["schema"]["captcha_solver"] == "list(disabled|2captcha)"
    assert config["schema"]["mqtt_host"] == "str"
    assert config["schema"]["mqtt_port"] == "port"
    assert "mqtt:need" in config["services"]
    assert config["image"] == "ghcr.io/omgapuppy/esbn-to-mqtt"
    assert config["options"]["log_level"] == "info"
    assert config["schema"]["log_level"] == "list(trace|debug|info|notice|warning|error|fatal)"


def test_release_version_metadata_stays_in_sync() -> None:
    config = load_yaml(ROOT / "esbn-to-mqtt" / "config.yaml")
    with (ROOT / "pyproject.toml").open("rb") as handle:
        project = tomllib.load(handle)["project"]
    dockerfile = (ROOT / "esbn-to-mqtt" / "Dockerfile").read_text(encoding="utf-8")

    assert config["version"] == "0.5.2"
    assert project["version"] == config["version"]
    assert __version__ == config["version"]
    assert f"ARG BUILD_VERSION={config['version']}" in dockerfile


def test_app_presentation_assets() -> None:
    assert png_dimensions(ROOT / "esbn-to-mqtt" / "icon.png") == (128, 128)
    assert png_dimensions(ROOT / "esbn-to-mqtt" / "logo.png") == (250, 100)


def test_app_build_metadata() -> None:
    build = load_yaml(ROOT / "esbn-to-mqtt" / "build.yaml")

    assert build["build_from"] == {
        "aarch64": "ghcr.io/home-assistant/base:3.24",
        "amd64": "ghcr.io/home-assistant/base:3.24",
    }


def test_ci_workflow_metadata() -> None:
    workflow = load_yaml_as_strings(ROOT / ".github" / "workflows" / "ci.yml")
    test_job = workflow["jobs"]["test"]

    assert workflow["name"] == "CI"
    assert "pull_request" in workflow["on"]
    assert workflow["on"]["push"]["branches"] == ["codex/**", "feature/**", "fix/**"]
    assert test_job["strategy"]["matrix"]["python-version"] == ["3.12", "3.14"]


def test_release_workflow_metadata() -> None:
    workflow = load_yaml_as_strings(ROOT / ".github" / "workflows" / "release.yml")
    publish_job = workflow["jobs"]["publish"]
    workflow_text = (ROOT / ".github" / "workflows" / "release.yml").read_text(
        encoding="utf-8"
    )

    assert workflow["name"] == "Release"
    assert workflow["on"]["pull_request"]["types"] == ["closed"]
    assert workflow["permissions"] == {"contents": "write", "packages": "write"}
    assert "github.event.pull_request.merged == true" in publish_job["if"]
    assert "contains(github.event.pull_request.labels.*.name, 'release')" in publish_job["if"]
    assert "version:" in workflow_text
    assert "amd64-${{ env.IMAGE_NAME }}:${{ steps.version.outputs.version }}" in workflow_text
    assert "aarch64-${{ env.IMAGE_NAME }}:${{ steps.version.outputs.version }}" in workflow_text
    assert "${{ env.IMAGE_NAME }}:${{ steps.version.outputs.version }}" in workflow_text
    assert "docker buildx imagetools create" in workflow_text
    assert "gh release create" in workflow_text
    assert "--generate-notes" in workflow_text
