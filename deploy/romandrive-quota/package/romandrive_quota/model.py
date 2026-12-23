"""Pure byte-safe quota calculations shared by the broker and tests."""

from __future__ import annotations

from dataclasses import dataclass

INITIAL_QUOTA_BYTES = 300_000_000_000
PROTECTED_HEADROOM_BYTES = 100_000_000_000
MAX_CONFIGURED_BYTES = 1_000_000_000_000
KERNEL_QUOTA_BLOCK_BYTES = 1024


class CapacityError(ValueError):
    """Raised when capacity inputs or a requested quota are invalid."""


def _bytes(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise CapacityError(f"{name} must be a non-negative integer byte count")
    return value


@dataclass(frozen=True)
class CapacityInputs:
    filesystem_available_bytes: int
    current_project_usage_bytes: int
    configured_quota_bytes: int
    project_volume_capacity_bytes: int | None = None
    protected_headroom_bytes: int = PROTECTED_HEADROOM_BYTES
    non_romandrive_reserved_growth_bytes: int | None = None
    pending_unallocated_upload_reservations_bytes: int | None = None
    operational_safety_margin_bytes: int | None = None
    reservation_coverage_verified: bool = False


@dataclass(frozen=True)
class CapacityResult:
    inputs_verified: bool
    remaining_write_budget_bytes: int | None
    maximum_safe_total_quota_bytes: int | None
    effective_quota_bytes: int | None
    effective_writable_bytes: int | None
    writes_blocked: bool


def physical_hard_limit_bytes(
    current_project_usage_bytes: object,
    effective_quota_bytes: object | None,
) -> int:
    """Return the rounded kernel ceiling, never below existing project use.

    An unknown effective quota means no new project growth is authorized.
    ext4 project quota limits use 1 KiB units, so the result is rounded up to
    the next unit and has a one-unit minimum when the project is empty.
    """
    used = _bytes(current_project_usage_bytes, "project usage")
    effective = 0 if effective_quota_bytes is None else _bytes(effective_quota_bytes, "effective quota")
    target = max(used, effective, KERNEL_QUOTA_BLOCK_BYTES)
    return ((target + KERNEL_QUOTA_BLOCK_BYTES - 1) // KERNEL_QUOTA_BLOCK_BYTES) * KERNEL_QUOTA_BLOCK_BYTES


def calculate_capacity(inputs: CapacityInputs) -> CapacityResult:
    """Calculate the maximum total project quota without double-counting use.

    Backing-filesystem availability is the live physical free-space observation.
    Project use is added only when converting the remaining growth budget into
    a total quota ceiling, then an optional fixed-volume cap is applied. Missing
    reservation data is never treated as zero.
    """
    available = _bytes(inputs.filesystem_available_bytes, "filesystem available")
    used = _bytes(inputs.current_project_usage_bytes, "project usage")
    configured = _bytes(inputs.configured_quota_bytes, "configured quota")
    protected = _bytes(inputs.protected_headroom_bytes, "protected headroom")

    if configured > MAX_CONFIGURED_BYTES:
        raise CapacityError("configured quota exceeds the fixed hard ceiling")

    reserves = (
        inputs.non_romandrive_reserved_growth_bytes,
        inputs.pending_unallocated_upload_reservations_bytes,
        inputs.operational_safety_margin_bytes,
    )
    if not inputs.reservation_coverage_verified or any(value is None for value in reserves):
        return CapacityResult(
            inputs_verified=False,
            remaining_write_budget_bytes=None,
            maximum_safe_total_quota_bytes=None,
            effective_quota_bytes=None,
            effective_writable_bytes=None,
            writes_blocked=True,
        )

    external = _bytes(reserves[0], "non-RomanDrive reservation")
    pending = _bytes(reserves[1], "pending upload reservation")
    margin = _bytes(reserves[2], "operational safety margin")
    remaining = max(0, available - protected - external - pending - margin)
    if inputs.project_volume_capacity_bytes is not None:
        volume_capacity = _bytes(inputs.project_volume_capacity_bytes, "project volume capacity")
        remaining = min(remaining, max(0, volume_capacity - used))
    maximum = used + remaining
    effective = min(configured, maximum)
    writable = max(0, effective - used)

    return CapacityResult(
        inputs_verified=True,
        remaining_write_budget_bytes=remaining,
        maximum_safe_total_quota_bytes=maximum,
        effective_quota_bytes=effective,
        effective_writable_bytes=writable,
        writes_blocked=writable == 0,
    )


def validate_requested_quota(
    requested_bytes: object,
    *,
    current_configured_bytes: int,
    current_project_usage_bytes: int,
    maximum_safe_total_quota_bytes: int | None,
    reservation_coverage_verified: bool,
) -> int:
    """Validate an admin request; reductions below usage preserve all files."""
    requested = _bytes(requested_bytes, "requested quota")
    current = _bytes(current_configured_bytes, "current configured quota")
    used = _bytes(current_project_usage_bytes, "project usage")
    if requested > MAX_CONFIGURED_BYTES:
        raise CapacityError("requested quota exceeds the fixed hard ceiling")
    # Reapplying the configured value does not increase the logical quota.
    # It can safely reconcile a stale physical limit to current usage or a
    # freshly calculated lower effective allowance.
    if requested < current:
        return requested
    if requested == current:
        return requested
    if not reservation_coverage_verified or maximum_safe_total_quota_bytes is None:
        raise CapacityError("quota increase is blocked because capacity reservations are unverified")
    maximum = _bytes(maximum_safe_total_quota_bytes, "maximum safe quota")
    if requested > maximum:
        raise CapacityError("requested quota exceeds the current safe maximum")
    if used > maximum:
        raise CapacityError("current project usage is already above the safe maximum")
    return requested
