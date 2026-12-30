"""kb_search 가 돌려주는 비슷한 항목(similar)의 모양. 서버(mcp_server/server.py)와 PC 프록시(mcp_server/proxy.py)가 같이 쓴다.

similar 는 맞는 항목이 0건일 때만 채워지고 한 번에 20건까지 온다. 답변 전문과 판정 필드를 그대로 실으면 검색이 전부
빗나간 호출 한 번이 수천 토큰을 모델 문맥에 넣는다. 그래서 번호·분류·질문·주소만 남기고, 본문은 kb_get 으로 읽게 한다.
category_path 는 프록시가 학습용 대분류를 가르는 데(set_apart) 쓴다.
웹 API(/api/search)와 즉석 질문 훅은 Store 의 결과를 그대로 쓰므로 여기서 줄인 것과 무관하다.
"""
SIMILAR_KEYS = ("id", "category_path", "question", "url")


def brief(item: dict) -> dict:
    return {k: item[k] for k in SIMILAR_KEYS if k in item}


def brief_similar(data: dict) -> dict:
    """kb_search 결과에서 similar 항목만 줄인 사본. similar 가 목록이 아니면 그대로 돌려준다."""
    similar = data.get("similar")
    if not isinstance(similar, list):
        return data
    return {**data, "similar": [brief(h) if isinstance(h, dict) else h for h in similar]}
