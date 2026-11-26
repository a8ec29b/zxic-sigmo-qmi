"""USSD payload helpers for the QMI Voice to AT+CUSD adapter.

The modem's network response format still needs validation with a registered SIM;
these helpers are not yet connected to the live bridge.
"""
import csv
import re

from .uim import Malformed, Unsupported


# Only characters with the same representation in GSM's default alphabet and
# ASCII are accepted until the modem's character-set conversion is verified.
_COMMON = frozenset(' !"#%&\'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZ_abcdefghijklmnopqrstuvwxyz')


def at_request(value):
    """Translate a QMI Voice USSD payload into a conservative AT request."""
    if len(value) < 2 or not 1 <= value[1] <= 182 or len(value) != value[1] + 2:
        raise Malformed()
    if value[0] != 1:
        raise Unsupported()
    try:
        text = value[2:].decode('ascii')
    except UnicodeDecodeError as error:
        raise Malformed() from error
    if not all(char in _COMMON and char != '"' for char in text):
        raise Unsupported()
    return f'AT+CUSD=1,"{text}",15'


def parse_notification(line):
    """Return status, raw text and DCS; leave DCS decoding to the caller."""
    if not line.startswith('+CUSD:'):
        raise ValueError('not a CUSD notification')
    fields = next(csv.reader([line[6:].strip()], skipinitialspace=True, strict=True))
    if not 1 <= len(fields) <= 3 or not re.fullmatch(r'[0-5]', fields[0].strip()):
        raise ValueError('invalid CUSD status')
    status = int(fields[0])
    text = fields[1] if len(fields) >= 2 else None
    if len(fields) == 3:
        if not re.fullmatch(r'\d+', fields[2].strip()) or int(fields[2]) > 255:
            raise ValueError('invalid CUSD data coding scheme')
        dcs = int(fields[2])
    else:
        dcs = None
    return status, text, dcs
