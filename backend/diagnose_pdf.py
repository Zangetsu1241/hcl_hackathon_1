"""Print what pypdf extracts from an invoice, to debug extraction on a machine.

    python -m backend.diagnose_pdf sample_data/Invoices/DF-220.pdf
"""
import sys
from pathlib import Path

import pypdf

from . import analysis


def main() -> None:
    paths = sys.argv[1:] or [str(p) for p in sorted((analysis.__file__ and Path(__file__).parent.parent / "sample_data" / "Invoices").glob("*.pdf"))[:1]]
    print(f"pypdf {pypdf.__version__}, Python {sys.version.split()[0]}")
    for p in paths:
        data = Path(p).read_bytes()
        reader = pypdf.PdfReader(p)
        print(f"\n=== {p} ({len(data)} bytes, sha256 {__import__('hashlib').sha256(data).hexdigest()[:12]})")
        print("--- plain text ---")
        print(repr(reader.pages[0].extract_text()[:600]))
        ex = analysis.extract_invoice(data)
        print(f"--- parsed with {ex.method} mode: {len(ex.fields)} fields ---")
        for k, v in ex.fields.items():
            print(f"  {k:14} {v['raw']}")
        missing = [f for f in analysis.REQUIRED_FIELDS if ex.value(f) is None]
        print("  missing required:", missing or "none")


if __name__ == "__main__":
    main()
