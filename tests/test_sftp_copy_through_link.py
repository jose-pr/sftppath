"""A directory copied into itself through a symlink on the server is refused, as
it is on a local filesystem: by the walk of each backend, on both classes of
path, with one `resolve()` of each side for the whole copy."""

from __future__ import annotations

import errno
import os

import pytest

import sftp_support
from sftppath import SFTPPath


@pytest.fixture
def sftp_loopback(sftp_root, sftp_wire, sftp_loopbacks):
    """The counting server, answering `readlink` with what the link says:
    the `SFTPServer` of an older asyncssh refuses a relative one under a
    root."""
    asyncssh = pytest.importorskip("asyncssh")
    from sftp_loopback import counting_server_class

    class RelativeLinks(asyncssh.SFTPServer):
        def readlink(self, path):
            local = sftp_root / os.fsdecode(path).lstrip("/")
            return os.fsencode(os.readlink(local))

    return sftp_loopbacks(
        sftp_root,
        sftp_wire,
        server_class=counting_server_class(sftp_wire, RelativeLinks),
    )


@pytest.fixture(autouse=True)
def _shallow(sftp_wire):
    """The server refuses a directory deeper than any copy here makes, so a
    copy that nests into itself fails at once."""

    def refuse(server, path, *args):
        if path.count(b"/") > 8:
            raise PermissionError("nested too deep")

    sftp_wire.before["mkdir"] = refuse


def patch_resolve(monkeypatch, path, replacement):
    """`replacement(original, self, strict)` for `resolve()` of the class of
    `path` and of `SFTPPath`, which a native walk of a URI path asks."""
    for cls in {type(path), SFTPPath}:

        def resolve(self, strict=False, original=cls.resolve):
            return replacement(original, self, strict)

        monkeypatch.setattr(cls, "resolve", resolve)


def build(root):
    """`d` holding `a` and `sub/b`, `ln` pointing at `d`, `other`."""
    (root / "d" / "sub").mkdir(parents=True)
    (root / "d" / "a").write_bytes(b"a")
    (root / "d" / "sub" / "b").write_bytes(b"b")
    (root / "other").mkdir()
    try:
        os.symlink("d", root / "ln", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("this system cannot make symlinks")


def tree(root):
    return sorted(
        os.path.relpath(os.path.join(top, name), root).replace(os.sep, "/")
        for top, folders, files in os.walk(root)
        for name in folders + files
    )


@pytest.fixture
def at(kind, flavor, sftp_root, sftp_loopback, backends):
    """`at(rel)`: the path `rel` of a server holding `build()`'s tree."""
    build(sftp_root)
    backend = sftp_support.make_backend(kind, sftp_loopback)
    backends.append(backend)
    return lambda rel: sftp_support.make_path(flavor, sftp_loopback, backend, rel)


@pytest.mark.parametrize(
    "source, target",
    [
        ("d", "ln/sub/x"),
        ("d", "ln/x"),
        ("ln", "d/sub/x"),
        ("d/sub", "ln/sub/x"),
        ("d", "ln"),
    ],
)
def test_a_copy_into_itself_through_a_link_is_refused(at, sftp_root, source, target):
    before = tree(sftp_root)

    with pytest.raises(OSError, match="Cannot copy a directory into itself") as info:
        at(source).copy(at(target), recursive=True, overwrite=True)

    assert info.value.errno == errno.EINVAL
    assert info.value.filename == str(at(target))
    assert tree(sftp_root) == before


def test_a_str_target_and_a_copy_without_following_links_are_refused(at, sftp_root):
    before = tree(sftp_root)
    source = at("d")
    # An `SFTPPath` reads a str from the root; a URI path reads it as a path too.
    for keywords in ({}, {"follow_symlinks": False}):
        with pytest.raises(OSError, match="into itself"):
            source.copy("/ln/sub/x", recursive=True, **keywords)

    assert tree(sftp_root) == before


def test_a_move_into_itself_through_a_link_keeps_the_source(at, sftp_root):
    before = tree(sftp_root)

    with pytest.raises(OSError):
        at("d").move(at("ln/sub/x"))

    assert tree(sftp_root) == before


def test_a_link_that_leads_elsewhere_is_copied_through(at, sftp_root):
    os.symlink("other", sftp_root / "away", target_is_directory=True)

    at("d").copy(at("away/x"), recursive=True)

    assert (sftp_root / "other" / "x" / "sub" / "b").read_bytes() == b"b"


def test_the_two_sides_are_resolved_once_for_a_whole_tree(at, sftp_root, monkeypatch):
    (sftp_root / "d" / "sub" / "deeper" / "deepest").mkdir(parents=True)
    source, target = at("d"), at("other/x")
    asked, nested = [], []

    def counted(resolve, self, strict):
        # A URI path asks its core path: one call, not two.
        if not nested:
            asked.append(self.name)
        nested.append(self)
        try:
            return resolve(self, strict)
        finally:
            nested.pop()

    patch_resolve(monkeypatch, source, counted)

    source.copy(target, recursive=True)

    assert asked == ["d", "x"]
    assert (sftp_root / "other" / "x" / "sub" / "deeper" / "deepest").is_dir()


def test_a_copy_of_one_file_resolves_nothing(at, monkeypatch):
    source = at("d/a")
    patch_resolve(monkeypatch, source, lambda *args: pytest.fail("resolved"))

    source.copy(at("other/a"))
    source.copy(at("other/again"), recursive=True)


def test_a_server_that_cannot_resolve_copies_as_before(at, sftp_root, monkeypatch):
    source = at("d")

    def resolve(original, self, strict):
        raise NotImplementedError("resolve()")

    patch_resolve(monkeypatch, source, resolve)

    source.copy(at("other/x"), recursive=True)

    assert (sftp_root / "other" / "x" / "sub" / "b").read_bytes() == b"b"


@pytest.mark.parametrize(
    "source, target",
    [("d", "ln/sub/x"), ("ln", "d/sub/x"), ("d", "ln"), ("d/sub", "ln/sub/x")],
)
def test_the_async_copy_into_itself_through_a_link_is_refused(
    sftp_root, sftp_loopback, backends, source, target
):
    pytest.importorskip("asyncssh")
    pytest.importorskip("sftppath._async", exc_type=ImportError)
    from aio import run

    from sftppath import AsyncSFTPPath

    build(sftp_root)
    before = tree(sftp_root)
    backend = sftp_support.make_backend("asyncssh", sftp_loopback)
    backends.append(backend)

    async def copy():
        async with AsyncSFTPPath("/" + source, backend=backend) as path:
            await path.copy(
                SFTPPath("/" + target, backend=backend),
                recursive=True,
                overwrite=True,
            )

    with pytest.raises(OSError, match="Cannot copy a directory into itself") as info:
        run(copy())

    assert info.value.errno == errno.EINVAL
    assert tree(sftp_root) == before
    # The comparison is made on the loop: no second login for it.
    assert sftp_loopback.connections == 1


def test_the_async_copy_goes_through_a_link_that_leads_elsewhere(
    sftp_root, sftp_loopback, backends
):
    pytest.importorskip("asyncssh")
    pytest.importorskip("sftppath._async", exc_type=ImportError)
    from aio import run

    from sftppath import AsyncSFTPPath

    build(sftp_root)
    os.symlink("other", sftp_root / "away", target_is_directory=True)
    backend = sftp_support.make_backend("asyncssh", sftp_loopback)
    backends.append(backend)

    async def copy():
        async with AsyncSFTPPath("/d", backend=backend) as path:
            await path.copy(SFTPPath("/away/x", backend=backend), recursive=True)

    run(copy())

    assert (sftp_root / "other" / "x" / "sub" / "b").read_bytes() == b"b"
