"""Read-only A32 kernel function tracing through QEMU hardware breakpoints.

Profiles pin entry instructions and ARM thread_info/task_struct offsets for the
specific kernel. Calls are paired by task, entry SP and return PC, so sleeping
functions and shared callers cannot borrow another task's return value.
"""
import re
import struct


def registers(text):
    values = {int(n): int(v, 16) for n, v in
              re.findall(r'R(\d+)=([0-9a-fA-F]+)', text)}
    psr = re.search(r'PSR=([0-9a-fA-F]+)', text)
    if len(values) != 16 or psr is None:
        raise ValueError('trace requires a complete A32 register bank')
    if int(psr[1], 16) & 0x3f != 0x13:
        raise ValueError('trace requires ARM SVC mode')
    return values


class KernelFunctionTrace:
    def __init__(self, debugger, profile, emit):
        self.debugger, self.profile, self.emit = debugger, profile, emit
        self.functions = {int(f['address'], 0): f for f in profile['functions']}
        if len(self.functions) != len(profile['functions']):
            raise ValueError('duplicate trace function address')
        self.breakpoints = set()
        self.pending = []
        self.calls = 0
        self.limit = profile.get('max_calls', 100)
        if not 1 <= self.limit <= 10000:
            raise ValueError('trace max_calls must be between 1 and 10000')
        for address, function in self.functions.items():
            expected = bytes.fromhex(function['instruction_hex'])
            if address < 0xc0000000 or address % 4 or len(expected) != 4:
                raise ValueError('trace requires aligned kernel A32 entry instructions')
        self.sync()

    def read(self, address, size):
        reply = self.debugger.command(f'm{address:x},{size:x}')
        if len(reply) != size * 2 or not re.fullmatch('[0-9a-fA-F]*', reply):
            raise ValueError(f'trace memory unavailable at {address:#x}: {reply[:32]}')
        return bytes.fromhex(reply)

    def sync(self):
        wanted = set(self.functions) if self.calls < self.limit else set()
        wanted.update(c['return_pc'] for c in self.pending)
        for address in sorted(self.breakpoints - wanted):
            self.breakpoint(address, False)
        for address in sorted(wanted - self.breakpoints):
            self.breakpoint(address, True)

    def breakpoint(self, address, enabled):
        op = 'Z1' if enabled else 'z1'
        if self.debugger.command(f'{op},{address:x},4') != 'OK':
            raise RuntimeError(f'trace breakpoint refused: {address:#x}')
        if enabled:
            self.breakpoints.add(address)
        else:
            self.breakpoints.remove(address)

    def identity(self, sp):
        layout = self.profile['task_layout']
        task = struct.unpack('<I', self.read((sp & ~8191) + layout['thread_info_task'], 4))[0]
        if task < 0xc0000000:
            raise ValueError('trace task pointer is outside kernel')
        pid, tgid = (struct.unpack('<I', self.read(task + layout[key], 4))[0]
                     for key in ('pid', 'tgid'))
        comm = self.read(task + layout['comm'], 16).split(b'\0')[0].decode(errors='replace')
        return dict(task=hex(task), pid=pid, tgid=tgid, comm=comm)

    def buffer(self, address, size):
        # A failed debug read is evidence, never a reason to alter guest memory.
        try:
            return dict(address=hex(address), size=size, hex=self.read(address, size).hex())
        except ValueError as error:
            return dict(address=hex(address), size=size, error=str(error))

    def stop(self, text):
        regs = registers(text)
        pc, sp = regs[15], regs[13]
        if pc not in self.breakpoints:
            return False
        identity = self.identity(sp)
        for index in range(len(self.pending)-1, -1, -1):
            call = self.pending[index]
            if (call['return_pc'] == pc and call['sp'] == sp and
                    call['identity'] == identity):
                self.pending.pop(index)
                value = regs[0]
                result = dict(event='return', call=call['call'], name=call['name'],
                              identity=identity, pc=hex(pc), sp=hex(sp),
                              r0=hex(value), result=value-2**32 if value & 2**31 else value)
                if 'buffer' in call:
                    result['buffer'] = self.buffer(*call['buffer'])
                self.emit(result)
                break
        if pc in self.functions and self.calls < self.limit:
            function = self.functions[pc]
            expected = bytes.fromhex(function['instruction_hex'])
            if self.read(pc, 4) != expected:
                raise ValueError('trace entry instruction does not match profile')
            if regs[14] < 0xc0000000 or regs[14] % 4:
                raise ValueError('trace requires an aligned A32 kernel caller')
            self.calls += 1
            call = dict(call=self.calls, name=function['name'], identity=identity,
                        sp=sp, return_pc=regs[14])
            event = dict(event='entry', call=self.calls, name=function['name'],
                         identity=identity, pc=hex(pc), sp=hex(sp),
                         lr=hex(regs[14]), args=[hex(regs[i]) for i in range(4)],
                         instruction_hex=expected.hex())
            if function.get('ioctl'):
                size = min((regs[1] >> 16) & 0x3fff, 256)
                if size:
                    call['buffer'] = (regs[2], size)
                    event['buffer'] = self.buffer(*call['buffer'])
            self.pending.append(call)
            self.emit(event)
        # Execute the original instruction once with this breakpoint removed.
        # No guest text, arguments, memory or return values are changed.
        self.breakpoint(pc, False)
        reply = self.debugger.command('s')
        if not reply.startswith(('T05', 'S05')):
            raise RuntimeError(f'trace single step failed: {reply}')
        self.sync()
        return True
