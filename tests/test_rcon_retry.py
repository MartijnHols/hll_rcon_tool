import json
import socket
import struct
from socketserver import StreamRequestHandler, TCPServer
from threading import Thread

import pytest

from rcon.commands import ServerCtl
from rcon.connection import (
    HEADER_FORMAT,
    MAGIC_HEADER_VALUE,
    HLLBrokenConnectionError,
    HLLCommandError,
)
from rcon.perf_statistics import PerformanceStatistics
from rcon.types import ServerInfo


class RconHandler(StreamRequestHandler):
    def handle(self):
        server = self.server
        server.sessions.append([])
        commands = server.sessions[-1]
        failure = server.failures.pop(0) if server.failures else None
        token = f"session-{len(server.sessions)}"
        self.connection.settimeout(4)

        while header := self.rfile.read(struct.calcsize(HEADER_FORMAT)):
            magic, request_id, size = struct.unpack(HEADER_FORMAT, header)
            assert magic == MAGIC_HEADER_VALUE
            request = json.loads(self.rfile.read(size))
            name = request["name"]
            commands.append(name)

            if name == "ServerConnect":
                content = "AA=="  # A single zero byte keeps the fixture readable.
            elif name == "Login":
                content = token
            else:
                assert request["authToken"] == token
                content = '{"entries":[]}'
                if failure == "lost_reply" and name == "MessagePlayer":
                    # Process the message but leave the socket open without replying.
                    failure = None
                    continue
                if failure == "reset":
                    self.connection.setsockopt(
                        socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0)
                    )
                    self.connection.close()
                    return

            body = json.dumps(
                {
                    "name": name,
                    "version": request["version"],
                    "statusCode": 500
                    if failure == "error" and name == "GetAdminLog"
                    else 200,
                    "statusMessage": "OK",
                    "contentBody": content,
                }
            ).encode()
            self.wfile.write(struct.pack(HEADER_FORMAT, magic, request_id, len(body)))
            if name == "GetAdminLog" and failure == "truncate":
                self.wfile.write(body[:3])
                return
            self.wfile.write(body)


@pytest.fixture
def rcon():
    with TCPServer(("127.0.0.1", 0), RconHandler) as server:
        server.sessions = []
        server.failures = ["reset"]
        thread = Thread(target=server.serve_forever, args=(0.02,))
        thread.start()
        host, port = server.server_address
        ctl = ServerCtl(ServerInfo(host, port, "test"), PerformanceStatistics("test"))
        try:
            yield ctl, server
        finally:
            for connection in ctl.conns.values():
                connection.close()
            server.shutdown()
            thread.join()


@pytest.mark.parametrize("failure", ["reset", "truncate"])
def test_failed_read_reauthenticates_and_reuses_replacement(rcon, failure):
    ctl, server = rcon
    server.failures = [failure]

    assert ctl.get_logs(1) == []
    assert ctl.get_logs(1) == []
    assert server.sessions == [
        ["ServerConnect", "Login", "GetAdminLog"],
        ["ServerConnect", "Login", "GetAdminLog", "GetAdminLog"],
    ]


def test_read_retries_only_once(rcon):
    ctl, server = rcon
    server.failures = ["reset", "reset"]

    with pytest.raises((OSError, HLLBrokenConnectionError)):
        ctl.exchange_optional("GetServerInformation", 2)

    assert not ctl.conns
    assert server.sessions == [["ServerConnect", "Login", "GetServerInformation"]] * 2


@pytest.mark.parametrize(
    ("command", "auto_retry"),
    [("MessagePlayer", True), ("GetUnknown", True), ("GetAdminLog", False)],
)
def test_no_replay_after_unconfirmed_command(rcon, command, auto_retry):
    ctl, server = rcon
    ctl.auto_retry = auto_retry

    with pytest.raises((OSError, HLLBrokenConnectionError)):
        ctl.exchange_success(command, 2)

    assert not ctl.conns
    assert ctl.get_logs(1) == []
    assert server.sessions == [
        ["ServerConnect", "Login", command],
        ["ServerConnect", "Login", "GetAdminLog"],
    ]


def test_lost_reply_does_not_send_player_message_twice(rcon):
    ctl, server = rcon
    server.failures = ["lost_reply"]
    assert ctl.get_logs(1) == []
    (connection,) = ctl.conns.values()
    connection.sock.settimeout(0.25)

    with pytest.raises(TimeoutError):
        ctl.message_player("player", "test")

    assert ctl.get_logs(1) == []
    assert server.sessions == [
        ["ServerConnect", "Login", "GetAdminLog", "MessagePlayer"],
        ["ServerConnect", "Login", "GetAdminLog"],
    ]


def test_send_failure_consumes_the_only_retry(rcon):
    ctl, server = rcon
    server.failures = [None, "reset"]
    assert ctl.get_logs(1) == []
    (connection,) = ctl.conns.values()
    connection.close()

    with pytest.raises((OSError, HLLBrokenConnectionError)):
        ctl.get_logs(1)

    assert not ctl.conns
    assert server.sessions == [["ServerConnect", "Login", "GetAdminLog"]] * 2


def test_server_error_keeps_the_connection_without_replaying(rcon):
    ctl, server = rcon
    server.failures = ["error"]

    with pytest.raises(HLLCommandError):
        ctl.get_logs(1)

    assert ctl.exchange_optional("GetServerInformation", 2) is not None
    assert server.sessions == [
        ["ServerConnect", "Login", "GetAdminLog", "GetServerInformation"]
    ]
