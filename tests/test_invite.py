"""The invite (one line: address and code) and the host's public-address lookup."""

import io
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from krita_coop import net  # noqa: E402


class InviteTests(unittest.TestCase):
    def test_what_the_host_copies_is_what_the_guest_pastes(self):
        invite = net.make_invite("203.0.113.5", 27761, "QRST-WXYZ")
        self.assertEqual(invite, "203.0.113.5:27761 QRST-WXYZ")
        address, code = net.parse_invite(invite)
        self.assertEqual((address, code), ("203.0.113.5:27761", "QRST-WXYZ"))
        self.assertEqual(net.parse_address(address), ("203.0.113.5", 27761))

    def test_pasted_with_things_around_it(self):
        for text in ("  203.0.113.5:27761   QRST-WXYZ\n", "203.0.113.5:27761/QRST-WXYZ",
                     "join me: 203.0.113.5:27761, qrst-wxyz", "203.0.113.5:27761 QRSTWXYZ",
                     "(203.0.113.5:27761) 'QRST-WXYZ'"):
            address, code = net.parse_invite(text)
            self.assertEqual(address, "203.0.113.5:27761", text)
            self.assertEqual(net.normalize_code(code), "QRSTWXYZ", text)

    def test_the_older_form_still_works(self):
        old = "Krita Coop - address: 192.168.1.20:27760 or 10.2.0.2:27760  code: QRST-WXYZ"
        self.assertEqual(net.parse_invite(old), ("192.168.1.20:27760", "QRST-WXYZ"))

    def test_host_names_and_ipv6(self):
        self.assertEqual(net.parse_invite("my-pc.example.org ABCD-2345"), ("my-pc.example.org", "ABCD-2345"))
        self.assertEqual(net.parse_invite("[2001:db8::1]:5000 ABCD-2345"), ("[2001:db8::1]:5000", "ABCD-2345"))
        self.assertEqual(net.parse_invite("localhost:5000 ABCD-2345")[0], "localhost:5000")

    def test_incomplete_invites_say_what_is_missing(self):
        with self.assertRaisesRegex(ValueError, "code is missing"):
            net.parse_invite("203.0.113.5:27761")
        for text in ("QRST-WXYZ", "", "   "):
            with self.assertRaisesRegex(ValueError, "Paste the invite"):
                net.parse_invite(text)

    def test_local_address_for_the_invite(self):
        self.assertEqual(net.best_local_address(["10.2.0.2", "192.168.1.20"]), "192.168.1.20")
        self.assertEqual(net.best_local_address(["10.2.0.2"]), "10.2.0.2")
        self.assertIsNone(net.best_local_address([]))


class PublicAddressTests(unittest.TestCase):
    def answers(self, table):
        """urlopen that answers per URL: text, or an exception to raise."""
        asked = []

        def urlopen(req, timeout=None):
            asked.append(req.full_url)
            a = table[req.full_url]
            if isinstance(a, Exception):
                raise a
            r = io.BytesIO(a.encode())
            r.__enter__ = lambda *args: r
            r.__exit__ = lambda *args: False
            return r
        return asked, mock.patch("urllib.request.urlopen", urlopen)

    def test_first_service_that_answers_with_an_address(self):
        asked, patch = self.answers({"https://a": OSError("no certificates"), "https://b": "93.184.216.34\n",
                                     "http://c": "93.184.216.35"})
        with patch:
            self.assertEqual(net.public_address(services=("https://a", "https://b", "http://c")), "93.184.216.34")
        self.assertEqual(asked, ["https://a", "https://b"])

    def test_nonsense_and_private_addresses_are_not_taken(self):
        _, patch = self.answers({"https://a": "<html>blocked</html>", "https://b": "192.168.1.20",
                                 "https://c": "2001:db8::1"})
        with patch:
            self.assertIsNone(net.public_address(services=("https://a", "https://b", "https://c")))

    def test_no_network(self):
        _, patch = self.answers({"https://a": OSError("unreachable")})
        with patch:
            self.assertIsNone(net.public_address(services=("https://a",)))


if __name__ == "__main__":
    unittest.main()
