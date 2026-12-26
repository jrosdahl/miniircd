from __future__ import annotations

import errno
import os
import re
import selectors
import shutil
import signal
import socket
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import IO, TYPE_CHECKING
from unittest.mock import Mock, call, mock_open, patch

import pytest

from miniircd import Channel, Client, Server, parse_args

if TYPE_CHECKING:
    from collections.abc import Iterator
    from types import FrameType

SERVER_PORT = 16667


@pytest.mark.skipif(os.name != "posix", reason="Requires Unix startup options")
@pytest.mark.parametrize("chroot", [False, True])
def test_runtime_directories_created_after_privilege_drop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, chroot: bool
) -> None:
    jail = tmp_path / "jail"
    jail.mkdir()
    monkeypatch.chdir(tmp_path)
    argv = [
        "miniircd",
        "--state-dir=state",
        "--channel-log-dir=logs",
        "--pid-file=miniircd.pid",
    ]
    if chroot:
        argv.append("--chroot=jail")
    monkeypatch.setattr(sys, "argv", argv)
    _, args = parse_args()
    server = Server(args, [], (123, 456))
    # Simulate the daemon changing its working directory before starting.
    monkeypatch.chdir(jail)
    runtime_dir = jail if chroot else tmp_path
    pid_file = runtime_dir / "miniircd.pid"

    def check_directories_not_created(_uid: int) -> None:
        setgroups.assert_called_once_with([])
        assert not (tmp_path / "state").exists()
        assert not (tmp_path / "logs").exists()
        assert not (jail / "state").exists()
        assert not (jail / "logs").exists()
        assert not (tmp_path / "miniircd.pid").exists()
        assert not (jail / "miniircd.pid").exists()

    def check_pid_file(_sockets: list[socket.socket]) -> None:
        assert pid_file.read_text() == f"{os.getpid()}\n"

    with (
        patch.object(os, "chroot"),
        patch.object(os, "setgroups") as setgroups,
        patch.object(os, "setgid"),
        patch.object(os, "setuid", side_effect=check_directories_not_created),
        patch.object(server, "run", side_effect=check_pid_file),
    ):
        server.start()

    assert (runtime_dir / "state" / ".miniircd-state-v1").is_file()
    assert (runtime_dir / "logs").is_dir()
    assert not pid_file.exists()


def test_failed_pid_write_removes_incomplete_file(tmp_path: Path) -> None:
    fdopen = os.fdopen

    @contextmanager
    def failing_writer(fd: int, mode: str) -> Iterator[Mock]:
        with fdopen(fd, mode):
            writer = Mock()
            writer.write.side_effect = OSError(errno.ENOSPC, "No space left on device")
            yield writer

    server = Server.__new__(Server)
    pid_file = tmp_path / "miniircd.pid"
    with (
        patch.object(os, "fdopen", side_effect=failing_writer),
        patch.object(server, "print_error"),
        pytest.raises(SystemExit),
    ):
        server.make_pid_file(pid_file)

    assert not pid_file.exists()


def test_registration_nick_change_releases_previous_nickname() -> None:
    server = Server.__new__(Server)
    server.ipv6 = server.debug = False
    server.cloak = server.password = ""
    server.nicknames = {}
    sock = Mock(spec=socket.socket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    sock.fileno.return_value = 10
    sock.recv.side_effect = [b"NICK alice\r\n", b"NICK bob\r\n"]
    client = Client(server, sock)

    client.socket_readable_notification()
    assert server.get_client(b"alice") is client

    client.socket_readable_notification()
    assert server.get_client(b"alice") is None
    assert server.get_client(b"bob") is client


@pytest.mark.parametrize(
    ("legacy_name", "distinct_name", "filename"),
    [
        (b"#room_name", b"#room//name", "#room__name.state"),
        (b"#room_/name", b"#room/_name", "#room___name.state"),
        (b"#room", b"#room\xff", "#room.state"),
        (b"#room", b"#room\\", "#room.state"),
    ],
)
def test_distinct_channel_names_keep_separate_state_and_logs(
    legacy_name: bytes, distinct_name: bytes, filename: str
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        server = Mock(
            state_dir=state_dir,
            channel_log_dir=state_dir,
            ipv6=False,
            cloak="",
            password="",
        )
        state_file = state_dir / filename
        state_file.write_bytes(
            b"# miniircd channel state v1\ntopic = b'Old topic'\nkey = b'old-key'\n"
        )
        log_file = state_file.with_suffix(".log")
        log_file.write_bytes(b"Old message\n")

        assert Channel(server, legacy_name).key == b"old-key"
        distinct_channel = Channel(server, distinct_name)
        assert distinct_channel.key is None
        assert distinct_channel.set_state(b"Other topic", b"other-key")
        assert Channel(server, legacy_name).key == b"old-key"
        assert Channel(server, distinct_name).key == b"other-key"

        sock = Mock(spec=socket.socket)
        sock.getpeername.return_value = ("127.0.0.1", 12345)
        client = Client(server, sock)
        client.channel_log(distinct_channel, b"Other message")
        assert log_file.read_bytes() == b"Old message\n"
        assert {path.stem for path in state_dir.glob("*.log")} == {
            path.stem for path in state_dir.glob("*.state")
        }


def test_upgrade_only_migrates_legacy_channel_state() -> None:
    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        legacy_state = state_dir / "#Chat["
        state_contents = b"topic = b'Meeting notes'\nkey = b'old-key'\n"
        legacy_state.write_bytes(state_contents)
        ignored_files = {
            "#chat.log": state_contents,
            "notes": state_contents,
            "#notes": b"Unrelated file\n",
        }
        for name, contents in ignored_files.items():
            (state_dir / name).write_bytes(contents)

        server = Server.__new__(Server)
        server.state_dir = state_dir
        server._upgrade_channel_state()
        assert (state_dir / ".miniircd-state-v1").is_file()
        assert (state_dir / "#chat{.state").read_bytes() == (
            b"# miniircd channel state v1\n" + state_contents
        )
        assert {p.name for p in state_dir.iterdir()} == {
            ".miniircd-state-v1",
            "#chat{.state",
            *ignored_files,
        }
        for name, contents in ignored_files.items():
            assert (state_dir / name).read_bytes() == contents

        with patch.object(Path, "iterdir", side_effect=AssertionError):
            server._upgrade_channel_state()
            channel = Channel(server, b"#chat{")
        assert channel.topic == b"Meeting notes"
        assert channel.key == b"old-key"


def test_state_upgrade_keeps_first_matching_file() -> None:
    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        first = state_dir / "#chat["
        second = state_dir / "#chat{"
        first.write_bytes(b"topic = b'First'\nkey = b'one'\n")
        second.write_bytes(b"topic = b'Second'\nkey = b'two'\n")
        server = Server.__new__(Server)
        server.state_dir = state_dir
        server._upgrade_channel_state()

        assert {path.name for path in state_dir.iterdir()} == {
            ".miniircd-state-v1",
            "#chat{.state",
        }
        channel = Channel(server, b"#chat[")
        assert channel.topic == b"First"
        assert channel.key == b"one"


def test_state_upgrade_preserves_existing_destination() -> None:
    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        source = state_dir / "#chat"
        destination = state_dir / "#chat.state"
        source.write_bytes(b"topic = b'Old topic'\nkey = None\n")
        destination.write_bytes(b"Unrelated file\n")
        server = Server.__new__(Server)
        server.state_dir = state_dir
        server._upgrade_channel_state()

        assert not source.exists()
        assert destination.read_bytes() == b"Unrelated file\n"


def test_state_upgrade_can_resume_after_a_legacy_file_cannot_be_removed() -> None:
    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        for name in ["#Alpha.state", "#Beta"]:
            (state_dir / name).write_bytes(b"topic = b'Original'\nkey = None\n")
        server = Server.__new__(Server)
        server.state_dir = state_dir
        with (
            patch.object(Path, "unlink", side_effect=OSError("Removal interrupted")),
            pytest.raises(OSError, match="Removal interrupted"),
        ):
            server._upgrade_channel_state()

        assert (state_dir / "#Alpha.state").is_file()
        assert (state_dir / "#alpha.state.state").is_file()
        assert not (state_dir / ".miniircd-state-v1").exists()
        server._upgrade_channel_state()
        assert {path.name for path in state_dir.iterdir()} == {
            ".miniircd-state-v1",
            "#alpha.state.state",
            "#beta.state",
        }


@pytest.mark.parametrize(
    "error", [PermissionError(), UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad byte")]
)
def test_unreadable_motd_is_treated_as_missing(error: Exception) -> None:
    server = Server.__new__(Server)
    server.motdfile = Path("motd.txt")
    with (
        patch.object(Path, "read_text", side_effect=error),
        patch.object(server, "print_error") as print_error,
    ):
        assert server.get_motd_lines() == []
    print_error.assert_called_once()


def test_failed_channel_state_save_keeps_topic_and_key() -> None:
    sock = Mock(spec=socket.socket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    sock.fileno.return_value = 10
    sock.send.side_effect = len
    sock.recv.side_effect = [
        b"NICK alice\r\nUSER alice * * :Alice\r\n",
        (
            b"TOPIC #chat :new\r\nMODE #chat +k new\r\nMODE #chat -k\r\n"
            b"TOPIC #chat\r\nMODE #chat\r\n"
        ),
    ]

    with tempfile.TemporaryDirectory() as directory:
        state_dir = Path(directory)
        state_file = state_dir / "#chat.state"
        server = Mock(ipv6=False, cloak="", password="", debug=False, clients={})
        server.name = b"localhost"
        server.state_dir = state_dir
        server.get_client.return_value = None
        server.get_motd_lines.return_value = []
        server.channel_log_dir = None
        client = Client(server, sock)
        channel = Channel(server, b"#chat")
        assert channel.set_state(b"old topic", b"old-key")
        channel.add_member(client)
        client.channels[channel.name] = channel
        server.get_channel.return_value = channel
        saved = state_file.read_bytes()
        assert saved.startswith(b"# miniircd channel state v1\n")

        client.socket_readable_notification()
        client.socket_writable_notification()
        disk_full = OSError(errno.ENOSPC, "Disk full")
        with patch.object(Path, "replace", side_effect=disk_full):
            client.socket_readable_notification()
        client.socket_writable_notification()

        assert state_file.read_bytes() == saved
        assert list(state_file.parent.iterdir()) == [state_file]
        assert sock.send.call_args.args[0].splitlines() == [
            b":localhost 332 alice #chat :old topic",
            b":localhost 324 alice #chat +k old-key",
        ]
        assert server.print_error.call_count == 3


def test_disconnect_cleans_up_after_channel_log_failure() -> None:
    sock = Mock(spec=socket.socket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    server = Server.__new__(Server)
    server.ipv6 = server.verbose = False
    server.cloak = server.password = ""
    logger = Mock()
    server.logger = logger

    with tempfile.TemporaryDirectory() as directory:
        server.state_dir = server.channel_log_dir = Path(directory)
        client = Client(server, sock)
        client.nickname = b"alice"
        channel = Channel(server, b"#chat")
        channel.add_member(client)
        client.channels = {channel.name: channel}
        server.channels = {channel.name: channel}
        server.clients = {sock: client}
        server.nicknames = {client.nickname: client}

        log_open = mock_open()
        disk_full = OSError(errno.ENOSPC, "No space left on device")
        log_open.return_value.__exit__.side_effect = disk_full
        logger.error.side_effect = disk_full
        with (
            patch.object(Path, "open", log_open),
            patch("miniircd.sys.stderr") as stderr,
        ):
            stderr.write.side_effect = BrokenPipeError
            client.disconnect("Client quit")

    stderr.write.assert_called_once()
    logger.error.assert_called_once()
    sock.close.assert_called_once()
    assert not channel.members
    assert not server.channels
    assert not server.clients
    assert not server.nicknames


def test_wallops_only_reaches_registered_clients() -> None:
    server = Mock(
        ipv6=False,
        cloak="",
        password="secret",
        debug=False,
        clients={},
    )
    server.name = b"localhost"
    server.get_client.return_value = None
    server.get_motd_lines.return_value = []
    clients = []
    for commands in [
        b"PASS secret\r\nNICK alice\r\nUSER alice * * :Alice\r\n",
        b"PASS secret\r\nNICK bob\r\nUSER bob * * :Bob\r\n",
        b"CAP LS\r\n",
        b"PASS secret\r\nCAP LS\r\nNICK carol\r\nUSER carol * * :Carol\r\n",
    ]:
        sock = Mock(spec=socket.socket)
        sock.getpeername.return_value = ("127.0.0.1", 12345)
        sock.fileno.return_value = 10
        sock.recv.return_value = commands
        client = Client(server, sock)
        server.clients[sock] = client
        clients.append(client)
        client.socket_readable_notification()

    sizes = [client.write_queue_size() for client in clients]
    with patch.object(clients[0].socket, "recv", return_value=b"WALLOPS :Hello\r\n"):
        clients[0].socket_readable_notification()

    received = [
        client.write_queue_size() > size for client, size in zip(clients, sizes)
    ]
    assert received == [True, True, False, False]


def test_quit_stops_processing_buffered_commands() -> None:
    server = Mock(ipv6=False, cloak="", password="", debug=False)
    sock = Mock(spec=socket.socket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    sock.recv.return_value = b"QUIT\r\nUSER alice * * :Alice\r\n"
    sock.fileno.return_value = 10

    def close() -> None:
        sock.fileno.return_value = -1

    sock.close.side_effect = close
    client = Client(server, sock)
    client.socket_readable_notification()

    sock.close.assert_called_once()
    server.remove_client.assert_called_once_with(client, b"Client quit")
    assert client.user == b""


def test_input_line_limit() -> None:
    token = b"x" * (510 - len(b"PING :"))
    oversized_inputs = [[b"x" * 511, b"x"], [b"x" * 512 + b"\n"]]
    for oversized in oversized_inputs:
        server = Mock(ipv6=False, cloak="", password="", debug=False)
        sock = Mock(spec=socket.socket)
        sock.getpeername.return_value = ("127.0.0.1", 12345)
        sock.fileno.return_value = 10
        chunks = [b"PING :" + token + b"\r", b"\nPING :next\n", *oversized]
        sock.recv.side_effect = chunks
        client = Client(server, sock)

        with patch.object(client, "_Client__handle_command") as handle_command:
            for _ in chunks[:-1]:
                client.socket_readable_notification()
                sock.close.assert_not_called()
            client.socket_readable_notification()

        assert handle_command.call_args_list == [
            call(b"PING", [token]),
            call(b"PING", [b"next"]),
        ]
        sock.close.assert_called_once()
        server.remove_client.assert_called_once_with(client, b"Input line too long")


def test_output_queue_limit_disconnects_only_overflowing_client() -> None:
    sock = Mock(spec=socket.socket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    other_socket = Mock(spec=socket.socket)
    other_client = Mock(spec=Client)
    other_client.read_event = selectors.EVENT_READ
    other_client.read_pending = False
    other_client.write_retry_event = 0
    other_client.write_queue_size.return_value = 1

    server = Server.__new__(Server)
    server.ipv6 = server.verbose = False
    server.cloak = server.password = ""
    server.logger = None
    server.nicknames = {}
    server.write_queue_overflows = set()
    server.tls_handshakes = {}
    client = Client(server, sock)
    server.clients = {sock: client, other_socket: other_client}

    def handle_read() -> None:
        client.message(b"x")
        assert client.write_queue_size() == 8
        sock.close.assert_not_called()

    other_client.socket_readable_notification.side_effect = handle_read
    read = selectors.EVENT_READ
    write = selectors.EVENT_WRITE
    ready = [(Mock(fileobj=other_socket), read | write), (Mock(fileobj=sock), write)]
    with (
        patch("miniircd.MAX_OUTPUT_QUEUE_BYTES", 8),
        patch("miniircd.selectors.PollSelector", create=True) as selector_type,
    ):
        client.message(b"abcdef")
        assert client.write_queue_size() == 8
        assert not server.write_queue_overflows
        selector = selector_type.return_value.__enter__.return_value
        selector.select.side_effect = [ready, KeyboardInterrupt]
        with pytest.raises(KeyboardInterrupt):
            server.run([])

    sock.send.assert_not_called()
    sock.close.assert_called_once()
    other_client.socket_writable_notification.assert_called_once()
    assert server.clients == {other_socket: other_client}
    assert not server.write_queue_overflows


def test_accept_retries_after_descriptor_exhaustion() -> None:
    listener = Mock(spec=socket.socket)
    other_listener = Mock(spec=socket.socket)
    existing_socket = Mock(spec=socket.socket)
    new_socket = Mock(spec=socket.socket)
    existing_client = Mock(spec=Client)
    existing_client.socket = existing_socket
    existing_client.read_event = selectors.EVENT_READ
    existing_client.read_pending = False
    existing_client.write_retry_event = 0
    existing_client.write_queue_size.return_value = 1
    listener.accept.side_effect = [
        OSError(errno.EMFILE, "Too many open files"),
        (new_socket, ("127.0.0.1", 12345)),
    ]

    server = Server.__new__(Server)
    server.clients = {existing_socket: existing_client}
    server.write_queue_overflows = set()
    server.tls_handshakes = {}
    server.ssl_context = None
    read = selectors.EVENT_READ
    read_write = read | selectors.EVENT_WRITE
    ready = [
        [(Mock(fileobj=listener), read)],
        [(Mock(fileobj=existing_socket), read_write)],
        [(Mock(fileobj=listener), read)],
        KeyboardInterrupt,
    ]
    with (
        patch("miniircd.selectors.PollSelector", create=True) as selector_type,
        patch("miniircd.time.monotonic", side_effect=[0.0, 0.0, 0.0, 0.0, 1.0, 1.0]),
        patch("miniircd.Client") as new_client,
        patch.object(server, "print_error") as print_error,
        patch.object(server, "print_info"),
    ):
        selector = selector_type.return_value.__enter__.return_value
        selector.select.side_effect = ready
        new_client.return_value.write_queue_size.return_value = 0
        with pytest.raises(KeyboardInterrupt):
            server.run([listener, other_listener])

    selector.select.assert_has_calls([call(10), call(1), call(10)])
    selector.register.assert_has_calls(
        [
            call(listener, read),
            call(other_listener, read),
            call(existing_socket, read_write),
            call(other_listener, read),
            call(existing_socket, read_write),
            call(listener, read),
            call(other_listener, read),
            call(existing_socket, read_write),
        ]
    )
    print_error.assert_called_once()
    existing_client.socket_readable_notification.assert_called_once()
    existing_client.socket_writable_notification.assert_called_once()
    assert listener.accept.call_count == 2
    assert server.clients[new_socket] is new_client.return_value


def test_accept_keeps_client_when_logging_fails() -> None:
    listener = Mock(spec=socket.socket)
    sock = Mock(spec=socket.socket)
    listener.accept.return_value = (sock, ("127.0.0.1", 12345))
    server = Server.__new__(Server)
    server.clients = {}
    server.ssl_context = None
    server.verbose = True
    logger = Mock()
    logger.info.side_effect = OSError
    server.logger = logger

    with (
        patch("miniircd.Client") as client,
        patch.object(sys, "stdout") as stdout,
    ):
        stdout.write.side_effect = BrokenPipeError
        assert server._handle_server_socket(listener)

    assert server.clients[sock] is client.return_value
    sock.close.assert_not_called()
    stdout.write.assert_called_once()
    logger.info.assert_called_once()


def test_debug_logging_failures_are_ignored() -> None:
    server = Server.__new__(Server)
    server.debug = True
    logger = Mock()
    logger.debug.side_effect = OSError
    server.logger = logger

    with patch.object(sys, "stdout") as stdout:
        stdout.write.side_effect = BrokenPipeError
        server.print_debug("Message")

    stdout.write.assert_called_once()
    logger.debug.assert_called_once_with("Message")


def test_tls_handshake_waits_for_socket_readiness() -> None:
    import ssl

    listener = Mock(spec=socket.socket)
    sock = Mock(spec=socket.socket)
    tls_socket = Mock(spec=ssl.SSLSocket)
    listener.accept.return_value = (sock, ("127.0.0.1", 12345))
    tls_context = Mock(spec=ssl.SSLContext)
    tls_context.wrap_socket.return_value = tls_socket
    tls_socket.do_handshake.side_effect = [ssl.SSLWantWriteError, None]
    server = Server.__new__(Server)
    server.clients = {}
    server.tls_handshakes = {}
    server.ssl_context = tls_context

    assert server._handle_server_socket(listener)
    sock.setblocking.assert_called_once_with(False)
    tls_context.wrap_socket.assert_called_once_with(
        sock, server_side=True, do_handshake_on_connect=False
    )
    tls_socket.do_handshake.assert_not_called()
    deadline, events, address = server.tls_handshakes[tls_socket]
    assert events == selectors.EVENT_READ

    server._advance_tls_handshake(tls_socket)
    assert server.tls_handshakes[tls_socket] == (
        deadline,
        selectors.EVENT_WRITE,
        address,
    )
    assert not server.clients

    with patch.object(server, "_add_client") as add_client:
        server._advance_tls_handshake(tls_socket)
    add_client.assert_called_once_with(tls_socket, address)
    tls_socket.setblocking.assert_not_called()
    assert not server.tls_handshakes


def test_tls_read_retries_without_disconnecting() -> None:
    import ssl

    server = Mock(ipv6=False, cloak="", password="", debug=False)
    sock = Mock(spec=ssl.SSLSocket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    sock.fileno.return_value = 10
    sock.recv.side_effect = [
        ssl.SSLWantWriteError,
        ssl.SSLWantReadError,
        b"NICK alice\r\n",
    ]
    server.get_client.return_value = None
    client = Client(server, sock, tls=True)

    client.socket_readable_notification()
    assert client.read_event == selectors.EVENT_WRITE
    client.socket_readable_notification()
    assert client.read_event == selectors.EVENT_READ
    client.socket_readable_notification()
    assert client.read_pending
    assert client.nickname == b"alice"
    sock.close.assert_not_called()


def test_tls_write_retries_with_original_bytes() -> None:
    import ssl

    sock = Mock(spec=ssl.SSLSocket)
    sock.getpeername.return_value = ("127.0.0.1", 12345)
    sock.send.side_effect = [ssl.SSLWantWriteError, ssl.SSLWantReadError, 3, 12]
    sock.recv.side_effect = ssl.SSLWantReadError
    server = Server.__new__(Server)
    server.ipv6 = server.debug = False
    server.cloak = server.password = ""
    server.tls_handshakes = {}
    server.write_queue_overflows = set()
    client = Client(server, sock, tls=True)
    server.clients = {sock: client}

    client.message(b"first")
    client.socket_writable_notification()
    client.message(b"second")
    client.read_pending = True

    read = selectors.EVENT_READ
    write = selectors.EVENT_WRITE
    key = Mock(fileobj=sock)
    with patch("miniircd.selectors.PollSelector", create=True) as selector_type:
        selector = selector_type.return_value.__enter__.return_value
        selector.select.side_effect = [
            [(key, write)],
            [(key, read)],
            [(key, write)],
            KeyboardInterrupt,
        ]
        with pytest.raises(KeyboardInterrupt):
            server.run([])

    selector.register.assert_has_calls(
        [
            call(sock, write),
            call(sock, read),
            call(sock, read | write),
            call(sock, read),
        ]
    )
    assert selector.select.call_args_list == [call(10), call(10), call(0), call(0)]
    assert sock.method_calls == [
        call.getpeername(),
        call.send(b"first\r\n"),
        call.send(b"first\r\n"),
        call.send(b"first\r\n"),
        call.recv(1024),
        call.send(b"st\r\nsecond\r\n"),
    ]
    assert client.write_queue_size() == 0


def test_reads_socket_with_high_file_descriptor() -> None:
    if sys.platform != "linux":
        pytest.skip("Checks the Linux select() descriptor limit")

    import fcntl
    import resource

    limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    if limit != resource.RLIM_INFINITY and limit <= 1024:
        pytest.skip("Open file limit is too low for a descriptor above 1023")

    reader, writer = socket.socketpair()
    with reader, writer:
        fd = fcntl.fcntl(reader, fcntl.F_DUPFD, 1024)
        with socket.socket(fileno=fd) as high_reader:
            server = Server.__new__(Server)
            client = Mock(spec=Client)
            client.read_event = selectors.EVENT_READ
            client.read_pending = False
            client.write_retry_event = 0
            client.write_queue_size.return_value = 0
            client.socket_readable_notification.side_effect = KeyboardInterrupt
            server.clients = {high_reader: client}
            server.write_queue_overflows = set()
            server.tls_handshakes = {}

            writer.sendall(b"x")
            with pytest.raises(KeyboardInterrupt):
                server.run([])

            client.socket_readable_notification.assert_called_once()


class ServerFixture:
    server_name = socket.getfqdn()[:63]
    state_dir: str | None

    def setup_method(self) -> None:
        self.start_server()

    def start_server(
        self,
        *,
        persistent: bool = False,
        password: str | None = None,
        pid_file: Path | None = None,
    ) -> None:
        if persistent:
            self.state_dir = tempfile.mkdtemp()
        else:
            self.state_dir = None
        pid = os.fork()
        if pid == 0:
            # Child.
            arguments = [
                "miniircd",
                # "--debug",
                f"--ports={SERVER_PORT}",
            ]
            if persistent:
                arguments.append(f"--state-dir={self.state_dir}")
            if password:
                arguments.append(f"--password={password}")
            if pid_file:
                arguments.append(f"--pid-file={pid_file}")
            os.execv("./miniircd", arguments)
        # Parent.
        self.child_pid = pid
        self.connections: dict[str, IO[str]] = {}  # nick -> fp

    def connect(self, nick: str, password: str | None = None) -> None:
        assert nick not in self.connections
        s = socket.socket()
        tries_left = 100
        while tries_left > 0:
            try:
                s.connect(("localhost", SERVER_PORT))
                break
            except OSError:
                tries_left -= 1
                time.sleep(0.01)
        self.connections[nick] = s.makefile(mode="rw")
        if password is not None:
            self.send(nick, f"PASS {password}")
        self.send(nick, f"NICK {nick}")
        self.send(nick, f"USER {nick} * * {nick}")
        self.expect(nick, rf":local\S+ 001 {nick} :.*")
        self.expect(nick, rf":local\S+ 002 {nick} :.*")
        self.expect(nick, rf":local\S+ 003 {nick} :.*")
        self.expect(nick, rf":local\S+ 004 {nick} .*")
        self.expect(nick, rf":local\S+ 251 {nick} :.*")
        self.expect(nick, rf":local\S+ 422 {nick} :.*")

    def shut_down(self) -> None:
        os.kill(self.child_pid, signal.SIGTERM)
        os.waitpid(self.child_pid, 0)
        if self.state_dir:
            try:
                shutil.rmtree(self.state_dir)
            except OSError:
                pass

    def teardown_method(self) -> None:
        self.shut_down()
        for x in self.connections.values():
            x.close()

    def send(self, nick: str, message: str) -> None:
        self.connections[nick].write(message + "\r\n")
        self.connections[nick].flush()

    def expect(self, nick: str, regexp: str) -> None:
        def timeout_handler(_signum: int, _frame: FrameType | None) -> None:
            raise AssertionError(f"timeout while waiting for {regexp!r}")

        signal.signal(signal.SIGALRM, timeout_handler)
        signal.alarm(1)  # Give the server 1 second to respond
        line = self.connections[nick].readline().rstrip("\r\n")
        signal.alarm(0)  # Cancel the alarm
        regexp = f"^{regexp}$".replace(r"local\S+", re.escape(self.server_name))
        m = re.match(regexp, line)
        assert m is not None, f"Regexp {regexp!r} didn't match {line!r}"


def test_sigterm_removes_pid_file(tmp_path: Path) -> None:
    pid_file = tmp_path / "miniircd.pid"
    server = ServerFixture()
    server.start_server(pid_file=pid_file)
    try:
        server.connect("apa")
        assert pid_file.is_file()
    finally:
        server.teardown_method()
    assert not pid_file.exists()


class TwoClientsTwoChannelsFixture(ServerFixture):
    def setup_method(self) -> None:
        super().setup_method()
        try:
            self.connect("apa")
            self.send("apa", "JOIN #fisk,#brugd")
            self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
            self.expect("apa", r":local\S+ 331 apa #fisk :.*")
            self.expect("apa", r":local\S+ 353 apa = #fisk :apa")
            self.expect("apa", r":local\S+ 366 apa #fisk :.*")
            self.expect("apa", r":apa!apa@127.0.0.1 JOIN #brugd")
            self.expect("apa", r":local\S+ 331 apa #brugd :.*")
            self.expect("apa", r":local\S+ 353 apa = #brugd :apa")
            self.expect("apa", r":local\S+ 366 apa #brugd :.*")

            self.connect("lemur")
            self.send("lemur", "JOIN #fisk,#brugd unused1,unused2")
            self.expect("lemur", r":lemur!lemur@127.0.0.1 JOIN #fisk")
            self.expect("lemur", r":local\S+ 331 lemur #fisk :.*")
            self.expect("lemur", r":local\S+ 353 lemur = #fisk :apa lemur")
            self.expect("lemur", r":local\S+ 366 lemur #fisk :.*")
            self.expect("lemur", r":lemur!lemur@127.0.0.1 JOIN #brugd")
            self.expect("lemur", r":local\S+ 331 lemur #brugd :.*")
            self.expect("lemur", r":local\S+ 353 lemur = #brugd :apa lemur")
            self.expect("lemur", r":local\S+ 366 lemur #brugd :.*")

            self.expect("apa", r":lemur!lemur@127.0.0.1 JOIN #fisk")
            self.expect("apa", r":lemur!lemur@127.0.0.1 JOIN #brugd")
        except Exception:
            self.teardown_method()
            raise


class TestBasicStuff(ServerFixture):
    def test_registration(self) -> None:
        self.connect("apa")

    def test_names_does_not_create_channel(self) -> None:
        self.connect("apa")
        self.send("apa", "NAMES #missing")
        self.expect("apa", r":local\S+ 366 apa #missing :End of NAMES list")
        self.send("apa", "LIST #missing")
        self.expect("apa", r":local\S+ 323 apa :End of LIST")

    def test_who_for_nonexistent_channel(self) -> None:
        self.connect("apa")
        self.send("apa", "WHO #missing")
        self.expect("apa", r":local\S+ 315 apa #missing :End of WHO list")

    def test_bad_ping(self) -> None:
        self.connect("apa")
        self.send("apa", "PING")
        self.expect("apa", r"\S+ 409 apa :.*")

    def test_good_ping(self) -> None:
        self.connect("apa")
        self.send("apa", "PING :fisk")
        self.expect("apa", r":local\S+ PONG \S+ :fisk")

    def test_unknown_command(self) -> None:
        self.connect("apa")
        self.send("apa", "FISK fisk")
        self.expect("apa", r":local\S+ 421 apa FISK :.*")

    def test_away(self) -> None:
        self.connect("apa")
        self.send("apa", "AWAY :gone fishing")
        # Currently no reply.

    def test_argumentless_away(self) -> None:
        self.connect("apa")
        self.send("apa", "AWAY")
        # Currently no reply.

    def test_argumentless_join(self) -> None:
        self.connect("apa")
        self.send("apa", "JOIN")
        self.expect("apa", r":local\S+ 461 apa JOIN :Not enough parameters")

    def test_argumentless_list(self) -> None:
        self.connect("apa")
        self.send("apa", "LIST")
        self.expect("apa", r":local\S+ 323 apa :End of LIST")

    def test_argumentless_mode(self) -> None:
        self.connect("apa")
        self.send("apa", "MODE")
        self.expect("apa", r":local\S+ 461 apa MODE :Not enough parameters")

    def test_argumentless_motd(self) -> None:
        self.connect("apa")
        self.send("apa", "MOTD")
        self.expect("apa", r":local\S+ 422 apa :MOTD File is missing")

    def test_argumentless_nick(self) -> None:
        self.connect("apa")
        self.send("apa", "NICK")
        self.expect("apa", r":local\S+ 431 :No nickname given")

    def test_argumentless_notice(self) -> None:
        self.connect("apa")
        self.send("apa", "NOTICE")
        self.expect("apa", r":local\S+ 411 apa :No recipient given \(NOTICE\)")

    def test_privmsg_to_user(self) -> None:
        self.connect("apa")
        self.connect("lemur")
        self.send("apa", "PRIVMSG lemur :fisk")
        self.expect("lemur", r":apa!apa@127.0.0.1 PRIVMSG lemur :fisk")

        message = "PRIVMSG lemur :"
        message += "x" * (510 - len(message))
        self.send("apa", message)
        self.expect("lemur", re.escape(f":apa!apa@127.0.0.1 {message}"[:510]))

    def test_privmsg_to_nobody(self) -> None:
        self.connect("apa")
        self.send("apa", "PRIVMSG lemur :fisk")
        self.expect("apa", r":local\S+ 401 apa lemur :.*")

    def test_notice_to_user(self) -> None:
        self.connect("apa")
        self.connect("lemur")
        self.send("apa", "NOTICE lemur :fisk")
        self.expect("lemur", r":apa!apa@127.0.0.1 NOTICE lemur :fisk")

    def test_notice_to_nobody(self) -> None:
        self.connect("apa")
        self.send("apa", "NOTICE lemur :fisk")
        self.expect("apa", r":local\S+ 401 apa lemur :.*")

    def test_join_and_part_one_user(self) -> None:
        self.connect("apa")

        self.send("apa", "LIST")
        self.expect("apa", r":local\S+ 323 apa :.*")

        self.send("apa", "JOIN #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
        self.expect("apa", r":local\S+ 331 apa #fisk :.*")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa")
        self.expect("apa", r":local\S+ 366 apa #fisk :.*")

        self.send("apa", "LIST")
        self.expect("apa", r":local\S+ 322 apa #fisk 1 :")
        self.expect("apa", r":\S+ 323 apa :.*")

        self.send("apa", "PART #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 PART #fisk :apa")

        self.send("apa", "LIST")
        self.expect("apa", r":\S+ 323 apa :.*")

    def test_join_and_part_two_users(self) -> None:
        self.connect("apa")
        self.send("apa", "JOIN #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
        self.expect("apa", r":local\S+ 331 apa #fisk :.*")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa")
        self.expect("apa", r":local\S+ 366 apa #fisk :.*")

        self.connect("lemur")
        self.send("lemur", "JOIN #fisk")
        self.expect("lemur", r":lemur!lemur@127.0.0.1 JOIN #fisk")
        self.expect("lemur", r":local\S+ 331 lemur #fisk :.*")
        self.expect("lemur", r":local\S+ 353 lemur = #fisk :apa lemur")
        self.expect("lemur", r":local\S+ 366 lemur #fisk :.*")
        self.expect("apa", r":lemur!lemur@127.0.0.1 JOIN #fisk")

        self.send("lemur", "PART #fisk :boa")
        self.expect("lemur", r":lemur!lemur@127.0.0.1 PART #fisk :boa")
        self.expect("apa", r":lemur!lemur@127.0.0.1 PART #fisk :boa")

    def nicks_per_names_reply(self, nick: str) -> int:
        prefix = f":{self.server_name} 353 {nick} = #fisk :"
        available = 512 - len(prefix.encode()) - len(b"\r\n")
        # Each nickname after the first needs a leading space.
        return (available + 1) // (len(nick.encode()) + 1)

    def test_join_and_name_many_users(self) -> None:
        base_nick = "A" * 49
        one_line = self.nicks_per_names_reply(f"{base_nick}0")
        nick_list_one = []
        for i in range(one_line):
            long_nick = f"{base_nick}{i}"
            nick_list_one.append(long_nick)
            self.connect(long_nick)
            self.send(long_nick, "JOIN #fisk")
            self.expect(long_nick, rf":{long_nick}!{long_nick}@127.0.0.1 JOIN #fisk")
            self.expect(long_nick, rf":local\S+ 331 {long_nick} #fisk :.*")
            nicks = " ".join(nick_list_one)
            self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks}")
            self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")

        nick_list_two = []
        for i in range(10 - one_line):
            long_nick = f"{base_nick}{one_line + i}"
            nick_list_two.append(long_nick)
            self.connect(long_nick)
            self.send(long_nick, "JOIN #fisk")
            self.expect(long_nick, rf":{long_nick}!{long_nick}@127.0.0.1 JOIN #fisk")
            self.expect(long_nick, rf":local\S+ 331 {long_nick} #fisk :.*")
            nicks_one = " ".join(nick_list_one)
            self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_one}")
            nicks_two = " ".join(nick_list_two)
            self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_two}")
            self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")

    def test_join_and_request_names(self) -> None:
        base_nick = "A" * 49
        one_line = self.nicks_per_names_reply(f"{base_nick}0")
        nick_list_one = []
        for i in range(one_line):
            long_nick = f"{base_nick}{i}"
            nick_list_one.append(long_nick)
            self.connect(long_nick)
            self.send(long_nick, "JOIN #fisk")

        nick_list_two = []
        for i in range(10 - one_line):
            long_nick = f"{base_nick}{one_line + i}"
            nick_list_two.append(long_nick)
            self.connect(long_nick)
            self.send(long_nick, "JOIN #fisk")

        nicks_one = " ".join(nick_list_one)
        nicks_two = " ".join(nick_list_two)
        self.expect(long_nick, rf":{long_nick}!{long_nick}@127.0.0.1 JOIN #fisk")
        self.expect(long_nick, rf":local\S+ 331 {long_nick} #fisk :.*")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_one}")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_two}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")

        # Request for one channel
        self.send(long_nick, "NAMES #fisk")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_one}")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_two}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")

        # Request no channel
        self.send(long_nick, "NAMES")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_one}")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_two}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")

        # Request for multiple channels
        self.send(long_nick, "JOIN #test")
        self.expect(long_nick, rf":{long_nick}!{long_nick}@127.0.0.1 JOIN #test")
        self.expect(long_nick, rf":local\S+ 331 {long_nick} #test :.*")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #test :{long_nick}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #test :.*")
        self.send(long_nick, "NAMES #fisk,#test")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_one}")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #fisk :{nicks_two}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #fisk :.*")
        self.expect(long_nick, rf":local\S+ 353 {long_nick} = #test :{long_nick}")
        self.expect(long_nick, rf":local\S+ 366 {long_nick} #test :.*")

    def test_ison(self) -> None:
        self.connect("apa")
        self.send("apa", "ISON apa lemur")
        self.expect("apa", r":local\S+ 303 apa :apa")

        self.connect("lemur")
        self.send("apa", "ISON apa lemur")
        self.expect("apa", r":local\S+ 303 apa :apa lemur")

    def test_lusers(self) -> None:
        self.connect("apa")
        self.connect("lemur")
        self.send("apa", "lusers")
        self.expect(
            "apa", r":local\S+ 251 apa :There are 2 users and 0 services on 1 server"
        )
        self.expect("apa", r":local\S+ 255 apa :I have 2 clients and 0 servers")


class TestTwoChannelsStuff(TwoClientsTwoChannelsFixture):
    def test_privmsg_to_channel(self) -> None:
        self.send("apa", "PRIVMSG #fisk :lax")
        self.expect("lemur", r":apa!apa@127.0.0.1 PRIVMSG #fisk :lax")

    def test_notice_to_channel(self) -> None:
        self.send("apa", "NOTICE #fisk :lax")
        self.expect("lemur", r":apa!apa@127.0.0.1 NOTICE #fisk :lax")

    def test_get_empty_topic(self) -> None:
        self.send("apa", "TOPIC #fisk")
        self.expect("apa", r":local\S+ 331 apa #fisk :.*")

    def test_topic_outside_channel(self) -> None:
        self.send("apa", "TOPIC #other")
        self.expect("apa", r":local\S+ 442 apa #other :You're not on that channel")

    def test_set_topic(self) -> None:
        self.send("apa", "TOPIC #fisk :sill")
        self.expect("apa", r":apa!apa@127.0.0.1 TOPIC #fisk :sill")
        self.expect("lemur", r":apa!apa@127.0.0.1 TOPIC #fisk :sill")

        self.send("apa", "LIST")
        self.expect("apa", r":local\S+ 322 apa #brugd 2 :")
        self.expect("apa", r":local\S+ 322 apa #fisk 2 :sill")
        self.expect("apa", r":\S+ 323 apa :.*")

    def test_get_topic(self) -> None:
        self.send("apa", "TOPIC #fisk :sill")
        self.expect("apa", r":apa!apa@127.0.0.1 TOPIC #fisk :sill")
        self.expect("lemur", r":apa!apa@127.0.0.1 TOPIC #fisk :sill")
        self.send("lemur", "TOPIC #fisk")
        self.expect("lemur", r":local\S+ 332 lemur #fisk :sill")

    def test_channel_key(self) -> None:
        self.send("apa", "MODE #fisk +k nors")
        self.expect("apa", r":apa!apa@127.0.0.1 MODE #fisk \+k nors")
        self.expect("lemur", r":apa!apa@127.0.0.1 MODE #fisk \+k nors")

        self.send("apa", "NAMES #fisk")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa lemur")
        self.expect("apa", r":local\S+ 366 apa #fisk :End of NAMES list")

        self.send("apa", "PART #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 PART #fisk :apa")
        self.expect("lemur", r":apa!apa@127.0.0.1 PART #fisk :apa")

        self.send("apa", "MODE #fisk -k")
        self.expect("apa", r":local\S+ 442 apa #fisk :You're not on that channel")

        self.send("apa", "MODE #fisk +k boa")
        self.expect("apa", r":local\S+ 442 apa #fisk :You're not on that channel")

        self.send("apa", "JOIN #fisk")
        self.expect("apa", r":local\S+ 475 apa #fisk :.*")

        self.send("apa", "JOIN #fisk nors")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
        self.expect("apa", r":local\S+ 331 apa #fisk :.*")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa lemur")
        self.expect("apa", r":local\S+ 366 apa #fisk :.*")
        self.expect("lemur", r":apa!apa@127.0.0.1 JOIN #fisk")

        self.send("apa", "MODE #fisk")
        self.expect("apa", r":local\S+ 324 apa #fisk \+k nors")

    def test_whois(self) -> None:
        self.send("apa", "WHOIS bepa")
        self.expect("apa", r":local\S+ 401 apa bepa :No such nick")

        self.send("apa", "WHOIS apa")
        self.expect("apa", r":local\S+ 311 apa apa apa .+? \* :apa")
        self.expect("apa", r":local\S+ 312 apa apa .+")
        self.expect("apa", r":local\S+ 319 apa apa :#fisk #brugd ")
        self.expect("apa", r":local\S+ 318 apa apa :End of WHOIS list")

        self.send("apa", "PART #fisk,#brugd")
        self.expect("apa", r":apa!apa@127.0.0.1 PART #fisk :apa")
        self.expect("apa", r":apa!apa@127.0.0.1 PART #brugd :apa")

        self.send("apa", "WHOIS apa")
        self.expect("apa", r":local\S+ 311 apa apa apa .+? \* :apa")
        self.expect("apa", r":local\S+ 312 apa apa .+")
        self.expect("apa", r":local\S+ 319 apa apa :")
        self.expect("apa", r":local\S+ 318 apa apa :End of WHOIS list")


class TestPersistentState(ServerFixture):
    def setup_method(self) -> None:
        self.start_server(persistent=True)

    def test_bad_channel_state_leaves_channel_unavailable(self) -> None:
        assert self.state_dir is not None
        self.connect("apa")
        state_dir = Path(self.state_dir)
        damaged_state = state_dir / "#damaged.state"
        damaged_state.write_text("topic = b'Incomplete'\n", encoding="ascii")
        (state_dir / "#unreadable.state").mkdir()

        self.send("apa", "JOIN #damaged,#unreadable")
        self.expect("apa", r":local\S+ 403 apa #damaged :.*")
        self.expect("apa", r":local\S+ 403 apa #unreadable :.*")

        damaged_state.write_text(
            "topic = 'Legacy topic'\nkey = 'secret'\n", encoding="ascii"
        )
        self.send("apa", "JOIN #damaged")
        self.expect("apa", r":local\S+ 475 apa #damaged :.*")
        self.send("apa", "JOIN #damaged secret")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #damaged")
        self.expect("apa", r":local\S+ 332 apa #damaged :Legacy topic")

    def test_persistent_channel_state(self) -> None:
        self.connect("apa")

        self.send("apa", "JOIN #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
        self.expect("apa", r":local\S+ 331 apa #fisk :.*")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa")
        self.expect("apa", r":local\S+ 366 apa #fisk :.*")

        self.send("apa", "TOPIC #fisk :molusk")
        self.expect("apa", r":apa!apa@127.0.0.1 TOPIC #fisk :molusk")

        self.send("apa", "MODE #fisk +k sku,nk")
        self.expect("apa", r":apa!apa@127.0.0.1 MODE #fisk \+k skunk")

        self.send("apa", "MODE #fisk +k ,,,")

        self.send("apa", "PART #fisk")
        self.expect("apa", r":apa!apa@127.0.0.1 PART #fisk :apa")

        self.send("apa", "MODE #fisk")
        self.expect("apa", r":local\S+ 403 apa #fisk :.*")

        self.send("apa", "JOIN #fisk")
        self.expect("apa", r":local\S+ 475 apa #fisk :.*")

        self.send("apa", "LIST")
        self.expect("apa", r":local\S+ 323 apa :End of LIST")

        self.send("apa", "JOIN #fisk skunk")
        self.expect("apa", r":apa!apa@127.0.0.1 JOIN #fisk")
        self.expect("apa", r":local\S+ 332 apa #fisk :molusk")
        self.expect("apa", r":local\S+ 353 apa = #fisk :apa")
        self.expect("apa", r":local\S+ 366 apa #fisk :.*")

        self.send("apa", "MODE #fisk")
        self.expect("apa", r":local\S+ 324 apa #fisk \+k skunk")


class TestPassword(ServerFixture):
    def setup_method(self) -> None:
        self.start_server(password="krokodil")

    def test_no_password(self) -> None:
        try:
            self.connect("apa")
        except AssertionError:
            pass
        else:
            raise AssertionError

    def test_password(self) -> None:
        self.connect("apa", "krokodil")
