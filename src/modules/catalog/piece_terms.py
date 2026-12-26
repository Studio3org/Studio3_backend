"""Medium, style and materials: the lists artists pick from when posting a piece.

From "Studio 3 Discover: Medium, style and materials lists" (23 Dec 2026). The lists live here,
on the server, so a term can be added or changed without a new app version: the app reads them
from GET /api/catalog/piece-terms. Terms are shown exactly as written below.

- Medium: the artist picks exactly 1. No typing, no "Other".
- Style: up to 3. No typing, no "Other".
- Materials: as many as they like, and their own when one isn't listed (the Studio 3 team hears
  about each new one, to review it for the list).
- "Can't find it? Let us know." under Medium and Style sends the missing term to the team; it
  doesn't add it (POST /api/catalog/term-requests).

A piece stores the names themselves (medium, styleTags, materials), not ids, so what it shows
is what was picked. Pieces posted before these lists carry the old app's ids or names ("oil",
"expressionist", "Oil paint · Winsor & Newton"): `canonical_*` and `display_*` map those onto
the new terms, on the way in and on the way out, without rewriting stored rows.
"""
from __future__ import annotations

from typing import Iterable, Optional

MAX_MEDIUMS = 1
MAX_STYLES = 3
# A sanity cap, not a product rule ("as many as they want").
MAX_MATERIALS = 100
# The app's "Add your own" field.
MAX_TERM_LENGTH = 60

MEDIUMS = (
    "Painting", "Drawing", "Printmaking", "Photography", "Sculpture", "Ceramics", "Glass",
    "Textile and fiber", "Collage", "Mixed media", "Digital art", "Illustration", "Video",
    "Installation", "Performance", "Street art and murals", "Jewelry and metalwork", "Woodwork",
    "Book art and zines", "Sound art", "Design objects",
)

STYLES = (
    "Abstract", "Abstract expressionism", "Figurative", "Figurative abstraction", "Realism",
    "Hyperrealism", "Photorealism", "Impressionism", "Expressionism", "Surrealism", "Pop art",
    "Minimalism", "Conceptual", "Contemporary", "Cubism", "Color field", "Geometric", "Op art",
    "Gestural", "Naive", "Folk and outsider", "Lowbrow", "Psychedelic", "Afrofuturism", "Fantasy",
    "Street art", "Graffiti", "Cartoon", "Anime and manga inspired", "Typography and text based",
    "Pattern based", "Monochrome", "Black and white", "Documentary", "Narrative", "Portraiture",
    "Self-portrait", "Landscape", "Cityscape", "Seascape", "Still life", "Botanical", "Nature",
    "Animals", "Interiors", "The body", "Spiritual", "Political and social",
)

# The groups are for our records only: never shown in the app, but kept with each material so a
# later version can use them.
MATERIAL_GROUPS = (
    ("Paint", (
        "Oil paint", "Acrylic paint", "Watercolor", "Gouache", "Tempera", "Egg tempera",
        "Encaustic", "Enamel paint", "Spray paint", "Oil stick", "Casein", "House paint",
        "Fluorescent paint", "Metallic paint", "Gold leaf", "Silver leaf",
    )),
    ("Ink", (
        "India ink", "Sumi ink", "Alcohol ink", "Acrylic ink", "Walnut ink",
        "Screen printing ink", "Relief ink", "Risograph ink",
    )),
    ("Drawing", (
        "Graphite", "Charcoal", "Colored pencil", "Soft pastel", "Oil pastel", "Conté crayon",
        "Chalk", "Marker", "Paint marker", "Ballpoint pen", "Fineliner", "Crayon", "Silverpoint",
    )),
    ("Surfaces", (
        "Cotton canvas", "Linen canvas", "Raw canvas", "Canvas board", "Wood panel", "Hardboard",
        "Paper", "Watercolor paper", "Bristol board", "Cardboard", "Mylar", "Yupo",
        "Aluminum panel", "Dibond", "Glass", "Acrylic sheet", "Fabric", "Wall",
    )),
    ("Grounds and mediums", (
        "Gesso", "Varnish", "Resin", "Epoxy resin", "Glazing medium", "Modeling paste",
        "Cold wax", "Beeswax",
    )),
    ("Tools", (
        "Round brush", "Flat brush", "Filbert brush", "Fan brush", "Bright brush", "Angle brush",
        "Liner brush", "Mop brush", "Palette knife", "Sponge", "Roller", "Brayer", "Airbrush",
        "Spray gun", "Squeegee", "Carving tools", "Chisel", "Pottery wheel", "Loom",
        "Embroidery hoop", "Digital tablet", "Stylus",
    )),
    ("Printmaking", (
        "Linoleum", "Woodblock", "Copper plate", "Zinc plate", "Lithography stone", "Silkscreen",
        "Japanese paper", "Rice paper", "Printmaking paper",
    )),
    ("Photography", (
        "Archival pigment print", "Giclée print", "C-print", "Gelatin silver print",
        "Platinum print", "Cyanotype", "Polaroid", "35mm film", "Medium format film",
        "Large format film", "Digital photograph",
    )),
    ("Metal", (
        "Bronze", "Steel", "Stainless steel", "Iron", "Aluminum", "Copper", "Brass", "Silver",
        "Gold", "Wire",
    )),
    ("Stone and cast", (
        "Marble", "Granite", "Alabaster", "Limestone", "Soapstone", "Plaster", "Concrete",
        "Fiberglass", "Foam",
    )),
    ("Wood", ("Hardwood", "Plywood", "Reclaimed wood", "Driftwood", "Bamboo")),
    ("Clay and ceramics", (
        "Stoneware", "Porcelain", "Earthenware", "Terracotta", "Raku", "Glaze", "Underglaze",
        "Slip", "Polymer clay", "Air-dry clay",
    )),
    ("Glass", ("Blown glass", "Stained glass", "Fused glass", "Neon")),
    ("Fiber and textile", (
        "Cotton", "Wool", "Silk", "Linen thread", "Yarn", "Embroidery thread", "Felt", "Denim",
        "Leather", "Rope", "Jute", "Wax print fabric", "Kente", "Mud cloth", "Indigo dye",
        "Natural dye", "Beads", "Sequins",
    )),
    ("Paper and collage", (
        "Magazine clippings", "Newspaper", "Found photographs", "Handmade paper", "Tissue paper",
        "Gold foil", "Book pages", "Maps",
    )),
    ("Found and natural", (
        "Found objects", "Recycled materials", "Plastic", "Hair", "Sand", "Soil", "Leaves",
        "Flowers", "Shells", "Feathers", "Nails",
    )),
    ("Digital and light", ("Digital file", "LED", "Projection", "Screen", "3D print", "Sound")),
)

MATERIALS = tuple((name, group) for group, names in MATERIAL_GROUPS for name in names)

# The old app's medium and style ids (and their names), onto the new terms.
_LEGACY_MEDIUMS = {
    "oil": "Painting", "acrylic": "Painting", "watercolor": "Painting", "gouache": "Painting",
    "encaustic": "Painting", "tempera": "Painting", "fresco": "Painting",
    "ink": "Drawing", "charcoal": "Drawing", "pastel": "Drawing",
    "mixed_media": "Mixed media", "digital": "Digital art",
}
_LEGACY_STYLES = {
    "expressionist": "Expressionism", "minimalist": "Minimalism", "portrait": "Portraiture",
    "surrealist": "Surrealism", "realist": "Realism", "street": "Street art", "pop": "Pop art",
}

_MEDIUM_BY_KEY = {name.lower(): name for name in MEDIUMS}
_STYLE_BY_KEY = {name.lower(): name for name in STYLES}
_MATERIAL_BY_KEY = {name.lower(): name for name, _ in MATERIALS}

# The old app saved a catalog material as "type · brand"; the doc drops brands everywhere.
_BRAND_SEPARATOR = " · "


def _key(value) -> str:
    return " ".join(value.split()).lower() if isinstance(value, str) else ""


def canonical_medium(value) -> Optional[str]:
    """The listed medium `value` names (any case), an old app's medium onto its new term, or
    None when it isn't one."""
    key = _key(value)
    return _MEDIUM_BY_KEY.get(key) or _LEGACY_MEDIUMS.get(key.replace(" ", "_"))


def canonical_style(value) -> Optional[str]:
    key = _key(value)
    return _STYLE_BY_KEY.get(key) or _LEGACY_STYLES.get(key)


def clean_material(value) -> str:
    """A material as it is saved and shown: no brand, the listed spelling when it is listed,
    else the artist's own words (spaces tidied)."""
    if not isinstance(value, str):
        return ""
    name = " ".join(value.split(_BRAND_SEPARATOR, 1)[0].split())
    return _MATERIAL_BY_KEY.get(name.lower(), name)


def is_listed_material(name: str) -> bool:
    return _key(name) in _MATERIAL_BY_KEY


def _dedupe(names: Iterable[str]) -> list[str]:
    seen, out = set(), []
    for name in names:
        if name and name.lower() not in seen:
            seen.add(name.lower())
            out.append(name)
    return out


# --- reading a stored piece ---------------------------------------------------------------------

def display_medium(stored) -> Optional[str]:
    """What a piece shows for its medium: the listed term, else whatever was stored."""
    if not isinstance(stored, str) or not stored.strip():
        return None
    return canonical_medium(stored) or stored.strip()


def stored_medium_keys(medium) -> set[str]:
    """Every stored value (lower case) that shows as `medium`: the term itself and the old app's
    ids and names that map onto it, so a filter on Painting finds a piece saved as "oil".
    Unlisted, just the value itself."""
    name = canonical_medium(medium)
    if name is None:
        key = _key(medium)
        return {key} if key else set()
    keys = {name.lower()}
    for old, new in _LEGACY_MEDIUMS.items():
        if new == name:
            keys.update({old, old.replace("_", " ")})
    return keys


def display_styles(stored) -> list[str]:
    return _dedupe(canonical_style(s) or s.strip() for s in stored or [] if isinstance(s, str))


def display_materials(stored) -> list[str]:
    return _dedupe(clean_material(m) for m in stored or [])


# --- checking what the app sends ----------------------------------------------------------------

class TermError(ValueError):
    """A medium, style or material the lists don't allow; the message is for the artist."""


def checked_medium(medium, mediums, current: Optional[str] = None) -> Optional[str]:
    """The one medium a create or edit sets. `mediums` (the old multi-pick, first one shown)
    wins over `medium` when sent; either may be an old app's id. None clears it. On an edit,
    [current] (what the piece has now) is accepted as it is even when it is no longer on the
    list, so a piece saved before the list can still be edited."""
    if mediums is not None:
        if not isinstance(mediums, list) or not all(isinstance(m, str) for m in mediums):
            raise TermError("Pick a medium from the list.")
        medium = next((m for m in mediums if isinstance(m, str) and m.strip()), None)
    if medium is None or (isinstance(medium, str) and not medium.strip()):
        return None
    name = canonical_medium(medium)
    if name is None:
        if _same(medium, current):
            return current
        raise TermError("Pick a medium from the list.")
    return name


def _same(value, stored) -> bool:
    return (isinstance(value, str) and isinstance(stored, str)
            and " ".join(value.split()).lower() == " ".join(stored.split()).lower())


def checked_styles(styles, current=None) -> Optional[list[str]]:
    """Up to 3 listed styles. On an edit, a style the piece already has ([current]) stays even
    when it is no longer on the list."""
    if styles is None:
        return None
    if not isinstance(styles, list):
        raise TermError("Pick styles from the list.")
    names = []
    for style in styles:
        name = canonical_style(style)
        if name is None:
            name = next((c for c in (current or ()) if _same(style, c)), None)
        if name is None:
            raise TermError("Pick styles from the list.")
        names.append(name)
    names = _dedupe(names)
    if len(names) > MAX_STYLES:
        raise TermError(f"Pick up to {MAX_STYLES} styles.")
    return names or None


def checked_materials(materials) -> Optional[list[str]]:
    if materials is None:
        return None
    if not isinstance(materials, list) or not all(isinstance(m, str) for m in materials):
        raise TermError("materials must be a list of names.")
    names = _dedupe(clean_material(m) for m in materials)
    if any(len(name) > MAX_TERM_LENGTH for name in names):
        raise TermError(f"Keep each material to {MAX_TERM_LENGTH} characters.")
    if len(names) > MAX_MATERIALS:
        raise TermError(f"Add up to {MAX_MATERIALS} materials.")
    return names or None


def own_materials(names) -> list[str]:
    """The artist's own materials among `names`: the ones the team should review."""
    return [name for name in names or [] if not is_listed_material(name)]


def as_json() -> dict:
    """GET /api/catalog/piece-terms. Medium and style in the doc's order; materials A to Z,
    each with its group (records only)."""
    return {
        "mediums": [{"name": name} for name in MEDIUMS],
        "styles": [{"name": name} for name in STYLES],
        "materials": [
            {"name": name, "group": group}
            for name, group in sorted(MATERIALS, key=lambda item: item[0].lower())
        ],
        "limits": {"mediums": MAX_MEDIUMS, "styles": MAX_STYLES, "termLength": MAX_TERM_LENGTH},
    }
