"""부분 도배와 욕실 타일의 실측 면적에 같은 자재를 사용한 견적의 단가를 적용한다."""

import math
import re
import statistics
from collections import defaultdict
from dataclasses import dataclass

from app.domain.unit_price_reference import normalize_unit
from pipeline.categories import normalize_category

MIN_CASES = 3
M2_PER_PYEONG = 400 / 121
WALLPAPER = {"실크벽지": "실크", "합지벽지": "합지", "천연벽지": "천연"}
TILE_MATERIALS = {"도기질", "자기질", "포세린"}
ORIGINS = {"국산", "수입"}


@dataclass
class DetailQuote:
    case_ids: set[str]
    amounts: dict[str, int] | None
    items: list[dict]
    note: str = ""
    reason: str = ""


def detail_areas(inp: dict) -> dict[str, float]:
    """요청 검증을 통과한 면적의 합계. 타일 면적은 모든 욕실의 합계로 입력받는다."""
    areas = {}
    selected = inp.get("공종", [])
    rooms = (inp.get("도배") or {}).get("상세범위")
    if "도배" in selected and rooms:
        areas["도배"] = sum(room["면적_m2"] for room in rooms)
    tile = (inp.get("욕실") or {}).get("타일상세")
    if "욕실" in selected and tile:
        areas["욕실"] = tile["면적_m2"]
    return areas


def _positive(value) -> bool:
    return (
        isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) and value > 0
    )


def _compact(value: str) -> str:
    text = re.sub(r"\s+", "", str(value)).lower()
    return re.sub(r"(?<=\d)[x*✕](?=\d)", "×", text)


def ancillary_name(description: str) -> str | None:
    text = _compact(description)
    for keywords, label in [
        (("인건비", "안건비", "노무비", "시공비"), "인건비"),
        (("운송비", "운반비", "배송비", "양중비"), "운송비"),
        (("초배", "삼중지"), "초배 작업"),
        (("부자재", "접착", "줄눈", "본드"), "부자재"),
        (("퍼티", "바탕면", "평탄화"), "바탕면 작업"),
    ]:
        if any(word in text for word in keywords):
            return label
    return None


def area_unit_rate(item: dict) -> tuple[float, float] | None:
    """수량과 금액이 확인되는 행의 원/㎡ 단가와 면적. 단가 열이 모순되면 제외한다."""
    unit = normalize_unit(item.get("unit"))
    conversion = {"m2": 1, "평": M2_PER_PYEONG}.get(unit)
    quantity, amount = item.get("quantity"), item.get("amount")
    if conversion is None or not _positive(quantity) or not _positive(amount):
        return None
    unit_price = item.get("unit_price")
    if _positive(unit_price) and abs(unit_price * quantity - amount) > max(1, amount * 0.02):
        return None
    area = quantity * conversion
    if not _positive(area) or not _positive(amount / area):
        return None
    return amount / area, area


def _matches_material(process: str, description: str, options: dict) -> bool:
    text = _compact(description)
    if process == "도배":
        return {name for name, word in WALLPAPER.items() if word in text} == {options["도배지종류"]}
    tile = options["타일상세"]
    # 큰 치수의 일부(1600×600), 원산지 또는 규격이 섞인 품목은 쓰지 않는다.
    dimensions = re.findall(r"(?<!\d)(\d{3,4})×(\d{3,4})(?!\d)", text)
    wanted = sorted(tile["규격"].split("×"))
    return (
        {word for word in TILE_MATERIALS if word in text} == {tile["재질"]}
        and {word for word in ORIGINS if word in text} == {tile["원산지"]}
        and bool(dimensions)
        and all(sorted(pair) == wanted for pair in dimensions)
    )


def _sample(doc: dict, process: str, area: float, options: dict) -> dict | None:
    category = "도배" if process == "도배" else "타일"
    main = []
    extras = defaultdict(float)
    for row in (doc.get("parsed_estimate") or {}).get("line_items") or []:
        if normalize_category(row.get("category") or "") != category or not _positive(row.get("amount")):
            continue
        description = row.get("description") or ""
        extra = ancillary_name(description)
        if extra:
            if extra == "초배 작업" and options.get("초배포함") == "없음":
                continue
            rate = area_unit_rate(row)
            # 인건비와 운송비는 수량/면적 비율로 줄이지 않는다.
            extras[extra] += rate[0] * area if rate and extra not in {"인건비", "운송비"} else row["amount"]
        elif _matches_material(process, description, options):
            rate = area_unit_rate(row)
            if rate:
                main.append(rate)
    if not main or not extras.get("인건비") or not extras.get("운송비"):
        return None
    if process == "도배" and options.get("초배포함") in {"있음", "모름"} and not extras.get("초배 작업"):
        return None
    # 같은 견적에 여러 행이 있으면 면적으로 가중 평균한 단가 하나만 쓴다.
    material = sum(rate * size for rate, size in main) / sum(size for _, size in main) * area
    if not _positive(material) or not _positive(material + sum(extras.values())):
        return None
    return {"자재비": material, **extras}


def _amount_range(values: list[float]) -> dict[str, int]:
    ordered = sorted(values)
    n = len(ordered)
    low, high = (ordered[0], ordered[-1]) if n < 4 else (ordered[n // 4], ordered[3 * n // 4])
    return {"최소": round(low), "중간": round(statistics.median(ordered)), "최대": round(high)}


def price_detail(process: str, area: float, options: dict, documents: dict[str, dict]) -> DetailQuote:
    """견적별로 완전한 표본만 사용한다. 욕실 전면 공사에서는 타일 명세만 제공한다."""
    samples = {
        aid: sample
        for aid, doc in documents.items()
        if aid and (sample := _sample(doc, process, area, options))
    }
    if len(samples) < MIN_CASES:
        return DetailQuote(
            set(samples),
            None,
            [],
            reason=f"같은 자재·규격의 면적 단가와 인건비·운송비가 확인되는 견적이 {MIN_CASES}건 미만이에요. 현장 견적이 필요해요.",
        )

    items = []
    for key in dict.fromkeys(key for sample in samples.values() for key in sample):
        values = [sample[key] for sample in samples.values() if key in sample]
        items.append(
            {
                "description": f"{key} ({area:g}㎡)" if key == "자재비" else key,
                "amount_range": _amount_range(values),
                "등장_사례_수": len(values),
            }
        )
    note = f"{process} 시공 면적 {area:g}㎡에 같은 자재를 쓴 견적 {len(samples)}건의 단가를 적용했어요. 인건비와 운송비는 따로 더했어요."
    if process == "욕실" and options.get("시공범위") != "타일 교체":
        return DetailQuote(
            set(samples),
            None,
            items,
            note,
            "타일 비용은 아래에 표시했어요. 도기·수전·방수 등 나머지 욕실 공사는 현장 견적이 필요해요.",
        )
    amounts = _amount_range([sum(sample.values()) for sample in samples.values()])
    return DetailQuote(set(samples), amounts, items, note)
