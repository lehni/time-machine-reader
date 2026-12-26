import hashlib
import json
import subprocess
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / 'fixtures'


# the large file is in 64 KiB chunks, the short ones are in the attribute and in the resource fork
@pytest.mark.parametrize('name', ['repro.txt', 'inline.txt', 'fork.txt'])
def test_lzvn_file_is_read_correctly(name):
    data = subprocess.run(['hfsdump', FIXTURES / 'lzvn.dmg', 'read', f'/{name}'], capture_output=True, check=True).stdout
    expected = json.loads((FIXTURES / 'expected.json').read_text())['lzvn.dmg'][name]
    assert hashlib.sha256(data).hexdigest() == expected
