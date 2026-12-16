"""실제 면적과 사례 단가를 이용한 가견적. 외부 DB와 모델을 쓰지 않는다."""

from unittest.mock import AsyncMock

import pytest
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError

from app.core.deps import get_engine, get_pending_estimate_repository
from app.domain.detail_pricing import area_unit_rate
from app.domain.estimate_engine import EstimateEngine
from app.main import app
from app.schemas.estimate import EstimateRequest


def wallpaper(area=8.4):
    return {
        "공종": ["도배"],
        "시공범위": "부분",
        "평수": 30,
        "자재등급": "고급",
        "철거여부": "없음",
        "엘리베이터": "없음",
        "층수": 5,
        "도배": {
            "범위": ["거실"],
            "도배지종류": "실크벽지",
            "초배포함": "없음",
            "상세범위": [{"공간": "거실", "시공면": "벽 한 면", "면적_m2": area}],
        },
    }


def tile():
    return {
        "공종": ["욕실"],
        "평수": 30,
        "시공범위": "부분",
        "철거여부": "없음",
        "욕실": {
            "개수": 2,
            "시공범위": "타일 교체",
            "타일상세": {"재질": "포세린", "규격": "600×600", "원산지": "국산", "면적_m2": 20},
        },
    }


def cases(category="도배", description="실크벽지", rate=10_000):
    return [
        {
            "article_id": str(i),
            "total_cost": 30_000_000,
            "size_pyeong": 30,
            "cost_도배": 3_000_000,
            "cost_타일": 6_000_000,
            "cost_목공": 1_000_000,
            "parsed_estimate": {
                "line_items": [
                    {
                        "category": category,
                        "description": description,
                        "unit": "㎡",
                        "quantity": 100,
                        "unit_price": rate,
                        "amount": rate * 100,
                    },
                    {"category": category, "description": "인건비", "amount": 200_000},
                    {"category": category, "description": "운송비", "amount": 30_000},
                ]
            },
        }
        for i in range(3)
    ]


def engine_for(docs):
    engine = EstimateEngine(case_repository=AsyncMock(), embedder=None, reranker=None)
    engine.retrieve_cases = AsyncMock(return_value=docs)
    return engine


async def test_거실_한_면은_실측_면적만_반영하고_인건비와_운송비를_유지한다():
    engine = engine_for(cases())
    result = await engine.generate(wallpaper())
    assert result["상세_산정_버전"] == 1
    assert result["총_견적_범위"] == {"최소": 314_000, "중간": 314_000, "최대": 314_000}
    assert "현장_견적_필요" not in result
    assert "사다리차" not in str(result["보정_적용"])
    items = result["공종별_항목_명세"]["도배"]
    assert {row["description"]: row["amount_range"]["중간"] for row in items} == {
        "자재비 (8.4㎡)": 84_000,
        "인건비": 200_000,
        "운송비": 30_000,
    }
    assert all(row["등장_사례_수"] == 3 for row in items)
    inp = wallpaper()
    inp["도배"]["상세범위"].append({"공간": "침실1", "시공면": "천장만", "면적_m2": 8.4})
    assert (await engine.generate(inp))["총_견적_범위"]["중간"] == 398_000
    engine._cases.find_by_article_ids.assert_not_awaited()


async def test_불완전하거나_중복된_사례에서_전체_공사비로_대체하지_않는다():
    docs = cases()
    incomplete = cases()
    incomplete[0]["parsed_estimate"]["line_items"].pop()
    for data in [[], docs[:2], [docs[0]] * 4, incomplete]:
        out = await engine_for(data).generate(wallpaper())
        assert "error" not in out
        assert "총_견적_범위" not in out
        assert out["공종별_단가_범위"] == {}
        assert out["참고_사례_수"] < 3
        assert "도배" in out["현장_견적_필요"]


async def test_명세가_없는_검색_결과는_한_번만_조회하고_일치한_견적만_센다():
    docs = cases()
    docs.append({**cases(description="합지벽지")[0], "article_id": "3"})
    summaries = [{k: v for k, v in doc.items() if k != "parsed_estimate"} for doc in docs]
    engine = engine_for(summaries + [summaries[0]])
    engine._cases.find_by_article_ids.return_value = {doc["article_id"]: doc for doc in docs}
    out = await engine.generate(wallpaper())
    engine._cases.find_by_article_ids.assert_awaited_once_with(["0", "1", "2", "3"])
    assert out["reference_case_ids"] == ["0", "1", "2"]
    assert out["참고_사례_수"] == len(out["참고_사례"]) == 3


async def test_초배_요청은_금액이_확인되는_사례만_쓴다():
    inp = wallpaper()
    inp["도배"]["초배포함"] = "있음"
    assert "도배" in (await engine_for(cases()).generate(inp))["현장_견적_필요"]


def test_평_환산과_단가_모순():
    assert area_unit_rate({"unit": "평", "quantity": 1, "amount": 33058})[0] == pytest.approx(10000.045)
    assert area_unit_rate({"unit": "식", "quantity": 1, "amount": 10000}) is None
    assert area_unit_rate({"unit": "㎡", "quantity": 2, "amount": 10000, "unit_price": 10000}) is None


async def test_타일은_재질_규격_원산지가_모두_같아야_하고_욕실_수로_곱하지_않는다():
    result = await engine_for(cases("타일공사", "국산 포세린 600x600", 25_000)).generate(tile())
    assert result["총_견적_범위"]["중간"] == 730_000
    for desc in [
        "수입 포세린 600×600",
        "국산 포세린 1600×600",
        "국산 자기질 600×600",
        "포세린 600×600",
        "국산 포세린 600×600,300×600",
        "국산·수입 포세린 600×600",
    ]:
        out = await engine_for(cases("타일", desc)).generate(tile())
        assert "욕실" in out["현장_견적_필요"]


async def test_욕실_전면_공사는_타일_명세만_제공한다():
    inp = tile()
    inp["욕실"]["시공범위"] = "전면 리모델링"
    out = await engine_for(cases("타일", "국산 포세린 600×600")).generate(inp)
    assert out["공종별_항목_명세"]["욕실"]
    assert "총_견적_범위" not in out
    assert "방수" in out["현장_견적_필요"]["욕실"]


async def test_혼합_공정은_일반_공정에만_등급을_적용하고_상세_금액이_없으면_총액을_생략한다():
    inp = wallpaper()
    inp.update(공종=["도배", "목공"], 엘리베이터="있음")
    out = await engine_for(cases("도배공사")).generate(inp)
    assert out["총_견적_범위"]["중간"] == 314_000 + 1_250_000
    inp["공종"].append("마감/공과잡비")
    out = await engine_for(cases(description="합지벽지")).generate(inp)
    assert "총_견적_범위" not in out
    assert list(out["공종별_단가_범위"]) == ["목공"]


async def test_일반_명세도_같은_견적의_인건비와_운송비를_항목별로_합친다():
    docs = cases()
    for doc in docs:
        doc["parsed_estimate"]["line_items"].extend(
            [
                {"category": "도배공사", "description": "노무비", "amount": 50_000},
                {"category": "도배공사", "description": "운반비", "amount": 10_000},
            ]
        )
    spec = await engine_for(docs).collect_line_items(docs + [docs[0]], ["도배"])
    for key, median in [("인건비", 250_000), ("운송비", 40_000)]:
        (row,) = [r for r in spec["도배"] if r["description"] == key]
        assert row["등장_사례_수"] == 3
        assert row["amount_range"]["중간"] == median


@pytest.mark.parametrize("area", [0, -1, float("inf"), float("nan"), True, "10"])
def test_잘못된_면적_거부(area):
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(wallpaper(area))


def test_타일_교체_조건_검증():
    inp = tile()
    inp["욕실"]["타일상세"]["재질"] = "미지정"
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(inp)
    del inp["욕실"]["타일상세"]
    with pytest.raises(ValidationError):
        EstimateRequest.model_validate(inp)


async def test_라우터와_저장용_데이터에_상세_입력과_현장_견적_안내가_유지된다(monkeypatch):
    pending = AsyncMock()
    pending.create.return_value = "tok_detail"
    engine = engine_for(cases())
    monkeypatch.setitem(app.dependency_overrides, get_engine, lambda: engine)
    monkeypatch.setitem(app.dependency_overrides, get_pending_estimate_repository, lambda: pending)
    inp = wallpaper()
    inp.update(지역="비수도권")
    inp["도배"].update(범위=["천장"], 상세범위=[{"공간": "전체 공간", "시공면": "천장만", "면적_m2": 12}])
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        for payload in [inp, tile()]:
            resp = await client.post(
                "/estimates/generate", json=payload, headers={"x-user-id": "detail_test"}
            )
            assert resp.status_code == 200, resp.text
            data = resp.json()
            assert data["상세_산정_버전"] == 1
            assert data["estimate_token"] == "tok_detail"
            _, saved_input, saved = pending.create.await_args.args
            if "도배" in payload:
                assert saved_input["지역"] == "지방"
                assert saved_input["도배"]["상세범위"] == inp["도배"]["상세범위"]
                assert data["총_견적_범위"]["중간"] == 350_000
                assert "현장_견적_필요" not in data
            else:
                assert saved_input["욕실"]["타일상세"] == payload["욕실"]["타일상세"]
                assert "총_견적_범위" not in data and "총_견적_범위" not in saved
                assert data["현장_견적_필요"] == saved["현장_견적_필요"]
