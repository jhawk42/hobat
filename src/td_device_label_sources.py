"""Read device sightings and names from cached files for label-map maintenance.

Readers only report what each file says. Matching and map decisions belong to
td_device_label_maintenance.
"""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import ipaddress
import json
import math
import re

from device_label import (
    EXTADDR_FIELD_ALIASES, normalize_valid_device_label, normalize_valid_eui, normalize_valid_extaddr,
    strip_dns_sd_service_suffix,
)
from td_const import (
    EVE_NATIVE_LAYOUT_FILENAME, HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME, MDNS_SCOPES_BR_FILENAME,
    MDNS_SCOPES_HAP_FILENAME, OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME,
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME, OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME,
    OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME, THREAD_TOOLS_DIAGNOSTICS_FILENAME, THREAD_WATCH_DEVICES_FILENAME,
)
from td_network_identity import network_id_from_ext_pan_id
from util_data import network_scope_path

# Best name first. "found" is the placeholder used when no source has a name.
NAME_SOURCES = ("mdns-br", "ha-matter", "eve", "mdns-hap", "thread-watch", "generated", "found")
PLACEHOLDER_PREFIX = "found-"
_IDENTITY_FIELDS = {*EXTADDR_FIELD_ALIASES, "eui", "eui64"}
_PLACEHOLDER_NAME = re.compile(
    r"(?:found-|offline-).*|(?:Apple Thread )?Router \(?[0-9A-F]{2}\)?", re.IGNORECASE
)


class SourceSkipped(ValueError):
    """A file cannot be used; the message is the reported status."""


@dataclass(frozen=True)
class Sighting:
    address: str
    eui: str | None
    ips: frozenset
    observed: datetime
    basis: str
    file: str
    row: int
    # Only diagnostics files decide which address an EUI uses now.
    diagnostic: bool
    conflict: bool = False


@dataclass
class Evidence:
    sightings: list[Sighting] = field(default_factory=list)
    # {name source: {extAddress: {name}}}
    names: dict = field(default_factory=lambda: defaultdict(lambda: defaultdict(set)))
    # [(name source, name, IPv6 addresses)]
    ip_names: list = field(default_factory=list)
    sources: list[dict] = field(default_factory=list)


def digest(data):
    return hashlib.sha256(data).hexdigest()


def strict_json(raw):
    def unique_object(pairs):
        obj = {}
        for key, value in pairs:
            if key in obj:
                raise ValueError(f"duplicate JSON key {key}")
            obj[key] = value
        return obj

    def reject_constant(value):
        raise ValueError(f"invalid JSON constant {value}")

    return json.loads(raw, object_pairs_hook=unique_object, parse_constant=reject_constant)


def parse_time(value):
    if not isinstance(value, str):
        raise ValueError("missing time")
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("time has no timezone")
    return parsed.astimezone(timezone.utc)


def _epoch(value):
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        raise ValueError("invalid epoch time")
    return datetime.fromtimestamp(value, timezone.utc)


def _identifier(value, normalize):
    normalized = normalize(value)
    if normalized in ("0" * 16, "f" * 16):
        raise ValueError("placeholder identifier")
    return normalized


def valid_address(value):
    return _identifier(value, normalize_valid_extaddr)


def valid_eui(value):
    return _identifier(value, normalize_valid_eui)


def _device_ips(values):
    """Keep addresses that identify one device: not link-local, multicast, or RLOC/ALOC."""
    result = set()
    for value in values if isinstance(values, list) else ():
        if isinstance(value, dict):
            value = value.get("address")
        try:
            ip = ipaddress.IPv6Address(value) if isinstance(value, str) else None
        except ValueError:
            continue
        if ip is None:
            continue
        locator = (int(ip) >> 16) & 0xFFFFFFFFFFFF == 0x000000FFFE00
        if not (locator or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_loopback):
            result.add(ip)
    return frozenset(result)


def read_stable(path):
    """Return the bytes and mtime of one unchanged file, or (None, None) if missing."""
    def identity(stat):
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns

    try:
        before = path.stat()
        raw = path.read_bytes()
        after = path.stat()
    except FileNotFoundError:
        return None, None
    if identity(before) != identity(after):
        raise SourceSkipped("changed-while-reading")
    return raw, before.st_mtime_ns


def _check_scope(raw, companion, network):
    if companion is None:
        return "operator-assumed"
    try:
        scope = strict_json(companion)
        if not isinstance(scope, dict) or scope.get("snapshotSha256") != digest(raw):
            raise ValueError("digest mismatch")
        provenance, pan = scope.get("provenance"), scope.get("extPanId")
        if provenance == "unknown" and pan is None:
            return "operator-assumed"
        if provenance not in ("observed", "operator"):
            raise ValueError("invalid provenance")
        found = network_id_from_ext_pan_id(pan)
    except (ValueError, TypeError, AttributeError, RecursionError) as exc:
        raise SourceSkipped("invalid-companion") from exc
    if found != network:
        raise SourceSkipped("wrong-network")
    return provenance


def _same_network(pan, network):
    try:
        return network_id_from_ext_pan_id(pan) == network
    except (ValueError, TypeError, AttributeError):
        return False


class _File:
    """One source file, with shared age and identity checks."""

    def __init__(self, name, mtime_ns, network, now, max_age, evidence):
        self.name, self.network, self.now, self.max_age = name, network, now, max_age
        self.mtime = datetime.fromtimestamp(mtime_ns / 1e9, timezone.utc)
        self.evidence = evidence
        self.excluded = Counter()
        self.ages = defaultdict(list)

    def sight(self, index, address, *, eui=None, ips=(), time=None, parse=parse_time,
              diagnostic=False, conflict=False):
        """Record a recent sighting. The file mtime is used only when a row has no time."""
        try:
            observed = self.mtime if time is None else parse(time)
        except (ValueError, OverflowError, OSError):
            self.excluded["invalid-observation-time"] += 1
            return
        age = (self.now - observed).total_seconds()
        if not 0 <= age <= self.max_age:
            self.excluded["future-observation" if age < 0 else "stale-observation"] += 1
            return
        basis = "file-mtime" if time is None else "observation-timestamp"
        self.ages[basis].append(age)
        self.evidence.sightings.append(Sighting(
            address, eui, _device_ips(ips), observed, basis, self.name, index, diagnostic, conflict,
        ))

    def name_for(self, source, value, *, address=None, ips=None):
        try:
            name = normalize_valid_device_label(value)
        except ValueError:
            return
        if _PLACEHOLDER_NAME.fullmatch(name):
            return
        if address is not None:
            self.evidence.names[source][address].add(name)
        elif ips:
            self.evidence.ip_names.append((source, name, ips))

    def address(self, value):
        try:
            return valid_address(value)
        except ValueError:
            self.excluded["invalid-identity"] += 1
            return None


def _dicts(rows, source):
    if not isinstance(rows, list):
        raise SourceSkipped("malformed")
    for index, row in enumerate(rows):
        if isinstance(row, dict):
            yield index, row
        else:
            source.excluded["invalid-record"] += 1


def _merge_identity_conflict(row):
    conflicts = row.get("_merge_conflicts", [])
    return not isinstance(conflicts, list) or any(
        isinstance(entry, dict) and entry.get("path") in _IDENTITY_FIELDS for entry in conflicts
    )


def _diagnostics(time_key):
    def read(data, source):
        for index, row in _dicts(data, source):
            try:
                addresses = {valid_address(row[key]) for key in EXTADDR_FIELD_ALIASES if key in row}
                euis = {valid_eui(row[key]) for key in ("eui", "eui64") if row.get(key) is not None}
                if len(addresses) != 1 or len(euis) > 1:
                    raise ValueError("missing or conflicting identity")
            except ValueError:
                source.excluded["invalid-identity"] += 1
                continue
            conflict = _merge_identity_conflict(row)
            if conflict:
                source.excluded["identity-merge-conflict"] += 1
            values = row.get("ipv6Addresses")
            source.sight(
                index, addresses.pop(), eui=euis.pop() if euis else None,
                ips=[*(values if isinstance(values, list) else ()), row.get("omrIpv6Address")],
                time=row.get(time_key), diagnostic=True, conflict=conflict,
            )
    return read


def _thread_tools(data, source):
    for index, row in _dicts(data.get("diagnostics") if isinstance(data, dict) else None, source):
        address = source.address(row.get("extMacAddr"))
        if address is None:
            continue
        try:
            eui = valid_eui(row["eui64"]) if row.get("eui64") is not None else None
        except ValueError:
            source.excluded["invalid-identity"] += 1
            continue
        source.sight(index, address, eui=eui, ips=row.get("addrs"), diagnostic=True)


def _border_routers(data, source):
    for index, row in _dicts(data, source):
        if row.get("scope") != "_meshcop._udp.local." or row.get("event") == "remove":
            continue
        if not _same_network(row.get("extPanId"), source.network):
            source.excluded["other-network"] += 1
            continue
        address = source.address(row.get("extAddress"))
        if address is not None:
            source.sight(index, address, time=row.get("capturedAtIso"))
            source.name_for("mdns-br", strip_dns_sd_service_suffix(row.get("name"), row["scope"]),
                            address=address)


def _vendor_model(matter):
    if isinstance(label := matter.get("productLabel"), str) and label.strip():
        return label
    vendor, model = matter.get("vendorName"), matter.get("vendorModel")
    if not all(isinstance(value, str) and value.strip() for value in (vendor, model)):
        return None
    vendor, model = vendor.strip(), model.strip()
    return model if model.lower().startswith(vendor.lower() + " ") else f"{vendor} {model}"


def _ha_matter(data, source):
    for index, row in _dicts(data, source):
        thread, matter = row.get("thread"), row.get("matter")
        if not isinstance(thread, dict) or not isinstance(matter, dict) or not thread.get("extAddress"):
            continue
        if not _same_network(thread.get("extendedPanId"), source.network):
            source.excluded["other-network"] += 1
            continue
        address = source.address(thread["extAddress"])
        if address is None:
            continue
        if row.get("available") is True:
            source.sight(index, address, ips=row.get("ipv6Addresses"), time=row.get("sourceObservedAt"))
        source.name_for("ha-matter", matter.get("rawNodeLabel"), address=address)
        source.name_for("generated", _vendor_model(matter), address=address)


def _thread_watch(data, source):
    for index, row in _dicts(data, source):
        details = row.get("threadWatch")
        if not isinstance(details, dict) or details.get("rotated_to"):
            continue
        address = source.address(row.get("extAddress"))
        if address is not None:
            source.sight(index, address, time=details.get("last_seen"), parse=_epoch)
            source.name_for("thread-watch", row.get("deviceLabel"), address=address)


def _hap(data, source):
    for _, row in _dicts(data, source):
        if row.get("scope") != "_hap._udp.local." or row.get("event") == "remove":
            continue
        info = row.get("serviceInfo")
        parsed = info.get("addressesParsed") if isinstance(info, dict) else None
        ips = _device_ips([row.get("omrIpv6Address"), *(parsed if isinstance(parsed, list) else ())])
        source.name_for("mdns-hap", strip_dns_sd_service_suffix(row.get("name"), row["scope"]), ips=ips)


def _eve(data, source):
    for _, node in _dicts(data.get("nodes") if isinstance(data, dict) else None, source):
        source.name_for("eve", node.get("name"), ips=_device_ips(node.get("ip_addresses")))


_READERS = {
    OTBR_CLI_NETWORKDIAG_FETCH_ALL_FILENAME: _diagnostics("capturedAtIso"),
    OTBR_CLI_NETWORKDIAG_MULTICAST_NETWORK_FILENAME: _diagnostics("capturedAtIso"),
    OTBR_RESTAPI_DIAGNOSTICS_FETCH_ALL_FILENAME: _diagnostics("created"),
    OTBR_RESTAPI_DIAGNOSTICS_LIST_FILENAME: _diagnostics("created"),
    THREAD_TOOLS_DIAGNOSTICS_FILENAME: _thread_tools,
    MDNS_SCOPES_BR_FILENAME: _border_routers,
    HA_MATTER_WS_DEVICES_FETCH_ALL_FILENAME: _ha_matter,
    THREAD_WATCH_DEVICES_FILENAME: _thread_watch,
    MDNS_SCOPES_HAP_FILENAME: _hap,
    EVE_NATIVE_LAYOUT_FILENAME: _eve,
}
SOURCE_FILES = tuple(_READERS)


def collect_evidence(directory, network, now, max_age):
    """Read every source. An unusable file is reported and never blocks the others."""
    evidence = Evidence()
    for name, reader in _READERS.items():
        path = directory / name
        summary = {"file": name, "status": "missing", "qualified": 0}
        evidence.sources.append(summary)
        partial = Evidence()
        try:
            raw, mtime = read_stable(path)
            if raw is None:
                continue
            companion, _ = read_stable(network_scope_path(path))
            summary["scope"] = _check_scope(raw, companion, network)
            source = _File(name, mtime, network, now, max_age, partial)
            try:
                reader(strict_json(raw), source)
            except SourceSkipped:
                raise
            except (ValueError, TypeError, AttributeError, KeyError, RecursionError) as exc:
                raise SourceSkipped("malformed") from exc
        except SourceSkipped as exc:
            summary["status"] = str(exc)
            continue
        except OSError:
            summary["status"] = "unreadable"
            continue
        names = len(partial.ip_names) + sum(len(items) for items in partial.names.values())
        summary.update(
            status="qualified" if partial.sightings or names else "no-qualified-observations",
            qualified=len(partial.sightings), names=names, excluded=dict(source.excluded),
            freshness={basis: {"count": len(ages), "minAgeSeconds": round(min(ages), 3),
                               "maxAgeSeconds": round(max(ages), 3)}
                       for basis, ages in source.ages.items()},
        )
        evidence.sightings.extend(partial.sightings)
        evidence.ip_names.extend(partial.ip_names)
        for kind, by_address in partial.names.items():
            for address, values in by_address.items():
                evidence.names[kind][address] |= values
    return evidence


def names_by_source(evidence):
    """Return {source: {extAddress: name}}, omitting ambiguous matches and names."""
    owners = defaultdict(set)
    for sighting in evidence.sightings:
        for ip in sighting.ips:
            owners[ip].add(sighting.address)
    names = defaultdict(lambda: defaultdict(set))
    for source, by_address in evidence.names.items():
        for address, values in by_address.items():
            names[source][address] |= values
    for source, name, ips in evidence.ip_names:
        matches = set().union(*(owners.get(ip, ()) for ip in ips))
        if len(matches) == 1:
            names[source][matches.pop()].add(name)
    return {source: {address: next(iter(values)) for address, values in by_address.items() if len(values) == 1}
            for source, by_address in names.items()}
