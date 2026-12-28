"""Read network addresses the way proxies write them."""
import re
from ipaddress import ip_address, ip_network


def parse_address(text):
    """An address with an optional port, optional IPv6 brackets, and IPv4-mapped IPv6 as IPv4. Raises ValueError."""
    text = text.strip()
    if match := re.fullmatch(r'\[([^\]]+)\](?::\d{1,5})?', text) or re.fullmatch(r'([^:]+):\d{1,5}', text):
        text = match[1]
    value = ip_address(text)
    return getattr(value, 'ipv4_mapped', None) or value


def parse_network(text):
    network = ip_network(text, strict=False)
    mapped = getattr(network.network_address, 'ipv4_mapped', None)
    return ip_network(f'{mapped}/{network.prefixlen - 96}') if mapped and network.prefixlen >= 96 else network
