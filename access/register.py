"""Submit the fixed IRS990 registration once, from a private operator terminal."""
import argparse
import getpass
import sys
import warnings

from access import APP_ID, APP_PATH


def register_with_usermgr(origin, one_time_token):
    from usermgr_client import register_app

    return register_app(origin, APP_ID, "IRS990", APP_PATH, one_time_token)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--origin", required=True, help="Trusted UserMgr HTTPS origin")
    args = parser.parse_args()
    try:
        from usermgr_client import RegistrationError
    except ImportError:
        parser.error("Install the UserMgr client described in docs/accounts.md.")
    try:
        if sys.stdin.isatty():
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                token = getpass.getpass("One-time UserMgr registration token: ")
        else:
            token = sys.stdin.readline(256).rstrip("\r\n")
        register_with_usermgr(args.origin, token)
    except RegistrationError as exc:
        parser.error(str(exc))
    except (getpass.GetPassWarning, EOFError, OSError):
        parser.error("Use a private terminal or pipe the token through stdin.")
    print("IRS990 registration pending. Review the ID and path in UserMgr before approval.")


if __name__ == "__main__":
    main()
