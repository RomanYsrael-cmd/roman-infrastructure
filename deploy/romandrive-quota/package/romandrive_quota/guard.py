"""Periodic, downward-only reconciliation of the RomanDrive project limit."""

from __future__ import annotations

import sys

from .host import BrokerError, QuotaService


def main() -> int:
    try:
        status = QuotaService().reconcile_lower_limit()
    except BrokerError as exc:
        print(f"RomanDrive quota guard could not verify storage: {exc}", file=sys.stderr)
        return 1
    if status["kernel_limit_matches_effective"] is not True:
        print("RomanDrive quota guard found a stricter or unreconciled kernel limit.", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
