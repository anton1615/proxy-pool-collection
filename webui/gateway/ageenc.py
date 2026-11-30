"""Encrypt a byte string to one X25519 recipient as an armored age file.

age needs X25519, HKDF-SHA-256, ChaCha20-Poly1305, and STREAM framing, and
the standard library has none of them, so each is implemented here on Python
integers with every field taken from https://c2sp.org/age.
"""
import base64
import hashlib
import hmac
import secrets
import struct

V1 = b"age-encryption.org/v1"
X25519_INFO = b"age-encryption.org/v1/X25519"
HEADER_INFO = b"header"
PAYLOAD_INFO = b"payload"
CHUNK_SIZE = 64 * 1024
# Curve25519 base point, u = 9, little-endian.
BASEPOINT = b"\x09" + bytes(31)
ARMOR_BEGIN = b"-----BEGIN AGE ENCRYPTED FILE-----"
ARMOR_END = b"-----END AGE ENCRYPTED FILE-----"
_BECH32 = "qpzry9x8gf2tvdw0s3jn54khce6mua7l"

_P = 2 ** 255 - 19
_MASK = 0xffffffff
_R_CLAMP = 0x0ffffffc0ffffffc0ffffffc0fffffff


def x25519(scalar, point):
    """RFC 7748 scalar multiplication: the clamped scalar times a u-coordinate."""
    k = bytearray(scalar)
    k[0] &= 248
    k[31] = (k[31] & 127) | 64
    k = int.from_bytes(k, "little")
    x1 = int.from_bytes(point, "little") & ((1 << 255) - 1)
    x2, z2, x3, z3, swap = 1, 0, x1, 1, 0
    for bit in reversed(range(255)):
        swap ^= (k >> bit) & 1
        x2, x3 = _cswap(swap, x2, x3)
        z2, z3 = _cswap(swap, z2, z3)
        swap = (k >> bit) & 1
        a = (x2 + z2) % _P
        aa = a * a % _P
        b = (x2 - z2) % _P
        bb = b * b % _P
        e = (aa - bb) % _P
        c = (x3 + z3) % _P
        d = (x3 - z3) % _P
        da = d * a % _P
        cb = c * b % _P
        x3 = (da + cb) % _P
        x3 = x3 * x3 % _P
        z3 = x1 * (da - cb) ** 2 % _P
        x2 = aa * bb % _P
        z2 = e * (aa + 121665 * e) % _P
    x2, x3 = _cswap(swap, x2, x3)
    z2, z3 = _cswap(swap, z2, z3)
    return (x2 * pow(z2, _P - 2, _P) % _P).to_bytes(32, "little")


def _cswap(swap, a, b):
    return (b, a) if swap else (a, b)


def hkdf_sha256(ikm, salt, info):
    """RFC 5869 HKDF for the 32 bytes every age key needs; one expand block.

    An empty salt is HMAC's zero-padded key, which is the RFC 5869 default.
    """
    prk = hmac.new(salt, ikm, hashlib.sha256).digest()
    return hmac.new(prk, info + b"\x01", hashlib.sha256).digest()


def chacha20(key, nonce, counter, data):
    """XOR data with the RFC 8439 keystream that starts at the block counter."""
    key = struct.unpack("<8I", key)
    nonce = struct.unpack("<3I", nonce)
    blocks = [_block((0x61707865, 0x3320646e, 0x79622d32, 0x6b206574, *key, counter + i, *nonce))
              for i in range((len(data) + 63) // 64)]
    stream = b"".join(blocks)[:len(data)]
    return (int.from_bytes(data, "little") ^ int.from_bytes(stream, "little")).to_bytes(len(data), "little")


def _block(state):
    """The RFC 8439 Section 2.3 block function, on 16 little-endian words."""
    x = list(state)
    for _ in range(10):
        _quarter(x, 0, 4, 8, 12)
        _quarter(x, 1, 5, 9, 13)
        _quarter(x, 2, 6, 10, 14)
        _quarter(x, 3, 7, 11, 15)
        _quarter(x, 0, 5, 10, 15)
        _quarter(x, 1, 6, 11, 12)
        _quarter(x, 2, 7, 8, 13)
        _quarter(x, 3, 4, 9, 14)
    return struct.pack("<16I", *[(a + b) & _MASK for a, b in zip(x, state)])


def _quarter(x, a, b, c, d):
    x[a] = (x[a] + x[b]) & _MASK
    x[d] = _rotl(x[d] ^ x[a], 16)
    x[c] = (x[c] + x[d]) & _MASK
    x[b] = _rotl(x[b] ^ x[c], 12)
    x[a] = (x[a] + x[b]) & _MASK
    x[d] = _rotl(x[d] ^ x[a], 8)
    x[c] = (x[c] + x[d]) & _MASK
    x[b] = _rotl(x[b] ^ x[c], 7)


def _rotl(word, bits):
    return (word << bits | word >> (32 - bits)) & _MASK


def poly1305(key, message):
    """RFC 8439 Section 2.5 one-time authenticator tag."""
    r = int.from_bytes(key[:16], "little") & _R_CLAMP
    s = int.from_bytes(key[16:32], "little")
    acc = 0
    for i in range(0, len(message), 16):
        block = message[i:i + 16]
        acc = (acc + (int.from_bytes(block, "little") | 1 << (8 * len(block)))) * r % ((1 << 130) - 5)
    return ((acc + s) & ((1 << 128) - 1)).to_bytes(16, "little")


def seal(key, nonce, plaintext, aad=b""):
    """RFC 8439 Section 2.8 AEAD encryption: the ciphertext, then its tag."""
    ciphertext = chacha20(key, nonce, 1, plaintext)
    tag = poly1305(chacha20(key, nonce, 0, bytes(32)),
                   aad + bytes(-len(aad) % 16) + ciphertext + bytes(-len(ciphertext) % 16)
                   + struct.pack("<QQ", len(aad), len(ciphertext)))
    return ciphertext + tag


def bech32_decode(text):
    """The lowercase human-readable part and the data bytes of a Bech32 string."""
    hrp, _, data = text.lower().rpartition("1")
    body = data[:-6]
    acc = 0
    for char in body:
        acc = acc * 32 + _BECH32.index(char)
    return hrp, (acc >> (len(body) * 5 % 8)).to_bytes(len(body) * 5 // 8, "big")


def chunk_nonce(counter, last):
    """The STREAM nonce: an 11-byte big-endian chunk counter, then the last flag."""
    return counter.to_bytes(11, "big") + bytes([last])


def encrypt(plaintext, recipient, rand=secrets.token_bytes):
    """Return plaintext as an age file sealed to one age1 recipient and armored.

    rand(n) supplies n bytes; the default is secrets. Each file takes a new
    file key, payload nonce, and ephemeral secret from it, in that order.
    """
    recipient_key = bech32_decode(recipient)[1]
    file_key, nonce, ephemeral = rand(16), rand(16), rand(32)
    share = x25519(ephemeral, BASEPOINT)
    wrap_key = hkdf_sha256(x25519(ephemeral, recipient_key), share + recipient_key, X25519_INFO)
    header = (V1 + b"\n-> X25519 " + _b64(share) + b"\n"
              + b"\n".join(_columns(_b64(seal(wrap_key, bytes(12), file_key)))) + b"\n---")
    mac = hmac.new(hkdf_sha256(file_key, b"", HEADER_INFO), header, hashlib.sha256).digest()
    return _armor(header + b" " + _b64(mac) + b"\n" + nonce + _seal_stream(file_key, nonce, plaintext))


def _seal_stream(file_key, nonce, plaintext):
    """The chunks after the payload nonce: 64 KiB each, the last one marked."""
    key = hkdf_sha256(file_key, nonce, PAYLOAD_INFO)
    chunks = [plaintext[off:off + CHUNK_SIZE] for off in range(0, len(plaintext), CHUNK_SIZE)]
    chunks = chunks or [b""]
    return b"".join(seal(key, chunk_nonce(counter, counter == len(chunks) - 1), chunk)
                    for counter, chunk in enumerate(chunks))


def _armor(data):
    """RFC 7468 PEM with the age label: padded base64 at 64 columns."""
    return b"\n".join([ARMOR_BEGIN, *_columns(base64.b64encode(data)), ARMOR_END]) + b"\n"


def _columns(text):
    return [text[off:off + 64] for off in range(0, len(text), 64)]


def _b64(data):
    return base64.b64encode(data).rstrip(b"=")
