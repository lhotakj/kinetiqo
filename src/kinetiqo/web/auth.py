import os
import secrets
from typing import Any, Dict

from flask_login import UserMixin

# User Database from Environment Variables
username = os.environ.get("WEB_LOGIN", "admin")
password = os.environ.get("WEB_PASSWORD", "admin123")

users = {
    username: {"password": password}
}


def get_auth_env_status() -> Dict[str, Any]:
    """Return masked metadata describing how web login credentials are configured."""
    raw_login = os.environ.get("WEB_LOGIN")
    raw_pw = os.environ.get("WEB_PASSWORD")
    if raw_login is None:
        login_source = "unset (default 'admin')"
    elif raw_login == "":
        login_source = "empty string ''"
    else:
        login_source = f"env ({raw_login!r})"

    if raw_pw is None:
        pw_source = "unset (default)"
    elif raw_pw == "":
        pw_source = "empty string ''"
    else:
        pw_source = f"env (len={len(raw_pw)})"

    return {
        "configured_users": list(users.keys()),
        "web_login_source": login_source,
        "web_password_source": pw_source,
    }


def diagnose_login_failure(
    submitted_username: str | None,
    submitted_password: str | None,
) -> Dict[str, Any]:
    """Diagnose a failed login attempt without exposing any password characters."""
    status = get_auth_env_status()
    sub_user = submitted_username if submitted_username is not None else ""
    sub_pw = submitted_password if submitted_password is not None else ""

    if not sub_user:
        reason = "missing_username"
        expected_pw = None
    elif sub_user not in users:
        reason = (
            "unknown_username_whitespace"
            if sub_user.strip() in users
            else "unknown_username"
        )
        expected_pw = None
    else:
        expected_pw = str(users[sub_user].get("password") or "")
        if not sub_pw:
            reason = "empty_password"
        elif secrets.compare_digest(sub_pw.strip(), expected_pw.strip()):
            reason = "password_whitespace_mismatch"
        elif (
            len(expected_pw) >= 2
            and expected_pw[0] == expected_pw[-1]
            and expected_pw[0] in ("'", '"')
        ):
            reason = "password_mismatch_env_has_quotes"
        else:
            reason = "password_mismatch"

    return {
        **status,
        "reason": reason,
        "submitted_user": sub_user,
        "submitted_pw_len": len(sub_pw),
        "expected_pw_len": len(expected_pw) if expected_pw is not None else None,
    }


def verify_login_credentials(
    submitted_username: str | None,
    submitted_password: str | None,
) -> bool:
    """Verify web credentials using constant-time password comparison."""
    if not submitted_username or submitted_password is None:
        return False
    record = users.get(submitted_username)
    if not record:
        return False
    expected_pw = str(record.get("password") or "")
    return secrets.compare_digest(str(submitted_password), expected_pw)


class User(UserMixin):
    """Simple Flask-Login User wrapper used by the demo web UI.

    The project uses a minimal in-memory user store populated from
    environment variables for demo purposes. In production replace with a
    proper user table and secure password hashing.
    """
    def __init__(self, id):
        """Create a User with the given identifier.

        Args:
            id (str): The user's identifier (username).
        """
        self.id = id
