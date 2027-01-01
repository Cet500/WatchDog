from dataclasses import dataclass
from datetime import datetime, timezone
import re


def utc_now():
    return datetime.now(timezone.utc)


def stamp(value):
    if value.tzinfo is None:
        raise ValueError('timestamp must be timezone-aware')
    return value.astimezone(timezone.utc).isoformat(timespec='microseconds').replace('+00:00', 'Z')


def parse_stamp(value):
    dt = datetime.fromisoformat(value.replace('Z', '+00:00'))
    if dt.tzinfo is None:
        raise ValueError('timestamp must be timezone-aware')
    return dt.astimezone(timezone.utc)


@dataclass(frozen=True)
class ProbeResult:
    status: str
    reason_code: str
    detail: str = ''
    observed_at: str | None = None

    def __post_init__(self):
        if self.status not in ('ok', 'warn', 'fail', 'disabled', 'unknown'):
            raise ValueError('invalid probe status')
        if not isinstance(self.reason_code, str) or not re.fullmatch(r'[a-zA-Z0-9_.:-]{1,100}', self.reason_code):
            raise ValueError('invalid reason code')
        if not isinstance(self.detail, str) or len(self.detail) > 2000:
            raise ValueError('invalid probe detail')
        self.detail.encode('utf-8')  # Reject isolated surrogates before the SQLite boundary.
        if self.observed_at is not None:
            if not isinstance(self.observed_at, str) or not self.observed_at:
                raise ValueError('invalid observed_at')
            parse_stamp(self.observed_at)
