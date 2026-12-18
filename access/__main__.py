"""Private operator commands. Passphrases are never command-line arguments."""
import argparse
import getpass
from pathlib import Path
import sqlite3
import sys
import warnings

from access import configured_store
from access.store import AccountError, Store
from dotenv import load_dotenv


def main():
    load_dotenv(Path(__file__).resolve().parents[1] / ".env")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--app", default="irs990", help="Application ID for a shared store")
    commands = parser.add_subparsers(dest="command", required=True)
    for action in ("init", "recover", "grant"):
        cmd = commands.add_parser(action)
        cmd.add_argument("username")
        if action == "grant":
            cmd.add_argument("role", choices=("Admin", "User"))
    for action in ("backup", "restore"):
        commands.add_parser(action).add_argument("directory")
    args = parser.parse_args()
    try:
        store = configured_store(args.app)
        if args.command in {"init", "recover"}:
            if not sys.stdin.isatty():
                parser.error("Run this operation privately from a terminal.")
            warnings.simplefilter("error", getpass.GetPassWarning)
            password = getpass.getpass("New passphrase (15–256 characters): ")
            if password != getpass.getpass("Repeat passphrase: "):
                parser.error("Passphrases did not match.")
            if args.command == "init":
                store.initialize(args.username, password)
            else:
                store.recover(args.username, password)
        elif args.command == "grant":
            store.grant(args.username, args.role)
        elif args.command == "backup":
            store.snapshot(configured_store(args.app, args.directory))
        else:
            Store(args.directory, args.app).snapshot(store)
    except AccountError as exc:
        parser.error(str(exc))
    except (OSError, sqlite3.Error, getpass.GetPassWarning):
        parser.error("Check terminal access, directory permissions and store integrity. Use a new destination.")
    print("Account operation complete.")


if __name__ == "__main__":
    main()
