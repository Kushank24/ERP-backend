"""
Publishes LinkedIn posts whose scheduled_for time has passed.

    python -m app.jobs.linkedin_publish
    python -m app.jobs.linkedin_publish --dry-run

Point a Railway Cron Job at this (e.g. every 15 minutes) to make "Schedule
for later" in the LinkedIn Marketing page actually fire — this process is the
only thing that ever looks at linkedin_posts.scheduled_for; nothing publishes
a scheduled post on its own. Skipped silently if LinkedIn is not connected
(see app/routers/linkedin_marketing.py).
"""
from __future__ import annotations

import argparse
import logging
import sys

from sqlalchemy import text

from ..db import SessionLocal
from ..logging_config import configure_logging
from .. import linkedin_service
from ..routers.linkedin_marketing import _publish_row

logger = logging.getLogger(__name__)


def run(dry_run: bool = False) -> int:
    db = SessionLocal()
    try:
        conn = linkedin_service.get_connection(db)
        if not conn:
            logger.info("LinkedIn not connected; skipping scheduled-post check.")
            return 0

        due = db.execute(text(
            "SELECT id FROM linkedin_posts WHERE status = 'scheduled' "
            "AND scheduled_for <= now() ORDER BY scheduled_for"
        )).all()
        if not due:
            logger.info("No due LinkedIn posts.")
            return 0

        failures = 0
        for (post_id,) in due:
            if dry_run:
                logger.info("Would publish LinkedIn post id=%d", post_id)
                continue
            try:
                _publish_row(db, post_id)
                logger.info("Published LinkedIn post id=%d", post_id)
            except Exception as exc:  # noqa: BLE001
                failures += 1
                logger.exception("Failed to publish LinkedIn post id=%d", post_id)
                db.execute(text(
                    "UPDATE linkedin_posts SET status = 'failed', error_message = :err, "
                    "updated_at = now() WHERE id = :id"
                ), {"err": str(exc)[:500], "id": post_id})
                db.commit()
        return 1 if failures else 0
    finally:
        db.close()


def main() -> None:
    configure_logging()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Log what would be published without posting.")
    args = parser.parse_args()
    sys.exit(run(dry_run=args.dry_run))


if __name__ == "__main__":
    main()
