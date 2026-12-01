"""
Module for parsing configuration from the top level config.py file
"""

from importlib import util
from logging import getLogger
from os import environ, path
from pathlib import Path

logger = getLogger(__name__)

# PLEASE NOTE: This is a defaults config file. Please do NOT make any edits in this file!
# You should create your own config.py and it will overwrite the default config.

DEFAULT_CONFIG = {
    "delta_sync_minutes": 0,
    "templates_config_context": False,
    "templates_config_context_overrule": False,
    "template_cf": "zabbix_template",
    "device_cf": "zabbix_hostid",
    "oob_device_cf": "zabbix_oob_hostid",
    "fqdn_domain_cf": "management_domain",
    "proxy_cf": False,
    "proxy_group_cf": False,
    "clustering": False,
    "oob_sync": False,
    "create_hostgroups": True,
    "create_journal": False,
    "sync_status_instance_id": "",
    "sync_vms": False,
    "sync_ontap_clusters": False,
    "nb_ontap_cluster_filter": {"name__n": "null"},
    "ontap_cluster_primary_ip_cf": "primary_ip",
    "sync_azure_subscriptions": False,
    "azure_tag": "azure",
    "azure_subscription_id_cf": "azure_subscription_id",
    "azure_tenant_id_cf": "azure_tenant_id",
    "azure_zabbix_hostid_cf": "zabbix_hostid",
    "azure_template": "Azure by HTTP",
    "azure_hostgroup": "Azure/Subscriptions",
    "azure_app_id_vault": "",
    "azure_password_vault": "",
    "azure_vm_platform_keywords": ["azure"],
    "azure_vm_discovered_templates": ["Azure Virtual Machine by HTTP"],
    "azure_vm_resource_id_cf": "",
    "sync_devices": True,
    "vm_hostgroup_format": "cluster_type/cluster/role",
    "vm_hostgroup_fallback": "MissingGroup",
    "adopt_existing_hosts": False,
    "adopt_scope": "esxi",
    "adopt_for_vms": True,
    "adopt_enrich_mode": "full",
    "adopt_fqdn_normalization": False,
    "esxi_adopted_hostid_cf": "",
    "vmware_vm_adopted_hostid_cf": "",
    "sync_lld_hostgroups": False,
    "full_proxy_sync": False,
    "zabbix_device_removal": ["Decommissioning", "Inventory"],
    "zabbix_device_disable": ["Offline", "Planned", "Staged", "Failed"],
    "hostgroup_format": "site/manufacturer/role",
    "traverse_regions": False,
    "traverse_site_groups": False,
    "nb_custom_field_filter": {},
    "traverse_roles": False,
    "nb_device_filter": {"name__n": "null"},
    "nb_device_custom_field_filter": {},
    "nb_vm_filter": {"name__n": "null"},
    "nb_vm_custom_field_filter": {},
    "nb_ontap_cluster_custom_field_filter": {},
    "nb_azure_subscription_custom_field_filter": {},
    "inventory_mode": "disabled",
    "inventory_sync": False,
    "extended_virtual_chassis": False,
    "extended_ips": False,
    "prefer_dns": False,
    "preferred_ip": "auto",
    "device_inventory_map": {
        "asset_tag": "asset_tag",
        "virtual_chassis/name": "chassis",
        "status/label": "deployment_status",
        "location/name": "location",
        "latitude": "location_lat",
        "longitude": "location_lon",
        "comments": "notes",
        "name": "name",
        "rack/name": "site_rack",
        "serial": "serialno_a",
        "device_type/model": "type",
        "device_type/manufacturer/name": "vendor",
        "oob_ip/address": "oob_ip",
    },
    "vm_inventory_map": {
        "status/label": "deployment_status",
        "comments": "notes",
        "name": "name",
    },
    "usermacro_sync": False,
    "device_usermacro_map": {
        "serial": "{$HW_SERIAL}",
        "role/name": "{$DEV_ROLE}",
        "display_url": "{$NB_URL}",
        "id": "{$NB_ID}",
    },
    "vm_usermacro_map": {
        "memory": "{$TOTAL_MEMORY}",
        "role/name": "{$DEV_ROLE}",
        "display_url": "{$NB_URL}",
        "id": "{$NB_ID}",
    },
    "tag_sync": False,
    "tag_lower": True,
    "tag_name": "NetBox",
    "tag_value": "name",
    # Opt-in cleanup of hosts whose NetBox object no longer exists.  The
    # instance ID namespaces ownership when several deployments use Zabbix.
    "cleanup_deleted_hosts": False,
    "cleanup_instance_id": "default",
    "clear_stale_zabbix_hostids": False,
    "device_tag_map": {
        "site/name": "site",
        "rack/name": "rack",
        "platform/name": "target",
    },
    "vm_tag_map": {
        "site/name": "site",
        "cluster/name": "cluster",
        "platform/name": "target",
    },
    "description_dt_format": "%Y-%m-%d %H:%M:%S",
    "description": "static",
    "tls_sync": False,
    "tls_connect": "none",
    "tls_accept": ["none"],
    "tls_issuer": "",
    "tls_subject": "",
    "tls_psk_identity": "",
    "tls_psk": "",
    "render_config_context": False,
    "skip_version_check": False,
    "log_file": None,
    "log_rotation": True,
    "log_console": True,
    "log_handlers": None,
}


def load_config(config_file=None):
    """Returns combined config from all sources"""
    # Overwrite default config with config file.
    # Default config file is config.py but can be overridden by providing a different file path.
    conf = load_config_file(
        config_default=DEFAULT_CONFIG,
        config_file=config_file if config_file else "config.py",
    )
    # Overwrite default config and config.py with environment variables
    for key in conf:
        value_setting = load_env_variable(key)
        if value_setting is not None:
            conf[key] = parse_env_value(key, value_setting)
    return conf


def parse_env_value(key, value):
    """
    Converts the text of an environment variable for boolean settings.
    Other values, such as "full" for usermacro_sync or a custom field
    name for proxy_cf, are returned unchanged.
    """
    if key == "delta_sync_minutes":
        return parse_delta_sync_minutes(value)
    if not isinstance(value, str) or not isinstance(DEFAULT_CONFIG.get(key), bool):
        return value
    if value.strip().lower() in ("true", "1", "yes", "on"):
        return True
    if value.strip().lower() in ("false", "0", "no", "off"):
        return False
    return value


def parse_delta_sync_minutes(value):
    """Return a valid non-negative delta window in minutes."""
    if isinstance(value, bool):
        raise ValueError("delta_sync_minutes must be a non-negative integer.")
    if isinstance(value, int):
        minutes = value
    elif isinstance(value, str):
        stripped = value.strip()
        if not stripped or not stripped.isdecimal():
            raise ValueError("delta_sync_minutes must be a non-negative integer.")
        minutes = int(stripped)
    else:
        raise ValueError("delta_sync_minutes must be a non-negative integer.")
    if minutes < 0:
        raise ValueError("delta_sync_minutes must be a non-negative integer.")
    return minutes


def load_env_variable(config_environvar):
    """Returns config from environment variable"""
    prefix = "NBZX_"
    config_environvar = prefix + config_environvar.upper()
    if config_environvar in environ:
        return environ[config_environvar]
    return None


def load_config_file(config_default, config_file="config.py"):
    """Returns config from config.py file"""

    # Find the script path and config file next to it.
    script_dir = path.dirname(path.dirname(path.dirname(path.abspath(__file__))))
    config_path = Path(path.join(script_dir, config_file))

    # If the script directory is not found, try the current working directory
    if not config_path.exists():
        config_path = Path(config_file)

    # If both checks fail then fallback to the default config
    if not config_path.exists():
        return config_default

    dconf = config_default.copy()
    # Dynamically import the config module
    spec = util.spec_from_file_location("config", config_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load config from {config_path}")
    config_module = util.module_from_spec(spec)
    spec.loader.exec_module(config_module)
    # Update DEFAULT_CONFIG with variables from the config module
    for key in dconf:
        if hasattr(config_module, key):
            dconf[key] = getattr(config_module, key)
    return dconf
