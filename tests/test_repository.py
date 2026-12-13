"""The repository holds no installation's data: every IPv4 address is a documentation, loopback or wildcard one, every
URL host and e-mail domain a reserved example or a public service the adapter documents. An installation's addresses,
hosts and names live only in its own settings file."""

import ipaddress
import os
import re
import subprocess
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
NETWORKS = [ipaddress.ip_network(n) for n in ("192.0.2.0/24", "198.51.100.0/24", "203.0.113.0/24", "127.0.0.0/8", "0.0.0.0/32")]
HOSTS = re.compile(r"^(localhost|127\.0\.0\.1|(.+\.)?example(\.(org|com|net))?|(api\.)?github\.com|semver\.org|www\.conventionalcommits\.org|www\.apache\.org|docs\.renovatebot\.com|json-schema\.org)$")
MAIL_DOMAINS = re.compile(r"^((.+\.)?example\.(org|com|net)|users\.noreply\.github\.com)$")
IPV4 = re.compile(r"(?<![\w.])(\d{1,3}(?:\.\d{1,3}){3})(?![\w.]*\d)")
URL = re.compile(r"\bhttps?://([A-Za-z0-9.-]+)")
MAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)\b")


def files():
    try:
        listed = subprocess.run(["git", "ls-files", "-z"], cwd=REPO, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True).stdout
        names = [n for n in listed.decode().split("\0") if n]
    except (OSError, subprocess.CalledProcessError):
        names = []
    if not names:   # a release package: no git
        for base, dirs, found in os.walk(REPO):
            dirs[:] = [d for d in dirs if d not in (".git", "__pycache__")]
            names += [os.path.relpath(os.path.join(base, f), REPO) for f in found]
    return sorted(names)


class RepositoryTest(unittest.TestCase):
    def test_no_installation_data(self):
        found = []
        for name in files():
            with open(os.path.join(REPO, name), "rb") as handle:
                text = handle.read().decode("utf-8", "replace")
            for match in IPV4.finditer(text):
                try:
                    address = ipaddress.ip_address(match.group(1))
                except ValueError:
                    continue
                if not any(address in net for net in NETWORKS):
                    found.append("%s: address %s" % (name, address))
            for host in URL.findall(text):
                try:
                    if any(ipaddress.ip_address(host) in net for net in NETWORKS):
                        continue
                except ValueError:
                    pass
                if not HOSTS.match(host.rstrip(".").lower()):
                    found.append("%s: host %s" % (name, host))
            for domain in MAIL.findall(text):
                if not MAIL_DOMAINS.match(domain.lower()):
                    found.append("%s: e-mail domain %s" % (name, domain))
        self.assertEqual([], found, "an installation's data: use 192.0.2.x and example.org")


if __name__ == "__main__":
    unittest.main()
