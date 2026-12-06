# contest-watch

위비티(wevity.com) 공모전을 매주 월요일 09:00 KST에 자동 수집 → 조건 통과분만 이메일.
GitHub Actions에서 돌므로 PC를 켜둘 필요 없고, 퍼블릭 레포면 비용 0원.

## 동작

```
카테고리별 '접수중' 목록 크롤링
  → ix 기준 중복 제거
  → 하드 필터 (마감 D-21 이상, 제외 키워드, 공학 관련성)
  → 가중치 점수 (제목·분야·주최사 급)
  → [선택] Claude API 2차 적합성 판정
  → state/seen.json과 비교해 신규 건만
  → Gmail SMTP로 발송
```

수집량은 주당 약 80건 → 통과 5~10건. HTTP 요청 12회, 요청 간 3초 대기
(위비티 robots.txt의 `Crawl-delay: 3` 준수, 전체 `Allow: /`).

## 설치

1. 이 폴더를 새 GitHub 레포로 push (퍼블릭 권장 — Actions 무료 무제한)

2. Gmail 앱 비밀번호 발급
   - `myaccount.google.com/security` → 2단계 인증 **켜기** (필수)
   - `myaccount.google.com/apppasswords` → 앱 이름 입력 → 16자리 복사
   - 일반 Gmail 비밀번호는 SMTP에서 **작동하지 않는다** (Google이 차단함)

3. 레포 Settings → Secrets and variables → Actions → New repository secret

   | 이름 | 값 | 필수 |
   |---|---|---|
   | `GMAIL_USER` | 보내는 Gmail 주소 | O |
   | `GMAIL_APP_PASSWORD` | 16자리 앱 비밀번호 (공백 제거됨) | O |
   | `MAIL_TO` | 받을 주소 (생략 시 `GMAIL_USER`로) | X |
   | `ANTHROPIC_API_KEY` | LLM 2차 판정용 | X |

4. Actions 탭 → `weekly-contest-watch` → Run workflow → dry_run **체크** 로 먼저 확인

5. dry_run 없이 1회 실행. **첫 실행은 메일을 보내지 않고** 현재 목록을 기준선으로
   저장만 한다 (과거 건이 전부 '신규'로 쏟아지는 것 방지). 다음 주부터 신규분만 발송.

## 기준 튜닝

`config.py`만 고친다. 자주 손댈 값:

| 변수 | 기본 | 의미 |
|---|---|---|
| `CATEGORIES` | `[22, 1, 3, 19]` | 과학/공학, 기획/아이디어, 논문/리포트, 디자인 |
| `MIN_DDAY` | `21` | 마감까지 최소 일수 |
| `SCORE_MIN` | `7` | 통과 기준 점수 |
| `REQUIRE_TECH` | `True` | 공학 키워드 또는 분야 '과학/공학' 필수 |
| `REVIEW_REJECTED` | `True` | 탈락 건도 메일 하단에 표시 (튜닝용) |

로컬에서 즉시 확인:

```bash
pip install -r requirements.txt
python watch.py --dry-run      # 메일·상태저장 없이 결과만
python watch.py --reset        # seen 기록 무시하고 전체 재평가
```

**처음 4주는 `REVIEW_REJECTED = True`로 두고 탈락 목록을 확인해라.**
놓친 게 있으면 `WEIGHT_TITLE`에 키워드 추가, 스팸이 많으면 `SCORE_MIN` 상향.

### 키워드 추가 시 주의

부분 문자열 매칭이다. 한 글자 단어는 절대 넣지 마라.
`"열"`을 넣으면 `"열린정부 국민제안공모"`가 공학 공모전으로 잡힌다.
`"열전달"`, `"열교환"`처럼 두 글자 이상으로 써라.

## 알려진 제약

- **상세 페이지는 긁을 수 없다.** `gbn=view` 요청이 본문 없이 돌아온다
  (Referer·쿠키 추가해도 동일). 따라서 참가자격·접수기간·시상내역을 직접 읽지
  못하고, 제목·분야·주최사·D-day만으로 판정한다. 최종 자격 확인은 링크를 열어
  직접 해야 한다.
- GitHub은 **60일간 레포 활동이 없으면 스케줄 워크플로를 자동 비활성화**한다.
  메일이 끊기면 Actions 탭을 먼저 확인할 것.
- cron은 정시를 보장하지 않는다. 혼잡 시 지연된다.
- HTML 구조가 바뀌면 파서가 깨진다. 수집 0건 로그가 뜨면
  `parse_list()`의 셀렉터(`ul.list > li`, `div.tit > a`, `div.organ`, `div.day`)를
  확인해라. 2026-10 기준 동작 확인됨.

## 참고

위비티 자체 메일링 신청 기능도 있다 (사이트 하단). 코드 0줄이지만 필터가
없어서 전 분야가 다 온다. 이 스크립트는 그걸 조건부로 좁힌 것.
