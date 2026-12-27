"""The backend an `sftp:` path uses when it is given none: one per backend class
and `ssh_config` in the process, so paths built separately share their
connections, and only paths that log in the same way do.

The counting server is `tests/sftp_loopback.py`'s, on 127.0.0.1; its host key is
in the known_hosts file of the session's home, so the default backend is used
exactly as a program would get it.
"""

from __future__ import annotations

import gc
import os
import signal
import threading
import time
import warnings

import pytest

pytest.importorskip("uripath")

import sftppath
import sftppath.uri
from sftp_loopback import ANY_PASSWORD
from sftppath.uri import SFTPURIPath
from uripath import URIPath


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A home directory holding only an `.ssh` this test writes to."""
    path = tmp_path / "home"
    (path / ".ssh").mkdir(parents=True)
    monkeypatch.setenv("HOME", str(path))
    monkeypatch.setenv("USERPROFILE", str(path))
    return path


class _NoAgent:
    """paramiko's ssh-agent with no key in it."""

    def get_keys(self):
        return ()

    def close(self):
        pass


@pytest.fixture
def selected(kind, monkeypatch):
    """`SFTPPATH_BACKEND` set to the library under test, with no ssh-agent: a
    default backend would otherwise offer the keys of the developer's, which on
    Windows needs no environment variable to be found."""
    monkeypatch.setenv("SFTPPATH_BACKEND", kind)
    monkeypatch.setattr(sftppath._select, "_resolved_backend_cls", None)
    if kind == "paramiko":
        monkeypatch.setattr("paramiko.client.Agent", _NoAgent)
    else:

        async def no_keys(*args, **kwargs):
            return []

        monkeypatch.setattr("asyncssh.agent.SSHAgentClient.get_keys", no_keys)
    return kind


def trust(home, *servers):
    (home / ".ssh" / "known_hosts").write_text(
        "".join(server.known_hosts_line() for server in servers)
    )


def test_separately_built_paths_share_one_connection(
    selected, home, sftp_root, sftp_loopback
):
    (sftp_root / "a.txt").write_bytes(b"a")
    trust(home, sftp_loopback)

    for _ in range(4):
        assert URIPath(sftp_loopback.url("a.txt")).read_bytes() == b"a"
        gc.collect()

    assert sftp_loopback.connections == 1


def test_each_account_has_a_connection_of_its_own(
    selected, home, sftp_root, sftp_wire, sftp_loopbacks
):
    server = sftp_loopbacks(sftp_root, sftp_wire, password=ANY_PASSWORD)
    trust(home, server)
    accounts = [("a", "one"), ("a", "two"), ("b", "one")]

    for _ in range(2):
        for user, password in accounts:
            URIPath(server.url(user=user, password=password)).stat()

    assert server.connections == len(accounts)
    assert server.logins == accounts


def test_each_server_has_a_connection_of_its_own(
    selected, home, sftp_root, sftp_loopbacks
):
    first = sftp_loopbacks(sftp_root)
    second = sftp_loopbacks(sftp_root)
    trust(home, first, second)

    for _ in range(2):
        URIPath(first.url()).stat()
        URIPath(second.url()).stat()

    assert (first.connections, second.connections) == (1, 1)


def test_each_ssh_config_reaches_the_server_it_names(
    selected, home, tmp_path, sftp_loopbacks
):
    servers = []
    for name in ("one", "two"):
        root = tmp_path / name
        root.mkdir()
        (root / "who").write_text(name)
        servers.append(sftp_loopbacks(root))
    trust(home, *servers)
    configs = []
    for name, server in zip(("one", "two"), servers):
        config = tmp_path / f"config-{name}"
        config.write_text(f"Host 127.0.0.1\n  Port {server.port}\n")
        configs.append(str(config))

    for _ in range(2):
        for name, config in zip(("one", "two"), configs):
            path = URIPath("sftp://x:x@127.0.0.1/who", ssh_config=config)
            assert path.read_text() == name

    assert [server.connections for server in servers] == [1, 1]


def test_there_is_one_default_backend_per_backend_class_and_ssh_config(
    tmp_path, monkeypatch
):
    monkeypatch.chdir(tmp_path)
    config = tmp_path / "config"

    def backend(cls=SFTPURIPath, **kwargs):
        return cls("sftp://u@host/x", **kwargs).backend

    class _Pinned(SFTPURIPath):
        __slots__ = ()
        _default_backend_cls = sftppath.BaseSFTPBackend

    default = backend()
    assert URIPath("sftp://v@other:2222/y").backend is default
    assert backend(ssh_config=None) is backend(ssh_config=None)
    assert backend(ssh_config=None) is not default
    assert backend(ssh_config=str(config)) is backend(ssh_config=config)
    assert backend(ssh_config="config") is backend(ssh_config=config)
    assert backend(ssh_config=str(config)) is not default
    assert backend(ssh_config=[config]) is backend(ssh_config=(str(config),))
    assert backend(ssh_config=[config]) is not backend(ssh_config=[config, "more"])
    assert backend(_Pinned) is backend(_Pinned)
    assert backend(_Pinned) is not default


def test_a_relative_ssh_config_is_read_from_the_directory_it_was_named_in(
    tmp_path, monkeypatch
):
    for name in ("one", "two"):
        (tmp_path / name).mkdir()
    monkeypatch.chdir(tmp_path / "one")
    first = URIPath("sftp://host/", ssh_config="config").backend
    monkeypatch.chdir(tmp_path / "two")

    assert URIPath("sftp://host/", ssh_config="config").backend is not first


def test_an_ssh_config_that_can_be_read_once_is_not_shared():
    first = URIPath("sftp://host/", ssh_config=iter(["config"])).backend
    second = URIPath("sftp://host/", ssh_config=iter(["config"])).backend

    assert first is not second


def test_a_list_given_as_ssh_config_is_not_changed_through_another_path(tmp_path):
    given = [str(tmp_path / "config")]
    backend = URIPath("sftp://host/", ssh_config=given).backend
    given.append(str(tmp_path / "other"))

    assert backend.options["ssh_config"] == [str(tmp_path / "config")]


@pytest.mark.parametrize("shared", [False, True], ids=["supplied", "default"])
def test_userinfos_that_read_the_same_are_still_two_accounts(shared):
    # "a:b" with password "c", and "a" with password "b:c".
    first = URIPath("sftp://a%3Ab:c@host/")
    second = URIPath("sftp://a:b%3Ac@host/")
    one = first.backend
    other = second.backend if shared else one

    logins = [
        (backend.user, backend.password)
        for backend in (one.backend_for(first.source), other.backend_for(second.source))
    ]

    assert logins == [("a:b", "c"), ("a", "b:c")]


def test_threads_share_the_default_backend(selected, home, sftp_root, sftp_loopback):
    trust(home, sftp_loopback)
    count = 8
    barrier = threading.Barrier(count)
    seen, failed = [], []

    def work():
        try:
            barrier.wait(10)
            path = URIPath(sftp_loopback.url())
            path.stat()
            seen.append(path.backend.backend_for(path.source))
        except BaseException as error:
            failed.append(error)

    threads = [threading.Thread(target=work) for _ in range(count)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(60)

    assert not failed
    assert len(seen) == count
    assert len({id(backend) for backend in seen}) == 1
    # paramiko's client belongs to the thread that opened it.
    expected = 1 if selected == "asyncssh" else count
    assert sftp_loopback.connections == expected


def test_closing_the_default_backend_closes_its_connections_and_reconnects(
    selected, home, sftp_loopback
):
    trust(home, sftp_loopback)
    path = URIPath(sftp_loopback.url())
    path.stat()

    path.backend.close()
    URIPath(sftp_loopback.url()).stat()

    assert sftp_loopback.connections == 2


def in_a_forked_child(work) -> str:
    """What `work()` returns in a `fork()`ed child, or the `repr()` of what it
    raised there."""
    reader, writer = os.pipe()
    with warnings.catch_warnings():
        # CPython warns about forking a process that has threads.
        warnings.simplefilter("ignore", DeprecationWarning)
        pid = os.fork()
    if pid == 0:
        try:
            try:
                answer = str(work())
            except BaseException as error:
                answer = repr(error)
            os.write(writer, answer.encode("utf-8", "replace"))
        finally:
            os._exit(0)
    os.close(writer)
    deadline = time.monotonic() + 60
    while os.waitpid(pid, os.WNOHANG) == (0, 0):
        if time.monotonic() > deadline:
            os.kill(pid, signal.SIGKILL)
            os.waitpid(pid, 0)
            os.close(reader)
            return "the child did not finish"
        time.sleep(0.05)
    with os.fdopen(reader, "rb") as stream:
        return stream.read().decode("utf-8", "replace")


@pytest.mark.skipif(not hasattr(os, "fork"), reason="this platform cannot fork")
@pytest.mark.parametrize("built", ["before the fork", "in the child"])
def test_a_forked_child_opens_a_connection_of_its_own(
    selected, home, sftp_root, sftp_loopback, built
):
    (sftp_root / "a.txt").write_bytes(b"a")
    trust(home, sftp_loopback)
    parent = URIPath(sftp_loopback.url("a.txt"))
    assert parent.read_bytes() == b"a"

    def work():
        path = parent
        if built == "in the child":
            path = URIPath(sftp_loopback.url("a.txt"))
        return path.read_bytes()

    assert in_a_forked_child(work) == "b'a'"
    assert sftp_loopback.connections == 2
    # The parent's connection was neither used nor closed by the child.
    assert parent.read_bytes() == b"a"
    assert sftp_loopback.connections == 2
