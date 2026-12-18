"""Hidden accounts: deactivated, or waiting 30 days to be deleted (18 Dec 2026).

A hidden account is not erased. Its profile, pieces, Scenes, series, collections, comments,
likes, saves and follows stay in the database, so coming back restores everything exactly.
They are hidden from everyone else in one place, here, instead of in every query:

    every ORM SELECT made while serving an app request gets a filter on each content table,
    "the owner is not hidden".

What stays visible on purpose:
* a piece that was sold (or is reserved / won): it is the buyer's purchase now;
* an event with tickets: ticket holders keep their tickets and receipts;
* the User row itself, so orders, chats and receipts still name the other party. Places that
  list or look up *people* (profiles, search, the map, attendee lists) filter it themselves
  with `visible_user()`.

The filter is off for the admin console, webhooks and sign-in (`/api/auth`), and outside a
request (background jobs, scripts, tests that call DAOs directly): those must see every
account. A query can also opt out with `.execution_options(include_hidden=True)`.
"""
from __future__ import annotations

from flask import g, has_request_context, request
from sqlalchemy import event, exists, or_
from sqlalchemy.orm import ORMExecuteState, Session, aliased, with_loader_criteria

from src.shared.models.event import Event
from src.shared.models.notification import Notification
from src.shared.models.piece import Piece
from src.shared.models.post import Post
from src.shared.models.series import Series
from src.shared.models.social import Collection, Comment, Follow, Like, Save
from src.shared.models.ticketing import Ticket
from src.shared.models.user import User

ACTIVE = "active"
DEACTIVATED = "deactivated"
DELETION_SCHEDULED = "deletion_scheduled"
DELETED = "deleted"

# Pieces that belong to a buyer's history once they leave the "for sale" states.
_KEPT_PIECE_STATUSES = ("sold", "reserved", "auction_won")

# Paths that must see hidden accounts: the admin console, webhooks, sign-in.
_UNFILTERED_PREFIXES = ("/admin", "/api/admin", "/api/webhooks", "/api/auth")


def visible_user():
    """WHERE clause for queries that list or look up people."""
    return User.hidden_at.is_(None)


# Its own alias, so the check never correlates with a `users` the outer query already has
# (a profile joined to its follows, say).
_Owner = aliased(User, name="hidden_owner")


def _hidden(owner_col):
    return (
        exists()
        .where(_Owner.id == owner_col, _Owner.hidden_at.is_not(None))
        .correlate_except(_Owner)
    )


_SoldTicket = aliased(Ticket, name="hidden_check_ticket")


def _has_tickets(event_id_col):
    return exists().where(_SoldTicket.event_id == event_id_col).correlate_except(_SoldTicket)


def _criteria():
    return (
        with_loader_criteria(
            Piece,
            lambda cls: or_(cls.status.in_(_KEPT_PIECE_STATUSES), ~_hidden(cls.user_id)),
            include_aliases=True,
        ),
        with_loader_criteria(Post, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(Series, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(Collection, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(Comment, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(Like, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(Save, lambda cls: ~_hidden(cls.user_id), include_aliases=True),
        with_loader_criteria(
            Follow,
            lambda cls: ~_hidden(cls.follower_id) & ~_hidden(cls.following_id),
            include_aliases=True,
        ),
        with_loader_criteria(
            Event,
            lambda cls: or_(~_hidden(cls.host_id), _has_tickets(cls.id)),
            include_aliases=True,
        ),
        with_loader_criteria(Notification, lambda cls: ~_hidden(cls.actor_id), include_aliases=True),
    )


def filtering_now() -> bool:
    if not has_request_context():
        return False
    if g.get("see_hidden_accounts"):
        return False
    return not request.path.startswith(_UNFILTERED_PREFIXES)


def _hide_hidden_accounts(state: ORMExecuteState) -> None:
    if not state.is_select or state.is_column_load or state.is_relationship_load:
        return
    if state.execution_options.get("include_hidden"):
        return
    if not filtering_now():
        return
    state.statement = state.statement.options(*_criteria())


_installed = False


def install() -> None:
    """Called once from create_app."""
    global _installed
    if _installed:
        return
    event.listen(Session, "do_orm_execute", _hide_hidden_accounts)
    _installed = True


def see_hidden_accounts() -> None:
    """For the rest of this request, see hidden accounts too (restore, the leave flow)."""
    if has_request_context():
        g.see_hidden_accounts = True
