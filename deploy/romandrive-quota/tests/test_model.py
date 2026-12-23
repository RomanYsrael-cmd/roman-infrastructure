import unittest

from romandrive_quota.model import (
    INITIAL_QUOTA_BYTES,
    PROTECTED_HEADROOM_BYTES,
    CapacityError,
    CapacityInputs,
    calculate_capacity,
    physical_hard_limit_bytes,
    validate_requested_quota,
)


class CapacityModelTests(unittest.TestCase):
    def test_required_initial_quota_and_headroom_are_decimal_bytes(self):
        self.assertEqual(INITIAL_QUOTA_BYTES, 300_000_000_000)
        self.assertEqual(PROTECTED_HEADROOM_BYTES, 100_000_000_000)

    def test_capacity_formula_does_not_double_count_allocated_project_usage(self):
        result = calculate_capacity(CapacityInputs(
            filesystem_available_bytes=500_000_000_000,
            current_project_usage_bytes=100_000_000_000,
            configured_quota_bytes=300_000_000_000,
            non_romandrive_reserved_growth_bytes=50_000_000_000,
            pending_unallocated_upload_reservations_bytes=10_000_000_000,
            operational_safety_margin_bytes=20_000_000_000,
            reservation_coverage_verified=True,
        ))
        self.assertEqual(result.remaining_write_budget_bytes, 320_000_000_000)
        self.assertEqual(result.maximum_safe_total_quota_bytes, 420_000_000_000)
        self.assertEqual(result.effective_quota_bytes, 300_000_000_000)
        self.assertEqual(result.effective_writable_bytes, 200_000_000_000)
        self.assertFalse(result.writes_blocked)

    def test_safe_quota_is_capped_by_both_backing_hdd_and_project_volume(self):
        result = calculate_capacity(CapacityInputs(
            filesystem_available_bytes=450_000_000_000,
            current_project_usage_bytes=30_000_000_000,
            configured_quota_bytes=300_000_000_000,
            project_volume_capacity_bytes=350_000_000_000,
            non_romandrive_reserved_growth_bytes=5_000_000_000,
            pending_unallocated_upload_reservations_bytes=0,
            operational_safety_margin_bytes=10_000_000_000,
            reservation_coverage_verified=True,
        ))
        self.assertEqual(result.remaining_write_budget_bytes, 320_000_000_000)
        self.assertEqual(result.maximum_safe_total_quota_bytes, 350_000_000_000)
        self.assertEqual(result.effective_writable_bytes, 270_000_000_000)
        self.assertFalse(result.writes_blocked)

    def test_unverified_reservations_never_become_zero_reservations(self):
        result = calculate_capacity(CapacityInputs(
            filesystem_available_bytes=900_000_000_000,
            current_project_usage_bytes=0,
            configured_quota_bytes=INITIAL_QUOTA_BYTES,
            non_romandrive_reserved_growth_bytes=None,
            pending_unallocated_upload_reservations_bytes=None,
            operational_safety_margin_bytes=None,
            reservation_coverage_verified=False,
        ))
        self.assertFalse(result.inputs_verified)
        self.assertIsNone(result.maximum_safe_total_quota_bytes)
        self.assertTrue(result.writes_blocked)

    def test_zero_remaining_budget_blocks_writes(self):
        result = calculate_capacity(CapacityInputs(
            filesystem_available_bytes=100_000_000_000,
            current_project_usage_bytes=300_000_000_000,
            configured_quota_bytes=300_000_000_000,
            non_romandrive_reserved_growth_bytes=0,
            pending_unallocated_upload_reservations_bytes=0,
            operational_safety_margin_bytes=0,
            reservation_coverage_verified=True,
        ))
        self.assertEqual(result.maximum_safe_total_quota_bytes, 300_000_000_000)
        self.assertEqual(result.effective_writable_bytes, 0)
        self.assertTrue(result.writes_blocked)

    def test_reduction_below_existing_usage_preserves_files(self):
        self.assertEqual(validate_requested_quota(
            100,
            current_configured_bytes=300,
            current_project_usage_bytes=500,
            maximum_safe_total_quota_bytes=None,
            reservation_coverage_verified=False,
        ), 100)

    def test_equal_quota_can_reconcile_but_increase_requires_verified_capacity(self):
        self.assertEqual(validate_requested_quota(
            300,
            current_configured_bytes=300,
            current_project_usage_bytes=100,
            maximum_safe_total_quota_bytes=None,
            reservation_coverage_verified=False,
        ), 300)
        with self.assertRaises(CapacityError):
            validate_requested_quota(
                301,
                current_configured_bytes=300,
                current_project_usage_bytes=100,
                maximum_safe_total_quota_bytes=300,
                reservation_coverage_verified=True,
            )

    def test_unverified_capacity_only_allows_existing_usage(self):
        self.assertEqual(physical_hard_limit_bytes(2_000, None), 2_048)
        self.assertEqual(physical_hard_limit_bytes(0, None), 1_024)

    def test_effective_quota_becomes_rounded_kernel_hard_limit(self):
        self.assertEqual(physical_hard_limit_bytes(7_000, 300_000_000_000), 300_000_000_000)
        self.assertEqual(physical_hard_limit_bytes(7_000, 300_001), 300_032)
        self.assertEqual(physical_hard_limit_bytes(400_000, 300_000), 400_384)

    def test_boolean_and_negative_values_are_not_byte_counts(self):
        for value in (True, -1, 1.5, "300"):
            with self.subTest(value=value), self.assertRaises(CapacityError):
                calculate_capacity(CapacityInputs(
                    filesystem_available_bytes=value,
                    current_project_usage_bytes=0,
                    configured_quota_bytes=300,
                    non_romandrive_reserved_growth_bytes=0,
                    pending_unallocated_upload_reservations_bytes=0,
                    operational_safety_margin_bytes=0,
                    reservation_coverage_verified=True,
                ))


if __name__ == "__main__":
    unittest.main()
