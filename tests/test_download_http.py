from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from chronicle_bulk_data_downloader.core.config import AuthConfig, DataTypeConfig, DateRangeConfig, DownloadConfig
from chronicle_bulk_data_downloader.core.downloader import ChronicleDownloader
from chronicle_bulk_data_downloader.core.exceptions import ChronicleAPIError
from chronicle_bulk_data_downloader.enums import ChronicleDownloadDataType


@pytest.mark.asyncio
async def test_download_through_http_preserves_scope_and_existing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    span = [datetime(2026, 12, 4, tzinfo=timezone(timedelta(hours=5, minutes=30)))]
    body = b"study_id,participant_id,event_timestamp\n" + b"study,P+1,2026-12-04T00:00:00+05:30\n" * 20_000
    stats = b'{"device":{"participantId":"P+1"}}'
    dates: list[str] = []
    faults: list[str] = []
    interrupt = False

    async def serve(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            target = headers.split(b"\r\n", 1)[0].split()[1].decode("ascii")
            url = urlsplit(target)
            if b"authorization: bearer synthetic-token" not in headers.lower():
                faults.append("missing fixture authorization")
            if url.path.endswith("/stats"):
                payload = stats
                content_type = b"application/json"
            else:
                params = parse_qs(url.query)
                if params.get("dataType") != ["AndroidUsageEvents"] or params.get("participantId") != ["P+1"]:
                    faults.append(f"incorrect research request: {params}")
                if params.get("responseType") != ["csv"]:
                    faults.append("unexpected response format")
                dates.extend(params.get("startDate", []))
                payload = body
                content_type = b"text/csv"
            writer.write(
                b"HTTP/1.1 200 OK\r\nConnection: close\r\nContent-Type: " + content_type
                + b"\r\nContent-Length: " + str(len(payload)).encode() + b"\r\n\r\n"
            )
            writer.write(payload[:len(payload) // 2] if interrupt and payload == body else payload)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    monkeypatch.setattr("chronicle_bulk_data_downloader.core.downloader.RATE_LIMIT_DELAY", 0)
    monkeypatch.setattr("chronicle_bulk_data_downloader.core.downloader.MAX_RETRIES", 0)
    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    async with server:
        port = server.sockets[0].getsockname()[1]
        config = DownloadConfig(
            auth=AuthConfig("synthetic-token", "study", f"http://127.0.0.1:{port}", "selfhost"),
            download_folder=tmp_path,
            data_types=DataTypeConfig(download_preprocessed=False, download_survey=False),
            date_range=DateRangeConfig(start_date=span[0]),
        )
        downloader = ChronicleDownloader(config)
        await downloader.download_all()
        before = {file.name: file.read_bytes() for file in tmp_path.glob("*.csv")}
        assert list(before.values()) == [body]

        interrupt = True
        with pytest.raises(ChronicleAPIError, match="Network error"):
            await downloader.download_all()
        assert {file.name: file.read_bytes() for file in tmp_path.iterdir()} == before

        interrupt = False
        span.append(span[0] + timedelta(days=1))
        config.date_range = DateRangeConfig(start_date=span[1])
        await downloader.download_all()
        assert len(list(tmp_path.glob("*.csv"))) == 2
        assert dates == [span[0].isoformat(), span[0].isoformat(), span[1].isoformat()]
        assert not faults


@pytest.mark.asyncio
async def test_dataframe_request_propagates_participant_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The download flow has to report the failure even if an earlier participant had no rows.
    monkeypatch.setattr("chronicle_bulk_data_downloader.core.downloader.pl", SimpleNamespace(DataFrame=list))
    downloader = ChronicleDownloader(DownloadConfig(AuthConfig("synthetic-token", "study"), tmp_path, DataTypeConfig()))
    failure = ChronicleAPIError(404, "second participant could not be downloaded")
    fetch = AsyncMock(side_effect=[None, failure])
    monkeypatch.setattr(downloader, "_fetch_device_data_to_dataframe", fetch)

    with pytest.raises(ChronicleAPIError, match="second participant"):
        await downloader.fetch_data_type(["first", "second"], ChronicleDownloadDataType.RAW)
    assert fetch.await_count == 2


# The server's CSV for AndroidUsageEvents: the same writer leaves a cell empty where the row has no value.
USAGE_HEADER = (
    "study_id,participant_id,app_package_name,activity_class,interaction_type,event_type,event_timestamp,timezone,"
    "username,application_label,uploaded_at,client_event_id,random_device_id,uncertain_reread\n"
)
MIXED_USAGE = {
    # A version-2 row: device and re-read flag recorded.
    "modern": USAGE_HEADER + "study,modern,cl.banco.app,cl.banco.app.Login,Activity Resumed,1,"
    "2026-10-30T09:15:00-03:00,America/Santiago,Study participant,Banco,2026-12-07T03:00:39.814111-03:00,"
    "00000000-0000-4000-8000-0000000000a1,55954684-b81f-3aab-960d-9456c70557a8,false\n",
    # A row stored before the server recorded devices: no device, no flag, no activity class.
    "historical": USAGE_HEADER + "study,historical,cl.banco.app,,Activity Resumed,1,"
    "2026-10-30T09:16:00-03:00,America/Santiago,,Banco,2026-12-07T03:00:39.814111-03:00,"
    "00000000-0000-4000-8000-0000000000a2,,\n",
}


@pytest.mark.asyncio
async def test_dataframe_joins_participants_whose_columns_are_empty(tmp_path: Path) -> None:
    # One participant's export with every flag empty reads as text; the joined frame keeps the other's booleans.
    pl = pytest.importorskip("polars")
    httpx = pytest.importorskip("httpx")

    def respond(request: httpx.Request) -> httpx.Response:
        participant = parse_qs(request.url.query.decode())["participantId"][0]
        return httpx.Response(200, text=MIXED_USAGE[participant], headers={"content-type": "text/csv"})

    config = DownloadConfig(AuthConfig("synthetic-token", "study", api_contract="selfhost"), tmp_path, DataTypeConfig())
    downloader = ChronicleDownloader(config)
    downloader._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        frame = await downloader.fetch_data_type(["modern", "historical"], ChronicleDownloadDataType.RAW)
    finally:
        await downloader._http_client.aclose()

    rows = frame.sort("participant_id")
    assert rows["participant_id"].to_list() == ["historical", "modern"]
    assert rows.schema["uncertain_reread"] == pl.Boolean
    assert rows["uncertain_reread"].to_list() == [None, False]
    assert rows["random_device_id"].to_list() == [None, "55954684-b81f-3aab-960d-9456c70557a8"]
    assert rows["activity_class"].to_list() == [None, "cl.banco.app.Login"]
    assert rows.schema["event_type"] == pl.Int64


def _usage_row(participant: str, receipt: int, flag: str) -> str:
    return (
        f"study,{participant},cl.banco.app,,Activity Resumed,1,2026-10-30T09:15:00-03:00,America/Santiago,,Banco,"
        f"2026-12-07T03:00:39-03:00,00000000-0000-4000-8000-{receipt:012x},55954684-b81f-3aab-960d-9456c70557a8,{flag}\n"
    )


async def _fetch_usage(tmp_path: Path, bodies: dict[str, str]):
    httpx = pytest.importorskip("httpx")

    def respond(request: httpx.Request) -> httpx.Response:
        participant = parse_qs(request.url.query.decode())["participantId"][0]
        return httpx.Response(200, text=bodies[participant], headers={"content-type": "text/csv"})

    config = DownloadConfig(AuthConfig("synthetic-token", "study", api_contract="selfhost"), tmp_path, DataTypeConfig())
    downloader = ChronicleDownloader(config)
    downloader._http_client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    try:
        return await downloader.fetch_data_type(list(bodies), ChronicleDownloadDataType.RAW)
    finally:
        await downloader._http_client.aclose()


@pytest.mark.asyncio
async def test_dataframe_types_columns_from_the_export_contract_not_from_the_first_rows(tmp_path: Path) -> None:
    # 150 rows stored before the flag existed, then one flagged row: Polars infers types from the first 100 rows,
    # which here hold no flag at all. The flag is the export's nullable boolean whatever its first rows hold.
    pl = pytest.importorskip("polars")
    mixed = USAGE_HEADER + "".join(_usage_row("007", n, "") for n in range(150)) + _usage_row("007", 150, "false")
    alone = await _fetch_usage(tmp_path, {"007": mixed})
    assert alone.schema["uncertain_reread"] == pl.Boolean
    assert alone["uncertain_reread"].to_list() == [None] * 150 + [False]

    # Joined with a participant whose id is text: "007" stays "007", nothing is widened to text.
    joined = await _fetch_usage(tmp_path, {"007": mixed, "P02": USAGE_HEADER + _usage_row("P02", 200, "true")})
    assert joined.schema["uncertain_reread"] == pl.Boolean
    assert joined.schema["participant_id"] == pl.String
    assert joined.schema["event_type"] == pl.Int64
    assert sorted(set(joined["participant_id"].to_list())) == ["007", "P02"]
    assert joined.filter(pl.col("participant_id") == "P02")["uncertain_reread"].to_list() == [True]
    assert joined["uncertain_reread"].null_count() == 150

    # A value the contract does not allow fails the download instead of turning the column into text.
    with pytest.raises(Exception, match="uncertain_reread"):
        await _fetch_usage(tmp_path, {"007": USAGE_HEADER + _usage_row("007", 1, "maybe")})


async def _fetch_one(tmp_path: Path, data_type: ChronicleDownloadDataType, body: str):
    httpx = pytest.importorskip("httpx")
    config = DownloadConfig(AuthConfig("synthetic-token", "study", api_contract="selfhost"), tmp_path, DataTypeConfig())
    downloader = ChronicleDownloader(config)
    downloader._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, text=body, headers={"content-type": "text/csv"}))
    )
    try:
        return await downloader.fetch_data_type(["007"], data_type)
    finally:
        await downloader._http_client.aclose()


@pytest.mark.asyncio
async def test_diary_numbers_are_typed_from_the_contract_file_and_answers_stay_text(tmp_path: Path) -> None:
    # The server writes Counter, Duration(Min) and the night hours as numbers (blank duration: no end time); ids and
    # answers such as "007" or "1 time" are text. The legacy summary's minutes, blocks and proportions are numbers.
    pl = pytest.importorskip("polars")
    day = await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_DAYTIME,
                           "Participant_ID,Family_ID,Counter,Duration(Min),Primary_Media_Age\n"
                           "007,007,1,60,Under 2 years\n007,007,2,,Under 2 years\n")
    assert day.schema["Counter"] == pl.Int64
    assert day.schema["Duration(Min)"] == pl.Int64
    assert day["Duration(Min)"].to_list() == [60, None]
    assert day["Family_ID"].to_list() == ["007", "007"]
    assert day.schema["Primary_Media_Age"] == pl.String

    night = await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_NIGHTTIME,
                             "Participant_ID,Daytime_Hours,Sleep_Hours,Wake_Up_Count\n007,14,9,1 time\n")
    assert night.schema["Daytime_Hours"] == pl.Int64
    assert night.schema["Sleep_Hours"] == pl.Int64
    assert night["Wake_Up_Count"].to_list() == ["1 time"]

    summary = await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_SUMMARIZED,
                               "Participant_ID,familyId,primary_media_mins,primary_media_blocks,screen_during_Eating_proportion\n"
                               "007,007,45,3,0.25\n007,007,,,\n")
    assert summary.schema["primary_media_mins"] == pl.Int64
    assert summary.schema["primary_media_blocks"] == pl.Int64
    assert summary.schema["screen_during_Eating_proportion"] == pl.Float64
    assert summary["screen_during_Eating_proportion"].to_list() == [0.25, None]
    assert summary["familyId"].to_list() == ["007", "007"]

    with pytest.raises(Exception, match="Sleep_Hours"):
        await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_NIGHTTIME, "Participant_ID,Sleep_Hours\n007,9.5\n")


def test_column_types_come_from_the_bundled_platform_contract() -> None:
    import json
    from importlib.resources import files

    from chronicle_bulk_data_downloader.core.downloader import contract_column_types

    contracts = json.loads(files("chronicle_bulk_data_downloader").joinpath("chronicle-domain-contracts.json").read_text())["contracts"]
    usage = {field["name"]: field["type"] for field in contracts["researchExports"]["AndroidUsageEvents"]["fields"]}
    assert contract_column_types(ChronicleDownloadDataType.RAW) == {
        name: kind for name, kind in usage.items() if kind in {"integer", "number", "boolean"}
    }
    night = contracts["timeUseDiaryExports"]["NightTime"]["typedColumns"]
    assert contract_column_types(ChronicleDownloadDataType.TIME_USE_DIARY_NIGHTTIME) == {c["name"]: c["type"] for c in night}
    # The self-host API has no Preprocessed or IOSSensor download, so the contract types none of their columns.
    assert contract_column_types(ChronicleDownloadDataType.PREPROCESSED) == {}
    assert contract_column_types(ChronicleDownloadDataType.IOSSENSOR) == {}


@pytest.mark.asyncio
async def test_a_restored_summary_minute_written_as_an_integral_decimal_is_an_integer(tmp_path: Path) -> None:
    # time_use_diary_summarized holds restored legacy JSON values, which the server writes as they were stored: 12.0
    # or 1.0E7 for a whole number of minutes. Those are integers; 12.5 is not, and stops the download.
    pl = pytest.importorskip("polars")
    header = "Participant_ID,familyId,primary_media_mins,primary_media_blocks,screen_during_Eating_proportion\n"
    restored = await _fetch_one(
        tmp_path,
        ChronicleDownloadDataType.TIME_USE_DIARY_SUMMARIZED,
        header + "007,007,12.0,3,0.25\n007,007,1.0E7,4.000,\n007,007,,-2.0,0.5\n",
    )
    assert restored.schema["primary_media_mins"] == pl.Int64
    assert restored["primary_media_mins"].to_list() == [12, 10_000_000, None]
    assert restored["primary_media_blocks"].to_list() == [3, 4, -2]
    assert restored["Participant_ID"].to_list() == ["007", "007", "007"]
    assert restored["familyId"].to_list() == ["007", "007", "007"]
    # Beyond Int64 the value cannot be held exactly, so it is refused rather than wrapped or rounded.
    for value in ("12.5", "1.5E0", "9223372036854775808", "1E400", "NaN", "1_000", "+12", "twelve"):
        with pytest.raises(Exception, match="primary_media_mins"):
            await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_SUMMARIZED, header + f"007,007,{value},3,0.25\n")


@pytest.mark.asyncio
async def test_a_decimal_with_a_huge_exponent_is_refused_without_expanding_it(tmp_path: Path) -> None:
    # 1E1000000 is nine characters; expanding it to an int before the Int64 check took 38 s on this Mac, and a larger
    # exponent minutes, for one cell. It is compared with the Int64 bounds as a Decimal and refused at once.
    pytest.importorskip("polars")
    header = "Participant_ID,familyId,primary_media_mins,primary_media_blocks,screen_during_Eating_proportion\n"
    for value in ("1E1000000", "-1E1000000", "9.9E999999"):
        started = time.monotonic()
        with pytest.raises(Exception, match="primary_media_mins"):
            await _fetch_one(tmp_path, ChronicleDownloadDataType.TIME_USE_DIARY_SUMMARIZED, header + f"007,007,{value},3,0.25\n")
        elapsed = time.monotonic() - started
        assert elapsed < 5, f"{value} took {elapsed:.1f} s to refuse"
