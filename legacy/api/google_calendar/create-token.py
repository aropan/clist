#!/usr/bin/env python3

import argparse
import grp

from auth import enroll


def main():
    parser = argparse.ArgumentParser(description="Enroll Google Calendar from the legacy container.")
    parser.add_argument("--restart", action="store_true", help="Replace the pending consent attempt.")
    args = parser.parse_args()
    import conf

    try:
        group = grp.getgrnam("www-data").gr_gid
        auth_uri = enroll(conf.client_id, conf.client_secret, group=group, restart=args.restart)
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")
    except (
        OSError,
        ValueError,
        KeyError,
    ):
        parser.exit(1, "Google Calendar enrollment storage is unavailable or invalid. Check it and retry.\n")
    if auth_uri:
        print(auth_uri)


if __name__ == "__main__":
    main()
