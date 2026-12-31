"""Release signature verification tests (stdlib Ed25519)."""

import subprocess
import sys
import tempfile
import unittest
import base64
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if not (ROOT / "web_app.py").exists() and (ROOT.parent / "web_app.py").exists():
    ROOT = ROOT.parent
if not (ROOT / ".gitignore").exists() and (ROOT.parent / ".gitignore").exists():
    ROOT = ROOT.parent


class VerifyReleaseTests(unittest.TestCase):
    def test_round_trip_and_tamper(self):
        # Sign a tiny artifact with the real signer (dev-only cryptography),
        # verify with the stdlib verifier, then tamper and expect failure.
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            artifact = root / "OpenBox-test.AppImage"
            artifact.write_bytes(b"fake release bytes\n")
            key_path = root / "ed25519.key"
            try:
                from cryptography.hazmat.primitives import serialization
                from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
            except ImportError:
                self.skipTest("cryptography not installed")
            key = Ed25519PrivateKey.generate()
            if hasattr(key, "private_bytes_raw"):
                raw_key = key.private_bytes_raw()
            else:
                raw_key = key.private_bytes(
                    encoding=serialization.Encoding.Raw,
                    format=serialization.PrivateFormat.Raw,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            key_path.write_bytes(raw_key)

            sign = subprocess.run(
                [sys.executable, str(ROOT / "scripts/sign_release.py"),
                 "--key", str(key_path), "--out", str(root / "artifact.sig"),
                 "--public-key-out", str(root / "release.pub"), str(artifact)],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            self.assertEqual(sign.returncode, 0, sign.stderr)
            pub = root / "release.pub"
            self.assertTrue(pub.is_file(), "signer must emit the public key")

            # Text key encodings are accepted for CI secrets, and signing
            # without --public-key-out must not overwrite a working-tree key.
            encoded_key = root / "encoded.key"
            encoded_key.write_text(base64.b64encode(raw_key).decode("ascii"))
            encoded_sig = root / "encoded.sig"
            encoded = subprocess.run(
                [sys.executable, str(ROOT / "scripts/sign_release.py"),
                 "--key", str(encoded_key), "--out", str(encoded_sig), str(artifact)],
                cwd=root, capture_output=True, text=True, check=False,
            )
            self.assertEqual(encoded.returncode, 0, encoded.stderr)
            self.assertFalse((root / "openbox-release.pub").exists())

            verify = subprocess.run(
                [sys.executable, str(ROOT / "scripts/verify_release.py"),
                 "--key", str(pub), str(artifact), str(root / "artifact.sig")],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            self.assertEqual(verify.returncode, 0, verify.stderr)

            with artifact.open("ab") as handle:
                handle.write(b"tampered")
            tamper = subprocess.run(
                [sys.executable, str(ROOT / "scripts/verify_release.py"),
                 "--key", str(pub), str(artifact), str(root / "artifact.sig")],
                cwd=ROOT, capture_output=True, text=True, check=False,
            )
            self.assertNotEqual(tamper.returncode, 0)
            self.assertIn("digest mismatch", tamper.stderr)

    def test_small_order_points_are_rejected_like_the_updater(self):
        """IN-27: the standalone verifier must reject what app/updates.py rejects.

        The order-8 pair used to be accepted here while the in-app updater
        refused it, so a crafted key could pass the release verifier.
        """
        sys.path.insert(0, str(ROOT / "scripts"))
        import verify_release

        for encoding in (
            "26e8958fc2b227b045c3f489f2ef98f0d5dfac05d3c63339b13802886d53fc05",
            "c7176a703d4dd84fba3c0b760d10670f2a2053fa2c39ccc64ec7fd7792ac037a",
        ):
            point = bytes.fromhex(encoding)
            with self.assertRaises(ValueError, msg="order-8 point must be rejected"):
                verify_release._point_decompress(point)
            # Verification reports failure instead of raising a traceback.
            self.assertFalse(verify_release.verify_ed25519(point, bytes(64), b"payload"))

        # Malformed input is a failure, never an exception.
        self.assertFalse(verify_release.verify_ed25519(b"\xff" * 32, bytes(64), b"payload"))
        self.assertFalse(verify_release.verify_ed25519(b"\x01" * 7, bytes(64), b"payload"))

    def test_the_two_verifiers_share_the_same_small_order_blocklist(self):
        """IN-27: verifier and updater must not drift apart again."""
        import re

        sys.path.insert(0, str(ROOT / "scripts"))
        import verify_release

        updater = (ROOT / "app" / "updates.py").read_text(encoding="utf-8")
        start = updater.index("_SMALL_ORDER_Y = frozenset(")
        block = updater[start:].split("\n)", 1)[0]
        expected = set(re.findall(r'"([0-9a-f]{64})"', block))
        self.assertEqual(len(expected), 5, expected)
        self.assertEqual(
            verify_release._SMALL_ORDER_Y,
            {
                int.from_bytes(bytes.fromhex(encoding), "little") & ((1 << 255) - 1)
                for encoding in expected
            },
        )


if __name__ == "__main__":
    unittest.main()
