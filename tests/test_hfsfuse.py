import hashlib
import json
import subprocess
from pathlib import Path

FIXTURES = Path(__file__).parent / 'fixtures'


def test_lzvn_resource_fork_is_read_correctly():
    data = subprocess.run(['hfsdump', FIXTURES / 'lzvn.dmg', 'read', '/repro.txt'], capture_output=True, check=True).stdout
    expected = json.loads((FIXTURES / 'expected.json').read_text())['lzvn.dmg']['repro.txt']
    assert expected.startswith('4557596b38a38b62')
    assert hashlib.sha256(data).hexdigest() == expected
