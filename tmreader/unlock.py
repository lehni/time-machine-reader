"""Read the disk image inside a sparsebundle, decrypting it if needed."""

import hashlib
import hmac
import plistlib
import struct
from pathlib import Path

from Crypto.Cipher import AES, DES3
from Crypto.Util.strxor import strxor

PASSWORD_BLOB = 1
AES_WRAPPED = 0x80000001


class NotABundle(Exception):
    pass


class WrongPassword(Exception):
    pass


class Bundle:
    def __init__(self, path: Path, password: str | None):
        path = Path(path)
        self._bands = path / 'bands'
        try:
            info = plistlib.loads((path / 'Info.plist').read_bytes())
            token = (path / 'token').read_bytes()
        except (FileNotFoundError, NotADirectoryError) as error:
            raise NotABundle(f'{path} is not a sparsebundle') from error
        self.size = info['size']
        self._band_size = info['band-size']
        self.is_encrypted = bool(token)
        # reads are widened to whole cipher blocks
        self._block_size = 1
        if self.is_encrypted:
            self._unlock(token, password)

    def _unlock(self, token, password):
        if token[:8] != b'encrcdsa' or struct.unpack_from('>I', token, 8)[0] != 2:
            raise NotABundle('unsupported encryption header')
        key_bits = struct.unpack_from('>I', token, 24)[0]
        self._block_size = struct.unpack_from('>I', token, 52)[0]
        if password is None:
            raise WrongPassword('this bundle is encrypted and needs a password')
        count = struct.unpack_from('>I', token, 72)[0]
        for index in range(count):
            kind, offset, size = struct.unpack_from('>IQQ', token, 76 + 20 * index)
            if kind == PASSWORD_BLOB:
                keys = _unwrap_keys(token[offset:offset + size], password, key_bits // 8)
                if keys:
                    aes_key, self._mac_key = keys
                    self._cipher = AES.new(aes_key, AES.MODE_ECB)
                    return
        raise WrongPassword('the password does not unlock this bundle')

    def read(self, offset: int, length: int) -> bytes:
        length = max(0, min(length, self.size - offset))
        if not length:
            return b''
        block = self._block_size
        start = offset - offset % block
        end = (offset + length + block - 1) // block * block
        chunks = []
        position = start
        while position < end:
            number, inside = divmod(position, self._band_size)
            part = min(end - position, self._band_size - inside)
            chunks.append(self._read_band(number, inside, part))
            position += part
        return b''.join(chunks)[offset - start:offset - start + length]

    def _read_band(self, number, offset, length):
        try:
            with open(self._bands / f'{number:x}', 'rb') as file:
                file.seek(offset)
                data = file.read(length)
        except FileNotFoundError:
            data = b''
        data = data[:len(data) - len(data) % self._block_size]
        if data and self.is_encrypted:
            data = self._decrypt(data, offset // self._block_size)
        # what a band does not store is zeros
        return data.ljust(length, b'\0')

    def _decrypt(self, data, first_block):
        # CBC decryption of all blocks at once: ECB, then XOR with the preceding
        # ciphertext, which at the start of each block is that block's IV
        size = self._block_size
        previous = b''.join(
            hmac.digest(self._mac_key, struct.pack('>I', first_block + i), 'sha1')[:16]
            + data[i * size:(i + 1) * size - 16]
            for i in range(len(data) // size)
        )
        return strxor(self._cipher.decrypt(data), previous)


def _unwrap_keys(blob, password, key_size):
    """Return the AES and HMAC keys of a password blob, or None if it does not open."""
    iterations, salt_size = struct.unpack_from('>II', blob, 8)
    iv_size = struct.unpack_from('>I', blob, 48)[0]
    iv = blob[52:52 + iv_size][:8]
    algorithm = struct.unpack_from('>I', blob, 88)[0]
    data_size = struct.unpack_from('>I', blob, 100)[0]
    wrap_key = hashlib.pbkdf2_hmac(
        'sha1', password.encode(), blob[16:16 + salt_size], iterations, 24
    )
    if algorithm == AES_WRAPPED:
        cipher, max_pad = AES.new(wrap_key, AES.MODE_CBC, iv + bytes(8)), 16
    else:
        cipher, max_pad = DES3.new(wrap_key, DES3.MODE_CBC, iv), 8
    plain = cipher.decrypt(blob[104:104 + data_size])
    pad = plain[-1]
    if not (1 <= pad <= max_pad and plain.endswith(bytes([pad]) * pad)):
        return None
    plain = plain[:-pad]
    # padding alone lets one wrong password in 256 through, so the length has to
    # match too: the two keys, which macOS follows with 'CKIE\0'
    mac_end = key_size + 20
    if len(plain) not in (mac_end, mac_end + 5):
        return None
    return plain[:key_size], plain[key_size:mac_end]
