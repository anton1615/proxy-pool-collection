"""Open what gateway.ageenc seals, and load the published age test vectors.

decrypt() handles the one recipient type the gateway seals to, X25519, and
refuses a broken file with the stage the age test kit names, so the published
failure vectors can prove that each refusal is the right one.

Provenance, all checked on 2026-11-30:

- fixtures/age/testkit holds unmodified copies of the vectors with an X25519
  identity from https://github.com/C2SP/CCTV, age/testdata, main commit
  b88c4b206254ac543df240097e0f1fcc6a664821. README.md there names the license.
- The kit's three ~17 MB success vectors were decrypted once with decrypt()
  and each payload matched the kit's SHA-256; the official age returned the
  same plaintexts. They stay out of the fixtures and out of the routine run
  for their size:
      stream_257_chunks       16777217 bytes
          698cc451a23bb9a78ac87feb1232e70242be0fbd53d66fdda3353d5908a2b787
      stream_257_chunks_full  16842752 bytes
          0cc2c70f6f6852e98e7f8bd07917b344ecf618bd2f9890774ff23d33297a078b
      stream_258_chunks       16842753 bytes
          2b19a210f09ef2260dde608146a8ce94a0e92ced5f9059402498896d532a22a3
- The official age v1.3.2 opened known_answer.age with its identity and
  returned the pinned plaintext, and opened what ageenc seals for inputs of
  0, 65536, 65537, 196608, and 196708 bytes. ageenc's armor of the binary
  file age itself wrote equaled age's own armor byte for byte.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import struct
import sys
import zlib

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "webui"))
from gateway import ageenc  # noqa: E402

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "age")
TESTKIT = os.path.join(FIXTURES, "testkit")
KNOWN_ANSWER = os.path.join(FIXTURES, "known_answer.age")
KNOWN_ANSWER_INPUTS = os.path.join(FIXTURES, "known_answer.json")

BEGIN = b"-----BEGIN AGE ENCRYPTED FILE-----"
END = b"-----END AGE ENCRYPTED FILE-----"
VCHAR = re.compile(rb"[\x21-\x7e]+")
BASE64 = re.compile(rb"[A-Za-z0-9+/]*")
MAC_LINE = re.compile(rb"--- [A-Za-z0-9+/]{43}")


class AgeError(ValueError):
    """decrypt() refused a file. stage is one of the kit's expect values, and
    released is the plaintext verified before the refusal."""

    def __init__(self, stage, released=b""):
        super().__init__(stage)
        self.stage = stage
        self.released = released


def dearmor(data):
    """The binary file behind an armored one; other data is returned as is.

    Tolerant on purpose: the kit's armored success vectors carry CRLF, a
    missing final newline, and whitespace around the block.
    """
    if not data.lstrip().startswith(BEGIN):
        return data
    lines = [line.strip() for line in data.splitlines()]
    return base64.b64decode(b"".join(lines[lines.index(BEGIN) + 1:lines.index(END)]))


def b64_raw(text):
    """Decode unpadded base64; anything but a canonical encoding is refused."""
    try:
        raw = base64.b64decode(text + b"=" * (-len(text) % 4), validate=True)
    except ValueError:
        raise AgeError("header failure") from None
    if base64.b64encode(raw).rstrip(b"=") != text:
        raise AgeError("header failure")
    return raw


def parse_header(data):
    """Split a binary age file into (stanzas, mac_input, mac, payload).

    A stanza is (args, body). The header grammar is checked here, so what
    this function refuses is a header failure.
    """
    lines, rest = [], data
    while True:
        line, newline, rest = rest.partition(b"\n")
        if not newline:
            raise AgeError("header failure")
        lines.append(line)
        if line.startswith(b"--- "):
            break
    if lines[0] != ageenc.V1 or not MAC_LINE.fullmatch(lines[-1]):
        raise AgeError("header failure")
    stanzas, i = [], 1
    while i < len(lines) - 1:
        args = lines[i][3:].split(b" ") if lines[i].startswith(b"-> ") else [b""]
        if not all(VCHAR.fullmatch(arg) for arg in args):
            raise AgeError("header failure")
        body, i = [], i + 1
        while True:
            # A stanza ends with a line shorter than 64 columns, never with
            # the next stanza or the MAC line.
            if i >= len(lines) - 1 or lines[i].startswith(b"-> "):
                raise AgeError("header failure")
            line = lines[i]
            if len(line) > 64 or not BASE64.fullmatch(line):
                raise AgeError("header failure")
            body.append(b64_raw(line))
            i += 1
            if len(line) < 64:
                break
        stanzas.append((args, b"".join(body)))
    if len(stanzas) > 1 and any(args[0] == b"scrypt" for args, _ in stanzas):
        raise AgeError("header failure")
    return stanzas, b"\n".join(lines[:-1]) + b"\n---", b64_raw(lines[-1][4:]), rest


def unwrap(stanzas, identity):
    """The file key an X25519 stanza wrapped to identity, its 32 raw bytes."""
    recipient = ageenc.x25519(identity, ageenc.BASEPOINT)
    for args, body in stanzas:
        if args[0] != b"X25519":
            continue
        if len(args) != 2 or len(body) != 32 or len(b64_raw(args[1])) != 32:
            raise AgeError("header failure")
        share = b64_raw(args[1])
        shared = ageenc.x25519(identity, share)
        if shared == bytes(32):
            raise AgeError("header failure")
        key = ageenc.hkdf_sha256(shared, share + recipient, ageenc.X25519_INFO)
        try:
            return open_sealed(key, bytes(12), body)
        except ValueError:
            continue
    raise AgeError("no match")


def open_sealed(key, nonce, sealed):
    """Reverse ageenc.seal with no AAD; ValueError when the tag is wrong."""
    ciphertext, tag = sealed[:-16], sealed[-16:]
    mac_data = (ciphertext + bytes(-len(ciphertext) % 16) + bytes(8)
                + struct.pack("<Q", len(ciphertext)))
    poly_key = ageenc.chacha20(key, nonce, 0, bytes(32))
    if not hmac.compare_digest(ageenc.poly1305(poly_key, mac_data), tag):
        raise ValueError("wrong tag")
    return ageenc.chacha20(key, nonce, 1, ciphertext)


def check_mac(mac_input, mac, file_key):
    key = ageenc.hkdf_sha256(file_key, b"", b"header")
    if not hmac.compare_digest(hmac.new(key, mac_input, hashlib.sha256).digest(), mac):
        raise AgeError("HMAC failure")


def open_stream(payload, file_key):
    """Decrypt the payload; return (plaintext, the nonce each chunk opened with).

    A full chunk is tried as the final one first, so a final chunk followed
    by trailing data is released before the refusal, as the kit's
    partial-payload hashes expect.
    """
    key = ageenc.hkdf_sha256(file_key, payload[:16], b"payload")
    plaintext, nonces, pos = [], [], 16
    while True:
        chunk = payload[pos:pos + ageenc.CHUNK_SIZE + 16]
        pos += len(chunk)
        counter = len(nonces)
        final = ageenc.chunk_nonce(counter, True)
        try:
            # An empty chunk is only legal as the whole payload.
            if len(chunk) < 17 and not (len(chunk) == 16 and not nonces):
                raise ValueError("chunk shorter than its tag")
            piece = open_sealed(key, final, chunk)
        except ValueError:
            if len(chunk) != ageenc.CHUNK_SIZE + 16:
                raise AgeError("payload failure", b"".join(plaintext)) from None
            try:
                nonce = ageenc.chunk_nonce(counter, False)
                piece = open_sealed(key, nonce, chunk)
            except ValueError:
                raise AgeError("payload failure", b"".join(plaintext)) from None
            plaintext.append(piece)
            nonces.append(nonce)
            continue
        if pos < len(payload):
            raise AgeError("payload failure", b"".join(plaintext) + piece)
        return b"".join(plaintext) + piece, nonces + [final]


def decrypt(data, identity):
    """The plaintext of an age file sealed to identity, its 32 raw bytes."""
    stanzas, mac_input, mac, payload = parse_header(dearmor(data))
    file_key = unwrap(stanzas, identity)
    check_mac(mac_input, mac, file_key)
    if len(payload) < 16:
        raise AgeError("header failure")
    return open_stream(payload, file_key)[0]


def load_vectors():
    """Yield (index entry, header fields, file) for every vector in the fixtures."""
    with open(os.path.join(TESTKIT, "index.json"), encoding="utf-8") as fh:
        index = json.load(fh)
    for entry in index:
        with open(os.path.join(TESTKIT, entry["name"]), "rb") as fh:
            head, _, file = fh.read().partition(b"\n\n")
        fields = {}
        for line in head.decode("utf-8").split("\n"):
            key, _, value = line.partition(": ")
            fields.setdefault(key, []).append(value)
        if fields.get("compressed") == ["zlib"]:
            file = zlib.decompress(file)
        yield entry, fields, file


def x25519_identities(fields):
    """The raw identities a vector lists for the X25519 recipient type."""
    return [data for hrp, data in map(ageenc.bech32_decode, fields.get("identity", []))
            if hrp == "age-secret-key-"]


def known_answer():
    """The pinned inputs of the known-answer fixture, and the fixture itself."""
    with open(KNOWN_ANSWER_INPUTS, encoding="utf-8") as fh:
        inputs = json.load(fh)
    with open(KNOWN_ANSWER, "rb") as fh:
        return inputs, fh.read()
