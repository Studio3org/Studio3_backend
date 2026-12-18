"""B40 without a database: which URLs count, how the small versions are made and named.

Nothing here touches the database, so it also runs with `--noconftest`."""
import io

from PIL import Image

from src.shared.storage import image_sizes

BASE = "https://media.example.com"


def _photo(width, height, *, mode="RGB", fmt="JPEG", exif=None) -> bytes:
    image = Image.new(mode, (width, height), (200, 30, 30, 128) if mode == "RGBA" else (200, 30, 30))
    out = io.BytesIO()
    options = {"exif": exif} if exif is not None else {}
    image.save(out, fmt, **options)
    return out.getvalue()


def _open(data: bytes) -> Image.Image:
    return Image.open(io.BytesIO(data))


def test_only_original_photos_on_pieces_posts_events_profiles_and_covers_count():
    yes = [
        "amara/pieces/1b2c/original.jpg",
        "amara/posts/9f/original.png",
        "amara/events/ev1/original.webp",
        "amara/profile/avatar.jpg",
        "amara/cover/banner.JPEG",
    ]
    no = [
        "amara/chat/c1/original.jpg",  # private, shown full size
        "amara/posts/9f/original.mp4",  # a video
        "amara/pieces/1b2c/original.jpg@480-1a2b3c4d.jpg",  # a small version itself
        "pieces/original.jpg",  # no user folder
        "",
    ]
    assert all(image_sizes.is_original_key(k) for k in yes)
    assert not any(image_sizes.is_original_key(k) for k in no)


def test_a_response_is_searched_everywhere_for_our_photos():
    piece = f"{BASE}/amara/pieces/p1/original.jpg"
    second = f"{BASE}/amara/pieces/p1/second.jpg"
    post = f"{BASE}/amara/posts/x/original.png"
    avatar = f"{BASE}/amara/profile/avatar.jpg"
    data = {
        "items": [
            {"mediaUrl": piece, "images": [{"mediaUrl": piece}, {"mediaUrl": second}]},
            {"mediaUrls": [post], "author": {"profilePhotoUrl": avatar}},
            {"mediaUrl": f"{BASE}/amara/posts/v/original.mp4"},
            {"mediaUrl": "https://elsewhere.example.com/amara/pieces/p1/original.jpg"},
            {"title": "amara/pieces/p1/original.jpg"},
        ],
        "count": 3,
    }
    assert image_sizes.collect_keys(data, BASE) == {
        piece: "amara/pieces/p1/original.jpg",
        second: "amara/pieces/p1/second.jpg",
        post: "amara/posts/x/original.png",
        avatar: "amara/profile/avatar.jpg",
    }
    assert image_sizes.key_for_url(f"{piece}?v=2", BASE) == "amara/pieces/p1/original.jpg"


def test_480_and_1080_wide_jpegs_in_proportion():
    made, size = image_sizes.render_sizes(_photo(1920, 2560))
    assert size == (1920, 2560)
    assert sorted(made) == [480, 1080]
    for width, data in made.items():
        small = _open(data)
        assert small.format == "JPEG"
        assert small.size == (width, round(2560 * width / 1920))


def test_never_wider_than_the_original():
    made, _ = image_sizes.render_sizes(_photo(800, 600))
    assert sorted(made) == [480], "only 480: 1080 would be wider than the photo"
    made, _ = image_sizes.render_sizes(_photo(480, 640))
    assert made == {}, "480 wide already: nothing to make"


def test_the_phone_rotation_is_applied_and_exif_left_out():
    exif = Image.Exif()
    exif[0x0112] = 6  # Orientation: rotate 90° clockwise to show upright
    exif[0x010F] = "Phone maker"
    made, size = image_sizes.render_sizes(_photo(2000, 1000, exif=exif))
    assert size == (1000, 2000), "upright: taller than wide"
    small = _open(made[480])
    assert small.size == (480, 960)
    assert not small.getexif(), "no EXIF on the small version (no location, no camera)"


def test_a_see_through_png_is_laid_on_white():
    made, _ = image_sizes.render_sizes(_photo(1000, 1000, mode="RGBA", fmt="PNG"))
    small = _open(made[480]).convert("RGB")
    r, g, b = small.getpixel((10, 10))
    assert (r, g, b) != (200, 30, 30) and g > 100, "half see-through red over white is pink"


def test_names_carry_the_width_and_the_photos_hash():
    key = "amara/profile/avatar.jpg"
    assert image_sizes.size_key(key, 480, "1a2b3c4d5e6f") == "amara/profile/avatar.jpg@480-1a2b3c4d.jpg"
    assert not image_sizes.is_original_key(image_sizes.size_key(key, 480, "1a2b3c4d"))


def test_on_by_default_and_off_under_the_test_suite(monkeypatch):
    monkeypatch.delenv("IMAGE_SIZES", raising=False)
    monkeypatch.setenv("FLASK_ENV", "production")
    assert image_sizes.enabled()
    monkeypatch.setenv("FLASK_ENV", "testing")
    assert not image_sizes.enabled()
    monkeypatch.setenv("IMAGE_SIZES", "on")
    assert image_sizes.enabled()
    monkeypatch.setenv("FLASK_ENV", "production")
    monkeypatch.setenv("IMAGE_SIZES", "off")
    assert not image_sizes.enabled()


# --- before migration 062, and running locally ---------------------------------------------------

class _NoTable:
    """A session on a database without the media_sizes table."""

    def begin_nested(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def get(self, *args):
        from sqlalchemy.exc import ProgrammingError

        raise ProgrammingError("SELECT", {}, Exception('relation "media_sizes" does not exist'))


def test_no_table_yet_turns_sizes_off_without_spoiling_a_profile_save(monkeypatch):
    monkeypatch.setattr(image_sizes, "_table_missing", False)
    monkeypatch.setenv("S3_PUBLIC_BASE_URL", BASE)
    monkeypatch.setenv("FLASK_ENV", "development")
    monkeypatch.delenv("IMAGE_SIZES", raising=False)
    assert image_sizes.enabled()

    image_sizes.forget_url(_NoTable(), f"{BASE}/amara/profile/avatar.jpg")  # doesn't raise

    assert image_sizes._table_missing
    assert not image_sizes.enabled(), "off until restart: one warning, not one per response"
    assert image_sizes.sizes_for_response({"mediaUrl": f"{BASE}/amara/pieces/p/original.jpg"}) == {}


def test_locally_photos_are_made_beside_the_request_not_inside_it(monkeypatch):
    import threading

    made, done = [], threading.Event()
    monkeypatch.setattr(image_sizes, "make_sizes", lambda key: (made.append(key), done.set()))
    monkeypatch.setattr("src.jobs.dispatch.enqueue", lambda *a: made.append(("queued", a)))
    monkeypatch.setenv("FLASK_ENV", "development")

    image_sizes._queue("amara/pieces/p/original.jpg")

    assert done.wait(5)
    assert made == ["amara/pieces/p/original.jpg"], "on the local pool, not the job queue"


# --- B54: a 160 copy of profile photos, for avatars --------------------------------------------

def _row(key, status, width, sizes):
    from src.shared.models.media_size import MediaSize

    return MediaSize(key=key, status=status, attempts=1, width=width, height=width, sizes=sizes)


def test_profile_photos_also_get_a_160_copy_and_nothing_else_does():
    assert image_sizes.widths_for("amara/profile/avatar-0123456789ab.jpg") == (160, 480, 1080)
    for key in ("amara/pieces/p1/original.jpg", "amara/posts/x/original.png",
                "amara/cover/banner-0123456789ab.jpg", "amara/events/e/original.jpg"):
        assert image_sizes.widths_for(key) == (480, 1080), key
    made, _ = image_sizes.render_sizes(_photo(1000, 1000), image_sizes.widths_for("amara/profile/avatar.jpg"))
    assert sorted(made) == [160, 480]
    assert _open(made[160]).size == (160, 160)


def test_a_profile_photo_made_before_the_160_lacks_it_and_nothing_else_does():
    from src.shared.models.media_size import SIZE_DONE, SIZE_FAILED, SIZE_PENDING, SIZE_SKIPPED

    avatar = "amara/profile/avatar-0123456789ab.jpg"
    old = {"480": f"{avatar}@480-aaaaaaaa.jpg", "1080": f"{avatar}@1080-aaaaaaaa.jpg"}
    assert image_sizes.missing_widths(_row(avatar, SIZE_DONE, 2000, old)) == [160]
    assert image_sizes.missing_widths(_row(avatar, SIZE_SKIPPED, 400, None)) == [160], "too small for 480 once"
    assert image_sizes.missing_widths(_row(avatar, SIZE_SKIPPED, 150, None)) == [], "already smaller than 160"
    assert image_sizes.missing_widths(_row(avatar, SIZE_DONE, 2000, {"160": "x", **old})) == []
    assert image_sizes.missing_widths(_row(avatar, SIZE_PENDING, 2000, old)) == [], "being made"
    assert image_sizes.missing_widths(_row(avatar, SIZE_FAILED, 2000, old)) == [], "retried by the failure rule"
    assert image_sizes.missing_widths(_row("amara/pieces/p/original.jpg", SIZE_DONE, 2000, old)) == []


class _Session:
    def __init__(self, row):
        self.row, self.commits = row, 0

    def get(self, model, key):
        return self.row if self.row and self.row.key == key else None

    def commit(self):
        self.commits += 1

    def close(self):
        pass


def test_the_job_makes_an_old_avatar_again_with_the_160(monkeypatch):
    from src.shared.config import database
    from src.shared.models.media_size import SIZE_DONE

    avatar = "amara/profile/avatar-0123456789ab.jpg"
    row = _row(avatar, SIZE_DONE, 1000, {"480": "old-480"})
    session = _Session(row)
    written = {}
    monkeypatch.setattr(database, "SessionLocal", lambda: session)
    monkeypatch.setattr(image_sizes, "_read", lambda key: _photo(1000, 1000))
    monkeypatch.setattr(image_sizes, "_write", lambda key, data: written.__setitem__(key, data))

    image_sizes.make_sizes(avatar)

    assert row.status == SIZE_DONE and sorted(row.sizes) == ["160", "480"]
    assert sorted(int(k.split("@")[1].split("-")[0]) for k in written) == [160, 480]
    assert session.commits == 1

    written.clear()
    image_sizes.make_sizes(avatar)
    assert written == {}, "has every width now: left alone"
