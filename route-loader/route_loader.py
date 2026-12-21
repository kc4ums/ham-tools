#!/usr/bin/env python3
# Route Loader — pick a saved repeater route on a touchscreen and write it to a
# Kenwood TM-271A or Baofeng UV-82HP over its programming cable, using CHIRP's drivers.
#
# Reads two CSV formats from the routes folder:
#   - CHIRP CSV          (header starts "Location,Name,Frequency,...")
#   - RT Systems export  (header starts "Channel Number,Receive Frequency,...")
# Channel numbers in the file become channel numbers in the radio.
#
# The TM-271A is written channel by channel. The UV-82HP is a clone-mode radio: the
# whole radio is read, saved as a backup image, changed, then written back.
#
# Usage:
#   route_loader.py                        touchscreen app (windowed)
#   route_loader.py --fullscreen           touchscreen app (kiosk)
#   route_loader.py --console              text menu for a terminal / SSH (default when there's no display)
#   route_loader.py --list                 list routes found
#   route_loader.py --check FILE           validate a route against the radio
#   route_loader.py --upload FILE          write a route to the radio from the shell
#   --radio tm271|uv82hp                   which radio (default: last one used, else $ROUTE_RADIO, else tm271)
#   --port /dev/ttyUSB0                    serial port (default: auto-detect)
#   --routes DIR                           routes folder (default: $ROUTES_DIR or ~/routes)
#   --keep-others                          don't erase radio channels the route doesn't use
#   --simulate                             fake radio, for trying the app without one
#   --force-model                          UV-82HP: write even if the radio's firmware isn't a UV-82HP's
#   --no-color                             plain console output

import argparse
import csv
import glob
import logging
import os
import queue
import re
import subprocess
import sys
import threading
import time
import warnings

try:
    from chirp import chirp_common, directory, errors, import_logic, memmap
    from chirp.drivers import generic_csv
except ImportError:
    # Run with the system python: switch to install.sh's venv, which has CHIRP
    VENV_PY = '/opt/route-loader/venv/bin/python'
    if os.path.exists(VENV_PY) and sys.prefix != '/opt/route-loader/venv':
        os.execv(VENV_PY, [VENV_PY, os.path.abspath(__file__)] + sys.argv[1:])
    sys.exit('CHIRP is not installed. Run install.sh, or: pip install '
             'https://github.com/kk7ds/chirp/archive/refs/heads/master.tar.gz')

import serial
import serial.tools.list_ports

# ── Constants ──────────────────────────────────────────────────────────────────

DEFAULT_ROUTES = os.environ.get('ROUTES_DIR', os.path.expanduser('~/routes'))
# USB sticks: /media/usb-sda1 (install.sh auto-mount) or /media/<user>/<label> (desktop),
# either the stick's top folder or a "routes" folder on it
USB_GLOBS = ['/media/*', '/media/*/routes', '/media/*/*', '/media/*/*/routes']
STATE_DIR = os.path.expanduser('~/.route_loader')
BACKUP_DIR = os.path.join(STATE_DIR, 'backups')     # UV-82HP images read before each write
RADIO_FILE = os.path.join(STATE_DIR, 'radio')       # last radio picked

warnings.filterwarnings('ignore', category=DeprecationWarning, module=r'chirp\.')   # uv5r driver noise
logging.basicConfig(level=logging.WARNING, format='%(levelname)s %(message)s')
LOG = logging.getLogger('route_loader')

# ── Routes ─────────────────────────────────────────────────────────────────────

class Route:
    def __init__(self, path):
        self.path = path
        self.base = os.path.splitext(os.path.basename(path))[0]
        self.title, self.band = pretty_name(self.base)
        self._mems = None
        self.error = None
        self.skipped = 0            # CSV rows CHIRP couldn't read

    @property
    def memories(self):
        if self._mems is None:
            try:
                self._mems = load_memories(self.path)
                self.skipped = count_rows(self.path) - len(self._mems)
            except Exception as e:          # bad file shouldn't kill the app
                self.error = str(e)
                self._mems = []
        return self._mems


def pretty_name(base):
    """tifton_to_jekyll_island_to_flagler_beach_2m -> ('Tifton → Jekyll Island → Flagler Beach', '2m')"""
    band = ''
    m = re.search(r'_(10m|6m|2m|1\.25m|70cm|33cm|23cm)(_|$)', base)
    if m:
        band = m.group(1)
        base = base[:m.start()] + base[m.end() - (1 if m.group(2) else 0):]
    base = base.strip('_')
    parts = [p.replace('_', ' ').strip().title() for p in base.split('_to_')]
    title = ' → '.join(p for p in parts if p)
    title = re.sub(r'\b(\d+)Mi\b', r'\1 mi', title)
    title = re.sub(r'\b[A-Z][a-z]\b', lambda m: m.group().upper() if m.group().upper() in STATES else m.group(), title)
    return title or base, band


STATES = set('AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ NM '
             'NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY'.split())


def count_rows(path):
    with open(path, newline='', encoding='utf-8-sig') as fh:
        return sum(1 for row in csv.reader(fh) if row) - 1


def find_routes(routes_dir):
    dirs = [routes_dir]
    for g in USB_GLOBS:
        dirs += [d for d in glob.glob(g) if os.path.isdir(d)]
    seen, routes = set(), []
    for d in dirs:
        files = sorted(glob.glob(os.path.join(d, '*.csv')))
        names = {os.path.basename(f) for f in files}
        for f in files:
            b = os.path.basename(f)
            # foo_chirp.csv is the CHIRP twin of an RT Systems foo.csv — show one entry
            if b.endswith('_chirp.csv') and b[:-len('_chirp.csv')] + '.csv' in names:
                continue
            if b in seen or not is_route_csv(f):
                continue
            seen.add(b)
            routes.append(Route(f))
    return sorted(routes, key=lambda r: r.title.lower())


def is_route_csv(path):
    try:
        with open(path, newline='', encoding='utf-8-sig') as fh:
            head = fh.readline()
    except OSError:
        return False
    return head.startswith('Location,') or head.startswith('Channel Number,')


def load_memories(path):
    """Return a list of chirp Memory objects, numbered as in the file."""
    with open(path, newline='', encoding='utf-8-sig') as fh:
        head = fh.readline()
    if head.startswith('Channel Number,'):
        return load_rt_systems(path)
    radio = generic_csv.CSVRadio(path)
    lo, hi = radio.get_features().memory_bounds
    mems = [radio.get_memory(n) for n in range(lo, hi + 1)]
    return [m for m in mems if not m.empty]


def load_rt_systems(path):
    mems = []
    with open(path, newline='', encoding='utf-8-sig') as fh:
        for row in csv.DictReader(fh):
            try:
                m = chirp_common.Memory()
                m.number = int(row['Channel Number'])
                m.freq = chirp_common.parse_freq(row['Receive Frequency'])
                direction = row.get('Offset Direction', 'Simplex')
                m.duplex = {'Plus': '+', 'Minus': '-'}.get(direction, '')
                off = re.match(r'\s*([\d.]+)\s*(kHz|MHz)', row.get('Offset Frequency', ''))
                if m.duplex and off:
                    m.offset = int(float(off.group(1)) * (1000 if off.group(2) == 'kHz' else 1000000))
                tone = re.match(r'\s*([\d.]+)', row.get('CTCSS', ''))
                if tone:
                    m.rtone = float(tone.group(1))
                m.tmode = {'Tone': 'Tone', 'T Sql': 'TSQL', 'DCS': 'DTCS'}.get(row.get('Tone Mode', ''), '')
                m.mode = 'NFM' if row.get('Operating Mode', 'FM').upper() in ('NFM', 'FM-N') else 'FM'
                m.name = row.get('Name', '')
                m.comment = row.get('Comment', '')
                m.skip = 'S' if row.get('Skip', 'Off') not in ('Off', '') else ''
                mems.append(m)
            except (KeyError, ValueError) as e:
                LOG.warning('%s: skipped row %s (%s)', path, row.get('Channel Number'), e)
    return mems

# ── Radio ──────────────────────────────────────────────────────────────────────

def radio_class(key):
    info = RADIOS[key]
    directory.import_drivers()
    for cls in directory.DRV_TO_RADIO.values():
        if cls.VENDOR == info['vendor'] and cls.MODEL == info['model']:
            return cls
    raise RuntimeError('CHIRP has no %s %s driver' % (info['vendor'], info['model']))


def saved_radio():
    try:
        with open(RADIO_FILE) as fh:
            key = fh.read().strip()
        return key if key in RADIOS else None
    except OSError:
        return None


def save_radio(key):
    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        with open(RADIO_FILE, 'w') as fh:
            fh.write(key + '\n')
    except OSError as e:
        LOG.warning('could not remember radio choice: %s', e)


def next_radio(key):
    keys = list(RADIOS)
    return keys[(keys.index(key) + 1) % len(keys)]


def find_port():
    ports = [p.device for p in serial.tools.list_ports.comports()]
    for pat in ('ttyUSB', 'ttyACM', 'COM'):
        for p in ports:
            if pat in p:
                return p
    return None


def check_route(memories, key):
    """Convert every memory for the radio without touching it.
    Returns (ok_list, problems) where problems is [(number, message)]."""
    cls = radio_class(key)
    if RADIOS[key]['clone']:              # clone drivers need an image even to convert channels
        radio = cls(memmap.MemoryMapBytes(RADIOS[key]['fake']().image()))
    else:
        radio = cls(None)                 # no pipe: features only
    rf = radio.get_features()
    src_rf = generic_csv.CSVRadio(None).get_features()
    lo, hi = rf.memory_bounds
    ok, problems = [], []
    for m in memories:
        if not lo <= m.number <= hi:
            problems.append((m.number, 'channel %d is past the radio\'s last channel (%d)' % (m.number, hi)))
            continue
        try:
            ok.append(import_logic.import_mem(radio, src_rf, m, {'number': m.number}))
        except Exception as e:
            problems.append((m.number, '%s %s: %s' % (m.name, chirp_common.format_freq(m.freq), e)))
    return ok, problems


def fmt_offset(m):
    """'-600', '+5M', '+1.6M', 'split' or '' (simplex) — kHz under 1 MHz, else MHz."""
    if m.duplex == 'split':
        return 'split'
    if m.duplex not in ('+', '-') or not m.offset:
        return ''
    if m.offset < 1000000:
        return '%s%d' % (m.duplex, m.offset // 1000)
    return '%s%gM' % (m.duplex, m.offset / 1e6)


def same_memory(a, b):
    if a.empty or b.empty:
        return False
    keys = ('freq', 'duplex', 'offset', 'tmode', 'rtone', 'ctone', 'mode', 'name', 'skip')
    return all(getattr(a, k) == getattr(b, k) for k in keys)


def open_pipe(cls, key, port, simulate):
    if simulate:
        return RADIOS[key]['fake']()
    pipe = serial.Serial(baudrate=cls.BAUD_RATE, rtscts=cls.HARDWARE_FLOW, timeout=0.25)
    pipe.port = port
    pipe.open()
    return pipe


def upload(port, memories, key, erase_others=True, progress=None, cancel=None, simulate=False,
           force_model=False, ask_restart=None):
    """Write @memories to the radio. progress(done, total, text) is called as it goes.
    ask_restart(message) -> bool asks the user to power-cycle a clone radio and continue.
    Returns a summary dict."""
    progress = progress or (lambda d, t, s: None)
    cancel = cancel or threading.Event()
    if RADIOS[key]['clone']:
        return upload_clone(port, memories, key, erase_others, progress, cancel, simulate, force_model,
                            ask_restart)
    cls = radio_class(key)

    progress(0, 1, 'Connecting to radio…')
    pipe = open_pipe(cls, key, port, simulate)
    try:
        radio = cls(pipe)                 # identifies the radio, probes channel layout
        rf = radio.get_features()
        lo, hi = rf.memory_bounds
        src_rf = generic_csv.CSVRadio(None).get_features()

        wanted = {m.number: m for m in memories}
        erase = [n for n in range(lo, hi + 1) if n not in wanted] if erase_others else []
        total = len(wanted) + len(erase)
        done, written, unchanged, erased = 0, 0, 0, 0
        failed = []

        for n in sorted(wanted):
            if cancel.is_set():
                break
            m = wanted[n]
            progress(done, total, 'Ch %d  %s  %s' % (n, chirp_common.format_freq(m.freq), m.name))
            try:
                if not lo <= n <= hi:
                    raise errors.InvalidMemoryLocation('past last channel %d' % hi)
                cur = radio.get_memory(n)     # driver needs the current memory cached
                dst = import_logic.import_mem(radio, src_rf, m, {'number': n})
                if same_memory(cur, dst):
                    unchanged += 1
                else:
                    radio.set_memory(dst)
                    written += 1
            except Exception as e:
                failed.append((n, '%s %s: %s' % (m.name, chirp_common.format_freq(m.freq), e)))
            done += 1

        for n in erase:
            if cancel.is_set():
                break
            progress(done, total, 'Clearing unused channel %d' % n)
            try:
                if not radio.get_memory(n).empty:
                    radio.erase_memory(n)
                    erased += 1
            except Exception as e:
                failed.append((n, 'clear: %s' % e))
            done += 1

        progress(done, total, 'Cancelled' if cancel.is_set() else 'Done')
        return dict(written=written, unchanged=unchanged, erased=erased, failed=failed,
                    cancelled=cancel.is_set(), channels=(lo, hi))
    finally:
        pipe.close()


class FakeTM271:
    """Answers the TM-271's ID/AI/ME/MN commands so the app runs without a radio.
    Behaves like a radio in 100-channel + name mode."""
    def __init__(self):
        self.baudrate, self.timeout = 9600, 0.1
        self.mem, self.names, self.out = {}, {}, b''

    def write(self, data):
        cmd = data.decode('cp1252').strip()
        time.sleep(0.01)
        if not cmd:
            return
        op, _, arg = cmd.partition(' ')
        num, is_set, val = arg.partition(',')
        if op == 'ID':
            r = 'ID TM-271'
        elif op == 'AI':
            r = 'AI 0'
        elif op in ('ME', 'MN') and num.isdigit():
            n = int(num)
            if n > 99:                                  # 100-channel + name mode
                r = 'N'
            elif op == 'ME' and not is_set:             # read memory
                r = 'ME %s,%s' % (num, self.mem[n]) if n in self.mem else 'N'
            elif op == 'ME' and not val:                # erase memory
                self.mem.pop(n, None)
                self.names.pop(n, None)
                r = cmd
            elif op == 'ME':                            # write memory
                self.mem[n] = val
                r = cmd
            elif not is_set:                            # read name
                r = 'MN %s,%s' % (num, self.names.get(n, ''))
            else:                                       # write name
                self.names[n] = val
                r = cmd
        else:
            r = '?'
        self.out += (r + '\r').encode('cp1252')

    def read(self, n):
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk

    def close(self):
        pass


def upload_clone(port, memories, key, erase_others, progress, cancel, simulate, force_model,
                 ask_restart=None):
    """Clone-mode radios (UV-82HP): read the whole radio, save it as a backup image,
    change the channels, write it back. Settings and calibration come from the radio's
    own image, so only the channels change."""
    cls = radio_class(key)
    steps = 2000                          # 0–1000 reading, 1000–2000 writing

    def status_fn(base, text):
        return lambda s: progress(base + int(1000 * s.cur / max(s.max, 1)), steps, text)

    progress(0, steps, 'Connecting to radio…')
    pipe = open_pipe(cls, key, port, simulate)
    try:
        radio = cls(pipe)
        radio.status_fn = status_fn(0, 'Reading radio…')
        radio.sync_in()
        image = radio.get_mmap().get_packed()

        fw = bytes(image[cls._fw_ver_file_start:cls._fw_ver_file_stop])
        if not force_model and not any(t in fw for t in cls._basetype):
            raise RuntimeError('The radio answered, but its firmware (%s) is not a %s. Nothing was '
                               'written. If you are sure it is one, use --force-model.'
                               % (fw.decode('ascii', 'replace').strip(), RADIOS[key]['label']))

        os.makedirs(BACKUP_DIR, exist_ok=True)
        backup = os.path.join(BACKUP_DIR, '%s-%s.img' % (key, time.strftime('%Y%m%d-%H%M%S')))
        with open(backup, 'wb') as fh:
            fh.write(image)

        rf = radio.get_features()
        lo, hi = rf.memory_bounds
        src_rf = generic_csv.CSVRadio(None).get_features()
        wanted = {m.number: m for m in memories}
        written, unchanged, erased, failed = 0, 0, 0, []
        progress(1000, steps, 'Changing channels…')
        for n in sorted(wanted):
            m = wanted[n]
            try:
                if not lo <= n <= hi:
                    raise errors.InvalidMemoryLocation('past last channel %d' % hi)
                cur = radio.get_memory(n)
                dst = import_logic.import_mem(radio, src_rf, m, {'number': n})
                if same_memory(cur, dst):
                    unchanged += 1
                else:
                    radio.set_memory(dst)
                    written += 1
            except Exception as e:
                failed.append((n, '%s %s: %s' % (m.name, chirp_common.format_freq(m.freq), e)))
        if erase_others:
            for n in range(lo, hi + 1):
                if n not in wanted and not radio.get_memory(n).empty:
                    radio.erase_memory(n)
                    erased += 1

        result = dict(written=written, unchanged=unchanged, erased=erased, failed=failed,
                      cancelled=False, channels=(lo, hi), backup=backup)
        if cancel.is_set():               # last chance: nothing has been written yet
            result.update(written=0, erased=0, cancelled=True)
            progress(steps, steps, 'Cancelled — radio not changed')
            return result
        if not (written or erased):
            progress(steps, steps, 'Radio already matches')
            return result

        # After a read the radio needs a few seconds to leave clone mode, and some
        # won't take a write until they're turned off and on. The changed image is kept
        # in memory, so after a restart it's written without reading again.
        attempt, restarts = 0, 0
        while True:
            attempt += 1
            time.sleep(WRITE_WAIT[min(attempt, len(WRITE_WAIT)) - 1])
            if hasattr(pipe, 'reset_input_buffer'):
                pipe.reset_input_buffer()     # drop leftovers from the last session
            sent = []
            write_fn = status_fn(1000, 'Writing radio — keep the cable in…')

            def on_block(s, write_fn=write_fn, sent=sent):
                sent.append(1)                # a block went to the radio
                write_fn(s)
            radio.status_fn = on_block
            progress(1000, steps, 'Connecting to write…' if attempt == 1 else
                     'Radio not ready, trying again (%d)…' % attempt)
            try:
                radio.sync_out()
                break
            except Exception as e:
                if sent:
                    raise RuntimeError('%s\nThe write stopped part way. Turn the radio off and on, then '
                                       'send again. The radio as it was is saved in %s' % (e, backup))
                LOG.info('write attempt %d: radio did not answer (%s)', attempt, e)
                if attempt < len(WRITE_WAIT):
                    continue
                if ask_restart and restarts < 3 and not cancel.is_set() and ask_restart(
                        'The radio was read but isn\'t answering for the write. Nothing has been '
                        'written yet.\n\nTurn the radio off, then on again (leave the cable in), '
                        'then continue.'):
                    restarts += 1
                    attempt = len(WRITE_WAIT) - 1     # one short wait, then try again
                    continue
                raise RuntimeError('%s\nThe radio was read but did not answer for the write, so nothing '
                                   'was written. Turn the radio off and on, then send again.' % e)
        progress(steps, steps, 'Done')
        return result
    finally:
        pipe.close()


WRITE_WAIT = [2, 3, 4, 6]                 # seconds before each write attempt after a read


class FakeUV82HP:
    """Speaks the UV-5R/UV-82 clone protocol (ident, S read, X write) over a
    blank 8 KB memory so the clone path runs without a radio."""
    IDENT = b'\xAA\x30\x76\x04\x00\x05\x20\xDD'

    def __init__(self):
        self.baudrate, self.timeout = 9600, 0.1
        self.mem = bytearray(b'\xff' * 0x2000)
        self.mem[0x1EF0:0x1EFE] = b'HN823V1 BFB297'      # firmware string: UV-82HP
        self.mem[0x1FCF] = 0x00                         # no "dropped byte" quirk
        self.inp, self.out, self.state = b'', b'', 'idle'

    def image(self):
        """The image CHIRP would download from this radio: ident + main + aux block."""
        return self.IDENT + bytes(self.mem[0:0x1800]) + bytes(self.mem[0x1EC0:0x2000])

    def accept_session(self):
        """Tests override this to play a radio that ignores the next ident."""
        return True

    def write(self, data):
        self.inp += data
        while self.inp:
            b = self.inp[0]
            if self.state == 'idle' or b == 0x50 and self.state == 'clone':
                if len(self.inp) < 7:                   # magic arrives a byte at a time
                    return
                self.inp = self.inp[7:]
                if not self.accept_session():
                    self.out, self.state = b'', 'idle'
                    continue
                self.out = b'\x06'                      # new session: drop stale replies
                self.state = 'magic'
            elif self.state == 'magic' and b == 0x02:
                self.inp = self.inp[1:]
                self.out += self.IDENT
            elif b == 0x06:                             # host ack: radio acks back
                self.inp = self.inp[1:]
                self.out += b'\x06'
                self.state = 'clone'
            elif b == ord('S'):
                if len(self.inp) < 4:
                    return
                addr, size = int.from_bytes(self.inp[1:3], 'big'), self.inp[3]
                self.inp = self.inp[4:]
                self.out += b'X' + addr.to_bytes(2, 'big') + bytes([size]) + bytes(self.mem[addr:addr + size])
            elif b == ord('X'):
                if len(self.inp) < 4 or len(self.inp) < 4 + self.inp[3]:
                    return
                addr, size = int.from_bytes(self.inp[1:3], 'big'), self.inp[3]
                self.mem[addr:addr + size] = self.inp[4:4 + size]
                self.inp = self.inp[4 + size:]
                self.out += b'\x06'
            else:
                self.inp = self.inp[1:]

    def read(self, n):
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk

    def reset_input_buffer(self):
        self.out = b''

    def close(self):
        pass


RADIOS = {
    'tm271': dict(vendor='Kenwood', model='TM-271', label='Kenwood TM-271A', short='TM-271A',
                  clone=False, fake=FakeTM271,
                  hint='Check that the radio is on and the cable is plugged into the radio\'s data/mic jack.'),
    'uv82hp': dict(vendor='Baofeng', model='UV-82HP', label='Baofeng UV-82HP', short='UV-82HP',
                   clone=True, fake=FakeUV82HP,
                   hint='Check that the radio is on with the volume up, on a quiet channel, and that the '
                        'cable\'s two-pin plug is pushed all the way into the radio (it takes a firm push).'),
}

# ── Touchscreen app ────────────────────────────────────────────────────────────

def run_gui(args):
    import tkinter as tk
    from tkinter import font as tkfont
    from tkinter import ttk

    # dark, high-contrast palette for night driving
    C = dict(bg='#10171a', panel='#172124', card='#1c292d', line='#2b3b40', ink='#e6eeec',
             muted='#8fa3a6', go='#2f9e63', goh='#38b674', warn='#e0a100', bad='#d9534f', sel='#25424b')

    root = tk.Tk()
    root.title('Route Loader')
    root.configure(bg=C['bg'])
    if args.fullscreen:
        root.attributes('-fullscreen', True)
        root.config(cursor='none')
    else:
        root.geometry('800x480')
    sw = root.winfo_screenwidth() if args.fullscreen else 800
    S = max(0.8, min(2.0, sw / 800))           # scale fonts/padding to screen width

    fam = 'DejaVu Sans' if 'DejaVu Sans' in tkfont.families() else 'Segoe UI'
    mono = 'DejaVu Sans Mono' if 'DejaVu Sans Mono' in tkfont.families() else 'Consolas'
    F = lambda size, w='normal', f=fam: (f, int(size * S), w)

    state = dict(routes=[], sel=None, erase=not args.keep_others, busy=False, radio=args.radio,
                 port=args.port, q=queue.Queue(), cancel=threading.Event())

    # header
    top = tk.Frame(root, bg=C['bg'])
    top.pack(fill='x', padx=int(14 * S), pady=(int(10 * S), int(6 * S)))
    tk.Label(top, text='Route Loader', font=F(20, 'bold'), fg=C['ink'], bg=C['bg']).pack(side='left')
    radio_lbl = tk.Label(top, text='  ' + RADIOS[args.radio]['short'], font=F(12), fg=C['muted'], bg=C['bg'])
    radio_lbl.pack(side='left', pady=(int(6 * S), 0))
    status = tk.Label(top, text='', font=F(12, 'bold'), bg=C['bg'])
    status.pack(side='right')

    body = tk.Frame(root, bg=C['bg'])
    body.pack(fill='both', expand=True, padx=int(14 * S), pady=(0, int(12 * S)))
    body.columnconfigure(0, weight=11, uniform='c')
    body.columnconfigure(1, weight=9, uniform='c')
    body.rowconfigure(0, weight=1)

    # route list: drag with a finger, scrollbar, or mouse wheel
    left = tk.Frame(body, bg=C['panel'], highlightthickness=1, highlightbackground=C['line'])
    left.grid(row=0, column=0, sticky='nsew', padx=(0, int(10 * S)))
    style = ttk.Style(root)
    style.theme_use('default')
    style.configure('R.Vertical.TScrollbar', troughcolor=C['panel'], background=C['line'], bordercolor=C['panel'],
                    arrowcolor=C['muted'], lightcolor=C['line'], darkcolor=C['line'], gripcount=0,
                    width=int(22 * S), arrowsize=int(22 * S))
    style.map('R.Vertical.TScrollbar', background=[('active', C['sel'])])
    canvas = tk.Canvas(left, bg=C['panel'], highlightthickness=0, bd=0, yscrollincrement=1)
    vbar = ttk.Scrollbar(left, orient='vertical', style='R.Vertical.TScrollbar', command=canvas.yview)
    canvas.configure(yscrollcommand=vbar.set)
    vbar.pack(side='right', fill='y')
    canvas.pack(side='left', fill='both', expand=True)
    inner = tk.Frame(canvas, bg=C['panel'])
    win = canvas.create_window(0, 0, anchor='nw', window=inner)

    def fit_scroll(e=None):
        # never smaller than the view, so a short list can't be dragged off the top
        h = max(inner.winfo_reqheight(), canvas.winfo_height())
        canvas.configure(scrollregion=(0, 0, canvas.winfo_width(), h))

    canvas.bind('<Configure>', lambda e: (canvas.itemconfigure(win, width=e.width), fit_scroll()))
    inner.bind('<Configure>', fit_scroll)
    drag = dict(y=0, moved=False)

    def press(e):
        drag['y'], drag['moved'] = e.y_root, False
        canvas.scan_mark(0, e.y_root)

    def motion(e):
        if abs(e.y_root - drag['y']) > 8:
            drag['moved'] = True
        if drag['moved']:
            canvas.scan_dragto(0, e.y_root, gain=1)

    def wheel(e):
        if not str(e.widget).startswith(str(left)):     # only when the pointer is over the list
            return
        if e.num == 4 or e.delta > 0:
            canvas.yview_scroll(-int(60 * S), 'units')
        elif e.num == 5 or e.delta < 0:
            canvas.yview_scroll(int(60 * S), 'units')

    root.bind_all('<MouseWheel>', wheel)               # Windows / macOS
    root.bind_all('<Button-4>', wheel)                 # X11 (Linux, WSLg)
    root.bind_all('<Button-5>', wheel)

    # right: details
    right = tk.Frame(body, bg=C['card'], highlightthickness=1, highlightbackground=C['line'])
    right.grid(row=0, column=1, sticky='nsew')
    pad = int(14 * S)
    d_title = tk.Label(right, text='', font=F(16, 'bold'), fg=C['ink'], bg=C['card'], justify='left', anchor='w')
    d_title.pack(fill='x', padx=pad, pady=(pad, 0))
    d_sub = tk.Label(right, text='', font=F(12), fg=C['muted'], bg=C['card'], justify='left', anchor='w')
    d_sub.pack(fill='x', padx=pad)
    d_list = tk.Text(right, font=F(11, f=mono), fg=C['ink'], bg=C['card'], bd=0, highlightthickness=0,
                     height=6, wrap='word', cursor='none' if args.fullscreen else 'arrow')
    d_list.pack(fill='both', expand=True, padx=pad, pady=(int(8 * S), int(8 * S)))
    d_list.tag_configure('dim', foreground=C['muted'])
    d_list.tag_configure('bad', foreground=C['bad'])
    # CSV comment: second line under each channel, lined up with the frequency, wraps if long
    indent = tkfont.Font(font=F(11, f=mono)).measure('000 ')
    d_list.tag_configure('cmt', foreground=C['muted'], font=F(10), lmargin1=indent, lmargin2=indent,
                         spacing3=int(4 * S))
    d_list.tag_configure('offair', foreground=C['warn'], font=F(10), lmargin1=indent, lmargin2=indent,
                         spacing3=int(4 * S))
    # drag with a finger to scroll the channel list (instead of selecting text)
    d_drag = dict(y=0)

    def d_press(e):
        d_drag['y'] = e.y
        return 'break'

    def d_motion(e):
        dy, d_drag['y'] = d_drag['y'] - e.y, e.y
        if dy:
            d_list.yview_scroll(dy, 'pixels')      # follows the finger 1:1
        return 'break'
    d_list.bind('<ButtonPress-1>', d_press)
    d_list.bind('<B1-Motion>', d_motion)

    erase_btn = tk.Button(right, font=F(12), relief='flat', bd=0, activebackground=C['sel'],
                          fg=C['ink'], bg=C['line'], activeforeground=C['ink'])
    erase_btn.pack(fill='x', padx=pad, pady=(0, int(8 * S)), ipady=int(8 * S))
    send_btn = tk.Button(right, text='Send to radio', font=F(18, 'bold'), relief='flat', bd=0,
                         fg='#ffffff', bg=C['go'], activebackground=C['goh'], activeforeground='#ffffff',
                         disabledforeground='#9fb5b0')
    send_btn.pack(fill='x', padx=pad, pady=(0, pad), ipady=int(14 * S))

    # bottom bar
    bottom = tk.Frame(root, bg=C['bg'])
    bottom.pack(fill='x', padx=int(14 * S), pady=(0, int(10 * S)))
    small = dict(font=F(11), relief='flat', bd=0, fg=C['muted'], bg=C['bg'], activebackground=C['line'],
                 activeforeground=C['ink'])
    rescan_btn = tk.Button(bottom, text='⟳ Rescan routes', **small)
    rescan_btn.pack(side='left', ipadx=int(8 * S), ipady=int(4 * S))
    radio_btn = tk.Button(bottom, text='', **small)
    radio_btn.pack(side='left', ipadx=int(8 * S), ipady=int(4 * S))
    power_btn = tk.Button(bottom, text='⏻ Power off', **small)
    power_btn.pack(side='right', ipadx=int(8 * S), ipady=int(4 * S))
    note = tk.Label(bottom, text='', font=F(11), fg=C['muted'], bg=C['bg'])
    note.pack(side='left', padx=int(12 * S))

    # overlay for upload / confirm
    overlay = tk.Frame(root, bg=C['bg'])
    o_title = tk.Label(overlay, text='', font=F(20, 'bold'), fg=C['ink'], bg=C['bg'], wraplength=int(720 * S))
    o_title.pack(pady=(int(50 * S), int(10 * S)))
    o_text = tk.Label(overlay, text='', font=F(14), fg=C['muted'], bg=C['bg'], wraplength=int(720 * S), justify='center')
    o_text.pack(pady=(0, int(14 * S)))
    style.configure('R.Horizontal.TProgressbar', troughcolor=C['line'], background=C['go'], thickness=int(26 * S),
                    bordercolor=C['bg'], lightcolor=C['go'], darkcolor=C['go'])
    o_bar = ttk.Progressbar(overlay, style='R.Horizontal.TProgressbar', length=int(620 * S), maximum=1)
    o_bar.pack(pady=int(6 * S))
    o_btns = tk.Frame(overlay, bg=C['bg'])
    o_btns.pack(pady=int(24 * S))

    def overlay_buttons(*specs):
        for w in o_btns.winfo_children():
            w.destroy()
        for text, color, cmd in specs:
            tk.Button(o_btns, text=text, command=cmd, font=F(16, 'bold'), relief='flat', bd=0, fg='#ffffff',
                      bg=color, activebackground=color, activeforeground='#ffffff', width=12
                      ).pack(side='left', padx=int(10 * S), ipady=int(12 * S))

    def show_overlay(title, text, bar=None):
        o_title.config(text=title)
        o_text.config(text=text)
        if bar is None:
            o_bar.pack_forget()
        else:
            if not o_bar.winfo_ismapped():
                o_bar.pack(pady=int(6 * S), before=o_btns)
            o_bar.config(value=bar)
        overlay.place(x=0, y=0, relwidth=1, relheight=1)
        overlay.lift()

    def hide_overlay():
        overlay.place_forget()

    # ── behaviour
    def refresh_erase():
        erase_btn.config(text=('☑  Clear other channels in the radio' if state['erase']
                               else '☐  Keep other channels in the radio'))

    def toggle_erase():
        state['erase'] = not state['erase']
        refresh_erase()

    def refresh_radio():
        radio_btn.config(text='📻 Radio: %s' % RADIOS[state['radio']]['short'])
        radio_lbl.config(text='  ' + RADIOS[state['radio']]['label'])

    def switch_radio():
        if state['busy']:
            return
        state['radio'] = next_radio(state['radio'])
        save_radio(state['radio'])
        refresh_radio()
        if state['sel']:
            select(state['sel'])             # re-check the route against the new radio

    def select(route):
        state['sel'] = route
        for w in inner.winfo_children():
            r = getattr(w, 'route', None)
            bg = C['sel'] if r is route else C['panel']
            w.config(bg=bg)
            for c in w.winfo_children():
                c.config(bg=bg)
        mems = route.memories
        d_title.config(text=route.title, wraplength=right.winfo_width() - 2 * pad or 300)
        ok, problems = check_route(mems, state['radio']) if mems else ([], [])
        reps = sum(1 for m in mems if m.duplex in ('+', '-'))
        d_sub.config(text='%d channels · %d repeaters%s' % (len(mems), reps, ' · ' + route.band if route.band else ''))
        d_list.config(state='normal')
        d_list.delete('1.0', 'end')
        if route.error:
            d_list.insert('end', 'Could not read this file:\n%s\n' % route.error, 'bad')
        if route.skipped:
            d_list.insert('end', '! %d rows in this file could not be read\n' % route.skipped, 'bad')
        d_list.insert('end', ' Ch Freq    Offset Name    Tone\n', 'dim')
        for m in mems:
            off = fmt_offset(m).replace('-', '−')
            tone = ('%.1f' % m.rtone) if m.tmode == 'Tone' else ''
            d_list.insert('end', '%3d ' % m.number, 'dim')
            d_list.insert('end', '%-7s %-6s %-7s ' % (chirp_common.format_freq(m.freq)[:7], off, m.name[:7]))
            d_list.insert('end', '%s\n' % tone, 'dim')
            if m.comment.strip():
                d_list.insert('end', m.comment.strip() + '\n', 'offair' if 'OFF-AIR' in m.comment else 'cmt')
        for n, msg in problems:
            d_list.insert('end', '! %s\n' % msg, 'bad')
        d_list.config(state='disabled')
        send_btn.config(state='normal' if ok else 'disabled')

    def build_list():
        for w in inner.winfo_children():
            w.destroy()
        state['routes'] = find_routes(args.routes)
        if not state['routes']:
            tk.Label(inner, text='No routes found.\n\nCopy route .csv files to\n%s\nor plug in a USB stick '
                     'with a "routes" folder, then tap Rescan.' % args.routes,
                     font=F(13), fg=C['muted'], bg=C['panel'], justify='left').pack(padx=pad, pady=pad, anchor='w')
            send_btn.config(state='disabled')
            d_title.config(text='')
            d_sub.config(text='')
            return
        for r in state['routes']:
            row = tk.Frame(inner, bg=C['panel'], cursor='none' if args.fullscreen else 'hand2')
            row.route = r
            row.pack(fill='x')
            t = tk.Label(row, text=r.title, font=F(14, 'bold'), fg=C['ink'], bg=C['panel'], anchor='w',
                         justify='left', wraplength=int(400 * S))
            t.pack(fill='x', padx=pad, pady=(int(10 * S), 0))
            s = tk.Label(row, text=(r.band + ' · ' if r.band else '') + os.path.basename(r.path), font=F(10),
                         fg=C['muted'], bg=C['panel'], anchor='w')
            s.pack(fill='x', padx=pad, pady=(0, int(10 * S)))
            tk.Frame(inner, bg=C['line'], height=1).pack(fill='x')
            for w in (row, t, s):
                w.bind('<ButtonPress-1>', press)
                w.bind('<B1-Motion>', motion)
                w.bind('<ButtonRelease-1>', lambda e, r=r: None if drag['moved'] else select(r))
        canvas.yview_moveto(0)
        keep = state['sel'] and next((r for r in state['routes'] if r.path == state['sel'].path), None)
        root.after(50, lambda: select(keep or state['routes'][0]))

    def poll_port():
        if not state['busy']:
            p = args.port or find_port()
            state['port'] = p
            if args.simulate:
                status.config(text='● Simulated radio', fg=C['warn'])
            elif p:
                status.config(text='● Cable on %s' % p, fg=C['go'])
            else:
                status.config(text='● No programming cable', fg=C['bad'])
        root.after(3000, poll_port)

    def start_upload():
        r = state['sel']
        if not r or state['busy']:
            return
        if not (state['port'] or args.simulate):
            show_overlay('Programming cable not found',
                         'Plug the cable into the BeagleBone and the radio, then try again.')
            overlay_buttons(('OK', C['line'], hide_overlay))
            return
        state['busy'] = True
        state['cancel'].clear()
        show_overlay('Sending %s' % r.title, 'Connecting to radio…', bar=0)
        overlay_buttons(('Cancel', C['bad'], lambda: state['cancel'].set()))

        def ask_restart(msg):                # runs on the worker thread; the overlay answers
            reply = dict(ok=False, done=threading.Event())
            state['q'].put(('ask', msg, reply))
            reply['done'].wait()
            return reply['ok']

        def work():
            try:
                res = upload(state['port'], r.memories, state['radio'], state['erase'],
                             progress=lambda d, t, s: state['q'].put(('p', d, t, s)),
                             cancel=state['cancel'], simulate=args.simulate, force_model=args.force_model,
                             ask_restart=ask_restart)
                state['q'].put(('done', res))
            except Exception as e:
                state['q'].put(('err', e))
        threading.Thread(target=work, daemon=True).start()

    def pump():
        try:
            while True:
                msg = state['q'].get_nowait()
                if msg[0] == 'p':
                    _, d, t, s = msg
                    o_bar.config(maximum=max(t, 1), value=d)
                    o_text.config(text=s)
                elif msg[0] == 'ask':
                    _, text, reply = msg

                    def answer(ok, reply=reply):
                        reply['ok'] = ok
                        show_overlay('Sending %s' % state['sel'].title, 'Trying the radio again…', bar=o_bar['value'])
                        overlay_buttons(('Cancel', C['bad'], lambda: state['cancel'].set()))
                        reply['done'].set()
                    show_overlay('Turn the radio off and on', text)
                    overlay_buttons(('Radio is on', C['go'], lambda: answer(True)),
                                    ('Give up', C['line'], lambda: answer(False)))
                elif msg[0] == 'done':
                    state['busy'] = False
                    res = msg[1]
                    lines = ['%d channels written, %d already matched' % (res['written'], res['unchanged'])]
                    if res['erased']:
                        lines.append('%d old channels cleared' % res['erased'])
                    for n, why in res['failed'][:4]:
                        lines.append('Ch %d failed: %s' % (n, why))
                    if len(res['failed']) > 4:
                        lines.append('…and %d more failures' % (len(res['failed']) - 4))
                    if res['cancelled'] and res.get('backup'):
                        lines.append('Nothing was written to the radio')
                    title = ('Stopped part way' if res['cancelled'] else
                             'Radio programmed' if not res['failed'] else 'Finished with problems')
                    show_overlay(title, '\n'.join(lines), bar=None)
                    overlay_buttons(('Done', C['go'], hide_overlay))
                    note.config(text='Last sent: %s  %s' % (state['sel'].title, time.strftime('%H:%M')))
                elif msg[0] == 'err':
                    state['busy'] = False
                    show_overlay('Could not talk to the radio',
                                 '%s\n\n%s' % (msg[1], RADIOS[state['radio']]['hint']))
                    overlay_buttons(('OK', C['line'], hide_overlay))
        except queue.Empty:
            pass
        root.after(100, pump)

    def ask_power():
        show_overlay('Power off the BeagleBone?', 'Wait for the green light to stop blinking before '
                     'removing power.')
        overlay_buttons(('Power off', C['bad'], do_power), ('Cancel', C['line'], hide_overlay))

    def do_power():
        show_overlay('Shutting down…', '')
        overlay_buttons()
        subprocess.Popen(['sudo', '-n', 'systemctl', 'poweroff'])

    erase_btn.config(command=toggle_erase)
    send_btn.config(command=start_upload)
    rescan_btn.config(command=build_list)
    radio_btn.config(command=switch_radio)
    power_btn.config(command=ask_power)
    root.bind('<Escape>', lambda e: root.attributes('-fullscreen', False))
    refresh_erase()
    refresh_radio()
    build_list()
    poll_port()
    pump()
    root.mainloop()

# ── Console app ────────────────────────────────────────────────────────────────

def run_console(args):
    tty = sys.stdout.isatty()
    if tty and not args.no_color:
        GREEN, YELLOW, RED, GRAY, BOLD, RESET = '\033[92m', '\033[93m', '\033[91m', '\033[90m', '\033[1m', '\033[0m'
    else:
        GREEN = YELLOW = RED = GRAY = BOLD = RESET = ''
    try:
        '→…'.encode(sys.stdout.encoding or 'ascii')
        txt = str
    except UnicodeEncodeError:                  # plain Linux console without a UTF-8 locale
        def txt(s):
            return s.replace('→', '->').replace('…', '...')
    SEP = '  ' + '-' * 66

    def clear():
        if tty:
            os.system('cls' if os.name == 'nt' else 'clear')

    def ask(prompt):
        try:
            return input(prompt).strip().lower()
        except EOFError:
            return 'q'

    def pause():
        ask('\n  Press Enter to go back ')

    def port_line(port):
        if args.simulate:
            return '%sSimulated radio%s' % (YELLOW, RESET)
        if port:
            return '%sCable on %s%s' % (GREEN, port, RESET)
        return '%sNo programming cable%s' % (RED, RESET)

    def send(route, port, erase):
        cancel, result = threading.Event(), {}

        def progress(d, t, s):
            fill = int(30 * d / max(t, 1))
            sys.stdout.write('\r  [%s%s] %3d/%-3d %-26s' % ('#' * fill, '.' * (30 - fill), d, t, txt(s)[:26]))
            sys.stdout.flush()

        def ask_restart(msg):
            print('\n\n  %s%s%s' % (YELLOW, msg.replace('\n', '\n  '), RESET))
            return ask('\n  Press Enter when the radio is back on (n to give up): ') not in ('n', 'no', 'q')

        def work():
            try:
                result['res'] = upload(port, route.memories, radio, erase, progress, cancel, args.simulate,
                                       args.force_model, ask_restart)
            except Exception as e:
                result['err'] = e

        if RADIOS[radio]['clone']:
            print('\n  Sending — Ctrl+C stops it while reading; once writing starts it finishes')
        else:
            print('\n  Sending — Ctrl+C to stop')
        th = threading.Thread(target=work, daemon=True)
        th.start()
        while th.is_alive():
            try:
                th.join(0.2)
            except KeyboardInterrupt:
                cancel.set()
                print('\n  Stopping after this channel...')
        print('\n')

        if 'err' in result:
            print('  %sCould not talk to the radio%s' % (BOLD + RED, RESET))
            print('  %s' % result['err'])
            print('  %s' % RADIOS[radio]['hint'])
            return False
        res = result['res']
        title, clr = (('Stopped part way', YELLOW) if res['cancelled'] else
                      ('Radio programmed', GREEN) if not res['failed'] else ('Finished with problems', RED))
        print('  %s%s%s' % (BOLD + clr, title, RESET))
        print('  %d channels written, %d already matched' % (res['written'], res['unchanged']))
        if res['erased']:
            print('  %d old channels cleared' % res['erased'])
        for n, why in res['failed']:
            print('  %sCh %d failed: %s%s' % (RED, n, why, RESET))
        if res.get('backup'):
            print('  %sRadio before this send: %s%s' % (GRAY, res['backup'], RESET))
        return not res['cancelled']

    def show_route(route, erase):
        clear()
        port = args.port or find_port()
        mems = route.memories
        ok, problems = check_route(mems, radio) if mems else ([], [])
        reps = sum(1 for m in mems if m.duplex in ('+', '-'))
        print()
        print('  %s%s%s' % (BOLD, txt(route.title), RESET))
        print('  %d channels, %d repeaters%s  |  %s' % (len(mems), reps, ', ' + route.band if route.band else '',
                                                       os.path.basename(route.path)))
        print(SEP)
        print('  %s%3s  %-10s %-6s  %-7s  %-5s  %s%s' % (BOLD, 'Ch', 'Frequency', 'Offset', 'Name', 'Tone', 'Comment',
                                                         RESET))
        print(SEP)
        for m in mems:
            tone = ('%.1f' % m.rtone) if m.tmode == 'Tone' else ''
            print('  %3d  %-10s %-6s  %-7s  %-5s  %s%s%s' % (m.number, chirp_common.format_freq(m.freq)[:10],
                  fmt_offset(m), m.name[:7], tone, GRAY, txt(m.comment)[:28], RESET))
        print(SEP)
        if route.error:
            print('  %sCould not read this file: %s%s' % (RED, route.error, RESET))
        if route.skipped:
            print('  %s%d rows in this file could not be read%s' % (RED, route.skipped, RESET))
        for n, msg in problems:
            print('  %s! %s%s' % (RED, msg, RESET))
        print('  %s  |  %s' % (port_line(port), RADIOS[radio]['label']))

        if not ok:
            pause()
            return False
        if not (port or args.simulate):
            print('  Plug the cable into the BeagleBone and the radio, then pick the route again.')
            pause()
            return False
        ans = ask('\n  Send %d channels to the radio%s? [y/N]: ' %
                  (len(ok), ' and clear the rest' if erase else ''))
        if ans not in ('y', 'yes'):
            return False
        sent = send(route, port, erase)
        pause()
        return sent

    erase = not args.keep_others
    radio = args.radio
    routes = find_routes(args.routes)
    last = ''
    while True:
        clear()
        print()
        print('  %sRoute Loader%s  %s' % (BOLD, RESET, RADIOS[radio]['label']))
        print('  %s  |  Clear other channels: %s' % (port_line(args.port or find_port()),
                                                     'ON' if erase else 'OFF'))
        if last:
            print('  %sLast sent: %s%s' % (GRAY, last, RESET))
        print(SEP)
        if not routes:
            print('  No routes found. Copy route .csv files to %s' % args.routes)
            print('  or plug in a USB stick with a "routes" folder, then press r.')
        else:
            print('  %s%3s  %-50s %4s  %s%s' % (BOLD, '#', 'Route', 'Ch', 'Band', RESET))
            print(SEP)
            for i, r in enumerate(routes, 1):
                flag = '  %s!%s' % (RED, RESET) if (r.error or r.skipped) else ''
                print('  %3d  %-50s %4d  %s%s' % (i, txt(r.title)[:50], len(r.memories), r.band, flag))
        print(SEP)
        try:
            choice = ask('  Route number, [m] radio, [c] clear on/off, [r] rescan, [q] quit: ')
        except KeyboardInterrupt:
            choice = 'q'
        if choice in ('q', 'quit', 'exit'):
            print()
            break
        if choice == 'm':
            radio = next_radio(radio)
            save_radio(radio)
        elif choice == 'c':
            erase = not erase
        elif choice == 'r':
            routes = find_routes(args.routes)
        elif choice.isdigit() and 1 <= int(choice) <= len(routes):
            r = routes[int(choice) - 1]
            try:
                if show_route(r, erase):
                    last = '%s  %s' % (txt(r.title), time.strftime('%H:%M'))
            except KeyboardInterrupt:
                pass

# ── CLI ────────────────────────────────────────────────────────────────────────

def main():
    ap = argparse.ArgumentParser(description='Write saved repeater routes to a Kenwood TM-271A or Baofeng UV-82HP.')
    ap.add_argument('--routes', default=DEFAULT_ROUTES)
    ap.add_argument('--radio', choices=list(RADIOS))
    ap.add_argument('--force-model', action='store_true')
    ap.add_argument('--port')
    ap.add_argument('--fullscreen', action='store_true')
    ap.add_argument('--list', action='store_true')
    ap.add_argument('--check', metavar='FILE')
    ap.add_argument('--upload', metavar='FILE')
    ap.add_argument('--keep-others', action='store_true')
    ap.add_argument('--simulate', action='store_true')
    ap.add_argument('--debug', action='store_true')
    ap.add_argument('--console', action='store_true')
    ap.add_argument('--no-color', action='store_true')
    args = ap.parse_args()
    if args.debug:
        logging.getLogger().setLevel(logging.DEBUG)
    else:
        logging.getLogger('chirp').setLevel(logging.CRITICAL)   # its errors reach the user as messages
    env_radio = os.environ.get('ROUTE_RADIO', '').lower().replace('-', '')
    if args.radio:
        save_radio(args.radio)
    else:
        args.radio = saved_radio() or (env_radio if env_radio in RADIOS else 'tm271')

    if args.list:
        for r in find_routes(args.routes):
            print('%-45s %3d ch%s  %s' % (r.title, len(r.memories),
                                          '  (%d rows unreadable)' % r.skipped if r.skipped else '', r.path))
        return

    if args.check or args.upload:
        path = args.check or args.upload
        mems = load_memories(path)
        ok, problems = check_route(mems, args.radio)
        print('%s: %d channels, %d OK for the %s' % (path, len(mems), len(ok), RADIOS[args.radio]['label']))
        for n, msg in problems:
            print('  ch %d: %s' % (n, msg))
        if args.check:
            sys.exit(1 if problems else 0)
        port = args.port or find_port()
        if not port and not args.simulate:
            sys.exit('No serial port found; use --port')
        try:
            def ask_restart(msg):
                print('\n\n  ' + msg.replace('\n', '\n  '))
                try:
                    return input('\n  Press Enter when the radio is back on (n to give up): ').strip().lower() \
                        not in ('n', 'no', 'q')
                except EOFError:
                    return False
            res = upload(port, mems, args.radio, not args.keep_others, simulate=args.simulate,
                         force_model=args.force_model, ask_restart=ask_restart,
                         progress=lambda d, t, s: print('\r  [%3d%%] %-50s' % (100 * d // max(t, 1), s[:50]),
                                                        end='', flush=True))
        except Exception as e:
            sys.exit('\n  Could not talk to the radio: %s\n  %s' % (e, RADIOS[args.radio]['hint']))
        print('\n  %d written, %d unchanged, %d cleared, %d failed' %
              (res['written'], res['unchanged'], res['erased'], len(res['failed'])))
        for n, why in res['failed']:
            print('  ch %d: %s' % (n, why))
        if res.get('backup'):
            print('  Radio before this send: %s' % res['backup'])
        sys.exit(1 if res['failed'] else 0)

    # No X display (SSH, text console): fall back to the console menu
    no_display = os.name != 'nt' and not (os.environ.get('DISPLAY') or os.environ.get('WAYLAND_DISPLAY'))
    if args.console or (no_display and not args.fullscreen):
        run_console(args)
    else:
        run_gui(args)


if __name__ == '__main__':
    main()
