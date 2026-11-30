import hashlib
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webui"))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from gateway import ageenc  # noqa: E402
import age_testkit  # noqa: E402


def unhex(text):
    return bytes.fromhex("".join(c for c in text if c not in " :"))


def pinned_randomness(blob):
    """A rand(n) that hands out blob in draw order."""
    pos = 0

    def rand(n):
        nonlocal pos
        pos += n
        return blob[pos - n:pos]

    return rand


class X25519Vectors(unittest.TestCase):
    """RFC 7748, Section 5.2: a scalar and a u-coordinate give a shared secret."""

    VECTORS = (
        ("a546e36bf0527c9d3b16154b82465edd62144c0ac1fc5a18506a2244ba449ac4",
         "e6db6867583030db3594c1a424b15f7c726624ec26b3353b10a903a6d0ab1c4c",
         "c3da55379de9c6908e94ea4df28d084f32eccf03491c71f754b4075577a28552"),
        ("4b66e9d4d1b4673c5ad22691957d6af5c11b6421e0ea01d42ca4169e7918ba0d",
         "e5210f12786811d3f4b7959d0538ae2c31dbe7106fc03c3efc4cd549c715a493",
         "95cbde9476e8907d7aade45cb4b873f88b595a68799fa152e6f8f7647aac7957"),
        # The iterated test after one iteration: the base point times itself.
        ("09" + "00" * 31, "09" + "00" * 31,
         "422c8e7a6227d7bca1350b3e2bb7279f7897b87bb6854b783c60e80311ae3079"),
    )

    def test_shared_secret(self):
        for scalar, point, shared in self.VECTORS:
            with self.subTest(scalar=scalar):
                self.assertEqual(ageenc.x25519(bytes.fromhex(scalar), bytes.fromhex(point)),
                                 bytes.fromhex(shared))


class ChaCha20Poly1305Vectors(unittest.TestCase):
    """RFC 8439: the Poly1305 tag, then the AEAD's ciphertext and tag."""

    # Section 2.5.2
    POLY_KEY = unhex("85 d6 be 78 57 55 6d 33 7f 44 52 fe 42 d5 06 a8"
                     " 01 03 80 8a fb 0d b2 fd 4a bf f6 af 41 49 f5 1b")
    POLY_TAG = unhex("a8 06 1d c1 30 51 36 c6 c2 2b 8b af 0c 01 27 a9")

    # Section 2.8.2
    KEY = unhex("80 81 82 83 84 85 86 87 88 89 8a 8b 8c 8d 8e 8f"
                " 90 91 92 93 94 95 96 97 98 99 9a 9b 9c 9d 9e 9f")
    NONCE = unhex("07 00 00 00 40 41 42 43 44 45 46 47")
    AAD = unhex("50 51 52 53 c0 c1 c2 c3 c4 c5 c6 c7")
    PLAINTEXT = (b"Ladies and Gentlemen of the class of '99: If I could offer you "
                 b"only one tip for the future, sunscreen would be it.")
    CIPHERTEXT = unhex(
        " d3 1a 8d 34 64 8e 60 db 7b 86 af bc 53 ef 7e c2"
        " a4 ad ed 51 29 6e 08 fe a9 e2 b5 a7 36 ee 62 d6"
        " 3d be a4 5e 8c a9 67 12 82 fa fb 69 da 92 72 8b"
        " 1a 71 de 0a 9e 06 0b 29 05 d6 a5 b6 7e cd 3b 36"
        " 92 dd bd 7f 2d 77 8b 8c 98 03 ae e3 28 09 1b 58"
        " fa b3 24 e4 fa d6 75 94 55 85 80 8b 48 31 d7 bc"
        " 3f f4 de f0 8e 4b 7a 9d e5 76 d2 65 86 ce c6 4b"
        " 61 16")
    TAG = unhex("1a e1 0b 59 4f 09 e2 6a 7e 90 2e cb d0 60 06 91")

    def test_poly1305_tag(self):
        message = b"Cryptographic Forum Research Group"
        self.assertEqual(ageenc.poly1305(self.POLY_KEY, message), self.POLY_TAG)

    def test_aead_ciphertext_and_tag(self):
        sealed = ageenc.seal(self.KEY, self.NONCE, self.PLAINTEXT, self.AAD)
        self.assertEqual(sealed[:-16], self.CIPHERTEXT)
        self.assertEqual(sealed[-16:], self.TAG)


class StreamNonceConstruction(unittest.TestCase):
    """The payload nonce is an 11-byte big-endian chunk counter, then the flag."""

    def test_chunk_nonce(self):
        for counter, prefix in ((0, "00 " * 11), (1, "00 " * 10 + "01 "),
                                (255, "00 " * 10 + "ff "), (256, "00 " * 9 + "01 00 "),
                                (257, "00 " * 9 + "01 01 ")):
            with self.subTest(counter=counter):
                self.assertEqual(ageenc.chunk_nonce(counter, False), unhex(prefix + "00"))
                self.assertEqual(ageenc.chunk_nonce(counter, True), unhex(prefix + "01"))


class PublishedVectors(unittest.TestCase):
    """The age test kit, from tests/fixtures/age/testkit.

    A vector is checked when it names an X25519 identity and its expect is a
    stage decrypt() distinguishes. The other recipient types and the armor
    decoder are not this unit's.
    """

    STAGES = ("success", "no match", "HMAC failure", "header failure", "payload failure")

    @classmethod
    def setUpClass(cls):
        cls.vectors = [(entry, fields, file, age_testkit.x25519_identities(fields)[0])
                       for entry, fields, file in age_testkit.load_vectors()
                       if entry["expect"] in cls.STAGES
                       and age_testkit.x25519_identities(fields)]
        if not cls.vectors:
            raise AssertionError("no X25519 vector found under tests/fixtures/age")

    def successes(self):
        return [v for v in self.vectors if v[0]["expect"] == "success"]

    def failures(self):
        return [v for v in self.vectors if v[0]["expect"] != "success"]

    def test_success_vectors_decrypt_to_the_published_hash(self):
        for entry, fields, file, identity in self.successes():
            with self.subTest(vector=entry["name"]):
                plaintext = age_testkit.decrypt(file, identity)
                self.assertEqual(hashlib.sha256(plaintext).hexdigest(), fields["payload"][0])
                self.assertEqual(len(plaintext), entry["plaintext_size"])

    def test_failure_vectors_are_refused_at_the_published_stage(self):
        for entry, fields, file, identity in self.failures():
            with self.subTest(vector=entry["name"]):
                with self.assertRaises(age_testkit.AgeError) as caught:
                    age_testkit.decrypt(file, identity)
                self.assertEqual(caught.exception.stage, entry["expect"])
                # Only a payload failure publishes the hash of what was released.
                if entry["expect"] == "payload failure":
                    released = caught.exception.released
                    self.assertEqual(hashlib.sha256(released).hexdigest(), fields["payload"][0])

    def test_wrong_identity_fails(self):
        for entry, _, file, _ in self.successes():
            with self.subTest(vector=entry["name"]):
                with self.assertRaises(age_testkit.AgeError) as caught:
                    age_testkit.decrypt(file, bytes(32))
                self.assertEqual(caught.exception.stage, "no match")


class Encrypt(unittest.TestCase):
    """encrypt() against the specification's framing, armor, and freshness."""

    @classmethod
    def setUpClass(cls):
        cls.pinned, cls.known_answer = age_testkit.known_answer()
        cls.recipient = cls.pinned["recipient"]
        cls.identity = ageenc.bech32_decode(cls.pinned["identity"])[1]

    def payload_of(self, plaintext):
        """The sealed payload and its file key, header checks passed."""
        stanzas, mac_input, mac, payload = age_testkit.parse_header(
            age_testkit.dearmor(ageenc.encrypt(plaintext, self.recipient)))
        file_key = age_testkit.unwrap(stanzas, self.identity)
        age_testkit.check_mac(mac_input, mac, file_key)
        return payload, file_key

    def test_known_answer(self):
        rand = pinned_randomness(bytes.fromhex(self.pinned["randomness"]))
        plaintext = self.pinned["plaintext"].encode("utf-8")
        self.assertEqual(ageenc.encrypt(plaintext, self.recipient, rand=rand), self.known_answer)

    def test_fresh_randomness_per_file(self):
        plaintext = b"the same profile, sealed twice"
        sealed = [ageenc.encrypt(plaintext, self.recipient) for _ in range(2)]
        first, second = [age_testkit.parse_header(age_testkit.dearmor(out)) for out in sealed]
        self.assertNotEqual(first[0], second[0])
        self.assertNotEqual(first[3][:16], second[3][:16])
        self.assertNotEqual(first[3][16:], second[3][16:])
        for out in sealed:
            self.assertEqual(age_testkit.decrypt(out, self.identity), plaintext)

    def test_stream_boundaries(self):
        # The final chunk is empty only when the whole payload is empty.
        for size, chunks in ((0, 1), (64 * 1024, 1), (64 * 1024 + 1, 2), (192 * 1024, 3)):
            with self.subTest(size=size):
                plaintext, nonces = age_testkit.open_stream(*self.payload_of(bytes(size)))
                self.assertEqual((len(plaintext), len(nonces)), (size, chunks))
                self.assertEqual([nonce[-1] for nonce in nonces], [0] * (chunks - 1) + [1])

    def test_stream_cut_at_a_chunk_boundary_is_refused(self):
        payload, file_key = self.payload_of(bytes(64 * 1024 + 1))
        with self.assertRaises(age_testkit.AgeError) as caught:
            age_testkit.open_stream(payload[:16 + 64 * 1024 + 16], file_key)
        self.assertEqual(caught.exception.stage, "payload failure")

    def test_armor_shape(self):
        out = ageenc.encrypt(b"age", self.recipient)
        self.assertTrue(out.startswith(b"-----BEGIN AGE ENCRYPTED FILE-----\n"))
        self.assertTrue(out.endswith(b"\n-----END AGE ENCRYPTED FILE-----\n"))
        lines = out[:-1].split(b"\n")
        for line in lines[1:-1]:
            self.assertRegex(line, rb"^[A-Za-z0-9+/]+={0,2}$")
        self.assertEqual([len(line) for line in lines[1:-2]], [64] * (len(lines) - 3))


if __name__ == "__main__":
    unittest.main()
