"""User management CLI command.

Provides commands for user creation, listing, and role management,
bypassing the invite-only registration gate when needed.
"""

from __future__ import annotations

import argparse
import sys
from typing import Optional

from sqlalchemy.orm import Session

from src.audiobook_studio.database import SessionLocal
from src.audiobook_studio.auth.rbac import get_rbac_manager
from src.audiobook_studio.auth.models import RoleName


def add_user_parser(subparsers: argparse._SubParsersAction[argparse.ArgumentParser]) -> None:
    """Add user subcommand with create/list/role subcommands."""
    parser = subparsers.add_parser(
        "user",
        help="Manage users (create, list, assign roles)",
        description="User management commands. Bypasses invite-only registration when creating users.",
    )
    user_subparsers = parser.add_subparsers(dest="user_command", required=True)

    # user create
    create_parser = user_subparsers.add_parser(
        "create",
        help="Create a new user (bypasses invite requirement)",
        description="Create a user account. Does not require invite code.",
    )
    create_parser.add_argument("username", help="Username (min 3 chars)")
    create_parser.add_argument("email", help="Email address")
    create_parser.add_argument("password", help="Password (min 8 chars)")
    create_parser.add_argument("--full-name", help="Full name", default=None)
    create_parser.add_argument("--superuser", action="store_true", help="Create as superuser (admin)")
    create_parser.add_argument("--role", choices=[r.value for r in RoleName], default="viewer",
                               help="Initial role (default: viewer)")
    create_parser.set_defaults(func=sync_user_create_command)

    # user list
    list_parser = user_subparsers.add_parser(
        "list",
        help="List all users",
        description="List all registered users.",
    )
    list_parser.add_argument("--limit", type=int, default=100, help="Max users to show")
    list_parser.add_argument("--skip", type=int, default=0, help="Skip N users")
    list_parser.set_defaults(func=sync_user_list_command)

    # user show
    show_parser = user_subparsers.add_parser(
        "show",
        help="Show user details",
        description="Display details for a specific user.",
    )
    show_parser.add_argument("user_id", type=int, help="User ID")
    show_parser.set_defaults(func=sync_user_show_command)

    # user assign-role
    role_parser = user_subparsers.add_parser(
        "assign-role",
        help="Assign a role to a user",
        description="Grant a system role to a user.",
    )
    role_parser.add_argument("user_id", type=int, help="User ID")
    role_parser.add_argument("role", choices=[r.value for r in RoleName], help="Role to assign")
    role_parser.set_defaults(func=sync_user_assign_role_command)

    # user remove-role
    remove_role_parser = user_subparsers.add_parser(
        "remove-role",
        help="Remove a role from a user",
        description="Revoke a system role from a user.",
    )
    remove_role_parser.add_argument("user_id", type=int, help="User ID")
    remove_role_parser.add_argument("role", choices=[r.value for r in RoleName], help="Role to remove")
    remove_role_parser.set_defaults(func=sync_user_remove_role_command)

    # user make-superuser
    super_parser = user_subparsers.add_parser(
        "make-superuser",
        help="Make a user a superuser (admin)",
        description="Grant superuser/admin privileges to a user.",
    )
    super_parser.add_argument("user_id", type=int, help="User ID")
    super_parser.set_defaults(func=sync_user_make_superuser_command)


def _user_create_command(
    username: str,
    email: str,
    password: str,
    full_name: Optional[str],
    superuser: bool,
    role: str,
) -> int:
    """Create a new user."""
    if len(username) < 3:
        print("❌ Username must be at least 3 characters")
        return 1
    if len(password) < 8:
        print("❌ Password must be at least 8 characters")
        return 1

    db: Session = SessionLocal()
    try:
        rbac = get_rbac_manager(db)

        # Check if user already exists
        if rbac.get_user_by_username(username):
            print(f"❌ Username '{username}' already exists")
            return 1
        if rbac.get_user_by_email(email):
            print(f"❌ Email '{email}' already registered")
            return 1

        # Create user
        user = rbac.create_user(
            email=email,
            username=username,
            password=password,
            full_name=full_name,
            is_email_verified=True,  # Auto-verify for CLI-created users
            is_superuser=superuser,
        )

        # Assign initial role if not superuser
        if not superuser and role != "viewer":
            success = rbac.assign_role_to_user(user.id, RoleName(role))
            if not success:
                print(f"⚠️  Failed to assign role '{role}'")
        elif superuser:
            # Superuser gets admin role automatically
            rbac.assign_role_to_user(user.id, RoleName.ADMIN)

        print("✅ User created successfully:")
        print(f"   ID: {user.id}")
        print(f"   Username: {user.username}")
        print(f"   Email: {user.email}")
        print(f"   Full name: {user.full_name or 'N/A'}")
        print(f"   Superuser: {user.is_superuser}")
        print(f"   Email verified: {user.is_email_verified}")

        return 0

    except Exception as e:
        import logging
        logging.error("User creation failed: %s", e, exc_info=True)
        print(f"❌ User creation failed: {e}")
        return 1
    finally:
        db.close()


def _user_list_command(limit: int, skip: int) -> int:
    """List all users."""
    db: Session = SessionLocal()
    try:
        from src.audiobook_studio.models.user import User as UserModel

        users = db.query(UserModel).offset(skip).limit(limit).all()

        if not users:
            print("No users found")
            return 0

        print(f"📋 Users ({len(users)} shown, offset {skip}):")
        print("-" * 80)
        for user in users:
            rbac = get_rbac_manager(db)
            roles = [role.name for role in user.roles]
            perms = rbac.get_user_permissions(user)
            print(f"  ID: {user.id:4d} | {user.username:20s} | {user.email:30s} | Active: {user.is_active} | Super: {user.is_superuser} | Roles: {', '.join(roles) or 'none'}")

        return 0

    except Exception as e:
        import logging
        logging.error("User list failed: %s", e, exc_info=True)
        print(f"❌ User list failed: {e}")
        return 1
    finally:
        db.close()


def _user_show_command(user_id: int) -> int:
    """Show user details."""
    db: Session = SessionLocal()
    try:
        rbac = get_rbac_manager(db)
        user = rbac.get_user(user_id)

        if not user:
            print(f"❌ User {user_id} not found")
            return 1

        roles = [role.name for role in user.roles]
        perms = rbac.get_user_permissions(user)
        project_perms = rbac.get_user_project_permissions(user.id)

        print("👤 User Details:")
        print(f"   ID: {user.id}")
        print(f"   Username: {user.username}")
        print(f"   Email: {user.email}")
        print(f"   Full name: {user.full_name or 'N/A'}")
        print(f"   Active: {user.is_active}")
        print(f"   Superuser: {user.is_superuser}")
        print(f"   Email verified: {user.is_email_verified}")
        print(f"   Created at: {user.created_at}")
        print(f"   Roles: {', '.join(roles) or 'none'}")
        print(f"   Permissions ({len(perms)}): {', '.join(sorted(perms)) or 'none'}")

        if project_perms:
            print("   Project permissions:")
            for p in project_perms:
                print(f"     Project {p.project_id}: {p.role}")

        return 0

    except Exception as e:
        import logging
        logging.error("User show failed: %s", e, exc_info=True)
        print(f"❌ User show failed: {e}")
        return 1
    finally:
        db.close()


def _user_assign_role_command(user_id: int, role: str) -> int:
    """Assign a role to a user."""
    db: Session = SessionLocal()
    try:
        rbac = get_rbac_manager(db)
        success = rbac.assign_role_to_user(user_id, RoleName(role))

        if not success:
            print(f"❌ Failed to assign role '{role}' to user {user_id}")
            return 1

        print(f"✅ Role '{role}' assigned to user {user_id}")
        return 0

    except Exception as e:
        import logging
        logging.error("Assign role failed: %s", e, exc_info=True)
        print(f"❌ Assign role failed: {e}")
        return 1
    finally:
        db.close()


def _user_remove_role_command(user_id: int, role: str) -> int:
    """Remove a role from a user."""
    db: Session = SessionLocal()
    try:
        rbac = get_rbac_manager(db)
        success = rbac.remove_role_from_user(user_id, RoleName(role))

        if not success:
            print(f"❌ Failed to remove role '{role}' from user {user_id}")
            return 1

        print(f"✅ Role '{role}' removed from user {user_id}")
        return 0

    except Exception as e:
        import logging
        logging.error("Remove role failed: %s", e, exc_info=True)
        print(f"❌ Remove role failed: {e}")
        return 1
    finally:
        db.close()


def _user_make_superuser_command(user_id: int) -> int:
    """Make a user a superuser."""
    db: Session = SessionLocal()
    try:
        from src.audiobook_studio.models.user import User as UserModel

        user = db.query(UserModel).filter(UserModel.id == user_id).first()
        if not user:
            print(f"❌ User {user_id} not found")
            return 1

        user.is_superuser = True
        db.commit()

        # Also assign admin role
        rbac = get_rbac_manager(db)
        rbac.assign_role_to_user(user_id, RoleName.ADMIN)

        print(f"✅ User {user_id} is now a superuser (admin)")
        return 0

    except Exception as e:
        import logging
        logging.error("Make superuser failed: %s", e, exc_info=True)
        print(f"❌ Make superuser failed: {e}")
        return 1
    finally:
        db.close()


# Synchronous wrappers for argparse compatibility
def sync_user_create_command(args: argparse.Namespace) -> int:
    return _user_create_command(
        args.username, args.email, args.password, args.full_name, args.superuser, args.role
    )


def sync_user_list_command(args: argparse.Namespace) -> int:
    return _user_list_command(args.limit, args.skip)


def sync_user_show_command(args: argparse.Namespace) -> int:
    return _user_show_command(args.user_id)


def sync_user_assign_role_command(args: argparse.Namespace) -> int:
    return _user_assign_role_command(args.user_id, args.role)


def sync_user_remove_role_command(args: argparse.Namespace) -> int:
    return _user_remove_role_command(args.user_id, args.role)


def sync_user_make_superuser_command(args: argparse.Namespace) -> int:
    return _user_make_superuser_command(args.user_id)
