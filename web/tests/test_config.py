"""Deployment configuration defaults and environment overrides."""

import sys

import pytest
from warpbuster_web import __main__ as web_cli
from warpbuster_web.config import DEMMode, OSMMode, WebConfig

LIMIT_ENVIRONMENT = {
    "WARPBUSTER_WEB_MAX_JOBS": "1200",
    "WARPBUSTER_WEB_MAX_OWNER_JOBS": "125",
    "WARPBUSTER_WEB_MAX_PENDING_JOBS": "60",
}


def test_zip_limit_defaults_and_environment(monkeypatch):
    monkeypatch.delenv("WARPBUSTER_WEB_ZIP_MAX_ENTRIES", raising=False)
    monkeypatch.delenv("WARPBUSTER_WEB_ZIP_MAX_DIRECTORY_BYTES", raising=False)
    config = WebConfig.from_environment()
    assert config.zip_max_entries == 128
    assert config.zip_max_directory_bytes == 256 * 1024
    monkeypatch.setenv("WARPBUSTER_WEB_ZIP_MAX_ENTRIES", "32")
    monkeypatch.setenv("WARPBUSTER_WEB_ZIP_MAX_DIRECTORY_BYTES", "8192")
    config = WebConfig.from_environment()
    assert config.zip_max_entries == 32
    assert config.zip_max_directory_bytes == 8192
    assert "WARPBUSTER_WEB_ZIP_MAX_ENTRIES" not in config.processor_environment()


@pytest.mark.parametrize("field", ["zip_max_entries", "zip_max_directory_bytes"])
@pytest.mark.parametrize("value", [0, -1, True, 1.5, float("inf")])
def test_invalid_zip_limits_rejected(field, value):
    with pytest.raises(ValueError, match=field):
        WebConfig(**{field: value})


@pytest.mark.parametrize("name", ["ZIP_MAX_ENTRIES", "ZIP_MAX_DIRECTORY_BYTES"])
@pytest.mark.parametrize("value", ["", "0", "-1", "1.5", "inf", "invalid"])
def test_invalid_zip_environment_rejected(monkeypatch, name, value):
    monkeypatch.setenv("WARPBUSTER_WEB_" + name, value)
    with pytest.raises(ValueError, match=name):
        WebConfig.from_environment()


@pytest.mark.parametrize(
    "origin", ["http://[::1]:8000", "https://[2001:db8::1]", "https://[::ffff:127.0.0.1]"]
)
def test_ipv6_public_origin_stops_startup(monkeypatch, origin):
    monkeypatch.setenv("WARPBUSTER_WEB_ORIGIN", origin)

    with pytest.raises(ValueError, match="IPv6 is unsupported"):
        WebConfig.from_environment()


@pytest.mark.parametrize("host", ["::", "::1", "[::1]", "::ffff:127.0.0.1"])
def test_web_cli_rejects_ipv6_bind(monkeypatch, capsys, host):
    monkeypatch.setattr(sys, "argv", ["warpbuster_web", "--host", host])
    monkeypatch.setattr(web_cli.os, "umask", lambda mask: None)
    monkeypatch.setattr(web_cli, "create_app", lambda: pytest.fail("invalid bind started the app"))

    with pytest.raises(SystemExit) as error:
        web_cli.main()

    assert error.value.code == 2
    assert "--host must be an IPv4 address or localhost" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("host", "expected"),
    [("127.0.0.1", "127.0.0.1"), ("0.0.0.0", "0.0.0.0"), ("localhost", "127.0.0.1")],
)
def test_web_cli_binds_only_ipv4(monkeypatch, host, expected):
    monkeypatch.setattr(sys, "argv", ["warpbuster_web", "--host", host])
    monkeypatch.setattr(web_cli.os, "umask", lambda mask: None)
    monkeypatch.setattr(web_cli, "create_app", lambda: None)

    bind_hosts = []
    monkeypatch.setattr(
        web_cli.uvicorn, "run", lambda app, *, host, **kwargs: bind_hosts.append(host)
    )
    web_cli.main()
    assert bind_hosts == [expected]


def test_capacity_defaults_match_public_deployment_policy(monkeypatch):
    for name in LIMIT_ENVIRONMENT:
        monkeypatch.delenv(name, raising=False)

    config = WebConfig.from_environment()

    assert config.max_jobs == 1_000
    assert config.max_owner_jobs == 100
    assert config.max_pending_jobs == 50
    assert config.process_timeout_seconds == 600
    assert config.osm_mode is OSMMode.AUTO
    assert config.approximate_osm is True
    assert config.dem_mode is DEMMode.AUTO
    assert config.complete_missing_altitude is True
    assert config.osm_total_timeout_seconds == 360
    assert config.publish_reserve_seconds == 60
    assert config.osm_maximum_cells == 64
    assert config.osm_maximum_area_km2 == 1_000.0


def test_maps_overpass_can_be_configured_separately(monkeypatch):
    maps_endpoint = "https://maps-overpass.example.test/api/interpreter"
    fit_endpoint = "https://fit-overpass.example.test/api/interpreter"
    monkeypatch.setenv("WARPBUSTER_WEB_MAPS_OVERPASS_URL", maps_endpoint)
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_OVERPASS_URL", fit_endpoint)
    config = WebConfig.from_environment()
    assert config.maps_overpass_url == maps_endpoint
    assert config.osm_overpass_url == fit_endpoint
    assert "WARPBUSTER_WEB_MAPS_OVERPASS_URL" not in config.processor_environment()


def test_maps_basemap_follows_daily_builds_unless_pinned(monkeypatch):
    key = "WARPBUSTER_WEB_MAPS_BASEMAP_URL"
    monkeypatch.delenv(key, raising=False)
    assert WebConfig.from_environment().maps_basemap_url is None
    endpoint = "https://maps.example.test/versioned.pmtiles"
    monkeypatch.setenv(key, endpoint)
    assert WebConfig.from_environment().maps_basemap_url == endpoint


@pytest.mark.parametrize("endpoint", ["http://osm.test/api", "https://osm.test/api?key=value"])
def test_maps_overpass_rejects_unsafe_urls(endpoint):
    with pytest.raises(ValueError, match="maps_overpass_url"):
        WebConfig(maps_overpass_url=endpoint)


def test_capacity_limits_can_be_overridden_from_environment(monkeypatch):
    for name, value in LIMIT_ENVIRONMENT.items():
        monkeypatch.setenv(name, value)

    config = WebConfig.from_environment()

    assert config.max_jobs == 1_200
    assert config.max_owner_jobs == 125
    assert config.max_pending_jobs == 60


@pytest.mark.parametrize("value", ["", "zero", "0", "-1", "1.5"])
@pytest.mark.parametrize("name", LIMIT_ENVIRONMENT)
def test_invalid_environment_capacity_limit_stops_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)

    with pytest.raises(ValueError, match=rf"^{name} must be a positive integer$"):
        WebConfig.from_environment()


def test_osm_operator_mode_and_limits_are_environment_controlled(monkeypatch):
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_MODE", "offline")
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_MAXIMUM_CELLS", "12")
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_MAXIMUM_AREA_KM2", "42.5")
    config = WebConfig.from_environment()
    assert config.osm_mode is OSMMode.OFFLINE
    assert config.dem_mode is DEMMode.OFFLINE
    assert config.osm_maximum_cells == 12
    assert config.osm_maximum_area_km2 == 42.5


def test_disabling_approximate_or_dem_derives_safe_defaults(monkeypatch):
    monkeypatch.setenv("WARPBUSTER_WEB_APPROXIMATE_OSM", "false")
    config = WebConfig.from_environment()
    assert not config.approximate_osm
    assert config.dem_mode is DEMMode.DISABLED
    assert not config.complete_missing_altitude

    monkeypatch.setenv("WARPBUSTER_WEB_APPROXIMATE_OSM", "true")
    monkeypatch.setenv("WARPBUSTER_WEB_DEM_MODE", "disabled")
    config = WebConfig.from_environment()
    assert config.approximate_osm
    assert not config.complete_missing_altitude


def test_disabling_osm_disables_entire_optional_chain(monkeypatch):
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_MODE", "disabled")
    config = WebConfig.from_environment()
    assert not config.approximate_osm
    assert config.dem_mode is DEMMode.DISABLED
    assert not config.complete_missing_altitude


@pytest.mark.parametrize("value", ["", "enabled", "AUTO"])
def test_invalid_osm_mode_stops_startup(monkeypatch, value):
    monkeypatch.setenv("WARPBUSTER_WEB_OSM_MODE", value)
    with pytest.raises(ValueError):
        WebConfig.from_environment()


def test_processor_environment_preserves_operator_osm_policy(monkeypatch, tmp_path):
    expected = WebConfig(
        data_dir=tmp_path / "private",
        osm_mode=OSMMode.OFFLINE,
        osm_maximum_cells=17,
        osm_maximum_area_km2=81.5,
        osm_child_cpu_seconds=123,
    )
    for name, value in expected.processor_environment().items():
        monkeypatch.setenv(name, value)
    actual = WebConfig.from_environment()
    assert actual.data_dir == expected.data_dir
    assert actual.osm_mode is OSMMode.OFFLINE
    assert actual.osm_maximum_cells == 17
    assert actual.osm_maximum_area_km2 == 81.5
    assert actual.osm_child_cpu_seconds == 123


def test_approximate_dem_settings_round_trip_to_worker(monkeypatch, tmp_path):
    expected = WebConfig(
        data_dir=tmp_path / "private",
        approximate_osm=True,
        dem_mode=DEMMode.OFFLINE,
        dem_snapshot_id="sha256:" + "a" * 64,
        dem_timeout_seconds=17,
        complete_missing_altitude=True,
    )
    for name, value in expected.processor_environment().items():
        monkeypatch.setenv(name, value)
    actual = WebConfig.from_environment()
    assert actual.pipeline_config().approximate_osm
    assert actual.dem_mode is DEMMode.OFFLINE
    assert actual.dem_snapshot_id == expected.dem_snapshot_id
    assert actual.dem_timeout_seconds == 17
    assert actual.complete_missing_altitude


def test_web_refuses_global_fit_altitude_datum():
    with pytest.raises(ValueError, match="web cannot assert FIT altitude datum"):
        WebConfig(
            approximate_osm=True,
            dem_mode=DEMMode.OFFLINE,
            complete_missing_altitude=True,
            fit_altitude_datum="WGS84/EGM96 geoid",
        )


@pytest.mark.parametrize("value", ["", "enabled", "2"])
def test_invalid_approximate_switch_fails_startup(monkeypatch, value):
    monkeypatch.setenv("WARPBUSTER_WEB_APPROXIMATE_OSM", value)
    with pytest.raises(ValueError, match="WARPBUSTER_WEB_APPROXIMATE_OSM must be boolean"):
        WebConfig.from_environment()


COVERAGE_ENVIRONMENT = {
    "minimum_observed_gps_coverage_percent": "WARPBUSTER_WEB_MINIMUM_OBSERVED_GPS_COVERAGE_PERCENT",
    "maximum_observed_gps_interval_seconds": "WARPBUSTER_WEB_MAXIMUM_OBSERVED_GPS_INTERVAL_SECONDS",
}


def test_coverage_defaults_match_core(monkeypatch):
    for name in COVERAGE_ENVIRONMENT.values():
        monkeypatch.delenv(name, raising=False)
    config = WebConfig.from_environment()
    assert config.minimum_observed_gps_coverage_percent == 51.0
    assert config.maximum_observed_gps_interval_seconds == 30.0


@pytest.mark.parametrize("name", COVERAGE_ENVIRONMENT.values())
@pytest.mark.parametrize("value", ["", "zero", "0", "-1", "nan", "inf", "-inf"])
def test_invalid_coverage_environment_fails_startup(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError):
        WebConfig.from_environment()


def test_coverage_threshold_above_one_hundred_fails_startup(monkeypatch):
    monkeypatch.setenv(COVERAGE_ENVIRONMENT["minimum_observed_gps_coverage_percent"], "100.1")
    with pytest.raises(ValueError, match="minimum_observed_gps_coverage_percent"):
        WebConfig.from_environment()


def test_coverage_configuration_round_trips_to_worker_and_core(monkeypatch):
    expected = WebConfig(
        minimum_observed_gps_coverage_percent=72.5,
        maximum_observed_gps_interval_seconds=12.5,
    )
    for name, value in expected.processor_environment().items():
        monkeypatch.setenv(name, value)
    actual = WebConfig.from_environment()
    for field in COVERAGE_ENVIRONMENT:
        assert getattr(actual, field) == getattr(expected, field)
        assert getattr(actual.pipeline_config(), field) == getattr(expected, field)


@pytest.mark.parametrize("value", [None, "", "   ", "12345678", " 87654321 "])
def test_metrika_environment(monkeypatch, value):
    monkeypatch.delenv("YANDEX_METRIKA_ID", raising=False)
    if value is not None:
        monkeypatch.setenv("YANDEX_METRIKA_ID", value)
    config = WebConfig.from_environment()
    assert config.yandex_metrika_id == (value or "").strip()
    assert "YANDEX_METRIKA_ID" not in config.processor_environment()


@pytest.mark.parametrize(
    "value", ["0", "-1", "1.5", "abc", "１２３", "9007199254740992", '"><script>']
)
def test_invalid_metrika_id_rejected(monkeypatch, value):
    monkeypatch.setenv("YANDEX_METRIKA_ID", value)
    with pytest.raises(ValueError, match="YANDEX_METRIKA_ID"):
        WebConfig.from_environment()
