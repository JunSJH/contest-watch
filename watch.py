# -*- coding: utf-8 -*-
"""
공모전 주간 모니터링 (위비티·콘테스트코리아·올콘·링커리어·씽유·DAKER)
→ 조건 통과분만 이메일.

usage:
  python watch.py --dry-run      수집·필터만, 메일/상태저장 안 함 (기준 튜닝용)
  python watch.py --test-mail    seen 무시하고 현재 통과분 전체를 메일로 (설정 확인용)
  python watch.py --only allcon  특정 사이트만 (디버깅용, 쉼표로 여러 개)
  python watch.py                정상 실행
"""
import argparse
import json
import os
import re
import smtplib
import sys
from datetime import datetime, timezone, timedelta
from email.message import EmailMessage
from pathlib import Path

import requests

import config as C
import sources as S

STATE = Path(__file__).parent / "state" / "seen.json"
KST = timezone(timedelta(hours=9))
S.DELAY = C.REQUEST_DELAY


# ──────────────────────────── 수집 ────────────────────────────
def crawl(only=None):
    """사이트별 수집. 한 사이트가 실패해도 나머지는 계속 돈다."""
    items, ok, failed = [], [], {}
    for key, cfg in C.SOURCES.items():
        if not cfg.get("enabled") or (only and key not in only):
            continue
        try:
            got = S.FETCHERS[key](cfg)
            items += got
            ok.append(key)
            print(f"  {S.LABEL[key]:<14} {len(got):>4}건")
        except Exception as e:
            failed[key] = f"{type(e).__name__}: {e}"[:160]
            print(f"  ! {S.LABEL[key]} 실패: {failed[key]}", file=sys.stderr)
    return items, ok, failed


def norm_key(title):
    """사이트 간 같은 공고 판별용. 연도·회차·괄호·기호 제거 후 앞 18자."""
    t = re.sub(r"[\[\(【<].*?[\]\)】>]", "", title.lower())
    t = re.sub(r"20\d\d년?|제\s*\d+\s*회|\d+기", "", t)
    return re.sub(r"[^0-9a-z가-힣]", "", t)[:18]


def dedupe(items):
    """같은 공고가 여러 사이트에 있으면 SOURCES 순서상 앞 사이트 것을 남기고 출처만 합친다."""
    order = {k: i for i, k in enumerate(C.SOURCES)}
    keep = {}
    for it in sorted(items, key=lambda x: order.get(x["src"], 99)):
        it["key"] = f"daker:{it['uid']}" if it["src"] == "daker" else norm_key(it["title"])
        if not it["key"]:
            it["key"] = it["uid"]
        if it["key"] in keep:
            base = keep[it["key"]]
            base.setdefault("also", []).append(it["src"])
            base.setdefault("alias_uids", []).append(it["uid"])
            for f in ("organ", "target", "fields"):     # 빈 칸은 다른 사이트 정보로 보강
                if not base[f] and it[f]:
                    base[f] = it[f]
            if base["dday"] is None and it["dday"] is not None:
                base["dday"] = it["dday"]
        else:
            keep[it["key"]] = it
    return list(keep.values())


# ──────────────────────────── 필터 ────────────────────────────
def score(item, check_dday=True):
    """(점수, 매칭근거, 탈락사유) 반환. 탈락사유가 있으면 즉시 컷.
    check_dday=False 는 '작년 행사' 판정용 (마감일 대신 키워드·대상만 본다)."""
    title, fields, organ, target = item["title"], item["fields"], item["organ"], item["target"]
    blob = f"{title} {fields}"

    # 꼭 챙길 행사: 키워드·점수·최소 준비기간 무시. 이미 마감된 것만 제외
    must = next((m for m in C.MUST if m.lower() in title.lower()), None)
    if must:
        d = item.get("dday")
        if check_dday and d is not None and d < 0:
            return 0, [], "마감됨"
        return float(C.SCORE_MIN), [f"★{must}"], None

    for kw in C.BLOCK_TITLE:
        if kw in title:
            return 0, [], f"제외키워드 '{kw}'"
    for kw in C.BLOCK_ORGAN:
        if kw in organ:
            return 0, [], f"제외주최 '{kw}'"
    if target and not any(t in target for t in C.TARGET_OK):
        return 0, [], f"응모대상 불일치 ({target[:20]})"

    d = item.get("dday")
    if not check_dday:
        pass
    elif d is None:
        return 0, [], "마감일 파싱 실패"
    elif d < C.MIN_DDAY:
        return 0, [], f"준비기간 부족 (D-{d})"
    elif d > C.MAX_DDAY:
        return 0, [], f"너무 먼 일정 (D-{d})"

    pts, why = 0.0, []
    tech = any(f in fields for f in C.TECH_FIELDS)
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
    org = organ.strip()
    local_sfx, local_w = C.ORGAN_LOCAL
    if any(org.endswith(x) for x in local_sfx):
        best = float(local_w)
    else:
        for w, sfx in C.ORGAN_SUFFIX.items():
            if any(org.endswith(x) for x in sfx):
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
        f'{i+1}. {it["title"]} | 주최: {it["organ"]} | 분야: {it["fields"]} | 대상: {it["target"]} | D-{it["dday"]}'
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




# ──────────────────────── 공고 이력 / 작년 행사 ────────────────────────
HISTORY = Path(__file__).parent / "state" / "history.jsonl"
HIST_FIELDS = ("key", "title", "src", "url", "organ", "fields", "target", "posted", "deadline")


def load_history():
    if not HISTORY.exists():
        return []
    out = []
    for line in HISTORY.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


def save_history(hist):
    """한 줄에 공고 하나 (git 변경 내역이 깔끔하도록). 오래된 건 정리."""
    cutoff = (datetime.now(KST).date() - timedelta(days=C.HISTORY_DAYS)).isoformat()
    hist = [h for h in hist if (h.get("posted") or "") >= cutoff]
    hist.sort(key=lambda h: (h.get("posted") or "", h.get("key") or ""))
    HISTORY.parent.mkdir(parents=True, exist_ok=True)
    HISTORY.write_text("".join(json.dumps(h, ensure_ascii=False) + "\n" for h in hist),
                       encoding="utf-8")
    return hist


def add_to_history(hist, items):
    """이번에 처음 보는 공고(같은 key가 최근 200일 이력에 없음)만 이력에 추가."""
    today = datetime.now(KST).date()
    recent = {h["key"] for h in hist
              if h.get("posted") and (today - datetime.fromisoformat(h["posted"]).date()).days <= 200}
    added = 0
    for it in items:
        if it["src"] == "daker" or it["key"] in recent:
            continue
        posted = it.get("posted") or today.isoformat()
        deadline = it.get("deadline")
        if not deadline and it.get("dday") is not None:
            deadline = (today + timedelta(days=it["dday"])).isoformat()
        rec = {f: it.get(f) for f in HIST_FIELDS}
        rec.update(posted=posted, deadline=deadline)
        hist.append(rec)
        recent.add(it["key"])
        added += 1
    return added


def annual_candidates(hist, items_now, notified, ignore_notified=False):
    """작년 이맘때(앞으로 LEAD일 ~ 지난 LAG일) 공고됐는데 올해는 아직 안 뜬 행사."""
    today = datetime.now(KST).date()
    lo = today - timedelta(days=365 + C.ANNUAL_LAG_DAYS)
    hi = today - timedelta(days=365 - C.ANNUAL_LEAD_DAYS)
    now_keys = {it["key"] for it in items_now}
    this_cycle = {h["key"] for h in hist if h.get("posted")
                  and (today - datetime.fromisoformat(h["posted"]).date()).days <= 200}
    picked = {}
    for h in hist:
        if not h.get("posted"):
            continue
        p = datetime.fromisoformat(h["posted"]).date()
        if not (lo <= p <= hi) or h["key"] in now_keys or h["key"] in this_cycle:
            continue
        if not ignore_notified and h["key"] in notified:
            continue
        pts, why, reason = score(dict(h, dday=None), check_dday=False)
        if reason or pts < C.SCORE_MIN:
            continue
        cand = dict(h, _score=pts, _why=why,
                    _expect=(p + timedelta(days=365) - today).days)
        if h["key"] not in picked or h["posted"] > picked[h["key"]]["posted"]:
            picked[h["key"]] = cand
    return sorted(picked.values(), key=lambda x: (x["_expect"], -x["_score"]))

# ──────────────────────────── 상태 ────────────────────────────
def load_state():
    """seen.json 로드. 구버전(위비티 ix 숫자 목록)도 자동 변환."""
    st = {"uids": set(), "keys": set(), "sources": set(), "annual": {}}
    if not STATE.exists():
        return st
    try:
        raw = json.loads(STATE.read_text(encoding="utf-8"))
    except Exception:
        return st
    legacy = raw.get("ix") or []
    st["uids"] = set(raw.get("uids") or []) | {f"wevity:{x}" for x in legacy}
    st["keys"] = set(raw.get("keys") or [])
    st["sources"] = set(raw.get("sources") or ([] if not legacy else ["wevity"]))
    # 작년행사 알림 기록: 300일 지나면 다시 알릴 수 있게 정리
    today = datetime.now(KST).date()
    st["annual"] = {k: v for k, v in (raw.get("annual") or {}).items()
                    if (today - datetime.fromisoformat(v).date()).days < 300}
    return st


def save_state(st):
    STATE.parent.mkdir(parents=True, exist_ok=True)
    STATE.write_text(json.dumps({
        "updated": datetime.now(KST).isoformat(timespec="seconds"),
        "sources": sorted(st["sources"]),
        "uids": sorted(st["uids"]),
        "keys": sorted(st["keys"]),
        "annual": dict(sorted(st.get("annual", {}).items())),
    }, ensure_ascii=False, indent=0), encoding="utf-8")


def is_new(it, st):
    uids = [it["uid"]] + it.get("alias_uids", [])
    return not any(u in st["uids"] for u in uids) and it["key"] not in st["keys"]


def remember(it, st):
    st["uids"].update([it["uid"]] + it.get("alias_uids", []))
    st["keys"].add(it["key"])


# ──────────────────────────── 메일 ────────────────────────────
def _src(it):
    names = [S.LABEL[it["src"]]] + [S.LABEL[s] for s in it.get("also", [])]
    return " · ".join(dict.fromkeys(names))


def _star(it):
    return "★ " if any(w.startswith("★") for w in it.get("_why", [])) else ""


def render(passed, rejected, daker_new, failed, annual=()):
    today = datetime.now(KST).strftime("%Y-%m-%d")
    subject = f"{C.SUBJECT_PREFIX} 신규 {len(passed)}건"
    if daker_new:
        subject += f" + 해커톤 {len(daker_new)}"
    if annual:
        subject += f" + 작년행사 {len(annual)}"
    subject += f" · {today}"

    td = 'style="padding:8px 10px;border-bottom:1px solid #eee'
    rows = []
    for it in passed:
        meta = " · ".join(x for x in (it["organ"], it["fields"], it["target"]) if x)
        extra = f' · {it["_llm"]}' if it.get("_llm") else ""
        rows.append(
            f'<tr><td {td}"><a href="{it["url"]}" style="font-weight:600;color:#111;'
            f'text-decoration:none">{_star(it)}{it["title"]}</a><br>'
            f'<span style="color:#666;font-size:12px">{meta}{extra}</span><br>'
            f'<span style="color:#999;font-size:11px">{_src(it)}</span></td>'
            f'<td {td};white-space:nowrap;text-align:right"><b>D-{it["dday"]}</b><br>'
            f'<span style="color:#888;font-size:12px">score {it["_score"]:g}</span></td></tr>')
    body = "".join(rows) or (f'<tr><td {td};color:#888">조건을 통과한 신규 공모전 없음</td></tr>')

    dk = ""
    if daker_new:
        lis = "".join(f'<li style="margin:3px 0"><a href="{it["url"]}">{it["title"]}</a></li>'
                      for it in daker_new)
        dk = (f'<h3 style="font-size:14px;margin:22px 0 6px">DAKER 신규 해커톤 {len(daker_new)}건</h3>'
              f'<p style="color:#888;font-size:12px;margin:0 0 6px">사이트 구조상 제목·마감일을 '
              f'읽을 수 없어 필터 없이 URL만 알린다. 직접 열어서 확인할 것.</p>'
              f'<ul style="padding-left:18px;margin:0;font-size:13px">{lis}</ul>')

    an = ""
    if annual:
        rows_a = []
        for it in annual:
            e = it["_expect"]
            when = f"약 {e}일 후" if e > 0 else ("이번 주쯤" if e > -3 else f"작년 기준 {-e}일 지남")
            meta = " · ".join(x for x in (it.get("organ"), it.get("fields")) if x)
            rows_a.append(
                f'<tr><td {td}"><a href="{it["url"]}" style="font-weight:600;color:#111;'
                f'text-decoration:none">{_star(it)}{it["title"]}</a><br>'
                f'<span style="color:#666;font-size:12px">{meta}</span><br>'
                f'<span style="color:#999;font-size:11px">작년 공고 {it["posted"]}'
                f'{" · 작년 마감 " + it["deadline"] if it.get("deadline") else ""}'
                f' · {S.LABEL.get(it["src"], it["src"])}</span></td>'
                f'<td {td};white-space:nowrap;text-align:right"><b>{when}</b><br>'
                f'<span style="color:#888;font-size:12px">score {it["_score"]:g}</span></td></tr>')
        an = (f'<h3 style="font-size:14px;margin:22px 0 6px">작년 이맘때 공고 — 올해 아직 안 뜬 행사 '
              f'{len(annual)}건</h3>'
              f'<p style="color:#888;font-size:12px;margin:0 0 6px">작년 공고일 기준으로 올해 일정을 '
              f'추정한 것이다. 올해 개최 여부·일정은 확인되지 않았다. 링크는 작년 공고.</p>'
              f'<table style="width:100%;border-collapse:collapse;font-size:14px">{"".join(rows_a)}</table>')

    rj = ""
    if C.REVIEW_REJECTED and rejected:
        lis = "".join(
            f'<li style="margin:3px 0;color:#777;font-size:12px">'
            f'<a href="{it["url"]}" style="color:#777">{it["title"]}</a> '
            f'<span style="color:#aaa">[{S.LABEL[it["src"]]}]</span> — {it["_reason"]}</li>'
            for it in rejected[:C.REJECTED_LIMIT])
        rj = (f'<h3 style="font-size:13px;color:#999;margin:22px 0 6px">'
              f'탈락 상위 {min(len(rejected), C.REJECTED_LIMIT)}/{len(rejected)}건 '
              f'(기준 튜닝용 · config.py에서 끌 수 있음)</h3>'
              f'<ul style="padding-left:18px;margin:0">{lis}</ul>')

    fl = ""
    if failed:
        fl = ('<p style="color:#c33;font-size:12px;margin-top:18px">수집 실패: '
              + "; ".join(f"{S.LABEL[k]} ({v})" for k, v in failed.items()) + "</p>")

    html = (f'<div style="font-family:-apple-system,system-ui,sans-serif;max-width:660px">'
            f'<h2 style="font-size:16px;margin:0 0 12px">주간 공모전 — 신규 {len(passed)}건</h2>'
            f'<table style="width:100%;border-collapse:collapse;font-size:14px">{body}</table>'
            f'{an}{dk}{rj}{fl}'
            f'<p style="color:#aaa;font-size:11px;margin-top:20px">'
            f'조건: D-{C.MIN_DDAY} 이상, score {C.SCORE_MIN} 이상</p></div>')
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
def backfill():
    """콘테스트코리아 과거 공고로 이력을 채운다. 최초 1회만 돌리면 된다 (메일 없음)."""
    print(f"[{datetime.now(KST):%Y-%m-%d %H:%M KST}] 과거 공고 백필 시작 ({C.BACKFILL_DAYS}일)")
    got = S.contestkorea_history(C.SOURCES["contestkorea"], since_days=C.BACKFILL_DAYS)
    for it in got:
        it["key"] = norm_key(it["title"]) or it["uid"]
    hist = load_history()
    have = {(h["key"], h.get("posted")) for h in hist}
    new = []
    for it in got:
        if (it["key"], it["posted"]) not in have:
            new.append({f: it.get(f) for f in HIST_FIELDS})
            have.add((it["key"], it["posted"]))
    hist = save_history(hist + new)
    print(f"백필 {len(got)}건 수집 → 이력 {len(new)}건 추가 (총 {len(hist)}건)")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true", help="메일 발송·상태 저장 없이 결과만 출력")
    ap.add_argument("--reset", action="store_true", help="seen 기록 무시 (전체 재평가)")
    ap.add_argument("--test-mail", action="store_true",
                    help="seen 무시하고 현재 통과분 전체를 메일로 발송 (상태 저장 안 함)")
    ap.add_argument("--backfill", action="store_true",
                    help="콘테스트코리아 과거 공고로 이력 채우기 (최초 1회, 메일 없음)")
    ap.add_argument("--only", default="", help="쉼표로 구분한 사이트 키만 수집 (디버깅용)")
    args = ap.parse_args()
    if args.backfill:
        return backfill()
    only = {x.strip() for x in args.only.split(",") if x.strip()} or None

    print(f"[{datetime.now(KST):%Y-%m-%d %H:%M KST}] 수집 시작")
    raw, ok, failed = crawl(only)
    items = dedupe(raw)
    print(f"수집 {len(raw)}건 → 사이트 간 중복 제거 후 {len(items)}건")

    ignore_seen = args.reset or args.test_mail
    st = ({"uids": set(), "keys": set(), "sources": set(), "annual": {}}
          if ignore_seen else load_state())
    # 이번에 처음 켜진 사이트: 과거 공고가 전부 '신규'로 쏟아지지 않도록 기준선만 저장
    baseline = set(ok) - st["sources"] if not ignore_seen else set()
    if baseline:
        print(f"신규 사이트 기준선 저장(이번엔 알림 안 함): {', '.join(S.LABEL[k] for k in sorted(baseline))}")

    passed, rejected, daker_new = [], [], []
    for it in items:
        fresh = ignore_seen or (is_new(it, st) and it["src"] not in baseline)
        if it["src"] == "daker":
            if fresh:
                daker_new.append(it)
            continue
        pts, why, reason = score(it)
        it["_score"], it["_why"] = pts, why
        if not reason and pts < C.SCORE_MIN:
            reason = f"점수 미달 {pts:g}/{C.SCORE_MIN} ({','.join(why) or '무매칭'})"
        it["_reason"] = reason
        if reason:
            rejected.append(it)
        elif fresh:
            passed.append(it)

    passed.sort(key=lambda x: (-x["_score"], x["dday"]))
    passed = llm_screen(passed)
    rejected.sort(key=lambda x: -x["_score"])

    # 공고 이력 갱신 → 작년 이맘때 행사 판정
    hist = load_history()
    n_hist = add_to_history(hist, items)
    annual = (annual_candidates(hist, items, st["annual"], ignore_notified=ignore_seen)
              if C.ANNUAL else [])

    print(f"\n통과 {len(passed)}건 / 탈락 {len(rejected)}건 / DAKER 신규 {len(daker_new)}건"
          f" / 작년행사 {len(annual)}건 (이력 +{n_hist}, 총 {len(hist)})")
    for it in passed:
        print(f"  [{it['_score']:g}] D-{it['dday']:<4} {it['title'][:50]}  "
              f"({it['organ'][:16]}) [{_src(it)}]  {','.join(it['_why'])}")
    for it in annual:
        print(f"  [작년] 예상 {it['_expect']:+d}일  {it['title'][:50]}  (작년 공고 {it['posted']})")
    for it in daker_new:
        print(f"  [DAKER] {it['url']}")

    if args.dry_run:
        print("\n--dry-run: 메일·상태 저장 생략")
        return 0

    if args.test_mail:
        subject, html = render(passed, rejected, daker_new, failed, annual)
        send_mail("[테스트] " + subject, html)
        print("--test-mail: 발송만 하고 상태는 저장하지 않음")
        return 0

    if passed or daker_new or annual:
        subject, html = render(passed, rejected, daker_new, failed, annual)
        send_mail(subject, html)
    else:
        print("신규 통과 건 없음 — 메일 생략")

    for it in items:
        remember(it, st)
    st["sources"] |= set(ok)
    today = datetime.now(KST).date().isoformat()
    for it in annual:
        st["annual"][it["key"]] = today
    save_state(st)
    save_history(hist)
    return 0


if __name__ == "__main__":
    sys.exit(main())
