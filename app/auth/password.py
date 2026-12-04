"""口令哈希（Day02 遗留 N1，FR-001）。

为什么用 scrypt 而不是 sha256 / md5：
    sha256 是通用摘要，显卡每秒能算上百亿次，泄露后几秒就能跑完一本弱口令字典。
    scrypt 是口令存储专用算法（OWASP 推荐），同时吃 CPU 和内存，每次校验约几十毫秒，
    对正常登录无感，对暴力破解是数量级的拖慢。

为什么不用 bcrypt / argon2：
    两者都要装第三方包。scrypt 在标准库 `hashlib` 里，零依赖；强度足够课堂与单机部署。

存储格式（单个字符串，自带参数，将来调参不用迁移）：
    scrypt$<n>$<r>$<p>$<salt_b64>$<hash_b64>
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import os

# 成本参数：n=2^14、r=8 约需 16 MiB 内存，单次校验几十毫秒量级。
SCRYPT_N = 2**14
SCRYPT_R = 8
SCRYPT_P = 1
KEY_LEN = 32
# hashlib.scrypt 默认内存上限约 32 MiB，略小于 128*n*r，不放宽会报 memory limit exceeded
MAXMEM = 64 * 1024 * 1024

_ALGORITHM = "scrypt"

# 口令长度下限。不设上限：哈希前先做一次 sha256，超长输入也不会拖慢 scrypt（见 _derive）。
MIN_PASSWORD_BYTES = 8


def _derive(password: str, salt: bytes, n: int, r: int, p: int) -> bytes:
    # 先 sha256 再 scrypt：攻击者不能用"一亿字符的口令"逼服务端多算，也不会触发 scrypt 的长度上限
    pre = hashlib.sha256(password.encode("utf-8")).digest()
    return hashlib.scrypt(pre, salt=salt, n=n, r=r, p=p, dklen=KEY_LEN, maxmem=MAXMEM)


def is_strong_enough(password: str) -> str | None:
    """返回不达标的原因；达标返回 None。"""
    if len(password.encode("utf-8")) < MIN_PASSWORD_BYTES:
        return f"密码至少 {MIN_PASSWORD_BYTES} 个字符"
    return None


def hash_password(password: str) -> str:
    salt = os.urandom(16)
    digest = _derive(password, salt, SCRYPT_N, SCRYPT_R, SCRYPT_P)
    return "$".join(
        (
            _ALGORITHM,
            str(SCRYPT_N),
            str(SCRYPT_R),
            str(SCRYPT_P),
            base64.b64encode(salt).decode("ascii"),
            base64.b64encode(digest).decode("ascii"),
        )
    )


def verify_password(password: str, stored: str | None) -> bool:
    """校验口令。`stored` 为空（用户没有密码）或格式不认识一律返回 False，不抛异常。

    每次都用固定的参数重新算一遍再**恒定时间比较**：不因"前缀不对"提前返回，
    否则响应时间会泄露哈希前缀是否匹配。
    """
    if not stored:
        return False
    parts = stored.split("$")
    if len(parts) != 6 or parts[0] != _ALGORITHM:
        return False
    try:
        n, r, p = int(parts[1]), int(parts[2]), int(parts[3])
        salt = base64.b64decode(parts[4])
        expected = base64.b64decode(parts[5])
    except (ValueError, TypeError):
        return False
    try:
        actual = _derive(password, salt, n, r, p)
    except ValueError:
        return False
    return hmac.compare_digest(actual, expected)
