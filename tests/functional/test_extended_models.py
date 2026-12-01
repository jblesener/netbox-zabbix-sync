"""Extended NetBox records and the fields they expose to the sync.

NetBox serves related objects on a device in a *nested* form carrying only a
handful of fields. Site records are always expanded. `extended_virtual_chassis`
and `extended_ips` optionally do the same for their corresponding nested
records, trading extra API requests for the rest of the fields.

This is the one group of features a mocked test cannot express an opinion
about, in either direction:

- A DummyNB has whatever fields the test gave it, so a mocked map over
  `site/latitude` passes whether or not the flag is on. The flag's entire
  effect is on data that arrives from NetBox.
- Which fields are nested and which are not is NetBox's decision, and it
  changes between versions. `primary_ip4.dns_name`, for one, is nested
  already -- so extending IPs is *not* what makes DNS available, despite that
  being the documented reason for the setting.

Two behaviours found while writing these are worth knowing before reading on,
because they are why the tests are not the symmetrical off/on pairs you would
expect. Both come from one pynetbox detail: a nested `Record` lazily fetches
its full details on *attribute* access (`site.latitude`), but `Record[key]`
is `dict(self)[key]` and does no such thing.

1. `field_mapper` walks with `value[item]` (tools.py:147), so a mapped field
   NetBox did not nest is never lazily fetched. It maps to "" like an empty
   value rather than to its real value -- see
   `test_unextended_mapped_field_maps_to_empty_string`.
2. Hostgroup generation also lazily fetches site details, but it runs after
   field mapping. Core therefore preloads every site record before mapping.
"""

from urllib.parse import urlparse

from tests.functional.bootstrap.seed_netbox import SITE_LATITUDE, SITE_LONGITUDE
from tests.functional.conftest import macro_values

INVENTORY_MANUAL_CONFIG = {"inventory_sync": True, "inventory_mode": "manual"}

# Devices synced by test_site_costs_one_fetch_per_host_either_way, which
# expects the site to be fetched exactly once for each of them.
SYNCED_HOSTS = 2


def site_detail_requests(exchanges, site_id: int):
    """The recorded requests that fetched this site's full details."""
    path = f"/api/dcim/sites/{site_id}/"
    return [ex for ex in exchanges if urlparse(ex.url).path == path]


# --- the mapped-but-absent field --------------------------------------------


def test_unextended_mapped_field_maps_to_empty_string(
    device_factory, virtual_chassis_factory, run_sync, zabbix_host
):
    """A field that needs extending, mapped without it, maps to "".

    `virtual_chassis/domain` is not on the nested chassis, and the flag that
    would fetch it is off -- the same shape as a user who copied a map out of
    the wiki and forgot the setting, or who upgraded into a NetBox that nests
    one field fewer.

    `field_mapper` indexes rather than getattrs, so it never triggers
    pynetbox's lazy fetch and the field is simply missing. It is treated like a
    field that is present but empty: an empty inventory value, host synced.
    Before tools.py:148-151 caught the KeyError, it escaped `Sync.start()` and
    ended the run, leaving every host queued behind this one unsynced.
    """
    device = device_factory(address="10.0.0.130/24")
    virtual_chassis_factory(device, domain="chassis.example.com")

    run_sync(
        device.name,
        **INVENTORY_MANUAL_CONFIG,
        device_inventory_map={"virtual_chassis/domain": "chassis", "name": "name"},
    )

    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["chassis"] == ""


# --- site properties ---------------------------------------------------------


def test_site_is_fetched_before_mapping(
    device_factory, seeded, sync_runner, netbox_requests, zabbix_host
):
    """A map can use all site properties without extra configuration.

    The nested site omits latitude, so core loads full site details before the
    inventory mapper walks `site/latitude`. Hostgroup generation reuses that
    request.

    This is pinned so a future change in pynetbox's lazy loading cannot make
    mappings silently receive empty values.
    """
    device = device_factory(address="10.0.0.100/24")

    sync_runner(
        device_filter={"name": device.name},
        **INVENTORY_MANUAL_CONFIG,
        device_inventory_map={"site/latitude": "location_lat", "name": "name"},
    )

    assert site_detail_requests(netbox_requests, seeded["site"].id)
    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["location_lat"] == SITE_LATITUDE


def test_site_geo_is_synced_automatically(device_factory, run_sync, zabbix_host):
    """Full site data is available to inventory and other downstream consumers."""
    device = device_factory(address="10.0.0.101/24")

    run_sync(
        device.name,
        **INVENTORY_MANUAL_CONFIG,
        device_inventory_map={
            "site/latitude": "location_lat",
            "site/longitude": "location_lon",
            "name": "name",
        },
    )

    host = zabbix_host(device.name)
    assert host is not None
    inventory = host["inventory"]
    assert inventory["location_lat"] == SITE_LATITUDE
    assert inventory["location_lon"] == SITE_LONGITUDE


def test_site_costs_one_fetch_per_host(
    device_factory, seeded, sync_runner, netbox_requests, zabbix_host
):
    """The site is fetched once per host.

    Later hostgroup and proxy lookups reuse the Record, so preloading does not
    duplicate the request.
    """
    first = device_factory(address="10.0.0.102/24")
    second = device_factory(address="10.0.0.103/24")

    sync_runner(
        device_filter={"name": [first.name, second.name]},
        **INVENTORY_MANUAL_CONFIG,
        device_inventory_map={"site/latitude": "location_lat", "name": "name"},
    )

    assert zabbix_host(first.name) is not None
    assert zabbix_host(second.name) is not None
    assert len(site_detail_requests(netbox_requests, seeded["site"].id)) == SYNCED_HOSTS


# --- extended_virtual_chassis -----------------------------------------------


def test_virtual_chassis_name_needs_no_extension(
    device_factory, virtual_chassis_factory, run_sync, zabbix_host
):
    """The default map's `virtual_chassis/name` works with the flag off.

    Worth pinning: it means the default configuration is not silently relying
    on a setting that defaults to False. `name` is nested; `domain` is not,
    which is the next test.
    """
    device = device_factory(address="10.0.0.110/24")
    vc = virtual_chassis_factory(device, domain="chassis.example.com")

    run_sync(device.name, **INVENTORY_MANUAL_CONFIG)

    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["chassis"] == vc.name


def test_chassis_domain_synced_with_extended_virtual_chassis(
    device_factory, virtual_chassis_factory, run_sync, zabbix_host
):
    """extended_virtual_chassis makes the chassis' own fields mappable."""
    device = device_factory(address="10.0.0.112/24")
    virtual_chassis_factory(device, domain="chassis.example.com")

    run_sync(
        device.name,
        **INVENTORY_MANUAL_CONFIG,
        extended_virtual_chassis=True,
        device_inventory_map={"virtual_chassis/domain": "chassis", "name": "name"},
    )

    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["chassis"] == "chassis.example.com"


def test_chassis_members_available_to_jinja_when_extended(
    device_factory, virtual_chassis_factory, sync_runner, zabbix_host
):
    """The extended chassis carries its members, which Jinja can walk.

    `members` is absent from the nested chassis entirely, so this is the
    feature at its most useful: building a macro out of NetBox relations that
    the device itself does not carry. core.py:404-407 extends each member too,
    which is what lets the template reach a member's own fields.
    """
    master = device_factory(
        address="10.0.0.113/24",
        config_context={
            "zabbix": {
                "usermacros": {
                    "{$CHASSIS_MEMBERS}": "{{ data.virtual_chassis.members | length }}"
                }
            }
        },
    )
    member = device_factory(address="10.0.0.114/24")
    virtual_chassis_factory(master, member)

    sync_runner(
        device_filter={"name": master.name},
        extended_virtual_chassis=True,
        render_config_context=True,
        usermacro_sync=True,
        device_usermacro_map={},
    )

    host = zabbix_host(master.name)
    assert host is not None
    assert macro_values(host)["{$CHASSIS_MEMBERS}"] == "2"


def test_clustering_promotes_master_to_chassis_name(
    device_factory, virtual_chassis_factory, sync_runner, zabbix_host
):
    """With clustering on, the chassis syncs as one host named for the chassis.

    A stack of switches is one monitored thing, not N. The master is promoted
    to the chassis name (device.py:57) and the secondary member gets no host of
    its own -- assert both, since a sync that created nothing would satisfy
    only the second.
    """
    master = device_factory(address="10.0.0.115/24")
    member = device_factory(address="10.0.0.116/24")
    vc = virtual_chassis_factory(master, member)

    sync_runner(device_filter={"name": [master.name, member.name]}, clustering=True)

    assert zabbix_host(vc.name) is not None, "master was not promoted to chassis name"
    assert zabbix_host(master.name) is None, "master synced under its own name too"
    assert zabbix_host(member.name) is None, "secondary member got its own host"


# --- extended_ips -----------------------------------------------------------


def test_ip_status_synced_with_extended_ips(device_factory, run_sync, zabbix_host):
    """extended_ips exposes the IP's own fields to the maps.

    `status` is not nested on an IP, so this needs the flag -- unlike
    `dns_name`, which is nested and needs nothing, despite DNS being the
    documented reason for the setting. Without the flag this map yields "";
    that is `test_unextended_mapped_field_maps_to_empty_string`.
    """
    device = device_factory(address="10.0.0.121/24")

    run_sync(
        device.name,
        **INVENTORY_MANUAL_CONFIG,
        extended_ips=True,
        device_inventory_map={"primary_ip4/status/label": "notes", "name": "name"},
    )

    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["notes"] == "Active"


def test_oob_ip_address_needs_no_extension(device_factory, run_sync, zabbix_host):
    """The default map's `oob_ip/address` works without extended_ips.

    The nested IP carries its address, so the default inventory map is not
    quietly dependent on a flag that defaults to False.
    """
    device = device_factory(address="10.0.0.122/24", oob_address="192.168.1.122/24")

    run_sync(device.name, **INVENTORY_MANUAL_CONFIG)

    host = zabbix_host(device.name)
    assert host is not None
    assert host["inventory"]["oob_ip"] == "192.168.1.122/24"


def test_dns_name_used_for_interface_when_preferred(
    device_factory, run_sync, zabbix_host
):
    """prefer_dns points the Zabbix interface at the IP's DNS name.

    Included here because it is the behaviour extended_ips is documented to
    enable, and it turns out to need neither the flag nor an extra request:
    dns_name is nested. The interface flips to useip=0 and Zabbix monitors the
    name (interface.py:17).
    """
    device = device_factory(address="10.0.0.123/24", dns_name="host123.example.com")

    run_sync(device.name, prefer_dns=True)

    host = zabbix_host(device.name)
    assert host is not None
    interface = host["interfaces"][0]
    assert interface["useip"] == "0", "interface still uses the IP despite prefer_dns"
    assert interface["dns"] == "host123.example.com"
