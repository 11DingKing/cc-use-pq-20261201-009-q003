"""带算法标识的内容指纹表示。

保管仓的对象主键始终是裸 SHA-256 十六进制（旧清单 format 1 的表示），
``sha256:<hex>`` 只是同一内容的算法标识表示（新清单 format 2 与迁移凭证）。
两种表示之间的转换是纯编码变换；对实物重新计算 SHA-256 才能完成最终证明。
"""

from __future__ import annotations

import re

from .. import codec as c

ALGORITHM = "sha256"
HEX = re.compile(r"[0-9a-f]{64}", re.ASCII)
ALGID = re.compile(r"sha256:([0-9a-f]{64})", re.ASCII)

# 清单/凭证中使用的指纹格式标识。
FORMAT_HEX = "sha256-hex"      # 旧：64 位小写十六进制，清单 format 1
FORMAT_ALGID = "sha256-algid"  # 新：算法标识前缀，清单 format 2
MANIFEST_FORMAT = {FORMAT_HEX: 1, FORMAT_ALGID: 2}
FORMAT_BY_MANIFEST = {1: FORMAT_HEX, 2: FORMAT_ALGID}

WRITE_DUAL = "dual"          # 新旧两种表示都受理（迁移并行期）
WRITE_ALGID = "algid"        # 停止旧格式新写入，只受理算法标识表示


def parse(value):
    """解析指纹，返回 ``(算法标识, 裸十六进制摘要)``；两种表示都接受。"""
    if type(value) is not str:
        raise c.invalid("需要字符串指纹")
    if HEX.fullmatch(value):
        return ALGORITHM, value
    match = ALGID.fullmatch(value)
    if match:
        return ALGORITHM, match.group(1)
    raise c.invalid("指纹须为 64 位小写十六进制，或 sha256: 前缀的算法标识指纹")


def canonical(value):
    """归一化为内容仓使用的裸 SHA-256 十六进制主键。"""
    return parse(value)[1]


def parse_digest(value):
    """清单字段校验器：接受两种表示并保留声明原值。"""
    parse(value)
    return value


def tagged(digest):
    """把裸 SHA-256 摘要渲染为带算法标识的新指纹。"""
    c.sha(digest)
    return f"{ALGORITHM}:{digest}"


def render(digest, fingerprint_format):
    """按指定格式渲染裸摘要。"""
    if fingerprint_format == FORMAT_ALGID:
        return tagged(digest)
    c.sha(digest)
    return digest


def representation(value):
    """返回声明值使用的表示格式。"""
    _, digest = parse(value)
    return FORMAT_ALGID if value == tagged(digest) else FORMAT_HEX


def as_format(value, fingerprint_format):
    """把任意一种表示转换为目标表示。"""
    return render(canonical(value), fingerprint_format)


def statement_format(document):
    """根据清单的 format 字段返回指纹格式标识。"""
    number = document.get("format")
    if number not in FORMAT_BY_MANIFEST:
        raise c.invalid("清单格式版本不受支持")
    return FORMAT_BY_MANIFEST[number]


def normalize_document(document):
    """生成与表示无关的规范清单：format 1、全部裸摘要。

    用于跨表示的重复提交识别——表示方式改变不得产生新的保管决定。
    """
    normalized = dict(document)
    normalized["format"] = 1
    normalized["files"] = [
        {**row, "digest": canonical(row["digest"])}
        for row in document["files"]
    ]
    return normalized


def content_token(document):
    """跨指纹表示稳定的清单内容令牌。"""
    return c.checksum(normalize_document(document))


def convert_statement(document, fingerprint_format):
    """把一份已校验清单整体转换到目标指纹表示（同时调整 format 版本）。"""
    target_number = MANIFEST_FORMAT[fingerprint_format]
    converted = dict(document)
    converted["format"] = target_number
    converted["files"] = [
        {**row, "digest": render(canonical(row["digest"]), fingerprint_format)}
        for row in document["files"]
    ]
    return converted
