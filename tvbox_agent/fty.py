# SPDX-License-Identifier: GPL-3.0-only
# T4 配置字段的解码表取自 Yingxia 的 ScriptAssets/sites/_fty.js。
# 仅保留通用解码数据，订阅地址和已知站点配置不随仓库分发。

import base64
import binascii
import json

from .common import Error


_KEYSTREAM = base64.b64decode(
    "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"
)
_TABLE = (
    97,
    96,
    95,
    94,
    101,
    100,
    99,
    98,
    105,
    104,
    103,
    102,
    109,
    108,
    107,
    106,
    113,
    112,
    111,
    110,
    117,
    116,
    115,
    114,
    121,
    120,
    119,
    118,
    125,
    124,
    123,
    122,
    65,
    64,
    63,
    62,
    69,
    68,
    67,
    66,
    73,
    72,
    71,
    70,
    77,
    76,
    75,
    74,
    81,
    80,
    79,
    78,
    85,
    84,
    83,
    82,
    89,
    88,
    87,
    86,
    93,
    92,
    91,
    90,
    33,
    32,
    31,
    30,
    37,
    36,
    35,
    34,
    41,
    40,
    39,
    38,
    45,
    44,
    43,
    42,
    49,
    48,
    47,
    46,
    53,
    52,
    51,
    50,
    57,
    56,
    55,
    54,
    61,
    60,
    59,
    58,
    1,
    -1,
    -1,
    -1,
    5,
    4,
    3,
    2,
    9,
    8,
    7,
    6,
    10,
    12,
    11,
    -1,
    17,
    16,
    15,
    14,
    21,
    20,
    19,
    18,
    25,
    24,
    23,
    22,
    29,
    28,
    27,
    26,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
    -1,
)


def t4_extension(value):
    if isinstance(value, dict):
        return value
    if not isinstance(value, str):
        raise Error("T4 站点未提供 ext")
    value = value.strip()
    if value.startswith("{"):
        return json.loads(value)
    if value.startswith(("http://", "https://")):
        return {"siteUrl": value}
    try:
        encrypted = base64.b64decode(value, validate=True)
    except binascii.Error as exc:
        raise Error("无法解码 T4 站点配置") from exc
    if len(encrypted) > len(_KEYSTREAM):
        raise Error("T4 站点配置超过此解码器支持的范围")
    data = (byte ^ key for byte, key in zip(encrypted, _KEYSTREAM))
    text = "".join(
        chr(_TABLE[x]) if x < len(_TABLE) and _TABLE[x] >= 0 else "�" for x in data
    )
    try:
        parsed = json.loads(text)
    except ValueError as exc:
        raise Error("T4 站点配置解码后不是 JSON") from exc
    if (
        not isinstance(parsed.get("siteUrl"), str)
        or "�" in parsed["siteUrl"]
        or "�" in str(parsed.get("playUrl", ""))
    ):
        raise Error("T4 配置的网络地址无法完整解码")
    return parsed
