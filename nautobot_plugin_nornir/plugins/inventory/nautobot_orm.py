"""Inventory Plugin for Nornir designed to work with Nautobot ORM."""
# pylint: disable=unsupported-assignment-operation,unsubscriptable-object,no-member,duplicate-code

from copy import deepcopy
from typing import Any, Dict, Generator, Iterable, List, Optional, Tuple
from uuid import UUID

from django.db.models import QuerySet
from django.utils.module_loading import import_string
from nautobot.dcim.models import Device, Location
from nornir.core.inventory import (
    ConnectionOptions,
    Defaults,
    Group,
    Groups,
    Host,
    Hosts,
    Inventory,
    ParentGroups,
)
from nornir_nautobot.exceptions import NornirNautobotException

from nautobot_plugin_nornir.constants import (
    ALLOWED_LOCATION_TYPES,
    CONNECTION_SECRETS_PATHS,
    DENIED_LOCATION_TYPES,
    DRIVERS,
    PLUGIN_CFG,
)
from nautobot_plugin_nornir.utils import get_error_message

_LocationsTree = Dict[UUID, dict]


def _is_location_type_allowed(name: str) -> bool:
    if ALLOWED_LOCATION_TYPES:
        return name in ALLOWED_LOCATION_TYPES
    if DENIED_LOCATION_TYPES:
        return name not in DENIED_LOCATION_TYPES
    return True


def _walk_locations_up(tree: _LocationsTree, location_id: UUID):
    """Walk up the location tree."""
    location = tree.get(location_id, None)

    while location:
        if location["is_allowed"]:
            yield location
        location = location.get("parent")


def _read_locations_tree(location_ids: Optional[Iterable[UUID]] = None) -> _LocationsTree:
    """Read the location tree into a dict. The location ID is the key.

    Args:
        location_ids: The locations to read. The function also reads the parents of these locations,
            with one query for each tree level. If the value is `None`, the function reads all locations.
    """
    fields = ("id", "name", "parent_id", "location_type__name")
    if location_ids is None:
        result = {item["id"]: item for item in Location.objects.values(*fields)}
    else:
        result = {}
        frontier = {location_id for location_id in location_ids if location_id}
        while frontier:
            for item in Location.objects.filter(id__in=frontier).values(*fields):
                result[item["id"]] = item
            frontier = {item["parent_id"] for item in result.values() if item["parent_id"]} - result.keys()

    for item in result.values():
        item["is_allowed"] = _is_location_type_allowed(item["location_type__name"])
        if item["parent_id"]:
            item["parent"] = result[item["parent_id"]]

    return result


def _generate_devices_to_locations(queryset: QuerySet) -> Generator[Tuple[str, List[str]], None, None]:
    devices = list(queryset.values("name", "location_id"))
    locations = _read_locations_tree({item["location_id"] for item in devices})

    for item in devices:
        yield (
            item["name"],
            [f"location__{location['name']}" for location in _walk_locations_up(locations, item["location_id"])],
        )


def _set_dict_key_path(dictionary, key_path, value):
    *keys, last_key = key_path.split(".")
    pointer = dictionary
    for key in keys:
        pointer = pointer.setdefault(key, {})
    pointer[last_key] = value


def _build_out_secret_paths(connection_options, device_secret):
    for nornir_provider, nornir_options in connection_options.items():
        # Offers extensibility to nornir plugins not listed in constants.py under CONNECTION_SECRETS_PATHS.
        if nornir_options.get("connection_secret_path"):
            secret_path = nornir_options.pop("connection_secret_path")
        elif CONNECTION_SECRETS_PATHS.get(nornir_provider):
            secret_path = CONNECTION_SECRETS_PATHS[nornir_provider]
        else:
            continue
        _set_dict_key_path(connection_options, secret_path, device_secret)


def _set_host(data: Dict[str, Any], name: str, groups, host, defaults) -> Host:
    connection_option = {}

    # Combine standard drivers with provided ones
    drivers = list(set(DRIVERS + list(data.get("connection_options", {}).keys())))

    # Get unique elements
    for driver in drivers:
        # We do not set hostname as it must be unique and platform is set from network_driver_mappings
        value = data.get("connection_options", {}).get(driver, {})
        driver_options = {}
        driver_options["platform"] = host["network_driver_mappings"].get(driver)
        driver_options["hostname"] = value.get("hostname")
        driver_options["username"] = value.get("username")
        driver_options["port"] = value.get("port")
        # Make a copy. The host ConnectionOptions must not share a dict with host.data.
        driver_options["extras"] = deepcopy(value.get("extras"))
        connection_option[driver] = ConnectionOptions(**driver_options)
    # `create_host` makes new `data` and `groups` for each device. Thus, this function does not copy them.
    # A copy of `data` also copies the Device object in data["obj"] and its related objects.
    # All hosts use the same `defaults` object, as in Nornir.
    return Host(
        name=name,
        hostname=host["hostname"],
        username=host["username"],
        password=host["password"],
        platform=host["platform"],
        data=data,
        groups=list(groups),
        defaults=defaults,
        connection_options=connection_option,
    )


class NautobotORMInventory:  # pylint: disable=too-many-instance-attributes
    """Construct a inventory object for Nornir based on a Nautobot ORM."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        queryset: QuerySet = None,
        filters: Dict = None,
        credentials_class: str = "nautobot_plugin_nornir.plugins.credentials.env_vars.CredentialsEnvVars",
        credentials_params: Dict = None,
        params: Dict = None,
        defaults: Dict = None,
        **kwargs: Any,
    ) -> None:
        """Inventory for Nornir designed to work with Django ORM within Nautobot.

        Args:
            queryset (QuerySet): Django Queryset
            filters (dict): Django Queryset filter in form of a dict
            credentials_class (string): Name/location of the credential class to use
            credentials_params (dict): parameters to pass to the credentials class
            params (dict): a generic dictionary of additional parameters
            defaults (dict): a generic dictionary of default parameters
            **kwargs: Any:
        """
        # Initialize the Credentials Management Object
        # Based on the class name defined in the parameters
        # At creation time, pass the credentials_params dict to the class
        # Use `.exists()`. A boolean check on the queryset reads all devices.
        if isinstance(queryset, QuerySet) and not queryset.exists():
            raise NornirNautobotException(get_error_message("E2001"))
        self.queryset = queryset
        self.filters = filters
        if isinstance(credentials_class, str):
            self.cred_class = import_string(credentials_class)
        else:
            raise NornirNautobotException(get_error_message("E2002", credentials_class=credentials_class))
        self.credentials_params = credentials_params
        self.params = params
        self.defaults = defaults or {}
        self.hosts_to_locations = {}
        self._location_slugs = {}

    def load(self) -> Inventory:
        """Standard Nornir 3 load method boilerplate."""
        if not self.credentials_params:
            self.credentials_params = {}

        # Initialize QuerySet
        if not isinstance(self.queryset, QuerySet):
            self.queryset = Device.objects.all()

        if self.filters:
            self.queryset = self.queryset.filter(**self.filters)

        if not self.params:
            self.params = {}

        # Get all the related data that `create_host`, the groups, and the credentials classes use.
        # This uses a fixed number of queries. It does not use queries for each device.
        self.queryset = self.queryset.select_related(
            "role",
            "device_type",
            "device_type__manufacturer",
            "location",
            "platform",
            "tenant",
            "primary_ip4",
            "primary_ip6",
            "secrets_group",
        ).prefetch_related("secrets_group__secrets_group_associations__secret")
        # Calculate the config context data in the device query.
        # Then `device.get_config_context()` does not run a query each time that it is called.
        if "config_context_data" not in self.queryset.query.annotations:
            self.queryset = self.queryset.annotate_config_context_data()

        # Initialize Hosts and Groups vars
        hosts = Hosts()
        defaults = Defaults(data=self.defaults)
        groups = Groups()

        if self.credentials_params:
            cred = self.cred_class(params=self.credentials_params)
        else:
            cred = self.cred_class()

        self._location_slugs = {}
        self.hosts_to_locations = self.get_all_devices_to_parent_mapping()

        # Create all hosts
        for device in self.queryset:
            host = self.create_host(device=device, cred=cred, params=self.params)
            hosts[device.name] = _set_host(
                data=host["data"], name=host["name"], groups=host["groups"], host=host, defaults=defaults
            )

            # Initialize all groups if they don't already exist
            for group in hosts[device.name].groups:
                if group not in groups.keys():
                    groups[group] = Group(name=group, defaults=defaults)

        for _host in hosts.values():
            _host.groups = ParentGroups([groups[_group] for _group in _host.groups])
        for _group in groups.values():
            _group.groups = ParentGroups([groups[_group] for _group in _group.groups])

        return Inventory(hosts=hosts, groups=groups, defaults=defaults)

    def create_host(self, device, cred, params: Dict):
        """Create a Nornir host from a Nautobot device object.

        Args:
            device (dcim.models.Device): Nautobot Device object
            cred (credential_class): A Credential class intance
            params (dict): Optional set of parameters


        Returns:
            (dict): Nornir Host dictionary
        """
        host = {"data": {}}
        if "use_fqdn" in params and params.get("use_fqdn"):
            host["hostname"] = f"{device.name}.{params.get('fqdn')}"
        else:
            if device.primary_ip:
                host["hostname"] = str(device.primary_ip.address.ip)
            else:
                host["hostname"] = device.name
        host["name"] = device.name

        if not device.platform:
            raise NornirNautobotException(get_error_message("E2003", device=device))
        if not device.platform.network_driver:
            raise NornirNautobotException(get_error_message("E2004", device=device))
        network_driver_mappings = device.platform.network_driver_mappings
        # Calculate one time for each device. The annotation from `load()` removes the need for a query.
        config_context = device.get_config_context()

        # These keys platform & network_driver_mappings are only used for connection_options within _set_host
        host["platform"] = device.platform.network_driver
        host["network_driver_mappings"] = network_driver_mappings
        host["data"]["id"] = device.id
        host["data"]["type"] = device.device_type.model
        host["data"]["location"] = self._get_location_slug(device.location)
        host["data"]["role"] = device.role.name
        host["data"]["config_context"] = dict(config_context)
        host["data"]["custom_field_data"] = device.custom_field_data
        host["data"]["obj"] = device

        for driver, value in network_driver_mappings.items():
            if value:
                host["data"][f"{driver}_driver"] = value

        username, password, secret = cred.get_device_creds(device=device)  # pylint:disable=unused-variable

        # require username for now
        host["username"] = username
        # require password for now
        host["password"] = password

        # This dict comprehension returns {'napalm': {}, 'netmiko': {}....}
        global_options = PLUGIN_CFG.get("connection_options", {item: {} for item in DRIVERS})
        if PLUGIN_CFG.get("use_config_context", {}).get("connection_options"):
            # Make a copy. `_build_out_secret_paths` changes these dicts.
            # These changes must not go into host.data["config_context"].
            config_context_options = deepcopy(
                config_context.get("nautobot_plugin_nornir", {}).get("connection_options", {})
            )
            conn_options = {**global_options, **config_context_options}
        else:
            conn_options = global_options

        _build_out_secret_paths(conn_options, secret)

        host["data"]["connection_options"] = deepcopy(conn_options)
        host["groups"] = [
            *self.get_host_groups(device=device),
            *self.hosts_to_locations.get(device.name, []),
        ]

        for driver in DRIVERS:
            if not network_driver_mappings.get(driver):
                continue
            if not host["data"]["connection_options"].get(driver):
                host["data"]["connection_options"][driver] = {}
            host["data"]["connection_options"][driver]["platform"] = network_driver_mappings[driver]

        return host

    def _get_location_slug(self, location):
        """Return `location.natural_slug`. Calculate it one time for each location in an inventory load.

        Each `natural_slug` call reads the parent locations and the tree depth from the database.
        If it is calculated for each device, each device uses many queries.
        """
        if location.pk not in self._location_slugs:
            self._location_slugs[location.pk] = location.natural_slug
        return self._location_slugs[location.pk]

    @staticmethod
    def get_host_groups(device):
        """Get the names of the groups a given device should be part of.

        Args:
            device (dcim.models.Device): Device obj

        Returns:
            (list): List of group names the device should be part of
        """
        groups = [
            "global",
            f"role__{device.role.name}",
            f"type__{device.device_type.model}",
            f"manufacturer__{device.device_type.manufacturer.name}",
        ]

        if device.platform:
            groups.append(f"platform__{device.platform.network_driver}")

        if device.tenant:
            groups.append(f"tenant__{device.tenant.name}")

        return groups

    def get_all_devices_to_parent_mapping(self) -> Dict[str, List[str]]:
        """Generates all devices and their location name including parent locations."""
        queryset = self.queryset if self.queryset is not None else Device.objects.all()
        return dict(_generate_devices_to_locations(queryset))
