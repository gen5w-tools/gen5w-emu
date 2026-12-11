"""Bounded, prompt-triggered command exchange with the stock Android shell."""
import re
import shlex
import uuid


class SerialCommands:
    def __init__(self, commands):
        self.commands = commands
        self.results = []
        self.buffer = b''
        self.pending = b''
        self.active = None
        self.token = uuid.uuid4().hex

    @property
    def complete(self):
        return len(self.results) == len(self.commands)

    def feed(self, data):
        self.buffer += data
        if self.active is not None:
            marker = rb'(?:^|\n)' + self.active.encode() + rb':([0-9]+)(?:\r*\n|(?=\[\s*[0-9]+\.[0-9]+\]))'
            match = re.search(marker, self.buffer)
            if not match:
                return
            self.results.append({'command': self.commands[len(self.results)],
                                 'exit': int(match[1]),
                                 'output': self.buffer[:match.start()].decode(errors='replace')})
            self.buffer = self.buffer[match.end():]
            self.active = None
        if not self.complete and self.active is None and re.search(rb'shell@[^\r\n]+:/[^\r\n]*\$ ', self.buffer):
            command = self.commands[len(self.results)]
            self.active = f'GEN5W_{self.token}_{len(self.results)}'
            # A standalone output line distinguishes completion from terminal echo.
            # Stock Android 4.4's shell has echo but no printf utility.
            self.pending = (f'eval {shlex.quote(command)}; gen5w_status=$?; '
                            f'echo; echo {self.active}:$gen5w_status\n').encode()
            self.buffer = b''

    def pump(self, connection):
        while True:
            try:
                data = connection.recv(65536)
            except BlockingIOError:
                break
            if not data:
                raise ConnectionError('serial socket closed')
            self.feed(data)
        if self.pending:
            try:
                sent = connection.send(self.pending)
                self.pending = self.pending[sent:]
            except BlockingIOError:
                pass
