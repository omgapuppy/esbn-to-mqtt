from __future__ import annotations

import json
import sys
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import pytest
from esbn_to_mqtt import main
from esbn_to_mqtt.esbn import EsbnChallengeError, EsbnError
from esbn_to_mqtt.hdf import HdfParseError
from esbn_to_mqtt.models import AppConfig, CaptchaConfig, EsbnCredentials, MqttConfig, TariffConfig
from esbn_to_mqtt.mqtt import MqttMessage, MqttPublishError, build_availability_message
from esbn_to_mqtt.state import AccumulatorState
from esbn_to_mqtt.statistics import StatisticsError


def app_config() -> AppConfig:
    return AppConfig(
        esbn=EsbnCredentials(
            username="esbn-user",
            password="esbn-pass",
            mprn="10000000000",
        ),
        mqtt=MqttConfig(
            host="core-mosquitto",
            port=1883,
            username="mqtt-user",
            password="mqtt-pass",
            discovery_prefix="homeassistant",
            topic_prefix="esbn_to_mqtt",
        ),
        poll_interval_hours=6,
        log_level="info",
    )


class SuccessfulConnectionPublisher:
    def __init__(self, mqtt_config: MqttConfig) -> None:
        self.mqtt_config = mqtt_config

    def check_connection(self) -> None:
        return

    def publish_messages(self, messages: list[MqttMessage]) -> None:
        return


@pytest.mark.parametrize("hourly_statistics_enabled", [False, True])
def test_run_once_publishes_derived_metrics_and_diagnostics(
    hourly_statistics_enabled: bool,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    config = replace(
        app_config(),
        hourly_statistics_enabled=hourly_statistics_enabled,
        tariff=TariffConfig(
            enabled=True,
            day_rate=0.30,
            night_rate=0.15,
            peak_rate=0.45,
            currency="EUR",
        ),
    )
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def check_connection(self) -> None:
            return

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    class FakeEsbnClient:
        last_auth_path = "login+captcha"
        captcha_used = True

        def __init__(self, *args: object, **kwargs: object) -> None:
            return

        def download_30_min_kwh_hdf(self) -> str:
            return (
                "Read Date and End Time,Import kWh,Export kWh\n"
                "2026-05-16 19:00,0.250,0.050\n"
                "2026-05-16 19:30,0.750,0.200\n"
            )

        def close(self) -> None:
            return

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main, "EsbnClient", FakeEsbnClient)
    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 16, 20, 0, tzinfo=UTC)),
    )

    def recorder_unavailable(*args: object) -> None:
        assert published_messages
        assert (tmp_path / "state.json").is_file()
        raise StatisticsError("Recorder unavailable")

    sync = Mock(side_effect=recorder_unavailable)
    monkeypatch.setattr(main, "sync_hourly_import", sync)

    with caplog.at_level("INFO"):
        main.run_once(tmp_path / "options.json", tmp_path)

    if hourly_statistics_enabled:
        sync.assert_called_once()
        assert sync.call_args.args[1] == config.mprn
        assert "Hourly statistics import skipped: Recorder unavailable" in caplog.text
    else:
        sync.assert_not_called()

    state_message = next(
        message
        for message in published_messages[0]
        if message.topic.endswith("/state")
    )
    assert state_message.payload["latest_import_interval_kwh"] == 0.75
    assert state_message.payload["latest_export_interval_kwh"] == 0.2
    # 18:30-19:00 Irish local falls in the 17:00-19:00 peak band, 19:00-19:30 does not.
    assert state_message.payload["import_cost_total"] == 0.3375
    assert state_message.payload["today_import_cost"] == 0.3375
    assert state_message.payload["current_month_import_cost"] == 0.3375
    assert state_message.payload["current_tariff"] == "day"
    assert state_message.payload["current_tariff_rate"] == 0.30
    assert state_message.payload["tariff_currency"] == "EUR"
    assert state_message.payload["today_import_kwh"] == 1.0
    assert state_message.payload["current_month_import_kwh"] == 1.0
    assert state_message.payload["data_lag_hours"] == 2.0
    assert state_message.payload["hdf_rows_parsed"] == 2
    assert state_message.payload["new_interval_values_processed"] == 4
    assert state_message.payload["hdf_export_stuck"] is False
    assert state_message.payload["hdf_export_stuck_polls"] == 0
    assert state_message.payload["captcha_used"] is True
    assert state_message.payload["auth_path"] == "login+captcha"
    assert (
        "ESBN HDF poll result: rows=2 latest_interval_start=2026-05-16T18:00:00+00:00 "
        "data_lag_hours=2.0 new_interval_values_processed=4 hdf_export_stuck=False "
        "hdf_export_stuck_polls=0 auth_path=login+captcha captcha_used=True"
    ) in caplog.text


@pytest.mark.parametrize("first_failure", [None, "download", "backup", "publish"])
def test_run_once_migrates_existing_state_and_retries_safely(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, first_failure: str | None,
) -> None:
    config = replace(
        app_config(),
        tariff=TariffConfig(enabled=True, day_rate=0.3, night_rate=0.1, peak_rate=0.5),
    )
    state_path = tmp_path / "state.json"
    original = json.dumps({
        "import_total_kwh": 101.0,
        "export_total_kwh": 50.1,
        "import_cost_total": 25.3,
        "last_interval_start": "2026-05-16T18:30:00+00:00",
        "last_hdf_latest_interval_start": "2026-05-16T18:30:00+00:00",
        "last_hdf_row_count": 1,
        "processed_intervals": [
            "2026-05-16T18:30:00+00:00:import", "2026-05-16T18:30:00+00:00:export",
        ],
        "processed_interval_values": {
            "2026-05-16T18:30:00+00:00:import": 1.0,
            "2026-05-16T18:30:00+00:00:export": 0.1,
        },
        "processed_cost_intervals": ["2026-05-16T18:30:00+00:00:import_cost"],
        "processed_cost_interval_values": {"2026-05-16T18:30:00+00:00:import_cost": 0.3},
    })
    state_path.write_text(original)
    backup_path = tmp_path / "state.json.before-local-time"
    published: list[MqttMessage] = []
    failure = first_failure

    class FakePublisher(SuccessfulConnectionPublisher):
        def publish_messages(self, messages: list[MqttMessage]) -> None:
            if failure == "publish":
                raise MqttPublishError("publish failed")
            published.extend(messages)

    class FakeEsbnClient:
        last_auth_path = "cookies"
        captcha_used = False

        def __init__(self, *args: object, **kwargs: object) -> None:
            pass

        def download_30_min_kwh_hdf(self) -> str:
            if failure == "download":
                raise EsbnError("download failed")
            return "Read Date and End Time,Import kWh,Export kWh\n2026-05-16 19:00,1.0,0.1\n"

        def close(self) -> None:
            pass

    backup = main.backup_legacy_state

    def failing_backup(path: Path) -> Path:
        if failure == "backup":
            raise OSError("backup failed")
        return backup(path)

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main, "EsbnClient", FakeEsbnClient)
    monkeypatch.setattr(main, "backup_legacy_state", failing_backup)
    if first_failure is not None:
        with pytest.raises((EsbnError, main.RuntimeStateError, MqttPublishError)):
            main.run_once(tmp_path / "options.json", tmp_path)
        assert published == []
        if first_failure in ("download", "backup"):
            assert state_path.read_text() == original
            assert not backup_path.exists()
        else:
            assert json.loads(state_path.read_text())["hdf_timestamp_version"] == 2
            assert backup_path.read_text() == original
        failure = None

    main.run_once(tmp_path / "options.json", tmp_path)
    first_state = state_path.read_text()
    main.run_once(tmp_path / "options.json", tmp_path)

    assert state_path.read_text() == first_state
    assert backup_path.read_text() == original
    assert json.loads(first_state)["hdf_timestamp_version"] == 2
    state_messages = [message.payload for message in published if message.topic.endswith("/state")]
    assert len(state_messages) == 2
    for payload in state_messages:
        assert payload["import_total_kwh"] == 101.0
        assert payload["export_total_kwh"] == 50.1
        assert payload["import_cost_total"] == 25.5
        assert payload["latest_esbn_interval_start"] == "2026-05-16T17:30:00+00:00"
        assert payload["new_interval_values_processed"] == 0


def test_run_once_warns_and_publishes_stuck_export_when_row_count_drops_without_new_latest(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    config = app_config()
    latest_interval = datetime(2026, 5, 24, 12, 30, tzinfo=UTC)
    AccumulatorState(
        import_total_kwh=3.0,
        export_total_kwh=None,
        last_interval_start=latest_interval,
        processed_intervals=frozenset({f"{latest_interval.isoformat()}:import"}),
        last_hdf_row_count=3,
        last_hdf_latest_interval_start=latest_interval,
        hdf_export_stuck_polls=1,
    ).save(tmp_path / "state.json")
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def check_connection(self) -> None:
            return

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    class FakeEsbnClient:
        last_auth_path = "login"
        captcha_used = False

        def __init__(self, *args: object, **kwargs: object) -> None:
            return

        def download_30_min_kwh_hdf(self) -> str:
            return (
                "Read Date and End Time,Import kWh\n"
                "2026-05-24 14:00,1.000\n"
                "2026-05-24 14:00,1.000\n"
            )

        def close(self) -> None:
            return

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main, "EsbnClient", FakeEsbnClient)
    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 28, 18, 30, tzinfo=UTC)),
    )

    with caplog.at_level("WARNING"):
        main.run_once(tmp_path / "options.json", tmp_path)

    state_message = next(
        message
        for message in published_messages[0]
        if message.topic.endswith("/state")
    )
    assert state_message.payload["hdf_export_stuck"] is True
    assert state_message.payload["hdf_export_stuck_polls"] == 2
    assert "ESBN HDF export appears stuck" in caplog.text
    assert "latest_interval_start=2026-05-24T12:30:00+00:00" in caplog.text


def test_main_once_swallows_mqtt_publish_error_and_redacts_logs(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    tmp_path: Path,
) -> None:
    config = app_config()
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    monkeypatch.setattr(sys, "argv", ["prog", "--once", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(main, "run_once", Mock(side_effect=MqttPublishError(
        "failed for mqtt-user mqtt-pass 10000000000"
    )))
    load_options_file = Mock(return_value=config)
    monkeypatch.setattr(main, "load_options_file", load_options_file)
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main.time, "sleep", Mock())

    with caplog.at_level("ERROR"):
        main.main()

    assert load_options_file.called
    assert published_messages == [
        [build_availability_message(config.mqtt, config.mprn, online=False)]
    ]
    assert "mqtt-user" not in caplog.text
    assert "mqtt-pass" not in caplog.text
    assert "10000000000" not in caplog.text
    assert "[REDACTED]" in caplog.text


@pytest.mark.parametrize("error", [EsbnError("boom"), MqttPublishError("boom")])
def test_main_publishes_offline_availability_after_runtime_error_without_cached_state(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    tmp_path: Path,
) -> None:
    config = app_config()
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    monkeypatch.setattr(sys, "argv", ["prog", "--once", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(main, "run_once", Mock(side_effect=error))
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main.time, "sleep", Mock())

    main.main()

    assert len(published_messages) == 1
    assert published_messages[0] == [
        build_availability_message(config.mqtt, config.mprn, online=False)
    ]


@pytest.mark.parametrize(
    "error",
    [
        EsbnError("boom"),
        HdfParseError("bad csv with esbn-user esbn-pass 10000000000"),
        MqttPublishError("boom"),
    ],
)
def test_main_keeps_cached_state_available_after_transient_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = app_config()
    AccumulatorState(
        import_total_kwh=1.23,
        export_total_kwh=None,
        last_interval_start=datetime(2026, 5, 13, 0, 0, tzinfo=UTC),
        processed_intervals=frozenset({"2026-05-13T00:00:00+00:00:import"}),
    ).save(tmp_path / "state.json")
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    monkeypatch.setattr(sys, "argv", ["prog", "--once", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(main, "run_once", Mock(side_effect=error))
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main.time, "sleep", Mock())

    with caplog.at_level("WARNING"):
        main.main()

    assert published_messages == []
    assert "keeping last known MQTT state available" in caplog.text
    assert "esbn-user" not in caplog.text
    assert "esbn-pass" not in caplog.text
    assert "10000000000" not in caplog.text


def test_main_uses_bounded_backoff_after_transient_runtime_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = app_config()
    sleep = Mock(side_effect=KeyboardInterrupt)

    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setattr(main, "run_once", Mock(side_effect=EsbnError("boom")))
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "_publish_offline_if_no_cached_state", Mock())
    monkeypatch.setattr(main.time, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        main.main()

    sleep.assert_called_once_with(main.ERROR_RETRY_BACKOFF_SECONDS)


def test_main_logs_successful_poll_before_sleeping(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = app_config()
    sleep = Mock(side_effect=KeyboardInterrupt)

    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setattr(main, "run_once", Mock(return_value=config))
    monkeypatch.setattr(main.time, "sleep", sleep)

    with caplog.at_level("INFO"), pytest.raises(KeyboardInterrupt):
        main.main()

    assert "polling cycle completed; sleeping for 21600 seconds" in caplog.text
    sleep.assert_called_once_with(config.poll_interval_seconds)


def test_main_uses_poll_interval_backoff_after_esbn_challenge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = app_config()
    sleep = Mock(side_effect=KeyboardInterrupt)

    monkeypatch.setattr(sys, "argv", ["prog", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(
        main,
        "run_once",
        Mock(side_effect=EsbnChallengeError("ESBN sign in challenge detected")),
    )
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "_publish_offline_if_no_cached_state", Mock())
    monkeypatch.setattr(main.time, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        main.main()

    sleep.assert_called_once_with(config.poll_interval_seconds)


def test_run_once_refuses_login_during_challenge_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = app_config()
    (tmp_path / "esbn-challenge.json").write_text(
        '{"challenged_at": "2026-05-14T14:00:00+00:00"}',
        encoding="utf-8",
    )
    esbn_client = Mock()

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", SuccessfulConnectionPublisher)
    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 14, 15, 0, tzinfo=UTC)),
    )
    monkeypatch.setattr(main, "EsbnClient", esbn_client)

    with pytest.raises(EsbnChallengeError, match="browser verification"):
        main.run_once(tmp_path / "options.json", tmp_path)

    esbn_client.assert_not_called()


def test_challenge_cooldown_is_honored_when_captcha_solver_is_enabled(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = replace(
        app_config(),
        captcha=CaptchaConfig(solver="2captcha", two_captcha_api_key="captcha-key"),
    )
    challenge_path = tmp_path / "esbn-challenge.json"
    challenge_path.write_text(
        '{"challenged_at": "2026-05-14T14:00:00+00:00"}',
        encoding="utf-8",
    )

    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 14, 15, 0, tzinfo=UTC)),
    )

    with pytest.raises(EsbnChallengeError, match="browser verification"):
        main._raise_if_challenge_cooldown_active(config, tmp_path)

    assert challenge_path.exists()


def test_run_once_checks_mqtt_before_esbn_challenge_cooldown(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = app_config()
    (tmp_path / "esbn-challenge.json").write_text(
        '{"challenged_at": "2026-05-14T14:00:00+00:00"}',
        encoding="utf-8",
    )
    connection_check = Mock()
    esbn_client = Mock()

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def check_connection(self) -> None:
            connection_check()

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 14, 15, 0, tzinfo=UTC)),
    )
    monkeypatch.setattr(main, "EsbnClient", esbn_client)

    with caplog.at_level("INFO"), pytest.raises(EsbnChallengeError):
        main.run_once(tmp_path / "options.json", tmp_path)

    connection_check.assert_called_once_with()
    esbn_client.assert_not_called()
    assert "MQTT connection check succeeded" in caplog.text


def test_run_once_stops_before_esbn_when_mqtt_connection_check_fails(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = app_config()
    esbn_client = Mock()

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def check_connection(self) -> None:
            raise MqttPublishError("Failed to connect to MQTT broker core-mosquitto:1883")

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main, "EsbnClient", esbn_client)

    with caplog.at_level("ERROR"), pytest.raises(MqttPublishError):
        main.run_once(tmp_path / "options.json", tmp_path)

    esbn_client.assert_not_called()
    assert "MQTT connection check failed" in caplog.text


def test_main_records_challenge_cooldown_after_esbn_challenge(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = app_config()

    monkeypatch.setattr(sys, "argv", ["prog", "--once", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(
        main,
        "run_once",
        Mock(side_effect=EsbnChallengeError(
            "ESBN requested browser verification; automated login paused until next poll"
        )),
    )
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "_publish_offline_if_no_cached_state", Mock())
    monkeypatch.setattr(
        main,
        "_utc_now",
        Mock(return_value=datetime(2026, 5, 14, 15, 0, tzinfo=UTC)),
    )

    with caplog.at_level("ERROR"):
        main.main()

    assert (tmp_path / "esbn-challenge.json").read_text(encoding="utf-8") == (
        '{"challenged_at": "2026-05-14T15:00:00+00:00"}'
    )
    assert "ESBN requested browser verification" in caplog.text


def test_run_once_raises_runtime_state_error_for_malformed_cached_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options_path = tmp_path / "options.json"
    state_path = tmp_path / "state.json"
    state_path.write_text("{bad json", encoding="utf-8")

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=app_config()))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", SuccessfulConnectionPublisher)

    with pytest.raises(main.RuntimeStateError, match="cached accumulator state"):
        main.run_once(options_path, tmp_path)


def test_run_once_raises_runtime_state_error_for_structurally_invalid_cached_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options_path = tmp_path / "options.json"
    state_path = tmp_path / "state.json"
    state_path.write_text('{"import_total_kwh": []}', encoding="utf-8")

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=app_config()))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", SuccessfulConnectionPublisher)

    with pytest.raises(main.RuntimeStateError, match="cached accumulator state"):
        main.run_once(options_path, tmp_path)


def test_run_once_rejects_existing_empty_cached_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    options_path = tmp_path / "options.json"
    state_path = tmp_path / "state.json"
    state_path.write_text("{}", encoding="utf-8")

    monkeypatch.setattr(main, "load_options_file", Mock(return_value=app_config()))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", SuccessfulConnectionPublisher)

    with pytest.raises(main.RuntimeStateError, match="cached accumulator state"):
        main.run_once(options_path, tmp_path)


def test_main_publishes_offline_after_malformed_cached_state(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    config = app_config()
    published_messages: list[list[MqttMessage]] = []

    class FakePublisher:
        def __init__(self, mqtt_config: MqttConfig) -> None:
            self.mqtt_config = mqtt_config

        def publish_messages(self, messages: list[MqttMessage]) -> None:
            published_messages.append(messages)

    monkeypatch.setattr(sys, "argv", ["prog", "--once", "--data-dir", str(tmp_path)])
    monkeypatch.setattr(
        main,
        "run_once",
        Mock(side_effect=main.RuntimeStateError("cached accumulator state could not be loaded")),
    )
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "MqttPublisher", FakePublisher)
    monkeypatch.setattr(main.time, "sleep", Mock())

    main.main()

    assert published_messages == [
        [build_availability_message(config.mqtt, config.mprn, online=False)]
    ]


def test_main_exponentially_backs_off_until_poll_succeeds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = replace(app_config(), poll_interval_hours=1)
    failure = EsbnError("download failed")
    sleep = Mock(side_effect=[None] * 6 + [KeyboardInterrupt])
    monkeypatch.setattr(sys, "argv", ["prog"])
    monkeypatch.setattr(main, "run_once", Mock(side_effect=[failure] * 5 + [config, failure]))
    monkeypatch.setattr(main, "load_options_file", Mock(return_value=config))
    monkeypatch.setattr(main, "configure_logging", Mock())
    monkeypatch.setattr(main, "_publish_offline_if_no_cached_state", Mock())
    monkeypatch.setattr(main.time, "sleep", sleep)

    with pytest.raises(KeyboardInterrupt):
        main.main()

    assert [call.args[0] for call in sleep.call_args_list] == [
        900, 1800, 3600, 3600, 3600, 3600, 900,
    ]
