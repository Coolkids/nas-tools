"""种子元数据解析，保留原始下载内容，仅转换文件路径。"""

from hashlib import sha1, sha256
from ntpath import splitdrive

from fastbencode import bdecode


class TorrentParser:
    MAX_SIZE = 32 * 1024 * 1024
    MAX_DEPTH = 32
    MAX_NODES = 500_000
    MAX_FILES = 100_000
    MAX_DIGITS = 20

    @classmethod
    def _check_limits(cls, data):
        # 在解码器分配容器之前限制节点数量，跳过 pieces 等二进制字段。
        if not data or len(data) > cls.MAX_SIZE:
            raise ValueError("种子为空或超过 32 MiB")
        # 记录顶层 info 字典的原始字节范围，不能用重新编码的结果计算标识。
        pos = nodes = depth = 0
        info_start = info_end = None
        key = None
        while pos < len(data):
            token = data[pos:pos + 1]
            pos += 1
            if token == b"e":
                depth -= 1
                if depth == 1 and info_start is not None and info_end is None:
                    info_end = pos
                if depth < 0 or (depth == 0 and pos != len(data)):
                    raise ValueError("种子存在多余数据")
                continue
            if depth == 1 and key is not None:
                if key == b"info" and token == b"d":
                    info_start = pos - 1
                key = None
            elif depth == 1:
                key = b"info" if data.startswith(b"4:info", pos - 1) else b""
            nodes += 1
            if nodes > cls.MAX_NODES:
                raise ValueError("种子节点过多")
            if token in (b"d", b"l"):
                depth += 1
                if depth > cls.MAX_DEPTH:
                    raise ValueError("种子嵌套过深")
                continue
            if token == b"i":
                if data[pos:pos + 1] == b"-":
                    pos += 1
                end = data.find(b"e", pos, pos + cls.MAX_DIGITS + 1)
                if end < 0 or not data[pos:end].isdigit():
                    raise ValueError("种子整数无效或过长")
                pos = end + 1
            else:
                start = pos - 1
                end = data.find(b":", start, start + cls.MAX_DIGITS + 1)
                if end < 0 or not data[start:end].isdigit():
                    raise ValueError("种子字段长度无效")
                pos = end + 1 + int(data[start:end])
                if pos > len(data):
                    raise ValueError("种子字段超出数据范围")

        if depth or info_start is None or info_end is None:
            raise ValueError("种子缺少完整的 info 字典")
        return memoryview(data)[info_start:info_end]

    @staticmethod
    def _component(raw):
        if not isinstance(raw, bytes) or raw in (b"", b".", b"..") or any(
                char in raw for char in (b"/", b"\\", b"\x00")):
            raise ValueError("种子路径无效")
        if splitdrive(raw)[0]:
            raise ValueError("种子路径包含盘符")
        try:
            return raw.decode("utf-8")
        except UnicodeDecodeError:
            return raw.decode("gb18030", errors="replace")

    @classmethod
    def parse(cls, data, expected_hash=None):
        """返回主目录和相对路径列表，单文件种子的主目录为空。"""
        raw_info = cls._check_limits(data)
        try:
            torrent = bdecode(data, max_depth=cls.MAX_DEPTH)
        except (ValueError, TypeError, OverflowError, RecursionError, IndexError) as err:
            raise ValueError("种子编码无效或嵌套过深") from err
        info = torrent.get(b"info") if isinstance(torrent, dict) else None
        if not isinstance(info, dict):
            raise ValueError("种子缺少有效的 info 字典")
        if expected_hash and (b"pieces" not in info or
                              sha1(raw_info, usedforsecurity=False).hexdigest() != expected_hash):
            raise ValueError("种子与索引器提供的 InfoHash 不匹配")
        # 下载器可能选择不同的编码字段，所有存在的路径都必须合法。
        name = cls._component(info.get(b"name"))
        if b"name.utf-8" in info:
            name = cls._component(info[b"name.utf-8"])
        piece_size = info.get(b"piece length")
        if not isinstance(piece_size, int) or piece_size <= 0:
            raise ValueError("种子分片长度无效")

        v2_files = None
        if b"meta version" in info or b"file tree" in info or b"piece layers" in torrent:
            if info.get(b"meta version") != 2:
                raise ValueError("种子元数据版本无效")
            v2_files = cls._v2_files(info, torrent.get(b"piece layers"), piece_size)
            if not any(key in info for key in (b"files", b"length", b"pieces")):
                paths = [path for path, _ in v2_files]
                return ("" if paths == [name] else name), paths

        entries = info.get(b"files", [info])
        if (not isinstance(entries, list) or not entries or len(entries) > cls.MAX_FILES
                or (b"files" in info and b"length" in info)):
            raise ValueError("种子文件清单无效")
        files = []
        total = 0
        for item in entries:
            length = cls._length(item)
            path = name
            if b"files" in info:
                path = cls._path(item.get(b"path"))
                if b"path.utf-8" in item:
                    path = cls._path(item[b"path.utf-8"])
            # 混合种子的填充文件仅计入 v1 分片总长度。
            attr = item.get(b"attr", b"")
            if not isinstance(attr, bytes):
                raise ValueError("种子文件属性无效")
            if v2_files is None or b"p" not in attr:
                if v2_files is not None and length and total % piece_size:
                    raise ValueError("混合种子文件未对齐")
                files.append((path, length))
            total += length
        pieces = info.get(b"pieces")
        if not isinstance(pieces, bytes) or len(pieces) != 20 * ((total + piece_size - 1) // piece_size):
            raise ValueError("种子分片数量与文件大小不符")
        if v2_files is not None and files != v2_files:
            raise ValueError("混合种子的文件清单不一致")
        return (name if b"files" in info else ""), [path for path, _ in files]

    @classmethod
    def _path(cls, parts):
        if not isinstance(parts, list) or not parts:
            raise ValueError("种子文件路径无效")
        return "/".join(cls._component(part) for part in parts)

    @staticmethod
    def _length(item):
        length = item.get(b"length") if isinstance(item, dict) else None
        if not isinstance(length, int) or length < 0:
            raise ValueError("种子文件长度无效")
        return length

    @classmethod
    def _v2_files(cls, info, layers, piece_size):
        if piece_size < 16384 or piece_size & (piece_size - 1):
            raise ValueError("v2 分片长度必须是至少 16 KiB 的二次幂")
        if not isinstance(layers, dict):
            raise ValueError("v2 分片层无效")
        files = []
        path_chars = 0
        required = {}

        def visit(tree, path):
            nonlocal path_chars
            if not isinstance(tree, dict) or not tree:
                raise ValueError("种子文件树无效")
            if b"" not in tree:
                for key, child in tree.items():
                    visit(child, [*path, cls._component(key)])
                return
            if not path or len(tree) != 1:
                raise ValueError("种子文件树节点无效")
            item = tree[b""]
            length = cls._length(item)
            if length:
                root = item.get(b"pieces root")
                if not isinstance(root, bytes) or len(root) != 32:
                    raise ValueError("v2 文件分片根无效")
                if length > piece_size:
                    count = (length + piece_size - 1) // piece_size
                    if required.setdefault(root, count) != count:
                        raise ValueError("v2 分片层长度冲突")
            elif b"pieces root" in item:
                raise ValueError("空文件不能包含分片根")
            # 限制共享目录前缀展开后的路径总长度。
            path_chars += sum(map(len, path)) + len(path) - 1
            if len(files) >= cls.MAX_FILES or path_chars > cls.MAX_SIZE:
                raise ValueError("种子文件数量或路径总长度过大")
            files.append(("/".join(path), length))

        visit(info.get(b"file tree"), [])
        if layers.keys() != required.keys():
            raise ValueError("v2 分片层与文件树不匹配")
        for root, count in required.items():
            layer = layers[root]
            if not isinstance(layer, bytes) or len(layer) != count * 32:
                raise ValueError("v2 分片层长度无效")
            if cls._layer_root(layer, piece_size) != root:
                raise ValueError("v2 分片层与分片根不匹配")
        return files

    @staticmethod
    def _layer_root(layer, piece_size):
        # 从 16 KiB 零哈希叶节点计算分片层的填充值，逐层补齐右侧空节点。
        padding = bytes(32)
        while piece_size > 16384:
            padding = sha256(padding + padding).digest()
            piece_size //= 2
        while len(layer) > 32:
            if len(layer) % 64:
                layer += padding
            # 逐块写入上层，避免同时保存大量独立哈希对象。
            parent = bytearray()
            for i in range(0, len(layer), 64):
                parent.extend(sha256(layer[i:i + 64]).digest())
            layer = parent
            padding = sha256(padding + padding).digest()
        return layer


class ParsedTorrent:
    """将已校验的种子内容和清单一起传给下载器。"""

    def __init__(self, content: bytes, expected_hash=None):
        self.folder, self.files = TorrentParser.parse(content, expected_hash)
        self.content = content
