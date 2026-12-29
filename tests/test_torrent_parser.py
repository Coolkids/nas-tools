"""验证种子路径、分片层与混合文件清单，不加载应用配置。"""
import runpy
from hashlib import sha256
from pathlib import Path

import pytest
from fastbencode import bencode

TorrentParser = runpy.run_path(str(Path(__file__).parents[1] / "app/utils/torrent_parser.py"))["TorrentParser"]


def sample():
    layer = b"a" * 32 + b"b" * 32
    root = sha256(layer).digest()
    leaf = {b"length": 20000, b"pieces root": root}
    return {
        b"piece layers": {root: layer},
        b"info": {b"name": b"show", b"meta version": 2, b"piece length": 16384,
                  b"file tree": {b"S01": {b"E01.MKV": {b"": leaf}}}},
    }


def test_v2_and_hybrid():
    torrent = sample()
    expected = ("show", ["S01/E01.MKV"])
    assert TorrentParser.parse(bencode(torrent)) == expected
    item = {b"path": [b"S01", b"E01.MKV"], b"length": 20000}
    torrent[b"info"].update({b"files": [item], b"pieces": bytes(40)})
    assert TorrentParser.parse(bencode(torrent)) == expected
    item[b"length"] -= 1
    with pytest.raises(ValueError):
        TorrentParser.parse(bencode(torrent))


@pytest.mark.parametrize("bad", [b".", b"..", b"", b"a/b", b"a\\b", b"C:foo", b"a\x00"])
@pytest.mark.parametrize("field", [b"name", b"name.utf-8", b"path", b"path.utf-8"])
def test_unsafe_aliases(bad, field):
    item = {b"path": [b"ok"], b"path.utf-8": [b"ok"], b"length": 1}
    info = {b"name": b"ok", b"name.utf-8": b"ok", b"files": [item],
            b"pieces": bytes(20), b"piece length": 16384}
    if field.startswith(b"path"):
        item[field] = [bad]
    else:
        info[field] = bad
    with pytest.raises(ValueError):
        TorrentParser.parse(bencode({b"info": info}))


@pytest.mark.parametrize("case", ["size", "power", "root", "layer", "digest", "path"])
def test_invalid_v2(case):
    torrent = sample()
    info = torrent[b"info"]
    leaf = info[b"file tree"][b"S01"][b"E01.MKV"][b""]
    if case == "size":
        info[b"piece length"] = 8192
    elif case == "power":
        info[b"piece length"] = 17000
    elif case == "root":
        del leaf[b"pieces root"]
    elif case == "layer":
        torrent[b"piece layers"].clear()
    elif case == "digest":
        torrent[b"piece layers"][leaf[b"pieces root"]] = bytes(64)
    else:
        info[b"file tree"][b".."] = info[b"file tree"].pop(b"S01")
    with pytest.raises(ValueError):
        TorrentParser.parse(bencode(torrent))
