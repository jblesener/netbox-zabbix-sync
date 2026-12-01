"""Tests for the core sync module."""

import json
import unittest
from datetime import UTC, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import ClassVar
from unittest.mock import MagicMock, call, patch

from pynetbox import RequestError as NetboxRequestError
from requests.exceptions import ConnectionError as RequestsConnectionError
from zabbix_utils import APIRequestError

from netbox_zabbix_sync.modules.core import Sync, UnsyncedSummary, logger
from netbox_zabbix_sync.modules.device import CLEANUP_INSTANCE_TAG, CLEANUP_SOURCE_TAG
from netbox_zabbix_sync.modules.exceptions import SyncError
from tests.fakes import FakeNetBox, connect, netbox_mock, zabbix_host, zabbix_mock

SNMP_INTERFACE_TYPE = 2
AGENT_INTERFACE_TYPE = 1
VM_CONTEXT = {"zabbix": {"templates": ["TestTemplate"]}}


class MockListObject:
    def __repr__(self):
        return str(self.object)

    def serialize(self):
        ret = {k: getattr(self, k) for k in ["object_id", "object_type"]}
        return ret

    def __getattr__(self, k):
        return getattr(self.object, k)

    def __iter__(self):
        for i in ["object_id", "object_type", "object"]:
            cur_attr = getattr(self, i)
            if isinstance(cur_attr, MockRecord):
                cur_attr = dict(cur_attr)
            yield i, cur_attr


class MockRecord:
    def __init__(self, values, api, endpoint):
        self.has_details = False
        self._full_cache = []
        self._init_cache = []
        self.api = api
        self.default_ret = MockRecord

    def __iter__(self):
        for i in dict(self._init_cache):
            cur_attr = getattr(self, i)
            if isinstance(cur_attr, MockRecord):
                yield i, dict(cur_attr)
            elif isinstance(cur_attr, list) and all(
                isinstance(i, (MockRecord, MockListObject)) for i in cur_attr
            ):
                yield i, [dict(x) for x in cur_attr]
            else:
                yield i, cur_attr

    def __getitem__(self, k):
        return dict(self)[k]

    def __str__(self):
        return (
            getattr(self, "name", None)
            or getattr(self, "label", None)
            or getattr(self, "display", None)
            or ""
        )

    def __repr__(self):
        return str(self)

    def __getstate__(self):
        return self.__dict__

    def __setstate__(self, d):
        self.__dict__.update(d)

    def __key__(self):
        if hasattr(self, "id"):
            return ("mock", self.id)
        else:
            return "mock"

    def __hash__(self):
        return hash(self.__key__())

    def __eq__(self, other):
        if isinstance(other, MockRecord):
            return self.__key__() == other.__key__()
        return NotImplemented


class MockNetboxDevice(MockRecord):
    """Mock NetBox device object."""

    def __init__(
        self,
        device_id=1,
        name="test-device",
        status_label="Active",
        zabbix_hostid=None,
        config_context=None,
        site=None,
        primary_ip=None,
        oob_ip=None,
        virtual_chassis=None,
        device_type=None,
        tenant=None,
        device_role=None,
        role=None,
        platform=None,
        serial="",
        tags=None,
    ):
        super().__init__(values={}, api=None, endpoint=None)
        self.id = device_id
        self.name = name
        self.status = MagicMock()
        self.status.label = status_label
        self.status.value = status_label.lower()
        self.custom_fields = {
            "zabbix_hostid": zabbix_hostid,
            "zabbix_oob_hostid": None,
            "zabbix_template": "TestTemplate",
        }
        self.config_context = config_context or {}
        self.tenant = tenant
        self.platform = platform
        self.serial = serial
        self.asset_tag = None
        self.location = None
        self.rack = None
        self.position = None
        self.face = None
        self.latitude = None
        self.longitude = None
        self.parent_device = None
        self.airflow = None
        self.cluster = None
        self.vc_position = None
        self.vc_priority = None
        self.description = ""
        self.comments = ""
        self.tags = tags or []
        self.oob_ip = None

        # Setup site with proper structure
        if site is None:
            self.site = MagicMock()
            self.site.name = "TestSite"
            self.site.slug = "testsite"
        else:
            self.site = site

        # Setup primary IP with proper structure
        if primary_ip is None:
            self.primary_ip = MagicMock()
            self.primary_ip.address = "192.168.1.1/24"
        else:
            self.primary_ip = primary_ip

        if oob_ip is not None:
            self.oob_ip = oob_ip

        self.primary_ip4 = self.primary_ip
        self.primary_ip6 = None

        # Setup device type with proper structure
        if device_type is None:
            self.device_type = MagicMock()
            self.device_type.custom_fields = {"zabbix_template": "TestTemplate"}
            self.device_type.manufacturer = MagicMock()
            self.device_type.manufacturer.name = "TestManufacturer"
            self.device_type.display = "Test Device Type"
            self.device_type.model = "Test Model"
            self.device_type.slug = "test-model"
        else:
            self.device_type = device_type

        if device_role is None and role is None:
            # Create default role
            mock_role = MagicMock()
            mock_role.name = "Switch"
            mock_role.slug = "switch"
            self.device_role = mock_role  # NetBox 2/3
            self.role = mock_role  # NetBox 4+
        else:
            self.device_role = device_role or role
            self.role = role or device_role

        self.virtual_chassis = virtual_chassis
        self.save_error: BaseException | None = None

    def save(self) -> None:
        """Mock save method for NetBox device."""
        if self.save_error is not None:
            raise self.save_error


class MockNetboxVM(MockRecord):
    """Mock NetBox virtual machine object.

    Mirrors the real NetBox API response structure so the full VirtualMachine
    pipeline runs without mocking the class itself.
    """

    def __init__(
        self,
        vm_id=1,
        name="test-vm",
        status_label="Active",
        zabbix_hostid=None,
        config_context=None,
        site=None,
        primary_ip=None,
        role=None,
        cluster=None,
        tenant=None,
        platform=None,
        tags=None,
        custom_fields=None,
    ):
        super().__init__(values={}, api=None, endpoint=None)
        self.id = vm_id
        self.name = name
        self.status = MagicMock()
        self.status.label = status_label
        self.status.value = status_label.lower()
        self.custom_fields = (
            custom_fields
            if custom_fields is not None
            else {"zabbix_hostid": zabbix_hostid}
        )
        # Default config_context includes a template so the VM is not skipped
        self.config_context = (
            config_context
            if config_context is not None
            else {"zabbix": {"templates": ["TestTemplate"]}}
        )
        self.tenant = tenant
        self.platform = platform
        self.serial = ""
        self.description = ""
        self.comments = ""
        self.vcpus = None
        self.memory = None
        self.disk = None
        self.virtual_chassis = None
        self.tags = tags or []
        self.oob_ip = None

        # Setup site
        if site is None:
            self.site = MagicMock()
            self.site.name = "TestSite"
            self.site.slug = "testsite"
            self.site.region = None
            self.site.group = None
        else:
            self.site = site

        # Setup primary IP
        if primary_ip is None:
            self.primary_ip = MagicMock()
            self.primary_ip.address = "192.168.1.1/24"
        else:
            self.primary_ip = primary_ip
        self.primary_ip4 = self.primary_ip
        self.primary_ip6 = None

        # Setup role
        if role is None:
            mock_role = MagicMock()
            mock_role.name = "Switch"
            mock_role.slug = "switch"
            self.role = mock_role
        else:
            self.role = role

        # Setup cluster
        if cluster is None:
            mock_cluster = MagicMock()
            mock_cluster.name = "TestCluster"
            mock_cluster_type = MagicMock()
            mock_cluster_type.name = "TestClusterType"
            mock_cluster.type = mock_cluster_type
            self.cluster = mock_cluster
        else:
            self.cluster = cluster

    def save(self):
        """Mock save method."""


class MockNetboxCluster(MockRecord):
    """Mock a virtualization cluster used for NetApp ONTAP sync tests."""

    def __init__(
        self,
        cluster_id=1,
        name="test-ontap-cluster",
        cluster_type="NetApp ONTAP",
        primary_ip="192.168.1.10/24",
        zabbix_hostid=None,
        config_context=None,
    ):
        super().__init__(values={}, api=None, endpoint=None)
        self.id = cluster_id
        self.name = name
        self.type = MagicMock()
        self.type.name = cluster_type
        self.status = MagicMock()
        self.status.label = "Active"
        self.status.value = "active"
        self.custom_fields = {
            "primary_ip": primary_ip,
            "zabbix_hostid": zabbix_hostid,
        }
        self.config_context = config_context or {
            "zabbix": {"templates": ["TestTemplate"]}
        }
        self.tenant = None
        self.platform = None
        self.role = None
        self.comments = ""
        self.tags = []

    def save(self):
        """Mock save method."""


class MockNetboxTenant(MockRecord):
    """Mock NetBox Tenant object."""

    def __init__(
        self,
        tenant_id=1,
        name="test-subscription",
        zabbix_hostid=None,
        subscription_id="sub-123",
        azure_tenant_id="tenant-123",
        group=None,
        custom_fields=None,
        tags=None,
    ):
        super().__init__(values={}, api=None, endpoint=None)
        self.id = tenant_id
        self.name = name
        self.tags = tags or []
        self.group = group
        if self.group is None and azure_tenant_id is not None:
            self.group = MagicMock()
            self.group.name = "tenant-management-group"
            self.group.custom_fields = {"azure_tenant_id": azure_tenant_id}
        self.custom_fields = (
            custom_fields
            if custom_fields is not None
            else {
                "zabbix_hostid": zabbix_hostid,
                "azure_subscription_id": subscription_id,
            }
        )

    def save(self):
        """Mock save method."""


class TestNetboxTokenHandling(unittest.TestCase):
    """Test that sync properly handles NetBox token authentication."""

    def test_v1_token_with_netbox_45(self):
        """Test that v1 token with NetBox 4.5+ logs warning but returns True."""
        syncer = Sync()

        with self.assertLogs("NetBox-Zabbix-sync", level="WARNING") as log_context:
            result = syncer._validate_netbox_token("token123", "4.5")

        self.assertTrue(result)
        self.assertTrue(
            any("v1 token format" in record.message for record in log_context.records)
        )

    def test_v2_token_with_netbox_35(self):
        """Test that v2 token with NetBox < 4.5 logs error and returns False."""
        syncer = Sync()

        with self.assertLogs("NetBox-Zabbix-sync", level="ERROR") as log_context:
            result = syncer._validate_netbox_token("nbt_key123.token123", "3.5")

        self.assertFalse(result)
        self.assertTrue(
            any(
                "v2 token format with Netbox version lower than 4.5" in record.message
                for record in log_context.records
            )
        )

    def test_v2_token_with_netbox_45(self):
        """Test that v2 token with NetBox 4.5+ logs debug and returns True."""
        syncer = Sync()

        with self.assertLogs("NetBox-Zabbix-sync", level="DEBUG") as log_context:
            result = syncer._validate_netbox_token("nbt_key123.token123", "4.5")

        self.assertTrue(result)
        self.assertTrue(
            any("v2 token format" in record.message for record in log_context.records)
        )

    def test_v1_token_with_netbox_35(self):
        """Test that v1 token with NetBox < 4.5 logs debug and returns True."""
        syncer = Sync()

        with self.assertLogs("NetBox-Zabbix-sync", level="DEBUG") as log_context:
            result = syncer._validate_netbox_token("token123", "3.5")

        self.assertTrue(result)
        self.assertTrue(
            any("v1 token format" in record.message for record in log_context.records)
        )


class TestSyncNetboxConnection(unittest.TestCase):
    """Test NetBox connection handling in sync function."""

    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_error_on_netbox_connection_error(self, mock_api):
        """Test that sync returns False when NetBox connection fails."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        # Simulate connection error when accessing version
        type(mock_netbox).version = property(
            lambda self: (_ for _ in ()).throw(RequestsConnectionError())
        )

        syncer = Sync()
        result = syncer.connect(
            nb_host="http://netbox.local",
            nb_token="token",
            zbx_host="http://zabbix.local",
            zbx_user="user",
            zbx_pass="pass",
            zbx_token=None,
        )

        self.assertFalse(result)


class TestZabbixUserTokenConflict(unittest.TestCase):
    """Test that sync returns False when both ZABBIX_USER/PASS and ZABBIX_TOKEN are set."""

    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_error_on_user_token_conflict(self, mock_api):
        """Test that sync returns False when both user/pass and token are provided."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"

        syncer = Sync()
        result = syncer.connect(
            nb_host="http://netbox.local",
            nb_token="token",
            zbx_host="http://zabbix.local",
            zbx_user="user",
            zbx_pass="pass",
            zbx_token="token",  # Both token and user/pass provided
        )

        self.assertFalse(result)


class TestSyncZabbixConnection(unittest.TestCase):
    """Test Zabbix connection handling in sync function."""

    def _setup_netbox_mock(self, mock_api):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        return mock_netbox

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_exits_on_zabbix_api_error(self, mock_api, mock_zabbix_api):
        """Test that sync exits when Zabbix API authentication fails."""
        # Simulate Netbox API
        self._setup_netbox_mock(mock_api)
        # Simulate Zabbix API error
        mock_zabbix_api.return_value.check_auth.side_effect = APIRequestError(
            "Invalid credentials"
        )
        # Start syncer and set connection details
        syncer = Sync()
        result = syncer.connect(
            nb_host="http://netbox.local",
            nb_token="token",
            zbx_host="http://zabbix.local",
            zbx_user="user",
            zbx_pass="pass",
            zbx_token=None,
        )
        # Should return False due to Zabbix API error
        self.assertFalse(result)
        result = syncer.connect(
            "http://netbox.local",
            "token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        # Validate that result is False due to Zabbix API error
        self.assertFalse(result)


class TestSyncZabbixAuthentication(unittest.TestCase):
    """Test Zabbix authentication methods."""

    def _setup_netbox_mock(self, mock_api):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version="7.0"):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = []
        mock_zabbix.template.get.return_value = []
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        return mock_zabbix

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_uses_user_password_when_no_token(self, mock_api, mock_zabbix_api):
        """Test that sync uses user/password auth when no token is provided."""
        self._setup_netbox_mock(mock_api)

        syncer = Sync()
        syncer.connect(
            nb_host="http://netbox.local",
            nb_token="nb_token",
            zbx_host="http://zabbix.local",
            zbx_user="zbx_user",
            zbx_pass="zbx_pass",
        )

        # Verify ZabbixAPI was called with user/password and without token
        mock_zabbix_api.assert_called_once()
        call_kwargs = mock_zabbix_api.call_args.kwargs
        self.assertEqual(call_kwargs["user"], "zbx_user")
        self.assertEqual(call_kwargs["password"], "zbx_pass")
        self.assertNotIn("token", call_kwargs)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_uses_token_when_provided(self, mock_api, mock_zabbix_api):
        """Test that sync uses token auth when token is provided."""
        self._setup_netbox_mock(mock_api)
        self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            nb_host="http://netbox.local",
            nb_token="nb_token",
            zbx_host="http://zabbix.local",
            zbx_token="zbx_token",
        )

        # Verify ZabbixAPI was called with token and without user/password
        mock_zabbix_api.assert_called_once()
        call_kwargs = mock_zabbix_api.call_args.kwargs
        self.assertEqual(call_kwargs["token"], "zbx_token")
        self.assertNotIn("user", call_kwargs)
        self.assertNotIn("password", call_kwargs)


class TestSyncDeviceProcessing(unittest.TestCase):
    """Test device processing in sync function."""

    def test_site_details_are_extended_unconditionally(self):
        """All processed sites are hydrated regardless of mapping configuration."""
        site = SimpleNamespace(full_details=MagicMock())
        netbox_object = SimpleNamespace(site=site)
        host = SimpleNamespace(name="device1", config={})

        Sync()._extend_site_properties(host, netbox_object)

        site.full_details.assert_called_once_with()

    def test_owner_details_are_extended_for_nested_group_tag_maps(self):
        """Owner group mappings need data omitted from nested owner records."""
        owner = SimpleNamespace(has_details=False, full_details=MagicMock())
        netbox_object = SimpleNamespace(owner=owner)
        host = MagicMock()
        host.name = "device1"
        host.config = {
            "inventory_sync": False,
            "usermacro_sync": False,
            "tag_sync": True,
        }
        host._tag_map.return_value = {"owner/group/name": "owner_group"}

        Sync()._extend_owner_properties(host, netbox_object)

        owner.full_details.assert_called_once_with()

    def test_owner_details_are_not_extended_for_owner_name_only(self):
        """The brief owner record is sufficient for its name."""
        owner = SimpleNamespace(has_details=False, full_details=MagicMock())
        netbox_object = SimpleNamespace(owner=owner)
        host = MagicMock()
        host.name = "device1"
        host.config = {
            "inventory_sync": False,
            "usermacro_sync": False,
            "tag_sync": True,
        }
        host._tag_map.return_value = {"owner/name": "owner"}

        Sync()._extend_owner_properties(host, netbox_object)

        owner.full_details.assert_not_called()

    def _setup_netbox_mock(self, mock_api, devices=None, vms=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = devices or []
        mock_netbox.virtualization.virtual_machines.filter.return_value = vms or []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version="6.0"):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = [{"groupid": "1", "name": "TestGroup"}]
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        return mock_zabbix

    @patch("netbox_zabbix_sync.modules.core.PhysicalDevice")
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_processes_devices_from_netbox(
        self, mock_api, mock_zabbix_api, mock_physical_device
    ):
        """Test that sync creates PhysicalDevice instances for NetBox devices."""
        device1 = MockNetboxDevice(device_id=1, name="device1")
        device2 = MockNetboxDevice(device_id=2, name="device2")

        self._setup_netbox_mock(mock_api, devices=[device1, device2])
        self._setup_zabbix_mock(mock_zabbix_api)

        # Mock PhysicalDevice to have no template (skip further processing)
        mock_device_instance = MagicMock()
        mock_device_instance.zbx_template_names = []
        mock_physical_device.return_value = mock_device_instance

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify PhysicalDevice was instantiated for each device
        self.assertEqual(mock_physical_device.call_count, 2)

    @patch("netbox_zabbix_sync.modules.core.VirtualMachine")
    @patch("netbox_zabbix_sync.modules.core.PhysicalDevice")
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_processes_vms_when_enabled(
        self, mock_api, mock_zabbix_api, mock_physical_device, mock_virtual_machine
    ):
        """Test that sync processes VMs when sync_vms is enabled."""
        vm1 = MockNetboxVM(vm_id=1, name="vm1")
        vm2 = MockNetboxVM(vm_id=2, name="vm2")

        self._setup_netbox_mock(mock_api, vms=[vm1, vm2])
        self._setup_zabbix_mock(mock_zabbix_api)

        # Mock VM to have no template (skip further processing)
        mock_vm_instance = MagicMock()
        mock_vm_instance.zbx_template_names = []
        mock_virtual_machine.return_value = mock_vm_instance

        syncer = Sync({"sync_vms": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify VirtualMachine was instantiated for each VM
        self.assertEqual(mock_virtual_machine.call_count, 2)

    @patch("netbox_zabbix_sync.modules.core.VirtualMachine")
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_skips_vms_when_disabled(
        self, mock_api, mock_zabbix_api, mock_virtual_machine
    ):
        """Test that sync does NOT process VMs when sync_vms is disabled."""
        vm1 = MockNetboxVM(vm_id=1, name="vm1")

        self._setup_netbox_mock(mock_api, vms=[vm1])
        self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify VirtualMachine was never called
        mock_virtual_machine.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.VirtualMachine")
    @patch("netbox_zabbix_sync.modules.core.PhysicalDevice")
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_disabling_devices_keeps_vm_sync_enabled(
        self, mock_api, mock_zabbix_api, mock_physical_device, mock_virtual_machine
    ):
        """Disabling physical devices must not disable independent VM sync."""
        vm = MockNetboxVM(vm_id=1, name="vm1")
        mock_netbox = self._setup_netbox_mock(mock_api, vms=[vm])
        self._setup_zabbix_mock(mock_zabbix_api)
        mock_virtual_machine.return_value.zbx_template_names = []

        syncer = Sync({"sync_devices": False, "sync_vms": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_netbox.dcim.devices.filter.assert_not_called()
        mock_physical_device.assert_not_called()
        mock_virtual_machine.assert_called_once()


class TestSyncAzureSubscriptions(unittest.TestCase):
    """Test Azure subscription processing from NetBox Tenants."""

    def _setup_netbox_mock(self, mock_api, tenants=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        mock_netbox.tenancy.tenants.filter.return_value = tenants or []
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version="7.0"):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = []
        mock_zabbix.hostgroup.create.side_effect = [
            {"groupids": ["10"]},
            {"groupids": ["11"]},
        ]
        mock_zabbix.template.get.return_value = [
            {"templateid": "20", "name": "Azure by HTTP"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        mock_zabbix.host.get.return_value = []
        mock_zabbix.host.create.return_value = {"hostids": ["30"]}
        return mock_zabbix

    def _sync_config(self, **overrides):
        config = {
            "sync_azure_subscriptions": True,
            "azure_app_id_vault": "secret/azure:app_id",
            "azure_password_vault": "secret/azure:password",
        }
        config.update(overrides)
        return config

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_azure_subscriptions_disabled_does_not_query_tenants(
        self, mock_api, mock_zabbix_api
    ):
        """Tenants are not queried unless Azure subscription sync is enabled."""
        mock_netbox = self._setup_netbox_mock(mock_api)
        self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_netbox.tenancy.tenants.filter.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_azure_subscription_creates_zabbix_host(
        self, mock_api, mock_zabbix_api
    ):
        """A tagged Tenant creates an Azure by HTTP Zabbix host."""
        tenant = MockNetboxTenant(name="prod-subscription")
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(
            self._sync_config(
                cleanup_deleted_hosts=True,
                cleanup_instance_id="deployment-a",
            )
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["host"], "prod-subscription")
        self.assertEqual(create_kwargs["interfaces"], [])
        self.assertEqual(create_kwargs["groups"], [{"groupid": "10"}])
        self.assertEqual(create_kwargs["templates"], [{"templateid": "20"}])
        self.assertEqual(
            create_kwargs["tags"],
            [
                {
                    "tag": CLEANUP_INSTANCE_TAG,
                    "value": "deployment-a",
                },
                {
                    "tag": CLEANUP_SOURCE_TAG,
                    "value": f"azure-subscription:{tenant.id}",
                },
            ],
        )
        self.assertEqual(
            create_kwargs["macros"],
            [
                {
                    "macro": "{$AZURE.APP.ID}",
                    "value": "secret/azure:app_id",
                    "type": "2",
                    "description": "",
                },
                {
                    "macro": "{$AZURE.PASSWORD}",
                    "value": "secret/azure:password",
                    "type": "2",
                    "description": "",
                },
                {
                    "macro": "{$AZURE.SUBSCRIPTION.ID}",
                    "value": "sub-123",
                    "type": "0",
                    "description": "",
                },
                {
                    "macro": "{$AZURE.TENANT.ID}",
                    "value": "tenant-123",
                    "type": "0",
                    "description": "",
                },
            ],
        )
        self.assertEqual(tenant.custom_fields["zabbix_hostid"], 30)
        mock_zabbix.hostgroup.create.assert_any_call(name="Azure/Subscriptions")
        mock_zabbix.hostgroup.create.assert_any_call(name="Azure")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_existing_linked_azure_host_gets_cleanup_ownership_tags(
        self, mock_api, mock_zabbix_api
    ):
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "10", "name": "Azure/Subscriptions"}
        ]
        mock_zabbix.host.get.return_value = [
            {
                "hostid": "42",
                "host": "test-subscription",
                "name": "test-subscription",
                "parentTemplates": [{"templateid": "20"}],
                "hostgroups": [{"groupid": "10"}],
                "groups": [{"groupid": "10"}],
                "interfaces": [],
                "macros": [],
                "tags": [],
            }
        ]

        syncer = Sync(
            self._sync_config(
                cleanup_deleted_hosts=True,
                cleanup_instance_id="deployment-a",
            )
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_any_call(
            hostid=42,
            tags=[
                {
                    "tag": CLEANUP_INSTANCE_TAG,
                    "value": "deployment-a",
                },
                {
                    "tag": CLEANUP_SOURCE_TAG,
                    "value": "azure-subscription:1",
                },
            ],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_azure_subscription_updates_existing_macros(
        self, mock_api, mock_zabbix_api
    ):
        """A Tenant with a stored host ID reconciles the existing host."""
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "10", "name": "Azure/Subscriptions"}
        ]
        mock_zabbix.host.get.return_value = [
            {
                "hostid": "42",
                "host": "test-subscription",
                "name": "test-subscription",
                "parentTemplates": [{"templateid": "20"}],
                "hostgroups": [{"groupid": "10"}],
                "groups": [{"groupid": "10"}],
                "interfaces": [],
                "macros": [],
            }
        ]

        syncer = Sync(self._sync_config())
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_called_once()
        update_kwargs = mock_zabbix.host.update.call_args.kwargs
        self.assertEqual(update_kwargs["hostid"], 42)
        self.assertEqual(
            [macro["macro"] for macro in update_kwargs["macros"]],
            [
                "{$AZURE.APP.ID}",
                "{$AZURE.PASSWORD}",
                "{$AZURE.SUBSCRIPTION.ID}",
                "{$AZURE.TENANT.ID}",
            ],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_missing_azure_host_id_is_cleared_and_recreated(
        self, mock_api, mock_zabbix_api
    ):
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        with patch.object(tenant, "save") as save:
            syncer = Sync(self._sync_config(clear_stale_zabbix_hostids=True))
            syncer.connect(
                "http://netbox.local",
                "nb_token",
                "http://zabbix.local",
                "user",
                "pass",
                None,
            )
            syncer.start()

        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(tenant.custom_fields["zabbix_hostid"], 30)
        self.assertEqual(save.call_count, 2)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_azure_lookup_error_preserves_host_id(self, mock_api, mock_zabbix_api):
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = APIRequestError("temporary outage")

        syncer = Sync(self._sync_config(clear_stale_zabbix_hostids=True))
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        self.assertEqual(tenant.custom_fields["zabbix_hostid"], 42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_invalid_azure_host_lookup_preserves_host_id(
        self, mock_api, mock_zabbix_api
    ):
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = None

        syncer = Sync(self._sync_config(clear_stale_zabbix_hostids=True))
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        self.assertEqual(tenant.custom_fields["zabbix_hostid"], 42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_stale_azure_host_id_can_adopt_replacement_in_same_run(
        self, mock_api, mock_zabbix_api
    ):
        tenant = MockNetboxTenant(zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        replacement_host = {
            "hostid": "88",
            "host": tenant.name,
            "name": tenant.name,
            "parentTemplates": [{"templateid": "20"}],
            "hostgroups": [{"groupid": "10"}],
            "groups": [{"groupid": "10"}],
            "interfaces": [],
            "macros": [],
        }

        def host_get(**kwargs):
            host_filter = kwargs.get("filter", {})
            if host_filter == {"hostid": 42}:
                return []
            if host_filter == {"hostid": 88}:
                return [replacement_host]
            if host_filter in ({"host": tenant.name}, {"name": tenant.name}):
                return [{"hostid": "88", "host": tenant.name, "name": tenant.name}]
            return []

        mock_zabbix.host.get.side_effect = host_get

        with patch.object(tenant, "save") as save:
            syncer = Sync(self._sync_config(clear_stale_zabbix_hostids=True))
            syncer.connect(
                "http://netbox.local",
                "nb_token",
                "http://zabbix.local",
                "user",
                "pass",
                None,
            )
            syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.delete.assert_not_called()
        self.assertEqual(tenant.custom_fields["zabbix_hostid"], 88)
        self.assertEqual(save.call_count, 2)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_azure_subscription_skips_missing_required_data(
        self, mock_api, mock_zabbix_api
    ):
        """A Tenant missing required Azure data is skipped."""
        tenant = MockNetboxTenant(subscription_id=None, azure_tenant_id=None)
        self._setup_netbox_mock(mock_api, tenants=[tenant])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(self._sync_config(azure_password_vault=""))
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        self.assertIsNone(tenant.custom_fields["zabbix_hostid"])


class TestSyncZabbixVersionHandling(unittest.TestCase):
    """Test Zabbix version-specific handling."""

    def _setup_netbox_mock(self, mock_api):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        return mock_netbox

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_uses_host_proxy_name_for_zabbix_6(self, mock_api, mock_zabbix_api):
        """Test that sync uses 'host' as proxy name field for Zabbix 6."""
        self._setup_netbox_mock(mock_api)

        mock_zabbix = zabbix_mock(mock_zabbix_api, version="6.0.0")
        mock_zabbix.proxy.get.return_value = [{"proxyid": "1", "host": "proxy1"}]

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify proxy.get was called with 'host' field
        mock_zabbix.proxy.get.assert_called_with(output=["proxyid", "host"])

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_uses_name_proxy_field_for_zabbix_7(self, mock_api, mock_zabbix_api):
        """Test that sync uses 'name' as proxy name field for Zabbix 7."""
        self._setup_netbox_mock(mock_api)

        mock_zabbix = zabbix_mock(mock_zabbix_api, version="7.0.0")
        mock_zabbix.proxy.get.return_value = [{"proxyid": "1", "name": "proxy1"}]
        mock_zabbix.proxygroup.get.return_value = []

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify proxy.get was called with 'name' field
        mock_zabbix.proxy.get.assert_called_with(output=["proxyid", "name"])

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_fetches_proxygroups_for_zabbix_7(self, mock_api, mock_zabbix_api):
        """Test that sync fetches proxy groups for Zabbix 7."""
        self._setup_netbox_mock(mock_api)

        mock_zabbix = zabbix_mock(mock_zabbix_api, version="7.0.0")

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify proxygroup.get was called for Zabbix 7
        mock_zabbix.proxygroup.get.assert_called_once()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_skips_proxygroups_for_zabbix_6(self, mock_api, mock_zabbix_api):
        """Test that sync does NOT fetch proxy groups for Zabbix 6."""
        self._setup_netbox_mock(mock_api)

        mock_zabbix = zabbix_mock(mock_zabbix_api, version="6.0.0")

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify proxygroup.get was NOT called for Zabbix 6
        mock_zabbix.proxygroup.get.assert_not_called()


class TestSyncProxyNameSanitization(unittest.TestCase):
    """Test proxy name field sanitization for Zabbix 6."""

    def _setup_netbox_mock(self, mock_api):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        return mock_netbox

    @patch("netbox_zabbix_sync.modules.core.proxy_prepper")
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_renames_host_to_name_for_zabbix_6_proxies(
        self, mock_api, mock_zabbix_api, mock_proxy_prepper
    ):
        """Test that for Zabbix 6, proxy 'host' field is renamed to 'name'."""
        self._setup_netbox_mock(mock_api)

        mock_zabbix = zabbix_mock(mock_zabbix_api, version="6.0.0")
        # Zabbix 6 returns 'host' field
        mock_zabbix.proxy.get.return_value = [
            {"proxyid": "1", "host": "proxy1"},
            {"proxyid": "2", "host": "proxy2"},
        ]
        mock_proxy_prepper.return_value = []

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify proxy_prepper was called with sanitized proxy list
        call_args = mock_proxy_prepper.call_args[0]
        proxies = call_args[0]
        # Check that 'host' was renamed to 'name'
        for proxy in proxies:
            self.assertIn("name", proxy)
            self.assertNotIn("host", proxy)


class TestDeviceHandeling(unittest.TestCase):
    def setUp(self):
        self.netbox = FakeNetBox()

    """
    Tests several devices which can be synced to Zabbix.
    This class contains a lot of data in order to validate proper handling of different device types and configurations.
    """

    def _setup_netbox_mock(self, mock_api):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version=7.0):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = [{"groupid": "1", "name": "TestGroup"}]
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        # Mock host.get to return empty (host doesn't exist yet)
        mock_zabbix.host.get.return_value = []
        # Mock host.create to return success
        mock_zabbix.host.create.return_value = {"hostids": ["1"]}
        return mock_zabbix

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_cluster_where_device_is_primary(self, mock_api, mock_zabbix_api):
        """Test that sync properly handles a device that is the primary in a virtual chassis."""
        # Create a device that is part of a virtual chassis and is the primary
        # Setup virtual chassis mock
        vc_master = MagicMock()
        vc_master.id = 1  # Same as device ID - device is primary

        virtual_chassis = MagicMock()
        virtual_chassis.master = vc_master
        virtual_chassis.name = "SW01"

        device = MockNetboxDevice(
            device_id=1,
            name="SW01N0",
            virtual_chassis=virtual_chassis,
        )
        device.custom_fields["management_domain"] = "example.com"

        # Setup NetBox mock with a site for hostgroup
        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        # Create a mock site for hostgroup generation
        mock_site = MagicMock()
        mock_site.name = "TestSite"
        device.site = mock_site

        # Setup Zabbix mock
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        # Run the sync with clustering enabled
        syncer = Sync({"clustering": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify the cluster host name is qualified rather than using its member name.
        mock_zabbix.host.create.assert_called_once()
        create_call_kwargs = mock_zabbix.host.create.call_args.kwargs

        self.assertEqual(create_call_kwargs["host"], "SW01.example.com")
        self.assertEqual(device.name, "SW01N0")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_cluster_failover_keeps_existing_host(self, mock_api, mock_zabbix_api):
        """After a failover the new primary takes over the Zabbix host of the former primary."""
        virtual_chassis = self.netbox.virtual_chassis("SW01", master=2)
        new_primary = self.netbox.device(
            "SW01N1", id=2, virtual_chassis=virtual_chassis
        )
        former_primary = self.netbox.device(
            "SW01N0",
            id=1,
            custom_fields={"zabbix_hostid": 42},
            virtual_chassis=virtual_chassis,
        )

        mock_netbox = netbox_mock(mock_api, self.netbox)
        mock_netbox.dcim.devices.filter.side_effect = lambda **kwargs: (
            [new_primary, former_primary]
            if "virtual_chassis_id" in kwargs
            else [new_primary]
        )
        mock_zabbix = zabbix_mock(mock_zabbix_api)

        syncer = Sync({"clustering": True})
        connect(syncer)
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        # The ID is moved in NetBox, not just on the local objects
        self.assertEqual(
            self.netbox.patches,
            [
                (new_primary.url, {"custom_fields": {"zabbix_hostid": 42}}),
                (former_primary.url, {"custom_fields": {"zabbix_hostid": None}}),
            ],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_sync_cluster_where_device_is_not_primary(self, mock_api, mock_zabbix_api):
        """Test that a non-primary cluster member is skipped and not created in Zabbix."""
        # vc_master.id (2) differs from device.id (1) → device is secondary
        vc_master = MagicMock()
        vc_master.id = 2  # Different from device ID → device is NOT primary

        virtual_chassis = MagicMock()
        virtual_chassis.master = vc_master
        virtual_chassis.name = "SW01"

        device = MockNetboxDevice(
            device_id=1,
            name="SW01N1",
            virtual_chassis=virtual_chassis,
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_site = MagicMock()
        mock_site.name = "TestSite"
        device.site = mock_site

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync({"clustering": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Secondary cluster member must be skipped — no host should be created
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_removal_state_secondary_cluster_member_is_not_deleted(
        self, mock_api, mock_zabbix_api
    ):
        """A secondary member's Zabbix ID can belong to the cluster host, so it is kept."""
        virtual_chassis = self.netbox.virtual_chassis("SW01", master=2)
        device = self.netbox.device(
            "SW01N0",
            id=1,
            status="Decommissioning",
            custom_fields={"zabbix_hostid": 42},
            virtual_chassis=virtual_chassis,
        )
        netbox_mock(mock_api, self.netbox, devices=[device])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync({"clustering": True})
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_removal_state_primary_cluster_member_is_deleted(
        self, mock_api, mock_zabbix_api
    ):
        """The primary member in a removal state is still deleted."""
        virtual_chassis = self.netbox.virtual_chassis("SW01", master=1)
        device = self.netbox.device(
            "SW01N0",
            id=1,
            status="Decommissioning",
            custom_fields={"zabbix_hostid": 42},
            virtual_chassis=virtual_chassis,
        )
        netbox_mock(mock_api, self.netbox, devices=[device])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync({"clustering": True})
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_called_once_with(42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_templates_from_config_context(self, mock_api, mock_zabbix_api):
        """Test that templates_config_context=True uses the config context template."""
        device = MockNetboxDevice(
            device_id=1,
            name="Router01",
            config_context={
                "zabbix": {
                    "templates": ["ContextTemplate"],
                }
            },
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        # Both templates exist in Zabbix
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"},
            {"templateid": "2", "name": "ContextTemplate"},
        ]

        syncer = Sync({"templates_config_context": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Verify host was created with the config context template, not the custom field one
        mock_zabbix.host.create.assert_called_once()
        create_call_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_call_kwargs["templates"], [{"templateid": "2"}])

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_templates_config_context_overrule(self, mock_api, mock_zabbix_api):
        """Test that templates_config_context_overrule=True prefers config context over custom field.

        The device has:
          - Custom field template (device type): "TestTemplate"
          - Config context template (device):    "ContextTemplate"

        With overrule enabled the config context should win and the host should
        be created with "ContextTemplate" only.
        """
        device = MockNetboxDevice(
            device_id=1,
            name="Router01",
            config_context={
                "zabbix": {
                    "templates": ["ContextTemplate"],
                }
            },
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        # Both templates exist in Zabbix
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"},
            {"templateid": "2", "name": "ContextTemplate"},
        ]

        syncer = Sync({"templates_config_context_overrule": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        # Config context overrides the custom field - only "ContextTemplate" should be used
        mock_zabbix.host.create.assert_called_once()
        create_call_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_call_kwargs["templates"], [{"templateid": "2"}])
        # Verify the custom field template was NOT used
        self.assertNotIn({"templateid": "1"}, create_call_kwargs["templates"])

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_config_context_oob_creates_primary_and_oob(
        self, mock_api, mock_zabbix_api
    ):
        """Same-host OOB and split-host OOB remain distinct when both are enabled."""
        oob_ip = MagicMock()
        oob_ip.address = "10.0.0.10/24"
        device = MockNetboxDevice(
            device_id=1,
            name="vmhost1",
            oob_ip=oob_ip,
            config_context={
                "zabbix": {
                    "templates": ["PrimaryTemplate"],
                    "interface_type": 1,
                    "oob_interface_type": 4,
                    "oob": {
                        "name_prefix": "drac-",
                        "templates": ["OobTemplate"],
                        "interface_type": 2,
                        "snmp": {"version": 2, "community": "public"},
                        "additional_interfaces": [{"interface_type": 1}],
                    },
                }
            },
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "PrimaryTemplate"},
            {"templateid": "2", "name": "OobTemplate"},
        ]

        syncer = Sync(config={"oob_sync": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(mock_zabbix.host.create.call_count, 2)
        create_calls = mock_zabbix.host.create.call_args_list
        self.assertEqual(create_calls[0].kwargs["host"], "vmhost1")
        self.assertEqual(create_calls[0].kwargs["interfaces"][0]["ip"], "192.168.1.1")
        self.assertEqual(create_calls[0].kwargs["templates"], [{"templateid": "1"}])
        self.assertEqual(create_calls[0].kwargs["interfaces"][0]["type"], 1)
        self.assertEqual(
            {interface["type"] for interface in create_calls[0].kwargs["interfaces"]},
            {1, 4},
        )
        self.assertEqual(
            {interface["ip"] for interface in create_calls[0].kwargs["interfaces"]},
            {"192.168.1.1", "10.0.0.10"},
        )
        self.assertEqual(create_calls[1].kwargs["host"], "drac-vmhost1")
        self.assertEqual(create_calls[1].kwargs["interfaces"][0]["ip"], "10.0.0.10")
        self.assertEqual(create_calls[1].kwargs["templates"], [{"templateid": "2"}])
        self.assertEqual(create_calls[1].kwargs["interfaces"][0]["type"], 2)
        self.assertEqual(
            create_calls[1].kwargs["interfaces"][0]["details"]["community"], "public"
        )
        self.assertEqual(len(create_calls[1].kwargs["interfaces"]), 2)
        self.assertEqual(create_calls[1].kwargs["interfaces"][1]["type"], 1)
        self.assertEqual(create_calls[1].kwargs["interfaces"][1]["ip"], "10.0.0.10")
        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)
        self.assertEqual(device.custom_fields["zabbix_oob_hostid"], 1)

    def test_jinja_config_context_is_rendered_in_split_oob_scope(self):
        """Rendering the primary context leaves split OOB values independent."""
        oob_ip = MagicMock()
        oob_ip.address = "10.0.0.10/24"
        device = MockNetboxDevice(
            device_id=1,
            name="vmhost1",
            oob_ip=oob_ip,
            config_context={
                "zabbix": {
                    "usermacros": {"{$PRIMARY}": "primary"},
                    "oob": {
                        "name_prefix": "mgmt-",
                        "usermacros": {"{$OOB}": "{{ data.name }}"},
                    },
                }
            },
        )
        syncer = Sync(config={"render_config_context": True}, logger=MagicMock())
        imports = syncer._get_device_imports(device, UnsyncedSummary())
        split_import = imports[1][0]
        primary_host = SimpleNamespace(
            name=device.name, config_context=device.config_context
        )

        self.assertTrue(syncer._render_config_context(primary_host, device))
        self.assertEqual(
            split_import.config_context["zabbix"]["usermacros"]["{$OOB}"],
            "{{ data.name }}",
        )

        split_host = SimpleNamespace(
            name=split_import.name, config_context=split_import.config_context
        )
        self.assertTrue(syncer._render_config_context(split_host, split_import))
        self.assertEqual(
            split_host.config_context["zabbix"]["usermacros"],
            {"{$OOB}": "mgmt-vmhost1"},
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_config_context_oob_skip_missing_oob_ip(self, mock_api, mock_zabbix_api):
        """A missing oob_ip skips only the OOB import."""
        device = MockNetboxDevice(
            device_id=1,
            name="Router01",
            config_context={
                "zabbix": {
                    "templates": ["PrimaryTemplate"],
                    "oob": {"templates": ["OobTemplate"]},
                }
            },
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "PrimaryTemplate"},
            {"templateid": "2", "name": "OobTemplate"},
        ]

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(mock_zabbix.host.create.call_args.kwargs["host"], "Router01")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_config_context_oob_default_suffix(self, mock_api, mock_zabbix_api):
        """An OOB import defaults to a -oob hostname suffix."""
        oob_ip = MagicMock()
        oob_ip.address = "10.0.0.10/24"
        device = MockNetboxDevice(
            device_id=1,
            name="Router01",
            oob_ip=oob_ip,
            config_context={
                "zabbix": {
                    "templates": ["PrimaryTemplate"],
                    "oob": {"templates": ["OobTemplate"]},
                }
            },
        )

        mock_netbox = self._setup_netbox_mock(mock_api)
        mock_netbox.dcim.devices.filter.return_value = [device]

        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "PrimaryTemplate"},
            {"templateid": "2", "name": "OobTemplate"},
        ]

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(mock_zabbix.host.create.call_count, 2)
        self.assertEqual(
            mock_zabbix.host.create.call_args_list[1].kwargs["host"], "Router01-oob"
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_device_oob_ip_only(self, mock_api, mock_zabbix_api):
        """Test that an device without a primary IP address is still created with its oob IP address."""
        oob = self.netbox.ip_address("172.17.1.1/24")

        device = self.netbox.device(id=1, name="Router01", primary_ip=None, oob_ip=oob)

        netbox_mock(mock_api, self.netbox, devices=[device])

        mock_zabbix = zabbix_mock(mock_zabbix_api)

        syncer = Sync({"oob_sync": True})
        connect(syncer)
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_call_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(
            create_call_kwargs["interfaces"][0],
            {
                "details": {
                    "bulk": "1",
                    "community": "{$SNMP_COMMUNITY}",
                    "version": "2",
                },
                "dns": "",
                "ip": "172.17.1.1",
                "main": "1",
                "port": "161",
                "type": "2",
                "useip": "1",
            },
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_device_dns_name_only(self, mock_api, mock_zabbix_api):
        """Test that an device without a primary IP address is still created with its oob IP address."""
        ip_address = self.netbox.ip_address("", dns_name="router01.example.com")

        device = self.netbox.device(id=1, name="Router01", primary_ip=ip_address)

        netbox_mock(mock_api, self.netbox, devices=[device])

        mock_zabbix = zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        connect(syncer)
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_call_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(
            create_call_kwargs["interfaces"][0],
            {
                "details": {
                    "bulk": "1",
                    "community": "{$SNMP_COMMUNITY}",
                    "version": "2",
                },
                "dns": "router01.example.com",
                "ip": "",
                "main": "1",
                "port": "161",
                "type": "2",
                "useip": "0",
            },
        )


class TestDeviceStatusHandling(unittest.TestCase):
    def setUp(self):
        self.netbox = FakeNetBox()

    """
    Tests device status handling during NetBox to Zabbix synchronization.

    Validates the correct sync behavior for various combinations of NetBox device
    status, Zabbix host state, and the 'zabbix_device_removal' / 'zabbix_device_disable'
    configuration settings.

    Scenarios:
      1. Active, not in Zabbix          → created enabled
      2. Active, already in Zabbix      → consistency check passes, no update
      3. Staged, not in Zabbix          → created disabled
      4. Staged, already in Zabbix      → consistency check passes, no update
      5. Decommissioning, not in Zabbix → skipped entirely
      6. Decommissioning, in Zabbix     → host deleted from Zabbix (cleanup)
      7. Active, in Zabbix but disabled → host re-enabled via consistency check
      8. Failed, in Zabbix but enabled  → host disabled via consistency check
    """

    # Hostgroup produced by the default "site/manufacturer/role" format
    # for the default MockNetboxDevice attributes.
    EXPECTED_HOSTGROUP = "TestSite/TestManufacturer/Switch"

    def _setup_netbox_mock(self, mock_api, devices=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = devices or []
        mock_netbox.virtualization.virtual_machines.filter.return_value = []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version=7.0):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "1", "name": self.EXPECTED_HOSTGROUP}
        ]
        mock_zabbix.hostgroup.create.return_value = {"groupids": ["2"]}
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        mock_zabbix.host.get.return_value = []
        mock_zabbix.host.create.return_value = {"hostids": ["1"]}
        mock_zabbix.host.update.return_value = {"hostids": ["42"]}
        mock_zabbix.host.delete.return_value = [42]
        return mock_zabbix

    def _make_zabbix_host(self, hostname="test-device", status="0"):
        """Build a minimal but complete Zabbix host response for consistency_check."""
        return [
            {
                "hostid": "42",
                "host": hostname,
                "name": hostname,
                "parentTemplates": [{"templateid": "1"}],
                "hostgroups": [{"groupid": "1"}],
                "groups": [{"groupid": "1"}],
                "status": status,
                "interfaces": [
                    {
                        "interfaceid": "1",
                        "main": "1",
                        "useip": "1",
                        "dns": "",
                        "ip": "192.168.1.1",
                        "type": "2",
                        "port": "161",
                        "details": {
                            "version": "2",
                            "community": "{$SNMP_COMMUNITY}",
                            "bulk": "1",
                        },
                    }
                ],
                "inventory_mode": "-1",
                "inventory": {},
                "macros": [],
                "tags": [],
                "proxy_hostid": "0",
                "proxyid": "0",
                "proxy_groupid": "0",
            }
        ]

    # ------------------------------------------------------------------
    # Scenario 1: Active device, not yet in Zabbix → created enabled (status=0)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_device_not_in_zabbix_is_created(self, mock_api, mock_zabbix_api):
        """Active device not yet synced to Zabbix should be created with status enabled (0)."""
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=None
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["host"], "test-device")
        self.assertEqual(create_kwargs["status"], 0)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_host_id_save_failure_is_reported_without_aborting_sync(
        self, mock_api, mock_zabbix_api
    ):
        """A successful Zabbix create with failed NetBox write-back stays reportable."""
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=None
        )
        response = MagicMock()
        response.status_code = 400
        response.reason = "Bad Request"
        response.json.return_value = {"custom_fields": ["Invalid host ID."]}
        response.request.body = b'{"custom_fields":{"zabbix_hostid":1}}'
        response.url = "http://netbox.local/api/dcim/devices/1/"
        response.text = str(response.json.return_value)
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        with patch.object(device, "save", side_effect=NetboxRequestError(response)):
            syncer.start()

        mock_zabbix.host.create.assert_called_once()
        self.assertIsNone(device.custom_fields["zabbix_hostid"])
        summary = syncer.last_unsynced_summary
        assert summary is not None
        self.assertEqual(
            summary.failures["external NetBox or Zabbix sync error"],
            ["Device test-device"],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_device_creation_includes_additional_interface(
        self, mock_api, mock_zabbix_api
    ):
        """A primary SNMP interface and configured agent addition are both created."""
        device = MockNetboxDevice(
            name="linux-host",
            status_label="Active",
            zabbix_hostid=None,
            config_context={
                "zabbix": {
                    "interface_type": 2,
                    "snmp": {"version": 2, "community": "public"},
                    "additional_interfaces": [{"interface_type": 1}],
                }
            },
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        interfaces = mock_zabbix.host.create.call_args.kwargs["interfaces"]
        self.assertEqual([interface["type"] for interface in interfaces], [2, 1])
        self.assertEqual([interface["main"] for interface in interfaces], ["1", "1"])
        self.assertEqual(interfaces[0]["details"]["community"], "public")
        self.assertEqual(interfaces[1]["ip"], "192.168.1.1")

    # ------------------------------------------------------------------
    # Scenario 2: Active device, already in Zabbix → consistency check,
    #             Zabbix status matches → no updates
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_device_in_zabbix_is_consistent(self, mock_api, mock_zabbix_api):
        """Active device already in Zabbix with matching status should require no updates."""
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(
            hostname="test-device", status="0"
        )

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_existing_device_gets_additional_agent_interface(
        self, mock_api, mock_zabbix_api
    ):
        """A synced SNMP host receives its additional agent interface."""
        device = MockNetboxDevice(
            name="linux-host",
            status_label="Active",
            zabbix_hostid=42,
            config_context={
                "zabbix": {
                    "interface_type": 2,
                    "snmp": {"version": 2},
                    "additional_interfaces": [{"interface_type": 1}],
                }
            },
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(
            hostname="linux-host", status="0"
        )

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(
            hostid=42,
            interfaces=[
                {
                    "main": "1",
                    "useip": "1",
                    "dns": "",
                    "ip": "192.168.1.1",
                    "type": 2,
                    "port": "161",
                    "details": {
                        "version": "2",
                        "community": "{$SNMP_COMMUNITY}",
                        "bulk": "1",
                    },
                    "interfaceid": "1",
                },
                {
                    "main": "1",
                    "useip": "1",
                    "dns": "",
                    "ip": "192.168.1.1",
                    "type": 1,
                    "port": "10050",
                    "hostid": 42,
                },
            ],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_missing_device_host_id_is_cleared_and_recreated(
        self, mock_api, mock_zabbix_api
    ):
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync({"clear_stale_zabbix_hostids": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_api_metadata_does_not_trigger_group_or_macro_updates(
        self, mock_api, mock_zabbix_api
    ):
        """Read-only Zabbix fields must not make matching state non-idempotent."""
        device = MockNetboxDevice(
            name="test-device",
            status_label="Active",
            zabbix_hostid=42,
            config_context={"zabbix": {"usermacros": {"{$NB_ID}": "1"}}},
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        host = self._make_zabbix_host(status="0")[0]
        host["hostgroups"] = [{"groupid": "1", "flags": "0"}]
        host["groups"] = [{"groupid": "1", "flags": "0"}]
        host["macros"] = [
            {
                "hostmacroid": "10001",
                "macro": "{$NB_ID}",
                "value": "1",
                "type": "0",
                "description": "",
                "automatic": "0",
            }
        ]
        mock_zabbix.host.get.return_value = [host]

        syncer = Sync({"usermacro_sync": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_template_update_omits_template_link_type(self, mock_api, mock_zabbix_api):
        """Template unlink requests contain only fields accepted by host.update."""
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        host = self._make_zabbix_host(status="0")[0]
        host["parentTemplates"] = [{"templateid": "2", "link_type": "0"}]
        mock_zabbix.host.get.return_value = [host]

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(
            hostid=42,
            templates_clear=[{"templateid": "2"}],
            templates=[{"templateid": "1"}],
        )

    def _run_interface_template_transition(
        self,
        mock_api,
        mock_zabbix_api,
        *,
        current_type,
        desired_type,
        template_name,
        templates_in_sync=False,
        linked_items=None,
        update_side_effect=None,
    ):
        """Run one full sync with an interface type change."""
        context = {
            "interface_type": desired_type,
            "templates": [template_name],
        }
        if desired_type == SNMP_INTERFACE_TYPE:
            context["snmp"] = {"version": 2}
        device = MockNetboxDevice(
            name="linux-host",
            status_label="Active",
            zabbix_hostid=42,
            config_context={"zabbix": context},
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": template_name}
        ]

        host = self._make_zabbix_host(hostname="linux-host", status="0")[0]
        current_interface = host["interfaces"][0]
        current_interface["type"] = str(current_type)
        current_interface["port"] = (
            "161" if current_type == SNMP_INTERFACE_TYPE else "10050"
        )
        current_interface["available"] = "1"
        if current_type == AGENT_INTERFACE_TYPE:
            current_interface.pop("details", None)
        host["parentTemplates"] = [
            {
                "templateid": "1" if templates_in_sync else "2",
                "link_type": "0",
            }
        ]
        staged_interface = {
            "interfaceid": "2",
            "main": "1",
            "useip": "1",
            "dns": "",
            "ip": "192.168.1.1",
            "type": str(desired_type),
            "port": "161" if desired_type == SNMP_INTERFACE_TYPE else "10050",
            "available": "1",
        }
        if desired_type == SNMP_INTERFACE_TYPE:
            staged_interface["details"] = {
                "version": "2",
                "community": "{$SNMP_COMMUNITY}",
                "bulk": "1",
            }
        staged_host = {**host, "interfaces": [*host["interfaces"], staged_interface]}
        mock_zabbix.host.get.side_effect = [[host], [staged_host]]
        mock_zabbix.item.get.return_value = linked_items or []
        if linked_items:
            mock_zabbix.item.update.return_value = {
                "itemids": [item["itemid"] for item in linked_items]
            }
        if update_side_effect is not None:
            mock_zabbix.host.update.side_effect = update_side_effect

        syncer = Sync({"templates_config_context": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()
        return mock_zabbix

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_interface_is_added_before_dependent_template(
        self, mock_api, mock_zabbix_api
    ):
        """The new SNMP interface exists before an SNMP template is linked."""
        mock_zabbix = self._run_interface_template_transition(
            mock_api,
            mock_zabbix_api,
            current_type=AGENT_INTERFACE_TYPE,
            desired_type=SNMP_INTERFACE_TYPE,
            template_name="Linux by SNMP",
        )

        updates = mock_zabbix.host.update.call_args_list
        self.assertEqual(len(updates), 3)
        self.assertEqual(
            [str(interface["type"]) for interface in updates[0].kwargs["interfaces"]],
            ["1", "2"],
        )
        self.assertNotIn("available", updates[0].kwargs["interfaces"][0])
        self.assertIn("templates", updates[1].kwargs)
        self.assertNotIn("interfaces", updates[1].kwargs)
        self.assertEqual(
            [str(interface["type"]) for interface in updates[2].kwargs["interfaces"]],
            ["2"],
        )
        self.assertEqual(
            updates[2].kwargs["interfaces"][0]["interfaceid"],
            "2",
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_old_interface_is_removed_after_dependent_template(
        self, mock_api, mock_zabbix_api
    ):
        """An SNMP interface remains until the SNMP template has been unlinked."""
        mock_zabbix = self._run_interface_template_transition(
            mock_api,
            mock_zabbix_api,
            current_type=SNMP_INTERFACE_TYPE,
            desired_type=AGENT_INTERFACE_TYPE,
            template_name="Linux by Agent",
        )

        updates = mock_zabbix.host.update.call_args_list
        self.assertEqual(len(updates), 3)
        self.assertEqual(
            [str(interface["type"]) for interface in updates[0].kwargs["interfaces"]],
            ["2", "1"],
        )
        self.assertIn("templates_clear", updates[1].kwargs)
        self.assertNotIn("interfaces", updates[1].kwargs)
        self.assertEqual(
            [str(interface["type"]) for interface in updates[2].kwargs["interfaces"]],
            ["1"],
        )
        self.assertEqual(
            updates[2].kwargs["interfaces"][0]["interfaceid"],
            "2",
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_interface_type_change_moves_linked_items_when_template_is_in_sync(
        self, mock_api, mock_zabbix_api
    ):
        """Move linked items before removing the old interface without unlinking."""
        mock_zabbix = self._run_interface_template_transition(
            mock_api,
            mock_zabbix_api,
            current_type=SNMP_INTERFACE_TYPE,
            desired_type=AGENT_INTERFACE_TYPE,
            template_name="ICMP Ping Custom",
            templates_in_sync=True,
            linked_items=[{"itemid": "99"}],
        )

        updates = mock_zabbix.host.update.call_args_list
        self.assertEqual(len(updates), 2)
        self.assertEqual(
            [str(interface["type"]) for interface in updates[0].kwargs["interfaces"]],
            ["2", "1"],
        )
        self.assertNotIn("templates", updates[0].kwargs)
        self.assertNotIn("templates_clear", updates[0].kwargs)
        self.assertNotIn("templates", updates[1].kwargs)
        self.assertNotIn("templates_clear", updates[1].kwargs)
        self.assertEqual(
            updates[1].kwargs["interfaces"],
            [
                {
                    "interfaceid": "2",
                    "main": "1",
                    "useip": "1",
                    "dns": "",
                    "ip": "192.168.1.1",
                    "type": AGENT_INTERFACE_TYPE,
                    "port": "10050",
                }
            ],
        )
        mock_zabbix.item.get.assert_called_once_with(
            hostids=[42], interfaceids=["1"], output=["itemid"]
        )
        mock_zabbix.item.update.assert_called_once_with(
            [{"itemid": "99", "interfaceid": "2"}]
        )
        self.assertLess(
            mock_zabbix.mock_calls.index(
                call.item.update([{"itemid": "99", "interfaceid": "2"}])
            ),
            mock_zabbix.mock_calls.index(call.host.update(**updates[1].kwargs)),
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_interface_cleanup_stops_when_template_update_fails(
        self, mock_api, mock_zabbix_api
    ):
        """Do not remove the old interface if the dependent template update fails."""
        mock_zabbix = self._run_interface_template_transition(
            mock_api,
            mock_zabbix_api,
            current_type=SNMP_INTERFACE_TYPE,
            desired_type=AGENT_INTERFACE_TYPE,
            template_name="Linux by Agent",
            update_side_effect=[None, APIRequestError("template update failed")],
        )

        updates = mock_zabbix.host.update.call_args_list
        self.assertEqual(len(updates), 2)
        self.assertIn("interfaces", updates[0].kwargs)
        self.assertIn("templates_clear", updates[1].kwargs)
        self.assertNotIn("interfaces", updates[1].kwargs)

    # ------------------------------------------------------------------
    # Scenario 3: Staged device, not yet in Zabbix → created disabled (status=1)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_staged_device_not_in_zabbix_is_created_disabled(
        self, mock_api, mock_zabbix_api
    ):
        """Staged device not yet in Zabbix should be created with status disabled (1)."""
        device = MockNetboxDevice(
            name="test-device", status_label="Staged", zabbix_hostid=None
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["status"], 1)

    # ------------------------------------------------------------------
    # Scenario 4: Staged device, already in Zabbix as disabled → no update needed
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_staged_device_in_zabbix_is_consistent(self, mock_api, mock_zabbix_api):
        """Staged device already in Zabbix as disabled should pass consistency check with no updates."""
        device = MockNetboxDevice(
            name="test-device", status_label="Staged", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="1")

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    # ------------------------------------------------------------------
    # Scenario 5: Decommissioning device, not in Zabbix → skipped (no create, no delete)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_device_not_in_zabbix_is_skipped(
        self, mock_api, mock_zabbix_api
    ):
        """Decommissioning device with no Zabbix ID should be skipped entirely."""
        device = MockNetboxDevice(
            name="test-device", status_label="Decommissioning", zabbix_hostid=None
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.delete.assert_not_called()

    # ------------------------------------------------------------------
    # Scenario 6: Decommissioning device, already in Zabbix → cleanup (host deleted)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_device_in_zabbix_is_deleted(
        self, mock_api, mock_zabbix_api
    ):
        """Decommissioning device with a Zabbix ID should be deleted from Zabbix."""
        device = MockNetboxDevice(
            name="test-device", status_label="Decommissioning", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        # Zabbix still has the host → it should be deleted
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.delete.assert_called_once_with(42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_device_without_primary_ip_is_deleted(
        self, mock_api, mock_zabbix_api
    ):
        """Removal does not require a primary IP (#155)."""
        device = self.netbox.device(
            name="test-device",
            status="Decommissioning",
            custom_fields={"zabbix_hostid": 42},
            primary_ip=None,
        )
        netbox_mock(mock_api, self.netbox, devices=[device])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync()
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_called_once_with(42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_device_without_primary_ip_is_still_skipped(
        self, mock_api, mock_zabbix_api
    ):
        """Without a removal status a missing IP still skips the host."""
        device = self.netbox.device(
            name="test-device",
            status="Active",
            custom_fields={"zabbix_hostid": 42},
            primary_ip=None,
        )
        netbox_mock(mock_api, self.netbox, devices=[device])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = zabbix_host()

        syncer = Sync()
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    # ------------------------------------------------------------------
    # Scenario 7: Active device, Zabbix host is disabled → re-enable via consistency check
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_device_disabled_in_zabbix_is_enabled(
        self, mock_api, mock_zabbix_api
    ):
        """Active device whose Zabbix host is disabled should be re-enabled by consistency check."""
        device = MockNetboxDevice(
            name="test-device", status_label="Active", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        # Zabbix host currently disabled; device is Active → status out-of-sync
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="1")

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=42, status="0")

    # ------------------------------------------------------------------
    # Scenario 8: Failed device, Zabbix host is enabled → disable via consistency check
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_failed_device_enabled_in_zabbix_is_disabled(
        self, mock_api, mock_zabbix_api
    ):
        """Failed device whose Zabbix host is enabled should be disabled by consistency check."""
        device = MockNetboxDevice(
            name="test-device", status_label="Failed", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        # Zabbix host currently enabled; device is Failed → status out-of-sync
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="0")

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=42, status="1")


class TestVMStatusHandling(unittest.TestCase):
    def setUp(self):
        self.netbox = FakeNetBox()

    """
    Mirrors TestDeviceStatusHandling for VirtualMachine objects.

    Validates the VM sync loop in core.py using real VirtualMachine instances
    (not mocked) for the same 8 status scenarios.
    """

    # Hostgroup produced by vm_hostgroup_format "site/role" with default MockNetboxVM values.
    EXPECTED_HOSTGROUP = "TestSite/Switch"

    def _setup_netbox_mock(self, mock_api, vms=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = []
        mock_netbox.virtualization.virtual_machines.filter.return_value = vms or []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version=7.0):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "1", "name": self.EXPECTED_HOSTGROUP}
        ]
        mock_zabbix.hostgroup.create.return_value = {"groupids": ["2"]}
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        mock_zabbix.host.get.return_value = []
        mock_zabbix.host.create.return_value = {"hostids": ["1"]}
        mock_zabbix.host.update.return_value = {"hostids": ["42"]}
        mock_zabbix.host.delete.return_value = [42]
        return mock_zabbix

    def _make_zabbix_host(self, hostname="test-vm", status="0"):
        """Build a minimal Zabbix host response for consistency_check."""
        return [
            {
                "hostid": "42",
                "host": hostname,
                "name": hostname,
                "parentTemplates": [{"templateid": "1"}],
                "hostgroups": [{"groupid": "1"}],
                "groups": [{"groupid": "1"}],
                "status": status,
                "interfaces": [
                    {
                        "interfaceid": "1",
                        "main": "1",
                        "useip": "1",
                        "dns": "",
                        "ip": "192.168.1.1",
                        "type": "1",
                        "port": "10050",
                    }
                ],
                "inventory_mode": "-1",
                "inventory": {},
                "macros": [],
                "tags": [],
                "proxy_hostid": "0",
                "proxyid": "0",
                "proxy_groupid": "0",
            }
        ]

    # Simple Sync config that enables VM sync with a flat hostgroup format
    _SYNC_CFG: ClassVar[dict] = {"sync_vms": True, "vm_hostgroup_format": "site/role"}

    # ------------------------------------------------------------------
    # Scenario 1: Active VM, not yet in Zabbix → created enabled (status=0)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_vm_not_in_zabbix_is_created(self, mock_api, mock_zabbix_api):
        """Active VM not yet synced to Zabbix should be created with status enabled (0)."""
        vm = MockNetboxVM(name="test-vm", status_label="Active", zabbix_hostid=None)
        vm.custom_fields["management_domain"] = "example.com"
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["host"], "test-vm.example.com")
        self.assertEqual(create_kwargs["status"], 0)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_site_less_vm_with_additional_interface_uses_fallback_group(
        self, mock_api, mock_zabbix_api
    ):
        vm = MockNetboxVM(
            name="site-less-vm",
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "additional_interfaces": [{"interface_type": 1, "ip": "127.0.0.1"}],
                }
            },
        )
        vm.site = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(
            {
                **self._SYNC_CFG,
                "vm_hostgroup_format": "site",
                "vm_hostgroup_fallback": "VMWithoutSite",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.hostgroup.create.assert_called_once_with(name="VMWithoutSite")
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["groups"], [{"groupid": "2"}])
        self.assertEqual(
            [interface["ip"] for interface in create_kwargs["interfaces"]],
            ["192.168.1.1", "127.0.0.1"],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_linked_site_less_vm_uses_existing_fallback_group(
        self, mock_api, mock_zabbix_api
    ):
        vm = MockNetboxVM(name="site-less-linked-vm", zabbix_hostid=42)
        vm.site = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "2", "name": "MissingGroup"}
        ]
        host = self._make_zabbix_host(hostname="site-less-linked-vm", status="0")
        host[0]["hostgroups"] = [{"groupid": "2"}]
        host[0]["groups"] = [{"groupid": "2"}]
        mock_zabbix.host.get.return_value = host

        syncer = Sync({**self._SYNC_CFG, "vm_hostgroup_format": "site"})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        assert syncer.last_unsynced_summary is not None
        assert syncer.last_status_report is not None
        self.assertEqual(syncer.last_unsynced_summary.failures, {})
        self.assertEqual(
            syncer.last_status_report.document()["targets"][0]["sync_result"],
            "synced",
        )
        mock_zabbix.hostgroup.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_ipless_vm_is_created_without_interfaces(self, mock_api, mock_zabbix_api):
        """An IP-less VM can be created for interface-free checks such as HTTP."""
        vm = MockNetboxVM(
            name="http-app",
            zabbix_hostid=None,
            config_context={
                "zabbix": {"templates": ["TestTemplate"], "interface_type": 2}
            },
        )
        vm.primary_ip = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["interfaces"], [])
        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)

    # ------------------------------------------------------------------
    # Scenario 2: Active VM, already in Zabbix → consistency check, no update
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_vm_in_zabbix_is_consistent(self, mock_api, mock_zabbix_api):
        """Active VM already in Zabbix with matching status should require no updates."""
        vm = MockNetboxVM(name="test-vm", status_label="Active", zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="0")

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_missing_vm_host_id_is_cleared_and_recreated(
        self, mock_api, mock_zabbix_api
    ):
        vm = MockNetboxVM(name="test-vm", status_label="Active", zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync({**self._SYNC_CFG, "clear_stale_zabbix_hostids": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_ipless_vm_without_interfaces_is_consistent(
        self, mock_api, mock_zabbix_api
    ):
        """An existing IP-less VM remains in sync when it has no interfaces."""
        vm = MockNetboxVM(name="http-app", zabbix_hostid=42)
        vm.primary_ip = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        host = self._make_zabbix_host(hostname="http-app")
        host[0]["interfaces"] = []
        mock_zabbix.host.get.return_value = host

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_ipless_vm_removes_existing_interfaces(self, mock_api, mock_zabbix_api):
        """An IP-less VM removes interfaces left from a former primary IP."""
        vm = MockNetboxVM(name="http-app", zabbix_hostid=42)
        vm.primary_ip = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        host = self._make_zabbix_host(hostname="http-app")
        host[0]["interfaces"] = [{"interfaceid": "1", "ip": "192.168.1.1"}]
        mock_zabbix.host.get.return_value = host

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=42, interfaces=[])

    # ------------------------------------------------------------------
    # Scenario 3: Staged VM, not yet in Zabbix → created disabled (status=1)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_staged_vm_not_in_zabbix_is_created_disabled(
        self, mock_api, mock_zabbix_api
    ):
        """Staged VM not yet in Zabbix should be created with status disabled (1)."""
        vm = MockNetboxVM(name="test-vm", status_label="Staged", zabbix_hostid=None)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        create_kwargs = mock_zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["status"], 1)

    # ------------------------------------------------------------------
    # Scenario 4: Staged VM, already in Zabbix as disabled → no update needed
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_staged_vm_in_zabbix_is_consistent(self, mock_api, mock_zabbix_api):
        """Staged VM already in Zabbix as disabled should pass consistency check with no updates."""
        vm = MockNetboxVM(name="test-vm", status_label="Staged", zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="1")

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    # ------------------------------------------------------------------
    # Scenario 5: Decommissioning VM, not in Zabbix → skipped (no create, no delete)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_vm_not_in_zabbix_is_skipped(
        self, mock_api, mock_zabbix_api
    ):
        """Decommissioning VM with no Zabbix ID should be skipped entirely."""
        vm = MockNetboxVM(
            name="test-vm", status_label="Decommissioning", zabbix_hostid=None
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.delete.assert_not_called()

    # ------------------------------------------------------------------
    # Scenario 6: Decommissioning VM, already in Zabbix → cleanup (host deleted)
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_vm_in_zabbix_is_deleted(self, mock_api, mock_zabbix_api):
        """Decommissioning VM with a Zabbix ID should be deleted from Zabbix."""
        vm = MockNetboxVM(
            name="test-vm", status_label="Decommissioning", zabbix_hostid=42
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.delete.assert_called_once_with(42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_vm_without_primary_ip_is_deleted(
        self, mock_api, mock_zabbix_api
    ):
        """Removal does not require a primary IP (#155)."""
        vm = self.netbox.virtual_machine(
            config_context=VM_CONTEXT,
            name="test-vm",
            status="Decommissioning",
            custom_fields={"zabbix_hostid": 42},
            primary_ip=None,
        )
        netbox_mock(mock_api, self.netbox, vms=[vm])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = [{"hostid": "42"}]

        syncer = Sync(self._SYNC_CFG)
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_called_once_with(42)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_vm_without_primary_ip_remains_syncable(
        self, mock_api, mock_zabbix_api
    ):
        """Fork-supported interface-free VMs still reconcile non-interface state."""
        vm = self.netbox.virtual_machine(
            config_context=VM_CONTEXT,
            name="test-vm",
            status="Active",
            custom_fields={"zabbix_hostid": 42},
            primary_ip=None,
        )
        netbox_mock(mock_api, self.netbox, vms=[vm])
        mock_zabbix = zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = zabbix_host("test-vm")

        syncer = Sync(self._SYNC_CFG)
        connect(syncer)
        syncer.start()

        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_not_called()
        assert mock_zabbix.host.update.call_count > 0

    # ------------------------------------------------------------------
    # Scenario 7: Active VM, Zabbix host is disabled → re-enable via consistency check
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_active_vm_disabled_in_zabbix_is_enabled(self, mock_api, mock_zabbix_api):
        """Active VM whose Zabbix host is disabled should be re-enabled by consistency check."""
        vm = MockNetboxVM(name="test-vm", status_label="Active", zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="1")

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=42, status="0")

    # ------------------------------------------------------------------
    # Scenario 8: Failed VM, Zabbix host is enabled → disable via consistency check
    # ------------------------------------------------------------------
    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_failed_vm_enabled_in_zabbix_is_disabled(self, mock_api, mock_zabbix_api):
        """Failed VM whose Zabbix host is enabled should be disabled by consistency check."""
        vm = MockNetboxVM(name="test-vm", status_label="Failed", zabbix_hostid=42)
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = self._make_zabbix_host(status="0")

        syncer = Sync(self._SYNC_CFG)
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=42, status="1")


class TestCombineFilters(unittest.TestCase):
    """Test the _combine_filters method and filter override behavior in start()."""

    def _setup_netbox_mock(self, mock_api, devices=None, vms=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = devices or []
        mock_netbox.virtualization.virtual_machines.filter.return_value = vms or []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version="7.0"):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        # Set version as float to match expected type in device.py comparisons
        mock_zabbix.version = float(version)
        mock_zabbix.hostgroup.get.return_value = [{"groupid": "1", "name": "TestGroup"}]
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        mock_zabbix.host.get.return_value = []
        mock_zabbix.host.create.return_value = {"hostids": ["1"]}
        return mock_zabbix

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_filter_override_with_name_parameter(self, mock_api, mock_zabbix_api):
        """Test that method filter parameter overrides config filter for name.

        Scenario:
        - Config has nb_device_filter with name="SW01N0"
        - start() is called with device_filter {"name": "Testdev02"}
        - Only the device matching "Testdev02" should be processed
        """
        # Create two mock devices
        device_matching_method_filter = MockNetboxDevice(
            device_id=1, name="Testdev02", status_label="Active"
        )
        device_matching_config_filter = MockNetboxDevice(
            device_id=2, name="SW01N0", status_label="Active"
        )

        # Setup mocks - the filter should be called with the combined/overridden filter
        self._setup_netbox_mock(
            mock_api,
            devices=[
                device_matching_method_filter,
                device_matching_config_filter,
            ],
        )
        self._setup_zabbix_mock(mock_zabbix_api)

        # Create sync with config filter specifying one name
        syncer = Sync({"nb_device_filter": {"name": "SW01N0"}})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )

        # Call start with method filter specifying a different name
        # The method filter should override the config filter
        syncer.start(device_filter={"name": "Testdev02"})

        # Verify that nbapi.dcim.devices.filter was called with the override filter
        mock_netbox = mock_api.return_value
        filter_call_kwargs = mock_netbox.dcim.devices.filter.call_args[1]
        self.assertEqual(filter_call_kwargs.get("name"), "Testdev02")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_filter_override_site_parameter(self, mock_api, mock_zabbix_api):
        """Test that site filter override works correctly.

        Scenario:
        - Config has no device filter set
        - start() is called with device_filter {"site": "fra01"}
        - Only devices in fra01 site should be processed
        """
        # Create mock sites
        site_fra01 = MagicMock()
        site_fra01.name = "fra01"
        site_fra01.slug = "fra01"

        site_ams01 = MagicMock()
        site_ams01.name = "ams01"
        site_ams01.slug = "ams01"

        # Create devices in different sites
        device_fra01 = MockNetboxDevice(
            device_id=1, name="device-fra01", status_label="Active", site=site_fra01
        )
        device_ams01 = MockNetboxDevice(
            device_id=2, name="device-ams01", status_label="Active", site=site_ams01
        )

        self._setup_netbox_mock(mock_api, devices=[device_fra01, device_ams01])
        self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync()
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )

        # Call start with site filter for fra01
        syncer.start(device_filter={"site": "fra01"})

        # Verify that nbapi.dcim.devices.filter was called with the site filter
        mock_netbox = mock_api.return_value
        filter_call_kwargs = mock_netbox.dcim.devices.filter.call_args[1]
        self.assertEqual(filter_call_kwargs.get("site"), "fra01")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_config_filter_overridden_by_start_parameter(
        self, mock_api, mock_zabbix_api
    ):
        """Test that start() method filter overrides config filter.

        Scenario:
        - Config specifies nb_device_filter with {"name": "SW01N0", "site": "ams01"}
        - start() is called with {"name": "Testdev02"} (only overriding name)
        - The final filter should be {"name": "Testdev02", "site": "ams01"}
        - Both name and site filters should be applied with the override
        """
        device_matching_all = MockNetboxDevice(
            device_id=1, name="Testdev02", status_label="Active"
        )

        self._setup_netbox_mock(mock_api, devices=[device_matching_all])
        self._setup_zabbix_mock(mock_zabbix_api)

        # Create sync with config filter having multiple parameters
        syncer = Sync({"nb_device_filter": {"name": "SW01N0", "site": "ams01"}})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )

        # Call start with method filter that overrides only the name
        syncer.start(device_filter={"name": "Testdev02"})

        # Verify that nbapi.dcim.devices.filter was called with combined filter
        # (site from config + name from method parameter)
        mock_netbox = mock_api.return_value
        filter_call_kwargs = mock_netbox.dcim.devices.filter.call_args[1]
        self.assertEqual(filter_call_kwargs.get("name"), "Testdev02")
        self.assertEqual(filter_call_kwargs.get("site"), "ams01")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vm_filter_override_with_method_parameter(self, mock_api, mock_zabbix_api):
        """Test that VM filter override works correctly.

        Scenario:
        - Config enables VM sync with nb_vm_filter {"name": "vm-prod"}
        - start() is called with vm_filter {"name": "vm-test"}
        - Only VMs matching "vm-test" should be processed
        """
        # Create two mock VMs
        vm_matching_method_filter = MockNetboxVM(
            vm_id=1, name="vm-test", status_label="Active"
        )
        vm_matching_config_filter = MockNetboxVM(
            vm_id=2, name="vm-prod", status_label="Active"
        )

        self._setup_netbox_mock(
            mock_api,
            vms=[vm_matching_method_filter, vm_matching_config_filter],
        )
        self._setup_zabbix_mock(mock_zabbix_api)

        # Create sync with config filter for VMs
        syncer = Sync(
            {
                "sync_vms": True,
                "nb_vm_filter": {"name": "vm-prod"},
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )

        # Call start with method filter that overrides the VM name filter
        syncer.start(vm_filter={"name": "vm-test"})

        # Verify that nbapi.virtualization.virtual_machines.filter was called with override
        mock_netbox = mock_api.return_value
        filter_call_kwargs = (
            mock_netbox.virtualization.virtual_machines.filter.call_args[1]
        )
        self.assertEqual(filter_call_kwargs.get("name"), "vm-test")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_multiple_filter_parameters_combined(self, mock_api, mock_zabbix_api):
        """Test that multiple filter parameters are correctly combined.

        Scenario:
        - Config has nb_device_filter with {"site": "fra01", "status": "active"}
        - start() is called with {"name": "router*"}
        - The final filter should have all three parameters
        """
        device = MockNetboxDevice(device_id=1, name="router01", status_label="Active")

        self._setup_netbox_mock(mock_api, devices=[device])
        self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync({"nb_device_filter": {"site": "fra01", "status": "active"}})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )

        syncer.start(device_filter={"name": "router*"})

        mock_netbox = mock_api.return_value
        filter_call_kwargs = mock_netbox.dcim.devices.filter.call_args[1]

        # All three parameters should be present
        self.assertEqual(filter_call_kwargs.get("site"), "fra01")
        self.assertEqual(filter_call_kwargs.get("status"), "active")
        self.assertEqual(filter_call_kwargs.get("name"), "router*")


class TestAdoptExistingHosts(unittest.TestCase):
    """Test adoption of existing Zabbix hosts by name."""

    EXPECTED_DEVICE_HOSTGROUP = "TestSite/TestManufacturer/Switch"
    EXPECTED_VM_HOSTGROUP = "TestSite/Switch"

    def _setup_netbox_mock(self, mock_api, devices=None, vms=None):
        """Helper to setup a working NetBox mock."""
        mock_netbox = MagicMock()
        mock_api.return_value = mock_netbox
        mock_netbox.version = "3.5"
        mock_netbox.extras.custom_fields.filter.return_value = []
        mock_netbox.dcim.devices.filter.return_value = devices or []
        mock_netbox.virtualization.virtual_machines.filter.return_value = vms or []
        mock_netbox.dcim.site_groups.all.return_value = []
        mock_netbox.dcim.regions.all.return_value = []
        mock_netbox.extras.journal_entries = MagicMock()
        return mock_netbox

    def _setup_zabbix_mock(self, mock_zabbix_api, version=7.0, vm_mode=False):
        """Helper to setup a working Zabbix mock."""
        mock_zabbix = MagicMock()
        mock_zabbix_api.return_value = mock_zabbix
        mock_zabbix.version = version
        expected_group = (
            self.EXPECTED_VM_HOSTGROUP if vm_mode else self.EXPECTED_DEVICE_HOSTGROUP
        )
        mock_zabbix.hostgroup.get.return_value = [
            {"groupid": "1", "name": expected_group}
        ]
        mock_zabbix.hostgroup.create.return_value = {"groupids": ["2"]}
        mock_zabbix.template.get.return_value = [
            {"templateid": "1", "name": "TestTemplate"}
        ]
        mock_zabbix.proxy.get.return_value = []
        mock_zabbix.proxygroup.get.return_value = []
        mock_zabbix.host.get.return_value = []
        mock_zabbix.host.create.return_value = {"hostids": ["1"]}
        mock_zabbix.host.update.return_value = {"hostids": ["42"]}
        mock_zabbix.host.delete.return_value = [42]
        return mock_zabbix

    def _make_zabbix_host(self, hostname="test-host", status="0", interface_type=2):
        """Build a minimal host response for consistency_check."""
        interface = {
            "interfaceid": "1",
            "main": "1",
            "useip": "1",
            "dns": "",
            "ip": "192.168.1.1",
            "type": str(interface_type),
            "port": "161" if interface_type == SNMP_INTERFACE_TYPE else "10050",
        }
        if interface_type == SNMP_INTERFACE_TYPE:
            interface["details"] = {
                "version": "2",
                "community": "{$SNMP_COMMUNITY}",
                "bulk": "1",
            }
        return [
            {
                "hostid": "77",
                "host": hostname,
                "name": hostname,
                "parentTemplates": [{"templateid": "1"}],
                "hostgroups": [{"groupid": "1"}],
                "groups": [{"groupid": "1"}],
                "status": status,
                "interfaces": [interface],
                "inventory_mode": "-1",
                "inventory": {},
                "macros": [],
                "tags": [],
                "proxy_hostid": "0",
                "proxyid": "0",
                "proxy_groupid": "0",
            }
        ]

    def _make_lld_zabbix_host(self, hostname, tags=None):
        """Build a discovered host with both prototype and manual groups."""
        host = self._make_zabbix_host(hostname=hostname, status="1")[0]
        host.update(
            {
                "host": "50332e03-e109-e2bd-b8ed-c180f04dd1c0",
                "flags": "4",
                "hostDiscovery": {"parent_hostid": "300"},
                "parentTemplates": [
                    {"templateid": "99", "link_type": "1"},
                    {"templateid": "2", "link_type": "0"},
                ],
                "hostgroups": [
                    {"groupid": "20", "flags": "0"},
                    {"groupid": "2", "flags": "0"},
                ],
                "groups": [
                    {"groupid": "20", "flags": "0"},
                    {"groupid": "2", "flags": "0"},
                ],
                "tags": tags or [],
            }
        )
        return host

    @staticmethod
    def _dual_host_lookup_side_effect(hostname, primary_host, discovered_host):
        """Mock same-name dedicated and discovery-owned hosts for adoption."""
        primary_match = {
            key: primary_host[key] for key in ("hostid", "host", "name", "flags")
        }
        discovered_match = {
            key: discovered_host[key] for key in ("hostid", "host", "name", "flags")
        }
        hostid_responses = {
            str(primary_host["hostid"]): [primary_host],
            str(discovered_host["hostid"]): [discovered_host],
        }
        name_responses = {
            (hostname, None): [primary_match],
            (None, hostname): [primary_match, discovered_match],
        }

        def get_host(*, filter=None, hostids=None, **kwargs):
            if hostids:
                return [primary_host]
            if filter is None:
                return []
            if "hostid" in filter:
                return hostid_responses.get(str(filter["hostid"]), [])
            return name_responses.get((filter.get("host"), filter.get("name")), [])

        return get_host

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopt_existing_esxi_device_by_name(self, mock_api, mock_zabbix_api):
        """ESXi device with empty hostid should be adopted and synced as linked."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-host01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "esxi-host01", "name": "esxi-host01"}],
            [],
            self._make_zabbix_host(hostname="esxi-host01", status="0"),
        ]

        syncer = Sync({"adopt_existing_hosts": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopt_existing_esxi_device_by_short_name_matches_visible_fqdn(
        self, mock_api, mock_zabbix_api
    ):
        """FQDN normalization adopts a Zabbix visible FQDN for a short name."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-fqdn01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [],
            [],
            [],
            [
                {
                    "hostid": "77",
                    "host": "zabbix-id-01",
                    "name": "esxi-fqdn01.example.com",
                }
            ],
            self._make_zabbix_host(hostname="esxi-fqdn01", status="0"),
        ]

        syncer = Sync({"adopt_existing_hosts": True, "adopt_fqdn_normalization": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopt_existing_esxi_device_by_fqdn_matches_short_name(
        self, mock_api, mock_zabbix_api
    ):
        """FQDN normalization adopts a Zabbix short name for a NetBox FQDN."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-fqdn02.example.com",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [],
            [],
            [{"hostid": "77", "host": "esxi-fqdn02", "name": "esxi-fqdn02"}],
            [],
            self._make_zabbix_host(hostname="esxi-fqdn02.example.com", status="0"),
        ]

        syncer = Sync({"adopt_existing_hosts": True, "adopt_fqdn_normalization": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_fqdn_normalization_is_disabled_by_default(self, mock_api, mock_zabbix_api):
        """Without the option, adoption retains exact-name matching only."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-fqdn03",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.return_value = []

        syncer = Sync({"adopt_existing_hosts": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)
        mock_zabbix.host.create.assert_called_once()
        self.assertFalse(
            any("search" in call.kwargs for call in mock_zabbix.host.get.call_args_list)
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_fqdn_normalization_skips_ambiguous_short_name_matches(
        self, mock_api, mock_zabbix_api
    ):
        """Shared short names from FQDN matching must not be adopted."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-fqdn04",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [],
            [],
            [
                {
                    "hostid": "77",
                    "host": "esxi-fqdn04.example.com",
                    "name": "esxi-fqdn04.example.com",
                },
                {
                    "hostid": "78",
                    "host": "esxi-fqdn04.example.net",
                    "name": "esxi-fqdn04.example.net",
                },
            ],
            [],
            [{"hostid": "77"}],
        ]

        syncer = Sync({"adopt_existing_hosts": True, "adopt_fqdn_normalization": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertIsNone(device.custom_fields["zabbix_hostid"])
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_esxi_dual_host_creates_dedicated_and_adopts_lld(
        self, mock_api, mock_zabbix_api
    ):
        """Dual-host ESXi mode keeps the dedicated and LLD host IDs separate."""
        lld_hostid = 77
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-dual-host01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
            config_context={
                "zabbix": {
                    "usermacros": {"{$NB_ID}": "1"},
                    "tags": [{"netbox": "managed"}],
                }
            },
        )
        device.custom_fields["vsphere_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        discovered_host = self._make_lld_zabbix_host("esxi-dual-host01")
        mock_zabbix.host.get.side_effect = [
            [],
            [
                {
                    "hostid": str(lld_hostid),
                    "host": "esxi-uuid-01",
                    "name": "esxi-dual-host01",
                    "flags": "4",
                }
            ],
            [],
            [
                {
                    "hostid": "1",
                    "host": "esxi-dual-host01",
                    "name": "esxi-dual-host01",
                    "flags": "0",
                }
            ],
            [
                {
                    "hostid": str(lld_hostid),
                    "host": "esxi-uuid-01",
                    "name": "esxi-dual-host01",
                    "flags": "4",
                }
            ],
            [discovered_host],
        ]

        syncer = Sync(
            {
                "adopt_existing_hosts": True,
                "esxi_adopted_hostid_cf": "vsphere_lld_hostid",
                "usermacro_sync": "partial",
                "tag_sync": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)
        self.assertEqual(device.custom_fields["vsphere_lld_hostid"], lld_hostid)
        mock_zabbix.host.create.assert_called_once()
        lld_update_keys = {
            frozenset(update.kwargs).difference({"hostid"})
            for update in mock_zabbix.host.update.call_args_list
            if update.kwargs["hostid"] == lld_hostid
        }
        self.assertEqual(lld_update_keys, {frozenset({"macros"}), frozenset({"tags"})})

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_esxi_dual_host_skips_ambiguous_lld_match(self, mock_api, mock_zabbix_api):
        """An ambiguous LLD lookup must not prevent dedicated-host creation."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-dual-host02",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        device.custom_fields["vsphere_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [],
            [
                {
                    "hostid": "77",
                    "host": "esxi-uuid-02a",
                    "name": "esxi-dual-host02",
                    "flags": "4",
                },
                {
                    "hostid": "78",
                    "host": "esxi-uuid-02b",
                    "name": "esxi-dual-host02",
                    "flags": "4",
                },
            ],
            [],
            [
                {
                    "hostid": "1",
                    "host": "esxi-dual-host02",
                    "name": "esxi-dual-host02",
                    "flags": "0",
                }
            ],
            [
                {
                    "hostid": "77",
                    "host": "esxi-uuid-02a",
                    "name": "esxi-dual-host02",
                    "flags": "4",
                },
                {
                    "hostid": "78",
                    "host": "esxi-uuid-02b",
                    "name": "esxi-dual-host02",
                    "flags": "4",
                },
            ],
        ]

        syncer = Sync(
            {
                "adopt_existing_hosts": True,
                "esxi_adopted_hostid_cf": "vsphere_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)
        self.assertIsNone(device.custom_fields["vsphere_lld_hostid"])
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_esxi_dual_host_only_enriches_stored_lld_metadata(
        self, mock_api, mock_zabbix_api
    ):
        """A stored LLD link does not receive lifecycle-managed fields."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-dual-host03",
            status_label="Active",
            zabbix_hostid=42,
            platform=platform,
        )
        device.custom_fields["vsphere_lld_hostid"] = 77
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        dedicated_host = self._make_zabbix_host("esxi-dual-host03")[0]
        discovered_host = self._make_lld_zabbix_host("esxi-dual-host03")
        mock_zabbix.host.get.side_effect = [[dedicated_host], [discovered_host]]

        syncer = Sync(
            {
                "adopt_existing_hosts": True,
                "esxi_adopted_hostid_cf": "vsphere_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_creates_dedicated_and_adopts_lld(
        self, mock_api, mock_zabbix_api
    ):
        """VMware VM Discovery links a separate LLD host after VM creation."""
        lld_hostid = 77
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-dual-host01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "usermacros": {"{$NB_ID}": "1"},
                    "tags": [{"netbox": "managed"}],
                }
            },
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        discovered_host = self._make_lld_zabbix_host("vmware-dual-host01")
        mock_zabbix.host.get.side_effect = [
            [],
            [
                {
                    "hostid": str(lld_hostid),
                    "host": "vmware-uuid-01",
                    "name": "vmware-dual-host01",
                    "flags": "4",
                }
            ],
            [],
            [
                {
                    "hostid": "1",
                    "host": "vmware-dual-host01",
                    "name": "vmware-dual-host01",
                    "flags": "0",
                }
            ],
            [
                {
                    "hostid": str(lld_hostid),
                    "host": "vmware-uuid-01",
                    "name": "vmware-dual-host01",
                    "flags": "4",
                }
            ],
            [discovered_host],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_scope": "all",
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
                "usermacro_sync": "partial",
                "tag_sync": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        self.assertEqual(vm.custom_fields["vmware_lld_hostid"], lld_hostid)
        mock_zabbix.host.create.assert_called_once()
        lld_update_keys = {
            frozenset(update.kwargs).difference({"hostid"})
            for update in mock_zabbix.host.update.call_args_list
            if update.kwargs["hostid"] == lld_hostid
        }
        self.assertEqual(lld_update_keys, {frozenset({"macros"}), frozenset({"tags"})})

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_skips_unsafe_lld_matches(
        self, mock_api, mock_zabbix_api
    ):
        """Ambiguous LLD candidates leave the dedicated VM usable."""
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-dual-host02",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [],
            [
                {
                    "hostid": "1",
                    "host": "vmware-dual-host02",
                    "name": "vmware-dual-host02",
                    "flags": "0",
                }
            ],
            [
                {
                    "hostid": "77",
                    "host": "vmware-uuid-02a",
                    "name": "vmware-dual-host02",
                    "flags": "4",
                },
                {
                    "hostid": "78",
                    "host": "vmware-uuid-02b",
                    "name": "vmware-dual-host02",
                    "flags": "4",
                },
            ],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        self.assertIsNone(vm.custom_fields["vmware_lld_hostid"])
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_skips_non_lld_match(self, mock_api, mock_zabbix_api):
        """A non-LLD candidate cannot be stored as the VMware discovery host."""
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-dual-host-non-lld",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [],
            [
                {
                    "hostid": "1",
                    "host": "vmware-dual-host-non-lld",
                    "name": "vmware-dual-host-non-lld",
                    "flags": "0",
                }
            ],
            [
                {
                    "hostid": "77",
                    "host": "vmware-dual-host-non-lld-existing",
                    "name": "vmware-dual-host-non-lld",
                    "flags": "0",
                }
            ],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        self.assertIsNone(vm.custom_fields["vmware_lld_hostid"])
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_only_enriches_stored_lld_metadata(
        self, mock_api, mock_zabbix_api
    ):
        """A stored VMware LLD link does not receive lifecycle-managed fields."""
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-dual-host-stored",
            status_label="Active",
            zabbix_hostid=42,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = 77
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        dedicated_host = self._make_zabbix_host(
            "vmware-dual-host-stored", interface_type=1
        )[0]
        discovered_host = self._make_lld_zabbix_host("vmware-dual-host-stored")
        mock_zabbix.host.get.side_effect = [
            [dedicated_host],
            [dedicated_host],
            [discovered_host],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_requires_configured_vm_field(
        self, mock_api, mock_zabbix_api
    ):
        """A missing secondary field cannot prevent dedicated VM creation."""
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-dual-host03",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.return_value = []

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_dual_host_ignores_non_vmware_vms(
        self, mock_api, mock_zabbix_api
    ):
        """The VM-specific setting leaves non-VMware VM sync unchanged."""
        platform = MagicMock()
        platform.name = "Microsoft Azure"
        vm = MockNetboxVM(
            name="non-vmware-dual-host",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.return_value = []

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        self.assertIsNone(vm.custom_fields["vmware_lld_hostid"])
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adoption_save_rejection_is_reported_per_device(
        self, mock_api, mock_zabbix_api
    ):
        """A NetBox validation error does not falsely link or abort the sync."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-host-platform-conflict",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        response = MagicMock()
        response.status_code = 400
        response.reason = "Bad Request"
        response.json.return_value = {
            "platform": [
                "The assigned platform is limited to VMware Inc. device types."
            ]
        }
        response.request.body = b'{"custom_fields":{"zabbix_hostid":77}}'
        response.url = "http://netbox.local/api/dcim/devices/1/"
        response.text = str(response.json.return_value)
        device.save_error = NetboxRequestError(response)

        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "esxi-host-platform-conflict",
                    "name": "esxi-host-platform-conflict",
                }
            ],
            [],
        ]

        syncer = Sync({"adopt_existing_hosts": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertIsNone(device.custom_fields["zabbix_hostid"])
        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()
        summary = syncer.last_unsynced_summary
        assert summary is not None
        self.assertEqual(
            summary.failures["external NetBox or Zabbix sync error"],
            ["Device esxi-host-platform-conflict"],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopt_existing_esxi_vm_by_name(self, mock_api, mock_zabbix_api):
        """ESXi VM with empty hostid should be adopted and synced as linked."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="esxi-vm01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "esxi-vm01", "name": "esxi-vm01"}],
            [],
            self._make_zabbix_host(hostname="esxi-vm01", status="0", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_lld_vm_preserves_same_name_automatic_macro(
        self, mock_api, mock_zabbix_api
    ):
        """Same-name NetBox macros do not replace discovery-owned macros."""
        vm = MockNetboxVM(
            name="lld-macro-override",
            zabbix_hostid=77,
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "usermacros": {"{$TOTAL_MEMORY}": "4096"},
                }
            },
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        host = self._make_lld_zabbix_host("lld-macro-override")
        host["macros"] = [
            {
                "hostmacroid": "400",
                "macro": "{$TOTAL_MEMORY}",
                "value": "2048",
                "type": "0",
                "description": "LLD value",
                "automatic": "1",
            },
            {
                "hostmacroid": "401",
                "macro": "{$LLD_ONLY}",
                "value": "discovered",
                "type": "0",
                "description": "",
                "automatic": "1",
            },
        ]
        mock_zabbix.host.get.return_value = [host]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "usermacro_sync": "partial",
                "vm_usermacro_map": {},
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertFalse(
            any(
                "macros" in update.kwargs
                for update in mock_zabbix.host.update.call_args_list
            )
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopted_vmware_lld_vm_preserves_discovery_owned_fields(
        self, mock_api, mock_zabbix_api
    ):
        """Default LLD sync preserves every group but still syncs safe fields."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="adprd-admin1",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "tags": [{"netbox": "managed"}],
                }
            },
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "50332e03-e109-e2bd-b8ed-c180f04dd1c0",
                    "name": "adprd-admin1",
                }
            ],
            [],
            [self._make_lld_zabbix_host("adprd-admin1")],
        ]
        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "tag_sync": True,
                "vm_tag_map": {},
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()
        self.assertEqual(
            mock_zabbix.host.update.call_args_list,
            [
                call(
                    hostid=77,
                    templates_clear=[{"templateid": "2"}],
                    templates=[{"templateid": "99"}, {"templateid": "1"}],
                ),
                call(
                    hostid=77,
                    tags=[{"tag": "netbox", "value": "managed"}],
                ),
            ],
        )
        mock_zabbix.hostprototype.get.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopted_vmware_lld_vm_syncs_groups_when_opted_in(
        self, mock_api, mock_zabbix_api
    ):
        """The opt-in preserves prototype groups while reconciling manual groups."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="adprd-admin2",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "adprd-admin2", "name": "adprd-admin2"}],
            [],
            [self._make_lld_zabbix_host("adprd-admin2")],
        ]
        mock_zabbix.hostprototype.get.return_value = [
            {"hostid": "300", "groupLinks": [{"groupid": "20"}]}
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "sync_lld_hostgroups": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        self.assertIn(
            call(hostid=77, groups=[{"groupid": "20"}, {"groupid": "1"}]),
            mock_zabbix.host.update.call_args_list,
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_linked_lld_vm_skips_missing_netbox_group_and_syncs_tags(
        self, mock_api, mock_zabbix_api
    ):
        """Discovery status, not adoption, protects later LLD syncs by default."""
        vm = MockNetboxVM(
            name="adprd-admin3",
            zabbix_hostid=77,
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "tags": [{"netbox": "managed"}],
                }
            },
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.hostgroup.get.return_value = []
        mock_zabbix.host.get.return_value = [self._make_lld_zabbix_host("adprd-admin3")]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "create_hostgroups": False,
                "tag_sync": True,
                "vm_tag_map": {"group/name": "group"},
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertIn(
            call(hostid=77, tags=[{"tag": "netbox", "value": "managed"}]),
            mock_zabbix.host.update.call_args_list,
        )
        self.assertFalse(
            any(
                "groups" in call.kwargs
                for call in mock_zabbix.host.update.call_args_list
            )
        )
        mock_zabbix.hostgroup.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopted_non_lld_vm_reconciles_groups_by_default(
        self, mock_api, mock_zabbix_api
    ):
        """Adopted hosts without LLD flags retain normal group reconciliation."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="esxi-vm-groups",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        host = self._make_zabbix_host(hostname="esxi-vm-groups", interface_type=1)[0]
        host["hostgroups"] = [{"groupid": "2"}]
        host["groups"] = [{"groupid": "2"}]
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "esxi-vm-groups", "name": "esxi-vm-groups"}],
            [],
            [host],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.update.assert_called_once_with(
            hostid=77, groups=[{"groupid": "1"}]
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_adopt_existing_azure_vm_by_name(self, mock_api, mock_zabbix_api):
        """Azure VM with empty hostid should adopt a unique discovered host."""
        platform = MagicMock()
        platform.name = "Microsoft Azure"
        vm = MockNetboxVM(
            name="azure-vm01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "azure-vm01",
                    "name": "azure-vm01",
                    "parentTemplates": [{"name": "Azure Virtual Machine by HTTP"}],
                }
            ],
            [],
            self._make_zabbix_host(hostname="azure-vm01", status="0", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_scope": "azure",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.create.assert_not_called()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_azure_resource_id_narrows_multiple_name_matches(
        self, mock_api, mock_zabbix_api
    ):
        """Configured Azure resource ID can select one matching Zabbix host."""
        vm = MockNetboxVM(
            name="azure-vm02",
            status_label="Active",
            custom_fields={
                "zabbix_hostid": None,
                "azure_resource_id": "/subscriptions/123/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/azure-vm02",
            },
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "azure-vm02",
                    "name": "azure-vm02",
                    "macros": [],
                    "tags": [],
                    "inventory": {},
                    "parentTemplates": [{"name": "Azure Virtual Machine by HTTP"}],
                },
                {
                    "hostid": "78",
                    "host": "azure-vm02",
                    "name": "azure-vm02",
                    "macros": [
                        {
                            "macro": "{$AZURE.RESOURCE.ID}",
                            "value": "/subscriptions/123/resourceGroups/rg/providers/Microsoft.Compute/virtualMachines/azure-vm02",
                        }
                    ],
                    "tags": [],
                    "inventory": {},
                    "parentTemplates": [{"name": "Azure Virtual Machine by HTTP"}],
                },
            ],
            [],
            self._make_zabbix_host(hostname="azure-vm02", status="0", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_scope": "azure",
                "azure_vm_resource_id_cf": "azure_resource_id",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 78)
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_non_azure_vm_not_adopted_with_azure_scope(self, mock_api, mock_zabbix_api):
        """Azure-only adoption should not adopt ordinary VMs."""
        platform = MagicMock()
        platform.name = "Ubuntu Linux"
        vm = MockNetboxVM(
            name="linux-vm01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_scope": "azure",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_azure_discovered_vm_adoption_preserves_discovery_owned_fields(
        self, mock_api, mock_zabbix_api
    ):
        """Azure discovered templates force metadata-only sync after adoption."""
        platform = MagicMock()
        platform.name = "Microsoft Azure"
        vm = MockNetboxVM(
            name="azure-vm03",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "azure-vm03",
                    "name": "azure-vm03",
                    "parentTemplates": [{"name": "Azure Virtual Machine by HTTP"}],
                }
            ],
            [],
            self._make_zabbix_host(hostname="azure-vm03", status="1", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_scope": "azure",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_non_esxi_device_not_adopted(self, mock_api, mock_zabbix_api):
        """Non-ESXi device should continue create path when hostid is empty."""
        platform = MagicMock()
        platform.name = "Ubuntu Linux"
        device = MockNetboxDevice(
            name="linux-host01",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)

        syncer = Sync({"adopt_existing_hosts": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.create.assert_called_once()
        self.assertEqual(device.custom_fields["zabbix_hostid"], 1)

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_multiple_name_matches_are_not_adopted(self, mock_api, mock_zabbix_api):
        """Multiple name matches should skip adoption to avoid wrong links."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        device = MockNetboxDevice(
            name="esxi-host02",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        mock_zabbix.host.get.side_effect = [
            [
                {"hostid": "77", "host": "esxi-host02", "name": "esxi-host02"},
                {"hostid": "78", "host": "esxi-host02", "name": "esxi-host02"},
            ],
            [],
            [{"hostid": "77"}],
        ]

        syncer = Sync({"adopt_existing_hosts": True})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertIsNone(device.custom_fields["zabbix_hostid"])
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_metadata_only_mode_skips_status_update_after_adoption(
        self, mock_api, mock_zabbix_api
    ):
        """metadata_only should avoid full consistency updates after adoption."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="esxi-vm02",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "esxi-vm02", "name": "esxi-vm02"}],
            [],
            self._make_zabbix_host(hostname="esxi-vm02", status="1", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "adopt_enrich_mode": "metadata_only",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_full_mode_keeps_status_sync_after_adoption(
        self, mock_api, mock_zabbix_api
    ):
        """full mode should retain existing consistency behavior after adoption."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="esxi-vm03",
            status_label="Active",
            zabbix_hostid=None,
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": "77", "host": "esxi-vm03", "name": "esxi-vm03"}],
            [],
            self._make_zabbix_host(hostname="esxi-vm03", status="1", interface_type=1),
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        mock_zabbix.host.update.assert_called_once_with(hostid=77, status="0")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_repairs_existing_primary_lld_link(
        self, mock_api, mock_zabbix_api
    ):
        """A primary link to VMware LLD is moved before dedicated-host sync."""
        lld_hostid = 77
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-legacy-link",
            status_label="Active",
            zabbix_hostid=lld_hostid,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [{"hostid": str(lld_hostid), "flags": "4"}],
            [],
            [self._make_lld_zabbix_host("vmware-legacy-link")],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        self.assertEqual(vm.custom_fields["vmware_lld_hostid"], lld_hostid)
        mock_zabbix.host.create.assert_called_once()
        self.assertFalse(
            any(
                update.kwargs.get("hostid") == lld_hostid
                for update in mock_zabbix.host.update.call_args_list
            )
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_decommissioning_vmware_lld_primary_link_is_preserved(
        self, mock_api, mock_zabbix_api
    ):
        """Decommissioning migrates a legacy LLD link instead of deleting it."""
        lld_hostid = 77
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-legacy-decommissioned",
            status_label="Decommissioning",
            zabbix_hostid=lld_hostid,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.return_value = [{"hostid": str(lld_hostid), "flags": "4"}]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertIsNone(vm.custom_fields["zabbix_hostid"])
        self.assertEqual(vm.custom_fields["vmware_lld_hostid"], lld_hostid)
        mock_zabbix.host.delete.assert_not_called()
        mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_dual_host_modes_adopt_existing_non_lld_primaries(
        self, mock_api, mock_zabbix_api
    ):
        """Dual-host mode adopts matching dedicated hosts but not LLD hosts."""
        cases = [
            (
                "ESXi device",
                "esxi-existing-primary",
                "VMware ESXi",
                False,
                "vsphere_lld_hostid",
            ),
            (
                "VMware VM",
                "vmware-existing-primary",
                "VMware vSphere",
                True,
                "vmware_lld_hostid",
            ),
        ]

        for source, name, platform_name, is_vm, field_name in cases:
            with self.subTest(source=source):
                platform = MagicMock()
                platform.name = platform_name
                if is_vm:
                    nb_object = MockNetboxVM(
                        name=name,
                        status_label="Active",
                        platform=platform,
                    )
                    vm_mode = True
                else:
                    nb_object = MockNetboxDevice(
                        name=name,
                        status_label="Active",
                        platform=platform,
                    )
                    vm_mode = False
                nb_object.custom_fields[field_name] = None
                self._setup_netbox_mock(
                    mock_api,
                    devices=[] if vm_mode else [nb_object],
                    vms=[nb_object] if vm_mode else [],
                )
                mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=vm_mode)
                existing_host = self._make_zabbix_host(
                    name, interface_type=1 if vm_mode else 2
                )[0]
                existing_host["hostid"] = "42"
                existing_host["flags"] = "0"
                discovered_host = self._make_lld_zabbix_host(name)
                discovered_host["hostid"] = "77"
                mock_zabbix.host.get.side_effect = self._dual_host_lookup_side_effect(
                    name, existing_host, discovered_host
                )
                config = {
                    "adopt_existing_hosts": True,
                    "adopt_scope": "all" if vm_mode else "esxi",
                    "sync_vms": vm_mode,
                    "vm_hostgroup_format": "site/role",
                    "esxi_adopted_hostid_cf": (
                        "vsphere_lld_hostid" if not vm_mode else ""
                    ),
                    "vmware_vm_adopted_hostid_cf": (
                        "vmware_lld_hostid" if vm_mode else ""
                    ),
                }
                syncer = Sync(config)
                syncer.connect(
                    "http://netbox.local",
                    "nb_token",
                    "http://zabbix.local",
                    "user",
                    "pass",
                    None,
                )
                syncer.start()

                self.assertEqual(nb_object.custom_fields["zabbix_hostid"], 42)
                self.assertEqual(nb_object.custom_fields[field_name], 77)
                mock_zabbix.host.create.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_does_not_overwrite_unsafe_lld_link(
        self, mock_api, mock_zabbix_api
    ):
        """Missing or conflicting secondary fields leave both links untouched."""
        for custom_fields in (
            {"zabbix_hostid": 77},
            {"zabbix_hostid": 77, "vmware_lld_hostid": 99},
        ):
            with self.subTest(custom_fields=custom_fields):
                platform = MagicMock()
                platform.name = "VMware vSphere"
                vm = MockNetboxVM(
                    name="vmware-unsafe-link",
                    status_label="Active",
                    platform=platform,
                    custom_fields=custom_fields.copy(),
                )
                self._setup_netbox_mock(mock_api, vms=[vm])
                mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
                mock_zabbix.host.get.return_value = [{"hostid": "77", "flags": "4"}]

                syncer = Sync(
                    {
                        "sync_vms": True,
                        "vm_hostgroup_format": "site/role",
                        "adopt_existing_hosts": True,
                        "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
                    }
                )
                syncer.connect(
                    "http://netbox.local",
                    "nb_token",
                    "http://zabbix.local",
                    "user",
                    "pass",
                    None,
                )
                syncer.start()

                self.assertEqual(vm.custom_fields, custom_fields)
                mock_zabbix.host.create.assert_not_called()
                mock_zabbix.host.update.assert_not_called()
                summary = syncer.last_unsynced_summary
                assert summary is not None
                self.assertIn(
                    "VMware LLD host link is not configured for safe dual-host sync",
                    summary.intentional,
                )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_vm_save_failure_restores_both_host_links(
        self, mock_api, mock_zabbix_api
    ):
        """A failed migration save retains the primary and secondary IDs."""
        platform = MagicMock()
        platform.name = "VMware vSphere"
        vm = MockNetboxVM(
            name="vmware-save-failure",
            status_label="Active",
            zabbix_hostid=77,
            platform=platform,
        )
        vm.custom_fields["vmware_lld_hostid"] = None
        response = MagicMock()
        response.status_code = 400
        response.reason = "Bad Request"
        response.json.return_value = {"custom_fields": ["Invalid custom field."]}
        response.request.body = b'{"custom_fields":{"zabbix_hostid":null}}'
        response.url = "http://netbox.local/api/virtualization/virtual-machines/1/"
        response.text = str(response.json.return_value)

        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.return_value = [{"hostid": "77", "flags": "4"}]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
                "vmware_vm_adopted_hostid_cf": "vmware_lld_hostid",
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        with patch.object(vm, "save", side_effect=NetboxRequestError(response)):
            syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 77)
        self.assertIsNone(vm.custom_fields["vmware_lld_hostid"])
        mock_zabbix.host.create.assert_not_called()
        summary = syncer.last_unsynced_summary
        assert summary is not None
        self.assertEqual(
            summary.failures["external NetBox or Zabbix sync error"],
            ["VM vmware-save-failure"],
        )

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_vmware_lld_match_is_not_adopted_as_primary_without_secondary_field(
        self, mock_api, mock_zabbix_api
    ):
        """An unconfigured VMware LLD match is left for the dedicated host path."""
        platform = MagicMock()
        platform.name = "VMware ESXi"
        vm = MockNetboxVM(
            name="vmware-no-secondary-field",
            status_label="Active",
            platform=platform,
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        mock_zabbix.host.get.side_effect = [
            [
                {
                    "hostid": "77",
                    "host": "vmware-uuid-no-secondary-field",
                    "name": "vmware-no-secondary-field",
                    "flags": "4",
                }
            ],
            [],
            [],
        ]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "adopt_existing_hosts": True,
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        self.assertEqual(vm.custom_fields["zabbix_hostid"], 1)
        mock_zabbix.host.create.assert_called_once()
        mock_zabbix.host.update.assert_not_called()

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_lld_macro_update_preserves_discovery_macros_and_applies_clear_directive(
        self, mock_api, mock_zabbix_api
    ):
        """A context clear removes its macro without dropping unrelated macros."""
        vm = MockNetboxVM(
            name="lld-macro-update",
            status_label="Active",
            zabbix_hostid=77,
            config_context={
                "zabbix": {
                    "templates": ["TestTemplate"],
                    "usermacros": {
                        "{$TOTAL_MEMORY}": "4096",
                        "{$NB_ID}": "new",
                        "{$REMOVE}": {"type": "clear"},
                    },
                }
            },
        )
        self._setup_netbox_mock(mock_api, vms=[vm])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api, vm_mode=True)
        host = self._make_lld_zabbix_host("lld-macro-update")
        host["macros"] = [
            {
                "hostmacroid": "400",
                "macro": "{$TOTAL_MEMORY}",
                "value": "2048",
                "type": "0",
                "description": "LLD value",
                "automatic": "1",
            },
            {
                "hostmacroid": "401",
                "macro": "{$LLD_ONLY}",
                "value": "discovered",
                "type": "0",
                "description": "",
                "automatic": "1",
            },
            {
                "hostmacroid": "402",
                "macro": "{$NB_ID}",
                "value": "old",
                "type": "0",
                "description": "",
                "automatic": "0",
            },
            {
                "hostmacroid": "403",
                "macro": "{$REMOVE}",
                "value": "old",
                "type": "0",
                "description": "",
                "automatic": "0",
            },
        ]
        mock_zabbix.host.get.return_value = [host]

        syncer = Sync(
            {
                "sync_vms": True,
                "vm_hostgroup_format": "site/role",
                "usermacro_sync": "partial",
                "vm_usermacro_map": {},
            }
        )
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        syncer.start()

        macro_update = next(
            update
            for update in mock_zabbix.host.update.call_args_list
            if "macros" in update.kwargs
        )
        macros = macro_update.kwargs["macros"]
        self.assertEqual(
            [macro["macro"] for macro in macros],
            ["{$TOTAL_MEMORY}", "{$LLD_ONLY}", "{$NB_ID}"],
        )
        self.assertEqual(
            [macro["value"] for macro in macros], ["2048", "discovered", "new"]
        )
        self.assertTrue(all("automatic" not in macro for macro in macros))
        self.assertEqual(macros[0]["hostmacroid"], "400")

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_partial_context_clear_removes_only_named_manual_macro(
        self, mock_api, mock_zabbix_api
    ):
        """A clear directive deletes one macro and preserves Zabbix-only peers."""
        device = MockNetboxDevice(
            name="partial-clear-device",
            status_label="Active",
            zabbix_hostid=77,
            config_context={"zabbix": {"usermacros": {"{$REMOVE}": {"type": "clear"}}}},
        )
        self._setup_netbox_mock(mock_api, devices=[device])
        mock_zabbix = self._setup_zabbix_mock(mock_zabbix_api)
        host = self._make_zabbix_host(hostname=device.name, status="0")[0]
        host["macros"] = [
            {
                "hostmacroid": "404",
                "macro": "{$REMOVE}",
                "value": "old",
                "type": "0",
                "description": "",
                "automatic": "0",
            },
            {
                "hostmacroid": "405",
                "macro": "{$ZABBIX_ONLY}",
                "value": "keep",
                "type": "0",
                "description": "",
                "automatic": "0",
            },
        ]
        mock_zabbix.host.get.return_value = [host]

        syncer = Sync({"usermacro_sync": "partial", "device_usermacro_map": {}})
        syncer.connect(
            "http://netbox.local",
            "nb_token",
            "http://zabbix.local",
            "user",
            "pass",
            None,
        )
        with TemporaryDirectory() as temp_dir:
            with patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ):
                syncer.start()
            report = json.loads(
                (Path(temp_dir) / "sync-status.json").read_text(encoding="utf-8")
            )

        macro_update = next(
            update
            for update in mock_zabbix.host.update.call_args_list
            if "macros" in update.kwargs
        )
        self.assertEqual(
            [macro["macro"] for macro in macro_update.kwargs["macros"]],
            ["{$ZABBIX_ONLY}"],
        )
        target = next(item for item in report["targets"] if item["name"] == device.name)
        self.assertEqual(target["zabbix_only_usermacros"], ["{$ZABBIX_ONLY}"])


class TestOntapClusterSync(unittest.TestCase):
    """Validate the adapted virtualization-cluster sync path."""

    def _syncer(self, cluster, attached_devices):
        netbox = MagicMock()
        netbox.extras.custom_fields.filter.return_value = []
        netbox.virtualization.virtual_machines.filter.return_value = []
        netbox.virtualization.clusters.filter.return_value = [cluster]
        netbox.dcim.devices.filter.side_effect = lambda **kwargs: (
            attached_devices if kwargs == {"cluster_id": cluster.id} else []
        )
        netbox.dcim.site_groups.all.return_value = []
        netbox.dcim.regions.all.return_value = []
        netbox.extras.journal_entries = MagicMock()

        zabbix = MagicMock()
        zabbix.version = 7.0
        zabbix.hostgroup.get.return_value = [{"groupid": "1", "name": "TestSite"}]
        zabbix.template.get.return_value = [{"templateid": "1", "name": "TestTemplate"}]
        zabbix.proxy.get.return_value = []
        zabbix.proxygroup.get.return_value = []
        zabbix.host.get.return_value = []
        zabbix.host.create.return_value = {"hostids": ["42"]}

        syncer = Sync({"sync_ontap_clusters": True, "vm_hostgroup_format": "site"})
        syncer.netbox = netbox
        syncer.zabbix = zabbix
        syncer.nb_version = "4.5"
        return syncer, zabbix

    def test_syncs_ontap_cluster_using_custom_field_ip_and_member_site(self):
        cluster = MockNetboxCluster(name="ontap-prod", primary_ip="192.0.2.10/24")
        cluster.config_context = {
            "zabbix": {
                "templates": ["TestTemplate"],
                "additional_interfaces": [
                    {"interface_type": 2, "snmp": {"version": 2}}
                ],
            }
        }
        attached_device = MockNetboxDevice(name="ontap-node-1")
        syncer, zabbix = self._syncer(cluster, [attached_device])

        syncer.start()

        zabbix.host.create.assert_called_once()
        create_kwargs = zabbix.host.create.call_args.kwargs
        self.assertEqual(create_kwargs["host"], "ontap-prod")
        self.assertEqual(create_kwargs["interfaces"][0]["ip"], "192.0.2.10")
        self.assertEqual(
            [interface["type"] for interface in create_kwargs["interfaces"]],
            ["1", 2],
        )
        self.assertEqual(create_kwargs["groups"], [{"groupid": "1"}])
        syncer.netbox.dcim.devices.filter.assert_any_call(cluster_id=cluster.id)

    def test_skips_non_ontap_cluster_types(self):
        cluster = MockNetboxCluster(cluster_type="VMware vSphere")
        syncer, zabbix = self._syncer(cluster, [])

        syncer.start()

        zabbix.host.create.assert_not_called()


class TestCustomFieldFilters(unittest.TestCase):
    """Validate local custom-field regex filtering."""

    def test_regex_search_is_case_insensitive_and_missing_values_pass(self):
        records = [
            SimpleNamespace(
                id=1,
                custom_fields={"environment": "dEv", "owner": "Operations"},
            ),
            SimpleNamespace(
                id=2,
                custom_fields={"environment": "Production", "owner": "Operations"},
            ),
            SimpleNamespace(id=3, custom_fields={"owner": "Operations"}),
            SimpleNamespace(id=4, custom_fields={"environment": None}),
            SimpleNamespace(
                id=5,
                custom_fields={"environment": "Stage", "owner": "Finance"},
            ),
            SimpleNamespace(
                id=6,
                custom_fields={
                    "environment": ["Production", "Stage-east"],
                    "owner": "Operations",
                },
            ),
            SimpleNamespace(
                id=7,
                custom_fields={"environment": "", "owner": "Operations"},
            ),
            SimpleNamespace(id=8, custom_fields={}),
        ]
        endpoint = MagicMock()
        endpoint.filter.return_value = records

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {},
            {"environment": "(Dev|Stage)", "owner": "operations"},
            "device",
        )

        self.assertEqual(
            {record.id for record in selected},
            {1, 3, 4, 6, 7, 8},
        )
        self.assertEqual({record.id for record in candidates}, set(range(1, 9)))
        self.assertEqual(
            {record.id for record in custom_field_excluded},
            {2, 5},
        )
        endpoint.filter.assert_called_once_with()
        endpoint.all.assert_not_called()

    def test_api_filter_exclusions_are_not_custom_field_exclusions(self):
        api_filtered_in = SimpleNamespace(id=1, custom_fields={"environment": "Dev"})
        api_filtered_out = SimpleNamespace(
            id=2, custom_fields={"environment": "Production"}
        )
        endpoint = MagicMock()
        endpoint.filter.return_value = [api_filtered_in]
        endpoint.all.return_value = [api_filtered_in, api_filtered_out]

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {"site": "HQ"},
            {"environment": "Dev"},
            "device",
        )

        self.assertEqual(selected, [api_filtered_in])
        self.assertEqual(candidates, [api_filtered_in, api_filtered_out])
        self.assertEqual(custom_field_excluded, [])

    def test_delta_collection_does_not_expand_to_all_candidates(self):
        recent = SimpleNamespace(id=1, custom_fields={})
        endpoint = MagicMock()
        endpoint.filter.return_value = [recent]

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {"last_updated__gte": "2026-11-26T10:45:00+00:00"},
            object_type="device",
            delta=True,
        )

        self.assertEqual(selected, [recent])
        self.assertEqual(candidates, [recent])
        self.assertEqual(custom_field_excluded, [])
        endpoint.all.assert_not_called()

    def test_delta_collection_unions_config_context_dependencies(self):
        recent = SimpleNamespace(id=1, custom_fields={})
        old_affected = SimpleNamespace(id=2, custom_fields={})
        old_unrelated = SimpleNamespace(id=3, custom_fields={})
        endpoint = MagicMock()

        def filtered(**kwargs):
            if "last_updated__gte" in kwargs:
                return [recent]
            if "role_id" in kwargs:
                return [old_affected]
            return [recent, old_affected, old_unrelated]

        endpoint.filter.side_effect = filtered

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {"name__n": "null", "last_updated__gte": "2026-11-26T10:45:00+00:00"},
            object_type="device",
            delta=True,
            policy_filters={"name__n": "null"},
            dependency_filters=({"role_id": [7]},),
        )

        self.assertEqual({record.id for record in selected}, {1, 2})
        self.assertEqual({record.id for record in candidates}, {1, 2})
        self.assertEqual(custom_field_excluded, [])
        endpoint.all.assert_not_called()

    def test_config_context_dependency_filters_preserve_custom_field_policy(self):
        affected = SimpleNamespace(id=2, custom_fields={"environment": "Production"})
        endpoint = MagicMock()
        endpoint.filter.side_effect = [[affected], [affected], [affected]]

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {"last_updated__gte": "2026-11-26T10:45:00+00:00"},
            {"environment": "Production"},
            "device",
            delta=True,
            policy_filters={},
            dependency_filters=({"tag": ["zabbix"]},),
        )

        self.assertEqual(selected, [affected])
        self.assertEqual(candidates, [affected])
        self.assertEqual(custom_field_excluded, [])

    def test_failed_context_scope_expansion_is_left_for_full_sync(self):
        recent = SimpleNamespace(id=1, custom_fields={})
        endpoint = MagicMock()

        def filtered(**kwargs):
            if "last_updated__gte" in kwargs:
                return [recent]
            if "role_id" in kwargs:
                raise RuntimeError("unsupported relationship")
            return [recent, SimpleNamespace(id=2, custom_fields={})]

        endpoint.filter.side_effect = filtered

        selected, candidates, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {"last_updated__gte": "2026-11-26T10:45:00+00:00"},
            object_type="device",
            delta=True,
            policy_filters={},
            dependency_filters=({"role_id": [7]},),
        )

        self.assertEqual(selected, [recent])
        self.assertEqual(candidates, [recent])
        self.assertEqual(custom_field_excluded, [])

    def test_lazy_context_scope_error_is_left_for_full_sync(self):
        recent = SimpleNamespace(id=1, custom_fields={})
        endpoint = MagicMock()

        def lazy_failure():
            yield SimpleNamespace(id=2, custom_fields={})
            raise RuntimeError("pagination failed")

        def filtered(**kwargs):
            if "last_updated__gte" in kwargs:
                return [recent]
            if "role_id" in kwargs:
                return lazy_failure()
            return [recent]

        endpoint.filter.side_effect = filtered

        selected, candidates, _ = Sync()._collect_filtered_objects(
            endpoint,
            {"last_updated__gte": "2026-11-26T10:45:00+00:00"},
            object_type="device",
            delta=True,
            policy_filters={},
            dependency_filters=({"role_id": [7]},),
        )

        self.assertEqual(selected, [recent])
        self.assertEqual(candidates, [recent])

    def test_invalid_custom_field_regex_fails_before_netbox_query(self):
        endpoint = MagicMock()

        with self.assertRaisesRegex(
            ValueError, "Invalid regex for device custom field 'environment'"
        ):
            Sync()._collect_filtered_objects(
                endpoint,
                {},
                {"environment": "("},
                "device",
            )

        endpoint.filter.assert_not_called()

    def test_global_and_category_patterns_are_anded_for_the_same_field(self):
        records = [
            SimpleNamespace(id=1, custom_fields={"environment": "dEv"}),
            SimpleNamespace(id=2, custom_fields={"environment": "Stage"}),
            SimpleNamespace(id=3, custom_fields={}),
            SimpleNamespace(id=4, custom_fields={"environment": "Production"}),
        ]
        endpoint = MagicMock()
        endpoint.filter.return_value = records

        selected, _, custom_field_excluded = Sync()._collect_filtered_objects(
            endpoint,
            {},
            (
                {"environment": "(Dev|Stage)"},
                {"environment": "Dev"},
            ),
            "device",
        )

        self.assertEqual({record.id for record in selected}, {1, 3})
        self.assertEqual(
            {record.id for record in custom_field_excluded},
            {2, 4},
        )


class TestUnsyncedObjectSummary(unittest.TestCase):
    """Exercise end-of-run reporting for skipped devices and VMs."""

    def _syncer(self, devices=None, vms=None, config=None):
        netbox = MagicMock()
        netbox.extras.custom_fields.filter.return_value = []
        netbox.dcim.devices.filter.return_value = devices or []
        netbox.virtualization.virtual_machines.filter.return_value = vms or []
        netbox.dcim.site_groups.all.return_value = []
        netbox.dcim.regions.all.return_value = []
        netbox.extras.journal_entries = MagicMock()

        zabbix = MagicMock()
        zabbix.version = "7.0"
        zabbix.hostgroup.get.return_value = [
            {"groupid": "1", "name": "TestSite/TestManufacturer/Switch"},
            {"groupid": "2", "name": "TestSite/Switch"},
        ]
        zabbix.template.get.return_value = [{"templateid": "1", "name": "TestTemplate"}]
        zabbix.proxy.get.return_value = []
        zabbix.proxygroup.get.return_value = []
        zabbix.host.get.return_value = []
        zabbix.host.create.return_value = {"hostids": ["42"]}

        syncer = Sync(config)
        syncer.netbox = netbox
        syncer.zabbix = zabbix
        syncer.nb_version = "3.5"
        return syncer

    def test_custom_field_filters_apply_to_every_sync_category(self):
        device = MockNetboxDevice(name="filtered-device")
        device.custom_fields["environment"] = "Production"
        vm = MockNetboxVM(
            name="filtered-vm",
            custom_fields={"zabbix_hostid": None, "environment": "Production"},
        )
        cluster = MockNetboxCluster(name="filtered-cluster")
        cluster.custom_fields["environment"] = "Production"
        tenant = MockNetboxTenant(name="filtered-tenant")
        tenant.custom_fields["environment"] = "Production"
        custom_field_filter = {"environment": "(Dev|Stage)"}
        syncer = self._syncer(
            devices=[device],
            vms=[vm],
            config={
                "sync_vms": True,
                "sync_ontap_clusters": True,
                "sync_azure_subscriptions": True,
                "nb_custom_field_filter": custom_field_filter,
            },
        )
        syncer.netbox.dcim.devices.all.return_value = [device]
        syncer.netbox.virtualization.virtual_machines.all.return_value = [vm]
        syncer.netbox.virtualization.clusters.filter.return_value = [cluster]
        syncer.netbox.virtualization.clusters.all.return_value = [cluster]
        syncer.netbox.tenancy.tenants.filter.return_value = [tenant]
        syncer.netbox.tenancy.tenants.all.return_value = [tenant]

        with (
            TemporaryDirectory() as temp_dir,
            patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ),
        ):
            self.assertTrue(syncer.start())

        targets = syncer.last_status_report.document()["targets"]
        self.assertEqual(len(targets), 4)
        self.assertTrue(
            all(target["sync_result"] == "excluded_by_filter" for target in targets)
        )
        syncer.netbox.tenancy.tenants.filter.assert_called_once_with(tag="azure")

    def test_delta_sync_filters_devices_and_vms_and_skips_full_cleanup(self):
        device = MockNetboxDevice(name="recent-device")
        vm = MockNetboxVM(name="recent-vm")
        syncer = self._syncer(
            devices=[device],
            vms=[vm],
            config={
                "delta_sync_minutes": 15,
                "sync_vms": True,
                "sync_ontap_clusters": True,
                "sync_azure_subscriptions": True,
                "cleanup_deleted_hosts": True,
            },
        )
        fixed_now = datetime(2026, 11, 26, 11, 0, tzinfo=UTC)
        syncer.zabbix.version = 7.0

        with (
            TemporaryDirectory() as temp_dir,
            patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ),
            patch("netbox_zabbix_sync.modules.core.datetime") as mock_datetime,
            patch.object(syncer, "_cleanup_deleted_hosts") as cleanup,
        ):
            mock_datetime.now.return_value = fixed_now
            self.assertTrue(syncer.start())

        cutoff = "2026-11-26T10:45:00+00:00"
        syncer.netbox.dcim.devices.filter.assert_called_once_with(
            name__n="null",
            last_updated__gte=cutoff,
        )
        syncer.netbox.virtualization.virtual_machines.filter.assert_called_once_with(
            name__n="null",
            last_updated__gte=cutoff,
        )
        syncer.netbox.dcim.devices.all.assert_not_called()
        syncer.netbox.virtualization.virtual_machines.all.assert_not_called()
        syncer.netbox.virtualization.clusters.filter.assert_not_called()
        syncer.netbox.tenancy.tenants.filter.assert_not_called()
        cleanup.assert_not_called()
        report = syncer.last_status_report.document()
        self.assertEqual(report["mode"], "delta")
        self.assertEqual(report["cutoff"], cutoff)
        self.assertEqual(
            {target["name"] for target in report["targets"]},
            {"recent-device", "recent-vm"},
        )

    def test_changed_context_expands_previous_and_current_role_scopes(self):
        syncer = self._syncer(config={"delta_sync_minutes": 15})
        current = SimpleNamespace(
            id=10,
            is_active=True,
            roles=[SimpleNamespace(id=8)],
            sites=[],
            tags=[],
        )
        syncer.netbox.extras.config_contexts.filter.return_value = [current]
        syncer.netbox.core.object_changes.filter.return_value = [
            SimpleNamespace(
                changed_object_id=10,
                prechange_data={
                    "is_active": True,
                    "roles": [{"id": 7}],
                    "sites": [],
                    "tags": [],
                },
                postchange_data={
                    "is_active": True,
                    "roles": [{"id": 8}],
                    "sites": [],
                    "tags": [],
                },
            )
        ]

        device_filters, vm_filters, all_devices, all_vms = (
            syncer._delta_config_context_scopes("2026-11-26T10:45:00+00:00")
        )

        self.assertEqual(
            {repr(scope) for scope in device_filters},
            {"{'role_id': [7]}", "{'role_id': [8]}"},
        )
        self.assertEqual(
            {repr(scope) for scope in vm_filters},
            {"{'role_id': [7]}", "{'role_id': [8]}"},
        )
        self.assertFalse(all_devices)
        self.assertFalse(all_vms)

    def test_changed_context_without_prior_scope_is_left_for_full_sync(self):
        syncer = self._syncer(config={"delta_sync_minutes": 15})
        syncer.netbox.extras.config_contexts.filter.return_value = [
            SimpleNamespace(
                id=10,
                is_active=True,
                roles=[SimpleNamespace(id=8)],
                tags=[],
            )
        ]
        syncer.netbox.core.object_changes.filter.side_effect = RuntimeError(
            "unsupported endpoint"
        )

        _, _, all_devices, all_vms = syncer._delta_config_context_scopes(
            "2026-11-26T10:45:00+00:00"
        )

        self.assertFalse(all_devices)
        self.assertFalse(all_vms)

    def test_unavailable_context_history_does_not_expand_delta_records(self):
        syncer = self._syncer(config={"delta_sync_minutes": 15})
        syncer.netbox.extras.config_contexts.filter.return_value = []
        syncer.netbox.core.object_changes.filter.side_effect = RuntimeError(
            "unsupported endpoint"
        )

        device_filters, vm_filters, all_devices, all_vms = (
            syncer._delta_config_context_scopes("2026-11-26T10:45:00+00:00")
        )

        self.assertEqual(device_filters, [])
        self.assertEqual(vm_filters, [])
        self.assertFalse(all_devices)
        self.assertFalse(all_vms)

    def test_device_type_only_context_is_not_global_for_vms(self):
        syncer = self._syncer(config={"delta_sync_minutes": 15})
        syncer.netbox.extras.config_contexts.filter.return_value = [
            SimpleNamespace(
                id=10,
                is_active=True,
                device_types=[SimpleNamespace(id=6)],
                roles=[],
                tags=[],
            )
        ]
        syncer.netbox.core.object_changes.filter.return_value = [
            SimpleNamespace(
                changed_object_id=10,
                prechange_data={
                    "is_active": True,
                    "device_types": [{"id": 5}],
                },
                postchange_data={
                    "is_active": True,
                    "device_types": [{"id": 6}],
                },
            )
        ]

        device_filters, vm_filters, all_devices, all_vms = (
            syncer._delta_config_context_scopes("2026-11-26T10:45:00+00:00")
        )

        self.assertEqual(
            {repr(scope) for scope in device_filters},
            {"{'device_type_id': [5]}", "{'device_type_id': [6]}"},
        )
        self.assertEqual(vm_filters, [])
        self.assertFalse(all_devices)
        self.assertFalse(all_vms)

    def test_context_history_tag_ids_are_resolved_to_slugs(self):
        syncer = self._syncer(config={"delta_sync_minutes": 15})
        syncer.netbox.extras.config_contexts.filter.return_value = [
            SimpleNamespace(
                id=10,
                is_active=True,
                roles=[],
                tags=[SimpleNamespace(id=16, slug="operations")],
            )
        ]
        syncer.netbox.core.object_changes.filter.return_value = [
            SimpleNamespace(
                changed_object_id=10,
                prechange_data={"is_active": True, "tags": [15]},
                postchange_data={"is_active": True, "tags": [16]},
            )
        ]
        syncer.netbox.extras.tags.filter.return_value = [
            SimpleNamespace(id=15, slug="development"),
            SimpleNamespace(id=16, slug="operations"),
        ]

        device_filters, vm_filters, all_devices, all_vms = (
            syncer._delta_config_context_scopes("2026-11-26T10:45:00+00:00")
        )

        self.assertEqual(
            {repr(scope) for scope in device_filters},
            {"{'tag': ['development']}", "{'tag': ['operations']}"},
        )
        self.assertEqual(
            {repr(scope) for scope in vm_filters},
            {"{'tag': ['development']}", "{'tag': ['operations']}"},
        )
        self.assertFalse(all_devices)
        self.assertFalse(all_vms)

    def test_full_sync_retains_complete_candidates_and_cleanup(self):
        syncer = self._syncer()

        with (
            TemporaryDirectory() as temp_dir,
            patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ),
            patch.object(syncer, "_cleanup_deleted_hosts") as cleanup,
        ):
            self.assertTrue(syncer.start())

        cleanup.assert_called_once()
        self.assertEqual(
            syncer.last_status_report.document()["mode"],
            "full",
        )

    def test_custom_field_exclusion_cleans_owned_host_and_updates_status(self):
        device = MockNetboxDevice(name="filtered-device", zabbix_hostid=101)
        device.custom_fields["zabbix_oob_hostid"] = 102
        device.custom_fields["environment"] = "Production"
        syncer = self._syncer(
            devices=[device],
            config={
                "nb_device_custom_field_filter": {"environment": "Dev"},
                "cleanup_deleted_hosts": True,
                "cleanup_instance_id": "deployment-a",
            },
        )
        syncer.netbox.dcim.devices.all.return_value = [device]
        syncer.zabbix.host.get.return_value = [
            {
                "hostid": "101",
                "host": "filtered-device",
                "flags": "0",
                "tags": [
                    {"tag": CLEANUP_INSTANCE_TAG, "value": "deployment-a"},
                    {"tag": CLEANUP_SOURCE_TAG, "value": "device:1"},
                ],
            },
            {
                "hostid": "102",
                "host": "filtered-device-oob",
                "flags": "0",
                "tags": [
                    {"tag": CLEANUP_INSTANCE_TAG, "value": "deployment-a"},
                    {"tag": CLEANUP_SOURCE_TAG, "value": "device-oob:1"},
                ],
            },
        ]

        with (
            TemporaryDirectory() as temp_dir,
            patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ),
        ):
            self.assertTrue(syncer.start())

        self.assertEqual(
            syncer.zabbix.host.delete.call_args_list[0].args,
            ("101",),
        )
        self.assertEqual(
            syncer.zabbix.host.delete.call_args_list[1].args,
            ("102",),
        )
        self.assertIsNone(device.custom_fields["zabbix_hostid"])
        self.assertIsNone(device.custom_fields["zabbix_oob_hostid"])
        targets = syncer.last_status_report.document()["targets"]
        self.assertEqual(len(targets), 2)
        self.assertEqual(
            {target["type"] for target in targets},
            {"device", "device_oob"},
        )
        self.assertTrue(all(target["sync_result"] == "removed" for target in targets))
        self.assertTrue(
            all("custom-field filter" in target["reason"] for target in targets)
        )

    def test_reports_missing_primary_ip_for_device(self):
        device = MockNetboxDevice(name="no-primary-ip")
        device.primary_ip = None
        syncer = self._syncer(devices=[device])

        syncer.start()

        self.assertEqual(
            syncer.last_unsynced_summary.failures["no primary IP"],
            ["Device no-primary-ip"],
        )

    def test_reports_missing_zabbix_context_for_vm(self):
        vm = MockNetboxVM(name="no-zabbix-context", config_context={})
        syncer = self._syncer(
            vms=[vm], config={"sync_vms": True, "vm_hostgroup_format": "site/role"}
        )

        syncer.start()

        self.assertEqual(
            syncer.last_unsynced_summary.failures["missing Zabbix config context"],
            ["VM no-zabbix-context"],
        )

    def test_reports_oob_and_lifecycle_skips_separately(self):
        device = MockNetboxDevice(
            name="retired-router",
            status_label="Decommissioning",
            config_context={"zabbix": {"oob": {}}},
        )
        syncer = self._syncer(devices=[device])

        syncer.start()

        self.assertEqual(
            syncer.last_unsynced_summary.failures["missing OOB IP"],
            ["Device OOB retired-router-oob"],
        )
        self.assertEqual(
            syncer.last_unsynced_summary.intentional[
                "excluded due to NetBox status Decommissioning"
            ],
            ["Device retired-router"],
        )
        report_targets = {
            target["type"]: target
            for target in syncer.last_status_report.document()["targets"]
        }
        self.assertEqual(report_targets["device"]["sync_result"], "skipped")
        self.assertEqual(report_targets["device_oob"]["sync_result"], "failed")
        self.assertEqual(report_targets["device_oob"]["reason"], "missing OOB IP")

    def test_logs_zero_count_summary(self):
        summary = UnsyncedSummary()

        with self.assertLogs("NetBox-Zabbix-sync", level="WARNING") as log_context:
            summary.log(logger)

        self.assertIn("no unsynced devices, VMs, or OOB imports", log_context.output[0])

    def test_records_unclassified_sync_errors(self):
        syncer = Sync()
        summary = UnsyncedSummary()

        syncer._record_sync_error(summary, "Device unexpected", SyncError("unexpected"))

        self.assertEqual(
            summary.failures["unclassified sync error"], ["Device unexpected"]
        )

    def test_json_report_includes_filter_exclusions_for_enabled_categories(self):
        device = MockNetboxDevice(
            device_id=1,
            name="filtered-device",
            zabbix_hostid=81,
            config_context={"zabbix": {"oob": {"name_prefix": "mgmt-"}}},
        )
        device.custom_fields["zabbix_oob_hostid"] = 82
        vm = MockNetboxVM(vm_id=2, name="filtered-vm", zabbix_hostid=83)
        cluster = MockNetboxCluster(
            cluster_id=3, name="filtered-ontap", zabbix_hostid=84
        )
        tenant = MockNetboxTenant(tenant_id=4, name="untagged-tenant", zabbix_hostid=85)
        syncer = self._syncer(
            config={
                "nb_device_filter": {"name": "selected-device"},
                "sync_vms": True,
                "nb_vm_filter": {"name": "selected-vm"},
                "sync_ontap_clusters": True,
                "nb_ontap_cluster_filter": {"name": "selected-ontap"},
                "sync_azure_subscriptions": True,
                "azure_tag": "azure",
            }
        )
        syncer.netbox.dcim.devices.all.return_value = [device]
        syncer.netbox.dcim.devices.filter.return_value = []
        syncer.netbox.virtualization.virtual_machines.all.return_value = [vm]
        syncer.netbox.virtualization.virtual_machines.filter.return_value = []
        syncer.netbox.virtualization.clusters.all.return_value = [cluster]
        syncer.netbox.virtualization.clusters.filter.return_value = []
        syncer.netbox.tenancy.tenants.all.return_value = [tenant]
        syncer.netbox.tenancy.tenants.filter.return_value = []
        syncer.zabbix.host.get.return_value = [
            {"hostid": str(hostid), "status": status}
            for hostid, status in (
                (81, "0"),
                (82, "1"),
                (83, "0"),
                (84, "1"),
                (85, "0"),
            )
        ]
        syncer.zabbix.hostinterface.get.return_value = [
            {
                "hostid": str(hostid),
                "interfaceid": str(hostid + 100),
                "type": 1,
                "available": 1,
            }
            for hostid in range(81, 86)
        ]

        with TemporaryDirectory() as temp_dir:
            with patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ):
                self.assertTrue(syncer.start())

            report_path = Path(temp_dir) / "sync-status.json"
            report = json.loads(report_path.read_text(encoding="utf-8"))

        targets = {target["name"]: target for target in report["targets"]}
        self.assertEqual(
            set(targets),
            {
                "filtered-device",
                "mgmt-filtered-device",
                "filtered-vm",
                "filtered-ontap",
                "untagged-tenant",
            },
        )
        self.assertTrue(
            all(
                target["sync_result"] == "excluded_by_filter"
                for target in targets.values()
            )
        )
        self.assertEqual(targets["filtered-device"]["netbox_status"], "Active")
        self.assertEqual(targets["filtered-device"]["zabbix_enabled"], "enabled")
        self.assertEqual(targets["mgmt-filtered-device"]["zabbix_enabled"], "disabled")
        self.assertEqual(
            targets["filtered-vm"]["zabbix_interfaces"][0]["availability"], 1
        )
        self.assertIsNone(targets["untagged-tenant"]["netbox_status"])
        syncer.netbox.virtualization.virtual_machines.filter.assert_called_once_with(
            name="selected-vm"
        )
        syncer.netbox.tenancy.tenants.filter.assert_called_once_with(tag="azure")

    def test_disabled_categories_are_not_added_to_report(self):
        syncer = self._syncer()

        with TemporaryDirectory() as temp_dir:
            with patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ):
                syncer.start()
            report = json.loads(
                (Path(temp_dir) / "sync-status.json").read_text(encoding="utf-8")
            )

        self.assertEqual(report["targets"], [])
        syncer.netbox.virtualization.virtual_machines.all.assert_not_called()
        syncer.netbox.virtualization.clusters.all.assert_not_called()
        syncer.netbox.tenancy.tenants.all.assert_not_called()

    def test_report_write_failure_does_not_fail_the_sync(self):
        syncer = self._syncer()

        with (
            TemporaryDirectory() as temp_dir,
            patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ),
            patch(
                "netbox_zabbix_sync.modules.status_report.SyncStatusReport.write",
                side_effect=PermissionError("read-only directory"),
            ),
            self.assertLogs("NetBox-Zabbix-sync", level="ERROR") as log_context,
        ):
            self.assertTrue(syncer.start())

        self.assertTrue(
            any(
                "Unable to write sync-status.json" in message
                for message in log_context.output
            )
        )

    def test_json_report_includes_final_status_for_synced_device(self):
        device = MockNetboxDevice(device_id=11, name="synced-router")
        syncer = self._syncer(devices=[device], config={"usermacro_sync": "partial"})
        syncer.zabbix.version = 7.0
        syncer.zabbix.host.create.return_value = {"hostids": ["42"]}
        syncer.zabbix.hostinterface.get.return_value = [
            {
                "hostid": "42",
                "interfaceid": "91",
                "type": 2,
                "available": 2,
            }
        ]

        with TemporaryDirectory() as temp_dir:
            with patch(
                "netbox_zabbix_sync.modules.core.Path.cwd",
                return_value=Path(temp_dir),
            ):
                self.assertTrue(syncer.start())
            report = json.loads(
                (Path(temp_dir) / "sync-status.json").read_text(encoding="utf-8")
            )

        target = next(item for item in report["targets"] if item["name"] == device.name)
        self.assertEqual(target["sync_result"], "synced")
        self.assertEqual(target["netbox_status"], "Active")
        self.assertEqual(target["zabbix_enabled"], "enabled")
        self.assertEqual(target["zabbix_hostid"], "42")
        self.assertEqual(
            target["zabbix_interfaces"],
            [{"interfaceid": "91", "type": 2, "availability": 2}],
        )
        self.assertEqual(target["zabbix_only_usermacros"], [])


class TestRoleTraversal(unittest.TestCase):
    """traverse_roles reaches the hostgroup through the whole sync.

    Sync.start() fetches dcim.device_roles once and hands it to every host;
    a role nested two levels deep lands in Zabbix as its full path only when
    the flag is on. The Zabbix fake serves exactly the expected group, so a
    host linked to groupid 1 got the right name.
    """

    def setUp(self):
        self.netbox = FakeNetBox()
        network = self.netbox.role("Network")
        switching = self.netbox.role("Switching", parent=network)
        self.device = self.netbox.device(
            "sw01", role=self.netbox.role("Access", parent=switching)
        )

    def sync(self, mock_api, mock_zabbix_api, traverse, expected_group):
        netbox_mock(mock_api, self.netbox, devices=[self.device])
        zabbix = zabbix_mock(mock_zabbix_api, hostgroup=expected_group)
        syncer = Sync({"hostgroup_format": "role", "traverse_roles": traverse})
        connect(syncer)
        syncer.start()
        return zabbix

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_full_role_path_when_enabled(self, mock_api, mock_zabbix_api):
        zabbix = self.sync(mock_api, mock_zabbix_api, True, "Network/Switching/Access")
        mock_api.return_value.dcim.device_roles.all.assert_called_once_with()
        # The leaf group exists; its parents are created so Zabbix shows a tree
        created = {c.kwargs["name"] for c in zabbix.hostgroup.create.call_args_list}
        self.assertEqual(created, {"Network", "Network/Switching"})
        groups = zabbix.host.create.call_args.kwargs["groups"]
        self.assertEqual(groups, [{"groupid": "1"}])

    @patch("netbox_zabbix_sync.modules.core.RetryingZabbixAPI")
    @patch("netbox_zabbix_sync.modules.core.RetryingNetBoxAPI")
    def test_leaf_role_when_disabled(self, mock_api, mock_zabbix_api):
        zabbix = self.sync(mock_api, mock_zabbix_api, False, "Access")
        zabbix.hostgroup.create.assert_not_called()
        groups = zabbix.host.create.call_args.kwargs["groups"]
        self.assertEqual(groups, [{"groupid": "1"}])
