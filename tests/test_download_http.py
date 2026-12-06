from __future__ import annotations

import asyncio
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
