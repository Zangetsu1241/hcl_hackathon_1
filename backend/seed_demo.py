"""Import the reference workbook and process the sample PDFs through the same
analysis path as uploads. Safe to run repeatedly.

    python -m backend.seed_demo [--sample-dir PATH]
"""
import argparse
from pathlib import Path

from . import db


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--sample-dir", default=str(db.SAMPLE_DIR), help="Folder holding Invoices/ and Reference_Data/")
    args = ap.parse_args()
    conn = db.connect()
    res = db.seed_samples(conn, Path(args.sample_dir))
    print(f"Database: {db.DB_PATH}")
    print(f"Reference rows inserted: {res['reference_rows_inserted']}")
    print(f"Submissions created: {len(res['submissions_created'])}")
    for r in conn.execute("SELECT id, filename, recommendation, workflow_state, primary_submission_id FROM submissions ORDER BY id"):
        link = f" (copy of #{r['primary_submission_id']})" if r["primary_submission_id"] else ""
        print(f"  #{r['id']:<3} {r['filename']:<18} {r['recommendation']:<20} {r['workflow_state']}{link}")


if __name__ == "__main__":
    main()
