"""
스케줄러 — 매일 오전 8시 (KST) monitor.py 실행
python scheduler.py 로 백그라운드 서비스 기동
"""

import schedule
import time
import logging
import pytz
from datetime import datetime
from monitor import run

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    handlers=[
        logging.FileHandler("scheduler.log", encoding="utf-8"),
        logging.StreamHandler()
    ]
)
log = logging.getLogger(__name__)

KST = pytz.timezone("Asia/Seoul")


def job():
    now_kst = datetime.now(KST).strftime("%Y-%m-%d %H:%M:%S %Z")
    log.info(f"스케줄 실행 시작: {now_kst}")
    try:
        run()
    except Exception as e:
        log.error(f"실행 중 예외 발생: {e}", exc_info=True)


def main():
    log.info("스케줄러 시작 — 매일 오전 08:00 KST 실행")

    # schedule 라이브러리는 로컬 시간 기준이므로
    # 서버 타임존이 KST(Asia/Seoul)로 설정되어 있어야 함
    # (설정 방법은 README 참고)
    schedule.every().day.at("08:00").do(job)

    log.info("다음 실행 예정: " + str(schedule.next_run()))

    while True:
        schedule.run_pending()
        time.sleep(30)   # 30초마다 스케줄 체크


if __name__ == "__main__":
    main()
