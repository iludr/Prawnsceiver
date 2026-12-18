"""Static dashboard markup and JavaScript checks. Run: python3 tests/test_dashboard_frontend.py"""
import re
import shutil
import subprocess
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


class DashboardParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = []
        self.scripts = []
        self.inline = []
        self.labels = set()
        self.controls = []
        self.landmarks = []

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if 'id' in attrs:
            self.ids.append(attrs['id'])
        if tag == 'script' and attrs.get('src'):
            self.scripts.append(attrs['src'])
        for name in attrs:
            if name == 'style' or name.startswith('on'):
                self.inline.append((tag, attrs.get('id', ''), name))
        if tag == 'label' and attrs.get('for'):
            self.labels.add(attrs['for'])
        if tag in ('input', 'select') and 'hidden' not in attrs:
            self.controls.append((tag, attrs))
        if tag in ('header', 'main', 'aside', 'h1'):
            self.landmarks.append(tag)


parser = DashboardParser()
parser.feed((ROOT / 'index.html').read_text(encoding='utf-8'))
ids = set(parser.ids)
assert len(ids) == len(parser.ids), 'duplicate HTML IDs'
assert not parser.inline, f'inline styles or handlers: {parser.inline}'
assert parser.landmarks.count('header') == 1
assert parser.landmarks.count('main') == 1
assert parser.landmarks.count('aside') == 1
assert parser.landmarks.count('h1') == 1

required = {
    'header', 'main-content', 'crab-count', 'add-dongle-form', 'add-dongle-mode',
    'add-dongle-host', 'add-dongle-port', 'add-dongle-usb', 'add-dongle-btn',
    'band-jump', 'power-status', 'pass-banner', 'conn-banner', 'track-section',
    'track-canvas', 'satnogs-info', 'liveimg-panel', 'wf-freq', 'wf-spankhz',
    'wf-overlay-btn', 'wf-empty', 'wf-list', 'live-audio', 'ais-panel', 'ais-list',
    'orbcomm-panel', 'orbcomm-channels', 'aprs-panel', 'aprs-stations',
    'passes-list', 'status-panel', 'status-panel-toggle', 'status-items',
    'tune-freq', 'tune-manual-btn', 'tune-auto-btn', 'tle-sync-btn',
    'rec-pause-btn', 'rec-count', 'restore-btn', 'restore-file', 'uptime',
    'dongle-status', 'logo-lightbox', 'logo-lightbox-close', 'toast',
}
assert not required - ids, f'missing required IDs: {sorted(required - ids)}'

for tag, attrs in parser.controls:
    control_id = attrs.get('id', '')
    assert control_id in parser.labels or attrs.get('aria-label'), f'unlabelled {tag}: {control_id}'

for src in parser.scripts:
    assert (ROOT / src.lstrip('/')).is_file(), f'missing script: {src}'

references = set()
for path in (ROOT / 'js' / 'dashboard').glob('*.js'):
    references.update(re.findall(r"getElementById\(['\"]([^'\"]+)", path.read_text(encoding='utf-8')))
generated = {'wf-highlight', 'wf-highlight-label'}
missing = sorted(ref for ref in references - ids if ref not in generated and not ref.startswith('adsb-mini-stats-'))
assert not missing, f'JavaScript references missing static IDs: {missing}'

css = (ROOT / 'dashboard.css').read_text(encoding='utf-8')
assert css.count('{') == css.count('}'), 'unbalanced CSS braces'

node = shutil.which('node')
if node:
    scripts = list((ROOT / 'js' / 'dashboard').glob('*.js')) + [ROOT / 'nav.js', ROOT / 'wf-worker.js']
    for path in scripts:
        result = subprocess.run([node, '--check', str(path)], capture_output=True, text=True)
        assert result.returncode == 0, f'{path.name}: {result.stderr}'

print(f'dashboard frontend checks: OK ({len(ids)} IDs, {len(parser.scripts)} scripts)')
