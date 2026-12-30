"""Server-side AfterCheck SDK."""

import asyncio
import json
import random
import re
import time
from collections.abc import Mapping
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from types import TracebackType
from typing import Any, TypedDict

import httpx


class Receipt(TypedDict):
    event_id: str
    reference: str
    received_at: str
    expectation_ids: list[int]
    replayed: bool


class AfterCheckError(Exception):
    def __init__(
        self, status: int = 0, code: str = "transport_error", retry_after: float | None = None
    ):
        self.status = status
        self.code = code
        self.retry_after = retry_after
        super().__init__(f"AfterCheck {status} {code}")


class Conflict(AfterCheckError):
    pass


class Unavailable(AfterCheckError):
    pass


def seconds(value: str | int) -> int:
    if isinstance(value, str):
        match = re.fullmatch(r"([1-9][0-9]{0,7})([smhd])", value)
        if not match:
            raise ValueError("Expected positive integer and s, m, h or d")
        value = int(match[1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400}[match[2]]
    if type(value) is not int or not 1 <= value <= 31536000:
        raise ValueError("Expected 1 to 31536000 seconds")
    return value


def _body(
    event: str,
    reference: str,
    event_id: str,
    metadata: Mapping[str, Any] | None,
    occurred_at: datetime | str | None,
    expect: str | None,
    timeout: str | int | None,
) -> bytes:
    data: dict[str, Any] = dict(event=event, reference=reference, event_id=event_id)
    if metadata is not None:
        data["metadata"] = dict(metadata)
    if occurred_at is not None:
        data["occurred_at"] = (
            occurred_at.isoformat() if isinstance(occurred_at, datetime) else occurred_at
        )
    if (expect is None) != (timeout is None):
        raise ValueError("Provide both expect and timeout")
    if timeout is not None:
        data.update(expect=expect, timeout_seconds=seconds(timeout))
    return json.dumps(data, allow_nan=False).encode()


def _decode(r: httpx.Response) -> Receipt:
    try:
        data = r.json()
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    if r.status_code in (200, 201):
        try:
            return Receipt(
                event_id=data["event_id"],
                reference=data["reference"],
                received_at=data["received_at"],
                expectation_ids=data["expectation_ids"],
                replayed=data["replayed"],
            )
        except KeyError:
            raise Unavailable(0, "invalid_receipt") from None
    code = data.get("code")
    if code not in (
        "event_id_conflict",
        "observation_exists",
        "inline_conflict",
        "forbidden",
        "unauthorized",
        "invalid_request",
        "too_large",
        "storage_unavailable",
    ):
        code = "request_failed"
    wait = r.headers.get("retry-after", "")
    delay = None
    if wait:
        try:
            delay = (
                float(wait)
                if wait.isdecimal()
                else max(
                    0.0, (parsedate_to_datetime(wait) - datetime.now(timezone.utc)).total_seconds()
                )
            )
        except (ValueError, TypeError, OverflowError):
            pass
    if r.status_code in (408, 429) or r.status_code >= 500:
        raise Unavailable(r.status_code, code, delay)
    if r.status_code == 409:
        raise Conflict(409, code)
    raise AfterCheckError(r.status_code, code)


class _Base:
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 5, retries: int = 2):
        url = httpx.URL(base_url)
        local = url.scheme == "http" and url.host in ("localhost", "127.0.0.1", "::1")
        if (
            not url.host
            or (not local and url.scheme != "https")
            or url.userinfo
            or url.query
            or url.fragment
        ):
            raise ValueError("Expected HTTPS service URL or loopback development URL")
        if (
            not api_key
            or not api_key.isascii()
            or not api_key.isprintable()
            or not 0 < timeout <= 120
            or not 0 <= retries <= 5
        ):
            raise ValueError("Invalid client configuration")
        self._options: dict[str, Any] = dict(
            base_url=url,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
            headers={"Authorization": "Bearer " + api_key, "Content-Type": "application/json"},
        )
        self._retries = retries

    def _delay(self, attempt: int, exc: Unavailable) -> float:
        if attempt >= self._retries or (exc.retry_after or 0) > 30:
            raise exc from None
        return max(exc.retry_after or 0.0, random.uniform(0.1, 0.3) * 2**attempt)


class AfterCheck(_Base):
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 5, retries: int = 2):
        super().__init__(base_url, api_key, timeout=timeout, retries=retries)
        self._client = httpx.Client(**self._options)

    def __enter__(self) -> "AfterCheck":
        return self

    def __exit__(
        self, t: type[BaseException] | None, v: BaseException | None, tb: TracebackType | None
    ) -> None:
        self.close()

    def close(self) -> None:
        self._client.close()

    def track(
        self,
        *,
        event: str,
        reference: str,
        event_id: str,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | str | None = None,
        expect: str | None = None,
        timeout: str | int | None = None,
    ) -> Receipt:
        body = _body(event, reference, event_id, metadata, occurred_at, expect, timeout)
        for attempt in range(self._retries + 1):
            try:
                return _decode(self._client.post("/v1/events", content=body))
            except httpx.HTTPError:
                failure = Unavailable()
            except Unavailable as exc:
                failure = exc
            time.sleep(self._delay(attempt, failure))
        raise Unavailable()


class AsyncAfterCheck(_Base):
    def __init__(self, base_url: str, api_key: str, *, timeout: float = 5, retries: int = 2):
        super().__init__(base_url, api_key, timeout=timeout, retries=retries)
        self._client = httpx.AsyncClient(**self._options)

    async def __aenter__(self) -> "AsyncAfterCheck":
        return self

    async def __aexit__(
        self, t: type[BaseException] | None, v: BaseException | None, tb: TracebackType | None
    ) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    async def track(
        self,
        *,
        event: str,
        reference: str,
        event_id: str,
        metadata: Mapping[str, Any] | None = None,
        occurred_at: datetime | str | None = None,
        expect: str | None = None,
        timeout: str | int | None = None,
    ) -> Receipt:
        body = _body(event, reference, event_id, metadata, occurred_at, expect, timeout)
        for attempt in range(self._retries + 1):
            try:
                return _decode(await self._client.post("/v1/events", content=body))
            except httpx.HTTPError:
                failure = Unavailable()
            except Unavailable as exc:
                failure = exc
            await asyncio.sleep(self._delay(attempt, failure))
        raise Unavailable()
