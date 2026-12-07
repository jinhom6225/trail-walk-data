"""Korean province names -> the short form Durunubi uses in `sigun`
("경남 거제시"), shared by the kfs and std sources and the geocoder."""

from __future__ import annotations

from typing import Mapping, Optional

PROVINCES: Mapping[str, str] = {
    "서울특별시": "서울", "부산광역시": "부산", "대구광역시": "대구", "인천광역시": "인천", "광주광역시": "광주",
    "대전광역시": "대전", "울산광역시": "울산", "세종특별자치시": "세종", "경기도": "경기", "강원도": "강원",
    "강원특별자치도": "강원", "충청북도": "충북", "충청남도": "충남", "전라북도": "전북", "전북특별자치도": "전북",
    "전라남도": "전남", "경상북도": "경북", "경상남도": "경남", "제주특별자치도": "제주",
}


def short_province(name: str) -> Optional[str]:
    """"경상남도" -> "경남"; the short form itself is accepted too."""
    if name in PROVINCES:
        return PROVINCES[name]
    return name if name in PROVINCES.values() else None
