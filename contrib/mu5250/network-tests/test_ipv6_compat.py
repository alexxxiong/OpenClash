"""Offline IPv6 compatibility lifecycle, packet exclusions and failure rollback."""
import copy
import hashlib
import json
import shlex
import subprocess
import sys

import run_tests as h

SOURCE = h.ROOT.parent / 'ipv6-tcp-compat.sh'
SNAPSHOT = h.ROOT / 'reviewed-ipv6-tcp-compat.sh'


def network(lab):
    return copy.deepcopy({k: lab.state[k] for k in ('tables', 'rules', 'routes')})


def packet(lab, dst, proto='tcp', port=443, iface='br-lan'):
    p = {'protocol': proto, 'port': port, 'iface': iface, 'out_iface': 'mu-oc-tun',
         'mark': 0, 'ctstate': 'NEW', 'src': '2001:db8:3::120', 'dst': dst}
    h.walk_chain(lab.state, 6, 'raw', 'PREROUTING', p)
    h.walk_chain(lab.state, 6, 'mangle', 'PREROUTING', p)
    nat = h.walk_chain(lab.state, 6, 'nat', 'PREROUTING', p)
    return p, nat


def main():
    h.prepare()
    SNAPSHOT.write_bytes(SOURCE.read_bytes())
    subprocess.run([str(h.BASH), '-n', str(SNAPSHOT)], check=True)

    @h.case('IPv6 TCP compatibility: TUN + UNTRACKED; DNS/local/IPv4/UDP unchanged')
    def matrix():
        lab = h.Lab('ipv6-compat-matrix', 'all', 'tun')
        lab.install()
        initial4 = copy.deepcopy({k: v for k, v in lab.state['tables'].items() if k.startswith('4:')})
        assert lab.run(script=SNAPSHOT).returncode == 0
        p, verdict = packet(lab, '2606:4700:4700::1111')
        assert p['ctstate'] == 'UNTRACKED' and p['mark'] == 0x7250 and verdict == ('ACCEPT', None)
        assert h.policy_route(lab.state, 6, p['dst'], p['mark'])['table'] == 7250
        assert h.walk_chain(lab.state, 6, 'filter', 'FORWARD', p) == ('ACCEPT', None)
        for dst in ('::1', 'fc00::99', 'fe80::99', 'ff02::1', '2001:db8:3::1'):
            p, verdict = packet(lab, dst)
            assert p['ctstate'] == 'NEW' and p['mark'] == 0 and verdict is None, (dst, p, verdict)
        for proto in ('tcp', 'udp'):
            p, verdict = packet(lab, '2606:4700:4700::1111', proto, 53)
            assert p['ctstate'] == 'NEW' and p['mark'] == 0 and verdict == ('REDIRECT', 17874)
        p, _ = packet(lab, '2606:4700:4700::1111', 'udp')
        assert p['ctstate'] == 'NEW' and p['mark'] == 0x7250
        assert initial4 == {k: v for k, v in lab.state['tables'].items() if k.startswith('4:')}
        for iface, output, mark, state in [('wan', 'br-lan', 0x7250, 'UNTRACKED'),
                                           ('br-guest', 'mu-oc-tun', 0x7250, 'UNTRACKED'),
                                           ('br-lan', 'mu-oc-tun', 0, 'UNTRACKED'),
                                           ('br-lan', 'mu-oc-tun', 0x7250, 'NEW')]:
            assert h.forward_verdict(lab.state, 6, 'tcp', iface, output, mark, state) == ('DROP', None)
        assert h.forward_verdict(lab.state, 6, 'tcp', 'mu-oc-tun', 'br-lan', 0, 'UNTRACKED') == ('ACCEPT', None)

    @h.case('IPv6 compatibility: idempotent start and exact recorded-interface stop')
    def lifecycle():
        lab = h.Lab('ipv6-compat-lifecycle', 'all', 'tun'); lab.install(); original = network(lab)
        assert lab.run(script=SNAPSHOT).returncode == 0
        installed = network(lab)
        assert lab.run(script=SNAPSHOT).returncode == 0 and network(lab) == installed
        assert lab.run('stop', iface='br-guest', script=SNAPSHOT).returncode == 0
        assert network(lab) == original
        assert lab.run('stop', script=SNAPSHOT).returncode == 0

    @h.case('IPv6 compatibility: unowned chain collision and missing route preserve working network')
    def preflight():
        for collision in (True, False):
            lab = h.Lab('ipv6-compat-preflight-' + str(collision), 'all', 'tun'); lab.install()
            if collision:
                lab.state['tables']['6:raw']['MU_OC6_RAW'] = []
            else:
                lab.state['routes'] = [r for r in lab.state['routes'] if r['table'] != 7250]
            original = network(lab)
            assert lab.run(script=SNAPSHOT).returncode == 73 and network(lab) == original

    @h.case('IPv6 compatibility: partial attach rollback; failed detach retains ownership for retry')
    def failures():
        lab = h.Lab('ipv6-compat-failure', 'all', 'tun'); lab.install(); original = network(lab)
        lab.inject('ip6tables', ['-t', 'raw', '-I', 'PREROUTING', '1', '-i', 'br-lan', '-j', 'MU_OC6_RAW'])
        assert lab.run(script=SNAPSHOT).returncode != 0 and network(lab) == original
        assert not (lab.base / 'run/ipv6-tcp.owned').exists()
        assert lab.run(script=SNAPSHOT).returncode == 0
        lab.inject('ip6tables', ['-t', 'raw', '-D', 'PREROUTING', '-i', 'br-lan', '-j', 'MU_OC6_RAW'])
        assert lab.run('stop', script=SNAPSHOT).returncode != 0
        assert (lab.base / 'run/ipv6-tcp.owned').exists()
        assert lab.run('stop', script=SNAPSHOT).returncode == 0 and network(lab) == original

    @h.case('IPv6 compatibility: network start/stop integration and TPROXY transition')
    def integration():
        lab = h.Lab('ipv6-compat-integration', 'all', 'tun')
        (lab.base / 'bin').mkdir(parents=True)
        command = ['/bin/bash', '--noprofile', '--norc', '--posix',
                   h.bash_path(h.ROOT / 'launcher.sh'), h.bash_path(SNAPSHOT)]
        (lab.base / 'bin/ipv6-tcp-compat.sh').write_text(
            '#!/bin/sh\nexec ' + shlex.join(command) + ' "$@"\n', encoding='utf-8', newline='\n')
        lab.install()
        assert (lab.base / 'run/ipv6-tcp.owned').exists()
        lab.state['uci']['mu5250_udp_engine'] = 'tproxy'
        assert lab.run('reload').returncode == 0
        assert not (lab.base / 'run/ipv6-tcp.owned').exists()
        assert not any(k.startswith('MU_OC6_') for t in lab.state['tables'].values() for k in t)
        assert lab.run('stop').returncode == 0
        lab.assert_clean()

    digest = hashlib.sha256(SOURCE.read_bytes()).hexdigest()
    result_path = h.ROOT / 'ipv6-compat-results.json'
    if h.ONLY and result_path.exists():
        previous = json.loads(result_path.read_text(encoding='utf-8'))
        if previous['sha256'] == digest:
            updated = {r['name'] for r in h.RESULTS}
            h.RESULTS[:0] = [r for r in previous['tests'] if r['name'] not in updated]
    report = {'sha256': digest,
              'passed': sum(r['pass'] for r in h.RESULTS), 'tests': h.RESULTS}
    result_path.write_text(json.dumps(report, indent=2), encoding='utf-8')
    return 0 if all(r['pass'] for r in h.RESULTS) else 1


if __name__ == '__main__':
    sys.exit(main())
