"""Add QA staff and see their usernames from the terminal.

Use it for the first QA manager (nobody can sign in to add them otherwise).
After that, the QA manager adds people on the QA Team tab.

Usage (from this folder):
    .venv/bin/python scripts/qa_accounts.py list
    .venv/bin/python scripts/qa_accounts.py add --role manager "Pearl Amoh"
    .venv/bin/python scripts/qa_accounts.py add "Raphael Junior Mensah" "Ivy Doughan"

Each person signs in with the username shown (firstname.lastname).
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.paths import data_directory  # noqa: E402
from app.qa.store import STAFF_ROLES, QaRepository  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="QA staff and usernames")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("list", help="show everyone and their username")
    add = commands.add_parser("add", help="add people to the QA staff list")
    add.add_argument("names", nargs="+", help='full names, each in quotes: "Ivy Doughan"')
    add.add_argument("--role", choices=sorted(STAFF_ROLES), default="officer")
    args = parser.parse_args()

    repo = QaRepository(data_directory() / "qa.sqlite3")
    if args.command == "list":
        for person in repo.list_staff():
            print(f"{person['username']:<24} {person['name']:<28} {person['role_label']:<12} "
                  f"{'active' if person['active'] else 'inactive'}")
        return 0

    failed = 0
    for name in args.names:
        try:
            person = repo.add_staff(name, args.role)
        except ValueError as exc:
            print(f"Skipped {name}: {exc}", file=sys.stderr)
            failed += 1
            continue
        print(f"{person['name']} ({person['role_label']}): username {person['username']}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
