"""Tests for Iotawatt.update() against a mocked device."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import httpx
import pytest
import respx

from iotawattpy.iotawatt import Iotawatt

if TYPE_CHECKING:
    from collections.abc import AsyncIterator

HOST = "192.0.2.1"

STATUS_WIFI = {"wifi": {"mac": "de:ad:be:ef:00:01"}}
STATUS_INPUTS_OUTPUTS = {
    "inputs": [{"channel": 0, "Watts": "123"}],
    "outputs": [],
}
STATUS_DATALOGS = {
    "datalogs": [
        {"id": "Current", "firstkey": 1750000000, "lastkey": 1751000000},
        {"id": "History", "firstkey": 1600000000, "lastkey": 1751000000},
    ]
}
SHOW_SERIES = {"series": [{"name": "Main", "unit": "Watts"}]}

CURRENT_RESULT = [[123.4]]
INTEGRATED_RESULT: list[list[str | float]] = [["2024-09-02T00:00:00", 4567]]
LIFETIME_RESULT: list[list[str | float]] = [["2020-09-13T14:26:40", 12345678.912]]

STATUS_INPUTS_OUTPUTS_REACTIVE = {
    "inputs": [{"channel": 0, "Watts": "123"}],
    "outputs": [{"name": "reactive", "units": "VARh"}],
}
SHOW_SERIES_REACTIVE = {
    "series": [
        {"name": "Main", "unit": "Watts"},
        {"name": "reactive", "unit": "VARh"},
    ]
}
CURRENT_RESULT_REACTIVE = [[123.4, 55.5]]
LIFETIME_RESULT_REACTIVE: list[list[str | float]] = [
    ["2020-09-13T14:26:40", 12345678.912, 4321.5]
]


@pytest.fixture
async def websession() -> AsyncIterator[httpx.AsyncClient]:
    async with httpx.AsyncClient() as client:
        yield client


def _mock_device(
    integrated_result: list[list[str | float]],
    datalogs: dict[str, Any] | None = None,
    inputs_outputs: dict[str, Any] | None = None,
    show_series: dict[str, Any] | None = None,
    current_result: list[list[float]] | None = None,
    lifetime_result: list[list[str | float]] | None = None,
) -> list[dict[str, str]]:
    """Mock the device HTTP endpoints.

    Returns a list capturing the parameters of every integrated
    (time.iso) query the library performs.
    """
    if datalogs is None:
        datalogs = STATUS_DATALOGS
    if inputs_outputs is None:
        inputs_outputs = STATUS_INPUTS_OUTPUTS
    if show_series is None:
        show_series = SHOW_SERIES
    if current_result is None:
        current_result = CURRENT_RESULT
    if lifetime_result is None:
        lifetime_result = LIFETIME_RESULT
    respx.get(f"http://{HOST}/status", params={"wifi": "yes"}).respond(json=STATUS_WIFI)
    respx.get(
        f"http://{HOST}/status", params={"inputs": "yes", "outputs": "yes"}
    ).respond(json=inputs_outputs)
    respx.get(f"http://{HOST}/status", params={"datalogs": "yes"}).respond(
        json=datalogs
    )

    integrated_queries: list[dict[str, str]] = []

    def query(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if params.get("show") == "series":
            return httpx.Response(200, json=show_series)
        if params["select"].startswith("[time.iso"):
            integrated_queries.append(dict(params))
            if params["begin"] == "d":
                return httpx.Response(200, json=integrated_result)
            return httpx.Response(200, json=lifetime_result)
        return httpx.Response(200, json=current_result)

    respx.get(f"http://{HOST}/query").mock(side_effect=query)
    return integrated_queries


@respx.mock
async def test_update(websession: httpx.AsyncClient) -> None:
    """A normal update populates current and integrated sensor values."""
    _mock_device(INTEGRATED_RESULT)
    iotawatt = Iotawatt(
        "test", HOST, websession, integratedInterval="d", includeNonTotalSensors=False
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert sensors["input_0"].getValue() == 123.4
    assert sensors["input_0_total_energy"].getValue() == 4567
    assert sensors["input_0_total_energy"].getBegin() == "2024-09-02T00:00:00"
    assert "input_0_lifetime_energy" not in sensors


@respx.mock
async def test_update_empty_integrated_result(websession: httpx.AsyncClient) -> None:
    """An empty integrated query result is skipped instead of raising.

    The device returns [] for a zero-length interval, e.g. when queried
    with begin=d within the first seconds after midnight.
    """
    _mock_device([])
    iotawatt = Iotawatt(
        "test", HOST, websession, integratedInterval="d", includeNonTotalSensors=False
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert sensors["input_0"].getValue() == 123.4
    assert sensors["input_0_total_energy"].getValue() is None
    assert sensors["input_0_total_energy"].getBegin() is None


@respx.mock
async def test_update_lifetime_sensors(websession: httpx.AsyncClient) -> None:
    """Lifetime sensors integrate since the datalog start."""
    integrated_queries = _mock_device(INTEGRATED_RESULT)
    iotawatt = Iotawatt(
        "test",
        HOST,
        websession,
        integratedInterval="d",
        includeNonTotalSensors=False,
        includeLifetimeSensors=True,
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    sensor = sensors["input_0_lifetime_energy"]
    assert sensor.getName() == "Main.wh_lifetime"
    assert sensor.getLifetime() is True
    assert sensor.getValue() == 12345678.912
    assert sensor.getBegin() == "2020-09-13T14:26:40"
    assert sensors["input_0_total_energy"].getValue() == 4567

    lifetime_query = next(q for q in integrated_queries if q["begin"] != "d")
    assert lifetime_query["begin"] == "1600000000"
    assert "Main.wh.d3" in lifetime_query["select"]


@respx.mock
async def test_update_lifetime_datalog_start_cached(
    websession: httpx.AsyncClient,
) -> None:
    """The datalog start is only fetched once across updates."""
    _mock_device(INTEGRATED_RESULT)
    iotawatt = Iotawatt(
        "test",
        HOST,
        websession,
        integratedInterval="d",
        includeNonTotalSensors=False,
        includeLifetimeSensors=True,
    )

    await iotawatt.update()
    await iotawatt.update()

    datalogs_route = respx.get(f"http://{HOST}/status", params={"datalogs": "yes"})
    assert datalogs_route.call_count == 1


@respx.mock
async def test_update_lifetime_only(websession: httpx.AsyncClient) -> None:
    """Without total sensors, the period query is not issued at all."""
    integrated_queries = _mock_device(INTEGRATED_RESULT)
    iotawatt = Iotawatt(
        "test",
        HOST,
        websession,
        integratedInterval="d",
        includeNonTotalSensors=False,
        includeLifetimeSensors=True,
        includeTotalSensors=False,
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert "input_0_total_energy" not in sensors
    assert sensors["input_0"].getValue() == 123.4
    assert sensors["input_0_lifetime_energy"].getValue() == 12345678.912
    assert [q["begin"] for q in integrated_queries] == ["1600000000"]


@pytest.mark.parametrize(
    ("datalogs", "expected_begin"),
    [
        pytest.param(STATUS_DATALOGS, "1600000000", id="prefer-history"),
        pytest.param(
            {
                "datalogs": [
                    {"id": "Current", "firstkey": 1750000000},
                    {"id": "History", "firstkey": 0},
                ]
            },
            "1750000000",
            id="empty-history",
        ),
        pytest.param(
            {"datalogs": [{"id": "Current", "firstkey": 999999999}]},
            "2000-01-01",
            id="clock-not-set",
        ),
        pytest.param({"datalogs": []}, "2000-01-01", id="no-datalogs"),
        pytest.param({}, "2000-01-01", id="firmware-without-datalogs-support"),
    ],
)
@respx.mock
async def test_update_lifetime_begin_selection(
    websession: httpx.AsyncClient,
    datalogs: dict[str, Any],
    expected_begin: str,
) -> None:
    """The lifetime query begin is derived from the datalog status."""
    integrated_queries = _mock_device(INTEGRATED_RESULT, datalogs=datalogs)
    iotawatt = Iotawatt(
        "test",
        HOST,
        websession,
        integratedInterval="d",
        includeNonTotalSensors=False,
        includeLifetimeSensors=True,
    )

    await iotawatt.update()

    lifetime_query = next(q for q in integrated_queries if q["begin"] != "d")
    assert lifetime_query["begin"] == expected_begin


@respx.mock
async def test_update_reactive_sensor_default(websession: httpx.AsyncClient) -> None:
    """By default, VARh sensors report the last update interval."""
    integrated_queries = _mock_device(
        INTEGRATED_RESULT,
        inputs_outputs=STATUS_INPUTS_OUTPUTS_REACTIVE,
        show_series=SHOW_SERIES_REACTIVE,
        current_result=CURRENT_RESULT_REACTIVE,
    )
    iotawatt = Iotawatt(
        "test", HOST, websession, integratedInterval="d", includeNonTotalSensors=False
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert sensors["output_reactive"].getName() == "reactive"
    assert sensors["output_reactive"].getValue() == 55.5
    assert sensors["output_reactive"].getBegin() is None
    assert not any("varh" in query["select"] for query in integrated_queries)


@respx.mock
async def test_update_reactive_sensor_integrated(
    websession: httpx.AsyncClient,
) -> None:
    """With integrateReactiveSensors, VARh sensors become meter readings."""
    integrated_queries = _mock_device(
        INTEGRATED_RESULT,
        inputs_outputs=STATUS_INPUTS_OUTPUTS_REACTIVE,
        show_series=SHOW_SERIES_REACTIVE,
        lifetime_result=LIFETIME_RESULT_REACTIVE,
    )
    iotawatt = Iotawatt(
        "test",
        HOST,
        websession,
        integratedInterval="d",
        includeNonTotalSensors=False,
        includeLifetimeSensors=True,
        includeTotalSensors=False,
        integrateReactiveSensors=True,
    )

    await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert sensors["output_reactive"].getName() == "reactive"
    assert sensors["output_reactive"].getValue() == 4321.5
    assert sensors["output_reactive"].getBegin() == "2020-09-13T14:26:40"
    assert sensors["input_0_lifetime_energy"].getValue() == 12345678.912

    # All lifetime series are fetched with a single query.
    assert len(integrated_queries) == 1
    assert integrated_queries[0]["begin"] == "1600000000"
    assert integrated_queries[0]["select"] == "[time.iso,Main.wh.d3,reactive.varh.d3]"


@pytest.mark.parametrize(
    ("current_result", "integrated_result"),
    [
        pytest.param([[123.4, 5.6]], INTEGRATED_RESULT, id="current_row_too_long"),
        pytest.param([[]], INTEGRATED_RESULT, id="current_row_too_short"),
        pytest.param(
            {"error": "Invalid series: Main"}, INTEGRATED_RESULT, id="current_error"
        ),
        pytest.param(
            CURRENT_RESULT, [["2024-09-02T00:00:00"]], id="integrated_row_too_short"
        ),
        pytest.param(
            CURRENT_RESULT,
            [["2024-09-02T00:00:00", 4567, 89]],
            id="integrated_row_too_long",
        ),
    ],
)
@respx.mock
async def test_update_malformed_query_result(
    websession: httpx.AsyncClient,
    current_result: Any,
    integrated_result: Any,
) -> None:
    """A query answer without one value per series fails like a bad request.

    Values must not be assigned to the wrong sensors by position.
    """
    _mock_device(integrated_result, current_result=current_result)
    iotawatt = Iotawatt(
        "test", HOST, websession, integratedInterval="d", includeNonTotalSensors=False
    )

    with pytest.raises(httpx.DecodingError):
        await iotawatt.update()

    sensors = iotawatt.getSensors()["sensors"]
    assert sensors["input_0_total_energy"].getValue() is None
