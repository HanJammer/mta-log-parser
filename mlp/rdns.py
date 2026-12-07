"""
Reverse DNS names for clients that Postfix logged as ``unknown`` (``RESOLVE_CLIENT_NAMES``).

Mail servers that use an external DNS cannot name internal clients, so the importer looks up the PTR record itself,
with its own resolver (``DNS_SERVERS``), only for addresses in ``RESOLVE_NETWORKS``. Results are cached in the table
``dns_cache`` (names for ``DNS_CACHE_HOURS``, failures for an hour), so a run normally asks DNS nothing. Each run looks
up at most ``DNS_MAX_LOOKUPS`` addresses within ``DNS_LOOKUP_BUDGET`` seconds and never blocks the import beyond that.

The name goes into ``client.name``; ``client.host`` stays as logged. The name is not forward-confirmed - Postfix's
"unknown" may mean exactly that - so the UI shows it marked as looked up by the parser.
"""
import asyncio
import ipaddress
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Iterable, List, Optional, Tuple

from mlp import settings
from mlp.core import get_rethink, run

log = logging.getLogger(__name__)

CACHE_TABLE = 'dns_cache'
NEGATIVE_TTL = timedelta(hours=1)
CONCURRENCY = 16
NAME_MAX = 253
_NAME_RE = re.compile(r'[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,62})(?:\.[A-Za-z0-9_](?:[A-Za-z0-9_-]{0,62}))*')


def networks() -> List[ipaddress._BaseNetwork]:
    out = []
    for item in settings.resolve_networks:
        try:
            out.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            log.warning('RESOLVE_NETWORKS: %r is not a network, ignored.', item)
    return out


def wanted_ip(ip: str, nets: Iterable) -> Optional[str]:
    """The normalised address if it should be looked up, else None."""
    try:
        addr = ipaddress.ip_address(str(ip or '').removeprefix('IPv6:').strip())
    except ValueError:
        return None
    return str(addr) if any(addr in n for n in nets if n.version == addr.version) else None


def clean_name(name: str) -> Optional[str]:
    """A PTR target as a plain host name, or None if it is not one (the record is outside our control)."""
    name = (name or '').strip().rstrip('.')
    if not name or len(name) > NAME_MAX or not _NAME_RE.fullmatch(name):
        return None
    return name


def _is_unknown(client) -> bool:
    return isinstance(client, dict) and str(client.get('host') or '').lower() in ('', 'unknown') and client.get('ip')


async def lookup_ptr(resolver, ip: str) -> Tuple[Optional[str], bool]:
    """``(name or None, answered)``; answered is False for timeouts and server errors."""
    import dns.exception
    import dns.resolver
    import dns.reversename
    try:
        answer = await resolver.resolve(dns.reversename.from_address(ip), 'PTR')
    except (dns.resolver.NXDOMAIN, dns.resolver.NoAnswer):
        return None, True
    except (dns.exception.DNSException, OSError) as e:
        log.debug('PTR lookup of %s failed: %s', ip, e)
        return None, False
    for rr in answer:
        name = clean_name(str(rr.target))
        if name:
            return name, True
    return None, True


def make_resolver():
    import dns.asyncresolver
    resolver = dns.asyncresolver.Resolver(configure=not settings.dns_servers)
    if settings.dns_servers:
        resolver.nameservers = list(settings.dns_servers)
    resolver.timeout = settings.dns_timeout
    resolver.lifetime = settings.dns_timeout
    return resolver


def _expired(row: Optional[dict], now: datetime) -> bool:
    if not row or not isinstance(row.get('checked'), datetime):
        return True
    ttl = timedelta(hours=settings.dns_cache_hours) if row.get('name') else NEGATIVE_TTL
    return row['checked'] + ttl <= now


async def resolve_client_names(docs: List[dict], resolver=None) -> Dict[str, int]:
    """Set ``client.name`` on documents whose client is "unknown" and in RESOLVE_NETWORKS. Returns counters."""
    stats = {'addresses': 0, 'looked_up': 0, 'named': 0}
    if not settings.resolve_client_names:
        return stats
    nets = networks()
    by_ip: Dict[str, List[dict]] = {}
    for d in docs:
        c = d.get('client')
        if _is_unknown(c):
            ip = wanted_ip(c['ip'], nets)
            if ip:
                by_ip.setdefault(ip, []).append(c)
    stats['addresses'] = len(by_ip)
    if not by_ip:
        return stats

    r, conn, _ = await get_rethink()
    table = r.table(CACHE_TABLE)
    ips = list(by_ip)
    cached = {}
    for i in range(0, len(ips), 1000):
        for row in await run(table.get_all(*ips[i:i + 1000]), conn):
            cached[row['id']] = row
    now = datetime.now(timezone.utc)
    todo = [ip for ip in ips if _expired(cached.get(ip), now)][:max(0, settings.dns_max_lookups)]

    results: Dict[str, Tuple[Optional[str], bool]] = {}
    if todo:
        resolver = resolver or make_resolver()
        sem = asyncio.Semaphore(CONCURRENCY)

        async def one(ip):
            async with sem:
                results[ip] = await lookup_ptr(resolver, ip)

        try:
            await asyncio.wait_for(asyncio.gather(*(one(ip) for ip in todo)), timeout=settings.dns_lookup_budget)
        except asyncio.TimeoutError:
            log.warning('Reverse DNS: stopped after %ss with %d of %d lookups done (DNS_LOOKUP_BUDGET).',
                        settings.dns_lookup_budget, len(results), len(todo))
        stats['looked_up'] = len(results)
        failed = sum(1 for _, ok in results.values() if not ok)
        if failed:
            log.warning('Reverse DNS: %d of %d lookups got no answer (DNS_SERVERS=%s) - retried in an hour.',
                        failed, len(results), ','.join(settings.dns_servers) or 'system resolver')
        rows = []
        for ip, (name, ok) in results.items():
            old = cached.get(ip) or {}
            # a failed refresh keeps a name found earlier
            rows.append({'id': ip, 'name': name or ('' if ok else old.get('name', '')), 'checked': now, 'answered': ok})
        for row in rows:
            cached[row['id']] = row
        if rows:
            await run(table.insert(rows, conflict='replace'), conn)

    for ip, clients in by_ip.items():
        name = (cached.get(ip) or {}).get('name')
        if name:
            stats['named'] += 1
            for c in clients:
                c['name'] = name
    return stats
