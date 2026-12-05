"""Request managed Sigmo recovery after a confirmed IMS relay failure."""
from collections import deque
import logging
import os
import time


class RecoverySignal:
    def __init__(self, fd, clock=time.monotonic):
        self.fd, self.clock = fd, clock
        self.attempts = deque()

    def __call__(self):
        if self.fd is None:
            return
        now = self.clock()
        while self.attempts and now - self.attempts[0] >= 300:
            self.attempts.popleft()
        if len(self.attempts) >= 3:
            logging.warning('IMS relay recovery rate limit reached')
            return
        try:
            os.write(self.fd, b'lost\nready\n')
        except OSError as error:
            logging.warning('cannot request managed Sigmo recovery: %s', error)
            return
        self.attempts.append(now)
        logging.warning('requested managed Sigmo recovery after IMS relay failure')
