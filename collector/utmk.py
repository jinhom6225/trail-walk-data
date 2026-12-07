"""UTM-K (EPSG:5179) <-> WGS84 latitude/longitude, pure Python.

The juso coordinate API (좌표제공 API) answers `entX`/`entY` in UTM-K:
Transverse Mercator on GRS80, latitude of origin 38°N, central meridian
127.5°E, scale 0.9996, false easting 1,000,000 m, false northing
2,000,000 m (the definition business.juso.go.kr itself uses for
EPSG:5179). GRS80 and WGS84 differ by well under a millimetre here, so the
result is used as WGS84.

Krüger series in n to the 6th order (Karney 2011, "Transverse Mercator with
an accuracy of a few nanometers"): sub-millimetre across Korea.
"""

from __future__ import annotations

import math
from typing import Tuple

_A = 6378137.0
_F = 1 / 298.257222101
_K0 = 0.9996
_LAT0 = 38.0
_LON0 = 127.5
_FALSE_EASTING = 1_000_000.0
_FALSE_NORTHING = 2_000_000.0

_N = _F / (2 - _F)
_E = math.sqrt(_F * (2 - _F))
_RECTIFYING = _A / (1 + _N) * (1 + _N**2 / 4 + _N**4 / 64 + _N**6 / 256)

_n = _N
_ALPHA = (
    _n / 2 - 2 * _n**2 / 3 + 5 * _n**3 / 16 + 41 * _n**4 / 180 - 127 * _n**5 / 288 + 7891 * _n**6 / 37800,
    13 * _n**2 / 48 - 3 * _n**3 / 5 + 557 * _n**4 / 1440 + 281 * _n**5 / 630 - 1983433 * _n**6 / 1935360,
    61 * _n**3 / 240 - 103 * _n**4 / 140 + 15061 * _n**5 / 26880 + 167603 * _n**6 / 181440,
    49561 * _n**4 / 161280 - 179 * _n**5 / 168 + 6601661 * _n**6 / 7257600,
    34729 * _n**5 / 80640 - 3418889 * _n**6 / 1995840,
    212378941 * _n**6 / 319334400,
)
_BETA = (
    _n / 2 - 2 * _n**2 / 3 + 37 * _n**3 / 96 - _n**4 / 360 - 81 * _n**5 / 512 + 96199 * _n**6 / 604800,
    _n**2 / 48 + _n**3 / 15 - 437 * _n**4 / 1440 + 46 * _n**5 / 105 - 1118711 * _n**6 / 3870720,
    17 * _n**3 / 480 - 37 * _n**4 / 840 - 209 * _n**5 / 4480 + 5569 * _n**6 / 90720,
    4397 * _n**4 / 161280 - 11 * _n**5 / 504 - 830251 * _n**6 / 7257600,
    4583 * _n**5 / 161280 - 108847 * _n**6 / 3991680,
    20648693 * _n**6 / 638668800,
)


def _conformal_lat(phi: float) -> float:
    """Geodetic latitude (radians) -> conformal latitude (radians)."""
    tau = math.tan(phi)
    sigma = math.sinh(_E * math.atanh(_E * tau / math.sqrt(1 + tau * tau)))
    return math.atan(tau * math.sqrt(1 + sigma * sigma) - sigma * math.sqrt(1 + tau * tau))


def _geodetic_lat(chi: float) -> float:
    """Conformal latitude -> geodetic latitude (Newton on tan, Karney eq. 19-21)."""
    tau_c = math.tan(chi)
    tau = tau_c
    for _ in range(8):
        sigma = math.sinh(_E * math.atanh(_E * tau / math.sqrt(1 + tau * tau)))
        tau_i = tau * math.sqrt(1 + sigma * sigma) - sigma * math.sqrt(1 + tau * tau)
        step = ((tau_c - tau_i) / math.sqrt(1 + tau_i * tau_i)
                * (1 + (1 - _E * _E) * tau * tau) / ((1 - _E * _E) * math.sqrt(1 + tau * tau)))
        tau += step
        if abs(step) < 1e-14:
            break
    return math.atan(tau)


def _meridian_northing(phi: float) -> float:
    """Northing of latitude `phi` on the central meridian, unscaled (m)."""
    xi = _conformal_lat(phi)
    return _RECTIFYING * (xi + sum(a * math.sin(2 * j * xi) for j, a in enumerate(_ALPHA, start=1)))


_Y0 = _meridian_northing(math.radians(_LAT0))


def wgs84_to_utmk(lat: float, lon: float) -> Tuple[float, float]:
    """(lat, lon) degrees -> (x easting, y northing) metres."""
    chi = _conformal_lat(math.radians(lat))
    dlon = math.radians(lon - _LON0)
    xi_p = math.atan2(math.tan(chi), math.cos(dlon))
    eta_p = math.atanh(math.cos(chi) * math.sin(dlon))
    xi, eta = xi_p, eta_p
    for j, a in enumerate(_ALPHA, start=1):
        xi += a * math.sin(2 * j * xi_p) * math.cosh(2 * j * eta_p)
        eta += a * math.cos(2 * j * xi_p) * math.sinh(2 * j * eta_p)
    x = _FALSE_EASTING + _K0 * _RECTIFYING * eta
    y = _FALSE_NORTHING + _K0 * (_RECTIFYING * xi - _Y0)
    return x, y


def utmk_to_wgs84(x: float, y: float) -> Tuple[float, float]:
    """(x easting, y northing) metres -> (lat, lon) degrees."""
    xi = ((y - _FALSE_NORTHING) / _K0 + _Y0) / _RECTIFYING
    eta = (x - _FALSE_EASTING) / (_K0 * _RECTIFYING)
    xi_p, eta_p = xi, eta
    for j, b in enumerate(_BETA, start=1):
        xi_p -= b * math.sin(2 * j * xi) * math.cosh(2 * j * eta)
        eta_p -= b * math.cos(2 * j * xi) * math.sinh(2 * j * eta)
    chi = math.asin(math.sin(xi_p) / math.cosh(eta_p))
    dlon = math.atan2(math.sinh(eta_p), math.cos(xi_p))
    return math.degrees(_geodetic_lat(chi)), _LON0 + math.degrees(dlon)
