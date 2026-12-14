"""--hash auto (pgdelta.cli's default): the sender offers SHA-256 (native core and SHA instructions) and BLAKE3
(the blake3 package) where they hash at full speed, then BLAKE2b; the receiver picks.

The library's default stays BLAKE2b and sends no offer, so a session that doesn't ask for auto is unchanged on the
wire (tests/pgdelta_frames.py). With an offer, the receiver names its pick in ACCEPT and both ends hash with it.
"""
import importlib.util
import random
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from pgdelta import hashing, protocol, receiver as receiver_module, sender as sender_module
from pgdelta.errors import InvalidInput, ProtocolError

from pgdelta_support import PAGE, snapshot, transfer, write_tree

HAVE_BLAKE3 = importlib.util.find_spec('blake3') is not None
FAST_SHA256 = hashing.native_built() and hashing.sha_instructions()


class NegotiationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.source, self.basis, self.output = root / 'S', root / 'B', root / 'O'
        rng = random.Random(7)
        old = rng.randbytes(9 * PAGE)
        new = bytearray(old)
        new[3 * PAGE] ^= 1
        write_tree(self.source, {'base/1': bytes(new), 'base/2': rng.randbytes(PAGE)})
        write_tree(self.basis, {'base/1': old})

    def run_auto(self):
        return transfer(self.source, self.basis, self.output, hash_algorithm='auto')

    @unittest.skipUnless(HAVE_BLAKE3, 'the blake3 package is not installed')
    def test_both_ends_with_blake3_use_it(self):
        with mock.patch.object(hashing, 'native_built', lambda: False):
            self.assertEqual(hashing.offer(), ['blake3', 'blake2b'])
            outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'blake3')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    @unittest.skipUnless(HAVE_BLAKE3, 'the blake3 package is not installed')
    def test_a_receiver_without_blake3_picks_blake2b_from_the_offer(self):
        with mock.patch.object(receiver_module, 'usable', lambda algorithm: algorithm == 'blake2b'), \
                mock.patch.object(receiver_module, 'fast', lambda algorithm: algorithm == 'blake2b'):
            outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'blake2b')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    def test_a_sender_without_blake3_offers_nothing_and_hashes_blake2b(self):
        with mock.patch.object(hashing, 'usable', lambda algorithm: algorithm == 'blake2b'):
            outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'blake2b')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    def test_auto_offers_sha256_first_with_the_native_core_and_sha_instructions(self):
        with mock.patch.object(hashing, 'native_built', lambda: True), \
                mock.patch.object(hashing, 'sha_instructions', lambda: True):
            self.assertEqual(hashing.offer()[0], 'sha256')

    def test_auto_leaves_sha256_out_without_sha_instructions_or_the_native_core(self):
        for built, instructions in ((True, False), (False, True)):
            with mock.patch.object(hashing, 'native_built', lambda: built), \
                    mock.patch.object(hashing, 'sha_instructions', lambda: instructions):
                self.assertNotIn('sha256', hashing.offer())
                self.assertEqual(hashing.offer()[-1], 'blake2b')

    @unittest.skipUnless(FAST_SHA256, 'the native core is not built here, or the CPU has no SHA instructions')
    def test_both_ends_with_the_native_core_use_sha256(self):
        outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'sha256')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    def test_a_receiver_that_cannot_hash_sha256_fast_picks_the_next_offer(self):
        with mock.patch.object(sender_module, 'offer', lambda: ['sha256', 'blake2b']), \
                mock.patch.object(receiver_module, 'fast', lambda algorithm: algorithm == 'blake2b'):
            outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'blake2b')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    def test_a_receiver_takes_a_slow_offer_when_nothing_offered_is_fast_here(self):
        with mock.patch.object(sender_module, 'offer', lambda: ['sha256']), \
                mock.patch.object(receiver_module, 'fast', lambda algorithm: False):
            outcome = self.run_auto()
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'sha256')
        self.assertEqual(snapshot(self.output), snapshot(self.source))

    def test_the_library_default_offers_nothing(self):
        outcome = transfer(self.source, self.basis, self.output)
        self.assertIsNone(outcome.sender_error, repr(outcome.sender_error))
        self.assertEqual(outcome.sender['hash'], 'blake2b')

    def test_a_receiver_that_can_use_nothing_offered_refuses(self):
        # The sender's own name for offer(): patching hashing.offer alone left the real one in place, so without
        # the blake3 package (CI) nothing was offered and nothing refused.
        with mock.patch.object(sender_module, 'offer', lambda: ['blake3']), \
                mock.patch.object(receiver_module, 'usable', lambda algorithm: False), \
                mock.patch.object(receiver_module, 'fast', lambda algorithm: False):
            outcome = self.run_auto()
        self.assertIsInstance(outcome.receiver_error, InvalidInput)
        self.assertIn('none of the offered hashes', str(outcome.receiver_error))

    def test_an_offer_beside_a_fixed_hash_is_a_protocol_error(self):
        original = protocol.Channel.send_json

        def both(channel, code, value):
            if code == protocol.HELLO:
                value = dict(value, hash='blake2b', hash_offer=['blake2b'])
            return original(channel, code, value)

        with mock.patch.object(protocol.Channel, 'send_json', both):
            outcome = transfer(self.source, self.basis, self.output)
        self.assertIsInstance(outcome.receiver_error, ProtocolError)


if __name__ == '__main__':
    unittest.main()
