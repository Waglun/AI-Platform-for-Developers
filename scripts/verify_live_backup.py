"""Back up live data and restore only to a fixed scratch DB; sanitized evidence."""
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
COMMAND = ['docker', 'compose', '--env-file', '.env.deploy', '-f', 'compose.demo.yaml',
           '-f', 'compose.live.yaml', 'exec', '-T', 'postgres', 'sh', '-s', '--']


def main():
    script = (ROOT / 'scripts/live_backup.sh').read_bytes().replace(b'\r\n', b'\n')
    report = {'observed_at': datetime.now(timezone.utc).isoformat(),
              'source': 'ai_sales_live', 'restore_target': 'ai_sales_live_restore_check',
              'working_database_overwritten': False}
    for mode in ('backup', 'verify'):
        result = subprocess.run(COMMAND + [mode] + ([report['backup']] if mode == 'verify' else []),
                                input=script, cwd=ROOT, capture_output=True)
        report[mode + '_exit_code'] = result.returncode
        if result.returncode:
            break
        if mode == 'backup':
            report['backup'] = result.stdout.decode().strip()
        else:
            report['verification'] = result.stdout.decode().strip()
    (ROOT / 'docs/sprint8-live-restore.json').write_text(json.dumps(report, indent=2) + '\n', encoding='utf-8')
    print('Live backup/restore: ' + ('OK' if report.get('verify_exit_code') == 0 else 'FAILED (details withheld)'))
    return 0 if report.get('verify_exit_code') == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
