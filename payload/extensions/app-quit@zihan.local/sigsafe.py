#!/usr/bin/python3 -I
"""Send a signal only to the exact processes app-quit validated.

usage: sigsafe.py TERM|KILL PID:START [PID:START ...]

START is field 22 of /proc/PID/stat (start time in clock ticks). Each PID is
opened as a pidfd first, then its start time is compared, then the signal goes
through the pidfd: a PID that was reused in between can never be hit (the
pidfd pins the process that was checked). One result line per argument:
"PID sent", "PID gone", "PID reused", "PID error ...".
"""
import os
import signal
import sys

SIGNALS = {'TERM': signal.SIGTERM, 'KILL': signal.SIGKILL}


def start_time(pid):
    with open(f'/proc/{pid}/stat') as f:
        s = f.read()
    return s[s.rindex(')') + 2:].split()[19]


def main(argv):
    if len(argv) < 2 or argv[0] not in SIGNALS:
        print(__doc__, file=sys.stderr)
        return 2
    sig = SIGNALS[argv[0]]
    for arg in argv[1:]:
        try:
            pid_s, want = arg.split(':', 1)
            pid = int(pid_s)
            if pid <= 1:
                raise ValueError('refusing pid <= 1')
        except ValueError as e:
            print(f'{arg} error {e}')
            continue
        try:
            fd = os.pidfd_open(pid)
        except ProcessLookupError:
            print(f'{pid} gone')
            continue
        except OSError as e:
            print(f'{pid} error {e}')
            continue
        try:
            if start_time(pid) != want:
                print(f'{pid} reused')
                continue
            signal.pidfd_send_signal(fd, sig)
            print(f'{pid} sent')
        except (ProcessLookupError, FileNotFoundError):
            print(f'{pid} gone')
        except OSError as e:
            print(f'{pid} error {e}')
        finally:
            os.close(fd)
    return 0


if __name__ == '__main__':
    sys.exit(main(sys.argv[1:]))
