# -*- coding: utf-8 -*-
"""
사이트별 수집기. 모든 수집기는 아래 공통 형식의 dict 리스트를 반환한다.

  uid     "사이트:원본ID"  (seen 기록용, 사이트 간 충돌 방지)
  src     사이트 키
  title   제목
  fields  분야 (없으면 "")
  organ   주최 (없으면 "")
  target  응모대상 (없으면 "")
  dday    마감까지 남은 일수 (int, 모르면 None)
  status  접수중/마감임박/접수예정 등
  url     공고 링크

2026-12 검증 결과 (robots.txt 전부 허용 범위 내에서만 접근):
  wevity       정적 HTML
  contestkorea 정적 HTML (응모대상까지 나옴)
  allcon       공개 AJAX JSON (/page/ajax.contest_list.php)
  linkareer    Next.js __NEXT_DATA__ 내장 JSON
  thinkyou     정적 HTML
  daker        목록이 JS 렌더링 + /api/ 는 robots 금지 → 사이트맵의 해커톤 URL만 사용
  dacon        AWS WAF 봇 차단(202 challenge) → 우회하지 않음. 미지원
"""
import json
import re
import time
from datetime import date, datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
KST = timezone(timedelta(hours=9))
DELAY = 3.0


def _get(url, **kw):
    time.sleep(DELAY)
    r = requests.get(url, headers={"User-Agent": UA, **kw.pop("headers", {})},
                     timeout=25, **kw)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r


def _dday_from_text(txt):
    m = re.search(r"D\s*-\s*(\d+)", txt or "")
    if m:
        return int(m.group(1))
    if re.search(r"D\s*-\s*day|D-0", txt or "", re.I):
        return 0
    return None


def _dday_from_end(period, today=None):
    """'26-12-01 ~ 26-12-31', '26.11.30~26.12.14', '12.07~01.31' 형태에서 마감일 추출."""
    today = today or datetime.now(KST).date()
    if not period or "~" not in period:
        return None
    end = period.split("~")[-1].strip()
    nums = [int(x) for x in re.findall(r"\d+", end)]
    try:
        if len(nums) >= 3:
            y, mo, d = nums[-3:]
            y = y + 2000 if y < 100 else y
        elif len(nums) == 2:           # 연도 없음 → 지났으면 내년
            mo, d = nums
            y = today.year
            if date(y, mo, d) < today - timedelta(days=60):
                y += 1
        else:
            return None
        return (date(y, mo, d) - today).days
    except ValueError:
        return None


def _clean(s):
    return " ".join((s or "").replace("\xa0", " ").split())


# ───────────────────────────── 위비티 ─────────────────────────────
def wevity(cfg):
    base = "https://www.wevity.com/"
    out, seen = [], set()
    for cidx in cfg["categories"]:
        for gp in range(1, cfg["max_pages"] + 1):
            html = _get(f"{base}?c=find&s=1&gub=1&cidx={cidx}&gbn=list&mode=ing&gp={gp}").text
            soup = BeautifulSoup(html, "html.parser")
            ul = soup.select_one("div.ms-list ul.list") or soup.select_one("ul.list")
            fresh = 0
            for li in (ul.find_all("li", recursive=False) if ul else []):
                if "top" in (li.get("class") or []):
                    continue
                a = li.select_one("div.tit > a")
                m = re.search(r"ix=(\d+)", a.get("href", "")) if a else None
                if not m or m.group(1) in seen:
                    continue
                seen.add(m.group(1)); fresh += 1
                title = a.get_text(" ", strip=True)
                for badge in ("SPECIAL", "IDEA", "HOT", "NEW"):
                    title = title.replace(badge, "")
                sub, organ, day = (li.select_one(s) for s in ("div.sub-tit", "div.organ", "div.day"))
                badge = day.select_one("span.dday") if day else None
                out.append(dict(
                    uid=f"wevity:{m.group(1)}", src="wevity", title=_clean(title),
                    fields=_clean(sub.get_text(" ", strip=True).replace("분야 :", "")) if sub else "",
                    organ=_clean(organ.get_text(" ", strip=True)) if organ else "",
                    target="", dday=_dday_from_text(day.get_text(" ", strip=True) if day else ""),
                    status=badge.get_text(strip=True) if badge else "",
                    url=f"{base}?c=find&s=1&gbn=view&ix={m.group(1)}"))
            if not fresh:
                break
    return out


# ─────────────────────────── 콘테스트코리아 ───────────────────────────
def contestkorea(cfg):
    out = []
    for code in cfg["categories"]:
        html = _get("https://www.contestkorea.com/sub/list.php",
                    params={"displayrow": cfg["rows"], "int_gbn": 1,
                            "Txt_bcode": code, "page": 1}).text
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.select('div.title > a[href*="str_no="]'):
            href = a["href"]
            if "int_gbn=1" not in href:          # 사이드바(대외활동) 링크 제외
                continue
            m = re.search(r"str_no=(\d+)", href)
            li = a.find_parent("li")
            if not m or not li:
                continue
            get = lambda sel: _clean(li.select_one(sel).get_text(" ", strip=True)) if li.select_one(sel) else ""
            if not get("div.d-day span.day"):       # 심사중/발표 등 지난 공고
                continue
            out.append(dict(
                uid=f"contestkorea:{m.group(1)}", src="contestkorea",
                title=get("span.txt") or _clean(a.get_text(" ", strip=True)),
                fields=_clean(a.select_one("span.category").get_text()) if a.select_one("span.category") else "",
                organ=get("li.icon_1").replace("주최 .", "").strip(),
                target=get("li.icon_2").replace("대상 .", "").replace("해당자 ▶", "").strip(" ,"),
                dday=_dday_from_text(get("div.d-day span.day")),
                status=get("div.d-day span.condition"),
                posted=_posted_from_strno(m.group(1)),
                url=f"https://www.contestkorea.com/sub/view.php?int_gbn=1&Txt_bcode={code}&str_no={m.group(1)}"))
    return out


def _posted_from_strno(str_no):
    """콘테스트코리아 공고번호 앞 8자리 = 등록일 (예: 202508190109 → 2025-08-19)."""
    try:
        return datetime.strptime(str_no[:8], "%Y%m%d").date().isoformat()
    except ValueError:
        return None


def _deadline_from_period(period, posted):
    """'접수 12.07~01.31' + 등록일 → 마감일. 등록일 30일 전 이후의 가장 이른 날짜로 연도 추정."""
    m = re.search(r"(\d{1,2})\.(\d{1,2})\s*~\s*(\d{1,2})\.(\d{1,2})", period or "")
    if not m or not posted:
        return None
    p = date.fromisoformat(posted)
    mo, d = int(m.group(3)), int(m.group(4))
    for y in (p.year - 1, p.year, p.year + 1):
        try:
            cand = date(y, mo, d)
        except ValueError:
            continue
        if cand >= p - timedelta(days=30):
            return cand.isoformat()
    return None


def contestkorea_history(cfg, since_days, max_pages=60, log=print):
    """과거 공고 백필용. 마감·심사·발표된 공고까지 포함해 since_days 이전까지 거슬러 올라간다."""
    cutoff = datetime.now(KST).date() - timedelta(days=since_days)
    out = []
    for code in cfg["categories"]:
        for page in range(1, max_pages + 1):
            html = _get("https://www.contestkorea.com/sub/list.php",
                        params={"displayrow": 60, "int_gbn": 1,
                                "Txt_bcode": code, "page": page}).text
            soup = BeautifulSoup(html, "html.parser")
            oldest, newest, got = None, None, 0
            for a in soup.select('div.title > a[href*="str_no="]'):
                if "int_gbn=1" not in a["href"]:
                    continue
                m = re.search(r"str_no=(\d+)", a["href"])
                li = a.find_parent("li")
                posted = _posted_from_strno(m.group(1)) if m else None
                if not li or not posted:
                    continue
                got += 1
                oldest = min(oldest or posted, posted)
                newest = max(newest or posted, posted)
                if date.fromisoformat(posted) < cutoff:
                    continue
                get = lambda sel: _clean(li.select_one(sel).get_text(" ", strip=True)) if li.select_one(sel) else ""
                out.append(dict(
                    uid=f"contestkorea:{m.group(1)}", src="contestkorea",
                    title=get("span.txt") or _clean(a.get_text(" ", strip=True)),
                    fields=_clean(a.select_one("span.category").get_text()) if a.select_one("span.category") else "",
                    organ=get("li.icon_1").replace("주최 .", "").strip(),
                    target=get("li.icon_2").replace("대상 .", "").replace("해당자 ▶", "").strip(" ,"),
                    posted=posted,
                    deadline=_deadline_from_period(get("span.step-1"), posted),
                    url=f"https://www.contestkorea.com/sub/view.php?int_gbn=1&Txt_bcode={code}&str_no={m.group(1)}"))
            log(f"  백필 {code} p{page}: {got}건 (등록일 {oldest} ~ {newest})")
            # 정렬이 등록일 순과 완전히 같지는 않아서, 페이지 전체가 기준일보다 오래됐을 때 멈춘다
            if not got or (newest and date.fromisoformat(newest) < cutoff):
                break
    return out


# ─────────────────────────────── 올콘 ───────────────────────────────
def allcon(cfg):
    url = "https://www.all-con.co.kr/page/ajax.contest_list.php"
    hdr = {"X-Requested-With": "XMLHttpRequest",
           "Referer": "https://www.all-con.co.kr/list/contest/1"}
    out = []
    for page in range(1, cfg["max_pages"] + 1):
        time.sleep(DELAY)
        r = requests.post(url, headers={"User-Agent": UA, **hdr}, timeout=25,
                          data={"sortorder": "desc", "sortname": "cl_order",
                                "page": page, "t": 1})
        r.raise_for_status()
        rows = r.json().get("rows") or []
        if not rows:
            break
        for v in rows:
            if not v.get("cl_srl"):
                continue
            strip = lambda s: _clean(BeautifulSoup(s or "", "html.parser").get_text(" "))
            badges = [b.get_text(strip=True) for b in
                      BeautifulSoup(v.get("cl_cate") or "", "html.parser").select("span")]
            tgt_words = ("대학생", "대학원생", "일반인", "제한없음", "초등학생", "중학생",
                         "고등학생", "주부", "기타")
            status = strip(v.get("cl_status"))
            out.append(dict(
                uid=f"allcon:{v['cl_srl']}", src="allcon",
                title=strip(v.get("cl_title")).rstrip("…").strip(),
                fields=", ".join(b for b in badges if not b.startswith(tgt_words)),
                organ=strip(v.get("cl_host")).rstrip("…"),
                target=", ".join(b for b in badges if b.startswith(tgt_words)),
                dday=_dday_from_text(status) if _dday_from_text(status) is not None
                     else _dday_from_end(v.get("cl_date")),
                status=status.split(" ")[0] if status else "",
                url=f"https://www.all-con.co.kr/view/contest/{v['cl_srl']}"))
        if len(rows) < 15:
            break
    return out


# ───────────────────────────── 링커리어 ─────────────────────────────
def linkareer(cfg):
    out = []
    today = datetime.now(KST).date()
    for page in range(1, cfg["max_pages"] + 1):
        html = _get("https://linkareer.com/list/contest", params={"page": page}).text
        m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', html, re.S)
        if not m:
            raise RuntimeError("__NEXT_DATA__ 없음 (사이트 구조 변경 의심)")
        pp = json.loads(m.group(1))["props"]["pageProps"]
        st, items = pp["__APOLLO_STATE__"], pp.get("activityItems") or []
        if not items:
            break
        for it in items:
            mm = re.search(r"/activity/(\d+)", it.get("url", ""))
            if not mm:
                continue
            a = st.get(f"Activity:{mm.group(1)}", {})
            close = a.get("recruitCloseAt")
            dday = ((datetime.fromtimestamp(close / 1000, KST).date() - today).days
                    if close else None)
            out.append(dict(
                uid=f"linkareer:{mm.group(1)}", src="linkareer",
                title=_clean(a.get("title") or it.get("name")), fields="",
                organ=_clean(a.get("organizationName")), target="",
                dday=dday, status="접수중" if dday is not None and dday >= 0 else "",
                url=f"https://linkareer.com/activity/{mm.group(1)}"))
    return out


# ─────────────────────────────── 씽굿 ───────────────────────────────
def thinkyou(cfg):
    # URL 필터 파라미터는 서버에서 일관되게 동작하지 않아(검증됨) 전체 최신순 목록을 받아 로컬 필터
    out = []
    for page in range(1, cfg["max_pages"] + 1):
        html = _get("https://thinkyou.co.kr/contest/", params={"page": page}).text
        soup = BeautifulSoup(html, "html.parser")
        rows = soup.select("div.tr")
        got = 0
        for tr in rows:
            a = tr.select_one("div.title a[href]")
            m = re.search(r"/contest/(\d+)", a["href"]) if a else None
            if not m:
                continue
            got += 1
            etc = [e.get_text(strip=True) for e in tr.select("div.etc")]
            stat = tr.select_one("div.statNew")
            stat_txt = stat.get_text(" ", strip=True) if stat else ""
            dday = _dday_from_text(stat_txt)
            if dday is None and etc:
                dday = _dday_from_end(etc[0])
            organ = tr.select_one("dd")
            out.append(dict(
                uid=f"thinkyou:{m.group(1)}", src="thinkyou",
                title=_clean(tr.select_one("h3").get_text()) if tr.select_one("h3") else "",
                fields="", target="",
                organ=_clean(organ.get_text().replace("주최 :", "")) if organ else "",
                dday=dday, status=(stat.select_one("p").get_text(strip=True)
                                   if stat and stat.select_one("p") else ""),
                url=f"https://thinkyou.co.kr/contest/{m.group(1)}/"))
        if not got:
            break
    return out


# ─────────────────────────────── DAKER ───────────────────────────────
def daker(cfg):
    """목록이 JS 렌더링이고 /api/는 robots 금지라 사이트맵의 해커톤 URL만 쓴다.
    제목·마감일을 알 수 없으므로 점수 필터를 거치지 않고 '신규 URL' 알림만 한다."""
    xml = _get("https://daker.ai/sitemap.xml").text
    out = []
    for slug in sorted(set(re.findall(r"<loc>https://daker\.ai/public/hackathons/([^<]+)</loc>", xml))):
        out.append(dict(
            uid=f"daker:{slug}", src="daker", title=slug.replace("-", " "),
            fields="", organ="", target="", dday=None, status="",
            url=f"https://daker.ai/public/hackathons/{slug}"))
    return out


FETCHERS = {
    "wevity": wevity,
    "contestkorea": contestkorea,
    "allcon": allcon,
    "linkareer": linkareer,
    "thinkyou": thinkyou,
    "daker": daker,
}

LABEL = {
    "wevity": "위비티", "contestkorea": "콘테스트코리아", "allcon": "올콘",
    "linkareer": "링커리어", "thinkyou": "씽유(구 씽굿)", "daker": "DAKER",
}
