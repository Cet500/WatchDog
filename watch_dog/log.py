"""Plain-text observer log. Stdout stays reserved for machine JSON."""
import sys
from .model import stamp, utc_now


class ObserverLog:
    def __init__(self, path):
        self.path = path

    def line(self, text):
        message = f'{stamp(utc_now())} {text}'.rstrip('\n') + '\n'
        try:
            sys.stderr.write(message)
            sys.stderr.flush()
        except OSError:
            pass
        self.note(message)

    def note(self, message):
        if self.path is None:
            return
        if not message.endswith('\n'):
            message += '\n'
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open('a', encoding='utf-8') as handle:
                handle.write(message)
                handle.flush()
        except OSError:
            # The journal remains the source of truth. Say so once, then stop
            # touching the optional file so a later handler cannot fail on it.
            self.path = None
            try:
                sys.stderr.write('watch-dog: log unavailable\n')
                sys.stderr.flush()
            except OSError:
                pass
