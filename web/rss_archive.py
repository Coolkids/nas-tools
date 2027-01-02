"""仅打包订阅表单字段，导入时重新按新增订阅处理。"""
import hashlib
import json
import os
import struct

from Crypto.Cipher import AES

MAGIC = b'NTRSS\x01'
# 版本标识后依次存放随机盐、随机数、认证标签和密文。
HEADER = struct.Struct('16s12s16s')
MAX_SIZE = 14 * 1024**2
FIELDS = ('name', 'year', 'keyword', 'fuzzy_match', 'over_edition', 'search_sites',
          'filter_restype', 'filter_pix', 'filter_team', 'filter_rule', 'download_setting', 'save_path')
TV_FIELDS = ('season', 'total_ep', 'current_ep')


def _cipher(password, salt, nonce):
    key = hashlib.pbkdf2_hmac('sha256', password.encode(), salt, 600000, dklen=32)
    cipher = AES.new(key, AES.MODE_GCM, nonce=nonce)
    cipher.update(MAGIC)
    return cipher


def export_archive(rss_type, items, password):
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
    salt, nonce = os.urandom(16), os.urandom(12)
    ciphertext, tag = _cipher(password, salt, nonce).encrypt_and_digest(data)
    archive = MAGIC + HEADER.pack(salt, nonce, tag) + ciphertext
    if len(archive) > MAX_SIZE:
        raise ValueError('订阅文件超过 14 MB，无法导出')
    return archive


def import_archive(rss_type, archive, password):
    if len(archive) > MAX_SIZE:
        raise ValueError('订阅文件不能超过 14 MB')
    if not archive.startswith(MAGIC) or len(archive) <= len(MAGIC) + HEADER.size:
        raise ValueError('订阅文件格式或版本不受支持')
    salt, nonce, tag = HEADER.unpack_from(archive, len(MAGIC))
    ciphertext = archive[len(MAGIC) + HEADER.size:]
    try:
        cipher = _cipher(password, salt, nonce)
        data = json.loads(cipher.decrypt_and_verify(ciphertext, tag))
    except (ValueError, RecursionError):
        raise ValueError('密码错误，或订阅文件已损坏或被修改') from None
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
