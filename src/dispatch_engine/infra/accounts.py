"""People who sign in, and their sessions.

Authentication is an edge concern: the domain never sees an account. A session
is an opaque random token in an httpOnly cookie; only its SHA-256 is stored, so
a database dump does not hand out live sessions. Passwords are Argon2id.

Two implementations, same split as Repository: Postgres for the real app,
in-memory for tests that do not need a database.
"""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Any, Protocol
from uuid import UUID, uuid4

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from .orm import AccountRow, SessionRow

SESSION_TTL = timedelta(hours=12)  # one working day; then sign in again
MIN_PASSWORD = 12

_hasher = PasswordHasher()
# Verified against when the email is unknown, so a miss costs as long as a wrong password.
_DUMMY_HASH = _hasher.hash(secrets.token_urlsafe(16))


class Role(StrEnum):
    ADMIN = "admin"
    DISPATCHER = "dispatcher"
    TECHNICIAN = "technician"


@dataclass(frozen=True)
class Account:
    email: str
    name: str
    role: Role
    technician_id: UUID | None = None
    active: bool = True
    id: UUID = field(default_factory=uuid4)


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def password_matches(password_hash: str | None, password: str) -> bool:
    try:
        return _hasher.verify(password_hash or _DUMMY_HASH, password) and password_hash is not None
    except VerificationError:
        return False


def is_shared_demo(email: str) -> bool:
    """One of the public demo's published sign-ins, which nobody may change.

    RFC 2606 reserves example.com, so no real person has such an address.
    """
    return email.lower().endswith("@example.com")


class EmailTaken(Exception):
    """Another account already signs in with this address."""


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class AccountStore(Protocol):
    async def add(self, account: Account, password_hash: str) -> Account: ...

    async def authenticate(self, email: str, password: str) -> Account | None:
        """The active account with this email and password, or None (same cost either way)."""

    async def open_session(self, account: Account) -> str:
        """A new session token for the cookie. Only its digest is kept."""

    async def account_for(self, token: str) -> Account | None:
        """The active account behind an unexpired session token."""

    async def close_session(self, token: str) -> None: ...

    async def login_email(self, technician_id: UUID) -> str | None:
        """The address this technician signs in with, or None if they cannot."""

    async def set_technician_login(
        self, technician_id: UUID, email: str, name: str, password_hash: str
    ) -> str:
        """Give a technician a sign-in, or replace it; their open sessions end.

        Returns the stored address. Raises EmailTaken.
        """

    async def set_password(self, account_id: UUID, password_hash: str, keep_token: str) -> None:
        """A new password; every session except `keep_token`'s ends."""

    async def deactivate_technician(self, technician_id: UUID) -> None:
        """Their sign-in stops working, open sessions included."""

    async def purge_expired_sessions(self, now: datetime) -> int: ...


def _account(row: AccountRow) -> Account:
    return Account(
        id=row.id,
        email=row.email,
        name=row.name,
        role=Role(row.role),
        technician_id=row.technician_id,
        active=row.active,
    )


class PostgresAccountStore:
    """Owns short transactions of its own, like the idempotency store: a session
    must be durable before the response that sets its cookie is sent."""

    def __init__(self, session_maker: async_sessionmaker[Any]) -> None:
        self._session_maker = session_maker

    async def add(self, account: Account, password_hash: str) -> Account:
        account = replace(account, email=account.email.lower())
        async with self._session_maker() as session:
            session.add(
                AccountRow(
                    id=account.id,
                    email=account.email,
                    name=account.name,
                    password_hash=password_hash,
                    role=account.role.value,
                    technician_id=account.technician_id,
                    active=account.active,
                )
            )
            await session.commit()
        return account

    async def authenticate(self, email: str, password: str) -> Account | None:
        async with self._session_maker() as session:
            row = (
                await session.execute(select(AccountRow).where(AccountRow.email == email.lower()))
            ).scalar_one_or_none()
        matches = password_matches(row.password_hash if row else None, password)
        return _account(row) if row is not None and matches and row.active else None

    async def open_session(self, account: Account) -> str:
        token = secrets.token_urlsafe(32)
        async with self._session_maker() as session:
            session.add(
                SessionRow(
                    token_hash=_digest(token),
                    account_id=account.id,
                    expires_at=datetime.now(UTC) + SESSION_TTL,
                )
            )
            await session.commit()
        return token

    async def account_for(self, token: str) -> Account | None:
        async with self._session_maker() as session:
            row = (
                await session.execute(
                    select(AccountRow)
                    .join(SessionRow, SessionRow.account_id == AccountRow.id)
                    .where(
                        SessionRow.token_hash == _digest(token),
                        SessionRow.expires_at > datetime.now(UTC),
                        AccountRow.active.is_(True),
                    )
                )
            ).scalar_one_or_none()
        return _account(row) if row is not None else None

    async def close_session(self, token: str) -> None:
        async with self._session_maker() as session:
            await session.execute(delete(SessionRow).where(SessionRow.token_hash == _digest(token)))
            await session.commit()

    async def login_email(self, technician_id: UUID) -> str | None:
        async with self._session_maker() as session:
            found = await session.execute(
                select(AccountRow.email).where(
                    AccountRow.technician_id == technician_id, AccountRow.active.is_(True)
                )
            )
            email: str | None = found.scalar_one_or_none()
            return email

    async def set_technician_login(
        self, technician_id: UUID, email: str, name: str, password_hash: str
    ) -> str:
        email = email.lower()
        async with self._session_maker() as session:
            held = (
                await session.execute(select(AccountRow).where(AccountRow.email == email))
            ).scalar_one_or_none()
            if held is not None and held.technician_id != technician_id:
                # A removed technician's dead account gives its address back.
                if held.active or held.role != Role.TECHNICIAN:
                    raise EmailTaken
                await session.delete(held)
                await session.flush()
            row = (
                await session.execute(
                    select(AccountRow).where(AccountRow.technician_id == technician_id)
                )
            ).scalar_one_or_none()
            if row is None:
                row = AccountRow(
                    id=uuid4(), technician_id=technician_id, role=Role.TECHNICIAN.value
                )
                session.add(row)
            else:
                await session.execute(delete(SessionRow).where(SessionRow.account_id == row.id))
            row.email, row.name, row.password_hash, row.active = email, name, password_hash, True
            try:
                await session.commit()
            except IntegrityError as exc:  # taken between the look-up and the write
                raise EmailTaken from exc
        return email

    async def set_password(self, account_id: UUID, password_hash: str, keep_token: str) -> None:
        async with self._session_maker() as session:
            await session.execute(
                update(AccountRow)
                .where(AccountRow.id == account_id)
                .values(password_hash=password_hash)
            )
            await session.execute(
                delete(SessionRow).where(
                    SessionRow.account_id == account_id,
                    SessionRow.token_hash != _digest(keep_token),
                )
            )
            await session.commit()

    async def reset_password(self, email: str, password_hash: str) -> Account | None:
        """The operator's new password for a dispatcher or admin: the account can
        sign in again and every session ends. None: no such account (technicians'
        sign-ins are managed in the app)."""
        async with self._session_maker() as session:
            row = (
                await session.execute(
                    select(AccountRow).where(
                        AccountRow.email == email.lower(),
                        AccountRow.role != Role.TECHNICIAN.value,
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            row.password_hash, row.active = password_hash, True
            await session.execute(delete(SessionRow).where(SessionRow.account_id == row.id))
            await session.commit()
        return _account(row)

    async def disable(self, email: str) -> bool:
        """The operator closes an account: it cannot sign in, its sessions end."""
        async with self._session_maker() as session:
            row = (
                await session.execute(select(AccountRow).where(AccountRow.email == email.lower()))
            ).scalar_one_or_none()
            if row is None:
                return False
            row.active = False
            await session.execute(delete(SessionRow).where(SessionRow.account_id == row.id))
            await session.commit()
        return True

    async def deactivate_technician(self, technician_id: UUID) -> None:
        async with self._session_maker() as session:
            await session.execute(
                update(AccountRow)
                .where(AccountRow.technician_id == technician_id)
                .values(active=False)
            )
            await session.commit()

    async def purge_expired_sessions(self, now: datetime) -> int:
        async with self._session_maker() as session:
            result = await session.execute(delete(SessionRow).where(SessionRow.expires_at <= now))
            await session.commit()
            return int(result.rowcount)


class InMemoryAccountStore:
    def __init__(self) -> None:
        self._accounts: dict[str, tuple[Account, str]] = {}  # email -> (account, hash)
        self._sessions: dict[str, tuple[UUID, datetime]] = {}  # digest -> (account, expiry)

    async def add(self, account: Account, password_hash: str) -> Account:
        account = replace(account, email=account.email.lower())
        self._accounts[account.email] = (account, password_hash)
        return account

    async def authenticate(self, email: str, password: str) -> Account | None:
        found = self._accounts.get(email.lower())
        matches = password_matches(found[1] if found else None, password)
        return found[0] if found is not None and matches and found[0].active else None

    async def open_session(self, account: Account) -> str:
        token = secrets.token_urlsafe(32)
        self._sessions[_digest(token)] = (account.id, datetime.now(UTC) + SESSION_TTL)
        return token

    async def account_for(self, token: str) -> Account | None:
        session = self._sessions.get(_digest(token))
        if session is None or session[1] <= datetime.now(UTC):
            return None
        return next(
            (a for a, _ in self._accounts.values() if a.id == session[0] and a.active), None
        )

    async def close_session(self, token: str) -> None:
        self._sessions.pop(_digest(token), None)

    async def login_email(self, technician_id: UUID) -> str | None:
        return next(
            (
                a.email
                for a, _ in self._accounts.values()
                if a.technician_id == technician_id and a.active
            ),
            None,
        )

    async def set_technician_login(
        self, technician_id: UUID, email: str, name: str, password_hash: str
    ) -> str:
        email = email.lower()
        held = self._accounts.get(email)
        if held is not None and held[0].technician_id != technician_id:
            if held[0].active or held[0].role is not Role.TECHNICIAN:
                raise EmailTaken
            del self._accounts[email]
        old = next(
            (a for a, _ in self._accounts.values() if a.technician_id == technician_id), None
        )
        if old is not None:
            del self._accounts[old.email]
            self._end_sessions(old.id)
        account = Account(email=email, name=name, role=Role.TECHNICIAN, technician_id=technician_id)
        if old is not None:
            account = replace(account, id=old.id)
        self._accounts[email] = (account, password_hash)
        return email

    async def set_password(self, account_id: UUID, password_hash: str, keep_token: str) -> None:
        for email, (account, _) in list(self._accounts.items()):
            if account.id == account_id:
                self._accounts[email] = (account, password_hash)
        self._end_sessions(account_id, keep=_digest(keep_token))

    def _end_sessions(self, account_id: UUID, keep: str | None = None) -> None:
        for digest, (owner, _) in list(self._sessions.items()):
            if owner == account_id and digest != keep:
                del self._sessions[digest]

    async def deactivate_technician(self, technician_id: UUID) -> None:
        for email, (account, digest) in list(self._accounts.items()):
            if account.technician_id == technician_id:
                self._accounts[email] = (replace(account, active=False), digest)

    async def purge_expired_sessions(self, now: datetime) -> int:
        stale = [k for k, (_, expiry) in self._sessions.items() if expiry <= now]
        for key in stale:
            del self._sessions[key]
        return len(stale)
