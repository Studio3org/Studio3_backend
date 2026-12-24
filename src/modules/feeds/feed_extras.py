"""What the home feed adds to its pages (BACKEND_CHANGES B29): every photo of a piece, the
series a piece is in, and the Available filter. (For You's ranking for the viewer was taken
out on 23 Dec 2026: the feed is newest first.)

Each helper works on a whole page at once, so a page costs a fixed number of queries however
many pieces it holds.
"""
from typing import Optional

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from src.modules.pieces import piece_state
from src.modules.pieces.pieces_dao import piece_listing_state
from src.shared.models.piece import Piece
from src.shared.models.piece_media import PieceMedia
from src.shared.models.series import Series, SeriesPiece

# A series row shows this many of its pieces before See all.
SERIES_PREVIEW = 6


# --- photos and series ---------------------------------------------------------------------------

def media_counts(db: Session, piece_ids: list) -> dict:
    """How many photos each piece has (at least the cover)."""
    if not piece_ids:
        return {}
    rows = db.execute(
        select(PieceMedia.piece_id, func.count(PieceMedia.id))
        .where(PieceMedia.piece_id.in_(piece_ids))
        .group_by(PieceMedia.piece_id)
    ).all()
    return {piece_id: count for piece_id, count in rows}


def series_for_pieces(db: Session, piece_ids: list) -> dict:
    """`{piece_id: series dict}` for the pieces in a series: `id`, `name`, `pieceIds` (its public
    pieces in series order) and up to `SERIES_PREVIEW` `previewPieces` (`id`, `title`,
    `mediaUrl`, `listingState`, `imageCount`). Pieces in no series are left out."""
    if not piece_ids:
        return {}
    links = db.execute(
        select(SeriesPiece.piece_id, SeriesPiece.series_id).where(SeriesPiece.piece_id.in_(piece_ids))
    ).all()
    if not links:
        return {}
    series_ids = {series_id for _, series_id in links}
    series = {s.id: s for s in db.execute(select(Series).where(Series.id.in_(series_ids))).scalars()}
    members = db.execute(
        select(SeriesPiece.series_id, Piece)
        .join(Piece, Piece.id == SeriesPiece.piece_id)
        .where(
            SeriesPiece.series_id.in_(series_ids),
            Piece.deleted_at.is_(None),
            Piece.status.in_(piece_state.PUBLIC_STATUSES),
        )
        .order_by(SeriesPiece.series_id, SeriesPiece.position.asc(), SeriesPiece.created_at.asc())
    ).all()
    by_series: dict = {}
    for series_id, piece in members:
        by_series.setdefault(series_id, []).append(piece)
    previews = [p for pieces in by_series.values() for p in pieces[:SERIES_PREVIEW]]
    counts = media_counts(db, [p.id for p in previews])

    def to_dict(series_id) -> Optional[dict]:
        row = series.get(series_id)
        pieces = by_series.get(series_id) or []
        if row is None or not pieces:
            return None
        return {
            "id": str(row.id),
            "name": row.name,
            "pieceIds": [str(p.id) for p in pieces],
            "previewPieces": [
                {
                    "id": str(p.id),
                    "title": p.title,
                    "mediaUrl": p.media_url,
                    "listingState": piece_listing_state(p),
                    "imageCount": max(counts.get(p.id, 0), 1),
                }
                for p in pieces[:SERIES_PREVIEW]
            ],
        }

    built = {sid: to_dict(sid) for sid in series_ids}
    return {piece_id: built[series_id] for piece_id, series_id in links if built.get(series_id)}


# --- Available -----------------------------------------------------------------------------------

def available_only(piece_query):
    """`?available=1`: pieces that can be collected now, at a price or in a live auction
    (`listingState` `available` or `auction_live`): for sale and live."""
    return piece_query.where(Piece.is_for_sale.is_(True), Piece.status == "live")


def wants_available(raw: Optional[str]) -> bool:
    return (raw or "").strip().lower() in ("1", "true", "yes")
