"""CS4800 recurring group scheduling MVP."""

import json
import os
import re
import secrets
import base64
import hashlib
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from authlib.integrations.flask_client import OAuth
from bson import ObjectId
from bson.errors import InvalidId
from dotenv import load_dotenv
from flask import Flask, Response, abort, flash, jsonify, redirect, render_template, request, session, url_for
from flask_login import LoginManager, UserMixin, current_user, login_required, login_user, logout_user
from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument
from pymongo.errors import DuplicateKeyError, PyMongoError
from werkzeug.security import check_password_hash, generate_password_hash
from werkzeug.utils import safe_join
from cryptography.fernet import Fernet, InvalidToken
import requests

from services.calendar_service import CalendarFeedError, fetch_calendar_url, merge_intervals as merge_calendar_intervals, normalized_interval, parse_ical_busy_intervals
from services.availability_service import (
    availability_segments_for_date,
    calendar_busy_for_date,
    effective_availability_for_date,
    group_availability_blocks,
)
from services.conflict_service import effective_plan_interval, intervals_overlap
from services.notification_service import (
    GROUP_INVITE,
    PLAN_SCHEDULED,
    create_notification,
    get_user_notifications,
    latest_user_notification,
    mark_read,
    resolve_notification,
    unread_count,
)
from services.email_service import send_email, send_password_reset_email, send_verification_email
from services import feedback_service
from services import mfa_service as mfa
from services import security_alert_service as security_alerts
from services.password_policy import legacy_password_setup_pending, legacy_setup_expired, legacy_setup_proof, password_error, retired_bootstrap_password
from services.security_service import configure_security, init_security, recently_authenticated, revoke_session, session_active, session_digest
from services.scheduling_service import DAYS, find_matching_times, parse_date, parse_time

load_dotenv()

DAY_ORDER = {day: index for index, day in enumerate(DAYS)}
USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{2,39}$")
ADMIN_PERMISSIONS = {
    "manage_members",
    "edit_group",
    "edit_member_availability",
    "edit_member_rsvp",
    "manage_plans",
}
MANAGED_MEMBER_LIMIT = 30
JOIN_LINK_EXPIRY_DAYS = (1, 7, 30)
JOIN_LINK_USE_CHOICES = (1, 5, 10, 25, 50, 100)
MANAGED_NAME_MAX = 60
DEMO_GROUP_LIFETIME = timedelta(days=7)
DEMO_GROUP_NAME = "Demo group"
# Fixed fake schedules chosen so Smart Plan Finder shows exact, partial, and
# shorter-than-requested results. Times use the app's five-minute precision.
DEMO_MEMBERS = (
    ("Alex", [(day, "17:00", "21:00") for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")]),
    ("Jordan", [(day, "09:00", "13:00") for day in ("Monday", "Wednesday", "Friday")]
     + [(day, "10:00", "18:00") for day in ("Saturday", "Sunday")]),
    ("Sam", [(day, "12:00", "20:00") for day in ("Tuesday", "Thursday")] + [("Saturday", "09:00", "12:00")]),
    ("Taylor", [(day, "11:00", "19:00") for day in ("Saturday", "Sunday")]),
    ("Riley", [(day, "07:00", "10:00") for day in ("Monday", "Tuesday", "Wednesday", "Thursday", "Friday")]
     + [("Wednesday", "18:00", "20:00")]),
)
CALENDAR_FRESHNESS_SECONDS = {
    "view": 5 * 60,
    "scheduling": 60,
}
GOOGLE_FREEBUSY_CHUNK_DAYS = 30
ICAL_ERROR_MESSAGES = {
    "unsafe_url": "Use an HTTPS iCal link from a public internet host.",
    "dns": "The calendar host could not be found. Check the link and try again.",
    "timeout": "The calendar provider timed out. Try again later.",
    "network": "The calendar provider could not be reached. Try again later.",
    "rate_limited": "The calendar provider is limiting requests (HTTP 429). Try again later.",
    "authentication_required": "The calendar feed requires authorization (HTTP 401). Use a subscription link that works without signing in.",
    "forbidden": "The calendar provider denied access (HTTP 403). Check the feed's sharing settings.",
    "not_found": "The calendar feed was not found (HTTP 404). For a Google public iCal link, make the calendar public and copy its iCal address again.",
    "provider_error": "The calendar provider is temporarily unavailable. Try again later.",
    "http_error": "The calendar provider rejected the link. Check it and try again.",
    "too_large": "The calendar feed is larger than the 2 MB limit.",
    "redirect": "The calendar link redirects too many times or to an unsafe address.",
    "invalid_feed": "The link did not return a valid iCal calendar.",
    "unexpected": "The calendar could not be connected right now. Try again later.",
}


def ical_failure_details(exc):
    """Return a safe category and owner-facing message without exposing feed URLs."""
    if isinstance(exc, CalendarFeedError):
        code, status = exc.code, exc.status_code
    elif isinstance(exc, requests.RequestException):
        code, status = "network", getattr(getattr(exc, "response", None), "status_code", None)
    elif isinstance(exc, ValueError):
        code, status = "invalid_feed", None
    else:
        code, status = "unexpected", None
    return code, status, ICAL_ERROR_MESSAGES.get(code, ICAL_ERROR_MESSAGES["unexpected"])


def aware_utc(value):
    """MongoDB's default BSON datetimes are naive values representing UTC."""
    if value is None:
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc)


class CalendarUnavailableError(ValueError):
    pass


class Account(UserMixin):
    def __init__(self, document):
        self.document = document
        self.id = str(document["_id"])
        self.username = document.get("username") or ""
        self.auth_methods = document.get("auth_methods", [])


def utc_now():
    return datetime.now(timezone.utc)


def object_id(value):
    try:
        return ObjectId(value)
    except (InvalidId, TypeError):
        abort(404)


def create_app(database_override=None):
    app = Flask(__name__)
    timezone_name = os.getenv("APP_TIMEZONE", "America/Los_Angeles")
    try:
        ZoneInfo(timezone_name)
    except ZoneInfoNotFoundError as exc:
        raise RuntimeError("APP_TIMEZONE must be a valid IANA timezone") from exc
    configured_secret = os.getenv("SECRET_KEY") or os.getenv("FLASK_SECRET_KEY")
    if os.getenv("VERCEL") and not configured_secret:
        raise RuntimeError("SECRET_KEY must be configured in Vercel")
    app.config["SECRET_KEY"] = configured_secret or secrets.token_hex(32)
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=os.getenv("SESSION_COOKIE_SECURE", "").casefold()
        in {"1", "true", "yes"},
        GOOGLE_CLIENT_ID=os.getenv("GOOGLE_CLIENT_ID", ""),
        GOOGLE_CLIENT_SECRET=os.getenv("GOOGLE_CLIENT_SECRET", ""),
        GOOGLE_REDIRECT_URI=os.getenv("GOOGLE_REDIRECT_URI", ""),
        GOOGLE_CALENDAR_REDIRECT_URI=os.getenv("GOOGLE_CALENDAR_REDIRECT_URI", ""),
        SUPPORT_EMAIL=os.getenv("SUPPORT_EMAIL", ""),
        # Where in-app requests are emailed; never rendered into pages.
        FEEDBACK_EMAIL=os.getenv("FEEDBACK_EMAIL", ""),
        # "limited" while the Google consent screen is in Testing mode (approved
        # test users only, 7-day authorization); "public" once it is verified.
        # "limited": consent screen in Testing (approved test users, 7-day authorization).
        # "unverified" (default): published but not verified; Google shows a warning.
        # "public": verified by Google; no notice.
        GOOGLE_CALENDAR_ACCESS=(
            value if (value := os.getenv("GOOGLE_CALENDAR_ACCESS", "").strip().casefold()) in {"limited", "public"}
            else "unverified"
        ),
        APP_TIMEZONE=timezone_name,
        APP_BASE_URL=os.getenv("APP_BASE_URL", ""),
        EMAIL_DELIVERY_MODE=os.getenv("EMAIL_DELIVERY_MODE", "console"),
        RESEND_API_KEY=os.getenv("RESEND_API_KEY", ""),
        FROM_EMAIL=os.getenv("FROM_EMAIL", ""),
    )

    configure_security(app)
    mongo_uri = os.getenv("MONGO_URI")
    database_name = os.getenv("MONGO_DB_NAME", "cs4800_database")
    database = database_override

    if database is None and mongo_uri:
        try:
            client = MongoClient(mongo_uri, serverSelectionTimeoutMS=5000)
            client.admin.command("ping")
            database = client[database_name]
        except PyMongoError:
            app.logger.exception("Unable to connect to MongoDB Atlas during startup")

    if database is not None:
        try:
            user_indexes = database.users.index_information()
            if "normalized_name_1" in user_indexes:
                database.users.drop_index("normalized_name_1")
            if "email_1" in user_indexes:
                database.users.drop_index("email_1")
            scoped_email_index = user_indexes.get("account_id_1_email_1")
            if scoped_email_index and not scoped_email_index.get("partialFilterExpression"):
                database.users.drop_index("account_id_1_email_1")
            database.users.create_index(
                [("account_id", ASCENDING), ("normalized_name", ASCENDING)], unique=True
            )
            database.users.create_index(
                [("account_id", ASCENDING), ("email", ASCENDING)],
                unique=True,
                partialFilterExpression={"email": {"$type": "string"}},
            )
            username_index = database.accounts.index_information().get("normalized_username_1")
            if username_index and not username_index.get("sparse"):
                database.accounts.drop_index("normalized_username_1")
            database.accounts.create_index("normalized_username", unique=True, sparse=True)
            database.accounts.create_index("google_sub", unique=True, sparse=True)
            database.accounts.create_index("google_email", unique=True, sparse=True)
            database.accounts.create_index("normalized_email", unique=True, sparse=True)
            database.accounts.create_index("email_normalized", unique=True, sparse=True)
            database.account_tokens.create_index("token_hash", unique=True)
            database.account_tokens.create_index("expires_at", expireAfterSeconds=0)
            database.security_sessions.create_index("expires_at", expireAfterSeconds=0)
            database.mfa_setups.create_index("expires_at", expireAfterSeconds=0)
            database.mfa_challenges.create_index("expires_at", expireAfterSeconds=0)
            database.security_alerts.create_index("expires_at", expireAfterSeconds=0)
            database.security_alerts.create_index([("state", ASCENDING), ("next_attempt_at", ASCENDING)])
            database.email_rate_limits.create_index(
                [("key", ASCENDING)], unique=True
            )
            database.google_oauth_states.create_index("state_hash", unique=True)
            database.google_oauth_states.create_index("expires_at", expireAfterSeconds=0)
            database.google_link_states.create_index("token_hash", unique=True)
            database.google_link_states.create_index("expires_at", expireAfterSeconds=0)
            calendar_indexes = database.calendar_connections.index_information()
            if "account_id_1_provider_1" in calendar_indexes:
                database.calendar_connections.drop_index("account_id_1_provider_1")
            database.calendar_connections.create_index(
                [("account_id", ASCENDING), ("provider", ASCENDING), ("source_key", ASCENDING)],
                unique=True,
            )
            database.availability.create_index(
                [("user_id", ASCENDING), ("day_order", ASCENDING), ("start_time", ASCENDING)]
            )
            database.groups.create_index("created_at")
            database.calendar_access_requests.create_index("expires_at", expireAfterSeconds=0)
            database.feedback.create_index("expires_at", expireAfterSeconds=0)
            database.feedback.create_index("created_at")
            database.groups.create_index(
                [("owner_account_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"is_demo": True},
                name="one_demo_group_per_owner",
            )
            database.plans.create_index([("group_id", ASCENDING), ("created_at", DESCENDING)])
            database.group_invites.create_index(
                [("group_id", ASCENDING), ("invited_user_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"status": "pending"},
            )
            database.notifications.create_index(
                [("recipient_user_id", ASCENDING), ("status", ASCENDING), ("created_at", DESCENDING)]
            )
            database.group_join_links.create_index("token_hash", unique=True)
            database.group_join_links.create_index(
                [("group_id", ASCENDING)],
                unique=True,
                partialFilterExpression={"status": "active"},
                name="one_active_join_link_per_group",
            )
        except PyMongoError:
            if app.config["SECURITY_PRODUCTION"]:
                raise RuntimeError("Required production database indexes could not be verified") from None
            app.logger.warning("Database indexes could not be initialized")

    login_manager = LoginManager()
    login_manager.login_view = "login"
    login_manager.login_message = "Please log in to continue."
    login_manager.login_message_category = "error"
    login_manager.init_app(app)
    init_security(app, database)

    def developer_email():
        return (app.config.get("FEEDBACK_EMAIL") or app.config.get("SUPPORT_EMAIL") or "").strip()

    @app.context_processor
    def google_calendar_access_context():
        return {
            "google_calendar_mode": app.config.get("GOOGLE_CALENDAR_ACCESS"),
            "google_calendar_limited": app.config.get("GOOGLE_CALENDAR_ACCESS") == "limited",
            # Requests only make sense while Google requires approved test users.
            "calendar_request_enabled": app.config.get("GOOGLE_CALENDAR_ACCESS") == "limited" and bool(developer_email()),
        }

    @app.context_processor
    def getting_started_popup_context():
        """The checklist as a corner popup on every page except the dashboard, which shows the full card."""
        if (not current_user.is_authenticated or database is None
                or request.endpoint in {"dashboard", "static", None}):
            return {}
        try:
            return {"getting_started_popup": getting_started_checklist(database, current_account_id())}
        except PyMongoError:
            return {}

    @app.context_processor
    def notification_context():
        if not current_user.is_authenticated or database is None:
            return {"notifications": [], "notification_unread_count": 0, "sidebar_groups": []}
        try:
            notifications = get_user_notifications(database, current_account_id())
            sidebar_groups = list(database.groups.find(
                account_filter("account_ids")
            ).sort("created_at", DESCENDING).limit(6))
            return {
                "notifications": notifications,
                "notification_unread_count": unread_count(database, current_account_id()),
                "sidebar_groups": sidebar_groups,
            }
        except PyMongoError:
            app.logger.exception("Unable to load notifications")
            return {"notifications": [], "notification_unread_count": 0, "sidebar_groups": []}

    oauth = OAuth(app)
    google = oauth.register(
        name="google",
        client_id=app.config["GOOGLE_CLIENT_ID"],
        client_secret=app.config["GOOGLE_CLIENT_SECRET"],
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )
    app.extensions["google_oauth_client"] = google
    google_calendar = oauth.register(
        name="google_calendar",
        client_id=app.config["GOOGLE_CLIENT_ID"],
        client_secret=app.config["GOOGLE_CLIENT_SECRET"],
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "https://www.googleapis.com/auth/calendar.events.freebusy https://www.googleapis.com/auth/calendar.calendarlist.readonly"},
    )
    app.extensions["google_calendar_oauth_client"] = google_calendar

    @login_manager.user_loader
    def load_account(account_id):
        if database is None:
            return None
        try:
            document = database.accounts.find_one({"_id": ObjectId(account_id)})
        except (InvalidId, TypeError):
            return None
        if document and session.get("auth_version", 0) != document.get("auth_version", 0):
            return None
        if document and legacy_password_setup_pending(document) and (legacy_setup_expired(document) or session.get("legacy_setup_proof") != legacy_setup_proof(document)):
            return None
        if document and not session_active(database, document["_id"]):
            return None
        if document and mfa.enabled(document) and session.get("mfa_verified_epoch") != document["mfa"]["epoch"]:
            return None
        return Account(document) if document else None

    def require_database():
        if database is None:
            flash("The database is not configured or is currently unavailable.", "error")
            abort(503)
        return database

    def wants_json_response():
        return request.headers.get("X-Requested-With") == "XMLHttpRequest" or request.accept_mimetypes.best == "application/json"

    def auth_bypass():
        return bool(app.config.get("LOGIN_DISABLED"))

    def current_account_id():
        if not current_user.is_authenticated:
            return None
        try:
            return ObjectId(current_user.id)
        except (InvalidId, TypeError):
            return None

    def account_filter(field="account_id"):
        return {} if auth_bypass() else {field: current_account_id()}

    def group_is_accessible(group):
        if auth_bypass():
            return True
        account_id = current_account_id()
        return bool(
            account_id
            and (
                group.get("owner_account_id") == account_id
                or account_id in group.get("account_ids", [])
            )
        )

    def group_is_owner(group):
        return auth_bypass() or group.get("owner_account_id") == current_account_id()

    def group_role(group, account_id=None):
        if auth_bypass():
            return "owner"
        account_id = account_id or current_account_id()
        if not account_id:
            return None
        if group.get("owner_account_id") == account_id:
            return "owner"
        return group.get("account_roles", {}).get(str(account_id), "member")

    def has_group_permission(group, permission, account_id=None):
        account_id = account_id or current_account_id()
        if auth_bypass() or group.get("owner_account_id") == account_id:
            return True
        if permission not in ADMIN_PERMISSIONS:
            return False
        return (
            group_role(group, account_id) == "admin"
            and permission
            in group.get("admin_permissions", {}).get(str(account_id), [])
        )

    def require_group_permission(group, permission):
        if not has_group_permission(group, permission):
            abort(403)

    def require_group_owner(group):
        if not group_is_owner(group):
            abort(403)

    def member_is_accessible(member):
        if auth_bypass():
            return True
        if member.get("account_id") == current_account_id() and not member.get("is_managed"):
            return True
        return bool(
            require_database().groups.find_one(
                {
                    "$or": [
                        {"owner_account_id": current_account_id()},
                        {"account_ids": current_account_id()},
                    ],
                    "member_ids": member["_id"],
                },
                {"_id": 1},
            )
        )

    def member_can_manage(member):
        if auth_bypass():
            return True
        if member.get("is_managed"):
            # Never "you created it": only current permissions in its own group count.
            group = require_database().groups.find_one({"_id": member.get("managed_group_id"), "member_ids": member["_id"]})
            return bool(group and group_is_accessible(group) and not demo_group_expired(group)
                        and has_group_permission(group, "edit_member_availability"))
        if member.get("account_id") == current_account_id():
            return True
        groups = require_database().groups.find({
            "$or": [
                {"owner_account_id": current_account_id()},
                {"account_ids": current_account_id()},
            ],
            "member_ids": member["_id"],
        })
        return any(
            group.get("owner_account_id") == current_account_id()
            or has_group_permission(group, "edit_member_availability")
            for group in groups
        )

    def member_account_id(member):
        """Map a scheduling profile to the account whose data it represents.

        Demo profiles and members without accounts belong to their creator for
        bookkeeping only; they never stand in for the creator's calendar, plans,
        or notifications.
        """
        if not member:
            return None
        if member.get("linked_account_id"):
            return member["linked_account_id"]
        if has_no_login(member):
            return None
        return member.get("account_id")

    def has_no_login(member):
        return bool(member.get("is_demo") or member.get("is_managed"))

    def demo_group_expired(group):
        expires_at = aware_utc(group.get("demo_expires_at"))
        return bool(group.get("is_demo")) and (expires_at is None or expires_at <= utc_now())

    def real_groups_only(query):
        return {"$and": [query, {"is_demo": {"$ne": True}}]}

    def managed_member_name(form):
        name = " ".join(form.get("display_name", "").split())
        if not name or len(name) > MANAGED_NAME_MAX or any(ord(ch) < 32 for ch in name):
            return None
        return name

    def managed_normalized_name(group_id, name):
        return f"managed:{group_id}:{name.casefold()}"

    def get_managed_member(group, user_id):
        member = require_database().users.find_one({
            "_id": object_id(user_id), "is_managed": True, "managed_group_id": group["_id"],
        })
        if not member or member["_id"] not in group.get("member_ids", []):
            abort(404)
        return member

    def delete_managed_member(db, group, member):
        """Delete a member without an account and every trace of it in its group."""
        member_id = member["_id"]
        db.groups.update_one({"_id": group["_id"]}, {"$pull": {"member_ids": member_id}})
        db.plans.update_many(
            {"group_id": group["_id"]},
            {"$pull": {"invited_member_ids": member_id, "scheduled_available_member_ids": member_id},
             "$unset": {f"rsvps.{member_id}": ""}},
        )
        db.availability.delete_many({"user_id": member_id})
        db.users.delete_one({"_id": member_id, "is_managed": True})
        for invite in db.group_invites.find({"group_id": group["_id"], "claims_member_id": member_id, "status": "pending"}):
            db.group_invites.update_one({"_id": invite["_id"], "status": "pending"},
                                        {"$set": {"status": "revoked", "responded_at": utc_now()}})
            db.notifications.delete_many({"invite_id": invite["_id"]})

    def seed_demo_members(db, group_id, account_id):
        """Create the fake profiles and weekly availability for one demo group."""
        now = utc_now()
        member_ids = []
        for name, windows in DEMO_MEMBERS:
            member_id = db.users.insert_one({
                "display_name": f"{name} (demo)",
                "normalized_name": f"demo:{group_id}:{name.casefold()}",
                "account_id": account_id,
                "is_demo": True,
                "demo_group_id": group_id,
                "created_at": now,
                "updated_at": now,
            }).inserted_id
            member_ids.append(member_id)
            rows = []
            for day, start_time, end_time in windows:
                values, error = validate_availability_values(day, start_time, end_time)
                if error:
                    raise ValueError(error)
                rows.append({**values, "user_id": member_id, "created_at": now, "updated_at": now})
            db.availability.insert_many(rows)
        return member_ids

    def clear_demo_group(db, group, delete_group=True):
        """Remove a demo group's plans, notifications, and fake profiles."""
        if not group.get("is_demo"):
            raise ValueError("Only demo groups can be cleared")
        fake_ids = [item["_id"] for item in db.users.find(
            {"is_demo": True, "demo_group_id": group["_id"]}, {"_id": 1}
        )]
        db.plans.delete_many({"group_id": group["_id"]})
        db.notifications.delete_many({"group_id": group["_id"]})
        db.availability.delete_many({"user_id": {"$in": fake_ids}})
        db.users.delete_many({"_id": {"$in": fake_ids}, "is_demo": True})
        if delete_group:
            db.groups.delete_one({"_id": group["_id"], "is_demo": True})

    def sweep_expired_demo_groups(db, account_id):
        """Clean up this account's expired demo data; access never depends on it."""
        if not account_id:
            return
        for group in db.groups.find({"owner_account_id": account_id, "is_demo": True}).limit(5):
            if demo_group_expired(group):
                clear_demo_group(db, group)

    def active_demo_group(db, account_id):
        group = db.groups.find_one({"owner_account_id": account_id, "is_demo": True})
        return group if group and not demo_group_expired(group) else None

    def get_user(user_id):
        user = require_database().users.find_one({"_id": object_id(user_id)})
        if not user or not member_is_accessible(user):
            abort(404)
        return user

    def ensure_account_member():
        db = require_database()
        account_id = current_account_id()
        member = db.users.find_one({"linked_account_id": account_id})
        if member:
            return member
        account = db.accounts.find_one({"_id": account_id})
        if not account:
            abort(404)
        now = utc_now()
        document = {
            "display_name": account["username"],
            "normalized_name": account["username"].casefold(),
            "account_id": account_id,
            "linked_account_id": account_id,
            "created_at": now,
            "updated_at": now,
        }
        try:
            result = db.users.insert_one(document)
        except DuplicateKeyError:
            member = db.users.find_one(
                {"account_id": account_id, "normalized_name": document["normalized_name"]}
            )
            if not member:
                raise
            db.users.update_one(
                {"_id": member["_id"]},
                {"$set": {"linked_account_id": account_id, "updated_at": now}},
            )
            member["linked_account_id"] = account_id
            return member
        document["_id"] = result.inserted_id
        return document

    def get_group(group_id):
        group = require_database().groups.find_one({"_id": object_id(group_id)})
        if not group or not group_is_accessible(group) or demo_group_expired(group):
            abort(404)
        return group

    def get_plan(plan_id):
        plan = require_database().plans.find_one({"_id": object_id(plan_id)})
        if not plan:
            abort(404)
        group = require_database().groups.find_one({"_id": plan.get("group_id")})
        if not group or not group_is_accessible(group) or demo_group_expired(group):
            abort(404)
        return plan

    def normalize_selector_time(form, prefix):
        """Turn the three-part availability picker into a stored HH:MM value."""
        hour = form.get(f"{prefix}_hour", "").strip()
        minute = form.get(f"{prefix}_minute", "").strip()
        period = form.get(f"{prefix}_period", "").strip().upper()
        typed_time = form.get(f"{prefix}_time", "").strip()

        if typed_time:
            return normalize_time_text(typed_time)
        if not any((hour, minute, period)):
            return ""
        if not all((hour, minute, period)):
            raise ValueError("Choose an hour, minute, and AM or PM.")
        if hour not in {str(value) for value in range(1, 13)}:
            raise ValueError("Please choose a valid hour.")
        if minute not in {f"{value:02d}" for value in range(0, 60, 5)}:
            raise ValueError("Please choose a valid five-minute interval.")
        if period not in {"AM", "PM"}:
            raise ValueError("Please choose AM or PM.")

        hour_value = int(hour) % 12
        if period == "PM":
            hour_value += 12
        return f"{hour_value:02d}:{int(minute):02d}"

    def normalize_time_text(value):
        """Accept common 12-hour text forms while storing a normalized HH:MM."""
        value = (value or "").strip().upper().replace(" ", "").replace(".", "")
        if not value:
            return ""
        match = re.fullmatch(r"(\d{1,4})(?::?(\d{1,2}))?([AP]M?)?", value)
        if match:
            hour_text, minute_text, period = match.groups()
            if minute_text is None and period and len(hour_text) >= 3:
                minute_text, hour_text = hour_text[-2:], hour_text[:-2]
            hour, minute = int(hour_text), int(minute_text or 0)
            if period in {"A", "P"}:
                period = f"{period}M"
            if period is None:
                # A colon-form without a suffix remains a conventional 24-hour
                # value (e.g. 09:45); compact bare hours are not accepted as
                # complete submissions unless they include AM/PM.
                if ":" not in value and minute_text is None:
                    raise ValueError("Please enter a valid time.")
                if not 0 <= hour <= 23 or minute > 59:
                    raise ValueError("Please enter a valid time.")
                return f"{hour:02d}:{minute:02d}"
            if not 1 <= hour <= 12 or minute > 59:
                raise ValueError("Please enter a valid time.")
            hour = hour % 12 + (12 if period == "PM" else 0)
            return f"{hour:02d}:{minute:02d}"
        try:
            hour, minute = map(int, value.split(":"))
        except ValueError:
            raise ValueError("Please enter a valid time.") from None
        if not 0 <= hour <= 23 or not 0 <= minute <= 59:
            raise ValueError("Please enter a valid time.")
        return f"{hour:02d}:{minute:02d}"

    def validate_availability_values(day, start_time, end_time):
        if not all([day, start_time, end_time]):
            return None, "Day, start time, and end time are required."
        if day not in DAY_ORDER:
            return None, "Please choose a valid day of the week."
        try:
            start_minutes = parse_time(start_time)
            end_minutes = parse_time(end_time)
        except ValueError:
            return None, "Please enter valid start and end times."
        if end_minutes <= start_minutes:
            return None, "End time must be later than start time."
        return {
            "day": day,
            "day_order": DAY_ORDER[day],
            "start_time": start_time,
            "end_time": end_time,
            "status": "available",
        }, None

    def validate_availability(form, day=None):
        day = (form.get("day", "") if day is None else day).strip()
        try:
            start_time = normalize_selector_time(form, "start")
            end_time = normalize_selector_time(form, "end")
        except ValueError as exc:
            return None, str(exc)

        return validate_availability_values(day, start_time, end_time)

    def calendar_busy_by_member(members):
        """Return cached busy intervals strictly scoped to each member account."""
        db = require_database()
        account_by_member = {
            str(member["_id"]): member.get("linked_account_id")
            for member in members
        }
        account_ids = [account_id for account_id in account_by_member.values() if account_id]
        busy_by_account = {}
        if account_ids:
            for connection in db.calendar_connections.find(
                {"account_id": {"$in": account_ids}, "$or": [
                    {"sync_status": "connected"}, {"last_synced_at": {"$exists": True}},
                ]},
                {"account_id": 1, "busy_intervals": 1},
            ):
                busy_by_account.setdefault(connection["account_id"], []).extend(
                    connection.get("busy_intervals", [])
                )
        # A member without a linked account is never assigned another account's
        # cache, even if other members in the same group have calendars.
        return {
            member_id: list(busy_by_account.get(account_id, [])) if account_id else []
            for member_id, account_id in account_by_member.items()
        }

    def availability_return_context():
        """Return only to known in-app parents, never to an external URL."""
        requested = request.values.get("return_to", "").strip()
        parsed = urlsplit(requested)
        if not requested or parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            return url_for("dashboard"), "Dashboard"
        if parsed.path == url_for("account"):
            return url_for("account"), "Account"
        if parsed.path in {url_for("users"), url_for("members")}:
            return url_for("dashboard"), "Dashboard"

        group_prefix = "/groups/"
        if parsed.path.startswith(group_prefix):
            group_value = parsed.path[len(group_prefix):].split("/", 1)[0]
            try:
                group = require_database().groups.find_one({"_id": ObjectId(group_value)})
            except InvalidId:
                group = None
            if (
                group
                and group_is_accessible(group)
                and parsed.path == url_for("group_detail", group_id=group["_id"])
            ):
                return url_for("group_detail", group_id=group["_id"]), group["name"]
        return url_for("dashboard"), "Dashboard"

    def availability_editor_state():
        selected_day = request.values.get("selected_day", DAYS[0]).strip()
        if selected_day not in DAY_ORDER:
            selected_day = DAYS[0]
        values = {"selected_day": selected_day, "start_time": "09:00", "end_time": "10:00"}
        for field in ("start_time", "end_time"):
            try:
                candidate = normalize_time_text(request.values.get(field, ""))
                if candidate:
                    values[field] = candidate
            except ValueError:
                pass
        return values

    DEFAULT_SEARCH_DAYS = 90

    def validate_plan_form(form, group_size, require_title=True):
        values = {
            "title": form.get("title", "").strip(),
            "start_date": form.get("start_date", "").strip(),
            "end_date": form.get("end_date", "").strip(),
            "earliest_time": form.get("earliest_time", "").strip() or None,
            "latest_time": form.get("latest_time", "").strip() or None,
        }
        errors = []
        field_errors = {}

        def add_error(field, message):
            errors.append(message)
            field_errors.setdefault(field, message)

        try:
            values["duration_minutes"] = int(form.get("duration_minutes", "0"))
        except (TypeError, ValueError):
            values["duration_minutes"] = 0
        try:
            values["minimum_attendance"] = int(form.get("minimum_attendance", "0"))
        except (TypeError, ValueError):
            values["minimum_attendance"] = 0

        parsed_start = parsed_end = None
        if not values["start_date"]:
            values["start_date"] = date.today().isoformat()  # Optional: blank means from today onward.
        try:
            parsed_start = parse_date(values["start_date"])
        except (TypeError, ValueError):
            add_error("start_date", "Please enter a valid start date.")
        if not values["end_date"] and parsed_start:
            values["end_date"] = (parsed_start + timedelta(days=DEFAULT_SEARCH_DAYS)).isoformat()
        try:
            parsed_end = parse_date(values["end_date"])
        except (TypeError, ValueError):
            add_error("end_date", "Please enter a valid end date.")
        if parsed_start and parsed_end:
            if parsed_end < parsed_start:
                add_error("end_date", "End date must be on or after the start date.")
            if (parsed_end - parsed_start).days > 366:
                add_error("end_date", "Date range must be one year or less.")
        if require_title and not values["title"]:
            add_error("title", "Plan title is required.")
        if values["duration_minutes"] <= 0:
            add_error("duration_minutes", "Meeting duration must be greater than zero.")
        if values["minimum_attendance"] < 1:
            add_error("minimum_attendance", "Minimum attendance must be at least one.")
        if values["minimum_attendance"] > group_size:
            add_error("minimum_attendance", "Minimum attendance cannot exceed the group size.")
        for field, label in (("earliest_time", "earliest"), ("latest_time", "latest")):
            if not values[field]:
                continue
            try:
                values[field] = normalize_time_text(values[field])
                parse_time(values[field])
            except ValueError:
                add_error(field, f"Please enter a valid {label} allowed time.")
        if (
            values["earliest_time"]
            and values["latest_time"]
            and "earliest_time" not in field_errors
            and "latest_time" not in field_errors
            and parse_time(values["latest_time"]) <= parse_time(values["earliest_time"])
        ):
            add_error("latest_time", "Latest allowed time must be later than earliest allowed time.")
        return values, errors, field_errors

    def calculate_matches(group, values, exclude_plan_id=None, sort="people"):
        member_ids = plan_member_ids(values, group)
        values["_calendar_warnings"] = ensure_group_calendars_fresh(
            group, "scheduling", values["start_date"], values["end_date"], member_ids=member_ids
        )
        availability_records = list(
            require_database().availability.find({"user_id": {"$in": member_ids}})
        )
        member_documents = list(
            require_database().users.find({"_id": {"$in": member_ids}}, {"linked_account_id": 1, "account_id": 1, "is_demo": 1, "is_managed": 1})
        )
        account_by_member = {
            str(member["_id"]): member_account_id(member)
            for member in member_documents
        }
        busy_intervals_by_member = calendar_busy_by_member(member_documents)
        account_ids = [account_id for account_id in account_by_member.values() if account_id]
        # Treat existing RSVP-aware Group Planner events like calendar busy time.
        # Pending events are included conservatively; Not Attending is excluded.
        if account_ids:
            account_member_documents = list(
                require_database().users.find(
                    {"$or": [{"linked_account_id": {"$in": account_ids}}, {"account_id": {"$in": account_ids}}],
                     "is_demo": {"$ne": True}, "is_managed": {"$ne": True}},
                    {"_id": 1, "linked_account_id": 1, "account_id": 1},
                )
            )
            member_ids_by_account = {}
            for document in account_member_documents:
                linked = member_account_id(document)
                if linked:
                    member_ids_by_account.setdefault(linked, []).append(document["_id"])
            all_account_member_ids = [
                member_id for ids in member_ids_by_account.values() for member_id in ids
            ]
            committed_query = {"member_ids": {"$in": all_account_member_ids}}
            # Practice plans never make a real person look busy in a real group.
            committed_group_ids = [
                item["_id"] for item in require_database().groups.find(
                    committed_query if group.get("is_demo") else real_groups_only(committed_query), {"_id": 1}
                )
            ]
            for scheduled_plan in require_database().plans.find({
                "group_id": {"$in": committed_group_ids},
                "status": "scheduled",
                **({"_id": {"$ne": exclude_plan_id}} if exclude_plan_id else {}),
            }):
                scheduled_group = require_database().groups.find_one(
                    {"_id": scheduled_plan["group_id"]}, {"member_ids": 1}
                ) or {}
                scheduled_member_ids = plan_member_ids(scheduled_plan, scheduled_group)
                for account_id, account_member_ids in member_ids_by_account.items():
                    scheduled_member_id = next(
                        (member_id for member_id in scheduled_member_ids if member_id in account_member_ids),
                        None,
                    )
                    if not scheduled_member_id:
                        continue
                    interval = effective_plan_interval(scheduled_plan, scheduled_member_id)
                    if interval:
                        local_zone = ZoneInfo(app.config["APP_TIMEZONE"])
                        busy_start = interval["start"].replace(tzinfo=local_zone).astimezone(timezone.utc)
                        busy_end = interval["end"].replace(tzinfo=local_zone).astimezone(timezone.utc)
                        for target_member_id in account_by_member:
                            if account_by_member[target_member_id] == account_id:
                                busy_intervals_by_member.setdefault(target_member_id, []).append({
                                    "start": busy_start,
                                    "end": busy_end,
                                })
        search = dict(
            member_ids=member_ids,
            availability_records=availability_records,
            start_date=values["start_date"],
            end_date=values["end_date"],
            duration_minutes=values["duration_minutes"],
            earliest_time=values.get("earliest_time"),
            latest_time=values.get("latest_time"),
            minimum_attendance=values["minimum_attendance"],
            max_results=10,
            busy_intervals_by_member=busy_intervals_by_member,
            timezone_name=app.config["APP_TIMEZONE"],
            sort=sort,
        )
        matches = find_matching_times(**search)
        diagnostic = None
        if not matches or not matches[0]["is_exact"]:
            best = matches or (find_matching_times(**{**search, "minimum_attendance": 1, "max_results": 1}) if member_ids else [])
            diagnostic = {
                "reason": "no_availability", "requested_attendance": values["minimum_attendance"],
                "total_members": len(member_ids), "maximum_attendance": 0,
            }
            if best:
                candidate = best[0]
                if candidate["is_exact"]:
                    diagnostic.update(reason="attendance_unmet", maximum_attendance=candidate["attendance_count"])
                else:
                    diagnostic.update(reason="duration_unmet",
                                      best_shorter_minutes=candidate["available_duration_minutes"],
                                      shorter_attendance=candidate["attendance_count"])
        values["_match_diagnostic"] = diagnostic
        return matches

    def match_metadata(matches):
        return {
            "matches": matches,
            "match_type": (
                "exact" if matches and matches[0].get("is_exact")
                else "alternative" if matches
                else "none"
            ),
            "matches_generated_at": utc_now(),
        }

    def refresh_plan_matches(plan, group):
        matches = calculate_matches(group, plan, exclude_plan_id=plan["_id"])
        metadata = match_metadata(matches)
        metadata["match_diagnostic"] = plan.pop("_match_diagnostic", None)
        metadata["calendar_warnings"] = plan.pop("_calendar_warnings", [])
        require_database().plans.update_one(
            {"_id": plan["_id"]}, {"$set": metadata}
        )
        plan.update(metadata)
        return matches

    def has_confirmed_schedule(plan):
        return bool(
            plan.get("status") == "scheduled"
            and plan.get("scheduled_start")
            and plan.get("scheduled_end")
        )

    def as_datetime(value):
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(value)
            except ValueError:
                return None
        return value if isinstance(value, datetime) else None

    def is_upcoming_schedule(plan):
        if not has_confirmed_schedule(plan):
            return False
        scheduled_end = as_datetime(plan.get("scheduled_end"))
        if not scheduled_end:
            return False
        now = utc_now()
        if scheduled_end.tzinfo is None:
            # PyMongo returns BSON datetimes as naive UTC values by default.
            # Normalize them before comparing with the app's aware UTC clock.
            scheduled_end = scheduled_end.replace(tzinfo=timezone.utc)
        else:
            scheduled_end = scheduled_end.astimezone(timezone.utc)
        return scheduled_end >= now

    def plan_member_ids(plan, group):
        invited = plan.get("invited_member_ids")
        # Scheduling retains the saved invitation snapshot. Current group access
        # is enforced independently by route and notification authorization.
        return invited if invited is not None else group.get("member_ids", [])

    def get_user_plan_conflicts(plan, member_id):
        """Return authorized, RSVP-aware conflicts for one member on a plan."""
        current_interval = effective_plan_interval(plan, member_id)
        if not current_interval:
            return []
        db = require_database()
        member = db.users.find_one({"_id": member_id})
        if not member:
            return []
        account_id = member_account_id(member)
        if not account_id and not auth_bypass():
            return []
        account_members = list(
            db.users.find(
                {"$or": [{"linked_account_id": account_id}, {"account_id": account_id}],
                 "is_demo": {"$ne": True}, "is_managed": {"$ne": True}},
                {"_id": 1},
            )
        ) if account_id else []
        account_member_ids = [item["_id"] for item in account_members]
        group_query = {"member_ids": {"$in": account_member_ids}}
        plan_group = db.groups.find_one({"_id": plan.get("group_id")}, {"is_demo": 1}) or {}
        if not plan_group.get("is_demo"):
            group_query = real_groups_only(group_query)
        if not auth_bypass():
            group_query = {
                "$and": [
                    group_query,
                    {"$or": [{"owner_account_id": account_id}, {"account_ids": account_id}]},
                ]
            }
        group_ids = [group["_id"] for group in db.groups.find(group_query, {"_id": 1})]
        conflicts = []
        for other in db.plans.find({
            "_id": {"$ne": plan["_id"]},
            "group_id": {"$in": group_ids},
            "status": "scheduled",
        }):
            other_group = db.groups.find_one({"_id": other["group_id"]}, {"member_ids": 1}) or {}
            other_member_id = next(
                (candidate for candidate in plan_member_ids(other, other_group) if candidate in account_member_ids),
                None,
            )
            if not other_member_id:
                continue
            other_interval = effective_plan_interval(other, other_member_id)
            if not other_interval or not intervals_overlap(
                current_interval["start"], current_interval["end"],
                other_interval["start"], other_interval["end"],
            ):
                continue
            conflicts.append({
                "plan": other,
                "interval": other_interval,
                "overlap_start": max(current_interval["start"], other_interval["start"]),
                "overlap_end": min(current_interval["end"], other_interval["end"]),
            })
        conflicts.sort(key=lambda item: item["interval"]["start"])
        return conflicts

    def plan_members(plan, group, members_by_id):
        return [
            members_by_id[member_id]
            for member_id in plan_member_ids(plan, group)
            if member_id in members_by_id
        ]

    def event_time_options(plan, increment_minutes=5):
        start = as_datetime(plan.get("scheduled_start"))
        end = as_datetime(plan.get("scheduled_end"))
        if not start or not end or end <= start:
            return []
        options = []
        current = start + timedelta(minutes=increment_minutes)
        while current < end:
            options.append(current.strftime("%H:%M"))
            current += timedelta(minutes=increment_minutes)
        return options

    def rsvp_time_defaults(plan):
        start = as_datetime(plan.get("scheduled_start"))
        end = as_datetime(plan.get("scheduled_end"))
        if not start or not end or end - start <= timedelta(minutes=10):
            return {"arrival": "", "departure": ""}
        return {
            "arrival": (start + timedelta(minutes=5)).strftime("%H:%M"),
            "departure": (end - timedelta(minutes=5)).strftime("%H:%M"),
        }

    def datetime_sort_value(value):
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value)
            except ValueError:
                return 0
        if not isinstance(value, datetime):
            return 0
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.timestamp()

    def rsvp_summary(plan, members):
        responses = plan.get("rsvps", {})
        counts = {
            "attending": 0,
            "arriving_late": 0,
            "leaving_early": 0,
            "arriving_late_leaving_early": 0,
            "not_attending": 0,
            "pending": 0,
            "no_response": 0,
        }
        rows = []
        for member in members:
            response = responses.get(str(member["_id"]), {})
            status = response.get("status", "pending")
            # Read legacy top-level partial statuses as the new Attending +
            # modifier shape so existing saved RSVP documents stay usable.
            arriving_late = response.get("arriving_late", False) or status in {
                "arriving_late", "arriving_late_leaving_early"
            }
            leaving_early = response.get("leaving_early", False) or status in {
                "leaving_early", "arriving_late_leaving_early"
            }
            if status in {"arriving_late", "leaving_early", "arriving_late_leaving_early"}:
                status = "attending"
            if status == "no_response":
                status = "pending"
            if status not in {"attending", "not_attending", "pending"}:
                status = "pending"
            counts[status] += 1
            if status == "attending" and arriving_late and leaving_early:
                counts["arriving_late_leaving_early"] += 1
            elif status == "attending" and arriving_late:
                counts["arriving_late"] += 1
            elif status == "attending" and leaving_early:
                counts["leaving_early"] += 1
            rows.append({
                "member": member,
                "status": status,
                "arriving_late": bool(arriving_late and status == "attending"),
                "leaving_early": bool(leaving_early and status == "attending"),
                "arrival_time": response.get("arrival_time") or (
                    response.get("time") if arriving_late else None
                ),
                "departure_time": response.get("departure_time") or (
                    response.get("time") if leaving_early else None
                ),
            })
        counts["overall_attending"] = counts["attending"]
        counts["pending"] = counts["pending"] + counts["no_response"]
        return {"counts": counts, "rows": rows}

    def clear_scheduled_fields():
        return {
            "scheduled_start": "",
            "scheduled_end": "",
            "scheduled_available_member_ids": "",
            "scheduled_attendance_count": "",
            "scheduled_total_members": "",
            "scheduled_is_shorter": "",
            "scheduled_available_duration_minutes": "",
            "rsvps": "",
        }

    @app.template_filter("time12")
    def time12(value):
        if not value:
            return "—"
        if value == "24:00":
            return "12:00 AM"
        try:
            return datetime.strptime(value, "%H:%M").strftime("%I:%M %p").lstrip("0")
        except ValueError:
            return value

    @app.template_filter("time_input")
    def time_input(value):
        try:
            return datetime.strptime(value, "%H:%M").strftime("%I:%M %p")
        except (TypeError, ValueError):
            return "09:00 AM"

    @app.template_filter("time_parts")
    def time_parts(value):
        """Convert a normalized time into values for the 12-hour editor."""
        try:
            hour_24, minute = map(int, str(value).split(":"))
            if not 0 <= hour_24 <= 23 or minute not in range(60):
                raise ValueError
        except (TypeError, ValueError):
            hour_24, minute = 9, 0
        return {
            "hour": hour_24 % 12 or 12,
            "minute": f"{minute:02d}",
            "period": "PM" if hour_24 >= 12 else "AM",
        }

    @app.template_filter("time_minutes")
    def time_minutes(value):
        try:
            return parse_time(value)
        except ValueError:
            return 0

    @app.template_filter("duration_label")
    def duration_label(minutes):
        minutes = int(minutes or 0)
        hours, remaining = divmod(minutes, 60)
        parts = []
        if hours:
            parts.append(f"{hours} hr")
        if remaining or not parts:
            parts.append(f"{remaining} min")
        return " ".join(parts)

    @app.template_filter("event_duration")
    def event_duration(plan):
        start = as_datetime(plan.get("scheduled_start"))
        end = as_datetime(plan.get("scheduled_end"))
        if not start or not end or end <= start:
            return "—"
        minutes = int((end - start).total_seconds() // 60)
        if minutes % 60 == 0:
            hours = minutes // 60
            return f"{hours} hour" if hours == 1 else f"{hours} hours"
        return duration_label(minutes)

    @app.template_filter("date_long")
    def date_long(value):
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.strftime("%A, %B %-d, %Y") if os.name != "nt" else value.strftime("%A, %B %#d, %Y")

    @app.template_filter("datetime_time12")
    def datetime_time12(value):
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.strftime("%I:%M %p").lstrip("0")

    @app.template_filter("date_short")
    def date_short(value):
        if not value:
            return "—"
        if isinstance(value, str):
            value = datetime.fromisoformat(value)
        return value.strftime("%a, %b %d").replace(" 0", " ")

    @app.template_filter("plan_date")
    def plan_date(value):
        if not value:
            return "—"
        return datetime.strptime(value, "%Y-%m-%d").strftime("%b %d").replace(" 0", " ")

    @app.get("/")
    def index():
        if auth_bypass():
            return dashboard()
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        return render_template("landing.html")

    LEGAL_UPDATED = "November 30, 2026"

    @app.get("/privacy")
    def privacy():
        # The developer address is never shown; questions go through the feedback form.
        return render_template("privacy.html", legal_updated=LEGAL_UPDATED)

    @app.get("/terms")
    def terms():
        return render_template("terms.html", legal_updated=LEGAL_UPDATED)

    def safe_next_url(value):
        parsed = urlsplit(value or "")
        if parsed.scheme or parsed.netloc or not parsed.path.startswith("/"):
            return None
        return value

    def calendar_cipher():
        key = base64.urlsafe_b64encode(
            hashlib.sha256(app.config["SECRET_KEY"].encode("utf-8")).digest()
        )
        return Fernet(key)

    def encrypt_calendar_secret(value):
        return calendar_cipher().encrypt(json.dumps(value).encode("utf-8")).decode("ascii")

    def decrypt_calendar_secret(value):
        try:
            return json.loads(calendar_cipher().decrypt(value.encode("ascii")).decode("utf-8"))
        except (InvalidToken, ValueError, TypeError, json.JSONDecodeError):
            raise ValueError("Saved calendar credentials are no longer available.")

    def calendar_window(start_date=None, end_date=None):
        zone = ZoneInfo(app.config["APP_TIMEZONE"])
        if start_date and end_date:
            start_day, end_day = parse_date(start_date), parse_date(end_date)
        else:
            start_day = utc_now().astimezone(zone).date()
            end_day = start_day + timedelta(days=29)
        start = datetime.combine(start_day, datetime.min.time(), zone).astimezone(timezone.utc)
        end = datetime.combine(end_day + timedelta(days=1), datetime.min.time(), zone).astimezone(timezone.utc)
        return start, end

    def cache_covers(connection, start, end):
        cached_start = aware_utc(as_datetime(connection.get("cache_start")))
        cached_end = aware_utc(as_datetime(connection.get("cache_end")))
        return bool(connection.get("last_synced_at") and cached_start and cached_end
                    and cached_start <= start and cached_end >= end)

    def refresh_google_access(secret, connection):
        refresh = requests.post(
            "https://oauth2.googleapis.com/token",
            data={
                "client_id": app.config["GOOGLE_CLIENT_ID"],
                "client_secret": app.config["GOOGLE_CLIENT_SECRET"],
                "refresh_token": secret["refresh_token"],
                "grant_type": "refresh_token",
            }, timeout=(3.05, 15),
        )
        refresh.raise_for_status()
        token = refresh.json().get("access_token")
        if not token:
            raise ValueError("Google Calendar authorization needs to be reconnected.")
        secret["access_token"] = token
        require_database().calendar_connections.update_one(
            {"_id": connection["_id"]},
            {"$set": {"secret_ciphertext": encrypt_calendar_secret(secret)}},
        )
        return token

    def google_calendar_list(connection, secret):
        calendars = []
        page_token = None
        for _ in range(20):
            params = {"maxResults": 250, "minAccessRole": "freeBusyReader"}
            if page_token:
                params["pageToken"] = page_token
            response = requests.get(
                "https://www.googleapis.com/calendar/v3/users/me/calendarList",
                headers={"Authorization": f"Bearer {secret['access_token']}"},
                params=params, timeout=(3.05, 15),
            )
            if response.status_code == 401 and secret.get("refresh_token"):
                refresh_google_access(secret, connection)
                response = requests.get(
                    "https://www.googleapis.com/calendar/v3/users/me/calendarList",
                    headers={"Authorization": f"Bearer {secret['access_token']}"},
                    params=params, timeout=(3.05, 15),
                )
            response.raise_for_status()
            payload = response.json()
            calendars.extend({"id": item["id"], "name": item.get("summaryOverride") or item.get("summary") or "Google Calendar", "primary": bool(item.get("primary"))}
                             for item in payload.get("items", []) if item.get("id"))
            page_token = payload.get("nextPageToken")
            if not page_token:
                return calendars
        raise ValueError("Google returned too many calendar list pages.")

    def sync_calendar_connection(connection, start=None, end=None, selected_calendars=None):
        db = require_database()
        start, end = (start, end) if start and end else calendar_window()
        try:
            secret = decrypt_calendar_secret(connection["secret_ciphertext"])
            if connection["provider"] == "ical":
                intervals = parse_ical_busy_intervals(
                    fetch_calendar_url(secret["url"]),
                    start=start, end=end,
                    default_timezone=ZoneInfo(app.config["APP_TIMEZONE"]),
                )
            elif connection["provider"] == "google":
                token = secret.get("access_token")
                if not token:
                    raise ValueError("Google Calendar authorization needs to be reconnected.")
                selected = selected_calendars or secret.get("selected_calendars") or [{"id": "primary", "name": "Primary calendar"}]
                if not selected:
                    raise ValueError("Select at least one Google calendar.")
                sources = [[] for _ in selected]
                chunk_start = start
                while chunk_start < end:
                    chunk_end = min(chunk_start + timedelta(days=GOOGLE_FREEBUSY_CHUNK_DAYS), end)
                    for offset in range(0, len(selected), 50):
                        batch = selected[offset:offset + 50]
                        payload = {
                            "timeMin": chunk_start.isoformat(), "timeMax": chunk_end.isoformat(),
                            "timeZone": app.config["APP_TIMEZONE"],
                            "items": [{"id": item["id"]} for item in batch],
                        }
                        response = requests.post(
                            "https://www.googleapis.com/calendar/v3/freeBusy",
                            headers={"Authorization": f"Bearer {token}"}, json=payload,
                            timeout=(3.05, 15),
                        )
                        if response.status_code == 401 and secret.get("refresh_token"):
                            token = refresh_google_access(secret, connection)
                            response = requests.post(
                                "https://www.googleapis.com/calendar/v3/freeBusy",
                                headers={"Authorization": f"Bearer {token}"}, json=payload,
                                timeout=(3.05, 15),
                            )
                        response.raise_for_status()
                        calendar_results = response.json().get("calendars", {})
                        for index, calendar in enumerate(batch, start=offset):
                            result = calendar_results.get(calendar["id"])
                            if not result or result.get("errors"):
                                raise ValueError("A selected Google calendar could not provide availability.")
                            sources[index].extend(normalized_interval(item["start"], item["end"])
                                                  for item in result.get("busy", []))
                    chunk_start = chunk_end
                sources = [merge_calendar_intervals(items) for items in sources]
                intervals = merge_calendar_intervals([item for items in sources for item in items])
                secret["selected_calendars"] = selected
            else:
                raise ValueError("Unsupported calendar provider.")
            update = {
                "busy_intervals": intervals,
                "cache_start": start, "cache_end": end,
                "last_synced_at": utc_now(),
                "sync_status": "connected", "sync_error": None,
            }
            if connection["provider"] == "google":
                update["busy_sources"] = [{"busy_intervals": items} for items in sources]
                update["secret_ciphertext"] = encrypt_calendar_secret(secret)
            db.calendar_connections.update_one(
                {"_id": connection["_id"]},
                {"$set": update, "$unset": {"next_sync_attempt_at": ""}},
            )
            return True
        except Exception as exc:
            if connection.get("provider") == "ical":
                category, status, user_message = ical_failure_details(exc)
            else:
                category = type(exc).__name__
                status = getattr(getattr(exc, "response", None), "status_code", None)
                user_message = "Calendar could not be synced."
            app.logger.warning(
                "Calendar sync failed: provider=%s category=%s status=%s",
                connection.get("provider"), category, status,
            )
            failure_update = {"sync_status": "error", "sync_error": user_message}
            if connection.get("provider") == "ical" and category == "rate_limited":
                failure_update["next_sync_attempt_at"] = utc_now() + timedelta(minutes=15)
            failure_change = {"$set": failure_update}
            if "next_sync_attempt_at" not in failure_update:
                failure_change["$unset"] = {"next_sync_attempt_at": ""}
            db.calendar_connections.update_one(
                {"_id": connection["_id"]},
                failure_change,
            )
            return False

    def ensure_calendar_fresh(account_id, mode="view", force=False, start=None, end=None):
        """Refresh every connection; never treat an uncovered range as free."""
        if not account_id:
            return []
        db = require_database()
        start, end = (start, end) if start and end else calendar_window()
        warnings = []
        threshold = timedelta(seconds=CALENDAR_FRESHNESS_SECONDS.get(
            mode, CALENDAR_FRESHNESS_SECONDS["view"]
        ))
        for connection in db.calendar_connections.find({
            "account_id": account_id, "provider": {"$in": ["ical", "google"]},
        }):
            covered = cache_covers(connection, start, end)
            last_synced = aware_utc(as_datetime(connection.get("last_synced_at")))
            if (not force and covered and last_synced and
                    utc_now() - last_synced <= threshold and
                    connection.get("sync_status") == "connected"):
                continue
            retry_at = aware_utc(as_datetime(connection.get("next_sync_attempt_at")))
            if not force and retry_at and utc_now() < retry_at:
                if mode == "scheduling" and not covered:
                    raise CalendarUnavailableError(
                        "A connected calendar could not sync for these dates. Sync or disconnect it before scheduling."
                    )
                warnings.append("A connected calendar could not refresh; using its last successful busy times.")
                continue
            lease = db.calendar_connections.update_one(
                {"_id": connection["_id"], "$or": [
                    {"sync_in_progress": {"$ne": True}},
                    {"sync_started_at": {"$exists": False}},
                    {"sync_started_at": {"$lt": utc_now() - timedelta(minutes=2)}},
                ]},
                {"$set": {"sync_in_progress": True, "sync_started_at": utc_now()}},
            )
            synced = False
            if lease.modified_count:
                try:
                    synced = sync_calendar_connection(connection, start, end)
                finally:
                    db.calendar_connections.update_one(
                        {"_id": connection["_id"]},
                        {"$unset": {"sync_in_progress": "", "sync_started_at": ""}},
                    )
            if not synced:
                if mode == "scheduling" and not covered:
                    raise CalendarUnavailableError(
                        "A connected calendar could not sync for these dates. Sync or disconnect it before scheduling."
                    )
                warnings.append("A connected calendar could not refresh; using its last successful busy times.")
        return warnings

    def ensure_group_calendars_fresh(group, mode="view", start_date=None, end_date=None, member_ids=None):
        db = require_database()
        start, end = calendar_window(start_date, end_date)
        warnings = []
        seen_accounts = set()
        for member in db.users.find(
            {"_id": {"$in": member_ids if member_ids is not None else group.get("member_ids", [])}},
            {"linked_account_id": 1},
        ):
            account_id = member.get("linked_account_id")
            if account_id and account_id not in seen_accounts:
                seen_accounts.add(account_id)
                warnings.extend(ensure_calendar_fresh(account_id, mode, start=start, end=end))
        return list(dict.fromkeys(warnings))

    def available_google_username(profile, db):
        # Use the email local-part as a starting suggestion.  The provider's
        # display name is not an identity and must not silently become a
        # Group Planner username.
        raw_name = str(profile.get("email", "")).split("@", 1)[0]
        base = re.sub(r"[^A-Za-z0-9_-]+", "-", raw_name).strip("-_")[:40]
        if not base or not base[0].isalnum():
            base = "user"
        if len(base) < 3:
            base = f"{base}-user"[:40]
        candidate = base
        suffix = 2
        while db.accounts.find_one({"normalized_username": candidate.casefold()}):
            suffix_text = f"-{suffix}"
            candidate = f"{base[:40 - len(suffix_text)]}{suffix_text}"
            suffix += 1
        return candidate

    def google_claims(profile):
        """Return the minimal validated Google identity used by this app."""
        if not isinstance(profile, dict):
            return None
        issuer = profile.get("iss")
        if issuer and issuer not in {"https://accounts.google.com", "accounts.google.com"}:
            return None
        subject = str(profile.get("sub", "")).strip()
        email = str(profile.get("email", "")).strip().casefold()
        if not subject or not email or profile.get("email_verified") is not True:
            return None
        return {
            "sub": subject,
            "email": email,
            "email_verified": True,
            "name": str(profile.get("name", "")).strip(),
        }

    def google_claims_match_client(profile):
        audience = profile.get("aud") if isinstance(profile, dict) else None
        if audience and app.config["GOOGLE_CLIENT_ID"]:
            audiences = audience if isinstance(audience, list) else [audience]
            if app.config["GOOGLE_CLIENT_ID"] not in audiences:
                return False
        return True

    def google_state(flow, account_id=None):
        state = secrets.token_urlsafe(32)
        require_database().google_oauth_states.insert_one({
            "state_hash": hashlib.sha256(state.encode()).hexdigest(),
            "flow": flow,
            "account_id": account_id,
            "created_at": utc_now(),
            "expires_at": utc_now() + timedelta(minutes=10),
        })
        session["google_oauth_state"] = state
        return state

    def pop_google_state(state):
        if not state:
            return None
        db = require_database()
        state_hash = hashlib.sha256(state.encode()).hexdigest()
        record = db.google_oauth_states.find_one_and_delete({"state_hash": state_hash})
        expires_at = record.get("expires_at") if record else None
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if not record or (expires_at and expires_at < utc_now()):
            return None
        return record

    def account_email_conflict(db, claims, exclude_id=None):
        query = {"$or": [
            {"google_sub": claims["sub"]},
            {"google_email": claims["email"]},
            {"email": claims["email"]},
            {"normalized_email": claims["email"]},
            {"email_normalized": claims["email"]},
        ]}
        if exclude_id is not None:
            query = {"$and": [query, {"_id": {"$ne": exclude_id}}]}
        return db.accounts.find_one(query)

    def link_google_identity(db, account_id, claims, proof_version, *, verified_mfa=False):
        conflict = account_email_conflict(db, claims, exclude_id=account_id)
        if conflict:
            return False
        account = db.accounts.find_one({"_id": account_id})
        if not account:
            return False
        if account.get("auth_version") != proof_version:
            return False
        existing_sub = account.get("google_sub")
        if existing_sub and existing_sub != claims["sub"]:
            return False
        account_email = normalize_email(account.get("email"))
        verified_fields = {
            "google_sub": claims["sub"],
            "google_email": claims["email"],
            "google_email_verified": True,
            "google_name": claims["name"],
            "updated_at": utc_now(),
        }
        if account_email == claims["email"]:
            verified_fields.update({"email_verified": True, "email_verified_at": utc_now()})
        update = {"$set": verified_fields, "$addToSet": {"auth_methods": "google"}}
        if existing_sub != claims["sub"]:
            update["$inc"] = {"auth_version": 1}
        return commit_security_change(account,
            {"_id": account_id, "auth_version": proof_version, "$or": [
                {"google_sub": {"$exists": False}},
                {"google_sub": None},
                {"google_sub": claims["sub"]},
            ]},
            update, "google_connected", trusted_mfa=verified_mfa,
        )

    def retain_changed_session(account):
        session["auth_version"] = account.get("auth_version", 0)
        session["csrf_token"] = secrets.token_urlsafe(32)
        if mfa.enabled(account):
            session["mfa_verified_epoch"] = account["mfa"]["epoch"]
            session["mfa_verified_at"] = time.time()
        else:
            session.pop("mfa_verified_epoch", None)
            session.pop("mfa_verified_at", None)

    def mfa_recent(account):
        proved_at = session.get("mfa_verified_at")
        return not mfa.enabled(account) or (session.get("mfa_verified_epoch") == account["mfa"]["epoch"] and isinstance(proved_at, (int, float)) and 0 <= time.time() - proved_at <= 300)

    def mfa_attempt(account_id):
        now = utc_now()
        bucket = int(time.time()) // 900
        key = hashlib.sha256(f"mfa:{account_id}:{bucket}".encode()).hexdigest()
        result = require_database().security_rate_limits.find_one_and_update({"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"expires_at": now + timedelta(minutes=30)}}, upsert=True, return_document=ReturnDocument.AFTER)
        if result["count"] > 20:
            abort(429)

    def factor_proof(account, value=None):
        if mfa.enabled(account):
            mfa_attempt(account["_id"])
        return mfa.proof(app, account, request.form.get("mfa_code", "") if value is None else value)

    def commit_security_change(account, query, update, event, *, prepared_proof=None, trusted_mfa=False):
        if trusted_mfa:
            proof_query, effect = ({"mfa.epoch": account["mfa"]["epoch"]}, {}) if mfa.enabled(account) else ({"mfa.enabled": {"$ne": True}}, {})
        else:
            proof_query, effect = factor_proof(account) if prepared_proof is None else prepared_proof
        return security_alerts.commit_change(app, require_database(), account, {"$and": [query, proof_query]}, mfa.merge_proof_update(update, effect), event)

    @app.errorhandler(mfa.MFAError)
    def invalid_factor(_error):
        flash("That verification code is invalid or already used. Try a new authenticator code or a saved recovery code.", "error")
        if request.endpoint == "reset_password":
            return redirect(url_for("reset_password", token=request.view_args["token"]))
        if request.endpoint == "mfa_enable":
            return redirect(url_for("mfa_setup"))
        if request.endpoint == "delete_account":
            return redirect(url_for("delete_account"))
        return redirect(url_for("account"))

    def account_change_proved(account):
        if account.get("password_hash"):
            return check_password_hash(account["password_hash"], request.form.get("current_password", ""))
        return bool(account.get("google_sub") and recently_authenticated())

    def account_proof_error(account):
        message = "Confirm your current password before changing sign-in settings." if account.get("password_hash") else "Sign out and sign in with Google again before changing sign-in settings."
        flash(message, "error")
        return redirect(url_for("account"))

    def create_pending_google_link(db, claims, account_id):
        token = secrets.token_urlsafe(32)
        db.google_link_states.insert_one({
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "account_id": account_id,
            "claims": claims,
            "created_at": utc_now(),
            "expires_at": utc_now() + timedelta(minutes=10),
        })
        session["pending_google_link_token"] = token

    def pending_google_link(db):
        token = session.get("pending_google_link_token")
        if not token:
            return None
        record = db.google_link_states.find_one({
            "token_hash": hashlib.sha256(token.encode()).hexdigest()
        })
        expires_at = record.get("expires_at") if record else None
        if expires_at and expires_at.tzinfo is None:
            expires_at = expires_at.replace(tzinfo=timezone.utc)
        if not record or (expires_at and expires_at < utc_now()):
            session.pop("pending_google_link_token", None)
            if record:
                db.google_link_states.delete_one({"_id": record["_id"]})
            return None
        return record

    def finish_pending_google_link(db, account, *, verified_mfa=False):
        record = pending_google_link(db)
        if not record:
            return False
        if record["account_id"] != account["_id"]:
            return None
        linked = link_google_identity(db, account["_id"], record["claims"], account.get("auth_version"), verified_mfa=verified_mfa)
        if linked:
            db.google_link_states.delete_one({"_id": record["_id"]})
            session.pop("pending_google_link_token", None)
        return linked

    def normalize_email(value):
        return str(value or "").strip().casefold()

    def username_error(value):
        username = str(value or "").strip()
        if not USERNAME_PATTERN.fullmatch(username):
            return "Username must be 3–40 characters and use only letters, numbers, underscores, or hyphens."
        if username.casefold() in {"admin", "administrator", "root", "system", "support"}:
            return "That username is reserved."
        return None

    def username_changes_this_month(account):
        now = utc_now()
        return sum(
            1 for timestamp in account.get("username_change_history", [])
            if isinstance(timestamp, datetime)
            and timestamp.year == now.year
            and timestamp.month == now.month
        )

    def username_change_remaining(account):
        return max(0, 3 - username_changes_this_month(account))

    def valid_email(value):
        return bool(re.fullmatch(r"[^\s@]+@[^\s@]+\.[^\s@]+", value or ""))

    def issue_account_token(db, user_id, purpose, email):
        token = secrets.token_urlsafe(32)
        account = db.accounts.find_one({"_id": user_id}) or {}
        db.account_tokens.insert_one({
            "user_id": user_id,
            "email": email,
            "purpose": purpose,
            "auth_version": account.get("auth_version", 0),
            "token_hash": hashlib.sha256(token.encode()).hexdigest(),
            "created_at": utc_now(),
            "expires_at": utc_now() + timedelta(hours=24 if purpose == "verify_email" else 1),
        })
        return token

    def consume_account_token(db, token, purpose, *, consume=False):
        token_hash = hashlib.sha256(str(token).encode()).hexdigest()
        operation = db.account_tokens.find_one_and_delete if consume else db.account_tokens.find_one
        return operation({"token_hash": token_hash, "purpose": purpose, "expires_at": {"$gt": utc_now()}})

    def email_rate_limited(db, key, seconds=60):
        now = utc_now()
        record = db.email_rate_limits.find_one({"key": key})
        if record:
            last_sent = record.get("last_sent_at")
            if last_sent and last_sent.tzinfo is None:
                last_sent = last_sent.replace(tzinfo=timezone.utc)
            if last_sent and now - last_sent < timedelta(seconds=seconds):
                return True
        db.email_rate_limits.update_one(
            {"key": key},
            {"$set": {"last_sent_at": now}},
            upsert=True,
        )
        return False

    def send_verification_for_account(db, account):
        email = normalize_email(account.get("email") or account.get("google_email"))
        if not email or account.get("email_verified") is True or email_rate_limited(db, f"verify:{account['_id']}"):
            return False
        db.account_tokens.delete_many({"user_id": account["_id"], "purpose": "verify_email"})
        token = issue_account_token(db, account["_id"], "verify_email", email)
        return send_verification_email(app, recipient=email, token=token)

    static_versions = {}

    @app.url_defaults
    def version_static_files(endpoint, values):
        """Add ?v=<content hash> to static URLs so browsers can cache them for a year safely."""
        filename = values.get("filename")
        if endpoint != "static" or not filename or "v" in values:
            return
        if filename not in static_versions:
            path = safe_join(app.static_folder, filename)
            try:
                with open(path, "rb") as handle:
                    static_versions[filename] = hashlib.sha256(handle.read()).hexdigest()[:12]
            except (OSError, TypeError):
                static_versions[filename] = ""
        if static_versions[filename]:
            values["v"] = static_versions[filename]

    SIGNUP_SOURCE = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")

    @app.before_request
    def remember_signup_source():
        """Remember a link's ?ref=label until sign-up so we can see which links brought people.

        Only a short lowercase label is kept, in the session, first link wins, and it is
        never shown on a page or written to logs.
        """
        if (request.method != "GET" or request.endpoint in {None, "static"}
                or current_user.is_authenticated or session.get("signup_ref")):
            return None
        label = request.args.get("ref", "").strip().casefold()
        if SIGNUP_SOURCE.fullmatch(label):
            session["signup_ref"] = label
        return None

    def signup_source_fields():
        label = session.get("signup_ref")
        return {"signup_source": label} if label else {}

    @app.before_request
    def enforce_legacy_password_setup():
        if request.endpoint == "static":
            return None  # Public files never need the account lookup.
        if (current_user.is_authenticated and legacy_password_setup_pending(current_user.document)
                and request.endpoint not in {"account", "change_password", "logout", "static", "privacy", "terms"}):
            return redirect(url_for("account"))
        return None

    @app.before_request
    def enforce_username_setup():
        if request.endpoint == "static" or not current_user.is_authenticated:
            return None
        username = str(getattr(current_user, "username", "") or "").strip()
        if username and not username_error(username):
            return None
        allowed = {"complete_username", "logout", "static", "google_callback", "privacy", "terms"}
        if request.endpoint not in allowed:
            return redirect(url_for("complete_username"))
        return None

    @app.route("/register", methods=["GET", "POST"])
    def register():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            email = normalize_email(request.form.get("email"))
            password = request.form.get("password", "")
            confirmation = request.form.get("confirm_password", "")
            errors = []
            if not username:
                errors.append("Username is required.")
            elif not USERNAME_PATTERN.fullmatch(username):
                errors.append(
                    "Username must be 3–40 characters and use only letters, numbers, underscores, or hyphens."
                )
            if email and not valid_email(email):
                errors.append("Enter a valid email address.")
            policy_error = password_error(password, username=username, email=email)
            if policy_error:
                errors.append(policy_error)
            if password != confirmation:
                errors.append("Passwords do not match.")
            db = require_database()
            if not errors and db.accounts.find_one({"normalized_username": username.casefold()}):
                errors.append("Username is already taken.")
            if not errors and email and db.accounts.find_one({"$or": [{"normalized_email": email}, {"email_normalized": email}]}):
                errors.append("That email is already in use.")
            if errors:
                for error in errors:
                    flash(error, "error")
                return render_template("register.html", username=username, email=email), 400
            now = utc_now()
            document = {
                "username": username,
                "normalized_username": username.casefold(),
                "password_hash": generate_password_hash(password),
                "auth_methods": ["password"],
                "must_change_password": False,
                "created_at": now,
                "updated_at": now,
                **signup_source_fields(),
            }
            if email:
                document.update({"email": email, "normalized_email": email, "email_normalized": email, "email_verified": False})
            try:
                result = db.accounts.insert_one(document)
                session.pop("signup_ref", None)
            except DuplicateKeyError:
                flash("Username is already taken.", "error")
                return render_template("register.html", username=username), 400
            document["_id"] = result.inserted_id
            login_user(Account(document))
            if email:
                send_verification_for_account(db, document)
            flash("Your account was created.", "success")
            return redirect(url_for("dashboard"))
        return render_template("register.html", username="", email="")

    @app.route("/login", methods=["GET", "POST"])
    def login():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        next_url = safe_next_url(request.values.get("next"))
        db = require_database()
        if request.method == "POST":
            username = request.form.get("username", "").strip()
            password = request.form.get("password", "")
            account = db.accounts.find_one(
                {"normalized_username": username.casefold()}
            )
            if not account or legacy_setup_expired(account) or (legacy_password_setup_pending(account) and retired_bootstrap_password(password)) or not account.get("password_hash") or not check_password_hash(
                account["password_hash"], password
            ):
                flash("Invalid username or password.", "error")
                return render_template(
                    "login.html", username=username, next_url=next_url,
                    pending_google_link=bool(pending_google_link(db)),
                ), 401
            if mfa.enabled(account):
                return begin_mfa_login(account, next_url, "password")
            link_result = finish_pending_google_link(db, account)
            if link_result is None:
                flash("Sign in with the account that owns the matching email to connect Google.", "error")
                return render_template(
                    "login.html", username=username, next_url=next_url,
                    pending_google_link=True,
                ), 403
            if link_result is False and session.get("pending_google_link_token"):
                flash("Google could not be connected to this account. Please try again.", "error")
                return render_template(
                    "login.html", username=username, next_url=next_url,
                    pending_google_link=True,
                ), 400
            if link_result:
                account = link_result
            login_user(Account(account))
            return redirect(next_url or (url_for("complete_username") if not account.get("username") else url_for("dashboard")))
        return render_template(
            "login.html", username="", next_url=next_url,
            pending_google_link=bool(pending_google_link(db)),
        )

    @app.post("/logout")
    @login_required
    def logout():
        revoke_session(require_database(), current_account_id())
        logout_user()
        session.pop("_flashes", None)
        session.pop("google_oauth_state", None)
        flash("You have been logged out.", "success")
        return redirect(url_for("index"))

    def opaque_hash(value):
        return hashlib.sha256(value.encode()).hexdigest() if isinstance(value, str) and value else None

    def begin_mfa_login(account, next_url, first_factor):
        db = require_database()
        old = opaque_hash(session.get("mfa_challenge_id"))
        if old:
            db.mfa_challenges.delete_one({"_id": old, "browser_hash": opaque_hash(session.get("mfa_browser_nonce"))})
        if current_user.is_authenticated:
            revoke_session(db, current_account_id())
        logout_user()
        session.pop("security_session_id", None)
        session.pop("mfa_verified_epoch", None)
        raw, browser = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        db.mfa_challenges.insert_one({"_id": opaque_hash(raw), "browser_hash": opaque_hash(browser), "account_id": account["_id"], "auth_version": account.get("auth_version"), "factor_epoch": account["mfa"]["epoch"], "first_factor": first_factor, "google_sub": account.get("google_sub") if first_factor == "google" else None, "pending_google_hash": opaque_hash(session.get("pending_google_link_token")) if first_factor == "password" else None, "next_url": safe_next_url(next_url), "attempts": 0, "expires_at": utc_now() + timedelta(minutes=5)})
        session["mfa_challenge_id"], session["mfa_browser_nonce"] = raw, browser
        session["csrf_token"] = secrets.token_urlsafe(32)
        return redirect(url_for("mfa_challenge"))

    def challenge_filter():
        return {"_id": opaque_hash(session.get("mfa_challenge_id")), "browser_hash": opaque_hash(session.get("mfa_browser_nonce")), "expires_at": {"$gt": utc_now()}, "attempts": {"$lt": 8}}

    @app.route("/auth/mfa", methods=["GET", "POST"])
    def mfa_challenge():
        db = require_database()
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        query = challenge_filter()
        if request.method == "POST":
            challenge = db.mfa_challenges.find_one_and_update(query, {"$inc": {"attempts": 1}}, return_document=ReturnDocument.AFTER)
        else:
            challenge = db.mfa_challenges.find_one(query)
        account = db.accounts.find_one({"_id": challenge["account_id"]}) if challenge else None
        valid = account and mfa.enabled(account) and account.get("auth_version") == challenge["auth_version"] and account["mfa"]["epoch"] == challenge["factor_epoch"]
        if valid and challenge["first_factor"] == "google":
            valid = account.get("google_sub") == challenge.get("google_sub")
        if not valid:
            flash("That sign-in attempt expired. Start sign-in again.", "error")
            return redirect(url_for("login"))
        if request.method == "POST":
            try:
                proof_query, effect = factor_proof(account)
            except mfa.MFAError:
                flash("That code is invalid or already used. Try a new code or a saved recovery code.", "error")
                return render_template("mfa_challenge.html"), 401
            claimed = db.mfa_challenges.find_one_and_delete({"_id": challenge["_id"], "browser_hash": challenge["browser_hash"], "expires_at": {"$gt": utc_now()}})
            if not claimed:
                return redirect(url_for("login"))
            account_query = {"$and": [{"_id": account["_id"], "auth_version": account.get("auth_version")}, proof_query]}
            if "$pull" in effect:
                updated = security_alerts.commit_change(app, db, account, account_query, effect, "mfa_recovery_used")
            else:
                updated = db.accounts.find_one_and_update(account_query, effect, return_document=ReturnDocument.AFTER)
            if not updated:
                flash("That sign-in attempt changed. Start sign-in again.", "error")
                return redirect(url_for("login"))
            if challenge["first_factor"] == "password":
                if opaque_hash(session.get("pending_google_link_token")) != challenge.get("pending_google_hash"):
                    return redirect(url_for("login"))
                linked = finish_pending_google_link(db, updated, verified_mfa=True)
                if linked is None or (linked is False and session.get("pending_google_link_token")):
                    return redirect(url_for("login"))
                if linked:
                    updated = linked
            login_user(Account(updated))
            session["mfa_verified_epoch"] = updated["mfa"]["epoch"]
            session["mfa_verified_at"] = time.time()
            session.pop("mfa_challenge_id", None)
            session.pop("mfa_browser_nonce", None)
            return redirect(safe_next_url(challenge.get("next_url")) or url_for("complete_username" if not updated.get("username") else "dashboard"))
        return render_template("mfa_challenge.html")

    @app.post("/auth/mfa/cancel")
    def mfa_cancel():
        require_database().mfa_challenges.delete_one({"_id": opaque_hash(session.get("mfa_challenge_id")), "browser_hash": opaque_hash(session.get("mfa_browser_nonce"))})
        session.pop("mfa_challenge_id", None)
        session.pop("mfa_browser_nonce", None)
        return redirect(url_for("login"))

    def mfa_view(account):
        return {"username": account.get("username", ""), "has_password": bool(account.get("password_hash")), "enabled": mfa.enabled(account), "remaining_codes": len((account.get("mfa") or {}).get("recovery_code_hashes", []))}

    def pending_mfa_setup():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        query = {"_id": opaque_hash(session.get("mfa_setup_id")), "account_id": current_account_id(), "session_digest": session_digest(), "expires_at": {"$gt": utc_now()}, "auth_version": account.get("auth_version") if account else None, "attempts": {"$lt": 8}}
        setup = db.mfa_setups.find_one(query)
        if not account or mfa.enabled(account) or not setup:
            abort(404)
        return account, setup

    @app.get("/account/mfa")
    @login_required
    def mfa_settings():
        account = require_database().accounts.find_one({"_id": current_account_id()})
        return render_template("mfa_settings.html", account=mfa_view(account))

    @app.route("/account/mfa/setup", methods=["GET", "POST"])
    @login_required
    def mfa_setup():
        db = require_database()
        if request.method == "POST":
            account = db.accounts.find_one({"_id": current_account_id()})
            if mfa.enabled(account):
                return redirect(url_for("mfa_settings"))
            if not account_change_proved(account):
                return account_proof_error(account)
            import pyotp
            raw, seed = secrets.token_urlsafe(32), pyotp.random_base32()
            db.mfa_setups.delete_many({"account_id": current_account_id(), "session_digest": session_digest()})
            db.mfa_setups.insert_one({"_id": opaque_hash(raw), "account_id": current_account_id(), "session_digest": session_digest(), "auth_version": account.get("auth_version"), "seed_ciphertext": mfa.encrypt_seed(app, seed), "attempts": 0, "expires_at": utc_now() + timedelta(minutes=5)})
            session["mfa_setup_id"] = raw
            return redirect(url_for("mfa_setup"))
        account, setup = pending_mfa_setup()
        return render_template("mfa_setup.html", account=mfa_view(account), setup_key=mfa.decrypt_seed(app, setup["seed_ciphertext"]))

    @app.get("/account/mfa/setup/qr")
    @login_required
    def mfa_setup_qr():
        import pyotp
        import qrcode
        from qrcode.image.svg import SvgPathImage
        account, setup = pending_mfa_setup()
        uri = pyotp.TOTP(mfa.decrypt_seed(app, setup["seed_ciphertext"])).provisioning_uri(name=account["username"], issuer_name="Group Planner")
        document = qrcode.make(uri, image_factory=SvgPathImage).to_string()
        return Response(document, mimetype="image/svg+xml")

    @app.post("/account/mfa/enable")
    @login_required
    def mfa_enable():
        db = require_database()
        account, setup = pending_mfa_setup()
        mfa_attempt(account["_id"])
        attempt = db.mfa_setups.find_one_and_update({"_id": setup["_id"], "session_digest": session_digest(), "expires_at": {"$gt": utc_now()}, "attempts": {"$lt": 8}}, {"$inc": {"attempts": 1}}, return_document=ReturnDocument.AFTER)
        if not attempt:
            abort(429)
        step = mfa.matching_step(mfa.decrypt_seed(app, setup["seed_ciphertext"]), request.form.get("mfa_code", ""))
        factor, codes = mfa.factor_document(app, mfa.decrypt_seed(app, setup["seed_ciphertext"]), step)
        claimed = db.mfa_setups.find_one_and_delete({"_id": setup["_id"], "session_digest": session_digest(), "expires_at": {"$gt": utc_now()}})
        if not claimed:
            return redirect(url_for("mfa_settings"))
        updated = commit_security_change(account, {"mfa.enabled": {"$ne": True}}, {"$set": {"mfa": factor, "updated_at": utc_now()}, "$inc": {"auth_version": 1}}, "mfa_enabled")
        if not updated:
            return redirect(url_for("account"))
        retain_changed_session(updated)
        session.pop("mfa_setup_id", None)
        return render_template("mfa_recovery_codes.html", codes=codes)

    @app.post("/account/mfa/disable")
    @login_required
    def mfa_disable():
        account = require_database().accounts.find_one({"_id": current_account_id()})
        if not mfa.enabled(account):
            return redirect(url_for("mfa_settings"))
        if not account_change_proved(account):
            return account_proof_error(account)
        updated = commit_security_change(account, {}, {"$unset": {"mfa": ""}, "$set": {"updated_at": utc_now()}, "$inc": {"auth_version": 1}}, "mfa_disabled")
        if updated:
            retain_changed_session(updated)
            flash("Authenticator verification was turned off.", "success")
        return redirect(url_for("mfa_settings"))

    @app.post("/account/mfa/recovery")
    @login_required
    def mfa_regenerate_recovery():
        account = require_database().accounts.find_one({"_id": current_account_id()})
        if not mfa.enabled(account):
            abort(404)
        if not account_change_proved(account):
            return account_proof_error(account)
        codes, hashes = mfa.new_recovery_codes()
        factor = dict(account["mfa"], epoch=secrets.token_hex(16), recovery_code_hashes=hashes)
        updated = commit_security_change(account, {}, {"$set": {"mfa": factor, "updated_at": utc_now()}, "$inc": {"auth_version": 1}}, "mfa_recovery_regenerated")
        if not updated:
            return redirect(url_for("account"))
        retain_changed_session(updated)
        return render_template("mfa_recovery_codes.html", codes=codes)

    @app.get("/auth/google")
    def google_auth():
        if current_user.is_authenticated:
            return redirect(url_for("dashboard"))
        if not app.config["GOOGLE_CLIENT_ID"] or not app.config["GOOGLE_CLIENT_SECRET"]:
            flash("Google sign-in is not configured for this deployment.", "error")
            return redirect(url_for("login"))
        state = google_state("login")
        redirect_uri = app.config["GOOGLE_REDIRECT_URI"] or url_for(
            "google_callback", _external=True
        )
        return app.extensions["google_oauth_client"].authorize_redirect(
            redirect_uri, state=state
        )

    @app.get("/auth/google/callback")
    def google_callback():
        expected_state = session.pop("google_oauth_state", None)
        received_state = request.args.get("state", "")
        if (
            not expected_state
            or not received_state
            or not secrets.compare_digest(expected_state, received_state)
        ):
            flash("Google sign-in could not be verified. Please try again.", "error")
            return redirect(url_for("login"))
        state_record = pop_google_state(expected_state)
        if not state_record:
            flash("Google sign-in has expired. Please try again.", "error")
            return redirect(url_for("account" if current_user.is_authenticated else "login"))
        if request.args.get("error"):
            flash("Google sign-in was cancelled or denied.", "error")
            return redirect(url_for("login"))
        try:
            token = app.extensions["google_oauth_client"].authorize_access_token()
            profile = token.get("userinfo") or {}
            if not profile:
                profile = app.extensions["google_oauth_client"].get("userinfo").json()
        except Exception:
            app.logger.exception("Google sign-in failed during the OAuth callback")
            flash("Google sign-in failed. Please try again.", "error")
            return redirect(url_for("login"))

        claims = google_claims(profile)
        if not claims or not google_claims_match_client(profile):
            flash("Google did not provide a verified email address.", "error")
            return redirect(url_for("account" if current_user.is_authenticated else "login"))

        db = require_database()
        flow = state_record.get("flow")
        if flow == "connect":
            if not current_user.is_authenticated or not recently_authenticated() or not mfa_recent(current_user.document) or str(current_account_id()) != str(state_record.get("account_id")):
                flash("Please remain signed in while connecting Google.", "error")
                return redirect(url_for("login"))
            if account_email_conflict(db, claims, exclude_id=current_account_id()):
                flash("That Google identity is already linked to another account.", "error")
                return redirect(url_for("account"))
            linked_account = link_google_identity(db, current_account_id(), claims, current_user.document.get("auth_version"), verified_mfa=True)
            if not linked_account:
                flash("Google could not be connected to this account.", "error")
                return redirect(url_for("account"))
            retain_changed_session(linked_account)
            flash("Google connected to your Group Planner account.", "success")
            return redirect(url_for("account"))

        account_document = db.accounts.find_one({"google_sub": claims["sub"]})
        if account_document:
            if mfa.enabled(account_document):
                return begin_mfa_login(account_document, None, "google")
            login_user(Account(account_document))
            return redirect(url_for("complete_username" if not account_document.get("username") else "dashboard"))

        email_owner = account_email_conflict(db, claims)
        if email_owner:
            if email_owner.get("google_sub"):
                flash("That Google email is already connected to another account.", "error")
                return redirect(url_for("login"))
            create_pending_google_link(db, claims, email_owner["_id"])
            flash("A Group Planner account already uses this email. Sign in to connect Google.", "error")
            return redirect(url_for("login", link_google="1"))

        if current_user.is_authenticated:
            flash("Google could not be connected to this account.", "error")
            return redirect(url_for("account"))
        now = utc_now()
        account_document = {
            "google_sub": claims["sub"],
            "google_email": claims["email"],
            "google_email_verified": True,
            "google_name": claims["name"],
            "email": claims["email"],
            "normalized_email": claims["email"],
            "email_normalized": claims["email"],
            "email_verified": True,
            "email_verified_at": now,
            "auth_methods": ["google"],
            "must_change_password": False,
            "created_at": now,
            "updated_at": now,
            **signup_source_fields(),
        }
        try:
            result = db.accounts.insert_one(account_document)
            session.pop("signup_ref", None)
        except DuplicateKeyError:
            flash("That Google identity is already connected. Please try again.", "error")
            return redirect(url_for("login"))
        account_document["_id"] = result.inserted_id
        login_user(Account(account_document))
        return redirect(url_for("complete_username"))

    @app.get("/auth/google/connect")
    @login_required
    def google_connect():
        if not recently_authenticated() or not mfa_recent(current_user.document):
            flash("Sign out and sign in again before connecting a sign-in method.", "error")
            return redirect(url_for("account"))
        if not app.config["GOOGLE_CLIENT_ID"] or not app.config["GOOGLE_CLIENT_SECRET"]:
            flash("Google sign-in is not configured for this deployment.", "error")
            return redirect(url_for("account"))
        state = google_state("connect", current_account_id())
        redirect_uri = app.config["GOOGLE_REDIRECT_URI"] or url_for(
            "google_callback", _external=True
        )
        return app.extensions["google_oauth_client"].authorize_redirect(
            redirect_uri, state=state
        )

    @app.get("/auth/google-calendar")
    @login_required
    def google_calendar_auth():
        if not app.config["GOOGLE_CLIENT_ID"] or not app.config["GOOGLE_CLIENT_SECRET"]:
            flash("Google Calendar is not configured for this deployment.", "error")
            return redirect(url_for("account"))
        state = secrets.token_urlsafe(32)
        session["google_calendar_oauth_state"] = state
        session["google_calendar_oauth_account_id"] = str(current_account_id())
        redirect_uri = app.config["GOOGLE_CALENDAR_REDIRECT_URI"] or url_for(
            "google_calendar_callback", _external=True
        )
        return app.extensions["google_calendar_oauth_client"].authorize_redirect(
            redirect_uri,
            state=state,
            access_type="offline",
            prompt="consent",
        )

    @app.get("/auth/google-calendar/callback")
    @login_required
    def google_calendar_callback():
        expected_state = session.pop("google_calendar_oauth_state", None)
        expected_account_id = session.pop("google_calendar_oauth_account_id", None)
        received_state = request.args.get("state", "")
        if (not expected_state or not received_state or
                not secrets.compare_digest(expected_state, received_state) or
                expected_account_id != str(current_account_id())):
            flash("Google Calendar connection could not be verified.", "error")
            return redirect(url_for("account"))
        if request.args.get("error"):
            flash("Google Calendar connection was cancelled or denied.", "error")
            if app.config.get("GOOGLE_CALENDAR_ACCESS") == "unverified":
                flash("Google shows a \"Google hasn't verified this app\" warning for Group Planner. "
                      "To connect, choose Advanced, then Go to Group Planner.", "error")
            elif app.config.get("GOOGLE_CALENDAR_ACCESS") == "limited":
                flash("If Google said access is blocked, your Google account may not be approved yet. "
                      "Google Calendar is in limited testing; ask the developer to add your Google email.", "error")
            return redirect(url_for("account"))
        try:
            token = app.extensions["google_calendar_oauth_client"].authorize_access_token()
        except Exception:
            app.logger.exception("Google Calendar authorization failed")
            flash("Google Calendar could not be connected.", "error")
            return redirect(url_for("account"))
        secret = {
            key: token[key]
            for key in ("access_token", "refresh_token", "expires_at", "token_type", "scope")
            if token.get(key)
        }
        required_list_scope = "https://www.googleapis.com/auth/calendar.calendarlist.readonly"
        granted_scopes = secret.get("scope") or []
        if isinstance(granted_scopes, str):
            granted_scopes = granted_scopes.split()
        if granted_scopes and required_list_scope not in granted_scopes:
            flash("Calendar list permission was not granted. Your existing connection is unchanged.", "error")
            return redirect(url_for("account"))
        if not secret.get("access_token"):
            flash("Google Calendar did not return usable authorization.", "error")
            return redirect(url_for("account"))
        now = utc_now()
        db = require_database()
        existing = db.calendar_connections.find_one(
            {"account_id": current_account_id(), "provider": "google"}
        )
        if existing and not secret.get("refresh_token"):
            try:
                old_secret = decrypt_calendar_secret(existing["secret_ciphertext"])
                secret["refresh_token"] = old_secret.get("refresh_token")
            except (KeyError, ValueError):
                pass
        if existing:
            try:
                old_secret = decrypt_calendar_secret(existing["secret_ciphertext"])
                secret["selected_calendars"] = old_secret.get("selected_calendars", [{"id": "primary", "name": "Primary calendar"}])
            except (KeyError, ValueError):
                pass
        if not secret.get("refresh_token"):
            flash("Google Calendar did not grant ongoing access. Please try connecting it again.", "error")
            return redirect(url_for("account"))
        db.calendar_connections.update_one(
            {"account_id": current_account_id(), "provider": "google"},
            {"$set": {
                "account_id": current_account_id(),
                "provider": "google",
                "secret_ciphertext": encrypt_calendar_secret(secret),
                "sync_status": "pending",
                "updated_at": now,
            }, "$setOnInsert": {"created_at": now}},
            upsert=True,
        )
        connection = db.calendar_connections.find_one(
            {"account_id": current_account_id(), "provider": "google"}
        )
        if sync_calendar_connection(connection):
            flash("Google Calendar connected. Choose the calendars that should affect availability.", "success")
        else:
            flash("Google Calendar connected, but its calendars could not be synced yet.", "error")
        return redirect(url_for("google_calendar_selection"))

    @app.route("/account/calendars/google/selection", methods=["GET", "POST"])
    @login_required
    def google_calendar_selection():
        db = require_database()
        connection = db.calendar_connections.find_one({
            "account_id": current_account_id(), "provider": "google",
        })
        if not connection:
            return redirect(url_for("google_calendar_auth"))
        try:
            secret = decrypt_calendar_secret(connection["secret_ciphertext"])
            calendars = google_calendar_list(connection, secret)
        except Exception as exc:
            if getattr(getattr(exc, "response", None), "status_code", None) == 403:
                granted_scopes = secret.get("scope") or []
                if isinstance(granted_scopes, str):
                    granted_scopes = granted_scopes.split()
                if "https://www.googleapis.com/auth/calendar.calendarlist.readonly" not in granted_scopes:
                    flash("Grant calendar list access to choose Google calendars.", "error")
                    return redirect(url_for("google_calendar_auth"))
                flash("Google denied calendar list access. Check this account's permissions.", "error")
                return redirect(url_for("account"))
            app.logger.warning("Google calendar list failed: category=%s", type(exc).__name__)
            flash("Google calendars could not be listed right now. Your saved availability is unchanged.", "error")
            return redirect(url_for("account"))
        chosen = secret.get("selected_calendars") or [{"id": "primary"}]
        selected_ids = {item["id"] for item in chosen}
        if "primary" in selected_ids:
            selected_ids.update(item["id"] for item in calendars if item["primary"])
        if request.method == "POST":
            requested_ids = list(dict.fromkeys(request.form.getlist("calendar_id")))
            available = {item["id"]: item for item in calendars}
            if not requested_ids or any(item not in available for item in requested_ids):
                flash("Select at least one calendar from the list.", "error")
                return render_template("google_calendar_selection.html", calendars=calendars, selected_ids=set(requested_ids)), 400
            selected = [{"id": item, "name": available[item]["name"]} for item in requested_ids]
            if not sync_calendar_connection(connection, selected_calendars=selected):
                flash("Selected calendars could not all sync. Your previous busy times were kept.", "error")
                return redirect(url_for("google_calendar_selection"))
            flash("Google calendar selection saved and synced.", "success")
            return redirect(url_for("account"))
        return render_template("google_calendar_selection.html", calendars=calendars, selected_ids=selected_ids)

    @app.post("/account/calendars/ical")
    @login_required
    def connect_ical_calendar():
        raw_url = request.form.get("calendar_url", "").strip()
        label = request.form.get("calendar_name", "").strip()[:80] or "iCal calendar"
        try:
            payload = fetch_calendar_url(raw_url)
            start, end = calendar_window()
            intervals = parse_ical_busy_intervals(
                payload, start=start, end=end,
                default_timezone=ZoneInfo(app.config["APP_TIMEZONE"])
            )
        except (ValueError, requests.RequestException) as exc:
            category, status, user_message = ical_failure_details(exc)
            app.logger.warning("iCal connection failed: category=%s status=%s", category, status)
            flash(user_message, "error")
            return redirect(url_for("account"))
        now = utc_now()
        db = require_database()
        source_key = hashlib.sha256(raw_url.encode("utf-8")).hexdigest()
        selector = {"account_id": current_account_id(), "provider": "ical", "source_key": source_key}
        if not db.calendar_connections.find_one(selector):
            for legacy in db.calendar_connections.find({
                "account_id": current_account_id(), "provider": "ical",
                "source_key": {"$exists": False},
            }):
                try:
                    if decrypt_calendar_secret(legacy["secret_ciphertext"]).get("url") == raw_url:
                        selector = {"_id": legacy["_id"], "account_id": current_account_id()}
                        break
                except (KeyError, ValueError):
                    continue
        db.calendar_connections.update_one(
            selector,
            {"$set": {
                "account_id": current_account_id(),
                "provider": "ical",
                "source_key": source_key,
                "display_name": label,
                "secret_ciphertext": encrypt_calendar_secret({"url": raw_url}),
                "busy_intervals": intervals,
                "cache_start": start, "cache_end": end,
                "sync_status": "connected",
                "last_synced_at": now,
                "sync_error": None,
                "updated_at": now,
            }, "$setOnInsert": {"created_at": now},
               "$unset": {"next_sync_attempt_at": ""}},
            upsert=True,
        )
        flash("Personal calendar connected and synced.", "success")
        return redirect(url_for("account"))

    @app.post("/account/calendars/<connection_id>/sync")
    @login_required
    def sync_calendar(connection_id):
        connection = require_database().calendar_connections.find_one(
            {"_id": object_id(connection_id), "account_id": current_account_id()}
        )
        if not connection:
            abort(404)
        if sync_calendar_connection(connection):
            flash("Calendar synced.", "success")
        else:
            latest = require_database().calendar_connections.find_one({"_id": connection["_id"]})
            flash((latest or {}).get("sync_error") or "Calendar could not be synced.", "error")
        return redirect(url_for("account"))

    @app.post("/account/calendars/<connection_id>/disconnect")
    @login_required
    def disconnect_calendar(connection_id):
        result = require_database().calendar_connections.delete_one(
            {"_id": object_id(connection_id), "account_id": current_account_id()}
        )
        if not result.deleted_count:
            abort(404)
        flash("Calendar disconnected. Your weekly availability is unchanged.", "success")
        return redirect(url_for("account"))

    def account_deletion_plan(db, account_id):
        """Describe what deleting this account changes; nothing is modified here."""
        owned = list(db.groups.find({"owner_account_id": account_id}))
        blocking = [group for group in owned if not group.get("is_demo")
                    and any(other != account_id for other in group.get("account_ids", []))]
        deleted = [group for group in owned if group not in blocking]
        left = list(db.groups.find({"owner_account_id": {"$ne": account_id}, "account_ids": account_id}))
        return {"blocking": blocking, "deleted": deleted, "left": left}

    def delete_account_data(db, account_id):
        """Remove an account and everything that exists only because of it.

        Groups owned by others keep their own data, including members without
        accounts that this account added; only this account's place is removed.
        """
        profile_ids = [item["_id"] for item in db.users.find({
            "$or": [{"linked_account_id": account_id},
                    {"account_id": account_id, "is_managed": {"$ne": True}, "is_demo": {"$ne": True}}],
        }, {"_id": 1})]
        for group in db.groups.find({"owner_account_id": account_id}):
            if group.get("is_demo"):
                clear_demo_group(db, group)
                continue
            managed_ids = [item["_id"] for item in db.users.find(
                {"is_managed": True, "managed_group_id": group["_id"]}, {"_id": 1})]
            db.plans.delete_many({"group_id": group["_id"]})
            db.notifications.delete_many({"group_id": group["_id"]})
            db.group_invites.delete_many({"group_id": group["_id"]})
            db.group_join_links.delete_many({"group_id": group["_id"]})
            db.availability.delete_many({"user_id": {"$in": managed_ids}})
            db.users.delete_many({"_id": {"$in": managed_ids}, "is_managed": True})
            db.groups.delete_one({"_id": group["_id"], "owner_account_id": account_id})
        left_group_ids = [item["_id"] for item in db.groups.find(
            {"$or": [{"account_ids": account_id}, {"member_ids": {"$in": profile_ids}}]}, {"_id": 1})]
        db.groups.update_many(
            {"_id": {"$in": left_group_ids}},
            {"$pull": {"account_ids": account_id, "member_ids": {"$in": profile_ids}},
             "$unset": {f"account_roles.{account_id}": "", f"admin_permissions.{account_id}": ""}},
        )
        plan_update = {"$pull": {"invited_member_ids": {"$in": profile_ids},
                                 "scheduled_available_member_ids": {"$in": profile_ids}}}
        unset = {f"rsvps.{profile_id}": "" for profile_id in profile_ids}
        if unset:
            plan_update["$unset"] = unset
        db.plans.update_many({"group_id": {"$in": left_group_ids}}, plan_update)
        invite_ids = [item["_id"] for item in db.group_invites.find(
            {"$or": [{"invited_user_id": account_id}, {"invited_by_user_id": account_id}]}, {"_id": 1})]
        db.notifications.delete_many({"$or": [{"recipient_user_id": account_id}, {"invite_id": {"$in": invite_ids}}]})
        db.group_invites.delete_many({"_id": {"$in": invite_ids}})
        db.group_join_links.update_many(
            {"created_by_account_id": account_id, "status": "active"},
            {"$set": {"status": "revoked", "revoked_at": utc_now()}},
        )
        db.availability.delete_many({"user_id": {"$in": profile_ids}})
        db.users.delete_many({"_id": {"$in": profile_ids}})
        db.calendar_connections.delete_many({"account_id": account_id})
        db.account_tokens.delete_many({"user_id": account_id})
        for name in ("mfa_setups", "mfa_challenges", "security_alerts", "google_oauth_states",
                     "google_link_states", "security_sessions"):
            db[name].delete_many({"account_id": account_id})
        db.accounts.delete_one({"_id": account_id})

    FEEDBACK_EMAILS_PER_HOUR = 30

    def feedback_page_name(value):
        """Record only a page name we serve, never an address (some carry tokens or IDs)."""
        name = str(value or "")
        return name if name in app.view_functions and name != "static" else None

    def feedback_email_allowed(db):
        bucket = int(time.time()) // 3600
        key = hashlib.sha256(f"feedback-email:{bucket}".encode()).hexdigest()
        record = db.security_rate_limits.find_one_and_update(
            {"_id": key}, {"$inc": {"count": 1}, "$setOnInsert": {"expires_at": utc_now() + timedelta(hours=2)}},
            upsert=True, return_document=ReturnDocument.AFTER,
        )
        return record["count"] <= FEEDBACK_EMAILS_PER_HOUR

    @app.route("/feedback", methods=["GET", "POST"])
    def feedback():
        # Public on purpose: bug reports must work when someone can't sign in.
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()}) if current_user.is_authenticated else None
        account_email = (account or {}).get("email") if (account or {}).get("email_verified") else None
        if request.method == "GET":
            kind = request.args.get("type", "bug")
            return render_template(
                "feedback.html", form={"type": kind if kind in feedback_service.TYPES else "bug"},
                types=feedback_service.TYPES, page=feedback_page_name(request.args.get("from")),
                account_email=account_email, limits=feedback_service,
            )
        if request.form.get("website"):
            # Hidden trap field: bots fill it in; people never see it.
            return redirect(url_for("feedback_thanks"))
        values, errors = feedback_service.validate(request.form, account_email=account_email)
        page = feedback_page_name(request.form.get("page"))
        if errors:
            for error in errors:
                flash(error, "error")
            return render_template(
                "feedback.html", form=request.form, types=feedback_service.TYPES, page=page,
                account_email=account_email, limits=feedback_service,
            ), 400
        now = utc_now()
        record = {
            **values, "page": page, "account_id": (account or {}).get("_id"),
            "user_agent": request.headers.get("User-Agent", "")[:feedback_service.USER_AGENT_MAX] if values["type"] == "bug" else None,
            "status": "new", "created_at": now, "expires_at": now + timedelta(days=180), "email_sent": False,
        }
        record_id = db.feedback.insert_one(record).inserted_id
        recipient = developer_email()
        if recipient and feedback_email_allowed(db):
            sent = send_email(
                app, recipient=recipient, subject=feedback_service.TYPES[values["type"]]["subject"],
                text=feedback_service.email_text(values, username=(account or {}).get("username"), page=page, created_at=now),
                idempotency_key=f"feedback/{record_id}",
            )
            db.feedback.update_one({"_id": record_id}, {"$set": {"email_sent": bool(sent)}})
        return redirect(url_for("feedback_thanks"))

    @app.get("/feedback/thanks")
    def feedback_thanks():
        return render_template("feedback_thanks.html")

    @app.post("/account/google-calendar-access")
    @login_required
    def request_google_calendar_access():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        recipient = developer_email()
        if not account or not recipient or app.config.get("GOOGLE_CALENDAR_ACCESS") != "limited":
            abort(404)
        google_email = normalize_email(request.form.get("google_email"))
        if not valid_email(google_email) or len(google_email) > 254:
            flash("Enter the Google email address you'll connect.", "error")
            return redirect(url_for("account") + "#calendar-access-request")
        if request.form.get("consent") != "yes":
            flash("Tick the box to agree to share that Google email with the developer.", "error")
            return redirect(url_for("account") + "#calendar-access-request")
        now = utc_now()
        record_id = db.calendar_access_requests.insert_one({
            "account_id": account["_id"], "google_email": google_email, "consent_at": now,
            "created_at": now, "expires_at": now + timedelta(days=180), "email_sent": False,
        }).inserted_id
        sent = send_email(
            app, recipient=recipient, subject="[Group Planner] Google Calendar access request",
            text=(f"{account.get('username', 'A user')} asked for Google Calendar access.\n\n"
                  f"Google email to add as a test user: {google_email}\n"
                  f"Requested: {now.strftime('%Y-%m-%d %H:%M UTC')}\n\n"
                  "Add it in Google Cloud Console > OAuth consent screen > Test users. "
                  "They agreed to share this address with you."),
            idempotency_key=f"calendar-access/{record_id}",
        )
        db.calendar_access_requests.update_one({"_id": record_id}, {"$set": {"email_sent": bool(sent)}})
        if sent:
            flash("Request sent. You'll be able to connect Google Calendar once the developer adds your Google email.", "success")
        else:
            flash("Your request was saved, but the email to the developer didn't go through. Please try again later.", "error")
        return redirect(url_for("account"))

    @app.route("/account/delete", methods=["GET", "POST"])
    @login_required
    def delete_account():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        plan = account_deletion_plan(db, account["_id"])
        page = lambda status=200: (render_template(
            "account_delete.html", account=account, plan=plan,
            mfa_enabled=mfa.enabled(account), has_password=bool(account.get("password_hash")),
        ), status)
        if request.method == "GET":
            return page()
        if plan["blocking"]:
            flash("Delete the groups you own that other people belong to before deleting your account.", "error")
            return redirect(url_for("delete_account"))
        if request.form.get("confirm_username", "").strip().casefold() != account.get("normalized_username", account.get("username", "")).casefold() \
                or request.form.get("confirm_permanent") != "yes":
            flash("Type your username and tick the box to confirm.", "error")
            return page(400)
        if not account_change_proved(account):
            message = ("Your current password is incorrect." if account.get("password_hash")
                       else "Sign out and sign in with Google again, then delete your account within 5 minutes.")
            flash(message, "error")
            return page(400)
        proof_query, effect = factor_proof(account)
        # One atomic claim: the account is unchanged since this page loaded, and
        # any authenticator code is consumed so it can't be replayed.
        claim = mfa.merge_proof_update(
            {"$set": {"deletion_started_at": utc_now()}, "$inc": {"auth_version": 1}}, effect)
        claimed = db.accounts.find_one_and_update(
            {"$and": [{"_id": account["_id"], "auth_version": account.get("auth_version")}, proof_query]}, claim)
        if not claimed:
            flash("Your account changed while you were confirming. Refresh the page and try again.", "error")
            return redirect(url_for("delete_account"))
        if account_deletion_plan(db, account["_id"])["blocking"]:
            db.accounts.update_one({"_id": account["_id"]}, {"$unset": {"deletion_started_at": ""}})
            flash("Someone joined a group you own. Delete that group first, then try again.", "error")
            return redirect(url_for("delete_account"))
        delete_account_data(db, account["_id"])
        logout_user()
        session.clear()
        flash("Your account and its data were deleted.", "success")
        return redirect(url_for("index"))

    @app.get("/account")
    @login_required
    def account():
        db = require_database()
        document = db.accounts.find_one({"_id": current_account_id()})
        if not document:
            abort(404)
        if legacy_password_setup_pending(document):
            flash("Change your temporary password to continue using your groups.", "warning")
        connections = list(db.calendar_connections.find({"account_id": current_account_id()}))
        zone = ZoneInfo(app.config["APP_TIMEZONE"])
        for connection in connections:
            if connection.get("provider") == "google":
                try:
                    selected = decrypt_calendar_secret(connection["secret_ciphertext"]).get(
                        "selected_calendars", [{"name": "Primary calendar"}]
                    )
                except (KeyError, ValueError):
                    selected = []
                connection["selected_names"] = [item.get("name", "Google Calendar") for item in selected]
            start = aware_utc(as_datetime(connection.get("cache_start")))
            end = aware_utc(as_datetime(connection.get("cache_end")))
            if start and end:
                connection["sync_range"] = f"{start.astimezone(zone).date().strftime('%b %d')}–{(end - timedelta(microseconds=1)).astimezone(zone).date().strftime('%b %d')}"
        return render_template(
            "account.html",
            account=document,
            connections=connections,
            username_changes_remaining=username_change_remaining(document),
        )

    @app.route("/account/complete-username", methods=["GET", "POST"])
    @login_required
    def complete_username():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        if account.get("username") and not username_error(account.get("username")):
            return redirect(url_for("dashboard"))
        username = request.form.get("username", "")
        if request.method == "POST":
            username = username.strip()
            error = username_error(username)
            if error:
                flash(error, "error")
                return render_template("complete_username.html", username=username), 400
            try:
                db.accounts.update_one(
                    {"_id": account["_id"], "$or": [
                        {"username": {"$exists": False}}, {"username": None}, {"username": ""}
                    ]},
                    {"$set": {"username": username, "normalized_username": username.casefold(), "updated_at": utc_now()}},
                )
            except DuplicateKeyError:
                flash("That username is already taken.", "error")
                return render_template("complete_username.html", username=username), 400
            refreshed = db.accounts.find_one({"_id": account["_id"]})
            if not refreshed.get("username"):
                flash("That username is already taken.", "error")
                return render_template("complete_username.html", username=username), 400
            flash("Your account setup is complete.", "success")
            return redirect(url_for("account", calendar_prompt="1"))
        return render_template("complete_username.html", username=username)

    @app.route("/account/username", methods=["GET", "POST"])
    @login_required
    def change_username():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        remaining = username_change_remaining(account)
        if request.method == "POST":
            if not account_change_proved(account):
                return account_proof_error(account)
            username = request.form.get("username", "").strip()
            error = username_error(username)
            if error:
                flash(error, "error")
            elif username.casefold() == str(account.get("username", "")).casefold():
                flash("That is already your username.", "error")
            elif remaining <= 0:
                flash("Username changes are available again next month.", "error")
            else:
                try:
                    result = commit_security_change(account,
                        {"_id": account["_id"], "normalized_username": {"$ne": username.casefold()}},
                        {"$set": {"username": username, "normalized_username": username.casefold(), "updated_at": utc_now()}, "$push": {"username_change_history": utc_now()}, "$inc": {"auth_version": 1}}, "username_changed",
                    )
                    if result:
                        retain_changed_session(result)
                        flash("Username updated successfully.", "success")
                        return redirect(url_for("account"))
                except DuplicateKeyError:
                    pass
                flash("That username is already taken.", "error")
        return render_template("change_username.html", account=account, remaining=username_change_remaining(account))

    @app.get("/verify-email/<token>")
    def verify_email(token):
        db = require_database()
        record = consume_account_token(db, token, "verify_email", consume=True)
        if not record:
            flash("That email verification link is invalid or has expired.", "error")
            return redirect(url_for("login"))
        db.accounts.update_one(
            {"_id": record["user_id"], "email": record["email"]},
            {"$set": {"email_verified": True, "email_verified_at": utc_now(), "updated_at": utc_now()}},
        )
        db.account_tokens.delete_one({"_id": record["_id"]})
        flash("Your email has been verified.", "success")
        return redirect(url_for("account" if current_user.is_authenticated else "login"))

    @app.post("/account/email")
    @login_required
    def update_account_email():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        if not account_change_proved(account):
            return account_proof_error(account)
        email = normalize_email(request.form.get("email"))
        if not valid_email(email):
            flash("Enter a valid email address.", "error")
            return redirect(url_for("account"))
        if email == normalize_email(account.get("email")):
            flash("That is already your email address.", "error")
            return redirect(url_for("account"))
        conflict = db.accounts.find_one({"$or": [{"normalized_email": email}, {"email_normalized": email}], "_id": {"$ne": current_account_id()}})
        if conflict:
            flash("That email is already in use.", "error")
            return redirect(url_for("account"))
        try:
            account = commit_security_change(account,
                {"_id": current_account_id(), "auth_version": account.get("auth_version")},
                {"$set": {"email": email, "normalized_email": email, "email_normalized": email, "email_verified": False, "email_verified_at": None, "updated_at": utc_now()}, "$inc": {"auth_version": 1}},
                "email_changed",
            )
        except DuplicateKeyError:
            flash("That email is already in use.", "error")
            return redirect(url_for("account"))
        if not account:
            abort(404)
        db.account_tokens.delete_many({"user_id": current_account_id()})
        retain_changed_session(account)
        send_verification_for_account(db, account)
        flash("Email updated. Check your email to verify it.", "success")
        return redirect(url_for("account"))

    @app.post("/account/email/resend")
    @login_required
    def resend_verification_email():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if account and account.get("email") and account.get("email_verified") is not True:
            send_verification_for_account(db, account)
        flash("If your email can receive messages, a verification link has been sent.", "success")
        return redirect(url_for("account"))

    @app.route("/forgot-password", methods=["GET", "POST"])
    def forgot_password():
        if request.method == "POST":
            email = normalize_email(request.form.get("email"))
            db = require_database()
            account = db.accounts.find_one({"$or": [{"normalized_email": email}, {"email_normalized": email}], "email_verified": True, "password_hash": {"$type": "string", "$ne": ""}}) if valid_email(email) else None
            if account and not email_rate_limited(db, f"reset:{account['_id']}"):
                token = issue_account_token(db, account["_id"], "password_reset", email)
                send_password_reset_email(app, recipient=email, token=token)
            flash("If an account exists for that email, we've sent password reset instructions.", "success")
            return redirect(url_for("login"))
        return render_template("forgot_password.html")

    @app.route("/reset-password/<token>", methods=["GET", "POST"])
    def reset_password(token):
        db = require_database()
        record = consume_account_token(db, token, "password_reset")
        account = db.accounts.find_one({"_id": record["user_id"]}) if record else None
        if (not account or not account.get("password_hash") or not account.get("email_verified")
                or normalize_email(account.get("email")) != (record or {}).get("email")
                or account.get("auth_version", 0) != record.get("auth_version", 0)):
            flash("That password reset link is invalid or has expired.", "error")
            return redirect(url_for("forgot_password"))
        if request.method == "POST":
            password = request.form.get("password", "")
            confirmation = request.form.get("confirm_password", "")
            policy_error = password_error(password, username=account.get("username", ""), email=account.get("email", ""))
            if legacy_password_setup_pending(account) and check_password_hash(account["password_hash"], password):
                policy_error = "Choose a password different from your temporary password."
            if policy_error or password != confirmation:
                flash(policy_error or "Passwords do not match.", "error")
                return render_template("reset_password.html", token=token, requires_mfa=mfa.enabled(account)), 400
            if mfa.enabled(account):
                attempt = db.account_tokens.find_one_and_update({"_id": record["_id"], "expires_at": {"$gt": utc_now()}, "$or": [{"mfa_attempts": {"$exists": False}}, {"mfa_attempts": {"$lt": 8}}]}, {"$inc": {"mfa_attempts": 1}}, return_document=ReturnDocument.AFTER)
                if not attempt:
                    return redirect(url_for("forgot_password"))
            prepared = factor_proof(account)
            record = consume_account_token(db, token, "password_reset", consume=True)
            if not record:
                return redirect(url_for("forgot_password"))
            result = commit_security_change(account,
                {"_id": record["user_id"], "email": account["email"], "email_verified": True, "auth_version": account.get("auth_version")},
                {"$set": {"password_hash": generate_password_hash(password), "must_change_password": False, "updated_at": utc_now()}, "$addToSet": {"auth_methods": "password"}, "$inc": {"auth_version": 1}}, "password_reset", prepared_proof=prepared,
            )
            if not result:
                flash("That password reset link is invalid or has expired.", "error")
                return redirect(url_for("forgot_password"))
            db.account_tokens.delete_many({"user_id": record["user_id"], "purpose": "password_reset"})
            flash("Password updated successfully.", "success")
            return redirect(url_for("login"))
        return render_template("reset_password.html", token=token, requires_mfa=mfa.enabled(account))

    @app.post("/account/google/disconnect")
    @login_required
    def disconnect_google_identity():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account or not account.get("google_sub"):
            flash("Google is not connected to this account.", "error")
            return redirect(url_for("account"))
        if not account.get("password_hash"):
            flash("Set a password before disconnecting your only sign-in method.", "error")
            return redirect(url_for("account"))
        if not account_change_proved(account):
            return account_proof_error(account)
        updated = commit_security_change(account,
            {"_id": account["_id"], "google_sub": account["google_sub"], "password_hash": account["password_hash"], "auth_version": account.get("auth_version")},
            {"$unset": {
                "google_sub": "",
                "google_email": "",
                "google_email_verified": "",
                "google_name": "",
            }, "$pull": {"auth_methods": "google"}, "$set": {"updated_at": utc_now()}, "$inc": {"auth_version": 1}},
            "google_disconnected",
        )
        if not updated:
            flash("Your sign-in methods changed. Refresh the page and try again.", "error")
            return redirect(url_for("account"))
        retain_changed_session(updated)
        flash("Google was disconnected. Your password remains active.", "success")
        return redirect(url_for("account"))

    @app.post("/account/password")
    @login_required
    def change_password():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        if not account.get("password_hash"):
            flash("This account currently uses Google Sign-In and does not have a password.", "error")
            return redirect(url_for("account"))
        if not check_password_hash(account["password_hash"], current_password):
            flash("Current password is incorrect.", "error")
            return redirect(url_for("account"))
        policy_error = password_error(new_password, username=account.get("username", ""), email=account.get("email", ""))
        if legacy_password_setup_pending(account) and new_password == current_password:
            policy_error = "Choose a password different from your temporary password."
        if policy_error:
            flash(policy_error, "error")
            return redirect(url_for("account"))
        if new_password != confirmation:
            flash("New passwords do not match.", "error")
            return redirect(url_for("account"))
        updated = commit_security_change(account,
            {"_id": account["_id"], "password_hash": account["password_hash"], "auth_version": account.get("auth_version")},
            {"$set": {
                "password_hash": generate_password_hash(new_password),
                "must_change_password": False,
                "updated_at": utc_now(),
            }, "$addToSet": {"auth_methods": "password"}, "$inc": {"auth_version": 1}},
            "password_changed",
        )
        if not updated:
            flash("Your password changed. Sign in again before retrying.", "error")
            return redirect(url_for("login"))
        retain_changed_session(updated)
        flash("Password updated successfully.", "success")
        return redirect(url_for("account"))

    @app.post("/account/password/set")
    @login_required
    def set_password():
        db = require_database()
        account = db.accounts.find_one({"_id": current_account_id()})
        if not account:
            abort(404)
        if account.get("password_hash"):
            flash("A password is already set. Use Change Password instead.", "error")
            return redirect(url_for("account"))
        if not account_change_proved(account):
            return account_proof_error(account)
        password = request.form.get("new_password", "")
        confirmation = request.form.get("confirm_password", "")
        policy_error = password_error(password, username=account.get("username", ""), email=account.get("email", ""))
        if policy_error or password != confirmation:
            flash(policy_error or "Passwords do not match.", "error")
            return redirect(url_for("account"))
        updated = commit_security_change(account,
            {"_id": current_account_id(), "auth_version": account.get("auth_version"), "$or": [
                {"password_hash": {"$exists": False}},
                {"password_hash": None},
                {"password_hash": ""},
            ]},
            {"$set": {"password_hash": generate_password_hash(password), "must_change_password": False, "updated_at": utc_now()}, "$addToSet": {"auth_methods": "password"}, "$inc": {"auth_version": 1}},
            "password_added",
        )
        if not updated:
            flash("A password is already set. Use Change Password instead.", "error")
            return redirect(url_for("account"))
        retain_changed_session(updated)
        flash("Password added successfully.", "success")
        return redirect(url_for("account"))

    @app.get("/account/availability")
    @login_required
    def account_availability():
        member = ensure_account_member()
        return redirect(url_for("member_availability", user_id=member["_id"], return_to=url_for("account")))

    @app.get("/dashboard")
    @login_required
    def dashboard():
        waiting_link = session.pop("pending_join", None)
        if waiting_link:
            return redirect(url_for("join_group_link", token=waiting_link))
        groups = []
        upcoming_plans = []
        pending_invitations = []
        stats = {"groups": 0, "members": 0, "plans": 0}
        if database is not None:
            try:
                sweep_expired_demo_groups(database, current_account_id())
                group_query = real_groups_only(account_filter("account_ids"))
                member_query = {**account_filter(), "is_demo": {"$ne": True}, "is_managed": {"$ne": True}}
                group_ids = [
                    group["_id"] for group in database.groups.find(group_query, {"_id": 1})
                ]
                plan_query = {"group_id": {"$in": group_ids}}
                stats = {
                    "groups": database.groups.count_documents(group_query),
                    "members": database.users.count_documents(member_query),
                    "plans": database.plans.count_documents(plan_query),
                }
                groups = list(
                    database.groups.find(group_query).sort("created_at", DESCENDING).limit(5)
                )
                all_plans = list(database.plans.find(plan_query))
                group_documents = {
                    group["_id"]: group
                    for group in database.groups.find(
                        {"_id": {"$in": list({
                            *[plan["group_id"] for plan in all_plans],
                            *[group["_id"] for group in groups],
                        })}}
                    )
                }
                group_names = {
                    group_id: group["name"] for group_id, group in group_documents.items()
                }
                member_ids = {
                    member_id
                    for group in group_documents.values()
                    for member_id in group.get("member_ids", [])
                }
                members_by_id = {
                    member["_id"]: member
                    for member in database.users.find(
                        {"_id": {"$in": list(member_ids)}}
                    )
                }
                for plan in all_plans:
                    plan["group_name"] = group_names.get(plan["group_id"], "Unknown group")
                    group = group_documents.get(plan["group_id"], {})
                    plan["rsvp_summary"] = rsvp_summary(
                        plan, plan_members(plan, group, members_by_id)
                    )
                    if is_upcoming_schedule(plan):
                        upcoming_plans.append(plan)
                upcoming_plans.sort(key=lambda item: datetime_sort_value(item["scheduled_start"]))
                upcoming_counts = {}
                for plan in upcoming_plans:
                    upcoming_counts[plan["group_id"]] = upcoming_counts.get(plan["group_id"], 0) + 1
                for group in groups:
                    group["upcoming_plan_count"] = upcoming_counts.get(group["_id"], 0)
                upcoming_plans = upcoming_plans[:6]
                pending_invitations = list(
                    database.group_invites.find(
                        {"invited_user_id": current_account_id(), "status": "pending"}
                    ).sort("created_at", DESCENDING)
                )
                invitation_group_ids = [invite["group_id"] for invite in pending_invitations]
                invitation_groups = {
                    group["_id"]: group
                    for group in database.groups.find({"_id": {"$in": invitation_group_ids}})
                }
                inviter_ids = [invite["invited_by_user_id"] for invite in pending_invitations]
                inviters = {
                    account["_id"]: account
                    for account in database.accounts.find({"_id": {"$in": inviter_ids}})
                }
                pending_invitations = [
                    {
                        **invite,
                        "group": invitation_groups.get(invite["group_id"]),
                        "inviter": inviters.get(invite["invited_by_user_id"]),
                    }
                    for invite in pending_invitations
                    if invitation_groups.get(invite["group_id"])
                ]
            except PyMongoError:
                app.logger.exception("Unable to load dashboard data")
                flash("Some dashboard data could not be loaded.", "error")
        getting_started = None
        if database is not None:
            try:
                getting_started = getting_started_checklist(database, current_account_id())
            except PyMongoError:
                app.logger.exception("Unable to load the getting-started checklist")
        return render_template(
            "index.html",
            stats=stats,
            groups=groups,
            upcoming_plans=upcoming_plans,
            pending_invitations=pending_invitations,
            getting_started=getting_started,
        )

    def getting_started_checklist(db, account_id):
        """Steps ticked from the person's own data. Returns None when it should be hidden."""
        account = db.accounts.find_one({"_id": account_id}, {"getting_started_hidden": 1})
        if not account or account.get("getting_started_hidden"):
            return None
        profile_ids = [item["_id"] for item in db.users.find({"linked_account_id": account_id}, {"_id": 1})]
        groups = list(db.groups.find({"account_ids": account_id}, {"is_demo": 1, "account_ids": 1}))
        group_ids = [group["_id"] for group in groups]
        real_ids = [group["_id"] for group in groups if not group.get("is_demo")]
        steps = [
            {"key": "availability", "title": "Add your weekly availability",
             "hint": "Set your usual weekly hours once. They repeat every week and work for every group.",
             "done": bool(profile_ids) and db.availability.count_documents({"user_id": {"$in": profile_ids}}) > 0,
             "link": url_for("account_availability"), "action": "Add availability"},
            {"key": "demo", "title": "Try a demo group",
             "hint": "Practice with five fake members. Nothing is shared.",
             "done": any(group.get("is_demo") for group in groups) or bool(real_ids),
             "post": url_for("create_demo_group"), "action": "Create a demo group"},
            {"key": "plan", "title": "Create a plan and find a time",
             "hint": "Open a group, choose Create Plan, and see the best times.",
             "done": bool(group_ids) and db.plans.count_documents({"group_id": {"$in": group_ids}}) > 0,
             "link": url_for("groups"), "action": "Open your groups"},
            {"key": "people", "title": "Invite people, or add members without accounts",
             "hint": "Use + Invite for people with accounts, or add members who haven't signed up.",
             "done": bool(real_ids) and (
                 any(len(group.get("account_ids", [])) > 1 for group in groups if not group.get("is_demo"))
                 or db.users.count_documents({"is_managed": True, "managed_group_id": {"$in": real_ids}}) > 0
                 or db.group_invites.count_documents({"invited_by_user_id": account_id}) > 0),
             "link": url_for("groups"), "action": "Open your groups"},
        ]
        done_count = sum(1 for step in steps if step["done"])
        return {"steps": steps, "done_count": done_count, "complete": done_count == len(steps)}

    @app.get("/account/getting-started/status")
    @login_required
    def getting_started_status():
        checklist = getting_started_checklist(require_database(), current_account_id())
        payload = {"hidden": True} if checklist is None else {
            "hidden": False, "complete": checklist["complete"], "done_count": checklist["done_count"],
            "total": len(checklist["steps"]),
            "steps": [{"key": step["key"], "done": step["done"]} for step in checklist["steps"]],
        }
        response = jsonify(payload)
        response.headers["Cache-Control"] = "no-store"
        return response

    @app.post("/account/getting-started/hide")
    @login_required
    def hide_getting_started():
        require_database().accounts.update_one(
            {"_id": current_account_id()}, {"$set": {"getting_started_hidden": True}})
        if wants_json_response():
            return jsonify({"ok": True})
        flash("The getting-started checklist is hidden. You can bring it back from Account.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/account/getting-started/show")
    @login_required
    def show_getting_started():
        require_database().accounts.update_one(
            {"_id": current_account_id()}, {"$unset": {"getting_started_hidden": ""}})
        return redirect(url_for("dashboard"))

    @app.route("/users", methods=["GET", "POST"])
    @login_required
    def users():
        db = require_database()
        group_id = request.values.get("group_id", "").strip()
        origin_group = get_group(group_id) if group_id else None
        if request.method == "GET" and not origin_group:
            return redirect(url_for("account"))
        if origin_group:
            # The UI no longer links here. Keep this POST-only compatibility path
            # for old unlinked migration records; authenticated accounts use invites.
            if request.method == "GET":
                return redirect(url_for("group_detail", group_id=origin_group["_id"]))
            if origin_group.get("is_demo"):
                abort(404)
            require_group_permission(origin_group, "manage_members")
        if request.method == "POST":
            display_name = request.form.get("display_name", "").strip()
            email = request.form.get("email", "").strip().lower()
            if not display_name:
                flash("Display name is required.", "error")
                return redirect(url_for("users"))

            duplicate_queries = [{"normalized_name": display_name.casefold()}]
            if email:
                duplicate_queries.append({"email": email})
            existing_member = db.users.find_one(
                {**account_filter(), "is_demo": {"$ne": True}, "is_managed": {"$ne": True}, "$or": duplicate_queries}
            )
            if existing_member:
                if origin_group:
                    db.groups.update_one(
                        {"_id": origin_group["_id"]},
                        {"$addToSet": {"member_ids": existing_member["_id"]}},
                    )
                    flash(f"{existing_member['display_name']} already existed and was added to the group.", "success")
                    return redirect(url_for("group_detail", group_id=origin_group["_id"]))
                flash("That member already exists. Members can be reused across groups.", "error")
                return redirect(url_for("users"))

            member_document = {
                "display_name": display_name,
                "normalized_name": display_name.casefold(),
                "created_at": utc_now(),
            }
            if not auth_bypass():
                member_document["account_id"] = current_account_id()
            if email:
                member_document["email"] = email
            try:
                result = db.users.insert_one(member_document)
            except DuplicateKeyError:
                flash("That member already exists.", "error")
            else:
                if origin_group:
                    db.groups.update_one(
                        {"_id": origin_group["_id"]},
                        {"$addToSet": {"member_ids": result.inserted_id}},
                    )
                    flash(f"{display_name} was created and added to {origin_group['name']}.", "success")
                    return redirect(url_for("group_detail", group_id=origin_group["_id"]))
                flash(f"{display_name} was added.", "success")
            return redirect(url_for("users"))

        member_list = list(db.users.find(
            {**account_filter(), "is_demo": {"$ne": True}, "is_managed": {"$ne": True}}
        ).sort("display_name", ASCENDING))
        return render_template("users.html", users=member_list, origin_group=origin_group)

    @app.get("/groups")
    @login_required
    def groups():
        db = require_database()
        sweep_expired_demo_groups(db, current_account_id())
        group_list = [
            group for group in db.groups.find(account_filter("account_ids")).sort("created_at", DESCENDING)
            if not demo_group_expired(group)
        ]
        return render_template(
            "groups.html", groups=group_list,
            has_demo_group=any(group.get("is_demo") for group in group_list),
        )

    @app.post("/groups/demo")
    @login_required
    def create_demo_group():
        account_id = current_account_id()
        if auth_bypass() or not account_id:
            abort(404)
        db = require_database()
        sweep_expired_demo_groups(db, account_id)
        existing = active_demo_group(db, account_id)
        if existing:
            flash("You already have a demo group.", "success")
            return redirect(url_for("group_detail", group_id=existing["_id"]))
        owner_member = ensure_account_member()
        now = utc_now()
        try:
            group_id = db.groups.insert_one({
                "name": DEMO_GROUP_NAME,
                "description": "Practice planning with fake members. Nothing here is shared.",
                "is_demo": True,
                "demo_expires_at": now + DEMO_GROUP_LIFETIME,
                "owner_account_id": account_id,
                "account_ids": [account_id],
                "account_roles": {str(account_id): "owner"},
                "member_ids": [owner_member["_id"]],
                "created_at": now,
            }).inserted_id
        except DuplicateKeyError:
            existing = active_demo_group(db, account_id)
            if not existing:
                abort(409)
            return redirect(url_for("group_detail", group_id=existing["_id"]))
        fake_ids = seed_demo_members(db, group_id, account_id)
        db.groups.update_one({"_id": group_id}, {"$push": {"member_ids": {"$each": fake_ids}}})
        flash("Demo group created. The other members are fake, so try anything.", "success")
        return redirect(url_for("group_detail", group_id=group_id))

    @app.post("/groups/<group_id>/managed-members")
    @login_required
    def create_managed_member(group_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_permission(group, "manage_members")
        name = managed_member_name(request.form)
        back = redirect(url_for("group_detail", group_id=group["_id"]))
        if not name:
            flash(f"Enter a name of 1 to {MANAGED_NAME_MAX} characters.", "error")
            return back
        if db.users.count_documents({"is_managed": True, "managed_group_id": group["_id"]}) >= MANAGED_MEMBER_LIMIT:
            flash(f"A group can have at most {MANAGED_MEMBER_LIMIT} members without accounts.", "error")
            return back
        normalized = managed_normalized_name(group["_id"], name)
        if db.users.find_one({"is_managed": True, "managed_group_id": group["_id"], "normalized_name": normalized}, {"_id": 1}):
            flash(f"{name} is already in this group.", "error")
            return back
        now = utc_now()
        try:
            member_id = db.users.insert_one({
                "display_name": name,
                "normalized_name": normalized,
                "account_id": current_account_id(),
                "created_by_account_id": current_account_id(),
                "is_managed": True,
                "managed_group_id": group["_id"],
                "created_at": now,
                "updated_at": now,
            }).inserted_id
        except DuplicateKeyError:
            flash(f"{name} is already in this group.", "error")
            return back
        db.groups.update_one({"_id": group["_id"]}, {"$addToSet": {"member_ids": member_id}})
        flash(f"{name} was added. You can now enter their availability.", "success")
        return back

    @app.post("/groups/<group_id>/managed-members/<user_id>/rename")
    @login_required
    def rename_managed_member(group_id, user_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "manage_members")
        member = get_managed_member(group, user_id)
        name = managed_member_name(request.form)
        back = redirect(url_for("group_detail", group_id=group["_id"]))
        if not name:
            flash(f"Enter a name of 1 to {MANAGED_NAME_MAX} characters.", "error")
            return back
        normalized = managed_normalized_name(group["_id"], name)
        clash = db.users.find_one({"is_managed": True, "managed_group_id": group["_id"],
                                   "normalized_name": normalized, "_id": {"$ne": member["_id"]}}, {"_id": 1})
        if clash:
            flash(f"{name} is already in this group.", "error")
            return back
        db.users.update_one({"_id": member["_id"], "is_managed": True},
                            {"$set": {"display_name": name, "normalized_name": normalized, "updated_at": utc_now()}})
        flash(f"Name changed: {name}", "success")
        return back

    @app.post("/groups/<group_id>/demo/reset")
    @login_required
    def reset_demo_group(group_id):
        db = require_database()
        group = get_group(group_id)
        if not group.get("is_demo"):
            abort(404)
        require_group_owner(group)
        clear_demo_group(db, group, delete_group=False)
        owner_member = ensure_account_member()
        fake_ids = seed_demo_members(db, group["_id"], current_account_id())
        db.groups.update_one(
            {"_id": group["_id"], "is_demo": True},
            {"$set": {"member_ids": [owner_member["_id"], *fake_ids]}},
        )
        flash("Demo group reset. Its plans were removed and the fake members restored.", "success")
        return redirect(url_for("group_detail", group_id=group["_id"]))

    @app.get("/members")
    @login_required
    def members():
        return redirect(url_for("users"))

    @app.route("/groups/create", methods=["GET", "POST"])
    @login_required
    def create_group():
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            if not name:
                flash("Group name is required.", "error")
                return render_template("group_create.html", form=request.form), 400
            group_document = {
                "name": name,
                "description": description or None,
                "member_ids": [],
                "created_at": utc_now(),
            }
            if not auth_bypass():
                account_id = current_account_id()
                owner_member = ensure_account_member()
                group_document.update({
                    "owner_account_id": account_id,
                    "account_ids": [account_id],
                    "account_roles": {str(account_id): "owner"},
                    "member_ids": [owner_member["_id"]],
                })
            result = require_database().groups.insert_one(group_document)
            flash(f"{name} was created.", "success")
            return redirect(url_for("group_detail", group_id=result.inserted_id))
        return render_template("group_create.html")

    @app.route("/groups/<group_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_group(group_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "edit_group")
        if request.method == "POST":
            name = request.form.get("name", "").strip()
            description = request.form.get("description", "").strip()
            if not name:
                flash("Group name is required.", "error")
                return render_template("group_edit.html", group=group, form=request.form), 400
            db.groups.update_one(
                {"_id": group["_id"]},
                {"$set": {"name": name, "description": description or None}},
            )
            flash("Group updated successfully.", "success")
            return redirect(url_for("group_detail", group_id=group["_id"]))
        return render_template("group_edit.html", group=group, form=group)

    @app.get("/groups/<group_id>")
    @login_required
    def group_detail(group_id):
        db = require_database()
        group = get_group(group_id)
        member_ids = group.get("member_ids", [])
        members = list(
            db.users.find({"_id": {"$in": member_ids}}).sort(
                "display_name", ASCENDING
            )
        )
        pending_invites = list(db.group_invites.find({
            "group_id": group["_id"], "status": "pending"
        }).sort("created_at", ASCENDING))
        pending_account_ids = [invite["invited_user_id"] for invite in pending_invites]
        pending_accounts = {
            account["_id"]: account
            for account in db.accounts.find({"_id": {"$in": pending_account_ids}})
        }
        pending_invitees = [
            {"invite": invite, "account": pending_accounts.get(invite["invited_user_id"])}
            for invite in pending_invites
            if pending_accounts.get(invite["invited_user_id"])
        ]
        members_by_id = {member["_id"]: member for member in members}
        entries = list(
            db.availability.find({"user_id": {"$in": member_ids}}).sort(
                [("day_order", ASCENDING), ("start_time", ASCENDING)]
            )
        )
        try:
            week_start = date.fromisoformat(request.args.get("week_start", ""))
        except ValueError:
            week_start = date.today()
        week_start -= timedelta(days=week_start.weekday())
        week_dates = [week_start + timedelta(days=index) for index in range(7)]
        calendar_warnings = ensure_group_calendars_fresh(
            group, mode="view", start_date=week_dates[0].isoformat(),
            end_date=week_dates[-1].isoformat(),
        )
        account_by_member = {
            str(member["_id"]): member_account_id(member)
            for member in members
        }
        busy_by_member = calendar_busy_by_member(members)
        plan_conflicts = {str(member["_id"]): [] for member in members}
        member_group_query = {"member_ids": {"$in": member_ids}}
        member_group_ids = [
            item["_id"] for item in db.groups.find(
                member_group_query if group.get("is_demo") else real_groups_only(member_group_query), {"_id": 1}
            )
        ]
        for scheduled_plan in db.plans.find({"group_id": {"$in": member_group_ids}, "status": "scheduled"}):
            scheduled_group = db.groups.find_one({"_id": scheduled_plan["group_id"]}) or {}
            for member in members:
                if member["_id"] in plan_member_ids(scheduled_plan, scheduled_group):
                    interval = effective_plan_interval(scheduled_plan, member["_id"])
                    if interval:
                        plan_conflicts[str(member["_id"])].append(interval)
        availability_rows = []
        for member in members:
            member_days = {}
            for current in week_dates:
                segments = availability_segments_for_date(
                    entries, member["_id"], current,
                    calendar_busy_intervals=busy_by_member[str(member["_id"])],
                    plan_intervals=plan_conflicts[str(member["_id"])],
                    timezone_name=app.config["APP_TIMEZONE"],
                )
                member_days[current.isoformat()] = [
                    {
                        "start_time": segment["start"].strftime("%H:%M"),
                        "end_time": segment["end"].strftime("%H:%M"),
                        "start_minutes": int((segment["start"] - datetime.combine(current, datetime.min.time())).total_seconds() // 60),
                        "duration_minutes": int((segment["end"] - segment["start"]).total_seconds() // 60),
                        "conflicted": segment["conflicted"],
                        "conflict_sources": segment.get("conflict_sources", []),
                    }
                    for segment in segments
                ]
            availability_rows.append({"member": member, "days": member_days})
        baseline_starts = []
        baseline_ends = []
        member_keys = {str(member["_id"]) for member in members}
        displayed_day_names = {current.strftime("%A") for current in week_dates}
        for entry in entries:
            if str(entry.get("user_id")) not in member_keys or entry.get("day") not in displayed_day_names:
                continue
            try:
                baseline_starts.append(parse_time(entry.get("start_time")))
                baseline_ends.append(parse_time(entry.get("end_time")))
            except (TypeError, ValueError):
                continue
        earliest_baseline = min(baseline_starts, default=10 * 60)
        heatmap_start_minutes = max(0, earliest_baseline - 60)
        heatmap_start_minutes -= heatmap_start_minutes % 30
        latest_baseline = max(baseline_ends, default=23 * 60)
        heatmap_end_minutes = min(24 * 60, ((latest_baseline + 60 + 29) // 30) * 30)
        heatmap_end_minutes = max(heatmap_end_minutes, heatmap_start_minutes + 30)
        heatmap_days = group_availability_blocks(
            entries,
            [member["_id"] for member in members],
            week_dates,
            calendar_busy_by_member=busy_by_member,
            plan_conflicts_by_member=plan_conflicts,
            start_minute=heatmap_start_minutes,
            end_minute=heatmap_end_minutes,
            timezone_name=app.config["APP_TIMEZONE"],
        )
        best_availability = []
        for day in week_dates:
            for block in next(item for item in heatmap_days if item["date"] == day.isoformat())["blocks"]:
                best_availability.append({
                    "date": day,
                    "start_minutes": block["start_minutes"],
                    "end_minutes": block["end_minutes"],
                    "available_count": block["available_count"],
                    "total_count": block["total_members"],
                })
        today = date.today()
        # Past days can't be planned, so they only fill the list when the week has nothing left.
        if any(item["date"] >= today for item in best_availability):
            best_availability = [item for item in best_availability if item["date"] >= today]
        best_availability.sort(key=lambda item: (
            -item["available_count"],
            -(item["end_minutes"] - item["start_minutes"]),
            item["date"],
            item["start_minutes"],
        ))
        plans = list(db.plans.find({"group_id": group["_id"]}))
        scheduled_plans = []
        planning_plans = []
        for plan in plans:
            if is_upcoming_schedule(plan):
                plan["rsvp_summary"] = rsvp_summary(
                    plan, plan_members(plan, group, members_by_id)
                )
                scheduled_plans.append(plan)
            elif not has_confirmed_schedule(plan):
                planning_plans.append(plan)
        scheduled_plans.sort(key=lambda item: datetime_sort_value(item["scheduled_start"]))
        planning_plans.sort(
            key=lambda item: datetime_sort_value(item.get("created_at")), reverse=True
        )
        return render_template(
            "group_detail.html",
            group=group,
            members=members,
            availability_days=week_dates,
            calendar_warnings=calendar_warnings,
            week_start=week_start,
            week_end=week_dates[-1],
            previous_week=(week_start - timedelta(days=7)).isoformat(),
            next_week=(week_start + timedelta(days=7)).isoformat(),
            availability_rows=availability_rows,
            heatmap_days=heatmap_days,
            has_heatmap_blocks=any(item["blocks"] for item in heatmap_days),
            best_availability=best_availability[:3],
            heatmap_start_minutes=heatmap_start_minutes,
            heatmap_end_minutes=heatmap_end_minutes,
            scheduled_plans=scheduled_plans,
            planning_plans=planning_plans,
            upcoming_plan_count=len(scheduled_plans),
            can_manage_group=group_is_owner(group),
            can_invite=not group.get("is_demo") and (group_is_owner(group) or has_group_permission(group, "manage_members")),
            can_plan_from_best=has_group_permission(group, "manage_plans"),
            today_date=today,
            pending_invitees=pending_invitees,
            join_link=current_join_link(db, group) if not group.get("is_demo") and (group_is_owner(group) or has_group_permission(group, "manage_members")) else None,
            join_link_expiry_days=JOIN_LINK_EXPIRY_DAYS,
            join_link_use_choices=JOIN_LINK_USE_CHOICES,
            can_assign_roles=group_is_owner(group) and not group.get("is_demo"),
            can_add_managed=not group.get("is_demo") and has_group_permission(group, "manage_members"),
            managed_member_limit=MANAGED_MEMBER_LIMIT,
            managed_name_max=MANAGED_NAME_MAX,
            permissions={
                permission: has_group_permission(group, permission)
                for permission in ADMIN_PERMISSIONS
            },
            current_group_role=group_role(group),
            current_member_id=(
                (db.users.find_one({"linked_account_id": current_account_id()}) or {}).get("_id")
                if not auth_bypass()
                else None
            ),
        )

    @app.post("/groups/<group_id>/members")
    @login_required
    def add_group_member(group_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "manage_members")
        member_id = object_id(request.form.get("user_id"))
        member = get_user(member_id)
        if group.get("is_demo") or has_no_login(member):
            abort(404)
        if member_id in group.get("member_ids", []):
            flash("That member is already in the group.", "error")
        elif member.get("linked_account_id"):
            flash("Use an account invitation to add this user to the group.", "error")
        else:
            # Preserve the ability to keep old, unlinked migration records usable.
            update = {"$addToSet": {"member_ids": member_id}}
            db.groups.update_one({"_id": group["_id"]}, update)
            flash(f"Legacy member {member['display_name']} was added to the group.", "success")
        return redirect(url_for("group_detail", group_id=group_id))

    @app.get("/groups/<group_id>/invitations/search")
    @login_required
    def search_group_invitation_accounts(group_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_permission(group, "manage_members")
        query = request.args.get("q", "").strip()
        if len(query) < 2:
            return jsonify({"results": []})
        accounts = list(
            db.accounts.find(
                {
                    "normalized_username": {"$regex": re.escape(query.casefold())},
                    "_id": {"$ne": current_account_id()},
                },
                {"username": 1},
            ).sort("normalized_username", ASCENDING).limit(10)
        )
        member_account_ids = set(group.get("account_ids", []))
        pending_account_ids = {
            invite["invited_user_id"]
            for invite in db.group_invites.find(
                {"group_id": group["_id"], "status": "pending"},
                {"invited_user_id": 1},
            )
        }
        return jsonify({
            "results": [
                {
                    "id": str(account["_id"]),
                    "username": account["username"],
                    "state": (
                        "member" if account["_id"] in member_account_ids
                        else "pending" if account["_id"] in pending_account_ids
                        else "available"
                    ),
                }
                for account in accounts
            ]
        })

    @app.post("/groups/<group_id>/invitations")
    @login_required
    def invite_group_account(group_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_permission(group, "manage_members")
        username = request.form.get("username", "").strip()
        account = db.accounts.find_one({"normalized_username": username.casefold()})
        if not account:
            if wants_json_response():
                return jsonify({"ok": False, "error": "No account was found for that username."}), 404
            flash("No account was found for that username.", "error")
            return redirect(url_for("group_detail", group_id=group_id))
        account_id = account["_id"]
        response_state = "available"
        claims = request.form.get("claims_member_id", "").strip()
        claimed = None
        if claims:
            # Only a member without an account that is still in this group can be taken over.
            claimed = db.users.find_one({"_id": object_id(claims), "is_managed": True, "managed_group_id": group["_id"]})
            if not claimed or claimed["_id"] not in group.get("member_ids", []):
                abort(404)
        if account_id == current_account_id():
            response_state = "member"
            flash("You are already in this group.", "error")
        elif account_id in group.get("account_ids", []):
            response_state = "member"
            flash("This user is already a member of the group.", "error")
        elif db.group_invites.find_one(
            {"group_id": group["_id"], "invited_user_id": account_id, "status": "pending"}
        ):
            response_state = "pending"
            flash("This user has already been invited.", "error")
        elif claims and db.group_invites.find_one(
            {"group_id": group["_id"], "claims_member_id": claimed["_id"], "status": "pending"}
        ):
            response_state = "available"
            message = f"{claimed['display_name']} already has a pending invitation. Retract it first."
            if wants_json_response():
                return jsonify({"ok": False, "error": message}), 409
            flash(message, "error")
        else:
            invite = {
                "group_id": group["_id"],
                "invited_user_id": account_id,
                "invited_by_user_id": current_account_id(),
                "status": "pending",
                "created_at": utc_now(),
                "responded_at": None,
                "token": None,
            }
            if claims:
                invite.update({"claims_member_id": claimed["_id"], "claims_member_name": claimed["display_name"]})
            try:
                result = db.group_invites.insert_one(invite)
            except DuplicateKeyError:
                flash("This user has already been invited.", "error")
            else:
                response_state = "pending"
                create_notification(
                    db,
                    account_id,
                    GROUP_INVITE,
                    group_id=group["_id"],
                    invite_id=result.inserted_id,
                    actor_user_id=current_account_id(),
                    metadata={
                        "group_name": group.get("name", "Group"),
                        "actor_name": current_user.username,
                        **({"claims_member_name": invite["claims_member_name"]} if claims else {}),
                    },
                )
                flash(f"Invitation sent to {account['username']}"
                      + (f" to take over {invite['claims_member_name']}." if claims else "."), "success")
        if wants_json_response():
            return jsonify({"ok": response_state == "pending", "id": str(account_id), "username": account["username"], "state": response_state})
        return redirect(url_for("group_detail", group_id=group_id))

    def take_over_managed_member(db, group, managed_id, member_id):
        """Give a member without an account's place in this group's plans to a real profile.

        Safe to run twice: once the managed profile is gone, nothing matches.
        Availability entered for the managed profile is deleted; the person's own
        account availability is what counts from now on.
        """
        managed = db.users.find_one({"_id": managed_id, "is_managed": True, "managed_group_id": group["_id"]})
        if not managed:
            return False
        for plan in db.plans.find({"group_id": group["_id"]}):
            update = {}
            invited = plan.get("invited_member_ids")
            if invited is not None and managed_id in invited:
                replaced = [member_id if value == managed_id else value for value in invited]
                update["invited_member_ids"] = list(dict.fromkeys(replaced))
            available = plan.get("scheduled_available_member_ids") or []
            if managed_id in available:
                update["scheduled_available_member_ids"] = list(dict.fromkeys(
                    member_id if value == managed_id else value for value in available))
            rsvps = plan.get("rsvps") or {}
            if str(managed_id) in rsvps:
                moved = dict(rsvps)
                response = moved.pop(str(managed_id))
                moved.setdefault(str(member_id), response)
                update["rsvps"] = moved
            if update:
                db.plans.update_one({"_id": plan["_id"]}, {"$set": update})
        db.groups.update_one({"_id": group["_id"]}, {"$pull": {"member_ids": managed_id}})
        db.availability.delete_many({"user_id": managed_id})
        db.users.delete_one({"_id": managed_id, "is_managed": True})
        db.group_invites.update_many(
            {"group_id": group["_id"], "claims_member_id": managed_id, "status": "pending"},
            {"$set": {"status": "revoked", "responded_at": utc_now()}},
        )
        return True

    def respond_to_group_invitation(invitation_id, status):
        db = require_database()
        invite = db.group_invites.find_one({"_id": object_id(invitation_id)})
        if not invite or invite.get("invited_user_id") != current_account_id():
            abort(404)
        if invite.get("status") != "pending":
            if wants_json_response():
                return jsonify({"ok": False, "error": "That invitation is no longer available."}), 409
            flash("This invitation has already been answered.", "error")
            return redirect(url_for("dashboard"))
        group = db.groups.find_one({"_id": invite.get("group_id")})
        if not group:
            db.group_invites.update_one(
                {"_id": invite["_id"], "status": "pending"},
                {"$set": {"status": "declined", "responded_at": utc_now()}},
            )
            if wants_json_response():
                return jsonify({"ok": False, "error": "That invitation is no longer available."}), 409
            flash("That group no longer exists.", "error")
            return redirect(url_for("dashboard"))
        result = db.group_invites.update_one(
            {"_id": invite["_id"], "invited_user_id": current_account_id(), "status": "pending"},
            {"$set": {"status": status, "responded_at": utc_now()}},
        )
        if result.modified_count != 1:
            if wants_json_response():
                return jsonify({"ok": False, "error": "That invitation is no longer available."}), 409
            flash("This invitation has already been answered.", "error")
            return redirect(url_for("dashboard"))
        if status == "accepted":
            member = ensure_account_member()
            db.groups.update_one(
                {"_id": group["_id"], "account_ids": {"$ne": current_account_id()}},
                {"$addToSet": {"member_ids": member["_id"], "account_ids": current_account_id()},
                 "$set": {f"account_roles.{current_account_id()}": "member"}},
            )
            if invite.get("claims_member_id"):
                take_over_managed_member(db, group, invite["claims_member_id"], member["_id"])
        notification = db.notifications.find_one({
            "invite_id": invite["_id"],
            "recipient_user_id": current_account_id(),
            "status": {"$ne": "resolved"},
        })
        if notification:
            resolve_notification(db, notification["_id"], current_account_id())
        if status == "accepted":
            flash(f"You joined {group['name']}.", "success")
        else:
            flash("Invitation declined.", "success")
        if wants_json_response():
            return jsonify({"ok": True, "status": status, "unread_count": unread_count(db, current_account_id())})
        return redirect(url_for("dashboard"))

    @app.post("/invitations/<invitation_id>/accept")
    @login_required
    def accept_group_invitation(invitation_id):
        return respond_to_group_invitation(invitation_id, "accepted")

    @app.post("/invitations/<invitation_id>/decline")
    @login_required
    def decline_group_invitation(invitation_id):
        return respond_to_group_invitation(invitation_id, "declined")

    @app.post("/groups/<group_id>/invitations/<invitation_id>/retract")
    @login_required
    def retract_group_invitation(group_id, invitation_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "manage_members")
        invite = db.group_invites.find_one({
            "_id": object_id(invitation_id), "group_id": group["_id"]
        })
        if not invite:
            abort(404)
        result = db.group_invites.update_one(
            {"_id": invite["_id"], "group_id": group["_id"], "status": "pending"},
            {"$set": {"status": "revoked", "responded_at": utc_now()}},
        )
        if result.modified_count:
            notification = db.notifications.find_one({
                "invite_id": invite["_id"],
                "status": {"$ne": "resolved"},
            })
            if notification:
                resolve_notification(db, notification["_id"], notification["recipient_user_id"])
            flash("Invitation retracted.", "success")
        else:
            flash("That invitation is no longer pending.", "error")
        return redirect(url_for("group_detail", group_id=group["_id"]))

    def join_link_hash(token):
        return hashlib.sha256(str(token).encode()).hexdigest()

    def join_link_url(token):
        base = (app.config.get("APP_BASE_URL") or "").rstrip("/")
        if base:
            return f"{base}{url_for('join_group_link', token=token)}"
        return url_for("join_group_link", token=token, _external=True)

    def aware(value):
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value

    def join_link_usable(link):
        expires_at = aware(link.get("expires_at"))
        return bool(
            link.get("status") == "active"
            and expires_at and expires_at > utc_now()
            and link.get("uses", 0) < link.get("max_uses", 0)
        )

    def current_join_link(db, group):
        link = db.group_join_links.find_one({"group_id": group["_id"], "status": "active"})
        if not link:
            return None
        try:
            token = decrypt_calendar_secret(link["token_encrypted"])
        except (ValueError, KeyError):
            return None
        return {
            "url": join_link_url(token),
            "expires_at": aware(link["expires_at"]),
            "uses": link.get("uses", 0),
            "max_uses": link.get("max_uses", 0),
            "usable": join_link_usable(link),
        }

    def lookup_join_link(db, token):
        """The link and its group when the link can still be used; otherwise nothing."""
        link = db.group_join_links.find_one({"token_hash": join_link_hash(token)})
        if not link or not join_link_usable(link):
            return None, None
        group = db.groups.find_one({"_id": link["group_id"]})
        if not group or group.get("is_demo"):
            return None, None
        return link, group

    def join_link_invalid_page():
        session.pop("pending_join", None)
        return render_template("join_link.html", state="invalid"), 404

    @app.post("/groups/<group_id>/join-link")
    @login_required
    def create_group_join_link(group_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_permission(group, "manage_members")
        try:
            days = int(request.form.get("expires_days", "7"))
            uses = int(request.form.get("max_uses", "25"))
        except ValueError:
            abort(400)
        if days not in JOIN_LINK_EXPIRY_DAYS or uses not in JOIN_LINK_USE_CHOICES:
            abort(400)
        now = utc_now()
        # A new link retires the old one, so a leaked link can be shut off.
        db.group_join_links.update_many(
            {"group_id": group["_id"], "status": "active"},
            {"$set": {"status": "revoked", "revoked_at": now}},
        )
        token = secrets.token_urlsafe(24)
        try:
            db.group_join_links.insert_one({
                "group_id": group["_id"],
                "created_by_account_id": current_account_id(),
                "token_hash": join_link_hash(token),
                "token_encrypted": encrypt_calendar_secret(token),
                "status": "active",
                "uses": 0,
                "max_uses": uses,
                "created_at": now,
                "expires_at": now + timedelta(days=days),
            })
        except DuplicateKeyError:
            flash("Another link was just made for this group. Please try again.", "error")
        else:
            db.group_join_links.delete_many(
                {"group_id": group["_id"], "status": "revoked", "revoked_at": {"$lt": now - timedelta(days=30)}}
            )
            flash("Invite link created. Anyone with it can join as a member until it expires or runs out.", "success")
        return redirect(url_for("group_detail", group_id=group["_id"]))

    @app.post("/groups/<group_id>/join-link/revoke")
    @login_required
    def revoke_group_join_link(group_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_permission(group, "manage_members")
        result = db.group_join_links.update_many(
            {"group_id": group["_id"], "status": "active"},
            {"$set": {"status": "revoked", "revoked_at": utc_now()}},
        )
        flash("Invite link turned off." if result.modified_count else "There was no active invite link.", "success")
        return redirect(url_for("group_detail", group_id=group["_id"]))

    @app.get("/join/<token>")
    def join_group_link(token):
        db = require_database()
        link, group = lookup_join_link(db, token)
        if not link:
            return join_link_invalid_page()
        account_id = current_account_id()
        if account_id and (group.get("owner_account_id") == account_id or account_id in group.get("account_ids", [])):
            session.pop("pending_join", None)
            flash("You are already in this group.", "success")
            return redirect(url_for("group_detail", group_id=group["_id"]))
        if not account_id:
            # Remembered so signing in or up comes back here; the person still has to confirm.
            session["pending_join"] = token
        return render_template("join_link.html", state="ready", group_name=group.get("name", "a group"), token=token)

    @app.post("/join/<token>")
    @login_required
    def confirm_join_group_link(token):
        db = require_database()
        link, group = lookup_join_link(db, token)
        if not link:
            return join_link_invalid_page()
        account_id = current_account_id()
        session.pop("pending_join", None)
        if group.get("owner_account_id") == account_id or account_id in group.get("account_ids", []):
            flash("You are already in this group.", "success")
            return redirect(url_for("group_detail", group_id=group["_id"]))
        claimed = db.group_join_links.find_one_and_update(
            {"_id": link["_id"], "status": "active", "expires_at": {"$gt": utc_now()}, "uses": {"$lt": link["max_uses"]}},
            {"$inc": {"uses": 1}},
        )
        if not claimed:
            return join_link_invalid_page()
        member = ensure_account_member()
        result = db.groups.update_one(
            {"_id": group["_id"], "account_ids": {"$ne": account_id}},
            {"$addToSet": {"member_ids": member["_id"], "account_ids": account_id},
             "$set": {f"account_roles.{account_id}": "member"}},
        )
        if result.modified_count != 1:
            db.group_join_links.update_one({"_id": link["_id"]}, {"$inc": {"uses": -1}})
        flash(f"You joined {group['name']}.", "success")
        return redirect(url_for("group_detail", group_id=group["_id"]))

    @app.post("/notifications/read")
    @login_required
    def mark_notifications_read():
        db = require_database()
        db.notifications.update_many(
            {"recipient_user_id": current_account_id(), "read_at": None},
            {"$set": {"read_at": utc_now()}},
        )
        return jsonify({"ok": True, "unread_count": unread_count(db, current_account_id())})

    @app.post("/api/notifications/mark-read")
    @login_required
    def mark_selected_notifications_read():
        db = require_database()
        ids = request.get_json(silent=True) or {}
        selected = ids.get("ids", [])
        object_ids = []
        for value in selected:
            try:
                object_ids.append(ObjectId(value))
            except (InvalidId, TypeError):
                continue
        db.notifications.update_many(
            {"_id": {"$in": object_ids}, "recipient_user_id": current_account_id()},
            {"$set": {"read_at": utc_now()}},
        )
        return jsonify({"ok": True, "unread_count": unread_count(db, current_account_id())})

    @app.post("/api/notifications/delete")
    @login_required
    def delete_selected_notifications():
        db = require_database()
        payload = request.get_json(silent=True) or {}
        selected = payload.get("ids", [])
        object_ids = []
        for value in selected:
            try:
                object_ids.append(ObjectId(value))
            except (InvalidId, TypeError):
                continue
        db.notifications.delete_many(
            {"_id": {"$in": object_ids}, "recipient_user_id": current_account_id()}
        )
        return jsonify({"ok": True, "unread_count": unread_count(db, current_account_id())})

    @app.delete("/api/notifications/<notification_id>")
    @login_required
    def delete_notification(notification_id):
        db = require_database()
        result = db.notifications.delete_one({
            "_id": object_id(notification_id),
            "recipient_user_id": current_account_id(),
        })
        if not result.deleted_count:
            abort(404)
        return jsonify({"ok": True, "unread_count": unread_count(db, current_account_id())})

    def notification_payload(notification):
        metadata = notification.get("metadata", {})
        payload = {
            "id": str(notification["_id"]),
            "type": notification.get("type"),
            "read": bool(notification.get("read_at")),
            "status": notification.get("status", "unresolved"),
            "created_at": notification.get("created_at").isoformat() if notification.get("created_at") else "",
            "group_name": metadata.get("group_name", "Group invitation"),
            "actor_name": metadata.get("actor_name", "Someone"),
            "claims_member_name": metadata.get("claims_member_name", ""),
            "plan_title": metadata.get("plan_title", "Scheduled plan"),
            "scheduled_start": metadata.get("scheduled_start", ""),
            "scheduled_end": metadata.get("scheduled_end", ""),
            "message": metadata.get("message", "") if notification.get("type") == "SECURITY_CHANGE" else "",
            "invite_id": str(notification["invite_id"]) if notification.get("invite_id") else None,
            "plan_id": str(notification["plan_id"]) if notification.get("plan_id") else None,
            "group_id": str(notification["group_id"]) if notification.get("group_id") else None,
        }
        if notification.get("invite_id"):
            invite = require_database().group_invites.find_one({"_id": notification["invite_id"]})
            payload["invite_status"] = invite.get("status") if invite else "revoked"
        return payload

    @app.get("/api/notifications")
    @login_required
    def api_notifications():
        db = require_database()
        items = get_user_notifications(db, current_account_id())
        return jsonify({
            "notifications": [notification_payload(item) for item in items],
            "unread_count": unread_count(db, current_account_id()),
        })

    @app.get("/api/notifications/summary")
    @login_required
    def api_notification_summary():
        db = require_database()
        latest = latest_user_notification(db, current_account_id())
        return jsonify({
            "unread_count": unread_count(db, current_account_id()),
            "latest_created_at": latest.get("created_at").isoformat() if latest and latest.get("created_at") else None,
        })

    @app.post("/notifications/<notification_id>/rsvp")
    @login_required
    def notification_rsvp(notification_id):
        db = require_database()
        notification = db.notifications.find_one({
            "_id": object_id(notification_id),
            "recipient_user_id": current_account_id(),
            "type": PLAN_SCHEDULED,
            "status": {"$ne": "resolved"},
        })
        if not notification or not notification.get("plan_id"):
            if wants_json_response():
                return jsonify({"ok": False, "error": "You already responded to this plan. Refresh to see it."}), 409
            abort(404)
        plan = get_plan(notification["plan_id"])
        group = db.groups.find_one({"_id": plan["group_id"]})
        member = db.users.find_one({
            "$or": [
                {"linked_account_id": current_account_id()},
                {"account_id": current_account_id()},
            ],
            "_id": {"$in": plan_member_ids(plan, group)},
        })
        if not member:
            abort(403)
        status = request.form.get("status", "").strip()
        if status not in {"attending", "not_attending"}:
            abort(400)
        response = {"status": status, "updated_at": utc_now()}
        db.plans.update_one(
            {"_id": plan["_id"]},
            {"$set": {f"rsvps.{member['_id']}": response}},
        )
        resolve_notification(db, notification["_id"], current_account_id())
        conflict = status == "attending" and bool(get_user_plan_conflicts(plan, member["_id"]))
        if wants_json_response():
            return jsonify({"ok": True, "status": status, "conflict": conflict,
                            "unread_count": unread_count(db, current_account_id())})
        if conflict:
            flash("Your RSVP was saved, but it conflicts with another scheduled plan.", "error")
        else:
            flash("RSVP updated successfully.", "success")
        return redirect(url_for("dashboard"))

    @app.post("/groups/<group_id>/members/<user_id>/role")
    @login_required
    def update_group_member_role(group_id, user_id):
        db = require_database()
        group = get_group(group_id)
        if group.get("is_demo"):
            abort(404)
        require_group_owner(group)
        member = db.users.find_one({"_id": object_id(user_id)})
        if not member or member["_id"] not in group.get("member_ids", []):
            abort(404)
        target_account_id = member.get("linked_account_id")
        if not target_account_id or target_account_id == group.get("owner_account_id"):
            abort(403)
        role = request.form.get("role", "member").strip().lower()
        if role not in {"member", "admin"}:
            abort(400)
        permissions = [
            permission
            for permission in request.form.getlist("permissions")
            if permission in ADMIN_PERMISSIONS
        ]
        update = {"$set": {f"account_roles.{target_account_id}": role}}
        if role == "admin":
            update["$set"][f"admin_permissions.{target_account_id}"] = permissions
        else:
            update["$unset"] = {f"admin_permissions.{target_account_id}": ""}
        db.groups.update_one({"_id": group["_id"]}, update)
        flash(f"{member['display_name']} is now a {role}.", "success")
        return redirect(url_for("group_detail", group_id=group_id))

    @app.post("/groups/<group_id>/members/<user_id>/remove")
    @login_required
    def remove_group_member(group_id, user_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "manage_members")
        member = db.users.find_one({"_id": object_id(user_id)})
        if not member or member["_id"] not in group.get("member_ids", []):
            abort(404)
        if member.get("is_managed"):
            if member.get("managed_group_id") != group["_id"]:
                abort(404)
            delete_managed_member(db, group, member)
            flash(f"{member['display_name']} was removed and their availability deleted.", "success")
            return redirect(url_for("group_detail", group_id=group_id))
        if member.get("linked_account_id") == group.get("owner_account_id"):
            flash("The group owner cannot be removed.", "error")
        elif (
            not group_is_owner(group)
            and group_role(group, member.get("linked_account_id")) == "admin"
        ):
            flash("Admins cannot remove another admin.", "error")
        else:
            update = {"$pull": {"member_ids": member["_id"]}}
            linked_account_id = member.get("linked_account_id")
            if linked_account_id:
                update["$pull"]["account_ids"] = linked_account_id
                update["$unset"] = {f"account_roles.{linked_account_id}": ""}
            db.groups.update_one({"_id": group["_id"]}, update)
            flash(f"{member['display_name']} was removed from the group.", "success")
        return redirect(url_for("group_detail", group_id=group_id))

    @app.post("/groups/<group_id>/delete")
    @login_required
    def delete_group(group_id):
        db = require_database()
        group = get_group(group_id)
        require_group_owner(group)
        if group.get("is_demo"):
            clear_demo_group(db, group)
            flash("Demo group deleted.", "success")
            return redirect(url_for("groups"))
        managed_ids = [item["_id"] for item in db.users.find(
            {"is_managed": True, "managed_group_id": group["_id"]}, {"_id": 1}
        )]
        db.plans.delete_many({"group_id": group["_id"]})
        db.availability.delete_many({"user_id": {"$in": managed_ids}})
        db.users.delete_many({"_id": {"$in": managed_ids}, "is_managed": True})
        db.groups.delete_one({"_id": group["_id"]})
        flash("Group deleted successfully.", "success")
        return redirect(url_for("groups"))

    @app.route("/users/<user_id>/availability", methods=["GET", "POST"])
    @login_required
    def member_availability(user_id):
        db = require_database()
        user = get_user(user_id)
        if not member_can_manage(user):
            abort(403)
        return_to, return_label = availability_return_context()
        editor_state = availability_editor_state()
        if request.method == "POST":
            # One window can be repeated on several days (a drag across the chart). Every day is
            # checked before anything is saved, so a bad day never leaves a half-created set.
            days = list(dict.fromkeys(day.strip() for day in request.form.getlist("day")))
            if len(days) > len(DAY_ORDER):
                values, error = None, "Please choose a valid day of the week."
            else:
                checked = [validate_availability(request.form, day) for day in days or [""]]
                error = next((message for _values, message in checked if message), None)
                values = checked[0][0] if not error else None
            if error:
                if wants_json_response():
                    return jsonify({"error": error}), 400
                flash(error, "error")
            else:
                now = utc_now()
                documents = [
                    {**day_values, "user_id": user["_id"], "created_at": now, "updated_at": now}
                    for day_values, _message in checked
                ]
                inserted = db.availability.insert_many(documents).inserted_ids
                entries = [
                    {
                        "id": str(entry_id),
                        "day": document["day"],
                        "start_time": document["start_time"],
                        "end_time": document["end_time"],
                    }
                    for entry_id, document in zip(inserted, documents)
                ]
                if wants_json_response():
                    return jsonify({"entry": entries[0], "entries": entries})
                flash(
                    "Availability window added." if len(entries) == 1 else f"Availability window added on {len(entries)} days.",
                    "success",
                )
            return redirect(url_for(
                "member_availability",
                user_id=user_id,
                return_to=return_to,
                selected_day=editor_state["selected_day"],
                start_time=values["start_time"] if not error else editor_state["start_time"],
                end_time=values["end_time"] if not error else editor_state["end_time"],
            ))

        entries = list(
            db.availability.find({"user_id": user["_id"]}).sort(
                [("day_order", ASCENDING), ("start_time", ASCENDING)]
            )
        )
        zone = ZoneInfo(app.config["APP_TIMEZONE"])
        try:
            week_start = date.fromisoformat(request.args.get("week_start", ""))
        except ValueError:
            week_start = utc_now().astimezone(zone).date()
        week_start -= timedelta(days=week_start.weekday())
        week_dates = [week_start + timedelta(days=index) for index in range(7)]
        linked_account_id = user.get("linked_account_id")
        calendar_warnings = ensure_calendar_fresh(
            linked_account_id, mode="view",
            start=datetime.combine(week_dates[0], datetime.min.time(), zone).astimezone(timezone.utc),
            end=datetime.combine(week_dates[-1] + timedelta(days=1), datetime.min.time(), zone).astimezone(timezone.utc),
        ) if linked_account_id else []
        connections = list(db.calendar_connections.find({
            "account_id": linked_account_id,
            "provider": {"$in": ["google", "ical"]},
            "$or": [{"sync_status": "connected"}, {"last_synced_at": {"$exists": True}}],
        })) if linked_account_id else []
        calendar_sources = []
        busy_intervals = []
        source_name_counts = {}
        for connection in connections:
            busy_intervals.extend(connection.get("busy_intervals", []))
            show_names = auth_bypass() or linked_account_id == current_account_id()
            if connection.get("provider") == "google":
                try:
                    chosen = decrypt_calendar_secret(connection["secret_ciphertext"]).get("selected_calendars", [])
                except (KeyError, ValueError):
                    chosen = []
                source_intervals = [item.get("busy_intervals", []) for item in connection.get("busy_sources", [])]
                if not source_intervals:
                    source_intervals = [connection.get("busy_intervals", [])]
                names = [item.get("name", "Google Calendar") for item in chosen] or ["Google Calendar"]
            else:
                source_intervals = [connection.get("busy_intervals", [])]
                names = [connection.get("display_name") or "iCal calendar"]
            for index, intervals in enumerate(source_intervals):
                provider = connection["provider"]
                fallback = "Google Calendar" if provider == "google" else "iCal calendar"
                name = (names[index] or fallback).strip() if show_names and index < len(names) else "Connected calendar"
                name = name or fallback
                source_name_counts[name] = source_name_counts.get(name, 0) + 1
                name = f"{name} ({source_name_counts[name]})" if source_name_counts[name] > 1 else name
                label = f"Google Calendar · {name}" if show_names and provider == "google" and name != "Google Calendar" else name
                calendar_sources.append({
                    "id": f"{connection['_id']}-{index}",
                    "name": name,
                    "provider": provider,
                    "display_label": label,
                    "busy_label": f"BUSY ({label})",
                    "color": len(calendar_sources) % 6,
                    "days": {
                        current.isoformat(): [{
                            "start_minutes": start.hour * 60 + start.minute,
                            "end_minutes": end.hour * 60 + end.minute if end.date() == current else 1440,
                        } for start, end in calendar_busy_for_date(
                            intervals, current, app.config["APP_TIMEZONE"]
                        )]
                        for current in week_dates
                    },
                })
        effective_days = [
            {"date": current, "windows": effective_availability_for_date(
                entries, user["_id"], current,
                calendar_busy_intervals=busy_intervals,
                timezone_name=app.config["APP_TIMEZONE"],
            )}
            for current in week_dates
        ]
        return render_template(
            "member_availability.html",
            user=user,
            entries=entries,
            effective_days=effective_days,
            calendar_sources=calendar_sources,
            calendar_warnings=calendar_warnings,
            previous_week=(week_start - timedelta(days=7)).isoformat(),
            next_week=(week_start + timedelta(days=7)).isoformat(),
            week_start=week_start,
            week_end=week_dates[-1],
            days=DAYS,
            return_to=return_to,
            return_label=return_label,
            editor_state=editor_state,
            can_edit_availability=member_can_manage(user),
        )

    @app.post("/users/<user_id>/availability/bulk-edit")
    @login_required
    def bulk_edit_availability(user_id):
        db = require_database()
        user = get_user(user_id)
        if not member_can_manage(user):
            abort(403)
        return_to, _return_label = availability_return_context()
        try:
            changes = json.loads(request.form.get("availability_payload", "[]"))
        except json.JSONDecodeError:
            changes = None
        if not isinstance(changes, list) or len(changes) > 100:
            if wants_json_response():
                return jsonify({"error": "Availability changes could not be read."}), 400
            flash("Availability changes could not be read.", "error")
            return redirect(url_for("member_availability", user_id=user_id, return_to=return_to))

        existing = {
            str(entry["_id"]): entry
            for entry in db.availability.find({"user_id": user["_id"]})
        }
        changes_to_apply = []
        for change in changes:
            if not isinstance(change, dict) or not isinstance(change.get("id"), str) or change["id"] not in existing:
                if wants_json_response():
                    return jsonify({"error": "One of the availability windows could not be found."}), 400
                flash("One of the availability windows could not be found.", "error")
                return redirect(url_for("member_availability", user_id=user_id, return_to=return_to))
            entry = existing[change["id"]]
            if change.get("deleted"):
                changes_to_apply.append(("delete", entry["_id"], None))
                continue
            values, error = validate_availability_values(
                entry["day"],
                change.get("start_time", ""),
                change.get("end_time", ""),
            )
            if error:
                if wants_json_response():
                    return jsonify({"error": error}), 400
                flash(error, "error")
                return redirect(url_for("member_availability", user_id=user_id, return_to=return_to))
            values["updated_at"] = utc_now()
            changes_to_apply.append(("update", entry["_id"], values))
        # Validate the entire session before changing any document so invalid
        # input never leaves a partially edited weekly schedule.
        for operation, entry_id, values in changes_to_apply:
            if operation == "delete":
                db.availability.delete_one({"_id": entry_id})
            else:
                db.availability.update_one({"_id": entry_id}, {"$set": values})
        if changes_to_apply:
            if wants_json_response():
                return jsonify({"ok": True})
            flash("Availability changes saved.", "success")
        elif wants_json_response():
            return jsonify({"ok": True})
        return redirect(url_for("member_availability", user_id=user_id, return_to=return_to))

    @app.post("/availability/<availability_id>/edit")
    @login_required
    def edit_availability(availability_id):
        db = require_database()
        entry_id = object_id(availability_id)
        entry = db.availability.find_one({"_id": entry_id, "user_id": {"$exists": True}})
        if not entry:
            abort(404)
        user = get_user(entry["user_id"])
        if not member_can_manage(user):
            abort(403)
        values, error = validate_availability(request.form)
        if error:
            if wants_json_response():
                return jsonify({"error": error}), 400
            flash(error, "error")
        else:
            values["updated_at"] = utc_now()
            db.availability.update_one({"_id": entry_id}, {"$set": values})
            if wants_json_response():
                return jsonify({
                    "entry": {
                        "id": str(entry_id),
                        "day": values["day"],
                        "start_time": values["start_time"],
                        "end_time": values["end_time"],
                    }
                })
            flash("Availability window updated.", "success")
        return_to, _return_label = availability_return_context()
        return redirect(url_for("member_availability", user_id=entry["user_id"], return_to=return_to))

    @app.post("/availability/<availability_id>/delete")
    @login_required
    def delete_availability(availability_id):
        db = require_database()
        entry = db.availability.find_one({"_id": object_id(availability_id), "user_id": {"$exists": True}})
        if not entry:
            abort(404)
        user = get_user(entry["user_id"])
        if not member_can_manage(user):
            abort(403)
        db.availability.delete_one({"_id": entry["_id"]})
        if wants_json_response():
            return jsonify({"ok": True, "id": str(entry["_id"])})
        flash("Availability window deleted.", "success")
        return_to, _return_label = availability_return_context()
        return redirect(url_for("member_availability", user_id=entry["user_id"], return_to=return_to))

    PREVIEW_SORTS = ("people", "longest", "soonest")

    def default_plan_form(group_size):
        """Starting values so Create plan shows suggested times before anything is typed (dates are optional)."""
        return {
            "title": "", "start_date": "", "end_date": "",
            "duration_minutes": "60", "minimum_attendance": str(max(1, (group_size + 1) // 2)),
        }

    def prefill_from_best_time(args, group_size):
        """Starting values for the create-plan form from a chosen best-availability block."""
        try:
            day = parse_date(args.get("date", ""))
            start = normalize_time_text(args.get("start", ""))
            end = normalize_time_text(args.get("end", ""))
            start_minutes, end_minutes = parse_time(start), parse_time(end)
        except (TypeError, ValueError):
            return None
        if end_minutes <= start_minutes:
            return None
        try:
            attending = int(args.get("attending", "1"))
        except ValueError:
            attending = 1
        length = end_minutes - start_minutes
        return {
            "title": "",
            "start_date": day.isoformat(),
            "end_date": day.isoformat(),
            "earliest_time": start,
            "latest_time": end,
            "duration_minutes": str(min(length, 120)),
            "minimum_attendance": str(max(1, min(attending, group_size))),
        }

    @app.route("/groups/<group_id>/plans/create", methods=["GET", "POST"])
    @login_required
    def create_plan(group_id):
        db = require_database()
        group = get_group(group_id)
        require_group_permission(group, "manage_plans")
        group_size = len(group.get("member_ids", []))
        if request.method == "POST":
            values, errors, field_errors = validate_plan_form(request.form, group_size)
            if errors:
                for error in errors:
                    flash(error, "error")
                return render_template("plan_create.html", group=group, form=request.form, default_search_days=DEFAULT_SEARCH_DAYS), 400

            values.update({
                "group_id": group["_id"],
                "invited_member_ids": list(group.get("member_ids", [])),
                "status": "planning",
                "matches": [],
                "created_at": utc_now(),
            })
            result = db.plans.insert_one(values)
            values["_id"] = result.inserted_id
            try:
                matches = refresh_plan_matches(values, group)
            except ValueError as exc:
                app.logger.warning("Unable to generate initial matches: %s", exc)
                flash(str(exc), "error")
            else:
                picked = (request.form.get("pick_date", ""), request.form.get("pick_start", ""), request.form.get("pick_end", ""))
                if all(picked):
                    plan = db.plans.find_one({"_id": result.inserted_id})
                    index = next((i for i, item in enumerate(plan.get("matches", []))
                                  if (item.get("date"), item.get("start_time"), item.get("end_time")) == picked), None)
                    if index is not None:
                        return perform_schedule(db, plan, group, str(index), request.form.get("pick_shorter_ok") == "yes")
                    flash("Plan created, but that time is no longer available. Review the updated options.", "error")
                    return redirect(url_for("plan_detail", plan_id=result.inserted_id))
                flash("Plan created. The best available times are ready to review." if matches
                      else "Plan created. No times meet the current requirements yet.", "success")
            return redirect(url_for("plan_detail", plan_id=result.inserted_id))
        form = prefill_from_best_time(request.args, group_size) or default_plan_form(group_size)
        return render_template("plan_create.html", group=group, form=form, default_search_days=DEFAULT_SEARCH_DAYS)

    @app.post("/groups/<group_id>/schedule-preview")
    @login_required
    def schedule_preview(group_id):
        group = get_group(group_id)
        require_group_permission(group, "manage_plans")
        preview_plan = None
        preview_plan_id = request.form.get("plan_id", "").strip()
        if preview_plan_id:
            preview_plan = require_database().plans.find_one({
                "_id": object_id(preview_plan_id), "group_id": group["_id"],
            })
            if not preview_plan:
                abort(404)
        member_ids = plan_member_ids(preview_plan, group) if preview_plan else group.get("member_ids", [])
        values, errors, field_errors = validate_plan_form(
            request.form, len(member_ids), require_title=False
        )
        if errors:
            return jsonify({"success": False, "errors": errors, "field_errors": field_errors, "results": []}), 400
        try:
            values["invited_member_ids"] = list(member_ids)
            sort = request.form.get("sort", "people")
            matches = calculate_matches(
                group, values, exclude_plan_id=preview_plan["_id"] if preview_plan else None,
                sort=sort if sort in PREVIEW_SORTS else "people",
            )
        except ValueError as exc:
            return jsonify({"success": False, "errors": [str(exc)], "results": []}), 400
        results = [
            {
                "date": match["date"],
                "day": match["day"],
                "start": match["start_time"],
                "end": match["end_time"],
                "attendance": match["attendance_count"],
                "group_size": match["total_members"],
                "exact_match": match["is_exact"],
                "available_duration_minutes": match["available_duration_minutes"],
                "window_minutes": match.get("window_minutes", match["available_duration_minutes"]),
            }
            for match in matches
        ]
        return jsonify({"success": True, "results": results, "diagnostic": values.pop("_match_diagnostic", None),
                        "calendar_warnings": values.pop("_calendar_warnings", [])})

    @app.get("/plans/<plan_id>")
    @login_required
    def plan_detail(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        group_members = list(
            db.users.find({
                "_id": {"$in": group.get("member_ids", [])},
            }).sort("display_name", ASCENDING)
        )
        members_by_id = {member["_id"]: member for member in group_members}
        members = plan_members(plan, group, members_by_id)
        participant_ids = set(plan_member_ids(plan, group))
        eligible_invitees = [
            member for member in group_members if member["_id"] not in participant_ids
        ]
        if (not has_confirmed_schedule(plan) and not plan.get("matches")
                and (not plan.get("matches_generated_at") or "match_diagnostic" not in plan)):
            try:
                refresh_plan_matches(plan, group)
            except ValueError as exc:
                flash(f"Scheduling options could not be generated: {exc}", "error")
        member_map = {str(member["_id"]): member for member in members}
        current_member_id = (
            (db.users.find_one({"linked_account_id": current_account_id()}) or {}).get("_id")
            if not auth_bypass()
            else None
        )
        rsvp = rsvp_summary(plan, members)
        conflicts = (
            get_user_plan_conflicts(plan, current_member_id)
            if current_member_id and has_confirmed_schedule(plan)
            else []
        )
        return render_template(
            "plan_detail.html",
            plan=plan,
            group=group,
            member_map=member_map,
            rsvp=rsvp,
            current_rsvp_row=next(
                (row for row in rsvp["rows"] if row["member"]["_id"] == current_member_id), None
            ),
            eligible_invitees=eligible_invitees,
            event_time_options=event_time_options(plan),
            rsvp_time_defaults=rsvp_time_defaults(plan),
            can_manage_group=has_group_permission(group, "manage_plans"),
            can_edit_member_rsvp=has_group_permission(group, "edit_member_rsvp"),
            current_member_id=current_member_id,
            conflicts=conflicts,
        )

    @app.route("/plans/<plan_id>/edit", methods=["GET", "POST"])
    @login_required
    def edit_plan(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        require_group_permission(group, "manage_plans")

        if request.method == "POST":
            values, errors, field_errors = validate_plan_form(request.form, len(plan_member_ids(plan, group)))
            if errors:
                for error in errors:
                    flash(error, "error")
                return render_template("plan_edit.html", plan=plan, group=group, form=request.form), 400

            scheduling_fields = (
                "start_date", "end_date", "duration_minutes", "minimum_attendance",
                "earliest_time", "latest_time",
            )
            constraints_changed = any(plan.get(field) != values[field] for field in scheduling_fields)
            update = {"$set": values}
            if constraints_changed:
                update["$set"].update({"status": "planning", "matches": []})
                update["$unset"] = {"match_type": "", "matches_generated_at": "", "match_diagnostic": ""}
                update["$unset"].update(clear_scheduled_fields())
            db.plans.update_one({"_id": plan["_id"]}, update)
            picked = (request.form.get("pick_date", ""), request.form.get("pick_start", ""), request.form.get("pick_end", ""))
            if all(picked):
                saved = db.plans.find_one({"_id": plan["_id"]})
                try:
                    refresh_plan_matches(saved, group)
                except ValueError as exc:
                    flash(str(exc), "error")
                    return redirect(url_for("plan_detail", plan_id=plan["_id"]))
                index = next((i for i, item in enumerate(saved.get("matches", []))
                              if (item.get("date"), item.get("start_time"), item.get("end_time")) == picked), None)
                if index is not None:
                    return perform_schedule(db, saved, group, str(index), request.form.get("pick_shorter_ok") == "yes")
                flash("Plan saved, but that time is no longer available. Review the updated options.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            if constraints_changed:
                flash("Plan updated. Scheduling requirements changed, so select a new time.", "success")
            else:
                flash("Plan updated successfully.", "success")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))

        return render_template("plan_edit.html", plan=plan, group=group, form=plan)

    def perform_schedule(db, plan, group, match_index_text, confirm_shorter):
        """Confirm one of the plan's matches as its time; the caller has checked manage_plans."""
        try:
            ensure_group_calendars_fresh(
                group, "scheduling", plan["start_date"], plan["end_date"],
                member_ids=plan_member_ids(plan, group),
            )
        except CalendarUnavailableError as exc:
            flash(str(exc), "error")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))
        try:
            match_index = int(match_index_text)
            if match_index < 0:
                raise IndexError
            match = plan.get("matches", [])[match_index]
        except (TypeError, ValueError, IndexError):
            abort(404)

        participant_ids = plan_member_ids(plan, group)
        participants = list(db.users.find({"_id": {"$in": participant_ids}},
                                          {"linked_account_id": 1, "account_id": 1, "is_demo": 1, "is_managed": 1}))
        account_ids = [account_id for member in participants
                       if (account_id := member_account_id(member))]
        if db.calendar_connections.count_documents({"account_id": {"$in": account_ids}}):
            try:
                current_matches = calculate_matches(group, plan, exclude_plan_id=plan["_id"])
            except CalendarUnavailableError as exc:
                flash(str(exc), "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            selected_key = (match.get("date"), match.get("start_time"), match.get("end_time"))
            current = next((item for item in current_matches if
                            (item["date"], item["start_time"], item["end_time"]) == selected_key), None)
            if current is None or current["attendance_count"] < plan["minimum_attendance"]:
                refresh_plan_matches(plan, group)
                flash("That time is no longer available. Review the updated options.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            match = current

        is_exact = match.get("is_exact", True)
        if not is_exact and not confirm_shorter:
            flash("Confirm the shorter duration before scheduling this option.", "error")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))

        try:
            scheduled_start = datetime.fromisoformat(f"{match['date']}T{match['start_time']}")
            scheduled_end = datetime.fromisoformat(f"{match['date']}T{match['end_time']}")
        except (KeyError, ValueError):
            abort(404)

        relevant_member_ids = plan_member_ids(plan, group)

        available_member_ids = []
        for member_id in match.get("available_member_ids", []):
            try:
                available_member_ids.append(ObjectId(member_id))
            except (InvalidId, TypeError):
                continue

        db.plans.update_one(
            {"_id": plan["_id"]},
            {"$set": {
                "status": "scheduled",
                "scheduled_start": scheduled_start,
                "scheduled_end": scheduled_end,
                "scheduled_available_member_ids": available_member_ids,
                "scheduled_attendance_count": match.get("attendance_count", len(available_member_ids)),
                "scheduled_total_members": match.get("total_members", len(available_member_ids)),
                "scheduled_is_shorter": not is_exact,
                "scheduled_available_duration_minutes": match.get(
                    "available_duration_minutes", plan["duration_minutes"]
                ),
                "rsvps": {},
            }},
        )
        for member_id in relevant_member_ids:
            member = db.users.find_one({"_id": member_id}, {"linked_account_id": 1, "account_id": 1, "is_demo": 1, "is_managed": 1})
            recipient_id = member_account_id(member)
            if recipient_id:
                create_notification(
                    db,
                    recipient_id,
                    PLAN_SCHEDULED,
                    group_id=group["_id"],
                    plan_id=plan["_id"],
                    actor_user_id=current_account_id(),
                    metadata={
                        "plan_title": plan.get("title", "Scheduled plan"),
                        "scheduled_start": scheduled_start.isoformat(),
                        "scheduled_end": scheduled_end.isoformat(),
                    },
                )
        date_text = scheduled_start.strftime("%A, %B %d").replace(" 0", " ")
        start_text = scheduled_start.strftime("%I:%M %p").lstrip("0")
        end_text = scheduled_end.strftime("%I:%M %p").lstrip("0")
        flash(f"Plan scheduled for {date_text}, {start_text} - {end_text}.", "success")
        return redirect(url_for("plan_detail", plan_id=plan["_id"]))

    @app.post("/plans/<plan_id>/schedule")
    @login_required
    def schedule_plan(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        require_group_permission(group, "manage_plans")
        return perform_schedule(db, plan, group, request.form.get("match_index", ""), request.form.get("confirm_shorter") == "yes")

    @app.post("/plans/<plan_id>/invite")
    @login_required
    def invite_plan_member(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        if not has_confirmed_schedule(plan):
            flash("Members can be invited after the plan is scheduled.", "error")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        require_group_permission(group, "manage_plans")
        member_id = object_id(request.form.get("member_id"))
        member = get_user(member_id)
        if member_id not in group.get("member_ids", []):
            abort(404)
        if member_id in plan_member_ids(plan, group):
            flash("That member is already invited to this plan.", "error")
        else:
            db.plans.update_one(
                {"_id": plan["_id"]}, {"$addToSet": {"invited_member_ids": member_id}}
            )
            flash(f"{member['display_name']} was invited to the plan.", "success")
        return redirect(url_for("plan_detail", plan_id=plan["_id"]))

    @app.post("/plans/<plan_id>/rsvp")
    @login_required
    def update_rsvp(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        if not has_confirmed_schedule(plan):
            flash("RSVPs are available after a plan has been scheduled.", "error")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        member_id = object_id(request.form.get("member_id"))
        if member_id not in plan_member_ids(plan, group):
            abort(404)
        member = db.users.find_one({"_id": member_id})
        if not member:
            abort(404)
        if (
            not has_group_permission(group, "edit_member_rsvp")
            and member.get("linked_account_id") != current_account_id()
        ):
            abort(403)

        status = request.form.get("status", "").strip()
        allowed_statuses = {"pending", "attending", "not_attending"}
        if status not in allowed_statuses:
            flash("Please choose a valid RSVP response.", "error")
            return redirect(url_for("plan_detail", plan_id=plan["_id"]))

        scheduled_start = as_datetime(plan["scheduled_start"])
        scheduled_end = as_datetime(plan["scheduled_end"])

        def response_datetime(field_name):
            value = request.form.get(field_name, "").strip()
            if not value:
                return "", None
            try:
                normalized = normalize_time_text(value)
                time_minutes = parse_time(normalized)
            except ValueError:
                return value, None
            value_datetime = datetime.combine(
                scheduled_start.date(), datetime.min.time()
            ).replace(hour=time_minutes // 60, minute=time_minutes % 60)
            return normalized, value_datetime

        response = {"status": status, "updated_at": utc_now()}
        if status == "attending":
            arriving_late = request.form.get("arriving_late") == "on"
            leaving_early = request.form.get("leaving_early") == "on"
            arrival_time, arrival = response_datetime("arrival_time")
            departure_time, departure = response_datetime("departure_time")
            if arrival_time and not arrival:
                flash("Please enter a valid arrival time.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            if departure_time and not departure:
                flash("Please enter a valid leaving time.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            if arrival and not scheduled_start < arrival < scheduled_end:
                flash("Arrival time must be after the start and before the event end.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            if departure and not scheduled_start < departure < scheduled_end:
                flash("Leaving time must be after the start and before the event end.", "error")
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            if arrival and departure and not arrival < departure:
                flash(
                    "Arrival and departure must be inside the event, with arrival before departure.",
                    "error",
                )
                return redirect(url_for("plan_detail", plan_id=plan["_id"]))
            response.update({
                "arriving_late": arriving_late,
                "leaving_early": leaving_early,
            })
            if arriving_late and arrival:
                response["arrival_time"] = arrival_time
            if leaving_early and departure:
                response["departure_time"] = departure_time
        else:
            # Pending and Not Attending never retain partial-attendance fields.
            response.pop("arriving_late", None)
            response.pop("leaving_early", None)

        db.plans.update_one(
            {"_id": plan["_id"]},
            {"$set": {f"rsvps.{member_id}": response}},
        )
        recipient_id = member_account_id(member)
        if recipient_id and status != "pending":
            # Answering on the plan page settles the "plan scheduled" notification too,
            # so the notification drawer doesn't keep offering stale RSVP buttons.
            db.notifications.update_many(
                {"recipient_user_id": recipient_id, "type": PLAN_SCHEDULED, "plan_id": plan["_id"], "status": {"$ne": "resolved"}},
                {"$set": {"status": "resolved", "read_at": utc_now()}},
            )
        flash("RSVP updated successfully.", "success")
        return redirect(url_for("plan_detail", plan_id=plan["_id"]))

    @app.post("/plans/<plan_id>/delete")
    @login_required
    def delete_plan(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        group_id = plan["group_id"]
        group = db.groups.find_one({"_id": group_id})
        if not group:
            abort(404)
        require_group_permission(group, "manage_plans")
        db.plans.delete_one({"_id": plan["_id"]})
        flash("Plan deleted successfully.", "success")
        if db.groups.find_one({"_id": group_id}):
            return redirect(url_for("group_detail", group_id=group_id))
        return redirect(url_for("groups"))

    @app.post("/plans/<plan_id>/find-times")
    @login_required
    def find_plan_times(plan_id):
        db = require_database()
        plan = get_plan(plan_id)
        group = db.groups.find_one({"_id": plan["group_id"]})
        if not group:
            abort(404)
        require_group_permission(group, "manage_plans")
        was_scheduled = has_confirmed_schedule(plan)
        try:
            matches = refresh_plan_matches(plan, group)
        except ValueError as exc:
            flash(str(exc), "error")
            return redirect(url_for("plan_detail", plan_id=plan_id))
        if was_scheduled:
            db.plans.update_one(
                {"_id": plan["_id"]},
                {"$set": {"status": "planning"}, "$unset": clear_scheduled_fields()},
            )
        if matches and matches[0].get("is_exact"):
            flash(f"Found {len(matches)} matching time options.", "success")
        elif matches:
            flash(
                "No matching times were found for the requested duration. "
                "Showing the closest available options.",
                "error",
            )
        else:
            flash("No matching times were found.", "error")
        return redirect(url_for("plan_detail", plan_id=plan_id))

    @app.get("/results")
    @login_required
    def results():
        return redirect(url_for("groups"))

    @app.post("/submit")
    @login_required
    def submit():
        flash("Create or choose a member before adding recurring availability.", "error")
        return redirect(url_for("users"))

    @app.errorhandler(404)
    def not_found(_error):
        return render_template("error.html", code=404, message="That page or record was not found."), 404

    @app.errorhandler(500)
    def server_error(_error):
        return render_template("error.html", code=500, message="Something went wrong on the server."), 500

    @app.errorhandler(503)
    def unavailable(_error):
        return render_template("error.html", code=503, message="The database is currently unavailable."), 503

    return app


app = create_app()

if __name__ == "__main__":
    app.run(host="127.0.0.1", port=int(os.getenv("PORT", "5000")), debug=False)
