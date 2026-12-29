#!/usr/bin/env python3
"""Render the Rook chart and exercise the actual Ceph alert expressions."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

from lib.test_helpers import REPO_ROOT as ROOT, load_yaml

CLUSTER = ROOT / 'kubernetes/apps/rook-ceph/rook-ceph/cluster'
OBSERVABILITY = ROOT / 'kubernetes/apps/observability/kube-prometheus-stack/app'
ALERTS = ('CephOSDDownHigh', 'CephOSDDown', 'CephOSDHostDown', 'CephPGUnavailableBlockingIO')
CEPH = 'cluster="rook-ceph"'
DRAIN = 'tuppr_ceph_upgrade_status_timestamp_seconds{upgrade="talos",parallelism="1",run_started_at="run1"'


def cmd(*args, data=None):
    return subprocess.run(args, input=data, text=True, check=True, stdout=subprocess.PIPE).stdout


def yaml_obj(path):
    return load_yaml(path)


def fixture(name, *, marker=True, first='1 0+0x90', other='1+0x91', active='8+0x91',
            pg_avail='0+0x91', health='0 1+0x90', drain=None, completion=None,
            unsupported='stale', points=()):
    series = [
        (f'ceph_osd_up{{{CEPH},ceph_daemon="osd.3"}}', first),
        (f'ceph_osd_up{{{CEPH},ceph_daemon="osd.4"}}', other),
        (f'ceph_osd_up{{{CEPH},ceph_daemon="osd.0"}}', '1+0x91'),
        (f'ceph_osd_up{{{CEPH},ceph_daemon="osd.1"}}', '1+0x91'),
        (f'ceph_health_status{{{CEPH}}}', health),
        (f'ceph_pg_total{{{CEPH},pool_id="1"}}', '8+0x91'),
        (f'ceph_pg_active{{{CEPH},pool_id="1"}}', active),
        (f'ceph_health_detail{{{CEPH},name="PG_AVAILABILITY"}}', pg_avail),
        (f'ceph_health_detail{{{CEPH},name="OSD_HOST_DOWN"}}', '0 1+0x90'),
        (f'ceph_health_detail{{{CEPH},name="OSD_DOWN"}}', '0 1+0x90'),
    ]
    for osd, host in (('3', 'k8s-chronos'), ('4', 'k8s-coeus'), ('0', 'k8s-tethys'), ('1', 'k8s-oceanus')):
        series.append((f'ceph_osd_metadata{{{CEPH},ceph_daemon="osd.{osd}",hostname="{host}"}}', '1+0x91'))
    if marker:
        series.append((DRAIN + ',hostname="k8s-chronos",phase="Draining"}', drain or '0+0x12 stale'))
        series.append((DRAIN + ',hostname="",phase="Completed"}', completion or '_x12 180+0x79'))
    else:
        series.append((DRAIN + ',hostname="",phase="Completed"}', unsupported))
    return {
        'name': name,
        'interval': '15s',
        'input_series': [{'series': metric, 'values': samples} for metric, samples in series],
        'promql_expr_test': [
            {'expr': f'count(ALERTS{{alertname=~"{pattern}",alertstate="firing"}}) or vector(0)',
             'eval_time': at, 'exp_samples': [{'labels': '{}', 'value': value}]}
            for at, pattern, value in points
        ],
    }


def main():
    values = yaml_obj(OBSERVABILITY / 'helmrelease.yaml')['spec']['values']
    resources = values['kube-state-metrics']['customResourceState']['config']['spec']['resources']
    resource, = [r for r in resources if r.get('metricNamePrefix') == 'tuppr_ceph']
    assert resource['labelsFromPath'] == {
        'upgrade': ['metadata', 'name'], 'hostname': ['status', 'currentNode'],
        'phase': ['status', 'phase'], 'parallelism': ['spec', 'parallelism'],
        'run_started_at': ['status', 'startedAt'],
    }, 'the custom resource labels must resolve from the resource, not the timestamp scalar'
    metric, = resource['metrics']
    assert metric['each']['gauge'] == {'path': ['status', 'lastUpdated']}
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        source = yaml_obj(CLUSTER / 'ocirepository.yaml')['spec']
        values = yaml_obj(CLUSTER / 'helmrelease.yaml')['spec']['values']
        (tmp / 'values.json').write_text(json.dumps(values))
        rendered_path = tmp / 'rendered.yaml'
        cmd(
            str(ROOT / 'scripts/helm-template-retry'),
            '--output', str(rendered_path),
            '--',
            'template', 'rook-ceph-cluster', source['url'], '--version', source['ref']['tag'],
            '-n', 'rook-ceph', '-f', str(tmp / 'values.json'),
        )
        rendered = rendered_path.read_text()
        upstream = load_yaml(
            text=rendered,
            expression='select(.kind == "PrometheusRule" and .metadata.name == "prometheus-ceph-rules")',
        )
        target_rules = {r['alert']: r for g in upstream['spec']['groups'] for r in g['rules'] if r.get('alert') in ALERTS}
        assert set(target_rules) == set(ALERTS)
        assert all('ceph:tuppr_expected_osd_down' in target_rules[n]['expr'] for n in ALERTS[:3])
        assert target_rules[ALERTS[0]].get('for', '0s') == '0s'
        assert [target_rules[n]['for'] for n in ALERTS[1:]] == ['5m', '5m', '1m']
        groups = yaml_obj(CLUSTER / 'tuppr-osd-maintenance.yaml')['spec']['groups']
        groups.append({'name': 'rendered-rook-rules', 'interval': '30s', 'rules': list(target_rules.values())})
        all_osd = '|'.join(ALERTS[:3])
        high, _, _, pg_alert = ALERTS
        tests = [
            fixture('expected outage and reboot tail', points=[('30s', high, 0), ('8m', all_osd, 0)]),
            fixture('late marker clears fast alert before routing', drain='_x3 0+0x8 stale',
                    points=[('30s', high, 1), ('1m', high, 0)]),
            fixture('unplanned outage', marker=False, points=[('30s', high, 1), ('6m', all_osd, 3)]),
            fixture('wrong host', first='1+0x91', other='1 0+0x90', points=[('30s', high, 1), ('6m', all_osd, 3)]),
            fixture('second OSD drops during maintenance', other='1+0x23 0+0x67', points=[('5m', high, 0), ('6m', high, 1)]),
            fixture('expiry does not renew on a later status write', drain='0+0x39 600+0x51', completion='stale',
                    points=[('14m30s', all_osd, 0), ('15m', high, 1), ('20m', all_osd, 3)]),
            fixture('missing status stops suppression', completion='stale', points=[('1m', high, 0), ('5m', high, 1)]),
            fixture('real I/O impact with OSD_DOWN still raises PG alert', active='8 7+0x90', pg_avail='0 1+0x90',
                    points=[('30s', high, 1), ('2m', pg_alert, 1)]),
            fixture('PG counters also fail open independent of health detail', active='8 7+0x90', points=[('30s', high, 1)]),
            fixture('once healthy a second outage on the same node is real', first='1 0+0x23 1+0x7 0+0x58',
                    health='0 1+0x23 0+0x7 1+0x58', points=[('5m', high, 0), ('7m', high, 0), ('8m30s', high, 1)]),
        ]
        (tmp / 'rules.json').write_text(json.dumps({'groups': groups}))
        (tmp / 'tests.json').write_text(json.dumps({'rule_files': ['rules.json'], 'evaluation_interval': '15s',
                                                    'group_eval_order': [g['name'] for g in groups], 'tests': tests}))
        subprocess.run([os.environ.get('PROMTOOL', 'promtool'), 'test', 'rules', str(tmp / 'tests.json')], check=True)
        print(f'{len(tests)} scenarios passed against the rendered Rook chart')


if __name__ == '__main__':
    main()
