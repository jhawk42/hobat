import ipaddress
import json
import re
import util_ot_ctl
import logging
import sys
import time
from collections.abc import Mapping

from td_logging import log_event

THREAD_RLOC16_ADDRESS_PREFIX = ":0:ff:fe00:"


class PrefixFetchError(ValueError):
    """Raised when ot-ctl does not return a valid IPv6 prefix."""

    def __init__(self, message: str, *, reason_code: str = "group-unresolved"):
        super().__init__(message)
        self.reason_code = reason_code


def _parse_mesh_local_network(value: object, source: str) -> ipaddress.IPv6Network:
    try:
        if not isinstance(value, str) or not value or "%" in value:
            raise ValueError("missing or invalid prefix")
        network = ipaddress.IPv6Network(value, strict=True)
        if network.prefixlen != 64:
            raise ValueError("expected /64")
    except ValueError as exc:
        raise PrefixFetchError(f"{source} did not provide a valid mesh-local /64") from exc
    return network


def build_all_thread_nodes_group(mesh_local_prefix: str) -> str:
    network = _parse_mesh_local_network(mesh_local_prefix, "prefix meshlocal")
    address = ipaddress.IPv6Address(
        b"\xff\x33\x00\x40" + network.network_address.packed[:8] + b"\x00\x00\x00\x01"
    )
    # The fixed header encodes the TMF realm-local scope and the P and T flags.
    if not address.is_multicast or address.packed[:4] != b"\xff\x33\x00\x40":
        raise PrefixFetchError("Derived group is not an All Thread Nodes multicast address")
    return ":".join(f"{int(word, 16):x}" for word in address.exploded.split(":"))


def resolve_all_thread_nodes_group(thread_network_info: Mapping[str, object]) -> str:
    prefix = _parse_mesh_local_network(thread_network_info.get("prefix_meshlocal"), "prefix meshlocal")
    active = _parse_mesh_local_network(thread_network_info.get("mesh_local_prefix"), "active dataset")
    if prefix != active:
        raise PrefixFetchError(
            "Mesh-local prefixes from prefix meshlocal and active dataset disagree",
            reason_code="prefix-mismatch",
        )
    return build_all_thread_nodes_group(str(prefix))


class DatasetFetchError(ValueError):
    """Raised when ot-ctl does not return usable active-dataset fields."""


def extract_rloc16_from_ipv6_address(addr):
    """Extracts an RLOC16 from an IPv6 address with the Thread RLOC IID."""
    if not isinstance(addr, str):
        return None
    try:
        address = ipaddress.IPv6Address(addr)
    except ValueError:
        return None
    if address.packed[8:14] != b"\x00\x00\x00\xff\xfe\x00":
        return None
    rloc16 = int.from_bytes(address.packed[-2:], "big")
    if rloc16 >= 0xFFFE:
        return None
    return f"0x{rloc16:04x}"


def find_rloc16_in_ipv6_addresses(ipv6_addrs):
    """Returns the first RLOC16 encoded in a list of Thread IPv6 addresses."""
    if not isinstance(ipv6_addrs, list):
        return None
    for addr in ipv6_addrs:
        rloc16 = extract_rloc16_from_ipv6_address(addr)
        if rloc16 is not None:
            return rloc16
    return None


def is_off_mesh_address(address):
    """Classify whether an address is an off-mesh infrastructure candidate."""
    if not isinstance(address, str):
        return False, "invalid-address"
    try:
        parsed_address = ipaddress.ip_address(address.strip())
    except ValueError:
        return False, "invalid-address"

    if parsed_address.version == 4:
        return True, "ipv4-infrastructure"
    if parsed_address.is_link_local:
        return False, "ipv6-link-local"
    if parsed_address.is_multicast:
        return False, "ipv6-multicast"
    if parsed_address.is_unspecified:
        return False, "ipv6-unspecified"
    if parsed_address.is_loopback:
        return False, "ipv6-loopback"
    if parsed_address.packed[8:14] == b"\x00\x00\x00\xff\xfe\x00":
        return False, "thread-rloc"
    if parsed_address.packed[8:12] == b"\x00\x02\xfd\xc2":
        return False, "thread-interface-signature"
    return True, "off-mesh-candidate"


def _rloc16_value(rloc16):
    if isinstance(rloc16, bool):
        return None
    try:
        value = int(rloc16, 0) if isinstance(rloc16, str) else int(rloc16)
    except (TypeError, ValueError):
        return None
    return value if 0 <= value < 0xFFFE else None


def is_router(rloc16):
    """Return whether a valid RLOC16 has a zero lower-ten-bit Child ID."""
    value = _rloc16_value(rloc16)
    return value is not None and value & 0x03FF == 0


def derive_parent_rloc16(child_rloc16):
    """Derives the parent router RLOC16 by clearing the 10-bit Child ID."""
    value = _rloc16_value(child_rloc16)
    if value is None or is_router(value):
        return None
    return f"0x{value & 0xFC00:04x}"


def is_child_rloc16_of_parent(child_rloc16, parent_rloc16):
    """Checks whether two RLOC16 values encode a Thread child/parent pair."""
    parent_value = _rloc16_value(parent_rloc16)
    if parent_value is None or not is_router(parent_value):
        return False
    derived_parent = derive_parent_rloc16(child_rloc16)
    return derived_parent == f"0x{parent_value:04x}"


def derive_child_rloc_ipv6_address(ipv6_addrs, parent_rloc16, child_rloc16):
    """Derives a child's RLOC address from its parent's observed RLOC address."""
    parent_value = _rloc16_value(parent_rloc16)
    child_value = _rloc16_value(child_rloc16)
    if (
        not isinstance(ipv6_addrs, list)
        or parent_value is None
        or child_value is None
        or not is_child_rloc16_of_parent(child_value, parent_value)
    ):
        return None

    parent_addresses = set()
    expected_parent = f"0x{parent_value:04x}"
    for candidate in ipv6_addrs:
        if extract_rloc16_from_ipv6_address(candidate) != expected_parent:
            continue
        address = ipaddress.IPv6Address(candidate)
        if address.is_multicast or address.is_link_local:
            continue
        parent_addresses.add(address)

    if len(parent_addresses) != 1:
        return None

    packed = bytearray(next(iter(parent_addresses)).packed)
    packed[-2:] = child_value.to_bytes(2, "big")
    return str(ipaddress.IPv6Address(bytes(packed)))

def decode_short_thread_version(version):
    """
    Decodes a short Thread version number into a human-readable format.
    """

    match version:
        case 2:
            return "1.1"
        case 3:
            return "1.2"
        case 4:
            return "1.3"
        case 5:
            return "1.4"
        case _:
            return "Unknown"


def _parse_prefix_token(output):
    """Extracts the first token (prefix) from ot-ctl command output."""
    output = output.strip()
    return output.split()[0] if output else ""


def _strip_prefix_mask(prefix):
    """Normalizes prefix by removing mask and trailing colon(s)."""
    return prefix.split("/")[0].rstrip(":")


def _fetch_prefix_via_ot_ctl(command, label):
    """Runs an ot-ctl prefix command and returns the extracted prefix token."""
    started_at = time.monotonic()
    normal_return = False
    output_state = "unavailable"
    try:
        command_output = util_ot_ctl.exec_ot_ctl(command)
        logging.debug(f"[DEBUG] Output of 'ot-ctl {command}':\n{command_output}\n")
        output_state = (
            "empty" if not command_output.strip()
            else "completion_only" if command_output.strip().lower() in {"done", "done."}
            else "invalid_prefix"
        )
        prefix = _parse_prefix_token(command_output)
        try:
            ipaddress.IPv6Network(prefix, strict=False)
        except ValueError as exc:
            raise PrefixFetchError(
                f"Invalid {label.lower()} from ot-ctl: {prefix or 'empty output'}"
            ) from exc
        logging.debug((f"[DEBUG] {label}: {prefix}\n"))
        output_state = "valid_prefix"
        normal_return = True
        return prefix
    finally:
        error = None if normal_return else sys.exc_info()[1]
        log_event(
            "operation_end", source="otbr-cli", command=command, stage="prefix",
            state="returned" if normal_return else "raised",
            elapsed_s=max(0.0, time.monotonic() - started_at),
            output_state=output_state,
            error_type=type(error).__name__ if error is not None else None,
        )


def _build_ipv6_prefix_by_type(prefix, kind):
    """Formats a prefix for a specific address kind."""
    if kind == "meshlocal":
        network = ipaddress.IPv6Network(prefix, strict=False)
        if network.prefixlen != 64:
            raise ValueError("mesh-local prefix must be a /64")
        rloc_prefix = network.network_address.packed[:8] + b"\x00\x00\x00\xff\xfe\x00"
        return ":".join(
            f"{int.from_bytes(rloc_prefix[index:index + 2], 'big'):x}"
            for index in range(0, len(rloc_prefix), 2)
        ) + ":"
    if kind == "omr":
        return _strip_prefix_mask(prefix)

    raise ValueError(f"Unsupported prefix kind: {kind}")


def fetch_meshlocal_prefix():
    """
    Retrieves the mesh-local prefix from the Thread network.
    Runs: ot-ctl prefix meshlocal
    Returns: mesh-local prefix string (e.g., "fdde:ad00:beef:0::/64")
    """
    return _fetch_prefix_via_ot_ctl("prefix meshlocal", "Mesh-Local Prefix")


def build_rloc_ipv6_address_prefix(meshlocal_prefix):
    """
    Converts a mesh-local prefix into an IPv6 rloc16 address prefix.

    Mesh-Local-Prefix + 0000:00ff:fe00: + rloc16
    Example: fde5:8dba:82e1:1::/64 + 0x401 = fde5:8dba:82e1:1:0:ff:fe00:0401

    Args:
        meshlocal_prefix: Mesh-local prefix string (e.g., "fdde:ad00:beef:0::/64")

    Returns:
        IPv6 RLOC address prefix string (e.g., "fdde:ad00:beef:0:0:ff:fe00:")
    """
    return _build_ipv6_prefix_by_type(meshlocal_prefix, "meshlocal")


def strip_rloc16_hex_prefix(rloc):
    """
    Strips the '0x' prefix from an rloc16 value.

    Args:
        rloc: rloc16 value string (e.g., "0x5000")

    Returns:
        Hex string without '0x' prefix (e.g., "5000")
    """
    return rloc[2:]


def build_rloc16_ipv6_address(rloc_prefix, rloc_hex):
    """
    Merges IPv6 RLOC prefix with rloc16 hex value to form complete IPv6 RLOC address.

    Args:
        rloc_prefix: IPv6 RLOC prefix string (e.g., "fdde:ad00:beef:0:0:ff:fe00:")
        rloc_hex: rloc16 hex value without '0x' prefix (e.g., "5000")

    Returns:
        Complete IPv6 RLOC address (e.g., "fdde:ad00:beef:0:0:ff:fe00:5000")
    """
    return f"{rloc_prefix}{rloc_hex}"

def is_ipv6_address_in_meshlocal_prefix(addr, meshlocal_prefix):
    """
    Checks if a given IPv6 address falls within a specified mesh-local ipv6 prefix.

    Args:
        addr: The IPv6 address to check (e.g., "fdde:ad00:beef:0:0:ff:fe00:5000")
        meshlocal_prefix: The mesh-local IPv6 prefix to check against (e.g., "fdde:ad00:beef:0:0:ff:fe00:")

    Returns:
        True if the IPv6 address is within the prefix, False otherwise.
    """
    if not isinstance(addr, str) or not isinstance(meshlocal_prefix, str):
        return False
    return addr.startswith(meshlocal_prefix)


def fetch_omr_prefix():
    """
    Retrieves the On-Mesh Routable (OMR) prefix from the Thread network.
    Runs: ot-ctl br omrprefix favored
    Returns: OMR prefix string (e.g., "fda5:494c:9a12:0::/64")
    """
    return _fetch_prefix_via_ot_ctl("br omrprefix favored", "OMR Prefix")


def build_omr_ipv6_address_prefix(omr_prefix):
    """
    Converts an OMR (On-Mesh Routable) prefix into an IPv6 address prefix.

    OMR-Prefix fda5:494c:9a12:0::/64
    Format Example OMR-Prefix fda5:494c:9a12:0:

    Args:
        omr_prefix: OMR prefix string (e.g., "fda5:494c:9a12:0::/64")

    Returns:
        IPv6 OMR address prefix string (e.g., "fda5:494c:9a12:0:")
    """
    return _build_ipv6_prefix_by_type(omr_prefix, "omr")


def _parse_omr_network(prefix: object) -> ipaddress.IPv6Network:
    if not isinstance(prefix, str) or "/" not in prefix:
        raise ValueError("OMR network requires an explicit IPv6 CIDR prefix")
    return ipaddress.IPv6Network(prefix, strict=False)


def resolve_omr_network(network_info: Mapping[str, object] | None) -> str | None:
    """Resolve optional full OMR evidence without guessing a legacy prefix length."""
    if network_info is None:
        return None
    values = [network_info[key] for key in ("prefix_omr", "prefixOmr") if key in network_info]
    if not values:
        if network_info.get("prefix_omr_ipv6addr_prefix") or network_info.get("prefixOmrIpv6AddrPrefix"):
            logging.warning("OMR prefix length unavailable; skipping enrichment until full CIDR evidence is supplied")
        return None
    try:
        networks = [_parse_omr_network(value) for value in values]
        if any(network != networks[0] for network in networks[1:]):
            raise ValueError("Conflicting OMR networks")
    except ValueError:
        logging.warning("Invalid or conflicting OMR CIDR evidence; skipping optional enrichment")
        return None
    return str(networks[0])


def is_ipv6_address_in_omr_prefix(addr, omr_prefix):
    """Check an address against an explicit OMR IPv6 CIDR network."""
    network = _parse_omr_network(omr_prefix)
    try:
        if not isinstance(addr, str):
            raise ValueError("IPv6 address must be text")
        return ipaddress.IPv6Address(addr) in network
    except ValueError:
        logging.warning("Invalid/non-IPv6 address skipped during OMR enrichment")
        return False


def find_omr_address_in_list(ipv6_addrs, omr_prefix):
    """Return the first original address in an explicit OMR IPv6 CIDR network."""
    network = _parse_omr_network(omr_prefix)
    warned = False
    for addr in ipv6_addrs:
        try:
            if not isinstance(addr, str):
                raise ValueError("IPv6 address must be text")
            address = ipaddress.IPv6Address(addr)
        except ValueError:
            if not warned:
                logging.warning("Invalid/non-IPv6 addresses skipped during OMR enrichment")
                warned = True
            continue
        if address in network:
            return addr
    return None


def is_border_router_from_ipv6_addrs(ipv6_addrs, meshlocal_prefix: str = None):
    """
    fcXX - The suffix fcXX is a specific Service Anycast Address used to reach an available 
    Border Router that provides external network connectivity (IPv6 infrastructure reachability).

    What is happening under the hood?
    Service Anycast (fcXX): In the Thread specification, addresses ending in fc10 through fc1f are 
    reserved for Border Router services. Specifically, fc11 is used to route packets to the nearest 
    device acting as a Border Router. When a Thread device sends a packet to an address ending in 
    fcXX, the Thread network routes that packet to the closest Border Router that has advertised 
    an OMR prefix. This allows devices within the Thread network to access external IPv6 
    networks (like the local LAN) through the Border Router without needing 
    to know its specific address.
    """

    # AnyCast https://openthread.io/guides/thread-primer/ipv6-addressing#anycast
    # ALOC Service Anycast Address Range: fc10 to fc1f
    aloc_service_anycast_suffix_range_start = "fc10"
    aloc_service_anycast_suffix_range_end = "fc1f"

    for addr in ipv6_addrs:
        if not isinstance(addr, str):
            continue

        # Check if ip address in the list start with meshlocal prefix and ends with fcXX suffix
        is_meshlocal_addr = is_ipv6_address_in_meshlocal_prefix(addr, meshlocal_prefix)
        # Check if ip address in the list contains RLOC16 prefix (indicating it's a Border Router)
        contains_rloc16_prefix = THREAD_RLOC16_ADDRESS_PREFIX in addr
        if is_meshlocal_addr or contains_rloc16_prefix:
            suffix = addr.split(":")[-1]  # Get the last segment of the IPv6 address
            # Check if suffix is in the range of fc10 to fc1f
            if aloc_service_anycast_suffix_range_start <= suffix <= aloc_service_anycast_suffix_range_end:
                logging.debug(
                    f"[DEBUG] Found Border Router Address {addr} with suffix {suffix} in the range of "
                    f"{aloc_service_anycast_suffix_range_start} to {aloc_service_anycast_suffix_range_end}.\n"
                )
                return True

        if meshlocal_prefix is None:
            logging.debug(f"[DEBUG] No meshlocal prefix provided. Skipping check for address {addr}.\n")

    return False


def extract_rloc16_from_ipv6_addresses(ipv6_addrs):
    """
    Extracts the rloc16 value from a list of IPv6 addresses based on the presence of the RLOC16 prefix.
    
    Note: This function fetches the meshlocal prefix on each call. Use extract_rloc16_from_ipv6_addresses_cached
    when calling in a loop to avoid repeated subprocess calls.

    Args:
        ipv6_addrs: List of IPv6 address strings to check (e.g., ["fdde:ad00:beef:0:0:ff:fe00:5000", "fdde:ad00:beef:0:0:ff:fe00:6000"])

    Returns:
        The rloc16 value as a hex string (e.g., "0x5000") if found, or None if no valid rloc16 is found in the IPv6 addresses.
    """
    meshlocal_prefix = build_rloc_ipv6_address_prefix(fetch_meshlocal_prefix())
    return extract_rloc16_from_ipv6_addresses_cached(ipv6_addrs, meshlocal_prefix)


def extract_rloc16_from_ipv6_addresses_cached(ipv6_addrs, meshlocal_ipv6addr_prefix):
    """
    Extracts the rloc16 value from a list of IPv6 addresses using a pre-fetched meshlocal prefix.
    
    Use this version when calling in a loop to avoid repeated subprocess calls to fetch the prefix.

    Args:
        ipv6_addrs: List of IPv6 address strings to check
        meshlocal_ipv6addr_prefix: Pre-fetched meshlocal IPv6 address prefix (e.g., "fdde:ad00:beef:0:0:ff:fe00:")

    Returns:
        The rloc16 value as a hex string (e.g., "0x5000") if found, or None if no valid rloc16 is found.
    """
    for addr in ipv6_addrs:
        if is_ipv6_address_in_meshlocal_prefix(addr, meshlocal_ipv6addr_prefix):
            # Extract the last 4 characters of the address as the rloc16 hex value
            # add the 0x prefix to convert it to a proper hex string
            rloc16_hex = addr.split(":")[-1]
            rloc16_hex_full = f"0x{rloc16_hex}" 
            return rloc16_hex_full

    return None

def fetch_dataset_active(hide_sensitive_info=True):
    """
    Retrieves the active Thread dataset from the network.
    Runs: ot-ctl dataset active

    Returns:
        Dictionary with keys:
            - active_timestamp: Active timestamp value
            - channel: Current channel number
            - wakeup_channel: Wake-up channel number
            - channel_mask: Channel mask in hex format
            - ext_pan_id: Extended PAN ID
            - mesh_local_prefix: Mesh-local prefix
            - network_key: Network key (hex)
            - network_name: Network name
            - pan_id: PAN ID in hex format
            - pskc: Pre-Shared Key for the Commissioner (hex)
            - security_policy: Security policy info
    """

    # hide_sensitive_info set to True to exclude sensitive info like network key and PSKc in the output
    command = "dataset active"
    if hide_sensitive_info:
        command += " -ns"  # Add -ns flag to hide sensitive info in the output
    raw_output = util_ot_ctl.exec_ot_ctl(command)
    if not isinstance(raw_output, str):
        raise DatasetFetchError("Active dataset response must be text")
    from td_logging import redact_sensitive_output

    dataset_info = {}
    recognized_fields = {
        "active_timestamp", "channel", "wakeup_channel", "channel_mask",
        "ext_pan_id", "mesh_local_prefix", "network_name", "pan_id",
        "security_policy",
    }

    # Parse key: value pairs from output
    for line in raw_output.split("\n"):
        line = line.strip()

        # Skip empty lines and "Done" line
        if not line or line == "Done":
            continue
        if re.match(r"error(?:\s+\d+)?\s*:", line, re.IGNORECASE):
            raise DatasetFetchError("Active dataset command returned an error")
        if ":" not in line:
            raise DatasetFetchError("Malformed active dataset response")

        # Split by the first colon
        if ":" in line:
            key, value = line.split(":", 1)
            key = key.strip().lower().replace(" ", "_").replace("-", "_")
            value = value.strip()
            if not key or not value:
                raise DatasetFetchError("Empty active dataset field")
            if hide_sensitive_info and key in {"network_key", "pskc"}:
                continue
            dataset_info[key] = value

    if not recognized_fields.intersection(dataset_info):
        raise DatasetFetchError("Active dataset response contains no usable dataset fields")
    logging.debug(
        "[DEBUG] Dataset Active Output:\n%s\n",
        redact_sensitive_output(raw_output),
    )
    logging.debug(
        "[DEBUG] Parsed Dataset Info: %s\n",
        redact_sensitive_output(json.dumps(dataset_info)),
    )
    return dataset_info


def fetch_thread_network_info():
    """
    Retrieves and formats complete thread network info from the Thread network.

    Returns:
        Dictionary with keys:
            - prefix_meshlocal: Mesh-local prefix string
            - prefix_meshlocal_ipv6addr_prefix: Formatted IPv6 RLOC address prefix
            - prefix_omr: OMR (On-Mesh Routable) prefix string
            - prefix_omr_ipv6addr_prefix: Formatted IPv6 OMR address prefix
            - dataset_active: Dictionary containing active Thread dataset info:
                - active_timestamp: Active timestamp value
                - channel: Current channel number
                - wakeup_channel: Wake-up channel number
                - channel_mask: Channel mask in hex format
                - ext_pan_id: Extended PAN ID
                - mesh_local_prefix: Mesh-local prefix
                - network_key: Network key (hex)
                - network_name: Network name
                - pan_id: PAN ID in hex format
                - pskc: Pre-Shared Key for the Commissioner (hex)
                - security_policy: Security policy info
    """
    thread_network_info = {}

    # Get mesh-local prefix
    prefix_meshlocal = fetch_meshlocal_prefix()
    thread_network_info["prefix_meshlocal"] = prefix_meshlocal

    # Format mesh-local prefix into IPv6 address prefix
    prefix_meshlocal_ipv6addr_prefix = build_rloc_ipv6_address_prefix(
        prefix_meshlocal
    )
    thread_network_info["prefix_meshlocal_ipv6addr_prefix"] = (
        prefix_meshlocal_ipv6addr_prefix
    )

    # Get OMR prefix
    prefix_omr = fetch_omr_prefix()
    thread_network_info["prefix_omr"] = prefix_omr
    thread_network_info["prefix_omr_ipv6addr_prefix"] = (
        build_omr_ipv6_address_prefix(prefix_omr)
    )

    # Get active dataset information and add individual fields to thread_network_info
    dataset_active = fetch_dataset_active()
    thread_network_info.update(dataset_active)

    return thread_network_info
