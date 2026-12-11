#!/usr/bin/env python3
"""Unlock kdewallet without the GUI prompt, e.g. over SSH.

KF6 has no D-Bus call that takes a wallet password, but ksecretd still accepts
the pre-hashed password that pam_kwallet hands over at login. This restarts
ksecretd the same way: hash on a pipe, environment on a socket.
"""
import getpass
import hashlib
import json
import os
import socket
import subprocess
import sys
import tempfile
import time

WALLET = 'kdewallet'  # ksecretd only PAM-opens the default local wallet
DATA = os.environ.get('XDG_DATA_HOME') or os.path.expanduser('~/.local/share')
SALT = os.path.join(DATA, 'kwalletd', f'{WALLET}.salt')
COLLECTION = f'/org/freedesktop/secrets/collection/{WALLET}'


def busctl(*args):
    return subprocess.run(['busctl', '--user', *args], capture_output=True, text=True)


def owner_pid(name):
    # Unlike calling the service itself, this doesn't D-Bus-activate it.
    r = busctl('call', 'org.freedesktop.DBus', '/org/freedesktop/DBus', 'org.freedesktop.DBus',
               'GetConnectionUnixProcessID', 's', name)
    return int(r.stdout.split()[1]) if r.returncode == 0 else None


def is_locked():
    r = busctl('get-property', 'org.freedesktop.secrets', COLLECTION,
               'org.freedesktop.Secret.Collection', 'Locked')
    return r.stdout.strip() != 'b false'


def stop(pid):
    if not pid:
        return
    try:
        os.kill(pid, 15)
    except ProcessLookupError:
        return
    while True:
        try:
            os.waitpid(pid, os.WNOHANG)  # reap it if we started it on a previous attempt
        except ChildProcessError:
            pass
        if not os.path.exists(f'/proc/{pid}'):
            return
        time.sleep(0.05)


def ksecretd_env():
    pid = owner_pid('org.freedesktop.secrets')
    if pid:
        with open(f'/proc/{pid}/environ') as f:
            return dict(v.split('=', 1) for v in f.read().split('\0') if '=' in v)
    out = subprocess.run(['systemctl', '--user', 'show-environment', '--output=json'],
                         capture_output=True, text=True, check=True).stdout
    return json.loads(out)


def start_ksecretd(key, env):
    env = {**env, 'PAM_KWALLET5_LOGIN': '1'}
    stop(owner_pid('org.freedesktop.secrets'))
    r, w = os.pipe()
    with tempfile.TemporaryDirectory() as tmp:
        sockpath = os.path.join(tmp, 'env.sock')
        server = socket.socket(socket.AF_UNIX)
        server.bind(sockpath)
        server.listen(1)
        # Own scope, so ksecretd outlives this shell or SSH session.
        proc = subprocess.Popen(
            ['systemd-run', '--user', '--scope', '--collect', '--quiet',
             '--description=ksecretd (unlock-kwallet)', '--',
             '/usr/bin/ksecretd', '--pam-login', str(r), str(server.fileno())],
            pass_fds=(r, server.fileno()), env=env, cwd=env.get('HOME', '/'),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True)
        os.close(r)
        os.write(w, key)
        os.close(w)
        # ksecretd reads extra environment lines here; it already has everything.
        socket.socket(socket.AF_UNIX).connect(sockpath)
        server.close()
    deadline = time.monotonic() + 15
    while owner_pid('org.freedesktop.secrets') != proc.pid:
        if proc.poll() is not None or time.monotonic() > deadline:
            sys.exit('ksecretd did not start')
        time.sleep(0.1)


def main():
    if owner_pid('org.freedesktop.secrets') and not is_locked():
        print(f'{WALLET} is already unlocked')
        return
    with open(SALT, 'rb') as f:
        salt = f.read()
    env = ksecretd_env()
    for _ in range(3):
        password = getpass.getpass(f'Password for {WALLET}: ').encode()
        key = hashlib.pbkdf2_hmac('sha512', password, salt, 50000, 56)
        del password
        start_ksecretd(key, env)
        if not is_locked():
            break
        print('Wrong password, try again', file=sys.stderr)
    else:
        sys.exit(f'{WALLET} is still locked')
    # The kwalletd6 compat shim loses its connection when ksecretd restarts.
    # It is D-Bus activated, so the next client starts a fresh one.
    stop(owner_pid('org.kde.kwalletd6'))
    print(f'{WALLET} unlocked')


if __name__ == '__main__':
    main()
