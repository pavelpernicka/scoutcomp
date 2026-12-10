"""Delivery size, publication isolation and immutable-cache regressions."""
import base64
import io
from copy import deepcopy
from html.parser import HTMLParser

import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy.orm import sessionmaker

from app.config import settings
from app.models import WebMedia, WebPage
from app.web import delivery
from app.web.delivery import PublicDocumentOptimizer, asset_path
from app.web.pages import publish_page, rebuild_published_page_artifacts


@pytest.fixture(autouse=True)
def delivery_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(settings.app, "web_media_dir", str(tmp_path))


def png(width=2400, height=1600, *, alpha=False):
    image = Image.effect_noise((width, height), 35).convert("RGBA" if alpha else "RGB")
    if alpha:
        image.putalpha(128)
    output = io.BytesIO()
    image.save(output, "PNG")
    return output.getvalue()


def data_url(content):
    return "data:image/png;base64," + base64.b64encode(content).decode()


def local_asset(url):
    _, _, scope, name = url.split("/")
    return asset_path(scope, name)


class Tags(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.images = []
        self.links = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.images.append(dict(attrs))
        if tag == "link":
            self.links.append(dict(attrs))


def test_inline_images_become_bounded_responsive_assets_without_changing_content(db_session):
    content = png(alpha=True)
    original = f'<pre>  a\n  b </pre><span>Hello</span> <b>world &amp; friends</b><img src="{data_url(content)}" alt="A &amp; B">'
    optimizer = PublicDocumentOptimizer(db_session)
    result = optimizer.document(original)
    assert len(result) < len(original) / 100
    assert '<pre>  a\n  b </pre><span>Hello</span> <b>world &amp; friends</b>' in result
    image = Tags(result).images[0]
    assert image["alt"] == "A & B"
    assert "loading" not in image  # Above-fold media must not be delayed.
    assert image["decoding"] == "async"
    assert image["width"] == "2400" and image["height"] == "1600"
    assert len(image["srcset"].split(", ")) == 4
    assert local_asset(image["data-sc-original-src"]).read_bytes() == content
    with Image.open(local_asset(image["src"])) as converted:
        assert converted.width == 1920
        assert converted.height == 1280
        assert converted.mode == "RGBA"
    assert local_asset(image["src"]).stat().st_size < len(content) / 2


def test_image_variants_are_reused_without_reencoding(db_session, monkeypatch):
    document = f'<img src="{data_url(png(640, 480))}">'
    first = PublicDocumentOptimizer(db_session).document(document)
    def fail(*args, **kwargs):
        raise AssertionError("Image decoding must be skipped on cache hit")
    monkeypatch.setattr(delivery.Image, "open", fail)
    assert PublicDocumentOptimizer(db_session).document(document) == first


def test_missing_asset_and_corrupt_manifest_are_repaired(db_session):
    document = f'<img src="{data_url(png(640, 480))}">'
    expected = PublicDocumentOptimizer(db_session).document(document)
    source = local_asset(Tags(expected).images[0]["src"])
    source.unlink()
    assert PublicDocumentOptimizer(db_session).document(document) == expected
    assert source.is_file()
    manifest = next((delivery.asset_root() / ".manifests").rglob("*.json"))
    manifest.write_text("{")
    assert PublicDocumentOptimizer(db_session).document(document) == expected


def test_exif_orientation_is_applied_before_dimensions_are_emitted(db_session):
    image = Image.new("RGB", (120, 80), "blue")
    exif = Image.Exif()
    exif[274] = 6
    output = io.BytesIO()
    image.save(output, "JPEG", exif=exif)
    url = "data:image/jpeg;base64," + base64.b64encode(output.getvalue()).decode()
    attrs = Tags(PublicDocumentOptimizer(db_session).document(f'<img src="{url}">')).images[0]
    assert (attrs["width"], attrs["height"]) == ("80", "120")
    with Image.open(local_asset(attrs["src"])) as converted:
        assert converted.size == (80, 120)
        assert 274 not in converted.getexif()


def test_grayscale_alpha_is_preserved(db_session):
    image = Image.effect_noise((160, 120), 35).convert("LA")
    image.putalpha(70)
    output = io.BytesIO()
    image.save(output, "PNG")
    result = PublicDocumentOptimizer(db_session).image(data_url(output.getvalue()))
    with Image.open(local_asset(result["variants"][-1][1])) as converted:
        assert "A" in converted.getbands()
        assert converted.getchannel("A").getextrema() == (70, 70)


def test_optimized_logo_never_grows_in_transfer_size(db_session):
    image = Image.new("1", (2200, 1100), 1)
    output = io.BytesIO()
    image.save(output, "PNG", optimize=True)
    content = output.getvalue()
    result = PublicDocumentOptimizer(db_session).image(data_url(content))
    for width, url in result["variants"]:
        path = local_asset(url)
        assert path.stat().st_size <= len(content)
        with Image.open(path) as converted:
            assert converted.width == width


def test_small_images_not_enlarged_and_author_loading_and_art_direction_preserved(db_session):
    url = data_url(png(80, 40))
    document = '<img src="https://example.test/hero.jpg" fetchpriority="high">' * 4
    document += f'<img src="{url}" loading="eager" width="40"><img src="{url}">'
    document += '<img src="/art.jpg" srcset="/art-small.jpg 400w" sizes="50vw">'
    images = Tags(PublicDocumentOptimizer(db_session).document(document)).images
    assert images[4]["loading"] == "eager" and images[4]["width"] == "40"
    assert "height" not in images[4] and "srcset" not in images[4]
    assert images[5]["loading"] == "lazy"
    assert images[6]["srcset"] == "/art-small.jpg 400w" and images[6]["sizes"] == "50vw"
    with Image.open(local_asset(images[5]["src"])) as converted:
        assert converted.size == (80, 40)


def test_lazy_responsive_images_use_layout_width_with_fallback(db_session):
    url = data_url(png(1200, 800))
    html = f'<img src="{url}" loading="lazy"><img src="{url}" loading="lazy" sizes="50vw">'
    automatic, authored = Tags(PublicDocumentOptimizer(db_session).document(html)).images
    assert automatic["sizes"].startswith("auto, ")
    assert "100vw" in automatic["sizes"]
    assert authored["sizes"] == "50vw"


def test_malformed_oversized_and_animated_images_are_not_transformed(db_session, monkeypatch):
    optimizer = PublicDocumentOptimizer(db_session)
    assert optimizer.image("data:image/png;base64,AAAA") is None
    assert optimizer.image("file:///etc/passwd") is None
    assert optimizer.image("https://example.test/private.png") is None
    monkeypatch.setattr(delivery, "MAX_SOURCE_PIXELS", 100)
    assert optimizer.image(data_url(png(20, 20))) is None
    monkeypatch.setattr(delivery, "MAX_SOURCE_PIXELS", 40_000_000)
    frames = [Image.new("RGB", (20, 20), color) for color in ("red", "blue")]
    output = io.BytesIO()
    frames[0].save(output, "GIF", save_all=True, append_images=frames[1:], duration=100, loop=0)
    assert optimizer.image("data:image/gif;base64," + base64.b64encode(output.getvalue()).decode()) is None


def test_styles_externalized_deduplicated_and_relative_urls_preserved(db_session):
    optimizer = PublicDocumentOptimizer(db_session)
    css = "\n".join(f".item-{n} {{ margin: 0  1px; color: red; }}" for n in range(300))
    one = optimizer.document(f"<style>{css}</style><main>One</main>")
    two = optimizer.document(f"<style>{css}</style><main>Two</main>")
    href = Tags(one).links[0]["href"]
    assert href == Tags(two).links[0]["href"]
    assert local_asset(href).read_text().startswith(".item-0{margin:0 1px;color:red}")
    assert len(one) < 200
    relative = optimizer.document(f'<style>{css}.icon{{background:url(../image.png)}}</style>')
    assert "<style>" in relative and "url(../image.png)" in relative
    background = optimizer.document(f'<style>.bg{{background:url("{data_url(png(50, 50))}")}}</style>')
    assert "data:image" not in background and "/site-assets/" in background
    inline = optimizer.document(f'<section class="hero" style="background-image:url({data_url(png(50, 50))})">Hero</section>')
    assert "data:image" not in inline and "/site-assets/" in inline
    assert inline.endswith(">Hero</section>")


def test_media_variants_keep_authorization_and_original_unchanged(db_session, tmp_path, monkeypatch):
    import app.site_app as site_module
    import mimetypes
    # Production's minimal Python image need not provide /etc/mime.types.
    monkeypatch.setattr(mimetypes, "guess_type", lambda *args, **kwargs: (None, None))
    content = png(800, 600)
    (tmp_path / "image.png").write_bytes(content)
    record = WebMedia(filename="image.png", path="image.png", mime="image/png", size=len(content), is_public=False)
    db_session.add(record)
    db_session.commit()
    original_url = f"/media/{record.id}/file"
    document = PublicDocumentOptimizer(db_session).document(f'<img src="{original_url}">')
    image = Tags(document).images[0]
    assert f"/media-{record.id}-" in image["src"]
    monkeypatch.setattr(site_module, "SessionLocal", sessionmaker(bind=db_session.bind))
    client = TestClient(site_module.app)
    assert client.get(image["src"]).status_code == 404
    assert client.get(image["data-sc-original-src"]).status_code == 404
    record.is_public = True
    db_session.commit()
    response = client.get(image["src"])
    assert response.status_code == 200 and response.headers["content-type"] == "image/webp"
    assert "content-encoding" not in response.headers
    assert "no-cache" in response.headers["cache-control"]
    assert client.get(image["src"], headers={"If-None-Match": response.headers["etag"]}).status_code == 304
    assert client.get(original_url).content == content
    record.is_public = False
    db_session.commit()
    assert client.get(image["src"], headers={"If-None-Match": response.headers["etag"]}).status_code == 404
    record.is_public = True
    record.path = "another-upload.png"
    db_session.commit()
    assert client.get(image["src"]).status_code == 404  # Reused ID, different upload.
    assert asset_path("../shared", "a" * 64 + ".webp") is None
    assert asset_path("shared", "../private.png") is None


def test_publication_optimizes_once_preserves_drafts_and_tracks_media(db_session, tmp_path, monkeypatch):
    import app.site_app as site_module
    content = png(1200, 800)
    (tmp_path / "photo.png").write_bytes(content)
    media = WebMedia(filename="photo.png", path="photo.png", mime="image/png", size=len(content))
    db_session.add(media)
    db_session.flush()
    project = {"pages": [{"frames": [{"component": {"type": "wrapper", "components": [
        {"type": "image", "tagName": "img", "attributes": {"src": f"/media/{media.id}/file"}},
        {"type": "image", "tagName": "img", "attributes": {"src": data_url(content)}},
    ]}}]}]}
    page = WebPage(slug="delivery", path_segment="delivery", path="/delivery", title="Delivery", data=project, draft_version=1)
    db_session.add(page)
    db_session.commit()
    draft = deepcopy(page.data)
    revision = publish_page(db_session, page, expected_version=1, user_id=1)
    assert page.data == draft and revision.data == draft
    assert "data:image" not in revision.rendered_html
    assert f"media:{media.id}" in revision.render_dependencies
    before = revision.rendered_html
    assert rebuild_published_page_artifacts(db_session, dependency_keys={f"media:{media.id}"}) == 1
    assert revision.rendered_html == before
    db_session.commit()
    monkeypatch.setattr(site_module, "SessionLocal", sessionmaker(bind=db_session.bind))
    monkeypatch.setattr(delivery.PublicDocumentOptimizer, "document", lambda *_: pytest.fail("Request-time optimization"))
    client = TestClient(site_module.app)
    response = client.get("/delivery")
    assert response.status_code == 200 and response.text == before
    for image in Tags(before).images:
        assert client.get(image["src"]).status_code == 200
    page.published = False
    db_session.commit()
    media_url = Tags(before).images[0]["src"]
    assert client.get(media_url).status_code == 404


def test_runtime_is_minified_compressed_and_revalidated():
    import app.site_app as site_module
    client = TestClient(site_module.app)
    response = client.get("/site-runtime.js", headers={"Accept-Encoding": "gzip"})
    assert response.status_code == 200
    assert response.headers["content-encoding"] == "gzip"
    assert len(response.content) < len(site_module._SITE_RUNTIME_JS.encode()) * 0.8
    assert "scOriginalSrc" in response.text
    assert client.get("/site-runtime.js", headers={"If-None-Match": response.headers["etag"]}).status_code == 304
