"""Check the ApiForge database for inconsistencies.

Usage (from the project root, with the virtual environment active)::

    python -m scripts.check_db                 # report only
    python -m scripts.check_db --recover       # also fail runs/jobs left active by a crash

Uses DATABASE_URL from the environment / .env. ``--recover`` does what the
application does at startup; only use it while the application is stopped.
Exit status: 0 when no errors were found, 1 otherwise (warnings do not count).
"""

import argparse
import sys

from app.core.config import get_settings
from app.core.database import create_db_engine, create_session_factory
from app.services.db_consistency import check_database
from app.services.test_generator import mark_interrupted_jobs
from app.services.test_runner import mark_interrupted_runs


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--recover", action="store_true", help="mark interrupted runs and generation jobs as failed")
    args = parser.parse_args(argv)

    engine = create_db_engine(get_settings().database_url)
    try:
        with create_session_factory(engine)() as db:
            if args.recover:
                runs, jobs = mark_interrupted_runs(db), mark_interrupted_jobs(db)
                print(f"Recovered {runs} interrupted run(s) and {jobs} generation job(s).")
            issues = check_database(db)
    finally:
        engine.dispose()

    for issue in issues:
        print(f"{issue.level.upper():8} {issue.message}")
    errors = sum(1 for i in issues if i.level == "error")
    print(f"{errors} error(s), {len(issues) - errors} warning(s).")
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
