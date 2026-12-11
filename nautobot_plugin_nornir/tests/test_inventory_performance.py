"""Performance tests for the NautobotORM Inventory load.

To show the results table, run this command:

    invoke unittest --no-buffer --label nautobot_plugin_nornir.tests.test_inventory_performance

Environment variables:
    NORNIR_PERF_DEVICES: The number of devices in the large inventory. The default is 60.
        The small inventory has one third of these devices.
    NORNIR_PERF_FLEET_DEVICES: The number of devices in the fleet test. The default is 1000,
        which is a usual customer fleet size. To skip the fleet test, set it to 0.
"""

import json
import os
import re
import sys
import time
import unittest
from copy import deepcopy
from unittest import mock

from django.contrib.contenttypes.models import ContentType
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from nautobot.dcim.models import Device, DeviceType, Location, LocationType, Manufacturer, Platform
from nautobot.extras.models import ConfigContext, Role, Secret, SecretsGroup, SecretsGroupAssociation, Status
from nautobot.extras.models.secrets import SecretsGroupAccessTypeChoices, SecretsGroupSecretTypeChoices
from nautobot.ipam.models import IPAddress, Namespace, Prefix

from nautobot_plugin_nornir.constants import PLUGIN_CFG
from nautobot_plugin_nornir.plugins.inventory import nautobot_orm
from nautobot_plugin_nornir.plugins.inventory.nautobot_orm import NautobotORMInventory

N_LARGE = int(os.environ.get("NORNIR_PERF_DEVICES", "60"))
N_SMALL = max(N_LARGE // 3, 1)
# A usual customer fleet size. To skip the fleet test, set NORNIR_PERF_FLEET_DEVICES=0.
N_FLEET = int(os.environ.get("NORNIR_PERF_FLEET_DEVICES", "1000"))
N_FLEET_SMALL = max(N_FLEET // 10, 1)
MAX_FLEET_QUERIES = 25
N_UNRELATED_LOCATIONS = 200
LOCATION_FROM_RE = re.compile(r"FROM [`\"]dcim_location[`\"]")  # Quotes for PostgreSQL and MySQL
CREDENTIALS_CLASS = "nautobot_plugin_nornir.plugins.credentials.nautobot_secrets.CredentialsNautobotSecrets"

TEST_PLUGIN_CFG = {
    "use_config_context": {"secrets": True, "connection_options": True},
    "connection_options": {
        "napalm": {"extras": {"optional_args": {"global_delay_factor": 1}}},
        "netmiko": {"extras": {"global_delay_factor": 1}},
    },
}
TEST_ENV = {
    "PERF_FIREWALL_USERNAME": "fw-user",
    "PERF_FIREWALL_PASSWORD": "fw-password",
    "PERF_FIREWALL_SECRET": "fw-secret",
    "PERF_SWITCH_USERNAME": "sw-user",
    "PERF_SWITCH_PASSWORD": "sw-password",
    "PERF_SWITCH_SECRET": "sw-secret",
}


def _build_dataset(device_count):  # pylint: disable=too-many-locals
    """Create the test data: locations, `device_count` devices, IP addresses, secrets, and config contexts."""
    device_ct = ContentType.objects.get_for_model(Device)
    active = Status.objects.get(name="Active")

    region_type = LocationType.objects.create(name="Perf Region")
    site_type = LocationType.objects.create(name="Perf Site", parent=region_type)
    building_type = LocationType.objects.create(name="Perf Building", parent=site_type)
    building_type.content_types.set([device_ct])

    region = Location.objects.create(name="Perf Region 1", location_type=region_type, status=active)
    sites = [
        Location.objects.create(name=f"Perf Site {i}", location_type=site_type, parent=region, status=active)
        for i in range(2)
    ]
    buildings = [
        Location.objects.create(
            name=f"Perf Building {i}", location_type=building_type, parent=sites[i % 2], status=active
        )
        for i in range(4)
    ]

    # A location tree that has no inventory devices.
    unrelated_region = Location.objects.create(name="Unrelated Region", location_type=region_type, status=active)
    unrelated_sites = [
        Location.objects.create(
            name=f"Unrelated Site {i}", location_type=site_type, parent=unrelated_region, status=active
        )
        for i in range(10)
    ]
    for i in range(N_UNRELATED_LOCATIONS - 11):
        Location.objects.create(
            name=f"Unrelated Building {i}",
            location_type=building_type,
            parent=unrelated_sites[i % len(unrelated_sites)],
            status=active,
        )

    manufacturer = Manufacturer.objects.create(name="Perf Manufacturer")
    device_type = DeviceType.objects.create(model="Perf Model", manufacturer=manufacturer)
    platform = Platform.objects.create(name="Perf IOS", network_driver="cisco_ios", napalm_driver="ios")
    roles = []
    for name in ("Firewall", "Switch"):
        role, _ = Role.objects.get_or_create(name=name)
        role.content_types.add(device_ct)
        roles.append(role)

    secrets_group = SecretsGroup.objects.create(name="Perf Secrets Group")
    for secret_type, suffix in (
        (SecretsGroupSecretTypeChoices.TYPE_USERNAME, "USERNAME"),
        (SecretsGroupSecretTypeChoices.TYPE_PASSWORD, "PASSWORD"),
        (SecretsGroupSecretTypeChoices.TYPE_SECRET, "SECRET"),
    ):
        secret = Secret.objects.create(
            name=f"Perf {suffix}",
            provider="environment-variable",
            parameters={"variable": "PERF_{{ obj.role.name | upper }}_" + suffix},
        )
        SecretsGroupAssociation.objects.create(
            secrets_group=secrets_group,
            secret=secret,
            access_type=SecretsGroupAccessTypeChoices.TYPE_GENERIC,
            secret_type=secret_type,
        )

    global_context = ConfigContext.objects.create(
        name="Perf Global",
        weight=100,
        data={
            "ntp": ["10.0.0.1", "10.0.0.2"],
            "nautobot_plugin_nornir": {
                "secret_access_type": "GENERIC",
                "connection_options": {"netmiko": {"extras": {"fast_cli": False}}},
            },
        },
    )
    firewall_context = ConfigContext.objects.create(
        name="Perf Firewall", weight=200, data={"zones": ["inside", "outside"]}
    )
    firewall_context.roles.set([roles[0]])
    assert global_context.pk and firewall_context.pk  # noqa: S101

    namespace = Namespace.objects.get(name="Global")
    Prefix.objects.create(prefix="10.250.0.0/16", namespace=namespace, status=active)

    devices = []
    for i in range(device_count):
        ip_address = IPAddress.objects.create(address=f"10.250.{i // 250}.{i % 250 + 1}/32", status=active)
        device = Device.objects.create(
            name=f"perf-device-{i:04d}",
            location=buildings[i % len(buildings)],
            device_type=device_type,
            platform=platform,
            role=roles[i % 2],
            status=active,
            secrets_group=secrets_group,
        )
        Device.objects.filter(pk=device.pk).update(primary_ip4=ip_address)
        devices.append(device)
    return devices


def _measure(queryset):
    """Load the inventory for ``queryset``. Return the inventory and the measurements."""
    returned_trees = []
    original_read_tree = nautobot_orm._read_locations_tree  # pylint: disable=protected-access

    def _recording_read_tree(*args, **kwargs):
        tree = original_read_tree(*args, **kwargs)
        returned_trees.append(tree)
        return tree

    # The inventory reads the credentials and connection options from PLUGIN_CFG when it loads.
    # Use a new copy for each load. The inventory load can change the connection_options dicts.
    with (
        mock.patch.dict(PLUGIN_CFG, deepcopy(TEST_PLUGIN_CFG)),
        mock.patch.object(nautobot_orm, "_read_locations_tree", _recording_read_tree),
    ):
        with CaptureQueriesContext(connection) as ctx:
            start = time.perf_counter()
            inventory = NautobotORMInventory(queryset=queryset, credentials_class=CREDENTIALS_CLASS).load()
            elapsed_ms = (time.perf_counter() - start) * 1000

    location_ids_loaded = set()
    for tree in returned_trees:
        location_ids_loaded.update(tree.keys())

    metrics = {
        "devices": len(inventory.hosts),
        "queries": len(ctx.captured_queries),
        "ms": elapsed_ms,
        "location_queries": sum(1 for q in ctx.captured_queries if LOCATION_FROM_RE.search(q["sql"])),
        "locations_loaded": len(location_ids_loaded),
        "location_ids_loaded": location_ids_loaded,
    }
    return inventory, metrics


def _report(rows):
    """Print a table of the measurements to stderr. The table shows in the test output."""
    lines = [
        "",
        "NautobotORMInventory.load() performance",
        f"{'devices':>8} {'queries':>8} {'q/device':>9} {'ms':>9} {'loc queries':>12} {'locs loaded':>12}",
    ]
    for row in rows:
        lines.append(
            f"{row['devices']:>8} {row['queries']:>8} {row['queries'] / row['devices']:>9.2f} "
            f"{row['ms']:>9.1f} {row['location_queries']:>12} {row['locations_loaded']:>12}"
        )
    print("\n".join(lines), file=sys.stderr)


@mock.patch.dict(os.environ, TEST_ENV)
class NautobotORMInventoryPerformanceTests(TestCase):
    """Measure the query count and the time of the inventory load."""

    @classmethod
    def setUpTestData(cls):
        cls.devices = _build_dataset(N_LARGE)
        cls.all_location_count = Location.objects.count()

    def _qs(self, count):
        return Device.objects.filter(name__in=[d.name for d in self.devices[:count]])

    def test_query_count_does_not_scale_with_devices(self):
        """An inventory that is 3 times larger must use almost the same number of queries."""
        self._qs(1).first()  # Fill the caches. Then the first measurement is correct.
        _, small = _measure(self._qs(N_SMALL))
        _, large = _measure(self._qs(N_LARGE))
        _report([small, large])
        print(f"  (total Location rows in DB: {self.all_location_count})", file=sys.stderr)

        self.assertEqual(small["devices"], N_SMALL)
        self.assertEqual(large["devices"], N_LARGE)
        self.assertLessEqual(
            large["queries"] - small["queries"],
            2,
            f"Query count grows with device count: {small['queries']} queries for {N_SMALL} devices vs "
            f"{large['queries']} for {N_LARGE}.",
        )

    def test_unrelated_locations_not_loaded(self):
        """The inventory must read only the device locations and their parent locations."""
        _, metrics = _measure(self._qs(N_SMALL))
        unrelated_ids = set(Location.objects.filter(name__startswith="Unrelated").values_list("id", flat=True))
        loaded_unrelated = metrics["location_ids_loaded"] & unrelated_ids
        self.assertEqual(len(loaded_unrelated), 0, f"{len(loaded_unrelated)} unrelated locations were loaded.")

    def test_hosts_share_inventory_objects(self):
        """All hosts must use the shared Defaults object and the Device objects from the queryset."""
        queryset = self._qs(N_SMALL)
        inventory, _ = _measure(queryset)
        for host in inventory.hosts.values():
            self.assertIs(host.defaults, inventory.defaults)
            self.assertIsInstance(host.data["obj"], Device)
            self.assertEqual(host.data["obj"].pk, host.data["id"])
            self.assertNotIn("sw-secret", json.dumps(host.data["config_context"]))
            self.assertNotIn("fw-secret", json.dumps(host.data["config_context"]))


@unittest.skipUnless(N_FLEET, "Fleet-scale test disabled with NORNIR_PERF_FLEET_DEVICES=0.")
@mock.patch.dict(os.environ, TEST_ENV)
class NautobotORMInventoryFleetScaleTests(TestCase):
    """Load the inventory for a usual customer fleet. The default is 1000 devices."""

    @classmethod
    def setUpTestData(cls):
        cls.devices = _build_dataset(N_FLEET)

    def test_fleet_query_count_is_constant(self):
        """A full fleet must use almost the same number of queries as one tenth of the fleet."""
        Device.objects.first()  # Fill the caches. Then the first measurement is correct.
        _, small = _measure(Device.objects.filter(name__in=[d.name for d in self.devices[:N_FLEET_SMALL]]))
        _, fleet = _measure(Device.objects.filter(name__startswith="perf-device-"))
        _report([small, fleet])

        self.assertEqual(small["devices"], N_FLEET_SMALL)
        self.assertEqual(fleet["devices"], N_FLEET)
        self.assertLessEqual(
            fleet["queries"] - small["queries"],
            2,
            f"Query count grows with device count: {small['queries']} queries for {N_FLEET_SMALL} devices vs "
            f"{fleet['queries']} for {N_FLEET}.",
        )
        self.assertLessEqual(fleet["queries"], MAX_FLEET_QUERIES)
