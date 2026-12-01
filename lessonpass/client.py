from __future__ import annotations

import http.client
import json
from dataclasses import dataclass

from .operations import Credentials
from .protocol import BEARER, Problem, invalid, number

RESPONSE_BOUND = 512 * 1024


class TransportError(RuntimeError):
    def __init__(self, message: str, *, ambiguous: bool):
        super().__init__(message)
        self.ambiguous = ambiguous


@dataclass(frozen=True)
class Client:
    port: int
    credentials: Credentials = Credentials()
    timeout: float = 8.0

    def __post_init__(self):
        number(1, 65_535)(self.port)

    def at_terminal(self, secret: str, seat: str | None = None) -> Client:
        return Client(
            self.port,
            Credentials(terminal=BEARER(secret), member=BEARER(seat) if seat is not None else None),
            self.timeout,
        )

    def as_staff(self, secret: str) -> Client:
        return Client(self.port, Credentials(staff=BEARER(secret)), self.timeout)

    def headers(self) -> dict:
        result = {
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        }
        auth = self.credentials
        if auth.staff is not None:
            result["Authorization"] = "Bearer " + auth.staff
        if auth.terminal is not None:
            result["X-Terminal-Secret"] = auth.terminal
        if auth.member is not None:
            result["X-Member-Session"] = auth.member
        return result

    def call(self, operation: str, **payload) -> dict:
        try:
            wire = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        except (TypeError, ValueError):
            raise invalid("请求需要可以用 UTF-8 JSON 表示的数据") from None
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=self.timeout)
        attempted = False
        try:
            connection.connect()
            attempted = True
            connection.request("POST", "/v1/" + operation, body=wire, headers=self.headers())
            response = connection.getresponse()
            if response.status == 503 and response.length == 0:
                raise Problem(503, "service_busy", "当前终端请求较多，请稍后重试")
            if response.length is None or response.length > RESPONSE_BOUND:
                raise TransportError("服务响应长度无效，请核实办理状态", ambiguous=True)
            data = response.read()
            result = json.loads(data.decode("utf-8"))
            if not isinstance(result, dict):
                raise ValueError("响应必须为对象")
            if response.status >= 400:
                error = result.get("error")
                if not isinstance(error, dict) or not isinstance(error.get("code"), str):
                    raise ValueError("服务未返回错误代码")
                if not isinstance(error.get("message"), str):
                    raise ValueError("服务未返回错误说明")
                raise Problem(response.status, error["code"], error["message"])
            if response.status not in (200, 201):
                raise ValueError("服务响应状态无效")
            return result
        except (OSError, http.client.HTTPException, ValueError) as error:
            if attempted:
                raise TransportError("未收到完整回复，请核实是否已经办理", ambiguous=True) from error
            raise TransportError("未能连接共用终端服务", ambiguous=False) from error
        finally:
            connection.close()
