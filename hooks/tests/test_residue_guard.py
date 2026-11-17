#!/usr/bin/env python3
"""Run residue-guard's scanner over residue_fixtures.json.

    python3 tests/test_residue_guard.py      # summary + misclassified cases
    python3 tests/test_residue_guard.py -v   # every case

Exits non-zero on any misclassification. Run it after every regex change.
"""
import importlib.util
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
spec = importlib.util.spec_from_file_location("residue_guard", os.path.join(HERE, "..", "residue-guard.py"))
rg = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rg)


def main():
    verbose = "-v" in sys.argv
    with open(os.path.join(HERE, "residue_fixtures.json")) as fh:
        cases = json.load(fh)["cases"]
    misses = []
    for c in cases:
        flagged = bool(rg.scan_text(c["text"], c["kind"]))
        if flagged != c["residue"]:
            misses.append(("FALSE POSITIVE" if flagged else "MISSED", c))
        if verbose:
            print("%s [%-7s] flagged=%-5s expected=%-5s %s" % ("ok " if flagged == c["residue"] else "XX ",
                  c["kind"], flagged, c["residue"], c["text"]))
    print("%d cases, %d misclassified" % (len(cases), len(misses)))
    for label, c in misses:
        print("  %s: [%s] %s" % (label, c["kind"], c["text"]))
    return 1 if misses else 0


if __name__ == "__main__":
    sys.exit(main())
