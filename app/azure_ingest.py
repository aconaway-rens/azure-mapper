"""Azure SDK integration for resource discovery and ingestion.

Authentication is server-side and ambient: DefaultAzureCredential picks up
whatever identity the host already has — a managed identity on an Azure VM, an
`az login` session, or service-principal environment variables — so a fresh
deployment needs no app registration, client ID, or secret baked into the app.
"""

import base64
import binascii
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, List, Optional

from azure.core.exceptions import HttpResponseError

from azure.identity import DefaultAzureCredential
from azure.mgmt.compute import ComputeManagementClient
from azure.mgmt.network import NetworkManagementClient
from azure.mgmt.subscription import SubscriptionClient

# azure-mgmt-resource 26 moved the client into a subpackage; older releases,
# which hosts installed before that may still have, export it at the top.
try:
    from azure.mgmt.resource.resources import ResourceManagementClient
except ImportError:  # pragma: no cover - depends on the installed version
    from azure.mgmt.resource import ResourceManagementClient

logger = logging.getLogger(__name__)

# VPN resource types, by the key get_vpn_inventory files them under. ARM
# lists these only per resource group, so they're found through the generic
# resources listing (one call per type, whole subscription) and then read
# one by one, which is also what returns a connection's live status.
VPN_TYPES = {
    "gateways": ("Microsoft.Network/virtualNetworkGateways", "virtual_network_gateways"),
    "local_gateways": ("Microsoft.Network/localNetworkGateways", "local_network_gateways"),
    "connections": (
        "Microsoft.Network/connections", "virtual_network_gateway_connections",
    ),
}

# Never carried into output: a pre-shared key or RADIUS secret written into
# a CSV or YAML file is a credential leak. ARM usually withholds them from a
# GET anyway; this is the belt to that pair of braces.
SECRET_KEY = re.compile(r"sharedkey|secret|password", re.IGNORECASE)


def _without_secrets(value: Any) -> Any:
    """``value`` with secrets dropped and keys sorted.

    Sorted so two snapshots of an unchanged gateway diff clean: the SDK's
    key order isn't guaranteed to hold from one run to the next.
    """
    if isinstance(value, dict):
        return {k: _without_secrets(value[k]) for k in sorted(value) if not SECRET_KEY.search(k)}
    if isinstance(value, list):
        return [_without_secrets(v) for v in value]
    return value

def _ref(value: Any) -> Optional[str]:
    """The resource ID out of an ARM reference ({"id": ...}), as written."""
    return value.get("id") if isinstance(value, dict) and value.get("id") else None


ARM_SCOPE = "https://management.azure.com/.default"

# One credential per process. DefaultAzureCredential caches tokens internally
# and refreshes them, so rebuilding it per request would just re-probe every
# credential source on every call.
_credential = None


def get_credential() -> DefaultAzureCredential:
    """Return the process-wide DefaultAzureCredential."""
    global _credential
    if _credential is None:
        logger.info("Initializing DefaultAzureCredential")
        _credential = DefaultAzureCredential()
    return _credential


def _decode_token_claims(token: str) -> Dict[str, Any]:
    """Read the claims out of our own access token, for display only.

    No signature verification — this is used to show the operator which
    identity the app is running as, never to make an authorization decision.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload))
    except (IndexError, ValueError, binascii.Error, UnicodeDecodeError):
        return {}


def describe_identity() -> Dict[str, Any]:
    """Acquire an ARM token and report which identity the app is running as.

    Raises whatever azure-identity raises when no credential source works —
    the caller surfaces that message, since it tells the operator exactly
    which sources were tried.
    """
    token = get_credential().get_token(ARM_SCOPE)
    claims = _decode_token_claims(token.token)
    identity = (
        claims.get("upn")
        or claims.get("unique_name")
        or claims.get("app_displayname")
        or claims.get("appid")
        or claims.get("oid")
    )
    return {
        "authenticated": True,
        "identity": identity,
        "tenant_id": claims.get("tid"),
    }


class AzureResourceIngestor:
    """Handles authentication and resource discovery from Azure."""

    def __init__(self, credential: Optional[Any] = None):
        """Initialize with a credential, defaulting to the ambient one."""
        self.credential = credential or get_credential()

    def get_subscriptions(self) -> List[Dict[str, Any]]:
        """Fetch available subscriptions."""
        sub_client = SubscriptionClient(self.credential)
        subscriptions = []
        for sub in sub_client.subscriptions.list():
            subscriptions.append({
                "id": sub.subscription_id,
                "name": sub.display_name,
                "state": sub.state,
            })
        logger.info(f"Found {len(subscriptions)} subscriptions")
        return subscriptions

    def get_vnets_and_subnets(self, subscription_id: str) -> Dict[str, Any]:
        """Fetch all VNets and subnets for a given subscription.

        Keyed by lowercased VNet ID, not name: two resource groups can each
        hold a VNet called ``hub``, and keyed by name one would vanish.
        """
        network_client = NetworkManagementClient(self.credential, subscription_id)
        vnets_data = {}

        # List all virtual networks
        for vnet in network_client.virtual_networks.list_all():
            rg_name = vnet.id.split("/")[4]
            vnet_key = vnet.id.lower()
            vprops = vnet.as_dict().get("properties") or {}
            encryption = vprops.get("encryption") or {}
            vnets_data[vnet_key] = {
                "id": vnet.id,
                "name": vnet.name,
                "resource_group": rg_name,
                "location": vnet.location,
                "address_prefixes": vnet.address_space.address_prefixes if vnet.address_space else [],
                "tags": vnet.tags or {},
                # Empty means Azure-provided DNS.
                "dns_servers": list((vprops.get("dhcpOptions") or {}).get("dnsServers") or []),
                "ddos_protection": bool(vprops.get("enableDdosProtection")),
                "ddos_protection_plan_id": _ref(vprops.get("ddosProtectionPlan")),
                # Off, or on with its enforcement: AllowUnencrypted / DropUnencrypted.
                "encryption": (
                    (encryption.get("enforcement") or "enabled") if encryption.get("enabled") else ""
                ),
                "subnets": [],
            }

            # Add subnets for this vnet
            if vnet.subnets:
                for subnet in vnet.subnets:
                    subnet_data = {
                        "id": subnet.id,
                        "name": subnet.name,
                        "address_prefix": subnet.address_prefix,
                        "address_prefixes": (
                            [subnet.address_prefix] if subnet.address_prefix
                            else list(subnet.address_prefixes or [])
                        ),
                        "vnet_name": vnet.name,
                        "nsg_name": self._nsg_name_of(subnet),
                        "route_table_id": (
                            subnet.route_table.id.lower()
                            if subnet.route_table and subnet.route_table.id
                            else None
                        ),
                        **self._subnet_details(subnet.as_dict().get("properties") or {}),
                    }
                    vnets_data[vnet_key]["subnets"].append(subnet_data)

        logger.info(f"Found {len(vnets_data)} VNets with subnets")
        return vnets_data

    @staticmethod
    def _subnet_details(props: Dict[str, Any]) -> Dict[str, Any]:
        """What a subnet holds and allows, beyond its prefix, NSG and route table.

        Everything attached to a subnet comes back on it by reference: each
        NIC, load balancer frontend, gateway, Bastion or firewall that takes
        an address there has an ``ipConfigurations`` entry, and services that
        inject themselves (App Service integration, SQL Managed Instance)
        leave a service-association or navigation link. Together those are
        what the portal calls the VNet's connected devices.
        """
        links = [
            {"type": (link.get("properties") or {}).get("linkedResourceType") or "",
             "resource_id": (link.get("properties") or {}).get("link") or "",
             "name": link.get("name") or ""}
            for key in ("serviceAssociationLinks", "resourceNavigationLinks")
            for link in props.get(key) or []
        ]
        return {
            "service_endpoints": [
                {"service": e.get("service") or "",
                 "locations": list(e.get("locations") or []),
                 "state": e.get("provisioningState") or ""}
                for e in props.get("serviceEndpoints") or []
            ],
            "service_endpoint_policies": [
                _ref(p) for p in props.get("serviceEndpointPolicies") or [] if _ref(p)
            ],
            "delegations": [
                (d.get("properties") or {}).get("serviceName") or d.get("name") or ""
                for d in props.get("delegations") or []
            ],
            "nat_gateway_id": _ref(props.get("natGateway")),
            "private_endpoint_network_policies": props.get("privateEndpointNetworkPolicies") or "",
            "private_link_service_network_policies": props.get("privateLinkServiceNetworkPolicies") or "",
            "default_outbound_access": props.get("defaultOutboundAccess"),
            "ip_configuration_ids": [
                _ref(c) for key in ("ipConfigurations", "applicationGatewayIPConfigurations")
                for c in props.get(key) or [] if _ref(c)
            ],
            "private_endpoint_ids": [
                _ref(e) for e in props.get("privateEndpoints") or [] if _ref(e)
            ],
            "service_links": links,
        }

    def get_private_endpoints(self, subscription_id: str) -> List[Dict[str, Any]]:
        """Every private endpoint, with its full ARM ``properties``.

        Those name the subnet it sits in, its NIC, and the resource it
        reaches (``privateLinkServiceConnections``, or the manual kind
        awaiting approval), with the FQDNs that should resolve to it.
        """
        network_client = NetworkManagementClient(self.credential, subscription_id)
        endpoints = []
        for pe in network_client.private_endpoints.list_by_subscription():
            raw = pe.as_dict()
            endpoints.append({
                "id": pe.id,
                "name": pe.name,
                "resource_group": pe.id.split("/")[4],
                "location": pe.location,
                "tags": raw.get("tags") or {},
                "properties": _without_secrets(raw.get("properties") or {}),
            })
        logger.info(f"Found {len(endpoints)} private endpoints")
        return endpoints

    def get_bastion_hosts(self, subscription_id: str) -> List[Dict[str, Any]]:
        """Every Azure Bastion host, with its SKU and full ARM ``properties``."""
        network_client = NetworkManagementClient(self.credential, subscription_id)
        hosts = []
        for bastion in network_client.bastion_hosts.list():
            raw = bastion.as_dict()
            hosts.append({
                "id": bastion.id,
                "name": bastion.name,
                "resource_group": bastion.id.split("/")[4],
                "location": bastion.location,
                "sku": (raw.get("sku") or {}).get("name") or "",
                "zones": list(raw.get("zones") or []),
                "tags": raw.get("tags") or {},
                "properties": _without_secrets(raw.get("properties") or {}),
            })
        logger.info(f"Found {len(hosts)} Bastion hosts")
        return hosts

    def get_vnet_peerings(self, subscription_id: str) -> List[Dict[str, Any]]:
        """Fetch all VNet peerings for a given subscription.

        Each carries both ends by full ID, so a peering to a VNet in another
        subscription can still be placed, plus the remote address space as
        this side last synced it: enough to draw and describe a remote VNet
        that wasn't scanned.
        """
        network_client = NetworkManagementClient(self.credential, subscription_id)
        peerings = []

        # List all virtual networks
        for vnet in network_client.virtual_networks.list_all():
            rg_name = vnet.id.split("/")[4]

            # Get peerings for this vnet
            if vnet.name:
                try:
                    vnet_peerings = network_client.virtual_network_peerings.list(
                        rg_name, vnet.name
                    )
                    for peering in vnet_peerings:
                        remote_space = getattr(peering, "remote_address_space", None)
                        peering_data = {
                            "id": peering.id,
                            "name": peering.name,
                            "source_vnet": vnet.name,
                            "source_vnet_id": vnet.id,
                            "source_resource_group": rg_name,
                            "remote_vnet_id": peering.remote_virtual_network.id if peering.remote_virtual_network else None,
                            "remote_address_space": list(
                                getattr(remote_space, "address_prefixes", None) or []
                            ),
                            "allow_virtual_network_access": peering.allow_virtual_network_access,
                            "allow_forwarded_traffic": peering.allow_forwarded_traffic,
                            "allow_gateway_transit": peering.allow_gateway_transit,
                            "use_remote_gateways": peering.use_remote_gateways,
                            "peering_state": self._enum_name(peering.peering_state),
                            "peering_sync_level": self._enum_name(
                                getattr(peering, "peering_sync_level", None)
                            ),
                        }
                        peerings.append(peering_data)
                except Exception as e:
                    logger.warning(f"Failed to fetch peerings for {vnet.name}: {e}")
                    continue

        logger.info(f"Found {len(peerings)} VNet peerings")
        return peerings

    def get_subnet_resources(
        self, subscription_id: str, subnet_azure_id: str
    ) -> Dict[str, Any]:
        """Fetch NICs and VMs attached to a specific subnet."""
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        compute_client = ComputeManagementClient(
            self.credential, subscription_id
        )

        nics = []
        vm_ids_seen = set()
        vms = []

        # List all NICs and filter by subnet
        for nic in network_client.network_interfaces.list_all():
            if not nic.ip_configurations:
                continue
            for ip_config in nic.ip_configurations:
                if (ip_config.subnet and
                        ip_config.subnet.id.lower()
                        == subnet_azure_id.lower()):
                    nic_data = {
                        "id": nic.id,
                        "name": nic.name,
                        "private_ip": ip_config.private_ip_address,
                        "vm_id": None,
                        "vm_name": None,
                    }

                    # Resolve VM if attached
                    if nic.virtual_machine and nic.virtual_machine.id:
                        vm_id = nic.virtual_machine.id
                        nic_data["vm_id"] = vm_id
                        vm_name = vm_id.split("/")[-1]
                        nic_data["vm_name"] = vm_name

                        if vm_id.lower() not in vm_ids_seen:
                            vm_ids_seen.add(vm_id.lower())
                            rg = vm_id.split("/")[4]
                            try:
                                vm = compute_client.virtual_machines.get(
                                    rg, vm_name
                                )
                                vms.append({
                                    "id": vm.id,
                                    "name": vm.name,
                                    "vm_size": vm.hardware_profile.vm_size
                                    if vm.hardware_profile else "",
                                    "os_type": (
                                        vm.storage_profile.os_disk.os_type
                                        if vm.storage_profile
                                        and vm.storage_profile.os_disk
                                        else ""
                                    ),
                                })
                            except Exception as e:
                                logger.warning(
                                    f"Could not fetch VM {vm_name}: {e}"
                                )
                                vms.append({
                                    "id": vm_id,
                                    "name": vm_name,
                                    "vm_size": "",
                                    "os_type": "",
                                })

                    nics.append(nic_data)
                    break  # matched this NIC, move on

        logger.info(
            f"Subnet {subnet_azure_id}: "
            f"{len(nics)} NICs, {len(vms)} VMs"
        )
        return {"nics": nics, "vms": vms}

    @staticmethod
    def _os_type_name(vm: Any) -> str:
        """The VM's OS as a plain word.

        The SDK hands back an enum whose str() is ``OperatingSystemTypes.LINUX``
        — accurate, and not what anyone wants printed on a diagram.
        """
        profile = getattr(vm, "storage_profile", None)
        os_disk = getattr(profile, "os_disk", None) if profile else None
        os_type = getattr(os_disk, "os_type", None) if os_disk else None
        if not os_type:
            return ""
        name = getattr(os_type, "value", None) or str(os_type).split(".")[-1]
        return name.capitalize()

    def get_public_ips(self, subscription_id: str) -> Dict[str, Dict[str, Any]]:
        """Map every public IP resource ID to its address.

        NIC ip-configs and LB frontends only carry a *reference* to a public IP
        — the address itself lives on the public IP resource — so one listing
        here saves a GET per reference later. A public IP that is allocated but
        not yet assigned has no address, which is why ``ip_address`` can be
        None even when the resource exists.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        public_ips: Dict[str, Dict[str, Any]] = {}

        for pip in network_client.public_ip_addresses.list_all():
            dns = getattr(pip, "dns_settings", None)
            sku = getattr(pip, "sku", None)
            public_ips[pip.id.lower()] = {
                "id": pip.id,
                "name": pip.name,
                "ip_address": pip.ip_address,
                "fqdn": getattr(dns, "fqdn", None) if dns else None,
                # What it takes to recreate the address resource, which a
                # gateway's own settings only reference by ID.
                "resource_group": pip.id.split("/")[4],
                "location": pip.location,
                "sku": self._enum_name(getattr(sku, "name", None)) if sku else "",
                "tier": self._enum_name(getattr(sku, "tier", None)) if sku else "",
                "allocation": self._enum_name(pip.public_ip_allocation_method),
                "ip_version": self._enum_name(pip.public_ip_address_version),
                "zones": list(pip.zones or []),
                "dns_label": getattr(dns, "domain_name_label", None) if dns else None,
                "idle_timeout_minutes": pip.idle_timeout_in_minutes,
            }

        logger.info(f"Found {len(public_ips)} public IPs")
        return public_ips

    @staticmethod
    def _nsg_name_of(owner: Any) -> Optional[str]:
        """Name the NSG attached to a subnet or NIC, if one is.

        The attachment is a reference carrying the NSG's resource ID, and a
        resource's name is the last segment of its ID — so the name comes for
        free, with no extra call to list the NSGs themselves.
        """
        nsg = getattr(owner, "network_security_group", None)
        nsg_id = getattr(nsg, "id", None) if nsg else None
        return nsg_id.split("/")[-1] if nsg_id else None

    @staticmethod
    def _public_ip_of(reference: Any, public_ips: Dict[str, Dict[str, Any]]):
        """Resolve a public IP reference to its address, or say why there isn't one.

        Returns None only when nothing is attached. A dynamic public IP has no
        address while its VM is deallocated, but it is still attached and will
        face the internet again on start — so it reads ``(unassigned)`` rather
        than vanishing from the diagram and from ``--public-ip``. A reference
        to a public IP this scan didn't list (another subscription, or no read
        access) reads ``(unknown)``.
        """
        if not reference or not getattr(reference, "id", None):
            return None
        entry = public_ips.get(reference.id.lower())
        if not entry:
            return "(unknown)"
        return entry.get("ip_address") or "(unassigned)"

    @staticmethod
    def _public_ip_name_of(reference: Any, public_ips: Dict[str, Dict[str, Any]]):
        """The public IP resource's name, or None if nothing is attached.

        Falls back to the last segment of the reference's ID, so a public IP
        this scan couldn't list still shows its name.
        """
        if not reference or not getattr(reference, "id", None):
            return None
        entry = public_ips.get(reference.id.lower())
        return entry["name"] if entry else reference.id.split("/")[-1]

    def get_nics_and_vms(
        self,
        subscription_id: str,
        public_ips: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Fetch every NIC in the subscription, resolved to its VM and subnet.

        This is the subscription-wide counterpart to ``get_subnet_resources``.
        Two paginated list calls cover the whole subscription, which is far
        cheaper than the per-subnet path: that one re-lists every NIC in the
        subscription on each drill-down and then issues a separate GET per VM.

        NICs are keyed by the subnet they attach to (lowercased, since ARM IDs
        vary in case), so the graph builder can hang them off the right subnet.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        compute_client = ComputeManagementClient(
            self.credential, subscription_id
        )
        public_ips = public_ips if public_ips is not None else {}

        # One pass over the VMs, so NIC -> VM resolution is a dict lookup
        # rather than a GET each.
        vms: Dict[str, Dict[str, Any]] = {}
        for vm in compute_client.virtual_machines.list_all():
            vms[vm.id.lower()] = {
                "id": vm.id,
                "name": vm.name,
                "resource_group": vm.id.split("/")[4],
                "vm_size": (
                    vm.hardware_profile.vm_size if vm.hardware_profile else ""
                ),
                "os_type": self._os_type_name(vm),
            }

        nics: List[Dict[str, Any]] = []
        for nic in network_client.network_interfaces.list_all():
            if not nic.ip_configurations:
                continue

            vm_id = (
                nic.virtual_machine.id if nic.virtual_machine else None
            )
            vm = vms.get(vm_id.lower()) if vm_id else None
            nic_nsg = self._nsg_name_of(nic)

            # A NIC can hold several ipconfigs, each potentially on its own
            # subnet. Emit one record per subnet-bearing ipconfig so the NIC
            # shows up under every subnet it actually touches.
            for ip_config in nic.ip_configurations:
                if not ip_config.subnet or not ip_config.subnet.id:
                    continue
                nics.append({
                    "id": nic.id,
                    "name": nic.name,
                    # Load balancer pools name their members by ip-config.
                    "ip_configuration": ip_config.name,
                    "subnet_id": ip_config.subnet.id.lower(),
                    "private_ip": ip_config.private_ip_address,
                    "public_ip": self._public_ip_of(
                        getattr(ip_config, "public_ip_address", None),
                        public_ips,
                    ),
                    "public_ip_name": self._public_ip_name_of(
                        getattr(ip_config, "public_ip_address", None),
                        public_ips,
                    ),
                    "nsg_name": nic_nsg,
                    "vm_id": vm_id,
                    "vm_name": vm["name"] if vm else None,
                })

        logger.info(
            f"Found {len(nics)} NIC attachments across {len(vms)} VMs"
        )
        return {"nics": nics, "vms": vms}

    def get_load_balancers(
        self,
        subscription_id: str,
        public_ips: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch every load balancer, with its frontends and backend NICs.

        A backend pool member is an *ipConfiguration* ID; the NIC is its parent
        resource, so the ID is trimmed back to the NIC before it can be matched
        against anything else in the scan.

        ``properties`` carries every setting as ARM names it (frontends, pools,
        rules, probes, NAT and outbound rules), keys sorted, for the CLI and
        for snapshots; the other keys are what the web app's map draws from.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        public_ips = public_ips if public_ips is not None else {}
        balancers = []

        for lb in network_client.load_balancers.list_all():
            raw = lb.as_dict()
            frontends = []
            for frontend in lb.frontend_ip_configurations or []:
                subnet = getattr(frontend, "subnet", None)
                public_ref = getattr(frontend, "public_ip_address", None)
                frontends.append({
                    "name": frontend.name,
                    "private_ip": frontend.private_ip_address,
                    "subnet_id": subnet.id.lower() if subnet and subnet.id else None,
                    "public": bool(public_ref),
                    "public_ip": self._public_ip_of(public_ref, public_ips),
                })

            backend_nic_ids = set()
            for pool in lb.backend_address_pools or []:
                for config in getattr(pool, "backend_ip_configurations", None) or []:
                    if config and config.id:
                        backend_nic_ids.add(
                            config.id.split("/ipConfigurations/")[0].lower()
                        )

            balancers.append({
                "id": lb.id,
                "name": lb.name,
                "resource_group": lb.id.split("/")[4],
                "location": lb.location,
                "sku": self._enum_name(lb.sku.name) if getattr(lb, "sku", None) else "",
                "tier": self._enum_name(lb.sku.tier) if getattr(lb, "sku", None) else "",
                "tags": raw.get("tags") or {},
                "properties": _without_secrets(raw.get("properties") or {}),
                "frontends": frontends,
                "backend_nic_ids": sorted(backend_nic_ids),
                "rule_count": len(lb.load_balancing_rules or []),
            })

        logger.info(f"Found {len(balancers)} load balancers")
        return balancers

    @staticmethod
    def _enum_name(value: Any) -> str:
        """An SDK enum (or plain string) as its bare value: ``Inbound``, ``Tcp``."""
        if value is None:
            return ""
        return getattr(value, "value", None) or str(value).split(".")[-1]

    @staticmethod
    def _rule_side(prefix: Any, prefixes: Any, asgs: Any) -> List[str]:
        """One side of a rule (source or destination) as a list of strings.

        ARM puts a single address in the ``*_prefix`` field and several in
        ``*_prefixes``, never both; application security groups live in a
        third field. Flatten all three, naming ASGs ``asg:<name>`` so they
        can't be mistaken for a service tag.
        """
        values = list(prefixes or [])
        if prefix:
            values.insert(0, prefix)
        for asg in asgs or []:
            if getattr(asg, "id", None):
                values.append("asg:" + asg.id.split("/")[-1])
        return values

    def _rule_dict(self, rule: Any, default: bool) -> Dict[str, Any]:
        """Flatten one security rule into plain values."""
        return {
            "name": rule.name,
            "priority": rule.priority,
            "direction": self._enum_name(rule.direction),
            "access": self._enum_name(rule.access),
            "protocol": self._enum_name(rule.protocol),
            "source": self._rule_side(
                rule.source_address_prefix,
                rule.source_address_prefixes,
                rule.source_application_security_groups,
            ),
            "source_ports": self._rule_side(
                rule.source_port_range, rule.source_port_ranges, None
            ),
            "destination": self._rule_side(
                rule.destination_address_prefix,
                rule.destination_address_prefixes,
                rule.destination_application_security_groups,
            ),
            "destination_ports": self._rule_side(
                rule.destination_port_range, rule.destination_port_ranges, None
            ),
            "description": rule.description or "",
            "default": default,
        }

    def get_network_security_groups(
        self, subscription_id: str
    ) -> List[Dict[str, Any]]:
        """Fetch every NSG with its rules and what it's attached to.

        Attachments are read from the NSG's side — its own lists of subnet and
        NIC IDs — rather than from the subnets and NICs, so a lookup by ID
        never has to guess between two same-named NSGs in different resource
        groups. IDs are lowercased to match the rest of the scan.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        groups = []

        for nsg in network_client.network_security_groups.list_all():
            rules = [
                self._rule_dict(rule, default=False)
                for rule in nsg.security_rules or []
            ] + [
                self._rule_dict(rule, default=True)
                for rule in nsg.default_security_rules or []
            ]
            groups.append({
                "id": nsg.id,
                "name": nsg.name,
                "resource_group": nsg.id.split("/")[4],
                "location": nsg.location,
                "subnet_ids": [
                    s.id.lower() for s in nsg.subnets or [] if s.id
                ],
                "nic_ids": [
                    n.id.lower() for n in nsg.network_interfaces or [] if n.id
                ],
                "rules": rules,
            })

        logger.info(f"Found {len(groups)} NSGs")
        return groups

    def get_route_tables(self, subscription_id: str) -> Dict[str, Dict[str, Any]]:
        """Fetch every route table (UDR set), keyed by lowercased resource ID.

        Subnets name their route table by ID, so keying on it lets a subnet
        find its table without guessing between same-named tables in
        different resource groups.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        tables: Dict[str, Dict[str, Any]] = {}
        for table in network_client.route_tables.list_all():
            tables[table.id.lower()] = {
                "id": table.id,
                "name": table.name,
                "resource_group": table.id.split("/")[4],
                "location": table.location,
                # ARM's flag is negative; carry the positive so a reader
                # doesn't have to untangle "disable ... = False".
                "bgp_route_propagation": not table.disable_bgp_route_propagation,
                "routes": [
                    {
                        "name": route.name,
                        "address_prefix": route.address_prefix or "",
                        "next_hop_type": self._enum_name(route.next_hop_type),
                        "next_hop_ip": route.next_hop_ip_address or "",
                    }
                    for route in table.routes or []
                ],
            }
        logger.info(f"Found {len(tables)} route tables")
        return tables

    def get_vpn_inventory(self, subscription_id: str) -> Dict[str, List[Dict[str, Any]]]:
        """Every VPN/ExpressRoute gateway, local network gateway and connection.

        Each comes back with its full ARM ``properties`` as Azure names them
        (the JSON ``az network ... show`` prints), secrets removed, so every
        setting is there without this code having to know about it.
        """
        resources = ResourceManagementClient(self.credential, subscription_id)
        network_client = NetworkManagementClient(self.credential, subscription_id)

        found = []
        for key, (arm_type, _) in VPN_TYPES.items():
            for res in resources.resources.list(filter=f"resourceType eq '{arm_type}'"):
                found.append((key, res.id))

        def read(item):
            key, resource_id = item
            parts = resource_id.split("/")
            entry = {
                "id": resource_id,
                "name": parts[-1],
                "resource_group": parts[4],
                "location": "",
                "tags": {},
                "properties": {},
            }
            try:
                obj = getattr(network_client, VPN_TYPES[key][1]).get(parts[4], parts[-1])
            except HttpResponseError as e:
                entry["error"] = (e.message or str(e)).splitlines()[0]
                return key, entry
            raw = obj.as_dict()
            entry.update(
                id=obj.id or resource_id,
                location=raw.get("location", ""),
                tags=raw.get("tags") or {},
                properties=_without_secrets(raw.get("properties") or {}),
            )
            return key, entry

        inventory: Dict[str, List[Dict[str, Any]]] = {k: [] for k in VPN_TYPES}
        with ThreadPoolExecutor(max_workers=8) as pool:
            for key, entry in pool.map(read, found):
                inventory[key].append(entry)
        logger.info(", ".join(f"{len(v)} {k}" for k, v in inventory.items()))
        return inventory

    def get_vm_power_states(self, subscription_id: str) -> Dict[str, str]:
        """Map each VM ID (lowercased) to its power state: running, deallocated...

        ``status_only`` returns just the instance view for every VM in one
        paginated call, rather than a GET with ``$expand`` per VM.
        """
        compute_client = ComputeManagementClient(
            self.credential, subscription_id
        )
        states = {}
        for vm in compute_client.virtual_machines.list_all(status_only="true"):
            statuses = vm.instance_view.statuses if vm.instance_view else None
            states[vm.id.lower()] = next(
                (
                    s.code.split("/", 1)[1]
                    for s in statuses or []
                    if s.code and s.code.startswith("PowerState/")
                ),
                "unknown",
            )
        return states

    def _effective_rule_dict(self, rule: Any) -> Dict[str, Any]:
        """Flatten one Azure-computed effective rule into the ``_rule_dict`` shape.

        Effective rules are named ``securityRules/<name>`` or
        ``defaultSecurityRules/<name>``, say ``All`` where an NSG says ``*``,
        and carry service tags already expanded to address prefixes.
        """
        kind, _, name = (rule.name or "").rpartition("/")
        protocol = self._enum_name(rule.protocol)

        def side(single: Any, many: Any) -> List[str]:
            return list(many) if many else ([single] if single else [])

        return {
            "name": name,
            "priority": rule.priority,
            "direction": self._enum_name(rule.direction),
            "access": self._enum_name(rule.access),
            "protocol": "*" if protocol.lower() == "all" else protocol,
            "source": side(rule.source_address_prefix, rule.source_address_prefixes),
            "source_ports": side(rule.source_port_range, rule.source_port_ranges),
            "destination": side(
                rule.destination_address_prefix, rule.destination_address_prefixes
            ),
            "destination_ports": side(
                rule.destination_port_range, rule.destination_port_ranges
            ),
            "expanded_source": list(rule.expanded_source_address_prefix or []),
            "expanded_destination": list(
                rule.expanded_destination_address_prefix or []
            ),
            "default": kind == "defaultSecurityRules",
        }

    def get_effective_security_groups(
        self, subscription_id: str, nic_id: str
    ) -> List[Dict[str, Any]]:
        """Ask Azure which NSG rules actually apply to one NIC.

        This is the portal's "Effective security rules" view: every NSG in
        force on the NIC — its own and its subnet's — with the rules Azure is
        enforcing. It's a long-running operation that only succeeds while the
        NIC's VM is running, and it needs
        Microsoft.Network/networkInterfaces/effectiveNetworkSecurityGroups/action,
        which Reader doesn't grant. Failures raise HttpResponseError for the
        caller to report per NIC.
        """
        network_client = NetworkManagementClient(
            self.credential, subscription_id
        )
        parts = nic_id.split("/")
        # Azure suggests a long Retry-After; the answer is usually ready in a
        # second or two.
        poller = network_client.network_interfaces.begin_list_effective_network_security_groups(
            parts[4], parts[-1], polling_interval=2
        )

        groups = []
        for group in poller.result().value or []:
            association = group.association
            if association and association.subnet:
                layer, attached = "subnet", association.subnet.id
            elif association and association.network_interface:
                layer, attached = "nic", association.network_interface.id
            else:
                layer, attached = "network manager", None
            nsg_ref = group.network_security_group
            nsg_id = nsg_ref.id if nsg_ref and nsg_ref.id else ""
            groups.append({
                "layer": layer,
                "attached_to_id": attached.lower() if attached else None,
                "name": nsg_id.split("/")[-1] if nsg_id else "",
                "id": nsg_id,
                "rules": [
                    self._effective_rule_dict(rule)
                    for rule in group.effective_security_rules or []
                ],
            })
        return groups

    def scan_subscription(
        self, subscription_id: str, subscription_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Perform a full scan: VNets, subnets, peerings, NICs, VMs, and LBs."""
        public_ips = self.get_public_ips(subscription_id)
        compute = self.get_nics_and_vms(subscription_id, public_ips)
        return {
            "subscription_id": subscription_id,
            "subscription_name": subscription_name or subscription_id,
            "vnets": self.get_vnets_and_subnets(subscription_id),
            "peerings": self.get_vnet_peerings(subscription_id),
            "nics": compute["nics"],
            "vms": compute["vms"],
            "load_balancers": self.get_load_balancers(
                subscription_id, public_ips
            ),
        }
