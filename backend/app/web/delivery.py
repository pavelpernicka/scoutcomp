"""Build immutable delivery assets, never transform images on visitor requests.

Editable projects, installed themes and original uploads remain untouched. Media
derivatives retain the original media's public-access check through their scope.
Only already-public documents may be passed to PublicDocumentOptimizer.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import io
import json
import re
import uuid
from html import escape
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote

from PIL import Image, ImageOps, UnidentifiedImageError
from rcssmin import cssmin
from sqlalchemy.orm import Session

from ..config import settings
from ..models import WebMedia, WebThemeAsset, WebThemeVersion

ASSET_NAME = re.compile(r"[a-f0-9]{64}\.(?:css|webp|png|jpg|gif)")
ASSET_SCOPE = re.compile(r"shared|media-[1-9][0-9]{0,9}-[a-f0-9]{64}")
MEDIA_URL = re.compile(r"/(?:api/web/)?media/([1-9][0-9]{0,9})/file")
THEME_URL = re.compile(r"/theme-assets/([1-9][0-9]{0,9})/(assets/.+)")
DATA_IMAGE = re.compile(r"data:image/(png|jpeg|webp|gif);base64,([A-Za-z0-9+/=\s]+)", re.I)
CSS_URL = re.compile(r"url\(\s*(['\"]?)([^'\"()]+)\1\s*\)", re.I)
MAX_SOURCE_BYTES = 16 * 1024 * 1024
MAX_SOURCE_PIXELS = 40_000_000
IMAGE_WIDTHS = (480, 960, 1600, 1920)
IMAGE_RECIPE = b"webp-v2-quality82-width480-960-1600-1920"


def asset_root() -> Path:
    # Both API publisher and public server mount this same persistent volume.
    return Path(settings.app.web_media_dir).expanduser().resolve() / ".public"


def media_scope(record: WebMedia) -> str:
    # Upload paths are immutable UUIDs. A deleted SQLite integer ID can be
    # reused; it must never grant access to the previous upload's derivatives.
    identity = hashlib.sha256(record.path.encode()).hexdigest()
    return f"media-{record.id}-{identity}"


def asset_path(scope: str, name: str) -> Path | None:
    if not ASSET_SCOPE.fullmatch(scope) or not ASSET_NAME.fullmatch(name):
        return None
    root = asset_root()
    candidate = (root / scope / name).resolve()
    return candidate if candidate.is_relative_to(root) else None


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_bytes(data)
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _store(data: bytes, extension: str, scope: str = "shared") -> str:
    name = f"{hashlib.sha256(data).hexdigest()}.{extension}"
    path = asset_root() / scope / name
    if not path.is_file():
        _atomic_write(path, data)
    return f"/site-assets/{scope}/{name}"


class PublicDocumentOptimizer:
    def __init__(self, db: Session, dependency_sink: set[str] | None = None):
        self.db = db
        self.dependencies = dependency_sink if dependency_sink is not None else set()
        self.images: dict[str, dict | None] = {}
        self.styles: dict[str, str] = {}

    def _source(self, url: str) -> tuple[bytes, str, str] | None:
        """Resolve only local known assets; never fetch arbitrary URLs."""
        if len(url) > MAX_SOURCE_BYTES * 4 // 3 + 128:
            return None
        data_image = DATA_IMAGE.fullmatch(url)
        if data_image:
            try:
                content = base64.b64decode(re.sub(r"\s", "", data_image[2]), validate=True)
            except (ValueError, binascii.Error):
                return None
            extension = {"jpeg": "jpg"}.get(data_image[1].lower(), data_image[1].lower())
            return content, extension, "shared"
        media = MEDIA_URL.fullmatch(url)
        theme = THEME_URL.fullmatch(url)
        scope = "shared"
        if media:
            self.dependencies.add(f"media:{media[1]}")
            record = self.db.get(WebMedia, int(media[1]))
            if not record or record.mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                return None
            root = Path(settings.app.web_media_dir).expanduser().resolve()
            path = (root / record.path).resolve()
            if not path.is_relative_to(root):
                return None
            scope = media_scope(record)
        elif theme:
            self.dependencies.add(f"theme:{theme[1]}")
            from .theme_package import ThemePackageError, resolve_theme_asset_path

            version = self.db.get(WebThemeVersion, int(theme[1]))
            asset = self.db.query(WebThemeAsset).filter_by(
                theme_version_id=int(theme[1]), relative_path=unquote(theme[2]),
            ).one_or_none()
            if not version or not asset or asset.mime not in {"image/png", "image/jpeg", "image/webp", "image/gif"}:
                return None
            try:
                path = resolve_theme_asset_path(version, asset.relative_path)
            except ThemePackageError:
                return None
        else:
            return None
        if not path.is_file() or path.stat().st_size > MAX_SOURCE_BYTES:
            return None
        return path.read_bytes(), path.suffix.lstrip("."), scope

    def image(self, url: str) -> dict | None:
        key = hashlib.sha256(url.encode()).hexdigest()
        if key in self.images:
            return self.images[key]
        self.images[key] = None
        source = self._source(url)
        if source is None:
            return None
        content, _extension, scope = source
        if len(content) > MAX_SOURCE_BYTES:
            return None
        digest = hashlib.sha256(IMAGE_RECIPE + content).hexdigest()
        manifest_path = asset_root() / ".manifests" / scope / f"{digest}.json"
        if manifest_path.is_file():
            try:
                result = json.loads(manifest_path.read_text())
                urls = [result["original"], *(url for _, url in result["variants"])]
                if all((asset_root() / scope / url.rsplit("/", 1)[-1]).is_file() for url in urls):
                    self.images[key] = result
                    return result
            except (ValueError, KeyError, TypeError):
                pass  # A missing/damaged cache is rebuilt from the source.
        try:
            with Image.open(io.BytesIO(content), formats=("JPEG", "PNG", "WEBP", "GIF")) as original:
                if original.width * original.height > MAX_SOURCE_PIXELS:
                    return None
                # Do not silently flatten animations or enlarge small images.
                if getattr(original, "is_animated", False):
                    return None
                original.load()
                image = ImageOps.exif_transpose(original)
                width, height = image.size
                original_url = _store(content, {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif"}[original.format], scope)
                variants = []
                for target in sorted({min(width, limit) for limit in IMAGE_WIDTHS}):
                    resized = image.copy()
                    resized.thumbnail((target, max(1, round(height * target / width))), Image.Resampling.LANCZOS)
                    if resized.mode not in {"RGB", "RGBA"}:
                        has_alpha = "A" in resized.getbands() or "transparency" in resized.info
                        resized = resized.convert("RGBA" if has_alpha else "RGB")
                    output = io.BytesIO()
                    resized.save(output, "WEBP", quality=82, method=4)
                    encoded = output.getvalue()
                    # Flat PNG logos can be smaller than even a resized WebP.
                    # Use their actual intrinsic width in srcset, never label
                    # the original with the attempted thumbnail width.
                    if len(encoded) >= len(content):
                        variants.append([width, original_url])
                        break
                    variants.append([resized.width, _store(encoded, "webp", scope)])
        except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
            return None
        result = {"width": width, "height": height, "original": original_url, "variants": variants}
        _atomic_write(manifest_path, json.dumps(result).encode())
        self.images[key] = result
        return result

    def rewrite_css_images(self, css: str) -> str:
        def replace_url(match):
            result = self.image(match[2])
            return f'url("{result["variants"][-1][1]}")' if result else match[0]
        return CSS_URL.sub(replace_url, css)

    def css(self, css: str) -> str:
        key = hashlib.sha256(css.encode()).hexdigest()
        if key in self.styles:
            return self.styles[key]
        rewritten = self.rewrite_css_images(css)
        compact = cssmin(rewritten, keep_bang_comments=True)
        relative_urls = any(
            not match[2].startswith(("/", "https:", "http:", "data:"))
            for match in CSS_URL.finditer(rewritten)
        )
        # Small local overrides stay inline; large theme layers are reusable
        # across pages and never have to be downloaded with every HTML response.
        result = (
            f'<link rel="stylesheet" href="{_store(compact.encode(), "css")}">'
            if len(compact.encode()) >= 4096 and not relative_urls else f"<style>{compact}</style>"
        )
        self.styles[key] = result
        return result

    def document(self, document: str) -> str:
        parser = _DocumentParser(self)
        parser.feed(document)
        parser.close()
        return "".join(parser.output)


class _DocumentParser(HTMLParser):
    """Preserve text/whitespace and semantics, including pre/code and inline gaps."""

    def __init__(self, optimizer: PublicDocumentOptimizer):
        super().__init__(convert_charrefs=False)
        self.optimizer = optimizer
        self.output: list[str] = []
        self.style: list[str] | None = None
        self.image_count = 0

    def handle_starttag(self, tag, attrs):
        if tag == "style" and not attrs:
            self.style = []
            return
        attributes = dict(attrs)
        if attributes.get("style"):
            attributes["style"] = self.optimizer.rewrite_css_images(attributes["style"])
        if tag != "img":
            if attributes == dict(attrs):
                self.output.append(self.get_starttag_text())
            else:
                self.output.append(self._tag(tag, attributes))
            return
        self.image_count += 1
        # Author-supplied responsive art direction takes precedence.
        result = None if attributes.get("srcset") else self.optimizer.image(attributes.get("src") or "")
        if result:
            variants = result["variants"]
            attributes["src"] = variants[-1][1]
            if len(variants) > 1:
                attributes["srcset"] = ", ".join(f"{url} {width}w" for width, url in variants)
                if not attributes.get("sizes"):
                    attributes["sizes"] = "(max-width: 1920px) 100vw, 1920px"
            if not attributes.get("width") and not attributes.get("height"):
                attributes["width"] = str(result["width"])
                attributes["height"] = str(result["height"])
            attributes.setdefault("data-sc-original-src", result["original"])
        attributes.setdefault("decoding", "async")
        if self.image_count > 4 and attributes.get("fetchpriority") != "high":
            attributes.setdefault("loading", "lazy")
        if result and len(result["variants"]) > 1 and not dict(attrs).get("sizes"):
            # Native auto-sizes uses the laid-out card width for lazy images.
            # Keep a viewport fallback for browsers without auto-sizes support.
            if (attributes.get("loading") or "").lower() == "lazy":
                attributes["sizes"] = "auto, " + attributes["sizes"]
        self.output.append(self._tag(tag, attributes))

    @staticmethod
    def _tag(tag, attributes):
        serialized = "".join(
            f" {key}" if value is None else f' {key}="{escape(value, quote=True)}"'
            for key, value in attributes.items()
        )
        return f"<{tag}{serialized}>"

    def handle_startendtag(self, tag, attrs):
        if tag == "img":
            self.handle_starttag(tag, attrs)
        else:
            self.output.append(self.get_starttag_text())

    def handle_endtag(self, tag):
        if tag == "style" and self.style is not None:
            self.output.append(self.optimizer.css("".join(self.style)))
            self.style = None
        else:
            self.output.append(f"</{tag}>")

    def handle_data(self, data):
        (self.style if self.style is not None else self.output).append(data)

    def handle_entityref(self, name):
        self.handle_data(f"&{name};")

    def handle_charref(self, name):
        self.handle_data(f"&#{name};")

    def handle_decl(self, decl):
        self.output.append(f"<!{decl}>")

    def handle_comment(self, data):
        # Comments are not content; text whitespace is deliberately left alone.
        pass
