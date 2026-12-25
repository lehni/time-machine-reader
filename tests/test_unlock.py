import hashlib
import hmac
import plistlib
import struct
from pathlib import Path

import pytest
from Crypto.Cipher import AES, DES3

from tmreader.unlock import Bundle, NotABundle, WrongPassword

FIXTURES = Path(__file__).parent / 'fixtures'
ENCRYPTED = ['hfs-aes128', 'hfs-aes256', 'apfs-aes256']
BAND = 4096
DATA = hashlib.shake_128(b'data').digest(3 * BAND)
AES_KEY = bytes(range(32))
MAC_KEY = bytes(range(20))
SALT = bytes(20)
IV = bytes(8)


def wrap_key(password):
    return hashlib.pbkdf2_hmac('sha1', password.encode(), SALT, 1000, 24)


# modern macOS only writes AES-wrapped keys, so older 3DES headers are built here
def make_token(password, key_bits, trailer):
    plain = AES_KEY[:key_bits // 8] + MAC_KEY + trailer
    pad = 8 - len(plain) % 8
    cipher = DES3.new(wrap_key(password), DES3.MODE_CBC, IV)
    wrapped = cipher.encrypt(plain + bytes([pad]) * pad)
    blob = bytearray(104) + wrapped
    struct.pack_into('>II20s', blob, 8, 1000, len(SALT), SALT)
    struct.pack_into('>I8s', blob, 48, len(IV), IV)
    struct.pack_into('>I', blob, 88, 17)
    struct.pack_into('>I', blob, 100, len(wrapped))
    header = bytearray(96)
    struct.pack_into('>8sI', header, 0, b'encrcdsa', 2)
    struct.pack_into('>I', header, 24, key_bits)
    struct.pack_into('>I', header, 52, 512)
    struct.pack_into('>IIQQ', header, 72, 1, 1, len(header), len(blob))
    return bytes(header + blob)


def encrypt_band(data, key_bits):
    blocks = []
    for number in range(len(data) // 512):
        iv = hmac.digest(MAC_KEY, struct.pack('>I', number), 'sha1')[:16]
        cipher = AES.new(AES_KEY[:key_bits // 8], AES.MODE_CBC, iv)
        blocks.append(cipher.encrypt(data[number * 512:(number + 1) * 512]))
    return b''.join(blocks)


def make_bundle(path, bands, token=b'', size=len(DATA)):
    (path / 'bands').mkdir()
    (path / 'token').write_bytes(token)
    with open(path / 'Info.plist', 'wb') as file:
        plistlib.dump({'size': size, 'band-size': BAND}, file)
    for number, data in bands.items():
        (path / 'bands' / f'{number:x}').write_bytes(data)
    return path


def split_bands(data):
    return {i: data[i * BAND:(i + 1) * BAND] for i in range(len(data) // BAND)}


@pytest.mark.parametrize('name', ENCRYPTED)
def test_reads_encrypted_fixture(name):
    bundle = Bundle(FIXTURES / f'{name}.sparsebundle', 'test-pass')
    assert bundle.is_encrypted
    assert bundle.read(512, 8) == b'EFI PART'
    # the backup partition table is in the last band, so this also checks
    # that blocks are numbered within their band
    assert bundle.read(bundle.size - 512, 8) == b'EFI PART'


@pytest.mark.parametrize('password', ['wrong', '', None])
def test_wrong_password_raises(password):
    with pytest.raises(WrongPassword):
        Bundle(FIXTURES / 'hfs-aes128.sparsebundle', password)


@pytest.mark.parametrize('key_bits', [128, 256])
@pytest.mark.parametrize('trailer', [b'CKIE\0', b''])
def test_reads_3des_wrapped_bundle(tmp_path, key_bits, trailer):
    bands = {i: encrypt_band(data, key_bits) for i, data in split_bands(DATA).items()}
    make_bundle(tmp_path, bands, make_token('secret', key_bits, trailer))
    bundle = Bundle(tmp_path, 'secret')
    assert bundle.read(0, len(DATA)) == DATA
    assert bundle.read(BAND + 700, 1000) == DATA[BAND + 700:BAND + 1700]


def test_wrong_password_with_plausible_padding_raises(tmp_path):
    token = make_token('secret', 128, b'CKIE\0')
    make_bundle(tmp_path, {}, token)
    wrapped = token[-48:]
    # about one wrong password in 256 decrypts to something ending in a valid padding
    password = next(
        word for word in (f'wrong{i}' for i in range(10000))
        if DES3.new(wrap_key(word), DES3.MODE_CBC, IV).decrypt(wrapped)[-1] == 1
    )
    with pytest.raises(WrongPassword):
        Bundle(tmp_path, password)


def test_reads_unencrypted_bundle(tmp_path):
    bundle = Bundle(make_bundle(tmp_path, split_bands(DATA)), None)
    assert not bundle.is_encrypted
    assert bundle.size == len(DATA)
    assert bundle.read(0, len(DATA)) == DATA


def test_read_spanning_bands_equals_joined_reads():
    bundle = Bundle(FIXTURES / 'hfs-aes256.sparsebundle', 'test-pass')
    edge = 1048576
    joined = bundle.read(edge - 1000, 1000) + bundle.read(edge, 1000)
    assert bundle.read(edge - 1000, 2000) == joined


def test_missing_and_short_bands_read_as_zeros(tmp_path):
    make_bundle(tmp_path, {0: DATA[:1000], 2: DATA[2 * BAND:]})
    bundle = Bundle(tmp_path, None)
    expected = DATA[:1000] + bytes(2 * BAND - 1000) + DATA[2 * BAND:]
    assert bundle.read(0, len(DATA)) == expected


def test_read_past_size_is_truncated(tmp_path):
    bundle = Bundle(make_bundle(tmp_path, split_bands(DATA), size=2 * BAND), None)
    assert bundle.read(2 * BAND - 10, 100) == DATA[2 * BAND - 10:2 * BAND]
    assert bundle.read(2 * BAND + 10, 100) == b''


def test_negative_offset_raises(tmp_path):
    bundle = Bundle(make_bundle(tmp_path, split_bands(DATA)), None)
    with pytest.raises(ValueError):
        bundle.read(-1, 10)


@pytest.mark.parametrize('length', [10, 60, 90, 150, -8])
def test_truncated_token_raises(tmp_path, length):
    token = make_token('secret', 128, b'CKIE\0')
    with pytest.raises(NotABundle):
        Bundle(make_bundle(tmp_path, {}, token[:length]), 'secret')


@pytest.mark.parametrize('info', [
    b'',
    b'<plist><dict>',
    plistlib.dumps({'size': 1}),
    plistlib.dumps({'size': 1, 'band-size': 0}),
    plistlib.dumps({'size': '1', 'band-size': 1}),
    plistlib.dumps([]),
], ids=['empty', 'cut off', 'no band size', 'zero band size', 'text as size', 'no dictionary'])
def test_damaged_info_raises(tmp_path, info):
    make_bundle(tmp_path, {})
    (tmp_path / 'Info.plist').write_bytes(info)
    with pytest.raises(NotABundle):
        Bundle(tmp_path, None)


def test_missing_bands_raise(tmp_path):
    make_bundle(tmp_path, {})
    (tmp_path / 'bands').rmdir()
    with pytest.raises(NotABundle):
        Bundle(tmp_path, None)


def test_wrong_password_message_names_the_other_possible_cause(tmp_path):
    make_bundle(tmp_path, {}, make_token('secret', 128, b''))
    with pytest.raises(WrongPassword, match='unsupported'):
        Bundle(tmp_path, 'wrong')


def test_folder_without_bundle_files_raises(tmp_path):
    with pytest.raises(NotABundle):
        Bundle(tmp_path, None)


def test_unknown_token_raises(tmp_path):
    with pytest.raises(NotABundle):
        Bundle(make_bundle(tmp_path, {}, b'something else' * 10), 'secret')
