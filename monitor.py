"""
김포시 모니터 v2
  ① 도시계획위원회 심의결과
  ② 고시공고 목록 (도시계획 카테고리)
매일 오전 8시 실행 → 두 목록 신규 건 통합 → 메일 1통 발송
"""

import os, json, smtplib, logging, requests
from datetime import datetime
from pathlib import Path
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
from bs4 import BeautifulSoup
from dotenv import load_dotenv

load_dotenv()
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("monitor.log", encoding="utf-8"),
        logging.StreamHandler(),
    ],
)
log = logging.getLogger(__name__)

# ── 모니터링 대상 정의 ─────────────────────────────────────────────────
SOURCES = {
    "committee": {
        "label": "도시계획위원회 심의결과",
        "url": (
            "https://www.gimpo.go.kr/portal/selectBbsNttList.do"
            "?key=1535&bbsNo=458&searchCnd=all&deleteAt=N&pageUnit=10&pageIndex=1"
        ),
        "base_url": "https://www.gimpo.go.kr",
        "parser": "board_list",   # 일반 게시판 테이블
    },
    "notice": {
        "label": "고시공고",
        "url": (
            "https://www.gimpo.go.kr/portal/ntfcPblancList.do"
            "?key=1004&cate_cd=1&searchCnd=40900000000"
        ),
        "base_url": "https://www.gimpo.go.kr",
        "parser": "notice_list",  # 고시공고 전용 테이블
    },
}

STATE_FILE = Path("last_state.json")

GMAIL_USER   = os.getenv("GMAIL_USER")
GMAIL_APP_PW = os.getenv("GMAIL_APP_PW")
EMAIL_TO     = os.getenv("EMAIL_TO")

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/124.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "ko-KR,ko;q=0.9",
    "Referer": "https://www.gimpo.go.kr/",
}


# ── 상태 관리 ──────────────────────────────────────────────────────────
def load_state() -> dict:
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    # 초기값 — 운영 시작 전 last_state.json 에서 직접 번호 설정 권장
    return {"committee": {"last_no": 0}, "notice": {"last_no": 0}, "last_run": None}

def save_state(state: dict):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ── 공통 파싱 헬퍼 ─────────────────────────────────────────────────────
def _find_table(soup: BeautifulSoup) -> object:
    """게시판 테이블 탐색: board_list → notice_list → 첫 번째 table 순"""
    for cls in ("board_list", "notice_list", "bbs_list", "list_type"):
        t = soup.find("table", class_=cls)
        if t:
            return t
    return soup.find("table")

def _extract_rows(table) -> list:
    """tbody 행을 파싱해 [{no, title, dept, date, link}] 반환"""
    tbody = table.find("tbody") or table
    items = []
    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue

        # ① 번호 셀 탐색 (순수 숫자)
        no_td = next((td for td in tds if td.get_text(strip=True).isdigit()), None)
        if no_td is None:
            continue

        no_idx = tds.index(no_td)
        no     = int(no_td.get_text(strip=True))

        # ② 제목 (번호 바로 다음 td)
        if no_idx + 1 >= len(tds):
            continue
        title_td = tds[no_idx + 1]
        title    = title_td.get_text(strip=True)

        # ③ 상세 링크
        a_tag = title_td.find("a")
        link  = ""
        if a_tag and a_tag.get("href"):
            href = a_tag["href"].strip()
            link = href if href.startswith("http") else "https://www.gimpo.go.kr" + href

        # ④ 담당부서 / 고시번호 (제목 다음 td)
        dept_td = tds[no_idx + 2] if no_idx + 2 < len(tds) else None
        dept    = dept_td.get_text(strip=True) if dept_td else ""

        # ⑤ 날짜: YYYY.MM.DD 또는 YYYY-MM-DD 패턴 td
        date = ""
        for td in tds[no_idx + 2:]:
            txt = td.get_text(strip=True)
            if len(txt) >= 8 and txt[0].isdigit() and any(c in txt for c in (".", "-")):
                date = txt
                break

        items.append({"no": no, "title": title, "dept": dept, "date": date, "link": link})

    return items


# ── 고시공고 전용 파싱 ─────────────────────────────────────────────────
def _extract_notice_rows(table) -> list:
    """
    고시공고 페이지는 번호 대신 '고시번호(문자)' 컬럼을 쓸 수 있음.
    행 순서 인덱스를 no 대신 사용하고, 고시번호를 dept 필드에 저장.

    예상 컬럼: 번호(순번) | 고시번호 | 제목 | 작성일 | 조회수
    """
    tbody = table.find("tbody") or table
    items = []
    row_idx = 0

    for tr in tbody.find_all("tr"):
        tds = tr.find_all("td")
        if len(tds) < 3:
            continue
        row_idx += 1

        # 순번 td (숫자)
        no_td = next((td for td in tds if td.get_text(strip=True).isdigit()), None)

        if no_td:
            no     = int(no_td.get_text(strip=True))
            no_idx = tds.index(no_td)

            # 고시번호(문자열) — 번호 다음 td가 날짜 패턴이 아닌 경우
            next_td = tds[no_idx + 1] if no_idx + 1 < len(tds) else None
            next_txt = next_td.get_text(strip=True) if next_td else ""

            # 고시번호처럼 보이면 (숫자+하이픈+숫자, 예: 2026-100)
            import re
            if next_td and re.match(r"\d{4}[-–]\d+", next_txt):
                notice_no = next_txt
                title_td  = tds[no_idx + 2] if no_idx + 2 < len(tds) else None
                dept      = notice_no
                skip      = 3
            else:
                notice_no = ""
                title_td  = next_td
                dept      = ""
                skip      = 2
        else:
            # 번호 셀 없으면 row_idx 사용
            no       = row_idx
            no_idx   = -1
            title_td = tds[0]
            dept     = ""
            skip     = 1

        if title_td is None:
            continue

        title = title_td.get_text(strip=True)
        a_tag = title_td.find("a")
        link  = ""
        if a_tag and a_tag.get("href"):
            href = a_tag["href"].strip()
            link = href if href.startswith("http") else "https://www.gimpo.go.kr" + href

        # 날짜
        date = ""
        start = max(no_idx + skip, 0)
        for td in tds[start:]:
            txt = td.get_text(strip=True)
            if len(txt) >= 8 and txt[0].isdigit() and any(c in txt for c in (".", "-")):
                date = txt
                break

        if title:
            items.append({"no": no, "title": title, "dept": dept, "date": date, "link": link})

    return items


# ── 페이지 크롤링 ──────────────────────────────────────────────────────
def fetch_source(key: str) -> list:
    src = SOURCES[key]
    try:
        resp = requests.get(src["url"], headers=HEADERS, timeout=20)
        resp.raise_for_status()
        resp.encoding = "utf-8"
    except Exception as e:
        raise RuntimeError(f"[{src['label']}] 페이지 요청 실패: {e}")

    soup  = BeautifulSoup(resp.text, "html.parser")
    table = _find_table(soup)
    if not table:
        raise RuntimeError(f"[{src['label']}] 테이블을 찾을 수 없음")

    if key == "notice":
        items = _extract_notice_rows(table)
    else:
        items = _extract_rows(table)

    log.info(f"[{src['label']}] 파싱 완료: {len(items)}건")
    return items


# ── 이메일 조립 ────────────────────────────────────────────────────────
def build_section(label: str, url: str, new_items: list, latest_no: int) -> str:
    sep = "─" * 48
    if not new_items:
        return f"【{label}】\n변화없음  (최신 번호: {latest_no})\n{sep}"

    lines = [f"【{label}】  신규 {len(new_items)}건", sep]
    for item in new_items:
        lines.append(f"번호  : {item['no']}")
        lines.append(f"제목  : {item['title']}")
        if item.get("dept"):
            lines.append(f"담당/고시번호: {item['dept']}")
        if item.get("date"):
            lines.append(f"작성일: {item['date']}")
        if item.get("link"):
            lines.append(f"링크  : {item['link']}")
        lines.append("")
    lines.append(f"목록  : {url}")
    lines.append(sep)
    return "\n".join(lines)

def build_email(results: dict) -> tuple[str, str]:
    """(subject, body) 반환"""
    now   = datetime.now().strftime("%Y년 %m월 %d일 %H:%M")
    today = datetime.now().strftime("%Y.%m.%d")

    total_new = sum(len(v["new_items"]) for v in results.values())
    if total_new:
        subject = f"[김포시 모니터] 신규 {total_new}건 알림 — {today}"
    else:
        subject = f"[김포시 모니터] 변화없음 — {today}"

    sections = []
    for key, v in results.items():
        sections.append(
            build_section(
                SOURCES[key]["label"],
                SOURCES[key]["url"],
                v["new_items"],
                v["latest_no"],
            )
        )

    body = f"김포시 도시계획 모니터\n확인 시각 : {now}\n\n" + "\n\n".join(sections)
    return subject, body


# ── Gmail 발송 ─────────────────────────────────────────────────────────
def send_gmail(subject: str, body: str):
    if not all([GMAIL_USER, GMAIL_APP_PW, EMAIL_TO]):
        raise RuntimeError(".env: GMAIL_USER / GMAIL_APP_PW / EMAIL_TO 필요")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = subject
    msg["From"]    = GMAIL_USER
    msg["To"]      = EMAIL_TO
    msg.attach(MIMEText(body, "plain", "utf-8"))

    pw = GMAIL_APP_PW.replace(" ", "")
    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(GMAIL_USER, pw)
        smtp.sendmail(GMAIL_USER, EMAIL_TO, msg.as_string())

    log.info(f"메일 발송 완료 → {EMAIL_TO} | {subject}")


# ── 메인 ──────────────────────────────────────────────────────────────
def run():
    log.info("=" * 55)
    log.info("모니터 실행 시작")
    state = load_state()

    results  = {}
    errors   = []

    for key, src in SOURCES.items():
        last_no = state.get(key, {}).get("last_no", 0)
        try:
            items = fetch_source(key)
        except Exception as e:
            log.error(str(e))
            errors.append(str(e))
            results[key] = {"new_items": [], "latest_no": last_no, "error": str(e)}
            continue

        if not items:
            log.warning(f"[{src['label']}] 파싱 결과 없음")
            results[key] = {"new_items": [], "latest_no": last_no}
            continue

        latest_no = max(i["no"] for i in items)
        new_items = sorted(
            [i for i in items if i["no"] > last_no],
            key=lambda x: x["no"], reverse=True,
        )
        log.info(f"[{src['label']}] 최신:{latest_no} 이전:{last_no} 신규:{len(new_items)}건")
        results[key] = {"new_items": new_items, "latest_no": latest_no}

    # 메일 발송
    subject, body = build_email(results)
    if errors:
        body += "\n\n※ 크롤링 오류\n" + "\n".join(errors)

    try:
        send_gmail(subject, body)
    except Exception as e:
        log.error(f"메일 발송 실패: {e}")
        return

    # 상태 저장 (오류 없는 소스만 갱신)
    for key, v in results.items():
        if "error" not in v:
            state.setdefault(key, {})["last_no"] = v["latest_no"]
    state["last_run"] = datetime.now().isoformat()
    save_state(state)
    log.info("상태 저장 완료")
    log.info("모니터 실행 완료")


if __name__ == "__main__":
    run()
