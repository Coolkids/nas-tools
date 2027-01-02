"""仅打包订阅表单字段，导入时重新按新增订阅处理。"""
import hashlib
import json
import zlib

# 新版文件由版本标识、压缩后的表单数据和 SHA-256 校验值组成。
MAGIC = b'NTRSS\x02'
CHECKSUM_SIZE = hashlib.sha256().digest_size
MAX_SIZE = 14 * 1024**2
FIELDS = ('name', 'year', 'keyword', 'fuzzy_match', 'over_edition', 'search_sites',
          'filter_restype', 'filter_pix', 'filter_team', 'filter_rule', 'download_setting', 'save_path')
TV_FIELDS = ('season', 'total_ep', 'current_ep')


def export_archive(rss_type, items):
    fields = FIELDS + TV_FIELDS if rss_type == 'TV' else FIELDS
    rows = []
    for item in items:
        row = {key: item.get(key) for key in fields}
        if rss_type == 'TV':
            # CURRENT_EP 是表单中的起始集，TOTAL_EP 是手动总集数，不使用 TOTAL 和 LACK。
            row['season'] = (row['season'] or '').removeprefix('S')
        rows.append(row)
    if not rows:
        raise ValueError('当前没有可导出的订阅')
    if len(rows) > 5000:
        raise ValueError('单次最多导出 5000 条订阅')
    data = json.dumps({'type': rss_type, 'rows': rows}, ensure_ascii=False).encode()
    if len(data) > MAX_SIZE:
        raise ValueError('订阅数据超过 14 MB，无法导出')
    payload = MAGIC + zlib.compress(data)
    archive = payload + hashlib.sha256(payload).digest()
    if len(archive) > MAX_SIZE:
        raise ValueError('订阅文件超过 14 MB，无法导出')
    return archive


def _read_archive(archive):
    if not archive.startswith(MAGIC) or len(archive) <= len(MAGIC) + CHECKSUM_SIZE:
        raise ValueError('订阅文件格式或版本不受支持')
    payload, checksum = archive[:-CHECKSUM_SIZE], archive[-CHECKSUM_SIZE:]
    if hashlib.sha256(payload).digest() != checksum:
        raise ValueError('订阅文件校验失败，文件可能已损坏或被修改')
    # 文件可由外部生成，校验通过后仍需限制解压大小并拒绝额外数据。
    decoder = zlib.decompressobj()
    try:
        data = decoder.decompress(payload[len(MAGIC):], MAX_SIZE + 1)
    except zlib.error:
        raise ValueError('订阅文件解压失败') from None
    if len(data) > MAX_SIZE:
        raise ValueError('订阅数据解压后不能超过 14 MB')
    if not decoder.eof or decoder.unused_data:
        raise ValueError('订阅文件压缩数据异常')
    return data


def import_archive(rss_type, archive):
    if len(archive) > MAX_SIZE:
        raise ValueError('订阅文件不能超过 14 MB')
    raw = _read_archive(archive)
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        raise ValueError('订阅文件内容无效') from None
    if not isinstance(data, dict) or data.get('type') != rss_type:
        raise ValueError('文件与当前订阅类型不匹配，请检查电影或电视剧分类')
    rows = data.get('rows')
    if not isinstance(rows, list) or not 1 <= len(rows) <= 5000:
        raise ValueError('订阅文件应包含 1 至 5000 条订阅')
    fields = FIELDS + TV_FIELDS if rss_type == 'TV' else FIELDS
    for row in rows:
        if not isinstance(row, dict) or row.keys() != set(fields):
            raise ValueError('订阅文件字段不正确')
        if not isinstance(row['search_sites'], list) or not all(isinstance(s, str) for s in row['search_sites']):
            raise ValueError('订阅文件索引器格式不正确')
        for key in fields:
            if key in ('over_edition', 'fuzzy_match'):
                if not isinstance(row[key], bool):
                    raise ValueError('订阅文件开关格式不正确')
            elif key != 'search_sites' and row[key] is not None and type(row[key]) not in (str, int):
                raise ValueError('订阅文件字段类型不正确')
            elif key != 'search_sites':
                row[key] = '' if row[key] is None else str(row[key])
    return [{'row': number, 'values': row, 'status': 'pending', 'reason': '', 'input_error': ''}
            for number, row in enumerate(rows, 1)]
