"""Testlauf des Beispielprojekts: ``python3 -m unittest discover -p "pruefe_*.py" -q``."""

import unittest

from gruss import gruss


class PruefeGruss(unittest.TestCase):
    def test_nennt_den_namen(self):
        self.assertEqual(gruss("Welt"), "Hallo, Welt!")

    def test_endet_mit_ausrufezeichen(self):
        self.assertTrue(gruss("Daniel").endswith("!"))


if __name__ == "__main__":
    unittest.main()
