from __future__ import annotations

import json
import logging
import re
import socket
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import BoundedSemaphore

from .operations import Credentials, Service
from .protocol import BEARER, MAX_BODY, Problem, invalid, missing, too_large, unauthenticated

PATH = re.compile(r"/v1/([a-z]+/[a-z]+)\Z", re.ASCII)
LENGTH = re.compile(r"[0-9]{1,8}\Z", re.ASCII)
LOGGER = logging.getLogger(__name__)
TIMEOUT = 5
MAX_THREADS = 24


def no_duplicate_fields(pairs: list[tuple[str, object]]) -> dict:
    result = {}
    for key, value in pairs:
        if key in result:
            raise invalid("JSON 包含重复字段")
        result[key] = value
    return result


def invalid_constant(_constant: str) -> None:
    raise invalid("JSON 需要有限数值")


def decode(raw: bytes) -> object:
    try:
        return json.loads(
            raw.decode("utf-8"),
            object_pairs_hook=no_duplicate_fields,
            parse_constant=invalid_constant,
        )
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise invalid("正文需要有效的 UTF-8 JSON") from None


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32

    def __init__(self, host: str, port: int, service: Service):
        if host != "127.0.0.1":
            raise ValueError("服务需要绑定 IPv4 回环地址")
        self.service = service
        self.slots = BoundedSemaphore(MAX_THREADS)
        super().__init__((host, port), Handler)
        self.hosts = {f"127.0.0.1:{self.server_port}", f"localhost:{self.server_port}"}

    def get_request(self):
        connection, address = super().get_request()
        connection.settimeout(TIMEOUT)
        return connection, address

    def process_request(self, request: socket.socket, client_address: tuple) -> None:
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(
                    b"HTTP/1.0 503 Service Unavailable\r\nConnection: close\r\n"
                    b"Cache-Control: no-store\r\nContent-Length: 0\r\n\r\n"
                )
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request: socket.socket, client_address: tuple) -> None:
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request: socket.socket, client_address: tuple) -> None:
        LOGGER.error("请求处理异常")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def log_message(self, _format, *_args) -> None:
        return

    def version_string(self) -> str:
        return "LessonPass"

    def send_error(self, code: int, message=None, explain=None) -> None:
        self.reply(code, {"error": {"code": "http_error", "message": HTTPStatus(code).phrase}})

    def reply(self, status: int, response: dict) -> None:
        try:
            body = json.dumps(response, ensure_ascii=False, allow_nan=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Connection", "close")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(body)
        except OSError:
            return

    def one_header(self, name: str) -> str | None:
        values = self.headers.get_all(name, [])
        if len(values) > 1:
            raise invalid("请求包含重复标头")
        return values[0] if values else None

    def body(self) -> object:
        if self.one_header("Host") not in self.server.hosts or self.one_header("Origin") is not None:
            raise Problem(403, "invalid_origin", "请求需要来自本地受信任客户端")
        if self.one_header("Transfer-Encoding") is not None or self.one_header("Content-Encoding") is not None:
            raise invalid("不支持请求编码")
        if self.one_header("Expect") is not None:
            raise Problem(417, "expectation_failed", "不支持 Expect")
        content_type = self.one_header("Content-Type")
        if content_type is None or self.headers.get_content_type() != "application/json":
            raise Problem(415, "unsupported_media", "请求需要 application/json")
        charset = self.headers.get_content_charset()
        if charset not in (None, "utf-8"):
            raise Problem(415, "unsupported_media", "请求需要 UTF-8 编码")
        length = self.one_header("Content-Length")
        if length is None:
            raise Problem(411, "length_required", "请求需要 Content-Length")
        if LENGTH.fullmatch(length) is None:
            raise invalid("请求长度无效")
        size = int(length)
        if size > MAX_BODY:
            raise too_large()
        try:
            raw = self.rfile.read(size)
        except TimeoutError:
            raise Problem(408, "request_timeout", "请求正文传输超时") from None
        if len(raw) != size:
            raise invalid("请求正文不完整")
        return decode(raw)

    def credential(self, name: str, scheme: str | None = None) -> str | None:
        value = self.one_header(name)
        if value is None:
            return None
        if scheme is not None:
            prefix, separator, value = value.partition(" ")
            if not separator or prefix.lower() != scheme:
                raise unauthenticated()
        try:
            return BEARER(value)
        except Problem:
            raise unauthenticated() from None

    def do_POST(self) -> None:
        self.close_connection = True
        try:
            action = PATH.fullmatch(self.path)
            if action is None:
                raise missing("操作")
            payload = self.body()
            auth = Credentials(
                staff=self.credential("Authorization", scheme="bearer"),
                terminal=self.credential("X-Terminal-Secret"),
                member=self.credential("X-Member-Session"),
            )
            status, response = self.server.service.handle(action[1], payload, auth)
        except Problem as error:
            status, response = error.status, error.response()
        except Exception as error:
            LOGGER.error("服务异常（%s）", type(error).__name__)
            status, response = 500, Problem(500, "internal_error", "服务暂时无法办理请求").response()
        self.reply(status, response)

    def unsupported(self) -> None:
        self.reply(405, Problem(405, "method_not_allowed", "请求需要使用 POST").response())

    do_GET = unsupported
    do_HEAD = unsupported
    do_PUT = unsupported
    do_PATCH = unsupported
    do_DELETE = unsupported
    do_OPTIONS = unsupported
