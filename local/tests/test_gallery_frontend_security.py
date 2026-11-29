import json
import re
from pathlib import Path


ROOT = Path(__file__).resolve().parents[2]


def test_gallery_api_cannot_be_overridden_from_query_string_and_images_are_created_safely():
    script = (ROOT / "gallery" / "js" / "gallery.js").read_text(encoding="utf-8")

    assert 'params.get("api")' not in script
    assert "configuredApi || location.origin" in script
    assert "function safeGalleryImageUrl(value)" in script
    assert 'document.createElement("img")' in script
    assert "image.src = imageUrl" in script


def test_gallery_csp_is_consistent_and_inline_script_handlers_are_removed():
    policy_values = []
    for config in (ROOT / "vercel.json", ROOT / "gallery" / "vercel.json"):
        data = json.loads(config.read_text(encoding="utf-8"))
        policy_values.append(next(
            header["value"]
            for entry in data["headers"]
            for header in entry["headers"]
            if header["key"] == "Content-Security-Policy"
        ))
    assert policy_values[0] == policy_values[1]
    assert "default-src 'self'" in policy_values[0]
    assert "frame-ancestors 'none'" in policy_values[0]

    html = (ROOT / "gallery" / "index.html").read_text(encoding="utf-8")
    script = (ROOT / "gallery" / "js" / "gallery.js").read_text(encoding="utf-8")
    assert not re.search(r"\bon(?:click|change|submit|input)=", html + script, re.IGNORECASE)
    assert not re.search(r"<script\s*>[^<]+</script>", html, re.IGNORECASE)


def test_admin_dynamic_api_values_are_escaped_and_urls_validated():
    script = (ROOT / "local" / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    assert "const safeImageUrl" in script
    assert "const safeLinkUrl" in script
    assert "html(c.message)" in script
    assert "html(f.path)" in script
    assert "html(v.status)" in script
    assert "html(safeImageUrl(p.thumbnail))" in script
    assert 'html(j.error || "No error")' in script
    assert 'html(e.root_path)' in script
    assert "navigator.clipboard.writeText('${url}')" not in script


def test_gallery_admin_configures_owner_instagram_link():
    admin = (ROOT / "local" / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    gallery = (ROOT / "gallery" / "js" / "gallery.js").read_text(encoding="utf-8")
    markup = (ROOT / "gallery" / "index.html").read_text(encoding="utf-8")
    assert 'name="instagram_handle"' in admin
    assert 'form.elements.instagram_handle.value' in admin
    assert 'instagramHandle: s.instagram_handle' in gallery
    assert 'id="ownerInstagram"' in markup
    assert 'instagramLink.href = `https://instagram.com/${encodeURIComponent(instagramHandle)}`' in gallery
