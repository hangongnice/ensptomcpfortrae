"""Serial terminal text. Decode the live stream once, separately from full command replies."""
import codecs
import re


def normalize_encoding(value):
    if isinstance(value, str):
        key = value.strip().lower().replace('utf8', 'utf-8')
        if key in ('auto', 'utf-8', 'gbk', 'gb18030'):
            return key
    raise ValueError('串口编码请选择自动、UTF-8、GBK 或 GB18030')


class ConsoleText:
    """One instance per serial session, used under the connection I/O lock."""

    def __init__(self, encoding='auto'):
        self.encoding = normalize_encoding(encoding)
        self.pending = b''
        self.decoder = None
        if self.encoding != 'auto':
            self._select(self.encoding)

    def _select(self, encoding):
        self.encoding = encoding
        self.decoder = codecs.getincrementaldecoder(encoding)(errors='replace')

    @property
    def outgoing(self):
        return 'utf-8' if self.encoding == 'auto' else self.encoding

    @staticmethod
    def _guess(data, final):
        # An incomplete UTF-8 character is not evidence of a legacy code page.
        try:
            decoded, used = codecs.utf_8_decode(data, 'strict', final)
        except UnicodeDecodeError:
            # GB18030 also covers the two-byte character set used by GBK.
            return 'gb18030'
        if not final and (not used or (used < len(data) and decoded.isascii())):
            return None
        # A two-byte prefix can be valid in either encoding. Wait for more
        # evidence on ambiguous partial lines, without holding an ASCII prompt.
        if not final and len(data) < 32 and not any(ord(ch) > 2047 for ch in decoded):
            if not re.search(rb'[\x00-\x7f]', data):
                return None
        return 'utf-8'

    def feed(self, chunk):
        """Consume bytes from a passive read or a command's live output."""
        if self.decoder is None:
            data = self.pending + chunk
            match = re.search(rb'[\x80-\xff]', data)
            if not match:
                return data.decode('ascii')
            prefix = data[:match.start()].decode('ascii')
            data = data[match.start():]
            guess = self._guess(data, False)
            if not guess:
                self.pending = data
                return prefix
            self.pending = b''
            self._select(guess)
            return prefix + self.decoder.decode(data)
        return self.decoder.decode(chunk)

    def complete(self, data):
        """Decode a banner or whole command result without feeding live bytes twice."""
        if self.decoder is None and not data.isascii():
            guess = self._guess(data, True)
            if not self.pending:
                self._select(guess)
            return data.decode(guess, errors='replace')
        return data.decode(self.outgoing, errors='replace')


def is_bluetooth_port(port):
    return any(word in ' '.join(str(getattr(port, k, '') or '') for k in
                                ('description', 'hwid', 'manufacturer')).lower()
               for word in ('bluetooth', 'bthenum', '蓝牙'))

