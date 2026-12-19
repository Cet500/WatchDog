"""Host-scoped disk identity. Raw WWID text and serial numbers never leave this module.

A port, drive letter, model or size is recorded only as a name or a connection.
It is not an identifier. A filesystem UUID belongs to the volume, not the disk.
"""
import hashlib
from dataclasses import dataclass, replace


_WWID_PREFIXES = frozenset({'naa', 'eui', 't10', 'uuid', 'nvme'})


@dataclass(frozen=True)
class DeviceBinding:
    device_key: str
    source: str
    system_name: str
    connection: str | None
    seen_from: int
    confirmed_at: int
    seen_until: int | None
    reliable: bool
    boundary: bool
    span_id: str


@dataclass(frozen=True)
class VolumeLink:
    volume_id: str
    mount_path: str
    device_key: str | None
    source: str
    system_name: str | None
    connection: str | None
    seen_from: int
    confirmed_at: int
    seen_until: int | None
    reliable: bool
    boundary: bool
    span_id: str
    series_target: str


@dataclass(frozen=True)
class SmartLink:
    series_target: str
    device_key: str
    source: str
    system_name: str | None
    connection: str | None
    seen_from: int
    confirmed_at: int
    seen_until: int | None
    reliable: bool
    boundary: bool
    span_id: str


@dataclass(frozen=True)
class IdentityLedger:
    bindings: tuple[DeviceBinding, ...] = ()
    volumes: tuple[VolumeLink, ...] = ()
    next_episode: int = 1
    next_span: int = 1
    blocked: frozenset = frozenset()
    smart: tuple[SmartLink, ...] = ()


def empty_ledger():
    return IdentityLedger()


def host_key(token):
    """Opaque id for one accepted WWID. The token itself is not part of the result."""
    digest = hashlib.sha256(token.encode('utf-8')).hexdigest()[:32]
    return f'host:{digest}'


def accepted_wwid(value):
    """Kernel WWID, or None when the text is a model, port, letter, size or serial."""
    text = _token(value)
    if text is None:
        return None
    prefix, dot, body = text.partition('.')
    if dot != '.' or prefix.lower() not in _WWID_PREFIXES or not body.strip():
        return None
    return text


def rate_tokens(items):
    """Token for each disk name, or None when that token names more than one disk.

    A partition and its holder are one disk, so they keep the token. Two physical
    disks that present one token both lose it: the following pair must not continue
    the counters from when that token was unique.
    """
    rows = []
    owners = {}
    for name, token, holder in items:
        cleaned = _token(token)
        physical = _name(holder) or name
        rows.append((name, cleaned, physical))
        if cleaned:
            owners.setdefault(cleaned, set()).add(physical)
    shared = {token for token, disks in owners.items() if len(disks) > 1}
    return {name: None if token in shared else token for name, token, _physical in rows}


def fold_disks(ledger, sightings, at, *, census_ok):
    """Apply one successful disk census. A failed census leaves the ledger alone.

    Without an accepted unique WWID the association lasts only while the same
    name and connection stay visible. A repeated WWID is ambiguous and does not
    join either name to the previous disk. A unique WWID that moves to another
    name keeps the same device and the same comparable span.
    """
    stamp = _stamp(at)
    if not census_ok or stamp is None or _stale(ledger, stamp):
        return ledger
    physical = _physical_sightings(sightings)
    counts = {}
    for sight in physical:
        if sight.token:
            counts[sight.token] = counts.get(sight.token, 0) + 1
    blocked = set(ledger.blocked)
    for token, count in counts.items():
        if count > 1:
            blocked.add(host_key(token))
    state = {
        'episode': ledger.next_episode,
        'span': ledger.next_span,
        'blocked': blocked,
    }
    open_by_name = {}
    kept = []
    for binding in ledger.bindings:
        if binding.seen_until is None:
            open_by_name.setdefault(binding.system_name, binding)
        else:
            kept.append(binding)
    volumes = list(ledger.volumes)
    continued = []
    pending = []
    seen = set()
    for sight in physical:
        seen.add(sight.name)
        previous = open_by_name.get(sight.name)
        kind, key, reliable = _classify(sight, counts, previous, state)
        if (
            previous is not None
            and previous.device_key == key
            and previous.source == kind
            and previous.connection == sight.connection
            and previous.reliable == reliable
        ):
            continued.append(replace(previous, confirmed_at=stamp))
            continue
        pending.append((sight, kind, key, reliable, previous))
    for name, previous in open_by_name.items():
        if name in seen and any(item.system_name == name for item in continued):
            continue
        kept.append(replace(previous, seen_until=previous.confirmed_at))
        volumes = _close_disk_volumes(volumes, name)
    opened = []
    for sight, kind, key, reliable, _previous in pending:
        span_id, boundary, state = _open_span(
            kept + continued + opened, sight.name, kind, key, state)
        opened.append(DeviceBinding(
            key, kind, sight.name, sight.connection, stamp, stamp, None,
            reliable, boundary, span_id))
    bindings = tuple(sorted(
        [*kept, *continued, *opened],
        key=lambda item: (item.seen_from, item.system_name, item.device_key, item.span_id)))
    volume_rows = tuple(sorted(volumes, key=_volume_order))
    return IdentityLedger(
        bindings, volume_rows, state['episode'], state['span'], frozenset(state['blocked']),
        ledger.smart)


def fold_smart(ledger, targets, at, *, census_ok):
    """Attach SMART series to the open disk of ``/dev/<name>``, or to visibility.

    A path that is not a single block name is not matched by model, serial or
    port. The series key stays ``smart:<path>|<type>``. This does not move old
    windows onto another key.
    """
    stamp = _stamp(at)
    if not census_ok or stamp is None or _smart_stale(ledger, stamp):
        return ledger
    open_disks = {
        binding.system_name: binding
        for binding in ledger.bindings if binding.seen_until is None}
    closed = [link for link in ledger.smart if link.seen_until is not None]
    open_links = [link for link in ledger.smart if link.seen_until is None]
    by_target = {link.series_target: link for link in open_links}
    state = {'episode': ledger.next_episode, 'span': ledger.next_span}
    fresh = []
    seen = set()
    for target in _smart_targets(targets):
        seen.add(target)
        block = smart_block_name(target)
        disk = open_disks.get(block) if block else None
        previous = by_target.get(target)
        if disk is not None:
            if (
                previous is not None
                and previous.device_key == disk.device_key
                and previous.span_id == disk.span_id
                and previous.source == disk.source
                and previous.system_name == disk.system_name
                and previous.connection == disk.connection
                and previous.reliable == disk.reliable
            ):
                fresh.append(replace(previous, confirmed_at=stamp))
                continue
            if previous is not None:
                closed.append(replace(previous, seen_until=previous.confirmed_at))
            boundary = _smart_open_boundary(ledger, target, disk, previous)
            fresh.append(SmartLink(
                target, disk.device_key, disk.source, disk.system_name, disk.connection,
                stamp, stamp, None, disk.reliable, boundary, disk.span_id))
            continue
        if (
            previous is not None
            and previous.source == 'visibility'
            and previous.system_name == block
            and not previous.reliable
        ):
            fresh.append(replace(previous, confirmed_at=stamp))
            continue
        if previous is not None:
            closed.append(replace(previous, seen_until=previous.confirmed_at))
        key = f'episode:{state["episode"]}'
        state['episode'] += 1
        fresh.append(SmartLink(
            target, key, 'visibility', block, None, stamp, stamp, None, False, True,
            _mint_span(state)))
    released = [
        replace(link, seen_until=link.confirmed_at)
        for link in open_links if link.series_target not in seen]
    smart = tuple(sorted([*closed, *released, *fresh], key=_smart_order))
    return replace(
        ledger, smart=smart, next_episode=state['episode'], next_span=state['span'])


def smart_block_name(target_id):
    """``sda`` for ``smart:/dev/sda`` or ``smart:/dev/sda|sat``. Anything else is unnamed."""
    if not isinstance(target_id, str) or not target_id.startswith('smart:'):
        return None
    path = target_id[6:].split('|', 1)[0]
    prefix = '/dev/'
    if not path.startswith(prefix):
        return None
    return _name(path[len(prefix):])


def span_at(ledger, series_target, block_name, when):
    """Span covering this SMART series, else its block name, at ``when``.

    None means no recorded span. Callers must not invent one.
    """
    stamp = _stamp(when)
    if stamp is None:
        return None
    smart_hits = [
        link for link in ledger.smart
        if link.series_target == series_target
        and link.seen_from <= stamp
        and (link.seen_until is None or stamp <= link.seen_until)]
    if smart_hits:
        return max(smart_hits, key=lambda link: (link.seen_from, link.confirmed_at)).span_id
    if not block_name:
        return None
    disk_hits = [
        binding for binding in ledger.bindings
        if binding.system_name == block_name
        and binding.seen_from <= stamp
        and (binding.seen_until is None or stamp <= binding.seen_until)]
    if not disk_hits:
        return None
    return max(disk_hits, key=lambda binding: (binding.seen_from, binding.confirmed_at)).span_id


def _smart_targets(targets):
    seen = []
    known = set()
    for target in targets or ():
        if not isinstance(target, str):
            continue
        text = target.strip()
        if (
            not text.startswith('smart:') or text == 'smart:host' or len(text) > 300
            or any(char in text for char in '\x00\r\n') or text in known
        ):
            continue
        known.add(text)
        seen.append(text)
    return seen


def _smart_stale(ledger, stamp):
    for link in ledger.smart:
        if link.seen_until is None and link.confirmed_at > stamp:
            return True
    return False


def _smart_open_boundary(ledger, target, disk, previous):
    if previous is not None and (
        previous.device_key != disk.device_key or previous.span_id != disk.span_id
    ):
        return True
    if previous is None:
        prior = [link for link in ledger.smart if link.series_target == target]
        if prior:
            latest = max(prior, key=lambda link: (link.seen_from, link.confirmed_at))
            return latest.device_key != disk.device_key or latest.span_id != disk.span_id
        return bool(disk.boundary)
    return False


def _smart_order(link):
    return (link.series_target, link.seen_from, link.span_id)


def fold_volumes(ledger, placements, at, *, census_ok):
    """Attach volumes to the open disk of their holder. Paths of one id stay together.

    A missing holder is not guessed from the path. A new volume id on the same
    disk does not continue the previous volume.
    """
    stamp = _stamp(at)
    if not census_ok or stamp is None or _stale(ledger, stamp):
        return ledger
    open_disks = {binding.system_name: binding for binding in ledger.bindings if binding.seen_until is None}
    closed = [link for link in ledger.volumes if link.seen_until is not None]
    open_links = [link for link in ledger.volumes if link.seen_until is None]
    used = [False] * len(open_links)
    fresh = []
    span_state = {'span': ledger.next_span}
    for volume_id, paths, holder in _placements(placements):
        for path in paths:
            device = open_disks.get(holder) if holder else None
            identity = _volume_identity(device, holder, volume_id, open_links, fresh, span_state)
            match = _take_open_volume(open_links, used, volume_id, path, identity)
            if match is not None:
                fresh.append(replace(match, confirmed_at=stamp))
                continue
            fresh.append(VolumeLink(
                volume_id, path, identity['device_key'], identity['source'], identity['system_name'],
                identity['connection'], stamp, stamp, None, identity['reliable'], identity['boundary'],
                identity['span_id'], volume_id))
    released = [
        replace(link, seen_until=link.confirmed_at)
        for link, taken in zip(open_links, used)
        if not taken]
    volumes = tuple(sorted([*closed, *released, *fresh], key=_volume_order))
    return replace(ledger, volumes=volumes, next_span=span_state['span'])


def published_rows(ledger):
    """Rows of ``metrics_device_links_v1``. No raw identifier is included."""
    rows = []
    for binding in ledger.bindings:
        rows.append({
            'kind': 'disk',
            'device_key': binding.device_key,
            'source': binding.source,
            'system_name': binding.system_name,
            'connection': binding.connection,
            'seen_from': binding.seen_from,
            'confirmed_at': binding.confirmed_at,
            'seen_until': binding.seen_until,
            'reliable': int(binding.reliable),
            'boundary': int(binding.boundary),
            'span_id': binding.span_id,
            'series_target': f'disk:{binding.system_name}',
            'volume_id': None,
            'mount_path': None,
        })
    for link in ledger.volumes:
        rows.append({
            'kind': 'volume',
            'device_key': link.device_key,
            'source': link.source,
            'system_name': link.system_name,
            'connection': link.connection,
            'seen_from': link.seen_from,
            'confirmed_at': link.confirmed_at,
            'seen_until': link.seen_until,
            'reliable': int(link.reliable),
            'boundary': int(link.boundary),
            'span_id': link.span_id,
            'series_target': link.series_target,
            'volume_id': link.volume_id,
            'mount_path': link.mount_path,
        })
    for link in ledger.smart:
        rows.append({
            'kind': 'smart',
            'device_key': link.device_key,
            'source': link.source,
            'system_name': link.system_name,
            'connection': link.connection,
            'seen_from': link.seen_from,
            'confirmed_at': link.confirmed_at,
            'seen_until': link.seen_until,
            'reliable': int(link.reliable),
            'boundary': int(link.boundary),
            'span_id': link.span_id,
            'series_target': link.series_target,
            'volume_id': None,
            'mount_path': None,
        })
    rows.sort(key=lambda row: (
        row['kind'], row['system_name'] or '', row['seen_from'],
        row['volume_id'] or '', row['mount_path'] or ''))
    return tuple(rows)


@dataclass(frozen=True)
class _Sighting:
    name: str
    token: str | None
    connection: str | None


def _physical_sightings(sightings):
    grouped = {}
    for name, token, connection, holder in _sighting_tuples(sightings):
        physical = _name(holder) or name
        if physical is None:
            continue
        accepted = accepted_wwid(token)
        link = _connection(connection, token)
        current = grouped.get(physical)
        whole = not _name(holder)
        if current is None:
            grouped[physical] = _Sighting(physical, accepted, link)
            continue
        chosen_token = current.token or accepted
        if whole:
            grouped[physical] = _Sighting(physical, chosen_token, link or current.connection)
        elif current.token is None or current.connection is None:
            grouped[physical] = _Sighting(
                physical, chosen_token, current.connection or link)
    return tuple(grouped[name] for name in sorted(grouped))


def _sighting_tuples(sightings):
    for item in sightings or ():
        if len(item) < 2:
            continue
        name = _name(item[0])
        if name is None:
            continue
        token = item[1]
        connection = item[2] if len(item) > 2 else None
        holder = item[3] if len(item) > 3 else None
        yield name, token, connection, holder


def _classify(sight, counts, previous, state):
    token = sight.token
    if token and counts.get(token, 0) > 1:
        kind, reliable = 'ambiguous', False
    elif token:
        kind, reliable = 'wwid', True
    else:
        kind, reliable = 'visibility', False
    if kind == 'wwid':
        return kind, host_key(token), reliable
    if (
        previous is not None
        and previous.source == kind
        and previous.connection == sight.connection
        and not previous.reliable
    ):
        return kind, previous.device_key, reliable
    key = f'episode:{state["episode"]}'
    state['episode'] += 1
    return kind, key, reliable


def _open_span(bindings, name, kind, key, state):
    if kind == 'wwid' and key in state['blocked']:
        state['blocked'].discard(key)
        return _mint_span(state), True, state
    if kind == 'wwid':
        prior = [item for item in bindings if item.device_key == key]
        if prior and all(item.seen_until is not None for item in prior):
            latest = max(prior, key=lambda item: (item.seen_from, item.confirmed_at))
            if latest.source == 'wwid' and latest.reliable:
                return latest.span_id, False, state
        name_used = any(item.system_name == name and item.device_key != key for item in bindings)
        return _mint_span(state), name_used, state
    return _mint_span(state), True, state


def _mint_span(state):
    span_id = f'span:{state["span"]}'
    state['span'] += 1
    return span_id


def _close_disk_volumes(volumes, system_name):
    updated = []
    for link in volumes:
        if link.seen_until is None and link.system_name == system_name:
            updated.append(replace(link, seen_until=link.confirmed_at))
        else:
            updated.append(link)
    return updated


def _placements(placements):
    for item in placements or ():
        if len(item) < 2:
            continue
        volume_id = _label(item[0])
        if volume_id is None:
            continue
        raw_paths = item[1] if isinstance(item[1], (tuple, list)) else (item[1],)
        paths = tuple(dict.fromkeys(path for path in (_label(path) for path in raw_paths) if path))
        if not paths:
            continue
        holder = _name(item[2]) if len(item) > 2 else None
        yield volume_id, paths, holder


def _volume_identity(device, holder, volume_id, open_links, fresh, span_state):
    if device is not None:
        return {
            'device_key': device.device_key,
            'source': device.source,
            'system_name': device.system_name,
            'connection': device.connection,
            'reliable': device.reliable,
            'boundary': device.boundary,
            'span_id': device.span_id,
        }
    for link in (*open_links, *fresh):
        if link.seen_until is not None or link.volume_id != volume_id or link.device_key is not None:
            continue
        if link.system_name == holder:
            return {
                'device_key': None,
                'source': 'volume',
                'system_name': holder,
                'connection': None,
                'reliable': False,
                'boundary': True,
                'span_id': link.span_id,
            }
    return {
        'device_key': None,
        'source': 'volume',
        'system_name': holder,
        'connection': None,
        'reliable': False,
        'boundary': True,
        'span_id': _mint_span(span_state),
    }


def _take_open_volume(open_links, used, volume_id, path, identity):
    for index, link in enumerate(open_links):
        if used[index]:
            continue
        if (
            link.volume_id == volume_id
            and link.mount_path == path
            and link.device_key == identity['device_key']
            and link.system_name == identity['system_name']
            and link.span_id == identity['span_id']
        ):
            used[index] = True
            return link
    return None


def _stale(ledger, stamp):
    for binding in ledger.bindings:
        if binding.seen_until is None and binding.confirmed_at > stamp:
            return True
    for link in ledger.volumes:
        if link.seen_until is None and link.confirmed_at > stamp:
            return True
    for link in ledger.smart:
        if link.seen_until is None and link.confirmed_at > stamp:
            return True
    return False


def _volume_order(link):
    return (link.volume_id, link.mount_path, link.seen_from, link.system_name or '')


def _stamp(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, float) and not value.is_integer():
        return None
    stamp = int(value)
    if stamp < 0:
        return None
    return stamp


def _token(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 256 or any(char in text for char in '\x00\r\n'):
        return None
    return text


def _name(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 128 or any(char in text for char in '\x00\r\n/\\'):
        return None
    return text


def _label(value):
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > 256 or any(char in text for char in '\x00\r\n'):
        return None
    return text


def _connection(value, token):
    text = _name(value)
    if text is None:
        return None
    raw = _token(token)
    if raw is not None and raw in text:
        return None
    return text
