import os
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import oci

import provision_once as p


def make_resp(data, next_page=None):
    return SimpleNamespace(data=data, next_page=next_page)


def make_instance(
    name="other",
    shape=p.SHAPE,
    state="RUNNING",
    ocpus=1.0,
    mem=6.0,
    inst_id="inst-1",
    with_shape_config=True,
):
    shape_config = SimpleNamespace(ocpus=ocpus, memory_in_gbs=mem) if with_shape_config else None
    return SimpleNamespace(
        id=inst_id,
        display_name=name,
        shape=shape,
        lifecycle_state=state,
        shape_config=shape_config,
    )


def service_error(status, code="InternalError", message="error"):
    return oci.exceptions.ServiceError(status=status, code=code, headers={}, message=message)


class FakeIdentity:
    def __init__(self, *, home_region="ap-osaka-1", comp_pages=None, comp_error=None):
        self.home_region = home_region
        self.comp_pages = comp_pages if comp_pages is not None else [[]]
        self.comp_error = comp_error

    def list_region_subscriptions(self, tenancy_id, page=None):
        return make_resp([SimpleNamespace(region_name=self.home_region, is_home_region=True)])

    def list_availability_domains(self, tenancy_id, page=None):
        return make_resp([SimpleNamespace(name="AD-1")])

    def list_compartments(self, tenancy_id, compartment_id_in_subtree=True, lifecycle_state="ACTIVE", page=None):
        if self.comp_error is not None:
            raise self.comp_error
        idx = 0 if page is None else int(page)
        nxt = str(idx + 1) if idx + 1 < len(self.comp_pages) else None
        return make_resp(self.comp_pages[idx], next_page=nxt)


class FakeBlockStorage:
    def __init__(self, *, boot_by_cid=None, vol_by_cid=None):
        self.boot_by_cid = boot_by_cid or {}
        self.vol_by_cid = vol_by_cid or {}

    def list_boot_volumes(self, availability_domain, compartment_id, page=None):
        pages = self.boot_by_cid.get(compartment_id, [[]])
        idx = 0 if page is None else int(page)
        nxt = str(idx + 1) if idx + 1 < len(pages) else None
        return make_resp(pages[idx], next_page=nxt)

    def list_volumes(self, compartment_id, page=None):
        pages = self.vol_by_cid.get(compartment_id, [[]])
        idx = 0 if page is None else int(page)
        nxt = str(idx + 1) if idx + 1 < len(pages) else None
        return make_resp(pages[idx], next_page=nxt)


class FakeCompute:
    def __init__(self, *, instances_by_cid=None, launch_results=None, get_results=None):
        self.instances_by_cid = instances_by_cid or {}
        self.launch_results = list(launch_results or [])
        self.get_results = list(get_results or [])
        self.launches = []

    def list_instances(self, compartment_id, page=None):
        pages = self.instances_by_cid.get(compartment_id, [[]])
        idx = 0 if page is None else int(page)
        nxt = str(idx + 1) if idx + 1 < len(pages) else None
        return make_resp(pages[idx], next_page=nxt)

    def launch_instance(self, details):
        self.launches.append(details)
        item = self.launch_results.pop(0)
        if isinstance(item, Exception):
            raise item
        return make_resp(item)

    def get_instance(self, instance_id):
        item = self.get_results.pop(0) if len(self.get_results) > 1 else self.get_results[0]
        if isinstance(item, Exception):
            raise item
        return make_resp(item)


class FakeLimits:
    def __init__(self, **overrides):
        self.values = {
            "standard-a1-core-count": 2, "standard-a1-memory-count": 12,
            "total-storage-gb": 50, **overrides,
        }

    def get_resource_availability(self, service, metric, tenancy_id, availability_domain):
        value = self.values[metric]
        return make_resp(SimpleNamespace(available=value))


class ProvisionOnceTests(unittest.TestCase):
    def _run(self, identity, compute, bs, *, region="ap-osaka-1", max_run_seconds=10, limits=None):
        return p.run_loop(
            identity_cli=identity,
            compute_cli=compute,
            blockstorage_cli=bs,
            limits_cli=limits or FakeLimits(),
            tenancy_id="root",
            region=region,
            ad="AD-1",
            subnet_id="subnet-1",
            image_id="img-1",
            ssh_pub="ssh-ed25519 AAAA",
            max_run_seconds=max_run_seconds,
        )

    def test_launch_retry_interval_and_rate_limit_cooldown(self):
        capacity_error = service_error(500, "InternalError", "Out of host capacity")
        rate_limit = service_error(429, "TooManyRequests", "rate limited")
        compute = FakeCompute(launch_results=[capacity_error, rate_limit, rate_limit, capacity_error])
        elapsed = 0.0

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        with (
            patch.object(p.random, "uniform", return_value=5.0),
            patch.object(p.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(p.time, "sleep", side_effect=advance) as sleep,
            patch.object(p, "log"),
        ):
            self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage(), max_run_seconds=740), 0)

        self.assertEqual([call.args[0] for call in sleep.call_args_list], [100.0, 180.0, 360.0])
        self.assertEqual(len(compute.launches), 4)

    def test_quota_shortfall_waits_despite_empty_inventory(self):
        for key, (_, metric) in p.QUOTA_METRICS.items():
            compute = FakeCompute()
            with (
                self.subTest(metric=metric),
                patch.dict(os.environ, {"TARGET_SPEC": "2c12g"}),
                patch.object(p, "log") as log,
                patch.object(p, "finalize_stop") as stop,
            ):
                limits = FakeLimits(**{metric: 0})
                self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage(), limits=limits), 0)
                self.assertEqual(compute.launches, [])
                stop.assert_not_called()
                event = log.call_args.args[0]
                self.assertEqual(event["status"], "quota_wait")
                self.assertEqual(event["shortfalls"], [key])

    def test_quota_recovers_then_launches_only_once(self):
        limits = FakeLimits(**{"standard-a1-core-count": 0})
        compute = FakeCompute(launch_results=[make_instance(p.TARGET_NAME)])
        with (
            patch.dict(os.environ, {"TARGET_SPEC": "2c12g"}),
            patch.object(p.time, "sleep", side_effect=lambda _: limits.values.update(FakeLimits().values)) as sleep,
            patch.object(p, "finalize_stop", return_value=0),
        ):
            self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage(), limits=limits, max_run_seconds=200), 0)
            sleep.assert_called_once()
            self.assertEqual(len(compute.launches), 1)
            self.assertEqual(compute.launches[0].shape_config.ocpus, 2)
            self.assertEqual(compute.launches[0].shape_config.memory_in_gbs, 12)
            self.assertEqual(compute.launches[0].source_details.boot_volume_size_in_gbs, 50)

    def test_quota_error_logs_only_known_metric_names(self):
        error = service_error(400, "QuotaExceeded", "standard-a1-memory-count private-identifier")
        compute = FakeCompute(launch_results=[error])
        with patch.object(p, "log") as log:
            self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage()), 0)
            event = log.call_args.args[0]
            self.assertEqual(event["quota_metrics"], ["standard-a1-memory-count"])
            self.assertEqual(event["quota_available"]["storage_gb"], 50)
            self.assertEqual(event["remaining_free"]["storage_gb"], 200)
            self.assertNotIn("private-identifier", str(event))

    def test_unknown_quota_holds_launch(self):
        compute = FakeCompute()
        limits = FakeLimits(**{"total-storage-gb": None})
        self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage(), limits=limits), 0)
        self.assertEqual(compute.launches, [])

    def test_subcompartment_error_holds_launch_fail_closed(self):
        identity = FakeIdentity(comp_error=service_error(500, "InternalError", "subcomp failure"))
        compute = FakeCompute()
        bs = FakeBlockStorage()
        with patch.object(p.time, "sleep"):
            code = self._run(identity, compute, bs, max_run_seconds=1)
        self.assertEqual(code, 0)
        self.assertEqual(compute.launches, [])

    def test_incomplete_availability_domains_hold_launch(self):
        for names in ([], [None], ["AD-1", "  "], ["AD-2"]):
            identity = FakeIdentity()
            compute = FakeCompute(launch_results=[make_instance(p.TARGET_NAME)])
            domains = [SimpleNamespace(name=name) for name in names]
            with (
                self.subTest(names=names),
                patch.object(identity, "list_availability_domains", return_value=make_resp(domains)),
                patch.object(p, "log") as log,
                patch.object(p, "finalize_stop", return_value=0) as stop,
            ):
                self.assertEqual(self._run(identity, compute, FakeBlockStorage()), 0)
                self.assertEqual(compute.launches, [])
                stop.assert_not_called()
                self.assertEqual(log.call_args.args[0]["phase"], "preflight_usage")

    def test_boot_volume_in_second_ad_page_counts_toward_limit(self):
        identity = FakeIdentity()
        compute = FakeCompute(launch_results=[make_instance(p.TARGET_NAME)])
        bs = FakeBlockStorage()
        pages = [make_resp([SimpleNamespace(name="AD-2")], "next"), make_resp([SimpleNamespace(name="AD-1")])]
        volume = SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=160)
        with (
            patch.object(identity, "list_availability_domains", side_effect=pages),
            patch.object(bs, "list_boot_volumes", side_effect=[make_resp([]), make_resp([volume])]),
            patch.object(p, "finalize_stop", return_value=0) as stop,
        ):
            self.assertEqual(self._run(identity, compute, bs), 0)
        self.assertEqual(compute.launches, [])
        self.assertEqual(stop.call_args.kwargs["event_payload"]["status"], "free_tier_limit_reached")

    def test_missing_instance_shape_or_volume_size_holds_launch_fail_closed(self):
        for label, compute, bs in (
            (
                "missing_shape_config",
                FakeCompute(instances_by_cid={"root": [[make_instance("other", with_shape_config=False)]]}),
                FakeBlockStorage(),
            ),
            (
                "missing_ocpus",
                FakeCompute(instances_by_cid={"root": [[make_instance("other", ocpus=None, mem=6.0)]]}),
                FakeBlockStorage(),
            ),
            (
                "missing_boot_volume_size",
                FakeCompute(),
                FakeBlockStorage(boot_by_cid={"root": [[SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=None)]]}),
            ),
            (
                "missing_block_volume_size",
                FakeCompute(),
                FakeBlockStorage(vol_by_cid={"root": [[SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=0)]]}),
            ),
        ):
            with self.subTest(case=label), patch.object(p.time, "sleep"):
                code = self._run(FakeIdentity(), compute, bs, max_run_seconds=1)
                self.assertEqual(code, 0)
                self.assertEqual(compute.launches, [])

    def test_pagination_across_compartments_and_instances_enforces_free_quota(self):
        identity = FakeIdentity(comp_pages=[
            [SimpleNamespace(id="c1")],
            [SimpleNamespace(id="c2")],
        ])
        compute = FakeCompute(
            instances_by_cid={
                "root": [[]],
                "c1": [[make_instance("other-1", ocpus=1.0, mem=6.0)]],
                "c2": [[], [make_instance("other-2", ocpus=1.0, mem=6.0)]],
            }
        )
        bs = FakeBlockStorage()
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p, "disable_self_workflow", return_value="disabled") as dis,
            patch.object(p, "notify_slack", return_value="accepted") as slk,
        ):
            code = self._run(identity, compute, bs)
        self.assertEqual(code, 0)
        self.assertEqual(compute.launches, [])
        dis.assert_called_once()
        slk.assert_called_once()

    def test_storage_limit_blocks_launch_when_less_than_50gb_free(self):
        identity = FakeIdentity()
        compute = FakeCompute()
        bs = FakeBlockStorage(
            boot_by_cid={"root": [[SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=100)]]},
            vol_by_cid={"root": [[SimpleNamespace(lifecycle_state="AVAILABLE", size_in_gbs=60)]]},
        )
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p, "disable_self_workflow", return_value="disabled"),
            patch.object(p, "notify_slack", return_value="accepted"),
        ):
            code = self._run(identity, compute, bs)
        self.assertEqual(code, 0)
        self.assertEqual(compute.launches, [])

    def test_non_home_region_aborts_with_error_without_launch(self):
        identity = FakeIdentity(home_region="ap-tokyo-1")
        compute = FakeCompute()
        bs = FakeBlockStorage()
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p, "disable_self_workflow", return_value="disabled"),
            patch.object(p, "notify_slack", return_value="accepted"),
        ):
            code = self._run(identity, compute, bs, region="ap-osaka-1")
        self.assertEqual(code, 1)
        self.assertEqual(compute.launches, [])

    def test_get_instance_404_never_relaunches_and_exits_nonzero(self):
        identity = FakeIdentity()
        compute = FakeCompute(
            launch_results=[make_instance(p.TARGET_NAME, state="PROVISIONING", ocpus=2.0, mem=12.0)],
            get_results=[service_error(404, "NotAuthorizedOrNotFound", "not found")],
        )
        bs = FakeBlockStorage()
        ticks = iter([0.0, 0.0, 1.0, 200.0])
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p.time, "monotonic", side_effect=lambda: next(ticks, 200.0)),
            patch.object(p.time, "sleep"),
            patch.object(p, "disable_self_workflow", return_value="disabled") as dis,
            patch.object(p, "notify_slack", return_value="accepted") as slk,
        ):
            code = self._run(identity, compute, bs, max_run_seconds=300)
        self.assertEqual(code, 1)
        self.assertEqual(len(compute.launches), 1)
        dis.assert_called_once()
        slk.assert_called_once()
        self.assertIn("UNCONFIRMED_404", slk.call_args.args[1])

    def test_wait_running_network_error_still_disables_and_notifies_without_relaunch(self):
        identity = FakeIdentity()
        compute = FakeCompute(
            launch_results=[make_instance(p.TARGET_NAME, state="PROVISIONING", ocpus=2.0, mem=12.0)],
            get_results=[ConnectionResetError("connection dropped")],
        )
        bs = FakeBlockStorage()
        ticks = iter([0.0, 0.0, 1.0, 200.0])
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p.time, "monotonic", side_effect=lambda: next(ticks, 200.0)),
            patch.object(p.time, "sleep"),
            patch.object(p, "disable_self_workflow", return_value="disabled") as dis,
            patch.object(p, "notify_slack", return_value="accepted") as slk,
        ):
            code = self._run(identity, compute, bs, max_run_seconds=300)
        self.assertEqual(code, 1)
        self.assertEqual(len(compute.launches), 1)
        dis.assert_called_once()
        slk.assert_called_once()
        self.assertIn("UNCONFIRMED_NETWORK", slk.call_args.args[1])

    def test_missing_lifecycle_state_stops_and_warns_without_relaunch(self):
        for value in (None, "", "   ", 123, "UNKNOWN_ENUM_VALUE"):
            compute = FakeCompute(
                launch_results=[make_instance(p.TARGET_NAME, state="PROVISIONING")],
                get_results=[make_instance(p.TARGET_NAME, state=value)],
            )
            with (
                self.subTest(state=value),
                patch.object(p.time, "monotonic", side_effect=[0, 0, 1, 181]),
                patch.object(p.time, "sleep"),
                patch.object(p, "disable_self_workflow", return_value="disabled") as disable,
                patch.object(p, "notify_slack", return_value="accepted") as notify,
            ):
                code = self._run(FakeIdentity(), compute, FakeBlockStorage(), max_run_seconds=810)
                self.assertEqual(code, 1)
                self.assertEqual(len(compute.launches), 1)
                disable.assert_called_once()
                notify.assert_called_once()
                self.assertIn("UNCONFIRMED_STATE", notify.call_args.args[1])

    def test_missing_lifecycle_state_can_recover(self):
        compute = FakeCompute(
            launch_results=[make_instance(p.TARGET_NAME, state=None)],
            get_results=[SimpleNamespace(), make_instance(p.TARGET_NAME, state="RUNNING")],
        )
        with (
            patch.object(p.time, "sleep"),
            patch.object(p, "finalize_stop", return_value=0) as stop,
        ):
            self.assertEqual(self._run(FakeIdentity(), compute, FakeBlockStorage()), 0)
        self.assertEqual(len(compute.launches), 1)
        self.assertEqual(stop.call_args.kwargs["event_payload"]["status"], "created")
        self.assertFalse(stop.call_args.kwargs["force_error"])

    def test_wait_running_429_uses_exponential_backoff(self):
        compute = FakeCompute(
            get_results=[
                service_error(429, "TooManyRequests", "rate limited"),
                service_error(429, "TooManyRequests", "rate limited"),
                make_instance(p.TARGET_NAME, state="RUNNING"),
            ],
        )
        sleeps = []
        now = [0.0]

        def fake_sleep(seconds):
            sleeps.append(seconds)
            now[0] += seconds

        with (
            patch.object(p.time, "monotonic", side_effect=lambda: now[0]),
            patch.object(p.time, "sleep", side_effect=fake_sleep),
        ):
            final_state = p.wait_until_running(compute, "inst-1", "PROVISIONING")
        self.assertEqual(final_state, "RUNNING")
        self.assertEqual(sleeps, [5.0, 10.0, 20.0])

    def test_disable_timeout_still_sends_slack_and_exits_nonzero(self):
        identity = FakeIdentity()
        compute = FakeCompute(
            instances_by_cid={"root": [[make_instance(p.TARGET_NAME, state="RUNNING")]]},
        )
        bs = FakeBlockStorage()
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p, "urlopen", side_effect=TimeoutError("timed out")),
            patch.object(p, "notify_slack", return_value="accepted") as slk,
        ):
            code = self._run(identity, compute, bs)
        self.assertEqual(code, 1)
        slk.assert_called_once()
        self.assertIn("실패(network_error)", slk.call_args.args[3])

    def test_disable_runs_before_slack_and_failure_returns_nonzero(self):
        identity = FakeIdentity()
        compute = FakeCompute(
            instances_by_cid={"root": [[make_instance(p.TARGET_NAME, state="RUNNING")]]},
        )
        bs = FakeBlockStorage()
        order = []

        def fake_disable():
            order.append("disable")
            return "http_403"

        def fake_slack(header, summary, body_lines, footer):
            order.append(("slack", footer))
            return "send_failed"

        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p, "disable_self_workflow", side_effect=fake_disable),
            patch.object(p, "notify_slack", side_effect=fake_slack),
        ):
            code = self._run(identity, compute, bs)
        self.assertEqual(code, 1)
        self.assertEqual(order[0], "disable")
        self.assertIn("실패(http_403)", order[1][1])

    def test_running_confirmation_succeeds_and_exits_zero(self):
        identity = FakeIdentity()
        compute = FakeCompute(
            launch_results=[make_instance(p.TARGET_NAME, state="PROVISIONING", ocpus=2.0, mem=12.0)],
            get_results=[
                make_instance(p.TARGET_NAME, state="PROVISIONING"),
                make_instance(p.TARGET_NAME, state="RUNNING"),
            ],
        )
        bs = FakeBlockStorage()
        order = []
        with (
            patch.dict(os.environ, {"GITHUB_REPOSITORY": "DHL0911/repo", "GITHUB_TOKEN": "tok"}),
            patch.object(p.time, "sleep"),
            patch.object(p, "disable_self_workflow", side_effect=lambda: (order.append("disable") or "disabled")),
            patch.object(p, "notify_slack", side_effect=lambda *a: (order.append("slack") or "accepted")),
        ):
            code = self._run(identity, compute, bs, max_run_seconds=300)
        self.assertEqual(code, 0)
        self.assertEqual(order, ["disable", "slack"])


if __name__ == "__main__":
    unittest.main()
