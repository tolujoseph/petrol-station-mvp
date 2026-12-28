"""Client addresses in the forms proxies write them."""
from django.test import RequestFactory, SimpleTestCase, override_settings
from daily_ops.services.security_audit import source_ip


class AddressFormTests(SimpleTestCase):
    @override_settings(SECURITY_TRUSTED_PROXIES=['203.0.113.0/24', '2001:db8:1::/48', '::ffff:192.0.2.0/120'])
    def test_ports_brackets_and_mapped_addresses(self):
        for remote, header, expected in (
                ('203.0.113.4:5000', '198.51.100.9:443', '198.51.100.9'), ('::ffff:203.0.113.4', '::ffff:198.51.100.9', '198.51.100.9'),
                ('[2001:db8:1::5]:443', '[2001:db8:2::9]:8080, [2001:db8:1::6]', '2001:db8:2::9'), ('2001:db8:1::5', '2001:db8:2::9', '2001:db8:2::9'),
                ('192.0.2.7', '198.51.100.9', '198.51.100.9'), ('203.0.113.4', '198.51.100.9:http', '203.0.113.4'), ('203.0.113.4', '[198.51.100.9', '203.0.113.4')):
            with self.subTest(remote=remote, header=header):
                self.assertEqual(source_ip(RequestFactory().get('/', REMOTE_ADDR=remote, HTTP_X_FORWARDED_FOR=header)), expected)
