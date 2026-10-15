#!/usr/bin/env python3
import json
import os
from pathlib import Path
import pwd


def main():
    directory = Path(__file__).resolve().parent
    settings = json.loads((directory / 'website.json').read_text())
    checkout = Path(settings['checkout'])
    if any((checkout / name).exists() for name in ('.env', '.env.local', '.env.production')):
        raise ValueError('Remove conflicting website dotenv files before starting.')
    environment = {'PATH': os.defpath, 'HOME': pwd.getpwuid(os.getuid()).pw_dir, **settings['environment']}
    os.chdir(checkout)
    os.execve(settings['bun'], [settings['bun'], 'server.js'], environment)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError):
        raise SystemExit('Website startup failed. Check private runtime settings, checkout permissions and Bun.') from None
