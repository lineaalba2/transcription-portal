"""Godtycklig precision ASCII base-62 fraktionell indexering (säker under SQL COLLATE "C").

Garanterar att `between(a, b)` alltid ger en sträng `m` sådan att `a < m < b` i ren
ASCII/byte-ordning utan flyttalskollisioner, även efter hundratals delningar i rad.
"""
from __future__ import annotations

ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
BASE = len(ALPHABET)
CHAR_TO_IDX = {ch: i for i, ch in enumerate(ALPHABET)}
ZERO = ALPHABET[0]
MID = ALPHABET[BASE // 2]
LAST = ALPHABET[-1]


def _validate(key: str | None) -> None:
    if key is None:
        return
    if not key or any(c not in CHAR_TO_IDX for c in key):
        raise ValueError(f"Ogiltig order_key: {key!r}")


def _encode_fixed(n: int, width: int = 6) -> str:
    if n < 0:
        raise ValueError("Negativt index ej tillåtet")
    chars: list[str] = []
    v = n
    for _ in range(width):
        v, rem = divmod(v, BASE)
        chars.append(ALPHABET[rem])
    if v != 0:
        raise ValueError(f"Index {n} ryms inte i bredd {width}")
    return "".join(reversed(chars))


def initial_keys(count: int) -> list[str]:
    """Generera väl fördelade initiala ordningsnycklar för N segment (upp till ~35 miljoner)."""
    if count <= 0:
        return []
    # Lämna gott om utrymme före första och mellan varje element (steg 1024)
    return [_encode_fixed((i + 1) * 1024, width=6) for i in range(count)]


def key_between(a: str | None, b: str | None) -> str:
    """Returnera en ny ASCII base-62-nyckel strikt mellan `a` och `b` (COLLATE "C")."""
    _validate(a)
    _validate(b)
    if a is None and b is None:
        return _encode_fixed(1024, width=6)
    if a is not None and b is not None and not (a < b):
        raise ValueError(f"Kräver a < b i ASCII-ordning, fick {a!r} >= {b!r}")

    if a is None:
        assert b is not None
        # Skapa en nyckel strikt mindre än b genom att hitta första pos > 0
        for i, ch in enumerate(b):
            idx = CHAR_TO_IDX[ch]
            if idx > 1:
                return b[:i] + ALPHABET[idx // 2]
            if idx == 1:
                return b[:i] + ZERO + MID
        raise ValueError(f"Kan inte skapa nyckel före noll-nyckel {b!r}")

    if b is None:
        # Öka sista möjliga tecken eller lägg till MID
        chars = list(a)
        for i in range(len(chars) - 1, -1, -1):
            idx = CHAR_TO_IDX[chars[i]]
            if idx < BASE - 1:
                chars[i] = ALPHABET[idx + 1]
                return "".join(chars[: i + 1])
        return a + MID

    # Både a och b finns och a < b: gå position för position i base-62
    i = 0
    prefix: list[str] = []
    while True:
        ca = CHAR_TO_IDX[a[i]] if i < len(a) else 0
        cb = CHAR_TO_IDX[b[i]] if i < len(b) else BASE
        if ca == cb:
            prefix.append(ALPHABET[ca])
            i += 1
            continue
        if cb - ca > 1:
            mid = (ca + cb) // 2
            res = "".join(prefix) + ALPHABET[mid]
            if a < res < b:
                return res
        # Intilliggande tecken (cb - ca == 1): fortsätt ned i suffixet efter ca
        prefix.append(ALPHABET[ca])
        i += 1
        while True:
            ca2 = CHAR_TO_IDX[a[i]] if i < len(a) else 0
            if ca2 < BASE - 1:
                mid2 = (ca2 + BASE) // 2
                res = "".join(prefix) + ALPHABET[mid2]
                if a < res < b:
                    return res
            prefix.append(LAST)
            i += 1
