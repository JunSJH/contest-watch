# -*- coding: utf-8 -*-
"""
위비티(wevity.com) 공모전 주간 모니터링 → 조건 통과분만 이메일.

usage:
  python watch.py --dry-run     수집·필터만, 메일/상태저장 안 함 (기준 튜닝용)
  python watch.py               정상 실행
"""
import argparse
import json
import os
import re
import smtplib
import sys
import time
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from pathlib import Path

import requests
from bs4 import BeautifulSoup

import config as C

BASE = "https://www.wevity.com/"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
STATE = Path(__file__).parent / "state" / "seen.json"
KST = timezone(timedelta(hours=9))


# ──────────────────────────── 수집 ────────────────────────────
def fetch(path: str) -> str:
    r = requests.get(BASE + path, headers={"User-Agent": UA}, timeout=20)
    r.raise_for_status()
    r.encoding = "utf-8"
    return r.text


def parse_list(html: str) -> list[dict]:
    """ul.list > li 구조. li.top은 테이블 헤더라 건너뛴다."""
    soup = BeautifulSoup(html, "html.parser")
    ul = soup.select_one("div.ms-list ul.list") or soup.select_one("ul.list")
    if not ul:
        return []
    out = []
    for li in ul.find_all("li", recursive=False):
        if "top" in (li.get("class") or []):
            continue
        a = li.select_one("div.tit > a")
        if not a:
            continue
        m = re.search(r"ix=(\d+)", a.get("href", ""))
        if not m:
            continue
        title = a.get_text(" ", strip=True)
        for badge in ("SPECIAL", "IDEA", "HOT", "NEW"):
            title = title.replace(badge, "")
        sub = li.select_one("div.sub-tit")
        organ = li.select_one("div.organ")
        day = li.select_one("div.day")
        daytxt = day.get_text(" ", strip=True) if day else ""
        dm = re.search(r"D-(\d+)", daytxt)
        badge = day.select_one("span.dday") if day else None
        out.append({
            "ix": m.group(1),
            "title": " ".join(title.split()),
            "fields": (sub.get_text(" ", strip=True).replace("분야 :", "").strip()
                       if sub else ""),
            "organ": organ.get_text(" ", strip=True) if organ else "",
            "dday": int(dm.group(1)) if dm else None,
            "status": badge.get_text(strip=True) if badge else "",
            "url": f"{BASE}?c=find&s=1&gbn=view&ix={m.group(1)}",
        })
    return out


def crawl() -> dict[str, dict]:
    """카테고리별 '접수중' 목록을 긁어 ix 기준으로 합친다."""
    items: dict[str, dict] = {}
    for cidx in C.CATEGORIES:
        for gp in range(1, C.MAX_PAGES + 1):
            path = f"?c=find&s=1&gub=1&cidx={cidx}&gbn=list&mode=ing&gp={gp}"
            try:
                rows = parse_list(fetch(path))
            except Exception as e:
                print(f"  ! cidx={cidx} gp={gp} 실패: {e}", file=sys.stderr)
                break
            fresh = [r for r in rows if r["ix"] not in items]
            for r in rows:
                items.setdefault(r["ix"], r)
            print(f"  cidx={cidx} gp={gp}: {len(rows)}건 (신규 {len(fresh)})")
            if not fresh:
                break
            time.sleep(C.REQUEST_DELAY)
        time.sleep(C.REQUEST_DELAY)
    return items


# ──────────────────────────── 필터 ────────────────────────────
def score(item: dict) -> tuple[float, list[str], str | None]:
    """(점수, 매칭근거, 탈락사유) 반환. 탈락사유가 있으면 즉시 컷."""
    title, fields, organ = item["title"], item["fields"], item["organ"]
    blob = f"{title} {fields}"

    for kw in C.BLOCK_TITLE:
        if kw in title:
            return 0, [], f"제외키워드 '{kw}'"
    for kw in C.BLOCK_ORGAN:
        if kw in organ:
            return 0, [], f"제외주최 '{kw}'"

    d = item["dday"]
    if d is None:
        return 0, [], "마감일 파싱 실패"
    if d < C.MIN_DDAY:
        return 0, [], f"준비기간 부족 (D-{d})"
    if d > C.MAX_DDAY:
        return 0, [], f"너무 먼 일정 (D-{d})"

    pts, why, tech = 0.0, [], ("과학/공학" in fields)
    blob_l = blob.lower()
    for w, kws in C.WEIGHT_TITLE.items():
        for kw in kws:
            if kw.lower() in blob_l:
                pts += w
                why.append(f"{kw}+{w:g}")
                if w >= 3:
                    tech = True
    if C.REQUIRE_TECH and not tech:
        return pts, why, "공학 관련성 없음"

    best = 0.0
    for w, sfx in C.ORGAN_SUFFIX.items():
        if any(organ.strip().endswith(s) for s in sfx):
            best = max(best, float(w))
    for w, kws in C.ORGAN_CONTAINS.items():
        if any(kw in organ for kw in kws):
            best = max(best, float(w))
    if best:
        pts += best
        why.append(f"주최급+{best:g}")
    return pts, why, None


# ──────────────────── LLM 2차 판정 (선택) ─────────────────────
PROFILE = """서울과학기술대학교 기계시스템디자인공학과 2학년 학부생.
- 보유: 기초 재료역학/열역학/유체역학, CAD(2D/3D), 기초 Python
- 미보유: 실무 프로젝트 경험, 고급 ML, 전공 심화 해석 툴 숙련
- 팀 참가 가능. 논문 실적·특허·실무경력 요구 건은 불가."""


def llm_screen(items: list[dict]) -> list[dict]:
    """ANTHROPIC_API_KEY가 있을 때만 동작. 제목·주최·분야만 보고 적합성 재판정."""
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key or not items:
        return items
    listing = "\n".join(
        f'{i+1}. {it["title"]} | 주최: {it["organ"]} | 분야: {it["fields"]} | D-{it["dday"]}'
        for i, it in enumerate(items))
    prompt = (
        f"다음 학생 프로필에 비추어 각 공모전이 '현실적으로 도전해볼 만한가'를 판정해라.\n\n"
        f"[프로필]\n{PROFILE}\n\n[목록]\n{listing}\n\n"
        f"판정 기준: 전공 연관성, 요구 역량이 프로필 범위 안인지, 학부 2학년이 "
        f"입상은 못해도 완주 가능한지. 전공과 무관하거나 대학원 수준 전문성을 "
        f"요구하면 탈락.\n\n"
        f"JSON 배열만 출력. 설명·마크다운 금지.\n"
        f'[{{"n":1,"fit":true,"why":"20자 이내 근거"}}]')
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01",
                     "content-type": "application/json"},
            json={"model": "claude-haiku-4-5-20251001", "max_tokens": 1500,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=60)
        r.raise_for_status()
        txt = "".join(b.get("text", "") for b in r.json()["content"]
                      if b.get("type") == "text")
        verdicts = json.loads(re.sub(r"^```(?:json)?|```$", "", txt.strip(),
                                     flags=re.M).strip())
    except Exception as e:
        print(f"  ! LLM 판정 실패, 규칙 결과 그대로 사용: {e}", file=sys.stderr)
        return items

    keep = []
    for v in verdicts:
        i = int(v.get("n", 0)) - 1
        if 0 <= i < len(items):
            items[i]["_llm"] = v.get("why", "")
            if v.get("fit"):
                keep.append(items[i])
            else:
                print(f"  - LLM 탈락: {items[i]['title'][:44]} ({v.get('why','')})")
    return keep


# ──────────────────────────── 상태 ────────────────────────────
def load_seen() -> set[str]:
    if STATE.exists():
        try:
            return set(json.loads(STATE.read_text(encoding="utf-8")).get("ix", []))
        except Exception:
            pass
    return set()


def save_seen(seen: set[str]) -> None:
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps(
        {"updated": datetime.now(KST).isoformat(timespec="seconds"),
         "ix": sorted(seen)}, ensure_ascii=False, indent=1), encoding="utf-8")


# ──────────────────────────── 메일 ────────────────────────────
def render(passed: list[dict], rejected: list[dict]) -> tuple[str, str]:
    today = datetime.now(KST).strftime("%Y-%m-%d")
    subject = f"{C.SUBJECT_PREFIX} 신규 {len(passed)}건 · {today}"

    rows = []
    for it in passed:
        rows.append(
            f'<tr><td style="padding:8px 10px;border-bottom:1px solid #eee">'
            f'<a href="{it["url"]}" style="font-weight:600;color:#111;text-decoration:none">'
            f'{it["title"]}</a><br>'
            f'<span style="color:#666;font-size:12px">{it["organ"]} · {it["fields"]}'
            f'{" · " + it["_llm"] if it.get("_llm") else ""}</span></td>'
            f'<td style="padding:8px 10px;border-bottom:1px solid #eee;'
            f'white-space:nowrap;text-align:right">'
            f'<b>D-{it["dday"]}</b><br>'
            f'<span style="color:#888;font-size:12px">score {it["_score"]:g}</span></td></tr>')
    body = ("".join(rows) if rows else
            '<tr><td style="padding:14px;color:#888">조건을 통과한 신규 공모전 없음</td></tr>')

    extra = ""
    if C.REVIEW_REJECTED and rejected:
        lines = "".join(
            f'<li style="margin:3px 0;color:#777;font-size:12px">'
            f'<a href="{it["url"]}" style="color:#777">{it["title"]}</a> '
            f'— {it["_reason"]}</li>'
            for it in rejected[:C.REJECTED_LIMIT])
        extra = (f'<h3 style="font-size:13px;color:#999;margin:22px 0 6px">'
                 f'탈락 {len(rejected)}건 (기준 튜닝용 · config.py에서 끌 수 있음)</h3>'
                 f'<ul style="padding-left:18px;margin:0">{lines}</ul>')

    html = (f'<div style="font-family:-apple-system,system-ui,sans-serif;max-width:640px">'
            f'<h2 style="font-size:16px;margin:0 0 12px">주간 공모전 — 신규 {len(passed)}건</h2>'
            f'<table style="width:100%;border-collapse:collapse;font-size:14px">{body}</table>'
            f'{extra}'
            f'<p style="color:#aaa;font-size:11px;margin-top:20px">'
            f'출처 wevity.com · 조건: D-{C.MIN_DDAY} 이상, score {C.SCORE_MIN} 이상</p></div>')
    return subject, html


def send_mail(subject: str, html: str) -> None:
    # GitHub Actions는 등록 안 된 secret을 '빈 문자열'로 넣는다 → get(key, 기본값)으로는 못 거름
    user = (os.environ.get("GMAIL_USER") or "").strip()
    pw = (os.environ.get("GMAIL_APP_PASSWORD") or "").replace(" ", "")
    if not user or not pw:
        raise SystemExit("GMAIL_USER / GMAIL_APP_PASSWORD secret이 비어 있음 (이름 오타 확인)")
    to = (os.environ.get("MAIL_TO") or "").strip() or user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = user
    msg["To"] = to
    msg.set_content("HTML 메일입니다. HTML 지원 클라이언트에서 확인하세요.")
    msg.add_alternative(html, subtype="html")

    with smtplib.SMTP("smtp.gmail.com", 587, timeout=30) as s:
        s.starttls()
        s.login(user, pw)
        s.send_message(msg)
    print(f"메일 발송 완료 → {to}")


# ──────────────────────────── 메인 ────────────────────────────
def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true",
                    help="메일 발송·상태 저장 없이 결과만 출력")
    ap.add_argument("--reset", action="store_true",
                    help="기존 seen 기록 무시 (첫 실행 전체 재평가)")
    ap.add_argument("--test-mail", action="store_true",
                    help="seen 무시하고 현재 통과분 전체를 메일로 발송 (설정 확인용, 상태 저장 안 함)")
    args = ap.parse_args()

    print(f"[{datetime.now(KST):%Y-%m-%d %H:%M KST}] 수집 시작")
    items = crawl()
    print(f"수집 {len(items)}건 (중복 제거 후)")

    seen = set() if (args.reset or args.test_mail) else load_seen()
    first_run = not seen

    passed, rejected = [], []
    for it in items.values():
        pts, why, reason = score(it)
        it["_score"], it["_why"] = pts, why
        if reason:
            it["_reason"] = reason
        elif pts < C.SCORE_MIN:
            it["_reason"] = f"점수 미달 {pts:g}/{C.SCORE_MIN} ({','.join(why) or '무매칭'})"
        else:
            it["_reason"] = None

        if it["_reason"]:
            rejected.append(it)
        elif it["ix"] not in seen:
            passed.append(it)

    passed.sort(key=lambda x: (-x["_score"], x["dday"]))
    passed = llm_screen(passed)
    rejected.sort(key=lambda x: -x["_score"])

    print(f"\n통과 {len(passed)}건 / 탈락 {len(rejected)}건")
    for it in passed:
        print(f"  [{it['_score']:g}] D-{it['dday']:<4} {it['title'][:56]}  "
              f"({it['organ'][:18]})  {','.join(it['_why'])}")

    if args.dry_run:
        print("\n--dry-run: 메일·상태 저장 생략")
        return 0

    if args.test_mail:
        subject, html = render(passed, rejected)
        send_mail("[테스트] " + subject, html)
        print("--test-mail: 발송만 하고 상태는 저장하지 않음")
        return 0

    if first_run:
        # 첫 실행은 과거분이 전부 '신규'로 쏟아지므로 메일을 쏘지 않고 기준선만 저장
        save_seen(set(items))
        print("\n첫 실행: seen 기준선만 저장. 다음 주부터 신규분만 메일로 나간다.")
        return 0

    if passed:
        subject, html = render(passed, rejected)
        send_mail(subject, html)
    else:
        print("신규 통과 건 없음 — 메일 생략")

    save_seen(seen | set(items))
    return 0


if __name__ == "__main__":
    sys.exit(main())
