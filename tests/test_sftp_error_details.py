"""Every `OSError` carries what it knows: the server's reason as `strerror` and
the path as `filename`, also for a failure SFTPv3 gives no status of its own
(which keeps `errno` unset), and `errno` for a request that timed out."""

from __future__ import annotations

import asyncio
import errno

import pytest

import sftp_support


@pytest.fixture
def path(kind, flavor, sftp_root, sftp_loopback, backends):
    (sftp_root / "file").write_bytes(b"abc")
    backend = sftp_support.make_backend(kind, sftp_loopback)
    backends.append(backend)
    return sftp_support.make_path(flavor, sftp_loopback, backend, "file")


def failing(wire, request_name):
    """The server answers `request_name` with a generic failure."""
    asyncssh = pytest.importorskip("asyncssh")

    def fail(server, *args):
        raise asyncssh.SFTPFailure("the reason")

    wire.before[request_name] = fail


def check(error, filename):
    assert type(error) is OSError
    # SFTPv3 has no code for it.
    assert error.errno is None
    assert error.strerror == "the reason"
    assert error.filename == filename
    assert "the reason" in str(error) and filename in str(error)


@pytest.mark.parametrize(
    "request_name, call",
    [
        ("remove", lambda path: path.unlink()),
        ("stat", lambda path: path.stat()),
        ("setstat", lambda path: path.chmod(0o600)),
    ],
    ids=["unlink", "stat", "chmod"],
)
def test_a_generic_failure_says_why_and_about_what(path, sftp_wire, request_name, call):
    failing(sftp_wire, request_name)

    with pytest.raises(OSError) as raised:
        call(path)

    check(raised.value, str(path))


@pytest.mark.parametrize(
    "request_name, call",
    [
        ("read", lambda path: path.read_bytes()),
        ("write", lambda path: path.write_bytes(b"new")),
    ],
    ids=["read", "write"],
)
def test_a_failed_transfer_names_the_remote_file(path, sftp_wire, request_name, call):
    failing(sftp_wire, request_name)

    with pytest.raises(OSError) as raised:
        call(path)

    check(raised.value, "/file")


@pytest.mark.parametrize("request_name", ["read", "write"])
def test_a_failed_async_transfer_names_the_remote_file(
    request_name, sftp_root, sftp_wire, sftp_loopback, backends
):
    pytest.importorskip("asyncssh")
    pytest.importorskip("sftppath._async", exc_type=ImportError)
    from aio import run

    from sftppath import AsyncSFTPPath

    (sftp_root / "file").write_bytes(b"abc")
    backend = sftp_support.make_backend("asyncssh", sftp_loopback)
    backends.append(backend)
    failing(sftp_wire, request_name)

    async def transfer():
        async with AsyncSFTPPath("/file", backend=backend) as file:
            if request_name == "read":
                await file.read_bytes()
            else:
                await file.write_bytes(b"new")

    with pytest.raises(OSError) as raised:
        run(transfer())

    check(raised.value, "/file")


def test_a_request_that_times_out_has_an_errno():
    pytest.importorskip("asyncssh")
    from sftppath._asyncssh import _loop

    with pytest.raises(TimeoutError) as raised:
        _loop._run(asyncio.sleep(30), 0.01)

    assert raised.value.errno == errno.ETIMEDOUT
    assert "did not complete within 0.01 seconds" in raised.value.strerror
