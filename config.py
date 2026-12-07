# -*- coding: utf-8 -*-
"""
필터 기준. 튜닝은 전부 이 파일에서만 한다. watch.py는 건드릴 필요 없음.
"""

# ── 수집 대상 사이트 ─────────────────────────────────────────
# enabled=False 로 끄면 그 사이트는 건너뛴다.
# 새로 켠 사이트는 첫 실행 때 메일 없이 기준선만 저장한다 (과거 공고 폭탄 방지).
SOURCES = {
    # cidx: 1=기획/아이디어 3=논문/리포트 19=디자인 20=웹/모바일/IT 21=게임/SW
    #       22=과학/공학 24=건축 88=취업/창업 (전체 목록은 README)
    "wevity":       {"enabled": True, "categories": [22, 1, 3, 19, 20], "max_pages": 4},
    # Txt_bcode: 030310001=학문·과학·IT  031410001=아이디어·건축·창업  031810001=다양한 분야
    "contestkorea": {"enabled": True, "categories": ["030310001", "031410001"], "rows": 60},
    "allcon":       {"enabled": True, "max_pages": 6},   # 진행중 전체가 70~80건 수준
    "linkareer":    {"enabled": True, "max_pages": 5},   # 최신순 20건/페이지
    "thinkyou":     {"enabled": True, "max_pages": 4},   # 최신순 45건/페이지
    # DAKER는 제목·마감일을 못 읽는다. 새 해커톤 URL이 생기면 별도 칸으로만 알려준다.
    "daker":        {"enabled": True},
    # DACON은 AWS WAF 봇 차단이라 미지원 (우회하지 않음). 데이콘 대회는
    # 콘테스트코리아에 상당수 올라오므로 그쪽으로 잡힌다.
}

REQUEST_DELAY = 3.0    # 모든 요청 사이 대기 (위비티 robots.txt Crawl-delay: 3 기준)

# 분야 칸에 이 문자열이 있으면 '공학 관련'으로 본다 (사이트마다 표기가 다름)
TECH_FIELDS = ["과학/공학", "과학·공학", "학문•과학•IT", "IT/SW", "웹/모바일/IT"]

# 응모대상 정보가 있는 사이트(콘테스트코리아·올콘)에서, 이 중 하나도 없으면 탈락
TARGET_OK = ["대학생", "대학원생", "일반인", "제한없음", "누구나", "전국민", "청년"]

# ── 하드 필터 ────────────────────────────────────────────────
MIN_DDAY = 21          # 마감까지 최소 일수. 2학년이 3주 미만에 완성물 내긴 어렵다
MAX_DDAY = 200         # 너무 먼 건은 노이즈
SCORE_MIN = 7          # 이 점수 미만은 탈락
REQUIRE_TECH = True    # 공학 키워드(가중치 3이상) 또는 분야 "과학/공학" 하나는 반드시 있어야 통과

# ── 키워드 ──────────────────────────────────────────────────
# 찾는 단어 / 제외할 단어 / 제외할 주최는 keywords.txt 에서 관리한다.
# 아래 코드는 그 파일을 읽어서 BLOCK_TITLE, BLOCK_ORGAN, WEIGHT_TITLE 을 만든다.
def _load_keywords(path):
    import re
    from pathlib import Path
    sections = {"찾는 단어": "find", "제외할 단어": "block", "제외할 주최": "block_organ",
                "꼭 챙길 행사": "must"}
    find, block, block_organ, must, warn = {}, [], [], [], []
    cur = None
    for n, line in enumerate(Path(path).read_text(encoding="utf-8").splitlines(), 1):
        line = line.split("#", 1)[0].strip()
        if not line:
            continue
        m = re.fullmatch(r"\[(.+?)\]", line)
        if m:
            cur = sections.get(m.group(1).strip())
            if cur is None:
                warn.append(f"{n}행: 모르는 구역 [{m.group(1)}] — 무시")
            continue
        if cur is None:
            warn.append(f"{n}행: 구역([찾는 단어] 등) 밖의 줄 — 무시")
            continue
        weight = 3.0
        if cur == "find" and "=" in line:
            line, w = line.rsplit("=", 1)
            try:
                weight = float(w)
            except ValueError:
                warn.append(f"{n}행: 점수 '{w.strip()}'가 숫자가 아님 — 3점으로 처리")
        for word in (x.strip() for x in line.split(",")):
            if not word:
                continue
            if len(word) < 2:
                warn.append(f"{n}행: 한 글자 단어 '{word}'는 오탐 위험으로 무시")
                continue
            if cur == "find":
                find[word] = weight
            elif cur == "block":
                block.append(word)
            elif cur == "must":
                must.append(word)
            else:
                block_organ.append(word)
    for w in warn:
        print(f"  [keywords.txt] {w}")
    weights = {}
    for word, w in find.items():
        weights.setdefault(w, []).append(word)
    return block, block_organ, dict(sorted(weights.items(), reverse=True)), must


BLOCK_TITLE, BLOCK_ORGAN, WEIGHT_TITLE, MUST = _load_keywords(
    __import__("pathlib").Path(__file__).parent / "keywords.txt")

# 주최사 급 — 스펙 가치 반영
# suffix: 주최사명이 이 글자로 '끝날' 때만 매칭 (부/청/처는 부분일치하면
#         '의정부', '청주시'까지 정부부처로 오인한다)
ORGAN_SUFFIX = {
    3: ["부", "청", "처", "위원회", "원"],
}
# 지자체: '청'으로 끝나도 부처급이 아니다 (수영구청이 +3 받던 문제). 이 접미사면 아래 점수로 고정
ORGAN_LOCAL = (["구청", "시청", "군청", "도청", "교육청"], 1)
# contains: 부분일치
ORGAN_CONTAINS = {
    2.5: ["삼성", "현대자동차", "현대차", "LG", "SK", "포스코", "POSCO",
          "한화", "두산", "HD현대", "효성", "GS", "롯데", "CJ", "KT", "LS"],
    2: ["공단", "공사", "진흥원", "연구원", "학회", "진흥회", "한국산업"],
    1: ["대학교", "KAIST", "POSTECH", "UNIST", "GIST", "DGIST"],
}

# ── 작년 이맘때 행사 ──────────────────────────────────────────
# 공고 이력(state/history.jsonl)을 쌓아두고, 작년 이맘때 공고됐는데 올해는 아직 안 뜬
# 행사를 메일에 따로 보여준다. 키워드 필터는 똑같이 적용하고 마감일 조건만 뺀다.
ANNUAL = True
ANNUAL_LEAD_DAYS = 35   # 작년 공고일 기준 며칠 앞서 미리 알려줄지
ANNUAL_LAG_DAYS = 7     # 작년 공고일이 지났어도 며칠까지는 알려줄지 (올해 늦어질 수 있음)
HISTORY_DAYS = 430      # 이력 보관 기간
BACKFILL_DAYS = 420     # --backfill 때 콘테스트코리아에서 거슬러 올라갈 기간

# ── 메일 ────────────────────────────────────────────────────
SUBJECT_PREFIX = "[공모전]"
# True면 탈락한 건도 메일 하단에 같이 붙여준다. 처음 4주는 켜고 기준 튜닝할 것.
REVIEW_REJECTED = True
REJECTED_LIMIT = 25
