"""Read-only feed inventory. Never imports data into Django or prints feed URLs."""
import argparse
import os
from collections import Counter
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import sys
from urllib.request import urlopen

ROOT = Path(__file__).resolve().parents[1]


def summarize(raw, source):
    data = json.loads(raw)
    if not isinstance(data, dict) or not isinstance(data.get('projects'), list):
        raise ValueError('Invalid feed structure')
    projects = []
    for project in data['projects']:
        houses = [b for t in project.get('stages', []) for b in t.get('houses', [])]
        units = [a for b in houses for s in b.get('sections', [])
                 for f in s.get('floors', []) for a in f.get('flats', [])]
        eligible = [a for a in units if a.get('type') == 0
                    and a.get('status') == 0 and (a.get('price') or 0) > 0]
        fields = sorted(set().union(*(a.keys() for a in units))) if units else []
        projects.append({
            'id': project['id'], 'name': project['title'], 'buildings': len(houses),
            'units': len(units), 'types': dict(Counter(str(a.get('type')) for a in units)),
            'statuses': dict(Counter(str(a.get('status')) for a in units)),
            'eligible': len(eligible), 'studios': sum(bool(a.get('is_studio')) for a in units),
            'eligible_studios': sum(bool(a.get('is_studio')) for a in eligible),
            'eligible_rooms': dict(Counter(str(a.get('rooms')) for a in eligible)),
            'missing_area_eligible': sum(not a.get('area') for a in eligible),
            'plan_images_eligible': sum(any(i.get('type') == 'plan' and i.get('src')
                                          for i in a.get('images', [])) for a in eligible),
            'unit_fields': fields,
            'duplicate_ids_within_floor': sum(
                len(f.get('flats', [])) - len({str(a['id']) for a in f.get('flats', [])})
                for b in houses for sec in b.get('sections', []) for f in sec.get('floors', [])),
        })
    return {'checked_at_utc': datetime.now(timezone.utc).isoformat(),
            'source': source, 'sha256': hashlib.sha256(raw).hexdigest(),
            'feed_version': data.get('v'), 'top_level_fields': sorted(data.keys()),
            'projects': projects}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true')
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.live:
            from dotenv import load_dotenv
            load_dotenv(ROOT / '.env')
            endpoint = os.environ.get('DOMOPLANER_FEED_URL')
            if not endpoint:
                raise ValueError('Feed URL is not configured')
            with urlopen(endpoint, timeout=30) as response:
                raw = response.read()
            source = 'Domoplaner live response (URL withheld)'
        else:
            raw = (ROOT / 'domoplaner_feed.json').read_bytes()
            source = 'domoplaner_feed.json (local snapshot; source date unknown)'
        report = summarize(raw, source)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        print('Audit saved; projects:', len(report['projects']))
    except Exception as exc:
        # Exception messages can contain credentials or the private feed URL.
        print('Audit failed (' + type(exc).__name__ + '); access details withheld.', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
