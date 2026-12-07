"""UTM-K (EPSG:5179) -> WGS84 for the juso coordinate API (A8).

The reference pairs were computed once, outside the collector, with Snyder's
forward Transverse Mercator series (USGS Professional Paper 1395, eq. 8-9 and
8-10; GRS80, lat0 38, lon0 127.5, k0 0.9996, FE 1,000,000, FN 2,000,000) —
a different formulation from the Krüger series the collector uses. Seoul
City Hall lands on the commonly quoted UTM-K value (about 953,901 /
1,952,032).
"""

import unittest

from collector.utmk import utmk_to_wgs84, wgs84_to_utmk

# (lat, lon) -> (x easting, y northing), Snyder forward, metres.
REFERENCES = (
    ((38.0, 127.5), (1_000_000.0, 2_000_000.0)),        # projection origin
    ((37.5665, 126.978), (953_901.1653, 1_952_032.0810)),  # Seoul City Hall
    ((33.5, 126.5), (907_112.7674, 1_501_351.6247)),    # Jeju, far south-west
    ((37.24, 131.87), (1_387_701.2730, 1_924_639.1151)),  # Ulleungdo, 4.4° east
    ((35.1796, 129.0756), (1_143_467.3797, 1_688_281.9820)),  # Busan
)
TOLERANCE_DEG = 1e-5


class UtmkTest(unittest.TestCase):
    def test_origin_is_exact(self):
        lat, lon = utmk_to_wgs84(1_000_000.0, 2_000_000.0)
        self.assertAlmostEqual(lat, 38.0, places=9)
        self.assertAlmostEqual(lon, 127.5, places=9)

    def test_known_points(self):
        for (lat, lon), (x, y) in REFERENCES:
            got_lat, got_lon = utmk_to_wgs84(x, y)
            self.assertLess(abs(got_lat - lat), TOLERANCE_DEG, (lat, lon))
            self.assertLess(abs(got_lon - lon), TOLERANCE_DEG, (lat, lon))

    def test_forward_matches_the_references_within_a_centimetre(self):
        for (lat, lon), (x, y) in REFERENCES:
            got_x, got_y = wgs84_to_utmk(lat, lon)
            self.assertLess(abs(got_x - x), 0.01, (lat, lon))
            self.assertLess(abs(got_y - y), 0.01, (lat, lon))

    def test_round_trip(self):
        for lat in (33.1, 35.0, 37.5, 38.6):
            for lon in (124.6, 126.0, 127.5, 129.4, 131.9):
                back = utmk_to_wgs84(*wgs84_to_utmk(lat, lon))
                self.assertAlmostEqual(back[0], lat, places=9)
                self.assertAlmostEqual(back[1], lon, places=9)

    def test_east_is_x_and_north_is_y(self):
        lat, lon = utmk_to_wgs84(1_010_000.0, 2_000_000.0)
        self.assertGreater(lon, 127.5)
        self.assertAlmostEqual(lat, 38.0, delta=0.01)


if __name__ == "__main__":
    unittest.main()
